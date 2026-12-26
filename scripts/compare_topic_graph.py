"""Offline paired replay; no network, no import, no model downloads."""

import hashlib
import json
import math
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from pkas.chat_local import encode
from pkas.repository import Repository
from pkas.retrieval import RetrievalService

BANK = """SELECT id,query,expected_source_ids_json,domain,review_status FROM rag_eval_cases
WHERE domain='work' AND enabled=1 AND include_restricted=0 AND review_status!='rejected'
ORDER BY id"""
SAMPLE = """SELECT c.id, c.title,substr(c.text_content,1,360)
FROM chunks c JOIN sources s ON s.id=c.source_id
WHERE s.status='indexed' AND c.domain='work' AND s.domain='work'
AND c.privacy!='restricted' AND s.privacy!='restricted'
AND s.source_type NOT IN ('codex-turn','thread-summary','thread-journal','wechat-summary')
AND json_extract(s.metadata_json,'$.requested_processing_level')='L3'
ORDER BY c.id"""


def digest(rows):
    return hashlib.sha256(json.dumps([tuple(r) for r in rows]).encode()).hexdigest()


@contextmanager
def readonly(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        yield c


def prepare(path, model, output):
    with readonly(path) as c:
        cases = c.execute(BANK).fetchall()
        sample = c.execute(SAMPLE).fetchall()
    print(len(cases), len(sample), digest(cases), flush=True)
    if not cases or not sample:
        raise ValueError("Empty case set or L3 scope")

    def batch(texts):
        return np.vstack([encode(model, texts[i : i + 12]) for i in range(0, len(texts), 12)])

    # Persist only opaque ordinals and scores, not text, embeddings, identifiers or paths.
    docs = batch([f"{r[1]} {r[2]}" for r in sample])
    queries = batch([r[1] for r in cases])
    scores = queries @ docs.T
    top = (-scores).argsort(axis=1)[:, :100]
    with output.open("x", encoding="utf8") as f:
        json.dump(
            dict(
                bank=digest(cases),
                sample=digest(sample),
                order=top.tolist(),
                scores=np.take_along_axis(scores, top, axis=1).tolist(),
            ),
            f,
        )


class ReplayIndex:
    enabled = True

    def __init__(self, repository, root):
        self.settings = SimpleNamespace(
            data_root=root, fusion_fts_weight=1.0, fusion_vector_weight=1.0
        )
        self.repo = repository

    def coverage(self):
        return dict(indexed=1, eligible=1, coverage=1.0)

    def search(self, query, *, limit, **kwargs):
        assert query == self.query and not kwargs["include_restricted"]
        return SimpleNamespace(items=self.items[:limit], warning=None)


def replay(path, cache):
    data = json.loads(cache.read_text(encoding="utf8"))
    store = SimpleNamespace(path=path, connect=lambda: readonly(path))
    repo = Repository(store, initialize=False)
    index = ReplayIndex(repo, path.parent.parent)
    with readonly(path) as c:
        cases = c.execute(BANK).fetchall()
        sample = c.execute(SAMPLE).fetchall()
        if digest(cases) != data["bank"] or digest(sample) != data["sample"]:
            raise ValueError("Corpus or queries changed")
        records = []
        for i, row in enumerate(cases):
            expected = set(json.loads(row[2]))
            if not expected:
                raise ValueError("Missing target")
            index.query = row[1]
            ids = [sample[n][0] for n in data["order"][i]]
            rows = repo.hydrate_chunks(ids)
            index.items = [
                dict(rows[key], vector_score=score)
                for key, score in zip(ids, data["scores"][i], strict=True)
            ]
            pair = {}
            for enabled in [True, False] if i % 2 else [False, True]:
                svc = RetrievalService(repo, index)
                if not enabled:
                    svc.graph_root = None
                tick = time.perf_counter()
                resp = svc.search(
                    row[1],
                    domain="work",
                    limit=5,
                    expand_parent=False,
                    rerank_mode="never",
                    retrieval_mode="ab",
                )
                ms = (time.perf_counter() - tick) * 1000
                if resp.health.graph_state in {"failed", "different_store"}:
                    raise RuntimeError("Graph unavailable")
                found = [x["source_id"] for x in resp.results]
                rank = next((j + 1 for j, key in enumerate(found) if key in expected), 0)
                pair[enabled] = (
                    rank,
                    ms,
                    len(found) - len(set(found)),
                    resp.health.graph_candidates,
                    len(expected.intersection(found)) / len(expected),
                )
            records.append(pair)
            if i % 30 == 29:
                print("completed", i + 1, flush=True)
        if digest(c.execute(BANK)) != data["bank"] or digest(c.execute(SAMPLE)) != data["sample"]:
            raise ValueError("Corpus changed")

    def summary(on):
        ranks, ms, duplicates, counts, recall = zip(*(r[on] for r in records), strict=True)
        n = len(ranks)
        return dict(
            total=n,
            **{f"top{k}": sum(0 < x <= k for x in ranks) for k in [1, 3, 5]},
            mrr5=round(sum(1 / x for x in ranks if x) / n, 5),
            recall5=round(sum(recall) / n, 5),
            p95_ms=round(sorted(ms)[math.ceil(0.95 * n) - 1], 1),
            duplicates=sum(duplicates),
            graph_matches=sum(bool(x) for x in counts),
        )

    return dict(
        bank=data["bank"],
        vectors=len(sample),
        baseline=summary(False),
        graph=summary(True),
        gained=sum(not r[False][0] and bool(r[True][0]) for r in records),
        lost=sum(not r[True][0] and bool(r[False][0]) for r in records),
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--prepare-model", type=Path)
    args = parser.parse_args()
    if args.prepare_model:
        prepare(args.database.resolve(), args.prepare_model.resolve(), args.cache)
    print(json.dumps(replay(args.database.resolve(), args.cache)))

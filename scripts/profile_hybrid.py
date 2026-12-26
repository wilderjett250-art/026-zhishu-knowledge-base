"""Profile one release against an unchanged, local, offline replay."""

import argparse
import hashlib
import json
import math
import statistics
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from compare_topic_graph import BANK, SAMPLE, ReplayIndex, Repository, digest, readonly

import pkas.retrieval as engine
from pkas.search_gateway import UnifiedSearchRequest, unified_search


def summary(rows):
    n = len(rows)
    ranks = [r["rank"] for r in rows]
    times = sorted(r["ms"] for r in rows)
    return dict(
        n=n,
        **{f"top{k}": sum(0 < x <= k for x in ranks) for k in [1, 3, 5]},
        mrr5=round(sum(1 / x for x in ranks if x) / n, 5),
        recall5=round(statistics.mean(r["recall"] for r in rows), 5),
        median=round(statistics.median(times), 2),
        p95=round(times[math.ceil(0.95 * n) - 1], 2),
        total_s=round(sum(times) / 1000, 2),
        phases_ms={
            k: round(sum(r.get(k, 0) for r in rows))
            for k in ("strict", "broad", "lexical", "graph", "name", "cards")
        },
    )


def run(path, cache, live_counts=False, unified=False):
    data = json.loads(cache.read_text(encoding="utf8"))
    repo = Repository(SimpleNamespace(path=path, connect=lambda: readonly(path)), initialize=False)
    index = ReplayIndex(repo, path.parent.parent)
    if live_counts:
        from pkas.config import get_settings
        from pkas.embeddings import SiliconFlowEmbeddingProvider
        from pkas.vector_index import QdrantVectorIndex

        settings = get_settings()
        counter = QdrantVectorIndex(
            settings,
            repo.database,
            repo,
            SiliconFlowEmbeddingProvider(settings),
        )
        index.coverage = counter.coverage
    rows = []
    phases = Counter()

    def timer(fn, name):
        def timed(*a, **kw):
            start = time.perf_counter()
            result = fn(*a, **kw)
            phase = name or ("broad" if kw["broad"] else "strict")
            phases[phase] += 1000 * (time.perf_counter() - start)
            return result

        return timed

    for fn, key in [
        ("search", "lexical"),
        ("_search_chunks_fts", ""),
        ("_search_exact_source_name", "name"),
        ("_search_knowledge_items", "cards"),
    ]:
        setattr(repo, fn, timer(getattr(repo, fn), key))
    with (
        readonly(path) as c,
        patch.object(engine, "search_documents", timer(engine.search_documents, "graph")),
    ):
        cases, sample = (c.execute(q).fetchall() for q in (BANK, SAMPLE))
        if (digest(cases), digest(sample)) != (data["bank"], data["sample"]):
            raise ValueError("Changed corpus")
        for i, row in enumerate(cases):
            expected = set(json.loads(row[2]))
            index.query = row[1]
            ids = [sample[n][0] for n in data["order"][i]]
            docs = repo.hydrate_chunks(ids)
            index.items = [
                dict(docs[k], vector_score=s) for k, s in zip(ids, data["scores"][i], strict=True)
            ]
            svc = engine.RetrievalService(repo, index)
            phases.clear()
            start = time.perf_counter()
            params = dict(
                domain="work",
                limit=5,
                expand_parent=False,
                rerank_mode="never",
                retrieval_mode="ab",
            )
            if unified:
                system = SimpleNamespace(
                    settings=index.settings, repository=repo, retrieval=svc
                )
                reply = unified_search(system, UnifiedSearchRequest(query=row[1], **params))
                if reply["practice_state"] == "failed":
                    raise RuntimeError("Practice lookup failed")
                out = SimpleNamespace(
                    health=SimpleNamespace(**reply["health"]),
                    results=reply["results"], warnings=reply["warnings"],
                )
                phases["practice_queries"] = int(reply["practice_state"] == "local_hybrid")
                phases["practice_hits"] = len(reply["practice_links"])
            else:
                out = svc.search(row[1], **params)
            ms = 1000 * (time.perf_counter() - start)
            if (
                not expected
                or out.health.graph_state in {"failed", "different_store", "off"}
                or out.health.vector_state != "found"
                or any("关联暂不可用" in note for note in out.warnings)
            ):
                raise RuntimeError("Invalid replay")
            found = [x["source_id"] for x in out.results]
            rows.append(
                dict(
                    ms=ms,
                    rank=next((j + 1 for j, k in enumerate(found) if k in expected), 0),
                    recall=len(expected.intersection(found)) / len(expected),
                    order=digest([(x["source_id"], x["chunk_id"]) for x in out.results]),
                    **phases,
                )
            )
            if (i + 1) % 25 == 0:
                print(summary(rows), flush=True)
        if digest(c.execute(BANK)) != data["bank"] or digest(c.execute(SAMPLE)) != data["sample"]:
            raise ValueError("Changed corpus")
    return dict(
        cache=hashlib.sha256(cache.read_bytes()).hexdigest(),
        bank=data["bank"],
        live_counts=live_counts,
        unified=unified,
        rows=rows,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for option in ["--database", "--cache", "--output"]:
        p.add_argument(option, type=Path, required=True)
    p.add_argument("--baseline", type=Path)
    p.add_argument("--unified", action="store_true", help="Include evidence and practice routing")
    p.add_argument(
        "--live-counts",
        action="store_true",
        help="Include local SQLite coverage checks; vector hits still use fixed scores.",
    )
    args = p.parse_args()
    result = run(args.database.resolve(), args.cache, args.live_counts, args.unified)
    if args.baseline:
        old = json.loads(args.baseline.read_text(encoding="utf8"))
        if old["cache"] != result["cache"]:
            raise ValueError("Different candidates")
        pairs = list(zip(old["rows"], result["rows"], strict=True))
        print(
            "lost",
            sum(bool(a["rank"]) and not b["rank"] for a, b in pairs),
            "changed",
            sum(a["order"] != b["order"] for a, b in pairs),
            "faster",
            sum(a["ms"] > b["ms"] for a, b in pairs),
        )
    with args.output.open("x", encoding="utf8") as dest:
        json.dump(result, dest)

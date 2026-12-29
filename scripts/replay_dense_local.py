"""Local BGE-M3 query encoder + read-only replay of the existing Qdrant collection.

This development tool never calls a hosted model, syncs documents or writes a
comparison report into the application. See docs/retrieval-comparison.md.
"""

import argparse
import hashlib
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import numpy as np
from qdrant_client import QdrantClient

from pkas.rag_observability import RagObservabilityService
from pkas.repository import Repository
from pkas.retrieval import RetrievalService
from pkas.search_gateway import UnifiedSearchRequest, unified_search
from pkas.vector_index import QdrantVectorIndex, _content_hash, _embedding_text

COLLECTION = "pkas_chunks_v1"
WEIGHTS = "daec91ffb5dd0c27411bd71f29932917c49cf529a641d0168496c3a501e3062c"


class LocalEncoder:
    # These two identifiers select existing rows, not a network provider.
    provider_name = "siliconflow"
    model_name = "BAAI/bge-m3"
    enabled = True

    def __init__(self, path):
        from llama_cpp import LLAMA_POOLING_TYPE_CLS, Llama

        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != WEIGHTS:
                raise ValueError("Unexpected model file")
        self.model = Llama(model_path=str(path), n_ctx=1024, n_batch=1024, n_ubatch=1024,
                           n_threads=5, n_threads_batch=5, embedding=True,
                           pooling_type=LLAMA_POOLING_TYPE_CLS, verbose=False)
        self.last = None

    def embed(self, texts):
        vectors = []
        for text in texts:
            if not self.last or self.last[0] != text:
                tokens = self.model.tokenize(text.encode())
                if len(tokens) > 1024:
                    raise ValueError("Over-length query")
                self.last = text, self.model.embed(text, normalize=True)
            vectors.append(self.last[1])
        return vectors


def calibrate(db, client, encoder):
    samples = db.execute("""
        SELECT c.title,c.text_content,c.locator,s.source_type,s.original_uri,
               v.content_hash,v.point_id
        FROM vector_index_state v JOIN chunks c ON c.id=v.chunk_id
        JOIN sources s ON s.id=c.source_id
        WHERE v.collection_name=? AND v.model=? AND v.provider=?
          AND s.status='indexed' AND s.domain='work' AND c.domain='work'
          AND s.privacy IN ('private','public','internal')
          AND c.privacy IN ('private','public','internal')
          AND s.source_type IN ('md','txt','py','ts','js','vue','html')
          AND length(c.text_content) BETWEEN 80 AND 350
          AND json_extract(s.metadata_json,'$.requested_processing_level')='L3'
        ORDER BY v.point_id LIMIT 12
    """, (COLLECTION, encoder.model_name, encoder.provider_name)).fetchall()
    if len(samples) < 3:
        raise ValueError("Not enough anchors to verify model compatibility")
    vectors = {str(p.id): p.vector for p in client.retrieve(
        COLLECTION, ids=[s["point_id"] for s in samples], with_vectors=True, with_payload=False,
    )}
    scores = []
    for row in samples:
        if _content_hash(dict(row)) != row["content_hash"] or row["point_id"] not in vectors:
            raise ValueError("Missing or stale Qdrant anchor")
        v = encoder.embed([_embedding_text(dict(row))])[0]
        scores.append(float(np.dot(v, vectors[row["point_id"]])))
    if not all(math.isfinite(s) and .99 <= s <= 1.001 for s in scores):
        raise ValueError("Incompatible query and document embeddings")
    return {"anchors": len(scores), "min_cosine": round(min(scores), 6)}


def measure(system, cases, mode):
    statuses, graph = Counter(), Counter()
    elapsed, ranks = [], []
    cited = 0
    for case in cases:
        start = monotonic()
        response = unified_search(system, UnifiedSearchRequest(
            query=case["query"], domain="work", limit=5, expand_parent=False,
            practice_mode="off", retrieval_mode="ab" if mode == "wide" else mode,
            wide_candidates=mode == "wide", rerank_mode="never",
        ))
        elapsed.append(monotonic() - start)
        health = response["health"]
        graph[health["graph_state"]] += 1
        state = health["vector_state"] if mode != "a" else "lexical"
        if (health["graph_state"] in {"failed", "different_store"}
                or response.get("expansion", {}).get("state") == "failed"):
            state = "incomplete"
        statuses[state] += 1
        if state not in {"found", "lexical"}:
            ranks.append(0)
            continue
        expected = set(case["expected_source_ids"])
        ids = [r["source_id"] for r in response["results"][:5] if r.get("source_id")]
        quotes = {x.get("source_id") for x in response["grounding"]["evidence"]}
        ranks.append(next((j for j, sid in enumerate(ids, 1) if sid in expected), 0))
        cited += bool(expected.intersection(ids, quotes))
    return dict(hits=len(cases) - ranks.count(0), first=ranks.count(1), cited=cited,
                statuses=dict(statuses), graph=dict(graph),
                mrr=round(sum(1.0 / i for i in ranks if i) / len(cases), 5),
                p95_ms=round(sorted(elapsed)[math.ceil(.95 * len(cases)) - 1] * 1000))


def main():
    parser = argparse.ArgumentParser(description="只读工作资料对照；不访问托管模型")
    parser.add_argument("database", type=Path)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--digest", required=True)
    args = parser.parse_args()
    path, weights = args.database.resolve(strict=True), args.model.resolve(strict=True)
    if any(str(p).startswith(("//", "\\\\")) for p in (path, weights)):
        raise ValueError("Use local files")
    if path.name != "pkas.sqlite" or path.parent.name != "index":
        raise ValueError("Expected index/pkas.sqlite")

    @contextmanager
    def connect():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("pragma query_only=ON")
            yield db

    store = SimpleNamespace(path=path, connect=connect)
    repo = Repository(store, initialize=False)
    settings = SimpleNamespace(
        data_root=path.parent.parent, qdrant_collection=COLLECTION, embedding_scope="selected_l3",
        fusion_fts_weight=1.0, fusion_vector_weight=1.0,
        embedding_allow_restricted_remote_processing=False, rerank_model=None,
    )
    with connect() as monitor, closing(QdrantClient(
        url="http://127.0.0.1:6333", trust_env=False, check_compatibility=False, timeout=10,
    )) as client:
        encoder = LocalEncoder(weights)
        index = QdrantVectorIndex(settings, store, repo, encoder)
        index._client = client
        service = RetrievalService(repo, index)
        system = SimpleNamespace(retrieval=service, repository=repo)

        def stamp():
            return (monitor.execute("PRAGMA data_version").fetchone()[0],
                    client.count(COLLECTION, exact=True).count)

        before = stamp()
        cases = [c for c in RagObservabilityService(store, index, service).list_cases()
                 if c["review_status"] != "rejected" and not c["include_restricted"]
                 and c["expected_source_ids"] and c["domain"] == "work"]
        snapshot = [(c["query"], c["domain"], c["expected_source_ids"]) for c in cases]
        digest = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False).encode()).hexdigest()
        if not cases or digest != args.digest:
            raise ValueError("Different or empty work benchmark")
        stats = calibrate(monitor, client, encoder)
        modes = {lane: measure(system, cases, lane) for lane in ("a", "b", "ab", "wide")}
        stable = before == stamp()
        index.close_coverage()
        print(json.dumps(dict(total=len(cases), digest=digest, stable=stable,
                              points=before[1], calibration=stats, modes=modes)))
        if not stable or any(
            r["statuses"].get("lexical" if name == "a" else "found") != len(cases)
            for name, r in modes.items()
        ):
            raise SystemExit(2)


if __name__ == "__main__":
    main()

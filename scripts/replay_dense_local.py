"""Local BGE-M3 query encoder + read-only replay of the existing Qdrant collection.

This development tool never calls a hosted model, syncs documents or writes a
comparison report into the application. See docs/retrieval-quality.md.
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
MODES = ("a", "b", "ab", "wide")
PUBLIC_CATEGORIES = {"code", "project", "hardware", "business", "operations", "general", "table"}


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


class ReplayRetrievalService(RetrievalService):
    """Observe the initial candidate pool without changing depth or the production path."""

    initial_sources: set[str] | None = None

    def _collapse_sources(self, items):
        rows = super()._collapse_sources(items)
        self.initial_sources = {row["source_id"] for row in rows if row.get("source_id")}
        return rows


def hit_targets(ranks):
    """One rank per original query, zero for an empty or unavailable result."""
    total = len(ranks)
    top3 = sum(1 <= rank <= 3 for rank in ranks)
    top5 = sum(1 <= rank <= 5 for rank in ranks)
    need3, need5 = (95 * total + 99) // 100, (99 * total + 99) // 100
    return dict(
        total=total, first=ranks.count(1), top3=top3, hits=top5,
        need_top3=need3, need_top5=need5,
        meets_targets=bool(total and top3 >= need3 and top5 >= need5),
    )


def gate(modes, total, stable):
    """An unavailable channel is an invalid comparison, never a quality pass."""
    if not stable or not modes or not total:
        return "invalid"
    for name, result in modes.items():
        required = "lexical" if name == "a" else "found"
        if result["total"] != total or result["statuses"].get(required) != total:
            return "invalid"
    if any(not result["meets_targets"] for result in modes.values()):
        return "below_target"
    return "pass" if set(modes) == set(MODES) else "partial"


def by_category(cases, ranks):
    # A custom label can include a project or a person's name. Don't print it.
    groups = {}
    for case, rank in zip(cases, ranks, strict=True):
        key = case.get("category")
        groups.setdefault(key if key in PUBLIC_CATEGORIES else "other", []).append(rank)
    return {key: hit_targets(values) for key, values in groups.items()}


def paired_hits(positions):
    """Compare identical queries in memory. A union is an upper bound, not a route."""
    pairs = {}
    for k in (3, 5):
        sets = {
            lane: {i for i, rank in enumerate(ranks) if 0 < rank <= k}
            for lane, ranks in positions.items()
        }
        reference = sets.get("ab")
        pairs[f"top{k}"] = {
            "union": len(set().union(*sets.values())),
            "vs_ab": {} if reference is None else {
                lane: {"gained": len(found - reference), "lost": len(reference - found)}
                for lane, found in sets.items() if lane != "ab"
            },
        }
    return pairs


def measure(system, cases, mode, *, positions=None):
    statuses, graph = Counter(), Counter()
    elapsed, ranks = [], []
    cited = cited_top3 = 0
    misses = Counter()
    service = getattr(system, "retrieval", None)
    for case in cases:
        if isinstance(service, ReplayRetrievalService):
            service.initial_sources = None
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
            misses["channel_unavailable"] += 1
            continue
        expected = set(case["expected_source_ids"])
        ids = [r.get("source_id") for r in response["results"][:5]]
        quotes = {x.get("source_id") for x in response["grounding"]["evidence"]}
        ranks.append(next((j for j, sid in enumerate(ids, 1) if sid in expected), 0))
        if not ranks[-1]:
            pool = getattr(service, "initial_sources", None)
            if pool is None:
                misses["unobserved"] += 1
            elif expected.intersection(pool):
                misses["in_initial_pool"] += 1
            else:
                misses["outside_initial_pool"] += 1
        cited_top3 += bool(expected.intersection(ids[:3], quotes))
        cited += bool(expected.intersection(ids, quotes))
    if positions is not None:
        positions[mode] = ranks
    return dict(**hit_targets(ranks), cited=cited, cited_top3=cited_top3,
                statuses=dict(statuses), graph=dict(graph), misses=dict(misses),
                by_category=by_category(cases, ranks),
                mrr=round(sum(1.0 / i for i in ranks if i) / len(cases), 5),
                p95_ms=round(sorted(elapsed)[math.ceil(.95 * len(cases)) - 1] * 1000))


def main():
    parser = argparse.ArgumentParser(description="只读工作资料对照；不访问托管模型")
    parser.add_argument("database", type=Path)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    parser.add_argument("--require-targets", action="store_true",
                        help="要求四路都达到来源 Hit@3 ≥ 95%%、Hit@5 ≥ 99%%，未满足时退出 3")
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
        service = ReplayRetrievalService(repo, index)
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
        positions = {}
        modes = {lane: measure(system, cases, lane, positions=positions)
                 for lane in dict.fromkeys(args.modes)}
        stable = before == stamp()
        index.close_coverage()
        status = gate(modes, len(cases), stable)
        print(json.dumps(dict(total=len(cases), digest=digest, stable=stable,
                              targets=len({sid for c in cases for sid in c["expected_source_ids"]}),
                              human_eligible=sum(bool(c["review_eligible"]) for c in cases),
                              source_hit_gate=status, points=before[1], calibration=stats,
                              paired=paired_hits(positions) if status != "invalid" else None,
                              modes=modes)))
        if status == "invalid":
            raise SystemExit(2)
        if args.require_targets and status != "pass":
            raise SystemExit(3)


if __name__ == "__main__":
    main()

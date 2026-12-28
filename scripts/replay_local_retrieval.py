"""Offline files-only replay. Output aggregate diagnostics, never questions or source IDs."""

import argparse
import hashlib
import json
import math
import sqlite3
import time
from collections import Counter
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

from pkas.rag_observability import RagObservabilityService
from pkas.repository import Repository
from pkas.retrieval import RetrievalService
from pkas.search_gateway import UnifiedSearchRequest, unified_search


def replay(path: Path, mode="ab", expected_digest=None):
    path = path.resolve(strict=True)
    if path.name != "pkas.sqlite" or path.parent.name != "index" or mode not in {"a", "ab"}:
        raise ValueError("Expected index/pkas.sqlite and mode a or ab")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        initial = db.execute("PRAGMA data_version").fetchone()[0]
        readonly = SimpleNamespace(path=path, connect=lambda: nullcontext(db))
        repo = Repository(readonly, initialize=False)
        index = SimpleNamespace(enabled=False, settings=SimpleNamespace(
            fusion_fts_weight=1.0, fusion_vector_weight=1.0, data_root=path.parent.parent,
        ))
        service = RetrievalService(repo, index)
        system = SimpleNamespace(retrieval=service, repository=repo)
        bank = RagObservabilityService(readonly, index, service).list_cases()
        cases = [c for c in bank if c["review_status"] != "rejected"
                 and not c["include_restricted"] and c["expected_source_ids"]]
        snapshot = [(c["query"], c["domain"], c["expected_source_ids"]) for c in cases]
        digest = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False).encode()).hexdigest()
        if expected_digest and digest != expected_digest:
            raise ValueError("Different benchmark; comparison stopped")
        graph = Counter()
        counts = dict(hits=0, first=0, cited=0, empty=0, fallback_errors=0)
        elapsed = []
        for query, domain, expected in snapshot:
            start = time.perf_counter()
            response = unified_search(system, UnifiedSearchRequest(
                query=query, domain=domain, limit=5, retrieval_mode=mode,
                rerank_mode="never", expand_parent=False,
            ))
            elapsed.append(time.perf_counter() - start)
            graph[response["health"]["graph_state"]] += 1
            counts["fallback_errors"] += response.get("expansion", {}).get("state") == "failed"
            ids = [r.get("source_id") for r in response["results"][:5]]
            quotes = {e.get("source_id") for e in response["grounding"]["evidence"]}
            counts["empty"] += not ids
            counts["first"] += bool(ids and ids[0] in expected)
            counts["hits"] += bool(set(expected).intersection(ids))
            counts["cited"] += bool(set(expected).intersection(ids, quotes))
        changed = db.execute("PRAGMA data_version").fetchone()[0] != initial
        return dict(mode=mode, remote=False, total=len(snapshot), digest=digest,
                    graph=dict(graph), changed=changed,
                    gold=sum(bool(c["review_eligible"]) for c in cases),
                    p95_ms=round(sorted(elapsed)[math.ceil(len(elapsed)*.95)-1]*1000)
                    if elapsed else None, elapsed_ms=round(sum(elapsed)*1000), **counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("--mode", choices=["a", "ab"], default="ab")
    parser.add_argument("--digest")
    args = parser.parse_args()
    report = replay(args.database, args.mode, args.digest)
    print(json.dumps(report))
    if (not report["total"] or report["changed"] or report["fallback_errors"]
            or {"different_store", "failed"}.intersection(report["graph"])):
        raise SystemExit(2)

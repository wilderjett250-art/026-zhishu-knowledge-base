"""Local silver replay. Never initialize the live DB or submit text to a provider."""

import json
import math
import sqlite3
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

from pkas.rag_observability import RagObservabilityService
from pkas.repository import Repository
from pkas.retrieval import RetrievalService
from pkas.search_gateway import UnifiedSearchRequest, unified_search


def replay(path, progress=None):
    started = monotonic()
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        # Do not hold a read transaction across the whole batch. Flag concurrent writes.
        initial = db.execute("PRAGMA data_version").fetchone()[0]
        readonly = SimpleNamespace(connect=lambda: nullcontext(db))
        repository = Repository(readonly, initialize=False)
        disabled = SimpleNamespace(
            enabled=False, settings=SimpleNamespace(fusion_fts_weight=1.0, fusion_vector_weight=1.0)
        )
        retrieval = RetrievalService(repository, disabled)
        system = SimpleNamespace(retrieval=retrieval, repository=repository)
        bank = RagObservabilityService(readonly, disabled, retrieval).list_cases()
        cases = [case for case in bank if case["review_status"] != "rejected"
                 and not case["include_restricted"] and case["expected_source_ids"]]
        report = dict(
            total=len(cases), done=0, excluded=len(bank) - len(cases),
            gold=sum(case["review_eligible"] for case in cases),
            hits=0, supported=0, empty=0, errors=0, first=0, top_k=5,
        )
        if progress:
            progress(dict(report))
        rr = recall = 0.0
        latencies = []
        for case in cases:
            tick = monotonic()
            try:
                request = UnifiedSearchRequest(query=case["query"], domain=case["domain"],
                    retrieval_mode="a", rerank_mode="never", limit=5, expand_parent=False)
                result = unified_search(system, request)
                expected = set(case["expected_source_ids"])
                returned = [r.get("source_id") for r in result["results"][:5]]
                cited = {e.get("source_id") for e in result["grounding"]["evidence"]}
                ranks = [i for i, sid in enumerate(returned, 1) if sid in expected]
                report["empty"] += int(not returned)
                if ranks:
                    report["hits"] += 1
                    report["first"] += int(ranks[0] == 1)
                    report["supported"] += int(bool(expected.intersection(returned, cited)))
                    rr += 1 / ranks[0]
                    recall += len(expected.intersection(returned)) / len(expected)
            except (ValueError, sqlite3.Error, OSError):
                report["errors"] += 1
            latencies.append(monotonic() - tick)
            report["done"] += 1
            if progress:
                progress(dict(report))
        n = len(cases)
        report.update(
            recall=round(recall / n, 5) if n else None,
            mrr=round(rr / n, 5) if n else None,
            p95_ms=round(sorted(latencies)[math.ceil(n * .95) - 1] * 1000) if n else None,
            changed=initial != db.execute("PRAGMA data_version").fetchone()[0],
            elapsed_ms=round((monotonic() - started) * 1000),
            at=datetime.now(UTC).isoformat(),
        )
        return report


if __name__ == "__main__":
    import sys

    print(json.dumps(replay(sys.argv[1])))

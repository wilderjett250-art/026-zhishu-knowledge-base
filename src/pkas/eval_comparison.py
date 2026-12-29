"""Read-only, explicit four-lane source replay. No query or passage in the report."""

import argparse
import hashlib
import json
import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

from pkas.config import get_settings
from pkas.embeddings import SiliconFlowEmbeddingProvider
from pkas.rag_observability import RagObservabilityService
from pkas.repository import Repository
from pkas.reranker import SiliconFlowReranker
from pkas.retrieval import RetrievalService
from pkas.search_gateway import UnifiedSearchRequest, unified_search
from pkas.vector_index import QdrantVectorIndex

LANES = ("a", "b", "ab", "rr")


def score(rows, lane):
    counts = dict(first=0, hits=0, supported=0, absent=0, below=0, errors=0)
    rr = recall = 0.0
    times = []
    allowed = {"a": {"ok"}, "b": {"found", "empty"}, "ab": {"found"}, "rr": {"applied"}}
    for row in rows:
        m = row["m"][lane]
        times.append(m["ms"])
        if m["status"] not in allowed[lane]:
            counts["errors"] += 1
            continue
        expected = set(range(row["n"]))
        top = m["top"][:5]
        hits = expected.intersection(top)
        if not hits:
            key = "below" if expected.intersection(m["candidates"]) else "absent"
            counts[key] += 1
            continue
        counts["hits"] += 1
        counts["first"] += int(top[0] in expected)
        counts["supported"] += int(bool(hits.intersection(m["cite"])))
        rr += 1 / min(i for i, item in enumerate(top, 1) if item in hits)
        recall += len(hits) / len(expected)
    return dict(**counts, mrr=round(rr / len(rows), 5), recall=round(recall / len(rows), 5),
                p95_ms=sorted(times)[math.ceil(0.95 * len(times)) - 1])


def summary(rows, *, gold, stable, bank):
    if not rows or len({r["i"] for r in rows}) != len(rows):
        raise ValueError("题库为空或存在重复题号")
    return {"schema": "zhiyu.sources.v1", "top_k": 5, "total": len(rows),
            "gold": gold, "stable": stable, "bank": bank,
            "at": datetime.now(UTC).isoformat(),
            "modes": {lane: score(rows, lane) for lane in LANES}}


class _Trace(RetrievalService):
    """Observe candidate IDs only; never pass labels into retrieval."""

    def _collapse_sources(self, items):
        result = super()._collapse_sources(items)
        self.candidates = [item.get("source_id") for item in result]
        return result


def measure(system, i, case):
    expected = list(dict.fromkeys(case["expected_source_ids"]))

    def ordinal(item):
        return expected.index(item) if item in expected else -1

    modes = {}
    for lane in LANES:
        tick = monotonic()
        try:
            request = UnifiedSearchRequest(
                query=case["query"], domain=case["domain"], limit=5, expand_parent=False,
                retrieval_mode="ab" if lane == "rr" else lane,
                rerank_mode="always" if lane == "rr" else "never",
            )
            result = unified_search(system, request)
            health = result["health"]
            status = health["vector_state"] if lane != "a" else "ok"
            if lane == "rr" and status == "found":
                status = health["rerank_status"]
            if (lane in {"ab", "rr"} and
                    (health.get("graph_state") in {"different_store", "failed"}
                     or result.get("expansion", {}).get("state") == "failed")):
                status = "incomplete"
            modes[lane] = dict(
                top=[ordinal(x.get("source_id")) for x in result["results"]],
                cite=[ordinal(x.get("source_id")) for x in result["grounding"]["evidence"]],
                candidates=[ordinal(x) for x in system.retrieval.candidates], status=status)
        except Exception:
            # A provider failure must not remove a question or leak exception text.
            modes[lane] = {"status": "error"}
        modes[lane]["ms"] = round(1000 * (monotonic() - tick))
    return {"i": i, "n": len(expected), "m": modes}

def compare(settings):
    @contextmanager
    def connect():
        uri = settings.database_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=4)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            yield db

    database = SimpleNamespace(connect=connect, path=settings.database_path.resolve())
    repo = Repository(database, initialize=False)
    index = QdrantVectorIndex(settings, database, repo, SiliconFlowEmbeddingProvider(settings))
    reranker = SiliconFlowReranker(settings)
    if settings.qdrant_mode != "service" or not index.enabled or not reranker.enabled:
        raise ValueError("请检查向量服务、向量模型和重排配置")
    retrieval = _Trace(repo, index, reranker)
    bank = RagObservabilityService(database, index, retrieval)
    system = SimpleNamespace(retrieval=retrieval, repository=repo)
    with connect() as monitor:
        def snapshot():
            return (monitor.execute("PRAGMA data_version").fetchone()[0],
                    index._get_client().count(settings.qdrant_collection, exact=True).count)

        before = snapshot()
        cases = sorted((case for case in bank.list_cases()
                        if case["review_status"] != "rejected" and case["domain"] == "work"
                        and not case["include_restricted"] and case["expected_source_ids"]),
                       key=lambda case: case["id"])
        digest = hashlib.sha256(json.dumps([
            [case[k] for k in ("id", "query", "expected_source_ids", "domain", "review_status")]
            for case in cases
        ], sort_keys=True).encode()).hexdigest()
        rows = [measure(system, i, case) for i, case in enumerate(cases)]
        return summary(rows, gold=sum(bool(c["review_eligible"]) for c in cases),
                       stable=before == snapshot(), bank=digest)


def main():
    parser = argparse.ArgumentParser(description="工作域非受限文档四路评测，仅写汇总报告")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-model-requests", action="store_true",
                        help="允许向已配置模型发送工作域的评测题和候选文段，可能产生费用")
    args = parser.parse_args()
    if not args.allow_model_requests or args.output.exists() or not args.output.parent.is_dir():
        parser.error("需明确授权模型请求，并指定已有目录中的新文件")
    report = compare(get_settings())
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(report, out, indent=2)


if __name__ == "__main__":
    main()

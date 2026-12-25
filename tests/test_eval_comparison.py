from types import SimpleNamespace

import pytest

from pkas.eval_comparison import LANES, score, summary
from pkas.reranker import RerankResponse
from pkas.retrieval import RetrievalService


def test_four_lane_denominator_includes_failures_and_missing_targets():
    modes = {"a": "ok", "b": "found", "ab": "found", "rr": "applied"}
    rows = [
        dict(i=0, n=2, m={lane: dict(status=modes[lane], top=[4, 1], cite=[0], ms=2)
                          for lane in LANES}),
        dict(i=1, n=1, m={lane: dict(status=modes[lane], top=[], candidates=[], ms=3)
                          for lane in LANES}),
        dict(i=2, n=1, m={lane: dict(status=modes[lane], top=[3], candidates=[3, 0], ms=4)
                          for lane in LANES}),
        dict(i=3, n=1, m={lane: dict(status="disabled", top=[0], cite=[0], ms=5)
                          for lane in LANES}),
    ]
    report = summary(rows, gold=0, stable=True, bank="test")
    for metrics in report["modes"].values():
        assert metrics == dict(first=0, hits=1, supported=0, absent=1, below=1, errors=1,
                               mrr=.125, recall=.125, p95_ms=5)
    with pytest.raises(ValueError):
        summary(rows * 2, gold=0, stable=True, bank="test")
    rows[0]["m"]["rr"]["status"] = "degraded"
    assert score(rows, "rr")["hits"] == 0


def service(reply):
    config = SimpleNamespace(rerank_total_char_budget=20, rerank_document_char_limit=10,
                             rerank_candidate_limit=20, rerank_complex_candidate_limit=40)
    repo = SimpleNamespace(hydrate_chunks=lambda ids: {})
    reranker = SimpleNamespace(enabled=True, rerank=reply)
    return RetrievalService(repo, SimpleNamespace(settings=config), reranker)


def test_character_budget_keeps_unsubmitted_sources_in_order():
    def reverse(query, documents, top_n):
        assert top_n == len(documents) == 2
        return RerankResponse(scores=[(1, .9), (0, .1)], usage={})

    items = [{"title": f"Long sample {i}"} for i in range(8)]
    ordered, state, _, size, chars = service(reverse)._apply_rerank("abc", items)
    assert (state, size, chars) == ("applied", 2, 20)
    assert ordered[2:] == items[2:]
    assert sorted(x["title"] for x in ordered) == [x["title"] for x in items]


@pytest.mark.parametrize("indices", [(1, 1), (2, 0), (0,), ()])
def test_bad_rerank_is_not_counted_as_applied(indices):
    def reply(*args, **kwargs):
        return RerankResponse(scores=[(i, .2) for i in indices], usage={})

    items = [{"title": f"Long sample {i}"} for i in range(8)]
    ordered, state, *_ = service(reply)._apply_rerank("abc", items)
    assert ordered == items and state == "degraded"


def test_legacy_benchmark_never_discards_errors():
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    spec = spec_from_file_location(
        "benchmark", Path(__file__).parents[1] / "scripts" / "run_rag_benchmark.py"
    )
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)

    def query(text, **kwargs):
        if text == "bad":
            raise TimeoutError
        return SimpleNamespace(results=[{"source_id": "s"}], warnings=[])

    cases = [dict(query=q, expected_source_ids=["s"], domain="work", include_restricted=False)
             for q in ["good", "bad"]]
    report = mod._run_mode(
        SimpleNamespace(retrieval=SimpleNamespace(search=query)), cases,
        mode="a", top_k=5, rerank_mode="never", source_statuses={"s": "indexed"},
        vector_source_ids={"s"})
    assert report["evaluated_count"] == report["error_count"] == 1
    assert report["hit_rate_at_k"] == .5
    assert report["strata"]["general:normal"]["hit_rate_at_k"] == .5


@pytest.mark.parametrize("mode", ["b", "ab"])
def test_vector_error_warning_not_a_normal_empty_result(mode):
    from pkas.vector_index import VectorSearchResult

    index = SimpleNamespace(
        enabled=True, settings=SimpleNamespace(fusion_fts_weight=1, fusion_vector_weight=1),
        coverage=lambda: dict(indexed=1, eligible=1, coverage=1),
        search=lambda *a, **kw: VectorSearchResult([], "warning", "service unavailable"))
    retriever = RetrievalService(SimpleNamespace(search=lambda *a, **kw: []), index)
    result = retriever.search("sample", retrieval_mode=mode, rerank_mode="never")
    assert result.health.vector_state == "failed"


def test_quote_budget_per_source_keeps_scope_and_conflicts(monkeypatch):
    from pkas import evidence_guard as eg

    def passages(*args):
        yield {"source_id": "long", "chunk_id": "x"}, "项目甲已完成。" + "短句。" * 145, 4000
        yield {"source_id": "short", "chunk_id": "y"}, "项目甲未完成。项目乙未完成。", 4000

    monkeypatch.setattr(eg, "_originals", passages)
    result = eg.guard(None, {}, restricted=False)
    assert len(result["evidence"]) == 120
    assert result["evidence"][1]["source_id"] == "short"
    assert result["status"] == "conflict"
    claim = eg.CitedClaim(text="项目甲已完成。", evidence_id=result["evidence"][0]["evidence_id"])
    check = eg.guard(None, {}, restricted=False, claims=[claim])
    assert check["verification"]["rejected"][0]["reason"] == "conflict"
    scoped = eg.guard(None, {}, restricted=False, subject="项目乙")
    assert [x["quote"] for x in scoped["evidence"]] == ["项目乙未完成。"]

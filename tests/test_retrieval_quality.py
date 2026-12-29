"""Offline quality gates. Only synthetic sources; never exercise a live provider."""

import pytest

from scripts import replay_dense_local as replay


@pytest.mark.parametrize(
    ("third", "fifth", "passed"),
    [(143, 149, True), (142, 150, False), (150, 150, True), (143, 148, False)],
)
def test_ceiling_applies_to_both_positions(third, fifth, passed):
    ranks = [3] * third + [5] * (fifth - third) + [0] * (150 - fifth)
    values = replay.hit_targets(ranks)
    assert values["top3"] == third and values["hits"] == fifth
    assert values["need_top3"] == 143 and values["need_top5"] == 149
    assert values["meets_targets"] is passed


def test_no_vacuous_pass():
    assert not replay.hit_targets([])["meets_targets"]
    assert not replay.hit_targets([1] * 98 + [0])["meets_targets"]


def test_equal_hit_totals_can_hide_regressions():
    counts = replay.paired_hits({"ab": [1, 0, 3, 5], "b": [0, 1, 4, 2]})
    assert counts["top3"] == {"union": 4, "vs_ab": {"b": {"gained": 2, "lost": 2}}}
    assert counts["top5"] == {"union": 4, "vs_ab": {"b": {"gained": 1, "lost": 1}}}
    assert replay.paired_hits({"a": [2, 0]})["top3"] == {"union": 1, "vs_ab": {}}


def test_custom_labels_are_not_printed_and_misses_count():
    cases = [{"category": cat} for cat in ("code", "code", "private label")]
    stats = replay.by_category(cases, [0, 4, 2])
    assert set(stats) == {"other", "code"}
    assert stats["code"]["total"] == 2
    assert stats["code"]["top3"] == 0 and stats["code"]["hits"] == 1
    assert stats["other"]["top3"] == 1


def test_gate_preserves_every_channel_and_requires_a_stable_snapshot():
    report = {
        lane: dict(replay.hit_targets([1] * 150),
                   statuses={"lexical" if lane == "a" else "found": 150})
        for lane in replay.MODES
    }
    assert replay.gate(report, 150, True) == "pass"
    assert replay.gate(report, 150, False) == "invalid"
    assert replay.gate(report, 151, True) == "invalid"
    assert replay.gate({"ab": report["ab"]}, 150, True) == "partial"
    report["a"].update(replay.hit_targets([1] * 141 + [4] * 9))
    assert replay.gate(report, 150, True) == "below_target"
    report["b"]["statuses"] = {"failed": 1, "found": 149}
    assert replay.gate(report, 150, True) == "invalid"


def test_pool_order_grounding_and_degradation_are_separate(monkeypatch):
    from types import SimpleNamespace

    service = object.__new__(replay.ReplayRetrievalService)
    system = SimpleNamespace(retrieval=service)
    cases = [{"query": str(i), "expected_source_ids": ["wanted"]} for i in range(5)]
    target = {"source_id": "wanted", "chunk_id": "part"}
    others = [{"source_id": str(i)} for i in range(6)]

    def search(system, request):
        n = int(request.query)
        rows = [target, *others] if n == 0 else [*others, target]
        if n == 2:
            rows = others
        if n != 4:
            rows = service._collapse_sources(rows)
        shown = [{}, *others[:2], target] if n == 4 else rows[:5]
        return dict(
            results=shown,
            health=dict(vector_state="failed" if n == 3 else "found", graph_state="off"),
            grounding=dict(evidence=[target] if n else []),
        )

    monkeypatch.setattr(replay, "unified_search", search)
    positions = {}
    report = replay.measure(system, cases, "ab", positions=positions)
    assert positions == {"ab": [1, 0, 0, 0, 4]}
    assert report["total"] == 5 and report["first"] == report["top3"] == 1
    assert report["hits"] == 2 and report["cited_top3"] == 0 and report["cited"] == 1
    assert report["misses"] == {
        "outside_initial_pool": 1, "in_initial_pool": 1, "channel_unavailable": 1,
    }
    assert "wanted" not in str(report)

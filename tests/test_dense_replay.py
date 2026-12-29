"""Exercise stale vector payloads without using real documents or a provider."""

import pytest
from qdrant_client import QdrantClient
from test_retrieval import FakeEmbeddingProvider, _mark_l3

from pkas.vector_index import QdrantVectorIndex


@pytest.mark.parametrize("change", [
    "privacy='restricted'",
    "domain='self'",
    "metadata_json=json_set(metadata_json,'$.requested_processing_level','L1')",
])
def test_stale_points_do_not_override_current_scope(knowledge_system, change):
    s = knowledge_system
    sid = s.ingestion.import_text(
        text="设备售后保修与序列号", title="保修", original_uri="memory://warranty",
        source_type="manual-note", domain="work", privacy="private",
    )["source_id"]
    _mark_l3(s, sid)
    index = QdrantVectorIndex(s.settings, s.database, s.repository, FakeEmbeddingProvider())
    index._client = QdrantClient(location=":memory:")

    def search():
        return index.search("设备", domain="work", limit=5, include_restricted=False).items

    try:
        index.sync()
        assert search()[0]["source_id"] == sid
        with s.database.connect() as db:
            db.execute(f"UPDATE sources SET {change} WHERE id=?", (sid,))
            db.commit()
        assert not search()
    finally:
        index._client.close()


def test_head_uses_original_chunk_position():
    from pkas.retrieval import RetrievalService

    # Many earlier chunks belong to a single file. Its successor is not
    # really the second lexical hit inside the original precision window.
    late = dict(channel_ranks={"fts": 2, "vector": 3}, lexical_chunk_rank=75,
                vector_score=.68, local_tiebreaker=0)
    best = dict(channel_ranks={"vector": 1}, vector_score=.80, local_tiebreaker=0)
    rows = [late, best]
    RetrievalService._preserve_precision_head(rows, 48, {"fts": 1, "vector": 1})
    assert rows == [best, late]


def test_full_text_never_bypasses_live_source(knowledge_system):
    s = knowledge_system
    sid = s.ingestion.import_text(
        text="月度发票归档资料", title="发票", original_uri="memory://invoice",
        source_type="manual-note", domain="work", privacy="private",
    )["source_id"]
    assert s.repository.search("月度发票")
    with s.database.connect() as db:
        db.execute("UPDATE sources SET privacy='restricted' WHERE id=?", (sid,))
        db.commit()
    for query in ("月度发票", "发票", "月度发票怎么归档"):
        assert not s.repository.search(query, domain="work")


def test_replay_no_credit_for_missing_vector(monkeypatch):
    from scripts import replay_dense_local as local

    def fallback(*args):
        return dict(health={"vector_state": "failed", "graph_state": "off"},
                    grounding={"evidence": [{"source_id": "x"}]},
                    results=[{"source_id": "x"}])

    monkeypatch.setattr(local, "unified_search", fallback)
    cases = [{"query": "example", "expected_source_ids": ["x"]}]
    assert local.measure(None, cases, "a")["hits"] == 1
    assert local.measure(None, cases, "ab")["hits"] == 0
    assert local.measure(None, cases, "b")["hits"] == 0


def test_hybrid_head_is_independent_of_display_size():
    from types import SimpleNamespace

    from pkas.retrieval import RetrievalService
    from pkas.vector_index import VectorSearchResult

    depths = []

    def lexical(query, *, limit, **kw):
        depths.append(limit)
        # A late match from a second file is strongly confirmed by both lanes.
        return [
            dict(source_id="a", chunk_id="first", lexical_chunk_rank=1),
            dict(source_id="b", chunk_id="second", lexical_chunk_rank=87),
        ]

    def vector(query, **kw):
        return VectorSearchResult([
            dict(source_id="b", chunk_id="second", vector_score=.9),
        ], "ready")

    index = SimpleNamespace(
        settings=SimpleNamespace(fusion_vector_weight=1., fusion_fts_weight=1.),
        enabled=True, search=vector,
        coverage=lambda: dict(eligible=2, indexed=2, coverage=1.),
    )
    service = RetrievalService(SimpleNamespace(search=lexical), index)
    for k in (1, 5, 30):
        result = service.search("example", domain="work", limit=k, expand_parent=False,
                                rerank_mode="never", wide_candidates=True)
        assert result.results[0]["source_id"] == "b"
    assert depths == [100] * 3


@pytest.mark.parametrize(("options", "allowed"), [
    ({"domain": "work", "wide_candidates": True}, True),
    ({"domain": "work"}, False),
    ({"wide_candidates": True}, False),
    ({"domain": "self", "wide_candidates": True}, False),
    ({"domain": "work", "wide_candidates": True, "include_restricted": True}, False),
    ({"domain": "work", "wide_candidates": True, "scopes": ["chats", "files"]}, False),
    ({"domain": "work", "wide_candidates": True, "retrieval_mode": "a"}, False),
])
def test_wide_candidates_require_explicit_work_file_scope(options, allowed):
    from types import SimpleNamespace

    from pkas.search_gateway import UnifiedSearchRequest, unified_search

    class StopAfterDispatch(Exception):
        pass

    def capture(query, **kwargs):
        assert kwargs.get("wide_candidates", False) is allowed
        raise StopAfterDispatch

    system = SimpleNamespace(retrieval=SimpleNamespace(search=capture))
    with pytest.raises(StopAfterDispatch):
        unified_search(system, UnifiedSearchRequest(query="示例", **options))

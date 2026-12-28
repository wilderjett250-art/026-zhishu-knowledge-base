"""Supplemental searches must not alter visibility or manufacture proof."""

import sqlite3

import pytest
from test_knowledge_graph import add, lookup
from test_practices import publish_fixture
from test_task_context import method

from pkas import mcp_server, task_context
from pkas.practices import PracticeLibrary
from pkas.query_expansion import fuse_sources, terms_for
from pkas.search_gateway import UnifiedSearchRequest, unified_search


def test_scoped_and_cited(knowledge_system, tmp_path, monkeypatch):
    s = knowledge_system
    monkeypatch.setattr(mcp_server, "system", lambda: s)
    good = add(s, "Idempotency receipt", str(tmp_path / "one" / "A.md"))
    add(s, "Idempotency retry", str(tmp_path / "one" / "B.md"), privacy="restricted")
    add(s, "Idempotency ledger", str(tmp_path / "two" / "C.md"))
    params = dict(query="付款后一直转圈", workspace_path=str(tmp_path / "one"),
                  rerank_mode="never", domain="work", search_terms=["idempotency"])
    result = mcp_server.search_knowledge(**params)["retrieval"]
    assert result["expansion"]["state"] == "suggested"
    assert [r["source_id"] for r in result["results"]] == [good]
    assert result["grounding"]["evidence"][0]["source_id"] == good
    for override in (dict(subject="receipt"), dict(retrieval_mode="a"),
                     dict(query="排除收据"), dict(query="限定 2023 年")):
        out = unified_search(s, UnifiedSearchRequest(**(params | override)))
        assert not out["results"]
        assert not out["expansion"].get("hits")


def test_terms_and_ranking():
    assert terms_for("API", ["ａｐｉ", "退避  重试", "退避 重试"]) == ["退避 重试"]
    for bad in (["x"], ["*"], ["(alpha OR beta)"], ["x" * 65], ["api"] * 4):
        with pytest.raises(ValueError):
            UnifiedSearchRequest(query="test", search_terms=bad)
    base = [dict(source_id=i, chunk_id="original") for i in "abcdef"]
    out = fuse_sources(base, [dict(source_id=i, chunk_id="other") for i in "fffa"])
    assert [r["source_id"] for r in out[:2]] == ["a", "f"]
    assert len(out) == 6 and all(r["chunk_id"] == "original" for r in out)


def test_live_methods_after_snapshot(knowledge_system):
    s = knowledge_system
    lib = PracticeLibrary(s.settings.data_root)
    s.retrieval.refresh_graph()
    card, = publish_fixture(lib, [("solution", method(project="Gamma"))])
    assert lookup(s, "Gamma 的历史经验").project_links[0]["card_uid"] == card["uid"]
    pack = task_context.prepare(s.settings.data_root, "没反应", project="Gamma",
                                semantic=False, search_terms=["接口幂等"])
    assert pack["items"][0]["uid"] == card["uid"]
    assert not task_context.prepare(s.settings.data_root, "没反应", project="Delta",
                                    semantic=False, search_terms=["接口幂等"])["items"]
    lib.review(card["uid"], "retire", "expired")
    assert not lookup(s, "Gamma 的历史经验").project_links


def test_retry_and_fallback(knowledge_system, monkeypatch):
    s = knowledge_system
    good = add(s, "release_check", "memory://check")
    query = "能帮找一下 release_check 吗"
    monkeypatch.setattr(s.retrieval, "_search_lexical", lambda *args, **kw: [])
    result = lookup(s, query)
    assert result.results[0]["source_id"] == good and result.expansion["state"] == "retry"
    monkeypatch.undo()

    def unavailable(*args, **kw):
        raise sqlite3.OperationalError("simulated")

    monkeypatch.setattr(s.repository, "search_hint_chunks", unavailable)
    response = s.retrieval.search("release_check", domain="work", search_terms=["test"])
    assert response.results[0]["source_id"] == good and response.expansion["state"] == "failed"


def test_code_terms_revalidate(knowledge_system):
    s = knowledge_system
    sid = s.ingestion.import_text(
        text="function loadCart() { return ['清空', '确认', '购物车'] }",
        title="Checkout", original_uri="memory://cart", source_type="js",
        privacy="private", domain="work",
    )["source_id"]
    find = s.retrieval.code_recall.search
    assert find(s.repository, "购物车在哪清空")[0]["source_id"] == sid
    with s.database.connect() as db:
        db.execute("UPDATE sources SET privacy='restricted' WHERE id=?", (sid,))
        db.commit()
    assert not find(s.repository, "购物车在哪清空")


def test_replay_lock(knowledge_system):
    from test_eval_replay import seed

    from scripts.replay_local_retrieval import replay

    s = knowledge_system
    seed(s)
    s.retrieval.refresh_graph()
    report = replay(s.database.path)
    assert report["total"] == 2 and report["first"] == report["cited"] == 1
    assert not report["changed"] and not report["fallback_errors"]
    assert "different_store" not in report["graph"]
    with pytest.raises(ValueError, match="Different benchmark"):
        replay(s.database.path, expected_digest="old")

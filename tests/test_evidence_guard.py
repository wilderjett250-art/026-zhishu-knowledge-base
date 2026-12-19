from fastapi.testclient import TestClient

import pkas.mcp_server as mcp
from pkas.api import create_app
from pkas.evidence_guard import CitedClaim, guard
from pkas.search_gateway import UnifiedSearchRequest, unified_search


def test_original_and_after_generation_filter(
    knowledge_system, source_root, test_settings, monkeypatch
):
    p = source_root / "release.txt"
    p.write_text("Atlas 状态：未完成。Beta 状态：已完成。", encoding="utf8")
    knowledge_system.ingestion.import_file(p, domain="work", privacy="private")
    monkeypatch.setattr(mcp, "system", lambda: knowledge_system)
    q = {"query": "Atlas", "subject": "Atlas", "retrieval_mode": "a"}
    before = mcp.search_knowledge(**q)["retrieval"]["grounding"]
    assert before["status"] == "quoted" and len(before["evidence"]) == 1
    citation = before["evidence"][0]
    eid = citation["evidence_id"]
    assert citation["quote"] == "Atlas 状态：未完成。"
    claims = [
        {"text": s, "evidence_id": eid}
        for s in [
            citation["quote"],
            "Atlas 状态：已完成。",
            "完成。",
            "Beta 状态：已完成。",
        ]
    ] + [{"text": "新增的无来源断言"}]
    with TestClient(create_app(test_settings)) as client:
        result = client.post("/api/foundation/search", json=q | {"claims": claims}).json()["data"]
    assert "claims" not in result["parameters"]
    checked = mcp.search_knowledge(**q, claims=claims)["data"]
    assert checked == result["grounding"]["verification"]
    assert checked["accepted"] == [citation] and len(checked["rejected"]) == 4
    assert "已完成" not in checked["answer"]
    assert (
        mcp.search_knowledge(**(q | {"subject": "At"}))["retrieval"]["grounding"]["status"]
        == "insufficient"
    )


def test_conflicts_block_both_dates_but_not_another_project(knowledge_system, source_root):
    for i, body in enumerate(
        [
            "2026-10-08 Atlas 状态：已完成。",
            "2026-12-19 Atlas 状态：未完成。",
            "Atlas 预算：300元。",
            "Atlas 预算：600元。",
            "AtlasB 已完成。",
        ]
    ):
        p = source_root / f"evidence-{i}.txt"
        p.write_text(body, encoding="utf8")
        knowledge_system.ingestion.import_file(p, domain="work", privacy="private")
    q = UnifiedSearchRequest(query="Atlas", subject="Atlas", retrieval_mode="a")
    data = unified_search(knowledge_system, q)["grounding"]
    assert data["status"] == "conflict" and len(data["conflicts"]) == 2
    assert len(data["evidence"]) == 4
    q.claims = [CitedClaim(text=r["quote"], evidence_id=r["evidence_id"]) for r in data["evidence"]]
    checked = unified_search(knowledge_system, q)["grounding"]["verification"]
    assert not checked["accepted"]
    assert all(r["reason"] == "conflict" for r in checked["rejected"])


def test_chat_scope_no_summary_or_neighbor_as_proof(knowledge_system, monkeypatch):
    row = {
        "message_id": "m",
        "is_match": True,
        "is_self": False,
        "message_type": "文本消息",
        "privacy": "restricted",
        "sent_at": 10,
        "content": "项目甲 未完成。",
    }
    hit = {
        "message_id": "m",
        "conversation_id": "id",
        "context_messages": [row, {**row, "message_id": "other", "content": "项目甲 已完成。"}],
    }
    group = {"chats": {"results": [hit], "semantic_results": [hit]}}
    assert guard(knowledge_system, group, restricted=False)["status"] == "insufficient"
    assert len(guard(knowledge_system, group, restricted=True)["evidence"]) == 1
    monkeypatch.setattr(knowledge_system.customers, "search_messages", lambda *a, **k: [hit])
    monkeypatch.setattr(knowledge_system.customer_semantic, "search", lambda *a, **k: 1 / 0)
    q = UnifiedSearchRequest(
        query="项目甲",
        scopes=["chats"],
        include_restricted=True,
        claims=[CitedClaim(text="假设", evidence_id="fake")],
    )
    result = unified_search(knowledge_system, q)
    assert result["grounding"]["verification"]["accepted"] == []
    assert result["parameters"]["retrieval_mode"] == "a"
    q.workspace_path = "other"
    assert unified_search(knowledge_system, q)["grounding"]["status"] == "insufficient"


def test_summaries_and_index_paths_are_only_leads(knowledge_system, monkeypatch):
    hits = [
        {"source_id": "s", "chunk_id": s}
        for s in (
            "wechat-summary",
            "codex-turn",
            "directory-map",
            "local-extract",
            "thread-summary",
        )
    ]
    monkeypatch.setattr(
        knowledge_system.repository,
        "hydrate_chunks",
        lambda *a, **kw: {
            r["chunk_id"]: {
                **r,
                "privacy": "private",
                "original_uri": "fake",
                "source_type": r["chunk_id"],
                "ranking_text": "Atlas 已完成。",
            }
            for r in hits
        },
    )
    assert (
        guard(knowledge_system, {"files": {"results": hits}}, restricted=False)["status"]
        == "insufficient"
    )

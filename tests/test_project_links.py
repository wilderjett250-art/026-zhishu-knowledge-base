"""Synthetic project provenance, permissions and deterministic retrieval regression."""

from test_knowledge_graph import add, lookup


def test_relations_and_privacy(knowledge_system, tmp_path):
    s = knowledge_system
    for folder in ["one", "two"]:
        base = tmp_path / folder / "Alpha"
        add(s, folder + " design", str(base / "README.md"))
        add(s, folder + " 决定采用 SQLite。暂不采用 MySQL。", str(base / "docs/adr.md"))
        add(s, "import fastapi  # " + folder, str(base / "main.py"))
        add(s, folder + " 决定采用 Qdrant。", str(base / "private.md"), privacy="restricted")
    s.retrieval.refresh_graph()
    assert s.retrieval.refresh_graph()["changed"] == 0
    links = lookup(s, "Alpha 的技术决策").project_links
    assert len({r["project_id"] for r in links}) == 2
    assert {r["relation"] for r in links} == {"decision", "excluded"}
    assert all(r["source_id"] and r["locator"] and r["document_id"] for r in links)
    assert not lookup(s, "Alpha 2020 年的技术决策").project_links
    assert not lookup(s, "Alpha 的技术决策", "a").project_links
    assert not lookup(s, "哪些项目用过 Qdrant").project_links
    assert not lookup(s, "哪些项目用过 MySQL").project_links
    assert len(lookup(s, "哪些项目用过 FastAPI").project_links) == 2
    scoped = lookup(s, "Alpha 的技术决策", workspace=str(tmp_path / "one")).project_links
    assert len(scoped) == 2 and len({r["project_id"] for r in scoped}) == 1
    with s.database.connect() as db:
        db.execute("UPDATE sources SET privacy='restricted' WHERE id=?", (scoped[0]["source_id"],))
        db.commit()
    assert not lookup(s, "Alpha 的技术决策", workspace=str(tmp_path / "one")).project_links


def test_desktop_and_mcp_share_only_the_same_facts(knowledge_system, tmp_path, monkeypatch):
    import sys

    import pytest

    if sys.platform != "win32":
        pytest.skip("Windows extended local paths")
    s = knowledge_system
    folder = tmp_path / "Alpha"
    add(s, "Computer vision", str(folder / "README.md"))
    add(s, "决定采用 SQLite。", str(folder / "docs/adr.md"))
    s.retrieval.refresh_graph()
    facts = s.database.path
    expected = lookup(s, "Alpha 的技术决策").project_links
    assert expected
    monkeypatch.setattr(s.database, "path", type(facts)("\\\\?\\" + str(facts)))
    assert lookup(s, "Alpha 的技术决策").project_links == expected
    assert lookup(s, "计算机视觉").results
    # A populated graph must not serve another facts file, even with the
    # same basename. Check before any SQL on that other file is attempted.
    from pkas.graph_store import search_documents, search_projects

    monkeypatch.setattr(s.database, "path", tmp_path / "other" / facts.name)
    args = (s.retrieval.graph_root, s.repository)
    assert not search_projects(*args, "Alpha 的技术决策", "work", None, 5)
    assert search_documents(*args, "计算机视觉", "work", None, 5, []) == (
        [], "different_store"
    )


def test_ambiguous_technical_language():
    from pkas.knowledge_graph import vocabulary
    from pkas.project_links import signals, tech_keys

    vocab = vocabulary()

    def tags(sentence, name="notes.md"):
        return {(k, r) for k, r, _ in signals(sentence, name, vocab, tech_keys(vocab))}

    assert ("sqlite", "decision") in tags("改为 SQLite。")
    assert ("fastapi", "excluded") not in tags("FastAPI 拒绝请求。")
    assert ("sqlite", "decision") not in tags("没有决定采用 SQLite")
    assert ("sqlite", "proposal") in tags("计划采用 SQLite？")
    assert ("sqlite", "excluded") in tags("未采用 SQLite。")
    assert ("pytorch", "import") in tags("import torch", "train.py")
    assert ("artificial_intelligence", "dependency") not in tags(
        '{"dependencies":{"ai":"1.0"}}', "package.json"
    )


def test_decision_sources():
    from pathlib import Path

    from pkas.knowledge_graph import vocabulary
    from pkas.project_links import release_notes

    root = Path(__file__).resolve().parents[1]
    if (root / ".git").is_dir():
        notes = release_notes(root / "data", "知域 的技术决策", vocabulary())
        assert len(notes) >= 4
        assert all(set(row["topics"]) <= vocabulary().names.keys() for row in notes)
        assert not release_notes(root / "other", "知域 的技术决策", vocabulary())
        assert not release_notes(root / "data", "知域 的 2020 决策", vocabulary())


def test_weighted_order_with_hidden_rows_and_ties(knowledge_system, tmp_path):
    s = knowledge_system
    add(s, "pointer " * 12, str(tmp_path / "hidden.md"), privacy="restricted")
    for n in range(8):
        add(s, f"pointer {n} pointer", str(tmp_path / f"{n}.md"))
    with s.database.connect() as db:
        expected = db.execute("""
            SELECT c.id, bm25(chunks_fts,0.0,5.0,1.0,0.0,0.0) AS score
            FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.chunk_id
            JOIN sources s ON s.id=c.source_id
            WHERE chunks_fts MATCH '"pointer"' AND s.status='indexed'
              AND c.domain='work' AND c.privacy!='restricted'
            ORDER BY score LIMIT 3""").fetchall()
    found = s.repository.search("pointer", domain="work", limit=3)
    assert len(found) == 3
    assert [(r["chunk_id"], r["score"]) for r in found] == [tuple(x) for x in expected]


def test_published_history_and_mcp(knowledge_system, monkeypatch, tmp_path):
    import pkas.mcp_server as server
    from pkas.practices import Practice, PracticeLibrary

    s = knowledge_system
    monkeypatch.setattr(server, "system", lambda: s)
    add(s, "决定采用 SQLite。", str(tmp_path / "Alpha" / "README.md"))
    lib = PracticeLibrary(s.settings.data_root)
    card = Practice(
        project="Alpha",
        title="SQLite 复测",
        problem="权限变更",
        method="重新检查",
        benefit="避免泄露",
        boundary="本地文件",
        check="测试对比",
        source="实验:样本",
        basis="experiment",
        observation="已核对",
    )
    uid = lib.propose("experience", card)["uid"]
    lib.review(uid, "publish", "已核实")
    s.retrieval.refresh_graph()

    def links(**kw):
        return server.search_knowledge(
            query="Alpha 的历史经验", domain="work", rerank_mode="never", **kw
        )["retrieval"]["project_links"]

    assert links()[0]["card_uid"] == uid
    assert not links(subject="Beta")
    assert all("card_uid" not in r for r in links(workspace_path=str(tmp_path)))
    lib.review(uid, "retire", "已过时")
    assert all("card_uid" not in r for r in links())


def test_coverage_counts_invalidate_on_other_connection_and_model(knowledge_system, tmp_path):
    from test_retrieval import FakeEmbeddingProvider, _mark_l3

    from pkas.vector_index import QdrantVectorIndex

    s = knowledge_system
    source = add(s, "topic words", str(tmp_path / "test.md"))
    _mark_l3(s, source)
    s.settings.embedding_allow_restricted_remote_processing = False
    index = QdrantVectorIndex(s.settings, s.database, s.repository, FakeEmbeddingProvider())
    try:
        first = index.coverage()
        assert first["eligible"] == 1
        first["eligible"] = 100
        assert index.coverage()["eligible"] == 1
        with s.database.connect() as db:
            db.execute("UPDATE chunks SET privacy='restricted' WHERE source_id=?", (source,))
            db.commit()
        assert index.coverage()["eligible"] == 0
        s.settings.embedding_allow_restricted_remote_processing = True
        assert index.coverage()["eligible"] == 1
        with s.database.connect() as db:
            db.execute(
                """INSERT INTO vector_index_state
              (chunk_id,point_id,content_hash,provider,model,collection_name,indexed_at,payload_version)
              SELECT id,'point','hash',?,?,?,'2026',? FROM chunks WHERE source_id=?""",
                (
                    index.embedding.provider_name,
                    index.embedding.model_name,
                    s.settings.qdrant_collection,
                    index.payload_version,
                    source,
                ),
            )
            db.commit()
        assert index.coverage()["indexed"] == 1
        index.embedding.model_name = "next"
        assert index.coverage()["indexed"] == 0
    finally:
        index.close_coverage()

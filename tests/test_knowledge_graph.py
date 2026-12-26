"""Predeclared cross-language, adversarial and control probes; no private material."""

import pytest

PROBES = [
    ("语音识别", "Speech recognition"),
    ("自然语言处理", "Natural language processing"),
    ("机器学习", "Machine learning"),
    ("计算机视觉", "Computer vision"),
    ("图像分割", "Image segmentation"),
    ("目标检测", "Object detection"),
    ("强化学习", "Reinforcement learning"),
    ("人工智能", "Artificial intelligence"),
    ("光学字符识别", "OCR"),
    ("信息检索", "Information retrieval"),
    ("用户界面", "User interface"),
    ("人机交互", "Human-computer interaction"),
    ("数据库", "Database"),
    ("线性代数", "Linear algebra"),
    ("量子力学", "Quantum mechanics"),
    ("统计学", "Statistics"),
    ("经济学", "Economics"),
    ("语言学", "Linguistics"),
    ("植物学", "Botany"),
    ("心理学", "Psychology"),
    ("软件工程", "Software engineering"),
    ("时间序列", "Time series"),
    ("向量数据库", "Vector database"),
    ("版本控制", "Version control"),
]
NEGATIVES = ["苹果", "myOCRBackup", "JAVA_HOME", "不存在的模块Z913", "机器学习Z913报告"]


def add(system, label, uri, **kw):
    return system.ingestion.import_text(
        text=f"{label} reference manual.",
        title="Reference",
        original_uri=uri,
        source_type="manual-note",
        domain="work",
        privacy=kw.get("privacy", "private"),
    )["source_id"]


def lookup(system, query, mode="ab", workspace=None):
    return system.retrieval.search(
        query,
        domain="work",
        retrieval_mode=mode,
        rerank_mode="never",
        workspace_path=workspace,
        expand_parent=False,
        limit=5,
    )


def test_synonym_recall_without_fts_or_vector_hit(knowledge_system):
    system = knowledge_system
    source = add(system, "Computer vision", "memory://cv")
    assert not lookup(system, "计算机视觉", "a").results
    system.retrieval.refresh_graph()
    assert [r["source_id"] for r in lookup(system, "计算机视觉").results] == [source]


def test_frozen_concepts(knowledge_system):
    system = knowledge_system
    targets = {q: add(system, label, f"memory://{n}") for n, (q, label) in enumerate(PROBES)}
    assert len(targets) == len(PROBES)
    before = {q: lookup(system, q).results for q in targets}
    first = system.retrieval.refresh_graph()
    second = system.retrieval.refresh_graph()
    assert second["changed"] == 0 and first["mention"] == second["mention"]
    after = {q: lookup(system, q).results for q in targets}

    def hits(rows):
        return sum(
            any(r["source_id"] == targets[q] for r in items[:3]) for q, items in rows.items()
        )

    print("topic probes", hits(before), hits(after), len(PROBES))
    assert hits(after) > hits(before)
    assert hits(after) == len(PROBES)
    for items in after.values():
        assert len(items) == len({x["source_id"] for x in items})
    for q in NEGATIVES:
        assert not lookup(system, q).health.graph_candidates


def test_graph_revocation_and_scope(knowledge_system, tmp_path):
    s = knowledge_system
    one = add(s, "Qdrant", str(tmp_path / "a_b" / "one.md"))
    add(s, "Milvus", str(tmp_path / "axb" / "two.md"))
    add(s, "Qdrant", str(tmp_path / "a_b" / "three.md"), privacy="restricted")
    assert s.retrieval.refresh_graph()["processed"] == 2

    def scoped():
        return lookup(s, "向量数据库", workspace=str(tmp_path / "a_b")).results

    assert [r["source_id"] for r in scoped()] == [one]
    assert not lookup(s, "向量数据库", workspace=str(tmp_path / "unknown")).results
    with s.database.connect() as db:
        db.execute("UPDATE sources SET content_hash='changed' WHERE id=?", (one,))
        db.commit()
    assert not scoped()
    assert s.retrieval.refresh_graph()["changed"] == 1
    with s.database.connect() as db:
        db.execute("UPDATE sources SET privacy='restricted' WHERE id=?", (one,))
        db.commit()
    assert not scoped()
    assert s.retrieval.refresh_graph()["processed"] == 1


def test_hierarchy_integrity():
    from pkas.knowledge_graph import Vocabulary, vocabulary

    v = vocabulary()
    assert (len(v.roots), sum(len(v.children[k]) for k in v.roots)) == (5, 46)
    assert v.matches("UI / 用户界面 User interface") == {"user_interface"}
    with pytest.raises(ValueError, match="Cycle"):
        Vocabulary("root a:甲\na b:乙", "", "a b", "")
    with pytest.raises(ValueError, match="Ambiguous"):
        Vocabulary("root a:甲 b:甲", "", "", "")
    with pytest.raises(ValueError, match="Duplicate"):
        Vocabulary("root a:甲 b:乙", "", "", "a b\nb a")


def test_interruption_and_no_unverified_evidence(knowledge_system, monkeypatch):
    import json
    from pathlib import Path

    import pkas.graph_store as graph
    import pkas.mcp_server as server
    from pkas.scheduled_sync_worker import _refresh_topics, _write_report_at

    s = knowledge_system
    monkeypatch.setattr(server, "system", lambda: s)
    root = s.settings.data_root
    source = add(s, "Computer vision", "memory://vision")
    s.retrieval.refresh_graph()
    response = server.search_knowledge(query="计算机视觉", domain="work", rerank_mode="never")
    quote = response["retrieval"]["grounding"]["evidence"][0]
    assert quote["source_id"] == source and "Computer vision" in quote["quote"]
    verified = server.search_knowledge(
        query="计算机视觉",
        domain="work",
        claims=[{"text": quote["quote"], "evidence_id": quote["evidence_id"]}],
    )
    assert verified["retrieval"]["grounding"]["verification"]["accepted"]
    new = add(s, "Object detection", "memory://objects")
    assert not lookup(s, "目标检测").results
    with monkeypatch.context() as sub:

        def fail(*_):
            raise RuntimeError("simulated interruption")

        sub.setattr(graph, "_practices", fail)
        report = {"status": "completed", "result": {}}
        _refresh_topics(root, report)
        receipt = json.loads(Path(_write_report_at(root, report)).read_text(encoding="utf-8"))
        assert receipt["issues"][0]["code"] == "topic_graph_failed"
        assert receipt["status"] == "warning" and report["status"] == "completed"
    assert not lookup(s, "目标检测").results
    assert lookup(s, "计算机视觉").results[0]["source_id"] == source
    _refresh_topics(root, {"status": "completed"})
    assert lookup(s, "目标检测").results[0]["source_id"] == new
    with s.database.connect() as db:
        assert not db.execute("select 1 from sqlite_master where name='mention'").fetchone()
    with graph.closing(graph.sqlite3.connect(graph.graph_path(root))) as db:
        db.execute("DROP TABLE mention")
    degraded = lookup(s, "Computer vision")
    assert degraded.health.graph_state == "failed" and degraded.results
    assert degraded.results[0]["source_id"] == source


def test_published_practices_only(knowledge_system):
    from pkas.practices import Practice, PracticeLibrary

    system = knowledge_system
    lib = PracticeLibrary(system.settings.data_root)
    entry = Practice(
        title="Image segmentation",
        project="Alpha",
        problem="边缘模糊",
        method="分类处理",
        benefit="减少误差",
        boundary="视频处理",
        check="测试对比",
        source="实验:样本",
        basis="feedback",
        observation="样本测试",
    )
    uid = lib.propose("experience", entry)["uid"]
    assert system.retrieval.refresh_graph()["linked_cards"] == 0
    lib.review(uid, "publish", "已核对")
    assert system.retrieval.refresh_graph()["linked_cards"] == 1
    assert lib.search("experience", "图像分割", project="Alpha")[0]["uid"] == uid
    assert not lib.search("experience", "图像分割", project="Beta")
    lib.review(uid, "retire", "已过时")
    assert not lib.search("experience", "图像分割")


def test_real_qdrant_fusion(knowledge_system):
    from qdrant_client import QdrantClient
    from test_retrieval import FakeEmbeddingProvider, _mark_l3

    from pkas.retrieval import RetrievalService
    from pkas.vector_index import QdrantVectorIndex

    s = knowledge_system
    src = add(s, "计算机视觉 Computer vision", "memory://cv")
    other = add(s, "Qdrant", "memory://qdrant")
    _mark_l3(s, src, other)
    index = QdrantVectorIndex(s.settings, s.database, s.repository, FakeEmbeddingProvider())
    index._client = QdrantClient(location=":memory:")
    try:
        index.sync()
        retriever = RetrievalService(s.repository, index)
        retriever.refresh_graph()
        result = retriever.search("计算机视觉", domain="work", rerank_mode="never")
        assert result.health.graph_state == "found"
        assert set(result.results[0]["retrieval_channels"]) == {"fts", "vector", "graph"}
        assert sum(r["source_id"] == src for r in result.results) == 1
    finally:
        index._client.close()


def test_qualified_query_preserves_rank_and_adds_no_sources():
    from pkas.retrieval import RetrievalService

    candidates = [
        {"source_id": str(i), "chunk_id": f"part-{i}", "retrieval_channels": ["fts"]}
        for i in range(8)
    ]
    matched = {
        **candidates[1],
        "graph_constrained": True,
        "graph_topics": ["database"],
        "graph_hops": 0,
    }
    merged = RetrievalService._merge_graph(candidates, [matched])
    assert [row["source_id"] for row in merged] == [str(i) for i in range(8)]
    assert merged[1]["retrieval_channels"] == ["fts", "graph"]

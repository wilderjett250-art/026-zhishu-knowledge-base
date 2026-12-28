"""Published is not a personal endorsement. Synthetic data only."""

import pytest
from test_knowledge_graph import add, lookup
from test_practices import publish_fixture, sample

from pkas.practices import PracticeLibrary


def test_opinion_is_explicit_atomic_and_version_bound(tmp_path):
    lib = PracticeLibrary(tmp_path)
    uid = publish_fixture(lib, [("experience", sample(basis="experiment"))])[0]["uid"]
    assert lib.detail(uid)["feedback"]["state"] == "unknown"
    with pytest.raises(ValueError):
        lib.rate(uid, "partial", "", 0)
    lib.rate(uid, "partial", "只认可回环验证", 0)
    assert lib.search("experience", "UART")[0]["feedback"]["scope"] == "只认可回环验证"
    with pytest.raises(ValueError):
        lib.rate(uid, "approved", "", 0)
    lib.rate(uid, "rejected", "", 1)
    assert lib.detail(uid)["feedback"]["reuse"] == "avoid"
    lib.rate(uid, "unknown", "", 2)
    assert lib.detail(uid)["feedback"]["reuse"] == "reference"
    lib.rate(uid, "approved", "", 3)
    v2 = lib.propose("experience", sample(method="先检查接收端口"))["uid"]
    with pytest.raises(ValueError):
        lib.rate(v2, "approved", "", 0)
    lib.review(v2, "publish", "核对过")
    assert lib.detail(v2)["feedback"]["state"] == "unknown"
    with pytest.raises(ValueError):
        lib.rate(uid, "approved", "", 4)


def test_disciplines_do_not_prove_adoption(knowledge_system, tmp_path):
    s = knowledge_system
    add(s, "传感器与配色方案。统计学。", str(tmp_path / "Green" / "README.md"))
    s.retrieval.refresh_graph()
    for label in ["传感器", "配色方案", "统计学"]:
        rows = lookup(s, f"哪些项目提到{label}").project_links
        assert len(rows) == 1 and rows[0]["relation"] == "mention"
        assert not lookup(s, f"哪些项目用过{label}").project_links


def test_mcp_cards_are_not_evidence(knowledge_system, monkeypatch):
    import pkas.mcp_server as server

    s = knowledge_system
    monkeypatch.setattr(server, "system", lambda: s)
    lib = PracticeLibrary(s.settings.data_root)
    a, b, _ = publish_fixture(lib,
        [
            ("experience", sample()),
            ("solution", sample()),
            ("solution", sample(title="机密串口", privacy="restricted")),
        ]
    )

    def read(**kw):
        return server.search_knowledge("串口静默怎么排查", rerank_mode="never", **kw)["retrieval"]

    out = read()
    assert not out["grounding"]["evidence"]
    assert {i["uid"] for i in out["practice_links"]} == {a["uid"], b["uid"]}
    assert all("method" not in i for i in out["practice_links"])
    for opt in [
        dict(domain="self"),
        dict(workspace_path="X"),
        dict(subject="x"),
        dict(practice_mode="off"),
        dict(retrieval_mode="a"),
    ]:
        assert not read(**opt)["practice_links"]
    lib.rate(a["uid"], "approved", "", 0)
    lib.rate(b["uid"], "rejected", "", 0)
    assert [i["uid"] for i in read()["practice_links"]] == [a["uid"]]
    assert read()["practice_links"][0]["method"] == sample().method
    lib.rate(a["uid"], "partial", "检查串口", 1)
    assert "method" not in read()["practice_links"][0]


def test_local_rating_route(test_settings):
    from fastapi.testclient import TestClient

    from pkas.api import create_app

    with TestClient(create_app(test_settings)) as c:
        lib = PracticeLibrary(test_settings.data_root)
        uid = publish_fixture(lib, [("experience", sample())])[0]["uid"]
        url = "/api/practices/opinion/" + uid
        body = dict(state="partial", scope="只限回环检查", revision=0)
        assert c.post(url, json=body, headers={"Origin": "https://invalid.test"}).status_code == 403
        assert c.post(url, json={**body, "scope": ""}).status_code == 409
        assert c.post(url, json=body).json()["data"]["revision"] == 1
        assert c.post(url, json=body).status_code == 409
        assert lib.detail(uid)["feedback"]["scope"] == "只限回环检查"
        assert c.post(url, json=dict(state="unknown", revision=1)).is_success
        assert lib.detail(uid)["feedback"]["scope"] == ""


def test_vector_lifecycle_and_rollback(knowledge_system, monkeypatch, tmp_path):
    import numpy as np

    from pkas import practice_context as ctx

    s = knowledge_system
    root = s.settings.data_root
    lib = PracticeLibrary(root)
    monkeypatch.setattr(ctx, "_model", lambda _: tmp_path)

    def vectors(model, texts):
        assert all("隐私样本" not in x for x in texts)
        return np.tile(np.eye(1, 512), (len(texts), 1))

    monkeypatch.setattr(ctx.chat_local, "encode", vectors)
    uid = publish_fixture(lib, [("experience", sample())])[0]["uid"]
    publish_fixture(lib, [("experience", sample(title="隐私样本", privacy="restricted"))])
    draft = lib.propose("solution", sample(title="隐私样本"))["uid"]
    assert s.retrieval.refresh_graph()["practice_encoded"] == 1
    assert s.retrieval.refresh_graph()["practice_encoded"] == 0
    assert ctx.nearest(root, "传输无响应")["experience"] == [uid]
    lib.review(draft, "reject", "测试")
    publish_fixture(lib, [("solution", sample())])

    def broken(*_):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(ctx.chat_local, "encode", broken)
    failed = s.retrieval.refresh_graph()
    assert failed["practice_vector_state"] == "failed" and failed["practice_vector"] == 1
    monkeypatch.setattr(ctx.chat_local, "encode", vectors)
    assert s.retrieval.refresh_graph()["practice_encoded"] == 1
    lib.review(uid, "retire", "停用测试")
    assert not ctx.nearest(root, "传输无响应")["experience"]
    assert s.retrieval.refresh_graph()["practice_vector"] == 1

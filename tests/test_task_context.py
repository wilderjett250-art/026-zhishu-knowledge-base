"""Synthetic regressions. No private cases or local model required."""

import sqlite3
from contextlib import closing

import numpy as np
import pytest
from test_practices import publish_fixture, sample

from pkas import mcp_server, practice_context, search_monitor, task_context
from pkas.practices import PracticeLibrary


def method(i=0, **fields):
    return sample(**(dict(
        project="Skill 专业方法", basis="reference", tags=[f"K{90+i}", "工程", f"api-{i}"],
        version=f"K{90+i}-r1", title=f"接口幂等校验 {i}", problem="重试防重",
    ) | fields))


def test_routing_and_attribution(tmp_path):
    lib = PracticeLibrary(tmp_path)
    query = "订单一直转圈，能再试吗"
    approved, partial, unknown, denied, hidden = publish_fixture(lib, [
        ("solution", method(i, privacy="restricted" if i == 4 else "private"))
        for i in range(5)
    ])
    lib.propose("solution", method(5))
    lib.rate(approved["uid"], "approved", "", 0)
    lib.rate(partial["uid"], "partial", "仅沙箱", 0)
    lib.rate(denied["uid"], "rejected", "", 0)
    result = task_context.prepare(tmp_path, query)
    assert result["mode"] == "lexical_fallback"
    cards = {x["uid"]: x for x in result["items"]}
    assert len(cards) == len(result["items"]) == 3
    assert cards[approved["uid"]]["method"] == method().method
    assert cards[partial["uid"]]["scope"] == "仅沙箱"
    assert "method" not in cards[partial["uid"]]
    assert cards[unknown["uid"]]["reuse"] == "reference"
    assert "method" not in cards[unknown["uid"]]
    assert set(result["skills"]) == {"api-0", "api-2"}
    assert not task_context.prepare(tmp_path, query, project="其他")["items"]
    assert not task_context.routes("周末和同学出去吃饭")
    assert not task_context.routes("订单号 999")
    lib.review(approved["uid"], "retire", "方法已过期")
    assert all(x["uid"] != approved["uid"] for x in task_context.prepare(tmp_path, query)["items"])


def test_budget_preserves_boundaries(tmp_path):
    lib = PracticeLibrary(tmp_path)
    publish_fixture(lib, [("solution", method(i, boundary="范围" * 125)) for i in range(6)])
    pack = task_context.prepare(tmp_path, "幂等", semantic=False, budget_chars=800)
    assert task_context._size(pack) <= 800 and pack["omitted"]
    assert len(pack["items"]) == len(pack["skills"]) == 1
    assert pack["items"][0]["boundary"] == "范围" * 125
    for text in ("", " ", "a" * 501, "\0"):
        with pytest.raises(ValueError):
            task_context.prepare(tmp_path, text)
    with pytest.raises(ValueError):
        task_context.prepare(tmp_path, "幂等", project=" ")


def test_mcp_records_empty_and_hit_without_task(knowledge_system, monkeypatch):
    root = knowledge_system.settings.data_root
    monkeypatch.setattr(mcp_server, "_SYSTEM", knowledge_system)
    publish_fixture(PracticeLibrary(root), [("solution", method())])
    call = mcp_server.prepare_task_context
    assert call("接口幂等", semantic=False)["data"]["items"]
    assert call("紫色蒲公英", semantic=False)["data"]["items"] == []
    assert call("x", budget_chars=0)["status"] == "error"
    metrics, _ = search_monitor._recent(root, 7)
    row = next(item for item in metrics if item["name"] == "prepare_task_context")
    assert (row["found"], row["empty"], row["error"]) == (1, 1, 1)
    assert "紫色蒲公英".encode() not in search_monitor._path(root).read_bytes()


def test_optional_views_are_atomic_and_reversible(knowledge_system, monkeypatch, tmp_path):
    from pkas.graph_store import graph_path

    root = knowledge_system.settings.data_root
    lib = PracticeLibrary(root)
    one, _ = publish_fixture(lib, [
        ("solution", method()),
        ("solution", method(1, title="绝密勿读", privacy="restricted")),
    ])
    opts = {}
    monkeypatch.setattr(practice_context, "_model", lambda _: tmp_path)
    monkeypatch.setattr(practice_context.chat_local, "config", lambda _: opts)

    def encode(model, texts):
        assert not any("绝密勿读" in t for t in texts)
        vec = np.tile(np.eye(1, 512), (len(texts), 1))
        if len(texts) == 3:
            vec[:2] = 0  # Only the verification view matches.
        return vec

    monkeypatch.setattr(practice_context.chat_local, "encode", encode)
    refresh = knowledge_system.retrieval.refresh_graph

    def size():
        with closing(sqlite3.connect(graph_path(root))) as db:
            return db.execute("select length(vector) from practice_vector").fetchall()

    assert refresh()["practice_encoded"] == 1
    assert size() == [(2048,)]
    opts["practice_multiview"] = True
    assert refresh()["practice_encoded"] == 1
    assert size() == [(6144,)]
    assert refresh()["practice_encoded"] == 0
    assert practice_context.nearest(root, "验证")["solution"] == [one["uid"]]
    opts.clear()
    assert refresh()["practice_encoded"] == 1
    assert size() == [(2048,)]


def test_frozen_transfer_includes_task_pack(tmp_path, monkeypatch):
    import hashlib
    import json

    from scripts.profile_practice_transfer import compare

    lib = PracticeLibrary(tmp_path)
    row = publish_fixture(lib, [("solution", method())])[0]
    with lib._db() as db:
        target = db.execute("SELECT id FROM practices WHERE uid=?", (row["uid"],)).fetchone()[0]
    monkeypatch.setattr(practice_context, "nearest", lambda *a: {None: []})
    monkeypatch.setattr(task_context, "nearest", lambda *a: {None: []})
    path = tmp_path / "synthetic.json"
    raw = json.dumps({"cases": [[target, "订单超时可以再试吗"], [0, "怎么养花"]]}).encode()
    path.write_bytes(raw)
    report = compare(tmp_path, path, hashlib.sha256(raw).hexdigest())
    assert report["task_context"]["first"] == 1
    assert report["task_context"]["false_positives"] == 0
    with pytest.raises(ValueError, match="changed"):
        compare(tmp_path, path, "0" * 64)

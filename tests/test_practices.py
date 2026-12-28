import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import pkas.mcp_server as server
from pkas.api import create_app
from pkas.practice_seed import reference_cards
from pkas.practice_vectors import lookup, sync_practices
from pkas.practices import Practice, PracticeLibrary


def publish_fixture(lib, records):
    rows = lib.install(records)
    for row in rows:
        assert not row["duplicate"] and row["stage"] == "candidate"
        lib.review(row["uid"], "publish", "隔离测试审核")
    return rows


def sample(**overrides):
    return Practice(
        **(
            dict(
                title="串口静默",
                project="设备",
                problem="设备没有串口输出",
                method="按端口分层检查",
                benefit="减少误判",
                boundary="只针对开发板",
                check="接入回环设备",
                source="实验:排查样本",
                basis="feedback",
                observation="曾发生无输出",
                tags=["UART", "日志"],
            )
            | overrides
        )
    )


@pytest.mark.skipif(os.name != "nt", reason="extended Windows drive path")
def test_desktop_canonical_root_matches_mcp(tmp_path):
    desktop = PracticeLibrary(Path("\\\\?\\" + str(tmp_path)))
    local = PracticeLibrary(tmp_path)
    assert desktop.path == local.path
    uid = publish_fixture(desktop, [("experience", sample())])[0]["uid"]
    assert local.detail(uid) == desktop.detail(uid)
    assert desktop.search("experience", "串口")[0]["uid"] == uid
    with pytest.raises(ValueError):
        PracticeLibrary(Path(r"\\server\share\data"))


def test_version_and_visibility(tmp_path):
    lib = PracticeLibrary(tmp_path)
    assert lib.search("experience", "UART") == [] and not lib.path.exists()
    draft = lib.propose("experience", sample())
    assert lib.detail(draft["uid"]) is None
    assert lib.propose("experience", sample())["duplicate"]
    assert lib.install([("experience", sample())])[0]["stage"] == "candidate"
    lib.review(draft["uid"], "publish", "已核对")
    uid = lib.propose("experience", sample(method="先换接收端口"))["uid"]
    other = lib.propose("experience", sample(method="先核对波特率"))["uid"]
    assert lib.search("experience", "串口为什么没输出")[0]["uid"] == draft["uid"]
    assert not lib.search("experience", "换接收")
    assert not lib.search("experience", "UART", project="其他")
    lib.review(uid, "publish", "补充排错")
    assert lib.detail(draft["uid"]) is None
    with pytest.raises(ValueError):
        lib.review(other, "publish", "不能覆盖")
    lib.review(other, "reject", "已过期")
    assert not lib.search("experience", "波特率", vector_ids=[other])
    assert lib.detail(uid)["previous"] == draft["uid"]
    lib.review(uid, "retire", "弃用")
    assert lib.install([("experience", sample())])[0]["duplicate"]
    assert not lib.search("experience", "串口")


def test_seeds_and_search(tmp_path):
    lib = PracticeLibrary(tmp_path)
    candidates = lib.install(reference_cards())
    assert len(candidates) == 5 and all(r["stage"] == "candidate" for r in candidates)
    assert not lib.search("solution", "")
    for candidate in candidates:
        lib.review(candidate["uid"], "publish", "测试逐项核对")
    assert all(r["duplicate"] for r in lib.install(reference_cards()))
    rows = lib.search("solution", "weknora")
    assert rows[0]["project"] == "Tencent/WeKnora"
    assert all("method" not in r for r in rows)
    assert not lib.search("solution", "怎么")
    assert not lib.search("solution", "Ω!!!")
    assert not lib.search("experience", "复盘")
    assert len(lib.search("solution", "", offset=2)) == 3
    assert all(
        len(c.version) == 40 and c.license and c.version in c.source for _, c in reference_cards()
    )
    with pytest.raises(ValidationError):
        sample(source="https://example.invalid/?id=123")
    with pytest.raises(ValidationError):
        sample(method="密码：示例占位符")
    with pytest.raises(ValueError):
        lib.install([("experience", sample()), ("invalid", sample())])
    assert not lib.search("experience", "串口")


def test_mcp_and_local_review(test_settings, monkeypatch):
    with TestClient(create_app(test_settings)) as client:
        monkeypatch.setattr(server, "_SYSTEM", client.app.state.system)
        root = "/api/practices"
        assert (
            client.post(
                root + "/references/install", headers={"Origin": "https://example.org"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                root + "/references/install", headers={"Host": "untrusted.local"}
            ).status_code
            == 403
        )
        result = client.post(root + "/references/install", json={"confirm": True})
        assert result.is_success
        assert not server.search_solutions("Qdrant")["data"]
        assert client.post(root + "/references/install", json={}).status_code == 422
        assert client.post(root + "/references/install", json={"confirm": False}).status_code == 422
        for draft in result.json()["data"]:
            assert draft["stage"] == "candidate"
            assert client.post(root + "/review/" + draft["uid"], json={
                "decision": "publish", "reason": "测试逐项确认"
            }).is_success
        assert server.search_solutions("Qdrant")["data"]
        assert server.propose_solution(sample())["status"] == "error"
        assert server.propose_solution(sample(), True)["data"]["stage"] == "candidate"
        uid = server.propose_experience(sample(privacy="restricted"), True)["data"]["uid"]
        assert not server.search_experience("串口", include_restricted=True)["data"]
        assert not server.get_solution_detail(uid, True)["data"]
        assert client.get(root + "/" + uid).status_code == 404
        assert (
            client.get(root + "?kind=experience&stage=candidate&restricted=true").json()["data"][
                "rows"
            ][0]["uid"]
            == uid
        )
        action = {"decision": "publish", "reason": "核实反馈"}
        assert client.post(root + "/review/" + uid, json=action).is_success
        assert client.post(root + "/review/" + uid, json=action).status_code == 409
        assert not server.search_experience("串口")["data"]
        assert server.search_experience("串口", include_restricted=True)["data"][0]["uid"] == uid
        assert not server.get_solution_detail(uid)["data"]
        assert server.get_solution_detail(uid, True)["data"]["method"] == sample().method
        assert (
            client.post(root + "/propose/experience", json=sample().model_dump()).status_code == 409
        )


def test_local_qdrant_rechecks_visibility(knowledge_system):
    from qdrant_client import QdrantClient

    system = knowledge_system
    lib = PracticeLibrary(system.settings.data_root)
    idx = system.rag.vector_index

    class Local:
        enabled = True

        def embed(self, texts):
            assert all("不可外发" not in text for text in texts)
            return [[0.0, 1.0] for text in texts]

    idx.embedding = Local()
    idx._client = QdrantClient(":memory:")
    uid = publish_fixture(lib,
        [("experience", sample()), ("experience", sample(title="不可外发", privacy="restricted"))]
    )[0]["uid"]
    idx.settings.embedding_base_url = "https://example.invalid"
    with pytest.raises(ValueError):
        sync_practices(system)
    items, note = lookup(system, "experience", "串口", semantic=True)
    assert note and len(items) == 1
    idx.settings.embedding_base_url = "http://127.0.0.1:8888/v1"
    idx.settings.qdrant_mode = "embedded"
    assert sync_practices(system) == 1
    items, note = lookup(system, "experience", "rs232", semantic=True)
    assert not note and items[0]["uid"] == uid
    lib.review(uid, "retire", "已弃用")
    assert not lookup(system, "experience", "rs232", semantic=True)[0]
    assert sync_practices(system) == 0
    idx._client.close()


def test_long_queries_need_more_than_an_incidental_bigram(tmp_path):
    lib = PracticeLibrary(tmp_path)
    publish_fixture(lib,
        [
            (
                "experience",
                sample(
                    title="设备输出检查", tags=["UART", "串口"], method="确认通讯参数并采集日志"
                ),
            )
        ]
    )
    assert not lib.search("experience", "修改字体参数如何生效")
    assert not lib.search("experience", "等公交时确认路线")
    assert lib.search("experience", "参数")
    assert lib.search("experience", "串口无法正常使用")
    assert lib.search("experience", "UART silently fails")
    assert lib.search("experience", "采集日志怎么操作")
    assert not lib.search("experience", "串口无法正常使用", project="其他")


def test_review_secrets_not_returned_or_written(test_settings):
    with TestClient(create_app(test_settings)) as client:
        data = sample().model_dump()
        data["method"] = "口令：模拟敏感字段"
        response = client.post("/api/practices/propose/experience", json=data)
        assert response.status_code == 422 and "模拟敏感字段" not in response.text
        assert not PracticeLibrary(test_settings.data_root).path.exists()
        result = client.post("/api/practices/search", json={"kind": "solution"})
        assert result.headers["Cache-Control"] == "no-store"
        assert result.json()["data"]["rows"] == []

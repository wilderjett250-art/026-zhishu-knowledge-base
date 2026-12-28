import hashlib
import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from pkas import mcp_server, search_monitor
from pkas.api import create_app
from pkas.ui_assets import search_assets


def manifests(root, rel="mark.svg"):
    source = root / "assets"
    source.mkdir(exist_ok=True)
    table = source / "00-原包索引"
    table.mkdir(exist_ok=True)
    (table / "原包清单.csv").write_text(
        "分类,文件,格式,原包相对路径\n图标,mark.zip,ZIP,art/mark.zip", encoding="utf-8"
    )
    content = b"<svg/>"
    (source / "mark.svg").write_bytes(content)
    (source / "素材来源.csv").write_text(
        "用途,名称,系列,路径,SHA256\n标记,mark,Demo,"
        + rel
        + ","
        + hashlib.sha256(content).hexdigest(),
        encoding="utf-8-sig",
    )
    (root / "runtime").mkdir(exist_ok=True)
    (root / "runtime" / "knowledge-sources.json").write_text(json.dumps({"ui_root": str(source)}))
    return source


def test_search_assets_and_privacy(knowledge_system, monkeypatch):
    monkeypatch.setattr(mcp_server, "_SYSTEM", knowledge_system)
    root = knowledge_system.settings.data_root
    assert mcp_server.search_ui_assets("mark")["status"] == "error"
    base = manifests(root)
    hit = mcp_server.search_ui_assets("mark")
    assert {row["state"] for row in hit["data"]} == {"verified", "archive_only"}
    assert len(search_assets(root, "demo mark", "ready")) == 1
    assert "local_path" not in search_assets(root, "mark", "archive")[0]
    (base / "mark.svg").write_bytes(b"changed")
    assert mcp_server.search_ui_assets("mark")["status"] == "warning"
    assert mcp_server.search_ui_assets("private-search-value")["data"] == []
    metrics, runs = search_monitor._recent(root, 7)
    assert not runs
    row = next(item for item in metrics if item["name"] == "search_ui_assets")
    assert [row[k] for k in ["found", "warning", "empty", "error"]] == [1, 1, 1, 1]
    assert b"private-search-value" not in search_monitor._path(root).read_bytes()


@pytest.mark.parametrize("rel", ["../file.svg", "/abs.svg", "Z:/file.svg", r"\\host\file.svg"])
def test_asset_boundary(tmp_path, rel):
    manifests(tmp_path, rel)
    with pytest.raises(ValueError):
        search_assets(tmp_path, "mark", "ready")


@pytest.mark.parametrize("missing", ["原包清单.csv", "素材来源.csv"])
def test_one_missing_manifest_preserves_other_results(knowledge_system, monkeypatch, missing):
    monkeypatch.setattr(mcp_server, "_SYSTEM", knowledge_system)
    base = manifests(knowledge_system.settings.data_root)
    archive = base / "00-原包索引" / "原包清单.csv"
    ready = base / "素材来源.csv"
    absent, remaining = (archive, ready) if missing == archive.name else (ready, archive)
    absent.unlink()
    result = mcp_server.search_ui_assets("mark")
    assert result["status"] == "warning"
    assert missing in result["next_actions"][0]
    expected = "verified" if remaining == ready else "archive_only"
    assert [row["state"] for row in result["data"]] == [expected]
    assert mcp_server.search_ui_assets("mark", "archive" if absent == archive else "ready")[
        "status"
    ] == "error"
    remaining.unlink()
    assert mcp_server.search_ui_assets("mark")["status"] == "error"


def test_check_access_and_history(test_settings, monkeypatch):
    url = "/api/runtime/retrieval"
    monkeypatch.setattr(search_monitor, "_probe", lambda: {"timeout": False})
    with TestClient(create_app(test_settings)) as client:
        assert client.get(url + "?days=15").status_code == 400
        assert client.get(url).json()["data"]["history"] == []
        for hdr in [
            {"host": "other.invalid"},
            {"origin": "https://testserver"},
            {"sec-fetch-site": "cross-site"},
        ]:
            assert client.post(url + "/check", headers=hdr).status_code == 403
        with search_monitor._busy:
            assert client.post(url + "/check").status_code == 409
        for _ in range(11):
            result = client.post(url + "/check")
            assert result.json()["status"] == "warning"
        state = client.get(url)
        assert state.headers["cache-control"] == "no-store"
        data = state.json()["data"]
        assert len(data["history"]) == 10
        assert not any(r["found"] for r in data["tools"])
        assert data["signals"]["skill"] is None


def test_check_isolated(test_settings):
    root = test_settings.data_root
    state = search_monitor._probe()
    assert {"catalog", "chat", "trace", "fallback"}.issubset(state)
    assert state == dict.fromkeys(search_monitor.CHECKS, True)
    assert not (root / "practices" / "library.sqlite").exists()
    assert not search_monitor._path(root).exists()


def test_retention_and_reporting_failure(knowledge_system, monkeypatch):
    root = knowledge_system.settings.data_root
    monkeypatch.setattr(mcp_server, "_SYSTEM", knowledge_system)
    manifests(root)
    mcp_server.search_ui_assets("mark")
    with closing(sqlite3.connect(search_monitor._path(root))) as db, db:
        db.execute("UPDATE counters SET hour='2000-01-01T00'")
    mcp_server.search_ui_assets("mark")
    with closing(sqlite3.connect(search_monitor._path(root))) as db:
        assert db.execute("select count(*) from counters").fetchone()[0] == 1

    def broken(*args):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(search_monitor, "track", broken)
    assert mcp_server.search_ui_assets("mark")["status"] == "success"

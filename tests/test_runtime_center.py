import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from pkas.api import create_app
from pkas.runtime_manager import RuntimeManager, _display_path
from pkas.usage_metrics import UsageMetrics


class FakeChildProcess:
    pid = 1234

    def poll(self):
        return None

    def terminate(self):
        return None

    def wait(self, timeout=None):
        return 0


def test_usage_separates_warning_and_reports_partial_failure_coverage(tmp_path):
    metrics = UsageMetrics(tmp_path)
    metrics.record("mcp", "search_knowledge", "success", 0.01)
    metrics.record("mcp", "search_knowledge", "warning", 0.02)
    metrics.record("mcp", "search_knowledge", "error", 0.01, "工具执行异常")
    metrics.record("mcp", "search_solutions", "error", 0.01)
    with metrics._connect() as db:
        db.execute("DELETE FROM usage_failures WHERE operation='search_solutions'")
    report = metrics.summary()
    assert report["warning_count"] == 1
    assert report["failure_count"] == 2
    assert report["unexplained_failures"] == 1
    assert report["calls"] == 4


def test_usage_counts_and_no_samples(tmp_path):
    metrics = UsageMetrics(tmp_path)
    assert metrics.summary()["success_rate"] is None
    metrics.record("mcp", "search_knowledge", "success", 0.01)
    metrics.record("mcp", "search_knowledge", "error", 0.03)
    result = metrics.summary()
    assert result["calls"] == 2
    assert result["success_rate"] == 0.5
    assert result["operations"][0]["average_ms"] == 20
    assert result["operations"][0]["failures"] == 1
    assert result["failure_count"] == 1
    assert result["failure_details"][0]["reason"] == "未记录具体原因（旧版或未知错误）"


def test_usage_failure_reason_is_safe_and_aggregated(tmp_path):
    metrics = UsageMetrics(tmp_path)
    metrics.record("api", "/api/capabilities/overview", "error", 0.01, "本机服务未能完成请求")
    metrics.record("api", "/api/capabilities/overview", "error", 0.02, "C:/private-data/raw-error")

    result = metrics.summary()

    assert result["failure_count"] == 2
    assert {item["reason"] for item in result["failure_details"]} == {
        "本机服务未能完成请求",
        "未记录具体原因（旧版或未知错误）",
    }


def test_runtime_does_not_adopt_external_process(test_settings, monkeypatch):
    manager = RuntimeManager(test_settings)
    monkeypatch.setattr(manager, "_qdrant_ready", lambda: True)
    with pytest.raises(ValueError):
        manager.control("qdrant", "start")
    with pytest.raises(ValueError):
        manager.control("qdrant", "stop")
    assert manager.children == {}
    with pytest.raises(ValueError):
        manager.control("indexer", "start", False)


def test_ensure_qdrant_accepts_an_already_ready_external_service(test_settings, monkeypatch):
    manager = RuntimeManager(test_settings)
    monkeypatch.setattr(manager, "_qdrant_ready", lambda: True)
    result = manager.ensure_qdrant_ready()
    qdrant = next(item for item in result["services"] if item["id"] == "qdrant")
    assert qdrant["status"] == "external"
    assert manager.children == {}


def test_runtime_manager_starts_packaged_qdrant_from_resource_root(test_settings, monkeypatch):
    executable = test_settings.project_root / "runtime" / "qdrant" / "qdrant.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"test-only executable placeholder")
    manager = RuntimeManager(test_settings)
    monkeypatch.setattr(manager, "_qdrant_ready", lambda: False)
    launched = {}

    def fake_popen(arguments, **kwargs):
        launched["arguments"] = arguments
        launched["environment"] = kwargs["env"]
        return FakeChildProcess()

    monkeypatch.setattr("pkas.runtime_manager.subprocess.Popen", fake_popen)

    result = manager.control("qdrant", "start")

    assert launched["arguments"] == [str(executable)]
    marker = test_settings.data_root / "runtime/qdrant-owner.json"
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "parent": os.getpid(),
        "pid": FakeChildProcess.pid,
        "storage": _display_path(test_settings.data_root / "qdrant/storage"),
    }
    assert launched["environment"]["PKAS_PROJECT_ROOT"] == str(test_settings.project_root)
    assert launched["environment"]["PKAS_DATA_ROOT"] == str(test_settings.data_root)
    assert launched["environment"]["PKAS_QDRANT_URL"] == test_settings.qdrant_url
    qdrant = next(item for item in result["services"] if item["id"] == "qdrant")
    assert qdrant["owned"] is True


def test_api_usage_and_confirmation_gate(test_settings):
    with TestClient(create_app(test_settings)) as client:
        assert client.get("/api/runtime/ping").json()["service"] == "pkas-runtime"
        initial = client.get("/api/runtime/overview").json()["data"]
        assert initial["usage"]["calls"] == 0
        assert client.get("/api/workflows").status_code == 200
        result = client.get("/api/runtime/overview").json()["data"]
        assert result["usage"]["calls"] == 1
        assert result["usage"]["success_rate"] == 1
        assert (
            client.post("/api/runtime/services/indexer", json={"action": "start"}).status_code
            == 422
        )
        assert (
            client.post(
                "/api/runtime/services/indexer", json={"action": "start", "confirmed": True}
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/runtime/services/qdrant",
                json={"action": "start", "confirmed": True},
                headers={"Origin": "https://other.invalid"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/runtime/services/unknown", json={"action": "start", "confirmed": True}
            ).status_code
            == 409
        )


def test_runtime_brief_avoids_slow_database_queue_queries(test_settings, monkeypatch):
    from pkas.run_diagnostics import write_run_receipt

    write_run_receipt(
        test_settings.data_root, kind="continuity", status="completed",
        counts={"sync_ok": 1, "checked": 7}, issues=[],
    )
    with TestClient(create_app(test_settings)) as client:
        def database_access_is_not_allowed():
            raise AssertionError("brief endpoint must not read queue or usage tables")

        monkeypatch.setattr(
            client.app.state.system.database, "connect", database_access_is_not_allowed
        )
        response = client.get("/api/runtime/brief")

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["services"][0]["id"] == "api"
    current = payload["sync_diagnostics"]["continuity"]["latest"]
    assert current["status"] == "completed" and current["counts"]["checked"] == 7
    assert "thread_journal" in payload
    assert "queues" not in payload
    assert "usage" not in payload


def test_runtime_storage_endpoint_reports_actual_data_path_and_system_drive(
    test_settings, monkeypatch
):
    data_root = Path(test_settings.data_root).resolve(strict=False)
    system_drive = data_root.drive.rstrip("\\/")
    monkeypatch.setenv("SYSTEMDRIVE", system_drive or "Z:")
    monkeypatch.delenv("PKAS_RUNTIME_ROOT", raising=False)

    with TestClient(create_app(test_settings)) as client:
        response = client.get("/api/runtime/storage")
        overview = client.get("/api/runtime/overview").json()["data"]

    assert response.status_code == 200
    storage = response.json()["data"]
    assert storage["data_root"] == str(data_root)
    assert storage["data_drive"] == (data_root.drive.rstrip("\\/") or "unknown")
    assert storage["data_on_system_drive"] is bool(system_drive)
    assert storage["runtime_root"] is None
    assert storage["runtime_on_system_drive"] is False
    assert storage["on_system_drive"] is bool(system_drive)
    assert overview["storage"] == storage


def test_runtime_storage_endpoint_marks_runtime_path_on_system_drive(test_settings, monkeypatch):
    data_root = Path(test_settings.data_root).resolve(strict=False)
    system_drive = data_root.drive.rstrip("\\/")
    runtime_root = data_root / "runtime"
    monkeypatch.setenv("SYSTEMDRIVE", system_drive or "Z:")
    monkeypatch.setenv("PKAS_RUNTIME_ROOT", str(runtime_root))

    with TestClient(create_app(test_settings)) as client:
        storage = client.get("/api/runtime/storage").json()["data"]

    assert storage["runtime_root"] == str(runtime_root.resolve(strict=False))
    assert storage["runtime_on_system_drive"] is bool(system_drive)
    assert storage["on_system_drive"] is bool(system_drive)


def test_runtime_storage_usage_counts_only_managed_areas(test_settings):
    root = Path(test_settings.data_root)
    recovery = root / "intake" / "recovery"
    recovery.mkdir(parents=True)
    (recovery / "old.sqlite").write_bytes(b"old")
    unrelated = root / "personal-notes"
    unrelated.mkdir()
    (unrelated / "private.txt").write_bytes(b"not counted")

    with TestClient(create_app(test_settings)) as client:
        response = client.get("/api/runtime/storage/usage")

    assert response.status_code == 200
    data = response.json()["data"]
    categories = {item["id"]: item for item in data["categories"]}
    assert categories["intake_recovery"]["bytes"] == 3
    assert categories["intake_recovery"]["files"] == 1
    assert categories["intake_recovery"]["scan_errors"] == 0
    assert data["free_bytes"] <= data["total_bytes"]
    assert data["space_level"] in {"ok", "warning", "critical"}
    assert "personal-notes" not in str(data)


def test_display_path_removes_local_windows_device_prefix_but_keeps_unc_prefix():
    assert _display_path(Path(r"\\?\C:\Zhishu\data")) == r"C:\Zhishu\data"
    assert _display_path(Path(r"\\?\UNC\server\share\Zhishu")) == (
        r"\\?\UNC\server\share\Zhishu"
    )


def test_runtime_overview_separates_actionable_vector_work(test_settings, tmp_path):
        with TestClient(create_app(test_settings)) as client:
            system = client.app.state.system
            system.settings.embedding_scope = "all_formal"
            source = tmp_path / "formal.md"
        source.write_text("正式资料", encoding="utf-8")
        imported = system.ingestion.import_file(source, domain="work", privacy="private")
        with system.database.connect() as connection:
            chunk_id = connection.execute(
                "SELECT id FROM chunks WHERE source_id=? LIMIT 1", (imported["source_id"],)
            ).fetchone()["id"]
            now = datetime.now(UTC).isoformat()
            connection.execute(
                """INSERT INTO index_outbox(event_key,operation,entity_type,entity_id,status,
                attempts,available_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (uuid4().hex, "upsert", "chunk", chunk_id, "pending", 0, now, now, now),
            )
            connection.execute(
                """INSERT INTO index_outbox(event_key,operation,entity_type,entity_id,status,
                attempts,available_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    uuid4().hex,
                    "reconcile",
                    "source",
                    imported["source_id"],
                    "pending",
                    0,
                    now,
                    now,
                    now,
                ),
            )
            connection.commit()

        queues = client.get("/api/runtime/overview").json()["data"]["queues"]
        assert queues["index_outbox_actionable"]["pending"] >= 1
        assert queues["index_outbox_background"]["pending"] >= 1

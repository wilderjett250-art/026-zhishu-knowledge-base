import json
import time

from fastapi.testclient import TestClient

from pkas.api import create_app


def test_flow_handles_warnings_conflicts_and_missing_evidence(tmp_path):
    from pkas.search_monitor import _recent, track

    def call(results, quotes, status="quoted", scope="scoped", vector="empty"):
        track(tmp_path, "search_knowledge", "warning", {"retrieval": {
            "results": results,
            "health": {"workspace_state": scope, "vector_state": vector},
            "scopes": ["files"], "parameters": {"query": "unlogged-secret"},
            "grounding": {"status": status, "evidence": quotes},
        }}, 0.034)

    call([], [], scope="no_index", vector="no_index")
    call([], [], vector="failed")
    call([1], [])
    call([1], [1], "conflict", vector="found")
    call([1], [1], vector="found")
    track(tmp_path, "search_knowledge", "error", None, 0.01)
    track(tmp_path, "search_knowledge", "success", {"data": [1]}, 0.01)
    flow = {}
    rows, _ = _recent(tmp_path, 7, flow=flow)
    assert rows[0]["warning"] == 5
    assert flow["candidate"] == 3
    assert flow["quoted"] == 2
    assert flow["conflict"] == flow["no_index"] == flow["no_result"] == flow["no_quote"] == 1
    assert flow["vector_failed"] == 1
    assert flow["vector_found"] == 2
    assert flow["measured"] == 5
    assert b"unlogged-secret" not in (tmp_path / "runtime/retrieval.sqlite").read_bytes()


def seed(system):
    note = system.ingestion.import_text(
        text="私有台架 ZXQ9527 额定容量 32 升。", title="台架",
        original_uri="memory://fixture", source_type="manual-note", domain="work",
        privacy="private",
    )
    for query, restricted in [("ZXQ9527", False), ("NO-MATCH-977", False), ("secret", True)]:
        system.rag.create_case(
            query=query, expected_source_ids=[note["source_id"]], domain="work",
            include_restricted=restricted, tags=[], review_status="draft",
        )


def test_snapshots_and_counters_are_independent(test_settings):
    from pkas.run_diagnostics import write_run_receipt
    from pkas.usage_metrics import UsageMetrics

    root = test_settings.data_root
    with TestClient(create_app(test_settings)) as client:
        write_run_receipt(root, kind="scheduled-sync", status="completed", issues=[],
                          counts={"weflow_imported_messages": 3, "selected_roots": 4})
        meter = UsageMetrics(root)
        meter.record("mcp", "read_document", "success", 0.1)
        meter.record("api", "read", "error", 0.3)
        for _ in range(2):
            report = client.get("/api/runtime/retrieval").json()["data"]
            assert report["snapshots"]["scheduled-sync"]["counts"]["selected_roots"] == 4
            assert report["activity"] == {"mcp": 1, "api": 1}
            assert report["flow"]["measured"] == 0


def test_replay_is_local_and_excludes_restricted(knowledge_system):
    from pkas.eval_replay import replay

    seed(knowledge_system)
    result = replay(knowledge_system.settings.database_path)
    assert result["total"] == result["done"] == 2
    assert result["gold"] == result["errors"] == 0
    assert result["excluded"] == result["hits"] == result["supported"] == 1
    assert result["empty"] == 1
    assert result["mrr"] == result["recall"] == 0.5
    assert "ZXQ9527" not in json.dumps(result)
    assert not (knowledge_system.settings.data_root / "runtime" / "retrieval.sqlite").exists()
    with knowledge_system.database.connect() as db:
        assert not db.execute("SELECT 1 FROM rag_eval_runs").fetchone()


def test_replay_private_and_progress(test_settings):
    url = "/api/runtime/retrieval/replay"
    with TestClient(create_app(test_settings)) as client:
        seed(client.app.state.system)
        assert client.post(url, headers={"sec-fetch-site": "cross-site"}).status_code == 403
        assert client.get(url).json()["data"]["state"] == "idle"
        assert client.post(url).status_code == 200
        for _ in range(100):
            report = client.get(url).json()["data"]
            if report["state"] != "running":
                break
            time.sleep(0.03)
        assert report["state"] == "complete"
        assert report["hits"] == 1
        assert "ZXQ9527" not in json.dumps(report)


def test_workspace_scope_is_literal_and_explains_missing_index(knowledge_system, tmp_path):
    system = knowledge_system
    system.ingestion.import_text(
        text="ZXQ9572", title="台架", source_type="manual-note", domain="work", privacy="private",
        original_uri=str(tmp_path / "vaultA1" / "note.md"),
    )
    for name in ("vault_1", "vault%1"):
        res = system.retrieval.search("ZXQ9572", workspace_path=str(tmp_path / name))
        assert res.results == []
        assert res.health.workspace_state == "no_index"
    assert system.retrieval.search(
        "ZXQ9572", workspace_path=str(tmp_path / "vaultA1")
    ).health.workspace_state == "scoped"

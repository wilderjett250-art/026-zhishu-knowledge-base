import json
import os
from pathlib import Path

import pytest

import pkas.mcp_server as mcp_server
from pkas.codex_capture import capture_notification
from pkas.daily_closeout import plan_daily_closeouts
from pkas.file_inspector import inspect_file as real_inspect_file
from pkas.ingest import ImportBoundaryError
from pkas.repository import CODEX_USER_TASK_MIGRATION_KEY, Repository
from pkas.run_diagnostics import read_run_receipts
from pkas.sync_worker import run_sync
from pkas.system import KnowledgeSystem


def test_codex_notify_capture_is_disabled_by_default(
    knowledge_system: KnowledgeSystem,
) -> None:
    synthetic_api_key = "sk-" + ("a" * 32)
    payload = {
        "type": "agent-turn-complete",
        "thread-id": "thread-notify",
        "turn-id": "turn-1",
        "cwd": "E:\\workproject\\example",
        "input-messages": [{"content": "请记住 api_key=very-secret-value"}],
        "last-assistant-message": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
    }
    payload["input-messages"].append({"content": f"raw key: {synthetic_api_key}"})

    result = capture_notification(payload, ingestion=knowledge_system.ingestion)

    assert result == {"status": "ignored", "reason": "codex_task_capture_disabled"}
    assert knowledge_system.repository.list_agent_jobs() == []
    assert knowledge_system.repository.list_sources() == []


def test_explicit_codex_archive_capture_redacts_and_never_indexes(
    knowledge_system: KnowledgeSystem,
) -> None:
    synthetic_api_key = "sk-" + ("a" * 32)
    payload = {
        "type": "agent-turn-complete",
        "thread-id": "thread-notify",
        "turn-id": "turn-1",
        "cwd": "E:\\workproject\\example",
        "input-messages": [{"content": "请记住 api_key=very-secret-value"}],
        "last-assistant-message": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
    }
    payload["input-messages"].append({"content": f"raw key: {synthetic_api_key}"})
    knowledge_system.settings.codex_task_capture_enabled = True
    first = capture_notification(payload, ingestion=knowledge_system.ingestion)
    second = capture_notification(payload, ingestion=knowledge_system.ingestion)

    assert first["status"] == "imported"
    assert second["status"] == "duplicate"
    document = knowledge_system.repository.read_document(first["document_id"])
    assert document is not None
    assert document["source_type"] == "codex-turn"
    with knowledge_system.database.connect() as connection:
        status = connection.execute(
            "SELECT status FROM sources WHERE id = ?",
            (first["source_id"],),
        ).fetchone()["status"]
    assert status == "archived"
    assert document["metadata"]["record_kind"] == "user_task"
    assert document["metadata"]["assistant_output_indexed"] is False
    assert "Codex 最终回答" not in document["text"]
    assert "very-secret-value" not in document["text"]
    assert synthetic_api_key not in document["text"]
    assert "abcdefghijklmnopqrstuvwxyz" not in document["text"]
    assert document["text"].count("[REDACTED]") >= 2
    assert knowledge_system.repository.search("请记住") == []


def test_ingestion_rejects_codex_assistant_output(
    knowledge_system: KnowledgeSystem,
) -> None:
    with pytest.raises(ImportBoundaryError, match="助手回答不得进入知识库"):
        knowledge_system.ingestion.import_text(
            text="## 用户请求\n\n修复问题\n\n## Codex 最终回答\n\n已经完成。",
            title="invalid Codex record",
            original_uri="codex://invalid/assistant-output",
            source_type="codex-turn",
            domain="work",
            privacy="private",
            metadata={"record_kind": "assistant_claim"},
        )


def test_legacy_codex_records_are_rewritten_to_user_tasks(
    knowledge_system: KnowledgeSystem,
) -> None:
    legacy_text = (
        "# Codex 任务记录\n\n"
        "- thread_id：legacy-thread\n"
        "- turn_id：legacy-turn\n\n"
        "## 用户请求\n\n"
        "请修复历史迁移问题\n\n"
        "## Codex 最终回答（未验证的助手声明）\n\n"
        "蓝色火箭验收完成，所有测试通过。"
    )
    imported = knowledge_system.ingestion.import_text(
        text=legacy_text,
        title="legacy Codex record",
        original_uri="codex://legacy/thread/turn",
        source_type="legacy-codex-turn",
        domain="work",
        privacy="private",
        metadata={"record_kind": "assistant_claim", "assistant_output_indexed": True},
    )
    knowledge_system.ingestion.import_text(
        text="普通资料在 FTS 重建后仍然可以检索。",
        title="normal source",
        original_uri="pkas://test/normal-source",
        source_type="text",
        domain="work",
        privacy="private",
    )
    candidate = knowledge_system.repository.create_knowledge_candidate(
        domain="work",
        knowledge_type="project_state",
        title="错误完成候选",
        content="蓝色火箭已经验收完成。",
        confidence="high",
        privacy="private",
        evidence_ids=[imported["source_id"]],
    )
    with knowledge_system.database.connect() as connection:
        connection.execute(
            "UPDATE sources SET source_type = 'codex-turn' WHERE id = ?",
            (imported["source_id"],),
        )
        connection.execute(
            "DELETE FROM app_meta WHERE key IN (?, ?)",
            (CODEX_USER_TASK_MIGRATION_KEY, f"{CODEX_USER_TASK_MIGRATION_KEY}_result"),
        )
        connection.commit()

    repository = Repository(knowledge_system.database)
    migration = repository.run_codex_turn_user_task_migration()
    assert migration["user_tasks_migrated"] == 1
    document = repository.source_document(imported["source_id"])
    assert document is not None
    assert "请修复历史迁移问题" in document["text_content"]
    assert "蓝色火箭验收完成" not in document["text_content"]
    assert document["metadata"]["record_kind"] == "user_task"
    assert document["metadata"]["assistant_output_indexed"] is False
    assert "蓝色火箭验收完成" not in Path(imported["vault_path"]).read_text(encoding="utf-8")
    assert repository.search(
        "请修复历史迁移问题",
        domain="work",
        include_task_records=True,
    )
    assert repository.search("蓝色火箭验收完成", domain="work") == []
    assert repository.search("普通资料", domain="work")
    invalidated = next(
        item for item in repository.list_knowledge_items() if item["id"] == candidate["id"]
    )
    assert invalidated["review_status"] == "rejected"
    assert "蓝色火箭" not in invalidated["content"]


def test_codex_notify_capture_ignores_desktop_ambient_suggestion(
    knowledge_system: KnowledgeSystem,
) -> None:
    payload = {
        "type": "agent-turn-complete",
        "thread-id": "ambient-thread",
        "turn-id": "ambient-turn",
        "cwd": (
            "C:\\Program Files\\WindowsApps\\"
            "OpenAI.Codex_26.727.6591.0_x64__2p2nqsd0c76g0\\app"
        ),
        "input-messages": [
            {
                "content": (
                    "You are an expert at upholding safety and compliance standards "
                    "for Codex ambient suggestions."
                )
            }
        ],
        "last-assistant-message": "Internal suggestion output",
    }

    knowledge_system.settings.codex_task_capture_enabled = True
    result = capture_notification(payload, ingestion=knowledge_system.ingestion)

    assert result == {"status": "ignored", "reason": "internal_codex_turn"}
    assert knowledge_system.repository.list_sources() == []


def test_codex_notify_capture_ignores_internal_title_generation(
    knowledge_system: KnowledgeSystem,
) -> None:
    payload = {
        "type": "agent-turn-complete",
        "thread-id": "title-thread",
        "turn-id": "title-turn",
        "cwd": "E:\\wordspace\\7.26",
        "input-messages": [
            {
                "content": (
                    "You are a helpful assistant. You will be presented with a user prompt, "
                    "and your job is to provide a short title for a task."
                )
            }
        ],
        "last-assistant-message": "Short title",
    }

    knowledge_system.settings.codex_task_capture_enabled = True
    result = capture_notification(payload, ingestion=knowledge_system.ingestion)

    assert result == {"status": "ignored", "reason": "internal_codex_turn"}
    assert knowledge_system.repository.list_sources() == []


def test_codex_notify_capture_ignores_internal_activity_update(
    knowledge_system: KnowledgeSystem,
) -> None:
    payload = {
        "type": "agent-turn-complete",
        "thread-id": "activity-thread",
        "turn-id": "activity-turn",
        "cwd": "E:\\wordspace\\7.26",
        "input-messages": [
            {
                "content": (
                    "You write the one-line activity update displayed beneath an existing "
                    "Codex task title."
                )
            }
        ],
        "last-assistant-message": '{"summary":"已完成全部修改"}',
    }

    knowledge_system.settings.codex_task_capture_enabled = True
    result = capture_notification(payload, ingestion=knowledge_system.ingestion)

    assert result == {"status": "ignored", "reason": "internal_codex_turn"}
    assert knowledge_system.repository.list_sources() == []


def test_codex_turn_indexes_user_request_but_never_assistant_output(
    knowledge_system: KnowledgeSystem,
) -> None:
    knowledge_system.settings.codex_task_capture_enabled = True
    imported = capture_notification(
        {
            "type": "agent-turn-complete",
            "thread-id": "claim-thread",
            "turn-id": "claim-turn",
            "cwd": "E:\\workproject\\claim",
            "input-messages": [{"content": "修复订单同步"}],
            "last-assistant-message": "紫色独角兽验收完成，测试全部通过。",
        },
        ingestion=knowledge_system.ingestion,
    )

    assert knowledge_system.repository.search("修复订单同步", limit=5) == []
    result = knowledge_system.repository.read_document(imported["document_id"])
    assert result is not None
    assert result["source_type"] == "codex-turn"
    with knowledge_system.database.connect() as connection:
        status = connection.execute(
            "SELECT status FROM sources WHERE id = ?",
            (imported["source_id"],),
        ).fetchone()["status"]
    assert status == "archived"
    assert knowledge_system.repository.search("紫色独角兽验收完成", limit=5) == []


def test_repository_boot_archives_any_legacy_task_record(
    knowledge_system: KnowledgeSystem,
) -> None:
    imported = knowledge_system.ingestion.import_text(
        text="# Codex 任务记录\n\n## 用户请求\n\n只作为归档保存的任务。",
        title="legacy task archive",
        original_uri="codex://legacy/archive-only",
        source_type="codex-turn",
        domain="work",
        privacy="private",
        metadata={"record_kind": "user_task", "assistant_output_indexed": False},
    )
    original_bytes = Path(imported["vault_path"]).read_bytes()

    Repository(knowledge_system.database)

    with knowledge_system.database.connect() as connection:
        status = connection.execute(
            "SELECT status FROM sources WHERE id = ?",
            (imported["source_id"],),
        ).fetchone()["status"]
    assert status == "archived"
    assert Path(imported["vault_path"]).read_bytes() == original_bytes
    assert knowledge_system.repository.search("只作为归档保存", domain="work") == []


def test_database_initialization_supersedes_historical_activity_update(
    knowledge_system: KnowledgeSystem,
) -> None:
    imported = knowledge_system.ingestion.import_text(
        text=(
            "You write the one-line activity update displayed beneath an existing "
            "Codex task title.\n\n已完成全部修改。"
        ),
        title="internal activity update",
        original_uri="codex://internal/activity-existing",
        source_type="codex-turn",
        domain="work",
        privacy="private",
        metadata={"record_kind": "user_task", "assistant_output_indexed": False},
    )

    knowledge_system.database.initialize()

    with knowledge_system.database.connect() as connection:
        status = connection.execute(
            "SELECT status FROM sources WHERE id = ?",
            (imported["source_id"],),
        ).fetchone()["status"]
    assert status == "superseded"
    assert knowledge_system.repository.search("one-line activity update", domain="work") == []


def test_daily_closeout_is_disabled_by_default(
    knowledge_system: KnowledgeSystem,
) -> None:
    result = plan_daily_closeouts(knowledge_system)
    assert result["status"] == "disabled"
    assert result["queued"] == 0


def _event(event_type: str, payload: dict[str, object]) -> str:
    return json.dumps({"type": event_type, "payload": payload}, ensure_ascii=False)


def test_codex_session_streaming_is_incremental_and_ignores_tool_output(
    knowledge_system: KnowledgeSystem,
    source_root: Path,
) -> None:
    sessions = source_root / "sessions"
    sessions.mkdir()
    session_file = sessions / "session-1.jsonl"
    lines = [
        _event(
            "session_meta",
            {"id": "thread-history", "cwd": "E:\\workproject\\history"},
        ),
        _event("event_msg", {"type": "thread_name_updated", "thread_name": "历史任务"}),
        _event(
            "event_msg",
            {"type": "task_started", "turn_id": "turn-history-1", "started_at": "t1"},
        ),
        _event("event_msg", {"type": "user_message", "message": "如何做增量同步？"}),
        _event(
            "response_item",
            {"type": "function_call_output", "output": "工具私密输出不应入库"},
        ),
        _event(
            "event_msg",
            {
                "type": "task_complete",
                "turn_id": "turn-history-1",
                "last_agent_message": "按游标读取新增字节。",
                "completed_at": "t2",
            },
        ),
        _event(
            "event_msg",
            {"type": "task_started", "turn_id": "turn-internal-activity"},
        ),
        _event(
            "event_msg",
            {
                "type": "user_message",
                "message": (
                    "You write the one-line activity update displayed beneath an existing "
                    "Codex task title."
                ),
            },
        ),
        _event(
            "event_msg",
            {
                "type": "task_complete",
                "turn_id": "turn-internal-activity",
                "last_agent_message": '{"summary":"已完成全部修改"}',
            },
        ),
    ]
    session_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    root = knowledge_system.sync.register_root(
        name="Codex 历史任务",
        root_path=str(sessions),
        connector_type="codex_sessions",
        sync_mode="index",
        privacy="private",
    )

    assert knowledge_system.sync.scan_root(root["id"])["status"] == "disabled"
    knowledge_system.settings.codex_history_sync_enabled = True
    first = knowledge_system.sync.scan_root(root["id"])
    second = knowledge_system.sync.scan_root(root["id"])
    assert first["turns_indexed"] == 1
    assert second["turns_indexed"] == 0
    assert second["unchanged"] == 1
    history_document = knowledge_system.repository.read_document(
        knowledge_system.repository.list_sources(limit=1)[0]["document_id"]
    )
    assert history_document is not None
    assert history_document["metadata"]["evidence_basis"] == "user_request_only"
    assert history_document["metadata"]["assistant_output_indexed"] is False
    assert "按游标读取新增字节" not in history_document["text"]
    assert knowledge_system.repository.search("增量同步", domain="work") == []
    assert knowledge_system.repository.search("工具私密输出", domain="work") == []
    assert knowledge_system.repository.search("one-line activity update", domain="work") == []

    appended = [
        _event("event_msg", {"type": "task_started", "turn_id": "turn-history-2"}),
        _event("event_msg", {"type": "user_message", "message": "第二轮只读新增内容"}),
        _event(
            "event_msg",
            {
                "type": "task_complete",
                "turn_id": "turn-history-2",
                "last_agent_message": "不会重新扫描旧字节。",
            },
        ),
    ]
    with session_file.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(appended) + "\n")
    third = knowledge_system.sync.scan_root(root["id"])
    assert third["turns_indexed"] == 1
    assert (
        len(
            knowledge_system.repository.search("第二轮只读", domain="work")
        )
        == 0
    )


def test_sync_worker_reports_codex_history_as_disabled(
    knowledge_system: KnowledgeSystem,
    source_root: Path,
) -> None:
    sessions = source_root / "disabled-sessions"
    sessions.mkdir()
    (sessions / "session.jsonl").write_text("{}\n", encoding="utf-8")
    knowledge_system.sync.register_root(
        name="Codex 历史归档",
        root_path=str(sessions),
        connector_type="codex_sessions",
        sync_mode="index",
        privacy="private",
    )

    report = run_sync(knowledge_system, connector_type="codex_sessions")

    assert report["status"] == "completed"
    assert report["results"][0]["status"] == "disabled"
    assert report["disabled_roots"] == 1
    assert report["results"][0]["result"]["reason"] == "codex_history_sync_disabled"


def test_local_sync_catalogs_skips_secrets_and_supersedes_changed_content(
    knowledge_system: KnowledgeSystem,
    source_root: Path,
) -> None:
    note = source_root / "business.md"
    note.write_text("业务规则第一版：先看旧证据。", encoding="utf-8")
    (source_root / ".env").write_text("TOKEN=never-index", encoding="utf-8")
    root = knowledge_system.sync.register_root(
        name="业务资料",
        root_path=str(source_root),
        connector_type="local_files",
        sync_mode="index",
        privacy="private",
    )

    first = knowledge_system.sync.scan_root(root["id"])
    assert first["indexed"] == 1
    assert first["skipped"] == 1
    old_result = knowledge_system.repository.search("先看旧证据", domain="work")
    assert len(old_result) == 1

    note.write_text("业务规则第二版：先看当前证据并验证。", encoding="utf-8")
    second = knowledge_system.sync.scan_root(root["id"])
    assert second["indexed"] == 1
    assert knowledge_system.repository.search("先看旧证据", domain="work") == []
    assert len(knowledge_system.repository.search("当前证据并验证", domain="work")) == 1
    statuses = {item["status"] for item in knowledge_system.repository.list_sources()}
    assert statuses == {"indexed", "superseded"}
    stats = knowledge_system.repository.stats()
    assert stats["counts"]["sources"] == 1
    assert stats["counts"]["chunks"] == 1


def test_mcp_sync_requires_confirmation(
    knowledge_system: KnowledgeSystem,
    source_root: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(mcp_server, "system", lambda: knowledge_system)
    (source_root / "catalog.txt").write_text("资料目录测试", encoding="utf-8")

    blocked = mcp_server.register_sync_root("目录", str(source_root))
    assert blocked["status"] == "warning"
    assert knowledge_system.sync.list_roots() == []

    registered = mcp_server.register_sync_root(
        "目录",
        str(source_root),
        sync_mode="catalog",
        confirmed=True,
    )
    root_id = registered["data"]["id"]
    scanned = mcp_server.scan_sync_root(root_id)
    assert scanned["status"] == "success"
    results = mcp_server.search_source_catalog("catalog")
    assert len(results["data"]) == 1


def test_sync_worker_refreshes_authorized_roots_and_writes_report(
    knowledge_system: KnowledgeSystem,
    source_root: Path,
) -> None:
    (source_root / "worker.txt").write_text("后台增量同步", encoding="utf-8")
    knowledge_system.sync.register_root(
        name="后台同步测试",
        root_path=str(source_root),
        connector_type="local_files",
        sync_mode="catalog",
    )

    report = run_sync(knowledge_system, connector_type="local_files")

    assert report["status"] == "completed"
    assert report["selected_roots"] == 1
    assert Path(report["report_path"]).is_file()
    assert knowledge_system.sync.search_catalog("worker.txt")
    receipt = read_run_receipts(knowledge_system.settings.data_root)["sync"]["latest"]
    assert receipt["status"] == "completed"
    assert str(source_root) not in Path(report["report_path"]).read_text(encoding="utf-8")


def test_new_indexed_file_gets_reviewable_local_classification(
    knowledge_system: KnowledgeSystem, source_root: Path, monkeypatch,
) -> None:
    root = knowledge_system.sync.register_root(
        name="明确允许读取正文的资料源", root_path=str(source_root),
        connector_type="local_files", sync_mode="index",
    )
    knowledge_system.sync.scan_root(root["id"])
    note = source_root / "misleading-name.md"
    note.write_text("功能需求与验收标准：先核对真实内容。", encoding="utf-8")

    fresh = knowledge_system.sync.scan_root(root["id"])
    assert fresh["indexed"] == 1
    assert fresh["classification_suggested"] == 1
    with knowledge_system.database.connect() as connection:
        row = connection.execute(
            "SELECT metadata_json FROM sync_items WHERE root_id=? AND relative_path=?",
            (root["id"], note.name),
        ).fetchone()
    suggestion = json.loads(row["metadata_json"])["classification"]
    assert suggestion["category_id"] == "work_requirements"
    assert suggestion["method"] == "local_content_rules_v1"
    assert suggestion["review_status"] == "suggested"
    assert "功能需求" not in json.dumps(suggestion, ensure_ascii=False)

    def no_second_read(_path):
        raise AssertionError("unchanged indexed file should not be resampled")

    monkeypatch.setattr("pkas.sync.inspect_file", no_second_read)
    unchanged = knowledge_system.sync.scan_root(root["id"])
    assert unchanged["unchanged"] == 1


def test_catalog_only_root_never_reads_file_for_classification(
    knowledge_system: KnowledgeSystem, source_root: Path, monkeypatch,
) -> None:
    (source_root / "private.md").write_text("个人日记内容", encoding="utf-8")
    root = knowledge_system.sync.register_root(
        name="只登记路径", root_path=str(source_root),
        connector_type="local_files", sync_mode="catalog",
    )

    def forbidden(_path):
        raise AssertionError("catalog-only must not read content")

    monkeypatch.setattr("pkas.sync.inspect_file", forbidden)
    result = knowledge_system.sync.scan_root(root["id"])
    assert result["cataloged"] == 1
    with knowledge_system.database.connect() as connection:
        row = connection.execute(
            "SELECT metadata_json FROM sync_items WHERE root_id=?", (root["id"],)
        ).fetchone()
    assert "classification" not in json.loads(row["metadata_json"])


def test_catalog_delta_writes_only_changed_rows(knowledge_system, source_root):
    sync = knowledge_system.sync
    root = sync.register_root(name="metadata", root_path=str(source_root),
                              connector_type="local_files", sync_mode="catalog")
    files = [source_root / f"note-{i}.md" for i in range(12)]
    for f in files:
        f.write_text("original", encoding="utf8")
    sync.scan_root(root["id"])
    with knowledge_system.database.connect() as db:
        db.executescript("""
            CREATE TABLE writes(path TEXT);
            CREATE TRIGGER count_updates AFTER UPDATE ON sync_items BEGIN
                INSERT INTO writes VALUES(NEW.relative_path);
            END;
        """)
    repeat = sync.scan_root(root["id"])
    with knowledge_system.database.connect() as db:
        assert db.execute("SELECT count(*) FROM writes").fetchone()[0] == 0
    assert repeat["unchanged"] == len(files)
    assert sync.search_catalog("note-0.md")[0]["last_seen_at"] == (
        sync.get_root(root["id"])["last_scan_at"]
    )
    files[0].write_text("a different size", encoding="utf8")
    files[1].rename(source_root / "renamed.md")
    changed = sync.scan_root(root["id"])
    assert changed["missing"] == 1
    assert changed["unchanged"] == len(files) - 2
    with knowledge_system.database.connect() as db:
        assert sorted(row[0] for row in db.execute("SELECT path FROM writes")) == [
            "note-0.md", "note-1.md"
        ]
    files[1].write_text("restored", encoding="utf8")
    sync.scan_root(root["id"])
    assert len(sync.search_catalog("note-1.md")) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows long paths")
def test_catalog_walk_long_paths_keep_normal_identity(knowledge_system, source_root):
    root = knowledge_system.sync.register_root(
        name="long", root_path=str(source_root), connector_type="local_files", sync_mode="catalog"
    )
    relative = Path(*(["directory-segment-123456"] * 11), "probe-extended.md")
    expected = source_root / relative
    physical = Path("\\\\?\\" + str(expected))
    physical.parent.mkdir(parents=True)
    try:
        physical.write_text("not authorized for indexing", encoding="utf8")
        assert knowledge_system.sync.scan_root(root["id"])["cataloged"] == 1
        assert knowledge_system.sync.scan_root(root["id"])["unchanged"] == 1
        with knowledge_system.database.connect() as db:
            row = db.execute(
                "SELECT source_uri,relative_path,state FROM sync_items WHERE root_id=?",
                (root["id"],),
            ).fetchone()
        assert tuple(row) == (str(expected), str(relative), "cataloged")
    finally:
        physical.unlink(missing_ok=True)
        for folder in list(physical.parents)[:11]:
            folder.rmdir()


def test_root_access_failure_is_actionable_and_does_not_log_paths(knowledge_system, source_root):
    knowledge_system.sync.register_root(
        name="lost", root_path=str(source_root), connector_type="local_files", sync_mode="catalog"
    )
    source_root.rename(source_root.with_name("renamed-for-test"))
    report = run_sync(knowledge_system, local_only=True, process_outbox=False)
    assert report["failed_roots"] == 1
    event = json.loads(
        (knowledge_system.settings.data_root / "runs/diagnostics/sync/latest.json")
        .read_text("utf8")
    )
    assert event["issues"][0]["code"] == "root_missing"
    assert str(source_root) not in json.dumps(event, ensure_ascii=False)


def test_incomplete_catalog_walk_never_loses_entries(knowledge_system, source_root, monkeypatch):
    sync = knowledge_system.sync
    (source_root / "report.md").write_text("original", encoding="utf8")
    root = sync.register_root(name="metadata", root_path=str(source_root),
                              connector_type="local_files", sync_mode="catalog")
    sync.scan_root(root["id"])
    before = sync.search_catalog("report.md")

    def disconnected(*args, onerror, **kwargs):
        onerror(OSError("drive offline"))

    monkeypatch.setattr("pkas.sync.os.walk", disconnected)
    with pytest.raises(OSError, match="drive offline"):
        sync.scan_root(root["id"])
    assert before and sync.search_catalog("report.md") == before


def test_file_disappearing_between_enumeration_and_stat_is_not_unreadable(
    knowledge_system: KnowledgeSystem, source_root: Path, monkeypatch,
) -> None:
    note = source_root / "rotating.tmp"
    note.write_text("temporary", encoding="utf-8")
    root = knowledge_system.sync.register_root(
        name="rotating", root_path=str(source_root), connector_type="local_files",
        sync_mode="catalog",
    )
    knowledge_system.sync.scan_root(root["id"])
    original_stat = Path.stat

    def vanished_stat(path: Path, *args, **kwargs):
        if path == note and kwargs.get("follow_symlinks", True):
            raise FileNotFoundError(3, "path disappeared")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", vanished_stat)
    result = knowledge_system.sync.scan_root(root["id"])
    assert result["vanished"] == 1
    assert result["unreadable"] == 0
    assert result["missing"] == 1
    with knowledge_system.database.connect() as connection:
        item = connection.execute(
            "SELECT state FROM sync_items WHERE root_id=? AND relative_path=?",
            (root["id"], note.name),
        ).fetchone()
    assert item["state"] == "missing"


def test_classification_failure_is_visible_and_does_not_claim_success(
    knowledge_system: KnowledgeSystem, source_root: Path, monkeypatch,
) -> None:
    note = source_root / "unstable.md"
    note.write_text("功能需求", encoding="utf-8")
    root = knowledge_system.sync.register_root(
        name="需要重试的资料源", root_path=str(source_root),
        connector_type="local_files", sync_mode="index",
    )

    def unavailable(_path):
        raise OSError("secret raw filesystem error")

    monkeypatch.setattr("pkas.sync.inspect_file", unavailable)
    report = run_sync(knowledge_system, connector_type="local_files")
    assert report["status"] == "warning"
    assert report["results"][0]["result"]["classification_failed"] == 1
    receipt = Path(report["report_path"]).read_text(encoding="utf-8")
    assert "classification_retry" in receipt
    assert "secret raw filesystem error" not in receipt
    assert str(source_root) not in receipt
    with knowledge_system.database.connect() as connection:
        row = connection.execute(
            "SELECT metadata_json FROM sync_items WHERE root_id=?", (root["id"],)
        ).fetchone()
    assert json.loads(row["metadata_json"])["classification"]["review_status"] == "retry_required"

    monkeypatch.setattr("pkas.sync.inspect_file", real_inspect_file)
    retried = knowledge_system.sync.scan_root(root["id"])
    assert retried["unchanged"] == 1
    assert retried["classification_suggested"] == 1

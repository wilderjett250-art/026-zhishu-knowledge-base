import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from pkas.scheduled_sync_worker import _authorized_provider
from pkas.weflow_daily import authorize_daily_import, run_daily_import

START = 1_790_000_000_000
CURRENT = START + 50_000
PROJECT = Path(__file__).resolve().parents[1]


def _xlsx(path: Path, *, text: str, clock: str, tool: str = "Weport", sid="filehelper") -> None:
    book = Workbook()
    sheet = book.active
    sheet.append(["微信聊天记录"])
    sheet.append(["导出工具", tool])
    sheet.append(["昵称", "测试会话", "微信ID", sid])
    sheet.append(["序号", "时间", "发送者昵称", "发送者微信ID", "发送者身份", "消息类型", "内容"])
    sheet.append([1, clock, "我", "synthetic-owner", "我", "文本消息", text])
    book.save(path)
    book.close()


def _row(path: Path, at: int) -> dict:
    return {"format": "xlsx", "outputPath": str(path), "exportTime": at, "messageCount": 1}


def _native_row(path: Path, at: int, hint: int = 0) -> dict:
    # Weport 1.3.3 passes effectiveOptions.format and a session-wide count hint.
    return _row(path, at) | {"format": "excel", "messageCount": hint}


def _write(ledger: Path, payload: dict) -> None:
    ledger.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def inbox(knowledge_system, tmp_path, monkeypatch):
    monkeypatch.setattr("pkas.weflow_daily._now_ms", lambda: CURRENT)
    root = tmp_path / "weport-exports"
    root.mkdir()
    profile = tmp_path / "profile"
    profile.mkdir()
    ledger = profile / "weflow-export-records.json"
    _write(ledger, {})
    state_path = knowledge_system.settings.data_root / "config" / "weflow-daily-import.json"
    return root, ledger, state_path


def _authorize(knowledge_system, inbox, *sessions):
    root, ledger, _ = inbox
    return authorize_daily_import(
        knowledge_system, records_path=str(ledger), authorized_at_ms=START,
        weport_export_root=str(root), weport_account="synthetic-owner",
        weport_sessions=list(sessions or ("filehelper",)),
    )


def _authorize_manifest(system, root, session="filehelper", account="synthetic-owner"):
    return authorize_daily_import(
        system, records_path=str(root / "export-manifest.json"), authorized_at_ms=START,
        weport_export_root=str(root), weport_account=account, weport_sessions=[session],
    )


def _batch(root, *, receipt_ms=START + 100, sid="filehelper", override=None):
    book = root / "one.xlsx"
    stamp = START // 1000 - 20
    clock = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
    _xlsx(book, text="synthetic text", clock=clock, sid=sid)
    unit = {
        "sessionId": "filehelper", "artifact": book.name, "bytes": book.stat().st_size,
        "sha256": hashlib.sha256(book.read_bytes()).hexdigest(),
    }
    _write(root / "export-manifest.json", {
        "v": 1, "generator": "weport-export", "taskId": "test", "format": "excel",
        "unitCount": 1, "units": [unit],
    })
    row = unit | {
        "v": 1, "taskId": "test", "outputRoot": str(root), "outputPath": str(book),
        "at": receipt_ms, "artifact": "excel#test#1", "messageCount": 1,
        "chunkStart": stamp - 30, "chunkEnd": stamp + 1,
    } | (override or {})
    (root / ".weport-export-ledger.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    return book


def test_native_manifest_uses_actual_rows_and_cursor(knowledge_system, inbox):
    root, _, state = inbox
    _authorize_manifest(knowledge_system, root)
    before = state.read_bytes()
    assert run_daily_import(knowledge_system)["error_code"] == "weport_waiting_for_export"
    _batch(root, receipt_ms=START)
    assert run_daily_import(knowledge_system)["error_code"] == "weport_waiting_for_export"
    assert state.read_bytes() == before
    _batch(root)
    assert run_daily_import(knowledge_system)["imported_messages"] == 1
    assert run_daily_import(knowledge_system)["error_code"] == "weport_waiting_for_export"
    _batch(root, receipt_ms=START + 200)
    result = run_daily_import(knowledge_system)
    assert result["imported_messages"] == 0 and result["duplicate_messages"] == 1
    search = knowledge_system.customers.search_messages
    assert not search("synthetic", include_candidates=True)
    assert len(search("synthetic", include_candidates=True, include_restricted=True)) == 1


@pytest.mark.parametrize("fault", [
    "owner", "changed", "session", "journal", "path", "hash", "count", "time",
    "receipt", "missing", "multisession", "escape", "duplicate",
])
def test_invalid_directory_receipt_has_no_effect(knowledge_system, inbox, fault):
    root, _, state = inbox
    _authorize_manifest(
        knowledge_system, root, account="other" if fault == "owner" else "synthetic-owner"
    )
    before = state.read_bytes()
    override = {
        "journal": {"taskId": "wrong"}, "path": {"outputPath": str(root.parent / "one.xlsx")},
        "hash": {"sha256": "a" * 64}, "count": {"messageCount": 2},
        "time": {"chunkEnd": START // 1000 - 22}, "receipt": {"at": CURRENT + 1},
    }.get(fault)
    book = _batch(root, sid="other" if fault == "session" else "filehelper", override=override)
    journal = root / ".weport-export-ledger.jsonl"
    manifest = root / "export-manifest.json"
    if fault == "changed":
        content = book.read_bytes()
        book.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
    if fault == "missing":
        journal.unlink()
    if fault == "duplicate":
        journal.write_bytes(journal.read_bytes() * 2)
    if fault in ("escape", "multisession"):
        data = json.loads(manifest.read_bytes())
        if fault == "escape":
            data["units"][0]["artifact"] = "../one.xlsx"
        else:
            data["units"].append(data["units"][0] | {"sessionId": "other"})
            data["unitCount"] = 2
        _write(manifest, data)
    assert run_daily_import(knowledge_system)["status"] == "failed"
    assert state.read_bytes() == before
    assert not knowledge_system.customers.list_customers()
    assert not list(knowledge_system.settings.data_root.rglob("*.xlsx"))


def test_native_manifest_cannot_grant_chat_access(knowledge_system, inbox):
    root, _, state = inbox
    with pytest.raises(ValueError):
        _authorize_manifest(knowledge_system, root, session="other")
    assert not state.exists()


def test_old_and_new_same_message_deduplicate_and_all_batches_are_imported(knowledge_system, inbox):
    root, ledger, state = inbox
    old = root.parent / "legacy.xlsx"
    old_ledger = root.parent / "legacy.json"
    clock = "2026-09-27 10:00:00"
    _xlsx(old, text="已入库的测试消息", clock=clock, tool="WeFlow")
    _write(old_ledger, {"filehelper": [_row(old, START + 100)]})
    authorize_daily_import(knowledge_system, records_path=str(old_ledger), authorized_at_ms=START)
    assert run_daily_import(knowledge_system)["imported_messages"] == 1
    assert _authorize(knowledge_system, inbox)["provider"] == "weport"
    assert _authorized_provider(knowledge_system.settings.data_root) == "weport"
    duplicate = root / "overlap.xlsx"
    first = root / "first.xlsx"
    second = root / "second.xlsx"
    _xlsx(duplicate, text="已入库的测试消息", clock=clock)
    _xlsx(first, text="第一批新增测试消息", clock="2026-09-27 10:01:00")
    _xlsx(second, text="第二批新增测试消息", clock="2026-09-27 10:02:00")
    paths = [
        _native_row(second, START + 300, 90), _row(first, START + 200),
        _native_row(duplicate, START + 100),
    ]
    _write(ledger, {"synthetic-owner:filehelper": paths})
    receipt = run_daily_import(knowledge_system)
    assert receipt["status"] == "completed"
    assert receipt["imported_messages"] == 2
    assert receipt["duplicate_messages"] == 1
    assert json.loads(state.read_text())["last_completed_export_time_ms"] == START + 300
    assert run_daily_import(knowledge_system)["error_code"] == "weport_waiting_for_export"
    # Same-millisecond completion can arrive after the prior sync.
    third = root / "third.xlsx"
    _xlsx(third, text="同一毫秒到达的新增测试消息", clock="2026-09-27 10:03:00")
    _write(ledger, {"synthetic-owner:filehelper": paths + [_row(third, START + 300)]})
    assert run_daily_import(knowledge_system)["imported_messages"] == 1
    assert len(json.loads(state.read_text())["completed_at_frontier"]) == 2
    assert knowledge_system.customers.list_customers()[0]["message_count"] == 4


def test_mixed_days_wait_for_every_session_then_replay(knowledge_system, inbox):
    root, ledger, state = inbox
    _authorize(knowledge_system, inbox, "filehelper", "second")
    before = state.read_bytes()
    one, two, late = (root / name for name in ("one.xlsx", "two.xlsx", "late.xlsx"))
    _xlsx(one, text="旧批", clock="2026-09-26 11:00:00")
    _xlsx(two, text="新批", clock="2026-09-27 12:00:00", sid="second")
    batch = {
        "synthetic-owner:filehelper": [_native_row(one, START + 100)],
        "synthetic-owner:second": [_native_row(two, START + 300)],
    }
    _write(ledger, batch)
    result = run_daily_import(knowledge_system, daily_boundary_ms=START + 200)
    assert result["error_code"] == "weport_waiting_for_export"
    assert state.read_bytes() == before
    assert knowledge_system.customers.list_customers() == []
    # An older timestamp can arrive late. The other session must not advance past it.
    _xlsx(late, text="补齐", clock="2026-09-27 11:00:00")
    batch["synthetic-owner:filehelper"].append(_native_row(late, START + 200))
    _write(ledger, batch)
    result = run_daily_import(knowledge_system, daily_boundary_ms=START + 200)
    assert result["status"] == "completed"
    assert result["imported_messages"] == 3
    assert run_daily_import(knowledge_system)["imported_messages"] == 0


def test_native_zero_hint_without_rows_is_not_success(knowledge_system, inbox):
    root, ledger, state = inbox
    _authorize(knowledge_system, inbox)
    before = state.read_bytes()
    path = root / "empty.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["微信ID", "filehelper", None, "昵称", "测试会话"])
    sheet.append(["序号", "时间", "发送者昵称", "发送者微信ID", "发送者身份", "消息类型", "内容"])
    book.save(path)
    book.close()
    _write(ledger, {"synthetic-owner:filehelper": [_native_row(path, START + 100)]})
    assert run_daily_import(knowledge_system)["status"] == "failed"
    assert state.read_bytes() == before
    assert knowledge_system.customers.list_customers() == []


@pytest.mark.parametrize("hint", [-1, True, "1", None])
def test_invalid_native_count_never_advances(knowledge_system, inbox, hint):
    root, ledger, state = inbox
    _authorize(knowledge_system, inbox)
    before = state.read_bytes()
    path = root / "bad.xlsx"
    _xlsx(path, text="不应导入", clock="2026-09-27 11:00:00")
    _write(ledger, {"synthetic-owner:filehelper": [_native_row(path, START + 100, hint)]})
    assert run_daily_import(knowledge_system)["error_code"] == "weport_catalog_failed"
    assert state.read_bytes() == before


def test_partial_coverage_is_not_success(knowledge_system, inbox):
    root, ledger, state = inbox
    _authorize(knowledge_system, inbox, "filehelper", "second-session")
    first = root / "first.xlsx"
    _xlsx(first, text="测试消息", clock="2026-09-27 10:01:00")
    prior = state.read_bytes()
    _write(ledger, {
        "synthetic-owner:filehelper": [_row(first, START + 100)],
        "second-owner:second-session": [_row(root / "never-open.xlsx", START + 100)],
        "synthetic-owner:second-session": [
            _row(root.parent / "outside-do-not-open.xlsx", START + 100),
        ],
    })
    result = run_daily_import(knowledge_system)
    assert result["status"] == "failed"
    assert result["error_code"] == "weport_waiting_for_export"
    assert state.read_bytes() == prior
    assert knowledge_system.customers.list_customers() == []


@pytest.mark.parametrize("fault", ["missing", "reused", "foreign-workbook", "unc"])
def test_unverified_batches_fail_closed(knowledge_system, inbox, fault):
    root, ledger, state = inbox
    _authorize(knowledge_system, inbox)
    path = root / "inbox.xlsx"
    if fault == "reused":
        _xlsx(path, text="测试消息", clock="2026-09-27 10:01:00")
        rows = [_row(path, START + 100), _row(path, START + 200)]
    elif fault == "foreign-workbook":
        _xlsx(path, text="测试消息", clock="2026-09-27 10:01:00", sid="different")
        rows = [_row(path, START + 100)]
    elif fault == "unc":
        rows = [_row(path, START + 100) | {"outputPath": r"\\server\share\fake.xlsx"}]
    else:
        rows = [_row(path, START + 100)]
    _write(ledger, {"synthetic-owner:filehelper": rows})
    prior = state.read_bytes()
    result = run_daily_import(knowledge_system)
    assert result["status"] == "failed"
    assert result["error_code"] == (
        "weport_import_failed" if fault == "foreign-workbook" else "weport_catalog_failed"
    )
    assert state.read_bytes() == prior
    assert knowledge_system.customers.list_customers() == []


@pytest.mark.skipif(
    not shutil.which("powershell.exe") or not (PROJECT / ".venv/Scripts/python.exe").is_file(),
    reason="requires the local Windows source-mode runtime",
)
def test_windows_runner_skips_old_exporter_and_keeps_no_export_distinct(knowledge_system, inbox):
    root, ledger, _ = inbox
    data = knowledge_system.settings.data_root
    _authorize(knowledge_system, inbox)
    path = root / "fresh.xlsx"
    _xlsx(path, text="自动入库测试", clock="2026-09-27 10:01:00")
    _write(ledger, {"synthetic-owner:filehelper": [_native_row(path, START + 100)]})
    command = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-File",
        str(PROJECT / "scripts/run_scheduled_sync.ps1"),
        "-ProjectRoot", str(PROJECT), "-DataRoot", str(data), "-WeportInbox",
    ]
    env = os.environ | {
        "PKAS_ENV_FILE": str(data / "no-live-config"), "PKAS_QDRANT_MODE": "embedded",
    }
    receipt_path = data / "runs/diagnostics/scheduled-sync/latest.json"
    first = subprocess.run(command, env=env, capture_output=True, timeout=50, check=False)
    # This isolated fixture deliberately has no ordinary document roots.
    assert first.returncode == 2, first.stdout
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["status"] == "warning"
    assert {issue["code"] for issue in receipt["issues"]} == {"no_registered_roots"}
    assert receipt["counts"]["weport_inbox_enabled"] == 1
    assert receipt["counts"]["weflow_imported_messages"] == 1
    second = subprocess.run(command, env=env, capture_output=True, timeout=50, check=False)
    assert second.returncode != 0
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["status"] == "failed"
    assert "weport_waiting_for_export" in {issue["code"] for issue in receipt["issues"]}

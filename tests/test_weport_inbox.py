import json
import os
import shutil
import subprocess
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
    paths = [_row(second, START + 300), _row(first, START + 200), _row(duplicate, START + 100)]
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
    _write(ledger, {"synthetic-owner:filehelper": [_row(path, START + 100)]})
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

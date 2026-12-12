"""Read the completed XLSX ledger of a separately installed Weport instance."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pkas.system import KnowledgeSystem

MAX_LEDGER_BYTES = 8 * 1024 * 1024
MAX_BATCH_FILES = 1000
IDENTIFIER = re.compile(r"[A-Za-z0-9_.@-]{1,128}")
LEDGER_NAME = "weflow-export-records.json"


@dataclass(frozen=True)
class CompletedExport:
    session_id: str
    path: Path
    time_ms: int
    message_count: int
    size: int

    @property
    def identity(self) -> str:
        # There can be more than one export at the exact same millisecond.
        return hashlib.sha256(
            json.dumps([self.session_id, str(self.path), self.time_ms]).encode()
        ).hexdigest()


def _local_absolute(value: Any) -> Path:
    if not isinstance(value, str) or value.startswith(("\\\\", "//")):
        raise ValueError("Weport requires an explicitly selected local path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or any(":" in p for p in path.parts[1:]):
        raise ValueError("Invalid Weport local path")
    return path


def _checked_path(path: Path, *, directory: bool = False) -> stat.StatResult:
    # Inspect ancestors first, so an export path cannot cause a traversal
    # through a Windows junction, symlink, remote share, or other reparse point.
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Weport export path includes a redirected component")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError("Unexpected Weport export path type")
    return info


def validate_scope(state: dict[str, Any]) -> tuple[Path, Path, str, list[str]]:
    ledger = _local_absolute(state.get("records_path"))
    root = _local_absolute(state.get("export_root"))
    account = state.get("account_id")
    sessions = state.get("session_ids")
    if ledger.name != LEDGER_NAME or root.parent == root or ledger.is_relative_to(root):
        raise ValueError("Weport needs a separate, dedicated export folder")
    if not isinstance(account, str) or not IDENTIFIER.fullmatch(account):
        raise ValueError("An exact Weport account ID is required")
    if (
        not isinstance(sessions, list)
        or not 1 <= len(sessions) <= MAX_BATCH_FILES
        or any(not isinstance(s, str) or not IDENTIFIER.fullmatch(s) for s in sessions)
        or len(set(sessions)) != len(sessions)
    ):
        raise ValueError("An explicit list of Weport sessions is required")
    return ledger, root, account, sessions


def check_initial_paths(state: dict[str, Any]) -> None:
    ledger, root, _, _ = validate_scope(state)
    _checked_path(root, directory=True)
    if _checked_path(ledger).st_size > MAX_LEDGER_BYTES:
        raise ValueError("Weport export ledger exceeds the configured limit")


def _completed_exports(
    state: dict[str, Any], now_ms: int, max_file_bytes: int
) -> tuple[list[CompletedExport], list[str]]:
    ledger, root, account, sessions = validate_scope(state)
    _checked_path(root, directory=True)
    if _checked_path(ledger).st_size > MAX_LEDGER_BYTES:
        raise ValueError("Weport export ledger exceeds the configured limit")
    with ledger.open("rb") as file:
        contents = file.read(MAX_LEDGER_BYTES + 1)
    if len(contents) > MAX_LEDGER_BYTES:
        raise ValueError("Weport export ledger exceeds the configured limit")
    payload = json.loads(contents.decode("utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("Invalid Weport export ledger")

    authorized = state["authorized_at_ms"]
    frontier = state["last_completed_export_time_ms"]
    completed = state.get("completed_at_frontier", [])
    if (
        type(authorized) is not int or type(frontier) is not int
        or not 0 <= authorized <= frontier <= now_ms
        or not isinstance(completed, list) or len(completed) > MAX_BATCH_FILES
        or any(not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key)
               for key in completed)
    ):
        raise ValueError("Invalid Weport import watermark")
    already_done = set(completed)
    found: dict[str, CompletedExport] = {}
    paths: set[Path] = set()
    for session in sessions:
        rows = payload.get(f"{account}:{session}", [])
        if not isinstance(rows, list):
            raise ValueError("Invalid Weport session ledger")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid Weport export record")
            # Weport 1.3.3 records the UI format ("excel"), not the extension.
            # Both spellings still require an actual .xlsx inside the selected root.
            native_excel = row.get("format") == "excel"
            if not native_excel and row.get("format") != "xlsx":
                continue
            ts = row.get("exportTime")
            if type(ts) is not int or not 0 < ts <= now_ms:
                raise ValueError("Invalid Weport export timestamp")
            if ts <= authorized or ts < frontier:
                continue
            path = _local_absolute(row.get("outputPath"))
            if not path.is_relative_to(root) or path.suffix.lower() != ".xlsx":
                continue  # Never touch Weport's unrelated manual exports.
            count = row.get("messageCount")
            # Native messageCount is a session hint, not the filtered row count.
            # Zero is valid only for native hints; the reader still requires real rows.
            if type(count) is not int or count < 0 or (not native_excel and count == 0):
                raise ValueError("Invalid Weport message count")
            candidate = CompletedExport(session, path, ts, count, 0)
            key = candidate.identity
            if key in found or (ts == frontier and key in already_done):
                continue
            if path in paths:
                raise ValueError("A pending Weport export was overwritten; use distinct files")
            size = _checked_path(path).st_size
            if not 0 < size <= max_file_bytes:
                raise ValueError("Invalid or oversize Weport XLSX")
            found[key] = CompletedExport(session, path, ts, count, size)
            paths.add(path)
            if len(found) > MAX_BATCH_FILES:
                raise ValueError("Too many pending Weport exports")
    pending = sorted(found.values(), key=lambda item: (item.time_ms, item.identity))
    return pending, sessions


def run_weport_inbox(
    knowledge_system: KnowledgeSystem,
    state: dict[str, Any],
    progress: dict[str, Any],
    *,
    now_ms: int,
    min_free_bytes: int,
    daily_boundary_ms: int | None = None,
) -> dict[str, Any]:
    """Import files only. A missing producer receipt is not 'no new messages'."""
    progress.update(provider="weport", error_code="weport_catalog_failed")
    pending, expected_sessions = _completed_exports(
        state, now_ms, knowledge_system.settings.max_source_bytes
    )
    covered = {item.session_id for item in pending}
    progress.update(
        candidate_sessions=len(covered), imported_messages=0,
        duplicate_messages=0, failed_sessions=0,
    )
    # A single newer export must not advance the shared cursor past another
    # session's late file. Old-only catch-up remains importable, never daily success.
    fresh = (
        {item.session_id for item in pending if item.time_ms >= daily_boundary_ms}
        if daily_boundary_ms is not None else set()
    )
    if covered != set(expected_sessions) or (fresh and fresh != covered):
        return {**progress, "status": "failed", "error_code": "weport_waiting_for_export"}

    data_root = knowledge_system.settings.data_root
    if shutil.disk_usage(data_root).free < min_free_bytes + 2 * sum(x.size for x in pending):
        return {**progress, "status": "failed", "error_code": "low_disk_space"}

    # One canonical session per staged ledger entry: the legacy selector takes
    # only the newest file for a session, but Weport may have separate increments.
    progress["error_code"] = "weport_import_failed"
    with TemporaryDirectory(prefix="weport-", dir=data_root) as work:
        catalog = Path(work) / LEDGER_NAME
        for item in pending:
            _checked_path(item.path)
            layout = knowledge_system.weflow._inspect_xlsx_layout(item.path)
            if layout["metadata_session_id"] != item.session_id:
                raise ValueError("Weport XLSX session identity did not match its export record")
            catalog.write_text(json.dumps({item.session_id: [{
                "format": "xlsx", "exportTime": item.time_ms,
                "messageCount": item.message_count, "outputPath": str(item.path),
            }]}), encoding="utf-8")
            selection = {"records_path": str(catalog), "session_ids": [item.session_id]}
            inspection = knowledge_system.weflow.inspect_export_selection(**selection)
            result = knowledge_system.weflow.import_export_selection(
                **selection, inspection_token=inspection["inspection_token"], privacy="restricted",
                exporter="weport",
            )
            progress["imported_messages"] += int(result.get("imported") or 0)
            progress["duplicate_messages"] += int(result.get("duplicates") or 0)
            if result.get("failed_sessions") or not result.get("sessions"):
                progress["failed_sessions"] += 1
                return {**progress, "status": "failed"}

    newest = pending[-1].time_ms
    at_frontier = {x.identity for x in pending if x.time_ms == newest}
    if newest == state["last_completed_export_time_ms"]:
        at_frontier.update(state.get("completed_at_frontier", []))
    if len(at_frontier) > MAX_BATCH_FILES:
        raise ValueError("Too many Weport exports at the same watermark")
    state.update(
        last_completed_export_time_ms=newest, completed_at_frontier=sorted(at_frontier),
        last_run_at_ms=now_ms, last_status="completed",
    )
    return {key: value for key, value in progress.items() if key != "error_code"} | {
        "status": "completed", "api_required": False, "key_accessed": False,
        "last_export_time_ms": newest,
    }

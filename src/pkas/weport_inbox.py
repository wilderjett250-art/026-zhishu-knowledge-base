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
MANIFEST_NAME = "export-manifest.json"
JOURNAL_NAME = ".weport-export-ledger.jsonl"


@dataclass(frozen=True)
class NativeProof:
    account: str
    sha256: str
    start: int
    end: int


@dataclass(frozen=True)
class CompletedExport:
    session_id: str
    path: Path
    time_ms: int
    message_count: int
    size: int
    proof: NativeProof | None = None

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
    if root.parent == root:
        raise ValueError("A dedicated Weport folder is required")
    if ledger.name == MANIFEST_NAME:
        # This format lacks an account ID. Only self-authored filehelper
        # text can be independently bound to the explicitly allowed sender.
        if ledger.parent != root or sessions != ["filehelper"]:
            raise ValueError("A native manifest requires a dedicated filehelper folder")
    elif ledger.name != LEDGER_NAME or ledger.is_relative_to(root):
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
    if ledger.name == MANIFEST_NAME and not any(root.iterdir()):
        # Register an empty, dedicated folder before the first genuine export.
        return
    if _checked_path(ledger).st_size > MAX_LEDGER_BYTES:
        raise ValueError("Weport export ledger exceeds the configured limit")
    if ledger.name == MANIFEST_NAME:
        _checked_path(root / JOURNAL_NAME)


def _read_receipt(path: Path) -> str:
    if _checked_path(path).st_size > MAX_LEDGER_BYTES:
        raise ValueError("Oversize Weport receipt")
    with path.open("rb") as stream:
        data = stream.read(MAX_LEDGER_BYTES + 1)
    if len(data) > MAX_LEDGER_BYTES:
        raise ValueError("Oversize Weport receipt")
    return data.decode("utf-8-sig")


def _native_batch(
    manifest: dict[str, Any], root: Path, account: str, max_file_bytes: int, now_ms: int,
) -> CompletedExport:
    """Match the final inventory with its own journal row, never a directory glob."""
    units = manifest.get("units")
    task = manifest.get("taskId")
    if (
        manifest.get("generator") != "weport-export" or manifest.get("format") != "excel"
        or type(manifest.get("v")) is not int or manifest["v"] != 1
        or not isinstance(task, str) or not task
        or not isinstance(units, list) or len(units) != 1 or manifest.get("unitCount") != 1
    ):
        raise ValueError("Expected one completed Weport Excel unit")
    unit = units[0]
    if not isinstance(unit, dict) or unit.get("sessionId") != "filehelper":
        raise ValueError("Unexpected Weport session")
    artifact = unit.get("artifact")
    if (
        not isinstance(artifact, str) or Path(artifact).name != artifact
        or any(c in artifact for c in ":/\\") or Path(artifact).suffix.lower() != ".xlsx"
    ):
        raise ValueError("Invalid Weport artifact name")
    path = root / artifact
    digest, size = unit.get("sha256"), unit.get("bytes")
    if (
        not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
        or type(size) is not int or not 0 < size <= max_file_bytes
    ):
        raise ValueError("Invalid Weport artifact digest or size")
    matches = []
    for line in _read_receipt(root / JOURNAL_NAME).splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("Invalid Weport journal")
        if row.get("taskId") == task:
            matches.append(row)
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous Weport completion")
    row = matches[0]
    if (
        row.get("v") != 1 or row.get("sessionId") != "filehelper"
        or _local_absolute(row.get("outputRoot")) != root
        or _local_absolute(row.get("outputPath")) != path
        or row.get("sha256") != digest or row.get("bytes") != size
        or not str(row.get("artifact", "")).startswith("excel#")
    ):
        raise ValueError("Weport manifest and journal disagree")
    ts, count = row.get("at"), row.get("messageCount")
    start, end = row.get("chunkStart"), row.get("chunkEnd")
    if (
        type(ts) is not int or not 0 < ts <= now_ms or type(count) is not int or count <= 0
        or type(start) is not int or type(end) is not int or not 0 < start <= end
        or end - start > 86400 or end > ts // 1000
    ):
        raise ValueError("Expected a completed bounded text export")
    return CompletedExport(
        "filehelper", path, ts, count, size, NativeProof(account, digest, start, end)
    )


def _completed_exports(
    state: dict[str, Any], now_ms: int, max_file_bytes: int
) -> tuple[list[CompletedExport], list[str]]:
    ledger, root, account, sessions = validate_scope(state)
    _checked_path(root, directory=True)
    if ledger.name == MANIFEST_NAME and not any(root.iterdir()):
        return [], sessions
    payload = json.loads(_read_receipt(ledger))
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
    if ledger.name == MANIFEST_NAME:
        batch = _native_batch(payload, root, account, max_file_bytes, now_ms)
        if (
            batch.time_ms <= authorized or batch.time_ms < frontier
            or (batch.time_ms == frontier and batch.identity in already_done)
        ):
            return [], sessions
        if _checked_path(batch.path).st_size != batch.size:
            raise ValueError("Weport artifact size changed")
        return [batch], sessions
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


def _check_native_text(knowledge_system: KnowledgeSystem, item: CompletedExport) -> None:
    from pkas.weflow import _file_hash

    proof = item.proof
    if proof is None:
        return
    info = _checked_path(item.path)
    if info.st_nlink != 1 or info.st_size != item.size or _file_hash(item.path) != proof.sha256:
        raise ValueError("The completed workbook changed")
    reader = knowledge_system.weflow
    layout = reader._inspect_xlsx_layout(item.path)
    if layout["metadata_session_id"] != "filehelper" or layout["sheet_count"] != 1:
        raise ValueError("Unexpected workbook scope")
    count = 0
    for messages, _ in reader._iter_xlsx_pages(item.path, layout):
        for message in messages:
            if (
                not message["isSend"] or message["sender"] != proof.account
                or message["type"] not in ("文本", "文本消息", "text", "Text")
                or not message["content"]
                or not proof.start <= message["timestamp"] <= proof.end
            ):
                raise ValueError("Workbook is not restricted to authorized self-sent text")
            count += 1
    if count != item.message_count:
        raise ValueError("Weport journal row count mismatch")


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
            if item.proof is not None:
                progress["error_code"] = "weport_manifest_failed"
                _check_native_text(knowledge_system, item)
            else:
                layout = knowledge_system.weflow._inspect_xlsx_layout(item.path)
                if layout["metadata_session_id"] != item.session_id:
                    raise ValueError("Weport XLSX session identity did not match its export record")
            catalog.write_text(json.dumps({item.session_id: [{
                "format": "xlsx", "exportTime": item.time_ms,
                "messageCount": item.message_count, "outputPath": str(item.path),
            }]}), encoding="utf-8")
            selection = {"records_path": str(catalog), "session_ids": [item.session_id]}
            inspection = knowledge_system.weflow.inspect_export_selection(**selection)
            if item.proof and inspection["items"][0]["content_hash"] != item.proof.sha256:
                raise ValueError("Weport workbook changed after verification")
            progress["error_code"] = "weport_import_failed"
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

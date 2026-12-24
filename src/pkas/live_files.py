"""Consent-scoped, filename-only Everything provider. Never opens the full catalog."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from pkas import everything_ipc as ipc
from pkas.everything_scanner import executable, status
from pkas.ingest import is_sensitive_path
from pkas.intake import category
from pkas.local_lock import WindowsFileLock
from pkas.machine_catalog import SYSTEM_DIRECTORIES, eligible_scopes


def instance(folder: Path) -> str:
    key = str(folder.resolve()).casefold().encode("utf-8")
    return "Zhishu" + hashlib.sha256(key).hexdigest()[:12]


def launch(project: Path, folder: Path, roots: list[Path], exclusions: list[Path]) -> int:
    """Run a private, monitored folder index, never attach to the default instance."""
    if not roots or not status(project)["available"]:
        raise ipc.Unavailable("未找到可用范围或 Everything 组件校验失败")
    folder.mkdir(exist_ok=True, parents=True)
    name = instance(folder)
    with WindowsFileLock(folder / "start.lock"):
        hwnd = ipc.window(name)
        if hwnd:
            return hwnd
        if any(not p.is_absolute() or any(c in str(p) for c in ',;"\r\n') for p in roots):
            raise ipc.Unavailable("索引范围格式不支持")
        include = ",".join(map(str, roots))
        monitors = ",".join("1" for _ in roots)
        excluded = ",".join([*map(str, exclusions), *sorted(SYSTEM_DIRECTORIES)])
        ini = folder / "lookup.ini"
        settings = [
            "[Everything]",
            "app_data=0",
            "run_as_admin=0",
            "service=0",
            "run_as_admin_on_startup=0",
            "show_tray_icon=0",
            "check_for_updates_on_startup=0",
            "auto_include_fixed_volumes=0",
            "auto_include_removable_volumes=0",
            "auto_include_fixed_refs_volumes=0",
            "auto_include_removable_refs_volumes=0",
            "http_server_enabled=0",
            "etp_server_enabled=0",
            "search_history_enabled=0",
            "run_history_enabled=0",
            "show_in_taskbar=0",
            "show_in_tray=0",
            "folder_monitor_changes=" + monitors,
            "folder_rescan_if_full_list=" + monitors,
            "folders=" + include,
            "exclude_folders=" + excluded,
            # Reconcile changes missed while offline using Everything's folder scheduler.
            "folder_update_types=" + ",".join("2" for _ in roots),
            "index_size=0",
            "index_date_modified=0",
            "index_recent_changes=0",
            "exclude_files=*.pem;*.pfx;*.p12;*.key;*.keystore;.env*;credentials.json;secrets.json",
            "exclude_hidden_files_and_folders=1",
            "exclude_system_files_and_folders=1",
            "exclude_list_enabled=1",
            "db_location=" + str(folder),
        ]
        ini.write_text("\n".join(settings) + "\n", encoding="utf-8-sig")
        child = subprocess.Popen(
            [
                str(executable(project)),
                "-instance",
                name,
                "-config",
                str(ini),
                "-db",
                str(folder / "lookup.db"),
                "-startup",
                "-no-new-window",
            ],
            cwd=folder,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(35):
            hwnd = ipc.window(name)
            if hwnd:
                return hwnd
            if child.poll() is not None:
                break
            time.sleep(0.04)
        raise ipc.Unavailable("Everything 尚未就绪，稍后重试")


def blocked_paths(project: Path, data_root: Path, roots: list[Path]) -> list[Path]:
    blocked = {project.resolve(), data_root.resolve()}
    # Never expose the development checkout via a packaged client using its data.
    if (data_root.parent / "src/pkas").is_dir():
        blocked.add(data_root.parent.resolve())
    for root in roots:
        if root.parent == root:
            blocked.update(root / key for key in SYSTEM_DIRECTORIES)
            blocked.update(
                root / key
                for key in (
                    "PKAS-ChangeRecovery",
                    "PKAS-test-runs",
                    "PKAS-backups",
                    "PKAS-ManagedBackups",
                    "PKAS-Recovery",
                    "PKAS-archives",
                    "PKAS-builds",
                    "PKAS-releases",
                    "Zhishu",
                )
            )
    return sorted(blocked)


def approved(settings) -> list[Path]:
    config = settings.data_root / "machine-catalog/live.json"
    if not config.is_file():
        return []
    payload = json.loads(config.read_text(encoding="utf-8"))
    eligible = {Path(row["path"]) for row in eligible_scopes()}
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("文件范围配置无效")
    roots = payload.get("roots")
    if not isinstance(roots, list) or not roots or not all(isinstance(r, str) for r in roots):
        raise ValueError("未确认文件定位范围")
    return [Path(r) for r in roots if Path(r) in eligible]


def literal(value: str) -> str:
    if (
        not value.strip()
        or len(value) > 500
        or any(char in '"*?<>|:' or ord(char) < 32 for char in value)
    ):
        raise ValueError("仅支持文件名或相对路径，不支持搜索指令")
    return 'file:"' + value.strip().replace("/", "\\") + '"'


def checked(path: Path, roots: list[Path], blocked: list[Path]) -> os.stat_result | None:
    # Check lexical boundaries before doing any I/O (notably before resolving UNC).
    if not path.is_absolute() or ".." in path.parts or ":" in str(path)[len(path.drive) :]:
        return None
    root = next((r for r in roots if r in path.parents), None)
    if root is None or set((path, *path.parents)).intersection(blocked):
        return None
    parts = path.relative_to(root).parts
    if any(
        p.casefold() in SYSTEM_DIRECTORIES
        or p.casefold().startswith(("pkas-", ".env", ".ssh", ".gnupg", ".aws", ".codex"))
        or is_sensitive_path(Path(p))
        for p in parts
    ):
        return None
    try:
        current = root
        for part in parts:
            current /= part
            info = current.lstat()
            if getattr(info, "st_file_attributes", 0) & 0x406 or current.is_symlink():
                return None
        return info if path.is_file() and path.resolve(strict=True) == path else None
    except (OSError, RuntimeError):
        return None


class LiveFiles:
    def __init__(self, settings):
        self.settings = settings
        self.home = settings.data_root / "machine-catalog"
        self.config = self.home / "live.json"
        self.folder = self.home / "lookup"

    def coverage_note(self, roots: list[Path]) -> str:
        configured = json.loads(self.config.read_text(encoding="utf-8"))["roots"]
        missing = len(configured) - len(roots)
        return (
            f"{missing} 个已登记范围不在线或不再符合条件，结果仅覆盖在线范围。" if missing else ""
        )

    def ensure(self, roots: list[Path], blocked: list[Path]) -> int:
        if not roots:
            raise ipc.Unavailable("文件定位范围未启用或磁盘离线")
        return ipc.window(instance(self.folder)) or launch(
            self.settings.project_root, self.folder, roots, blocked
        )

    def locate(self, query: str, limit: int, *, explicit: bool = True) -> tuple[list, str]:
        if not self.config.exists():
            return [], "尚未启用文件定位" if explicit else ""
        try:
            term = literal(query)
        except ValueError as exc:
            return [], str(exc) if explicit else ""
        try:
            roots = approved(self.settings)
            blocked = blocked_paths(self.settings.project_root, self.settings.data_root, roots)
            hwnd = self.ensure(roots, blocked)
            limit = max(1, min(200, limit))
            paths = ipc.query(hwnd, term, max(80, limit * 4))
            note = self.coverage_note(roots)
        except (OSError, ValueError, RuntimeError):
            return [], "实时文件定位未就绪或范围不可用，请稍后重试；知识库检索不受影响。"
        results = []
        needle = query.strip().replace("/", os.sep).casefold()
        for path in paths:
            if needle not in str(path).casefold():
                continue
            info = checked(path, roots, blocked)
            if info is None:
                continue
            key = hashlib.sha256(str(path).casefold().encode()).hexdigest()
            results.append(
                {
                    "source_id": "catalog:" + key,
                    "document_id": None,
                    "chunk_id": None,
                    "title": path.name,
                    "snippet": f"{path} · {category(path)} · {info.st_size:,} B",
                    "locator": str(path),
                    "original_uri": str(path),
                    "domain": "local",
                    "source_type": "filesystem-catalog",
                    "privacy": "private",
                    "retrieval_channels": ["catalog"],
                    "modified_ns": info.st_mtime_ns,
                    "catalog_score": 0.0,
                    "provider": "everything",
                }
            )
            if len(results) == limit:
                break
        return results, note if explicit or not results else ""

    def search(self, query: str, limit: int = 40) -> list:
        return self.locate(query, limit)[0]

    def latest(self):
        if not self.config.exists():
            return None
        try:
            roots = approved(self.settings)
            online = bool(roots and ipc.ready(ipc.window(instance(self.folder))))
            note = self.coverage_note(roots)
        except (ValueError, OSError):
            online = False
        return {
            "mode": "live",
            "state": "completed" if online else "warning",
            "running": False,
            "message": ("Everything 实时定位已就绪 · " + note).rstrip(" ·")
            if online
            else "实时定位待启动或正在准备",
            "catalog_files": None,
            "provider": "everything",
            "ready": online,
        }

    def start(self, *, confirmed: bool):
        if not confirmed:
            raise ValueError("文件范围需要明确确认")
        if not self.config.exists():
            roots = [item["path"] for item in eligible_scopes()]
            if not roots or os.name != "nt" or not status(self.settings.project_root)["available"]:
                raise ValueError("未找到可用的文件定位范围或 Everything 组件")
            self.home.mkdir(parents=True, exist_ok=True)
            with self.config.open("x", encoding="utf-8") as stream:
                json.dump({"version": 1, "roots": roots}, stream)
        roots = approved(self.settings)
        try:
            self.ensure(
                roots, blocked_paths(self.settings.project_root, self.settings.data_root, roots)
            )
        except (OSError, RuntimeError) as exc:
            raise ValueError("实时定位启动失败，请检查磁盘和 Everything 组件") from exc
        return self.latest()

    def pause(self, job_id: str):
        raise ValueError("实时定位没有可暂停的全盘扫描任务")

    def resume(self, job_id: str):
        raise ValueError("实时定位没有可继续的全盘扫描任务")

    def close(self):
        # The private instance is shared by desktop, scheduled tasks and MCP.
        pass

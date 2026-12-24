"""Own only children created by this API; never kill a process by an untrusted PID file."""

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from pkas.config import Settings
from pkas.local_lock import WindowsFileLock


def _display_path(path: Path) -> str:
    value = str(path)
    if value.startswith("\\\\?\\") and not value.casefold().startswith("\\\\?\\unc\\"):
        return value[4:]
    return value


class RuntimeManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.children: dict[str, subprocess.Popen] = {}
        self.lock = threading.Lock()
        self.errors: dict[str, str] = {}
        self.stopping: set[str] = set()

    def storage_status(self):
        """Expose the resolved data directory without probing or mutating it."""
        data_root = Path(self.settings.data_root).expanduser().resolve(strict=False)
        data_display = _display_path(data_root)
        data_drive = Path(data_display).drive.rstrip("\\/")
        system_drive = os.environ.get("SYSTEMDRIVE", "").rstrip("\\/")
        if not system_drive and os.name == "nt":
            system_drive = "C:"
        runtime_value = os.environ.get("PKAS_RUNTIME_ROOT")
        runtime_root = (
            Path(runtime_value).expanduser().resolve(strict=False) if runtime_value else None
        )
        runtime_display = _display_path(runtime_root) if runtime_root else None
        runtime_drive = Path(runtime_display).drive.rstrip("\\/") if runtime_display else ""
        data_on_system_drive = bool(
            data_drive and system_drive and data_drive.casefold() == system_drive.casefold()
        )
        runtime_on_system_drive = bool(
            runtime_drive and system_drive and runtime_drive.casefold() == system_drive.casefold()
        )
        return {
            "data_root": data_display,
            "data_drive": data_drive or "unknown",
            "data_on_system_drive": data_on_system_drive,
            "runtime_root": runtime_display,
            "runtime_on_system_drive": runtime_on_system_drive,
            "on_system_drive": data_on_system_drive or runtime_on_system_drive,
        }

    def storage_usage_status(self):
        """Count only known PKAS-owned areas; never expose private filenames."""
        root = Path(self.settings.data_root).expanduser().resolve(strict=False)
        categories = (
            ("active_index", "正在使用的资料库", root / "index"),
            ("vector_index", "向量索引", root / "qdrant"),
            ("catalog_recovery", "目录账本旧恢复点", root / "machine-catalog" / "recovery"),
            ("intake_recovery", "资料接入旧恢复点", root / "intake" / "recovery"),
            ("historical_backups", "历史备份", root / "backups"),
            ("weflow_copies", "微信原文快照（已入库）", root / "raw" / "weflow-xlsx"),
        )
        usage = shutil.disk_usage(root)
        items = []
        for key, label, directory in categories:
            size = count = errors = 0
            pending = [directory] if directory.is_dir() and not directory.is_symlink() else []
            while pending:
                current = pending.pop()
                try:
                    with os.scandir(current) as entries:
                        for entry in entries:
                            try:
                                info = entry.stat(follow_symlinks=False)
                                if entry.is_symlink() or (
                                    getattr(info, "st_file_attributes", 0)
                                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                                ):
                                    continue
                                if stat.S_ISDIR(info.st_mode):
                                    pending.append(Path(entry.path))
                                elif stat.S_ISREG(info.st_mode):
                                    size += info.st_size
                                    count += 1
                            except OSError:
                                errors += 1
                except OSError:
                    errors += 1
            items.append({"id": key, "label": label, "bytes": size,
                          "files": count, "scan_errors": errors})
        free = usage.free
        return {
            "free_bytes": free,
            "total_bytes": usage.total,
            "space_level": (
                "critical" if free < 1024**3 or free < usage.total * .02
                else "warning" if free < 5 * 1024**3 or free < usage.total * .05
                else "ok"
            ),
            "categories": items,
            "incomplete": any(item["scan_errors"] for item in items),
            "cleanup_policy": "只显示占用；恢复点未经独立恢复验证不会自动删除。",
        }

    def _qdrant_ready(self):
        try:
            with urllib.request.urlopen("http://127.0.0.1:6333/", timeout=0.4) as response:
                info = json.loads(response.read(4096))
            return info.get("title") == "qdrant - vector search engine"
        except (OSError, ValueError):
            return False

    def status(self):
        ready = self._qdrant_ready()
        services = [
            {
                "id": "api",
                "name": "管理后台",
                "status": "running",
                "owned": True,
                "controllable": False,
                "detail": "当前提供此页面的后台",
            }
        ]
        for name, label in (("qdrant", "向量服务"), ("indexer", "索引后台")):
            process = self.children.get(name)
            running = process is not None and process.poll() is None
            services.append(
                {
                    "id": name,
                    "name": label,
                    "owned": running,
                    "status": "stopping"
                    if name in self.stopping and running
                    else ("running" if name == "indexer" or ready else "starting")
                    if running
                    else "external"
                    if name == "qdrant" and ready
                    else "stopped"
                    if name in self.stopping
                    else "failed"
                    if name in self.errors or process is not None
                    else "not_managed",
                    "controllable": name != "qdrant" or not ready or running,
                    "detail": self.errors.get(
                        name,
                        "由统一后台启动；进程存活不等于任务成功"
                        if running
                        else "未托管不等于不存在其他进程；不接管外部进程",
                    ),
                }
            )
        return {
            "services": services,
            "storage": self.storage_status(),
            "autostart_changed": False,
            "sync": "手动触发；不随桌面启动",
            "agent": "不随桌面启动",
            "weflow": "仅手动同步时使用，不自动启动",
        }

    def ensure_qdrant_ready(self, timeout_seconds: float = 15.0):
        """Start the owned local sidecar when needed and wait for real HTTP readiness."""
        if self._qdrant_ready():
            return self.status()
        self.control("qdrant", "start")
        deadline = time.monotonic() + max(1.0, min(timeout_seconds, 30.0))
        while time.monotonic() < deadline:
            if self._qdrant_ready():
                return self.status()
            process = self.children.get("qdrant")
            if process is None or process.poll() is not None:
                self.errors["qdrant"] = "向量服务启动后提前退出"
                raise ValueError(self.errors["qdrant"])
            time.sleep(0.1)
        self.errors["qdrant"] = "向量服务未在限定时间内就绪"
        raise ValueError(self.errors["qdrant"])

    def control(self, name: str, action: str, confirm_cloud: bool = False):
        if name not in {"qdrant", "indexer"} or action not in {"start", "stop"}:
            raise ValueError("不支持的运行操作")
        with self.lock:
            process = self.children.get(name)
            running = process is not None and process.poll() is None
            if action == "stop":
                if not running:
                    raise ValueError("不能停止非本管理器启动的进程")
                if process is None:
                    raise ValueError("运行进程状态异常，已拒绝停止操作")
                if name == "indexer":
                    self.stopping.add(name)
                    (self.settings.data_root / "runtime" / "indexer.stop").touch()
                else:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    return {**self.status(), "message": "已请求停止，等待当前索引批次结束"}
                del self.children[name]
                self.errors.pop(name, None)
                return self.status()
            if running:
                return self.status()
            self.stopping.discard(name)
            if name == "qdrant" and self._qdrant_ready():
                raise ValueError("向量服务由其他入口启动，本次不重复启动或接管")
            if name == "indexer" and not confirm_cloud:
                raise ValueError("索引可能调用Embedding API，请明确确认后启动")
            root = self.settings.project_root
            run = self.settings.data_root / "runtime"
            run.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            env["PKAS_DATA_ROOT"] = str(self.settings.data_root)
            env["PKAS_PROJECT_ROOT"] = str(root)
            env["PKAS_ENV_FILE"] = str(self.settings.data_root / "config" / ".env")
            env["PKAS_QDRANT_URL"] = self.settings.qdrant_url
            if name == "qdrant":
                candidates = (
                    root / "runtime" / "qdrant" / "qdrant.exe",
                    root / "runtime" / "tauri-payload" / "qdrant" / "qdrant.exe",
                )
                executable = next(
                    (candidate for candidate in candidates if candidate.is_file()),
                    candidates[0],
                )
                arguments = [str(executable)]
                env.update(
                    {
                        "QDRANT__STORAGE__STORAGE_PATH": str(
                            self.settings.data_root / "qdrant" / "storage"
                        ),
                        "QDRANT__STORAGE__SNAPSHOTS_PATH": str(
                            self.settings.data_root / "qdrant" / "snapshots"
                        ),
                        "QDRANT__SERVICE__HOST": "127.0.0.1",
                        "QDRANT__SERVICE__HTTP_PORT": "6333",
                        "QDRANT__SERVICE__GRPC_PORT": "6334",
                        "QDRANT__TELEMETRY_DISABLED": "true",
                    }
                )
            else:
                with WindowsFileLock(self.settings.data_root / "runtime" / "pkas-core.lock"):
                    pass
                executable = Path(sys.executable)
                stop_file = run / "indexer.stop"
                stop_file.unlink(missing_ok=True)
                arguments = [
                    str(executable),
                    "-m",
                    "pkas.core_worker",
                    "--outbox-only",
                    "--interval-seconds",
                    "300",
                    "--stop-file",
                    str(stop_file),
                ]
            if not executable.is_file():
                raise ValueError("本地运行依赖缺失，未启动")
            try:
                with (run / f"{name}.log").open("ab") as log:
                    self.children[name] = subprocess.Popen(
                        arguments,
                        cwd=root,
                        env=env,
                        stdout=log,
                        stderr=log,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                if name == "qdrant":
                    # Diagnostic only. Never use this receipt to control a PID.
                    receipt = run / "qdrant-owner.json"
                    temp = receipt.with_suffix(f".{os.getpid()}.tmp")
                    temp.write_text(json.dumps({
                        "parent": os.getpid(),
                        "pid": self.children[name].pid,
                        "storage": _display_path(self.settings.data_root / "qdrant" / "storage"),
                    }), encoding="utf-8")
                    temp.replace(receipt)
                self.errors.pop(name, None)
            except OSError:
                self.errors[name] = "进程启动失败，请检查本地依赖"
                raise ValueError(self.errors[name]) from None
            return self.status()

    def close(self):
        for name in list(self.children):
            if self.children[name].poll() is None:
                self.control(name, "stop")

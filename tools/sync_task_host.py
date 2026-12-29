"""源码部署专用：由 Windows 任务计划程序通过 pythonw -I -B 启动。

只接受本目录所属安装的巡检、每日同步入口和默认数据目录。补跑沿用
每日任务动作。不要注册为第二个登录启动项；原任务继续负责调度和互斥。
退出码 64 表示参数不符，66 表示运行环境缺失，其他结果来自原任务。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def task_arguments(root: Path, args: list[str]) -> list[str] | None:
    """只允许已知任务，不接受命令字符串、额外参数或其他安装的脚本。"""
    scripts = root / "scripts"
    data = str(root / "data")
    monitor = [
        str(scripts / "continuity.ps1"),
        "-DataRoot", data, "-RuntimeRoot", str(root / "runtime"),
    ]
    sync = [
        str(scripts / "run_scheduled_sync.ps1"),
        "-ProjectRoot", str(root), "-DataRoot", data,
        "-QdrantUrl", "http://127.0.0.1:6333",
        "-Scheduled", "-ScheduledTaskName", "PKAS-Knowledge-Sync",
        "-DailyAt", "00:00", "-BootDelayMinutes", "60",
    ]
    if args != monitor and args != sync:
        return None
    return [
        "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
        "-ExecutionPolicy", "Bypass", "-File", *args,
    ]


def main(args: list[str]) -> int:
    root = Path(__file__).resolve().parents[1]
    command = task_arguments(root, args)
    if command is None or Path.cwd() != root:
        return 64
    if os.name != "nt" or not os.environ.get("SYSTEMROOT"):
        return 66
    ps = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        if not ps.is_file() or not Path(args[0]).is_file():
            return 66
        # Hidden alone still allows a console to be allocated before PS starts.
        # Keep receipts in the existing diagnostics folder, not a second log.
        return subprocess.run(
            [str(ps), *command],
            cwd=root,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
    except OSError:
        return 66


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Exercise the GUI host without executing an installed job or contacting chat services."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools import sync_task_host as host


def _monitor(root):
    return [
        str(root / "scripts/continuity.ps1"),
        "-DataRoot", str(root / "data"), "-RuntimeRoot", str(root / "runtime"),
    ]


def _daily(root):
    return [
        str(root / "scripts/run_scheduled_sync.ps1"),
        "-ProjectRoot", str(root), "-DataRoot", str(root / "data"),
        "-QdrantUrl", "http://127.0.0.1:6333", "-Scheduled",
        "-ScheduledTaskName", "PKAS-Knowledge-Sync", "-DailyAt", "00:00",
        "-BootDelayMinutes", "60",
    ]


@pytest.mark.parametrize("job", [_monitor, _daily])
def test_only_known_scoped_actions(tmp_path, job):
    root = tmp_path / "source tree"
    args = job(root)
    command = host.task_arguments(root, args)
    assert command[command.index("-File") + 1:] == args
    assert "-NonInteractive" in command
    assert host.task_arguments(root, job(tmp_path)) is None
    assert host.task_arguments(root, args + ["-LaunchOnly"]) is None
    assert host.task_arguments(root, args[1:]) is None
    assert host.task_arguments(root, ["-Command", "exit 0"]) is None
    args[args.index("-DataRoot") + 1] = str(tmp_path)
    assert host.task_arguments(root, args) is None


def test_daily_cannot_change_service_or_skip_schedule(tmp_path):
    args = _daily(tmp_path)
    args[args.index("-QdrantUrl") + 1] = "http://example.org"
    assert host.task_arguments(tmp_path, args) is None
    args = _daily(tmp_path)
    args.remove("-Scheduled")
    assert host.task_arguments(tmp_path, args) is None


def test_reject_wrong_installation_and_missing_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "__file__", str(tmp_path / "tools/sync_task_host.py"))
    monkeypatch.chdir(tmp_path.parent)
    assert host.main(_daily(tmp_path)) == 64
    monkeypatch.chdir(tmp_path)
    assert host.main(_daily(tmp_path)) == 66


@pytest.mark.skipif(os.name != "nt", reason="Windows scheduler host")
@pytest.mark.parametrize("job", [_monitor, _daily])
def test_pythonw_no_visible_console_and_propagates_exit(tmp_path, job):
    # A disposable PS child and grandchild, no production task, registry or real data.
    root = tmp_path / "同步 test"
    (root / "tools").mkdir(parents=True)
    (root / "scripts").mkdir()
    launcher = shutil.copy(host.__file__, root / "tools")
    args = job(root)
    probe = (
        "import ctypes as c, sys; w=c.windll.kernel32.GetConsoleWindow; "
        "w.restype=c.c_void_p; h=w(); "
        "sys.exit(91 if h and c.windll.user32.IsWindowVisible(c.c_void_p(h)) else 2)"
    )
    Path(args[0]).write_text(
        f"& $env:PKAS_TEST_PYTHON -I -B -c '{probe}'\nexit $LASTEXITCODE\n",
        encoding="ascii",
    )
    result = subprocess.run(
        [str(Path(sys.executable).with_name("pythonw.exe")), "-I", "-B", launcher, *args],
        cwd=root,
        env={**os.environ, "PKAS_TEST_PYTHON": sys.executable},
        timeout=30,
        check=False,
    )
    assert result.returncode == 2  # Preserve an actual warning exit; do not invent success.


@pytest.mark.skipif(os.name != "nt", reason="Windows startup diagnostics")
@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("healthy", []),
        ("duplicate", ["duplicate_weport"]),
        ("other", ["unexpected_loopback_owner"]),
        ("profile", ["unexpected_loopback_owner"]),
        ("stale", ["stale_health_check"]),
        ("run", ["independent_logon_entry"]),
        ("visible", ["unexpected_task_host:PKAS-Continuity"]),
        ("unverified", ["daily_sync_unconfirmed"]),
        ("unreadable", ["check_failed:receipt"]),
    ],
)
def test_read_only_diagnostics(tmp_path, fault, expected):
    import json

    ps = shutil.which("powershell.exe")
    assert ps is not None
    check = Path(host.__file__).with_name("check_sync_startup.ps1")
    # Scope all Windows queries to synthetic objects. A helper is not a second main.
    script = r"""
    $fault = $env:PKAS_TEST_FAULT
    $project = Split-Path (Split-Path $env:PKAS_TEST_CHECK)
    function Get-Item {
        $key = [pscustomobject]@{}
        $key | Add-Member ScriptMethod GetValue {return $null}
        $key
    }
    function Test-Path { $true }
    function Get-Process { [pscustomobject]@{SessionId=3} }
    function Get-CimInstance {
        if ($args[0] -eq 'Win32_StartupCommand') {
            if ($fault -eq 'run') {
                [pscustomobject]@{Name='Weport';Command='Weport.exe --background';UserSID=$null}
            }
            return
        }
        $exe = Join-Path $env:LOCALAPPDATA 'Programs\Weport\Weport.exe'
        [pscustomobject]@{ProcessId=1;SessionId=3;ExecutablePath=$exe
            CommandLine='Weport.exe --user-data-dir=PRIVATE --background'}
        [pscustomobject]@{ProcessId=2;SessionId=3;ExecutablePath=$exe
            CommandLine='Weport.exe --type=gpu-process --user-data-dir=PRIVATE'}
        if ($fault -eq 'duplicate') {
            [pscustomobject]@{ProcessId=3;SessionId=3;ExecutablePath=$exe
                CommandLine='Weport.exe --background'}
        }
    }
    function Get-NetTCPConnection {
        $owner = if ($fault -eq 'other') { 2 } else { 1 }
        [pscustomobject]@{LocalPort=5031;LocalAddress='127.0.0.1';OwningProcess=$owner}
    }
    function Get-ScheduledTask {
        foreach($n in 'PKAS-Continuity','PKAS-Knowledge-Sync') {
            $file = if ($n -eq 'PKAS-Continuity') {'continuity.ps1'} else {'run_scheduled_sync.ps1'}
            $exe = Join-Path $project '.venv\Scripts\pythonw.exe'
            if ($fault -eq 'visible' -and $n -eq 'PKAS-Continuity') { $exe='powershell.exe' }
            $action = [pscustomobject]@{WorkingDirectory=$project;Execute=$exe
                Arguments=('-I -B "'+$project+'\tools\sync_task_host.py" "'+
                    $project+'\scripts\'+$file+'" -DataRoot PRIVATE')}
            [pscustomobject]@{TaskName=$n;State='Ready';Actions=@($action)}
        }
    }
    function Get-Content {
        if ($args[1] -like '*weflow-daily-import.json') {
            $selected = if ($fault -eq 'profile') { 'OTHER' } else { 'PRIVATE' }
            @{provider='weport';enabled=$true;transport='loopback-text-v1';profile=$selected
              application=(Join-Path $env:LOCALAPPDATA 'Programs\Weport\Weport.exe')} |
                ConvertTo-Json
            return
        }
        if ($fault -eq 'unreadable') { throw 'PRIVATE' }
        $at = [DateTimeOffset]::UtcNow
        if ($fault -eq 'stale') { $at=$at.AddHours(-2) }
        @{kind='continuity';recorded_at=$at.ToString('o');status='completed'
          counts=@{weport_ready=1;sync_ok=[int]($fault -ne 'unverified')}} | ConvertTo-Json
    }
    & $env:PKAS_TEST_CHECK
    exit $LASTEXITCODE
    """
    result = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command", script],
        env={**os.environ, "PKAS_TEST_CHECK": str(check), "PKAS_TEST_FAULT": fault},
        cwd=tmp_path,
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=30,
        check=False,
    )
    assert result.returncode == (2 if expected else 0), result.stderr
    assert json.loads(result.stdout) == {"ok": not expected, "issues": expected}
    assert b"PRIVATE" not in result.stdout + result.stderr

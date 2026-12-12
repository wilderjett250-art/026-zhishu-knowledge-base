from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PS5 = str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
          / "System32/WindowsPowerShell/v1.0/powershell.exe")


def quote(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


@pytest.mark.parametrize("same,locked", [(True, True), (False, True), (False, False)])
def test_pinned_runtime_reuses_identical_locked_files_but_not_changed_bytes(
    tmp_path: Path, same: bool, locked: bool,
) -> None:
    source = tmp_path / "source.exe"
    target = tmp_path / "target.exe"
    source.write_bytes(b"reviewed-pinned-runtime")
    target.write_bytes(source.read_bytes() if same else b"old-runtime")
    helper_source = (ROOT / "scripts/prepare_tauri_resources.ps1").read_text(encoding="utf-8-sig")
    helper = "function Copy-PinnedRuntimeFile {" + helper_source.split(
        "function Copy-PinnedRuntimeFile {", 1,
    )[1].split("function Get-PackagedPythonSourceFiles", 1)[0]
    command = "$handle=$null; $failed=$false; $errorCode=''; try { "
    if locked:
        command += ("$handle=[IO.File]::Open(" + quote(target)
                    + ",[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read); ")
    command += (
        "try { Copy-PinnedRuntimeFile -Source " + quote(source) + " -Destination "
        + quote(target) + " } catch {$failed=$true; $errorCode=$_.Exception.Message}; "
        "} finally {if($handle){$handle.Dispose()}}; "
        "@{failed=$failed;error=$errorCode} | ConvertTo-Json -Compress"
    )
    script = tmp_path / "copy-test.ps1"
    # Python can inherit a pwsh-only PSModulePath. Load the PS5 built-in module
    # explicitly so this test exercises the copy policy rather than module discovery.
    setup = ("$ErrorActionPreference='Stop'\nImport-Module (Join-Path $PSHOME "
             "'Modules\\Microsoft.PowerShell.Utility\\Microsoft.PowerShell.Utility.psd1')\n")
    script.write_text(setup + helper + command, encoding="utf-8-sig")
    result = subprocess.run(
        [PS5, "-NoProfile", "-NonInteractive", "-File", script],
        capture_output=True, text=True, check=False, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["failed"] is (locked and not same), observed
    assert target.read_bytes() == (b"old-runtime" if locked and not same else source.read_bytes())

#Requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$Install,
    [switch]$ObserveOnly,
    [string]$DataRoot = '',
    [string]$RuntimeRoot = ''
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'resolve_sync_runtime.ps1')
$ctx = Resolve-PkasSyncRuntime -ProjectRoot $root -DataRoot $DataRoot -RuntimeRoot $RuntimeRoot
$DataRoot = $ctx.DataRoot
$taskName = 'PKAS-Continuity'
$mainName = 'PKAS-Knowledge-Sync'
& (Join-Path $PSScriptRoot 'assert_windows_autostart_allowed.ps1') -ProjectRoot $root -DataRoot $DataRoot
$opts = Get-Content -LiteralPath (Join-Path $DataRoot 'config\continuity.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($opts.enabled -isnot [bool] -or !$opts.enabled -or $opts.version -ne 1) { exit 0 }
if (!(Test-Path -LiteralPath (Join-Path $DataRoot 'index\pkas.sqlite') -PathType Leaf)) { throw 'No original data root' }
$main = Get-ScheduledTask -TaskName $mainName
$runner = Join-Path $PSScriptRoot 'run_scheduled_sync.ps1'
if ($main.Actions.Count -ne 1 -or $main.State -eq 'Disabled' -or
    $main.Actions[0].WorkingDirectory.TrimEnd('\') -ne $root -or
    !$main.Actions[0].Arguments.Contains('"' + $runner + '"') -or
    !$main.Actions[0].Arguments.Contains('"' + $DataRoot + '"')) { throw 'Unexpected daily task' }
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if ($Install) {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) { throw 'Task already exists' }
    $who = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $arg = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $PSCommandPath +
       '" -DataRoot "' + $DataRoot + '" -RuntimeRoot "' + $ctx.RuntimeRoot + '"'
    $action = New-ScheduledTaskAction -Execute $ps -Argument $arg -WorkingDirectory $root
    $login = New-ScheduledTaskTrigger -AtLogOn -User $who
    $login.Delay = 'PT45S'
    $timer = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(15)) -RepetitionInterval (New-TimeSpan -Minutes 15)
    $user = New-ScheduledTaskPrincipal -UserId $who -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Hidden -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 14)
    Register-ScheduledTask -TaskName $taskName -Action $action -Principal $user -Settings $settings -Trigger @($login,$timer) -Description 'PKAS authorized loopback recovery, receipt verification and local incremental vectors.' | Out-Null
    return
}

$env:PKAS_PROJECT_ROOT = $root
$env:PKAS_DATA_ROOT = $DataRoot
$env:PYTHONPATH = Join-Path $root 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PKAS_QDRANT_URL = 'http://127.0.0.1:6333'
if ($ctx.Packaged) { $env:PKAS_ENV_FILE = Join-Path $DataRoot 'config\.env' }
$recovered = 0
function Listeners([int]$port) {
    Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
}
function Test-Vector {
    $ports = @(Listeners 6333)
    if ($ports.Count -ne 1 -or $ports[0].LocalAddress -ne '127.0.0.1') { return $false }
    $process = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $ports[0].OwningProcess)
    if (!$process -or !$process.ExecutablePath) { return $false }
    $known = Join-Path $root 'runtime\qdrant\qdrant.exe'
    $config = Join-Path $DataRoot 'runs\qdrant.generated.yaml'
    if (!$process.CommandLine.Contains($config)) {
        # The desktop supplies its storage via environment. Match the
        # same binary, both live process IDs and the scoped storage receipt.
        $owner = Join-Path $DataRoot 'runtime\qdrant-owner.json'
        if (!(Test-Path -LiteralPath $owner -PathType Leaf)) { return $false }
        try {
            $info = Get-Content -LiteralPath $owner -Raw -Encoding UTF8 | ConvertFrom-Json
            return ($info.pid -eq $process.ProcessId -and $info.parent -eq $process.ParentProcessId -and
                $info.storage -eq (Join-Path $DataRoot 'qdrant\storage').Replace('\\?\','') -and
                (Get-FileHash -LiteralPath $process.ExecutablePath).Hash -eq (Get-FileHash -LiteralPath $known).Hash)
        } catch { return $false }
    }
    if ($process.ExecutablePath -ne $known) { return $false }
    $storage = (Join-Path $DataRoot 'qdrant\storage').Replace('\','/')
    return (Get-Content -LiteralPath $config -Encoding UTF8) -contains ('  storage_path: ' + $storage)
}
function Restore-Weport {
    $state = Get-Content -LiteralPath (Join-Path $DataRoot 'config\weflow-daily-import.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.enabled -isnot [bool] -or !$state.enabled -or $state.provider -ne 'weport' -or
        $state.privacy -ne 'restricted' -or $state.transport -ne 'loopback-text-v1') { return }
    $app = Join-Path $env:LOCALAPPDATA 'Programs\Weport\Weport.exe'
    $asar = Join-Path (Split-Path -Parent $app) 'resources\app.asar'
    $profile = [string]$state.profile
    if ($state.application -ne $app -or $profile -notmatch '^[a-zA-Z]:\\[^"]+$' -or
        $profile -match '\.\.|[\r\n]' -or !(Test-Path -LiteralPath (Join-Path $profile 'Weport-config.json') -PathType Leaf) -or
        (Get-FileHash -LiteralPath $app).Hash -ne $state.exe_sha256 -or
        (Get-FileHash -LiteralPath $asar).Hash -ne $state.asar_sha256) { return }
    $arg = '--user-data-dir=' + $profile
    foreach ($p in Get-CimInstance Win32_Process -Filter "Name='Weport.exe'") {
        if ($p.ExecutablePath -eq $app -and $p.CommandLine.Replace('"','').Contains($arg)) { return }
    }
    Start-Process -FilePath $app -WorkingDirectory (Split-Path -Parent $app) -ArgumentList @(('"' + $arg + '"'),'--background') -WindowStyle Hidden
    $until = (Get-Date).AddSeconds(40)
    while ((Get-Date) -lt $until) {
        if (@(Listeners 5031).Count) { $script:recovered++; return }
        Start-Sleep -Milliseconds 800
    }
}

if (!$ObserveOnly) {
    if (!@(Listeners 5031).Count) {
        try { Restore-Weport } catch { Write-Warning 'Weport launch failed; checking actual state.' }
    }
    if (!@(Listeners 6333).Count -and !@(Listeners 6334).Count -and
        (Test-Path -LiteralPath (Join-Path $DataRoot 'qdrant\storage\collections\pkas_chunks_v1'))) {
        $exe = Join-Path $root 'runtime\qdrant\qdrant.exe'
        if (!(Get-Process -Name qdrant -ErrorAction SilentlyContinue | Where-Object Path -eq $exe)) {
            try {
                # Run the helper in this shell: the long-lived sidecar must not
                # inherit a nested PowerShell stdout pipe and hold up the check.
                & (Join-Path $PSScriptRoot 'start_qdrant.ps1') -ProjectRoot $root -DataRoot $DataRoot | Out-Null
                if (Test-Vector) { $recovered++ }
            } catch { Write-Warning 'Qdrant not ready; verifying the listener.' }
        }
    }
}
$busy = @(Get-ScheduledTask -TaskName "$mainName*" | Where-Object State -eq 'Running').Count -gt 0
$params = @('-B','-m','pkas.continuity','--recovered',[string]$recovered)
if (Test-Vector) { $params += '--owned-vector' }
if ($busy) { $params += '--busy' }
$result = & $ctx.Python @params
if ($LASTEXITCODE) { throw 'PKAS health check failed' }
$report = ($result -join '') | ConvertFrom-Json
$result
if (!$ObserveOnly -and !$busy -and $report.due -and $report.ready) {
    Start-ScheduledTask -TaskName $mainName
}
if ($report.status -eq 'warning') { exit 2 }

#Requires -Version 5.1
# Read-only, for the default source deployment using sync_task_host.py.
# Only aggregate state is printed. Never print arguments, paths or chat data.
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$issues = [Collections.Generic.List[string]]::new()
$phase = 'logon'
try {
    $run = Get-Item -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    $registered = $null -ne $run.GetValue('Weport') -or $null -ne $run.GetValue('WeFlow')
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $login = @(Get-CimInstance Win32_StartupCommand | Where-Object {
        (!$_.UserSID -or $_.UserSID -in @($sid, 'S-1-5-18', 'S-1-5-32-545')) -and
        ($_.Name -match '^(Weport|WeFlow|Start_Weixin_WeFlow)$' -or
         $_.Command -match '(?i)(?:^|[\\ "/])(?:Weport|WeFlow)\.exe(?:[" ]|$)')
    })
    if ($registered -or $login.Count) { $issues.Add('independent_logon_entry') }

    $phase = 'source'
    $app = Join-Path $env:LOCALAPPDATA 'Programs\Weport\Weport.exe'
    $source = Join-Path $project 'data\config\weflow-daily-import.json'
    $cfg = Get-Content -LiteralPath $source -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.enabled -isnot [bool] -or !$cfg.enabled -or $cfg.provider -ne 'weport' -or
        $cfg.transport -ne 'loopback-text-v1' -or $cfg.application -ne $app -or
        [string]::IsNullOrWhiteSpace($cfg.profile)) { $issues.Add('source_not_managed') }
    $profileArg = '(?:^|\s)--user-data-dir=' + [regex]::Escape([string]$cfg.profile) + '(?=\s|$)'
    $phase = 'process'
    $session = (Get-Process -Id $PID).SessionId
    $mains = @(Get-CimInstance Win32_Process -Filter "Name='Weport.exe'" | Where-Object {
        $_.SessionId -eq $session -and $_.CommandLine -notmatch '(?:^|\s)"?--type='
    })
    if (!$mains.Count) { $issues.Add('weport_not_running') }
    if ($mains.Count -gt 1) { $issues.Add('duplicate_weport') }
    $owners = @($mains | Where-Object {
        $_.ExecutablePath -eq $app -and ([string]$_.CommandLine).Replace('"','') -match $profileArg
    })
    $listeners = @(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq 5031)
    if (!$listeners.Count) {
        $issues.Add('loopback_unavailable')
    } elseif ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1' -or
        $listeners[0].OwningProcess -notin $owners.ProcessId) {
        $issues.Add('unexpected_loopback_owner')
    }

    $phase = 'scheduler'
    $tasks = @(Get-ScheduledTask -TaskPath '\' -TaskName 'PKAS-*')
    $launcher = Join-Path $project '.venv\Scripts\pythonw.exe'
    $wrapper = Join-Path $PSScriptRoot 'sync_task_host.py'
    if (!(Test-Path -LiteralPath $launcher -PathType Leaf) -or
        !(Test-Path -LiteralPath $wrapper -PathType Leaf)) { $issues.Add('host_missing') }
    $main = 'PKAS-Knowledge-Sync'
    $guard = 'PKAS-Continuity'
    foreach ($name in @($main, $guard, "$main-CatchUp")) {
        $job = @($tasks | Where-Object TaskName -eq $name)
        if (!$job.Count -and $name -eq "$main-CatchUp") { continue }
        if ($job.Count -ne 1 -or $job[0].State -eq 'Disabled') {
            $issues.Add("task_unavailable:$name")
            continue
        }
        $act = $job[0].Actions
        $script = if ($name -eq $guard) { 'continuity.ps1' } else { 'run_scheduled_sync.ps1' }
        $prefix = '-I -B "' + $wrapper + '" "' + (Join-Path $project "scripts\$script") + '" '
        if ($act.Count -ne 1 -or $act[0].Execute -ne $launcher -or
            $act[0].WorkingDirectory -ne $project -or
            !([string]$act[0].Arguments).StartsWith($prefix)) {
            $issues.Add("unexpected_task_host:$name")
        }
    }

    $phase = 'receipt'
    $receipt = Join-Path $project 'data\runs\diagnostics\continuity\latest.json'
    $recent = Get-Content -LiteralPath $receipt -Raw -Encoding UTF8 | ConvertFrom-Json
    $when = [DateTimeOffset]$recent.recorded_at
    $age = ([DateTimeOffset]::UtcNow - $when).TotalMinutes
    if ($recent.kind -ne 'continuity' -or $age -gt 35 -or $age -lt -1) {
        $issues.Add('stale_health_check')
    }
    if ($recent.counts.weport_ready -ne 1) { $issues.Add('weport_not_verified') }
    if ($recent.counts.sync_ok -ne 1) { $issues.Add('daily_sync_unconfirmed') }
    if ($recent.status -ne 'completed') { $issues.Add('health_check_incomplete') }
} catch {
    $issues.Add("check_failed:$phase")
}
[pscustomobject]@{
    ok = $issues.Count -eq 0
    issues = $issues.ToArray()
} | ConvertTo-Json -Compress
if ($issues.Count) { exit 2 }
exit 0

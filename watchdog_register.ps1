# Stockcy watchdog - Windows Task Scheduler registration (every 3 min, hidden, also on battery)
# Usage: called by the register/unregister .bat files.  -Remove to unregister.
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$name = 'Stockcy Watchdog'
$root = $PSScriptRoot

if ($Remove) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "[OK] '$name' removed."
    exit 0
}

$pyw = Join-Path $root 'venv\Scripts\pythonw.exe'
$script = Join-Path $root 'watchdog.py'
if (-not (Test-Path $pyw)) { Write-Host "[ERROR] not found: $pyw"; exit 1 }

$action = New-ScheduledTaskAction -Execute $pyw -Argument ('"' + $script + '"') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 3)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Stockcy: restart backend/frontend/proxy/tunnel when down' -Force | Out-Null

$t = Get-ScheduledTask -TaskName $name
$info = Get-ScheduledTaskInfo -TaskName $name
Write-Host "[OK] '$name' registered. state=$($t.State) next=$($info.NextRunTime)"

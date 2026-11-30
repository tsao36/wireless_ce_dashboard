#Requires -RunAsAdministrator
param(
    [ValidateRange(1, 365)]
    [int]$IntervalDays = 2
)

$ErrorActionPreference = "Stop"
$TaskName = "Wireless CE Loading Quality Monitor"
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Action = New-ScheduledTaskAction -Execute (Join-Path $ScriptRoot "run_loading_quality_monitor.bat") -WorkingDirectory $ScriptRoot
$Trigger = New-ScheduledTaskTrigger -Daily -DaysInterval $IntervalDays -At (Get-Date).Date.AddHours(8)
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType InteractiveToken
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger `
    -Principal $Principal -Settings $Settings -Force | Out-Null
Write-Host "Registered '$TaskName' every $IntervalDays day(s) at 8:00 AM."
Write-Host "Logs: $(Join-Path $ScriptRoot 'logs\loading_quality_monitor_*.log')"

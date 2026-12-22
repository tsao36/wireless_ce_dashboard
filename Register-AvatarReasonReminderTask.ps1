param(
    [ValidatePattern("^([01]\d|2[0-3]):[0-5]\d$")]
    [string]$Time = "17:00",
    [ValidateRange(1, 365)]
    [int]$DaysInterval = 2
)

$ErrorActionPreference = "Stop"
$TaskName = "Wireless CE AVATAR Reason Reminder"
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Action = New-ScheduledTaskAction -Execute (Join-Path $ScriptRoot "run_avatar_reason_reminder.bat") `
    -WorkingDirectory $ScriptRoot
$Trigger = New-ScheduledTaskTrigger -Daily -DaysInterval $DaysInterval -At $Time
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger `
    -Principal $Principal -Settings $Settings -Force | Out-Null
Write-Host "Registered '$TaskName' every $DaysInterval day(s) at $Time."
Write-Host "Logs: $(Join-Path $ScriptRoot 'logs\avatar_reason_reminder_*.log')"

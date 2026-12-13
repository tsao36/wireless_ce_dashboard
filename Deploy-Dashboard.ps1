param([switch]$CheckOnly)

$ErrorActionPreference = 'Stop'
$port = 8010
$healthUrl = "http://127.0.0.1:$port/api/dates"

function Get-DashboardListener {
    $listeners = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1') {
        throw "Expected one loopback dashboard listener on port $port; found $($listeners.Count)."
    }
    return $listeners[0]
}

function Test-DashboardHealth {
    $response = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 5
    if ($null -eq $response.dates) {
        throw 'Dashboard health response did not contain dates.'
    }
}

function Test-DashboardProcess($listener) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
    if ($process.Name -ne 'python.exe' -or $process.CommandLine -notmatch '(^|[\\/\s"''])loading_dashboard\.py([\s"'']|$)') {
        throw 'The listener is not a verified loading_dashboard.py process.'
    }
}

$listener = Get-DashboardListener
Test-DashboardHealth
if ($CheckOnly) {
    Write-Host 'Shared dashboard is responding.'
    return
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an administrator PowerShell window.'
}

Test-DashboardProcess $listener

$previousPid = $listener.OwningProcess
Stop-Process -Id $previousPid -Force -ErrorAction Stop
$deadline = [DateTime]::UtcNow.AddSeconds(90)
while ([DateTime]::UtcNow -lt $deadline) {
    Start-Sleep -Seconds 2
    try {
        $current = Get-DashboardListener
        if ($current.OwningProcess -ne $previousPid) {
            Test-DashboardProcess $current
            Test-DashboardHealth
            Write-Host 'Shared dashboard restarted and is responding.'
            return
        }
    } catch {
        continue
    }
}
throw 'The dashboard did not restart within 90 seconds. Check its supervisor and logs\loading_dashboard.log.'
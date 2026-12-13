$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$DashboardUrl = "http://127.0.0.1:8010/"
$BatchPath = Join-Path $Root "run_loading_dashboard.bat"
$DeployPath = Join-Path $Root "Deploy-Dashboard.ps1"
$TaskName = "Wireless CE Dashboard Backend"

function Test-DashboardReady {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $task = $client.ConnectAsync("127.0.0.1", 8010)
        return $task.Wait(750) -and $client.Connected
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

if (Test-DashboardReady) {
    & $DeployPath
} else {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        Start-ScheduledTask -TaskName $TaskName
    } elseif (Test-Path $BatchPath) {
        Start-Process -FilePath $BatchPath -WorkingDirectory $Root -WindowStyle Hidden
    } else {
        throw "Dashboard launcher not found: $BatchPath"
    }

    $ready = $false
    for ($attempt = 0; $attempt -lt 180; $attempt++) {
        Start-Sleep -Milliseconds 500
        if (Test-DashboardReady) {
            try {
                & $DeployPath -CheckOnly
                $ready = $true
                break
            } catch {
                continue
            }
        }
    }
    if (-not $ready) {
        $logPath = Join-Path $Root "logs\loading_dashboard.log"
        throw "Dashboard did not start on port 8010. Check: $logPath"
    }
}

Start-Process $DashboardUrl

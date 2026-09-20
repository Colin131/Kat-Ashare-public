# KAT-Ashare dashboard task launcher.
# The launcher stays attached to dashboard.py so Task Scheduler can observe
# every exit and apply its restart policy. It never inspects or stops another
# project, and the dashboard itself exclusively owns port 8766.
$ErrorActionPreference = 'Continue'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$PSDefaultParameterValues['*:Encoding'] = 'utf8'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = if ($env:KAT_ASHARE_PYTHON) {
    $env:KAT_ASHARE_PYTHON
} else {
    (Get-Command python.exe -ErrorAction Stop).Source
}
$dashboard = Join-Path $root 'scripts\dashboard.py'
$logDir = Join-Path $root 'state\worker_logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:KAT_ASHARE_DASHBOARD_PORT = '8766'

function Write-SupervisorLog {
    param([Parameter(Mandatory = $true)][string]$Message)
    $date = Get-Date -Format 'yyyy-MM-dd'
    $log = Join-Path $logDir "scheduler_ashare-dashboard-supervisor_${date}.log"
    Add-Content -LiteralPath $log -Encoding UTF8 -Value $Message
}

$restartDelaySeconds = 5
$healthIntervalSeconds = 5
$healthTimeoutSeconds = 3
$healthFailureThreshold = 3
$startupGraceSeconds = 20
$occupiedPortRetrySeconds = 30
$fastExitRetrySeconds = 30

function Test-DashboardPortOccupied {
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $attempt = $client.ConnectAsync('127.0.0.1', 8766)
        return $attempt.Wait(1000) -and $client.Connected
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

function Test-DashboardHealth {
    param([Parameter(Mandatory = $true)][int]$ExpectedPid)
    try {
        $response = Invoke-WebRequest `
            -UseBasicParsing `
            -Uri 'http://127.0.0.1:8766/healthz' `
            -TimeoutSec $healthTimeoutSeconds
        if ($response.StatusCode -ne 200) {
            return $false
        }
        $payload = $response.Content | ConvertFrom-Json -ErrorAction Stop
        return ($payload.status -in @('ok', 'degraded')) -and
            ($payload.instance_pid -eq $ExpectedPid)
    } catch {
        return $false
    }
}

Write-SupervisorLog -Message "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === DASHBOARD SUPERVISOR START ==="
Write-SupervisorLog -Message "root=$root python=$python port=8766 restart_delay_seconds=$restartDelaySeconds health_interval_seconds=$healthIntervalSeconds health_failure_threshold=$healthFailureThreshold"

while ($true) {
    if (Test-DashboardPortOccupied) {
        Write-SupervisorLog -Message "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] dashboard_port_occupied port=8766 action=wait_without_launch retry_in_seconds=$occupiedPortRetrySeconds"
        Start-Sleep -Seconds $occupiedPortRetrySeconds
        continue
    }
    $launchStamp = Get-Date -Format 'yyyyMMdd_HHmmss_fff'
    $stdoutLog = Join-Path $logDir "dashboard_ashare_${launchStamp}.port8766.stdout.log"
    $stderrLog = Join-Path $logDir "dashboard_ashare_${launchStamp}.port8766.stderr.log"
    $child = Start-Process `
        -FilePath $python `
        -ArgumentList @("`"$dashboard`"") `
        -WorkingDirectory $root `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog `
        -PassThru
    Write-SupervisorLog -Message "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] dashboard_launch pid=$($child.Id) stdout=$stdoutLog stderr=$stderrLog"

    $startedAt = Get-Date
    $consecutiveHealthFailures = 0
    $healthyLogged = $false
    while (-not $child.HasExited) {
        $healthy = Test-DashboardHealth -ExpectedPid $child.Id
        if ($healthy) {
            $consecutiveHealthFailures = 0
            if (-not $healthyLogged) {
                Write-SupervisorLog -Message "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] dashboard_healthy pid=$($child.Id)"
                $healthyLogged = $true
            }
        } elseif (((Get-Date) - $startedAt).TotalSeconds -ge $startupGraceSeconds) {
            $consecutiveHealthFailures += 1
            Write-SupervisorLog -Message "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] dashboard_health_failed pid=$($child.Id) consecutive=$consecutiveHealthFailures threshold=$healthFailureThreshold"
            if ($consecutiveHealthFailures -ge $healthFailureThreshold) {
                Write-SupervisorLog -Message "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] dashboard_health_threshold_reached pid=$($child.Id) action=stop_exact_child"
                Stop-Process -Id $child.Id -Force -ErrorAction SilentlyContinue
                break
            }
        }
        Start-Sleep -Seconds $healthIntervalSeconds
    }

    try {
        $child.WaitForExit()
        $rc = $child.ExitCode
    } catch {
        $rc = 1
    }
    $delay = $restartDelaySeconds
    if (((Get-Date) - $startedAt).TotalSeconds -lt $startupGraceSeconds) {
        $delay = $fastExitRetrySeconds
    }
    Write-SupervisorLog -Message "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] dashboard_exit=$rc supervisor_restart_in_seconds=$delay"
    $child.Dispose()
    Start-Sleep -Seconds $delay
}

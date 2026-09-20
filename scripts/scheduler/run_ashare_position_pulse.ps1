# KAT-Ashare worker launcher: ashare_position_pulse
$ErrorActionPreference = 'Continue'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$PSDefaultParameterValues['*:Encoding'] = 'utf8'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = if ($env:KAT_ASHARE_PYTHON) { $env:KAT_ASHARE_PYTHON } else { (Get-Command python.exe -ErrorAction Stop).Source }
$date = Get-Date -Format yyyy-MM-dd
$logDir = "$root\state\worker_logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
$scheduler_log = "$logDir\scheduler_ashare_position_pulse_$date.log"

Add-Content -Path $scheduler_log -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === LAUNCH ===" -Encoding utf8
$gateOutput = & $python "$root\scripts\workers\trading_day_gate.py" --worker 'ashare-position-pulse' 2>&1 | Out-String
$gateRc = $LASTEXITCODE
Add-Content -Path $scheduler_log -Value $gateOutput.TrimEnd() -Encoding utf8
if ($gateRc -in 10, 11) {
    Add-Content -Path $scheduler_log -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] SAFE_NOOP calendar_gate_exit=$gateRc worker_not_started=true exit=0" -Encoding utf8
    exit 0
}
if ($gateRc -ne 0) {
    Add-Content -Path $scheduler_log -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR calendar_gate_exit=$gateRc worker_not_started=true" -Encoding utf8
    exit $gateRc
}
$workerOutput = & $python "$root\scripts\workers\ashare_position_pulse.py" 2>&1 | Out-String
$rc = $LASTEXITCODE
Add-Content -Path $scheduler_log -Value $workerOutput.TrimEnd() -Encoding utf8
Add-Content -Path $scheduler_log -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] exit=$rc" -Encoding utf8
exit $rc

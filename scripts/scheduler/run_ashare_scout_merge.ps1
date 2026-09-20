$ErrorActionPreference = 'Continue'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$PSDefaultParameterValues['*:Encoding'] = 'utf8'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$date = Get-Date -Format 'yyyy-MM-dd'
$logDir = Join-Path $root 'state\worker_logs'
$log = Join-Path $logDir "scheduler_ashare-scout-merge_${date}.log"

if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

Add-Content -LiteralPath $log -Encoding UTF8 -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === SIX SCOUT MERGE ==="
$gateOutput = & python "$root\scripts\workers\trading_day_gate.py" --worker 'ashare-scout-merge' 2>&1 | Out-String
$gateRc = $LASTEXITCODE
Add-Content -LiteralPath $log -Encoding UTF8 -Value $gateOutput.TrimEnd()
if ($gateRc -in 10, 11) {
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] SAFE_NOOP calendar_gate_exit=$gateRc merge_not_started=true exit=0"
    exit 0
}
if ($gateRc -ne 0) {
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR calendar_gate_exit=$gateRc merge_not_started=true"
    exit $gateRc
}
$output = & python "$root\scripts\multi_scout_merge.py" merge 2>&1 | Out-String
$rc = $LASTEXITCODE
Add-Content -LiteralPath $log -Encoding UTF8 -Value $output.TrimEnd()
Add-Content -LiteralPath $log -Encoding UTF8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] exit=$rc"
exit $rc

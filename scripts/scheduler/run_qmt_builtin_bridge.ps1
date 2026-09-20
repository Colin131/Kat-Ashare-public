# KAT-Ashare full-QMT built-in read-only bridge receiver.
$ErrorActionPreference = 'Continue'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$policyPath = Join-Path $root 'state\account_truth_policy.json'
if (Test-Path -LiteralPath $policyPath) {
    $policy = Get-Content -Raw -Encoding UTF8 -LiteralPath $policyPath | ConvertFrom-Json
    if ($policy.mode -eq 'COLIN_CONFIRMED_INTERNAL_LEDGER' -and $policy.qmt_sync_enabled -eq $false) {
        Write-Output 'QMT bridge disabled by state/account_truth_policy.json; no QMT read or canonical write.'
        exit 0
    }
}
$python = if ($env:KAT_ASHARE_PYTHON) { $env:KAT_ASHARE_PYTHON } else { (Get-Command python.exe -ErrorAction Stop).Source }
$date = Get-Date -Format 'yyyy-MM-dd'
$logDir = Join-Path $root 'state\worker_logs'
$log = Join-Path $logDir "scheduler_ashare-qmt-readonly-bridge_${date}.log"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
Add-Content -LiteralPath $log -Encoding UTF8 -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === FULL QMT BUILT-IN READ-ONLY BRIDGE ==="
$output = & $python "$root\scripts\qmt_bridge_worker.py" 2>&1 | Out-String
$rc = $LASTEXITCODE
Add-Content -LiteralPath $log -Encoding UTF8 -Value $output.TrimEnd()
Add-Content -LiteralPath $log -Encoding UTF8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] exit=$rc"
exit $rc

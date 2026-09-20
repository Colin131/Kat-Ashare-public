param(
    [switch]$Preflight,
    [int]$MaxWorkers = 0
)

# Dedicated launcher for the independent daily holdings review group.  It does
# not call the trading-day gate because Colin explicitly requires calendar-day
# execution, including weekends and holidays.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$PSDefaultParameterValues['*:Encoding'] = 'utf8'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = if ($env:KAT_ASHARE_PYTHON) { $env:KAT_ASHARE_PYTHON } else { (Get-Command python.exe -ErrorAction Stop).Source }
$date = Get-Date -Format 'yyyy-MM-dd'
$logDir = Join-Path $root 'state\worker_logs'
$schedulerLog = Join-Path $logDir "scheduler_ashare-holdings-daily-review_${date}.log"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:LANG = 'zh_CN.UTF-8'
if (-not $env:KAT_TUSHARE_PROXY_POLICY) {
    $env:KAT_TUSHARE_PROXY_POLICY = 'auto'
}

$arguments = @('-X', 'utf8', (Join-Path $root 'scripts\workers\holdings_review_dispatch.py'), '--root', $root)
if ($Preflight) {
    $arguments += '--preflight'
}
if ($MaxWorkers -gt 0) {
    $arguments += @('--max-workers', "$MaxWorkers")
}

Add-Content -LiteralPath $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] START preflight=$Preflight"
& $python @arguments
$rc = $LASTEXITCODE
Add-Content -LiteralPath $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] END exit=$rc"
exit $rc

param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$')]
    [string]$WorkerName,

    [Parameter(Mandatory = $true)]
    [string]$ScriptPath
)

$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$PSDefaultParameterValues['*:Encoding'] = 'utf8'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = if ($env:KAT_ASHARE_PYTHON) { $env:KAT_ASHARE_PYTHON } else { (Get-Command python.exe -ErrorAction Stop).Source }
$script = (Resolve-Path (Join-Path $root $ScriptPath)).Path
$scriptsRoot = (Resolve-Path (Join-Path $root 'scripts')).Path + [IO.Path]::DirectorySeparatorChar
if (-not $script.StartsWith($scriptsRoot, [StringComparison]::OrdinalIgnoreCase) -or [IO.Path]::GetExtension($script) -ne '.py') {
    throw "ScriptPath must resolve to a Python file below the KAT-Ashare scripts directory"
}

$date = Get-Date -Format 'yyyy-MM-dd'
$logDir = Join-Path $root 'state\worker_logs'
$log = Join-Path $logDir "scheduler_${WorkerName}_${date}.log"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:LANG = 'zh_CN.UTF-8'
if (-not $env:KAT_TUSHARE_PROXY_POLICY) {
    $env:KAT_TUSHARE_PROXY_POLICY = 'auto'
}

Add-Content -LiteralPath $log -Encoding UTF8 -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === TRADING DAY PYTHON LAUNCH worker=$WorkerName ==="
$gateOutput = & $python "$root\scripts\workers\trading_day_gate.py" --worker $WorkerName 2>&1 | Out-String
$gateRc = $LASTEXITCODE
Add-Content -LiteralPath $log -Encoding UTF8 -Value $gateOutput.TrimEnd()
if ($gateRc -in 10, 11) {
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] SAFE_NOOP calendar_gate_exit=$gateRc worker_not_started=true exit=0"
    exit 0
}
if ($gateRc -ne 0) {
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR calendar_gate_exit=$gateRc worker_not_started=true"
    exit $gateRc
}

$workerOutput = & $python $script 2>&1 | Out-String
$rc = $LASTEXITCODE
Add-Content -LiteralPath $log -Encoding UTF8 -Value $workerOutput.TrimEnd()
Add-Content -LiteralPath $log -Encoding UTF8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] exit=$rc"
exit $rc

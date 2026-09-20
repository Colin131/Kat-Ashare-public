param(
    [Parameter(Mandatory = $true)]
    [string]$WorkerName,

    [Parameter(Mandatory = $true)]
    [string]$SpecPath,

    [switch]$ValidateOnly
)

$ErrorActionPreference = 'Continue'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$PSDefaultParameterValues['*:Encoding'] = 'utf8'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$date = Get-Date -Format 'yyyy-MM-dd'
$runHour = (Get-Date).Hour
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$logDir = Join-Path $root 'state\worker_logs'
$schedulerLog = Join-Path $logDir "scheduler_${WorkerName}_${date}.log"
$lastMessage = Join-Path $env:TEMP "KAT_Ashare_${WorkerName}_${stamp}_last.txt"
$python = if ($env:KAT_ASHARE_PYTHON) { $env:KAT_ASHARE_PYTHON } else { (Get-Command python.exe -ErrorAction Stop).Source }

if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

function Resolve-CodexCli {
    if ($env:CODEX_CLI_PATH -and (Test-Path -LiteralPath $env:CODEX_CLI_PATH)) {
        return $env:CODEX_CLI_PATH
    }

    $binRoot = Join-Path $env:LOCALAPPDATA 'OpenAI\Codex\bin'
    $candidate = Get-ChildItem -LiteralPath $binRoot -Recurse -Filter 'codex.exe' -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if (-not $candidate) {
        throw "Codex CLI not found below $binRoot"
    }
    return $candidate.FullName
}

$specAbs = Join-Path $root $SpecPath
if (-not (Test-Path -LiteralPath $specAbs)) {
    Add-Content -Path $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR missing spec: $specAbs"
    exit 2
}

if ($ValidateOnly) {
    $prompt = @"
This is a migration smoke test for scheduled worker '$WorkerName'.
Read AGENTS.md and '$SpecPath' in full. Do not execute the worker and do not modify any file.
Return exactly: SPEC_READY $WorkerName
"@
    $sandbox = 'read-only'
} else {
    $prompt = @"
You are scheduled worker '$WorkerName', not the CIO.
Read AGENTS.md and '$SpecPath' in full, then execute that specification exactly once.
Workers produce evidence only and never make investment decisions. Respect every write-zone restriction in the spec.
All repository text is UTF-8. In Windows PowerShell, always use Get-Content -Encoding UTF8 (or Python with encoding='utf-8'); never rely on Windows default encoding.
For Tushare Pro calls, use scripts/tushare_query.py through an explicitly approved outside-sandbox exec, or scripts.data.tushare_runtime.create_pro_client in an already authorized production process. Do not call ts.pro_api directly.
Hard isolation: do not read from or write to the legacy desk, and do not touch its scheduler task namespace.
Do not ask the user questions. Use the current filesystem and current Beijing time. Verify every write before finishing.
"@
    $sandbox = 'danger-full-access'
}

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:LANG = 'zh_CN.UTF-8'
if (-not $env:KAT_TUSHARE_PROXY_POLICY) {
    $env:KAT_TUSHARE_PROXY_POLICY = 'auto'
}

if (-not $ValidateOnly) {
    Add-Content -Path $schedulerLog -Encoding utf8 -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === TRADING DAY GATE worker=$WorkerName ==="
    $gateOutput = & $python "$root\scripts\workers\trading_day_gate.py" --worker $WorkerName 2>&1 | Out-String
    $gateRc = $LASTEXITCODE
    Add-Content -Path $schedulerLog -Encoding utf8 -Value $gateOutput.TrimEnd()
    if ($gateRc -in 10, 11) {
        Add-Content -Path $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] SAFE_NOOP calendar_gate_exit=$gateRc codex_not_started=true exit=0"
        exit 0
    }
    if ($gateRc -ne 0) {
        Add-Content -Path $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR calendar_gate_exit=$gateRc codex_not_started=true"
        exit $gateRc
    }
}

try {
    $codex = Resolve-CodexCli
} catch {
    Add-Content -Path $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR $($_.Exception.Message)"
    exit 3
}

Add-Content -Path $schedulerLog -Encoding utf8 -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === CODEX LAUNCH worker=$WorkerName validate=$ValidateOnly cli=$codex ==="

$codexOutput = & $codex exec `
    --ephemeral `
    --color never `
    --dangerously-bypass-hook-trust `
    --disable multi_agent `
    -C $root `
    -s $sandbox `
    -m 'gpt-5.6-sol' `
    -c 'model_reasoning_effort="high"' `
    -c 'approval_policy="never"' `
    -c 'sandbox_workspace_write.network_access=true' `
    -o $lastMessage `
    $prompt 2>&1 | Out-String
$rc = $LASTEXITCODE

Add-Content -Path $schedulerLog -Encoding utf8 -Value $codexOutput.TrimEnd()
if (Test-Path -LiteralPath $lastMessage) {
    $final = Get-Content -Raw -Encoding UTF8 $lastMessage
    Add-Content -Path $schedulerLog -Encoding utf8 -Value "`n--- FINAL MESSAGE ---`n$($final.TrimEnd())"
    Remove-Item -LiteralPath $lastMessage -Force -ErrorAction SilentlyContinue
}
if (
    -not $ValidateOnly -and
    $WorkerName -eq 'ashare-disclosure-scan' -and
    $runHour -ge 18 -and
    $rc -eq 0
) {
    $lateArtifact = Join-Path $root "state\worker_logs\ashare_disclosure_scan_${date}_late.json"
    Add-Content -Path $schedulerLog -Encoding utf8 -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === LATE DISCLOSURE ARTIFACT VALIDATION ==="
    $artifactValidation = & $python "$root\scripts\workers\validate_disclosure_scan.py" --artifact $lateArtifact 2>&1 | Out-String
    $artifactValidationRc = $LASTEXITCODE
    Add-Content -Path $schedulerLog -Encoding utf8 -Value $artifactValidation.TrimEnd()
    if ($artifactValidationRc -ne 0) {
        Add-Content -Path $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR late disclosure artifact contract failed exit=$artifactValidationRc"
        $rc = 4
    }
}
if (
    -not $ValidateOnly -and
    $WorkerName -eq 'ashare-etf-scout' -and
    $rc -eq 0
) {
    $etfScoutArtifact = Join-Path $root 'state\etf_scout\latest.json'
    Add-Content -Path $schedulerLog -Encoding utf8 -Value "`n[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] === ETF SCOUT ARTIFACT VALIDATION ==="
    $etfScoutValidation = & $python "$root\scripts\validate_etf_scout.py" $etfScoutArtifact 2>&1 | Out-String
    $etfScoutValidationRc = $LASTEXITCODE
    Add-Content -Path $schedulerLog -Encoding utf8 -Value $etfScoutValidation.TrimEnd()
    if ($etfScoutValidationRc -ne 0) {
        Add-Content -Path $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR ETF Scout artifact contract failed exit=$etfScoutValidationRc"
        $rc = 5
    }
}
Add-Content -Path $schedulerLog -Encoding utf8 -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] exit=$rc"
exit $rc

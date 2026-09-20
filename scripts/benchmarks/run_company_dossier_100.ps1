param(
    [string]$Manifest = "state\company_dossier_benchmarks\benchmark_100_manifest.json",
    [string]$RunId = "benchmark_100_terra_high_20260811"
)

$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$PSDefaultParameterValues['*:Encoding'] = 'utf8'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$manifestAbs = Join-Path $root $Manifest
$resultDir = Join-Path $root "state\company_dossier_benchmarks"
$eventsPath = Join-Path $resultDir "${RunId}_events.jsonl"
$metricsPath = Join-Path $resultDir "${RunId}_metrics.json"
$finalPath = Join-Path $resultDir "${RunId}_final.md"
$resultsPath = Join-Path $resultDir "${RunId}_company_results.jsonl"

if (-not (Test-Path -LiteralPath $manifestAbs)) {
    throw "Missing benchmark manifest: $manifestAbs"
}
New-Item -ItemType Directory -Path $resultDir -Force | Out-Null

$binRoot = Join-Path $env:LOCALAPPDATA 'OpenAI\Codex\bin'
$codex = Get-ChildItem -LiteralPath $binRoot -Recurse -Filter 'codex.exe' -ErrorAction Stop |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1
if (-not $codex) {
    throw "Codex CLI not found below $binRoot"
}

$prompt = @"
You are the KAT-Ashare company-dossier-updater benchmark employee, not the CIO.
Read AGENTS.md, COMPANY_DOSSIERS.md, .codex/agents/company-dossier-updater.toml, and $Manifest in full.
Update exactly the 100 manifest companies once under the employee field and write restrictions in the agent specification.
Use Tushare as the primary current source. The TUSHARE_TOKEN environment variable is available; never print or persist it.
Write one UTF-8 JSONL result per company to state/company_dossier_benchmarks/${RunId}_company_results.jsonl.
Write the final Chinese benchmark work summary to state/company_dossier_benchmarks/${RunId}_final.md.
Do not modify code, governance documents, git state, account/position/order state, workers, scheduler, dashboard, or any other repository.
Do not make investment decisions. Do not ask the user questions. Verify all 100 outcomes before finishing.
"@

Remove-Item -LiteralPath $eventsPath, $metricsPath, $finalPath, $resultsPath -Force -ErrorAction SilentlyContinue
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:LANG = 'zh_CN.UTF-8'

$started = Get-Date
$stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
$previousErrorActionPreference = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $codex.FullName exec `
    --ephemeral `
    --json `
    --color never `
    --dangerously-bypass-hook-trust `
    --disable multi_agent `
    -C $root `
    -s workspace-write `
    -m 'gpt-5.6-terra' `
    -c 'model_reasoning_effort="high"' `
    -c 'approval_policy="never"' `
    -c 'sandbox_workspace_write.network_access=true' `
    -o $finalPath `
    $prompt 2>&1 | Tee-Object -FilePath $eventsPath
$exitCode = $LASTEXITCODE
$ErrorActionPreference = $previousErrorActionPreference
$stopwatch.Stop()
$finished = Get-Date

$usage = $null
foreach ($line in Get-Content -Encoding UTF8 -LiteralPath $eventsPath) {
    try {
        $event = $line | ConvertFrom-Json -ErrorAction Stop
        if ($event.usage) {
            $usage = $event.usage
        } elseif ($event.data -and $event.data.usage) {
            $usage = $event.data.usage
        }
    } catch {
        continue
    }
}

$completed = 0
$failed = 0
if (Test-Path -LiteralPath $resultsPath) {
    foreach ($line in Get-Content -Encoding UTF8 -LiteralPath $resultsPath) {
        try {
            $row = $line | ConvertFrom-Json -ErrorAction Stop
            if ($row.status -eq 'UPDATED') { $completed += 1 } else { $failed += 1 }
        } catch {
            $failed += 1
        }
    }
}

$metrics = [ordered]@{
    run_id = $RunId
    model = 'gpt-5.6-terra'
    reasoning_effort = 'high'
    started_at_bj = $started.ToString('yyyy-MM-dd HH:mm:ss zzz')
    finished_at_bj = $finished.ToString('yyyy-MM-dd HH:mm:ss zzz')
    elapsed_seconds = [math]::Round($stopwatch.Elapsed.TotalSeconds, 3)
    requested_companies = 100
    updated_companies = $completed
    failed_companies = $failed
    exit_code = $exitCode
    usage = $usage
    events_path = "state/company_dossier_benchmarks/${RunId}_events.jsonl"
    results_path = "state/company_dossier_benchmarks/${RunId}_company_results.jsonl"
    final_path = "state/company_dossier_benchmarks/${RunId}_final.md"
}
$metrics | ConvertTo-Json -Depth 12 | Set-Content -Encoding UTF8 -LiteralPath $metricsPath
exit $exitCode

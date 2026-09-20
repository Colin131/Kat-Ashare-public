# KAT-Ashare — Windows Task Scheduler installer
# Run explicitly when Colin approves scheduling. Re-running is idempotent for
# the \KAT-Ashare\ namespace only and never touches \kk_agent_trader\.

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$schedDir = "$root\scripts\scheduler"
$taskPath = '\KAT-Ashare\'
$python = if ($env:KAT_ASHARE_PYTHON) { $env:KAT_ASHARE_PYTHON } else { (Get-Command python.exe -ErrorAction Stop).Source }

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$codexTaskPath = if ($isAdmin) { $taskPath } else { '\' }
$codexPrefix = if ($isAdmin) { '' } else { 'KAT_Ashare_codex_' }

function New-TradingDayTrigger {
    param([Parameter(Mandatory = $true)][string]$At)
    return New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 `
        -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $At
}

function Register-WorkerTask {
    param(
        [string]$Name,
        [string]$Description,
        [string]$Ps1,
        $Trigger,
        [int]$ExecutionMinutes = 30,
        [string[]]$ExtraArgs = @(),
        [string]$Path = $taskPath,
        [switch]$PreserveExisting
    )

    $argText = if ($ExtraArgs.Count -gt 0) { ' ' + ($ExtraArgs -join ' ') } else { '' }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Ps1`"$argText" `
        -WorkingDirectory $root

    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes $ExecutionMinutes) `
        -MultipleInstances IgnoreNew

    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

    $existing = Get-ScheduledTask -TaskPath $Path -TaskName $Name -ErrorAction SilentlyContinue
    if ($existing -and $PreserveExisting) {
        Write-Output "  preserved: $Path$Name"
        return
    }
    if ($existing) {
        $existing | Unregister-ScheduledTask -Confirm:$false
    }

    Register-ScheduledTask -TaskPath $Path `
        -TaskName $Name `
        -Description $Description `
        -Action $action `
        -Trigger $Trigger `
        -Settings $settings `
        -Principal $principal | Out-Null

    Write-Output "  installed: $Path$Name"
}

function Register-PythonWorkerTask {
    param(
        [string]$Name,
        [string]$Description,
        [string]$Script,
        $Trigger,
        [int]$ExecutionMinutes = 30,
        [string]$Path = $taskPath,
        [switch]$PreserveExisting
    )

    $action = New-ScheduledTaskAction -Execute $python `
        -Argument "`"$Script`"" `
        -WorkingDirectory $root
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes $ExecutionMinutes) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

    $existing = Get-ScheduledTask -TaskPath $Path -TaskName $Name -ErrorAction SilentlyContinue
    if ($existing -and $PreserveExisting) {
        Write-Output "  preserved: $Path$Name"
        return
    }
    if ($existing) {
        $existing | Unregister-ScheduledTask -Confirm:$false
    }
    Register-ScheduledTask -TaskPath $Path `
        -TaskName $Name `
        -Description $Description `
        -Action $action `
        -Trigger $Trigger `
        -Settings $settings `
        -Principal $principal | Out-Null
    Write-Output "  installed: $Path$Name"
}

Write-Output "KAT-Ashare scheduler install - $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
Write-Output "root = $root"
Write-Output "elevated = $isAdmin"
Write-Output "Codex task location = $codexTaskPath"
Write-Output "Isolation: this script only touches $taskPath and ${codexPrefix}* fallback tasks."

if ($isAdmin) {
    Get-ScheduledTask -TaskPath '\' -TaskName 'KAT_Ashare_codex_*' -ErrorAction SilentlyContinue |
        Unregister-ScheduledTask -Confirm:$false
}

$positionPulseTrigger = New-TradingDayTrigger -At '09:35'
$positionPulseTrigger.Repetition = (New-ScheduledTaskTrigger -Once -At '09:35' `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Hours 5 -Minutes 30)).Repetition

Register-WorkerTask -Name 'ashare-position-pulse' `
    -Description 'KAT-Ashare: mark A-share positions vs stop/target during trading day.' `
    -Ps1 "$schedDir\run_ashare_position_pulse.ps1" `
    -Trigger $positionPulseTrigger `
    -ExecutionMinutes 20

$marketPulseTriggers = @(
    (New-TradingDayTrigger -At '11:32'),
    (New-TradingDayTrigger -At '15:20')
)
Register-WorkerTask -Name 'ashare-market-pulse' `
    -Description 'KAT-Ashare: midday and post-close A-share market pulse.' `
    -Ps1 "$schedDir\run_ashare_market_pulse.ps1" `
    -Trigger $marketPulseTriggers `
    -ExecutionMinutes 20

$etfSnapshotTriggers = @(
    (New-TradingDayTrigger -At '11:35'),
    (New-TradingDayTrigger -At '19:55')
)
$tradingDayPythonLauncher = "$schedDir\run_trading_day_python_worker.ps1"
Register-WorkerTask -Name "${codexPrefix}ashare-etf-market-snapshot" `
    -Description 'KAT-Ashare: mechanical mainland-listed ETF snapshot plus passive offshore ETF classification.' `
    -Ps1 $tradingDayPythonLauncher `
    -ExtraArgs @('-WorkerName', 'ashare-etf-market-snapshot', '-ScriptPath', 'scripts/etf_market_snapshot.py') `
    -Trigger $etfSnapshotTriggers `
    -ExecutionMinutes 30 `
    -Path $codexTaskPath

$offshoreEtfDetailTriggers = @(
    (New-TradingDayTrigger -At '11:55'),
    (New-TradingDayTrigger -At '20:05')
)
Register-WorkerTask -Name "${codexPrefix}ashare-offshore-etf-detail" `
    -Description 'KAT-Ashare: representative offshore ETF liquidity, premium and tracking metrics.' `
    -Ps1 $tradingDayPythonLauncher `
    -ExtraArgs @('-WorkerName', 'ashare-offshore-etf-detail', '-ScriptPath', 'scripts/offshore_etf_detail.py') `
    -Trigger $offshoreEtfDetailTriggers `
    -ExecutionMinutes 45 `
    -Path $codexTaskPath

$codexLauncher = "$schedDir\run_codex_worker.ps1"

$disclosureTriggers = @(
    (New-TradingDayTrigger -At '08:30'),
    (New-TradingDayTrigger -At '20:30')
)
Register-WorkerTask -Name "${codexPrefix}ashare-disclosure-scan" `
    -Description 'KAT-Ashare Codex worker: pre-open disclosure scan plus trade-day late-disclosure increment.' `
    -Ps1 $codexLauncher `
    -ExtraArgs @('-WorkerName', 'ashare-disclosure-scan', '-SpecPath', 'scripts/workers/ashare_disclosure_scan.md') `
    -Trigger $disclosureTriggers `
    -ExecutionMinutes 60 `
    -Path $codexTaskPath

$catalystTriggers = @(
    (New-TradingDayTrigger -At '11:05'),
    (New-TradingDayTrigger -At '18:30')
)
Register-WorkerTask -Name "${codexPrefix}ashare-catalyst-scan" `
    -Description 'KAT-Ashare Codex worker: check dated A-share catalyst events.' `
    -Ps1 $codexLauncher `
    -ExtraArgs @('-WorkerName', 'ashare-catalyst-scan', '-SpecPath', 'scripts/workers/ashare_catalyst_scan.md') `
    -Trigger $catalystTriggers `
    -ExecutionMinutes 60 `
    -Path $codexTaskPath

$scoutTriggers = @(
    (New-TradingDayTrigger -At '11:31'),
    (New-TradingDayTrigger -At '18:30')
)
Register-WorkerTask -Name "${codexPrefix}ashare-scout-daily" `
    -Description 'KAT-Ashare Scout 0 baseline: immutable broad A-share opportunity discovery.' `
    -Ps1 $codexLauncher `
    -ExtraArgs @('-WorkerName', 'ashare-scout-daily', '-SpecPath', 'scripts/workers/ashare_scout_daily.md') `
    -Trigger $scoutTriggers `
    -ExecutionMinutes 75 `
    -Path $codexTaskPath

$sectorScoutTriggers = @(
    (New-TradingDayTrigger -At '11:31'),
    (New-TradingDayTrigger -At '18:32')
)
$sectorScouts = @(
    @{
        Name = 'ashare-scout-resources-cycle'
        Spec = 'scripts/workers/ashare_scout_resources_cycle.md'
        Description = 'KAT-Ashare additive sector Scout: resources and cyclicals.'
    },
    @{
        Name = 'ashare-scout-manufacturing'
        Spec = 'scripts/workers/ashare_scout_manufacturing.md'
        Description = 'KAT-Ashare additive sector Scout: manufacturing and advanced equipment.'
    },
    @{
        Name = 'ashare-scout-tmt'
        Spec = 'scripts/workers/ashare_scout_tmt.md'
        Description = 'KAT-Ashare additive sector Scout: TMT and technology.'
    },
    @{
        Name = 'ashare-scout-consumer-health'
        Spec = 'scripts/workers/ashare_scout_consumer_health.md'
        Description = 'KAT-Ashare additive sector Scout: consumer and health care.'
    },
    @{
        Name = 'ashare-scout-finance-infra'
        Spec = 'scripts/workers/ashare_scout_finance_infra.md'
        Description = 'KAT-Ashare additive sector Scout: finance, property, utilities and transport.'
    }
)
foreach ($sectorScout in $sectorScouts) {
    $taskName = "$codexPrefix$($sectorScout.Name)"
    Register-WorkerTask -Name $taskName `
        -Description $sectorScout.Description `
        -Ps1 $codexLauncher `
        -ExtraArgs @('-WorkerName', $sectorScout.Name, '-SpecPath', $sectorScout.Spec) `
        -Trigger $sectorScoutTriggers `
        -ExecutionMinutes 75 `
        -Path $codexTaskPath
}

$scoutMergeTriggers = @(
    (New-TradingDayTrigger -At '12:15'),
    (New-TradingDayTrigger -At '12:50'),
    (New-TradingDayTrigger -At '19:50')
)
Register-WorkerTask -Name "${codexPrefix}ashare-scout-merge" `
    -Description 'KAT-Ashare opportunity union of Scout 0 and five sector Scouts; dossier recalls remain maintenance-only.' `
    -Ps1 "$schedDir\run_ashare_scout_merge.ps1" `
    -Trigger $scoutMergeTriggers `
    -ExecutionMinutes 15 `
    -Path $codexTaskPath

$etfScoutTriggers = @(
    (New-TradingDayTrigger -At '11:50'),
    (New-TradingDayTrigger -At '20:20')
)
Register-WorkerTask -Name "${codexPrefix}ashare-etf-scout" `
    -Description 'KAT-Ashare ETF Scout: reduce the mechanical ETF universe to at most ten economic opportunities before CIO intake.' `
    -Ps1 $codexLauncher `
    -ExtraArgs @('-WorkerName', 'ashare-etf-scout', '-SpecPath', 'scripts/workers/ashare_etf_scout.md') `
    -Trigger $etfScoutTriggers `
    -ExecutionMinutes 50 `
    -Path $codexTaskPath

$newsTriggers = @(
    (New-TradingDayTrigger -At '08:30'),
    (New-TradingDayTrigger -At '11:35'),
    (New-TradingDayTrigger -At '13:00'),
    (New-TradingDayTrigger -At '18:00')
)
Register-WorkerTask -Name "${codexPrefix}ashare-news-monitor" `
    -Description 'KAT-Ashare Codex worker: A-share news/regulatory/intraday signal monitor.' `
    -Ps1 $codexLauncher `
    -ExtraArgs @('-WorkerName', 'ashare-news-monitor', '-SpecPath', 'scripts/workers/ashare_news_monitor.md') `
    -Trigger $newsTriggers `
    -ExecutionMinutes 60 `
    -Path $codexTaskPath

Write-Output ""
Write-Output "Done. Verify mechanical: Get-ScheduledTask -TaskPath '$taskPath'"
Write-Output "Verify Codex: Get-ScheduledTask -TaskPath '$codexTaskPath' -TaskName '${codexPrefix}ashare-*'"
Write-Output "Manual fire example: Start-ScheduledTask -TaskPath '$codexTaskPath' -TaskName '${codexPrefix}ashare-scout-daily'"

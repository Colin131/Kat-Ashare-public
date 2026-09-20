# KAT-Ashare targeted non-trading-day scheduler reconciliation.
# This script touches only the exact A-share worker names below.  It never
# enumerates, stops, unregisters, or modifies legacy scheduler namespaces.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$taskPath = '\KAT-Ashare\'
$fallbackPath = '\'
$fallbackPrefix = 'KAT_Ashare_codex_'
$pythonLauncher = "$root\scripts\scheduler\run_trading_day_python_worker.ps1"

function New-TradingDayTrigger {
    param([Parameter(Mandatory = $true)][string]$At)
    return New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 `
        -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $At
}

function Resolve-ExactTask {
    param([Parameter(Mandatory = $true)][string]$BaseName)
    $task = Get-ScheduledTask -TaskPath $taskPath -TaskName $BaseName -ErrorAction SilentlyContinue
    if ($task) {
        return @{ Task = $task; Path = $taskPath; Name = $BaseName }
    }
    $fallbackName = "$fallbackPrefix$BaseName"
    $task = Get-ScheduledTask -TaskPath $fallbackPath -TaskName $fallbackName -ErrorAction SilentlyContinue
    if ($task) {
        return @{ Task = $task; Path = $fallbackPath; Name = $fallbackName }
    }
    throw "KAT-Ashare task not found in allowed locations: $BaseName"
}

function Set-ExactTradingDayTask {
    param(
        [Parameter(Mandatory = $true)][string]$BaseName,
        [Parameter(Mandatory = $true)][string[]]$At,
        [string]$PythonScript
    )
    $resolved = Resolve-ExactTask -BaseName $BaseName
    $triggers = @($At | ForEach-Object { New-TradingDayTrigger -At $_ })
    if ($BaseName -eq 'ashare-position-pulse') {
        $triggers[0].Repetition = (New-ScheduledTaskTrigger -Once -At '09:35' `
            -RepetitionInterval (New-TimeSpan -Minutes 30) `
            -RepetitionDuration (New-TimeSpan -Hours 5 -Minutes 30)).Repetition
    }
    $params = @{
        TaskPath = $resolved.Path
        TaskName = $resolved.Name
        Trigger = $triggers
    }
    if ($PythonScript) {
        $params.Action = New-ScheduledTaskAction -Execute 'powershell.exe' `
            -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$pythonLauncher`" -WorkerName $BaseName -ScriptPath $PythonScript" `
            -WorkingDirectory $root
    }
    Set-ScheduledTask @params | Out-Null
    $readback = Get-ScheduledTask -TaskPath $resolved.Path -TaskName $resolved.Name
    if (@($readback.Triggers).Count -ne $At.Count) {
        throw "trigger read-back count mismatch for $($resolved.Path)$($resolved.Name)"
    }
    foreach ($trigger in $readback.Triggers) {
        if ($trigger.CimClass.CimClassName -ne 'MSFT_TaskWeeklyTrigger' -or $trigger.DaysOfWeek -ne 62) {
            throw "non-weekday trigger remained on $($resolved.Path)$($resolved.Name)"
        }
    }
    Write-Output "updated: $($resolved.Path)$($resolved.Name)"
}

Set-ExactTradingDayTask -BaseName 'ashare-position-pulse' -At @('09:35')
Set-ExactTradingDayTask -BaseName 'ashare-market-pulse' -At @('11:32', '15:20')
Set-ExactTradingDayTask -BaseName 'ashare-etf-market-snapshot' -At @('11:45', '19:55') -PythonScript 'scripts/etf_market_snapshot.py'
Set-ExactTradingDayTask -BaseName 'ashare-offshore-etf-detail' -At @('11:55', '20:05') -PythonScript 'scripts/offshore_etf_detail.py'
Set-ExactTradingDayTask -BaseName 'ashare-disclosure-scan' -At @('08:30', '20:30')
Set-ExactTradingDayTask -BaseName 'ashare-catalyst-scan' -At @('11:05', '18:30')
Set-ExactTradingDayTask -BaseName 'ashare-scout-daily' -At @('11:31', '18:30')
Set-ExactTradingDayTask -BaseName 'ashare-scout-resources-cycle' -At @('11:31', '18:32')
Set-ExactTradingDayTask -BaseName 'ashare-scout-manufacturing' -At @('11:31', '18:32')
Set-ExactTradingDayTask -BaseName 'ashare-scout-tmt' -At @('11:31', '18:32')
Set-ExactTradingDayTask -BaseName 'ashare-scout-consumer-health' -At @('11:31', '18:32')
Set-ExactTradingDayTask -BaseName 'ashare-scout-finance-infra' -At @('11:31', '18:32')
Set-ExactTradingDayTask -BaseName 'ashare-scout-merge' -At @('12:15', '12:50', '19:50')
Set-ExactTradingDayTask -BaseName 'ashare-news-monitor' -At @('08:30', '11:35', '13:00', '18:00')

Write-Output 'KAT-Ashare trading-day gates reconciled. QMT and all legacy tasks were outside the target list.'

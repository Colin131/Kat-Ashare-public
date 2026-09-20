param(
    [switch]$WhatIf
)

# Targeted installer for the two mechanical ETF data tasks and the ETF Scout.
# It never
# enumerates, edits or removes any other KAT-Ashare or kk_agent_trader task.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$launcher = "$root\scripts\scheduler\run_trading_day_python_worker.ps1"
$codexLauncher = "$root\scripts\scheduler\run_codex_worker.ps1"
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principalCheck = [Security.Principal.WindowsPrincipal]::new($identity)
$isAdmin = $principalCheck.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$taskPath = if ($isAdmin) { '\KAT-Ashare\' } else { '\' }
$taskPrefix = if ($isAdmin) { '' } else { 'KAT_Ashare_codex_' }

function New-TradingDayTrigger {
    param([Parameter(Mandatory = $true)][string]$At)
    return New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 `
        -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $At
}

function Register-ExactPythonTask {
    param(
        [string]$Name,
        [string]$Description,
        [string]$Script,
        $Trigger,
        [int]$ExecutionMinutes = 30
    )

    $fullName = "$taskPrefix$Name"
    if ($WhatIf) {
        Write-Output "would install: $taskPath$fullName -> $Script"
        return
    }
    if (-not $Script.StartsWith($root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "ETF script must stay below the KAT-Ashare repository root"
    }
    $relativeScript = $Script.Substring($root.Length).TrimStart('\').Replace('\', '/')
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$launcher`" -WorkerName $Name -ScriptPath $relativeScript" `
        -WorkingDirectory $root
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes $ExecutionMinutes) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal `
        -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
    $existing = Get-ScheduledTask -TaskPath $taskPath -TaskName $fullName -ErrorAction SilentlyContinue
    if ($existing) {
        $existing | Unregister-ScheduledTask -Confirm:$false
    }
    Register-ScheduledTask `
        -TaskPath $taskPath `
        -TaskName $fullName `
        -Description $Description `
        -Action $action `
        -Trigger $Trigger `
        -Settings $settings `
        -Principal $principal | Out-Null
    Write-Output "installed: $taskPath$fullName"
}

function Register-ExactCodexTask {
    param(
        [string]$Name,
        [string]$Description,
        [string]$SpecPath,
        $Trigger,
        [int]$ExecutionMinutes = 50
    )
    $fullName = "$taskPrefix$Name"
    if ($WhatIf) {
        Write-Output "would install: $taskPath$fullName -> $SpecPath"
        return
    }
    $spec = Join-Path $root $SpecPath
    if (-not (Test-Path -LiteralPath $spec)) {
        throw "ETF Scout spec does not exist: $spec"
    }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$codexLauncher`" -WorkerName $Name -SpecPath $SpecPath" `
        -WorkingDirectory $root
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes $ExecutionMinutes) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal `
        -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
    $existing = Get-ScheduledTask -TaskPath $taskPath -TaskName $fullName -ErrorAction SilentlyContinue
    if ($existing) {
        $existing | Unregister-ScheduledTask -Confirm:$false
    }
    Register-ScheduledTask -TaskPath $taskPath -TaskName $fullName `
        -Description $Description -Action $action -Trigger $Trigger `
        -Settings $settings -Principal $principal | Out-Null
    Write-Output "installed: $taskPath$fullName"
}

$snapshotTriggers = @(
    (New-TradingDayTrigger -At '11:35'),
    (New-TradingDayTrigger -At '19:55')
)
Register-ExactPythonTask `
    -Name 'ashare-etf-market-snapshot' `
    -Description 'KAT-Ashare: ETF quotes, IOPV, NAV, fees, spreads and offshore classification.' `
    -Script "$root\scripts\etf_market_snapshot.py" `
    -Trigger $snapshotTriggers

$detailTriggers = @(
    (New-TradingDayTrigger -At '11:55'),
    (New-TradingDayTrigger -At '20:05')
)
Register-ExactPythonTask `
    -Name 'ashare-offshore-etf-detail' `
    -Description 'KAT-Ashare: representative offshore ETF liquidity, premium and tracking metrics.' `
    -Script "$root\scripts\offshore_etf_detail.py" `
    -Trigger $detailTriggers `
    -ExecutionMinutes 45

$scoutTriggers = @(
    (New-TradingDayTrigger -At '11:50'),
    (New-TradingDayTrigger -At '20:20')
)
Register-ExactCodexTask `
    -Name 'ashare-etf-scout' `
    -Description 'KAT-Ashare ETF Scout: at most ten economic ETF opportunities before CIO intake.' `
    -SpecPath 'scripts/workers/ashare_etf_scout.md' `
    -Trigger $scoutTriggers

Write-Output "ETF pipeline task install complete. elevated=$isAdmin path=$taskPath"

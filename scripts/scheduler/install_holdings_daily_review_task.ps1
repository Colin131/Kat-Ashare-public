param([switch]$WhatIf)

# Targeted installer: touches only the exact KAT-Ashare holdings review task.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$runner = Join-Path $PSScriptRoot 'run_holdings_daily_review.ps1'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principalCheck = [Security.Principal.WindowsPrincipal]::new($identity)
$isAdmin = $principalCheck.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$taskPath = if ($isAdmin) { '\KAT-Ashare\' } else { '\' }
$taskName = if ($isAdmin) { 'ashare-holdings-daily-review' } else { 'KAT_Ashare_codex_ashare-holdings-daily-review' }

if ($WhatIf) {
    Write-Output "would install: $taskPath$taskName -> $runner; Daily 20:00; root=$root"
    exit 0
}

$trigger = New-ScheduledTaskTrigger -Daily -At '20:00'
if (-not $runner.StartsWith($root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'holdings review runner must stay below the KAT-Ashare repository root'
}
$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`"" `
    -WorkingDirectory $root
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 20) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal `
    -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

$existing = Get-ScheduledTask -TaskPath $taskPath -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    $existing | Unregister-ScheduledTask -Confirm:$false
}
Register-ScheduledTask `
    -TaskPath $taskPath `
    -TaskName $taskName `
    -Description 'KAT-Ashare: independent per-security daily holdings evidence review; no CIO wake and no trading.' `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal | Out-Null

$installed = Get-ScheduledTask -TaskPath $taskPath -TaskName $taskName -ErrorAction Stop
$info = Get-ScheduledTaskInfo -TaskPath $taskPath -TaskName $taskName -ErrorAction Stop
$installedAction = @($installed.Actions)[0]
$installedTrigger = @($installed.Triggers)[0]
if ($installed.State -eq 'Disabled') {
    throw 'installed holdings review task is disabled'
}
if ($installedAction.Execute -notmatch 'powershell' -or $installedAction.Arguments -notlike "*$runner*") {
    throw 'installed task action does not point at the dedicated holdings review runner'
}
if ([datetime]$installedTrigger.StartBoundary -lt (Get-Date '2000-01-01 20:00') -or ([datetime]$installedTrigger.StartBoundary).TimeOfDay -ne (New-TimeSpan -Hours 20)) {
    throw 'installed task trigger is not 20:00 local time'
}
Write-Output "installed and verified: $taskPath$taskName state=$($installed.State) next=$($info.NextRunTime) action=$($installedAction.Execute) $($installedAction.Arguments)"

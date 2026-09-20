param([switch]$WhatIf)

# Targeted installer. It touches only the exact KAT-Ashare full-QMT bridge task.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$runner = Join-Path $PSScriptRoot 'run_qmt_builtin_bridge.ps1'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principalCheck = [Security.Principal.WindowsPrincipal]::new($identity)
$isAdmin = $principalCheck.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$taskPath = if ($isAdmin) { '\KAT-Ashare\' } else { '\' }
$taskName = if ($isAdmin) { 'ashare-qmt-readonly-bridge' } else { 'KAT_Ashare_codex_ashare-qmt-readonly-bridge' }
$policyPath = Join-Path $root 'state\account_truth_policy.json'
$syncDisabled = $false
if (Test-Path -LiteralPath $policyPath) {
    $policy = Get-Content -Raw -Encoding UTF8 -LiteralPath $policyPath | ConvertFrom-Json
    $syncDisabled = (
        $policy.mode -eq 'COLIN_CONFIRMED_INTERNAL_LEDGER' -and
        $policy.qmt_sync_enabled -eq $false
    )
}

if ($WhatIf) {
    $verb = if ($syncDisabled) { 'disable if present' } else { 'install' }
    Write-Output "would ${verb}: $taskPath$taskName -> $runner (root=$root)"
    exit 0
}

if ($syncDisabled) {
    $existing = Get-ScheduledTask -TaskPath $taskPath -TaskName $taskName -ErrorAction SilentlyContinue
    if ($existing) {
        $existing | Disable-ScheduledTask | Out-Null
        Write-Output "disabled: $taskPath$taskName (internal-ledger policy active)"
    } else {
        Write-Output "not installed: $taskPath$taskName (internal-ledger policy active)"
    }
    exit 0
}

$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`"" `
    -WorkingDirectory $root
$sessionTrigger = New-ScheduledTaskTrigger -Daily -At '09:15'
$sessionTrigger.Repetition = (New-ScheduledTaskTrigger -Once -At '09:15' `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Hours 8)).Repetition
$postCloseTrigger = New-ScheduledTaskTrigger -Daily -At '22:55'
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 3) `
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
    -Description 'KAT-Ashare: accept full-QMT built-in read-only snapshot and fail-closed sync canonical broker facts.' `
    -Action $action `
    -Trigger @($sessionTrigger, $postCloseTrigger) `
    -Settings $settings `
    -Principal $principal | Out-Null
Write-Output "installed: $taskPath$taskName -> $runner (root=$root)"

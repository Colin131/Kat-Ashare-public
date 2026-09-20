param([switch]$WhatIf)

# Targeted installer. It touches only the exact KAT-Ashare dashboard task.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$runner = Join-Path $PSScriptRoot 'run_dashboard_supervisor.ps1'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principalCheck = [Security.Principal.WindowsPrincipal]::new($identity)
$isAdmin = $principalCheck.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$taskPath = if ($isAdmin) { '\KAT-Ashare\' } else { '\' }
$taskName = if ($isAdmin) {
    'ashare-dashboard-supervisor'
} else {
    'KAT_Ashare_codex_ashare-dashboard-supervisor'
}

if ($WhatIf) {
    Write-Output "would install: $taskPath$taskName -> $runner (root=$root)"
    exit 0
}

$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`"" `
    -WorkingDirectory $root
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$watchdogTrigger = New-ScheduledTaskTrigger -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 1) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal `
    -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

$existing = Get-ScheduledTask `
    -TaskPath $taskPath `
    -TaskName $taskName `
    -ErrorAction SilentlyContinue
if ($existing) {
    if ($existing.State -eq 'Running') {
        Stop-ScheduledTask -TaskPath $taskPath -TaskName $taskName -ErrorAction Stop
        $deadline = (Get-Date).AddSeconds(15)
        do {
            Start-Sleep -Milliseconds 250
            $taskState = (Get-ScheduledTask -TaskPath $taskPath -TaskName $taskName).State
        } while ($taskState -eq 'Running' -and (Get-Date) -lt $deadline)
        if ($taskState -eq 'Running') {
            throw "Dashboard task did not stop before replacement: $taskPath$taskName"
        }
    }
    $existing | Unregister-ScheduledTask -Confirm:$false
}
Register-ScheduledTask `
    -TaskPath $taskPath `
    -TaskName $taskName `
    -Description 'KAT-Ashare dashboard supervisor: exclusive port 8766, restart after unexpected exit.' `
    -Action $action `
    -Trigger @($logonTrigger, $watchdogTrigger) `
    -Settings $settings `
    -Principal $principal | Out-Null

Start-ScheduledTask -TaskPath $taskPath -TaskName $taskName
Write-Output "installed-and-started: $taskPath$taskName -> $runner (root=$root)"

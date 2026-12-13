# Optional: Register a Windows Task Scheduler job to sync usage logs into SQLite every 15 minutes
# even when the tray overlay app is closed.

$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$MainPy = Join-Path $AppDir "main.py"

$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $PythonW) {
    $PythonW = "C:\Users\iF3LL\AppData\Local\Programs\Python\Python312\pythonw.exe"
}

$TaskName = "AIUsageTrackerSync"
$Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$MainPy`" --sync" -WorkingDirectory $AppDir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15) -RepetitionDuration (New-TimeSpan -Days 3650)
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Sync Claude Code, Codex, and Antigravity logs into AI Usage Tracker SQLite DB every 15 minutes." -Force | Out-Null

Write-Host "Registered Task Scheduler job '$TaskName' (every 15 minutes)."

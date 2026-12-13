# Optional: Register a Windows Task Scheduler job to sync usage logs into SQLite every 15 minutes
# even when the tray overlay app is closed.

$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$MainPy = Join-Path $AppDir "main.py"

$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $PythonW -and (Get-Command py -ErrorAction SilentlyContinue)) {
    $PythonW = (& py -3 -c "import sys, pathlib; p=pathlib.Path(sys.executable).with_name('pythonw.exe'); print(p if p.exists() else sys.executable)" 2>$null | Select-Object -First 1)
}
if (-not $PythonW -and (Get-Command python.exe -ErrorAction SilentlyContinue)) {
    $PythonW = (Get-Command python.exe).Source
}
if (-not $PythonW) {
    throw "Could not locate pythonw.exe or python.exe on PATH."
}

$TaskName = "AIUsageTrackerSync"
$Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$MainPy`" --sync" -WorkingDirectory $AppDir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15) -RepetitionDuration (New-TimeSpan -Days 3650)
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Sync Claude Code, Codex, and Antigravity logs into AI Usage Tracker SQLite DB every 15 minutes." -Force | Out-Null

Write-Host "Registered Task Scheduler job '$TaskName' (every 15 minutes) using $PythonW."

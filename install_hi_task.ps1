# Register a Windows Task Scheduler job that runs hi.py at fixed times, waking the PC if it's asleep.
# Remove it with: Unregister-ScheduledTask -TaskName AIUsageTrackerHi

$ErrorActionPreference = "Stop"
$Times = "05:05", "10:15", "15:25", "20:35"
$HiPy = Join-Path $PSScriptRoot "hi.py"

$PythonW = & py -3 -c "import sys, pathlib; print(pathlib.Path(sys.executable).with_name('pythonw.exe'))"
if (-not $PythonW -or -not (Test-Path $PythonW)) {
    throw "Could not locate pythonw.exe."
}

$TaskName = "AIUsageTrackerHi"
$Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$HiPy`"" -WorkingDirectory $PSScriptRoot
$Triggers = $Times | ForEach-Object { New-ScheduledTaskTrigger -Daily -At $_ }
# No StartWhenAvailable: a late hi would shift the window off schedule.
$Settings = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Triggers -Settings $Settings -Description "Say hi to Codex and Antigravity to start their 5-hour windows." -Force | Out-Null

Write-Host "Registered '$TaskName' at $($Times -join ', ') using $PythonW."

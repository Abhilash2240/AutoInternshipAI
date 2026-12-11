param(
    [string]$TaskName = "AutoInternshipAI_Daily_7PM_IST",
    [string]$ProjectRoot = (Split-Path -Parent $PSScriptRoot)
)

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonExe)) { $PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe" }
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "-m autointernship.daily" -WorkingDirectory $ProjectRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At 7:00PM
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "AutoInternshipAI daily 7:00 PM IST internship search and prep (never opens forms or submits)" -Force | Out-Null

Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-Table -AutoSize
Get-ScheduledTaskInfo -TaskName $TaskName | Select-Object LastRunTime, NextRunTime, LastTaskResult | Format-Table -AutoSize

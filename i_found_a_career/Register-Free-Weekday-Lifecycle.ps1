[CmdletBinding()]
param([string]$OpenAt = "10:00AM")
$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Launcher = Join-Path $ProjectRoot "Start-I-Found-A-Career.ps1"
$PowerShell = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$Days = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$PaidTask = Get-ScheduledTask -TaskName "I FOUND A CAREER - Weekday Collection" -ErrorAction SilentlyContinue
if ($PaidTask) { Unregister-ScheduledTask -TaskName "I FOUND A CAREER - Weekday Collection" -Confirm:$false }
$OldInboxTask = Get-ScheduledTask -TaskName "I FOUND A CAREER - Inbox Import" -ErrorAction SilentlyContinue
if ($OldInboxTask) { Unregister-ScheduledTask -TaskName "I FOUND A CAREER - Inbox Import" -Confirm:$false }
$OldWakeTask = Get-ScheduledTask -TaskName "I FOUND A CAREER - Morning Collection Wake" -ErrorAction SilentlyContinue
if ($OldWakeTask) { Unregister-ScheduledTask -TaskName "I FOUND A CAREER - Morning Collection Wake" -Confirm:$false }
$OpenAction = New-ScheduledTaskAction -Execute $PowerShell -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File `"$Launcher`""
# Local-time weekday trigger (a plain local clock time, no fixed UTC offset).
$OpenTrigger = New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 -DaysOfWeek $Days -At ([datetime]::Today.Add([datetime]::Parse($OpenAt).TimeOfDay))
Register-ScheduledTask -TaskName "I FOUND A CAREER - Weekday Dashboard" -Action $OpenAction -Trigger $OpenTrigger -Settings $Settings -Principal $Principal -Description "Syncs the Google Drive shortlist and imports it weekdays (sync, import, then opens the dashboard)." -Force | Out-Null
Write-Host "Free weekday lifecycle installed." -ForegroundColor Green
Write-Host "Google Drive shortlist JSON is synced and imported, then the dashboard opens."
Write-Host "Sync, import and open: Monday-Friday at $OpenAt (local time)"

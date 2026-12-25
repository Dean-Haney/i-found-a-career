[CmdletBinding()]
param([string]$At = "10:00AM")
# RETIRED (Stage 1). The "I FOUND A CAREER - Daily Launch" task is no longer an option:
# the app starts only from the Career Services planet. The weekday sync/import task is
# registered by Register-Free-Weekday-Lifecycle.ps1. Original body: Register-Daily-Launch.ps1.before
Write-Host "This task is retired. I Found a Career now starts from the Career Services planet in the Thinking Cap Universe." -ForegroundColor Yellow
Write-Host "To (re)register the weekday sync/import task, run Register-Free-Weekday-Lifecycle.ps1."
exit 1

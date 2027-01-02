[CmdletBinding()]
param(
    [string]$Destination = ""
)

$ErrorActionPreference = "Stop"
if (-not $Destination) {
    # V1.11 and earlier installed under C:\code\personal_admin; newer installs go under your user folder.
    $Destination = Join-Path $env:USERPROFILE "I-Found-A-Career"
    $Earlier = "C:\code\personal_admin\i_found_a_career"
    if (-not (Test-Path (Join-Path $Destination ".venv")) -and (Test-Path (Join-Path $Earlier ".venv"))) { $Destination = $Earlier }
}
$Source = Join-Path $PSScriptRoot "i_found_a_career"
if (-not (Test-Path (Join-Path $Destination ".venv\Scripts\python.exe"))) {
    throw "Existing installation not found at $Destination. Run the full installer instead."
}

# The running app would keep serving the old version, so stop the one that belongs to this installation.
& (Join-Path $Source "Stop-I-Found-A-Career.ps1") -Root $Destination

$Backup = Join-Path $Destination ("07_agent_logs\update_backup_" + (Get-Date -Format "yyyyMMdd_HHmmss"))
New-Item -ItemType Directory -Force -Path $Backup | Out-Null
Copy-Item (Join-Path $Destination "i_found_a_career") $Backup -Recurse -Force

# Copy every shipped file. The payload holds code, tests and generic defaults only, so a profile,
# resume, local configuration, queue or application is never overwritten.
Get-ChildItem -LiteralPath $Source -Recurse -File -Force | ForEach-Object {
    $Target = Join-Path $Destination $_.FullName.Substring($Source.Length).TrimStart('\')
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Target) | Out-Null
    Copy-Item -LiteralPath $_.FullName -Destination $Target -Force
}

$ObsoleteFiles = @(
    "Set-OpenAI-API-Key.ps1", "Set-OpenAI-API-Key.cmd", "Register-Weekday-Lifecycle.ps1",
    "Schedule-Weekday-Career-Agent.cmd", "Collect-I-Found-A-Career.ps1",
    "i_found_a_career\collector.py", "i_found_a_career\analyzer.py", "tests\test_collector.py",
    "02_search_profiles\CHATGPT_DESKTOP_MORNING_TASK.md",
    "02_search_profiles\CHATGPT_DESKTOP_PREPARATION_TASK.md",
    "02_search_profiles\CHATGPT_DESKTOP_SETUP.txt",
    "02_search_profiles\SCHEDULER_DROPBOX_BRIDGE_SETUP.txt", "Import-Career-Inbox.ps1", "tests\test_onboarding.py", "tests\test_webapp.py"
)
foreach ($Relative in $ObsoleteFiles) {
    $ObsoletePath = Join-Path $Destination $Relative
    if (Test-Path $ObsoletePath) {
        Remove-Item -LiteralPath $ObsoletePath -Force
    }
}

$Python = Join-Path $Destination ".venv\Scripts\python.exe"
& $Python -m pip install -r (Join-Path $Destination "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed with exit code $LASTEXITCODE." }
Push-Location $Destination
try {
    & $Python -m i_found_a_career.cli --root $Destination install-defaults
    if ($LASTEXITCODE -ne 0) { throw "install-defaults failed." }
    & $Python -m pip install pytest pytest-subtests
    if ($LASTEXITCODE -ne 0) { throw "Test tool installation failed with exit code $LASTEXITCODE." }
    & $Python -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "Career Agent tests failed with exit code $LASTEXITCODE." }
} finally {
    Pop-Location
}
Get-ChildItem -Path $Destination -Directory -Filter "__pycache__" -Recurse -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force

Write-Host ""
Write-Host "I FOUND A CAREER updated successfully." -ForegroundColor Green
Write-Host "Your profile, resume, queue, applications, and history were preserved."
Write-Host "No paid API key is used by this version." -ForegroundColor Green
Write-Host "Obsolete paid-API files and stale test files were deleted."
Write-Host "Start the app again with Start-I-Found-A-Career.cmd."
Write-Host "Search now follows the job titles and locations in your own profile."
Write-Host "If you used a Google Drive mailbox, set google_drive_inbox in config\agent_config.json; it is no longer assumed."

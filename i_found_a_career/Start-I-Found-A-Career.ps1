# Weekday 10:00: sync and import, then open the dashboard (decision P1_CAREER_AUTO_OPEN_20261219).
# Turn the opening off with "open_dashboard_automatically": false in config\agent_config.json.
param([switch]$NoOpen)
$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { throw "Virtual environment not found. Run Install-I-Found-A-Career.ps1 first." }

# Production state is local. Google Drive is an optional inbound mailbox, set by "google_drive_inbox" in config\agent_config.json.
$env:IFAC_CODE_ROOT = $ProjectRoot
Remove-Item Env:IFAC_DRIVE_ROOT -ErrorAction SilentlyContinue

foreach ($Folder in @("APPLIED", "09_job_inbox\incoming", "09_job_inbox\processed", "09_job_inbox\rejected")) {
    New-Item -ItemType Directory -Path (Join-Path $ProjectRoot $Folder) -Force | Out-Null
}

Push-Location $ProjectRoot
try {
    # Pull the cloud mailbox first, then ingest into the authoritative local application.
    & (Join-Path $ProjectRoot "Sync-Google-Drive-Shortlist.ps1") -ProjectRoot $ProjectRoot
    if ($LASTEXITCODE -ne 0) { Write-Warning "Google Drive shortlist sync reported an error." }

    & $Python -m i_found_a_career.inbox --root $ProjectRoot
    $ImportExit = $LASTEXITCODE
    if ($ImportExit -ne 0) { Write-Warning "Inbox refresh reported an error (exit $ImportExit). The dashboard will show the recorded status." }

    $Open = -not $NoOpen
    $Config = Join-Path $ProjectRoot "config\agent_config.json"
    if ($Open -and (Test-Path -LiteralPath $Config)) {
        try { if ((Get-Content -LiteralPath $Config -Raw | ConvertFrom-Json).open_dashboard_automatically -eq $false) { $Open = $false } }
        catch { Write-Warning "Could not read agent_config.json; opening the dashboard." }
    }
    # Opens even after a failed import: the dashboard is where that failure is shown.
    if ($Open) {
        $Result = & $Python -m i_found_a_career.launcher ensure --root $ProjectRoot --port 8766 | Select-Object -Last 1 | ConvertFrom-Json
        if ($Result.ok) { if ($Result.restart_needed) { Write-Warning $Result.detail }; Start-Process $Result.url }
        else { Write-Warning "The dashboard could not be opened: $($Result.detail)"; if ($ImportExit -eq 0) { $ImportExit = 1 } }
    }
} finally { Pop-Location }
# Exit 0 when the import succeeded (or another import was already running); non-zero on a real failure.
exit $ImportExit

[CmdletBinding()]
param([string]$ProjectRoot = "", [string]$DriveInboxPath = "")
$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) { $ProjectRoot = $PSScriptRoot }
# Google Drive is optional. The inbox is: -DriveInboxPath, else "google_drive_inbox" in config\agent_config.json, else IFAC_GOOGLE_DRIVE_INBOX.
if ([string]::IsNullOrWhiteSpace($DriveInboxPath)) {
    $ConfigPath = Join-Path $ProjectRoot "config\agent_config.json"
    if (Test-Path -LiteralPath $ConfigPath) {
        try { $DriveInboxPath = [string](Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json).google_drive_inbox }
        catch { Write-Warning "Could not read agent_config.json: $($_.Exception.Message)" }
    }
}
if ([string]::IsNullOrWhiteSpace($DriveInboxPath)) { $DriveInboxPath = $env:IFAC_GOOGLE_DRIVE_INBOX }
if ([string]::IsNullOrWhiteSpace($DriveInboxPath)) { Write-Host "Google Drive is not configured; nothing to sync."; exit 0 }
$Incoming = Join-Path $ProjectRoot "09_job_inbox\incoming"
$Processed = Join-Path $ProjectRoot "09_job_inbox\processed"
$Rejected = Join-Path $ProjectRoot "09_job_inbox\rejected"
New-Item -ItemType Directory -Path $Incoming,$Processed,$Rejected -Force | Out-Null
if (-not (Test-Path -LiteralPath $DriveInboxPath -PathType Container)) { Write-Warning "Google Drive inbox is unavailable: $DriveInboxPath"; exit 0 }

# This script only READS from Drive: it never deletes, moves or renames anything there.
# Only dated morning/evening shortlist JSON handoffs are imported. Google Drive for desktop may add " (1)" to a same-name upload.
$HandoffPattern = '^\d{4}-\d{2}-\d{2}_(morning|evening)_shortlist( \(\d+\))?\.json$'

function Hash([string]$p) {
    $Algorithm = [System.Security.Cryptography.SHA256]::Create()
    $Stream = $null
    try {
        $Stream = [System.IO.File]::OpenRead($p)
        return [System.BitConverter]::ToString($Algorithm.ComputeHash($Stream)).Replace('-', '')
    } finally {
        if ($null -ne $Stream) { $Stream.Dispose() }
        $Algorithm.Dispose()
    }
}
function HashHandled([string]$h) {
    foreach ($d in @($Incoming,$Processed,$Rejected)) { foreach ($f in Get-ChildItem -LiteralPath $d -Filter '*.json' -File -ErrorAction SilentlyContinue) { try { if ((Hash $f.FullName) -eq $h) { return $true } } catch {} } }
    return $false
}
$Imported=0; $Unchanged=0; $Revised=0
foreach ($Source in Get-ChildItem -LiteralPath $DriveInboxPath -File | Where-Object { $_.Name -match $HandoffPattern } | Sort-Object Name) {
    try {
        $Envelope = Get-Content -LiteralPath $Source.FullName -Raw | ConvertFrom-Json
        if ($Envelope.schema_version -ne 1 -or -not $Envelope.run_date -or -not $Envelope.generated_at -or $null -eq $Envelope.jobs) { Write-Warning "Skipped invalid shortlist envelope: $($Source.Name)"; continue }
        $h=Hash $Source.FullName
        if (HashHandled $h) { $Unchanged++; continue }
        $same=@($Incoming,$Processed,$Rejected) | ForEach-Object { Join-Path $_ $Source.Name } | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        $dest=Join-Path $Incoming $Source.Name
        if ($same) { $dest=Join-Path $Incoming (([IO.Path]::GetFileNameWithoutExtension($Source.Name))+'__'+$h.Substring(0,10).ToLower()+'.json'); $Revised++ }
        $tmp=$dest+'.tmp'; Copy-Item -LiteralPath $Source.FullName $tmp -Force; Move-Item -LiteralPath $tmp $dest -Force; $Imported++
    } catch { Write-Warning "Skipped unreadable Drive file '$($Source.Name)': $($_.Exception.Message)" }
}
Write-Host "Google Drive shortlist sync: $Imported new snapshot(s), $Unchanged unchanged, $Revised revised same-name snapshot(s). Inbox: $DriveInboxPath" -ForegroundColor Green
exit 0

# Installs I FOUND A CAREER on a new machine. Safe to re-run: it never overwrites existing files.
# Usage:  powershell -ExecutionPolicy Bypass -File .\Install-I-Found-A-Career.ps1
param([switch]$SkipPackages)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Venv = Join-Path $Root ".venv"
$Python = Join-Path $Venv "Scripts\python.exe"

if (-not (Test-Path $Python)) {
    $Launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($Launcher) { & py -3 -m venv $Venv } else { & python -m venv $Venv }
    if (-not (Test-Path $Python)) { throw "Could not create the virtual environment. Install Python 3.11 or newer first." }
}
if (-not $SkipPackages) {
    & $Python -m pip install --upgrade pip
    & $Python -m pip install -r (Join-Path $Root "requirements.txt")
}
Push-Location $Root
try {
    & $Python -m i_found_a_career.cli --root $Root install-defaults
    if ($LASTEXITCODE -ne 0) { throw "install-defaults failed." }
} finally { Pop-Location }
Write-Host ""
Write-Host "Install finished. Read SETUP.md for the next steps (profile, baseline resume, start script)."

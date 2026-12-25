[CmdletBinding()]
param(
    [string]$Destination = (Join-Path $env:USERPROFILE "I-Found-A-Career")
)

$ErrorActionPreference = "Stop"
$Source = Join-Path $PSScriptRoot "i_found_a_career"

if (-not (Test-Path $Source)) {
    throw "Project payload not found: $Source. Extract the whole ZIP first, then run the installer from the extracted folder."
}

# Find a usable Python BEFORE copying anything, so a missing one leaves nothing behind.
$PythonCommand = $null
foreach ($candidate in @(@("py", "-3"), @("python"))) {
    if (-not (Get-Command $candidate[0] -ErrorAction SilentlyContinue)) { continue }
    $extra = @($candidate | Select-Object -Skip 1)
    try { $ok = & $candidate[0] @extra -c "import sys; print(sys.version_info >= (3, 11))" 2>$null } catch { continue }
    if ("$ok" -eq "True") { $PythonCommand = $candidate; break }
}
if (-not $PythonCommand) {
    throw "Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this installer again. Nothing was installed."
}

New-Item -ItemType Directory -Force -Path $Destination | Out-Null

$conflicts = @()
Get-ChildItem -Path $Source -Recurse -File | ForEach-Object {
    $relative = $_.FullName.Substring($Source.Length).TrimStart('\')
    $target = Join-Path $Destination $relative
    if (Test-Path $target) {
        $conflicts += $target
    }
}

if ($conflicts.Count -gt 0) {
    Write-Host "Installation stopped. These files already exist:" -ForegroundColor Yellow
    $conflicts | ForEach-Object { Write-Host "  $_" }
    Write-Host "Nothing was overwritten. Already installed? Use Update-I-Found-A-Career.cmd instead."
    exit 1
}

Copy-Item -Path (Join-Path $Source "*") -Destination $Destination -Recurse

$PythonExtra = @($PythonCommand | Select-Object -Skip 1)
& $PythonCommand[0] @PythonExtra -m venv (Join-Path $Destination ".venv")
if ($LASTEXITCODE -ne 0) { throw "Creating the Python environment failed." }

$venvPython = Join-Path $Destination ".venv\Scripts\python.exe"
& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r (Join-Path $Destination "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Downloading the required packages failed. Check your internet connection, then double-click Update-I-Found-A-Career.cmd in this folder to finish."
}
Push-Location $Destination
try {
    & $venvPython -m i_found_a_career.cli --root $Destination init
    & $venvPython -m i_found_a_career.cli --root $Destination install-defaults
    if ($LASTEXITCODE -ne 0) { throw "install-defaults failed." }
} finally {
    Pop-Location
}

Write-Host ""
Write-Host "I FOUND A CAREER installed successfully." -ForegroundColor Green
Write-Host "Start: double-click $Destination\Start-I-Found-A-Career.cmd"
Write-Host "Stop:  double-click $Destination\Stop-I-Found-A-Career.cmd"

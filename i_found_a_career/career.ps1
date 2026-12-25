[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CareerArgs
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $Python)) {
    throw "Virtual environment not found. Run the installer first."
}

Push-Location $ProjectRoot
try {
    & $Python -m i_found_a_career.cli --root $ProjectRoot @CareerArgs
    $result = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $result

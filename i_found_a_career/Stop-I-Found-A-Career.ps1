# Stops the I Found a Career web server that was started for THIS folder, and nothing else.
param([string]$Root = $PSScriptRoot)
$Root = $Root.TrimEnd('\')
$pattern = '--root\s+"?' + [regex]::Escape($Root) + '\\?"?(\s|$)'
$found = @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -match 'i_found_a_career\.webapp' -and $_.CommandLine -match $pattern })
foreach ($process in $found) { Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue }
if ($found.Count) { Write-Host "I Found a Career stopped." } else { Write-Host "I Found a Career was not running." }

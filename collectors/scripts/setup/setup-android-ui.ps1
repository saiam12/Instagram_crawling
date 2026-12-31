$ErrorActionPreference = 'Stop'
$runtime = Join-Path (Split-Path (Split-Path $PSScriptRoot)) 'scripts\android\tools\android-ui'
$node = Get-Command node.exe -ErrorAction SilentlyContinue
$npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $node -or -not $npm) { throw 'Install Node.js (20.19+, 22.12+, or 24+), reopen PowerShell, then run this script again.' }
$nodeVersion = [version]((& $node.Source --version).Trim().TrimStart('v') -replace '-.*$', '')
$supportedNode = ($nodeVersion -ge [version]'24.0.0') -or
    ($nodeVersion.Major -eq 22 -and $nodeVersion -ge [version]'22.12.0') -or
    ($nodeVersion.Major -eq 20 -and $nodeVersion -ge [version]'20.19.0')
if (-not $supportedNode) { throw "Node.js 20.19+, 22.12+, or 24+ is required for the Android UI runtime (found v$nodeVersion)." }
$savedPreference = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    & $npm.Source ci --prefix $runtime --no-audit --no-fund 2>&1 | ForEach-Object { Write-Host $_ }
    $installExitCode = $LASTEXITCODE
}
finally { $ErrorActionPreference = $savedPreference }
if ($installExitCode -ne 0) { throw 'Android UI runtime installation failed. See the npm output above.' }
Write-Host 'Android UI runtime installed. The collector starts its local server automatically.'

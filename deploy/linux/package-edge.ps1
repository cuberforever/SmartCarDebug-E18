<#
.SYNOPSIS
Build and verify the SmartCar Edge deployment bundle with Python 3.11+.
.EXAMPLE
.\deploy\linux\package-edge.ps1 -Python C:\Path\To\python.exe
#>
[CmdletBinding()]
param(
    [string]$Python = "python",
    [string]$OutputDir = "dist/edge",
    [switch]$Overwrite
)
$ErrorActionPreference = "Stop"
$packageScript = Join-Path $PSScriptRoot "package_edge.py"
$packageArguments = @($packageScript, "--output-dir", $OutputDir)
if ($Overwrite) {
    $packageArguments += "--overwrite"
}
& $Python @packageArguments
if ($LASTEXITCODE -ne 0) {
    throw "Edge packaging failed. Check Python 3.11+, pip, setuptools and wheel in the selected environment."
}

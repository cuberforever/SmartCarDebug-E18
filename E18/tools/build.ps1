$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$CmsisToolboxBin = if ($env:CMSIS_TOOLBOX_BIN) {
    $env:CMSIS_TOOLBOX_BIN
} else {
    "$HOME/.vscode/extensions/arm.cmsis-csolution-1.70.0-win32-x64/tools/cmsis-toolbox/bin"
}
$Ac6Bin = if ($env:AC6_TOOLCHAIN_6_24_0) {
    $env:AC6_TOOLCHAIN_6_24_0
} else {
    "$HOME/.vcpkg/artifacts/2139c4c6/compilers.arm.armclang/6.24.0/bin"
}
$NinjaDir = if ($env:NINJA_DIR) {
    $env:NINJA_DIR
} else {
    "$HOME/.vcpkg/artifacts/2139c4c6/tools.ninja.build.ninja/1.12.1"
}
$Ninja = Join-Path $NinjaDir "ninja.exe"
$Cbuild = Join-Path $CmsisToolboxBin "cbuild.exe"

if (-not (Test-Path $Cbuild)) {
    throw "cbuild.exe not found: $Cbuild"
}
if (-not (Test-Path $Ac6Bin)) {
    throw "ARM Compiler 6 path not found: $Ac6Bin"
}
if (-not (Test-Path $Ninja)) {
    throw "ninja.exe not found: $Ninja"
}

$env:AC6_TOOLCHAIN_6_24_0 = $Ac6Bin
$env:CMSIS_TOOLBOX_BIN = $CmsisToolboxBin
$env:PATH = "$NinjaDir;$Ac6Bin;$env:PATH"
$env:CMAKE_MAKE_PROGRAM = $Ninja

$Log = Join-Path $Root "build.log"

Push-Location $Root
try {
    # Refresh code/smartcar_build_id.h before cbuild starts. The project-level
    # GenerateBuildId dependency does the same for direct/cmsis builds; running
    # it here too keeps command-line builds independent of CMake scheduling.
    & (Join-Path $PSScriptRoot "update-build-id.ps1")

    # --target all includes the solution-level GenerateLogIndex step. The CMSIS
    # VS Code build also passes --target all, which is why the same executes
    # step runs when using the CMSIS Build button.
    & $Cbuild "E18.csolution.yml" --active "e18_freertos_debug" --target all -r -q *> $Log
    $BuildExitCode = $LASTEXITCODE

    if ($BuildExitCode -ne 0) {
        Get-Content -LiteralPath $Log -Encoding UTF8 |
            Select-String -Pattern "error:|Error:|FAILED|undefined|L[0-9]+E" -Context 0,2
        throw "E18 build failed with exit code $BuildExitCode. Full log: $Log"
    }

    Get-Content -LiteralPath $Log -Encoding UTF8 |
        Select-String -Pattern "warning:|Warning:|Build summary|Total RO|Total RW|Total ROM" -Context 0,1

    Write-Output "Full build log: $Log"
} finally {
    Pop-Location
}

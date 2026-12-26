param([string]$UV4 = "")

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$Artifacts = Join-Path $env:USERPROFILE ".vcpkg\artifacts"
$Extensions = Join-Path $env:USERPROFILE ".vscode\extensions"

function Find-E18ToolDirectory {
    param([string]$Executable, [string]$Setting, [string[]]$Candidates)
    $override = [Environment]::GetEnvironmentVariable($Setting)
    if ($override) {
        $path = Join-Path $override $Executable
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            throw "$Setting does not contain $Executable ($override)"
        }
        return $override
    }
    foreach ($pattern in $Candidates) {
        $match = Get-ChildItem -Path $pattern -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
        if ($match) { return $match.DirectoryName }
    }
    $command = Get-Command $Executable -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($command) { return (Split-Path -Parent $command.Source) }
    throw "$Executable not found. Set $Setting to its containing directory."
}

# Prefer explicitly selected tools, then the project's vcpkg versions and
# installed CMSIS extension. Never depend on a particular account or cache ID.
$Ac6Bin = Find-E18ToolDirectory "armclang.exe" "AC6_TOOLCHAIN_6_24_0" @(
    "$Artifacts\*\compilers.arm.armclang\6.24.0\bin\armclang.exe"
)
if ($UV4) {
    & (Join-Path $PSScriptRoot "build-mdk.ps1") -UV4 $UV4 -Ac6Bin $Ac6Bin
    return
}

$CmsisToolboxBin = Find-E18ToolDirectory "cbuild.exe" "CMSIS_TOOLBOX_BIN" @(
    "$Extensions\arm.cmsis-csolution-*\tools\cmsis-toolbox\bin\cbuild.exe",
    "$Artifacts\*\tools.open.cmsis.pack.cmsis.toolbox\*\bin\cbuild.exe"
)
$NinjaDir = Find-E18ToolDirectory "ninja.exe" "NINJA_DIR" @(
    "$Artifacts\*\tools.ninja.build.ninja\1.12.1\ninja.exe"
)
$Ninja = Join-Path $NinjaDir "ninja.exe"
$Cbuild = Join-Path $CmsisToolboxBin "cbuild.exe"

$env:AC6_TOOLCHAIN_6_24_0 = $Ac6Bin
$env:CMSIS_TOOLBOX_BIN = $CmsisToolboxBin
$env:PATH = "$CmsisToolboxBin;$NinjaDir;$Ac6Bin;$env:PATH"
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

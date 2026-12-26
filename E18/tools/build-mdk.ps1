param(
    [Parameter(Mandatory)][string]$UV4,
    [Parameter(Mandatory)][string]$Ac6Bin
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Mdk = Join-Path $Root "mdk"
$Log = Join-Path $Mdk "build-mdk.log"
$Artifact = Join-Path $Mdk "Objects\rt1064.axf"
$UV4 = (Get-Command $UV4 -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$Python = & (Join-Path $PSScriptRoot "find-python.ps1")

function Get-FreshBuildFile([string]$Path) {
    $item = Get-Item -LiteralPath $Path -ErrorAction Stop
    if ($item.PSIsContainer -or !$item.Length -or $item.LastWriteTimeUtc -lt $Started) {
        throw "Missing or stale uVision output: $Path"
    }
    return $item.FullName
}

$PreviousPythonPath = $env:PYTHONPATH
Push-Location $Mdk
try {
    $Started = [DateTime]::UtcNow
    $process = Start-Process -FilePath $UV4 -WorkingDirectory $Mdk -WindowStyle Hidden -PassThru -Wait -ArgumentList @(
        "-r", "rt1064.uvprojx", "-j0", "-o", "build-mdk.log"
    )
    $report = [IO.File]::ReadAllText((Get-FreshBuildFile $Log))
    if ($process.ExitCode -ge 2) {
        # On some AC6 6.19 installs mc_w.l fails in its own selection script.
        # Relink ONLY a complete, newly compiled project with this sole error.
        if ($process.ExitCode -ne 2 -or $report -notmatch "Using Compiler 'V6\.19'" -or
            $report -notmatch '\b(mc_w|c_wu)\.l:SELECTION_SCRIPT\(\d+\): error: L6907E:' -or
            $report -notmatch '\s1 Error\(s\),' -or $report -notmatch 'linking\.\.\.') {
            throw "uVision build failed ($($process.ExitCode)). See $Log"
        }
        $response = Get-FreshBuildFile ".\Objects\rt1064.lnp"
        $objects = @(Get-Content -LiteralPath $response | Where-Object { $_ -match '(?i)\.o"$' })
        if (!$objects.Count) { throw "uVision did not emit an object list: $response" }
        foreach ($entry in $objects) {
            $null = Get-FreshBuildFile ($entry.Trim().Trim('"'))
        }
        $linker = Join-Path $Ac6Bin "armlink.exe"
        $version = & $linker --vsn
        if ($LASTEXITCODE -or ($version -join ' ') -notmatch '\b6\.24\b') {
            throw "The AC6 6.19 L6907E fallback requires armlink 6.24. Set AC6_TOOLCHAIN_6_24_0."
        }
        Write-Warning "uVision AC6 6.19 failed with L6907E. Relinking $($objects.Count) fresh objects using $linker."
        & $linker --via $response
        if ($LASTEXITCODE) { throw "AC6 6.24 relink failed ($LASTEXITCODE)." }
    } elseif ($process.ExitCode -notin 0, 1) {
        throw "Unexpected uVision exit code $($process.ExitCode). See $Log"
    }

    $env:PYTHONPATH = Join-Path (Split-Path -Parent $Root) "gateway"
    $null = Get-FreshBuildFile $Artifact
    $extract = "import sys; from elftools.elf.elffile import ELFFile; from smartcar_debug.index import _build_id; print(_build_id(ELFFile(open(sys.argv[1], 'rb'))))"
    $id = & $Python -B -c $extract $Artifact
    if ($LASTEXITCODE -or $id -notmatch '^[0-9a-f]{32}$') { throw "Invalid build ID in $Artifact" }
    & (Join-Path $PSScriptRoot "update-build-id.ps1") -ProjectFormat MDK -Verify $id
    Write-Output "uVision firmware verified: $Artifact"
    Write-Output "Original uVision log: $Log"
} finally {
    $env:PYTHONPATH = $PreviousPythonPath
    Pop-Location
}

$ErrorActionPreference = "Stop"

# Regenerate the build-specific LOG catalog after the E18 AXF has been linked.
# Invoked by the CMSIS "GenerateLogIndex" execute step; can also be run by hand.
$Root = Split-Path -Parent $PSScriptRoot
$Repo = Split-Path -Parent $Root
$Artifact = Join-Path $Root "out\E18\e18_freertos_debug\E18.axf"
$CompileDb = Join-Path $Root "out\E18\e18_freertos_debug\compile_commands.json"
$Output = Join-Path $Root "out\E18\e18_freertos_debug\E18-log-index.json"

if (-not (Test-Path -LiteralPath $Artifact)) {
    throw "E18 AXF not found: $Artifact"
}
if (-not (Test-Path -LiteralPath $CompileDb)) {
    throw "compile_commands.json not found: $CompileDb"
}

$candidates = @()
if ($env:SMARTCAR_PYTHON) {
    $candidates += $env:SMARTCAR_PYTHON
}
$candidates += @(
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python314\python.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"),
    (Join-Path $env:USERPROFILE "miniconda3\python.exe"),
    (Join-Path $env:USERPROFILE "anaconda3\python.exe")
)
$pythonCommand = Get-Command python -ErrorAction SilentlyContinue
if ($pythonCommand -and $pythonCommand.Source -and $pythonCommand.Source -notmatch 'WindowsApps') {
    $candidates += $pythonCommand.Source
}

$Python = $null
foreach ($candidate in ($candidates | Select-Object -Unique)) {
    if (-not $candidate -or $candidate -match 'WindowsApps' -or -not (Test-Path -LiteralPath $candidate)) {
        continue
    }
    $version = & $candidate -c "import sys; print(sys.version_info[0] * 100 + sys.version_info[1])" 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $version) {
        continue
    }
    if ([int]$version -lt 311) {
        continue
    }
    & $candidate -c "import elftools" 2>$null
    if ($LASTEXITCODE -ne 0) {
        continue
    }
    $Python = $candidate
    break
}
if (-not $Python) {
    throw "Python 3.11+ with pyelftools not found. Install it or set SMARTCAR_PYTHON to the interpreter path."
}

$previousPythonPath = $env:PYTHONPATH
$env:PYTHONPATH = Join-Path $Repo "gateway"
Push-Location $Root
try {
    $json = & $Python -m smartcar_debug.log_index `
        --root . `
        --artifact "out/E18/e18_freertos_debug/E18.axf" `
        --compile-db "out/E18/e18_freertos_debug/compile_commands.json" `
        user/src code/core code/port/rt1064
    if ($LASTEXITCODE -ne 0) {
        throw "smartcar_debug.log_index failed with exit code $LASTEXITCODE"
    }
    $text = ($json | Out-String).Trim()
    $parsed = $text | ConvertFrom-Json
    # cbuild can launch Windows PowerShell with a module path inherited from pwsh.
    # Use the runtime directly so validation also works without Get-FileHash.
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $hash = [BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($Artifact))).Replace("-", "").ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
    if ($parsed.artifact_sha256 -ne $hash) {
        throw "Generated log catalog does not match the AXF: $($parsed.artifact_sha256) != $hash"
    }
    # The build ID is a pre-build fingerprint of the inputs, not a hash of the
    # AXF. Verify that the linked firmware really carries the fingerprint of the
    # source tree on disk; a stale generated header or a build that bypassed the
    # GenerateBuildId step fails here, before the log catalog is replaced.
    if (-not $parsed.build_id) {
        throw "AXF has no 16-byte smartcar_build_id symbol"
    }
    & (Join-Path $PSScriptRoot "update-build-id.ps1") -Verify $parsed.build_id
    # Readers must see either the previous complete catalog or the new one.
    $temp = "$Output.$PID.tmp"
    try {
        [IO.File]::WriteAllText($temp, $text + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Output)) {
            # PowerShell 5.1 coerces plain $null to an invalid empty backup path.
            [IO.File]::Replace($temp, $Output, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($temp, $Output)
        }
    } finally {
        if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
    }
    Write-Host "Log catalog updated: $Output"
} finally {
    Pop-Location
    $env:PYTHONPATH = $previousPythonPath
}

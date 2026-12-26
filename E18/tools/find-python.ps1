# Both CMSIS catalog generation and the optional uVision build verify the
# linked AXF through the gateway's ELF parser. Return one interpreter path.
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

return $Python

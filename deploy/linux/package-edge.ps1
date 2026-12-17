<#
.SYNOPSIS
Build and verify the SmartCar Edge deployment bundle.

.DESCRIPTION
Builds the gateway wheel from the whitelisted gateway sources, verifies that
the wheel contains every web asset and no local state/secrets, then assembles
a whitelisted Edge deployment bundle with the Edge example config, systemd
unit, deployment docs and SHA256SUMS.txt.

The script only writes below -OutputDir and a temporary directory. It never
edits the repository sources or an existing deployment on the OrangePi.
Existing output for the same version is kept unless -Overwrite is given.

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deploy\linux\package-edge.ps1 -Python C:\Path\To\python.exe
#>
[CmdletBinding()]
param(
    [string]$Python = "python",
    [string]$OutputDir = "dist/edge",
    [switch]$Overwrite
)

$ErrorActionPreference = "Stop"

function Get-TextSha256 {
    param([Parameter(Mandatory = $true)][string]$Path)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            $bytes = $sha.ComputeHash($stream)
        } finally {
            $stream.Dispose()
        }
    } finally {
        $sha.Dispose()
    }
    return ([BitConverter]::ToString($bytes)).Replace("-", "").ToLowerInvariant()
}

function Copy-BundleFile {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    if (-not (Test-Path -LiteralPath $Source -PathType Leaf)) {
        throw "Required source file is missing: $Source"
    }
    $parent = Split-Path -Parent $Destination
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    Copy-Item -LiteralPath $Source -Destination $Destination -Force
}

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path
$PyProject = Join-Path $RepoRoot "pyproject.toml"
$SourcePkg = Join-Path $RepoRoot "gateway\smartcar_debug"
$SourceWeb = Join-Path $SourcePkg "web"
$RequiredWeb = @("index.html", "logs.html", "logs.js", "workbench.js", "workbench.css",
    "annotations.js", "annotations.css")

foreach ($required in @($PyProject, $SourcePkg, $SourceWeb)) {
    if (-not (Test-Path -LiteralPath $required)) {
        throw "Repository source is missing: $required"
    }
}

$PythonCommand = Get-Command $Python -ErrorAction SilentlyContinue
if ($PythonCommand) {
    $PythonExe = $PythonCommand.Source
} elseif (Test-Path -LiteralPath $Python -PathType Leaf) {
    $PythonExe = (Resolve-Path -LiteralPath $Python).Path
} else {
    throw "Python was not found: $Python. Pass -Python with an absolute path to Python 3.11+."
}

$PythonInfo = (& $PythonExe -c "import sys; print('%d.%d' % sys.version_info[:2])").Trim()
if ($LASTEXITCODE -ne 0 -or -not $PythonInfo) {
    throw "Cannot run Python: $PythonExe"
}
$PythonParts = $PythonInfo.Split(".")
if ([int]$PythonParts[0] -lt 3 -or ([int]$PythonParts[0] -eq 3 -and [int]$PythonParts[1] -lt 11)) {
    throw "Python 3.11+ is required, got $PythonInfo ($PythonExe)"
}

$Version = (& $PythonExe -c "import tomllib, pathlib; print(tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['version'])" 2>$null).Trim()
if ($LASTEXITCODE -ne 0 -or -not $Version) {
    throw "Cannot read project.version from $PyProject"
}

if ([System.IO.Path]::IsPathRooted($OutputDir)) {
    $OutputRoot = [System.IO.Path]::GetFullPath($OutputDir)
} else {
    $OutputRoot = [System.IO.Path]::GetFullPath((Join-Path $RepoRoot $OutputDir))
}
$BundleName = "smartcar-edge-$Version"
$BundleDest = Join-Path $OutputRoot $BundleName
$ArchiveDest = Join-Path $OutputRoot ($BundleName + ".tar.gz")

if (-not $Overwrite) {
    if (Test-Path -LiteralPath $BundleDest) {
        throw "Output already exists: $BundleDest. Use -Overwrite to replace only these generated artifacts."
    }
    if (Test-Path -LiteralPath $ArchiveDest) {
        throw "Output already exists: $ArchiveDest. Use -Overwrite to replace only these generated artifacts."
    }
}

$TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("smartcar-edge-build-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TempRoot | Out-Null

try {
    # 1. Copy only the gateway package sources and web assets into a clean build tree.
    $TempSrc = Join-Path $TempRoot "src"
    $PkgDest = Join-Path $TempSrc "gateway\smartcar_debug"
    $WebDest = Join-Path $PkgDest "web"
    New-Item -ItemType Directory -Path $WebDest -Force | Out-Null
    Copy-Item -LiteralPath $PyProject -Destination (Join-Path $TempSrc "pyproject.toml") -Force

    $SourcePyFiles = @(Get-ChildItem -LiteralPath $SourcePkg -File -Filter "*.py" | Sort-Object Name)
    if ($SourcePyFiles.Count -eq 0) {
        throw "No Python modules found in $SourcePkg"
    }
    foreach ($file in $SourcePyFiles) {
        Copy-Item -LiteralPath $file.FullName -Destination (Join-Path $PkgDest $file.Name) -Force
    }

    $SourceWebFiles = @(Get-ChildItem -LiteralPath $SourceWeb -File | Where-Object {
        @(".html", ".js", ".css") -contains $_.Extension.ToLowerInvariant()
    } | Sort-Object Name)
    foreach ($file in $SourceWebFiles) {
        Copy-Item -LiteralPath $file.FullName -Destination (Join-Path $WebDest $file.Name) -Force
    }
    foreach ($name in $RequiredWeb) {
        if (-not (Test-Path -LiteralPath (Join-Path $WebDest $name) -PathType Leaf)) {
            throw "Required web asset is missing from source: web/$name"
        }
    }

    # 2. Build a pure-Python wheel without network access or build isolation.
    $WheelTemp = Join-Path $TempRoot "wheel"
    New-Item -ItemType Directory -Path $WheelTemp | Out-Null
    Push-Location -LiteralPath $TempSrc
    try {
        & $PythonExe -m pip wheel --no-index --no-deps --no-build-isolation --disable-pip-version-check --wheel-dir $WheelTemp $TempSrc
        if ($LASTEXITCODE -ne 0) {
            throw "pip wheel failed. The build needs setuptools>=64 installed in the selected Python environment."
        }
    } finally {
        Pop-Location
    }

    $Wheels = @(Get-ChildItem -LiteralPath $WheelTemp -File -Filter "*.whl")
    if ($Wheels.Count -ne 1) {
        throw "Expected exactly one wheel, found $($Wheels.Count)"
    }
    $WheelPath = $Wheels[0].FullName
    $WheelName = $Wheels[0].Name
    $ExpectedWheelName = "smartcar_debug-$Version-py3-none-any.whl"
    if ($WheelName -ne $ExpectedWheelName) {
        throw "Unexpected wheel name: $WheelName (expected $ExpectedWheelName)"
    }

    # 3. Verify the wheel file list and reject local state, secrets, caches and recordings.
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $ExpectedEntries = New-Object System.Collections.Generic.List[string]
    foreach ($file in $SourcePyFiles) { $ExpectedEntries.Add("smartcar_debug/" + $file.Name) }
    foreach ($file in $SourceWebFiles) { $ExpectedEntries.Add("smartcar_debug/web/" + $file.Name) }

    $zip = [System.IO.Compression.ZipFile]::OpenRead($WheelPath)
    try {
        $WheelEntries = @($zip.Entries | Where-Object { -not $_.FullName.EndsWith("/") } | ForEach-Object { $_.FullName })
        foreach ($entry in $WheelEntries) {
            if ($entry -match "(^|/)\.\.(/|$)" -or $entry -match "^/") {
                throw "Unsafe wheel entry path: $entry"
            }
            if ($entry -match "(^|/)(_local|__pycache__|recordings)(/|$)" -or
                $entry -match "\.(pem|key|crt|p12|pfx|sqlite3?|db|mcap|pyc|pyo|log|toml)$") {
                throw "Forbidden file in wheel: $entry"
            }
            $allowed = $ExpectedEntries.Contains($entry) -or $entry -match "^smartcar_debug-[^/]+\.dist-info/"
            if (-not $allowed) {
                throw "Unexpected file in wheel: $entry"
            }
        }
        foreach ($entry in $ExpectedEntries) {
            if ($WheelEntries -notcontains $entry) {
                throw "Wheel is missing required file: $entry"
            }
        }
        if (-not ($WheelEntries | Where-Object { $_ -like "smartcar_debug/web/*" })) {
            throw "Wheel has no smartcar_debug/web assets"
        }
    } finally {
        $zip.Dispose()
    }
    Write-Host ("WHEEL OK: {0} files, {1} web assets" -f $WheelEntries.Count, @($WheelEntries | Where-Object { $_ -like "smartcar_debug/web/*" }).Count)

    # 4. Assemble the whitelisted deployment bundle in a temporary directory.
    $StageRoot = Join-Path $TempRoot "bundle"
    $StageBundle = Join-Path $StageRoot $BundleName
    $BundleSources = @(
        @{ Source = $WheelPath; Relative = $WheelName },
        @{ Source = (Join-Path $RepoRoot "deploy\linux\edge.toml.example"); Relative = "deploy/linux/edge.toml.example" },
        @{ Source = (Join-Path $RepoRoot "deploy\linux\smartcar-debug.service"); Relative = "deploy/linux/smartcar-debug.service" },
        @{ Source = (Join-Path $RepoRoot "docs\porting\orangepi-deploy-checklist.md"); Relative = "docs/porting/orangepi-deploy-checklist.md" },
        @{ Source = (Join-Path $RepoRoot "docs\porting\orangepi.txt"); Relative = "docs/porting/orangepi.txt" }
    )
    foreach ($item in $BundleSources) {
        Copy-BundleFile -Source $item.Source -Destination (Join-Path $StageBundle ($item.Relative -replace "/", "\"))
    }

    $HashLines = New-Object System.Collections.Generic.List[string]
    foreach ($item in ($BundleSources | Sort-Object { $_.Relative })) {
        $target = Join-Path $StageBundle ($item.Relative -replace "/", "\")
        $HashLines.Add((Get-TextSha256 -Path $target) + "  " + $item.Relative)
    }
    [System.IO.File]::WriteAllText((Join-Path $StageBundle "SHA256SUMS.txt"), (($HashLines -join "`n") + "`n"), [System.Text.Encoding]::ASCII)

    $ExpectedBundleFiles = @($BundleSources | ForEach-Object { $_.Relative }) + @("SHA256SUMS.txt")

    # 5. Create the tar.gz and verify its entries against the same whitelist.
    $TarCommand = Get-Command tar.exe -ErrorAction SilentlyContinue
    if (-not $TarCommand) {
        throw "tar.exe was not found. Windows 10 1803+ provides it; alternatively transfer the verified directory."
    }
    $TempArchive = Join-Path $TempRoot ($BundleName + ".tar.gz")
    Push-Location -LiteralPath $StageRoot
    try {
        & $TarCommand.Source -czf $TempArchive $BundleName
        if ($LASTEXITCODE -ne 0) {
            throw "tar.exe failed to create the archive"
        }
    } finally {
        Pop-Location
    }

    $TarEntries = @(& $TarCommand.Source -tzf $TempArchive)
    if ($LASTEXITCODE -ne 0) {
        throw "tar.exe failed to list the archive"
    }
    $ArchiveFiles = New-Object System.Collections.Generic.List[string]
    foreach ($rawEntry in $TarEntries) {
        $entry = $rawEntry.TrimEnd("/")
        if (-not $entry -or $entry -eq $BundleName) { continue }
        if ($entry -match "(^|/)\.\.(/|$)" -or $entry -match "^/") {
            throw "Unsafe archive entry: $rawEntry"
        }
        if (-not $entry.StartsWith($BundleName + "/")) {
            throw "Archive contains an entry outside $BundleName/: $rawEntry"
        }
        $relative = $entry.Substring($BundleName.Length + 1)
        if ($relative -match "(^|/)(_local|__pycache__|recordings)(/|$)" -or
            $relative -match "\.(pem|key|crt|p12|pfx|sqlite3?|db|mcap|pyc|pyo|log)$" -or
            $relative -match "(^|/)(host\.toml|edge\.toml|gateway\.sqlite3)$") {
            throw "Forbidden file in archive: $relative"
        }
        if (-not $rawEntry.EndsWith("/")) {
            $ArchiveFiles.Add($relative)
        }
    }
    foreach ($expected in $ExpectedBundleFiles) {
        if ($ArchiveFiles -notcontains $expected) {
            throw "Archive is missing required file: $expected"
        }
    }
    foreach ($actual in $ArchiveFiles) {
        if ($ExpectedBundleFiles -notcontains $actual) {
            throw "Unexpected file in archive: $actual"
        }
    }
    Write-Host ("BUNDLE OK: {0} files" -f $ArchiveFiles.Count)

    # 6. Publish the verified outputs. Never touch any other output or user data.
    if (-not (Test-Path -LiteralPath $OutputRoot)) {
        New-Item -ItemType Directory -Path $OutputRoot -Force | Out-Null
    }
    if ($Overwrite) {
        foreach ($target in @($BundleDest, $ArchiveDest)) {
            $fullTarget = [System.IO.Path]::GetFullPath($target)
            if (-not $fullTarget.StartsWith($OutputRoot + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
                throw "Refusing to remove output outside ${OutputRoot}: $fullTarget"
            }
            if (Test-Path -LiteralPath $fullTarget) {
                Remove-Item -LiteralPath $fullTarget -Recurse -Force
            }
        }
    }
    Copy-Item -LiteralPath $StageBundle -Destination $BundleDest -Recurse -Force
    Copy-Item -LiteralPath $TempArchive -Destination $ArchiveDest -Force

    $WheelHash = Get-TextSha256 -Path (Join-Path $BundleDest $WheelName)
    $ArchiveHash = Get-TextSha256 -Path $ArchiveDest
    Write-Host ("Python: {0} ({1})" -f $PythonInfo, $PythonExe)
    Write-Host ("Bundle directory: {0}" -f $BundleDest)
    Write-Host ("Archive: {0}" -f $ArchiveDest)
    Write-Host ("Wheel SHA-256: {0}" -f $WheelHash)
    Write-Host ("Archive SHA-256: {0}" -f $ArchiveHash)
    Write-Host "Next: tar -tzf <archive>; scp <archive> to the OrangePi; verify SHA256SUMS.txt after extraction."
} finally {
    if (Test-Path -LiteralPath $TempRoot) {
        Remove-Item -LiteralPath $TempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

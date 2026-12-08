[CmdletBinding()]
param(
    [string]$Version = ""
)

$ErrorActionPreference = "Stop"

$PackagingDir = $PSScriptRoot
$AppRoot = Split-Path -Parent $PackagingDir
$RepoRoot = Split-Path -Parent $AppRoot
$TauriRoot = Join-Path $AppRoot "tauri-app\src-tauri"
$OutputDir = Join-Path $RepoRoot "dist"
$BuildRoot = Join-Path $AppRoot "build\linux-prebuilt"
$CacheRoot = Join-Path $BuildRoot "cache"
$WheelDir = Join-Path $BuildRoot "wheels"
$BuildScript = Join-Path $PackagingDir "linux\build_linux_prebuilt.sh"

$PythonVersion = "3.8.18"
$PythonRelease = "20240107"
$PythonArchiveName = "cpython-$PythonVersion+$PythonRelease-x86_64-unknown-linux-gnu-install_only.tar.gz"
$PythonSha256 = "cc900726935ef5970a846e710384a79a7f4d725e44536dae75791ccda4ed96f8"
$PythonUrl = "https://github.com/indygreg/python-build-standalone/releases/download/$PythonRelease/cpython-$PythonVersion%2B$PythonRelease-x86_64-unknown-linux-gnu-install_only.tar.gz"

$ElectronVersion = "17.4.11"
$ElectronArchiveName = "electron-v$ElectronVersion-linux-x64.zip"
$ElectronSha256 = "c40cc41da8f7958b4edbef953e9b0b4e830689467d1f1993c4d298677e6d0047"
$ElectronUrl = "https://github.com/electron/electron/releases/download/v$ElectronVersion/$ElectronArchiveName"

function Assert-Path {
    param([string]$Path, [string]$Description)
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "$Description not found: $Path"
    }
}

function Get-ConfiguredVersion {
    $cargoToml = Get-Content -Raw -LiteralPath (Join-Path $TauriRoot "Cargo.toml")
    $match = [regex]::Match($cargoToml, '(?m)^version\s*=\s*"([^"]+)"')
    if (-not $match.Success) {
        throw "Could not read version from Cargo.toml"
    }
    return $match.Groups[1].Value
}

function Get-CheckedDownload {
    param(
        [string]$Url,
        [string]$Destination,
        [string]$ExpectedSha256
    )

    if (Test-Path -LiteralPath $Destination) {
        $existingHash = (Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($existingHash -eq $ExpectedSha256) {
            return
        }
        Remove-Item -LiteralPath $Destination -Force
    }

    Write-Host "Downloading $Url"
    & curl.exe -fL --retry 4 --retry-delay 2 --connect-timeout 30 `
        --output $Destination $Url
    if ($LASTEXITCODE -ne 0) {
        throw "Download failed: $Url"
    }

    $actualHash = (Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $ExpectedSha256) {
        Remove-Item -LiteralPath $Destination -Force
        throw "SHA256 mismatch for $Destination. Expected $ExpectedSha256, got $actualHash"
    }
}

Assert-Path $BuildScript "Linux prebuilt build script"
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python is required to download Linux wheels and create the archive."
}
if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) {
    throw "curl.exe is required to download Linux build inputs."
}

$GitBash = Join-Path $env:ProgramFiles "Git\bin\bash.exe"
if (-not (Test-Path -LiteralPath $GitBash)) {
    throw "Git Bash is required to assemble the Linux package: $GitBash"
}
if ([string]::IsNullOrWhiteSpace($Version)) {
    $Version = Get-ConfiguredVersion
}
if ($Version -notmatch '^[0-9]+(?:\.[0-9]+){1,3}$') {
    throw "Invalid application version: $Version"
}

New-Item -ItemType Directory -Force -Path $CacheRoot, $WheelDir, $OutputDir | Out-Null
$PythonArchive = Join-Path $CacheRoot $PythonArchiveName
$ElectronArchive = Join-Path $CacheRoot $ElectronArchiveName

Get-CheckedDownload $PythonUrl $PythonArchive $PythonSha256
Get-CheckedDownload $ElectronUrl $ElectronArchive $ElectronSha256

Write-Host "Downloading Python wheels for CPython 3.8 / manylinux2014..."
Get-ChildItem -LiteralPath $WheelDir -Filter "*.whl" -File -ErrorAction SilentlyContinue |
    Remove-Item -Force
& python -m pip download `
    --dest $WheelDir `
    --only-binary=:all: `
    --platform manylinux2014_x86_64 `
    --python-version 38 `
    --implementation cp `
    --abi cp38 `
    openpyxl==3.1.5 PyYAML==6.0.2
if ($LASTEXITCODE -ne 0) {
    throw "Could not download the Linux Python wheels."
}

$previousEnvironment = @{}
$environment = @{
    APP_VERSION = $Version
    SOURCE_ROOT = $AppRoot
    DIST_ROOT = $OutputDir
    BUILD_ROOT = $BuildRoot
    CACHE_ROOT = $CacheRoot
    WHEEL_DIR = $WheelDir
    PYTHON_ARCHIVE = $PythonArchive
    ELECTRON_ARCHIVE = $ElectronArchive
    SOURCE_DATE_EPOCH = "1763884800"
}
foreach ($name in $environment.Keys) {
    $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
    [Environment]::SetEnvironmentVariable($name, $environment[$name], "Process")
}

try {
    $BuildScriptUnix = (& $GitBash -lc "cygpath -u '$($BuildScript -replace '\\', '/')'").Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($BuildScriptUnix)) {
        throw "Could not resolve the build script path in Git Bash."
    }
    Write-Host "Building Prisma $Version for CentOS 7.9 x86_64..."
    & $GitBash -lc "bash '$BuildScriptUnix'"
    if ($LASTEXITCODE -ne 0) {
        throw "CentOS 7.9 Linux package build failed with exit code $LASTEXITCODE"
    }
}
finally {
    foreach ($name in $environment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], "Process")
    }
}

$ArchivePath = Join-Path $OutputDir "Prisma-Linux-x64-$Version-offline.tar.gz"
$ChecksumPath = "$ArchivePath.sha256"
Assert-Path $ArchivePath "Linux package"
$archive = Get-Item -LiteralPath $ArchivePath
if ($archive.Length -lt 100MB) {
    throw "Linux package is unexpectedly small: $($archive.Length) bytes"
}

$ManualPath = Join-Path $OutputDir "Prisma-CentOS7.9-离线安装手册.md"
Copy-Item -LiteralPath (Join-Path $PackagingDir "LINUX-INSTALL.md") `
    -Destination $ManualPath -Force
$UserManualPath = Join-Path $OutputDir "Prisma-CentOS7.9-普通用户安装手册.md"
Copy-Item -LiteralPath (Join-Path $AppRoot "docs\集中式多用户-CentOS7.9-普通用户安装.md") `
    -Destination $UserManualPath -Force

$hash = Get-FileHash -LiteralPath $ArchivePath -Algorithm SHA256
Write-Host ""
Write-Host "Linux package created:"
Write-Host "  $($archive.FullName)"
Write-Host ("  Size: {0:N1} MB" -f ($archive.Length / 1MB))
Write-Host "  SHA256: $($hash.Hash)"
Write-Host "  Checksum: $ChecksumPath"
Write-Host "  Manual: $ManualPath"
Write-Host "  User manual: $UserManualPath"
Write-Host "  Target: CentOS 7.9 x86_64 (glibc 2.17, fully offline)"

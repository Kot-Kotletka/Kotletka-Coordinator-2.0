param(
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [string]$OutputDirectory = "",
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $Workspace "build\CoordinatorNativeBackend"
}
$OutputDirectory = [System.IO.Path]::GetFullPath($OutputDirectory)
$entryPoint = Join-Path $Workspace "tools\watchman_coordinator2_native_bridge.py"
$versionHeader = Join-Path $Workspace "tools\kotletka_coordinator_version.h"
$spreadCatalog = Join-Path $Workspace "tools\watchman_spread_catalog.npz"
$applicationIcon = Join-Path $Workspace "assets\kotletka_cat_laptop.ico"
$workPath = Join-Path $Workspace "analysis\pyinstaller_coordinator_native_backend"
$specPath = Join-Path $Workspace "analysis"

if (-not (Test-Path -LiteralPath $entryPoint)) {
    throw "Native backend entry point is missing: $entryPoint"
}
if (-not (Test-Path -LiteralPath $versionHeader)) {
    throw "Coordinator version source is missing: $versionHeader"
}
if (-not (Test-Path -LiteralPath $applicationIcon -PathType Leaf)) {
    throw "Coordinator application icon is missing: $applicationIcon"
}
if ([string]::IsNullOrWhiteSpace($Python)) {
    $workspacePython = Join-Path $Workspace ".venv\Scripts\python.exe"
    $Python = if (Test-Path -LiteralPath $workspacePython) {
        $workspacePython
    } else {
        "python"
    }
}
$pythonVersion = (& $Python -c "import platform; print(platform.python_version())").Trim()
if ($LASTEXITCODE -ne 0 -or $pythonVersion -ne "3.12.13") {
    throw "Native backend requires CPython 3.12.13, found '$pythonVersion'"
}
$pyInstallerVersion = (& $Python -m PyInstaller --version).Trim()
if ($LASTEXITCODE -ne 0 -or $pyInstallerVersion -ne "6.21.0") {
    throw "Native backend requires PyInstaller 6.21.0, found '$pyInstallerVersion'"
}

# The coordinator uses only SHA-1/SHA-256 for deterministic local IDs. CPython
# ships both algorithms as built-ins, so importing OpenSSL's _hashlib would add
# an otherwise unused 8 MB libcrypto DLL. Prove the fallback before packaging.
& $Python -c @"
import sys
sys.modules['_hashlib'] = None
import hashlib
assert hashlib.sha1(b'abc').hexdigest() == 'a9993e364706816aba3e25717850c26c9cd0d89d'
assert hashlib.sha256(b'abc').hexdigest() == 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'
"@
if ($LASTEXITCODE -ne 0) {
    throw "CPython built-in SHA fallback is unavailable"
}
& $Python -c "import sys; sys.path.insert(0, sys.argv[1]); import watchman_spread_plan as s; s._catalog_identities(0)" (Join-Path $Workspace "tools")
if ($LASTEXITCODE -ne 0) {
    throw "Planner ID catalogue integrity check failed"
}

New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
$pyInstallerName = "KotletkaCoordinatorBackend"
$runtimeDirectory = Join-Path $OutputDirectory $pyInstallerName
$runtimeOutput = Join-Path $runtimeDirectory "$pyInstallerName.exe"
foreach ($staleName in @(
    "KotletkaCoordinator2.backend",
    "KotletkaCoordinator2.backend.exe",
    "KotletkaCoordinatorRuntime.exe",
    "KotletkaCoordinatorBackend.exe"
)) {
    $stalePath = Join-Path $OutputDirectory $staleName
    if (Test-Path -LiteralPath $stalePath -PathType Leaf) {
        Remove-Item -LiteralPath $stalePath -Force
    }
}

# The private backend is packaged as onedir/windowed. It therefore runs as one
# process, creates no console/conhost, and can still use the anonymous standard
# handles explicitly supplied by the native frontend. The complete directory
# is embedded into the public single-file launcher later in the release build.
$previousHashSeed = [Environment]::GetEnvironmentVariable(
    "PYTHONHASHSEED",
    [EnvironmentVariableTarget]::Process
)
$previousSourceDateEpoch = [Environment]::GetEnvironmentVariable(
    "SOURCE_DATE_EPOCH",
    [EnvironmentVariableTarget]::Process
)
$sourceDateEpoch = (& git -C $Workspace show -s --format=%ct HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $sourceDateEpoch -notmatch '^\d+$') {
    throw "Native backend source commit timestamp is unavailable"
}
[Environment]::SetEnvironmentVariable(
    "PYTHONHASHSEED",
    "0",
    [EnvironmentVariableTarget]::Process
)
[Environment]::SetEnvironmentVariable(
    "SOURCE_DATE_EPOCH",
    $sourceDateEpoch,
    [EnvironmentVariableTarget]::Process
)
try {
    & $Python -m PyInstaller `
        --onedir `
        --windowed `
        --contents-directory _runtime `
        --clean `
        --noconfirm `
        --name $pyInstallerName `
        --icon $applicationIcon `
        --add-data "$versionHeader;." `
        --add-data "$spreadCatalog;." `
        --copy-metadata numpy `
        --exclude-module tkinter `
        --exclude-module PySide6 `
        --exclude-module openvr `
        --exclude-module watchman_shadow `
        --exclude-module watchman_overlay `
        --exclude-module watchman_unified_bridge `
        --exclude-module watchman_diversity `
        --exclude-module watchman_injector `
        --exclude-module watchman_txpower_calibration `
        --exclude-module watchman_rx_phase_test `
        --exclude-module watchman_phase_probe `
        --exclude-module watchman_ack_causality_probe `
        --exclude-module watchman_diagnostics `
        --exclude-module argparse `
        --exclude-module _hashlib `
        --exclude-module ssl `
        --exclude-module _ssl `
        --exclude-module concurrent.futures.process `
        --exclude-module concurrent.futures.thread `
        --exclude-module multiprocessing `
        --distpath $OutputDirectory `
        --workpath $workPath `
        --specpath $specPath `
        $entryPoint
    $pyInstallerExitCode = $LASTEXITCODE
} finally {
    [Environment]::SetEnvironmentVariable(
        "PYTHONHASHSEED",
        $previousHashSeed,
        [EnvironmentVariableTarget]::Process
    )
    [Environment]::SetEnvironmentVariable(
        "SOURCE_DATE_EPOCH",
        $previousSourceDateEpoch,
        [EnvironmentVariableTarget]::Process
    )
}
if ($pyInstallerExitCode -ne 0) {
    throw "Native backend PyInstaller build failed with exit code $pyInstallerExitCode"
}

if (-not (Test-Path -LiteralPath $runtimeOutput -PathType Leaf)) {
    throw "Native backend executable is missing: $runtimeOutput"
}
if (-not (Test-Path -LiteralPath (
    Join-Path $runtimeDirectory "_runtime\python312.dll"
) -PathType Leaf)) {
    throw "Native backend Python runtime directory is incomplete"
}

$pythonExecutable = (Get-Command $Python -ErrorAction Stop).Source
$archiveViewer = Join-Path (
    Split-Path -Parent $pythonExecutable
) "pyi-archive_viewer.exe"
if (-not (Test-Path -LiteralPath $archiveViewer -PathType Leaf)) {
    throw "PyInstaller archive viewer is missing: $archiveViewer"
}
$archiveText = @(& $archiveViewer -r -b $runtimeOutput 2>&1) -join "`n"
if ($LASTEXITCODE -ne 0) {
    throw "Native backend archive inspection failed"
}
if (-not (Test-Path -LiteralPath (
    Join-Path $runtimeDirectory "_runtime\kotletka_coordinator_version.h"
) -PathType Leaf)) {
    throw "Coordinator version source is missing from native backend"
}
foreach ($module in @(
    "watchman_shadow",
    "watchman_overlay",
    "watchman_txpower_calibration",
    "watchman_rx_phase_test",
    "watchman_phase_probe",
    "watchman_ack_causality_probe",
    "watchman_diagnostics",
    "watchman_unified_bridge",
    "watchman_diversity",
    "watchman_injector"
)) {
    if ($archiveText -match [Regex]::Escape($module)) {
        throw "Retired module was packaged into native backend: $module"
    }
}
foreach ($module in @(
    "_hashlib",
    "argparse",
    "concurrent.futures.process",
    "concurrent.futures.thread",
    "multiprocessing",
    "pyi_rth_multiprocessing"
)) {
    if ($archiveText -match [Regex]::Escape($module)) {
        throw "Unused process-pool module was packaged into native backend: $module"
    }
}
if (Test-Path -LiteralPath (
    Join-Path $runtimeDirectory "_runtime\libcrypto-3-x64.dll"
) -PathType Leaf) {
    throw "Unused OpenSSL runtime was packaged into native backend"
}
foreach ($module in @(
    "watchman_coordinator2_native_bridge",
    "watchman_coordinator2_core",
    "watchman_coordinator2_radio",
    "watchman_stable_plan",
    "watchman_spread_plan",
    "watchman_spread_index",
    "numpy",
    "watchman_coordinator2_hop",
    "watchman_hop_plan",
    "watchman_coordinator2_log",
    "watchman_coordinator2_protocol",
    "watchman_manager_cli",
    "watchman_channels",
    "watchman_coordinator",
    "watchman_hid_stream",
    "watchman_imu_motion"
)) {
    if ($archiveText -notmatch [Regex]::Escape($module)) {
        throw "Required module is missing from native backend: $module"
    }
}
if (-not (Test-Path -LiteralPath (
    Join-Path $runtimeDirectory "_runtime\watchman_spread_catalog.npz"
) -PathType Leaf)) {
    throw "Planner ID catalogue is missing from native backend"
}
$runtimeOutput

param(
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [string]$OutputDirectory = "",
    [string]$Python = "",
    [switch]$AllowDirty
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $Workspace "build\KotletkaCoordinatorRelease"
}
$OutputDirectory = [System.IO.Path]::GetFullPath($OutputDirectory)
$outputParent = Split-Path -Parent $OutputDirectory
$outputLeaf = Split-Path -Leaf $OutputDirectory
if ([string]::IsNullOrWhiteSpace($outputParent) -or
    [string]::IsNullOrWhiteSpace($outputLeaf)) {
    throw "Release output must be a concrete directory, not a filesystem root"
}
$publishToken = [Guid]::NewGuid().ToString("N")
$StagingDirectory = Join-Path $outputParent ".$outputLeaf.staging.$publishToken"
$BackupDirectory = Join-Path $outputParent ".$outputLeaf.previous.$publishToken"
$RuntimeDirectory = Join-Path $outputParent ".$outputLeaf.runtime.$publishToken"
$BundleWorkDirectory = Join-Path $outputParent ".$outputLeaf.bundle.$publishToken"
$TestBuildDirectory = Join-Path $outputParent ".$outputLeaf.tests.$publishToken"
$BackendReproDirectory = Join-Path `
    $outputParent ".$outputLeaf.backend-repro.$publishToken"
$requirementsPath = Join-Path $Workspace "tools\requirements-release.txt"

if ([string]::IsNullOrWhiteSpace($Python)) {
    $Python = Join-Path $Workspace ".venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Pinned release Python is missing: $Python"
}
$pythonVersion = (& $Python -c "import platform; print(platform.python_version())").Trim()
if ($LASTEXITCODE -ne 0 -or $pythonVersion -ne "3.12.13") {
    throw "Release requires CPython 3.12.13, found '$pythonVersion'"
}
$pyInstallerVersion = (& $Python -m PyInstaller --version).Trim()
if ($LASTEXITCODE -ne 0 -or $pyInstallerVersion -ne "6.21.0") {
    throw "Release requires PyInstaller 6.21.0, found '$pyInstallerVersion'"
}
foreach ($module in @("pytest", "ruff")) {
    & $Python -c "import $module" 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "Release test dependency is missing from pinned Python: $module"
    }
}
$installedVersionsJson = (& $Python -c @"
import importlib.metadata as metadata
import json
print(json.dumps({
    distribution.metadata['Name'].lower(): distribution.version
    for distribution in metadata.distributions()
    if distribution.metadata['Name']
}, sort_keys=True))
"@) -join ""
if ($LASTEXITCODE -ne 0) {
    throw "Installed release dependency versions could not be inspected"
}
$installedVersions = @{}
($installedVersionsJson | ConvertFrom-Json).PSObject.Properties |
    ForEach-Object { $installedVersions[$_.Name.ToLowerInvariant()] = [string]$_.Value }
foreach ($line in Get-Content -LiteralPath $requirementsPath) {
    $requirement = $line.Trim()
    if (-not $requirement -or $requirement.StartsWith("#")) { continue }
    if ($requirement -notmatch '^([A-Za-z0-9_.-]+)==([^\s#]+)$') {
        throw "Unsupported release requirement: $requirement"
    }
    $package = $Matches[1].ToLowerInvariant()
    $expectedVersion = $Matches[2]
    $actualVersion = $installedVersions[$package]
    if ($actualVersion -ne $expectedVersion) {
        throw "Release dependency $package must be $expectedVersion, found '$actualVersion'"
    }
}

$gitCommit = (& git -C $Workspace rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($gitCommit)) {
    throw "Release workspace is not a Git checkout"
}
$gitChanges = @(& git -C $Workspace status --porcelain --untracked-files=normal)
$gitDirty = $gitChanges.Count -ne 0
if ($gitDirty -and -not $AllowDirty) {
    throw "Coordinator release git working tree is not clean. Commit the exact candidate or use -AllowDirty only for a local test build."
}

$versionSource = Get-Content -Raw -LiteralPath (
    Join-Path $Workspace "tools\kotletka_coordinator_version.h"
)
if ($versionSource -notmatch (
    'KOTLETKA_COORDINATOR_VERSION_STRING\s+"([^"]+)"'
)) {
    throw "Coordinator release version was not found"
}
$expectedCoordinatorVersion = $Matches[1]
if ($versionSource -notmatch (
    'KOTLETKA_COORDINATOR_VERSION_COMMA\s+' +
    '(\d+),(\d+),(\d+),(\d+)'
)) {
    throw "Coordinator numeric release version was not found"
}
$expectedAssemblyVersion = @(
    $Matches[1], $Matches[2], $Matches[3], $Matches[4]
) -join "."
$manifestSource = Get-Content -Raw -LiteralPath (
    Join-Path $Workspace "tools\kotletka_coordinator.manifest"
)
if ($manifestSource -notmatch (
    'assemblyIdentity[\s\S]*?version="([^"]+)"'
)) {
    throw "Coordinator manifest assembly version was not found"
}
if ($Matches[1] -ne $expectedAssemblyVersion) {
    throw "Coordinator manifest version '$($Matches[1])' disagrees with " +
        "release version '$expectedAssemblyVersion'"
}

$firmwareCompatibility = Get-Content -Raw -LiteralPath (
    Join-Path $Workspace "tools\kotletka_coordinator_firmware.json"
) | ConvertFrom-Json
$expectedAbi = [Convert]::ToUInt32(
    ([string]$firmwareCompatibility.abi).Replace("0x", ""),
    16
)
$coreSource = Get-Content -Raw -LiteralPath (
    Join-Path $Workspace "tools\watchman_coordinator2_core.py"
)
$nativeHeader = Get-Content -Raw -LiteralPath (
    Join-Path $Workspace "tools\kotletka_coordinator_backend.h"
)
if ($coreSource -notmatch (
    "REQUIRED_UNIFIED_ABI\s*=\s*0x{0:X8}" -f $expectedAbi
)) {
    throw "Python backend ABI gate disagrees with coordinator firmware contract"
}
if ($nativeHeader -notmatch (
    "RequiredFirmwareAbi\s*=\s*0x{0:X8}" -f $expectedAbi
)) {
    throw "Native frontend ABI gate disagrees with coordinator firmware contract"
}

$protocolSource = Get-Content -Raw -LiteralPath (
    Join-Path $Workspace "tools\watchman_coordinator2_protocol.py"
)
if ($protocolSource -notmatch "PROTOCOL_VERSION\s*=\s*(\d+)") {
    throw "Python backend protocol version was not found"
}
$backendProtocol = [int]$Matches[1]
if ($nativeHeader -notmatch "BackendProtocolVersion\s*=\s*(\d+)") {
    throw "Native frontend protocol version was not found"
}
if ([int]$Matches[1] -ne $backendProtocol) {
    throw "Native frontend/backend protocol versions disagree"
}

function Get-PeSubsystem([string]$Path) {
    $stream = [System.IO.File]::OpenRead($Path)
    $reader = [System.IO.BinaryReader]::new($stream)
    try {
        if ($stream.Length -lt 256) { throw "PE image is truncated: $Path" }
        $stream.Position = 0x3C
        $peOffset = $reader.ReadInt32()
        if ($peOffset -lt 0 -or $peOffset + 96 -gt $stream.Length) {
            throw "PE header offset is invalid: $Path"
        }
        $stream.Position = $peOffset
        if ($reader.ReadUInt32() -ne 0x00004550) {
            throw "PE signature is invalid: $Path"
        }
        $optionalHeader = $peOffset + 24
        $stream.Position = $optionalHeader
        $magic = $reader.ReadUInt16()
        if ($magic -notin @(0x010B, 0x020B)) {
            throw "PE optional header is unsupported: $Path"
        }
        $stream.Position = $optionalHeader + 68
        return $reader.ReadUInt16()
    } finally {
        $reader.Dispose()
        $stream.Dispose()
    }
}

function Get-ReleaseTreeManifest([string]$Root) {
    $resolvedRoot = [System.IO.Path]::GetFullPath($Root)
    $rootPrefix = $resolvedRoot.TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar,
        [System.IO.Path]::AltDirectorySeparatorChar
    ) + [System.IO.Path]::DirectorySeparatorChar
    $manifest = @{}
    Get-ChildItem -LiteralPath $resolvedRoot -Recurse -File |
        Sort-Object -Property FullName |
        ForEach-Object {
            $fullPath = [System.IO.Path]::GetFullPath($_.FullName)
            if (-not $fullPath.StartsWith(
                $rootPrefix,
                [System.StringComparison]::OrdinalIgnoreCase
            )) {
                throw "Manifest input escaped its root: $fullPath"
            }
            # Path.GetRelativePath is unavailable in Windows PowerShell 5.1.
            $relative = $fullPath.Substring($rootPrefix.Length)
            $relative = $relative.Replace("\", "/").ToLowerInvariant()
            $manifest[$relative] = [pscustomobject]@{
                Size = $_.Length
                Hash = (Get-FileHash -LiteralPath $fullPath `
                    -Algorithm SHA256).Hash
            }
        }
    return $manifest
}

function Assert-GeneratedDirectory([string]$Path) {
    $fullPath = [System.IO.Path]::GetFullPath($Path)
    $parent = [System.IO.Path]::GetFullPath((Split-Path -Parent $fullPath))
    $leaf = Split-Path -Leaf $fullPath
    if (-not $parent.Equals(
        [System.IO.Path]::GetFullPath($outputParent),
        [System.StringComparison]::OrdinalIgnoreCase
    ) -or -not $leaf.StartsWith(
        ".$outputLeaf.",
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
        throw "Generated release directory escaped its validated parent: $fullPath"
    }
    return $fullPath
}

try {
New-Item -ItemType Directory -Path $outputParent -Force | Out-Null

$pythonQualityRelatives = @(
    "tools\watchman_coordinator2_radio.py",
    "tools\watchman_stable_plan.py",
    "tools\watchman_spread_plan.py",
    "tools\watchman_spread_index.py",
    "tools\build_watchman_spread_catalog.py",
    "tools\watchman_coordinator2_core.py",
    "tools\watchman_coordinator2_log.py",
    "tools\watchman_coordinator2_protocol.py",
    "tools\watchman_manager_cli.py",
    "tools\watchman_channels.py",
    "tools\watchman_coordinator.py",
    "tools\watchman_hid_stream.py",
    "tools\watchman_imu_motion.py",
    "tools\watchman_coordinator2_native_bridge.py",
    "tools\watchman_coordinator2_hop.py",
    "tools\watchman_hop_plan.py"
)
$pythonQualityFiles = $pythonQualityRelatives |
    ForEach-Object { Join-Path $Workspace $_ }
& $Python -m compileall -q @pythonQualityFiles
if ($LASTEXITCODE -ne 0) {
    throw "Release Python compilation gate failed with exit code $LASTEXITCODE"
}
& $Python -m ruff check @pythonQualityFiles
if ($LASTEXITCODE -ne 0) {
    throw "Release Ruff gate failed with exit code $LASTEXITCODE"
}

$pythonTestRelatives = @(
    "tools\test_watchman_coordinator2_radio.py",
    "tools\test_watchman_stable_plan.py",
    "tools\test_watchman_spread_plan.py",
    "tools\test_watchman_spread_index.py",
    "tools\test_watchman_coordinator2_core.py",
    "tools\test_watchman_coordinator2_cat_compat.py",
    "tools\test_watchman_coordinator2_hop.py",
    "tools\test_watchman_hop_plan.py",
    "tools\test_watchman_manager_cli.py",
    "tools\test_watchman_coordinator.py",
    "tools\test_watchman_imu_motion.py",
    "tools\test_watchman_coordinator2_log.py",
    "tools\test_watchman_coordinator2_native_bridge.py",
    "tools\test_kotletka_coordinator_contracts.py"
)
$pythonTests = $pythonTestRelatives |
    ForEach-Object { Join-Path $Workspace $_ }

# An ignored file does not make `git status` dirty and previously allowed a
# local-only test to become an invisible release dependency.  Prove every
# declared source/build/test input is visible to Git.  A production release
# additionally requires each input to be tracked by the clean commit.
$releaseInputRelatives = @(
    $pythonQualityRelatives
    $pythonTestRelatives
    "tools\watchman_spread_catalog.npz"
    "tools\build_coordinator_direct2d.ps1"
    "tools\build_coordinator_native_backend.ps1"
    "tools\build_kotletka_coordinator_release.ps1"
    "tools\build_kotletka_single_file.ps1"
    "tools\resolve_windows_native_toolchain.ps1"
    "tools\test_coordinator_direct2d_render_cache.ps1"
    "tools\test_coordinator_direct2d_interactions.ps1"
    "tools\test_coordinator_native_offscreen.ps1"
    "tools\test_coordinator_native_offscreen.cpp"
    "tools\test_kotletka_packaged_backend.ps1"
    "tools\kotletka_coordinator_direct2d.cpp"
    "tools\kotletka_coordinator_radio_dialog.inc"
    "tools\kotletka_coordinator_backend.cpp"
    "tools\kotletka_coordinator_backend.h"
    "tools\kotletka_coordinator_launcher.cpp"
    "tools\kotletka_coordinator_native_audit.cpp"
    "tools\kotletka_coordinator_native_audit.h"
    "tools\kotletka_coordinator_direct2d.rc"
    "tools\kotletka_coordinator.manifest"
    "tools\kotletka_coordinator_version.h"
    "tools\requirements-release.txt"
    "assets\kotletka_cat_laptop.ico"
    "THIRD_PARTY_NOTICES.md"
    "tools\kotletka_coordinator_firmware.json"
) | Sort-Object -Unique
foreach ($relative in $releaseInputRelatives) {
    $inputPath = Join-Path $Workspace $relative
    if (-not (Test-Path -LiteralPath $inputPath -PathType Leaf)) {
        throw "Release input is missing: $relative"
    }
    & git -C $Workspace check-ignore -q -- $relative
    $ignoreExitCode = $LASTEXITCODE
    if ($ignoreExitCode -eq 0) {
        throw "Release input is hidden by .gitignore: $relative"
    }
    if ($ignoreExitCode -ne 1) {
        throw "Git ignore check failed for release input: $relative"
    }
    if (-not $AllowDirty) {
        & git -C $Workspace ls-files --error-unmatch -- $relative 2>$null |
            Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Clean release input is not tracked by Git: $relative"
        }
    }
}
& $Python -m pytest @pythonTests -q
if ($LASTEXITCODE -ne 0) {
    throw "Release Python test gate failed with exit code $LASTEXITCODE"
}

& (Join-Path $Workspace "tools\test_coordinator_native_offscreen.ps1") `
    -Workspace $Workspace `
    -OutputDirectory (Join-Path $TestBuildDirectory "offscreen") | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Release native protocol/offscreen-render gate failed with exit code $LASTEXITCODE"
}

& (Join-Path $Workspace "tools\build_coordinator_direct2d.ps1") `
    -Workspace $Workspace `
    -OutputDirectory $TestBuildDirectory `
    -OutputName "KotletkaCoordinator2.exe" | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Release Direct2D test build failed with exit code $LASTEXITCODE"
}
$testFrontend = Join-Path $TestBuildDirectory "KotletkaCoordinator2.exe"
& (Join-Path $Workspace "tools\test_coordinator_direct2d_render_cache.ps1") `
    -Workspace $Workspace -Executable $testFrontend | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Release Direct2D render-cache gate failed with exit code $LASTEXITCODE"
}
& (Join-Path $Workspace "tools\test_coordinator_direct2d_interactions.ps1") `
    -Workspace $Workspace -Executable $testFrontend `
    -SkipSingleInstanceProbe | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Release Direct2D interaction gate failed with exit code $LASTEXITCODE"
}

& (Join-Path $Workspace "tools\build_coordinator_direct2d.ps1") `
    -Workspace $Workspace `
    -OutputDirectory $RuntimeDirectory `
    -OutputName "KotletkaCoordinator2.exe" `
    -WithPackagedBackend `
    -BackendPython $Python | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Coordinator runtime build failed with exit code $LASTEXITCODE"
}
Copy-Item -LiteralPath (Join-Path $Workspace "THIRD_PARTY_NOTICES.md") `
    -Destination $RuntimeDirectory -Force

. (Join-Path $Workspace "tools\resolve_windows_native_toolchain.ps1")
$releaseToolchain = Resolve-KotletkaNativeToolchain
$requirementsHash = (Get-FileHash -LiteralPath $requirementsPath -Algorithm SHA256).Hash
$gitCommitTime = (& git -C $Workspace show -s --format=%cI HEAD).Trim()
$releaseBuildInfo = [ordered]@{
    coordinator_version = $expectedCoordinatorVersion
    assembly_version = $expectedAssemblyVersion
    git_commit = $gitCommit
    git_commit_time = $gitCommitTime
    git_dirty = $gitDirty
    firmware_contract = $firmwareCompatibility
    firmware_abi = ("0x{0:X8}" -f $expectedAbi)
    protocol_version = $backendProtocol
    python_version = $pythonVersion
    pyinstaller_version = $pyInstallerVersion
    requirements_sha256 = $requirementsHash
    vc_tools_version = [string]$releaseToolchain.VcToolsVersion.Name
    windows_sdk_version = [string]$releaseToolchain.WindowsSdkVersion
}
$releaseBuildInfoPath = Join-Path $RuntimeDirectory "RELEASE_BUILD_INFO.json"
$releaseBuildInfoJson = $releaseBuildInfo | ConvertTo-Json -Depth 3
[System.IO.File]::WriteAllText(
    $releaseBuildInfoPath,
    $releaseBuildInfoJson + "`n",
    [System.Text.UTF8Encoding]::new($false)
)

$intermediateNames = @(
    "kotletka_coordinator_direct2d.obj",
    "kotletka_coordinator_backend.obj",
    "kotletka_coordinator_native_audit.obj",
    "kotletka_coordinator_direct2d.res"
)
foreach ($name in $intermediateNames) {
    $stale = Join-Path $RuntimeDirectory $name
    if (Test-Path -LiteralPath $stale -PathType Leaf) {
        Remove-Item -LiteralPath $stale -Force
    }
}

$innerRuntimeNames = @(
    "KotletkaCoordinator2.exe",
    "THIRD_PARTY_NOTICES.md",
    "RELEASE_BUILD_INFO.json",
    "backend"
)
$unexpectedInner = @(
    Get-ChildItem -LiteralPath $RuntimeDirectory -Force |
        Where-Object { $_.Name -notin $innerRuntimeNames }
)
if ($unexpectedInner.Count -ne 0) {
    $names = ($unexpectedInner | ForEach-Object Name) -join ", "
    throw "Runtime staging contains unexpected artifacts: $names"
}
foreach ($relative in @(
    "KotletkaCoordinator2.exe",
    "THIRD_PARTY_NOTICES.md",
    "RELEASE_BUILD_INFO.json",
    "backend\KotletkaCoordinatorBackend.exe",
    "backend\_runtime\python312.dll"
)) {
    $path = Join-Path $RuntimeDirectory $relative
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Runtime artifact is missing: $path"
    }
}

$innerFrontend = Join-Path $RuntimeDirectory "KotletkaCoordinator2.exe"
$backendExecutable = Join-Path $RuntimeDirectory `
    "backend\KotletkaCoordinatorBackend.exe"
$frontendVersion = (Get-Item -LiteralPath $innerFrontend).VersionInfo.FileVersion
if ($frontendVersion -ne $expectedCoordinatorVersion) {
    throw "Frontend version '$frontendVersion' disagrees with " +
        "coordinator version '$expectedCoordinatorVersion'"
}
if ((Get-PeSubsystem $backendExecutable) -ne 2) {
    throw "Packaged backend is not a windowed executable"
}
& (Join-Path $Workspace "tools\test_kotletka_packaged_backend.ps1") `
    -BackendExecutable $backendExecutable `
    -ExpectedProtocolVersion $backendProtocol `
    -ExpectedBuild $expectedCoordinatorVersion `
    -ExpectedFirmwareAbi $expectedAbi | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Packaged backend handshake smoke-test failed with exit code $LASTEXITCODE"
}

# Build the private backend a second time from the same inputs.  The bundle is
# content-addressed; nondeterministic Python archive ordering would otherwise
# create a new 14 MB runtime cache for an unchanged release.
& (Join-Path $Workspace "tools\build_coordinator_native_backend.ps1") `
    -Workspace $Workspace `
    -OutputDirectory $BackendReproDirectory `
    -Python $Python | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Backend reproducibility build failed with exit code $LASTEXITCODE"
}
$referenceBackend = Join-Path $RuntimeDirectory "backend"
$reproducedBackend = Join-Path `
    $BackendReproDirectory "KotletkaCoordinatorBackend"
$referenceManifest = Get-ReleaseTreeManifest $referenceBackend
$reproducedManifest = Get-ReleaseTreeManifest $reproducedBackend
if ($referenceManifest.Count -ne $reproducedManifest.Count) {
    throw "Packaged backend build is not reproducible: file count changed"
}
foreach ($relative in $referenceManifest.Keys) {
    $referenceFile = $referenceManifest[$relative]
    $reproducedFile = $reproducedManifest[$relative]
    if ($null -eq $reproducedFile -or
        $referenceFile.Size -ne $reproducedFile.Size -or
        $referenceFile.Hash -ne $reproducedFile.Hash) {
        throw "Packaged backend build is not reproducible: $relative"
    }
}
$frontendBinaryText = [Text.Encoding]::Unicode.GetString(
    [IO.File]::ReadAllBytes($innerFrontend)
)
foreach ($developmentMarker in @(
    "--preview",
    "--dev-backend",
    "--test-hooks",
    "LHR-DDDD4444",
    "python.exe -u",
    "watchman_coordinator2_native_bridge.py"
)) {
    if ($frontendBinaryText.Contains($developmentMarker)) {
        throw "Development-only marker was linked into release frontend: " +
            $developmentMarker
    }
}

# The published bootstrap contains the native frontend itself.  Keep the
# standalone executable only long enough to validate the release build, then
# exclude it from the embedded runtime so the UI is not stored twice.
Remove-Item -LiteralPath $innerFrontend -Force

New-Item -ItemType Directory -Path $StagingDirectory -Force | Out-Null
$stagedLauncher = Join-Path $StagingDirectory "KotletkaCoordinator2.exe"
& (Join-Path $Workspace "tools\build_kotletka_single_file.ps1") `
    -Workspace $Workspace `
    -RuntimeDirectory $RuntimeDirectory `
    -OutputPath $stagedLauncher `
    -WorkDirectory $BundleWorkDirectory | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Single-file coordinator build failed with exit code $LASTEXITCODE"
}
if ((Get-Item -LiteralPath $stagedLauncher).VersionInfo.FileVersion `
    -ne $expectedCoordinatorVersion) {
    throw "Single-file launcher version disagrees with coordinator version"
}
$probe = Start-Process -FilePath $stagedLauncher `
    -ArgumentList "--kotletka-bundle-verify" `
    -WindowStyle Hidden -PassThru -Wait
if ($probe.ExitCode -ne 0) {
    throw "Single-file runtime verification failed with exit code $($probe.ExitCode)"
}
$unexpectedStage = @(
    Get-ChildItem -LiteralPath $StagingDirectory -Force |
        Where-Object { $_.Name -ne "KotletkaCoordinator2.exe" }
)
if ($unexpectedStage.Count -ne 0) {
    $names = ($unexpectedStage | ForEach-Object Name) -join ", "
    throw "Staged release contains unexpected artifacts: $names"
}

$publishedNames = @("KotletkaCoordinator2.exe")
$legacyRuntimeNames = @(
    "KotletkaCoordinator2.backend",
    "KotletkaCoordinator2.backend.exe",
    "KotletkaCoordinatorBackend.exe",
    "KotletkaTitleBarBridge.dll",
    "Microsoft.WindowsAppRuntime.Bootstrap.dll",
    "THIRD_PARTY_NOTICES.md",
    "backend"
)

# Publishing consists of same-volume directory renames, so observers see the
# complete old release or the complete new single-file release, never a mix.
$hadPreviousRelease = Test-Path -LiteralPath $OutputDirectory -PathType Container
try {
    if ($hadPreviousRelease) {
        $acceptedCurrentNames = @($publishedNames) + @($legacyRuntimeNames)
        $unexpectedCurrent = @(
            Get-ChildItem -LiteralPath $OutputDirectory -Force |
                Where-Object { $_.Name -notin $acceptedCurrentNames }
        )
        if ($unexpectedCurrent.Count -ne 0) {
            $names = ($unexpectedCurrent | ForEach-Object Name) -join ", "
            throw "Existing release contains unexpected artifacts: $names"
        }
        [System.IO.Directory]::Move($OutputDirectory, $BackupDirectory)
    }
    [System.IO.Directory]::Move($StagingDirectory, $OutputDirectory)

    $frontend = Join-Path $OutputDirectory "KotletkaCoordinator2.exe"
    if (-not (Test-Path -LiteralPath $frontend -PathType Leaf)) {
        throw "Published single-file coordinator is missing: $frontend"
    }
    if (@(Get-ChildItem -LiteralPath $OutputDirectory -Force).Count -ne 1) {
        throw "Published release is not a single-file package"
    }
} catch {
    $publishError = $_
    try {
        if (Test-Path -LiteralPath $OutputDirectory -PathType Container) {
            if (Test-Path -LiteralPath $StagingDirectory) {
                throw "Failed release staging path already exists during rollback"
            }
            [System.IO.Directory]::Move($OutputDirectory, $StagingDirectory)
        }
        if ($hadPreviousRelease -and
            (Test-Path -LiteralPath $BackupDirectory -PathType Container)) {
            [System.IO.Directory]::Move($BackupDirectory, $OutputDirectory)
        }
    } catch {
        Write-Warning "Automatic release rollback failed: $($_.Exception.Message)"
    }
    throw $publishError
}

if ($hadPreviousRelease -and
    (Test-Path -LiteralPath $BackupDirectory -PathType Container)) {
    try {
        $validatedBackup = Assert-GeneratedDirectory $BackupDirectory
        [System.IO.Directory]::Delete($validatedBackup, $true)
    } catch {
        Write-Warning "Previous complete release was retained at: $BackupDirectory"
    }
}

$releaseResult = [pscustomobject]@{
    OutputDirectory = $OutputDirectory
    Frontend = [System.IO.Path]::GetFullPath($frontend)
    Files = 1
    EmbeddedRuntime = $true
    Version = $expectedCoordinatorVersion
    GitCommit = $gitCommit
    Dirty = $gitDirty
}
} finally {
    foreach ($generated in @(
        $StagingDirectory,
        $RuntimeDirectory,
        $BundleWorkDirectory,
        $TestBuildDirectory,
        $BackendReproDirectory
    )) {
        if (Test-Path -LiteralPath $generated -PathType Container) {
            try {
                $validatedGenerated = Assert-GeneratedDirectory $generated
                [System.IO.Directory]::Delete($validatedGenerated, $true)
            } catch {
                Write-Warning "Temporary release directory was retained: $generated"
            }
        }
    }
}

$releaseResult

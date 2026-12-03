param(
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [string]$OutputDirectory = "",
    [string]$OutputName = "KotletkaCoordinator2.exe",
    [switch]$WithPackagedBackend,
    [string]$BackendPython = ""
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $Workspace "build\CoordinatorDirect2D"
}
$OutputDirectory = [System.IO.Path]::GetFullPath($OutputDirectory)

. (Join-Path $PSScriptRoot "resolve_windows_native_toolchain.ps1")
$toolchain = Resolve-KotletkaNativeToolchain
$vcToolsVersion = $toolchain.VcToolsVersion
$windowsSdkVersion = $toolchain.WindowsSdkVersion
$windowsKits = $toolchain.WindowsKits
$compiler = $toolchain.Compiler
$linker = $toolchain.Linker
$manifestTool = $toolchain.ManifestTool
$resourceCompiler = $toolchain.ResourceCompiler
$sdkSharedInclude = Join-Path $windowsKits "Include\$windowsSdkVersion\shared"
$sdkUmInclude = Join-Path $windowsKits "Include\$windowsSdkVersion\um"
$source = Join-Path $Workspace "tools\kotletka_coordinator_direct2d.cpp"
$backendSource = Join-Path $Workspace "tools\kotletka_coordinator_backend.cpp"
$backendHeader = Join-Path $Workspace "tools\kotletka_coordinator_backend.h"
$versionHeader = Join-Path $Workspace "tools\kotletka_coordinator_version.h"
$auditSource = Join-Path $Workspace "tools\kotletka_coordinator_native_audit.cpp"
$auditHeader = Join-Path $Workspace "tools\kotletka_coordinator_native_audit.h"
$resourceSource = Join-Path $Workspace "tools\kotletka_coordinator_direct2d.rc"
$manifest = Join-Path $Workspace "tools\kotletka_coordinator.manifest"

$required = @(
    $compiler,
    $linker,
    $manifestTool,
    $resourceCompiler,
    $source,
    $backendSource,
    $backendHeader,
    $versionHeader,
    $auditSource,
    $auditHeader,
    $resourceSource,
    $manifest,
    (Join-Path $Workspace "assets\kotletka_cat_laptop.ico")
)
foreach ($path in $required) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Required Direct2D host dependency is missing: $path"
    }
}

New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
$object = Join-Path $OutputDirectory "kotletka_coordinator_direct2d.obj"
$backendObject = Join-Path $OutputDirectory "kotletka_coordinator_backend.obj"
$auditObject = Join-Path $OutputDirectory "kotletka_coordinator_native_audit.obj"
$resource = Join-Path $OutputDirectory "kotletka_coordinator_direct2d.res"
$output = Join-Path $OutputDirectory $OutputName

$includeArguments = @(
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\winrt")",
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\shared")",
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\um")",
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\ucrt")",
    "/I$(Join-Path $vcToolsVersion.FullName 'include')"
)
$compileOptimizationArguments = @(
    "/O2",
    "/Gy",
    "/Gw",
    "/GS",
    "/sdl",
    "/guard:cf"
)
$releaseDefines = @()
$frontendDefines = @()
if (-not $WithPackagedBackend) {
    $frontendDefines += "/DKOTLETKA_ENABLE_TEST_HOOKS=1"
} else {
    $releaseDefines += "/DKOTLETKA_RELEASE_BUILD=1"
}

& $compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX `
    @compileOptimizationArguments /DUNICODE /D_UNICODE `
    @releaseDefines @frontendDefines @includeArguments "/Fo$object" $source
if ($LASTEXITCODE -ne 0) {
    throw "Direct2D coordinator compilation failed with exit code $LASTEXITCODE"
}

& $compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX `
    @compileOptimizationArguments /DUNICODE /D_UNICODE `
    @releaseDefines @includeArguments "/Fo$backendObject" $backendSource
if ($LASTEXITCODE -ne 0) {
    throw "Direct2D backend client compilation failed with exit code $LASTEXITCODE"
}

& $compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX `
    @compileOptimizationArguments /DUNICODE /D_UNICODE `
    @releaseDefines @includeArguments "/Fo$auditObject" $auditSource
if ($LASTEXITCODE -ne 0) {
    throw "Direct2D native audit compilation failed with exit code $LASTEXITCODE"
}

& $resourceCompiler /nologo "/I$Workspace" "/I$(Join-Path $Workspace 'tools')" `
    "/I$sdkSharedInclude" "/I$sdkUmInclude" `
    "/fo$resource" $resourceSource
if ($LASTEXITCODE -ne 0) {
    throw "Direct2D coordinator resource compilation failed with exit code $LASTEXITCODE"
}

$libraryArguments = @(
    "/LIBPATH:$(Join-Path $vcToolsVersion.FullName 'lib\x64')",
    "/LIBPATH:$(Join-Path $windowsKits "Lib\$windowsSdkVersion\um\x64")",
    "/LIBPATH:$(Join-Path $windowsKits "Lib\$windowsSdkVersion\ucrt\x64")"
)

& $linker /nologo /SUBSYSTEM:WINDOWS "/OUT:$output" /MANIFEST:NO `
    /OPT:REF /OPT:ICF /INCREMENTAL:NO /DYNAMICBASE /NXCOMPAT /HIGHENTROPYVA `
    /GUARD:CF /CETCOMPAT /Brepro `
    @libraryArguments $object $backendObject $auditObject $resource `
    d2d1.lib d3d11.lib dwrite.lib windowscodecs.lib dxgi.lib `
    ole32.lib user32.lib gdi32.lib advapi32.lib avrt.lib dwmapi.lib `
    shell32.lib
if ($LASTEXITCODE -ne 0) {
    throw "Direct2D coordinator link failed with exit code $LASTEXITCODE"
}

& $manifestTool -manifest $manifest "-outputresource:$output;#1"
if ($LASTEXITCODE -ne 0) {
    throw "Direct2D coordinator manifest embedding failed with exit code $LASTEXITCODE"
}

if ($WithPackagedBackend) {
    $backendBuildArguments = @{
        Workspace = $Workspace
    }
    if (-not [string]::IsNullOrWhiteSpace($BackendPython)) {
        $backendBuildArguments.Python = $BackendPython
    }
    & (Join-Path $Workspace "tools\build_coordinator_native_backend.ps1") `
        @backendBuildArguments | Out-Null
    $backendOutput = Join-Path $Workspace `
        "build\CoordinatorNativeBackend\KotletkaCoordinatorBackend"
    $backendDestination = [System.IO.Path]::GetFullPath(
        (Join-Path $OutputDirectory "backend")
    )
    $outputPrefix = $OutputDirectory.TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar,
        [System.IO.Path]::AltDirectorySeparatorChar
    ) + [System.IO.Path]::DirectorySeparatorChar
    if (-not $backendDestination.StartsWith(
        $outputPrefix,
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
        throw "Backend destination escaped the Direct2D output directory"
    }
    if (Test-Path -LiteralPath $backendDestination -PathType Container) {
        Remove-Item -LiteralPath $backendDestination -Recurse -Force
    }
    Copy-Item -LiteralPath $backendOutput -Destination $backendDestination `
        -Recurse -Force
}

$output

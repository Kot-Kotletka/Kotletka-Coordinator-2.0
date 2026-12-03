param(
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [Parameter(Mandatory = $true)]
    [string]$RuntimeDirectory,
    [Parameter(Mandatory = $true)]
    [string]$OutputPath,
    [string]$WorkDirectory = ""
)

$ErrorActionPreference = "Stop"

$Workspace = [System.IO.Path]::GetFullPath($Workspace)
$RuntimeDirectory = [System.IO.Path]::GetFullPath($RuntimeDirectory)
$OutputPath = [System.IO.Path]::GetFullPath($OutputPath)
if ([string]::IsNullOrWhiteSpace($WorkDirectory)) {
    $WorkDirectory = Join-Path $Workspace "build\CoordinatorBundleWork"
}
$WorkDirectory = [System.IO.Path]::GetFullPath($WorkDirectory)

if (-not (Test-Path -LiteralPath $RuntimeDirectory -PathType Container)) {
    throw "Bundle runtime directory is missing: $RuntimeDirectory"
}
foreach ($requiredRelative in @(
    "THIRD_PARTY_NOTICES.md",
    "backend\KotletkaCoordinatorBackend.exe",
    "backend\_runtime\python312.dll"
)) {
    $requiredPath = Join-Path $RuntimeDirectory $requiredRelative
    if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
        throw "Bundle runtime dependency is missing: $requiredPath"
    }
}

if (-not ("KotletkaNativeCompression" -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

public static class KotletkaNativeCompression
{
    [DllImport("cabinet.dll", SetLastError = true)]
    private static extern bool CreateCompressor(
        uint algorithm,
        IntPtr allocationRoutines,
        out IntPtr compressor);

    [DllImport("cabinet.dll", SetLastError = true)]
    private static extern bool Compress(
        IntPtr compressor,
        byte[] input,
        UIntPtr inputSize,
        [Out] byte[] output,
        UIntPtr outputSize,
        out UIntPtr compressedSize);

    [DllImport("cabinet.dll", SetLastError = true)]
    private static extern bool CloseCompressor(IntPtr compressor);

    public static byte[] XpressHuff(byte[] input)
    {
        if (input == null || input.Length == 0)
            throw new ArgumentException("Input payload is empty.", "input");
        IntPtr compressor;
        if (!CreateCompressor(4, IntPtr.Zero, out compressor))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        try
        {
            UIntPtr required;
            Compress(
                compressor,
                input,
                (UIntPtr)(ulong)input.LongLength,
                null,
                UIntPtr.Zero,
                out required);
            ulong requiredLength = required.ToUInt64();
            if (requiredLength == 0 || requiredLength > Int32.MaxValue)
                throw new InvalidOperationException("Invalid compressed size.");
            byte[] output = new byte[(int)requiredLength];
            UIntPtr written;
            if (!Compress(
                    compressor,
                    input,
                    (UIntPtr)(ulong)input.LongLength,
                    output,
                    (UIntPtr)(ulong)output.LongLength,
                    out written))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            int actual = checked((int)written.ToUInt64());
            if (actual != output.Length) Array.Resize(ref output, actual);
            return output;
        }
        finally
        {
            CloseCompressor(compressor);
        }
    }
}
'@
}

$runtimePrefix = $RuntimeDirectory.TrimEnd(
    [System.IO.Path]::DirectorySeparatorChar,
    [System.IO.Path]::AltDirectorySeparatorChar
) + [System.IO.Path]::DirectorySeparatorChar
$entries = @(
    Get-ChildItem -LiteralPath $RuntimeDirectory -Recurse -File |
        ForEach-Object {
            $fullPath = [System.IO.Path]::GetFullPath($_.FullName)
            if (-not $fullPath.StartsWith(
                $runtimePrefix,
                [System.StringComparison]::OrdinalIgnoreCase
            )) {
                throw "Bundle input escaped the runtime directory: $fullPath"
            }
            # Path.GetRelativePath is unavailable in Windows PowerShell 5.1.
            # The prefix check above makes this substring both safe and exact.
            $relative = $fullPath.Substring($runtimePrefix.Length)
            $relative = $relative.Replace("\", "/")
            if ($relative.StartsWith("../") -or
                $relative.Contains("/../") -or
                [System.IO.Path]::IsPathRooted($relative)) {
                throw "Unsafe bundle path: $relative"
            }
            [pscustomobject]@{
                FullPath = $fullPath
                Relative = $relative
            }
        } |
        Sort-Object -Property Relative
)
if ($entries.Count -eq 0 -or $entries.Count -gt 4096) {
    throw "Bundle input file count is invalid: $($entries.Count)"
}

$rawStream = [System.IO.MemoryStream]::new()
$writer = [System.IO.BinaryWriter]::new(
    $rawStream,
    [System.Text.Encoding]::UTF8,
    $true
)
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    $writer.Write([System.Text.Encoding]::ASCII.GetBytes("KTLAR001"))
    $writer.Write([uint32]$entries.Count)
    foreach ($entry in $entries) {
        $pathBytes = [System.Text.Encoding]::UTF8.GetBytes($entry.Relative)
        if ($pathBytes.Length -eq 0 -or $pathBytes.Length -gt 4096) {
            throw "Bundle path length is invalid: $($entry.Relative)"
        }
        $content = [System.IO.File]::ReadAllBytes($entry.FullPath)
        $contentHash = $sha256.ComputeHash($content)
        $writer.Write([uint32]$pathBytes.Length)
        $writer.Write([uint64]$content.LongLength)
        $writer.Write($contentHash)
        $writer.Write($pathBytes)
        $writer.Write($content)
    }
    $writer.Flush()
    $raw = $rawStream.ToArray()
    $rawHash = $sha256.ComputeHash($raw)
    $compressed = [KotletkaNativeCompression]::XpressHuff($raw)
    $compressedHash = $sha256.ComputeHash($compressed)
} finally {
    $sha256.Dispose()
    $writer.Dispose()
    $rawStream.Dispose()
}

. (Join-Path $PSScriptRoot "resolve_windows_native_toolchain.ps1")
$toolchain = Resolve-KotletkaNativeToolchain
$vcToolsVersion = $toolchain.VcToolsVersion
$windowsSdkVersion = $toolchain.WindowsSdkVersion
$windowsKits = $toolchain.WindowsKits
$compiler = $toolchain.Compiler
$linker = $toolchain.Linker
$manifestTool = $toolchain.ManifestTool
$resourceCompiler = $toolchain.ResourceCompiler
$launcherSource = Join-Path $Workspace "tools\kotletka_coordinator_launcher.cpp"
$frontendSource = Join-Path $Workspace "tools\kotletka_coordinator_direct2d.cpp"
$backendSource = Join-Path $Workspace "tools\kotletka_coordinator_backend.cpp"
$auditSource = Join-Path $Workspace "tools\kotletka_coordinator_native_audit.cpp"
$resourceSource = Join-Path $Workspace "tools\kotletka_coordinator_direct2d.rc"
$manifest = Join-Path $Workspace "tools\kotletka_coordinator.manifest"

foreach ($path in @(
    $compiler,
    $linker,
    $manifestTool,
    $resourceCompiler,
    $launcherSource,
    $frontendSource,
    $backendSource,
    $auditSource,
    $resourceSource,
    $manifest,
    (Join-Path $Workspace "assets\kotletka_cat_laptop.ico")
)) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Single-file launcher dependency is missing: $path"
    }
}

New-Item -ItemType Directory -Path $WorkDirectory -Force | Out-Null
New-Item -ItemType Directory -Path (Split-Path -Parent $OutputPath) `
    -Force | Out-Null
$launcherObject = Join-Path $WorkDirectory "kotletka_coordinator_launcher.obj"
$frontendObject = Join-Path $WorkDirectory "kotletka_coordinator_direct2d.obj"
$backendObject = Join-Path $WorkDirectory "kotletka_coordinator_backend.obj"
$auditObject = Join-Path $WorkDirectory "kotletka_coordinator_native_audit.obj"
$resource = Join-Path $WorkDirectory "kotletka_coordinator_launcher.res"
$stub = Join-Path $WorkDirectory "KotletkaCoordinator2.launcher.exe"

$includeArguments = @(
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\winrt")",
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\shared")",
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\um")",
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\ucrt")",
    "/I$(Join-Path $vcToolsVersion.FullName 'include')"
)
$libraryArguments = @(
    "/LIBPATH:$(Join-Path $vcToolsVersion.FullName 'lib\x64')",
    "/LIBPATH:$(Join-Path $windowsKits "Lib\$windowsSdkVersion\um\x64")",
    "/LIBPATH:$(Join-Path $windowsKits "Lib\$windowsSdkVersion\ucrt\x64")"
)

& $compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX `
    /O2 /Gy /Gw /GS /sdl /guard:cf /DUNICODE /D_UNICODE /D_WIN32_WINNT=0x0602 `
    @includeArguments "/Fo$launcherObject" $launcherSource
if ($LASTEXITCODE -ne 0) {
    throw "Single-file launcher compilation failed with exit code $LASTEXITCODE"
}

& $compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX `
    /O2 /Gy /Gw /GS /sdl /guard:cf /DUNICODE /D_UNICODE /DKOTLETKA_RELEASE_BUILD=1 `
    /DKOTLETKA_EMBEDDED_HOST=1 @includeArguments `
    "/Fo$frontendObject" $frontendSource
if ($LASTEXITCODE -ne 0) {
    throw "Embedded frontend compilation failed with exit code $LASTEXITCODE"
}

& $compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX `
    /O2 /Gy /Gw /GS /sdl /guard:cf /DUNICODE /D_UNICODE /DKOTLETKA_RELEASE_BUILD=1 `
    @includeArguments "/Fo$backendObject" $backendSource
if ($LASTEXITCODE -ne 0) {
    throw "Embedded backend client compilation failed with exit code $LASTEXITCODE"
}

& $compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX `
    /O2 /Gy /Gw /GS /sdl /guard:cf /DUNICODE /D_UNICODE /DKOTLETKA_RELEASE_BUILD=1 `
    @includeArguments "/Fo$auditObject" $auditSource
if ($LASTEXITCODE -ne 0) {
    throw "Embedded audit compilation failed with exit code $LASTEXITCODE"
}

& $resourceCompiler /nologo "/I$Workspace" `
    "/I$(Join-Path $Workspace 'tools')" `
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\shared")" `
    "/I$(Join-Path $windowsKits "Include\$windowsSdkVersion\um")" `
    "/fo$resource" $resourceSource
if ($LASTEXITCODE -ne 0) {
    throw "Single-file launcher resource compilation failed with exit code $LASTEXITCODE"
}

& $linker /nologo /SUBSYSTEM:WINDOWS "/OUT:$stub" /MANIFEST:NO `
    /OPT:REF /OPT:ICF /INCREMENTAL:NO /DYNAMICBASE /NXCOMPAT /HIGHENTROPYVA `
    /GUARD:CF /CETCOMPAT /Brepro `
    @libraryArguments $launcherObject $frontendObject $backendObject `
    $auditObject $resource cabinet.lib bcrypt.lib d2d1.lib d3d11.lib `
    dwrite.lib windowscodecs.lib dxgi.lib `
    ole32.lib user32.lib gdi32.lib advapi32.lib avrt.lib dwmapi.lib `
    shell32.lib kernel32.lib
if ($LASTEXITCODE -ne 0) {
    throw "Single-file launcher link failed with exit code $LASTEXITCODE"
}

& $manifestTool -manifest $manifest "-outputresource:$stub;#1"
if ($LASTEXITCODE -ne 0) {
    throw "Single-file launcher manifest embedding failed with exit code $LASTEXITCODE"
}

$temporaryOutput = "$OutputPath.pending.$PID"
Copy-Item -LiteralPath $stub -Destination $temporaryOutput -Force
$outputStream = [System.IO.FileStream]::new(
    $temporaryOutput,
    [System.IO.FileMode]::Append,
    [System.IO.FileAccess]::Write,
    [System.IO.FileShare]::None
)
$outputWriter = [System.IO.BinaryWriter]::new($outputStream)
try {
    $outputWriter.Write($compressed)
    $footerMagic = [byte[]]::new(16)
    [System.Text.Encoding]::ASCII.GetBytes("KOTLETKA_BUNDLE").CopyTo(
        $footerMagic,
        0
    )
    $outputWriter.Write($footerMagic)
    $outputWriter.Write([uint32]1)
    $outputWriter.Write([uint32]4)
    $outputWriter.Write([uint64]$compressed.LongLength)
    $outputWriter.Write([uint64]$raw.LongLength)
    $outputWriter.Write($compressedHash)
    $outputWriter.Write($rawHash)
    $outputWriter.Flush()
    $outputStream.Flush($true)
} finally {
    $outputWriter.Dispose()
    $outputStream.Dispose()
}
Move-Item -LiteralPath $temporaryOutput -Destination $OutputPath -Force

[pscustomobject]@{
    Output = $OutputPath
    RuntimeFiles = $entries.Count
    RawBytes = $raw.LongLength
    CompressedBytes = $compressed.LongLength
    CompressionRatio = [math]::Round(
        $compressed.LongLength / $raw.LongLength,
        4
    )
}

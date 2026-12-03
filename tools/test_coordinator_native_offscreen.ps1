param(
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [string]$OutputDirectory = ""
)
$ErrorActionPreference = "Stop"
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $Workspace 'build\CoordinatorOfflineTests' }
$OutputDirectory = [IO.Path]::GetFullPath($OutputDirectory)
New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
. (Join-Path $PSScriptRoot 'resolve_windows_native_toolchain.ps1')
$toolchain = Resolve-KotletkaNativeToolchain
$kit = $toolchain.WindowsKits
$sdk = $toolchain.WindowsSdkVersion
$vc = $toolchain.VcToolsVersion.FullName
$includes = @('winrt','shared','um','ucrt') | ForEach-Object { "/I$(Join-Path $kit "Include\$sdk\$_")" }
$includes += "/I$(Join-Path $vc 'include')"
$source = Join-Path $Workspace 'tools\test_coordinator_native_offscreen.cpp'
$auditSource = Join-Path $Workspace 'tools\kotletka_coordinator_native_audit.cpp'
$object = Join-Path $OutputDirectory 'test.obj'
$auditObject = Join-Path $OutputDirectory 'audit.obj'
$exe = Join-Path $OutputDirectory 'test.exe'
& $toolchain.Compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX /O2 /DUNICODE /D_UNICODE @includes "/Fo$object" $source
if ($LASTEXITCODE -ne 0) { throw 'Offscreen test compilation failed' }
& $toolchain.Compiler /nologo /c /std:c++17 /EHsc /permissive- /utf-8 /MT /W4 /WX /O2 /DUNICODE /D_UNICODE @includes "/Fo$auditObject" $auditSource
if ($LASTEXITCODE -ne 0) { throw 'Audit test compilation failed' }
$libraries = @(
    "/LIBPATH:$(Join-Path $vc 'lib\x64')",
    "/LIBPATH:$(Join-Path $kit "Lib\$sdk\um\x64")",
    "/LIBPATH:$(Join-Path $kit "Lib\$sdk\ucrt\x64")"
)
& $toolchain.Linker /nologo /SUBSYSTEM:CONSOLE "/OUT:$exe" @libraries $object $auditObject d2d1.lib d3d11.lib dwrite.lib windowscodecs.lib dxgi.lib ole32.lib user32.lib gdi32.lib advapi32.lib avrt.lib dwmapi.lib shell32.lib
if ($LASTEXITCODE -ne 0) { throw 'Offscreen test link failed' }
& $exe $OutputDirectory
if ($LASTEXITCODE -ne 0) { throw 'Offscreen native contract/render tests failed' }

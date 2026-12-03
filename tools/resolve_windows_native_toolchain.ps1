function Resolve-KotletkaNativeToolchain {
    [CmdletBinding()]
    param()

    $vswhere = Join-Path ${env:ProgramFiles(x86)} `
        "Microsoft Visual Studio\Installer\vswhere.exe"
    $vsRoot = ""
    if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
        $locatedVisualStudio = & $vswhere `
            -latest `
            -products * `
            -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
            -property installationPath | Select-Object -First 1
        if ($locatedVisualStudio) {
            $vsRoot = ([string]$locatedVisualStudio).Trim()
        }
    }
    if ([string]::IsNullOrWhiteSpace($vsRoot)) {
        $visualStudioRoot = Join-Path $env:ProgramFiles `
            "Microsoft Visual Studio\2022"
        $candidate = Get-ChildItem -LiteralPath $visualStudioRoot `
                -Directory -ErrorAction SilentlyContinue |
            Where-Object {
                Test-Path -LiteralPath (Join-Path $_.FullName "VC\Tools\MSVC")
            } |
            Select-Object -First 1
        if ($candidate) {
            $vsRoot = $candidate.FullName
        }
    }
    if ([string]::IsNullOrWhiteSpace($vsRoot)) {
        throw "Visual Studio with the MSVC x64 toolchain was not found"
    }

    $vcToolsVersion = Get-ChildItem -LiteralPath (
        Join-Path $vsRoot "VC\Tools\MSVC"
    ) -Directory |
        Sort-Object { [Version]$_.Name } -Descending |
        Select-Object -First 1
    if (-not $vcToolsVersion) {
        throw "MSVC toolchain was not found under: $vsRoot"
    }

    $windowsKits = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10"
    $sdkDirectory = Get-ChildItem -LiteralPath (Join-Path $windowsKits "bin") `
            -Directory -ErrorAction SilentlyContinue |
        Where-Object {
            $parsedVersion = $null
            [Version]::TryParse($_.Name, [ref]$parsedVersion) -and
            (Test-Path -LiteralPath (Join-Path $_.FullName "x64\rc.exe")) -and
            (Test-Path -LiteralPath (Join-Path $_.FullName "x64\mt.exe")) -and
            (Test-Path -LiteralPath (
                Join-Path $windowsKits "Include\$($_.Name)\um"
            )) -and
            (Test-Path -LiteralPath (
                Join-Path $windowsKits "Lib\$($_.Name)\um\x64"
            ))
        } |
        Sort-Object { [Version]$_.Name } -Descending |
        Select-Object -First 1
    if (-not $sdkDirectory) {
        throw "A complete Windows 10/11 x64 SDK was not found"
    }

    $sdkVersion = $sdkDirectory.Name
    [pscustomobject]@{
        VisualStudioRoot = $vsRoot
        VcToolsVersion = $vcToolsVersion
        WindowsKits = $windowsKits
        WindowsSdkVersion = $sdkVersion
        Compiler = Join-Path $vcToolsVersion.FullName "bin\Hostx64\x64\cl.exe"
        Linker = Join-Path $vcToolsVersion.FullName "bin\Hostx64\x64\link.exe"
        ManifestTool = Join-Path $sdkDirectory.FullName "x64\mt.exe"
        ResourceCompiler = Join-Path $sdkDirectory.FullName "x64\rc.exe"
        CppWinRt = Join-Path $sdkDirectory.FullName "x64\cppwinrt.exe"
    }
}

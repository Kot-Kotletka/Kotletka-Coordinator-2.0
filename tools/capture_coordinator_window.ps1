param(
    [string]$OutputPath = "",
    [string]$ProcessName = "KotletkaCoordinator2",
    [int]$TargetProcessId = 0
)

$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Drawing
Add-Type @'
using System;
using System.Runtime.InteropServices;

public static class KotletkaPrintWindowCapture
{
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [DllImport("user32.dll")]
    public static extern bool GetWindowRect(IntPtr hwnd, out RECT rect);

    [DllImport("user32.dll")]
    public static extern bool PrintWindow(IntPtr hwnd, IntPtr hdc, uint flags);

    [DllImport("user32.dll")]
    private static extern bool SetProcessDpiAwarenessContext(IntPtr value);

    public static bool EnablePerMonitorV2DpiAwareness()
    {
        return SetProcessDpiAwarenessContext(new IntPtr(-4));
    }
}
'@

# The Qt Coordinator is Per-Monitor-V2-aware. Match that policy before
# GetWindowRect;
# otherwise Windows virtualizes the bounds for this PowerShell process while
# PrintWindow still renders physical pixels, cropping the right and bottom
# edges at 125%/150% display scaling.
[void][KotletkaPrintWindowCapture]::EnablePerMonitorV2DpiAwareness()

if ($TargetProcessId -gt 0) {
    $process = Get-Process -Id $TargetProcessId -ErrorAction Stop
    if ($process.MainWindowHandle -eq 0) {
        throw "Process $TargetProcessId does not have a main window"
    }
}
else {
    $process = Get-Process -Name $ProcessName -ErrorAction Stop |
        Where-Object { $_.MainWindowHandle -ne 0 } |
        Sort-Object StartTime -Descending |
        Select-Object -First 1
}

if ($null -eq $process) {
    throw "KotletkaCoordinator2 window was not found in process $ProcessName"
}

$rect = New-Object KotletkaPrintWindowCapture+RECT
if (-not [KotletkaPrintWindowCapture]::GetWindowRect(
    $process.MainWindowHandle,
    [ref]$rect
)) {
    throw "GetWindowRect failed"
}

$width = $rect.Right - $rect.Left
$height = $rect.Bottom - $rect.Top
if ($width -le 0 -or $height -le 0) {
    throw "Invalid window bounds: ${width}x${height}"
}

if ([string]::IsNullOrWhiteSpace($OutputPath)) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $OutputPath = Join-Path $PSScriptRoot "..\analysis\coordinator_$stamp.png"
}
$OutputPath = [System.IO.Path]::GetFullPath($OutputPath)
$directory = Split-Path -Parent $OutputPath
if (-not (Test-Path -LiteralPath $directory)) {
    New-Item -ItemType Directory -Path $directory | Out-Null
}

$bitmap = New-Object System.Drawing.Bitmap(
    $width,
    $height,
    [System.Drawing.Imaging.PixelFormat]::Format32bppArgb
)
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$hdc = $graphics.GetHdc()
try {
    # PW_RENDERFULLCONTENT captures the complete window surface, including
    # portions that are covered by another window.
    if (-not [KotletkaPrintWindowCapture]::PrintWindow(
        $process.MainWindowHandle,
        $hdc,
        2
    )) {
        throw "PrintWindow failed"
    }
}
finally {
    $graphics.ReleaseHdc($hdc)
    $graphics.Dispose()
}

try {
    $bitmap.Save($OutputPath, [System.Drawing.Imaging.ImageFormat]::Png)
}
finally {
    $bitmap.Dispose()
}

Get-Item -LiteralPath $OutputPath

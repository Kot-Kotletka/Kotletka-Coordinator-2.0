param(
    [string]$Executable = "",
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [switch]$FlipModel
)

$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Drawing

if ([string]::IsNullOrWhiteSpace($Executable)) {
    $Executable = Join-Path $Workspace "build\CoordinatorDirect2D\KotletkaCoordinator2.exe"
}
$Executable = [System.IO.Path]::GetFullPath($Executable)
if (-not (Test-Path -LiteralPath $Executable)) {
    throw "Executable not found: $Executable"
}

$source = Get-Content -LiteralPath (
    Join-Path $Workspace "tools\kotletka_coordinator_direct2d.cpp") -Raw
foreach ($required in @(
    "std::unordered_map<std::wstring, RowBitmapCache>",
    "PruneRowBitmapCache()",
    "CachedTextLayout(",
    "PrepareMotionChromeCache()",
    "skippedDragMouseMoveCount"
)) {
    if (-not $source.Contains($required)) {
        throw "Render-cache implementation is missing: $required"
    }
}

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class KotletkaDirect2DCacheProbe
{
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct POINT
    {
        public int X;
        public int Y;
    }

    [DllImport("user32.dll")]
    public static extern IntPtr SendMessage(
        IntPtr hwnd,
        uint message,
        IntPtr wParam,
        IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hwnd, int command);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string className, string title);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);

    public static IntPtr FindProcessWindow(int processId)
    {
        IntPtr window = IntPtr.Zero;
        while ((window = FindWindowEx(IntPtr.Zero, window, "KotletkaCoordinatorDirect2D", null)) != IntPtr.Zero)
        {
            uint pid;
            GetWindowThreadProcessId(window, out pid);
            if (pid == (uint)processId) return window;
        }
        return IntPtr.Zero;
    }


    [DllImport("user32.dll")]
    public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);

    [DllImport("user32.dll")]
    public static extern uint GetDpiForWindow(IntPtr hwnd);

    [DllImport("user32.dll")]
    public static extern bool GetWindowRect(IntPtr hwnd, out RECT rectangle);

    [DllImport("user32.dll")]
    public static extern bool ClientToScreen(IntPtr hwnd, ref POINT point);

    [DllImport("user32.dll")]
    public static extern bool PrintWindow(IntPtr hwnd, IntPtr targetDc, uint flags);

    public static IntPtr Point(int x, int y)
    {
        return new IntPtr((y << 16) | (x & 0xffff));
    }
}
'@

[void][KotletkaDirect2DCacheProbe]::SetThreadDpiAwarenessContext([IntPtr](-4))

$launchArguments = @("--preview")
if ($FlipModel) { $launchArguments += "--flip-model" }
# No shell activation. An isolated-desktop caller keeps every preview there.
$startInfo = [System.Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = $Executable
$startInfo.Arguments = ($launchArguments -join " ")
$startInfo.UseShellExecute = $false
$startInfo.CreateNoWindow = $true
$startInfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
$process = [System.Diagnostics.Process]::Start($startInfo)
try {
    $deadline = [DateTime]::UtcNow.AddSeconds(12)
    do {
        Start-Sleep -Milliseconds 50
        $process.Refresh()
        $window = [KotletkaDirect2DCacheProbe]::FindProcessWindow($process.Id)
    } while ($window -eq [IntPtr]::Zero -and [DateTime]::UtcNow -lt $deadline)
    if ($window -eq [IntPtr]::Zero) {
        throw "Coordinator window was not created"
    }

    [KotletkaDirect2DCacheProbe]::ShowWindow($window, 4) | Out-Null
    Start-Sleep -Milliseconds 120
    $dpi = [KotletkaDirect2DCacheProbe]::GetDpiForWindow($window)
    $scale = $dpi / 96.0
    $wmQuery = 0x8221
    $wmPointer = 0x8225

    function Query([int]$kind) {
        return [KotletkaDirect2DCacheProbe]::SendMessage(
            $window,
            $wmQuery,
            [IntPtr]$kind,
            [IntPtr]::Zero).ToInt64()
    }
    if ($FlipModel -and ((Query 102) -ne 1 -or (Query 103) -ne 1)) {
        throw "DXGI flip-model presentation did not become active"
    }

    function Test-Action([int]$action, [int]$argument) {
        [KotletkaDirect2DCacheProbe]::SendMessage(
            $window,
            $wmPointer,
            [IntPtr]$action,
            [IntPtr]$argument) | Out-Null
    }

    function Query-Point([int]$kind) {
        $packed = Query $kind
        if ($packed -eq 0) { throw "UI test point $kind is unavailable" }
        return @(
            [int]($packed -band 0xffff),
            [int](($packed -shr 16) -band 0xffff))
    }

    function Measure-VisibleRowInk([int]$rowPointKind) {
        $windowRectangle = New-Object KotletkaDirect2DCacheProbe+RECT
        if (-not [KotletkaDirect2DCacheProbe]::GetWindowRect(
            $window,
            [ref]$windowRectangle
        )) {
            throw "GetWindowRect failed during row visibility probe"
        }
        $clientOrigin = New-Object KotletkaDirect2DCacheProbe+POINT
        if (-not [KotletkaDirect2DCacheProbe]::ClientToScreen(
            $window,
            [ref]$clientOrigin
        )) {
            throw "ClientToScreen failed during row visibility probe"
        }
        $width = $windowRectangle.Right - $windowRectangle.Left
        $height = $windowRectangle.Bottom - $windowRectangle.Top
        $bitmap = New-Object System.Drawing.Bitmap(
            $width,
            $height,
            [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
        $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
        $deviceContext = $graphics.GetHdc()
        try {
            if (-not [KotletkaDirect2DCacheProbe]::PrintWindow(
                $window,
                $deviceContext,
                2
            )) {
                throw "PrintWindow failed during row visibility probe"
            }
        }
        finally {
            $graphics.ReleaseHdc($deviceContext)
            $graphics.Dispose()
        }

        try {
            $rowPoint = Query-Point $rowPointKind
            $clientLeft = $clientOrigin.X - $windowRectangle.Left
            $clientTop = $clientOrigin.Y - $windowRectangle.Top
            $centerY = $clientTop + [int][Math]::Round($rowPoint[1] * $scale)
            $sample = [System.Drawing.Rectangle]::FromLTRB(
                $clientLeft + [int][Math]::Round(20 * $scale),
                [Math]::Max(0, $centerY - [int][Math]::Round(20 * $scale)),
                $width - [int][Math]::Round(20 * $scale),
                [Math]::Min($height, $centerY + [int][Math]::Round(20 * $scale)))
            $bits = $bitmap.LockBits(
                $sample,
                [System.Drawing.Imaging.ImageLockMode]::ReadOnly,
                [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
            try {
                $bytes = New-Object byte[] ([Math]::Abs($bits.Stride) * $sample.Height)
                [Runtime.InteropServices.Marshal]::Copy(
                    $bits.Scan0,
                    $bytes,
                    0,
                    $bytes.Length)
                $ink = 0
                for ($y = 0; $y -lt $sample.Height; ++$y) {
                    $line = $y * [Math]::Abs($bits.Stride)
                    for ($x = 0; $x -lt $sample.Width; ++$x) {
                        $pixel = $line + $x * 4
                        $blue = $bytes[$pixel]
                        $green = $bytes[$pixel + 1]
                        $red = $bytes[$pixel + 2]
                        if (($red + $green + $blue) -lt 360) { ++$ink }
                    }
                }
                return $ink
            }
            finally {
                $bitmap.UnlockBits($bits)
            }
        }
        finally {
            $bitmap.Dispose()
        }
    }

    function Measure-LowerTableCornerBorderBias {
        $windowRectangle = New-Object KotletkaDirect2DCacheProbe+RECT
        if (-not [KotletkaDirect2DCacheProbe]::GetWindowRect(
            $window,
            [ref]$windowRectangle
        )) {
            throw "GetWindowRect failed during table-corner probe"
        }
        $clientOrigin = New-Object KotletkaDirect2DCacheProbe+POINT
        if (-not [KotletkaDirect2DCacheProbe]::ClientToScreen(
            $window,
            [ref]$clientOrigin
        )) {
            throw "ClientToScreen failed during table-corner probe"
        }
        $width = $windowRectangle.Right - $windowRectangle.Left
        $height = $windowRectangle.Bottom - $windowRectangle.Top
        $bitmap = New-Object System.Drawing.Bitmap(
            $width,
            $height,
            [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
        $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
        $deviceContext = $graphics.GetHdc()
        try {
            if (-not [KotletkaDirect2DCacheProbe]::PrintWindow(
                $window,
                $deviceContext,
                2
            )) {
                throw "PrintWindow failed during table-corner probe"
            }
        }
        finally {
            $graphics.ReleaseHdc($deviceContext)
            $graphics.Dispose()
        }

        try {
            $corner = Query-Point 168
            $clientLeft = $clientOrigin.X - $windowRectangle.Left
            $clientTop = $clientOrigin.Y - $windowRectangle.Top
            # This point is on the lower-left inner edge of the rounded frame.
            # Before the cleanup mask followed that inner edge, the selected
            # row's blue marker contaminated this nominally grey pixel.
            $sampleX = $clientLeft + [int][Math]::Round(
                ($corner[0] + 1.6) * $scale)
            $sampleY = $clientTop + [int][Math]::Round(
                ($corner[1] - 4.8) * $scale)
            if ($sampleX -lt 0 -or $sampleX -ge $bitmap.Width -or
                $sampleY -lt 0 -or $sampleY -ge $bitmap.Height) {
                throw "Table-corner sample is outside the rendered window"
            }
            $pixel = $bitmap.GetPixel($sampleX, $sampleY)
            $rightCorner = Query-Point 171
            $rightX = $clientLeft + [int][Math]::Round(
                $rightCorner[0] * $scale)
            $rightY = $clientTop + [int][Math]::Round(
                $rightCorner[1] * $scale)
            $radius = ((Query 173) / 1000.0) * $scale
            $cornerCenterX = $rightX - $radius
            $cornerCenterY = $rightY - $radius
            $frameCenterRadius = [Math]::Max(0.0, $radius - 0.5)
            $diagonal = $frameCenterRadius / [Math]::Sqrt(2.0)
            $frameSampleX = [int][Math]::Floor($cornerCenterX + $diagonal)
            $frameSampleY = [int][Math]::Floor($cornerCenterY + $diagonal)
            $framePixel = $bitmap.GetPixel($frameSampleX, $frameSampleY)
            $whiteEscapeCount = 0
            for ($y = [int][Math]::Floor($rightY - $radius);
                 $y -lt $rightY;
                 ++$y) {
                for ($x = [int][Math]::Floor($rightX - $radius);
                     $x -lt $rightX;
                     ++$x) {
                    $insetX = $rightX - ($x + 0.5)
                    $insetY = $rightY - ($y + 0.5)
                    $arcX = $radius - $insetX
                    $arcY = $radius - $insetY
                    if (($arcX * $arcX + $arcY * $arcY) -le
                        ($radius * $radius)) {
                        continue
                    }
                    $outside = $bitmap.GetPixel($x, $y)
                    if ($outside.R -ge 252 -and
                        $outside.G -ge 252 -and
                        $outside.B -ge 252) {
                        ++$whiteEscapeCount
                    }
                }
            }

            # Detect the exact user-visible defect, not merely a bright pixel
            # near an antialiased curve. The broken two-mask path produced the
            # sequence RowSelected -> Canvas -> dark frame on three scanlines
            # of the lower-right corner. A correctly clipped row transitions
            # directly into the antialiased frame and has no exact Canvas
            # pocket between those two surfaces.
            $innerCanvasGapCount = 0
            $scanLeft = [int][Math]::Floor($rightX - $radius)
            $scanRight = [int][Math]::Ceiling($rightX)
            $scanTop = [int][Math]::Floor($rightY - $radius)
            $scanBottom = [int][Math]::Ceiling($rightY)
            for ($y = $scanTop; $y -lt $scanBottom; ++$y) {
                for ($x = $scanLeft + 1; $x -lt ($scanRight - 1); ++$x) {
                    $candidate = $bitmap.GetPixel($x, $y)
                    if ($candidate.R -ne 248 -or
                        $candidate.G -ne 248 -or
                        $candidate.B -ne 248) {
                        continue
                    }
                    $selectedOnLeft = $false
                    for ($left = $scanLeft; $left -lt $x; ++$left) {
                        $pixel = $bitmap.GetPixel($left, $y)
                        if ($pixel.R -eq 251 -and
                            $pixel.G -eq 251 -and
                            $pixel.B -eq 251) {
                            $selectedOnLeft = $true
                            break
                        }
                    }
                    if (-not $selectedOnLeft) { continue }

                    $darkFrameOnRight = $false
                    $rightLimit = [Math]::Min($scanRight, $x + 5)
                    for ($right = $x + 1; $right -lt $rightLimit; ++$right) {
                        $pixel = $bitmap.GetPixel($right, $y)
                        if ($pixel.R -lt 235 -and
                            $pixel.G -lt 240 -and
                            $pixel.B -lt 245) {
                            $darkFrameOnRight = $true
                            break
                        }
                    }
                    if ($darkFrameOnRight) { ++$innerCanvasGapCount }
                }
            }

            return [pscustomobject]@{
                Red = [int]$pixel.R
                Green = [int]$pixel.G
                Blue = [int]$pixel.B
                BlueBias = [int]$pixel.B - [int]$pixel.R
                InnerCanvasGapCount = $innerCanvasGapCount
                WhiteEscapeCount = $whiteEscapeCount
                FrameArcRed = [int]$framePixel.R
                FrameArcGreen = [int]$framePixel.G
                FrameArcBlue = [int]$framePixel.B
                FrameArcMaximum = [Math]::Max(
                    [int]$framePixel.R,
                    [Math]::Max(
                        [int]$framePixel.G,
                        [int]$framePixel.B))

            }
        }
        finally {
            $bitmap.Dispose()
        }
    }

    if ((Query 2) -ne 13) { throw "Unexpected initial preview row count" }

    # Expand beyond the expected 20-30-device deployment, build the cache,
    # and make sure identical pointer messages do not restart FLIP work.
    Test-Action 5 30
    if ((Query 2) -ne 30) { throw "Thirty-row preview expansion failed" }
    Test-Action 2 1
    $row = Query-Point 41
    $point = [KotletkaDirect2DCacheProbe]::Point(
        [int][Math]::Round($row[0] * $scale),
        # Stay inside the selected row's upper half. At fractional DPI the
        # exact mathematical centre rounds to the next row's insertion side.
        [int][Math]::Round(($row[1] - 20) * $scale))
    foreach ($iteration in 1..16) {
        [KotletkaDirect2DCacheProbe]::SendMessage(
            $window,
            0x0200,
            [IntPtr]1,
            $point) | Out-Null
    }
    Start-Sleep -Milliseconds 40
    if ((Query 70) -lt 16) {
        throw "Redundant drag mouse moves were not counted as skipped"
    }
    if ((Query 12) -ne 0) {
        throw "Redundant drag mouse moves started a row animation"
    }

    Test-Action 3 20
    Start-Sleep -Milliseconds 90
    $rowBuilds = Query 66
    $rowDraws = Query 67
    $regionBuilds = Query 68
    $regionDraws = Query 69
    $rowCacheSize = Query 71
    $textCacheSize = Query 72
    if ($rowBuilds -lt 30 -or $rowDraws -lt 1 -or $rowCacheSize -ne 30) {
        throw "Thirty-row bitmap cache failed: builds=$rowBuilds draws=$rowDraws size=$rowCacheSize"
    }
    if ($regionBuilds -lt 1 -or $regionDraws -lt 1) {
        throw "Static-region cache failed: builds=$regionBuilds draws=$regionDraws"
    }
    if ($textCacheSize -lt 1 -or $textCacheSize -gt 2048) {
        throw "DirectWrite layout cache is outside its bound: $textCacheSize"
    }

    # The compatible bitmap must preserve the live render target's physical
    # DPI. A mismatch here produces clipped or stretched cached chrome.
    $titlePixels = Query 73
    $titleLogical = (Query 75) / 1000.0
    $expectedPixels = [int][Math]::Round($titleLogical * $dpi / 96.0)
    if ([Math]::Abs($titlePixels - $expectedPixels) -gt 1) {
        throw "Cached title DPI mismatch: pixels=$titlePixels expected=$expectedPixels dpi=$dpi"
    }

    Test-Action 4 0
    Test-Action 5 13
    Start-Sleep -Milliseconds 220
    if ((Query 12) -ne 0) {
        throw "Row animation was still active before the motion-only probe"
    }
    if ((Query 71) -ne 13) {
        throw "Disconnected-row cache entries were not pruned: size=$(Query 71)"
    }

    # Motion must use the authoritative immediate-row path. A transparent row
    # cache made all table contents disappear on some HWND render targets.
    # Static chrome may remain cached, but motion must not build or draw row
    # bitmaps when no drag/reorder animation is active.
    $motionRowBuildsBefore = Query 66
    $motionRowDrawsBefore = Query 67
    $visibleInkBeforeMotion = Measure-VisibleRowInk 40
    Test-Action 6 800
    Start-Sleep -Milliseconds 110
    if ((Query 92) -le 0) {
        throw "RMS motion target did not produce a visible row layer"
    }
    $motionRowBuilds = Query 66
    $motionRowDraws = Query 67
    $motionRegionBuilds = Query 68
    $visibleInkDuringMotion = Measure-VisibleRowInk 40
    if ($visibleInkBeforeMotion -lt 100 -or
        $visibleInkDuringMotion -lt [Math]::Round($visibleInkBeforeMotion * 0.75)) {
        throw "Motion made table pixels disappear: before=$visibleInkBeforeMotion during=$visibleInkDuringMotion"
    }
    Test-Action 6 0
    Start-Sleep -Milliseconds 240
    if ((Query 91) -ne 0 -or (Query 92) -ne 0) {
        throw "Finite motion interpolation did not settle at transparent"
    }
    $motionRowBuildsAfter = Query 66
    $motionRegionBuildsAfter = Query 68
    # Each of the two PrintWindow captures can cross one native active-caption
    # edge when another foreground window owns focus. Permit one static chrome
    # rebuild per capture, but never a row rebuild or a per-animation-frame
    # chrome rebuild.
    if ($motionRowBuildsAfter -ne $motionRowBuilds -or
        $motionRegionBuildsAfter -gt ($motionRegionBuilds + 2)) {
        throw "Motion re-rasterized static UI content: rows=$motionRowBuilds->$motionRowBuildsAfter regions=$motionRegionBuilds->$motionRegionBuildsAfter"
    }
    if ($motionRowBuilds -ne $motionRowBuildsBefore -or
        $motionRowDraws -ne $motionRowDrawsBefore) {
        throw "Motion used the unsafe transparent row cache: builds=$motionRowBuildsBefore->$motionRowBuilds draws=$motionRowDrawsBefore->$motionRowDraws"
    }

    # Put the selected row against the lower rounded corner. The cleanup mask
    # must terminate row pixels at the border's inner edge; otherwise a white
    # or blue hook escapes past the table frame under high zoom.
    foreach ($iteration in 1..32) {
        [KotletkaDirect2DCacheProbe]::SendMessage(
            $window, 0x0100, [IntPtr]0x28, [IntPtr]::Zero) | Out-Null
        [KotletkaDirect2DCacheProbe]::SendMessage(
            $window, 0x0101, [IntPtr]0x28, [IntPtr]::Zero) | Out-Null
    }
    Start-Sleep -Milliseconds 80
    if ((Query 1) -ne 12 -or (Query 169) -le 0) {
        throw "Lower table-corner probe did not reach its selected last row"
    }
    $cornerPixel = Measure-LowerTableCornerBorderBias
    if ($cornerPixel.InnerCanvasGapCount -ne 0) {
        throw "Canvas pixels split the selected row from the lower-right frame: pixels=$($cornerPixel.InnerCanvasGapCount)"
    }
    if ($cornerPixel.WhiteEscapeCount -ne 0) {
        throw "White table surface escaped through the lower-right rounded frame: pixels=$($cornerPixel.WhiteEscapeCount)"
    }

    "PASS render-cache rows=30->13 row-builds=$rowBuilds row-draws=$rowDraws regions=$regionBuilds/$regionDraws skipped=$(Query 70) text-layouts=$textCacheSize corner-gap=$($cornerPixel.InnerCanvasGapCount) table-white=$($cornerPixel.WhiteEscapeCount) table-frame=$($cornerPixel.FrameArcRed),$($cornerPixel.FrameArcGreen),$($cornerPixel.FrameArcBlue) dpi=$dpi"
}
finally {
    if (-not $process.HasExited) {
        $process.Kill()
        $process.WaitForExit(3000) | Out-Null
    }
    $process.Dispose()
}

param(
    [string]$Executable = "",
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [switch]$SkipSingleInstanceProbe
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($Executable)) {
    $Executable = Join-Path $Workspace "build\CoordinatorDirect2D\KotletkaCoordinator2.exe"
}
$Executable = [System.IO.Path]::GetFullPath($Executable)
if (-not (Test-Path -LiteralPath $Executable)) {
    throw "Executable not found: $Executable"
}

$nativeSource = Get-Content -LiteralPath (Join-Path $Workspace "tools\kotletka_coordinator_direct2d.cpp") -Raw -Encoding UTF8
$ellipsisLiteral = 'L"' + [char]0x2026 + '"'
$cancelLiteral = 'L"Cancel"'
$identityUnreadLiteral = 'L"ID not read"'
if ($nativeSource.Contains($ellipsisLiteral) -or $nativeSource.Contains($cancelLiteral)) {
    throw "Native buttons still contain transient labels"
}
if ($nativeSource.Contains("tableClipLayer")) {
    throw "The expensive full-table alpha layer returned"
}
$layerCount = [regex]::Matches($nativeSource, [regex]::Escape("PushLayer(")).Count
if ($layerCount -gt 1 -or
    $nativeSource.Contains("menuOpacityLayer") -or
    -not $nativeSource.Contains("tableBottomClipLayer")) {
    throw "An unexpected Direct2D alpha layer entered the render path"
}
if (-not $nativeSource.Contains("D2D1_ANTIALIAS_MODE_ALIASED")) {
    throw "Physical-pixel hairlines are missing"
}
if (-not $nativeSource.Contains("D2D1_PRESENT_OPTIONS_RETAIN_CONTENTS") -or
    -not $nativeSource.Contains("D2D1_PRESENT_OPTIONS_IMMEDIATELY") -or
    -not $nativeSource.Contains("case WM_NCCALCSIZE:") -or
    -not $nativeSource.Contains("rectangle->top = proposedTop;") -or
    $nativeSource.Contains("KotletkaTitleBarBridge.dll") -or
    $nativeSource.Contains("MddBootstrap") -or
    -not $nativeSource.Contains("DrawDesignWindowFrame")) {
    throw "Retained immediate present or the bridge-free Chrome frame is missing"
}
if (-not $nativeSource.Contains("0xE81123") -or -not $nativeSource.Contains("0xC50F1F")) {
    throw "Caption close button does not use the standard Windows colors"
}
$paletteAnchor = $nativeSource.IndexOf("enum class Role")
if ($paletteAnchor -lt 0) { throw "Application palette boundary is missing" }
$inlineProductColors = @(
    [regex]::Matches(
        $nativeSource.Substring($paletteAnchor),
        '0x[0-9A-Fa-f]{6}\b') |
    ForEach-Object Value |
    Where-Object { $_ -notin @(
        "0x262626", "0x555555", "0xC50F1F", "0xD9D9D9", "0xE81123"
    ) } |
    Sort-Object -Unique
)
if ($inlineProductColors.Count -ne 0) {
    throw "Product colors escaped the centralized palette: $($inlineProductColors -join ', ')"
}
foreach ($paletteToken in @(
    "CatRoleText", "StockRoleText",
    "WarningText", "ErrorText",
    "ButtonText", "Surface", "SurfaceMuted", "OnAccent", "ScrollbarThumb",
    "RowSelected", "RowHover"
)) {
    if (-not $nativeSource.Contains($paletteToken)) {
        throw "Semantic palette token is missing: $paletteToken"
    }
}
if (-not $nativeSource.Contains("const float groupGap = 16.0f") -or
    -not $nativeSource.Contains("const float actionGap = 8.0f") -or
    -not $nativeSource.Contains("RowSelected);") -or
    -not $nativeSource.Contains("RowHover);")) {
    throw "Toolbar grouping or neutral row selection regressed"
}
if (-not $nativeSource.Contains("RowSelected{ 0xFBFBFB, 0x242424 }") -or
    -not $nativeSource.Contains(
        "void DrawPlaceholder(const D2D1_RECT_F& rectangle, float opacity = 1.0f)") -or
    -not $nativeSource.Contains("centerX - 5.0f") -or
    -not $nativeSource.Contains("centerX + 5.0f") -or
    -not $nativeSource.Contains("MutedLight,")) {
    throw "Selected-row contrast or the unified ten-pixel placeholder regressed"
}
$tableBorderCall =
    "StrokeRound(state.layout.table, 10.0f, Line, state.layout.hairline);"
if (-not $nativeSource.Contains("DrawPanel(state.layout.table, LineStrong);") -or
    [regex]::Matches(
        $nativeSource,
        [regex]::Escape($tableBorderCall)).Count -ne 0 -or
    -not $nativeSource.Contains("tableInnerClipGeometry") -or
    -not $nativeSource.Contains("tableBottomClipLayer") -or
    -not $nativeSource.Contains("cornerBandTop") -or
    -not $nativeSource.Contains("D2D1_LAYER_OPTIONS_INITIALIZE_FOR_CLEARTYPE")) {
    throw "The table surface or narrow rounded-corner clip regressed"
}
foreach ($originalRoleColor in @(
    "CatRoleText{ 0x0B5DFF, 0x60A5FA }",
    "CatRoleSoft{ 0xEDF4FF, 0x172841 }",
    "StockRoleText{ 0x6D6D6D, 0xB3B3B3 }",
    "StockRoleSoft{ 0xF1F1F1, 0x2C2C2C }"
)) {
    if (-not $nativeSource.Contains($originalRoleColor)) {
        throw "Role palette regressed: $originalRoleColor"
    }
}
if (-not $nativeSource.Contains("void DrawThemeGlyph(") -or
    -not $nativeSource.Contains("LogicalThemeButtonWidth") -or
    -not $nativeSource.Contains("ThemeRegistryPath") -or
    -not $nativeSource.Contains("ApplyDwmThemeAttribute()") -or
    -not $nativeSource.Contains("ThemeAnimationDurationSeconds = 0.200") -or
    -not $nativeSource.Contains("ThemeAnimationImmediateLeadSeconds = 1.0 / 120.0") -or
    -not $nativeSource.Contains("ThemeIconStrokeWidth = 1.0f") -or
    -not $nativeSource.Contains("LogicalThemeButtonRadius = 13.0f") -or
    -not $nativeSource.Contains("<= LogicalThemeButtonRadius * LogicalThemeButtonRadius") -or
    -not $nativeSource.Contains("if (captionPart == 3)") -or
    -not $nativeSource.Contains("pressedPart != 3") -or
    -not $nativeSource.Contains(
        "Brush(CaptionInk, themePressed ? 0.14f : 0.08f)") -or
    -not $nativeSource.Contains("constexpr ThemeColor ButtonText = InkSoft;") -or
    -not $nativeSource.Contains("ButtonOutline{ 0xD4D4D4, 0x353535 }") -or
    -not $nativeSource.Contains("Line{ 0xECECEC, 0x252525 }") -or
    -not $nativeSource.Contains("LineStrong{ 0xD4D4D4, 0x2D2D2D }") -or
    -not $nativeSource.Contains("OutlineHover{ 0xF4F4F4, 0x2A2A2A }") -or
    -not $nativeSource.Contains("OutlinePressed{ 0xEAEAEA, 0x323232 }") -or
    -not $nativeSource.Contains("ButtonOutlineActive{ 0xD4D4D4, 0x404040 }") -or
    -not $nativeSource.Contains("35.0f * dark") -or
    -not $nativeSource.Contains("0.72f + 0.28f * dark") -or
    -not $nativeSource.Contains("constexpr float SvgScale = 16.0f / 24.0f") -or
    -not $nativeSource.Contains("D2D1_CAP_STYLE_ROUND") -or
    -not $nativeSource.Contains("point(20.985f, 12.486f)") -or
    $nativeSource.Contains("ThemeToggleFill") -or
    $nativeSource.Contains("ThemeToggleHover") -or
    $nativeSource.Contains("ThemeTogglePressed") -or
    $nativeSource.Contains("ThemeToggleBorder") -or
    $nativeSource.Contains("ThemePersistenceTimerId") -or
    $nativeSource.Contains("ThemePersistenceDelayMilliseconds")) {
    throw "Dark theme, title-bar toggle, persistence or cache invalidation is missing"
}
$setThemeStart = $nativeSource.IndexOf("void SetTheme(Theme theme, bool persist)")
$toggleThemeStart = $nativeSource.IndexOf("void ToggleTheme()", $setThemeStart)
if ($setThemeStart -lt 0 -or $toggleThemeStart -le $setThemeStart) {
    throw "Theme switching implementation is missing"
}
$setThemeSource = $nativeSource.Substring(
    $setThemeStart,
    $toggleThemeStart - $setThemeStart)
if (
    $setThemeSource.Contains("DiscardDeviceResources") -or
    $setThemeSource.Contains("StoreThemePreference") -or
    $setThemeSource.Contains("ApplyDwmThemeAttribute")) {
    throw "Theme switching still rebuilds the Direct2D target"
}
if ([regex]::Matches($nativeSource, [regex]::Escape("DwmFlush()" )).Count -lt 1 -or
    -not $nativeSource.Contains("AnimationFrameThreadMain") -or
    -not $nativeSource.Contains("CreateEventW") -or
    -not $nativeSource.Contains("CreateThread(") -or
    -not $nativeSource.Contains("THREAD_PRIORITY_HIGHEST") -or
    $nativeSource.Contains("CreateThreadpoolWork")) {
    throw "The dedicated performance-QoS animation clock is missing"
}
if (-not $nativeSource.Contains("AvSetMmThreadCharacteristicsW") -or
    -not $nativeSource.Contains("AVRT_PRIORITY_HIGH") -or
    -not $nativeSource.Contains("AvRevertMmThreadCharacteristics") -or
    -not $nativeSource.Contains("animationFrameRequestedCounter") -or
    -not $nativeSource.Contains('L"clock_schedule"')) {
    throw "MMCSS scheduling or request-to-wake profiling is missing"
}
if (-not $nativeSource.Contains("case WM_LBUTTONDBLCLK:") -or
    -not $nativeSource.Contains("AnimationFrameMessage") -or
    $nativeSource.Contains("message == WM_LBUTTONDBLCLK && captionPart == 3")) {
    throw "Rapid-click handling or the non-blocking animation clock is missing"
}
if (-not $nativeSource.Contains("constexpr float DragAutoScrollEdge = 44.0f") -or
    -not $nativeSource.Contains("1.0f + 4.0f * proximity * proximity")) {
    throw "The Web edge-scroll zone or quadratic speed curve is missing"
}
foreach ($dragOverlayRequirement in @(
    "CreateSwapChainForHwnd(",
    "RenderDragOverlayFrame()",
    "PresentDragOverlayFrame()",
    "HideDragOverlay()",
    "--no-drag-overlay"
)) {
    if (-not $nativeSource.Contains($dragOverlayRequirement)) {
        throw "Hybrid drag-overlay implementation is missing: $dragOverlayRequirement"
    }
}
if (-not $nativeSource.Contains("!state.dragging && modelIndex == state.hoveredRow")) {
    throw "Drag hover isolation is missing"
}
foreach ($removedPanelToken in @("DrawDetails", "layout.details", "DetailsRegionSignature", "detailChannel", "detailValue", "DrawActivePill")) {
    if ($nativeSource.Contains($removedPanelToken)) {
        throw "Removed details panel code remains: $removedPanelToken"
    }
}
if (-not $nativeSource.Contains("case WM_DWMCOLORIZATIONCOLORCHANGED:") -or
    -not $nativeSource.Contains("case WM_THEMECHANGED:")) {
    throw "The custom top pixel does not follow Windows theme changes"
}
if (-not $nativeSource.Contains("CalculateActiveTopBorderColor") -or
    -not $nativeSource.Contains("CalculateInactiveTopBorderColor") -or
    -not $nativeSource.Contains("RefreshTopBorderColors") -or
    -not $nativeSource.Contains("DrawDesignWindowFrame")) {
    throw "The Chromium-style active/inactive top-pixel implementation is missing"
}
$textClipCount = [regex]::Matches(
    $nativeSource,
    [regex]::Escape("D2D1_DRAW_TEXT_OPTIONS_CLIP")).Count
if ($textClipCount -ne 1 -or
    -not $nativeSource.Contains("BackendNoticeTextLayout") -or
    -not $nativeSource.Contains("BackendNoticeDismiss") -or
    $nativeSource.Contains("BackendNoticeLifetimeMilliseconds")) {
    throw "Persistent backend notification wrapping regressed or cell-level clipping returned"
}
if ($nativeSource.Contains("synchronizeTopResizeFrame") -or
    $nativeSource.Contains("case WM_WINDOWPOSCHANGING:") -or
    $nativeSource.Contains("case WM_WINDOWPOSCHANGED:") -or
    [regex]::Matches($nativeSource, [regex]::Escape("DwmFlush()" )).Count -ne 2 -or
    -not $nativeSource.Contains("flushResult = DwmFlush()")) {
    throw "A direction-specific resize synchronization workaround returned"
}
if (-not $nativeSource.Contains("NativeWindowStyle") -or
    $nativeSource.Contains("WS_OVERLAPPEDWINDOW") -or
    $nativeSource.Contains("WS_POPUP | WS_THICKFRAME") -or
    -not $nativeSource.Contains("WS_CAPTION | WS_THICKFRAME") -or
    -not $nativeSource.Contains("WS_THICKFRAME | WS_SYSMENU") -or
    -not $nativeSource.Contains("RemoveStockCaptionStyle") -or
    -not $nativeSource.Contains("style & ~static_cast<LONG_PTR>(WS_CAPTION)") -or
    -not $nativeSource.Contains("static_cast<LPARAM>(-1)") -or
    $nativeSource.Contains("MatchTopBorderToNativeFrame") -or
    $nativeSource.Contains("PaintFocusTopBorder") -or
    $nativeSource.Contains("GetWindowDC(") -or
    $nativeSource.Contains("RDW_FRAME") -or
    -not $nativeSource.Contains("const LRESULT nativeHit = DefWindowProcW") -or
    -not $nativeSource.Contains("case HTTOPLEFT:") -or
    $nativeSource.Contains("SetBorderAndTitleBar(")) {
    throw "The native DWM resize transaction was not restored"
}
if (-not $nativeSource.Contains("CreateMutexW(") -or
    -not $nativeSource.Contains("ERROR_ALREADY_EXISTS") -or
    -not $nativeSource.Contains("ActivateExistingCoordinatorWindow")) {
    throw "The coordinator no longer enforces a single live instance"
}
if (-not $nativeSource.Contains($identityUnreadLiteral) -or
    -not $nativeSource.Contains("visual.trackerIdentityFailed ? WarningText : InkSoft")) {
    throw "Tracker identity failures are not represented by the minimal amber state"
}
if (-not $nativeSource.Contains("RowActionBusy(dongle)") -or
    -not $nativeSource.Contains("RowActionLabel(dongle)") -or
    -not $nativeSource.Contains("ActionBlocked(hit)") -or
    -not $nativeSource.Contains("SpinnerRequired()") -or
    -not $nativeSource.Contains("PairAllBusy()")) {
    throw "Pending actions are no longer represented by a blocked button and a stable spinner"
}
if (-not $nativeSource.Contains("ButtonBusyAnimationDurationSeconds = 0.140") -or
    -not $nativeSource.Contains("SpinnerIntervalMilliseconds = 16") -or
    -not $nativeSource.Contains("ButtonBusyProgress") -or
    -not $nativeSource.Contains("semanticHeld") -or
    -not $nativeSource.Contains("PresentedDongle") -or
    -not $nativeSource.Contains("PruneButtonBusyAnimations") -or
    -not $nativeSource.Contains("float opacity = 1.0f")) {
    throw "Transactional button presentation or its crossfade is missing"
}
if (-not $nativeSource.Contains("ChannelValueAnimationDurationSeconds = 0.160") -or
    -not $nativeSource.Contains("StatusValueAnimationDurationSeconds = 0.160") -or
    -not $nativeSource.Contains("SyncValueAnimationDurationSeconds = 0.160") -or
    -not $nativeSource.Contains("DrawRssiValue") -or
    -not $nativeSource.Contains("TrackerConnectionAnimationActive") -or
    -not $nativeSource.Contains("LiveValueAnimationsActive") -or
    $nativeSource.Contains("channel.previousRssi != channel.rssi")) {
    throw "Live-value availability transitions regressed"
}
foreach ($retiredToken in @("Role::Dog", "SET_ROLE", "SET_TARGET", "CLEAR_TARGET", "targetMenuCandidates")) {
    if ($nativeSource.Contains($retiredToken)) {
        throw "Removed relay UI is still present: $retiredToken"
    }
}
if (-not $nativeSource.Contains("backend.command.rejected_empty_device") -or
    -not $nativeSource.Contains("kotletka_coordinator_radio_dialog.inc")) {
    throw "Empty-device defense or selected-CAT dialog is missing"
}
foreach ($removedCountdownToken in @(
    "PairingCountdownTimerId",
    "PairingSecondsRemaining",
    "pairingDeadlineSeconds"
)) {
    if ($nativeSource.Contains($removedCountdownToken)) {
        throw "Pairing countdown UI returned: $removedCountdownToken"
    }
}
if (-not $nativeSource.Contains("SameBackendActionScope") -or
    -not $nativeSource.Contains("backendErrorDeviceKey")) {
    throw "Backend errors are no longer isolated by operation and device"
}
if (-not $nativeSource.Contains(
        "if (state.presentation.dongles.empty()) return 0;") -or
    -not $nativeSource.Contains("result == D2DERR_RECREATE_TARGET") -or
    -not $nativeSource.Contains('L"render.resize_failed"')) {
    throw "Empty keyboard navigation or Direct2D target recovery regressed"
}
if (-not $nativeSource.Contains("MotionInterpolationDurationSeconds = 0.020") -or
    -not $nativeSource.Contains("motionInterpolationStartIntensity") -or
    -not $nativeSource.Contains("motionTargetIntensity") -or
    -not $nativeSource.Contains("motionVisibleIntensity") -or
    -not $nativeSource.Contains("MotionInterpolationsActive")) {
    throw "The finite display-synchronized IMU interpolation is missing"
}
foreach ($pipelineToken in @(
    'L"pipeline_profile", L"qpc-v2"',
    'L"clock_wait"',
    'L"dispatch"',
    'L"render_cpu"',
    'L"end_draw"',
    'L"present"',
    'L"pointer_age"',
    'L"cursor_delta"'
)) {
    if (-not $nativeSource.Contains($pipelineToken)) {
        throw "Low-overhead drag pipeline profiling is missing: $pipelineToken"
    }
}
if (-not $nativeSource.Contains("CreateSwapChainForHwnd") -or
    $nativeSource.Contains("CreateSwapChainForComposition") -or
    $nativeSource.Contains("DCompositionCreateDevice") -or
    -not $nativeSource.Contains("DXGI_SCALING_STRETCH")) {
    throw "The drag overlay is not a native HWND-owned flip-model swap chain"
}

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class KotletkaDirect2DInputProbe
{
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT
    {
        public int Left, Top, Right, Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct POINT
    {
        public int X, Y;
    }

    [DllImport("user32.dll")]
    public static extern IntPtr SendMessage(IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern uint GetDpiForWindow(IntPtr hwnd);

    [DllImport("user32.dll")]
    public static extern int GetSystemMetricsForDpi(int index, uint dpi);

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
    public static extern bool GetWindowRect(IntPtr hwnd, out RECT rectangle);

    [DllImport("user32.dll")]
    public static extern bool GetClientRect(IntPtr hwnd, out RECT rectangle);

    [DllImport("user32.dll")]
    public static extern bool ClientToScreen(IntPtr hwnd, ref POINT point);

    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")]
    public static extern IntPtr GetWindowLongPtr(IntPtr hwnd, int index);


    [DllImport("user32.dll")]
    public static extern bool SetWindowPos(
        IntPtr hwnd, IntPtr insertAfter,
        int x, int y, int width, int height, uint flags);

    [DllImport("user32.dll")]
    public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);

    [DllImport("dwmapi.dll")]
    public static extern int DwmGetWindowAttribute(
        IntPtr hwnd, int attribute, out uint value, int size);

    [DllImport("dwmapi.dll", EntryPoint = "DwmGetWindowAttribute")]
    public static extern int DwmGetExtendedFrameBounds(
        IntPtr hwnd, int attribute, out RECT value, int size);

    public static IntPtr Point(int x, int y)
    {
        return new IntPtr((y << 16) | (x & 0xffff));
    }
}
'@

[void][KotletkaDirect2DInputProbe]::SetThreadDpiAwarenessContext([IntPtr](-4))

# No shell activation. An isolated-desktop caller keeps every preview there.
$startInfo = [System.Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = $Executable
$startInfo.Arguments = "--preview"
$startInfo.UseShellExecute = $false
$startInfo.CreateNoWindow = $true
$startInfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
$process = [System.Diagnostics.Process]::Start($startInfo)
try {
    $deadline = [DateTime]::UtcNow.AddSeconds(8)
    do {
        Start-Sleep -Milliseconds 40
        $process.Refresh()
        $window = [KotletkaDirect2DInputProbe]::FindProcessWindow($process.Id)
    } while ($window -eq [IntPtr]::Zero -and [DateTime]::UtcNow -lt $deadline)
    if ($window -eq [IntPtr]::Zero) { throw "Coordinator window was not created" }

    [KotletkaDirect2DInputProbe]::ShowWindow($window, 4) | Out-Null
    Start-Sleep -Milliseconds 120
    $dpi = [KotletkaDirect2DInputProbe]::GetDpiForWindow($window)
    $scale = $dpi / 96.0
    $wmAppQuery = 0x8221
    $wmAppPointer = 0x8225
    function Invoke-TestAction([int]$action, [IntPtr]$argument) {
        [KotletkaDirect2DInputProbe]::SendMessage(
            $window, $wmAppPointer, [IntPtr]$action,
            $argument) | Out-Null
    }

    function Click-Point([double]$x, [double]$y) {
        Invoke-TestAction 1 ([KotletkaDirect2DInputProbe]::Point(
            [int][Math]::Round($x),
            [int][Math]::Round($y)))
    }

    function Send-NativeMouse([uint32]$message, [int]$buttons, [double]$x, [double]$y) {
        # PowerShell can resume a function on a different CLR thread. DPI
        # awareness is thread-local, so reassert PMv2 immediately before
        # constructing cross-process client coordinates.
        [void][KotletkaDirect2DInputProbe]::SetThreadDpiAwarenessContext([IntPtr](-4))
        $physicalX = [int][Math]::Round($x * $scale)
        $physicalY = [int][Math]::Round($y * $scale)
        $releasing = $message -eq 0x0202
        if (-not $releasing) {
            Invoke-TestAction 15 ([IntPtr]($buttons -band 1))
        }
        [KotletkaDirect2DInputProbe]::SendMessage(
            $window,
            $message,
            [IntPtr]$buttons,
            [KotletkaDirect2DInputProbe]::Point($physicalX, $physicalY)) | Out-Null
        if ($releasing) {
            Invoke-TestAction 15 ([IntPtr]::Zero)
        }
    }

    function Query([int]$kind) {
        return [KotletkaDirect2DInputProbe]::SendMessage(
            $window, $wmAppQuery, [IntPtr]$kind, [IntPtr]::Zero).ToInt64()
    }

    if ((Query 195) -ne 1 -or (Query 196) -ne 1 -or (Query 197) -ne 1) {
        throw "Startup reveal was not cloaked around the complete first frame: cloak=$(Query 195) frame=$(Query 196) uncloak=$(Query 197)"
    }

    if ((Query 140) -ne 1 -or (Query 143) -ne 0) {
        throw "The default hybrid drag overlay is unavailable"
    }

    function Query-Point([int]$kind) {
        $packed = Query $kind
        if ($packed -eq 0) { throw "UI test point $kind is unavailable" }
        return @(
            [int]($packed -band 0xffff),
            [int](($packed -shr 16) -band 0xffff))
    }

    function Click-QueryPoint([int]$kind) {
        $point = Query-Point $kind
        Click-Point $point[0] $point[1]
    }

    function Wait-ForSpinnerFadeOut([string]$operation) {
        $deadline = [DateTime]::UtcNow.AddSeconds(1)
        while ([DateTime]::UtcNow -lt $deadline) {
            if ((Query 146) -eq 0 -and (Query 156) -eq 0 -and
                (Query 157) -eq 0) {
                return
            }
            Start-Sleep -Milliseconds 20
        }
        throw "$operation spinner did not finish its fade-out"
    }

    if ((Query 2) -ne 13) { throw "Unexpected preview row count" }
    $webFrame = [KotletkaDirect2DInputProbe]::GetSystemMetricsForDpi(32, $dpi) +
        [KotletkaDirect2DInputProbe]::GetSystemMetricsForDpi(92, $dpi)
    $expectedWidth = [int][Math]::Round(1024 * $dpi / 96.0) - 2 * $webFrame
    if ((Query 29) -ne $expectedWidth) {
        throw "Native content width does not match the Web client: actual=$(Query 29) expected=$expectedWidth"
    }

    $rowPixels = [int][Math]::Floor(56 * $dpi / 96.0 + 0.5)
    if ((Query 224) -ne (8 * $rowPixels)) {
        throw "Startup must show exactly eight complete rows: viewport=$(Query 224), row=$rowPixels"
    }
    if ((Query 241) -ne 1) { throw "The window stopped following its dongles before anyone sized it" }
    $startupRectangle = New-Object KotletkaDirect2DInputProbe+RECT
    [KotletkaDirect2DInputProbe]::GetWindowRect($window, [ref]$startupRectangle) | Out-Null
    $minimumHeight = Query 225
    [KotletkaDirect2DInputProbe]::SetWindowPos(
        $window, [IntPtr]::Zero, $startupRectangle.Left, $startupRectangle.Top,
        $startupRectangle.Right - $startupRectangle.Left, $minimumHeight,
        0x0014) | Out-Null
    Start-Sleep -Milliseconds 80
    if ((Query 224) -ne (4 * $rowPixels)) {
        throw "Minimum height must show exactly four complete rows: viewport=$(Query 224), row=$rowPixels"
    }
    if ((Query 241) -ne 0) { throw "A window sized from outside still follows its dongles" }
    [KotletkaDirect2DInputProbe]::SetWindowPos(
        $window, [IntPtr]::Zero, $startupRectangle.Left, $startupRectangle.Top,
        $startupRectangle.Right - $startupRectangle.Left,
        $startupRectangle.Bottom - $startupRectangle.Top, 0x0014) | Out-Null
    Start-Sleep -Milliseconds 80

    # Hop-anchor plan. The preview fleet has eleven CAT: nine with an applied
    # plan, one the plan has not reached (row 2) and one whose firmware
    # predates the plan (row 3). Rows are addressed directly so the selection
    # that later checks rely on is never touched.
    function Query-Row([int]$kind, [int]$row) {
        return [KotletkaDirect2DInputProbe]::SendMessage(
            $window, $wmAppQuery, [IntPtr]$kind, [IntPtr]$row).ToInt64()
    }
    if ((Query 219) -lt 200) {
        throw "The hop-plan button broke the toolbar order or squeezed the statistics block: stats=$(Query 219)"
    }

    if ((Query 223) -ne 1) {
        throw "Exactly one preview CAT lacks hop-plan support: flagged=$(Query 223)"
    }
    # Values are offset by one: anchor | plan << 4 | corrections << 8 | recommended << 16.
    # The table no longer tints the hop anchor; only the reported model is checked.
    if ((Query-Row 221 0) -ne 0x10211) {
        throw "Applied hop model was not reported: model=$(Query-Row 221 0)"
    }
    if ((Query-Row 221 2) -ne 0x50102) {
        throw "Hop model with a different recommendation was not reported: model=$(Query-Row 221 2)"
    }
    if ((Query-Row 221 3) -ne 0x0003) {
        throw "Unsupported CAT hop model was not reported: model=$(Query-Row 221 3)"
    }
    if ((Query-Row 221 1) -ne 0) {
        throw "STOCK rows must not report a hop model"
    }
    # Selected-CAT dialogs: no implicit action, no Stock entry and no preview/apply stage.
    foreach ($button in @(228,229)) {
        Click-QueryPoint $button
        if ((Query 230) -ne 1 -or (Query 231) -ne 0 -or (Query 238) -ne 12) {
            throw "CAT selector is missing or includes the wrong receivers"
        }
        if ((Query 239) -ne [int]($button -eq 229)) { throw "Wrong selector mode" }
        Click-QueryPoint 234
        if ((Query 230) -ne 1 -or (Query 237) -ne 0) { throw "Empty selection was submitted" }
        Click-QueryPoint 232
        if ((Query 231) -ne 11) { throw "Select all included unsupported CAT" }
        Click-QueryPoint 232
        Click-QueryPoint 233
        if ((Query 231) -ne 1) { throw "Single checkbox did not toggle" }
        Click-QueryPoint 235
        if ((Query 230) -ne 0) { throw "Cancel did not close the selector" }
        Click-QueryPoint $button
        Click-QueryPoint 233
        Click-QueryPoint 234
        if ((Query 230) -ne 1 -or (Query 237) -ne 1) { throw "Preview operation did not start" }
        $deadline = [DateTime]::UtcNow.AddSeconds(8)
        while ((Query 236) -ne 1 -and [DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 50 }
        if ((Query 236) -ne 1 -or (Query 237) -ne 0 -or (Query 158) -ne 0) {
            throw "Preview operation did not finish without a message"
        }
        Click-QueryPoint 235
        if ((Query 230) -ne 0) { throw "Done panel did not close" }
    }
    Wait-ForSpinnerFadeOut "Radio selector"
    $initialWindow = New-Object KotletkaDirect2DInputProbe+RECT
    [KotletkaDirect2DInputProbe]::GetWindowRect($window, [ref]$initialWindow) | Out-Null
    $initialClient = New-Object KotletkaDirect2DInputProbe+RECT
    [KotletkaDirect2DInputProbe]::GetClientRect($window, [ref]$initialClient) | Out-Null
    $clientOrigin = New-Object KotletkaDirect2DInputProbe+POINT
    [KotletkaDirect2DInputProbe]::ClientToScreen($window, [ref]$clientOrigin) | Out-Null
    $style = [uint64][KotletkaDirect2DInputProbe]::GetWindowLongPtr($window, -16).ToInt64()
    $extendedFrame = New-Object KotletkaDirect2DInputProbe+RECT
    $extendedFrameResult = [KotletkaDirect2DInputProbe]::DwmGetExtendedFrameBounds(
        $window, 9, [ref]$extendedFrame, 16)
    $hasCaption = ($style -band 0x00C00000) -eq 0x00C00000
    $isPopup = ($style -band 0x80000000) -ne 0
    $topInset = $clientOrigin.Y - $initialWindow.Top
    $leftInset = $clientOrigin.X - $initialWindow.Left
    if ($hasCaption -or $isPopup -or $topInset -ne 0 -or $leftInset -le 0 -or
        $extendedFrameResult -ne 0 -or $extendedFrame.Top -lt $initialWindow.Top) {
        throw "Native frame/client-titlebar invariant failed: style=0x$($style.ToString('X8')) top=$topInset left=$leftInset extendedTop=$($extendedFrame.Top) windowTop=$($initialWindow.Top)"
    }
    $initialWidth = $initialWindow.Right - $initialWindow.Left
    if ($initialWidth -ne $expectedWidth) {
        throw "Initial HWND width is $initialWidth instead of the Web client width $expectedWidth"
    }
    if ((Query 11) -ne 56000) { throw "Table rows are not fixed at 56 logical pixels" }
    if ((Query 15) -ne 1) { throw "Overlay scrollbar is not available for the preview rows" }
    if ((Query 20) -ne 1) { throw "SEARCHING was incorrectly rendered as a detected tracker" }
    if ((Query 21) -ne 1) { throw "Confirmed radio link was not rendered as connecting" }
    if ((Query 81) -ne 1) { throw "Failed tracker identity was not rendered as ID unread" }
    if ((Query 82) -ne 1) { throw "One device success cleared another device error" }
    if ((Query 83) -ne 1) { throw "An active pairing row is not blocked" }
    if ((Query 84) -ne 1) { throw "Pairing no longer keeps the plain action label" }
    if ((Query 94) -ne 1 -or (Query 95) -ne 1 -or (Query 100) -lt 2) {
        throw "The compositor-style process/thread scheduling policy is inactive"
    }
    if ((Query 113) -ne 1 -or (Query 114) -ne 1 -or (Query 115) -ne 0) {
        throw "The animation clock did not enter MMCSS Games/HIGH: active=$(Query 113) high=$(Query 114) error=$(Query 115)"
    }

    # Only critical backend failures reach the dedicated wrapped notice.  A
    # critical explanation remains visible while controls are unavailable and
    # disappears only after explicit dismissal or authoritative recovery.
    Invoke-TestAction 13 ([IntPtr]::Zero)
    if ((Query 158) -ne 1 -or (Query 162) -ne 0) {
        throw "Persistent backend error notice did not start"
    }
    if ((Query 160) -ne 62000 -or (Query 161) -ne 1) {
        throw "Backend error notice geometry does not contain its wrapped text"
    }
    Click-QueryPoint 159
    if ((Query 158) -ne 0 -or (Query 162) -ne 0) {
        throw "Backend error notice did not close from its dismiss control"
    }
    Invoke-TestAction 13 ([IntPtr]::Zero)
    [KotletkaDirect2DInputProbe]::SendMessage(
        $window, 0x0113, [IntPtr]0x4B04, [IntPtr]::Zero) | Out-Null
    if ((Query 158) -ne 1 -or (Query 162) -ne 0) {
        throw "Critical backend error notice was hidden by an unrelated timer"
    }
    Click-QueryPoint 159

    # Legacy SYNC events still have to preserve the authoritative table model,
    # even though their separate toolbar button has been removed.
    Invoke-TestAction 11 ([IntPtr]1)
    $heldSyncAggregate = Query 183
    Invoke-TestAction 20 ([IntPtr]::Zero)
    if ((Query 183) -ne $heldSyncAggregate) { throw "Intermediate SYNC state leaked through a command" }
    Invoke-TestAction 20 ([IntPtr]1)
    Invoke-TestAction 11 ([IntPtr]::Zero)
    Wait-ForSpinnerFadeOut "State model"

    # A lightweight STARTUP snapshot has no monitor-only SYNC fields. It must
    # not replace an already authoritative LOCK state or expose a third,
    # transient recovery label in the toolbar.
    Invoke-TestAction 20 ([IntPtr]1)
    Invoke-TestAction 25 ([IntPtr]::Zero)
    if ((Query 183) -ne 1 -or (Query 4) -ne 1 -or (Query 188) -ne 2) {
        throw "An incomplete snapshot replaced the authoritative SYNC state"
    }
    Invoke-TestAction 20 ([IntPtr]2)
    if ((Query 188) -ne 1 -or (Query 145) -ne 1) {
        throw "Mixed SYNC state did not use the single enable action"
    }
    Invoke-TestAction 20 ([IntPtr]1)

    # A mutation queued behind another command must capture the state that
    # the predecessor committed, not resurrect the older click-time state.
    Invoke-TestAction 27 ([IntPtr]1)
    if ((Query 183) -ne 0 -or (Query 188) -ne 1) {
        throw "Queued command reused a stale pre-commit presentation baseline"
    }
    Invoke-TestAction 27 ([IntPtr]::Zero)

    # Pairing search uses one absolute-clock spinner. Re-applying the same
    # SEARCHING state must not reset its phase, and the running row action
    # must not capture the pointer or execute a second command.
    Invoke-TestAction 10 ([IntPtr]1)
    if ((Query 146) -ne 1 -or (Query 148) -ne 1 -or
        (Query 149) -ne 1 -or (Query 150) -ne 1) {
        throw "Pairing did not produce a blocked plain-label spinner state"
    }
    $spinnerHeadBefore = Query 147
    Start-Sleep -Milliseconds 100
    Invoke-TestAction 10 ([IntPtr]1)
    $spinnerHeadAfter = Query 147
    if ($spinnerHeadAfter -eq $spinnerHeadBefore) {
        throw "Pairing spinner phase restarted or stopped across a state refresh"
    }
    $pairingButton = Query-Point 151
    Send-NativeMouse 0x0201 1 $pairingButton[0] $pairingButton[1]
    if ((Query 79) -ne 0) {
        throw "A blocked pairing button captured the pointer"
    }
    Send-NativeMouse 0x0202 0 $pairingButton[0] $pairingButton[1]
    if ((Query 148) -ne 1 -or (Query 150) -ne 1) {
        throw "A repeated pairing click changed the running action"
    }
    Invoke-TestAction 10 ([IntPtr]::Zero)
    if ((Query 146) -ne 1 -or (Query 156) -ne 1) {
        throw "Pairing spinner disappeared without its fade-out"
    }
    Wait-ForSpinnerFadeOut "Pairing"

    # PAIR_ALL remains owned by the toolbar button for the complete group
    # search, not merely until the backend acknowledges the command.
    Invoke-TestAction 12 ([IntPtr]1)
    if ((Query 154) -ne 1 -or (Query 155) -ne 1 -or (Query 146) -ne 1) {
        throw "Group pairing did not keep its toolbar button blocked"
    }
    Invoke-TestAction 12 ([IntPtr]::Zero)
    if ((Query 154) -ne 0 -or (Query 155) -ne 0 -or (Query 146) -ne 1 -or
        (Query 156) -ne 1) {
        throw "Group pairing did not release its toolbar button after completion"
    }
    Wait-ForSpinnerFadeOut "Group pairing"

    # Link loss and recovery are one visual transaction. Tracker, RSSI,
    # status, SYNC and the row action remain animated and keep the frame timer
    # alive instead of replacing all values in a single present.
    Invoke-TestAction 14 ([IntPtr]::Zero)
    $disconnectState = @(
        (Query 163), (Query 164), (Query 165),
        (Query 166), (Query 167), (Query 146))
    if ($disconnectState[0] -ne 1 -or $disconnectState[1] -ne 7 -or
        $disconnectState[2] -ne 1 -or $disconnectState[3] -ne 1 -or
        $disconnectState[4] -ne 0 -or $disconnectState[5] -ne 1) {
        throw "Disconnect did not start one blocked live-value transition: $($disconnectState -join ',')"
    }
    Start-Sleep -Milliseconds 70
    if ((Query 163) -ne 1) {
        throw "Disconnect live values disappeared before their fade completed"
    }
    Start-Sleep -Milliseconds 180
    if ((Query 163) -ne 0) {
        throw "Disconnect live-value transition did not settle"
    }
    Wait-ForSpinnerFadeOut "Disconnect"

    Invoke-TestAction 14 ([IntPtr]1)
    $reconnectState = @(
        (Query 163), (Query 164), (Query 165),
        (Query 166), (Query 167), (Query 146))
    if ($reconnectState[0] -ne 1 -or $reconnectState[1] -ne 7 -or
        $reconnectState[2] -ne 1 -or $reconnectState[3] -ne 0 -or
        $reconnectState[4] -ne 7 -or $reconnectState[5] -ne 1) {
        throw "Reconnect did not start one blocked live-value transition: $($reconnectState -join ',')"
    }
    Start-Sleep -Milliseconds 250
    if ((Query 163) -ne 0) {
        throw "Reconnect live-value transition did not settle"
    }
    Wait-ForSpinnerFadeOut "Reconnect"

    # An UNPAIR command owns the old secondary semantic state for the whole
    # spinner. The authoritative disconnected snapshot is allowed to update
    # the model, but cannot turn the busy button blue or replace its label
    # before the command reaches its single final transition.
    Invoke-TestAction 20 ([IntPtr]1)
    Invoke-TestAction 26 ([IntPtr]::Zero)
    if ((Query 183) -ne 1 -or (Query 188) -ne 2) {
        throw "Transient LOCKING incorrectly changed the SYNC toggle to Enable"
    }
    Invoke-TestAction 26 ([IntPtr]1)
    if ((Query 183) -ne 1 -or (Query 188) -ne 2) {
        throw "Transient MEASURE incorrectly changed the SYNC toggle to Enable"
    }
    Invoke-TestAction 16 ([IntPtr]::Zero)
    Start-Sleep -Milliseconds 45
    if ((Query 174) -ne 1 -or (Query 175) -ne 2 -or (Query 176) -ne 0) {
        throw "UNPAIR did not latch the old secondary button semantics"
    }
    Invoke-TestAction 14 ([IntPtr]::Zero)
    Invoke-TestAction 20 ([IntPtr]0)
    if ((Query 166) -ne 1 -or (Query 177) -ne 0 -or
        (Query 175) -ne 2 -or (Query 176) -ne 0 -or
        (Query 183) -ne 1 -or (Query 188) -ne 2) {
        throw "Disconnected snapshot leaked through the running UNPAIR presentation"
    }
    Invoke-TestAction 20 ([IntPtr]1)
    Invoke-TestAction 17 ([IntPtr]::Zero)
    Start-Sleep -Milliseconds 210
    if ((Query 174) -ne 0 -or (Query 156) -ne 0 -or
        (Query 177) -ne 1) {
        throw "UNPAIR added a second busy phase after the final transition"
    }

    # Raw RSSI updates are latest-value telemetry. They must not start seven
    # simultaneous 160-ms crossfades and force the whole table onto its live
    # animation rendering path.
    Invoke-TestAction 14 ([IntPtr]1)
    Start-Sleep -Milliseconds 250
    Invoke-TestAction 18 ([IntPtr]::Zero)
    if ((Query 178) -ne 0) {
        throw "Numeric RSSI changes still start semantic channel animations"
    }

    # LINK -> TRACKER is one appearance transition. Replacing the temporary
    # connecting label with the real LHR id must preserve the original clock.
    Invoke-TestAction 19 ([IntPtr]::Zero)
    if ((Query 179) -ne 1 -or (Query 180) -ne 0) {
        throw "Tracker lifecycle retarget restarted the appearance transition"
    }
    Start-Sleep -Milliseconds 250
    Wait-ForSpinnerFadeOut "Tracker lifecycle retarget"

    Invoke-TestAction 6 ([IntPtr]800)
    $motionTarget = Query 101
    if ((Query 91) -ne 1 -or (Query 93) -ne 1 -or $motionTarget -lt 300) {
        throw "Synthetic IMU motion did not start an interpolated illumination"
    }
    Invoke-TestAction 9 ([IntPtr]500)
    $risingOpacity = Query 92
    if ($risingOpacity -le 0 -or $risingOpacity -ge $motionTarget) {
        throw "An active IMU level was applied as a step instead of an interpolation"
    }
    if ((Query 96) -ne 1 -or (Query 110) -ne 1 -or (Query 111) -ne 1) {
        throw "The UI thread did not enter the high-priority MMCSS animation task: thread=$(Query 96) mmcss=$(Query 110) mmcss-high=$(Query 111) error=$(Query 112)"
    }
    Invoke-TestAction 9 ([IntPtr]1000)
    $motionOpacity = Query 92
    if ((Query 91) -ne 0 -or $motionOpacity -ne $motionTarget) {
        throw "The finite IMU interpolation did not land exactly on target"
    }

    # Zero is an ordinary target and follows the same finite, symmetric
    # interpolation. There is no minimum shelf or exponential tail.
    Invoke-TestAction 6 ([IntPtr]::Zero)
    if ((Query 91) -ne 1 -or (Query 93) -ne 0 -or (Query 101) -ne 0) {
        throw "A zero IMU target did not start the release interpolation"
    }
    Invoke-TestAction 9 ([IntPtr]500)
    $quietOpacity = Query 92
    if ($quietOpacity -le 0 -or $quietOpacity -ge $motionOpacity) {
        throw "Zero IMU target did not decrease through an intermediate frame"
    }
    Invoke-TestAction 9 ([IntPtr]1000)
    if ((Query 91) -ne 0 -or (Query 92) -ne 0) {
        throw "IMU interpolation did not land exactly on transparency"
    }
    if ((Query 96) -ne 0 -or (Query 110) -ne 0 -or (Query 111) -ne 0) {
        throw "The UI/MMCSS priority was not restored after animation"
    }

    [uint32]$borderColor = 0
    $borderResult = [KotletkaDirect2DInputProbe]::DwmGetWindowAttribute(
        $window, 34, [ref]$borderColor, 4)
    $defaultBorderColor = [Convert]::ToUInt32('FFFFFFFF', 16)
    if ($borderResult -eq 0 -and $borderColor -ne $defaultBorderColor) {
        throw ('DWM system border test mode is not active: 0x{0:X8}' -f $borderColor)
    }
    [uint32]$nonClientRendering = 0
    $nonClientResult = [KotletkaDirect2DInputProbe]::DwmGetWindowAttribute(
        $window, 1, [ref]$nonClientRendering, 4)
    if ($nonClientResult -eq 0 -and $nonClientRendering -ne 1) {
        throw "DWM system non-client frame is not being painted"
    }
    $resizeWindow = New-Object KotletkaDirect2DInputProbe+RECT
    [KotletkaDirect2DInputProbe]::GetWindowRect($window, [ref]$resizeWindow) | Out-Null
    $centerX = [int](($resizeWindow.Left + $resizeWindow.Right) / 2)
    $centerY = [int](($resizeWindow.Top + $resizeWindow.Bottom) / 2)
    $resizeHitTests = @(
        @($resizeWindow.Left, $centerY, 10),
        @(($resizeWindow.Right - 1), $centerY, 11),
        @($centerX, $resizeWindow.Top, 12),
        @($resizeWindow.Left, $resizeWindow.Top, 13),
        @(($resizeWindow.Right - 1), $resizeWindow.Top, 14),
        @($centerX, ($resizeWindow.Bottom - 1), 15),
        @($resizeWindow.Left, ($resizeWindow.Bottom - 1), 16),
        @(($resizeWindow.Right - 1), ($resizeWindow.Bottom - 1), 17)
    )
    foreach ($probe in $resizeHitTests) {
        $actualHit = [KotletkaDirect2DInputProbe]::SendMessage(
            $window,
            0x0084,
            [IntPtr]::Zero,
            [KotletkaDirect2DInputProbe]::Point($probe[0], $probe[1])).ToInt64()
        if ($actualHit -ne $probe[2]) {
            throw "Native resize hit-test failed: expected=$($probe[2]) actual=$actualHit"
        }
    }
    $inactiveNc = [KotletkaDirect2DInputProbe]::SendMessage(
        $window, 0x0086, [IntPtr]::Zero, [IntPtr]::Zero).ToInt64()
    $activeNc = [KotletkaDirect2DInputProbe]::SendMessage(
        $window, 0x0086, [IntPtr]1, [IntPtr]::Zero).ToInt64()
    if ($inactiveNc -ne 1 -or $activeNc -ne 1) {
        throw "Custom chrome delegated activation painting to the legacy frame"
    }

    # Resizing changes only the viewport. It must never redistribute its
    # height across the row cards.
    $beforeResize = New-Object KotletkaDirect2DInputProbe+RECT
    [KotletkaDirect2DInputProbe]::GetWindowRect($window, [ref]$beforeResize) | Out-Null
    [KotletkaDirect2DInputProbe]::SetWindowPos(
        $window, [IntPtr]::Zero,
        $beforeResize.Left, $beforeResize.Top,
        $beforeResize.Right - $beforeResize.Left,
        $beforeResize.Bottom - $beforeResize.Top - 73,
        0x0014) | Out-Null
    Start-Sleep -Milliseconds 80
    if ((Query 11) -ne 56000) { throw "Window resize changed the fixed table row height" }
    [KotletkaDirect2DInputProbe]::SetWindowPos(
        $window, [IntPtr]::Zero,
        $beforeResize.Left, $beforeResize.Top,
        $beforeResize.Right - $beforeResize.Left,
        $beforeResize.Bottom - $beforeResize.Top,
        0x0014) | Out-Null
    Start-Sleep -Milliseconds 80

    # Moving the top edge changes Y and height but not the custom caption
    # regions. Re-registering them here was the source of the asymmetric
    # top-resize presentation lag.
    $titleUpdatesBeforeTopResize = Query 27
    [KotletkaDirect2DInputProbe]::SendMessage(
        $window, 0x0231, [IntPtr]::Zero, [IntPtr]::Zero) | Out-Null
    [KotletkaDirect2DInputProbe]::SendMessage(
        $window, 0x0214, [IntPtr]3, [IntPtr]::Zero) | Out-Null
    [KotletkaDirect2DInputProbe]::SetWindowPos(
        $window, [IntPtr]::Zero,
        $beforeResize.Left, $beforeResize.Top + 37,
        $beforeResize.Right - $beforeResize.Left,
        $beforeResize.Bottom - $beforeResize.Top - 37,
        0x0014) | Out-Null
    Start-Sleep -Milliseconds 40
    if ((Query 28) -ne 16000) {
        throw "Top resize detached the table from its 16-DIP bottom margin"
    }
    [KotletkaDirect2DInputProbe]::SetWindowPos(
        $window, [IntPtr]::Zero,
        $beforeResize.Left, $beforeResize.Top,
        $beforeResize.Right - $beforeResize.Left,
        $beforeResize.Bottom - $beforeResize.Top,
        0x0014) | Out-Null
    [KotletkaDirect2DInputProbe]::SendMessage(
        $window, 0x0232, [IntPtr]::Zero, [IntPtr]::Zero) | Out-Null
    Start-Sleep -Milliseconds 40
    if ((Query 27) -ne $titleUpdatesBeforeTopResize) {
        throw "Top resize unnecessarily re-registered custom caption regions"
    }

    # Web parity: pressing an unselected row selects it but does not turn that
    # same gesture into a reorder operation.
    $row0 = Query-Point 40
    $row2 = Query-Point 42
    Send-NativeMouse 0x0201 1 $row0[0] $row0[1]
    Send-NativeMouse 0x0200 1 $row2[0] $row2[1]
    Send-NativeMouse 0x0202 0 $row2[0] $row2[1]
    $unselectedResult = Query 1
    $unselectedDragging = Query 7
    if ($unselectedResult -ne 0 -or $unselectedDragging -ne 0) {
        throw "An unselected row incorrectly started a drag: selected=$unselectedResult dragging=$unselectedDragging"
    }

    # Select the first CAT; role and target popups no longer exist.
    Click-QueryPoint 40
    if ((Query 1) -ne 0) { throw "Row selection failed" }

    # Reorder the already selected receiver through the real Win32 pointer
    # path. The Euclidean 5px threshold and stable window capture are the same
    # rules used by the Web implementation.
    $row0 = Query-Point 40
    # Keep the ordinary reorder away from the 44-DIP edge-autoscroll zone.
    # Edge scrolling has its own dedicated assertion below; combining both
    # gestures made this test depend on how quickly the drag overlay appeared.
    $row2 = Query-Point 42
    Send-NativeMouse 0x0201 1 $row0[0] $row0[1]
    Send-NativeMouse 0x0200 1 ($row0[0] + 6) $row0[1]
    # Aim just past the row midpoint. Query points are returned in logical
    # DIPs and converted back to integer physical coordinates; at 125% the
    # exact midpoint can otherwise round 0.2 DIP above the insertion boundary.
    $row2DropY = $row2[1] + 2
    Send-NativeMouse 0x0200 1 $row2[0] $row2DropY
    if ((Query 12) -ne 1) {
        throw "Row reorder animation did not start: selected=$(Query 1) dragging=$(Query 7) candidate=$(Query 80) capture=$(Query 79) skipped=$(Query 70) row-cache=$(Query 71) regions=$(Query 68)/$(Query 69)"
    }
    if ((Query 18) -ne -1) {
        throw "A row underneath an active drag was highlighted: hovered=$(Query 18) selected=$(Query 1) dragging=$(Query 7) candidate=$(Query 80) capture=$(Query 79)"
    }
    $overlayDeadline = [DateTime]::UtcNow.AddSeconds(1)
    while ((Query 142) -ne 1 -and [DateTime]::UtcNow -lt $overlayDeadline) {
        Start-Sleep -Milliseconds 10
    }
    if ((Query 141) -ne 1 -or (Query 142) -ne 1 -or (Query 143) -ne 0) {
        throw "Hybrid drag overlay did not become active and visible"
    }
    Send-NativeMouse 0x0202 0 $row2[0] $row2DropY
    if ((Query 1) -ne 2) {
        throw "Drag reorder failed: selected=$(Query 1) dragging=$(Query 7) candidate=$(Query 80) capture=$(Query 79) hovered=$(Query 18)"
    }
    if ((Query 7) -ne 0) { throw "Drag capture remained active after release" }

    # Repeat in the opposite direction. This catches asymmetric insertion or
    # FLIP calculations which used to make upward dragging jump while the
    # same movement downward looked correct.
    Start-Sleep -Milliseconds 190
    if ((Query 142) -ne 0) {
        throw "Hybrid drag overlay stayed visible after the reorder settled"
    }
    $row0 = Query-Point 40
    $row2 = Query-Point 42
    Send-NativeMouse 0x0201 1 $row2[0] $row2[1]
    Send-NativeMouse 0x0200 1 ($row2[0] + 6) $row2[1]
    Send-NativeMouse 0x0200 1 $row0[0] ($row0[1] - 20)
    Send-NativeMouse 0x0202 0 $row0[0] ($row0[1] - 20)
    if ((Query 1) -ne 0) { throw "Upward drag reorder is asymmetric" }
    if ((Query 7) -ne 0) { throw "Upward drag left pointer capture active" }
    Start-Sleep -Milliseconds 190
    if ((Query 12) -ne 0 -or (Query 57) -ne 0) {
        throw "Reorder animation did not settle or left a busy frame timer"
    }

    # A delayed UI frame must not consume the entire 165-ms FLIP transition.
    # Otherwise only the affected rows visibly jump to their final slots while
    # the rest of the table remains stationary.
    Invoke-TestAction 2 ([IntPtr]0)
    Invoke-TestAction 3 ([IntPtr]4)
    $offsetBeforeStall = [Math]::Abs((Query 105))
    Invoke-TestAction 8 ([IntPtr]120)
    $offsetAfterStall = [Math]::Abs((Query 105))
    if ($offsetBeforeStall -lt 50000 -or
        $offsetAfterStall -lt 10000 -or
        $offsetAfterStall -ge $offsetBeforeStall) {
        throw "Row FLIP consumed a missed-frame wall-clock gap: before=$offsetBeforeStall after=$offsetAfterStall"
    }
    Invoke-TestAction 3 ([IntPtr]0)
    Invoke-TestAction 4 ([IntPtr]::Zero)
    Start-Sleep -Milliseconds 240
    if ((Query 12) -ne 0) {
        throw "Frame-clamped row animation did not settle"
    }

    # Holding the selected row inside the Web-equivalent 44px edge zone must
    # scroll continuously on the display clock, not jump one row per timer.
    $selectedPoint = Query-Point 40
    $edgePoint = Query-Point 36
    $beforeAutoScroll = Query 16
    Send-NativeMouse 0x0201 1 $selectedPoint[0] $selectedPoint[1]
    Send-NativeMouse 0x0200 1 ($selectedPoint[0] + 6) $selectedPoint[1]
    Send-NativeMouse 0x0200 1 $selectedPoint[0] $edgePoint[1]
    $autoScrollDeadline = [DateTime]::UtcNow.AddSeconds(1)
    do {
        Start-Sleep -Milliseconds 20
        $afterAutoScroll = Query 16
    } while ($afterAutoScroll -le $beforeAutoScroll -and
        [DateTime]::UtcNow -lt $autoScrollDeadline)
    $autoScrollState = "dragging=$(Query 7) candidate=$(Query 80) capture=$(Query 79) selected=$(Query 1) frame=$(Query 57)"
    Send-NativeMouse 0x0202 0 $selectedPoint[0] $edgePoint[1]
    if ($afterAutoScroll -le $beforeAutoScroll) {
        throw "Drag edge autoscroll did not advance the pixel scroll offset: before=$beforeAutoScroll after=$afterAutoScroll $autoScrollState"
    }
    if ((Query 7) -ne 0) { throw "Autoscroll drag capture remained active after release" }



    # A held button looks pressed only while the pointer is over it. Moving
    # off it keeps every row quiet, and releasing there does nothing.
    $heldReset = Query-Point 229
    $heldRow = Query-Point 42
    Send-NativeMouse 0x0201 1 $heldReset[0] $heldReset[1]
    if ((Query 240) -ne 1) { throw "Held button does not look pressed" }
    Send-NativeMouse 0x0200 1 $heldRow[0] $heldRow[1]
    if ((Query 240) -ne 0 -or (Query 18) -ne -1) {
        throw "Sliding off a held button kept it pressed or lit a row: inside=$(Query 240) row=$(Query 18)"
    }
    Send-NativeMouse 0x0200 1 $heldReset[0] $heldReset[1]
    if ((Query 240) -ne 1) { throw "Returning to a held button did not press it again" }
    Send-NativeMouse 0x0200 1 $heldRow[0] $heldRow[1]
    Send-NativeMouse 0x0202 0 $heldRow[0] $heldRow[1]
    if ((Query 230) -ne 0 -or (Query 240) -ne 0) {
        throw "Releasing a button off its bounds activated it"
    }

    # The custom overlay track must map continuously to pixel scrollTop.
    $trackBottom = Query-Point 36
    Send-NativeMouse 0x0201 1 $trackBottom[0] $trackBottom[1]
    Send-NativeMouse 0x0202 0 $trackBottom[0] $trackBottom[1]
    $bottomOffset = Query 16
    if ($bottomOffset -le 0) { throw "Scrollbar track did not change pixel scroll offset" }

    # Drag the thumb upward and verify the offset follows it rather than
    # snapping by whole row indices.
    $thumb = Query-Point 35
    Send-NativeMouse 0x0201 1 $thumb[0] $thumb[1]
    Send-NativeMouse 0x0200 1 $thumb[0] ($thumb[1] - 80)
    Send-NativeMouse 0x0202 0 $thumb[0] ($thumb[1] - 80)
    $draggedOffset = Query 16
    if ($draggedOffset -ge $bottomOffset) { throw "Scrollbar thumb drag did not move continuously upward" }
    # A drag released away from the scrollbar must not leave the thumb lit.
    $thumb = Query-Point 35
    $awayFromThumb = Query-Point 42
    Send-NativeMouse 0x0201 1 $thumb[0] $thumb[1]
    Send-NativeMouse 0x0200 1 $awayFromThumb[0] $thumb[1]
    Send-NativeMouse 0x0202 0 $awayFromThumb[0] $thumb[1]
    if ((Query 14) -eq 13) { throw "Scrollbar thumb stayed lit after its drag ended elsewhere" }

    # Grab beside the thin painted line, in the new transparent outer strip.
    # Pressing there must not be mistaken for a track jump or a row selection.
    $outerGrab = Query-Point 226
    $beforeOuterGrab = Query 16
    $selectionBeforeOuterGrab = Query 1
    Send-NativeMouse 0x0201 1 $outerGrab[0] $outerGrab[1]
    if ((Query 227) -ne 1 -or (Query 16) -ne $beforeOuterGrab -or
        (Query 1) -ne $selectionBeforeOuterGrab -or (Query 7) -ne 0) {
        throw "Expanded scrollbar grab zone jumped the track or selected a row"
    }
    Send-NativeMouse 0x0200 1 $outerGrab[0] ($outerGrab[1] + 32)
    if ((Query 16) -le $beforeOuterGrab) {
        throw "Dragging from the outer scrollbar grab zone did not scroll"
    }
    Send-NativeMouse 0x0202 0 $outerGrab[0] ($outerGrab[1] + 32)
    if ((Query 227) -ne 0 -or (Query 79) -ne 0) {
        throw "Outer scrollbar grab did not release capture"
    }

    # Model stress: snapshots are the only device-state authority. Randomly
    # reorder generations and prove that no stale tracker/SYNC frame can roll
    # the newest accepted state backward.
    Get-Random -SetSeed 42025 | Out-Null
    for ($round = 0; $round -lt 20; $round++) {
        Invoke-TestAction 28 ([IntPtr]::Zero)
        $order = 1..40 | Sort-Object { Get-Random }
        foreach ($generation in $order) {
            $trackerState = ($generation + $round) % 4
            $syncConfigured = (($generation + $round) % 2) -eq 0
            $encoded = $generation -bor ($trackerState -shl 16)
            if ($syncConfigured) { $encoded = $encoded -bor (1 -shl 18) }
            Invoke-TestAction 28 ([IntPtr]$encoded)
        }
        $expectedTracker = (40 + $round) % 4
        $expectedSync = if (((40 + $round) % 2) -eq 0) { 1 } else { 0 }
        if ((Query 189) -ne 40 -or
            (Query 190) -ne $expectedTracker -or
            (Query 191) -ne $expectedSync) {
            throw "Versioned state reducer accepted a stale frame in round $round"
        }

        # A deliberately late older frame carries the opposite values. It
        # must be rejected without touching either authoritative or visible
        # state for even one test message turn.
        $lateTracker = ($expectedTracker + 1) % 4
        $late = 7 -bor ($lateTracker -shl 16)
        if ($expectedSync -eq 0) { $late = $late -bor (1 -shl 18) }
        Invoke-TestAction 28 ([IntPtr]$late)
        if ((Query 189) -ne 40 -or
            (Query 190) -ne $expectedTracker -or
            (Query 191) -ne $expectedSync) {
            throw "Late snapshot rolled presentation state backward in round $round"
        }
    }

    # A backend restart legitimately begins its own generation sequence at 1.
    # Only a new non-empty session token may reset the accepted generation.
    Invoke-TestAction 29 ([IntPtr]1)
    if ((Query 189) -ne 0) {
        throw "A new backend session did not reset snapshot ordering"
    }
    $startupUnknown = 1 -bor (1 -shl 19)
    Invoke-TestAction 28 ([IntPtr]$startupUnknown)
    if ((Query 189) -ne 0 -or
        (Query 190) -ne $expectedTracker -or
        (Query 191) -ne $expectedSync) {
        throw "A new-session STARTUP frame replaced the prior stable presentation"
    }
    $newSessionFrame = 1 -bor (2 -shl 16) -bor (1 -shl 18)
    Invoke-TestAction 28 ([IntPtr]$newSessionFrame)
    if ((Query 189) -ne 1 -or (Query 190) -ne 2 -or (Query 191) -ne 1) {
        throw "Generation 1 was not accepted in a new backend session"
    }
    Invoke-TestAction 30 ([IntPtr]1)
    Invoke-TestAction 29 ([IntPtr]1)
    if ((Query 189) -ne 1 -or (Query 194) -ne 1) {
        throw "A duplicate READY reset the current backend session or pending command"
    }
    Invoke-TestAction 29 ([IntPtr]2)
    if ((Query 189) -ne 0 -or (Query 194) -ne 0) {
        throw "A new backend session retained ordering or pending state"
    }
    Invoke-TestAction 28 ([IntPtr]$newSessionFrame)
    if ((Query 189) -ne 1 -or (Query 190) -ne 2 -or (Query 191) -ne 1) {
        throw "Generation 1 was not accepted after the second backend restart"
    }

    # Pending operations own only presentation. Alternate successful/error
    # terminals while authoritative tracker snapshots continue underneath;
    # neither terminal type may inject or roll back device truth.
    $previousTracker = 2
    for ($generation = 2; $generation -le 101; $generation++) {
        Invoke-TestAction 30 ([IntPtr]1)
        $nextTracker = $generation % 4
        $frame = $generation -bor ($nextTracker -shl 16)
        if (($generation % 2) -eq 0) {
            $frame = $frame -bor (1 -shl 18)
        }
        Invoke-TestAction 28 ([IntPtr]$frame)
        if ((Query 190) -ne $nextTracker -or
            (Query 192) -ne $previousTracker) {
            throw "Pending presentation leaked authoritative state at generation $generation"
        }
        Invoke-TestAction 30 ([IntPtr](2 + ($generation % 2)))
        if ((Query 190) -ne $nextTracker -or
            (Query 192) -ne $nextTracker -or
            (Query 189) -ne $generation) {
            throw "A terminal event changed or failed to release generation $generation"
        }
        # Duplicate/late terminal is a no-op.
        Invoke-TestAction 30 ([IntPtr]2)
        if ((Query 190) -ne $nextTracker -or (Query 189) -ne $generation) {
            throw "A duplicate terminal changed state at generation $generation"
        }
        $previousTracker = $nextTracker
    }

    # A PAIR accepted without a readable commit snapshot remains a pending
    # presentation marker; it must never be written into the device row. The
    # very next authoritative generation resolves and removes that marker.
    Invoke-TestAction 31 ([IntPtr]1)
    if ((Query 193) -ne 1 -or (Query 190) -ne 1) {
        throw "PAIR snapshot wait mutated live tracker state"
    }
    Invoke-TestAction 28 ([IntPtr]102)
    if ((Query 193) -ne 0 -or (Query 189) -ne 102 -or (Query 190) -ne 0) {
        throw "Authoritative snapshot did not resolve PAIR snapshot wait"
    }

    # A receiver which is absent from one complete snapshot is not a new row
    # when it returns. Its hidden ordering slot must also survive a manual
    # reorder of the remaining visible rows.
    Invoke-TestAction 32 ([IntPtr]0)
    if ((Query 198) -ne 123 -or (Query 199) -ne 123) {
        throw "Initial stable row registry did not follow backend order"
    }
    Invoke-TestAction 32 ([IntPtr]1)
    if ((Query 198) -ne 13 -or (Query 199) -ne 123) {
        throw "A missing receiver was removed from the stable row registry"
    }
    Invoke-TestAction 32 ([IntPtr]2)
    if ((Query 198) -ne 31 -or (Query 199) -ne 321 -or (Query 194) -ne 1) {
        throw "Visible reorder did not preserve the hidden receiver slot"
    }
    Invoke-TestAction 32 ([IntPtr]3)
    if ((Query 198) -ne 321 -or (Query 199) -ne 321 -or (Query 194) -ne 1) {
        throw "A stale snapshot replaced a pending local row order"
    }
    Invoke-TestAction 32 ([IntPtr]4)
    if ((Query 198) -ne 321 -or (Query 199) -ne 321 -or (Query 194) -ne 0) {
        throw "The persisted row order did not survive command completion"
    }
    Invoke-TestAction 32 ([IntPtr]5)
    if ((Query 198) -ne 13 -or (Query 199) -ne 13) {
        throw "Startup ordering test was not reset to the visible receivers"
    }
    Invoke-TestAction 32 ([IntPtr]6)
    if ((Query 198) -ne 123 -or (Query 199) -ne 123) {
        throw "A receiver absent at startup was not inserted at its saved backend slot"
    }

    # Caption buttons are ordinary client controls while the rest of the
    # custom bar returns HTCAPTION. Exercise the same client mouse path used
    # by a real pointer; no Windows App SDK non-client bridge exists.
    if ((Query 200) -ne 0 -or (Query 202) -ne 3 -or (Query 214) -ne -1 -or
        (Query 203) -ne 0xF8F8F8 -or
        (Query 204) -ne 0xFFFFFF -or
        (Query 205) -ne 0x181818 -or
        (Query 208) -ne 0x2563EB -or
        (Query 209) -ne 0x404040 -or
        (Query 210) -ne 0xD4D4D4 -or
        (Query 211) -ne 0xECECEC -or
        (Query 212) -ne 0xD4D4D4) {
        throw "Preview did not start in deterministic light theme or theme hit-test is missing"
    }
    $outsideThemePoint = Query-Point 213
    Send-NativeMouse 0x0201 1 $outsideThemePoint[0] $outsideThemePoint[1]
    Send-NativeMouse 0x0202 0 $outsideThemePoint[0] $outsideThemePoint[1]
    if ((Query 200) -ne 0) {
        throw "Theme button still accepts clicks outside its visible circle"
    }
    $themePoint = Query-Point 201
    Send-NativeMouse 0x0201 1 $themePoint[0] $themePoint[1]
    $immediateThemeAnimation = Query 206
    if ($immediateThemeAnimation -le 0 -or $immediateThemeAnimation -ge 1000) {
        throw "Theme animation did not begin on mouse-down"
    }
    Send-NativeMouse 0x0202 0 $themePoint[0] $themePoint[1]
    Start-Sleep -Milliseconds 50
    $forwardThemeAnimation = Query 206
    if ((Query 207) -ne 1 -or
        $forwardThemeAnimation -le 0 -or
        $forwardThemeAnimation -ge 1000) {
        throw "Theme icon did not animate into dark mode"
    }
    # Windows converts the second click inside its double-click interval to
    # WM_LBUTTONDBLCLK because the window class uses CS_DBLCLKS. It is still a
    # real theme press and must reverse the first transition immediately.
    Send-NativeMouse 0x0203 1 $themePoint[0] $themePoint[1]
    Send-NativeMouse 0x0202 0 $themePoint[0] $themePoint[1]
    $reverseThemeStart = Query 206
    if ((Query 207) -ne 1 -or
        $reverseThemeStart -le 0 -or
        $reverseThemeStart -ge 1000) {
        throw "Rapid theme reversal snapped instead of continuing smoothly"
    }
    Start-Sleep -Milliseconds 240
    if ((Query 200) -ne 0 -or (Query 206) -ne 0 -or (Query 207) -ne 0) {
        throw "Reversed theme animation did not settle in light mode"
    }

    # A burst of clicks used to rebuild the complete Direct2D target and
    # visibly pause. Twenty synchronous toggles should now remain cheap and
    # coalesce into one continuing icon animation.
    $rapidThemeWatch = [Diagnostics.Stopwatch]::StartNew()
    foreach ($iteration in 1..20) {
        $pressMessage = if (($iteration % 2) -eq 0) { 0x0203 } else { 0x0201 }
        Send-NativeMouse $pressMessage 1 $themePoint[0] $themePoint[1]
        Send-NativeMouse 0x0202 0 $themePoint[0] $themePoint[1]
    }
    $rapidThemeWatch.Stop()
    if ($rapidThemeWatch.ElapsedMilliseconds -gt 1200) {
        throw "Rapid theme clicks blocked the UI for $($rapidThemeWatch.ElapsedMilliseconds) ms"
    }
    Start-Sleep -Milliseconds 240
    if ((Query 200) -ne 0 -or (Query 206) -ne 0 -or (Query 207) -ne 0) {
        throw "Rapid theme click burst did not settle deterministically"
    }

    # One ordinary full transition still validates the complete dark palette.
    Send-NativeMouse 0x0201 1 $themePoint[0] $themePoint[1]
    Send-NativeMouse 0x0202 0 $themePoint[0] $themePoint[1]
    Start-Sleep -Milliseconds 240
    if ((Query 200) -ne 1 -or
        (Query 206) -ne 1000 -or
        (Query 207) -ne 0 -or
        (Query 203) -ne 0x131313 -or
        (Query 204) -ne 0x1C1C1C -or
        (Query 205) -ne 0xF5F5F5 -or
        (Query 208) -ne 0x2563EB -or
        (Query 209) -ne 0xD4D4D4 -or
        (Query 210) -ne 0x353535 -or
        (Query 211) -ne 0x252525 -or
        (Query 212) -ne 0x2D2D2D) {
        throw "Theme button did not enable the complete dark palette"
    }
    Send-NativeMouse 0x0201 1 $themePoint[0] $themePoint[1]
    Send-NativeMouse 0x0202 0 $themePoint[0] $themePoint[1]
    Start-Sleep -Milliseconds 240
    if ((Query 200) -ne 0 -or
        (Query 206) -ne 0 -or
        (Query 207) -ne 0 -or
        (Query 203) -ne 0xF8F8F8 -or
        (Query 204) -ne 0xFFFFFF -or
        (Query 205) -ne 0x181818 -or
        (Query 208) -ne 0x2563EB -or
        (Query 209) -ne 0x404040 -or
        (Query 210) -ne 0xD4D4D4 -or
        (Query 211) -ne 0xECECEC -or
        (Query 212) -ne 0xD4D4D4) {
        throw "Theme button did not restore the complete light palette"
    }

    # Once every dongle fits, resizing changes Canvas below the last row, not
    # the table height or row height. This uses only the isolated preview data.
    Invoke-TestAction 5 ([IntPtr]2)
    Start-Sleep -Milliseconds 80
    if ((Query 224) -ne (2 * $rowPixels) -or (Query 15) -ne 0 -or (Query 28) -le 16000) {
        throw "Short table must end at its second row without a scrollbar"
    }
    $shortRectangle = New-Object KotletkaDirect2DInputProbe+RECT
    [KotletkaDirect2DInputProbe]::GetWindowRect($window, [ref]$shortRectangle) | Out-Null
    [KotletkaDirect2DInputProbe]::SetWindowPos(
        $window, [IntPtr]::Zero, $shortRectangle.Left, $shortRectangle.Top,
        $shortRectangle.Right - $shortRectangle.Left,
        $shortRectangle.Bottom - $shortRectangle.Top + 120, 0x0014) | Out-Null
    Start-Sleep -Milliseconds 80
    if ((Query 224) -ne (2 * $rowPixels) -or (Query 11) -ne 56000) {
        throw "Growing the window stretched a short table or its cards"
    }

    $captionPoint = Query-Point 62
    if ((Query 170) -ne 1) {
        throw "Maximize caption geometry is not a client control"
    }
    Send-NativeMouse 0x0201 1 $captionPoint[0] $captionPoint[1]
    if ((Query 61) -ne 1) { throw "Maximize caption button does not press" }
    Send-NativeMouse 0x0202 0 $captionPoint[0] $captionPoint[1]
    Start-Sleep -Milliseconds 80
    if ((Query 63) -ne 1) { throw "Maximize caption button did not activate" }

    # Run the single-instance handoff last: its intentional foreground request
    # must not inject asynchronous window-state messages into geometry tests.
    if (-not $SkipSingleInstanceProbe) {
        $instanceMutexCreated = $false
        $instanceMutex = New-Object System.Threading.Mutex(
            $false,
            "Local\KotletkaCoordinator2.SingleInstance",
            [ref]$instanceMutexCreated)
        try {
            if (-not $instanceMutexCreated) {
                throw "A real coordinator already owns the single-instance mutex"
            }
            $secondProcess = Start-Process -FilePath $Executable -PassThru
            if (-not $secondProcess.WaitForExit(3000)) {
                Stop-Process -Id $secondProcess.Id -Force
                throw "A second coordinator instance did not exit"
            }
            if ($secondProcess.ExitCode -ne 0 -or $process.HasExited) {
                throw "Single-instance handoff did not preserve the existing window"
            }
        }
        finally {
            $instanceMutex.Dispose()
        }
    }

    "PASS rows=13 roles=CAT+STOCK rapid-click=responsive hover=isolated theme=circular+crossfade+rapid-reversible caption=geometry-press-maximize reorder=bidirectional+stable-reappear+startup-absent animation=dwm-synchronized-idle row-height=56 scrollbar=pixel-drag top-resize=single-hwnd-flip width=web-client pairing=spinner-blocked pending=isolated sync=model-held state-model=800-shuffled-snapshots+100-terminals+pair-await table=full-height radio-selector=optimize+reset+checkboxes+empty-disabled+preview-no-writes border=system capture=released dpi=$dpi"
}
finally {
    if (-not $process.HasExited) {
        $process.Kill()
        $process.WaitForExit(3000) | Out-Null
    }
    $process.Dispose()
}

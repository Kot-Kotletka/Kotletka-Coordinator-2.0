param(
    [string]$Executable = "",
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot),
    [int]$Cycles = 4,
    [string]$ScreenshotPath = ""
)

$ErrorActionPreference = "Stop"

# System.Drawing capture and the Win32 probe are compiled against the .NET
# Framework reference set.  PowerShell 7 hosts a different implementation
# assembly set, so delegate to the inbox Windows PowerShell host when needed.
if ($PSVersionTable.PSEdition -eq "Core") {
    $windowsPowerShellArguments = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", $PSCommandPath,
        "-Executable", $Executable,
        "-Workspace", $Workspace,
        "-Cycles", $Cycles
    )
    if (-not [string]::IsNullOrWhiteSpace($ScreenshotPath)) {
        $windowsPowerShellArguments += @("-ScreenshotPath", $ScreenshotPath)
    }
    & powershell.exe @windowsPowerShellArguments
    exit $LASTEXITCODE
}

if ([string]::IsNullOrWhiteSpace($Executable)) {
    $Executable = Join-Path $Workspace "build\CoordinatorDirect2D\KotletkaCoordinator2.exe"
}
$Executable = [System.IO.Path]::GetFullPath($Executable)

if (-not (Test-Path -LiteralPath $Executable)) {
    throw "Executable not found: $Executable"
}

Add-Type -AssemblyName System.Drawing
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static class KotletkaIsolatedChromeProbe
{
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct STARTUPINFO
    {
        public int cb;
        public string lpReserved, lpDesktop, lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars;
        public int dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct PROCESS_INFORMATION
    {
        public IntPtr hProcess, hThread;
        public int processId, threadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct POINT { public int X, Y; }

    [StructLayout(LayoutKind.Sequential)]
    public struct RECT { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    public struct MINMAXINFO
    {
        public POINT Reserved, MaxSize, MaxPosition, MinTrackSize, MaxTrackSize;
    }

    public delegate bool EnumProc(IntPtr hwnd, IntPtr parameter);
    public delegate bool EnumChildProc(IntPtr hwnd, IntPtr parameter);
    public delegate bool MonitorEnumProc(
        IntPtr monitor, IntPtr monitorDc, ref RECT rectangle, IntPtr parameter);

    [StructLayout(LayoutKind.Sequential)]
    public struct MONITORINFO
    {
        public int Size;
        public RECT Monitor;
        public RECT Work;
        public int Flags;
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern IntPtr CreateDesktop(
        string name, IntPtr device, IntPtr devMode, int flags,
        uint desiredAccess, IntPtr securityAttributes);

    [DllImport("user32.dll")]
    public static extern bool CloseDesktop(IntPtr desktop);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool CreateProcess(
        string application, StringBuilder commandLine,
        IntPtr processAttributes, IntPtr threadAttributes,
        bool inheritHandles, uint creationFlags, IntPtr environment,
        string currentDirectory, ref STARTUPINFO startup,
        out PROCESS_INFORMATION processInformation);

    [DllImport("user32.dll")]
    public static extern bool EnumDesktopWindows(
        IntPtr desktop, EnumProc callback, IntPtr parameter);

    [DllImport("user32.dll")]
    public static extern bool EnumChildWindows(
        IntPtr parent, EnumChildProc callback, IntPtr parameter);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetClassName(
        IntPtr hwnd, StringBuilder className, int maximumCount);

    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int processId);

    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr hwnd);

    [DllImport("user32.dll")]
    public static extern bool GetWindowRect(IntPtr hwnd, out RECT rectangle);

    [DllImport("user32.dll")]
    public static extern uint GetDpiForWindow(IntPtr hwnd);

    [DllImport("user32.dll")]
    public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr dpiContext);

    [DllImport("user32.dll")]
    public static extern IntPtr GetWindowDpiAwarenessContext(IntPtr hwnd);

    [DllImport("user32.dll")]
    public static extern int GetAwarenessFromDpiAwarenessContext(IntPtr context);

    [DllImport("user32.dll")]
    public static extern IntPtr MonitorFromWindow(IntPtr hwnd, int flags);

    [DllImport("shcore.dll")]
    public static extern int GetScaleFactorForMonitor(IntPtr monitor, out int scaleFactor);

    [DllImport("user32.dll")]
    public static extern bool EnumDisplayMonitors(
        IntPtr deviceContext, IntPtr clipRectangle,
        MonitorEnumProc callback, IntPtr parameter);

    [DllImport("user32.dll")]
    public static extern bool GetMonitorInfo(IntPtr monitor, ref MONITORINFO information);

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hwnd, int command);

    [DllImport("user32.dll")]
    public static extern bool SetWindowPos(
        IntPtr hwnd, IntPtr insertAfter, int x, int y,
        int width, int height, int flags);

    [DllImport("user32.dll")]
    public static extern bool IsZoomed(IntPtr hwnd);

    [DllImport("user32.dll")]
    public static extern bool IsIconic(IntPtr hwnd);

    [DllImport("user32.dll")]
    public static extern bool PrintWindow(IntPtr hwnd, IntPtr targetDc, uint flags);

    [DllImport("user32.dll")]
    public static extern IntPtr SendMessage(
        IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool PostMessage(
        IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("kernel32.dll")]
    public static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);

    [DllImport("kernel32.dll")]
    public static extern bool TerminateProcess(IntPtr process, uint exitCode);

    [DllImport("kernel32.dll")]
    public static extern bool CloseHandle(IntPtr handle);

    private static IntPtr FindMainWindow(IntPtr desktop, int processId)
    {
        IntPtr bestWindow = IntPtr.Zero;
        long bestArea = -1;
        EnumDesktopWindows(desktop, delegate(IntPtr hwnd, IntPtr ignored)
        {
            int owner;
            GetWindowThreadProcessId(hwnd, out owner);
            if (owner != processId || !IsWindowVisible(hwnd)) return true;

            RECT rectangle;
            GetWindowRect(hwnd, out rectangle);
            long area = (long)Math.Max(0, rectangle.Right - rectangle.Left)
                * Math.Max(0, rectangle.Bottom - rectangle.Top);
            if (area > bestArea)
            {
                bestArea = area;
                bestWindow = hwnd;
            }
            return true;
        }, IntPtr.Zero);
        return bestWindow;
    }

    private static string Describe(IntPtr hwnd)
    {
        RECT rectangle;
        GetWindowRect(hwnd, out rectangle);
        uint dpi = GetDpiForWindow(hwnd);
        int awareness = GetAwarenessFromDpiAwarenessContext(
            GetWindowDpiAwarenessContext(hwnd));
        int monitorScale = 0;
        IntPtr monitor = MonitorFromWindow(hwnd, 2);
        if (monitor != IntPtr.Zero)
            GetScaleFactorForMonitor(monitor, out monitorScale);
        int width = rectangle.Right - rectangle.Left;
        int height = rectangle.Bottom - rectangle.Top;
        return string.Format(
            "{0}x{1} dpi={2} awareness={3} monitorScale={4}% logical={5:F1}x{6:F1} maximized={7}",
            width, height, dpi, awareness, monitorScale,
            width * 96.0 / dpi, height * 96.0 / dpi, IsZoomed(hwnd));
    }

    private static string DescribeChildren(IntPtr hwnd)
    {
        List<string> children = new List<string>();
        EnumChildWindows(hwnd, delegate(IntPtr child, IntPtr ignored)
        {
            StringBuilder className = new StringBuilder(256);
            GetClassName(child, className, className.Capacity);
            RECT rectangle;
            GetWindowRect(child, out rectangle);
            children.Add(string.Format(
                "{0}:{1}x{2}@{3},{4}",
                className,
                rectangle.Right - rectangle.Left,
                rectangle.Bottom - rectangle.Top,
                rectangle.Left,
                rectangle.Top));
            return true;
        }, IntPtr.Zero);
        return string.Join(" | ", children.ToArray());
    }

    private static IntPtr FindChildByClass(IntPtr hwnd, string expectedClass)
    {
        IntPtr result = IntPtr.Zero;
        EnumChildWindows(hwnd, delegate(IntPtr child, IntPtr ignored)
        {
            StringBuilder className = new StringBuilder(256);
            GetClassName(child, className, className.Capacity);
            if (className.ToString() == expectedClass)
            {
                result = child;
                return false;
            }
            return true;
        }, IntPtr.Zero);
        return result;
    }

    private static bool ClickWebCaptionButton(IntPtr hwnd, int buttonFromRight)
    {
        IntPtr renderer = FindChildByClass(hwnd, "Chrome_RenderWidgetHostHWND");
        if (renderer == IntPtr.Zero) return false;

        RECT rectangle;
        GetWindowRect(renderer, out rectangle);
        uint dpi = GetDpiForWindow(hwnd);
        int buttonWidth = (int)Math.Round(46 * dpi / 96.0);
        int titleHeight = (int)Math.Round(34 * dpi / 96.0);
        int x = (rectangle.Right - rectangle.Left)
            - buttonWidth * buttonFromRight
            + buttonWidth / 2;
        int y = titleHeight / 2;
        IntPtr point = new IntPtr(((long)(ushort)y << 16) | (ushort)x);
        SendMessage(renderer, 0x0200, IntPtr.Zero, point);
        SendMessage(renderer, 0x0201, new IntPtr(1), point);
        SendMessage(renderer, 0x0202, IntPtr.Zero, point);
        return true;
    }

    private static void ClickHostedCaptionButton(IntPtr hwnd, int regionKind)
    {
        IntPtr regionInBounds = new IntPtr((1 << 16) | (regionKind & 0xffff));
        PostMessage(hwnd, 0x8121, new IntPtr(1), regionInBounds);
        PostMessage(hwnd, 0x8121, new IntPtr(3), regionInBounds);
        PostMessage(hwnd, 0x8121, new IntPtr(4), regionInBounds);
    }

    private static void SetHostedCaptionHover(IntPtr hwnd, int regionKind, bool hovered)
    {
        IntPtr regionState = new IntPtr(
            ((hovered ? 1 : 0) << 16) | (regionKind & 0xffff));
        PostMessage(hwnd, 0x8121, new IntPtr(hovered ? 1 : 2), regionState);
    }

    private static IntPtr PackScreenPoint(int x, int y)
    {
        long packed = ((long)(ushort)y << 16) | (ushort)x;
        return new IntPtr(packed);
    }

    private static long HitTest(IntPtr hwnd, int x, int y)
    {
        return SendMessage(
            hwnd,
            0x0084,
            IntPtr.Zero,
            PackScreenPoint(x, y)).ToInt64();
    }

    private static long FindCaptionHit(IntPtr hwnd, RECT rectangle, int y, long expected)
    {
        int start = Math.Max(rectangle.Left, rectangle.Right - 320);
        for (int x = start; x < rectangle.Right; x++)
        {
            if (HitTest(hwnd, x, y) == expected) return expected;
        }
        return long.MinValue;
    }

    private static string DescribeHitTests(IntPtr hwnd)
    {
        RECT rectangle;
        GetWindowRect(hwnd, out rectangle);
        uint dpi = GetDpiForWindow(hwnd);
        int titleY = rectangle.Top + (int)Math.Round(16 * dpi / 96.0);
        return string.Format(
            "drag={0} left={1} right={2} top={3} bottom={4} min={5} max={6} close={7}",
            HitTest(hwnd, rectangle.Left + (rectangle.Right - rectangle.Left) / 2, titleY),
            HitTest(hwnd, rectangle.Left + 1, rectangle.Top + (rectangle.Bottom - rectangle.Top) / 2),
            HitTest(hwnd, rectangle.Right - 2, rectangle.Top + (rectangle.Bottom - rectangle.Top) / 2),
            HitTest(hwnd, rectangle.Left + (rectangle.Right - rectangle.Left) / 2, rectangle.Top + 1),
            HitTest(hwnd, rectangle.Left + (rectangle.Right - rectangle.Left) / 2, rectangle.Bottom - 2),
            FindCaptionHit(hwnd, rectangle, titleY, 8),
            FindCaptionHit(hwnd, rectangle, titleY, 9),
            FindCaptionHit(hwnd, rectangle, titleY, 20));
    }

    private static string DescribeCaptionHitRegions(IntPtr hwnd)
    {
        RECT rectangle;
        GetWindowRect(hwnd, out rectangle);
        uint dpi = GetDpiForWindow(hwnd);
        int titleY = rectangle.Top + (int)Math.Round(16 * dpi / 96.0);
        int start = Math.Max(rectangle.Left, rectangle.Right - (int)Math.Round(240 * dpi / 96.0));
        List<string> regions = new List<string>();
        long activeCode = long.MinValue;
        int activeStart = start;
        for (int x = start; x < rectangle.Right; x += 2)
        {
            long code = HitTest(hwnd, x, titleY);
            if (code == activeCode) continue;
            if (activeCode != long.MinValue)
                regions.Add(string.Format("{0}:{1}-{2}", activeCode, activeStart - rectangle.Left, x - rectangle.Left - 1));
            activeCode = code;
            activeStart = x;
        }
        if (activeCode != long.MinValue)
            regions.Add(string.Format("{0}:{1}-{2}", activeCode, activeStart - rectangle.Left, rectangle.Right - rectangle.Left - 1));
        return string.Join(" ", regions.ToArray());
    }

    private static string DescribeCaptionTopEdge(IntPtr hwnd)
    {
        RECT rectangle;
        GetWindowRect(hwnd, out rectangle);
        int x = rectangle.Right - 28;
        List<string> rows = new List<string>();
        for (int y = 0; y < 6; y++)
            rows.Add(string.Format("{0}:{1}", y, HitTest(hwnd, x, rectangle.Top + y)));
        return string.Join(" ", rows.ToArray());
    }

    private static List<IntPtr> GetMonitors()
    {
        List<IntPtr> monitors = new List<IntPtr>();
        EnumDisplayMonitors(
            IntPtr.Zero,
            IntPtr.Zero,
            delegate(IntPtr monitor, IntPtr ignoredDc, ref RECT ignoredRect, IntPtr ignored)
            {
                monitors.Add(monitor);
                return true;
            },
            IntPtr.Zero);
        return monitors;
    }

    private static string NumberedScreenshotPath(string originalPath, string suffix)
    {
        if (string.IsNullOrWhiteSpace(originalPath)) return "";
        string directory = System.IO.Path.GetDirectoryName(originalPath);
        string name = System.IO.Path.GetFileNameWithoutExtension(originalPath);
        string extension = System.IO.Path.GetExtension(originalPath);
        return System.IO.Path.Combine(directory, name + suffix + extension);
    }

    private static void Capture(IntPtr hwnd, string outputPath)
    {
        if (string.IsNullOrWhiteSpace(outputPath)) return;
        RECT rectangle;
        GetWindowRect(hwnd, out rectangle);
        int width = rectangle.Right - rectangle.Left;
        int height = rectangle.Bottom - rectangle.Top;
        using (Bitmap bitmap = new Bitmap(width, height, PixelFormat.Format32bppArgb))
        using (Graphics graphics = Graphics.FromImage(bitmap))
        {
            IntPtr dc = graphics.GetHdc();
            try
            {
                if (!PrintWindow(hwnd, dc, 2))
                    throw new InvalidOperationException("PrintWindow failed");
            }
            finally
            {
                graphics.ReleaseHdc(dc);
            }
            string directory = System.IO.Path.GetDirectoryName(outputPath);
            if (!string.IsNullOrEmpty(directory))
                System.IO.Directory.CreateDirectory(directory);
            bitmap.Save(outputPath, ImageFormat.Png);
        }
    }

    public static string[] Run(
        string executable, string workspace, int cycles, string screenshotPath)
    {
        // Prevent coordinate virtualization in this PowerShell-hosted probe.
        // Every size below is measured in physical pixels.
        SetThreadDpiAwarenessContext(new IntPtr(-4));
        string desktopName = "KotletkaChromeTest_" + Guid.NewGuid().ToString("N");
        IntPtr desktop = CreateDesktop(
            desktopName, IntPtr.Zero, IntPtr.Zero, 0, 0x10000000, IntPtr.Zero);
        if (desktop == IntPtr.Zero)
            throw new InvalidOperationException("CreateDesktop failed: " + Marshal.GetLastWin32Error());

        STARTUPINFO startup = new STARTUPINFO();
        startup.cb = Marshal.SizeOf(typeof(STARTUPINFO));
        startup.lpDesktop = desktopName;
        PROCESS_INFORMATION process;
        StringBuilder command = new StringBuilder(
            "\"" + executable + "\" \"" + workspace
            + "\" --isolated-test-profile --preview");
        if (!CreateProcess(
            null, command, IntPtr.Zero, IntPtr.Zero, false, 0, IntPtr.Zero,
            System.IO.Path.GetDirectoryName(executable), ref startup, out process))
        {
            int error = Marshal.GetLastWin32Error();
            CloseDesktop(desktop);
            throw new InvalidOperationException("CreateProcess failed: " + error);
        }

        List<string> results = new List<string>();
        try
        {
            IntPtr hwnd = IntPtr.Zero;
            for (int attempt = 0; attempt < 80 && hwnd == IntPtr.Zero; attempt++)
            {
                Thread.Sleep(100);
                hwnd = FindMainWindow(desktop, process.processId);
            }
            if (hwnd == IntPtr.Zero)
                throw new InvalidOperationException("Coordinator window was not created");

            Thread.Sleep(2000);
            hwnd = FindMainWindow(desktop, process.processId);
            results.Add("START   " + Describe(hwnd));
            results.Add("HITTEST " + DescribeHitTests(hwnd));
            results.Add("CHILDREN " + DescribeChildren(hwnd));
            results.Add("CAPTION " + DescribeCaptionHitRegions(hwnd));
            results.Add("CAPTION TOP " + DescribeCaptionTopEdge(hwnd));

            IntPtr minMaxBuffer = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(MINMAXINFO)));
            try
            {
                Marshal.StructureToPtr(new MINMAXINFO(), minMaxBuffer, false);
                SendMessage(hwnd, 0x0024, IntPtr.Zero, minMaxBuffer);
                MINMAXINFO limits = (MINMAXINFO)Marshal.PtrToStructure(
                    minMaxBuffer, typeof(MINMAXINFO));
                uint dpi = GetDpiForWindow(hwnd);
                results.Add(string.Format(
                    "MINIMUM physical={0}x{1} logical={2:F1}x{3:F1}",
                    limits.MinTrackSize.X, limits.MinTrackSize.Y,
                    limits.MinTrackSize.X * 96.0 / dpi,
                    limits.MinTrackSize.Y * 96.0 / dpi));
            }
            finally
            {
                Marshal.FreeHGlobal(minMaxBuffer);
            }

            RECT captureBounds;
            GetWindowRect(hwnd, out captureBounds);
            int captureWidth = captureBounds.Right - captureBounds.Left;
            int captureHeight = captureBounds.Bottom - captureBounds.Top;
            SetWindowPos(hwnd, IntPtr.Zero, 0, 0, captureWidth + 1, captureHeight, 0x0016);
            Thread.Sleep(120);
            SetWindowPos(hwnd, IntPtr.Zero, 0, 0, captureWidth, captureHeight, 0x0016);
            Thread.Sleep(700);
            Capture(hwnd, screenshotPath);

            // WM_NCACTIVATE is the native-frame activation path used by
            // Chromium. SendMessage does not return until the host has
            // completed its synchronous one-pixel redraw.
            SendMessage(hwnd, 0x0086, IntPtr.Zero, IntPtr.Zero); // inactive
            Capture(hwnd, NumberedScreenshotPath(screenshotPath, ".inactive"));
            SendMessage(hwnd, 0x0086, new IntPtr(1), IntPtr.Zero); // active
            Capture(hwnd, NumberedScreenshotPath(screenshotPath, ".reactivated"));
            results.Add("ACTIVATE WM_NCACTIVATE synchronous repaint completed");
            SetHostedCaptionHover(hwnd, 1, true);
            Thread.Sleep(180);
            Capture(hwnd, NumberedScreenshotPath(screenshotPath, ".hover-max"));
            SetHostedCaptionHover(hwnd, 1, false);
            Thread.Sleep(80);

            bool maximizeClickSent = ClickWebCaptionButton(hwnd, 2);
            Thread.Sleep(500);
            results.Add(string.Format(
                "WEB MAX clickSent={0} maximized={1}",
                maximizeClickSent,
                IsZoomed(hwnd)));
            ShowWindow(hwnd, 9);
            Thread.Sleep(250);
            ClickHostedCaptionButton(hwnd, 1);
            Thread.Sleep(500);
            results.Add("HOSTED MAX maximized=" + IsZoomed(hwnd));
            ShowWindow(hwnd, 9);
            Thread.Sleep(250);
            ClickHostedCaptionButton(hwnd, 2);
            Thread.Sleep(500);
            results.Add("HOSTED MIN iconic=" + IsIconic(hwnd));
            ShowWindow(hwnd, 9);
            Thread.Sleep(250);

            RECT homeBounds;
            GetWindowRect(hwnd, out homeBounds);
            IntPtr homeMonitor = MonitorFromWindow(hwnd, 2);
            int homeScale = 0;
            GetScaleFactorForMonitor(homeMonitor, out homeScale);
            int monitorIndex = 0;
            foreach (IntPtr monitor in GetMonitors())
            {
                int targetScale = 0;
                GetScaleFactorForMonitor(monitor, out targetScale);
                if (monitor == homeMonitor || targetScale == homeScale) continue;

                MONITORINFO monitorInfo = new MONITORINFO();
                monitorInfo.Size = Marshal.SizeOf(typeof(MONITORINFO));
                if (!GetMonitorInfo(monitor, ref monitorInfo)) continue;

                monitorIndex++;
                SetWindowPos(
                    hwnd, IntPtr.Zero,
                    monitorInfo.Work.Left + 40,
                    monitorInfo.Work.Top + 40,
                    0, 0, 0x0015);
                Thread.Sleep(650);
                results.Add("MOVE " + monitorIndex + "  " + Describe(hwnd));
                Capture(
                    hwnd,
                    NumberedScreenshotPath(screenshotPath, ".move" + monitorIndex));

                SetWindowPos(
                    hwnd, IntPtr.Zero,
                    homeBounds.Left,
                    homeBounds.Top,
                    0, 0, 0x0015);
                Thread.Sleep(650);
                results.Add("BACK " + monitorIndex + "  " + Describe(hwnd));
            }

            uint customDpi = GetDpiForWindow(hwnd);
            int customWidth = (int)Math.Round(1188 * customDpi / 96.0);
            int customHeight = (int)Math.Round(640 * customDpi / 96.0);
            SetWindowPos(
                hwnd, IntPtr.Zero, 0, 0,
                customWidth, customHeight, 0x0016);
            Thread.Sleep(250);
            RECT initial;
            GetWindowRect(hwnd, out initial);
            int initialWidth = initial.Right - initial.Left;
            int initialHeight = initial.Bottom - initial.Top;
            results.Add("CUSTOM  " + Describe(hwnd));

            int customMonitorIndex = 0;
            foreach (IntPtr monitor in GetMonitors())
            {
                int targetScale = 0;
                GetScaleFactorForMonitor(monitor, out targetScale);
                if (monitor == homeMonitor || targetScale == homeScale) continue;

                MONITORINFO monitorInfo = new MONITORINFO();
                monitorInfo.Size = Marshal.SizeOf(typeof(MONITORINFO));
                if (!GetMonitorInfo(monitor, ref monitorInfo)) continue;

                customMonitorIndex++;
                SetWindowPos(
                    hwnd, IntPtr.Zero,
                    monitorInfo.Work.Left + 40,
                    monitorInfo.Work.Top + 40,
                    0, 0, 0x0015);
                Thread.Sleep(650);
                results.Add("CUSTOM MOVE " + customMonitorIndex + "  " + Describe(hwnd));

                SetWindowPos(
                    hwnd, IntPtr.Zero,
                    homeBounds.Left,
                    homeBounds.Top,
                    0, 0, 0x0015);
                Thread.Sleep(650);
                results.Add("CUSTOM BACK " + customMonitorIndex + "  " + Describe(hwnd));
            }

            for (int cycle = 1; cycle <= cycles; cycle++)
            {
                ShowWindow(hwnd, 3);
                Thread.Sleep(250);
                results.Add("MAX " + cycle + "   " + Describe(hwnd));
                if (cycle == 1)
                    Capture(hwnd, NumberedScreenshotPath(screenshotPath, ".max"));
                ShowWindow(hwnd, 9);
                Thread.Sleep(250);
                RECT restored;
                GetWindowRect(hwnd, out restored);
                int width = restored.Right - restored.Left;
                int height = restored.Bottom - restored.Top;
                results.Add(string.Format(
                    "RESTORE {0} {1} delta={2}x{3}",
                    cycle, Describe(hwnd), width - initialWidth, height - initialHeight));
            }

            ClickHostedCaptionButton(hwnd, 0);
            uint closeWait = WaitForSingleObject(process.hProcess, 1000);
            results.Add("HOSTED CLOSE exited=" + (closeWait == 0));
            if (closeWait == 0x00000102)
                PostMessage(hwnd, 0x0010, IntPtr.Zero, IntPtr.Zero);
            if (WaitForSingleObject(process.hProcess, 3000) == 0x00000102)
                TerminateProcess(process.hProcess, 1);
        }
        finally
        {
            CloseHandle(process.hThread);
            CloseHandle(process.hProcess);
            CloseDesktop(desktop);
        }
        return results.ToArray();
    }
}
'@

if (-not [string]::IsNullOrWhiteSpace($ScreenshotPath)) {
    $ScreenshotPath = [System.IO.Path]::GetFullPath($ScreenshotPath)
}
[KotletkaIsolatedChromeProbe]::Run(
    $Executable,
    $Workspace,
    $Cycles,
    $ScreenshotPath
)

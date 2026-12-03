param(
    [string]$Executable = "",
    [string]$Workspace = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($Executable)) {
    $Executable = Join-Path $Workspace "build\CoordinatorDirect2D\KotletkaCoordinator2.exe"
}
$Executable = [System.IO.Path]::GetFullPath($Executable)
if (-not (Test-Path -LiteralPath $Executable)) {
    throw "Executable not found: $Executable"
}

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class KotletkaDirect2DLiveProbe
{
    [DllImport("user32.dll")]
    public static extern IntPtr SendMessage(IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool PostMessage(IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hwnd, int command);

    [DllImport("user32.dll")]
    public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);

    [DllImport("user32.dll")]
    public static extern uint GetDpiForWindow(IntPtr hwnd);

    public static IntPtr Point(int x, int y)
    {
        return new IntPtr((y << 16) | (x & 0xffff));
    }
}
'@

[void][KotletkaDirect2DLiveProbe]::SetThreadDpiAwarenessContext([IntPtr](-4))

$process = Start-Process -FilePath $Executable -ArgumentList "--test-hooks" -PassThru -WindowStyle Minimized
try {
    $deadline = [DateTime]::UtcNow.AddSeconds(12)
    do {
        Start-Sleep -Milliseconds 50
        $process.Refresh()
        $window = $process.MainWindowHandle
    } while ($window -eq [IntPtr]::Zero -and [DateTime]::UtcNow -lt $deadline)
    if ($window -eq [IntPtr]::Zero) { throw "Coordinator window was not created" }

    [KotletkaDirect2DLiveProbe]::ShowWindow($window, 9) | Out-Null
    $scale = [KotletkaDirect2DLiveProbe]::GetDpiForWindow($window) / 96.0
    $wmAppQuery = 0x8221
    function Query([int]$kind) {
        return [KotletkaDirect2DLiveProbe]::SendMessage(
            $window, $wmAppQuery, [IntPtr]$kind, [IntPtr]::Zero).ToInt64()
    }
    function Query-Point([int]$kind) {
        $packed = Query $kind
        if ($packed -eq 0) { throw "UI test point $kind is unavailable" }
        return @(
            [int]($packed -band 0xffff),
            [int](($packed -shr 16) -band 0xffff))
    }

    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    do {
        Start-Sleep -Milliseconds 100
        $ready = Query 8
        $generation = Query 10
        $rows = Query 2
    } while (($ready -ne 1 -or $generation -lt 1 -or $rows -lt 1) -and [DateTime]::UtcNow -lt $deadline)
    if ($ready -ne 1 -or $generation -lt 1 -or $rows -lt 1) {
        throw "Live backend did not publish a snapshot: ready=$ready generation=$generation rows=$rows"
    }

    # Open a role list on an editable row, then leave it untouched for longer
    # than one monitor period. A background snapshot must not close it.
    $wmMouseMove = 0x0200
    $wmLeftDown = 0x0201
    $wmLeftUp = 0x0202
    function Click-Logical([int]$x, [int]$y) {
        $point = [KotletkaDirect2DLiveProbe]::Point(
            [int][Math]::Round($x * $scale),
            [int][Math]::Round($y * $scale))
        [KotletkaDirect2DLiveProbe]::SendMessage($window, $wmMouseMove, [IntPtr]::Zero, $point) | Out-Null
        [KotletkaDirect2DLiveProbe]::SendMessage($window, $wmLeftDown, [IntPtr]1, $point) | Out-Null
        [KotletkaDirect2DLiveProbe]::SendMessage($window, $wmLeftUp, [IntPtr]::Zero, $point) | Out-Null
    }

    $menuOpened = $false
    $selectedCatRow = -1
    $visibleRows = [Math]::Min([int]$rows, 7)
    for ($index = 0; $index -lt $visibleRows; $index++) {
        Click-Logical 100 (186 + 56 * $index)
        if ((Query 3) -ne 0) { continue }
        Click-Logical 108 647
        if ((Query 6) -eq 1) {
            $menuOpened = $true
            $selectedCatRow = $index
            break
        }
    }
    if (-not $menuOpened) { throw "No editable live dongle opened the role list" }
    $before = Query 10
    $deadline = [DateTime]::UtcNow.AddSeconds(8)
    do {
        Start-Sleep -Milliseconds 100
        $after = Query 10
    } while ($after -le $before -and [DateTime]::UtcNow -lt $deadline)
    if ($after -le $before) { throw "Live monitor did not advance during menu test" }
    if ((Query 6) -ne 1) { throw "Background snapshot closed the role list" }
    if ((Query 9) -ne 0) { throw "Live backend reported an error" }

    # Choose DOG without applying it, then let another monitor snapshot arrive.
    # The popup closes after the choice, but the draft must remain until the
    # user selects another dongle.
    $dogItem = Query-Point 34
    Click-Logical $dogItem[0] $dogItem[1]
    if ((Query 22) -ne 1) { throw "Live DOG selection did not update the draft role" }
    $draftGeneration = Query 10
    $deadline = [DateTime]::UtcNow.AddSeconds(8)
    do {
        Start-Sleep -Milliseconds 100
        $afterDraft = Query 10
    } while ($afterDraft -le $draftGeneration -and [DateTime]::UtcNow -lt $deadline)
    if ($afterDraft -le $draftGeneration) {
        throw "Live monitor did not advance during draft-role test"
    }
    if ((Query 22) -ne 1) {
        throw "Background snapshot discarded the closed-menu draft role"
    }
    $otherRow = if ($selectedCatRow -eq 0) { 1 } else { 0 }
    Click-Logical 100 (186 + 56 * $otherRow)
    Click-Logical 100 (186 + 56 * $selectedCatRow)
    if ((Query 22) -ne (Query 3)) {
        throw "Returning to a dongle did not restore its actual role"
    }

    # Reordering owns the visual table until its pointer transaction ends.
    # Background monitor snapshots must be coalesced rather than applied in
    # the middle of the FLIP animation, then the newest snapshot must appear
    # immediately after release.
    $wmTestPointer = 0x8225
    $generationBeforeDrag = Query 10
    $deferralsBeforeDrag = Query 88
    [KotletkaDirect2DLiveProbe]::SendMessage(
        $window, $wmTestPointer, [IntPtr]2, [IntPtr]0) | Out-Null
    if ((Query 90) -ne 1) { throw "Drag performance probe did not start" }
    $deadline = [DateTime]::UtcNow.AddSeconds(6)
    do {
        Start-Sleep -Milliseconds 50
        $generationDuringDrag = Query 10
        $hasDeferredSnapshot = Query 86
    } while ($hasDeferredSnapshot -ne 1 -and [DateTime]::UtcNow -lt $deadline)
    if ($hasDeferredSnapshot -ne 1) {
        throw "Live monitor snapshot was not deferred during row drag"
    }
    if ($generationDuringDrag -ne $generationBeforeDrag) {
        throw "Backend generation changed inside row drag: $generationBeforeDrag->$generationDuringDrag"
    }
    if ((Query 88) -le $deferralsBeforeDrag) {
        throw "Deferred backend snapshot counter did not advance"
    }
    [KotletkaDirect2DLiveProbe]::SendMessage(
        $window, $wmTestPointer, [IntPtr]4, [IntPtr]0) | Out-Null
    $deadline = [DateTime]::UtcNow.AddSeconds(2)
    do {
        Start-Sleep -Milliseconds 25
        $generationAfterDrag = Query 10
        $hasDeferredSnapshot = Query 86
    } while (($hasDeferredSnapshot -ne 0 -or $generationAfterDrag -le $generationBeforeDrag) `
        -and [DateTime]::UtcNow -lt $deadline)
    if ($hasDeferredSnapshot -ne 0 -or $generationAfterDrag -le $generationBeforeDrag) {
        throw "Deferred monitor snapshot was not applied after release"
    }
    if ((Query 90) -ne 0) { throw "Drag performance probe did not stop" }

    [KotletkaDirect2DLiveProbe]::PostMessage($window, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero) | Out-Null
    if (-not $process.WaitForExit(8000)) { throw "Coordinator did not close cleanly" }
    if ($process.ExitCode -ne 0) { throw "Coordinator exit code: $($process.ExitCode)" }
    $logDirectory = Join-Path $env:LOCALAPPDATA "Kotletka Coordinator 2.0\logs"
    $nativeLog = Get-ChildItem -LiteralPath $logDirectory `
        -Filter "native_ui_*_$($process.Id).jsonl" |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if (-not $nativeLog) { throw "Native UI audit log was not created" }
    $records = @(Get-Content -LiteralPath $nativeLog.FullName | ForEach-Object {
        $_ | ConvertFrom-Json
    })
    foreach ($requiredEvent in @(
        "session.start",
        "backend.snapshot.applied",
        "ui.pointer.down",
        "ui.pointer.up",
        "ui.control.activate",
        "ui.row_drag.performance",
        "backend.live_updates.resumed",
        "session.end"
    )) {
        if (-not ($records.event -contains $requiredEvent)) {
            throw "Native UI audit missed event: $requiredEvent"
        }
    }
    $sessionEnd = $records | Where-Object event -eq "session.end" | Select-Object -Last 1
    if ([int64]$sessionEnd.dropped_events -ne 0) {
        throw "Native UI audit dropped $($sessionEnd.dropped_events) event(s)"
    }
    "PASS live backend rows=$rows generations=$before->$after->$generationAfterDrag menu=preserved drag-snapshots=deferred audit=$($records.Count) exit=0"
}
finally {
    if (-not $process.HasExited) {
        $process.Kill()
        $process.WaitForExit(3000) | Out-Null
    }
    $process.Dispose()
}

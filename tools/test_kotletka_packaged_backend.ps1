param(
    [Parameter(Mandatory = $true)]
    [string]$BackendExecutable,
    [Parameter(Mandatory = $true)]
    [int]$ExpectedProtocolVersion,
    [Parameter(Mandatory = $true)]
    [string]$ExpectedBuild,
    [Parameter(Mandatory = $true)]
    [uint32]$ExpectedFirmwareAbi,
    [int]$ReadyTimeoutMilliseconds = 10000,
    [int]$ExitTimeoutMilliseconds = 5000
)

$ErrorActionPreference = "Stop"
$BackendExecutable = [System.IO.Path]::GetFullPath($BackendExecutable)
if (-not (Test-Path -LiteralPath $BackendExecutable -PathType Leaf)) {
    throw "Packaged backend executable is missing: $BackendExecutable"
}

function Read-LineWithTimeout(
    [System.IO.StreamReader]$Reader,
    [int]$TimeoutMilliseconds
) {
    $task = $Reader.ReadLineAsync()
    if (-not $task.Wait($TimeoutMilliseconds)) {
        throw "Packaged backend protocol read timed out after $TimeoutMilliseconds ms"
    }
    return $task.GetAwaiter().GetResult()
}

function Decode-ProtocolField([string]$Field) {
    try {
        return [Uri]::UnescapeDataString($Field)
    } catch {
        throw "Packaged backend emitted an invalid percent-encoded READY field"
    }
}

$startInfo = [System.Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = $BackendExecutable
$startInfo.Arguments = "--kotletka-coordinator-child"
$startInfo.WorkingDirectory = Split-Path -Parent $BackendExecutable
$startInfo.UseShellExecute = $false
$startInfo.CreateNoWindow = $true
$startInfo.RedirectStandardInput = $true
$startInfo.RedirectStandardOutput = $true
$startInfo.RedirectStandardError = $true
$process = [System.Diagnostics.Process]::new()
$process.StartInfo = $startInfo
$sawReady = $false
$sawStopBegin = $false
$sawStopOk = $false
$stderrTask = $null
$started = $false

try {
    Write-Verbose "Starting packaged backend: $BackendExecutable"
    if (-not $process.Start()) {
        throw "Packaged backend process did not start"
    }
    $started = $true
    Write-Verbose "Packaged backend started with PID $($process.Id)"
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $ready = Read-LineWithTimeout `
        -Reader $process.StandardOutput `
        -TimeoutMilliseconds $ReadyTimeoutMilliseconds
    if ($null -eq $ready) {
        throw "Packaged backend did not emit READY first: '$ready'"
    }
    $readyFields = @(
        $ready.Split("`t") |
            ForEach-Object { Decode-ProtocolField $_ }
    )
    if ($readyFields.Count -ne 5 -or $readyFields[0] -ne "READY") {
        throw "Packaged backend emitted a malformed READY record: '$ready'"
    }
    [int]$actualProtocol = 0
    if (-not [int]::TryParse($readyFields[1], [ref]$actualProtocol) -or
        $actualProtocol -ne $ExpectedProtocolVersion) {
        throw "Packaged backend protocol '$($readyFields[1])' disagrees with expected '$ExpectedProtocolVersion'"
    }
    if ($readyFields[2] -ne $ExpectedBuild) {
        throw "Packaged backend build '$($readyFields[2])' disagrees with expected '$ExpectedBuild'"
    }
    [uint32]$actualAbi = 0
    if (-not [uint32]::TryParse($readyFields[3], [ref]$actualAbi) -or
        $actualAbi -ne $ExpectedFirmwareAbi) {
        throw "Packaged backend firmware ABI '$($readyFields[3])' disagrees with expected '$ExpectedFirmwareAbi'"
    }
    if ($readyFields[4] -notmatch '^[0-9a-fA-F]{32}$') {
        throw "Packaged backend READY session id is not a UUID-sized token"
    }
    $sawReady = $true
    Write-Verbose (
        "Packaged backend emitted compatible READY: protocol={0} build={1} abi={2} session={3}" -f
        $actualProtocol, $readyFields[2], $actualAbi, $readyFields[4]
    )

    # Protocol fields are percent encoded.  The leading @ marks a request ID.
    # Windows PowerShell 5.1's StreamWriter eagerly adds a UTF-8 BOM.  End that
    # transport-only prefix as an empty first record; protocol v3 strips the
    # BOM and ignores the record before reading the real STOP command.
    $stopBytes = [System.Text.Encoding]::UTF8.GetBytes(
        "`nSTOP`t%40release-smoke`n"
    )
    $process.StandardInput.BaseStream.Write($stopBytes, 0, $stopBytes.Length)
    $process.StandardInput.BaseStream.Flush()
    Write-Verbose "STOP request sent"

    $deadline = [Environment]::TickCount64 + $ReadyTimeoutMilliseconds
    $records = 0
    while (-not $sawStopOk) {
        $remaining = [int][Math]::Max(
            1,
            $deadline - [Environment]::TickCount64
        )
        $line = Read-LineWithTimeout `
            -Reader $process.StandardOutput `
            -TimeoutMilliseconds $remaining
        if ($null -eq $line) {
            throw "Packaged backend closed stdout before STOP completed"
        }
        $records += 1
        if ($records -le 5 -or $line.StartsWith("ERROR`t")) {
            Write-Verbose "Protocol record $records after STOP: $line"
        }
        if ($records -gt 4096) {
            throw "Packaged backend emitted an unbounded startup stream"
        }
        if ($line.StartsWith("FATAL`t")) {
            throw "Packaged backend emitted FATAL: $line"
        }
        if ($line.StartsWith("ERROR`t")) {
            throw "Packaged backend rejected the STOP smoke command: $line"
        }
        if ($line -eq "BEGIN`tSTOP`trelease-smoke") {
            $sawStopBegin = $true
        }
        if ($line.StartsWith("OK`tSTOP`trelease-smoke`t")) {
            $sawStopOk = $true
        }
    }
    Write-Verbose "STOP lifecycle completed"

    $process.StandardInput.Close()
    Write-Verbose "Waiting for packaged backend exit"
    if (-not $process.WaitForExit($ExitTimeoutMilliseconds)) {
        throw "Packaged backend did not exit after STOP"
    }
    if ($process.ExitCode -ne 0) {
        throw "Packaged backend exited with code $($process.ExitCode)"
    }
    if (-not $sawStopBegin -or -not $sawStopOk) {
        throw "Packaged backend STOP lifecycle was incomplete"
    }
    if ($stderrTask -ne $null) {
        if (-not $stderrTask.Wait($ExitTimeoutMilliseconds)) {
            throw "Packaged backend kept stderr open after process exit"
        }
        $stderr = $stderrTask.GetAwaiter().GetResult().Trim()
        if ($stderr) {
            throw "Packaged backend wrote to stderr: $stderr"
        }
    }
} finally {
    if ($started -and -not $process.HasExited) {
        # The release backend is deliberately PyInstaller --onedir and one
        # process. PowerShell 5.1 lacks Process.Kill(true), so terminate only
        # the exact smoke-test PID and retain a bounded wait.
        Write-Verbose "Stopping packaged backend PID $($process.Id)"
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
        $process.WaitForExit($ExitTimeoutMilliseconds) | Out-Null
    }
    $process.Dispose()
}

Write-Output "PASS packaged-backend ready=$sawReady stop=$sawStopOk"

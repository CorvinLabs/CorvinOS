#Requires -Version 5.1
<#
.SYNOPSIS
    CorvinOS installer for Windows.

.DESCRIPTION
    Bootstraps uv (which brings its own Python), a local Node.js runtime, and
    installs the corvinos package. Mirrors install.sh (Linux/macOS) semantics.
    Installs ONLY from a local CorvinOS checkout -- there is no download mode:
      * -Editable PATH -> install from that checkout, or
      * this script sits in a CorvinOS checkout (.corvin_repo) -> install from it.
    Anything else stops with the clone instructions:
      git clone https://github.com/CorvinLabs/CorvinOS.git
      cd CorvinOS
      .\install.ps1
    Runs directly in an already-open PowerShell session -- no
    "powershell -ExecutionPolicy Bypass -File" wrapper needed. If PowerShell
    refuses with "running scripts is disabled on this system", your execution
    policy blocks local scripts; allow it once (`Set-ExecutionPolicy -Scope
    CurrentUser RemoteSigned`) or just for this window (`Set-ExecutionPolicy
    -Scope Process Bypass -Force`), then re-run `.\install.ps1`. Re-running is
    safe (non-persistent VDI).

    ASCII-ONLY BY CONTRACT. Windows PowerShell 5.1 decodes a BOM-less script as
    ANSI (cp1252), where the UTF-8 bytes of characters like U+2713 and U+2551
    decode to cp1252 smart quotes -- which PowerShell honours as string
    delimiters. That unbalances every following string and the script dies with
    a parse error before line 1 runs. Do not add non-ASCII characters here.
    Enforced by .github/workflows/install-test.yml.

.PARAMETER Editable
    Install from this local clone instead of the checkout the script sits in.

.PARAMETER DryRun
    Report every action without changing anything.

.PARAMETER NoClaudeCode
    Skip the Claude Code detection step.

.PARAMETER Lan
    Print the firewall command needed to reach the console from the LAN.

.PARAMETER Provision
    Additionally run 'corvin-install --yes' (voice/STT/TTS + services). Off by
    default because it downloads models and can take several minutes.

.PARAMETER NoStart
    Install only: do not start the console and do not open a browser.

.PARAMETER NoBrowser
    Start and verify the console, but leave the browser closed.

.PARAMETER RebuildWeb
    Rebuild the console SPA even when a build already exists. Without it, an
    existing web-next/dist/index.html is reused (a full build takes minutes).

.PARAMETER Check
    Read-only diagnosis of an existing install: one line per named check
    (corvin_home, uv, tool_venv, tool_editable_path, serve_command, node,
    spa_build, autostart_task, setup_lock, user_path, console_health,
    execution_policy, long_paths). Changes nothing (no lock, no download, no
    process stopped). Exit 0 = healthy (warnings allowed), 1 = at least one
    FAIL, 2 = the diagnosis could not run.

.PARAMETER Repair
    Like a normal run, but first rebuilds what the checks report as FAIL: a
    dangling or foreign tool environment, a broken Node.js, a missing or
    half-finished console build, a stale autostart launcher. Files it replaces
    are copied to <CORVIN_HOME>\backups\install-repair-<timestamp>\ first. Never
    touches the audit chain, the session ledger, tenants or any config. Ends
    with a second check run and exits 1 if a FAIL remains.

.PARAMETER Port
    Port the console listens on (default 8765). The URL is always 127.0.0.1:
    the server binds v4 loopback only, and Windows resolves "localhost" to ::1
    first, which would fail to connect.

.PARAMETER StartTimeoutSeconds
    How long to wait for the console to answer HTTP 200 with the SPA shell
    (default 180).

.EXAMPLE
    .\install.ps1

.EXAMPLE
    .\install.ps1 -DryRun -Verbose

.EXAMPLE
    .\install.ps1 -Editable . -Port 8790 -NoBrowser

.NOTES
    Exit codes:
      0 = Success: package installed, console answers HTTP 200 with the SPA,
          local login issues a session cookie, browser opened (unless
          -NoBrowser / -NoStart)
      1 = Installation failed (check log)
      2 = Prerequisites missing/failed
      3 = Installed, but the console is not serving. The package is fine; the
          summary names the reason and prints the server's own last lines.
      4 = Configuration error (not run from / pointed at a CorvinOS checkout)
    With -Check: 0 healthy, 1 a check FAILED, 2 the diagnosis could not run.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [Alias("e")]
    [string]$Editable = "",

    [switch]$DryRun,
    [switch]$NoClaudeCode,
    [switch]$Lan,
    [switch]$Provision,
    [switch]$NoStart,
    [switch]$NoBrowser,
    [switch]$RebuildWeb,
    [switch]$Check,
    [switch]$Repair,

    [ValidateRange(1, 65535)]
    [int]$Port = 8765,

    # 30s is the measured cold boot to HTTP 200 on a developer box with the SPA
    # already built; the default leaves headroom for a slow disk, a first-run
    # plugin scan and an antivirus scanning the new tool venv.
    [ValidateRange(5, 1800)]
    [int]$StartTimeoutSeconds = 180
)

# -----------------------------------------------------------------------------
# Global configuration
# -----------------------------------------------------------------------------

# Windows PowerShell 5.1 started from PowerShell 7 (a pwsh terminal, or an editor started from one) inherits 7's
# module path and then misses its own cmdlets ("Get-FileHash is not recognized"): reset it for this process.
if ($PSVersionTable.PSVersion.Major -le 5) { $env:PSModulePath = "$env:ProgramFiles\WindowsPowerShell\Modules;" + "$env:windir\system32\WindowsPowerShell\v1.0\Modules" }
$ErrorActionPreference = "Stop"
# Invoke-WebRequest is an order of magnitude slower with the progress stream on.
$ProgressPreference = "SilentlyContinue"
# -Check is a read-only run: every phase that would change something already honours $DryRun.
if ($Check) { $DryRun = [switch]$true }
# PS 5.1 defaults to SSL3/TLS1.0; nodejs.org and github.com require TLS 1.2+.
try {
    [Net.ServicePointManager]::SecurityProtocol =
        [Net.SecurityProtocolType]::Tls12 -bor [Net.ServicePointManager]::SecurityProtocol
} catch { }

# Constrained Language Mode (AppLocker / WDAC script enforcement, common on
# Citrix and managed desktops) forbids the .NET calls this installer depends on
# (TcpClient, HttpWebRequest, System.IO.Path). Without this check the run dies
# later with a bare "Cannot invoke method" that names nothing actionable.
if ($ExecutionContext.SessionState.LanguageMode -ne "FullLanguage") {
    Write-Host "PowerShell runs in $($ExecutionContext.SessionState.LanguageMode) mode here (AppLocker/WDAC policy)." -ForegroundColor Red
    Write-Host "install.ps1 needs FullLanguage. Ask IT to allow this script (a path or publisher rule)," -ForegroundColor Yellow
    Write-Host "or install inside WSL with install.sh. uninstall.ps1 works in this mode." -ForegroundColor Yellow
    exit 2
}

# Corporate TLS-inspecting proxies (Zscaler, Citrix ADC, ...) re-sign HTTPS
# with a company root that only the Windows certificate store knows. uv and
# Node ship their own CA bundles and ignore that store unless told otherwise:
#   UV_NATIVE_TLS=1        uv verifies against the Windows store
#   NODE_USE_SYSTEM_CA=1   Node >= 23.8 (the pinned runtime is 24.x) adds the
#                          Windows store to its bundle; npm inherits it
# curl.exe (Schannel) and Invoke-WebRequest already use the store. Process
# scope only, and an operator's own value always wins.
if (-not $env:UV_NATIVE_TLS)      { $env:UV_NATIVE_TLS = "1" }
if (-not $env:NODE_USE_SYSTEM_CA) { $env:NODE_USE_SYSTEM_CA = "1" }
# Python UTF-8 mode for every Corvin Python process this script starts (and,
# by inheritance, every bridge/worker/hook those spawn): without it open() /
# read_text() without encoding= use the ANSI code page (cp1252 on a German
# Windows) for files Linux, Node and the other processes write as UTF-8, and a
# piped stdout raises UnicodeEncodeError on the first non-cp1252 character.
if (-not $env:PYTHONUTF8)         { $env:PYTHONUTF8 = "1" }

$CorvinRepoUrl = "https://github.com/CorvinLabs/CorvinOS"

$PackageName      = if ($env:CORVIN_PKG) { $env:CORVIN_PKG } else { "corvinos" }
$UvVersion        = "0.12.9"
$UvInstallerUrl   = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-installer.ps1"
$UvInstallerSha256 = "69de475bf929f1ac248efb5a85189177a45517e2346cd68762bde453fec10a6b"
$DefaultNodeVersion = "24.18.0"

$InstallTimestamp = Get-Date -Format "yyyy-MM-dd_HH-mm-ss"
$LogDir       = Join-Path $env:TEMP "corvinos-install-$InstallTimestamp"
$MainLogFile  = Join-Path $LogDir "install.log"
$ErrorLogFile = Join-Path $LogDir "install-errors.log"
$DebugLogFile = Join-Path $LogDir "install-debug.log"
$null = New-Item -ItemType Directory -Path $LogDir -Force -ErrorAction SilentlyContinue

$script:CurrentStep        = 0
$script:TotalSteps         = 28   # keep in sync with the Write-Step call count
$script:InstallationFailed = $false
$script:Warnings           = New-Object System.Collections.ArrayList

# -----------------------------------------------------------------------------
# Logging
# -----------------------------------------------------------------------------

function Write-Log {
    param(
        [string]$Message,
        [ValidateSet("Info", "Warn", "Error", "Success", "Debug")]
        [string]$Level = "Info"
    )

    $timestamp = Get-Date -Format "HH:mm:ss.fff"
    $logMessage = "[$timestamp] [$Level] $Message"

    $color = @{
        "Info"    = "White"
        "Warn"    = "Yellow"
        "Error"   = "Red"
        "Success" = "Green"
        "Debug"   = "DarkGray"
    }[$Level]

    if ($Level -eq "Debug") {
        Write-Verbose $logMessage
    } else {
        Write-Host $logMessage -ForegroundColor $color
    }

    Add-Content -Path $MainLogFile -Value $logMessage -ErrorAction SilentlyContinue
    if ($Level -eq "Error") {
        Add-Content -Path $ErrorLogFile -Value $logMessage -ErrorAction SilentlyContinue
    }
    if ($Level -eq "Warn") {
        $null = $script:Warnings.Add($Message)
    }
    if ($Level -eq "Debug") {
        Add-Content -Path $DebugLogFile -Value $logMessage -ErrorAction SilentlyContinue
    }
}

function Write-Step {
    param([string]$Message)
    $script:CurrentStep++
    $percent = [math]::Max(0, [math]::Min(100,
        [math]::Round(($script:CurrentStep / [math]::Max(1, $script:TotalSteps)) * 100)))
    Write-Progress -Activity "CorvinOS Installation" -CurrentOperation $Message `
        -PercentComplete $percent -Status "Step $script:CurrentStep/$script:TotalSteps"
    Write-Log -Message "$Message [$script:CurrentStep/$script:TotalSteps]" -Level "Info"
}

# Readiness is probed over a raw TCP connect, not HTTP: a corporate proxy
# configured machine-wide can intercept an Invoke-WebRequest to localhost and
# turn "not up yet" into a proxy error that looks like a real failure.
function Test-TcpPort {
    param([string]$TargetHost = "127.0.0.1", [int]$TargetPort, [int]$TimeoutMs = 1000)

    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect($TargetHost, $TargetPort, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $false }
        $client.EndConnect($async)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Write-Header {
    param([string]$Title)
    Write-Host ""
    Write-Host ("-" * 62) -ForegroundColor Cyan
    Write-Host $Title -ForegroundColor Cyan
    Write-Host ("-" * 62) -ForegroundColor Cyan
}

function Write-Summary {
    param([string]$Status, [int]$ExitCode = 0)
    Write-Host ""
    Write-Host ("=" * 62) -ForegroundColor Cyan
    Write-Host " Installation Summary" -ForegroundColor Cyan
    Write-Host ("-" * 62) -ForegroundColor Cyan
    Write-Host " Status:    $Status" -ForegroundColor $(if ($ExitCode -eq 0) { "Green" } else { "Red" })
    Write-Host " Timestamp: $InstallTimestamp" -ForegroundColor White
    Write-Host " Main log:  $MainLogFile" -ForegroundColor White
    if ($ExitCode -ne 0) {
        Write-Host " Error log: $ErrorLogFile" -ForegroundColor Red
    }
    if ($script:Warnings.Count -gt 0) {
        Write-Host " Warnings:  $($script:Warnings.Count)" -ForegroundColor Yellow
        foreach ($w in $script:Warnings) {
            Write-Host "   - $w" -ForegroundColor Yellow
        }
    }
    Write-Host ("=" * 62) -ForegroundColor Cyan
    # Every terminal path (success, Stop-WithError, the trap) ends here.
    Exit-SetupLock
}

function Stop-WithError {
    param([string]$Message, [int]$ExitCode = 1, [string]$Status = "FAILED")
    $script:InstallationFailed = $true
    Write-Log -Message $Message -Level "Error"
    Write-Summary -Status $Status -ExitCode $ExitCode
    exit $ExitCode
}

# One install/update at a time: two concurrent `uv tool install --force` runs
# delete each other's venv. Shared with update.ps1, same name as the POSIX
# lock directory. A lock whose owner PID is gone, or that is older than two
# hours, is stale (a killed run) and is taken over.
$SetupLockDir = Join-Path $env:TEMP "corvinos-setup.lock"
$script:LockHeld = $false
# A lock is stale when its owner cannot be running any more. Three ways a killed
# run leaves one that the old "pid gone, or older than 2 h" rule kept for 2 hours:
# the run died between creating the directory and writing its pid (no pid at all),
# the pid was reused by an unrelated process (Windows recycles pids within
# seconds), or the clock. A process that STARTED AFTER the lock was taken cannot
# be its owner. KEEP THIS FUNCTION BYTE-IDENTICAL in install.ps1 and update.ps1.
function Test-SetupLockStale {
    $item = Get-Item -LiteralPath $SetupLockDir -ErrorAction SilentlyContinue
    if (-not $item) { return $false }
    $age = (Get-Date) - $item.LastWriteTime
    if ($age.TotalHours -ge 2) { return $true }
    $ownerPid = 0
    try { $ownerPid = [int](Get-Content -LiteralPath (Join-Path $SetupLockDir "pid") -ErrorAction Stop | Select-Object -First 1) } catch { }
    if ($ownerPid -le 0) { return ($age.TotalSeconds -ge 30) }
    $owner = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
    if (-not $owner) { return $true }
    try { if ($owner.StartTime -gt $item.LastWriteTime.AddSeconds(5)) { return $true } } catch { }
    return $false
}
function Enter-SetupLock {
    for ($i = 0; $i -lt 2; $i++) {
        try {
            $null = New-Item -ItemType Directory -Path $SetupLockDir -ErrorAction Stop
            Set-Content -LiteralPath (Join-Path $SetupLockDir "pid") -Value $PID -ErrorAction SilentlyContinue
            $script:LockHeld = $true
            return $true
        } catch {
            if (-not (Test-SetupLockStale)) { return $false }
            Remove-Item -LiteralPath $SetupLockDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    return $false
}
function Exit-SetupLock {
    if ($script:LockHeld) {
        Remove-Item -LiteralPath $SetupLockDir -Recurse -Force -ErrorAction SilentlyContinue
        $script:LockHeld = $false
    }
}

# The CPU the machine really has, as Node's archive name spells it (arm64|x64|x86).
# A shell started under x64/x86 emulation on Windows on ARM reports
# PROCESSOR_ARCHITECTURE=AMD64 (or x86) -- trusting it would fetch an x64 Node
# that runs only under emulation. So: the native env value wins when it says
# ARM64 (PROCESSOR_ARCHITEW6432 is set for a 32-bit process on a 64-bit OS), then
# .NET's OSArchitecture, then WMI (Win32_Processor.Architecture 12 = ARM64).
# Any ONE of them saying ARM64 is enough: no x64 machine reports ARM64.
# KEEP THIS FUNCTION BYTE-IDENTICAL in install.ps1 and update.ps1.
function Get-NativeWindowsArch {
    $envArch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    if ($envArch -eq "ARM64") { return "arm64" }
    try {
        if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -eq "Arm64") { return "arm64" }
    } catch { }
    try {
        $cpu = @(Get-CimInstance -ClassName Win32_Processor -ErrorAction Stop | Where-Object { $_.Architecture -eq 12 })
        if ($cpu.Count -gt 0) { return "arm64" }
    } catch { }
    if ([Environment]::Is64BitOperatingSystem) { return "x64" }
    return "x86"
}

# AppLocker / WDAC / Software Restriction Policies on managed desktops block
# executables in user-writable folders (TEMP, APPDATA, LOCALAPPDATA, .local\bin)
# -- exactly where uv, the uv-managed Python and the local Node.js live. The
# error text is Win32 error 1260; turn it into something an admin can act on.
function Get-PolicyBlockHint {
    param([string]$Text)
    if ($Text -notmatch 'blocked by group policy|blocked by your system administrator|ERROR_ACCESS_DISABLED_BY_POLICY|\b1260\b|AppLocker|Application Control') { return "" }
    return ("`n  Group Policy (AppLocker/WDAC) blocks programs in user folders on this machine. " +
            "Ask IT for an allow rule covering $env:USERPROFILE\.local\bin, $env:APPDATA\uv, " +
            "$env:LOCALAPPDATA\uv, $env:LOCALAPPDATA\corvinos and $env:USERPROFILE\.corvin\node -- or install inside WSL.")
}

# Antivirus / indexers / the Windows Search service open freshly written files, so a delete or
# rename of a tree that was just extracted fails with "being used by another process" for a
# moment and then works. Retry with a growing back-off instead of failing the phase.
function Invoke-WithRetry {
    param(
        [Parameter(Mandatory = $true)][scriptblock]$Action,
        [int]$Attempts = 5,
        [int]$DelayMs = 400,
        [string]$What = "operation"
    )
    for ($i = 1; $i -le $Attempts; $i++) {
        try {
            & $Action
            return
        } catch {
            if ($i -ge $Attempts) { throw }
            Write-Log -Message "$What failed ($($_.Exception.Message)); retry $i/$($Attempts - 1)" -Level "Debug"
            Start-Sleep -Milliseconds ($DelayMs * $i)
        }
    }
}

# uv, npm and git read HTTPS_PROXY / HTTP_PROXY, never the Windows (WinINET/PAC) proxy that
# curl.exe and .NET use. On a machine whose only proxy is the system one, the downloads here
# succeed and `uv tool install` then cannot reach PyPI. Copy the system proxy for a PyPI URL
# into the process environment -- only when the operator set none of their own. Credentials are
# never copied: an authenticating proxy still needs HTTPS_PROXY=http://user:pass@host:port.
function Initialize-SystemProxyEnv {
    foreach ($n in @("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")) {
        if ([Environment]::GetEnvironmentVariable($n)) { return $false }
    }
    try {
        $probe = [Uri]"https://pypi.org/"
        $sysProxy = [System.Net.WebRequest]::GetSystemWebProxy()
        if ($sysProxy.IsBypassed($probe)) { return $false }
        $p = $sysProxy.GetProxy($probe)
        if (-not $p -or $p.AbsoluteUri -eq $probe.AbsoluteUri) { return $false }
        $url = $p.AbsoluteUri.TrimEnd('/')
        $env:HTTPS_PROXY = $url
        if (-not $env:HTTP_PROXY -and -not $env:http_proxy) { $env:HTTP_PROXY = $url }
        if (-not $env:NO_PROXY -and -not $env:no_proxy) { $env:NO_PROXY = "localhost,127.0.0.1,::1" }
        Write-Log -Message "System proxy $url handed to uv/npm/git via HTTPS_PROXY (they ignore the Windows proxy setting)" -Level "Info"
        return $true
    } catch {
        return $false
    }
}

# A tool that is on disk is not a tool that runs: an interrupted download, an antivirus
# quarantine or a half-extracted archive leaves an .exe that exists and cannot start.
# Returns the first line of `<exe> <args>` when it exits 0, else $null. Never throws.
function Get-ToolVersionOrNull {
    param([string]$Exe, [string[]]$VersionArgs = @("--version"))
    if (-not $Exe -or -not (Test-Path -LiteralPath $Exe)) { return $null }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & $Exe @VersionArgs 2>&1
        if ($LASTEXITCODE -ne 0) { return $null }
        return (([string]($out | Select-Object -First 1)).Trim())
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $previous
    }
}

# Multi-session hosts (Citrix Virtual Apps, RDS, AVD): every user's console binds
# 127.0.0.1, and local-login trusts ANY loopback caller. A console that belongs
# to another user on this port would therefore log this user straight into
# that user's CorvinOS. Such a process is never reused, never killed, and no
# browser is opened onto it. A process whose owner cannot be read (another
# user's, from a standard account) is NOT ours.
function Test-ProcessOwnedByMe {
    param([int]$ProcessId)
    try {
        $cim = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction Stop
        if (-not $cim) { return $false }
        $o = Invoke-CimMethod -InputObject $cim -MethodName GetOwner -ErrorAction Stop
        if ($o.ReturnValue -ne 0) { return $false }
        return (($o.User -eq $env:USERNAME) -and ((-not $o.Domain) -or ($o.Domain -eq $env:USERDOMAIN)))
    } catch {
        return $false
    }
}

# Runs a native command, streams its output into the log, and fails on a
# non-zero exit code. Native tools do not throw, so $LASTEXITCODE is the only
# signal -- a try/catch around `& uv ...` alone catches nothing.
function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [switch]$IgnoreExitCode
    )

    Write-Log -Message "exec: $FilePath $($Arguments -join ' ')" -Level "Debug"

    # A native tool writing to stderr raises a TERMINATING error while
    # $ErrorActionPreference is 'Stop' and its streams are merged with 2>&1.
    # uv reports ordinary progress ("Resolved 90 packages in 593ms") on stderr,
    # so the first progress line aborted the install and was then reported AS
    # the failure. Exit code is the only reliable success signal here.
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $FilePath @Arguments 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousPreference
    }

    foreach ($line in $output) {
        Write-Log -Message ([string]$line) -Level "Debug"
    }
    if (-not $IgnoreExitCode -and $code -ne 0) {
        # Surface the tail inline: a bare "see the log" forces a second run to
        # learn anything, and the log lives in a temp directory.
        $tail = @($output | Select-Object -Last 15 | ForEach-Object { "    $_" }) -join "`n"
        throw "$FilePath exited with code $code`n$tail`n  (full output: $DebugLogFile)"
    }
    return $code
}

# Like Invoke-Native, but bounded in time and non-throwing: returns the exit
# code, the captured output and whether it was killed on timeout. npm is the
# reason this exists -- behind a corporate proxy `npm install` can sit on a
# socket indefinitely, and Invoke-Native has no way to give up, so the whole
# installer hung with no output.
function Invoke-NativeTimed {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [Parameter(Mandatory = $true)][int]$TimeoutSeconds,
        [string]$WorkingDirectory = ""
    )

    $tag    = [guid]::NewGuid().ToString("N").Substring(0, 8)
    $outLog = Join-Path $LogDir "cmd-$tag.out.log"
    $errLog = Join-Path $LogDir "cmd-$tag.err.log"

    Write-Log -Message "exec(<=${TimeoutSeconds}s): $FilePath $($Arguments -join ' ')" -Level "Debug"

    $startArgs = @{
        FilePath               = $FilePath
        PassThru               = $true
        NoNewWindow            = $true
        RedirectStandardOutput = $outLog
        RedirectStandardError  = $errLog
    }
    # Start-Process joins ArgumentList items with bare spaces and does not
    # quote them: curl's "-o <TEMP>\..." split in two under a profile path with
    # a space. Quote any item with whitespace that is not quoted already.
    if ($Arguments.Count -gt 0) {
        $startArgs.ArgumentList = @($Arguments | ForEach-Object {
            if ($_ -match '\s' -and $_ -notmatch '^".*"$') { '"' + $_ + '"' } else { $_ }
        })
    }
    if ($WorkingDirectory)          { $startArgs.WorkingDirectory = $WorkingDirectory }

    $proc = Start-Process @startArgs

    # Reading .Handle CACHES the process handle in the .NET object, which is the
    # only thing that keeps .ExitCode readable after the process is gone: with
    # -PassThru and no -Wait, PowerShell 5.1 otherwise hands back an object whose
    # ExitCode is EMPTY -- not 0, empty -- so `-ne 0` was false and every failure
    # read as success. Verified 2026-09-18: npm.cmd exiting 1 reported no exit
    # code at all without this line, and 1 with it.
    $handleCached = $true
    try { $null = $proc.Handle } catch { $handleCached = $false }

    $timedOut = -not $proc.WaitForExit($TimeoutSeconds * 1000)
    if ($timedOut) {
        Write-Log -Message "timeout after ${TimeoutSeconds}s -- killing PID $($proc.Id)" -Level "Warn"
        try { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue } catch { }
        # Give the redirect handles a moment to flush before the tail is read.
        Start-Sleep -Milliseconds 500
    }

    $output = @()
    foreach ($logFile in @($outLog, $errLog)) {
        if (Test-Path -LiteralPath $logFile) {
            $output += @(Get-Content -LiteralPath $logFile -ErrorAction SilentlyContinue)
        }
    }
    foreach ($line in $output) { Write-Log -Message ([string]$line) -Level "Debug" }

    # $null means "could not be determined" and is NOT the same as 0 -- callers
    # must fall back to checking the artifact the command was supposed to produce.
    $exit = $null
    if ($timedOut) {
        $exit = -1
    } elseif ($handleCached) {
        try { $proc.Refresh(); $exit = [int]$proc.ExitCode } catch { $exit = $null }
    }
    if ($null -eq $exit -and -not $timedOut) {
        Write-Log -Message "exit code of '$FilePath' could not be read -- judging by its output artifacts instead" -Level "Warn"
    }

    return [pscustomobject]@{
        ExitCode = $exit
        TimedOut = $timedOut
        Output   = $output
        Tail     = (@($output | Where-Object { $_ } | Select-Object -Last 20 |
                      ForEach-Object { "    $_" }) -join "`n")
    }
}

# A download that fails once is not a download that fails. On corporate networks
# (TLS-inspecting proxies) and on CDNs the FIRST handshake gets reset often
# enough to matter -- ".NET: the underlying connection was closed: an unexpected
# error occurred on a send" -- while the identical request seconds later
# succeeds. Both bootstrap downloads (uv, Node.js) therefore retry with a
# bounded linear backoff.
#
# EVERY attempt tries curl.exe AND, if that fails, Invoke-WebRequest -- because
# the two do not trust the same certificates, and which one works depends on the
# box rather than on the URL:
#   * Windows' own curl.exe (System32, 10 1803+) uses Schannel and the machine
#     certificate store, so an enterprise TLS-interception root installed by
#     policy is trusted.
#   * a curl.exe from Git for Windows -- which comes FIRST on PATH on any
#     developer box and is what Get-Command returns there -- is an OpenSSL build
#     with its own CA bundle, and it does NOT see that store. Under Zscaler/
#     equivalent it fails the handshake where .NET succeeds.
#   * conversely .NET sometimes resets where curl gets through, which is the
#     original reason curl is tried first.
# Picking one mechanism per box would trade one class of failure for another;
# the goal here is that a fresh box installs, so both are tried on every pass.
#
# curl is invoked as a native command with an argument array -- NOT by composing
# a command string for cmd.exe. That distinction is not stylistic: a built
# "<exe> ... > out 2> err" command line is a dropper shape, and on a managed
# image an AMSI verdict does not fail the download, it blocks and DELETES this
# whole script (measured 2026-09-18).
function Invoke-DownloadWithRetry {
    param(
        [Parameter(Mandatory = $true)][string]$Uri,
        [Parameter(Mandatory = $true)][string]$OutFile,
        [int]$MaxAttempts = 4,
        [int]$TimeoutSeconds = 120
    )

    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue

    $fetchers = New-Object System.Collections.ArrayList
    if ($curl) {
        $null = $fetchers.Add(@{
            Name   = "curl.exe ($($curl.Source))"
            Action = {
                $curlArgs = @("-fsSL", "--max-time", "$TimeoutSeconds", "-o", $OutFile, $Uri)
                $r = Invoke-NativeTimed -FilePath $curl.Source -Arguments $curlArgs `
                        -TimeoutSeconds ($TimeoutSeconds + 30)
                if ($r.TimedOut) { throw "timed out after ${TimeoutSeconds}s" }
                if ($r.ExitCode -ne 0) { throw "exited $($r.ExitCode)" }
            }
        })
    }
    $null = $fetchers.Add(@{
        Name   = "Invoke-WebRequest"
        Action = {
            Invoke-WebRequest -Uri $Uri -OutFile $OutFile `
                -UseBasicParsing -TimeoutSec $TimeoutSeconds -ErrorAction Stop
        }
    })

    for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
        $errors = @()
        foreach ($fetcher in $fetchers) {
            try {
                & $fetcher.Action
                # An empty file is a failed download that reported success.
                if (-not (Test-Path -LiteralPath $OutFile)) { throw "no file was written" }
                if ((Get-Item -LiteralPath $OutFile).Length -le 0) { throw "downloaded 0 bytes" }
                Write-Log -Message "Downloaded $Uri via $($fetcher.Name)" -Level "Debug"
                return
            } catch {
                Remove-Item -LiteralPath $OutFile -Force -ErrorAction SilentlyContinue
                $errors += "$($fetcher.Name): $($_.Exception.Message)"
            }
        }
        if ($attempt -ge $MaxAttempts) {
            throw "download failed after $MaxAttempts attempt(s) -- $($errors -join '; ')"
        }
        $backoff = [math]::Min(2 * $attempt, 10)
        Write-Log -Message "Download attempt $attempt/$MaxAttempts failed ($($errors -join '; ')); retrying in ${backoff}s" -Level "Warn"
        Start-Sleep -Seconds $backoff
    }
}

# -----------------------------------------------------------------------------
# Console readiness, port ownership, browser launch
# -----------------------------------------------------------------------------

# Deliberately HttpWebRequest and not Invoke-WebRequest:
#   * $req.Proxy = $null bypasses any machine-wide proxy. A corporate PAC file
#     that does not exclude 127.0.0.1 turns "the console is up" into a 407 from
#     the proxy -- which is why readiness used to be probed with a bare TCP
#     connect, and a bare TCP connect cannot tell a serving console apart from
#     one answering 503.
#   * a 4xx/5xx answer is DATA here, not an exception: the whole point is to
#     distinguish 200-with-SPA from 503-without-SPA from connection-refused.
function Invoke-LoopbackHttp {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [int]$TimeoutSeconds = 10,
        [switch]$NoRedirect
    )

    $result = @{
        Reached    = $false
        StatusCode = 0
        Body       = ""
        Location   = ""
        SetCookie  = ""
        Error      = ""
    }

    $resp = $null
    try {
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Proxy            = $null
        $req.Timeout          = $TimeoutSeconds * 1000
        $req.ReadWriteTimeout = $TimeoutSeconds * 1000
        $req.AllowAutoRedirect = (-not $NoRedirect)
        $req.UserAgent        = "CorvinOS-Installer"
        $req.Method           = "GET"
        $resp = $req.GetResponse()
    } catch [System.Net.WebException] {
        # A WebException still carries the response for any HTTP status; it is
        # only absent when the connection itself never happened.
        $resp = $_.Exception.Response
        if (-not $resp) {
            $result.Error = $_.Exception.Message
            return $result
        }
    } catch {
        $result.Error = $_.Exception.Message
        return $result
    }

    try {
        $result.Reached    = $true
        $result.StatusCode = [int]$resp.StatusCode
        $result.Location   = [string]$resp.Headers["Location"]
        $result.SetCookie  = [string]$resp.Headers["Set-Cookie"]

        # Bounded read: the SPA shell is a few KB, but a proxy notice or a
        # streaming endpoint could be unbounded and this runs inside a poll loop.
        $reader = New-Object System.IO.StreamReader($resp.GetResponseStream())
        try {
            $buffer = New-Object char[] 8192
            $read = $reader.Read($buffer, 0, $buffer.Length)
            if ($read -gt 0) { $result.Body = (-join $buffer[0..($read - 1)]) }
        } finally {
            $reader.Close()
        }
    } catch {
        $result.Error = $_.Exception.Message
    } finally {
        try { $resp.Close() } catch { }
    }

    return $result
}

# Answers the only question that matters: does http://127.0.0.1:<port>/console/
# hand back the console SPA? Three outcomes are distinguished on purpose --
# nothing listening, listening but not serving the app, and serving.
function Get-ConsoleHealth {
    param([int]$TargetPort, [int]$TimeoutSeconds = 10)

    $health = @{
        Listening  = $false
        Serving    = $false
        SpaMissing = $false
        StatusCode = 0
        Detail     = ""
    }

    if (-not (Test-TcpPort -TargetPort $TargetPort -TimeoutMs 1000)) { return $health }
    $health.Listening = $true

    $response = Invoke-LoopbackHttp -Url "http://127.0.0.1:$TargetPort/console/" -TimeoutSeconds $TimeoutSeconds
    if (-not $response.Reached) {
        $health.Detail = "no HTTP answer: $($response.Error)"
        return $health
    }

    $health.StatusCode = $response.StatusCode

    if ($response.StatusCode -eq 503) {
        # mount_static() decides ONCE at boot: booting with no built SPA
        # registers the 503 fallback route, and a later rebuild does NOT
        # recover it -- only a restart does. So this is a distinct state, not
        # a transient one to keep polling.
        $health.SpaMissing = $true
        $health.Detail = "HTTP 503 -- the console booted without a built frontend"
        return $health
    }

    if ($response.StatusCode -ne 200) {
        $health.Detail = "HTTP $($response.StatusCode)"
        return $health
    }

    # A 200 is not proof. The port could be owned by an unrelated service, or
    # the answer could be a proxy notice. The SPA shell is identified by its
    # mount point, which is the one string every build of it contains.
    if ($response.Body -match '<div id="root"') {
        $health.Serving = $true
    } else {
        $health.Detail = "HTTP 200 but the body is not the console SPA shell"
    }

    return $health
}

# Get-NetTCPConnection is absent on some editions and throws when the port is
# free, so netstat is kept as the fallback that is always present.
function Get-PortOwnerProcess {
    param([int]$TargetPort)

    $ownerPids = New-Object System.Collections.ArrayList
    try {
        foreach ($conn in @(Get-NetTCPConnection -LocalPort $TargetPort -State Listen -ErrorAction Stop)) {
            if ($conn.OwningProcess) { $null = $ownerPids.Add([int]$conn.OwningProcess) }
        }
    } catch {
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            foreach ($line in @(& netstat.exe -ano 2>$null)) {
                if ([string]$line -match "^\s+TCP\s+\S+:$TargetPort\s+\S+\s+LISTENING\s+(\d+)\s*$") {
                    $null = $ownerPids.Add([int]$Matches[1])
                }
            }
        } catch {
        } finally {
            $ErrorActionPreference = $previousPreference
        }
    }

    $owners = New-Object System.Collections.ArrayList
    foreach ($ownerPid in @($ownerPids | Select-Object -Unique)) {
        $owner = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
        if ($owner) { $null = $owners.Add($owner) }
    }
    return $owners
}

# "" when the port is free or held by this user; otherwise a description of the
# other user's listener (see Test-ProcessOwnedByMe).
function Get-ForeignPortOwner {
    param([int]$TargetPort)
    foreach ($owner in (Get-PortOwnerProcess -TargetPort $TargetPort)) {
        if (-not (Test-ProcessOwnedByMe -ProcessId $owner.Id)) {
            return "$($owner.ProcessName) (PID $($owner.Id)) of another user"
        }
    }
    return ""
}

# The process holding the port is usually NOT named corvin-anything. serve_entry
# blocks on a uvicorn CHILD (`python -m uvicorn corvin_console.standalone:create_app
# --factory`), and that child -- a python.exe under the uv-managed toolchain --
# is the listener. Identify it by its command line, or the installer either
# refuses to touch its own stale console or, worse, kills a stranger's service.
function Test-IsCorvinConsoleProcess {
    param($Process)

    if (-not $Process) { return $false }
    if ($Process.ProcessName -like 'corvin*') { return $true }

    $commandLine = ""
    try {
        $commandLine = [string](Get-CimInstance Win32_Process -Filter "ProcessId = $($Process.Id)" -ErrorAction Stop).CommandLine
    } catch {
        $commandLine = ""
    }
    if ($commandLine -match 'corvin') { return $true }

    try {
        if ($Process.Path -and $Process.Path.StartsWith($CorvinHome, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    } catch { }

    return $false
}

# Stops a stale CorvinOS console holding $TargetPort, and NOTHING else. Returns
# the number of processes stopped.
function Stop-ConsoleOnPort {
    param([int]$TargetPort)

    $stopped = 0
    foreach ($owner in (Get-PortOwnerProcess -TargetPort $TargetPort)) {
        if (-not (Test-IsCorvinConsoleProcess -Process $owner)) {
            Write-Log -Message "Port $TargetPort is held by $($owner.ProcessName) (PID $($owner.Id)), which is not CorvinOS -- leaving it alone" -Level "Warn"
            continue
        }
        # Another user's console on a multi-session host: an elevated installer
        # COULD kill it, which is exactly why it must not.
        if (-not (Test-ProcessOwnedByMe -ProcessId $owner.Id)) {
            Write-Log -Message "Port $TargetPort is held by another user's CorvinOS (PID $($owner.Id)) -- leaving it alone" -Level "Warn"
            continue
        }
        Write-Log -Message "Stopping stale console $($owner.ProcessName) (PID $($owner.Id))" -Level "Info"

        # Kill the TREE. serve_entry blocks on a uvicorn child, so stopping only
        # the parent leaves the child holding the port forever -- observed
        # 2026-09-18, a python.exe kept :8801 open after its launcher was gone,
        # which then read to the next run as "already serving".
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try { $null = & taskkill.exe /PID $owner.Id /T /F 2>&1 } catch { } finally { $ErrorActionPreference = $previousPreference }
        try { Stop-Process -Id $owner.Id -Force -ErrorAction SilentlyContinue } catch { }
        $stopped++
    }

    if ($stopped -gt 0) {
        # Process teardown is not instant; the next bind fails if we race it.
        for ($i = 0; $i -lt 20; $i++) {
            if (-not (Test-TcpPort -TargetPort $TargetPort -TimeoutMs 500)) { break }
            Start-Sleep -Milliseconds 500
        }
    }
    return $stopped
}

# Stops every process whose EXECUTABLE lives in the corvinos tool venv, which is
# the precise set that makes `uv tool install --force` fail on Windows: uv
# replaces that directory, and a running image inside it cannot be deleted.
# CIM rather than Get-Process because .Path is unreadable for some processes
# while Win32_Process.ExecutablePath still resolves.
function Stop-ToolVenvProcess {
    $stopped = 0
    try {
        foreach ($entry in @(Get-CimInstance Win32_Process -ErrorAction Stop)) {
            $exe = [string]$entry.ExecutablePath
            if (-not $exe) { continue }
            if (-not $exe.StartsWith($UvToolDir, [StringComparison]::OrdinalIgnoreCase)) { continue }
            if ([int]$entry.ProcessId -eq $PID) { continue }

            Write-Log -Message "Stopping $($entry.Name) (PID $($entry.ProcessId)) running from the tool venv" -Level "Info"
            $previousPreference = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try { $null = & taskkill.exe /PID $entry.ProcessId /T /F 2>&1 } catch { } finally { $ErrorActionPreference = $previousPreference }
            Stop-Process -Id ([int]$entry.ProcessId) -Force -ErrorAction SilentlyContinue
            $stopped++
        }
    } catch {
        Write-Log -Message "Could not enumerate processes: $($_.Exception.Message)" -Level "Warn"
    }
    return $stopped
}

# PIDs of every process this installer descends from. A parent that started
# AFTER its child is a recycled PID, not an ancestor.
function Get-AncestorProcessId {
    $ids = @()
    $current = Get-CimInstance Win32_Process -Filter "ProcessId=$PID" -ErrorAction SilentlyContinue
    while ($current -and $ids.Count -lt 64) {
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($current.ParentProcessId)" -ErrorAction SilentlyContinue
        if (-not $parent -or $parent.CreationDate -gt $current.CreationDate) { break }
        if ($ids -contains [int]$parent.ProcessId) { break }
        $ids += [int]$parent.ProcessId
        $current = $parent
    }
    return $ids
}

# Turns captured server output into one actionable sentence. Every branch here
# is a failure that has actually happened on a Windows box.
function Get-ConsoleFailureHint {
    param([string[]]$Lines)

    $blob = (@($Lines) -join "`n")
    if ($blob -match 'tripwire|audit_chain_intact|chain_replaced|tail_truncated') {
        return @(
            "The boot tripwire refused to start: the audit chain under CORVIN_HOME does",
            "not match its out-of-tree anchor in $env:USERPROFILE\.config\corvin-voice\.",
            "This is fail-closed by design and has no override flag or env var.",
            "It cannot happen on a fresh machine -- it means this CORVIN_HOME was copied,",
            "restored from a backup, or edited in place.",
            "To install alongside it, point CORVIN_HOME at a new directory and re-run:",
            "    `$env:CORVIN_HOME = `"`$env:USERPROFILE\.corvin-new`"",
            "KEEP the existing chain either way: it is the append-only audit record and",
            "must not be deleted or rewritten to make the check pass."
        )
    }
    if ($blob -match 'Address already in use|WinError 10048|only one usage of each socket') {
        return @("Port $Port was taken between the check and the start. Re-run with -Port <other port>.")
    }
    if ($blob -match 'ModuleNotFoundError|ImportError|cannot import name') {
        return @(
            "A Python import failed before the server came up, so the install is incomplete.",
            "The failing module is named in the lines above. Re-run the installer; if it",
            "repeats, that module is the bug."
        )
    }
    if ($blob -match 'npm ERR|vite|error TS[0-9]') {
        return @(
            "The console tried to build its frontend while starting, and the build failed.",
            "Re-run the installer with -RebuildWeb to see the build output in full."
        )
    }
    return @()
}

# Three mechanisms, because each one fails on a real machine:
#   1. Start-Process uses the http:// association, which is absent on a stripped
#      image and dangling when it points at a removed browser.
#   2. explorer.exe reaches the same association through the shell and survives
#      some broken ProgId registrations.
#   3. cmd /c start "" <url> -- the empty title argument is MANDATORY, or cmd
#      treats the URL as the window title and opens nothing at all.
# Last resort: a known browser binary invoked directly, which needs no
# association whatsoever.
#
# NOT used: rundll32.exe url.dll,FileProtocolHandler. It is the Win32 primitive
# the three above wrap, so it would be the natural fallback -- but a script
# invoking rundll32 with a URL is a textbook LOLBin pattern, and on this class
# of managed Windows image an AMSI verdict blocks the WHOLE script (measured
# 2026-09-18 on a different construct in this same file). The explicit browser
# paths below already cover the case where every association is broken.
function Open-InBrowser {
    param([Parameter(Mandatory = $true)][string]$Url)

    $attempts = @(
        @{ Name = "default browser"; Action = { Start-Process -FilePath $Url -ErrorAction Stop } }
        @{ Name = "explorer.exe";    Action = { Start-Process -FilePath "explorer.exe" -ArgumentList $Url -ErrorAction Stop } }
        @{ Name = "cmd start";       Action = { Start-Process -FilePath "cmd.exe" -ArgumentList @("/c", "start", '""', $Url) -WindowStyle Hidden -ErrorAction Stop } }
    )

    foreach ($attempt in $attempts) {
        try {
            & $attempt.Action
            Write-Log -Message "Opened $Url via $($attempt.Name)" -Level "Success"
            return $true
        } catch {
            Write-Log -Message "Browser open via $($attempt.Name) failed: $($_.Exception.Message)" -Level "Debug"
        }
    }

    # ${env:ProgramFiles(x86)} is a real variable name; "$env:ProgramFiles (x86)"
    # only looks like one and resolves by accident.
    $browsers = @(
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe"
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
        "$env:ProgramFiles\Mozilla Firefox\firefox.exe"
        "${env:ProgramFiles(x86)}\Mozilla Firefox\firefox.exe"
    )
    foreach ($browser in $browsers) {
        if (-not (Test-Path -LiteralPath $browser)) { continue }
        try {
            Start-Process -FilePath $browser -ArgumentList $Url -ErrorAction Stop
            Write-Log -Message "Opened $Url with $(Split-Path -Leaf $browser)" -Level "Success"
            return $true
        } catch {
            Write-Log -Message "Browser open via $browser failed: $($_.Exception.Message)" -Level "Debug"
        }
    }

    return $false
}

trap {
    $script:InstallationFailed = $true
    Write-Log -Message "FATAL: $_" -Level "Error"
    Write-Log -Message "At: $($_.InvocationInfo.PositionMessage)" -Level "Error"
    Write-Log -Message "Stack trace: $($_.ScriptStackTrace)" -Level "Debug"
    Write-Summary -Status "FAILED (see error log)" -ExitCode 1
    exit 1
}

# True when a registered task already runs exactly what this install would register. An
# existing task is only "ours and fine" if its action still points at the wrapper that
# starts THIS checkout's console on THIS port; after the checkout was moved or the port
# changed it names a vanished path and starts nothing at every logon.
function Test-ScheduledTaskActionCurrent {
    param($Existing, $Wanted)
    $have = @($Existing.Actions) | Select-Object -First 1
    if (-not $have -or -not $Wanted) { return $false }
    $norm = { param($t) ([string]$t).Trim().Trim('"').Trim().ToLowerInvariant() }
    return ((& $norm $have.Execute) -eq (& $norm $Wanted.Execute)) -and
           (([string]$have.Arguments).Trim().ToLowerInvariant() -eq ([string]$Wanted.Arguments).Trim().ToLowerInvariant())
}

# "" when the task will really start at logon; otherwise what is wrong. A task that exists
# but is Disabled (Task Scheduler UI, a cleanup tool, group policy) or lost its trigger starts
# nothing at logon, and until 2026-12-15 -Check called such a task healthy.
function Get-ScheduledTaskArmProblem {
    param($Task)
    if (-not $Task) { return "there is no task" }
    if ([string]$Task.State -eq "Disabled") { return "the task is disabled" }
    $triggers = @($Task.Triggers)
    if ($triggers.Count -eq 0) { return "the task has no trigger" }
    if (@($triggers | Where-Object { $_.Enabled -ne $false }).Count -eq 0) { return "every trigger of the task is disabled" }
    return ""
}

# The fallback when the Scheduled Task cannot be registered (group policy, a locked-down image):
# a launcher in the user's Startup folder. It is the same hidden .vbs the task would run, so it
# needs no rights beyond writing into the profile. Named differently from the task launcher so
# a repair backup of both never overwrites one with the other.
function Get-StartupLauncherPath {
    $dir = ""
    if ($env:APPDATA) { $dir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup" }
    if (-not $dir) { return "" }
    return (Join-Path $dir "CorvinOS-Autostart.vbs")
}

# -----------------------------------------------------------------------------
# -Check (read-only diagnosis) and -Repair (rebuild what is unhealthy)
# -----------------------------------------------------------------------------
#
# One table of named checks drives both. A check is ok / warn / FAIL; only FAIL
# makes `-Check` exit 1 and only FAIL is acted on by `-Repair`. The names are the
# shared vocabulary of the install robustness contract (install.sh --check /
# --repair on POSIX, install.ps1 -Check / -Repair here), documented in
# docs/claude-ref/install-platforms-windows.md.
#
# -Repair never touches user data: not the audit chain, the session ledger, the
# tenants, the knowledge base or any config. It rebuilds the tool environment,
# the local Node.js, the console frontend build and the autostart launcher, and it
# copies every file it is about to replace into
# <CORVIN_HOME>\backups\install-repair-<timestamp>\ first.

# uv writes the editable path into uv-receipt.toml with FORWARD slashes (C:/Users/x/repo)
# while $RepoPath has backslashes; measured on Windows 11 2026-12-14, the first version of
# the tool_editable_path check reported every healthy install as FAIL because of it.
function ConvertTo-ComparablePath {
    param([string]$Path)
    return ($Path.Replace('\', '/').TrimEnd('/').ToLowerInvariant())
}

function New-CheckResult {
    param([string]$Name, [string]$Status, [string]$Detail, [string]$Fix = "")
    return [pscustomobject]@{ Name = $Name; Status = $Status; Detail = $Detail; Fix = $Fix }
}

function Get-InstallChecks {
    $results = New-Object System.Collections.ArrayList
    $add = { param($n, $s, $d, $f) $null = $results.Add((New-CheckResult -Name $n -Status $s -Detail $d -Fix $f)) }
    $reinstall = "run install.ps1 -Repair"

    # corvin_home
    if (Test-Path -LiteralPath $CorvinHome -PathType Container) {
        & $add "home.dir" "ok" $CorvinHome ""
    } else {
        & $add "home.dir" "fail" "missing: $CorvinHome" $reinstall
    }

    # uv
    $uvExe = Join-Path $UvBin "uv.exe"
    if (-not (Test-Path -LiteralPath $uvExe)) {
        $found = Get-Command uv -ErrorAction SilentlyContinue
        if ($found -and $found.Source) { $uvExe = $found.Source }
    }
    $uvVersion = Get-ToolVersionOrNull -Exe $uvExe
    if ($uvVersion) {
        & $add "uv.binary" "ok" "$uvVersion ($uvExe)" ""
    } elseif (Test-Path -LiteralPath $uvExe) {
        & $add "uv.binary" "fail" "uv at $uvExe does not run (truncated or quarantined)" $reinstall
    } else {
        & $add "uv.binary" "fail" "uv is not installed" $reinstall
    }

    # tool_venv: the interpreter of the tool environment must start. A venv whose
    # uv-managed Python was removed (disk cleanup, profile reset) still has a python.exe
    # stub that exits non-zero.
    $toolPy = Join-Path $UvToolDir "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $UvToolDir)) {
        & $add "tool.env" "fail" "the corvinos tool environment is missing ($UvToolDir)" $reinstall
    } elseif (-not (Get-ToolVersionOrNull -Exe $toolPy)) {
        & $add "tool.env" "fail" "the tool environment's Python does not start ($toolPy) -- a dangling venv" $reinstall
    } else {
        & $add "tool.env" "ok" $UvToolDir ""
    }

    # tool_editable_path: the editable install must point at THIS checkout. After the
    # checkout was moved or re-cloned the package imports from a path that no longer exists.
    $receipt = Join-Path $UvToolDir "uv-receipt.toml"
    if (Test-Path -LiteralPath $receipt) {
        $text = ""
        try { $text = Get-Content -LiteralPath $receipt -Raw -ErrorAction Stop } catch { }
        $m = [regex]::Match([string]$text, 'editable\s*=\s*"((?:[^"\\]|\\.)*)"')
        if ($m.Success) {
            $installedFrom = $m.Groups[1].Value.Replace('\\', '\')
            $a = ConvertTo-ComparablePath $installedFrom
            $b = ConvertTo-ComparablePath $RepoPath
            if ($a -eq $b) {
                & $add "tool.editable" "ok" $installedFrom ""
            } else {
                & $add "tool.editable" "fail" "installed from $installedFrom, but this checkout is $RepoPath" $reinstall
            }
        } else {
            & $add "tool.editable" "warn" "no editable entry in $receipt" ""
        }
    } elseif (Test-Path -LiteralPath $UvToolDir) {
        & $add "tool.editable" "warn" "no uv-receipt.toml in $UvToolDir" ""
    }

    # serve_command
    $serveExe = Join-Path $UvBin "corvinos-serve.exe"
    if (Test-Path -LiteralPath $serveExe) {
        & $add "tool.entrypoints" "ok" $serveExe ""
    } else {
        $serveFound = Get-Command corvinos-serve -ErrorAction SilentlyContinue
        if ($serveFound) { & $add "tool.entrypoints" "ok" "$($serveFound.Source)" "" }
        else { & $add "tool.entrypoints" "fail" "corvinos-serve is not installed" $reinstall }
    }

    # node
    $nodeExe = Join-Path $NodeRoot "node.exe"
    $nvmrc = Join-Path $RepoPath ".nvmrc"
    $wantNode = if (Test-Path -LiteralPath $nvmrc) { ((Get-Content -LiteralPath $nvmrc -Raw).Trim() -replace '^v', '') } else { $DefaultNodeVersion }
    $haveNode = Get-ToolVersionOrNull -Exe $nodeExe
    if (-not (Test-Path -LiteralPath $nodeExe)) {
        & $add "node.runtime" "fail" "the local Node.js is missing ($nodeExe)" $reinstall
    } elseif (-not $haveNode) {
        & $add "node.runtime" "fail" "node.exe at $nodeExe does not run" $reinstall
    } elseif (($haveNode -replace '^v', '') -ne $wantNode) {
        & $add "node.runtime" "warn" "$haveNode installed, .nvmrc wants v$wantNode (install.ps1 replaces it)" ""
    } else {
        & $add "node.runtime" "ok" "$haveNode ($nodeExe)" ""
    }

    # spa_build: the console serves 503 forever (decided once at boot) without a COMPLETE build.
    $webDir = Join-Path $RepoPath "core\console\corvin_console\web-next"
    if (Test-Path -LiteralPath (Join-Path $webDir "package.json")) {
        $distIndex = Join-Path $webDir "dist\index.html"
        if (-not (Test-Path -LiteralPath $distIndex)) {
            & $add "spa.dist" "fail" "no console frontend build ($distIndex)" "run install.ps1 -Repair (rebuilds it)"
        } else {
            $html = ""
            try { $html = Get-Content -LiteralPath $distIndex -Raw -ErrorAction Stop } catch { }
            $missing = @()
            foreach ($mm in [regex]::Matches([string]$html, 'assets/[^"''\s>]+\.js')) {
                if (-not (Test-Path -LiteralPath (Join-Path $webDir ("dist\" + ($mm.Value -replace '/', '\'))))) { $missing += $mm.Value }
            }
            if ($missing.Count -gt 0) {
                & $add "spa.dist" "fail" "dist\index.html references $($missing.Count) missing asset(s), e.g. $($missing[0]) -- a half-finished build" "run install.ps1 -Repair (rebuilds it)"
            } else {
                & $add "spa.dist" "ok" $distIndex ""
            }
        }
    }

    # autostart_task: exists, is enabled and has a trigger, runs THIS install's launcher, the
    # launcher's target exists. A missing task is a FAIL (autostart is not optional); a valid
    # Startup-folder launcher (the documented fallback) keeps it at a warning.
    $startupLauncher = Get-StartupLauncherPath
    $startupOk = $false
    if ($startupLauncher -and (Test-Path -LiteralPath $startupLauncher)) {
        $startupText = ""
        try { $startupText = [string](Get-Content -LiteralPath $startupLauncher -Raw -ErrorAction Stop) } catch { }
        $startupExe = [regex]::Match($startupText, '(?i)([A-Za-z]:\\[^"]*?corvinos-serve\.exe)')
        $startupHome = [regex]::Match($startupText, 'CORVIN_HOME""\)\s*=\s*""([^"]*)""')
        $startupOk = ($startupText -match 'WScript\.Shell') -and
            (-not $startupExe.Success -or (Test-Path -LiteralPath $startupExe.Groups[1].Value)) -and
            (-not $startupHome.Success -or ($startupHome.Groups[1].Value.TrimEnd('\') -eq $CorvinHome.TrimEnd('\')))
    }
    if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {
        if ($startupOk) {
            & $add "svc.autostart" "warn" "the Task Scheduler cmdlets are not available here; the Startup-folder launcher $startupLauncher starts the console at logon" ""
        } else {
            & $add "svc.autostart" "warn" "the Task Scheduler cmdlets are not available here (cannot tell whether the console starts at logon)" ""
        }
    } else {
        $task = $null
        $taskName = "CorvinOS-AutoRestart"
        foreach ($candidate in @("CorvinOS-AutoRestart", "CorvinOS-AutoRestart-$env:USERNAME")) {
            $t = Get-ScheduledTask -TaskName $candidate -TaskPath "\CorvinOS\" -ErrorAction SilentlyContinue
            if ($t) {
                $ownerName = [string]$t.Principal.UserId
                if (-not $ownerName -or $ownerName -eq $env:USERNAME -or $ownerName -eq "$env:USERDOMAIN\$env:USERNAME") {
                    $task = $t; $taskName = $candidate; break
                }
            }
        }
        $vbs = Join-Path $CorvinHome ("bin\" + $taskName + ".vbs")
        if (-not $task) {
            if ($startupOk) {
                & $add "svc.autostart" "warn" "no autostart task; the Startup-folder launcher $startupLauncher starts the console at logon instead" ""
            } else {
                & $add "svc.autostart" "fail" "no autostart task and no Startup-folder launcher: the console will not start at logon" "run install.ps1 (registers the task; falls back to the Startup folder when policy blocks it)"
            }
        } else {
            $wanted = [pscustomobject]@{ Execute = "wscript.exe"; Arguments = ('//B "' + $vbs + '"') }
            $vbsText = ""
            if (Test-Path -LiteralPath $vbs) { try { $vbsText = [string](Get-Content -LiteralPath $vbs -Raw -ErrorAction Stop) } catch { } }
            $exeInVbs = [regex]::Match($vbsText, '(?i)([A-Za-z]:\\[^"]*?corvinos-serve\.exe)')
            $homeInVbs = [regex]::Match($vbsText, 'CORVIN_HOME""\)\s*=\s*""([^"]*)""')
            $armProblem = Get-ScheduledTaskArmProblem -Task $task
            if ($armProblem) {
                & $add "svc.autostart" "fail" "task $taskName will not start at logon: $armProblem" $reinstall
            } elseif (-not (Test-ScheduledTaskActionCurrent -Existing $task -Wanted $wanted)) {
                & $add "svc.autostart" "fail" "task $taskName runs a launcher other than $vbs (checkout moved?)" $reinstall
            } elseif (-not $vbsText) {
                & $add "svc.autostart" "fail" "the launcher $vbs is missing" $reinstall
            } elseif ($exeInVbs.Success -and -not (Test-Path -LiteralPath $exeInVbs.Groups[1].Value)) {
                & $add "svc.autostart" "fail" "the launcher starts $($exeInVbs.Groups[1].Value), which no longer exists" $reinstall
            } elseif ($homeInVbs.Success -and ($homeInVbs.Groups[1].Value.TrimEnd('\') -ne $CorvinHome.TrimEnd('\'))) {
                & $add "svc.autostart" "fail" "the launcher sets CORVIN_HOME=$($homeInVbs.Groups[1].Value), this install uses $CorvinHome" $reinstall
            } elseif ($startupOk) {
                & $add "svc.autostart" "warn" "$taskName ($($task.State)) is fine, but a Startup-folder launcher ($startupLauncher) also starts a console at logon (the second one cannot bind the port)" "run install.ps1 (removes the redundant launcher)"
            } else {
                & $add "svc.autostart" "ok" "$taskName ($($task.State), starts at logon)" ""
            }
        }
    }

    # setup_lock
    if (Test-Path -LiteralPath $SetupLockDir) {
        $lockOwner = 0
        try { $lockOwner = [int](Get-Content -LiteralPath (Join-Path $SetupLockDir "pid") -ErrorAction Stop | Select-Object -First 1) } catch { }
        if ($lockOwner -eq $PID) {
            & $add "env.lock" "ok" "held by this run" ""
        } elseif (Test-SetupLockStale) {
            & $add "env.lock" "fail" "stale lock $SetupLockDir (owner pid $lockOwner is gone)" "run install.ps1 (takes a stale lock over)"
        } else {
            & $add "env.lock" "warn" "another install/update is running (pid $lockOwner)" ""
        }
    } else {
        & $add "env.lock" "ok" "free" ""
    }

    # user_path: new terminals find corvinos-serve only if the uv bin directory is on the USER path
    try {
        $userPath = [string][Environment]::GetEnvironmentVariable("Path", "User")
        $hits = @($userPath -split ';' | Where-Object { $_ } | ForEach-Object {
            [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') } |
            Where-Object { $_ -ieq $UvBin.TrimEnd('\') })
        if ($hits.Count -eq 0) {
            & $add "shell.path" "warn" "$UvBin is not on the user PATH: new terminals will not find corvinos-serve" "uv tool update-shell"
        } elseif ($hits.Count -gt 1) {
            & $add "shell.path" "warn" "$UvBin is on the user PATH $($hits.Count) times" ""
        } else {
            & $add "shell.path" "ok" $UvBin ""
        }
    } catch {
        & $add "shell.path" "warn" "could not read the user PATH: $($_.Exception.Message)" ""
    }

    # console_health
    try {
        $health = Get-ConsoleHealth -TargetPort $Port -TimeoutSeconds 5
        if ($health.Serving) { & $add "http.healthz" "ok" "http://127.0.0.1:$Port/console/ answers" "" }
        elseif ($health.Listening) { & $add "http.healthz" "warn" "port $Port is open but the console does not serve: $($health.Detail)" "restart it" }
        else { & $add "http.healthz" "warn" "the console is not running on port $Port" "corvinos-serve" }
    } catch {
        & $add "http.healthz" "warn" "could not probe port ${Port}: $($_.Exception.Message)" ""
    }

    # execution_policy: only a Group Policy scope cannot be overridden for one window
    try {
        $policyScopes = @(Get-ExecutionPolicy -List | Where-Object {
            $_.Scope -in @("MachinePolicy", "UserPolicy") -and "$($_.ExecutionPolicy)" -in @("Restricted", "AllSigned") })
        if ($policyScopes.Count -gt 0) {
            & $add "env.execution_policy" "warn" "Group Policy ($($policyScopes[0].Scope)) sets $($policyScopes[0].ExecutionPolicy): local scripts need an allow rule or a signature" ""
        } else {
            & $add "env.execution_policy" "ok" "$(Get-ExecutionPolicy)" ""
        }
    } catch { }

    # long_paths
    try {
        $lp = Get-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled -ErrorAction Stop
        if ($lp.LongPathsEnabled -eq 1) { & $add "env.long_paths" "ok" "enabled" "" }
        else { & $add "env.long_paths" "warn" "disabled; the checkout path is $($RepoPath.Length) characters" "Set-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem LongPathsEnabled 1 (admin)" }
    } catch {
        & $add "env.long_paths" "warn" "could not read LongPathsEnabled" ""
    }

    return @($results)
}

function Write-InstallChecks {
    param($Results)
    # The same contract as `install.sh --check` (docs/claude-ref/install-robustness.md): one line per check,
    #   [PASS|FAIL|WARN] <id>: <what was found> [-> repair: <action>]   (only FAIL names a repair)
    # and one summary line; exit 0 healthy (warnings allowed), 1 at least one FAIL.
    $fail = 0; $warn = 0; $ok = 0
    foreach ($r in $Results) {
        switch ($r.Status) {
            "ok"   { $ok++;   Write-Host ("[PASS] {0}: {1}" -f $r.Name, $r.Detail) -ForegroundColor Green }
            "warn" { $warn++
                     if ($r.Fix) { Write-Host ("[WARN] {0}: {1} -- hint: {2}" -f $r.Name, $r.Detail, $r.Fix) -ForegroundColor Yellow }
                     else { Write-Host ("[WARN] {0}: {1}" -f $r.Name, $r.Detail) -ForegroundColor Yellow } }
            default { $fail++
                      $fix = if ($r.Fix) { $r.Fix } else { "install.ps1 -Repair" }
                      Write-Host ("[FAIL] {0}: {1} -> repair: {2}" -f $r.Name, $r.Detail, $fix) -ForegroundColor Red }
        }
    }
    $rc = if ($fail -gt 0) { 1 } else { 0 }
    Write-Host ("check: {0} passed, {1} failed, {2} warnings -> exit {3}" -f $ok, $fail, $warn, $rc) -ForegroundColor Cyan
    return [pscustomobject]@{ Ok = $ok; Warn = $warn; Fail = $fail }
}

# Acts only on FAIL findings, only on things this installer owns, and copies what it
# replaces to a timestamped backup folder first.
function Invoke-InstallRepair {
    param($Findings)
    $failed = @($Findings | Where-Object { $_.Status -eq "fail" } | ForEach-Object { $_.Name })
    $actions = New-Object System.Collections.ArrayList
    $backupDir = Join-Path $CorvinHome "backups\install-repair-$InstallTimestamp"
    $backup = {
        param($Path)
        if (-not (Test-Path -LiteralPath $Path)) { return }
        $null = New-Item -ItemType Directory -Path $backupDir -Force -ErrorAction Stop
        Copy-Item -LiteralPath $Path -Destination (Join-Path $backupDir (Split-Path -Leaf $Path)) -Force -ErrorAction Stop
        $null = $actions.Add("backed up $Path -> $backupDir")
    }

    if ($failed -contains "tool.env" -or $failed -contains "tool.editable") {
        # The tool environment is a cache: rebuilt from the checkout by `uv tool install --force`
        # (phase 9). Remove it first so uv does not trust a half-valid venv. The receipt is kept.
        try {
            & $backup (Join-Path $UvToolDir "uv-receipt.toml")
            Invoke-WithRetry -What "removing the broken tool environment" -Action { Remove-Item -LiteralPath $UvToolDir -Recurse -Force -ErrorAction Stop }
            $null = $actions.Add("removed the broken tool environment $UvToolDir")
        } catch {
            Write-Log -Message "Could not remove $UvToolDir ($($_.Exception.Message)); the reinstall in phase 9 retries" -Level "Warn"
        }
    }
    if ($failed -contains "spa.dist") {
        $script:RepairRebuildWeb = $true
        $null = $actions.Add("the console frontend will be rebuilt")
    }
    if ($failed -contains "svc.autostart") {
        try {
            foreach ($f in @(Get-ChildItem -LiteralPath (Join-Path $CorvinHome "bin") -Filter "CorvinOS-AutoRestart*.vbs" -ErrorAction SilentlyContinue)) {
                & $backup $f.FullName
            }
            $sl = Get-StartupLauncherPath
            if ($sl) { & $backup $sl }
        } catch { }
        $null = $actions.Add("the autostart launcher and task will be re-registered")
    }
    foreach ($a in $actions) { Write-Log -Message "repair: $a" -Level "Info" }
    if ($actions.Count -eq 0) { Write-Log -Message "repair: nothing to rebuild beyond the normal install run" -Level "Info" }
    return @($actions)
}

# -----------------------------------------------------------------------------
# Phase 1: Pre-checks
# -----------------------------------------------------------------------------

Write-Header "Phase 1: Pre-Checks and Prerequisites"

if ($Check -and $Repair) {
    Stop-WithError "-Check and -Repair exclude each other: -Check only reports, -Repair acts." 2 "FAILED (bad arguments)"
}
if ($Check) {
    Write-Log -Message "CHECK -- read-only diagnosis, nothing is changed" -Level "Info"
} elseif ($DryRun) {
    Write-Log -Message "DRY RUN -- no changes will be made" -Level "Info"
} elseif (-not (Enter-SetupLock)) {
    Stop-WithError "Another CorvinOS install/update is running (lock: $SetupLockDir). Wait for it, or delete that folder if it crashed." 2 "FAILED (another install is running)"
}

Write-Step "Checking PowerShell version"
$psVersion = $PSVersionTable.PSVersion
if ($psVersion -lt [version]"5.1") {
    Stop-WithError "PowerShell $psVersion is too old (need 5.1+)" 2
}
Write-Log -Message "PowerShell version: $psVersion" -Level "Success"

Write-Step "Checking Windows version"
$osInfo = Get-CimInstance -ClassName Win32_OperatingSystem
$osVersion = [version]$osInfo.Version
if ($osVersion.Major -lt 10) {
    Stop-WithError "Windows $osVersion is too old (need Windows 10+)" 2
}
Write-Log -Message "Windows version: $osVersion ($($osInfo.Caption))" -Level "Success"

Write-Step "Checking prerequisites"
$missingPrereqs = @()
foreach ($cmd in @("curl")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        $missingPrereqs += $cmd
    }
}
if ($missingPrereqs.Count -gt 0) {
    Stop-WithError "Missing prerequisites: $($missingPrereqs -join ', ')" 2
}
# git is optional: locked-down / Citrix desktops often have none, and the
# source is then fetched as a zip (Phase 5b). It only speeds up later updates.
if (Get-Command git -ErrorAction SilentlyContinue) {
    Write-Log -Message "All prerequisites found" -Level "Success"
} else {
    Write-Log -Message "Prerequisites found (git is absent -- the source will be fetched as a zip)" -Level "Success"
}

# -----------------------------------------------------------------------------
# Phase 2: Path validation
# -----------------------------------------------------------------------------

Write-Header "Phase 2: Path Validation"

Write-Step "Resolving repository path"
# The source is always a local checkout (see .DESCRIPTION): -Editable PATH,
# else the checkout this script sits in. There is no download mode and no
# index mode; anything else stops here, before anything is downloaded.
$CloneHint = "CorvinOS installs only from a local clone of the repository:`n" +
    "  git clone $CorvinRepoUrl.git`n" +
    "  cd CorvinOS`n" +
    "  .\install.ps1"
$EditableMode = -not [string]::IsNullOrWhiteSpace($Editable)
if (-not $EditableMode) {
    if ($PSScriptRoot -and
        (Test-Path -LiteralPath (Join-Path $PSScriptRoot ".corvin_repo")) -and
        (Test-Path -LiteralPath (Join-Path $PSScriptRoot "pyproject.toml"))) {
        $Editable = $PSScriptRoot
        $EditableMode = $true
        Write-Log -Message "Source: this checkout ($PSScriptRoot)" -Level "Info"
    } else {
        Stop-WithError ("install.ps1 must be run from inside a CorvinOS checkout (or pass -Editable <checkout>).`n" + $CloneHint) 4 "FAILED (not a checkout)"
    }
}
if (-not (Test-Path -LiteralPath $Editable -PathType Container)) {
    Stop-WithError ("Repository path does not exist: $Editable`n" + $CloneHint) 4 "FAILED (bad -Editable path)"
}

# Trailing separators must go: uv is handed "<path>[browser]" and
# "C:\repo\[browser]" is not a valid requirement specifier.
$RepoPath = [System.IO.Path]::GetFullPath((Resolve-Path -LiteralPath $Editable).ProviderPath)
if ($RepoPath.Length -gt 3) { $RepoPath = $RepoPath.TrimEnd('\', '/') }
Write-Log -Message "Repository path: $RepoPath" -Level "Success"
# A checkout inside a OneDrive-synced folder (Documents/Desktop redirected by "folder backup")
# also holds .corvin: the audit chain, session ledger, SQLite stores and the node/venv trees.
# The sync client locks and rewrites those files while the console writes them, and its
# placeholders ("files on demand") make reads block on a download. Warn, do not stop: the
# operator may have excluded the folder.
$oneDriveRoots = @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial) | Where-Object { $_ }
$inOneDrive = $RepoPath -match '(?i)[\\/]OneDrive([ -][^\\/]*)?[\\/]' -or
    @($oneDriveRoots | Where-Object { $RepoPath.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) }).Count -gt 0
if ($inOneDrive) {
    Write-Log -Message "The checkout is inside a OneDrive-synced folder ($RepoPath). Sync locks files that CorvinOS writes (audit chain, databases). Prefer a folder outside OneDrive, e.g. C:\corvin, or exclude the folder from sync." -Level "Warn"
}
Write-Log -Message "Mode: EDITABLE (local clone)" -Level "Info"

Write-Step "Verifying CorvinOS repository structure"
$requiredFiles = @(".corvin_repo", "install.ps1", "install.sh", "pyproject.toml", "package.json")
$missingFiles = @($requiredFiles | Where-Object {
    -not (Test-Path -LiteralPath (Join-Path $RepoPath $_))
})
if ($missingFiles.Count -gt 0) {
    Stop-WithError ("Not a CorvinOS checkout -- missing: $($missingFiles -join ', ')`n" + $CloneHint) 4 "FAILED (bad -Editable path)"
}
Write-Log -Message "Repository structure verified" -Level "Success"

# -----------------------------------------------------------------------------
# Phase 3: System requirements
# -----------------------------------------------------------------------------

Write-Header "Phase 3: System Requirements"

Write-Step "Checking available disk space"
# DriveInfo handles UNC and mapped paths; Get-Volume -DriveLetter does not.
try {
    $driveInfo = New-Object System.IO.DriveInfo([System.IO.Path]::GetPathRoot($RepoPath))
    if ($driveInfo.IsReady) {
        $freeGB = [math]::Round($driveInfo.AvailableFreeSpace / 1GB, 2)
        if ($freeGB -lt 0.5) {
            Stop-WithError "Insufficient disk space: ${freeGB}GB available (need 500MB+)" 2
        }
        Write-Log -Message "Available disk space: ${freeGB}GB" -Level "Success"
    }
} catch {
    Write-Log -Message "Could not determine free disk space: $_" -Level "Warn"
}

Write-Step "Checking long path support"
$regPath = "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem"
$longPathEnabled = $false
try {
    $regValue = Get-ItemProperty -Path $regPath -Name LongPathsEnabled -ErrorAction SilentlyContinue
    $longPathEnabled = ($regValue.LongPathsEnabled -eq 1)
} catch { }
if ($longPathEnabled) {
    Write-Log -Message "Long path support enabled" -Level "Success"
} else {
    Write-Log -Message "Long path support disabled (non-critical; deep node_modules paths may fail)" -Level "Warn"
    if ($RepoPath.Length -gt 80) {
        Write-Log -Message "The checkout path is $($RepoPath.Length) characters long and long paths are off: node_modules entries under it can pass the 260-character limit. Use a shorter folder (e.g. C:\corvin) or enable long paths." -Level "Warn"
    }
    Write-Log -Message "To enable (needs admin): Set-ItemProperty -Path '$regPath' -Name LongPathsEnabled -Value 1 -Force" -Level "Info"
}

Write-Step "Checking network connectivity"
try {
    $null = Invoke-WebRequest -Uri "https://github.com" -TimeoutSec 10 -UseBasicParsing -ErrorAction Stop
    Write-Log -Message "Network connectivity verified" -Level "Success"
} catch {
    # Deliberately NOT bypassing certificate validation here. A corporate TLS
    # proxy re-signs traffic with a root that is already in the Windows store,
    # which Invoke-WebRequest uses; disabling validation would hide a real MITM
    # instead of fixing anything.
    Write-Log -Message "Network check failed: $($_.Exception.Message)" -Level "Warn"
    Write-Log -Message "Downloads (uv, Node.js, PyPI) will fail if there is no internet access" -Level "Warn"
}

# -----------------------------------------------------------------------------
# Phase 4: Environment
# -----------------------------------------------------------------------------

Write-Header "Phase 4: Environment Setup"

# ONE runtime root, the one the Python side resolves: $CORVIN_HOME, else
# <checkout>\.corvin -- this script only ever installs from a checkout
# (.corvin_repo is required above), and every paths.py copy
# (corvinOS/shared, corvin_operator/forge/forge, corvin_operator/bridges/shared,
# core/paths/tenant.py) answers <checkout>\.corvin for a checkout whether or
# not the directory exists yet. Until 2026-10-21 (fresh-system review, round
# 2) this picked ~\.corvin on a FRESH clone ("adopt the repo-local root only if
# it already exists"): the installer prepared ~\.corvin, the scheduled task
# started the console with no CORVIN_HOME, Python resolved <checkout>\.corvin,
# and the install ran on two roots -- the Windows twin of the Linux F10 split.
$RepoLocalCorvinHome = Join-Path $RepoPath ".corvin"
$CorvinHome = if ($env:CORVIN_HOME) { $env:CORVIN_HOME } else { $RepoLocalCorvinHome }
$NodeRoot = Join-Path $CorvinHome "node"
# uv-installer.ps1 installs into %USERPROFILE%\.local\bin (or UV_INSTALL_DIR).
$UvBin    = Join-Path $env:USERPROFILE ".local\bin"
$CargoBin = Join-Path $env:USERPROFILE ".cargo\bin"
# The tool venv `uv tool install` writes to. It lives under APPDATA, NOT under
# CORVIN_HOME, so nothing that keys on CorvinHome ever sees a process running
# from it -- and on Windows a single running process there makes `--force`
# reinstall fail outright with "Access is denied" (see phase 9).
$UvToolDir = if ($env:UV_TOOL_DIR) {
    Join-Path $env:UV_TOOL_DIR $PackageName
} else {
    Join-Path $env:APPDATA "uv\tools\$PackageName"
}

Write-Step "Preparing CORVIN_HOME"
if (-not (Test-Path -LiteralPath $CorvinHome)) {
    if ($DryRun) {
        Write-Log -Message "[DRY RUN] Would create $CorvinHome" -Level "Info"
    } else {
        $null = New-Item -ItemType Directory -Path $CorvinHome -Force -ErrorAction Stop
        Write-Log -Message "Created CORVIN_HOME: $CorvinHome" -Level "Success"
    }
} else {
    Write-Log -Message "CORVIN_HOME exists: $CorvinHome" -Level "Info"
}
$env:CORVIN_HOME = $CorvinHome
$env:CORVIN_INSTALL_LOG = $MainLogFile
$env:UV_INSTALL_DIR = $UvBin

Write-Step "Extending PATH for this session"
# Node.js on Windows ships node.exe / npm.cmd at the archive ROOT -- there is no
# bin/ subdirectory as on Linux/macOS.
$pathEntries = @($UvBin, $CargoBin, $NodeRoot) + @($env:PATH -split ';')
$env:PATH = (@($pathEntries | Where-Object { $_ }) | Select-Object -Unique) -join ';'
Write-Log -Message "PATH prepended with: $UvBin; $CargoBin; $NodeRoot" -Level "Success"
$null = Initialize-SystemProxyEnv

if ($Check) {
    Write-Header "Check: installation health"
    $checkResults = @()
    try {
        $checkResults = @(Get-InstallChecks)
    } catch {
        Write-Log -Message "The diagnosis could not run: $($_.Exception.Message)" -Level "Error"
        Write-Summary -Status "CHECK COULD NOT RUN" -ExitCode 2
        exit 2
    }
    $checkCounts = Write-InstallChecks -Results $checkResults
    if ($checkCounts.Fail -gt 0) {
        Write-Summary -Status "CHECK FAILED ($($checkCounts.Fail) failure(s)) -- run: .\install.ps1 -Repair" -ExitCode 1
        exit 1
    }
    Write-Summary -Status "CHECK PASSED ($($checkCounts.Warn) warning(s))" -ExitCode 0
    exit 0
}

$script:RepairRebuildWeb = $false
$script:PreRepairFindings = @()
if ($Repair) {
    Write-Header "Repair: diagnosing before changing anything"
    $script:PreRepairFindings = @(Get-InstallChecks)
    $null = Write-InstallChecks -Results $script:PreRepairFindings
}

# -----------------------------------------------------------------------------
# Phase 5: Stale-state detection
# -----------------------------------------------------------------------------

Write-Header "Phase 5: Stale-State Detection"

Write-Step "Checking for running CorvinOS processes"
$hostProcess = $null
try {
    # Scoped ON PURPOSE. An earlier revision force-killed every python.exe,
    # node.exe and uv.exe on the machine, which takes out editors, language
    # servers and unrelated work. Only processes that ARE CorvinOS (by name),
    # that run FROM CorvinHome, or that run from the corvinos TOOL VENV qualify.
    #
    # That third clause is the one phase 9 depends on. A long-lived bridge
    # (`<tool venv>\Scripts\python.exe corvin_operator\bridges\shared\adapter.py`)
    # is named "python", so the name test misses it, and it lives under APPDATA,
    # so the CorvinHome test misses it too -- while holding the very directory
    # `uv tool install --force` has to delete. Measured 2026-09-18: two such
    # processes, and the install died with
    # "failed to remove directory ...\corvinos\Scripts: Access is denied".
    #
    # And only THIS user's: on a multi-session host another user's
    # corvinos-serve.exe matches by name, and an elevated run could kill it.
    $candidates = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Id -ne $PID -and (
            $_.ProcessName -like 'corvin*' -or
            ($_.Path -and $_.Path.StartsWith($CorvinHome, [StringComparison]::OrdinalIgnoreCase)) -or
            ($_.Path -and $_.Path.StartsWith($UvToolDir, [StringComparison]::OrdinalIgnoreCase))
        )
    } | Where-Object { Test-ProcessOwnedByMe -ProcessId $_.Id })

    # Run from inside CorvinOS (a chat, its terminal, an agent), the tree kill
    # below takes this installer down with its host: the install stops half-way
    # and nothing says why (observed 2026-11-26). Refuse before stopping anything.
    $ancestors = @(Get-AncestorProcessId)
    $hostProcess = $candidates | Where-Object { $ancestors -contains $_.Id } | Select-Object -First 1
    if ($hostProcess -and -not $DryRun) { $candidates = @() }

    if ($candidates.Count -gt 0) {
        Write-Log -Message "Found $($candidates.Count) CorvinOS process(es) holding file locks" -Level "Warn"
        foreach ($proc in $candidates) {
            if ($DryRun) {
                Write-Log -Message "[DRY RUN] Would stop $($proc.ProcessName) (PID $($proc.Id))" -Level "Info"
            } else {
                Write-Log -Message "Stopping $($proc.ProcessName) (PID $($proc.Id))" -Level "Info"
                # /T -- the tree. corvinos-serve BLOCKS on a uvicorn child, and
                # that child is the one holding the console port; stopping the
                # parent alone orphans a listener that then reads to phase 13 as
                # "a console is already serving" while running the OLD code.
                $previousPreference = $ErrorActionPreference
                $ErrorActionPreference = "Continue"
                try { $null = & taskkill.exe /PID $proc.Id /T /F 2>&1 } catch { } finally { $ErrorActionPreference = $previousPreference }
                Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
            }
        }
    } else {
        Write-Log -Message "No CorvinOS processes running" -Level "Success"
    }

    # The tree kill above only reaches children of a process we could name. A
    # console orphaned by an earlier run has no CorvinOS-named ancestor left, so
    # it is found by who owns the port instead -- and only stopped if it really
    # is ours (Test-IsCorvinConsoleProcess).
    if (-not $DryRun -and -not $hostProcess) {
        $orphans = Stop-ConsoleOnPort -TargetPort $Port
        if ($orphans -gt 0) {
            Write-Log -Message "Stopped $orphans orphaned console process(es) on port $Port" -Level "Info"
        }
    }
} catch {
    Write-Log -Message "Process check failed: $_" -Level "Warn"
}
if ($hostProcess -and -not $DryRun) {
    Stop-WithError ("This installer was started from inside the running CorvinOS " +
        "($($hostProcess.ProcessName), PID $($hostProcess.Id)). Stopping it would stop this installer too.`n" +
        "  Open a separate PowerShell window and run the installer there.") 1 "FAILED (started from inside CorvinOS)"
}

Write-Step "Cleaning leftovers of interrupted runs"
# A run killed mid-way leaves its Node zip / staging directory / uv installer in TEMP (tens of MB each).
# Only items older than a day and not of this run are touched.
if (-not $DryRun) {
    try {
        $cutoff = (Get-Date).AddDays(-1)
        $leftovers = @(Get-ChildItem -LiteralPath $env:TEMP -Force -ErrorAction SilentlyContinue | Where-Object {
            $_.LastWriteTime -lt $cutoff -and (
                $_.Name -like 'corvinos-node-*' -or $_.Name -like 'node-v*-win-*.zip' -or
                $_.Name -like 'node-v*-SHASUMS256-*.txt' -or $_.Name -like 'uv-installer-*.ps1')
        })
        foreach ($item in $leftovers) { Remove-Item -LiteralPath $item.FullName -Recurse -Force -ErrorAction SilentlyContinue }
        Write-Log -Message "Removed $($leftovers.Count) leftover temp item(s)" -Level "Info"
    } catch {
        Write-Log -Message "Temp cleanup skipped: $($_.Exception.Message)" -Level "Debug"
    }
    # A checkout downloaded as a zip in a browser carries the Zone.Identifier (mark of the web) on every
    # file: with a RemoteSigned policy update.ps1 and scripts\*.ps1 then refuse to run later
    # ("not digitally signed"). This script already runs, so unblock its siblings. Best effort.
    try {
        foreach ($dir in @($RepoPath, (Join-Path $RepoPath "scripts"))) {
            if (Test-Path -LiteralPath $dir) {
                Get-ChildItem -LiteralPath $dir -Filter *.ps1 -File -ErrorAction SilentlyContinue |
                    Unblock-File -ErrorAction SilentlyContinue
            }
        }
    } catch { }
}

if ($Repair -and -not $DryRun) {
    Write-Log -Message "Repairing unhealthy parts (user data is never touched)" -Level "Info"
    $null = Invoke-InstallRepair -Findings $script:PreRepairFindings
}

Write-Step "Checking for conflicting HTTP packages"
if (Get-Command pip -ErrorAction SilentlyContinue) {
    try {
        $pipList = & pip list 2>&1
        $dupes = @("httpcore2", "httpx2") | Where-Object {
            $pipList | Select-String -SimpleMatch $_ -Quiet
        }
        if ($dupes.Count -gt 0) {
            Write-Log -Message "Conflicting packages present ($($dupes -join ', ')) -- these break A2A connectivity" -Level "Warn"
            foreach ($pkg in $dupes) {
                if ($DryRun) {
                    Write-Log -Message "[DRY RUN] Would uninstall $pkg" -Level "Info"
                } else {
                    $null = Invoke-Native -FilePath "pip" -Arguments @("uninstall", $pkg, "-y") -IgnoreExitCode
                    Write-Log -Message "Removed $pkg" -Level "Success"
                }
            }
        } else {
            Write-Log -Message "No conflicting HTTP packages found" -Level "Success"
        }
    } catch {
        Write-Log -Message "Could not inspect pip packages: $_" -Level "Warn"
    }
} else {
    Write-Log -Message "pip not on PATH (expected -- uv manages its own Python); skipping" -Level "Info"
}

# -----------------------------------------------------------------------------
# Phase 6: Bootstrap uv
# -----------------------------------------------------------------------------

Write-Header "Phase 6: Bootstrap uv (Python Manager)"

Write-Step "Ensuring uv is installed"
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
$uvVersionText = if ($uvCmd -and $uvCmd.Source) { Get-ToolVersionOrNull -Exe $uvCmd.Source } else { $null }
if ($uvCmd -and -not $uvVersionText) {
    # On disk but it does not start (truncated by an interrupted run, quarantined by antivirus).
    # Treating it as installed would fail much later, in phase 9, with a message that names uv.exe
    # only as "not recognised". Move it aside (never delete: it may be the user's own) and fetch a clean one.
    Write-Log -Message "uv at $($uvCmd.Source) does not run -- replacing it" -Level "Warn"
    if (-not $DryRun -and $uvCmd.Source -and (Test-Path -LiteralPath $uvCmd.Source)) {
        try { Move-Item -LiteralPath $uvCmd.Source -Destination ("{0}.broken-{1}" -f $uvCmd.Source, $InstallTimestamp) -Force -ErrorAction Stop }
        catch { Write-Log -Message "Could not move the broken uv aside: $($_.Exception.Message)" -Level "Warn" }
    }
    $uvCmd = $null
}
if ($uvCmd) {
    Write-Log -Message "uv already installed: $uvVersionText ($($uvCmd.Source))" -Level "Success"
} elseif ($DryRun) {
    Write-Log -Message "[DRY RUN] Would download and run $UvInstallerUrl" -Level "Info"
} else {
    $uvInstallerPath = Join-Path $env:TEMP "uv-installer-$UvVersion-$InstallTimestamp.ps1"
    try {
        Write-Log -Message "Downloading uv $UvVersion installer..." -Level "Info"
        Invoke-DownloadWithRetry -Uri $UvInstallerUrl -OutFile $uvInstallerPath -TimeoutSeconds 120

        # Verify BEFORE executing: this script is about to be run as code.
        $hash = (Get-FileHash -Path $uvInstallerPath -Algorithm SHA256).Hash
        if ($hash -ne $UvInstallerSha256.ToUpper()) {
            Remove-Item -LiteralPath $uvInstallerPath -Force -ErrorAction SilentlyContinue
            Stop-WithError "uv installer SHA256 mismatch (expected $UvInstallerSha256, got $($hash.ToLower())) -- refusing to run it" 1 "FAILED (supply-chain check)"
        }
        Write-Log -Message "uv installer checksum verified" -Level "Success"

        Write-Log -Message "Running uv installer..." -Level "Info"
        $null = Invoke-Native -FilePath "powershell" `
            -Arguments @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $uvInstallerPath)
    } catch {
        Stop-WithError ("uv installation failed: $_" + (Get-PolicyBlockHint "$_")) 1
    } finally {
        Remove-Item -LiteralPath $uvInstallerPath -Force -ErrorAction SilentlyContinue
    }

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Stop-WithError "uv is not on PATH after install (looked in $UvBin). Open a new terminal and re-run." 1
    }
    Write-Log -Message "uv installed" -Level "Success"
}

# -----------------------------------------------------------------------------
# Phase 7: Bootstrap Node.js
# -----------------------------------------------------------------------------

Write-Header "Phase 7: Bootstrap Node.js Runtime"

Write-Step "Ensuring Node.js is installed"
$nvmrcPath = Join-Path $RepoPath ".nvmrc"
$nodeVersion = if (Test-Path -LiteralPath $nvmrcPath) {
    ((Get-Content -LiteralPath $nvmrcPath -Raw).Trim() -replace '^v', '')
} else {
    $DefaultNodeVersion
}
# Windows on ARM: Node ships a native win-arm64 zip with its own line in SHASUMS256.txt; the x64 zip would run only under
# emulation (not at all on older Windows 10 on ARM). Get-NativeWindowsArch looks past an emulated shell's environment.
$nodeArch = Get-NativeWindowsArch
$nodeExe  = Join-Path $NodeRoot "node.exe"

$nodeInstalled = $false
if (Test-Path -LiteralPath $nodeExe) {
    $installedNodeVersion = ([string](Get-ToolVersionOrNull -Exe $nodeExe)) -replace '^v', ''
    if (-not $installedNodeVersion) {
        Write-Log -Message "Node.js at $nodeExe does not run -- replacing it" -Level "Warn"
    } elseif ($installedNodeVersion -eq $nodeVersion) {
        Write-Log -Message "Node.js v$nodeVersion already installed at $NodeRoot" -Level "Success"
        $nodeInstalled = $true
    } else {
        Write-Log -Message "Node.js v$installedNodeVersion present but v$nodeVersion requested -- replacing" -Level "Info"
    }
}

if (-not $nodeInstalled) {
    $nodeUrl = "https://nodejs.org/dist/v$nodeVersion/node-v$nodeVersion-win-$nodeArch.zip"
    if ($DryRun) {
        Write-Log -Message "[DRY RUN] Would download and extract $nodeUrl" -Level "Info"
    } else {
        # Extract into a run-unique staging directory. Extracting straight into
        # $env:TEMP and renaming to "node" collides with leftovers from a
        # previous run and fails the whole phase.
        $nodeStage = Join-Path $env:TEMP "corvinos-node-$InstallTimestamp"
        $nodeZip   = Join-Path $env:TEMP "node-v$nodeVersion-win-$nodeArch-$InstallTimestamp.zip"
        try {
            Write-Log -Message "Downloading Node.js v$nodeVersion ($nodeArch)..." -Level "Info"
            Invoke-DownloadWithRetry -Uri $nodeUrl -OutFile $nodeZip -TimeoutSeconds 300

            # Verify BEFORE extracting: node.exe from this zip runs every bridge.
            # The version comes from .nvmrc, so there is no pinned hash; check it
            # against the release's SHASUMS256.txt (fetched over TLS, like uv).
            $nodeSums = Join-Path $env:TEMP "node-v$nodeVersion-SHASUMS256-$InstallTimestamp.txt"
            try {
                Invoke-DownloadWithRetry -Uri "https://nodejs.org/dist/v$nodeVersion/SHASUMS256.txt" `
                    -OutFile $nodeSums -TimeoutSeconds 60
                $nodeZipName = "node-v$nodeVersion-win-$nodeArch.zip"
                $expectedNodeSha = $null
                foreach ($line in (Get-Content -LiteralPath $nodeSums)) {
                    $parts = $line.Trim() -split '\s+'
                    if ($parts.Count -eq 2 -and $parts[1] -eq $nodeZipName) { $expectedNodeSha = $parts[0]; break }
                }
            } finally {
                Remove-Item -LiteralPath $nodeSums -Force -ErrorAction SilentlyContinue
            }
            if (-not $expectedNodeSha) {
                throw "no SHA256 for $nodeZipName in SHASUMS256.txt -- refusing to extract it"
            }
            $nodeHash = (Get-FileHash -LiteralPath $nodeZip -Algorithm SHA256).Hash
            if ($nodeHash -ne $expectedNodeSha.ToUpper()) {
                throw "Node.js SHA256 mismatch (expected $($expectedNodeSha.ToLower()), got $($nodeHash.ToLower())) -- refusing to extract it"
            }
            Write-Log -Message "Node.js checksum verified" -Level "Success"

            Write-Log -Message "Extracting Node.js..." -Level "Info"
            $null = New-Item -ItemType Directory -Path $nodeStage -Force -ErrorAction Stop
            Expand-Archive -LiteralPath $nodeZip -DestinationPath $nodeStage -Force -ErrorAction Stop

            $extracted = @(Get-ChildItem -LiteralPath $nodeStage -Directory)
            if ($extracted.Count -ne 1) {
                throw "unexpected Node.js archive layout ($($extracted.Count) top-level directories)"
            }

            if (Test-Path -LiteralPath $NodeRoot) {
                Invoke-WithRetry -What "removing the old Node.js" -Action { Remove-Item -LiteralPath $NodeRoot -Recurse -Force -ErrorAction Stop }
            }
            Invoke-WithRetry -What "moving Node.js into place" -Action { Move-Item -LiteralPath $extracted[0].FullName -Destination $NodeRoot -Force -ErrorAction Stop }

            if (-not (Test-Path -LiteralPath $nodeExe)) {
                throw "node.exe not found at $nodeExe after extraction"
            }
            $verifiedVersion = ((& $nodeExe --version 2>&1) -join '').Trim()
            Write-Log -Message "Node.js $verifiedVersion installed at $NodeRoot" -Level "Success"
        } catch {
            Stop-WithError ("Node.js installation failed: $_" + (Get-PolicyBlockHint "$_")) 1
        } finally {
            Remove-Item -LiteralPath $nodeZip -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $nodeStage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

# -----------------------------------------------------------------------------
# Phase 8: Claude Code detection
# -----------------------------------------------------------------------------

Write-Header "Phase 8: Claude Code Detection"

Write-Step "Detecting Claude Code"
if ($NoClaudeCode) {
    Write-Log -Message "Skipped (-NoClaudeCode)" -Level "Info"
} else {
    $claudeCmd = Get-Command claude -ErrorAction SilentlyContinue
    if ($claudeCmd) {
        Write-Log -Message "Claude Code found at $($claudeCmd.Source)" -Level "Success"
    } else {
        # Not auto-executed: piping a remote script into the shell is exactly
        # the pattern the pinned+checksummed uv bootstrap above exists to avoid.
        Write-Log -Message "Claude Code not found (optional -- the ClaudeCodeEngine worker needs it)" -Level "Warn"
        Write-Log -Message "To install: irm https://claude.ai/install.ps1 | iex" -Level "Info"
    }
}

# Versions come from uv.lock, so the same commit installs the same dependencies.
# If the lock cannot be exported, the caller installs without it and says so.
# Mirrors _uv_lock_constraints in install.sh/update.sh.
# KEEP THIS FUNCTION BYTE-IDENTICAL in install.ps1 and update.ps1.
function Get-UvLockConstraints {
    param(
        [Parameter(Mandatory = $true)][string]$UvCommand,
        [Parameter(Mandatory = $true)][string]$RepoDir,
        [Parameter(Mandatory = $true)][string]$OutFile
    )
    $out = $null
    $ok = $false
    Push-Location -LiteralPath $RepoDir
    try {
        $out = & $UvCommand @("export", "--quiet", "--frozen", "--no-hashes", "--no-emit-project", "--all-extras", "--format", "requirements-txt") 2>$null
        $ok = ($LASTEXITCODE -eq 0)
    } catch {
        $ok = $false
    } finally {
        Pop-Location
    }
    if (-not $ok -or -not $out) { return $false }
    # ASCII: requirements-txt lines are pinned package==version specs (always
    # ASCII), and this avoids Set-Content's BOM on PS 5.1's default/utf8 encoding,
    # which uv's constraints parser does not expect.
    Set-Content -LiteralPath $OutFile -Value $out -Encoding ascii -ErrorAction SilentlyContinue
    return ((Test-Path -LiteralPath $OutFile) -and ((Get-Item -LiteralPath $OutFile).Length -gt 0))
}

# -----------------------------------------------------------------------------
# Phase 9: Install the corvinos package
# -----------------------------------------------------------------------------

Write-Header "Phase 9: Install CorvinOS Package"

Write-Step "Installing corvinos via uv"
# Built as an argument ARRAY. The previous revision used
# Invoke-Expression "uv tool install --force corvinos>=2.0.0", where PowerShell
# parses '>' as a redirection operator and wrote uv's output into a file named
# '=2.0.0' -- so the version floor was silently dropped.
# The Python range is pinned: uv would otherwise take the newest interpreter on
# the machine, and the voice dependency onnxruntime publishes no wheel for 3.15
# yet -- the whole install then fails to resolve. Same range in update.ps1,
# install.sh and update.sh.
$uvConstraintsFile = Join-Path $LogDir "uv-constraints.txt"
$uvArgs = @("tool", "install", "--force", "--python", ">=3.11,<3.15")
if (Get-UvLockConstraints -UvCommand "uv" -RepoDir $RepoPath -OutFile $uvConstraintsFile) {
    $uvArgs += @("--constraints", $uvConstraintsFile)
} else {
    Write-Log -Message "uv.lock could not be read - installing the newest matching versions instead" -Level "Warn"
}
$uvArgs += @("--editable", ("{0}[browser]" -f $RepoPath))

if ($DryRun) {
    Write-Log -Message "[DRY RUN] Would run: uv $($uvArgs -join ' ')" -Level "Info"
} else {
    Write-Log -Message "Running: uv $($uvArgs -join ' ')" -Level "Info"
    Write-Log -Message "This can take several minutes on a first install..." -Level "Info"

    $installAttempt = 0
    while ($true) {
        $installAttempt++
        try {
            $null = Invoke-Native -FilePath "uv" -Arguments $uvArgs
            Write-Log -Message "corvinos installed" -Level "Success"
            break
        } catch {
            $failure = [string]$_
            # On Windows the ENTIRE install fails if any process still runs from
            # the tool venv -- uv deletes that directory and an open image cannot
            # be removed. Phase 5 stops the ones it can see; one started since
            # then (or one whose path it could not read) lands here, where the
            # error names the cause, so it is resolved and retried once instead
            # of ending the run with a bare "Access is denied".
            $isLock = $failure -match 'Access is denied|os error 5|failed to remove directory|being used by another process'
            if ($isLock -and $installAttempt -eq 1) {
                Write-Log -Message "The tool directory is locked by a running process -- stopping it and retrying once" -Level "Warn"
                $freed = Stop-ToolVenvProcess
                Write-Log -Message "Stopped $freed process(es) holding $UvToolDir" -Level "Info"
                Start-Sleep -Seconds 2
                continue
            }
            if ($isLock) {
                Write-Log -Message "$UvToolDir is still locked. Close every CorvinOS process and any terminal running one, then re-run." -Level "Error"
            }
            Stop-WithError ("corvinos installation failed: $failure" + (Get-PolicyBlockHint $failure)) 1
        }
    }

    # Persists the uv tool bin directory on the user PATH for future terminals.
    $null = Invoke-Native -FilePath "uv" -Arguments @("tool", "update-shell") -IgnoreExitCode

    if (-not (Get-Command corvinos-serve -ErrorAction SilentlyContinue)) {
        Stop-WithError "install succeeded but 'corvinos-serve' is not on PATH (looked in $UvBin) -- open a new terminal and re-run" 1
    }
    Write-Log -Message "corvinos-serve is on PATH" -Level "Success"
}

# -----------------------------------------------------------------------------
# Phase 10: Component bootstrap
# -----------------------------------------------------------------------------

Write-Header "Phase 10: Bootstrap Components"

Write-Step "Checking component bootstrap scripts"
# DELIBERATELY NOT EXECUTED ON WINDOWS. core/{console,gateway,compliance}/bootstrap.sh
# each drive their venv through "${VENV_DIR}/bin/python", which only exists on
# POSIX -- a Windows venv puts the interpreter in Scripts/. Their _venv_usable()
# probe therefore always fails, and the recreate guard fires on the pyvenv.cfg
# that a perfectly good Windows venv has: the script would DELETE a working venv
# and then abort with "no usable pip". Running them here is destructive, not
# merely useless. The corvinos package installed in Phase 9 already carries these
# dependencies, so nothing is missing on Windows.
$componentScripts = @(
    "core/console/bootstrap.sh",
    "core/gateway/bootstrap.sh",
    "core/compliance/bootstrap.sh"
) | Where-Object { Test-Path -LiteralPath (Join-Path $RepoPath $_) }

if ($componentScripts.Count -gt 0) {
    Write-Log -Message "Skipping $($componentScripts.Count) POSIX-only bootstrap script(s) -- they assume a bin/python venv layout" -Level "Info"
    Write-Log -Message "Dependencies come from the corvinos package instead. For the POSIX venvs use install.sh under WSL." -Level "Info"
} else {
    Write-Log -Message "No component bootstrap scripts present" -Level "Info"
}

# -----------------------------------------------------------------------------
# Phase 10b: Build the console SPA
# -----------------------------------------------------------------------------
#
# THE CONSOLE UI DOES NOT EXIST UNTIL THIS RUNS. web-next/dist is gitignored and
# is not tracked, so a fresh clone installed with -Editable has no SPA at all:
# mount_static() then registers the 503 "build failed" fallback instead of the
# SPA mount and decides that ONCE, at boot.
#
# Until 2026-09-18 this phase did not exist and the only build path was the
# auto-build inside the server's own lifespan: capture_output=True, a 300s cap
# for `npm install` plus `npm run build` (the build alone measures ~105s here),
# and its failure surfaced as one log line while the installer went on to report
# SUCCESS and open a browser onto a dead console. Building here instead makes
# the failure loud, diagnosable and fixable before anything is started.

Write-Header "Phase 10b: Build the Console SPA"

# A build older than its sources (code updated, dist\ kept) lacks the new pages:
# a plugin is registered and its sidebar entry opens nothing.
function Test-SpaStale {
    param([string]$WebDir)
    $index = Join-Path $WebDir "dist\index.html"
    if (-not (Test-Path -LiteralPath $index)) { return $false }
    $built = (Get-Item -LiteralPath $index).LastWriteTimeUtc
    $sources = @("src", "public", "index.html", "package.json", "package-lock.json", "vite.config.ts") |
        ForEach-Object { Join-Path $WebDir $_ } | Where-Object { Test-Path -LiteralPath $_ }
    if (-not $sources) { return $false }
    return [bool](Get-ChildItem -LiteralPath $sources -Recurse -File | Where-Object { $_.LastWriteTimeUtc -gt $built } | Select-Object -First 1)
}

Write-Step "Building the console frontend"

# The directory the RUNNING console will serve from: the clone (editable install).
$WebNextDir = Join-Path $RepoPath "core\console\corvin_console\web-next"
$WebDistIndex = Join-Path $WebNextDir "dist\index.html"

if ($DryRun) {
    Write-Log -Message "[DRY RUN] Would run npm install + npm run build in $WebNextDir" -Level "Info"
} elseif (-not (Test-Path -LiteralPath (Join-Path $WebNextDir "package.json"))) {
    Write-Log -Message "No web-next/package.json under $RepoPath -- skipping the SPA build" -Level "Warn"
} elseif ((Test-Path -LiteralPath $WebDistIndex) -and -not $RebuildWeb -and -not $script:RepairRebuildWeb -and -not (Test-SpaStale -WebDir $WebNextDir)) {
    Write-Log -Message "SPA already built ($WebDistIndex) -- re-run with -RebuildWeb to force" -Level "Success"
} else {
    # npm.cmd sits at the ROOT of the Windows Node archive, next to node.exe.
    $npmCmd = Join-Path $NodeRoot "npm.cmd"
    if (-not (Test-Path -LiteralPath $npmCmd)) {
        $fallbackNpm = Get-Command npm -ErrorAction SilentlyContinue
        if ($fallbackNpm) {
            $npmCmd = $fallbackNpm.Source
            Write-Log -Message "Using npm from PATH: $npmCmd" -Level "Info"
        } else {
            Stop-WithError "npm not found (looked for $npmCmd and on PATH) -- cannot build the console SPA" 2 "FAILED (no npm)"
        }
    }

    # rollup peaks well above Node's default old-space on this bundle; an OOM
    # here looks like an unexplained non-zero exit. A cap is not a reservation,
    # so raising it is safe on a small machine.
    if (-not $env:NODE_OPTIONS) { $env:NODE_OPTIONS = "--max-old-space-size=4096" }

    $depsPresent = Test-Path -LiteralPath (Join-Path $WebNextDir "node_modules")
    $lockPresent = Test-Path -LiteralPath (Join-Path $WebNextDir "package-lock.json")

    function Install-WebDeps {
        # `npm ci` is reproducible but DELETES node_modules first; it is only
        # correct with a lockfile. Without one it errors out, so fall back.
        $verb = if ($lockPresent) { @("ci") } else { @("install") }
        Write-Log -Message "Running npm $($verb -join ' ') in $WebNextDir (this can take several minutes)..." -Level "Info"
        $r = Invoke-NativeTimed -FilePath $npmCmd -Arguments $verb `
            -WorkingDirectory $WebNextDir -TimeoutSeconds 900
        if ($r.TimedOut) {
            Write-Log -Message "npm $($verb -join ' ') timed out after 900s" -Level "Warn"
        } elseif (($null -ne $r.ExitCode) -and ($r.ExitCode -ne 0)) {
            Write-Log -Message "npm $($verb -join ' ') exited with code $($r.ExitCode)" -Level "Warn"
        } else {
            Write-Log -Message "Frontend dependencies installed" -Level "Success"
        }
        return $r
    }

    function Build-WebBundle {
        Write-Log -Message "Running npm run build in $WebNextDir..." -Level "Info"
        return Invoke-NativeTimed -FilePath $npmCmd -Arguments @("run", "build") `
            -WorkingDirectory $WebNextDir -TimeoutSeconds 1800
    }

    $installResult = $null
    if (-not $depsPresent) { $installResult = Install-WebDeps }

    $buildResult = Build-WebBundle

    # A stale or partial node_modules is the common cause of a first-build
    # failure (an interrupted earlier install, or a dependency added since).
    # Retry ONCE with a dependency install -- but only if we have not just run
    # one, so a genuinely broken build fails in one pass instead of two.
    $buildFailed = ($null -ne $buildResult.ExitCode) -and ($buildResult.ExitCode -ne 0)
    if ($buildFailed -and ($null -eq $installResult)) {
        Write-Log -Message "Build failed with node_modules already present -- reinstalling dependencies and retrying once" -Level "Warn"
        $installResult = Install-WebDeps
        $buildResult = Build-WebBundle
        $buildFailed = ($null -ne $buildResult.ExitCode) -and ($buildResult.ExitCode -ne 0)
    }

    # `npm run build` is `tsc -b && vite build`: a type error in ONE panel
    # stops the whole bundle, although vite (esbuild) would emit a working one.
    # update.sh builds past it for the same reason; do it here too, loudly.
    # Relative script path + WorkingDirectory: Start-Process (5.1) does not
    # quote ArgumentList items, so a profile path with a space would split.
    $viteJs = Join-Path $WebNextDir "node_modules\vite\bin\vite.js"
    $nodeForBuild = if (Test-Path -LiteralPath $nodeExe) { $nodeExe } else { [string](Get-Command node -ErrorAction SilentlyContinue).Source }
    if ($buildFailed -and -not $buildResult.TimedOut -and $nodeForBuild -and (Test-Path -LiteralPath $viteJs) -and
        (@($buildResult.Output | Where-Object { [string]$_ -match 'error TS\d+' }).Count -gt 0)) {
        Write-Log -Message "The type check (tsc -b) failed -- building with vite alone; fix the type errors in the log" -Level "Warn"
        $buildResult = Invoke-NativeTimed -FilePath $nodeForBuild -Arguments @("node_modules\vite\bin\vite.js", "build") `
            -WorkingDirectory $WebNextDir -TimeoutSeconds 1800
        $buildFailed = ($null -ne $buildResult.ExitCode) -and ($buildResult.ExitCode -ne 0)
    }

    if ($buildResult.TimedOut) {
        Stop-WithError ("The console SPA build timed out after 1800s.`n" +
            "  Build it by hand to see where it stalls:`n" +
            "    cd $WebNextDir`n    npm install`n    npm run build`n" +
            "  (full output: $DebugLogFile)") 1 "FAILED (SPA build timed out)"
    }
    if ($buildFailed) {
        Stop-WithError ("The console SPA build failed (exit $($buildResult.ExitCode)).`n" +
            "  The corvinos package IS installed -- only the browser UI is missing.`n" +
            "  Last lines:`n$($buildResult.Tail)`n" +
            "  Retry with:  cd $WebNextDir; npm install; npm run build`n" +
            "  (full output: $DebugLogFile)") 1 "FAILED (SPA build)"
    }

    # "Exit 0" is not the same as "there is a bundle". vite EMPTIES dist/ before
    # writing it, so a half-finished run leaves the directory present and empty
    # -- which every dist.exists() style probe reads as built.
    $builtAssets = @()
    if (Test-Path -LiteralPath (Join-Path $WebNextDir "dist\assets")) {
        $builtAssets = @(Get-ChildItem -LiteralPath (Join-Path $WebNextDir "dist\assets") `
            -Filter "*.js" -ErrorAction SilentlyContinue)
    }
    if ((-not (Test-Path -LiteralPath $WebDistIndex)) -or $builtAssets.Count -eq 0) {
        Stop-WithError ("npm run build reported success but produced no bundle " +
            "(index.html present: $(Test-Path -LiteralPath $WebDistIndex), " +
            "assets/*.js: $($builtAssets.Count)) -- refusing to start a console with no UI") 1 "FAILED (empty SPA build)"
    }
    Write-Log -Message "Console SPA built ($($builtAssets.Count) JS asset(s) in dist/assets)" -Level "Success"
}

# -----------------------------------------------------------------------------
# Phase 11: Optional provisioning
# -----------------------------------------------------------------------------

Write-Header "Phase 11: Voice and Service Provisioning"

Write-Step "Provisioning voice and services"
if (-not $Provision) {
    Write-Log -Message "Skipped (downloads models and takes minutes). Run later: corvin-install" -Level "Info"
} elseif ($DryRun) {
    Write-Log -Message "[DRY RUN] Would run: corvin-install --yes" -Level "Info"
} elseif (-not (Get-Command corvin-install -ErrorAction SilentlyContinue)) {
    Write-Log -Message "corvin-install not on PATH -- skipping provisioning" -Level "Warn"
} else {
    $code = Invoke-Native -FilePath "corvin-install" -Arguments @("--yes") -IgnoreExitCode
    if ($code -eq 0) {
        Write-Log -Message "Provisioning completed" -Level "Success"
    } else {
        Write-Log -Message "Provisioning did not fully complete (exit $code) -- re-run later with: corvin-install" -Level "Warn"
    }
}

# -----------------------------------------------------------------------------
# Phase 12: System integration
# -----------------------------------------------------------------------------

Write-Header "Phase 12: System Integration"

# Before anything records $Port (the task below bakes it into its action): on a
# multi-session host 127.0.0.1:$Port may already be ANOTHER user's console,
# and reusing it would hand this user that user's session (see
# Test-ProcessOwnedByMe). With the default port, move to the next free one;
# with an explicit -Port, stop and say so.
Write-Step "Checking that port $Port is not another user's console"
$foreignOwner = Get-ForeignPortOwner -TargetPort $Port
if (-not $foreignOwner) {
    Write-Log -Message "Port $Port is free or this user's" -Level "Success"
} elseif ($PSBoundParameters.ContainsKey('Port')) {
    Stop-WithError ("Port $Port is held by $foreignOwner. Connecting there would open THAT user's CorvinOS.`n" +
        "  Re-run with a free port: -Port <n>") 3 "INSTALLED, BUT PORT $Port BELONGS TO ANOTHER USER"
} else {
    $freePort = 0
    for ($candidate = $Port + 1; $candidate -le $Port + 100; $candidate++) {
        if (-not (Test-TcpPort -TargetPort $candidate -TimeoutMs 300) -and @(Get-PortOwnerProcess -TargetPort $candidate).Count -eq 0) {
            $freePort = $candidate
            break
        }
    }
    if ($freePort -eq 0) {
        Stop-WithError "Port $Port is held by $foreignOwner and no free port was found up to $($Port + 100). Re-run with -Port <n>." 3 "INSTALLED, BUT NO FREE PORT"
    }
    Write-Log -Message "Port $Port is held by $foreignOwner -- this user's console will use port $freePort instead" -Level "Warn"
    $Port = $freePort
}

# Task Scheduler shows the window of any console-subsystem exe it launches
# itself -- there is no Scheduled-Task equivalent of Start-Process's
# -WindowStyle Hidden, because that flag only works when POWERSHELL is the
# one calling CreateProcess, not the Task Scheduler service. corvinos-serve.exe
# is a console-subsystem exe, so a task action pointing at it directly flashes
# (or leaves open) a visible terminal at every logon. bridge.ps1 already hit
# this exact class of bug for the per-channel bridge tasks; the fix here is
# the same one, reused verbatim: run the target through a generated
# WScript.Shell .vbs wrapper. wscript.exe is a GUI-subsystem executable (it
# never allocates a console of its own) and WshShell.Run(cmd, 0, False) hides
# the CHILD window at creation -- a different OS code path than
# -WindowStyle Hidden's hide-after-creation, and the standard fix for this.
function New-HiddenConsoleAction {
    param([string]$TaskName, [string]$ExePath, [int]$ServePort)
    $vbsDir = Join-Path $CorvinHome "bin"
    $null = New-Item -ItemType Directory -Force -Path $vbsDir -ErrorAction SilentlyContinue
    $vbsPath = Join-Path $vbsDir "$TaskName.vbs"
    $targetCmd = "`"$ExePath`" --no-browser --port $ServePort"
    $vbsEscaped = $targetCmd.Replace('"', '""')
    # Task Scheduler has no Environment= of its own: the console it starts at
    # logon must see the SAME runtime root the installer prepared, so the
    # wrapper puts CORVIN_HOME into its process environment (inherited by the
    # child) before it runs the console -- what the Linux unit's Environment=
    # line and the launchd plist's EnvironmentVariables do.
    $homeEscaped = $CorvinHome.Replace('"', '""')
    # The PROCESS environment belongs to wscript.exe itself, so the child
    # started by any WScript.Shell object's Run inherits it.
    # PYTHONUTF8=1: the console (and every bridge/worker/hook it spawns, which
    # inherit it) must run in Python UTF-8 mode -- otherwise open()/read_text()
    # without encoding= use the ANSI code page (cp1252 on a German Windows) for
    # stores that Linux, Node and the other Corvin processes write as UTF-8.
    $vbs = @(
        "CreateObject(""WScript.Shell"").Environment(""PROCESS"")(""CORVIN_HOME"") = ""$homeEscaped""",
        "CreateObject(""WScript.Shell"").Environment(""PROCESS"")(""PYTHONUTF8"") = ""1""",
        "CreateObject(""WScript.Shell"").Run ""$vbsEscaped"", 0, False"
    )
    # Unicode (UTF-16 LE + BOM), not ASCII: -Encoding ASCII turns every
    # non-ASCII path character (a profile folder with an umlaut) into '?', and
    # wscript.exe reads a BOM-less .vbs as ANSI -- the task then starts nothing.
    Set-Content -LiteralPath $vbsPath -Value $vbs -Encoding Unicode
    return New-ScheduledTaskAction -Execute "wscript.exe" -Argument "//B `"$vbsPath`""
}

Write-Step "Registering autostart task"
$taskName = "CorvinOS-AutoRestart"
$taskPath = "\CorvinOS\"
$autostartReady = $false
$autostartVia = "task"
if ($DryRun) {
    Write-Log -Message "[DRY RUN] Would register scheduled task $taskPath$taskName" -Level "Info"
} else {
    try {
        $existingTask = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
        # The task namespace is MACHINE-wide. On a multi-session host the plain
        # name may already be another user's task: never adopt or overwrite it,
        # register a per-user one instead.
        $existingUser = if ($existingTask) { [string]$existingTask.Principal.UserId } else { "" }
        if ($existingTask -and $existingUser -and $existingUser -ne $env:USERNAME -and
            $existingUser -ne "$env:USERDOMAIN\$env:USERNAME") {
            Write-Log -Message "$taskPath$taskName belongs to $existingUser -- using a per-user task name" -Level "Info"
            $taskName = "CorvinOS-AutoRestart-$env:USERNAME"
            $existingTask = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
        }
        # An existing task from before this fix (or one update.ps1 has not yet
        # repaired) still points straight at corvinos-serve.exe -- migrate it
        # instead of leaving the visible-window task in place.
        $existingIsHidden = [bool]($existingTask -and @($existingTask.Actions | Where-Object {
            (Split-Path -Leaf ([string]$_.Execute).Trim('"')) -match '(?i)^wscript(\.exe)?$'
        }).Count)
        $serveCmd = Get-Command corvinos-serve -ErrorAction SilentlyContinue
        if ($existingTask -and $existingIsHidden -and -not $serveCmd) {
            Write-Log -Message "Scheduled task $taskName already exists (state: $($existingTask.State)); corvinos-serve is not on PATH, so it cannot be refreshed" -Level "Info"
            if ([string]$existingTask.State -eq "Disabled") {
                try { $null = Enable-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction Stop; Write-Log -Message "Scheduled task $taskName was disabled -- enabled it again" -Level "Warn" } catch { }
            }
            $autostartReady = $true
        } else {
            if (-not $serveCmd) {
                throw "corvinos-serve not on PATH; cannot build a task action"
            }
            # At-logon for the CURRENT USER, default run level. -AtStartup with
            # -RunLevel Highest needs administrator rights, which a normal
            # install does not have, so it failed every time.
            # --no-browser: the task exists to keep the console SERVING across
            # logons. Without it, every single logon hijacks the default browser.
            # Always rewritten: the wrapper bakes in the exe path, the port and CORVIN_HOME of THIS run.
            $action = New-HiddenConsoleAction -TaskName $taskName -ExePath $serveCmd.Source -ServePort $Port
            $armProblem = if ($existingTask) { Get-ScheduledTaskArmProblem -Task $existingTask } else { "" }
            if ($existingTask -and $existingIsHidden -and -not $armProblem -and (Test-ScheduledTaskActionCurrent -Existing $existingTask -Wanted $action)) {
                Write-Log -Message "Scheduled task $taskName already exists and is current (state: $($existingTask.State)); launcher refreshed" -Level "Info"
                $autostartReady = $true
            } else {
            if ($existingTask -and $armProblem) {
                Write-Log -Message "Scheduled task $taskName will not start at logon ($armProblem) -- re-registering it" -Level "Warn"
            } elseif ($existingTask) {
                Write-Log -Message "Scheduled task $taskName points at a stale launcher -- re-registering it" -Level "Warn"
            }
            $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
            # -RunWithoutNetwork is not a New-ScheduledTaskSettingsSet
            # parameter and made this call throw unconditionally.
            # -Hidden mirrors bridge.ps1's per-channel task registration --
            # keep both IDENTICAL, or a visible/closable window on one path
            # while the other is hidden is exactly the drift that let a real
            # "close the window, the app dies" bug reach users before.
            $settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries `
                -DontStopIfGoingOnBatteries -StartWhenAvailable `
                -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)

            try {
                $null = Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath `
                    -Action $action -Trigger $trigger -Settings $settings -Force -ErrorAction Stop
            } catch {
                # A standard user cannot even SEE another user's task, so the
                # collision above goes undetected and surfaces here as
                # "Access is denied" -- retry once under a per-user name.
                if ($taskName -ne "CorvinOS-AutoRestart" -or
                    [string]$_.Exception.Message -notmatch 'Access is denied|0x80070005') { throw }
                $taskName = "CorvinOS-AutoRestart-$env:USERNAME"
                $action = New-HiddenConsoleAction -TaskName $taskName -ExePath $serveCmd.Source -ServePort $Port
                $null = Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath `
                    -Action $action -Trigger $trigger -Settings $settings -Force -ErrorAction Stop
            }
            Write-Log -Message "Scheduled task registered (hidden launcher): $taskPath$taskName" -Level "Success"
            $autostartReady = $true
            }
        }
    } catch {
        # Non-fatal: group policy commonly blocks task registration. Autostart is not optional,
        # so fall back to a launcher in the user's Startup folder (no rights needed).
        Write-Log -Message "Could not register autostart task: $($_.Exception.Message)" -Level "Warn"
        try {
            $startupLauncher = Get-StartupLauncherPath
            $serveFb = Get-Command corvinos-serve -ErrorAction SilentlyContinue
            if (-not $startupLauncher -or -not $serveFb) { throw "no Startup folder or corvinos-serve not on PATH" }
            $null = New-HiddenConsoleAction -TaskName $taskName -ExePath $serveFb.Source -ServePort $Port
            $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $startupLauncher) -ErrorAction Stop
            Copy-Item -LiteralPath (Join-Path (Join-Path $CorvinHome "bin") "$taskName.vbs") -Destination $startupLauncher -Force -ErrorAction Stop
            $autostartReady = $true
            $autostartVia = "startup"
            Write-Log -Message "Autostart registered through the Startup folder instead: $startupLauncher" -Level "Success"
        } catch {
            Write-Log -Message "Could not register the Startup-folder launcher either: $($_.Exception.Message)" -Level "Warn"
            Write-Log -Message "Start the console manually with: corvinos-serve" -Level "Info"
        }
    }
    # The task is what starts the console; a Startup-folder launcher beside a working task would
    # start a second console at every logon (it loses the port race and exits).
    if ($autostartReady -and $autostartVia -eq "task") {
        try {
            $redundant = Get-StartupLauncherPath
            if ($redundant -and (Test-Path -LiteralPath $redundant)) {
                Remove-Item -LiteralPath $redundant -Force -ErrorAction Stop
                Write-Log -Message "Removed the redundant Startup-folder launcher $redundant (the task starts the console)" -Level "Info"
            }
        } catch { }
    }
}

Write-Step "Reporting firewall state"
if ($Lan) {
    Write-Log -Message "LAN access requires an inbound rule on TCP $Port (needs admin):" -Level "Warn"
    Write-Log -Message "  netsh advfirewall firewall add rule name=`"CorvinOS Console`" dir=in action=allow protocol=TCP localport=$Port" -Level "Info"
} else {
    Write-Log -Message "Firewall untouched (console listens on 127.0.0.1). Re-run with -Lan for the LAN instructions." -Level "Info"
}

# -----------------------------------------------------------------------------
# Phase 13: Start the console
# -----------------------------------------------------------------------------

Write-Header "Phase 13: Start the Console"

# 127.0.0.1 and not localhost: the server binds 127.0.0.1 only, while Windows
# resolves localhost to ::1 first. A client that does not fall back to IPv4
# reaches nothing at all on a URL that looks correct.
$ConsoleUrl    = "http://127.0.0.1:$Port/console/"
$ConsoleStdout = Join-Path $LogDir "console-stdout.log"
$ConsoleStderr = Join-Path $LogDir "console-stderr.log"
$script:ConsoleReady = $false
# Non-empty means: the package installed, but the browser cannot reach a chat.
# The installer exits non-zero on that, because "installed" is not the goal.
$script:ConsoleFailure = ""

function Get-ConsoleOutputTail {
    param([int]$Count = 15)
    $lines = New-Object System.Collections.ArrayList
    foreach ($logFile in @($ConsoleStderr, $ConsoleStdout)) {
        if (Test-Path -LiteralPath $logFile) {
            foreach ($line in @(Get-Content -LiteralPath $logFile -Tail $Count -ErrorAction SilentlyContinue)) {
                $null = $lines.Add([string]$line)
            }
        }
    }
    return $lines
}

Write-Step "Starting the console"
if ($NoStart) {
    Write-Log -Message "Skipped (-NoStart). Start it with: corvinos-serve" -Level "Info"
} elseif ($DryRun) {
    Write-Log -Message "[DRY RUN] Would start corvinos-serve on port $Port and open $ConsoleUrl" -Level "Info"
} else {
    # Port triage BEFORE starting anything. Three genuinely different states hide
    # behind "the port is in use", and the old bare-TCP check collapsed all of
    # them into "already serving -- reusing the running console".
    $existing = Get-ConsoleHealth -TargetPort $Port -TimeoutSeconds 10
    $foreignOwner = if ($existing.Listening) { Get-ForeignPortOwner -TargetPort $Port } else { "" }
    if ($foreignOwner) {
        # Checked in Phase 12 already; this closes the window since then.
        $script:ConsoleFailure = "Port $Port is now held by $foreignOwner -- not connecting to another user's console. Re-run with -Port <n>."
        Write-Log -Message $script:ConsoleFailure -Level "Warn"
    } elseif ($existing.Serving) {
        Write-Log -Message "A console is already serving $ConsoleUrl -- reusing it" -Level "Success"
        $script:ConsoleReady = $true
    } elseif ($existing.Listening) {
        Write-Log -Message "Port $Port is occupied but not serving the console ($($existing.Detail))" -Level "Warn"
        $freed = Stop-ConsoleOnPort -TargetPort $Port
        if ($freed -eq 0) {
            $script:ConsoleFailure = "Port $Port is held by another program. Re-run with -Port <other port>."
            Write-Log -Message $script:ConsoleFailure -Level "Warn"
        } else {
            Write-Log -Message "Freed port $Port (stopped $freed stale console process(es))" -Level "Info"
        }
    }

    # Start through the autostart entry just registered, so the console does NOT belong to this window: a console
    # started as a child of the installer's PowerShell died with it (release matrix, 2026-12-31: serving during the
    # install, gone a step later). The direct start below stays as the fallback, with its output in the log files.
    if (-not $script:ConsoleReady -and -not $script:ConsoleFailure -and $autostartReady) {
        try {
            if ($autostartVia -eq "task") {
                Start-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction Stop
            } else {
                Start-Process -FilePath "wscript.exe" -ArgumentList "//B `"$(Get-StartupLauncherPath)`"" -ErrorAction Stop
            }
            Write-Log -Message "Console starting through its autostart entry; waiting up to ${StartTimeoutSeconds}s for $ConsoleUrl ..." -Level "Info"
            $taskDeadline = (Get-Date).AddSeconds($StartTimeoutSeconds)
            $firstSign = (Get-Date).AddSeconds(45)
            while ((Get-Date) -lt $taskDeadline) {
                $health = Get-ConsoleHealth -TargetPort $Port -TimeoutSeconds 5
                if ($health.Serving) { $script:ConsoleReady = $true; break }
                if ($health.SpaMissing) { break }
                # nothing listens and no console process exists: the entry did not run (no interactive session)
                if (-not $health.Listening -and (Get-Date) -gt $firstSign -and
                    -not (Get-Process -Name "corvinos-serve" -ErrorAction SilentlyContinue)) { break }
                Start-Sleep -Milliseconds 500
            }
            if ($script:ConsoleReady) {
                Write-Log -Message "Console is serving the app at $ConsoleUrl" -Level "Success"
            } else {
                Write-Log -Message "The autostart entry did not bring the console up -- starting it directly" -Level "Info"
            }
        } catch {
            Write-Log -Message "Could not start the autostart entry: $($_.Exception.Message)" -Level "Info"
        }
    }

    if (-not $script:ConsoleReady -and -not $script:ConsoleFailure) {
        $serveCmd = Get-Command corvinos-serve -ErrorAction SilentlyContinue
        if (-not $serveCmd) {
            $script:ConsoleFailure = "corvinos-serve is not on PATH -- open a NEW terminal and run it there."
            Write-Log -Message $script:ConsoleFailure -Level "Warn"
        } else {
            try {
                # Detached and hidden: the console is a long-running server, and
                # the scheduled task restarts it at logon. Output is redirected so
                # a startup failure is diagnosable instead of vanishing with the
                # window. --no-browser: readiness is proven HERE first, so the
                # browser is never opened onto a connection-refused page.
                #
                # KNOWN QUIRK, deliberately left alone: -RedirectStandardOutput
                # forces UseShellExecute=false + bInheritHandles=TRUE, so the
                # server also inherits the INSTALLER's stdout handle and holds it
                # for its whole life. A caller that PIPES this installer's output
                # to something waiting for EOF therefore keeps waiting after the
                # install is done (measured 2026-09-18). Interactive runs are
                # unaffected. The obvious fix -- launching through
                # `cmd /c "<exe> ... > out 2> err"` so cmd owns the redirection --
                # was implemented and reverted: constructing a cmd command line
                # that way is a dropper pattern, and AMSI blocked the ENTIRE
                # script with "This script contains malicious content", which
                # fails the install before line 1. A cosmetic pipe quirk is worth
                # less than the script being allowed to run.
                $consoleProc = Start-Process -FilePath $serveCmd.Source `
                    -ArgumentList @("--no-browser", "--port", "$Port") `
                    -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput $ConsoleStdout `
                    -RedirectStandardError $ConsoleStderr

                # Same PS 5.1 trap as in Invoke-NativeTimed: reading .Handle
                # caches the process handle, which is the only thing that keeps
                # .ExitCode readable once the process is gone. Without it the
                # startup failure printed as "exited during startup (code )".
                try { $null = $consoleProc.Handle } catch { }

                # The PID is the launcher's, not the server's: corvinos-serve runs
                # uvicorn in a child of its own, so there are three processes in
                # the chain and only the port identifies the listener.
                Write-Log -Message "Console starting (launcher PID $($consoleProc.Id)); waiting up to ${StartTimeoutSeconds}s for $ConsoleUrl ..." -Level "Info"

                # Readiness is an HTTP 200 carrying the SPA shell, NOT an open
                # port. A bare TCP connect succeeds the moment uvicorn binds --
                # seconds before the app is mounted, and it stays true forever
                # when the app mounted the 503 "build failed" route instead.
                $deadline   = (Get-Date).AddSeconds($StartTimeoutSeconds)
                $lastDetail = ""
                $spaMissing = $false
                $exitedEarly = $false
                while ((Get-Date) -lt $deadline) {
                    if ($consoleProc.HasExited) { $exitedEarly = $true; break }
                    $health = Get-ConsoleHealth -TargetPort $Port -TimeoutSeconds 5
                    if ($health.Serving) { $script:ConsoleReady = $true; break }
                    if ($health.SpaMissing) { $spaMissing = $true; break }
                    if ($health.Detail) { $lastDetail = $health.Detail }
                    Start-Sleep -Milliseconds 500
                }

                if ($script:ConsoleReady) {
                    Write-Log -Message "Console is serving the app at $ConsoleUrl" -Level "Success"
                } else {
                    if ($exitedEarly) {
                        $exitText = "unknown"
                        try {
                            $consoleProc.Refresh()
                            if ($null -ne $consoleProc.ExitCode) { $exitText = [string]$consoleProc.ExitCode }
                        } catch { }
                        $script:ConsoleFailure = "The console exited during startup (exit code $exitText)."
                    } elseif ($spaMissing) {
                        # The frontend was built in phase 10b, so reaching here
                        # means the running process booted before that -- or the
                        # build landed somewhere this install does not read.
                        $script:ConsoleFailure = "The console runs but answers 503: it booted without a built frontend. Re-run the installer with -RebuildWeb."
                    } else {
                        $script:ConsoleFailure = "The console did not serve $ConsoleUrl within ${StartTimeoutSeconds}s ($lastDetail)."
                    }
                    Write-Log -Message $script:ConsoleFailure -Level "Warn"

                    $tail = Get-ConsoleOutputTail -Count 15
                    foreach ($line in $tail) {
                        if ($line) { Write-Log -Message "  $line" -Level "Info" }
                    }
                    # Info, not Warn: every Warn is collected into the summary's
                    # warning list, and an eight-line explanation reprinted there
                    # buried the one line that says what failed.
                    foreach ($hint in (Get-ConsoleFailureHint -Lines $tail)) {
                        Write-Log -Message $hint -Level "Info"
                    }
                    Write-Log -Message "Full server output: $ConsoleStdout / $ConsoleStderr" -Level "Info"
                    Write-Log -Message "To watch it start in the foreground: corvinos-serve --port $Port" -Level "Info"
                }
            } catch {
                $script:ConsoleFailure = "Could not start the console: $($_.Exception.Message)"
                Write-Log -Message $script:ConsoleFailure -Level "Warn"
            }
        }
    }
}

Write-Step "Verifying the path to the chat"
if ($NoStart -or $DryRun -or -not $script:ConsoleReady) {
    Write-Log -Message "Skipped (no running console to verify)" -Level "Info"
} else {
    # The chat is not the SPA shell. Getting there is: /console/ -> local-login
    # -> session cookie -> /app/chat. Proving the login endpoint hands back a
    # redirect AND a session cookie is what separates "a page loaded" from
    # "the operator lands in a chat".
    $login = Invoke-LoopbackHttp -Url "http://127.0.0.1:$Port/v1/console/auth/local-login" -TimeoutSeconds 20 -NoRedirect
    if (-not $login.Reached) {
        Write-Log -Message "Local login endpoint unreachable: $($login.Error)" -Level "Warn"
    } elseif ($login.StatusCode -ge 300 -and $login.StatusCode -lt 400 -and $login.SetCookie -match 'corvin_console_sid') {
        Write-Log -Message "Local login works (HTTP $($login.StatusCode), session cookie issued) -- the chat is reachable" -Level "Success"
    } else {
        Write-Log -Message "Local login answered HTTP $($login.StatusCode) without a session cookie -- the console will show its login page" -Level "Warn"
    }
}

Write-Step "Opening the console in the browser"
if ($NoBrowser -or $NoStart) {
    Write-Log -Message "Not opening a browser. Console URL: $ConsoleUrl" -Level "Info"
} elseif ($DryRun) {
    Write-Log -Message "[DRY RUN] Would open $ConsoleUrl" -Level "Info"
} elseif (-not $script:ConsoleReady) {
    Write-Log -Message "Not opening a browser: the console is not serving yet" -Level "Warn"
} else {
    if (-not (Open-InBrowser -Url $ConsoleUrl)) {
        # Not a hard failure: the console IS serving, so the operator only has
        # to paste the URL. Say so instead of implying the install broke.
        Write-Log -Message "No browser could be launched automatically. Open this yourself: $ConsoleUrl" -Level "Warn"
    }
}

# -----------------------------------------------------------------------------
# Phase 14: Final verification
# (loop variable is NOT called $check: PowerShell variables are case-insensitive and -Check is a switch parameter)
# -----------------------------------------------------------------------------

Write-Header "Phase 14: Final Verification"

Write-Step "Verifying installation artifacts"
$verificationChecks = @(
    @{ Name = "CORVIN_HOME exists";        Check = { Test-Path -LiteralPath $CorvinHome } }
    @{ Name = "uv is available";           Check = { [bool](Get-Command uv -ErrorAction SilentlyContinue) } }
    @{ Name = "Node.js is available";      Check = { Test-Path -LiteralPath $nodeExe } }
    @{ Name = "corvinos CLI available";    Check = { [bool](Get-Command corvinos -ErrorAction SilentlyContinue) } }
    @{ Name = "corvinos-serve available";  Check = { [bool](Get-Command corvinos-serve -ErrorAction SilentlyContinue) } }
)

$allChecksPassed = $true
foreach ($verification in $verificationChecks) {
    $result = $false
    try { $result = [bool](& $verification.Check) } catch { $result = $false }
    if ($result) {
        Write-Log -Message "OK   $($verification.Name)" -Level "Success"
    } else {
        Write-Log -Message "MISS $($verification.Name)" -Level $(if ($DryRun) { "Info" } else { "Warn" })
        $allChecksPassed = $false
    }
}

if ($DryRun) {
    Write-Summary -Status "DRY RUN COMPLETE (nothing changed)" -ExitCode 0
    exit 0
}

if (-not $allChecksPassed) {
    Stop-WithError "Installation finished but verification failed -- see the checks above" 1 "FAILED (verification)"
}

if ($Repair) {
    Write-Header "Repair: diagnosing again"
    $afterRepair = @(Get-InstallChecks)
    $afterCounts = Write-InstallChecks -Results $afterRepair
    if ($afterCounts.Fail -gt 0) {
        Stop-WithError "Repair finished but $($afterCounts.Fail) check(s) still FAIL -- see above" 1 "FAILED (repair incomplete)"
    }
}

# -----------------------------------------------------------------------------
# Summary
# -----------------------------------------------------------------------------

Write-Progress -Activity "CorvinOS Installation" -Completed

# The goal of this installer is an open chat, not an unpacked package. When the
# console never served, the run reports FAILED and exits non-zero -- a green
# SUCCESS above a dead console is what sent the last round of debugging into the
# backend instead of at the installer.
$expectedToServe = (-not $NoStart) -and (-not $DryRun)
if ($expectedToServe -and -not $script:ConsoleReady) {
    Write-Summary -Status "INSTALLED, BUT THE CONSOLE IS NOT SERVING" -ExitCode 3
    Write-Host ""
    Write-Host "The corvinos package IS installed. Only the running console is missing." -ForegroundColor Yellow
    if ($script:ConsoleFailure) {
        Write-Host "   Reason: $script:ConsoleFailure" -ForegroundColor Yellow
    }
    Write-Host ""
    Write-Host "Recover with:" -ForegroundColor Yellow
    Write-Host "   corvinos-serve --port $Port        # run it in the foreground and read the error" -ForegroundColor White
    Write-Host "   Server log: $ConsoleStdout" -ForegroundColor White
    Write-Host "   Error log:  $ConsoleStderr" -ForegroundColor White
    Write-Host ""
    exit 3
}

Write-Summary -Status "SUCCESS" -ExitCode 0

Write-Host ""
Write-Host "Installation details:" -ForegroundColor Green
Write-Host "   CORVIN_HOME: $CorvinHome" -ForegroundColor White
Write-Host "   Repository:  $RepoPath" -ForegroundColor White
Write-Host "   Mode:        editable (local clone)" -ForegroundColor White
Write-Host "   Logs:        $LogDir" -ForegroundColor White
Write-Host ""
if ($script:ConsoleReady) {
    Write-Host "Console:" -ForegroundColor Green
    Write-Host "   Running at:  $ConsoleUrl" -ForegroundColor White
    Write-Host "   Server log:  $ConsoleStdout" -ForegroundColor White
    # NOT `Get-Process corvinos-serve | Stop-Process`: that stops the launcher
    # and leaves its uvicorn child holding the port.
    # The USERNAME filter matters on a multi-session host: without it an
    # elevated shell stops every user's console.
    Write-Host "   Stop it:     taskkill /F /T /FI `"USERNAME eq $env:USERNAME`" /IM corvinos-serve.exe" -ForegroundColor White
    if ($autostartReady -and $autostartVia -eq "startup") {
        Write-Host "   Restarts automatically at logon (Startup-folder launcher; the Scheduled Task could not be registered)." -ForegroundColor White
    } elseif ($autostartReady) {
        Write-Host "   Restarts automatically at logon (task $taskPath$taskName)." -ForegroundColor White
    } else {
        Write-Host "   AUTOSTART NOT REGISTERED: after the next logon start it with corvinos-serve; run install.ps1 -Check for the cause." -ForegroundColor Yellow
    }
    if ($NoBrowser) {
        Write-Host ""
        Write-Host "   Open $ConsoleUrl to reach the chat." -ForegroundColor White
    }
} else {
    Write-Host "Next steps:" -ForegroundColor Yellow
    Write-Host "   1. Start the console:  corvinos-serve" -ForegroundColor White
    Write-Host "   2. Open the browser:   $ConsoleUrl" -ForegroundColor White
    Write-Host ""
    Write-Host "   Open a NEW terminal first if 'corvinos-serve' is not found -- the PATH" -ForegroundColor Yellow
    Write-Host "   entry added by 'uv tool update-shell' applies to new shells only." -ForegroundColor Yellow
}
Write-Host ""

exit 0

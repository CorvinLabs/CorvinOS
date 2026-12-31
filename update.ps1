#Requires -Version 5.1
<#
.SYNOPSIS
    CorvinOS updater for Windows.

.DESCRIPTION
    Windows twin of update.sh: update CorvinOS to the latest main, reinstall the
    package, rebuild the console, restart it, prove over the wire that the new
    build is what the browser gets, and roll back automatically if it is not.

    Which source gets updated (found through the uv tool receipt):
      * installer-managed tree (%LOCALAPPDATA%\corvinos\src, has .corvin-managed):
        reset to origin/main with git, or replaced from the codeload zip when git
        is missing or blocked -- it is ours, local edits are not preserved.
      * a developer checkout on main: fast-forward; if main was rewritten, the
        old HEAD is kept as branch corvin-update-backup-<ts> and local changes
        as a git stash before resetting -- nothing is lost.
      * a developer checkout on another branch: code left alone (warned), but
        dependencies, frontend and the console are still refreshed.
      * a PyPI install: refused -- CorvinOS installs only from a local checkout.
      * nothing installed: refused with the clone + install.ps1 steps (update
        never installs).

    Order differs from update.sh in one place, on purpose: Windows cannot
    replace a file a running process holds, so the console is stopped BEFORE
    `uv tool install --force` (and before a zip swap), and the frontend is
    built into dist.next while it still runs, to keep the downtime short.

    Only THIS user's CorvinOS processes and Scheduled Tasks are touched, and a
    console of ANOTHER user on the port is never treated as ours (multi-session
    Citrix / RDS hosts: local-login trusts any loopback caller).

    Uses cmdlets and native tools only (no .NET types), so it also runs in
    Constrained Language Mode.

    ASCII-ONLY BY CONTRACT (see install.ps1: Windows PowerShell 5.1 reads a
    BOM-less script as cp1252).

.PARAMETER ConsoleOnly
    No download: reinstall + rebuild + restart the current code (alias
    -RebuildOnly, like update.sh --rebuild-only).

.PARAMETER NoRestart
    Stage everything, leave the running console alone. (The package reinstall
    still needs the tool venv free, so a running console is stopped for it and
    started again unless this switch is given.)

.PARAMETER NoRollback
    Keep the new code even if verification fails.

.PARAMETER Force
    Accepted for compatibility; every run rebuilds.

.PARAMETER Port
    Console port. Default: the --port of this user's CorvinOS Scheduled Task,
    else CORVIN_CONSOLE_PORT, else 8765.

.PARAMETER CorvinRepo
    Update this source tree instead of the one the uv receipt names.

.EXAMPLE
    .\update.ps1

.EXAMPLE
    .\update.ps1 -ConsoleOnly

.NOTES
    Exit codes (same as update.sh):
      0 = updated, verified, running
      1 = failed and rolled back (the previous version is running)
      2 = failed, and the rollback failed too or was declined (details printed)
      3 = another install/update holds the lock
#>

[CmdletBinding()]
param(
    [Alias("RebuildOnly")]
    [switch]$ConsoleOnly,
    [switch]$NoRestart,
    [switch]$NoRollback,
    [switch]$Force,

    [ValidateRange(0, 65535)]
    [int]$Port = 0,

    [string]$CorvinRepo = ""
)

# Native tools report failure through $LASTEXITCODE only; every call below
# checks it. "Stop" would turn git's progress on stderr into a fatal error.
$ErrorActionPreference = "Continue"
# Windows PowerShell 5.1 started from PowerShell 7 (a pwsh terminal, or an editor started from one) inherits 7's
# module path and then misses its own cmdlets ("Get-FileHash is not recognized"): reset it for this process.
if ($PSVersionTable.PSVersion.Major -le 5) { $env:PSModulePath = "$env:ProgramFiles\WindowsPowerShell\Modules;" + "$env:windir\system32\WindowsPowerShell\v1.0\Modules" }
$ProgressPreference = "SilentlyContinue"
try {
    [Net.ServicePointManager]::SecurityProtocol =
        [Net.SecurityProtocolType]::Tls12 -bor [Net.ServicePointManager]::SecurityProtocol
} catch { }

$Branch       = if ($env:CORVIN_BRANCH)   { $env:CORVIN_BRANCH }   else { "main" }
$RepoUrl      = if ($env:CORVIN_REPO_URL) { $env:CORVIN_REPO_URL.TrimEnd('/') } else { "https://github.com/CorvinLabs/CorvinOS" }
$ManagedSrc   = if ($env:CORVIN_SRC_DIR)  { $env:CORVIN_SRC_DIR }  else { Join-Path $env:LOCALAPPDATA "corvinos\src" }
$CorvinHome   = if ($env:CORVIN_HOME)     { $env:CORVIN_HOME }     else { Join-Path $env:USERPROFILE ".corvin" }
$UvVersion    = "0.12.9"
$UvInstallerUrl    = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-installer.ps1"
$UvInstallerSha256 = "69de475bf929f1ac248efb5a85189177a45517e2346cd68762bde453fec10a6b"
$DefaultNodeVersion = "24.18.0"

$Stamp   = Get-Date -Format "yyyyMMdd-HHmmss"
$LogDir  = Join-Path $env:TEMP "corvinos-update-$Stamp"
$null = New-Item -ItemType Directory -Path $LogDir -Force -ErrorAction SilentlyContinue
$LogFile = Join-Path $LogDir "update.log"

# Corporate TLS-inspecting proxies: see install.ps1. Process scope only.
if (-not $env:UV_NATIVE_TLS)      { $env:UV_NATIVE_TLS = "1" }
if (-not $env:NODE_USE_SYSTEM_CA) { $env:NODE_USE_SYSTEM_CA = "1" }
# Python UTF-8 mode for every Corvin Python process this script starts (and,
# by inheritance, every bridge/worker/hook those spawn): without it open() /
# read_text() without encoding= use the ANSI code page (cp1252 on a German
# Windows) for files Linux, Node and the other processes write as UTF-8, and a
# piped stdout raises UnicodeEncodeError on the first non-cp1252 character.
if (-not $env:PYTHONUTF8)         { $env:PYTHONUTF8 = "1" }

# -----------------------------------------------------------------------------
# Output and native-command helpers
# -----------------------------------------------------------------------------

function Write-LogFile { param([string]$Text) Add-Content -LiteralPath $LogFile -Value $Text -ErrorAction SilentlyContinue }
function Write-Step { param([string]$Text) Write-Host ""; Write-Host $Text -ForegroundColor Cyan; Write-LogFile "=== $(Get-Date -Format 'HH:mm:ss') $Text ===" }
function Write-Ok   { param([string]$Text) Write-Host "  [ok] $Text" -ForegroundColor Green; Write-LogFile "ok: $Text" }
function Write-Warn { param([string]$Text) Write-Host "  [!!] $Text" -ForegroundColor Yellow; Write-LogFile "WARN: $Text" }

function Stop-Update {
    param([string]$Text, [int]$Code = 1)
    Write-Host "  [xx] $Text" -ForegroundColor Red
    Write-LogFile "FAIL: $Text"
    Exit-SetupLock
    exit $Code
}

# One JSON line per stage for the console's Update card. CORVIN_UPDATE_PROGRESS is set by
# the console; a manual run leaves it unset and this does nothing.
function Send-UpdateProgress {
    param([string]$Phase, [string]$Status, [string]$Detail = "")
    if (-not $env:CORVIN_UPDATE_PROGRESS) { return }
    $d = ($Detail -replace '[^A-Za-z0-9._/:@ >-]', '')
    if ($d.Length -gt 120) { $d = $d.Substring(0, 120) }
    $ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    try { Add-Content -LiteralPath $env:CORVIN_UPDATE_PROGRESS -Encoding ASCII -Value ('{{"phase":"{0}","status":"{1}","detail":"{2}","ts":{3}}}' -f $Phase, $Status, $d, $ts) } catch { }
}

# Runs a native command with its output going to the log only. Returns the exit
# code (-1 when it could not be launched at all: missing, or AppLocker).
$script:LastOutput = @()
function Invoke-Native {
    param([Parameter(Mandatory = $true)][string]$Exe, [string[]]$Arguments = @())
    Write-LogFile "exec: $Exe $($Arguments -join ' ')"
    $script:LastOutput = @()
    $code = -1
    try {
        $script:LastOutput = @(& $Exe @Arguments 2>&1 | ForEach-Object { "$_" })
        $code = $LASTEXITCODE
        if ($null -eq $code) { $code = 0 }
    } catch {
        $script:LastOutput = @("$($_.Exception.Message)")
    }
    foreach ($l in $script:LastOutput) { Write-LogFile "  $l" }
    Write-LogFile "  exit: $code"
    return $code
}

function Show-LastOutput {
    param([int]$Tail = 15)
    foreach ($l in @($script:LastOutput | Select-Object -Last $Tail)) { Write-Host "      $l" -ForegroundColor DarkYellow }
}

# _retry N { ... } -- the block returns $true on success. Backoff 2, 4, 8 s.
function Invoke-Retry {
    param([int]$Times, [scriptblock]$Block)
    $wait = 2
    for ($i = 1; $i -le $Times; $i++) {
        if (& $Block) { return $true }
        if ($i -lt $Times) { Write-LogFile "(attempt $i/$Times failed -- retrying in ${wait}s)"; Start-Sleep -Seconds $wait; $wait = $wait * 2 }
    }
    return $false
}

# curl.exe (Schannel: trusts the Windows store, i.e. a corporate TLS root)
# first, Invoke-WebRequest second -- see install.ps1 for why both.
function Invoke-Download {
    param([string]$Uri, [string]$OutFile)
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        $code = Invoke-Native -Exe $curl.Source -Arguments @("-fsSL", "--connect-timeout", "20", "--max-time", "900", "-o", $OutFile, $Uri)
        if ($code -eq 0 -and (Test-Path -LiteralPath $OutFile) -and (Get-Item -LiteralPath $OutFile).Length -gt 0) { return $true }
    }
    try {
        Invoke-WebRequest -Uri $Uri -OutFile $OutFile -UseBasicParsing -TimeoutSec 900 -ErrorAction Stop
        return ((Test-Path -LiteralPath $OutFile) -and (Get-Item -LiteralPath $OutFile).Length -gt 0)
    } catch {
        Write-LogFile "download $Uri failed: $($_.Exception.Message)"
        Remove-Item -LiteralPath $OutFile -Force -ErrorAction SilentlyContinue
        return $false
    }
}

# Remove-Item with retries (antivirus / Search indexer / OneDrive hold handles
# for seconds) and robocopy /MIR from an empty directory for paths beyond
# MAX_PATH -- node_modules routinely has them.
function Remove-Tree {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return $true }
    for ($i = 1; $i -le 3; $i++) {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
        if (-not (Test-Path -LiteralPath $Path)) { return $true }
        Start-Sleep -Seconds $i
    }
    $empty = Join-Path $env:TEMP ("corvin-empty-" + [guid]::NewGuid().ToString("N"))
    $null = New-Item -ItemType Directory -Path $empty -Force -ErrorAction SilentlyContinue
    $null = Invoke-Native -Exe "robocopy.exe" -Arguments @($empty, $Path, "/MIR", "/R:2", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP")
    Remove-Item -LiteralPath $empty -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
    return (-not (Test-Path -LiteralPath $Path))
}

# -----------------------------------------------------------------------------
# Lock (shared with install.ps1; same name as the POSIX lock directory)
# -----------------------------------------------------------------------------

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

# -----------------------------------------------------------------------------
# This user's CorvinOS processes and tasks (multi-session safe)
# -----------------------------------------------------------------------------

function Get-AncestorPid {
    # An updater that kills its own shell cannot report a result.
    $ids = @($PID)
    $current = $PID
    for ($i = 0; $i -lt 16; $i++) {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$current" -ErrorAction SilentlyContinue
        if (-not $proc -or -not $proc.ParentProcessId) { break }
        $current = [int]$proc.ParentProcessId
        if ($current -le 0 -or $ids -contains $current) { break }
        $ids += $current
    }
    return $ids
}
$SelfPids = Get-AncestorPid

function Test-ProcessIsMine {
    param($CimProcess)
    try {
        $o = Invoke-CimMethod -InputObject $CimProcess -MethodName GetOwner -ErrorAction Stop
        if ($o.ReturnValue -ne 0) { return $false }
        return (($o.User -eq $env:USERNAME) -and ((-not $o.Domain) -or ($o.Domain -eq $env:USERDOMAIN)))
    } catch { return $false }
}

# Interpreter/launcher executables only: matching command lines across ALL
# processes also hits editors (and a looser pattern once matched EXCEL.EXE).
$HostNames = @("python.exe", "pythonw.exe", "node.exe", "powershell.exe", "pwsh.exe", "wscript.exe", "cscript.exe", "cmd.exe", "uv.exe")
$ProcPattern = 'corvin_gateway\.app|corvin_console\.standalone|corvinos-serve|corvin-serve|corvin-service|bridges[\\/]shared[\\/]adapter\.py|corvin_operator[\\/]bridges[\\/][a-z]+[\\/]daemon\.js|corvin-supervisor\.ps1|corvin-watchdog'

# The console's Update button starts this script as a CHILD of the console, so the console
# (which holds the tool venv's python.exe and the port) is one of our ancestors and MUST be
# stopped: skipping ancestors left the venv locked, `uv tool install` failed with "Access is
# denied", and so did the rollback. An ancestor is killed on its own (no /T: the tree contains
# this script); everything else with its tree.
function Stop-CorvinPid {
    param([int]$Id, [switch]$Force)
    $a = @("/PID", "$Id")
    if ($SelfPids -notcontains $Id) { $a += "/T" }
    if ($Force) { $a += "/F" }
    $null = Invoke-Native -Exe "taskkill.exe" -Arguments $a
    if ($Force) { Stop-Process -Id $Id -Force -ErrorAction SilentlyContinue }
}

function Get-CorvinProcesses {
    $hits = @()
    $venv = if ($script:ToolEnv) { $script:ToolEnv.ToLowerInvariant() + '\' } else { "" }
    foreach ($p in @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        $procId = [int]$p.ProcessId
        if ($procId -le 4 -or $procId -eq $PID) { continue }
        $name = ([string]$p.Name).ToLowerInvariant()
        $exe  = ([string]$p.ExecutablePath).ToLowerInvariant()
        $cmd  = [string]$p.CommandLine
        if ($cmd -match 'update\.ps1|install\.ps1') { continue }
        $match = ($venv -and $exe.StartsWith($venv)) -or ($name -like 'corvin*') -or
                 (($HostNames -contains $name) -and ($cmd -match $ProcPattern))
        if ($match -and (Test-ProcessIsMine $p)) { $hits += $procId }
    }
    return $hits
}

function Get-PortListenerPids {
    param([int]$TargetPort)
    $pids = @()
    if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
        foreach ($c in @(Get-NetTCPConnection -LocalPort $TargetPort -State Listen -ErrorAction SilentlyContinue)) {
            if ($c.OwningProcess -and ($pids -notcontains [int]$c.OwningProcess)) { $pids += [int]$c.OwningProcess }
        }
        return $pids
    }
    $null = Invoke-Native -Exe "netstat.exe" -Arguments @("-ano", "-p", "TCP")
    foreach ($line in $script:LastOutput) {
        if ($line -match "^\s*TCP\s+\S+:$TargetPort\s+\S+\s+LISTENING\s+(\d+)\s*$") { $pids += [int]$Matches[1] }
    }
    return $pids
}

# "mine" / "foreign" / "" (nothing listening).
function Get-PortState {
    param([int]$TargetPort)
    $state = ""
    foreach ($lp in @(Get-PortListenerPids -TargetPort $TargetPort)) {
        $cp = Get-CimInstance Win32_Process -Filter "ProcessId=$lp" -ErrorAction SilentlyContinue
        if ($cp -and (Test-ProcessIsMine $cp)) { $state = "mine" } else { return "foreign" }
    }
    return $state
}

$HaveTaskCmdlets = [bool](Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)
function Get-MyTasks {
    if (-not $HaveTaskCmdlets) { return @() }
    $mine = @()
    foreach ($t in @(Get-ScheduledTask -ErrorAction SilentlyContinue)) {
        $isCorvin = ($t.TaskPath -like '\CorvinOS\*') -or ($t.TaskName -like 'CorvinOS-Console') -or
                    ($t.TaskName -like 'CorvinOS-AutoRestart*') -or ($t.TaskName -like 'CorvinOS-Bridge-*')
        if (-not $isCorvin) { continue }
        $uid = [string]$t.Principal.UserId
        if ($uid -and $uid -ne $env:USERNAME -and $uid -ne "$env:USERDOMAIN\$env:USERNAME") { continue }
        $mine += $t
    }
    return $mine
}

# The task that serves the console (install.ps1's AutoRestart, or bridge.ps1's
# supervisor task), or $null.
function Get-ConsoleTask {
    foreach ($t in @(Get-MyTasks)) {
        if ($t.TaskName -like 'CorvinOS-AutoRestart*' -or $t.TaskName -eq 'CorvinOS-Console') { return $t }
    }
    return $null
}

$script:RestartTasks = @()
$script:DisabledTasks = @()
# A terminating error anywhere after Stop-Console must not leave the console stopped AND its
# watchdog disabled: re-arm the tasks, release the lock, then let the error surface.
trap {
    try { Enable-DisabledTasks } catch { }
    try { Exit-SetupLock } catch { }
    break
}
$script:Stopped = $false
function Stop-Console {
    if ($script:Stopped) { return }
    # Tasks first: a supervisor (corvin-supervisor.ps1) would respawn a console
    # killed underneath it.
    foreach ($t in @(Get-MyTasks)) {
        if ([string]$t.State -eq "Running") {
            $script:RestartTasks += $t
            try { $null = Stop-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction Stop } catch { }
        }
        # The console watchdog (Install-ConsoleWatchdog) is a 5-minute repeating trigger whose
        # launcher exits at once, so its task is "Ready", not "Running": stopping running tasks
        # left the trigger armed and it started a console on the half-installed tree in the
        # middle of the update (2026-10-21). Disable the task until Start-ConsoleAgain.
        if ($t.TaskName -like 'CorvinOS-AutoRestart*' -or $t.TaskName -eq 'CorvinOS-Console') {
            try { $null = Disable-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction Stop; $script:DisabledTasks += $t } catch { }
        }
    }
    $pids = @(Get-CorvinProcesses)
    foreach ($id in $pids) { Stop-CorvinPid -Id $id }
    for ($i = 0; $i -lt 8 -and @(Get-CorvinProcesses).Count -gt 0; $i++) { Start-Sleep -Seconds 1 }
    foreach ($id in @(Get-CorvinProcesses)) {
        # /T: corvinos-serve BLOCKS on a uvicorn child that holds the port.
        Stop-CorvinPid -Id $id -Force
    }
    # Catch-all: whatever of THIS user's still listens on the console port (a
    # console started from a terminal, an old install layout the pattern above
    # does not know) is an old instance too -- and it would keep the new one
    # from binding. Another user's listener is never touched.
    $portKills = 0
    for ($i = 0; $i -lt 3; $i++) {
        $held = $false
        foreach ($lp in @(Get-PortListenerPids -TargetPort $Port)) {
            if ($lp -le 4 -or $lp -eq $PID) { continue }
            $cp = Get-CimInstance Win32_Process -Filter "ProcessId=$lp" -ErrorAction SilentlyContinue
            if (-not $cp -or -not (Test-ProcessIsMine $cp)) { continue }
            $held = $true
            $portKills++
            Stop-CorvinPid -Id $lp -Force
            # The launcher (corvinos-serve.exe) waits on its python child; take it too.
            $parent = [int]$cp.ParentProcessId
            $pp = if ($parent -gt 4 -and $parent -ne $PID) { Get-CimInstance Win32_Process -Filter "ProcessId=$parent" -ErrorAction SilentlyContinue } else { $null }
            if ($pp -and ([string]$pp.Name -like 'corvin*') -and (Test-ProcessIsMine $pp)) {
                Stop-CorvinPid -Id $parent -Force
            }
        }
        if (-not $held) { break }
        Start-Sleep -Seconds 1
    }
    for ($i = 0; $i -lt 20 -and (Get-PortState -TargetPort $Port) -eq "mine"; $i++) { Start-Sleep -Milliseconds 500 }
    if ((Get-PortState -TargetPort $Port) -eq "mine") { Write-Warn "port $Port is still held by one of your processes -- the new console may not bind" }
    $script:Stopped = $true
    Write-Ok "console stopped ($($pids.Count + $portKills) process(es))"
}

# -----------------------------------------------------------------------------
# Start
# -----------------------------------------------------------------------------

Write-Host ""
Write-Host "CorvinOS updater" -ForegroundColor White
Write-Host "  log: $LogFile"

if (-not (Enter-SetupLock)) {
    Write-Host "  [xx] another CorvinOS install/update is running (lock: $SetupLockDir)" -ForegroundColor Red
    exit 3
}

# Keep the machine out of idle standby while the update runs: a laptop that fell
# asleep 3 s after the new console started (2026-12-05) woke 50 minutes later and
# rolled back a healthy update. ES_CONTINUOUS | ES_SYSTEM_REQUIRED holds for this
# thread until the process exits; Windows drops it by itself. A closed lid or the
# power button still suspends -- Wait-Live tolerates that below.
try {
    Add-Type -Namespace CorvinUpdate -Name Power -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);' -ErrorAction Stop
    $null = [CorvinUpdate.Power]::SetThreadExecutionState([uint32]2147483649)
    Write-LogFile "standby blocked for the duration of the update"
} catch {
    Write-LogFile "could not block standby: $($_.Exception.Message)"
}

$UvBin = Join-Path $env:USERPROFILE ".local\bin"
$env:PATH = (@($UvBin, (Join-Path $env:USERPROFILE ".cargo\bin"), (Join-Path $CorvinHome "node")) + @($env:PATH -split ';') |
             Where-Object { $_ } | Select-Object -Unique) -join ';'

# -----------------------------------------------------------------------------
# 1. Tools: uv (pinned + checksummed, like install.ps1)
# -----------------------------------------------------------------------------

Write-Step "[1/6] Tools"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $uvInstaller = Join-Path $LogDir "uv-installer.ps1"
    if (-not (Invoke-Retry 3 { Invoke-Download -Uri $UvInstallerUrl -OutFile $uvInstaller })) {
        Stop-Update "could not download uv (network/proxy?) -- see $LogFile"
    }
    if ((Get-FileHash -LiteralPath $uvInstaller -Algorithm SHA256).Hash -ne $UvInstallerSha256.ToUpperInvariant()) {
        Remove-Item -LiteralPath $uvInstaller -Force -ErrorAction SilentlyContinue
        Stop-Update "uv installer checksum mismatch -- refusing to run it"
    }
    $env:UV_INSTALL_DIR = $UvBin
    if ((Invoke-Native -Exe "powershell.exe" -Arguments @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $uvInstaller)) -ne 0 -or
        -not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Show-LastOutput
        Stop-Update "uv install failed -- see $LogFile"
    }
}
$UvExe = (Get-Command uv).Source
$null = Invoke-Native -Exe $UvExe -Arguments @("--version")
Write-Ok ("uv " + (($script:LastOutput | Select-Object -First 1) -replace '^uv\s+', ''))

$null = Invoke-Native -Exe $UvExe -Arguments @("tool", "dir")
$ToolDir = ([string]($script:LastOutput | Select-Object -Last 1)).Trim()
if (-not $ToolDir) { $ToolDir = Join-Path $env:APPDATA "uv\tools" }
$script:ToolEnv = Join-Path $ToolDir "corvinos"
$Receipt = Join-Path $script:ToolEnv "uv-receipt.toml"
$ToolPy  = Join-Path $script:ToolEnv "Scripts\python.exe"

# -----------------------------------------------------------------------------
# 2. Locate the install and update its source
# -----------------------------------------------------------------------------

$Src = ""
$Kind = ""
if ($CorvinRepo) {
    $Src = (Resolve-Path -LiteralPath $CorvinRepo -ErrorAction SilentlyContinue).ProviderPath
    if (-not $Src -or -not (Test-Path -LiteralPath (Join-Path $Src "pyproject.toml"))) { Stop-Update "-CorvinRepo $CorvinRepo is not a CorvinOS source tree" }
} elseif (Test-Path -LiteralPath $Receipt) {
    $text = Get-Content -LiteralPath $Receipt -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($text -match 'editable\s*=\s*"([^"]*)"') { $Src = $Matches[1].Replace('\\', '\') }
}
# A failed update/rollback can leave the tool venv without its receipt: the checkout this
# script lives in is then the install to repair (it is what install.ps1 would reinstall).
if (-not $Src -and -not (Test-Path -LiteralPath $Receipt) -and $PSScriptRoot -and
    (Test-Path -LiteralPath (Join-Path $PSScriptRoot "pyproject.toml"))) { $Src = $PSScriptRoot }
if ($Src -and (Test-Path -LiteralPath (Join-Path $Src "pyproject.toml"))) {
    $Kind = if (Test-Path -LiteralPath (Join-Path $Src ".corvin-managed")) { "managed" } else { "checkout" }
} elseif (Test-Path -LiteralPath (Join-Path $ManagedSrc "pyproject.toml")) {
    $Src = $ManagedSrc; $Kind = "managed"
} elseif (Test-Path -LiteralPath $Receipt) {
    Stop-Update ("this CorvinOS was installed from PyPI, which is no longer supported. Install from a local checkout:`n" +
        "  git clone $RepoUrl.git`n  cd CorvinOS`n  .\install.ps1")
} else {
    # Nothing installed (or the venv is gone, e.g. a non-persistent VDI profile
    # reset): an update cannot restore what is not there, and installs come
    # only from a local checkout.
    Stop-Update ("no CorvinOS install found. Install from a local checkout:`n" +
        "  git clone $RepoUrl.git`n  cd CorvinOS`n  .\install.ps1")
}
# Port: explicit, else the console task's own --port, else the env, else 8765.
$ConsoleTask = Get-ConsoleTask
# install.ps1 and this script register the task as wscript.exe //B "<x>.vbs":
# --port and CORVIN_HOME live INSIDE that launcher (and the watchdog .ps1 it
# runs), not in the task arguments. Read them from there too, so an install
# with a custom port or CORVIN_HOME is not updated against 8765 / the default
# root (and its launcher rewritten to point the console at an empty root).
$LauncherText = ""
if ($ConsoleTask) {
    foreach ($a in @($ConsoleTask.Actions)) {
        $LauncherText += "`n" + [string]$a.Arguments
        if ([string]$a.Arguments -match '"([^"]+\.vbs)"' -and (Test-Path -LiteralPath $Matches[1])) {
            $vbsText = [string](Get-Content -LiteralPath $Matches[1] -Raw -ErrorAction SilentlyContinue)
            $LauncherText += "`n" + $vbsText
            if ($vbsText -match '-File ""([^"]+\.ps1)""' -and (Test-Path -LiteralPath $Matches[1])) {
                $LauncherText += "`n" + [string](Get-Content -LiteralPath $Matches[1] -Raw -ErrorAction SilentlyContinue)
            }
        }
    }
}
if ($Port -le 0 -and $LauncherText -match '--port\s+(\d+)|\$port = (\d+)') {
    $Port = if ($Matches[1]) { [int]$Matches[1] } else { [int]$Matches[2] }
}
if (-not $env:CORVIN_HOME) {
    $launcherHome = $null
    if ($LauncherText -match '\("CORVIN_HOME"\) = "((?:[^"]|"")+)"') { $launcherHome = $Matches[1].Replace('""', '"') }
    elseif ($LauncherText -match "\`$env:CORVIN_HOME = '((?:[^']|'')+)'") { $launcherHome = $Matches[1].Replace("''", "'") }
    if ($launcherHome) {
        $CorvinHome = $launcherHome
        $env:CORVIN_HOME = $CorvinHome
        $env:PATH = (Join-Path $CorvinHome "node") + ';' + $env:PATH
    }
}
if ($Port -le 0 -and $env:CORVIN_CONSOLE_PORT -match '^\d+$') { $Port = [int]$env:CORVIN_CONSOLE_PORT }
if ($Port -le 0) { $Port = 8765 }
$BaseUrl = "http://127.0.0.1:$Port"
$Web = Join-Path $Src "core\console\corvin_console\web-next"
# ONE runtime root -- the one the Python side resolves for this tree
# (<checkout>\.corvin, see install.ps1 phase 4 and update.sh step 2). Until
# 2026-10-21 this script kept ~\.corvin regardless of the tree it updated, so
# its Node runtime and the console's root could differ. A pre-2026-10-21
# install's Node under ~\.corvin\node stays usable through PATH until the
# fetch below has put one under the tree's own root.
if (-not $env:CORVIN_HOME) {
    $CorvinHome = Join-Path $Src ".corvin"
    $env:CORVIN_HOME = $CorvinHome
    $env:PATH = ((Join-Path $CorvinHome "node"), (Join-Path (Join-Path $env:USERPROFILE ".corvin") "node"), $env:PATH) -join ';'
}
$Dist = Join-Path $Web "dist"
Write-Step "[2/6] Source ($Kind): $Src"

$HaveGit = [bool](Get-Command git -ErrorAction SilentlyContinue)
# core.longpaths: a checkout deep in the profile (or with a long user name) passes MAX_PATH on NTFS even where git itself copes; per command, never written to the user's git config.
function Invoke-Git { param([string[]]$GitArgs) return (Invoke-Native -Exe "git" -Arguments (@("-c", "core.longpaths=true", "-C", $Src) + $GitArgs)) }
function Get-Rev {
    if (-not $HaveGit -or -not (Test-Path -LiteralPath (Join-Path $Src ".git"))) { return "" }
    if ((Invoke-Git @("rev-parse", "HEAD")) -ne 0) { return "" }
    return ([string]($script:LastOutput | Select-Object -First 1)).Trim()
}
$PrevRev = Get-Rev
$script:BackupRef = ""
$script:Stashed = $false
$script:StashSha = ""
$script:ZipSwapped = $false

# The autostash is identified by its COMMIT, never by position. "git stash
# push" exits 0 without creating an entry when there is nothing it can stash
# (a tree that is dirty only inside a submodule shows up in "git status" and
# stashes nothing). Stashed was set anyway, and the later pop / apply + drop
# took stash@{0} -- somebody's older, unrelated stash.
function Get-StashTip {
    if ((Invoke-Git @("rev-parse", "-q", "--verify", "refs/stash")) -ne 0) { return "" }
    return ([string]($script:LastOutput | Select-Object -First 1)).Trim()
}
function Remove-AutoStash {
    if (-not $script:StashSha) { return }
    if ((Invoke-Git @("stash", "list", "--format=%H %gd")) -ne 0) { return }
    foreach ($line in @($script:LastOutput)) {
        $parts = ([string]$line).Trim() -split ' ', 2
        if ($parts.Count -eq 2 -and $parts[0] -eq $script:StashSha) {
            $null = Invoke-Git @("stash", "drop", "-q", $parts[1])
            return
        }
    }
}

# Managed tree -> exactly origin/$Branch. git when it works; the codeload zip
# otherwise (no git on the desktop, or git's OpenSSL rejecting a corporate
# TLS-inspection root that curl.exe/Schannel accepts).
function Update-Managed {
    if ($HaveGit -and (Test-Path -LiteralPath (Join-Path $Src ".git"))) {
        $ok = Invoke-Retry 3 { (Invoke-Git @("fetch", "--depth", "1", "origin", $Branch)) -eq 0 }
        if ($ok -and (Invoke-Git @("reset", "--hard", "-q", "FETCH_HEAD")) -eq 0) { return $true }
        Write-Warn "git could not update the tree -- falling back to the zip download"
    } elseif ($HaveGit -and -not (Test-Path -LiteralPath $Src)) {
        $parent = Split-Path -Parent $Src
        $null = New-Item -ItemType Directory -Path $parent -Force -ErrorAction SilentlyContinue
        $ok = Invoke-Retry 3 {
            $null = Remove-Tree "$Src.tmp"
            (Invoke-Native -Exe "git" -Arguments @("-c", "core.longpaths=true", "clone", "-q", "--depth", "1", "--branch", $Branch, "$RepoUrl.git", "$Src.tmp")) -eq 0
        }
        if ($ok) {
            Move-Item -LiteralPath "$Src.tmp" -Destination $Src -ErrorAction SilentlyContinue
            if (Test-Path -LiteralPath (Join-Path $Src "pyproject.toml")) { return $true }
        }
        $null = Remove-Tree "$Src.tmp"
    }
    # Zip: build the new tree beside the old one, carry generated state across,
    # swap, and KEEP the old tree as $Src.prev for the rollback. The swap moves
    # directories, which Windows refuses while a process runs inside -- so the
    # console is stopped first.
    $zip = Join-Path $LogDir "src.zip"
    $zipUrl = ($RepoUrl -replace '^https://github\.com/', 'https://codeload.github.com/') + "/zip/refs/heads/$Branch"
    if (-not (Invoke-Retry 3 { Invoke-Download -Uri $zipUrl -OutFile $zip })) { return $false }
    $stage = "$Src.new"
    $null = Remove-Tree $stage
    $null = New-Item -ItemType Directory -Path $stage -Force
    try { Expand-Archive -LiteralPath $zip -DestinationPath $stage -Force -ErrorAction Stop }
    catch {
        $tar = Join-Path $env:SystemRoot "System32\tar.exe"
        if (-not (Test-Path -LiteralPath $tar) -or (Invoke-Native -Exe $tar -Arguments @("-xf", $zip, "-C", $stage)) -ne 0) {
            $null = Remove-Tree $stage; return $false
        }
    }
    Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
    $top = @(Get-ChildItem -LiteralPath $stage -Directory -Force)
    if ($top.Count -ne 1 -or -not (Test-Path -LiteralPath (Join-Path $top[0].FullName "pyproject.toml"))) { $null = Remove-Tree $stage; return $false }
    $new = $top[0].FullName
    Stop-Console
    if (Test-Path -LiteralPath $Src) {
        foreach ($keep in @(".corvin", "core\console\corvin_console\web-next\node_modules", "core\console\corvin_console\web-next\dist")) {
            $from = Join-Path $Src $keep
            if (-not (Test-Path -LiteralPath $from)) { continue }
            $to = Join-Path $new $keep
            $null = New-Item -ItemType Directory -Path (Split-Path -Parent $to) -Force
            Move-Item -LiteralPath $from -Destination $to -ErrorAction SilentlyContinue
        }
        $null = Remove-Tree "$Src.prev"
        Move-Item -LiteralPath $Src -Destination "$Src.prev" -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $Src) {
            # Could not move the old tree (a file held open): put the carried
            # state back so nothing is half-moved.
            foreach ($keep in @(".corvin", "core\console\corvin_console\web-next\node_modules", "core\console\corvin_console\web-next\dist")) {
                $from = Join-Path $new $keep
                if (Test-Path -LiteralPath $from) { Move-Item -LiteralPath $from -Destination (Join-Path $Src $keep) -ErrorAction SilentlyContinue }
            }
            $null = Remove-Tree $stage
            Write-Warn "the old tree at $Src is held open by a program (Explorer window, editor, antivirus?)"
            return $false
        }
    } else {
        $null = New-Item -ItemType Directory -Path (Split-Path -Parent $Src) -Force -ErrorAction SilentlyContinue
    }
    Move-Item -LiteralPath $new -Destination $Src -ErrorAction SilentlyContinue
    $null = Remove-Tree $stage
    if (-not (Test-Path -LiteralPath (Join-Path $Src "pyproject.toml"))) { return $false }
    $script:ZipSwapped = $true
    return $true
}

# Developer checkout -- never lose work.
function Update-Checkout {
    if (-not $HaveGit) { Write-Warn "git not found -- code not updated"; return $true }
    $null = Invoke-Git @("symbolic-ref", "--short", "-q", "HEAD")
    $cur = ([string]($script:LastOutput | Select-Object -First 1)).Trim()
    if (-not $cur) { $cur = "DETACHED" }
    if (-not (Invoke-Retry 3 { (Invoke-Git @("fetch", "origin", $Branch)) -eq 0 })) { return $false }
    if ($cur -ne $Branch) {
        Write-Warn "checkout is on '$cur', not '$Branch' -- code left as is (switch branches yourself to update)"
        return $true
    }
    $null = Invoke-Git @("status", "--porcelain", "--untracked-files=no")
    if (@($script:LastOutput | Where-Object { $_ }).Count -gt 0) {
        $stashBefore = Get-StashTip
        if ((Invoke-Git @("stash", "push", "-q", "-m", "corvin-update autostash $Stamp")) -ne 0) { return $false }
        $stashAfter = Get-StashTip
        # Only when refs/stash moved did the push create OUR entry.
        if ($stashAfter -and $stashAfter -ne $stashBefore) {
            $script:StashSha = $stashAfter
            $script:Stashed = $true
        }
    }
    if ((Invoke-Git @("merge-base", "--is-ancestor", "HEAD", "origin/$Branch")) -eq 0) {
        if ((Invoke-Git @("merge", "-q", "--ff-only", "origin/$Branch")) -ne 0) { return $false }
    } elseif ((Invoke-Git @("merge-base", "--is-ancestor", "origin/$Branch", "HEAD")) -eq 0) {
        Write-Warn "checkout is ahead of origin/$Branch (unpushed commits) -- kept as is"
    } else {
        # Diverged: origin was rewritten, or local commits exist. Keep the old
        # HEAD on a branch, then take origin as the truth.
        $script:BackupRef = "corvin-update-backup-$Stamp"
        if ((Invoke-Git @("branch", $script:BackupRef, "HEAD")) -ne 0) { return $false }
        if ((Invoke-Git @("reset", "-q", "--hard", "origin/$Branch")) -ne 0) { return $false }
        Write-Warn "origin/$Branch was rewritten -- your previous HEAD is saved as branch $($script:BackupRef)"
    }
    # Put local changes back (pull --autostash semantics). A conflict leaves the
    # tree clean and the stash in place -- never conflict markers in files the
    # build below would choke on.
    if ($script:Stashed) {
        if ((Invoke-Git @("stash", "apply", "-q", $script:StashSha)) -eq 0) {
            Remove-AutoStash
            $script:Stashed = $false
            Write-Ok "local changes re-applied on top of the update"
        } else {
            $null = Invoke-Git @("reset", "-q", "--hard", "HEAD")
            Write-Warn "local changes conflict with the update -- kept in the stash (git stash list)"
        }
    }
    return $true
}

if ($ConsoleOnly) {
    Send-UpdateProgress delivery skipped "rebuild-only"
    Write-Ok "code unchanged (-ConsoleOnly)"
} else {
    Send-UpdateProgress delivery running
    Write-Host "  ... fetching $Branch"
    $fetched = if ($Kind -eq "checkout") { Update-Checkout } else { Update-Managed }
    if (-not $fetched) {
        if ($script:Stopped) { foreach ($t in $script:RestartTasks) { try { Start-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction Stop } catch { } } }
        Send-UpdateProgress delivery failed "download failed"
        # A failure after the autostash must not end in "nothing changed" with
        # the working tree emptied into a stash nobody was told about.
        if ($script:Stashed) {
            if ((Invoke-Git @("stash", "apply", "-q", $script:StashSha)) -eq 0) {
                Remove-AutoStash
                $script:Stashed = $false
                Write-Warn "the update failed -- your local changes were put back in the working tree"
            } else {
                # Half-applied result of OUR stash only: the autostash had just emptied the tree.
                $null = Invoke-Git @("reset", "-q", "--hard", "HEAD")
                Write-Warn "the update failed and your local changes could not be re-applied -- changes are in git stash (git stash apply $($script:StashSha))"
                Stop-Update "could not download the update -- code unchanged, but your uncommitted changes are in git stash (see $LogFile)"
            }
        }
        Stop-Update "could not download the update -- nothing changed (see $LogFile)"
    }
    if ($Kind -ne "checkout") { $null = New-Item -ItemType File -Path (Join-Path $Src ".corvin-managed") -Force }
    $NewRev = Get-Rev
    Send-UpdateProgress delivery ok $(if ($NewRev) { $NewRev } else { "zip" })
    $shortPrev = if ($PrevRev) { $PrevRev.Substring(0, 8) } else { "none" }
    $shortNew = if ($NewRev) { $NewRev.Substring(0, 8) } else { "zip" }
    if ($PrevRev -and $PrevRev -eq $NewRev) { Write-Ok "already at the latest $Branch ($shortNew) -- refreshing anyway" }
    else {
        Write-Ok "$shortPrev -> $shortNew"
        if ($PrevRev -and $NewRev -and (Invoke-Git @("log", "--oneline", "$PrevRev..HEAD")) -eq 0) {
            foreach ($l in @($script:LastOutput | Select-Object -First 15)) { Write-Host "      $l" }
        }
    }
}

# -----------------------------------------------------------------------------
# 3. Console frontend: clean build into dist.next (the console keeps serving)
# -----------------------------------------------------------------------------

Write-Step "[3/6] Console frontend"
Send-UpdateProgress ui_build running
$NodeExe = Join-Path (Join-Path $CorvinHome "node") "node.exe"
$nvmrc = Join-Path $Src ".nvmrc"
$NodeVersion = if (Test-Path -LiteralPath $nvmrc) { ((Get-Content -LiteralPath $nvmrc -Raw).Trim() -replace '^v', '') } else { $DefaultNodeVersion }
if (-not (Test-Path -LiteralPath $NodeExe) -and (Test-Path -LiteralPath (Join-Path $Web "package.json"))) {
    # Local runtime missing (profile reset on a non-persistent VDI): fetch it
    # exactly as install.ps1 does.
    $arch = Get-NativeWindowsArch
    $nodeZip = Join-Path $LogDir "node.zip"
    $nodeStage = Join-Path $LogDir "node-stage"
    if (Invoke-Retry 3 { Invoke-Download -Uri "https://nodejs.org/dist/v$NodeVersion/node-v$NodeVersion-win-$arch.zip" -OutFile $nodeZip }) {
        try {
            # Verify before extracting (as install.ps1): no pinned hash for an
            # .nvmrc-driven version, so check the release's SHASUMS256.txt.
            $nodeSums = Join-Path $LogDir "node-SHASUMS256.txt"
            $nodeZipName = "node-v$NodeVersion-win-$arch.zip"
            $expectedNodeSha = $null
            if (Invoke-Retry 3 { Invoke-Download -Uri "https://nodejs.org/dist/v$NodeVersion/SHASUMS256.txt" -OutFile $nodeSums }) {
                foreach ($line in (Get-Content -LiteralPath $nodeSums)) {
                    $parts = $line.Trim() -split '\s+'
                    if ($parts.Count -eq 2 -and $parts[1] -eq $nodeZipName) { $expectedNodeSha = $parts[0]; break }
                }
                Remove-Item -LiteralPath $nodeSums -Force -ErrorAction SilentlyContinue
            }
            if (-not $expectedNodeSha) { throw "no SHA256 for $nodeZipName in SHASUMS256.txt" }
            $nodeHash = (Get-FileHash -LiteralPath $nodeZip -Algorithm SHA256).Hash
            if ($nodeHash -ne $expectedNodeSha.ToUpper()) { throw "Node.js SHA256 mismatch (expected $($expectedNodeSha.ToLower()), got $($nodeHash.ToLower()))" }
            Expand-Archive -LiteralPath $nodeZip -DestinationPath $nodeStage -Force -ErrorAction Stop
            $inner = @(Get-ChildItem -LiteralPath $nodeStage -Directory)
            if ($inner.Count -eq 1) {
                $null = Remove-Tree (Join-Path $CorvinHome "node")
                $null = New-Item -ItemType Directory -Path $CorvinHome -Force -ErrorAction SilentlyContinue
                Move-Item -LiteralPath $inner[0].FullName -Destination (Join-Path $CorvinHome "node") -ErrorAction Stop
            }
        } catch { Write-LogFile "node extract failed: $($_.Exception.Message)" }
        $null = Remove-Tree $nodeStage
        Remove-Item -LiteralPath $nodeZip -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $NodeExe) { Write-Ok "Node.js v$NodeVersion installed" } else { Write-Warn "local Node.js bootstrap failed -- trying the system Node.js" }
}
if (-not (Test-Path -LiteralPath $NodeExe)) {
    $sysNode = Get-Command node -ErrorAction SilentlyContinue
    $NodeExe = if ($sysNode) { $sysNode.Source } else { "" }
}
$NpmCmd = if ($NodeExe) { Join-Path (Split-Path -Parent $NodeExe) "npm.cmd" } else { "" }
if ($NpmCmd -and -not (Test-Path -LiteralPath $NpmCmd)) {
    $sysNpm = Get-Command npm -ErrorAction SilentlyContinue
    $NpmCmd = if ($sysNpm) { $sysNpm.Source } else { "" }
}
if (-not $env:NODE_OPTIONS) { $env:NODE_OPTIONS = "--max-old-space-size=4096" }

function Install-WebDeps {
    if (Test-Path -LiteralPath (Join-Path $Web "package-lock.json")) {
        if ((Invoke-Native -Exe $NpmCmd -Arguments @("ci", "--no-audit", "--no-fund")) -eq 0) { return $true }
        # A half-extracted node_modules (killed run, AV lock) breaks ci -- start clean.
        $null = Remove-Tree (Join-Path $Web "node_modules")
        return ((Invoke-Native -Exe $NpmCmd -Arguments @("ci", "--no-audit", "--no-fund")) -eq 0)
    }
    return ((Invoke-Native -Exe $NpmCmd -Arguments @("install", "--no-audit", "--no-fund")) -eq 0)
}

$script:TscFailed = $false
function Build-Web {
    $null = Remove-Tree (Join-Path $Web "node_modules\.vite")
    $null = Remove-Tree (Join-Path $Web "dist.next")
    # node + the JS entry points directly: no .cmd shim, no cmd.exe quoting.
    if ((Invoke-Native -Exe $NodeExe -Arguments @("node_modules\typescript\bin\tsc", "-b")) -ne 0) {
        # A type error in some panel must not keep every user on the old
        # version: vite (esbuild) still emits a working bundle. Logged loudly.
        Write-LogFile "WARNING: tsc -b reported type errors (above) -- building without the type gate"
        $script:TscFailed = $true
    }
    if ((Invoke-Native -Exe $NodeExe -Arguments @("node_modules\vite\bin\vite.js", "build", "--outDir", "dist.next")) -ne 0) { return $false }
    return (Test-Path -LiteralPath (Join-Path $Web "dist.next\index.html"))
}

$BuildOk = $false
if (-not (Test-Path -LiteralPath (Join-Path $Web "package.json"))) {
    Write-Warn "no console source in $Src -- skipped"
} elseif (-not $NodeExe -or -not $NpmCmd) {
    Write-Warn "Node.js/npm unavailable -- console frontend NOT rebuilt"
} else {
    Push-Location -LiteralPath $Web
    try {
        Write-Host "  ... installing frontend dependencies"
        if (Invoke-Retry 2 { Install-WebDeps }) {
            Write-Host "  ... building the console"
            $BuildOk = Build-Web
        }
    } finally { Pop-Location }
    if ($BuildOk) {
        Write-Ok "console built into dist.next"
        if ($script:TscFailed) { Write-Warn "type check reported errors -- built anyway (see $LogFile)" }
    } else {
        Show-LastOutput
        Write-Warn "frontend build failed -- the previous build stays live (see $LogFile)"
        $null = Remove-Tree (Join-Path $Web "dist.next")
    }
}

# ui_build is reported after the swap further down (the new dist is what gets served).

# -----------------------------------------------------------------------------
# 4. Python package (deps can change with the code)
# -----------------------------------------------------------------------------

Write-Step "[4/6] Python package"
# Windows: a running image inside the tool venv makes `uv tool install --force`
# fail with "Access is denied" -- the console must be down from here on.
Stop-Console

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

function Install-Package {
    $constraintsFile = Join-Path $env:TEMP ("corvin-constraints-" + [guid]::NewGuid().ToString("N") + ".txt")
    $uvArgs = @("tool", "install", "--force", "--python", ">=3.11,<3.15")
    if (Get-UvLockConstraints -UvCommand $UvExe -RepoDir $Src -OutFile $constraintsFile) {
        $uvArgs += @("--constraints", $constraintsFile)
    } else {
        Write-Warn "uv.lock could not be read - installing the newest matching versions instead"
    }
    $uvArgs += @("--editable", "$Src[browser]")
    $rc = ((Invoke-Native -Exe $UvExe -Arguments $uvArgs) -eq 0)
    Remove-Item -LiteralPath $constraintsFile -Force -ErrorAction SilentlyContinue
    return $rc
}
function Install-PackageHealing {
    if (Install-Package) { return $true }
    Write-LogFile "retry: stopping stragglers and removing the tool venv"
    $script:Stopped = $false; Stop-Console
    if ((Invoke-Native -Exe $UvExe -Arguments @("tool", "uninstall", "corvinos")) -ne 0) { $null = Remove-Tree $script:ToolEnv }
    if (Install-Package) { return $true }
    Write-LogFile "retry: clean uv cache"
    $null = Invoke-Native -Exe $UvExe -Arguments @("cache", "clean", "corvinos")
    return (Install-Package)
}
Write-Host "  ... installing corvinos from $Src"
$PkgOk = Install-PackageHealing
if ($PkgOk) { Write-Ok "corvinos installed (editable)" }
else {
    Show-LastOutput
    if (@($script:LastOutput) -match 'blocked by group policy|1260') {
        Write-Warn "Group Policy (AppLocker/WDAC) blocks programs under $ToolDir -- ask IT for an allow rule"
    }
    Write-Warn "package install failed (see $LogFile)"
}
# The first interpreter start after a fresh install is cold: bytecode is compiled
# and antivirus scans every new file, which measured ~3 minutes before the
# console wrote its first log line -- longer than the verification window, so a
# good update was rolled back. Pay that cost here, visibly, not inside the wait.
if ($PkgOk -and (Test-Path -LiteralPath $ToolPy)) {
    Write-Host "  ... warming up the new install (first start is slow)"
    $null = Invoke-Native -Exe $ToolPy -Arguments @("-W", "ignore", "-c", "import corvin_console.standalone")
}
$null = Invoke-Native -Exe $UvExe -Arguments @("tool", "dir", "--bin")
$binDir =([string]($script:LastOutput | Select-Object -Last 1)).Trim()
if ($binDir -and (Test-Path -LiteralPath $binDir)) { $env:PATH = "$binDir;$env:PATH" }

# The new bundle goes live only now, with the console down.
if ($BuildOk) {
    $null = Remove-Tree (Join-Path $Web "dist.prev")
    if (Test-Path -LiteralPath $Dist) { Rename-Item -LiteralPath $Dist -NewName "dist.prev" -ErrorAction SilentlyContinue }
    Rename-Item -LiteralPath (Join-Path $Web "dist.next") -NewName "dist" -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath (Join-Path $Dist "index.html")) {
        $entry = [regex]::Match((Get-Content -LiteralPath (Join-Path $Dist "index.html") -Raw), 'assets/index-[^"]*\.js').Value
        Write-Ok "new build in place ($entry)"
    } else {
        if (Test-Path -LiteralPath (Join-Path $Web "dist.prev")) { Rename-Item -LiteralPath (Join-Path $Web "dist.prev") -NewName "dist" -ErrorAction SilentlyContinue }
        $BuildOk = $false
        Write-Warn "swap failed -- previous build restored"
    }
    if ($BuildOk) { Send-UpdateProgress ui_build ok $entry } else { Send-UpdateProgress ui_build failed "swap failed" }
}
else { Send-UpdateProgress ui_build failed "frontend not rebuilt" }

# -----------------------------------------------------------------------------
# 5. Voice model + restart
# -----------------------------------------------------------------------------

Write-Step "[5/6] Services"
# The offline voice model for the configured language is re-checked (and
# re-fetched if an earlier download was interrupted) -- never blocks the update.
if (Test-Path -LiteralPath $ToolPy) {
    $voiceDir = if ($env:VOICE_CONFIG_DIR) { $env:VOICE_CONFIG_DIR } else {
        Join-Path $(if ($env:XDG_CONFIG_HOME) { $env:XDG_CONFIG_HOME } else { Join-Path $env:USERPROFILE ".config" }) "corvin-voice" }
    $lang = ""
    try {
        $profileJson = Get-Content -LiteralPath (Join-Path $voiceDir "profile.json") -Raw -ErrorAction Stop | ConvertFrom-Json
        $lang = [string]$profileJson.display_language
        if (-not $lang -and $profileJson.identity) { $lang = [string]$profileJson.identity.display_language }
    } catch { }
    $langs = @()
    if ($lang -and $lang -ne "en") { $langs += $lang }
    $langs += "en"
    if ((Invoke-Native -Exe $ToolPy -Arguments (@("-m", "corvinOS.shared.voice_models") + $langs)) -eq 0) { Write-Ok "offline voice model ($($langs -join ' + '))" }
    else { Write-Warn "offline voice model not ready -- the console retries it; online voices still work" }
}

# A task whose action points at a file that no longer exists (an older
# installer's wrapper .vbs, a moved uv bin dir) "starts" fine and launches
# nothing. A task whose action launches corvinos-serve.exe DIRECTLY (no
# wscript.exe wrapper) is a different, equally real bug: Task Scheduler shows
# the window of any console-subsystem exe it starts itself -- there is no
# Scheduled-Task equivalent of -WindowStyle Hidden, since that flag only
# works when POWERSHELL, not Task Scheduler, calls CreateProcess -- so a
# visible terminal opens at every logon and every time this script restarts
# the task. Both shapes get the same repair: point it at the current
# corvinos-serve through a generated WScript.Shell .vbs wrapper, exactly as
# install.ps1 registers it and bridge.ps1 already does for the per-channel
# bridge tasks (wscript.exe is a GUI-subsystem executable with no console of
# its own; WshShell.Run(cmd, 0, False) hides the CHILD window at creation).
function Expand-EnvPath {
    param([string]$Path)
    $out = $Path
    foreach ($m in @([regex]::Matches($Path, '%([^%]+)%'))) {
        $v = (Get-Item -LiteralPath "env:$($m.Groups[1].Value)" -ErrorAction SilentlyContinue).Value
        if ($v) { $out = $out.Replace($m.Value, $v) }
    }
    return $out
}

function Test-TaskActionValid {
    param($Task)
    foreach ($a in @($Task.Actions)) {
        $exe = ([string]$a.Execute).Trim('"')
        if (-not $exe) { return $false }
        if ((Split-Path -Leaf $exe) -notmatch '(?i)^wscript(\.exe)?$') {
            # Not wrapped through wscript.exe at all -- a visible-window task,
            # migrate it regardless of whether the target exe still exists.
            return $false
        }
        if ([string]$a.Arguments -match '"([^"]+\.(vbs|js|wsf))"|(\S+\.(vbs|js|wsf))') {
            $target = if ($Matches[1]) { $Matches[1] } else { $Matches[3] }
            if (-not (Test-Path -LiteralPath (Expand-EnvPath $target))) { return $false }
        }
    }
    return $true
}

function New-HiddenConsoleAction {
    param([string]$TaskName, [string]$ExePath, [int]$ServePort)
    $vbsDir = Join-Path $CorvinHome "bin"
    $null = New-Item -ItemType Directory -Force -Path $vbsDir -ErrorAction SilentlyContinue
    $vbsPath = Join-Path $vbsDir "$TaskName.vbs"
    $targetCmd = "`"$ExePath`" --no-browser --port $ServePort"
    $vbsEscaped = $targetCmd.Replace('"', '""')
    # CORVIN_HOME and PYTHONUTF8=1 into wscript's process env, inherited by
    # the console it starts (same as install.ps1's wrapper): Task Scheduler
    # passes no CORVIN_HOME, and without it the console resolves a different
    # root than the one this install uses.
    $homeEscaped = $CorvinHome.Replace('"', '""')
    $vbs = @(
        "CreateObject(""WScript.Shell"").Environment(""PROCESS"")(""CORVIN_HOME"") = ""$homeEscaped""",
        "CreateObject(""WScript.Shell"").Environment(""PROCESS"")(""PYTHONUTF8"") = ""1""",
        "CreateObject(""WScript.Shell"").Run ""$vbsEscaped"", 0, False"
    )
    Set-Content -LiteralPath $vbsPath -Value $vbs -Encoding Unicode
    return New-ScheduledTaskAction -Execute "wscript.exe" -Argument "//B `"$vbsPath`""
}

function Repair-ConsoleTask {
    param($Task)
    if (-not $Task -or (Test-TaskActionValid $Task)) { return }
    $serve = Get-Command corvinos-serve -ErrorAction SilentlyContinue
    if (-not $serve) { return }
    try {
        $action = New-HiddenConsoleAction -TaskName $Task.TaskName -ExePath $serve.Source -ServePort $Port
        $null = Set-ScheduledTask -TaskName $Task.TaskName -TaskPath $Task.TaskPath -Action $action -ErrorAction Stop
        Write-Ok "repaired autostart task $($Task.TaskName) (hidden launcher)"
    } catch {
        Write-LogFile "could not repair task $($Task.TaskName): $($_.Exception.Message)"
    }
}

# A console that dies on its own (killed with the session that started it, an OOM, a crash
# without a traceback -- measured 2026-10-19: console.log simply stops, task state "Ready")
# stays down until the next logon, because the autostart task fires once. The task therefore
# also repeats every 5 minutes and runs an IDEMPOTENT launcher (~/.corvin/bin/
# corvin-ensure-console.ps1, the ONE supported supervisor on Windows): it exits at once while
# the console answers HTTP; while a process still LISTENS on the port but does not answer it
# never starts a second console, and only after 10 minutes of that it stops the listener and
# starts one console; with no listener it starts one (unless one is still cold-starting).
# Log: ~/.corvin/logs/ensure-console.log. MultipleInstances=IgnoreNew.
function Install-ConsoleWatchdog {
    param($Task)
    if (-not $Task -or -not $HaveTaskCmdlets) { return }
    $serve = Get-Command corvinos-serve -ErrorAction SilentlyContinue
    if (-not $serve) { return }
    try {
        $binDir = Join-Path $CorvinHome "bin"
        $null = New-Item -ItemType Directory -Force -Path $binDir -ErrorAction SilentlyContinue
        $ps1 = Join-Path $binDir "corvin-ensure-console.ps1"
        # The launcher body: a literal here-string (nothing in it expands here); the three
        # __TOKENS__ are filled in below with single-quote-escaped values.
        $body = @'
# Generated by update.ps1 -- keeps exactly ONE console answering on its port.
# Never while an install/update holds its lock: that run stops the console on purpose.
if (Test-Path -LiteralPath (Join-Path $env:TEMP "corvinos-setup.lock")) { exit 0 }
$port = __PORT__
$serve = '__SERVE__'
$env:CORVIN_HOME = '__HOME__'
$env:PYTHONUTF8 = "1"
# A console that is bound but does not answer HTTP (overloaded, event loop starved, accept
# backlog full) is never duplicated: a second console cannot bind the port but still boots
# everything and adds load (2026-11-06: two extra consoles beside a wedged one). Only when
# the SAME listener has not answered for $wedgeAfterMin minutes is it stopped and one console
# started in its place.
$wedgeAfterMin = 10
$runDir = Join-Path $env:CORVIN_HOME "run"
$marker = Join-Path $runDir "console-unresponsive.json"
$log = Join-Path $env:CORVIN_HOME "logs\ensure-console.log"
function Write-EnsureLog([string]$m) {
    try { Add-Content -LiteralPath $log -Value ("{0} {1}" -f (Get-Date).ToString("s"), $m) -Encoding UTF8 } catch { }
}
function Test-ConsoleAnswers {
    # any HTTP answer (also 401/404/500) means the event loop is alive
    try {
        $rq = [Net.HttpWebRequest]::Create("http://127.0.0.1:$port/console/")
        $rq.Timeout = 20000; $rq.ReadWriteTimeout = 20000; $rq.AllowAutoRedirect = $false; $rq.Proxy = $null
        $rs = $rq.GetResponse(); $rs.Close(); return $true
    } catch [Net.WebException] {
        if ($_.Exception.Response) { $_.Exception.Response.Close(); return $true }
        return $false
    } catch { return $false }
}
function Get-ListenerPid {
    try {
        $l = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction Stop)
        if ($l.Count -gt 0) { return [int]$l[0].OwningProcess }
        return $null
    } catch { }
    # no NetTCPIP module: netstat (state column is localized, so match the 0.0.0.0:0 / [::]:0 peer)
    $rx = "^\s*TCP\s+\S+:$port\s+(0\.0\.0\.0:0|\[::\]:0)\s+\S+\s+(\d+)\s*$"
    foreach ($ln in @(netstat -ano -p tcp) + @(netstat -ano -p tcpv6)) {
        if ($ln -match $rx) { return [int]$Matches[2] }
    }
    return $null
}
if (Test-ConsoleAnswers) { Remove-Item -LiteralPath $marker -ErrorAction SilentlyContinue; exit 0 }
$listener = Get-ListenerPid
if ($listener) {
    # Only ever stop a CorvinOS console: the port may be held by another program (or by
    # a process whose command line we cannot read) -- that is logged once and left alone.
    $owner = $null
    try { $owner = [string](Get-CimInstance Win32_Process -Filter "ProcessId=$listener" -ErrorAction Stop).CommandLine } catch { }
    if (-not ($owner -match 'corvin_console|corvinos-serve|corvin_gateway')) {
        $foreign = Join-Path $runDir "console-port-foreign.txt"
        $seen = $null
        try { $seen = (Get-Content -LiteralPath $foreign -Raw -ErrorAction Stop).Trim() } catch { }
        if ($seen -ne "$listener") {
            $null = New-Item -ItemType Directory -Force -Path $runDir -ErrorAction SilentlyContinue
            Set-Content -LiteralPath $foreign -Value "$listener" -Encoding ASCII
            Write-EnsureLog "port $port is held by pid $listener, which is not a CorvinOS console; leaving it alone"
        }
        exit 0
    }
    $since = $null
    try {
        $m = Get-Content -LiteralPath $marker -Raw -ErrorAction Stop | ConvertFrom-Json
        if ([int]$m.pid -eq $listener) { $since = [datetime]::Parse([string]$m.since, $null, [Globalization.DateTimeStyles]::RoundtripKind) }
    } catch { }
    if (-not $since) {
        $null = New-Item -ItemType Directory -Force -Path $runDir -ErrorAction SilentlyContinue
        (@{ pid = $listener; since = (Get-Date).ToUniversalTime().ToString("o") } | ConvertTo-Json -Compress) |
            Set-Content -LiteralPath $marker -Encoding UTF8
        Write-EnsureLog "console pid $listener listens on port $port but does not answer HTTP; recovering only if it stays so for $wedgeAfterMin min"
        exit 0
    }
    if (((Get-Date).ToUniversalTime() - $since.ToUniversalTime()).TotalMinutes -lt $wedgeAfterMin) { exit 0 }
    Write-EnsureLog "console pid $listener has not answered HTTP for $wedgeAfterMin+ min; stopping it and starting one console"
    try { Stop-Process -Id $listener -Force -ErrorAction Stop } catch {
        Write-EnsureLog "could not stop pid ${listener}: $($_.Exception.Message)"; exit 0
    }
    Remove-Item -LiteralPath $marker -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 30 -and (Get-ListenerPid); $i++) { Start-Sleep -Seconds 1 }
    if (Get-ListenerPid) { Write-EnsureLog "port $port is still bound after stopping pid $listener; not starting"; exit 0 }
} else {
    Remove-Item -LiteralPath $marker -ErrorAction SilentlyContinue
    $me = Get-CimInstance Win32_Process -Filter "Name='corvinos-serve.exe'" -ErrorAction SilentlyContinue |
          Where-Object { $_.CreationDate -gt (Get-Date).AddMinutes(-3) }
    if ($me) { exit 0 }   # a console that is still starting (cold start is slow, the port binds last)
}
Start-Process -FilePath $serve -ArgumentList @("--no-browser", "--port", "$port") -WindowStyle Hidden
Write-EnsureLog "started corvinos-serve on port $port"
'@
        $body = $body.Replace('__PORT__', "$Port").
            Replace('__SERVE__', ($serve.Source -replace "'", "''")).
            Replace('__HOME__', ($CorvinHome -replace "'", "''"))
        # Unicode (UTF-16 LE + BOM) for both generated files: ASCII turns a
        # non-ASCII profile path into '?', and wscript.exe / PowerShell 5.1
        # read a BOM-less file as ANSI.
        Set-Content -LiteralPath $ps1 -Value $body -Encoding Unicode
        $vbs = Join-Path $binDir "$($Task.TaskName).vbs"
        $cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File ""$ps1"""
        Set-Content -LiteralPath $vbs -Value ("CreateObject(""WScript.Shell"").Run """ + $cmd.Replace('"', '""') + """, 0, False") -Encoding Unicode
        $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "//B `"$vbs`""
        $logon  = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
        $null = Set-ScheduledTask -TaskName $Task.TaskName -TaskPath $Task.TaskPath -Action $action -Trigger @($logon, $repeat) -ErrorAction Stop
        Write-Ok "console watchdog active (checks every 5 min)"
    } catch {
        Write-LogFile "could not install the console watchdog: $($_.Exception.Message)"
    }
}

function Start-ConsoleDirect {
    $serve = Get-Command corvinos-serve -ErrorAction SilentlyContinue
    if (-not $serve) { Write-Warn "corvinos-serve not found -- cannot start the console"; return }
    Start-Process -FilePath $serve.Source -ArgumentList @("--no-browser", "--port", "$Port") -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir "console-stdout.log") -RedirectStandardError (Join-Path $LogDir "console-stderr.log")
    Write-LogFile "started corvinos-serve directly"
}

function Enable-DisabledTasks {
    # Re-arm the console watchdog tasks Stop-Console disabled. Called by Start-ConsoleAgain, by
    # the two early exits after Stop-Console and by the trap below: a half-failed update must
    # leave the host WITH its 5-minute self-healing, not without (review REF-11, 2026-10-21).
    foreach ($t in @($script:DisabledTasks)) {
        try { $null = Enable-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction Stop } catch { }
    }
    $script:DisabledTasks = @()
}

function Start-ConsoleAgain {
    $started = $false
    Enable-DisabledTasks
    foreach ($t in @($script:RestartTasks) + @($ConsoleTask)) {
        if (-not $t -or -not ($t.TaskName -like 'CorvinOS-AutoRestart*' -or $t.TaskName -eq 'CorvinOS-Console')) { continue }
        Repair-ConsoleTask $t
        Install-ConsoleWatchdog $t
    }
    foreach ($t in $script:RestartTasks) {
        # The AutoRestart task runs corvin-ensure-console.ps1, which exits at once while the
        # setup lock exists -- and this run holds it. Starting it here is a guaranteed no-op
        # that only costs the 15 s wait below, then the "launched no console" warning.
        if ($script:LockHeld -and $t.TaskName -like 'CorvinOS-AutoRestart*') { continue }
        try { Start-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction Stop; $started = $started -or ($t.TaskName -like 'CorvinOS-AutoRestart*' -or $t.TaskName -eq 'CorvinOS-Console') } catch { }
    }
    if (-not $started -and $ConsoleTask) {
        try { Start-ScheduledTask -TaskName $ConsoleTask.TaskName -TaskPath $ConsoleTask.TaskPath -ErrorAction Stop; $started = $true } catch { }
    }
    if ($started) {
        # Starting a task proves nothing (a broken action, a policy, a launcher
        # that exits at once). Trust it only once a console process exists.
        $alive = $false
        for ($i = 0; $i -lt 15 -and -not $alive; $i++) {
            Start-Sleep -Seconds 1
            $alive = (@(Get-CorvinProcesses).Count -gt 0) -or ((Get-PortState -TargetPort $Port) -eq "mine")
        }
        if (-not $alive) {
            Write-Warn "the autostart task launched no console -- starting it directly"
            $started = $false
        }
    }
    if (-not $started) { Start-ConsoleDirect }
    $script:Stopped = $false
}

# The entry bundle /console/ hands out. curl.exe --noproxy: a machine-wide
# proxy (PAC) otherwise intercepts 127.0.0.1 and answers with its own page.
function Get-ServedEntry {
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    $body = ""
    if ($curl) {
        $null = Invoke-Native -Exe $curl.Source -Arguments @("-s", "--noproxy", "*", "-m", "5", "$BaseUrl/console/")
        $body = $script:LastOutput -join "`n"
    } else {
        try { $body = (Invoke-WebRequest -Uri "$BaseUrl/console/" -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop).Content } catch { }
    }
    return [regex]::Match([string]$body, 'assets/index-[^"]*\.js').Value
}

# Live = THIS user's console serves dist's entry bundle. Never a foreign one.
function Wait-Live {
    param([int]$Seconds)
    $want = ""
    if (Test-Path -LiteralPath (Join-Path $Dist "index.html")) {
        $want = [regex]::Match((Get-Content -LiteralPath (Join-Path $Dist "index.html") -Raw), 'assets/index-[^"]*\.js').Value
    }
    # Patience is counted per poll, never as a wall-clock deadline: a standby
    # during the wait advanced Get-Date by 50 minutes (2026-12-05), the deadline
    # read as expired after ONE probe of a console that had not answered yet, and
    # a healthy update was rolled back. One round counts at most $maxStep seconds,
    # so a suspend gap costs one round of patience whichever clock includes it.
    $maxStep = 15.0
    $spent = 0.0
    $got = ""
    while ($spent -lt $Seconds) {
        $round = [System.Diagnostics.Stopwatch]::StartNew()
        $state = Get-PortState -TargetPort $Port
        if ($state -eq "foreign") { $script:ForeignPort = $true; return $false }
        if ($state -eq "mine") {
            $got = Get-ServedEntry
            if ($got -and (-not $want -or $got -eq $want)) { return $true }
        }
        Start-Sleep -Seconds 2
        $took = $round.Elapsed.TotalSeconds
        if ($took -gt $maxStep) {
            Write-LogFile ("one wait round took {0:N0}s (standby or a stalled machine) -- counted as {1}s" -f $took, $maxStep)
            $took = $maxStep
        }
        $spent += $took
    }
    Write-LogFile "served '$got', expected '$want'"
    return $false
}

if ($NoRestart) {
    Send-UpdateProgress verification skipped "no restart"
    Write-Ok "restart skipped (-NoRestart) -- restart the console to load the update"
    Enable-DisabledTasks
    Exit-SetupLock
    exit 0
}

$script:ForeignPort = $false
if ((Get-PortState -TargetPort $Port) -eq "foreign") {
    Write-Host ""
    Write-Warn "port $Port is held by ANOTHER user's CorvinOS on this machine."
    Write-Warn "The update itself is installed; start yours on a free port: corvinos-serve --port <n>"
    Enable-DisabledTasks
    Exit-SetupLock
    exit 2
}
Start-ConsoleAgain
Write-Host "  ... waiting for the console"
$Live = Wait-Live 420
if ($Live) { Write-Ok "console is serving the new build" } else { Write-Warn "console did not come up with the new build" }

# -----------------------------------------------------------------------------
# 6. Verify (over the wire, like a browser)
# -----------------------------------------------------------------------------

Write-Step "[6/6] Verify"
Send-UpdateProgress verification running
$VerifyOk = $false
if ($Live -and $PkgOk) {
    $verifyScript = Join-Path $Src "scripts\verify_install.py"
    # Piped stdout makes Python fall back to the ANSI code page, where the
    # checker's own output characters raise UnicodeEncodeError -- which would
    # read as a failed verification and roll back a good update.
    $env:PYTHONIOENCODING = "utf-8"
    $py = if (Test-Path -LiteralPath $ToolPy) { $ToolPy } else { "" }
    if ($py -and (Test-Path -LiteralPath $verifyScript)) {
        $code = Invoke-Native -Exe $py -Arguments @($verifyScript, "--url", $BaseUrl, "--dist", $Dist, "--wait", "60")
        foreach ($l in $script:LastOutput) { Write-Host "  $l" }
        $VerifyOk = ($code -eq 0)
    } else {
        $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
        if ($curl) { $VerifyOk = ((Invoke-Native -Exe $curl.Source -Arguments @("-fs", "--noproxy", "*", "-m", "5", "$BaseUrl/v1/console/healthz")) -eq 0) }
    }
}

if ($VerifyOk) {
    Send-UpdateProgress verification ok
    Write-Host ""
    Write-Host "CorvinOS is up to date and running." -ForegroundColor Green
    Write-Host "  $BaseUrl/console/   (reload the tab: Ctrl+Shift+R)"
    if ($script:BackupRef) { Write-Host "  previous code kept on branch: $($script:BackupRef)" }
    if ($script:Stashed) { Write-Host "  your local changes: git stash list  (re-apply: git stash apply $($script:StashSha))" }
    $null = Remove-Tree "$Src.prev"
    Exit-SetupLock
    exit 0
}

# -----------------------------------------------------------------------------
# Rollback
# -----------------------------------------------------------------------------

Send-UpdateProgress verification failed "the updated console did not verify"
Write-Host ""
if ($script:ForeignPort) {
    Write-Warn "port $Port was taken by ANOTHER user's CorvinOS -- not verifying against it, not rolling back."
    Write-Warn "Start yours on a free port: corvinos-serve --port <n>"
    Exit-SetupLock
    exit 2
}
Write-Host "  The updated console did not verify." -ForegroundColor Red
if ($NoRollback -or $ConsoleOnly) {
    Write-Host "  Kept as is (-NoRollback / -ConsoleOnly). Log: $LogFile"
    Exit-SetupLock
    exit 2
}
Write-Step "Rolling back"
$rb = $true
Stop-Console
if ($PrevRev -and (Test-Path -LiteralPath (Join-Path $Src ".git")) -and $Kind -eq "checkout") {
    # A developer checkout can hold uncommitted work here; `reset --hard` would
    # destroy it with no copy left (same fix as update.sh). Move HEAD back only
    # if the update moved it, with --keep, which refuses instead of overwriting.
    if ((Get-Rev) -ne $PrevRev) {
        if ((Invoke-Git @("reset", "-q", "--keep", $PrevRev)) -ne 0) {
            # Still the NEW code: restoring the old frontend or reinstalling now
            # would pair an old bundle with new code. Leave everything as is.
            $newShort = "$(Get-Rev)".Substring(0, [Math]::Min(9, "$(Get-Rev)".Length))
            $oldShort = $PrevRev.Substring(0, [Math]::Min(9, $PrevRev.Length))
            Write-Host "  Not rolled back: your uncommitted changes overlap files the update changed." -ForegroundColor Red
            Write-Host "  The code is still the updated revision $newShort, with your changes intact."
            Write-Host "  To go back to ${oldShort}:  git -C `"$Src`" stash; git -C `"$Src`" reset --keep $oldShort"
            Write-Host "  then run update.ps1 -ConsoleOnly (and git stash pop). Log: $LogFile"
            Start-ConsoleAgain
            Exit-SetupLock
            exit 2
        }
        # 2026-12-05: the log said "reset --keep" and the reflog holds no reset --
        # the code stayed new while the run reported a rollback. Never claim it.
        $after = "$(Get-Rev)"
        Write-LogFile "rollback reset: HEAD is now '$after', wanted '$PrevRev'"
        if ($after -ne $PrevRev) {
            Write-Host "  Not rolled back: HEAD is $after after the reset, not $PrevRev. Log: $LogFile" -ForegroundColor Red
            Start-ConsoleAgain
            Exit-SetupLock
            exit 2
        }
    }
} elseif ($PrevRev -and (Test-Path -LiteralPath (Join-Path $Src ".git"))) {
    if ((Invoke-Git @("reset", "-q", "--hard", $PrevRev)) -ne 0) { $rb = $false }
} elseif ($script:ZipSwapped -and (Test-Path -LiteralPath "$Src.prev")) {
    foreach ($keep in @(".corvin", "core\console\corvin_console\web-next\node_modules")) {
        $from = Join-Path $Src $keep
        if (Test-Path -LiteralPath $from) {
            $to = Join-Path "$Src.prev" $keep
            $null = Remove-Tree $to
            $null = New-Item -ItemType Directory -Path (Split-Path -Parent $to) -Force
            Move-Item -LiteralPath $from -Destination $to -ErrorAction SilentlyContinue
        }
    }
    $null = Remove-Tree "$Src.failed"
    Move-Item -LiteralPath $Src -Destination "$Src.failed" -ErrorAction SilentlyContinue
    Move-Item -LiteralPath "$Src.prev" -Destination $Src -ErrorAction SilentlyContinue
    if (-not (Test-Path -LiteralPath (Join-Path $Src "pyproject.toml"))) { $rb = $false }
}
if (Test-Path -LiteralPath (Join-Path $Web "dist.prev")) {
    $null = Remove-Tree $Dist
    Rename-Item -LiteralPath (Join-Path $Web "dist.prev") -NewName "dist" -ErrorAction SilentlyContinue
    if (-not (Test-Path -LiteralPath $Dist)) { $rb = $false }
}
Write-Host "  ... reinstalling the previous version"
if (-not (Install-PackageHealing)) { $rb = $false }
Start-ConsoleAgain
if ($rb -and (Wait-Live 420)) {
    Write-Host "  Rolled back -- the previous version is running. Log: $LogFile" -ForegroundColor Yellow
    Exit-SetupLock
    exit 1
}
Write-Host "  Rollback failed too. Repair: .\install.ps1   Log: $LogFile" -ForegroundColor Red
Exit-SetupLock
exit 2

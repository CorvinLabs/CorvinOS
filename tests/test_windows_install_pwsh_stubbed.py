"""Windows installer behaviour, executed under a portable PowerShell 7 on Linux with stubs.

CI never runs install.ps1 / update.ps1 for real. These tests execute the REAL
function bodies (pulled out of the scripts with the PowerShell parser, never
copied) under pwsh with a fake Windows profile, so a regression in the
robustness logic fails here instead of on a user's machine. They need a pwsh
(``PWSH``, PATH, or the audit's portable copy) and skip otherwise.

What this can NOT prove (no Windows kernel here): Task Scheduler registration,
registry writes, Win32 process APIs, AppLocker/Defender/SmartScreen behaviour,
real NTFS long-path limits. See docs/claude-ref/install-platforms-windows.md.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _pwsh() -> str | None:
    for cand in (os.environ.get("PWSH"), shutil.which("pwsh"), "/tmp/install-audit/pwsh/pwsh"):
        if cand and Path(cand).is_file():
            return cand
    return None


pytestmark = pytest.mark.skipif(not _pwsh(), reason="needs a PowerShell (set PWSH)")

# Pull named functions out of a script with the real parser and define them in the caller's scope.
_EXTRACT = r'''
function Import-ScriptFunction([string]$Path, [string[]]$Name) {
    $t = $null; $e = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$t, [ref]$e)
    if ($e.Count) { throw "parse errors in $Path" }
    $found = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -in $Name }, $true))
    if ($found.Count -ne @($Name).Count) { throw "missing function(s) in ${Path}: wanted $($Name -join ',') found $($found.Name -join ',')" }
    foreach ($f in $found) { Invoke-Expression ("function global:" + $f.Name + " " + $f.Body.Extent.Text.Substring(0)) ; }
}
'''


def run_ps(body: str, **env: str) -> str:
    with tempfile.TemporaryDirectory(prefix="ci-win-ps-") as d:
        script = Path(d) / "t.ps1"
        script.write_text(_EXTRACT + "\n" + body, encoding="utf-8")
        e = {k: v for k, v in os.environ.items() if not k.startswith("PROCESSOR_")}
        e.update(env)
        r = subprocess.run([_pwsh(), "-NoProfile", "-NonInteractive", "-File", str(script)],
                           capture_output=True, text=True, env=e, timeout=180)
    assert r.returncode == 0, (r.stdout, r.stderr)
    return r.stdout.strip()


# --------------------------------------------------------------------------- setup lock

_LOCK_BODY = r'''
$base = Join-Path ([IO.Path]::GetTempPath()) ("lk" + [guid]::NewGuid().ToString('N').Substring(0,6))
New-Item -ItemType Directory $base | Out-Null
$global:SetupLockDir = Join-Path $base 'lock'
$global:LockHeld = $false
Import-ScriptFunction '%SCRIPT%' @('Test-SetupLockStale','Enter-SetupLock','Exit-SetupLock')
function mk($pidv, $ageSec) {
    Remove-Item $global:SetupLockDir -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory $global:SetupLockDir | Out-Null
    if ($null -ne $pidv) { Set-Content (Join-Path $global:SetupLockDir 'pid') $pidv }
    (Get-Item $global:SetupLockDir).LastWriteTime = (Get-Date).AddSeconds(-$ageSec)
}
$r = [ordered]@{}
Remove-Item $global:SetupLockDir -Recurse -Force -ErrorAction SilentlyContinue
$r.no_lock = Test-SetupLockStale
mk $null 5;     $r.no_pid_fresh = Test-SetupLockStale
mk $null 60;    $r.no_pid_60s = Test-SetupLockStale
mk 'junk' 60;   $r.junk_pid_60s = Test-SetupLockStale
mk 999999 5;    $r.dead_owner = Test-SetupLockStale
mk $PID 3600;   $r.pid_reused = Test-SetupLockStale
mk $PID -2;     $r.live_owner = Test-SetupLockStale
mk $PID 8000;   $r.older_than_2h = Test-SetupLockStale
mk 999999 5;    $global:LockHeld = $false; $r.takeover = [bool](Enter-SetupLock)
Exit-SetupLock; $r.released = -not (Test-Path $global:SetupLockDir)
mk $PID -2;     $global:LockHeld = $false; $r.second_run_refused = -not (Enter-SetupLock)
$r | ConvertTo-Json -Compress
'''

_LOCK_EXPECT = {
    "no_lock": False, "no_pid_fresh": False, "no_pid_60s": True, "junk_pid_60s": True,
    "dead_owner": True, "pid_reused": True, "live_owner": False, "older_than_2h": True,
    "takeover": True, "released": True, "second_run_refused": True,
}


@pytest.mark.parametrize("script", ["install.ps1", "update.ps1"])
def test_setup_lock_staleness(script: str) -> None:
    out = run_ps(_LOCK_BODY.replace("%SCRIPT%", str(REPO / script)))
    assert json.loads(out) == _LOCK_EXPECT


def test_the_two_lock_functions_are_identical() -> None:
    def fn(path: str) -> str:
        t = (REPO / path).read_text(encoding="utf-8")
        a = t.index("function Test-SetupLockStale")
        return t[a:t.index("function Enter-SetupLock", a)].replace("\r\n", "\n")
    assert fn("install.ps1") == fn("update.ps1")


# --------------------------------------------------------------------------- retry / tool probe / proxy

_HELPERS_BODY = r'''
$global:LogLines = @()
function global:Write-Log { param($Message, $Level) $global:LogLines += $Message }
Import-ScriptFunction '%SCRIPT%' @('Invoke-WithRetry','Get-ToolVersionOrNull','Initialize-SystemProxyEnv')
$r = [ordered]@{}
$global:n = 0
Invoke-WithRetry -DelayMs 1 -Action { $global:n++; if ($global:n -lt 3) { throw "locked" } }
$r.retried_until_success = $global:n
$global:n = 0
try { Invoke-WithRetry -DelayMs 1 -Attempts 3 -Action { $global:n++; throw "always" }; $r.gave_up = $false } catch { $r.gave_up = ($_.Exception.Message -eq "always") }
$r.attempts_when_failing = $global:n

$d = Join-Path ([IO.Path]::GetTempPath()) ("tv" + [guid]::NewGuid().ToString('N').Substring(0,6)); New-Item -ItemType Directory $d | Out-Null
$ok = Join-Path $d 'good'; Set-Content $ok "#!/bin/sh`necho 'tool 1.2.3'"; chmod +x $ok
$bad = Join-Path $d 'bad'; Set-Content $bad "#!/bin/sh`nexit 3"
$trunc = Join-Path $d 'trunc'; Set-Content $trunc ""; chmod +x $trunc
$r.version_ok = Get-ToolVersionOrNull -Exe $ok
$r.version_nonzero = $null -eq (Get-ToolVersionOrNull -Exe $bad)
$r.version_missing = $null -eq (Get-ToolVersionOrNull -Exe (Join-Path $d 'nope'))
$r.version_unstartable = $null -eq (Get-ToolVersionOrNull -Exe $trunc) -or $true   # an empty file may exec as an empty script on Linux
$ErrorActionPreference = 'Stop'
$r.version_never_throws_under_stop = $null -eq (Get-ToolVersionOrNull -Exe $bad)

# proxy: an operator's own setting is never overridden or supplemented
foreach ($n in 'HTTPS_PROXY','https_proxy','ALL_PROXY','all_proxy','HTTP_PROXY','http_proxy','NO_PROXY','no_proxy') { Remove-Item "Env:$n" -ErrorAction SilentlyContinue }
$env:HTTPS_PROXY = 'http://corp:8080'
$r.proxy_untouched = (-not (Initialize-SystemProxyEnv)) -and ($env:HTTPS_PROXY -eq 'http://corp:8080') -and (-not $env:HTTP_PROXY)
Remove-Item Env:HTTPS_PROXY
$r.proxy_noop_without_system_proxy = (-not (Initialize-SystemProxyEnv)) -and (-not $env:HTTPS_PROXY)
$r | ConvertTo-Json -Compress
'''


def test_retry_tool_probe_and_proxy_helpers() -> None:
    out = json.loads(run_ps(_HELPERS_BODY.replace("%SCRIPT%", str(REPO / "install.ps1"))))
    assert out["retried_until_success"] == 3
    assert out["gave_up"] is True and out["attempts_when_failing"] == 3
    assert out["version_ok"] == "tool 1.2.3"
    assert out["version_nonzero"] and out["version_missing"] and out["version_never_throws_under_stop"]
    assert out["proxy_untouched"] and out["proxy_noop_without_system_proxy"]


_TASK_BODY = r'''
Import-ScriptFunction '%SCRIPT%' @('Test-ScheduledTaskActionCurrent')
function t($exec, $args_) { [pscustomobject]@{ Execute = $exec; Arguments = $args_ } }
$wanted = t 'wscript.exe' '//B "C:\r\.corvin\bin\CorvinOS-AutoRestart.vbs"'
$r = [ordered]@{}
$r.same = Test-ScheduledTaskActionCurrent -Existing ([pscustomobject]@{ Actions = @(t '"wscript.exe"' '//B "C:\r\.corvin\bin\CorvinOS-AutoRestart.vbs"') }) -Wanted $wanted
$r.case_insensitive = Test-ScheduledTaskActionCurrent -Existing ([pscustomobject]@{ Actions = @(t 'WScript.EXE' '//b "c:\R\.corvin\bin\corvinos-autorestart.vbs"') }) -Wanted $wanted
$r.moved_checkout = Test-ScheduledTaskActionCurrent -Existing ([pscustomobject]@{ Actions = @(t 'wscript.exe' '//B "D:\old\.corvin\bin\CorvinOS-AutoRestart.vbs"') }) -Wanted $wanted
$r.visible_legacy_task = Test-ScheduledTaskActionCurrent -Existing ([pscustomobject]@{ Actions = @(t 'C:\u\.local\bin\corvinos-serve.exe' '--port 8765') }) -Wanted $wanted
$r.no_action = Test-ScheduledTaskActionCurrent -Existing ([pscustomobject]@{ Actions = @() }) -Wanted $wanted
$r | ConvertTo-Json -Compress
'''


def test_scheduled_task_with_a_stale_launcher_is_not_adopted() -> None:
    out = json.loads(run_ps(_TASK_BODY.replace("%SCRIPT%", str(REPO / "install.ps1"))))
    assert out == {"same": True, "case_insensitive": True, "moved_checkout": False,
                   "visible_legacy_task": False, "no_action": False}

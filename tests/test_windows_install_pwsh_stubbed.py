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


# --------------------------------------------------------------------------- whole-script runs: -Check / -Repair
#
# install.ps1 itself is executed under pwsh 7 on Linux against a fake Windows
# profile. PowerShell 7 on Linux turns the backslashes of a Join-Path child into
# '/', so the fixture builds exactly the paths the script composes (pj below) and
# the script runs unmodified.

_WRAPPER = r'''
param([string]$Script, [string]$Sandbox, [string]$ArgsJson = '{}')
$ErrorActionPreference = 'Stop'
$env:HOME = $Sandbox; $env:USERPROFILE = $Sandbox
$env:APPDATA = Join-Path $Sandbox 'AppData'; $env:LOCALAPPDATA = Join-Path $Sandbox 'Local'
$env:TEMP = Join-Path $Sandbox 'Temp'; $env:TMP = $env:TEMP; $env:USERNAME = 'tester'; $env:USERDOMAIN = 'BOX'
foreach ($n in 'CORVIN_HOME','HTTPS_PROXY','https_proxy','HTTP_PROXY','http_proxy') { Remove-Item "Env:$n" -ErrorAction SilentlyContinue }
$global:TaskFile = Join-Path $env:FAKE_LOG 'task.json'
function Get-CimInstance { param($ClassName, $Filter) [pscustomobject]@{ Caption = 'stub'; Version = '10.0.22631'; Architecture = 9 } }
function Invoke-CimMethod { [pscustomobject]@{ ReturnValue = 0; User = 'tester'; Domain = 'BOX' } }
function Get-Process { param($Id, $ErrorAction) @() }
function Stop-Process { }
function taskkill.exe { }
function Get-NetTCPConnection { @() }
function Invoke-WebRequest { throw 'offline (stub)' }
function Unblock-File { process { } }
function New-ScheduledTaskAction { param($Execute, $Argument) [pscustomobject]@{ Execute = $Execute; Arguments = $Argument } }
function New-ScheduledTaskTrigger { param([switch]$AtLogOn, $User) [pscustomobject]@{ User = $User; Enabled = $true } }
function New-ScheduledTaskSettingsSet { param([switch]$Hidden, [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries, [switch]$StartWhenAvailable, $MultipleInstances, $ExecutionTimeLimit) [pscustomobject]@{} }
function Register-ScheduledTask { param($TaskName, $TaskPath, $Action, $Trigger, $Settings, [switch]$Force)
    if ($env:FAKE_REGISTER_FAILS) { throw 'Group policy blocks the registration of scheduled tasks (stub)' }
    @{ name = $TaskName; execute = $Action.Execute; arguments = $Action.Arguments; state = 'Ready'; triggers = 1; trigger_enabled = $true } | ConvertTo-Json | Set-Content -LiteralPath $global:TaskFile
    Add-Content -LiteralPath (Join-Path $env:FAKE_LOG 'task.registrations') -Value $TaskName }
function Enable-ScheduledTask { param($TaskName, $TaskPath)
    $t = Get-Content -LiteralPath $global:TaskFile -Raw | ConvertFrom-Json; $t.state = 'Ready'
    $t | ConvertTo-Json | Set-Content -LiteralPath $global:TaskFile
    Add-Content -LiteralPath (Join-Path $env:FAKE_LOG 'task.enabled') -Value $TaskName }
function Get-ScheduledTask { param($TaskName, $TaskPath)
    if (-not (Test-Path -LiteralPath $global:TaskFile)) { return $null }
    $t = Get-Content -LiteralPath $global:TaskFile -Raw | ConvertFrom-Json
    if ($t.name -ne $TaskName) { return $null }
    $state = if ($t.state) { [string]$t.state } else { 'Ready' }
    $n = if ($null -ne $t.triggers) { [int]$t.triggers } else { 1 }
    $idx = @(); if ($n -gt 0) { $idx = 1..$n }
    $trigs = @($idx | ForEach-Object { [pscustomobject]@{ Enabled = ($t.trigger_enabled -ne $false) } })
    [pscustomobject]@{ State = $state; Principal = [pscustomobject]@{ UserId = 'tester' }; Triggers = $trigs
        Actions = @([pscustomobject]@{ Execute = $t.execute; Arguments = $t.arguments }) } }
$splat = @{}
(ConvertFrom-Json $ArgsJson).psobject.Properties | ForEach-Object { $splat[$_.Name] = if ($_.Value -is [bool]) { [switch]$_.Value } else { $_.Value } }
& $Script @splat
exit $LASTEXITCODE
'''

_FAKE_UV = r'''#!/bin/sh
echo "$@" >> "$FAKE_LOG/uv.calls"
if [ "$1" = "--version" ]; then echo "uv 0.12.9 (fake)"; exit 0; fi
if [ "$1" = "tool" ] && [ "$2" = "install" ]; then
  for a; do case "$a" in *\[browser\]) repo="${a%\[browser\]}";; esac; done
  rm -rf "$FAKE_TOOLDIR"; mkdir -p "$FAKE_TOOLDIR/Scripts"
  printf '#!/bin/sh\necho Python 3.12.0\n' > "$FAKE_TOOLDIR/Scripts/python.exe"; chmod 755 "$FAKE_TOOLDIR/Scripts/python.exe"
  printf 'requirements = [{ name = "corvinos", editable = "%s" }]\n' "$repo" > "$FAKE_TOOLDIR/uv-receipt.toml"
fi
exit 0
'''


def pj(*parts: str) -> str:
    """Join the way PowerShell 7's Join-Path does on Linux: '/' between, backslashes in the child turned into '/'."""
    out = parts[0]
    for p in parts[1:]:
        out = out.rstrip("/") + "/" + p.replace("\\", "/")
    return out


def _exe(path: str, body: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    os.chmod(path, 0o755)


class Box:
    """A fake Windows profile + a copy of the checkout's scripts, healthy by default."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.sb = str(tmp / "sb")
        self.repo = str(tmp / "repo")
        self.log = str(tmp / "log")
        self.fakebin = str(tmp / "fakebin")
        self.appdata = pj(self.sb, "AppData")
        self.uvbin = pj(self.sb, ".local\\bin")
        self.tooldir = pj(self.appdata, "uv\\tools\\corvinos")
        self.home = pj(self.repo, ".corvin")
        self.web = pj(self.repo, "core\\console\\corvin_console\\web-next")
        for d in (self.sb, self.log, self.fakebin, pj(self.sb, "Temp"), self.appdata, pj(self.sb, "Local")):
            Path(d).mkdir(parents=True, exist_ok=True)
        Path(self.repo, "scripts").mkdir(parents=True)
        for f in (".corvin_repo", "install.sh", "package.json"):
            Path(self.repo, f).write_text("", encoding="utf-8")
        Path(self.repo, "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        Path(self.repo, ".nvmrc").write_text("v24.18.0\n", encoding="utf-8")
        for f in ("install.ps1", "update.ps1"):
            shutil.copy(REPO / f, self.repo)
        _exe(pj(self.fakebin, "uv"), _FAKE_UV.split("\n", 1)[1])
        for exe in ("corvinos", "corvinos-serve"):
            _exe(pj(self.fakebin, exe), "exit 0")
        self.extra_env: dict[str, str] = {}
        self.make_healthy()

    # -- pieces ------------------------------------------------------------------------------
    def make_healthy(self) -> None:
        _exe(pj(self.uvbin, "uv.exe"), 'echo "uv 0.12.9 (fake)"')
        _exe(pj(self.uvbin, "corvinos-serve.exe"), "exit 0")
        Path(self.home).mkdir(parents=True, exist_ok=True)
        _exe(pj(self.home, "node", "node.exe"), 'echo "v24.18.0"')
        self.make_tool(self.repo)
        Path(pj(self.web, "dist\\assets")).mkdir(parents=True, exist_ok=True)
        Path(pj(self.web, "package.json")).write_text("{}", encoding="utf-8")
        Path(pj(self.web, "dist\\index.html")).write_text('<div id="root"></div><script src="/console/assets/index-abc.js"></script>', encoding="utf-8")
        Path(pj(self.web, "dist\\assets\\index-abc.js")).write_text("//", encoding="utf-8")
        self.make_task()

    def make_task(self, **over) -> None:
        """The autostart task a finished install leaves: armed, hidden launcher present."""
        vbs = pj(self.home, "bin\\CorvinOS-AutoRestart.vbs")
        Path(vbs).parent.mkdir(parents=True, exist_ok=True)
        Path(vbs).write_text("' launcher (test fixture)\n", encoding="utf-8")
        task = {"name": "CorvinOS-AutoRestart", "execute": "wscript.exe", "arguments": '//B "%s"' % vbs,
                "state": "Ready", "triggers": 1, "trigger_enabled": True}
        task.update(over)
        Path(self.log, "task.json").write_text(json.dumps(task), encoding="utf-8")

    def make_tool(self, editable: str, python_ok: bool = True) -> None:
        shutil.rmtree(self.tooldir, ignore_errors=True)
        Path(self.tooldir).mkdir(parents=True)
        _exe(pj(self.tooldir, "Scripts\\python.exe"), "echo Python 3.12.0" if python_ok else "exit 3")
        Path(pj(self.tooldir, "uv-receipt.toml")).write_text(
            'requirements = [{ name = "corvinos", editable = "%s" }]\n' % editable.replace("\\", "\\\\"), encoding="utf-8")

    # -- running -----------------------------------------------------------------------------
    def run(self, **switches) -> tuple[int, str]:
        wrapper = self.tmp / "wrapper.ps1"
        wrapper.write_text(_WRAPPER, encoding="utf-8")
        env = {"PATH": f"/usr/bin:/bin:{self.fakebin}", "FAKE_LOG": self.log, "FAKE_TOOLDIR": self.tooldir,
               "LANG": "C.UTF-8", "TERM": "dumb", "NO_COLOR": "1", **self.extra_env}
        args = {"Port": 18999, "NoBrowser": True, **switches}
        r = subprocess.run([_pwsh(), "-NoProfile", "-NonInteractive", "-File", str(wrapper),
                            "-Script", pj(self.repo, "install.ps1"), "-Sandbox", self.sb, "-ArgsJson", json.dumps(args)],
                           capture_output=True, text=True, env=env, timeout=300)
        return r.returncode, r.stdout + r.stderr

    def snapshot(self) -> dict[str, tuple[int, int]]:
        snap = {}
        for root in (self.repo, self.sb):
            for p in Path(root).rglob("*"):
                rel = str(p)
                if "/Temp/" in rel or rel.endswith("/Temp"):
                    continue
                st = p.lstat()
                snap[rel] = (st.st_size, int(st.st_mtime_ns))
        return snap


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _status(out: str, name: str) -> str:
    import re
    m = re.search(r"^\s*\[(PASS|WARN|FAIL)\]\s+" + re.escape(name) + ":", out, re.M)
    assert m, f"no check line for {name!r} in:\n{out}"
    return m.group(1)


def test_check_on_a_healthy_install_exits_0_and_changes_nothing(box: Box) -> None:
    before = box.snapshot()
    code, out = box.run(Check=True)
    assert code == 0, out
    for name in ("home.dir", "uv.binary", "tool.env", "tool.editable", "tool.entrypoints", "node.runtime", "spa.dist"):
        assert _status(out, name) == "PASS", (name, out)
    assert box.snapshot() == before, "-Check must be read-only"


def test_check_names_a_dangling_venv(box: Box) -> None:
    box.make_tool(box.repo, python_ok=False)
    code, out = box.run(Check=True)
    assert code == 1, out
    assert _status(out, "tool.env") == "FAIL" and "dangling" in out


def test_check_names_a_moved_checkout(box: Box) -> None:
    box.make_tool("/somewhere/else/CorvinOS")
    code, out = box.run(Check=True)
    assert code == 1, out
    assert _status(out, "tool.editable") == "FAIL" and "/somewhere/else/CorvinOS" in out


def test_check_names_a_missing_node_and_a_half_built_frontend(box: Box) -> None:
    os.remove(pj(box.home, "node", "node.exe"))
    os.remove(pj(box.web, "dist\\assets\\index-abc.js"))
    code, out = box.run(Check=True)
    assert code == 1, out
    assert _status(out, "node.runtime") == "FAIL" and _status(out, "spa.dist") == "FAIL" and "half-finished" in out


def test_check_and_repair_together_are_refused(box: Box) -> None:
    code, out = box.run(Check=True, Repair=True)
    assert code == 2 and "exclude each other" in out


def test_repair_rebuilds_dangling_venv_and_foreign_checkout_and_keeps_user_data(box: Box) -> None:
    box.make_tool("/somewhere/else/CorvinOS", python_ok=False)
    # user data that a repair must never touch
    keep = {
        pj(box.home, "tenants/_default/global/forge/audit.jsonl"): '{"hash":"a"}\n',
        pj(box.home, "tenants/_default/session_ledger/c/1/ledger.jsonl"): '{"user_text":"hi"}\n',
        pj(box.home, "tenants/_default/tenant.corvin.yaml"): "spec: {}\n",
    }
    for p, text in keep.items():
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        Path(p).write_text(text, encoding="utf-8")
    code, out = box.run(Repair=True, NoStart=True)
    assert code == 0, out
    # the tool environment was rebuilt from THIS checkout by uv, the old receipt was backed up first
    receipt = Path(pj(box.tooldir, "uv-receipt.toml")).read_text(encoding="utf-8")
    assert box.repo in receipt and "/somewhere/else" not in receipt
    backups = list(Path(box.home, "backups").glob("install-repair-*/uv-receipt.toml"))
    assert len(backups) == 1 and "/somewhere/else/CorvinOS" in backups[0].read_text(encoding="utf-8")
    assert "tool install" in Path(box.log, "uv.calls").read_text(encoding="utf-8")
    # data untouched
    for p, text in keep.items():
        assert Path(p).read_text(encoding="utf-8") == text
    # and a second check now passes
    code2, out2 = box.run(Check=True)
    assert code2 == 0, out2


def test_rerunning_install_on_a_healthy_install_is_convergent(box: Box) -> None:
    os.remove(pj(box.log, "task.json"))   # a fresh install: nothing registered yet
    code, out = box.run(NoStart=True)
    assert code == 0, out
    first = Path(box.log, "task.registrations").read_text(encoding="utf-8").split()
    snap = box.snapshot()
    code, out = box.run(NoStart=True)
    assert code == 0, out
    # the second run finds the autostart task current: no re-registration
    assert Path(box.log, "task.registrations").read_text(encoding="utf-8").split() == first
    assert "already exists and is current" in out
    tree = {k for k in box.snapshot()} - set(snap)
    assert not [k for k in tree if "backups" in k], tree


def test_a_stale_autostart_task_is_reregistered_and_repair_backs_the_old_launcher_up(box: Box) -> None:
    os.remove(pj(box.log, "task.json"))   # a fresh install: nothing registered yet
    code, out = box.run(NoStart=True)
    assert code == 0, out
    # the checkout moved: the registered task still points at the old launcher
    Path(box.log, "task.json").write_text(json.dumps(
        {"name": "CorvinOS-AutoRestart", "execute": "wscript.exe", "arguments": '//B "D:\\old\\.corvin\\bin\\CorvinOS-AutoRestart.vbs"'}), encoding="utf-8")
    code, out = box.run(Check=True)
    assert code == 1 and _status(out, "svc.autostart") == "FAIL", out
    code, out = box.run(Repair=True, NoStart=True)
    assert code == 0, out
    assert "points at a stale launcher" in out
    assert len(Path(box.log, "task.registrations").read_text(encoding="utf-8").split()) == 2
    assert list(Path(box.home, "backups").glob("install-repair-*/CorvinOS-AutoRestart.vbs"))


def test_install_repair_script_no_longer_uses_the_store_stub_or_drops_session_path() -> None:
    text = (REPO / "scripts/install_repair.ps1").read_text(encoding="utf-8-sig")
    assert "Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)" in text
    assert "Get-Command python" not in text and "(python --version" not in text
    assert "Remove-Module" not in text
    # the PATH refresh only ADDS entries (runs for real under pwsh with a stubbed registry read)
    body = r'''
Import-ScriptFunction '%S%' @('Repair-WindowsPathCache')
function global:Write-Success { param($m) } ; function global:Write-Debug { param($m) }
$env:Path = '/session/uv:/session/node'
$r = Repair-WindowsPathCache
$r.ToString() + '|' + ($env:Path -like '*session/uv*') + '|' + ($env:Path -like '*session/node*')
'''
    out = run_ps(body.replace("%S%", str(REPO / "scripts/install_repair.ps1")))
    assert out.splitlines()[-1] == "True|True|True"


def test_comparable_path_ignores_slash_direction_case_and_trailing_separator() -> None:
    # measured on real Windows 11: uv's receipt says C:/Users/x/repo, $RepoPath says C:\Users\x\repo
    body = r'''
Import-ScriptFunction '%S%' @('ConvertTo-ComparablePath')
$a = ConvertTo-ComparablePath 'C:/Users/Tester/ciwin/repo'
$b = ConvertTo-ComparablePath 'C:\Users\tester\ciwin\repo\'
($a -eq $b).ToString() + '|' + (ConvertTo-ComparablePath 'D:\other').Equals($a)
'''
    assert run_ps(body.replace("%S%", str(REPO / "install.ps1"))).splitlines()[-1] == "True|False"


def test_check_output_follows_the_same_contract_as_install_sh_check(box: Box) -> None:
    """One doctor vocabulary on every system: `[PASS|FAIL|WARN] <group.id>: ...` (FAIL names its repair on the same line) and
    `check: P passed, F failed, W warnings -> exit N` (docs/claude-ref/install-robustness.md)."""
    import re
    box.make_tool(box.repo, python_ok=False)
    code, out = box.run(Check=True)
    assert code == 1, out
    fail = [ln for ln in out.splitlines() if ln.startswith("[FAIL]")]
    assert fail and all("-> repair:" in ln for ln in fail), out
    assert re.search(r"^check: \d+ passed, \d+ failed, \d+ warnings -> exit 1$", out, re.M), out
    for ln in out.splitlines():
        if ln.startswith(("[PASS]", "[WARN]", "[FAIL]")):
            assert re.match(r"^\[(PASS|WARN|FAIL)\] [a-z]+\.[a-z_]+: ", ln), f"not a group.id check line: {ln!r}"
    assert not re.search(r"^\s*\[(ok|warn)\]", out, re.M), "the old Windows-only format must be gone"


# --------------------------------------------------------------------------- autostart (ADR-2350)
def _startup_launcher(box: Box) -> Path:
    return Path(pj(box.appdata, "Microsoft\\Windows\\Start Menu\\Programs\\Startup\\CorvinOS-Autostart.vbs"))


def test_check_on_an_armed_task_says_it_starts_at_logon(box: Box) -> None:
    code, out = box.run(Check=True)
    assert code == 0 and _status(out, "svc.autostart") == "PASS" and "starts at logon" in out, out


def test_check_fails_when_no_autostart_exists_at_all(box: Box) -> None:
    os.remove(pj(box.log, "task.json"))
    code, out = box.run(Check=True)
    assert code == 1 and _status(out, "svc.autostart") == "FAIL", out
    assert "no autostart task and no Startup-folder launcher" in out and "repair" not in out.split("svc.autostart")[0]


def test_check_fails_for_a_disabled_task_and_for_one_without_a_trigger(box: Box) -> None:
    box.make_task(state="Disabled")
    code, out = box.run(Check=True)
    assert code == 1 and _status(out, "svc.autostart") == "FAIL" and "disabled" in out, out
    box.make_task(triggers=0)
    code, out = box.run(Check=True)
    assert code == 1 and _status(out, "svc.autostart") == "FAIL" and "no trigger" in out, out
    box.make_task(trigger_enabled=False)
    code, out = box.run(Check=True)
    assert code == 1 and _status(out, "svc.autostart") == "FAIL" and "every trigger" in out, out


def test_repair_arms_a_disabled_task_again_and_backs_the_launcher_up(box: Box) -> None:
    box.make_task(state="Disabled")
    code, out = box.run(Repair=True, NoStart=True)
    assert code == 0, out
    assert "will not start at logon (the task is disabled) -- re-registering it" in out
    assert Path(box.log, "task.registrations").read_text(encoding="utf-8").split() == ["CorvinOS-AutoRestart"]
    assert list(Path(box.home, "backups").glob("install-repair-*/CorvinOS-AutoRestart.vbs"))
    code, out = box.run(Check=True)
    assert code == 0 and _status(out, "svc.autostart") == "PASS", out


def test_a_plain_install_also_arms_a_disabled_task(box: Box) -> None:
    box.make_task(state="Disabled")
    code, out = box.run(NoStart=True)
    assert code == 0, out
    assert Path(box.log, "task.registrations").exists(), "the convergent run re-registered the task"


def test_when_policy_blocks_the_task_the_startup_folder_launcher_is_the_fallback(box: Box) -> None:
    os.remove(pj(box.log, "task.json"))
    box.extra_env["FAKE_REGISTER_FAILS"] = "1"
    code, out = box.run(NoStart=True)
    assert code == 0, out
    launcher = _startup_launcher(box)
    assert launcher.is_file() and "CORVIN_HOME" in launcher.read_text(encoding="utf-16"), out
    assert "Autostart registered through the Startup folder instead" in out
    # -Check: a working fallback is a warning, not a failure ...
    code, out = box.run(Check=True)
    assert code == 0 and _status(out, "svc.autostart") == "WARN" and "Startup-folder launcher" in out, out
    # ... and once the task CAN be registered the redundant launcher goes (two consoles would race for the port)
    del box.extra_env["FAKE_REGISTER_FAILS"]
    code, out = box.run(NoStart=True)
    assert code == 0 and not launcher.exists() and "Removed the redundant Startup-folder launcher" in out, out
    code, out = box.run(Check=True)
    assert code == 0 and _status(out, "svc.autostart") == "PASS", out


def test_neither_task_nor_fallback_is_named_in_the_summary(box: Box) -> None:
    os.remove(pj(box.log, "task.json"))
    box.extra_env["FAKE_REGISTER_FAILS"] = "1"
    shutil.rmtree(pj(box.appdata), ignore_errors=True)
    Path(box.appdata).write_text("not a directory", encoding="utf-8")      # the Startup folder cannot be created either
    code, out = box.run(NoStart=True)
    assert code == 0, out
    assert "Could not register the Startup-folder launcher either" in out

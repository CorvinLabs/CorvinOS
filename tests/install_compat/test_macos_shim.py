"""Run the install-path scripts under the pretend-macOS environment.

Opt-in (CORVIN_MACOS_SHIM=1): needs a real bash 3.2.57. What this proves and what
it cannot prove: docs/claude-ref/install-platforms-macos.md.
"""
from __future__ import annotations

import pytest

from .conftest import (BASH32, REPO, SH32, make_fake_curl, make_install_stubs, make_node_fixtures, needs_shim,
                       run_mac)

pytestmark = needs_shim


# --------------------------------------------------------------------------- ensure-node.sh
def _node(tmp_path, *, version="24.18.0", arch="arm64", macos="14.5", rosetta=False, tamper=False,
          space_home=False, platforms=("darwin-arm64", "darwin-x64"), extra_versions=("22.23.1",)):
    fixtures = tmp_path / "fixtures"
    make_node_fixtures(fixtures, version, platforms=platforms, tamper=tamper)
    for v in extra_versions:
        make_node_fixtures(fixtures / "x", v, platforms=platforms)
        for f in (fixtures / "x").glob("*.tar.gz"):
            f.rename(fixtures / f.name)
        # SHASUMS of both versions in one file (as nodejs.org has one per version;
        # the fake serves one name, so merge)
        merged = (fixtures / "SHASUMS256.txt").read_text() + (fixtures / "x" / "SHASUMS256.txt").read_text()
        (fixtures / "SHASUMS256.txt").write_text(merged)
    fake = make_fake_curl(tmp_path / "fakebin", fixtures)
    work = tmp_path / ("mac work" if space_home else "mac")
    corvin_home = work / "home" / "My Corvin" / ".corvin" if space_home else work / "home" / ".corvin"
    res = run_mac([str(BASH32), str(REPO / "scripts" / "ensure-node.sh")], work, arch=arch, macos=macos,
                  rosetta=rosetta, extra_path=fake, env={"CORVIN_HOME": str(corvin_home)})
    return res, corvin_home


@pytest.mark.parametrize("arch,want", [("arm64", "darwin-arm64"), ("x86_64", "darwin-x64")])
def test_ensure_node_picks_the_archive_for_the_mac(tmp_path, arch, want):
    res, home = _node(tmp_path, arch=arch)
    assert res.rc == 0, res.out
    urls = [c for c in res.calls if c.startswith("curl ") and ".tar." in c]
    assert urls == [f"curl https://nodejs.org/dist/v24.18.0/node-v24.18.0-{want}.tar.gz"], res.calls
    assert (home / "node" / "bin" / "node").is_file()
    assert "sha256sum" not in res.out  # verified with shasum -a 256: sha256sum does not exist on macOS


def test_ensure_node_rosetta_shell_gets_the_native_arm64_build(tmp_path):
    res, _ = _node(tmp_path, arch="arm64", rosetta=True)  # uname -m says x86_64, hw.optional.arm64 = 1
    assert res.rc == 0, res.out
    assert any("node-v24.18.0-darwin-arm64.tar.gz" in c for c in res.calls), res.calls


def test_ensure_node_intel_mac_is_not_mistaken_for_arm(tmp_path):
    res, _ = _node(tmp_path, arch="x86_64")
    assert any("darwin-x64" in c for c in res.calls) and not any("darwin-arm64" in c for c in res.calls)


@pytest.mark.parametrize("macos,want", [("12.7.6", "22.23.1"), ("13.4", "22.23.1"), ("13.5", "24.18.0"), ("14.5", "24.18.0")])
def test_ensure_node_uses_node22_where_node24_cannot_run(tmp_path, macos, want):
    res, _ = _node(tmp_path, macos=macos)
    assert res.rc == 0, res.out
    assert any(f"/dist/v{want}/" in c for c in res.calls if ".tar." in c), res.calls


def test_ensure_node_clears_quarantine_and_tolerates_a_spaced_home(tmp_path):
    res, home = _node(tmp_path, space_home=True)
    assert res.rc == 0, res.out
    assert " " in str(home) and (home / "node" / "bin" / "node").is_file()
    assert res.called("xattr -dr com.apple.quarantine")


def test_ensure_node_refuses_a_tampered_archive(tmp_path):
    res, home = _node(tmp_path, tamper=True)
    assert res.rc != 0 and "checksum" in res.out.lower()
    assert not (home / "node" / "bin" / "node").exists()


# --------------------------------------------------------------------------- install.sh / update.sh flow
def _checkout(tmp_path):
    """A minimal 'checkout': install.sh only needs the two marker files + the helper scripts."""
    co = tmp_path / "checkout dir"          # a space in the install path on purpose
    (co / "scripts").mkdir(parents=True)
    (co / ".corvin_repo").write_text("", encoding="utf-8")
    (co / "pyproject.toml").write_text("[project]\nname='corvinos'\n", encoding="utf-8")
    for name in ("ensure-node.sh", "install_repair.sh", "setup.sh", "verify_install.py", "install_check.sh", "install_preflight.sh", "install_netenv.sh"):
        (co / "scripts" / name).write_bytes((REPO / "scripts" / name).read_bytes())
    (co / ".nvmrc").write_text((REPO / ".nvmrc").read_text(), encoding="utf-8")
    (co / "install.sh").write_bytes((REPO / "install.sh").read_bytes())
    (co / "update.sh").write_bytes((REPO / "update.sh").read_bytes())
    # install_repair.sh diagnoses a git checkout with the bridges tree
    import subprocess
    for rel in ("corvin_operator/bridges/shared/js",):
        (co / rel).mkdir(parents=True, exist_ok=True)
    for rel in ("adapter.py", "consent.py", "js/auth.js", "js/bridge_paths.js"):
        (co / "corvin_operator/bridges/shared" / rel).write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=co, check=True)
    return co


def _install_env(tmp_path, *, macos="14.5", arch="arm64", **kw):
    work = tmp_path / "mac"
    home = work / "home"
    stubs = make_install_stubs(tmp_path / "stubs", home)
    fixtures = tmp_path / "fixtures"
    make_node_fixtures(fixtures, "24.18.0")
    make_fake_curl(stubs, fixtures)
    co = _checkout(tmp_path)
    return work, home, stubs, co


def test_install_sh_runs_end_to_end_on_a_mac_with_launchd(tmp_path):
    """sh install.sh under sh-3.2 (macOS /bin/sh) with the BSD shim: every phase, the
    Rosetta/Node bootstrap, and the console restart through launchd."""
    work, home, stubs, co = _install_env(tmp_path)
    _fake_web(co)
    # `npm run build -- --outDir dist.next --emptyOutDir` as install.sh calls it: a minimal build whose index.html names an asset that exists
    (stubs / "npm").write_text(
        "#!/bin/sh\n"
        'case "$1" in run) mkdir -p dist.next/assets; echo \'<script src="/console/assets/index-abc.js"></script>\' > dist.next/index.html; : > dist.next/assets/index-abc.js ;; esac\n'
        "exit 0\n", encoding="utf-8")
    (stubs / "npm").chmod(0o755)
    # a LaunchAgent that a previous corvin-install registered
    la = home / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    import plistlib
    (la / "com.corvin.webui.plist").write_bytes(plistlib.dumps(
        {"Label": "com.corvin.webui", "ProgramArguments": ["/usr/bin/true"], "RunAtLoad": True, "KeepAlive": True}))
    res = run_mac([str(work / "farm" / "sh"), str(co / "install.sh")], work, extra_path=stubs,
                  env={"CORVIN_HOME": str(co / ".corvin")}, cwd=co)
    assert res.rc == 0, res.out
    assert "CorvinOS is ready" in res.out
    # kicked through launchd, never a second foreground server fighting it
    assert any(c.startswith("launchctl kickstart") or c.startswith("launchctl bootstrap") for c in res.calls), res.calls
    assert not res.called("corvinos-serve") and not any(c.startswith("pkill") for c in res.calls)



# --------------------------------------------------------------------------- uninstall.sh
def _installed_mac(tmp_path, home_name="home"):
    """Lay down what an install leaves behind in a throw-away HOME."""
    import plistlib
    work = tmp_path / "mac"
    home = work / home_name
    la = home / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    for n in ("webui", "voice-bridge-adapter"):
        (la / f"com.corvin.{n}.plist").write_bytes(plistlib.dumps(
            {"Label": f"com.corvin.{n}", "ProgramArguments": ["/usr/bin/true"], "RunAtLoad": True}))
    (la / "com.example.other.plist").write_bytes(plistlib.dumps({"Label": "com.example.other", "ProgramArguments": ["/usr/bin/true"]}))
    tool = home / ".local" / "share" / "uv" / "tools" / "corvinos"
    (tool / "bin").mkdir(parents=True)
    (tool / "bin" / "corvinos-serve").write_text("#!/bin/sh\n", encoding="utf-8")
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "corvinos-serve").symlink_to(tool / "bin" / "corvinos-serve")
    data = home / ".corvin"
    (data / "tenants").mkdir(parents=True)
    (data / "tenants" / "audit.jsonl").write_text('{"a":1}\n', encoding="utf-8")
    (home / ".config" / "corvin-voice").mkdir(parents=True)
    (home / ".config" / "corvin-voice" / "profile.json").write_text("{}", encoding="utf-8")
    return work, home


def test_uninstall_removes_everything_on_a_mac_even_with_a_space_in_home(tmp_path):
    work, home = _installed_mac(tmp_path, home_name="John Doe")
    # launchd knows the two agents
    state = work / "launchd" / "loaded"
    state.mkdir(parents=True)
    for n in ("webui", "voice-bridge-adapter"):
        (state / f"com.corvin.{n}").write_text("x", encoding="utf-8")
    res = run_mac([str(BASH32), str(REPO / "uninstall.sh"), "--yes", "--backup-dir", str(work / "bk dir")], work, cwd=REPO,
                  env={"CORVIN_HOME": "", "MAC_HOME": str(home)})
    assert res.rc == 0, res.out
    assert not (home / ".corvin").exists() and not (home / ".local" / "share" / "uv" / "tools" / "corvinos").exists()
    assert not list((home / "Library" / "LaunchAgents").glob("com.corvin.*.plist"))
    assert (home / "Library" / "LaunchAgents" / "com.example.other.plist").exists()   # not ours
    assert (home / ".local" / "bin").is_dir() and not (home / ".local" / "bin" / "corvinos-serve").exists()
    assert res.called("launchctl bootout")
    import tarfile
    backups = list((work / "bk dir").glob("corvin-backup-*.tar.gz"))
    assert len(backups) == 1, res.out
    with tarfile.open(backups[0]) as tf:
        names = tf.getnames()
    assert any(n.endswith("John Doe/.corvin/tenants/audit.jsonl") for n in names), names   # the audit chain is archived
    # nothing outside HOME was touched: a split path (/…/John, Doe/.corvin) must never be rm'd
    assert not any(c.startswith("rm -rf /") and "John Doe" not in c and "/tmp/" not in c for c in res.calls)


# --------------------------------------------------------------------------- update.sh / repair / setup / shim self-tests
def _fake_web(co):
    web = co / "core" / "console" / "corvin_console" / "web-next"
    (web / "node_modules" / ".bin").mkdir(parents=True)
    (web / "package.json").write_text("{}", encoding="utf-8")
    (web / "package-lock.json").write_text("{}", encoding="utf-8")
    (web / "node_modules" / ".bin" / "tsc").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (web / "node_modules" / ".bin" / "vite").write_text(
        '#!/bin/sh\nmkdir -p dist.next/assets && echo \'<script src="/console/assets/index-abc.js"></script>\' > dist.next/index.html\n',
        encoding="utf-8")
    for f in (web / "node_modules" / ".bin").iterdir():
        f.chmod(0o755)
    return web


def test_update_sh_runs_on_a_mac_and_restarts_through_launchd(tmp_path):
    import plistlib
    work, home, stubs, co = _install_env(tmp_path)
    _fake_web(co)
    tools = home / ".local" / "share" / "uv" / "tools" / "corvinos"
    (tools / "bin").mkdir(parents=True)
    (tools / "uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{ name = "corvinos", editable = "{co}" }}]\n', encoding="utf-8")
    la = home / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    (la / "com.corvin.webui.plist").write_bytes(plistlib.dumps(
        {"Label": "com.corvin.webui", "ProgramArguments": ["/usr/bin/true"],
         "EnvironmentVariables": {"PYTHONPATH": f"{co}/core/console:{co}/core/gateway"}}))
    (stubs / "npm").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (stubs / "npm").chmod(0o755)
    res = run_mac([str(work / "farm" / "sh"), str(co / "update.sh"), "--rebuild-only"], work, extra_path=stubs,
                  env={"CORVIN_HOME": str(co / ".corvin")}, cwd=co, no_clt=True)
    assert res.rc == 0, res.out
    assert "up to date and running" in res.out
    assert res.called("launchctl bootstrap") or res.called("launchctl kickstart")
    assert res.called("plutil -extract EnvironmentVariables.PYTHONPATH"), res.calls   # served tree found via the plist
    assert (co / "core/console/corvin_console/web-next/dist/index.html").is_file()
    assert not res.called("POPUP")                                                      # the python3/git stubs were never run


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
def test_install_repair_runs_under_bash32_without_command_line_tools(tmp_path, arch):
    work, home, stubs, co = _install_env(tmp_path, arch=arch)
    res = run_mac([str(BASH32), str(co / "scripts" / "install_repair.sh"), "--repair"], work, cwd=co, arch=arch)
    assert res.rc == 0, res.out
    assert "darwin" in res.out
    res = run_mac([str(BASH32), str(co / "scripts" / "install_repair.sh"), "--diagnose"], tmp_path / "noclt", cwd=co,
                  arch=arch, no_clt=True)
    assert not [c for c in res.calls if c.startswith("POPUP") and "python3" in c], res.calls   # the stub was never run
    assert "Python unknown" in res.out


def test_setup_sh_on_a_mac_registers_nothing_and_is_not_an_error(tmp_path):
    work, home, stubs, co = _install_env(tmp_path)
    res = run_mac([str(BASH32), str(co / "scripts" / "setup.sh")], work, cwd=co, env={"CORVIN_HOME": str(co / ".corvin")})
    assert res.rc == 0 and "no systemd user session" in res.out, res.out
    assert not (home / ".config" / "systemd").exists()


@pytest.mark.parametrize("cmd,needle", [
    ("sed -i s/a/b/ f", "backup-suffix"), ("sed s/a\\\\+/b/ f", "basic regex"), ("readlink -f /tmp", "illegal option"),
    ("mktemp -d", "template"), ("date -d now", "illegal option"), ("stat -c %s /etc/hostname", "GNU only"),
    ("xargs -r echo", "illegal option"), ("grep -P x /dev/null", "invalid option"), ("find -name x", "path"),
    ("head -n -1 /etc/hostname", "GNU only"), ("base64 -w0 /etc/hostname", "illegal option"),
    ("sha256sum /etc/hostname", "not found"), ("timeout 1 true", "not found"), ("flock -n 9", "not found"),
    ("realpath /tmp", "not found"), ("wget -V", "not found"), ("systemctl --user status", "not found"),
])
def test_shim_rejects_gnu_only_usage(tmp_path, cmd, needle):
    res = run_mac([str(BASH32), "-c", cmd + " 2>&1"], tmp_path)
    assert res.rc != 0 and needle in res.out, (cmd, res.rc, res.out)


def test_shim_passes_portable_forms(tmp_path):
    res = run_mac([str(BASH32), "-c",
                   "echo abc | sed -E 's/b+/X/' && echo abc | sed -i.bak s/a/b/ /dev/null 2>/dev/null; "
                   "d=$(mktemp -d \"$TMPDIR/t.XXXXXX\") && find \"$d\" -maxdepth 0 && stat -f %z /etc/hostname && uname -sm && "
                   "shasum -a 256 /etc/hostname | cut -c1-8"], tmp_path, arch="x86_64")
    assert res.rc == 0 and "Darwin x86_64" in res.out, res.out


# --------------------------------------------------------------------------- autostart (ADR-2350): the LaunchAgent
def _agent(home, co, **over):
    """The LaunchAgent a finished corvin-install leaves (service_manager.DarwinServiceManager._generate_plist)."""
    import plistlib
    la = home / "Library" / "LaunchAgents"
    la.mkdir(parents=True, exist_ok=True)
    d = {"Label": "com.corvin.webui", "Program": "/usr/bin/true", "ProgramArguments": ["/usr/bin/true"],
         "EnvironmentVariables": {"CORVIN_HOME": str(co / ".corvin"), "PATH": "/usr/bin:/bin"},
         "RunAtLoad": True, "KeepAlive": True}
    d.update(over)
    d = {k: v for k, v in d.items() if v is not None}
    (la / "com.corvin.webui.plist").write_bytes(plistlib.dumps(d))
    return la / "com.corvin.webui.plist"


def _mac_check(tmp_path, work, stubs, co, *, loaded=True, disabled=False):
    st = work / "launchd"
    (st / "loaded").mkdir(parents=True, exist_ok=True)
    (st / "disabled").mkdir(parents=True, exist_ok=True)
    if loaded:
        (st / "loaded" / "com.corvin.webui").write_text("x", encoding="utf-8")
    if disabled:
        (st / "disabled" / "com.corvin.webui").write_text("", encoding="utf-8")
    res = run_mac([str(work / "farm" / "sh"), str(co / "install.sh"), "--check"], work, extra_path=stubs,
                  env={"CORVIN_HOME": str(co / ".corvin")}, cwd=co)
    import re
    lines = {m.group(2): (m.group(1), m.group(3)) for m in re.finditer(r"^\[(PASS|FAIL|WARN|SKIP)\] ([a-z0-9_.]+): (.*)$", res.out, re.M)}
    return res, lines


def test_a_complete_launchagent_passes_every_autostart_check(tmp_path):
    work, home, stubs, co = _install_env(tmp_path)
    _agent(home, co)
    res, c = _mac_check(tmp_path, work, stubs, co)
    assert c["svc.launchd_plist"][0] == "PASS" and "RunAtLoad + KeepAlive" in c["svc.launchd_plist"][1], res.out
    assert c["svc.launchd_enabled"][0] == "PASS" and c["svc.launchd_loaded"][0] == "PASS", res.out
    assert not res.called("launchctl bootstrap") and not res.called("launchctl enable"), "--check is read-only"


@pytest.mark.parametrize("over,why", [
    ({"RunAtLoad": None}, "RunAtLoad"),
    ({"RunAtLoad": False}, "RunAtLoad"),
    ({"KeepAlive": None}, "KeepAlive"),
    ({"Program": "/nonexistent/corvinos", "ProgramArguments": ["/nonexistent/corvinos"]}, "does not exist"),
    ({"EnvironmentVariables": {"CORVIN_HOME": "/somewhere/else/.corvin"}}, "two audit chains"),
])
def test_a_launchagent_that_would_not_start_at_login_is_a_failure_with_a_repair(tmp_path, over, why):
    work, home, stubs, co = _install_env(tmp_path)
    _agent(home, co, **over)
    res, c = _mac_check(tmp_path, work, stubs, co)
    assert c["svc.launchd_plist"][0] == "FAIL" and why in c["svc.launchd_plist"][1], res.out
    assert "-> repair: ./install.sh" in res.out and res.rc == 1


def test_a_missing_launchagent_is_a_failure_and_the_install_registers_it_again(tmp_path):
    work, home, stubs, co = _install_env(tmp_path)
    _fake_web(co)
    res, c = _mac_check(tmp_path, work, stubs, co, loaded=False)
    assert c["svc.launchd_plist"][0] == "FAIL" and "missing" in c["svc.launchd_plist"][1], res.out
    res = run_mac([str(work / "farm" / "sh"), str(co / "install.sh")], work, extra_path=stubs,
                  env={"CORVIN_HOME": str(co / ".corvin")}, cwd=co)
    assert res.called("corvin-install --yes"), res.calls      # the provisioning step is what writes the plist


def test_a_launchagent_on_launchds_disabled_list_is_detected_and_enabled_again(tmp_path):
    work, home, stubs, co = _install_env(tmp_path)
    _fake_web(co)
    _agent(home, co)
    res, c = _mac_check(tmp_path, work, stubs, co, loaded=True, disabled=True)
    assert c["svc.launchd_enabled"][0] == "FAIL" and "launchctl enable gui/" in res.out, res.out
    assert not res.called("launchctl enable"), "--check is read-only"
    res = run_mac([str(work / "farm" / "sh"), str(co / "install.sh")], work, extra_path=stubs,
                  env={"CORVIN_HOME": str(co / ".corvin")}, cwd=co)
    assert res.called("launchctl enable gui/"), res.calls
    assert not (work / "launchd" / "disabled" / "com.corvin.webui").exists()
    assert "Autostart: CorvinOS is registered as a LaunchAgent" in res.out, res.out


def test_a_launchagent_that_is_not_loaded_is_bootstrapped_by_the_install(tmp_path):
    work, home, stubs, co = _install_env(tmp_path)
    _fake_web(co)
    _agent(home, co)
    res, c = _mac_check(tmp_path, work, stubs, co, loaded=False)
    assert c["svc.launchd_loaded"][0] == "FAIL", res.out
    res = run_mac([str(work / "farm" / "sh"), str(co / "install.sh")], work, extra_path=stubs,
                  env={"CORVIN_HOME": str(co / ".corvin")}, cwd=co)
    assert res.called("launchctl bootstrap gui/"), res.calls
    assert (work / "launchd" / "loaded" / "com.corvin.webui").exists()


def test_an_agent_that_cannot_be_repaired_is_named_not_hidden(tmp_path):
    """The stubbed corvin-install does not rewrite the plist, so the proof after the repair must say so (exit 3)."""
    work, home, stubs, co = _install_env(tmp_path)
    _fake_web(co)
    _agent(home, co, RunAtLoad=None)
    res = run_mac([str(work / "farm" / "sh"), str(co / "install.sh")], work, extra_path=stubs,
                  env={"CORVIN_HOME": str(co / ".corvin")}, cwd=co)
    assert res.rc == 3 and "AUTOSTART NOT REGISTERED (svc.launchd_plist)" in res.out, res.out
    backups = list((home / ".local" / "state" / "corvinos" / "backups").glob("*/**/com.corvin.webui.plist"))
    assert backups, "the old plist is backed up before corvin-install rewrites it"

"""Install chaos harness - break a REAL installed CorvinOS in a systemd container, then prove
the installer DETECTS it, REPAIRS it, leaves user data alone and is IDEMPOTENT.

Opt-in (needs docker, network, ~3 GB per container):

    CORVIN_CHAOS_E2E=1 pytest tests/e2e/fresh_system/chaos -q -p no:cacheprovider

See README.md in this directory. Per scenario:
  (a) break the install one specific way         (b) assert the break is DETECTED
  (c) run the repair path                        (d) assert full recovery (HTTP surface + units)
  (e) run the installer once more: NOTHING may change (fingerprint, rc lines, units, lock)
and, in every scenario, the planted user data (ledger, notes, audit-chain prefix) must be
byte-identical afterwards.

Modes (CORVIN_CHAOS_MODE): ``contract`` = the installer under test has --check/--repair;
``baseline`` = an unchanged installer (detection = verify_install.py, repair = plain ./install.sh);
``auto`` (default) picks by looking for ``--check`` in the checkout's install.sh.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import chaos_lib as cl  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("CORVIN_CHAOS_E2E") != "1",
    reason="opt-in live harness: set CORVIN_CHAOS_E2E=1 (docker + network, ~3 GB per container)")

CHAOS = str(HERE / "chaos.sh")
NAME = os.environ.get("CORVIN_CHAOS_CONTAINER", "ci-core-a")
NAME_B = os.environ.get("CORVIN_CHAOS_CONTAINER_B", "ci-core-b")
OUT = Path(os.environ.get("CORVIN_CHAOS_OUT", "/tmp/ci-out/core"))
CACHE = Path(os.environ.get("CORVIN_CHAOS_CACHE", "/tmp/ci-cache-core"))
SRC = Path(os.environ.get("CORVIN_CHAOS_SRC", str(HERE.parents[3])))
IDEMP = os.environ.get("CORVIN_CHAOS_IDEMP", "")     # each | once ; default: each (contract) / once (baseline)
ONLY = [x for x in os.environ.get("CORVIN_CHAOS_ONLY", "").split(",") if x]


def _mode() -> str:
    m = os.environ.get("CORVIN_CHAOS_MODE", "auto")
    if m != "auto":
        return m
    return "contract" if "--check)" in (SRC / "install.sh").read_text() else "baseline"


MODE = _mode()
CONTRACT = MODE == "contract"
IDEMP_EACH = (IDEMP or ("each" if CONTRACT else "once")) == "each"

PRELUDE = ('export CK="${CK:-$HOME/CorvinOS}"; CH="$CK/.corvin"; T="$HOME/.local/share/uv/tools/corvinos"; '
           'WEB="$CK/core/console/corvin_console/web-next"; U="$HOME/.config/systemd/user"; ')


# ── plumbing ────────────────────────────────────────────────────────────────────────────
class Box:
    def __init__(self, name: str, ck: str = "$HOME/CorvinOS"):
        self.name, self.ck = name, ck

    def sh(self, cmd: str, timeout: int = 900, root: bool = False) -> tuple[int, str]:
        full = ("export HOME=/home/tester; " if root else "") + f'CK="{self.ck}"; ' + PRELUDE + cmd
        try:
            p = subprocess.run([CHAOS, "exroot" if root else "ex", self.name, full],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired as e:
            return 124, ((e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")) + "\n[harness] TIMEOUT"

    def stop_all(self):
        self.sh("systemctl --user stop corvin-watchdog.service corvin-webui.service 2>&1; true")

    def tool_py(self) -> str:
        return "$T/bin/python"


def _host(*cmd, timeout=600) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)


def free_gb() -> int:
    return int(_host("bash", "-c", "df -BG --output=avail / | tail -1 | tr -dc 0-9").stdout.strip() or 0)


@dataclass
class Result:
    scenario: str
    stages: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)

    def check(self, stage: str, ok: bool, detail: str = "") -> bool:
        self.stages[stage] = {"ok": bool(ok), "detail": detail[-1500:]}
        return bool(ok)

    @property
    def failed(self) -> list[str]:
        return [k for k, v in self.stages.items() if not v["ok"]]


RESULTS: list[Result] = []


def record(res: Result):
    RESULTS.append(res)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / f"results-{MODE}.jsonl").open("a") as fh:
        fh.write(json.dumps({"mode": MODE, "scenario": res.scenario, "stages": res.stages, "notes": res.notes}) + "\n")


def logf(res: Result, stage: str, text: str):
    d = OUT / "logs" / MODE
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{res.scenario}.{stage}.log").write_text(text)


# ── state handling: snapshot / restore the whole home of the test user ────────────────────
def snapshot(box: Box):
    box.stop_all()
    rc, out = box.sh(f"tar -C / -cpf - home/tester | gzip -1 > /cache/snap-{box.name}.tgz; echo rc=$?", root=True, timeout=900)
    assert "rc=0" in out, out
    box.sh("systemctl --user start corvin-webui.service corvin-watchdog.service; true")


RESTORE_ROOT = r"""
su - tester -c 'XDG_RUNTIME_DIR=/run/user/1000 systemctl --user stop corvin-watchdog.service corvin-webui.service' 2>/dev/null
for d in /proc/[0-9]*; do
  pid=${d#/proc/}; [ "$pid" = "$$" ] && continue
  [ "$(stat -c %U "$d" 2>/dev/null)" = tester ] || continue
  c=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null)
  case "$c" in *http.server*|*uvicorn*|*"sleep 600"*|*install.sh*|*corvin-install*|*"uv tool"*|*npm*|*"ensure-node"*) kill -9 "$pid" 2>/dev/null;; esac
done
for m in $(awk '$2 ~ /^\/home\/tester\// {print $2}' /proc/mounts | sort -r); do umount -l "$m" 2>/dev/null; done
[ -f /tmp/route.saved ] && ip route show default | grep -q . || { [ -f /tmp/route.saved ] && ip route add $(cat /tmp/route.saved) 2>/dev/null; }
find /home/tester -mindepth 1 -delete 2>/dev/null
gzip -dc /cache/snap-NAME.tgz | tar -C / -xpf -
"""


def restore(box: Box):
    rc, out = box.sh(RESTORE_ROOT.replace("NAME", box.name), root=True, timeout=900)
    box.ck = "$HOME/CorvinOS"
    box.sh("systemctl --user daemon-reload; systemctl --user start corvin-webui.service corvin-watchdog.service; true")
    for _ in range(60):
        rc, out = box.sh('curl -s -o /dev/null -m 3 -w "%{http_code}" http://127.0.0.1:8765/console/')
        if out.strip().endswith("200"):
            return
        time.sleep(3)


# ── probes ────────────────────────────────────────────────────────────────────────────────────
def fingerprint(box: Box) -> dict:
    rc, out = box.sh('sh ~/fingerprint.sh "$CK"', timeout=300)
    return cl.parse_fingerprint(out)


def health(box: Box) -> list[str]:
    """Everything a working install must show. [] = healthy."""
    problems: list[str] = []
    rc, out = box.sh('[ -x "$T/bin/python" ] && "$T/bin/python" -I "$CK/scripts/verify_install.py" --url http://127.0.0.1:8765 --wait 30; echo "rc=$?"', timeout=200)
    if "rc=0" not in out:
        problems.append("verify_install.py failed: " + " | ".join(l.strip() for l in out.splitlines() if "✗" in l or "rc=" in l)[:400])
    rc, out = box.sh("for u in corvin-webui corvin-watchdog; do echo \"$u $(systemctl --user is-active $u.service) $(systemctl --user is-enabled $u.service)\"; done")
    for line in out.strip().splitlines():
        parts = line.split()
        if len(parts) == 3 and not (parts[1] == "active" and parts[2] == "enabled"):
            problems.append(f"unit state: {line}")
    rc, out = box.sh('curl -s -m 10 http://127.0.0.1:8765/console/ | grep -o "/console/assets/index-[^\\"]*[.]js" | wc -l')
    if not out.strip().isdigit() or int(out.strip()) < 1:
        problems.append("console shell has no entry bundle")
    return problems


def detect(box: Box, expect: list[str], res: Result, *, kind: str = "fail") -> bool:
    """(b) the break must be noticed. contract: ``install.sh --check``; baseline: verify_install.py."""
    if CONTRACT:
        rc, out = box.sh('cd "$CK" && ./install.sh --check; echo "rc=$?"', timeout=300)
        logf(res, "detect", out)
        parsed = cl.parse_check_output(out)
        want_rc = 1 if kind == "fail" else 0
        got_rc = int((re.findall(r"rc=(\d+)", out) or ["-1"])[-1])
        statuses = {k: parsed["checks"].get(k, ("MISSING", ""))[0] for k in expect}
        wanted = "FAIL" if kind == "fail" else "WARN"
        ok = got_rc == want_rc and any(s == wanted for s in statuses.values())
        unnamed = cl.every_fail_names_a_repair(parsed)
        res.check("detect", ok, f"exit {got_rc} (want {want_rc}); {statuses}; first lines: {out[:300]!r}")
        res.check("detect.repair_named", not unnamed, f"FAIL lines without a repair action: {unnamed}")
        return ok
    rc, out = box.sh('if [ -x "$T/bin/python" ] && "$T/bin/python" -c pass 2>/dev/null; then "$T/bin/python" -I "$CK/scripts/verify_install.py" --url http://127.0.0.1:8765 --wait 5; else '
                     'curl -fs -m 5 http://127.0.0.1:8765/console/ | grep -q "/console/assets/index-"; fi; echo "rc=$?"', timeout=200)
    logf(res, "detect", out)
    got_rc = int((re.findall(r"rc=(\d+)", out) or ["-1"])[-1])
    ok = (got_rc != 0) if kind == "fail" else True
    res.check("detect", ok, f"baseline detector (verify_install.py / HTTP probe) exit {got_rc}: {out[-300:]!r}")
    return ok


def repair(box: Box, res: Result, how: str = "converge", *, stage: str = "repair", expect_rc: int | None = 0, timeout: int = 1500, env: str = "") -> tuple[int, str]:
    flag = "--repair" if (CONTRACT and how == "repair") else ""
    rc, out = box.sh(f'{env}cd "$CK" && ./install.sh {flag}; echo "rc=$?"', timeout=timeout)
    got = int((re.findall(r"rc=(\d+)", out) or ["-1"])[-1])
    logf(res, stage, out)
    if expect_rc is not None:
        res.check(stage, got == expect_rc, f"install.sh {flag} exit {got} (want {expect_rc}); tail: {out[-500:]!r}")
    return got, out


# user data planted before every scenario's break - must come out byte-identical
DATA_PLANT = r'''
mkdir -p "$CH/tenants/_default/session_ledger/web/chat1" "$CH/tenants/_default/global/user-data"
[ -f "$CH/tenants/_default/session_ledger/web/chat1/ledger.jsonl" ] || printf '{"user_text":"hello"}\n{"assistant_text":"hi"}\n' > "$CH/tenants/_default/session_ledger/web/chat1/ledger.jsonl"
[ -f "$CH/tenants/_default/global/user-data/note.txt" ] || printf 'precious user data\n' > "$CH/tenants/_default/global/user-data/note.txt"
'''
DATA_STATE = r'''
sha256sum "$CH/tenants/_default/session_ledger/web/chat1/ledger.jsonl" "$CH/tenants/_default/global/user-data/note.txt" 2>&1
C="$CH/tenants/_default/global/forge/audit.jsonl"; [ -f "$C" ] && echo "CHAIN $(wc -c < "$C")" || echo "CHAIN none"
'''


def data_before(box: Box) -> dict:
    box.sh(DATA_PLANT)
    rc, out = box.sh(DATA_STATE + 'C="$CH/tenants/_default/global/forge/audit.jsonl"; N=$(wc -c < "$C" 2>/dev/null || echo 0); echo "HEAD $N $(head -c $N "$C" 2>/dev/null | sha256sum | cut -d" " -f1)"')
    files = [l.split()[0] for l in out.splitlines() if re.match(r"^[0-9a-f]{64}\s", l)]  # hashes only: a moved checkout changes the path
    head = (re.findall(r"HEAD (\d+) ([0-9a-f]{64})", out) or [("0", "")])[-1]
    return {"files": files, "chain_n": int(head[0]), "chain_head": head[1]}


def data_intact(box: Box, before: dict, res: Result):
    rc, out = box.sh(DATA_STATE + f'C="$CH/tenants/_default/global/forge/audit.jsonl"; echo "HEAD {before["chain_n"]} $(head -c {before["chain_n"]} "$C" 2>/dev/null | sha256sum | cut -d" " -f1)"; echo "NOW $(wc -c < "$C" 2>/dev/null || echo 0)"')
    files = [l.split()[0] for l in out.splitlines() if re.match(r"^[0-9a-f]{64}\s", l)]  # hashes only: a moved checkout changes the path
    head = (re.findall(r"HEAD (\d+) ([0-9a-f]{64})", out) or [("0", "")])[-1]
    now = int((re.findall(r"NOW (\d+)", out) or ["0"])[-1])
    ok = files == before["files"] and head[1] == before["chain_head"] and now >= before["chain_n"]
    res.check("data_intact", ok, f"files equal={files == before['files']} chain prefix equal={head[1] == before['chain_head']} ({before['chain_n']} -> {now} bytes; append-only growth allowed)")


def idempotent(box: Box, res: Result, *, label: str = "idempotent", check_untouched_console: bool = True):
    """(e) one more run: nothing may change - fingerprint, rc files, units, lock, console pid."""
    fp1 = fingerprint(box)
    rc, pid1 = box.sh("systemctl --user show -p MainPID --value corvin-webui.service")
    t0 = time.time()
    got, out = repair(box, res, "converge", stage=label + ".run")
    dt = time.time() - t0
    fp2 = fingerprint(box)
    rc, pid2 = box.sh("systemctl --user show -p MainPID --value corvin-webui.service")
    diffs = cl.diff_fingerprints(fp1, fp2)
    res.check(label, not diffs, f"{len(diffs)} difference(s) after a second run ({dt:.0f}s): " + " ; ".join(diffs[:8]))
    if check_untouched_console:
        res.check(label + ".console_not_restarted", pid1.strip() == pid2.strip() and pid1.strip() not in ("", "0"),
                  f"console MainPID {pid1.strip()} -> {pid2.strip()}")
    rc, rcs = box.sh("cat ~/.bashrc ~/.profile ~/.zshrc 2>/dev/null")
    dup = cl.duplicate_lines(rcs, needles=(".local/bin", "uv", "corvin"))
    res.check(label + ".rc_lines", not dup, f"duplicated rc lines: {dup[:3]}")
    rc, out = box.sh("systemctl --user list-unit-files 'corvin-*' --no-legend | awk '{print $1}' | sort | uniq -d; ls \"$HOME/.local/state/corvinos\" 2>/dev/null | grep -E 'lock|aside|tmp' ; crontab -l 2>/dev/null | grep -c corvin")
    res.check(label + ".no_duplicates_or_leftovers", out.strip() in ("", "0"), f"duplicated units / leftover lock / cron entries: {out.strip()!r}")
    if CONTRACT:
        rc, out = box.sh('cd "$CK" && ./install.sh --check; echo "rc=$?"', timeout=300)
        res.check(label + ".check_green", "rc=0" in out, out[-400:])


# ── scenario table ─────────────────────────────────────────────────────────────────────────────
@dataclass
class Sc:
    id: str
    brk: str                       # shell that breaks the install (runs as tester unless root=True)
    expect: list                   # --check ids, ANY of which must report FAIL (contract mode)
    live: bool = False             # keep the services running while breaking (default: stop them first)
    how: str = "converge"          # repair path: converge (plain ./install.sh) | repair (--repair)
    root: bool = False
    ck_after: str | None = None    # a new checkout path (the moved-checkout scenario)
    kind: str = "fail"             # fail | warn (detection by WARN, exit stays 0)


SC = [
    Sc("venv_deleted", 'rm -rf "$T"', ["tool.env"]),
    Sc("venv_python_dangling", 'rm -rf "$HOME/.local/share/uv/python"', ["tool.python"], how="repair"),
    Sc("receipt_corrupt", ': > "$T/uv-receipt.toml"', ["tool.editable", "tool.env"]),
    Sc("editable_moved", 'mv "$HOME/CorvinOS" "$HOME/CorvinOS-moved"', ["tool.editable"], ck_after="$HOME/CorvinOS-moved"),
    Sc("entrypoint_deleted", 'rm -f "$T/bin/corvinos-serve" "$HOME/.local/bin/corvinos-serve"', ["tool.entrypoints"]),
    Sc("entrypoint_not_executable", 'chmod -x "$T/bin/corvin-install"', ["tool.entrypoints"], how="repair"),
    Sc("uv_deleted", 'rm -f "$HOME/.local/bin/uv" "$HOME/.local/bin/uvx"', ["uv.binary"], live=True),
    Sc("uv_corrupted", 'printf "garbage" > "$HOME/.local/bin/uv"; chmod +x "$HOME/.local/bin/uv"', ["uv.binary"], live=True),
    Sc("node_missing", 'rm -rf "$CH/node"', ["node.runtime"], live=True),
    Sc("node_corrupted", 'printf "#!/bin/sh\\nexit 1\\n" > "$CH/node/bin/node.new" && chmod +x "$CH/node/bin/node.new" && mv "$CH/node/bin/node.new" "$CH/node/bin/node"', ["node.runtime"], live=True, how="repair"),
    Sc("dist_deleted", 'rm -rf "$WEB/dist"', ["spa.dist", "http.console"], live=True),
    Sc("dist_partial", 'rm -f "$WEB"/dist/assets/index-*.js', ["spa.dist", "http.bundle", "http.console"], live=True, how="repair"),
    Sc("unit_deleted", 'rm -f "$U/corvin-webui.service" "$U/default.target.wants/corvin-webui.service"; systemctl --user daemon-reload', ["svc.webui_unit"], live=True),
    Sc("watchdog_unit_deleted", 'systemctl --user stop corvin-watchdog.service; rm -f "$U/corvin-watchdog.service" "$U/default.target.wants/corvin-watchdog.service"; systemctl --user daemon-reload', ["svc.watchdog_unit"], live=True),
    Sc("unit_binary_missing", 'sed -i "s#^ExecStart=\\"[^\\"]*\\"#ExecStart=\\"/nonexistent/python\\"#" "$U/corvin-webui.service"; systemctl --user daemon-reload; systemctl --user restart corvin-webui.service; true', ["svc.webui_unit"], live=True),
    Sc("unit_wrong_corvin_home", 'sed -i "s#CORVIN_HOME=[^\\"]*#CORVIN_HOME=/tmp/wrong-home#" "$U/corvin-webui.service"; systemctl --user daemon-reload; true', ["svc.webui_unit"], live=True),
    Sc("webui_disabled", 'systemctl --user disable corvin-webui.service', ["svc.webui_enabled"], live=True),
    Sc("linger_off", 'loginctl disable-linger "$(id -un)" 2>/dev/null || sudo -n loginctl disable-linger "$(id -un)"', ["svc.linger"], live=True, how="repair"),
    Sc("webui_unit_without_install_section", 'sed -i "/^\\[Install\\]/,\\$d" "$U/corvin-webui.service"; systemctl --user daemon-reload', ["svc.webui_enabled"], live=True),
    Sc("webui_stopped", 'systemctl --user stop corvin-watchdog.service corvin-webui.service', ["svc.webui_active", "http.console"]),
    Sc("tenant_yaml_mode_0664", 'mkdir -p "$CH/tenants/_default/global"; printf "spec:\\n  web_chat: {}\\n" > "$CH/tenants/_default/global/tenant.corvin.yaml"; chmod 664 "$CH/tenants/_default/global/tenant.corvin.yaml"', ["home.tenant_yaml"], live=True),
    Sc("home_owned_by_root", 'chown -R root:root "$CH/config" "$CH/global"', ["home.owner"], live=True, root=True, how="repair"),
    Sc("home_dir_not_writable", 'chmod -R u-w "$CH/config"', ["home.writable"], live=True),
    Sc("lock_stale_dead_pid", 'mkdir -p "$HOME/.local/state/corvinos/corvinos-setup.lock"; echo 99999 > "$HOME/.local/state/corvinos/corvinos-setup.lock/pid"', ["env.lock"], live=True, kind="warn"),
    Sc("lock_without_pid", 'mkdir -p "$HOME/.local/state/corvinos/corvinos-setup.lock"; rm -f "$HOME/.local/state/corvinos/corvinos-setup.lock/pid"', ["env.lock"], live=True, kind="warn"),
]


def _scenarios(ids):
    return [s for s in SC if not ONLY or s.id in ONLY] if ids is None else ids


def run_standard(box: Box, sc: Sc):
    res = Result(sc.id)
    t0 = time.time()
    before = data_before(box)
    fp_ref = fingerprint(box)
    if not sc.live:
        box.stop_all()
    rc, out = box.sh(sc.brk, root=sc.root)
    res.notes.append(f"break rc={rc}")
    if sc.ck_after:
        box.ck = sc.ck_after
    if sc.id in ("webui_stopped",):
        pass
    detect(box, sc.expect, res, kind=sc.kind)
    if sc.kind == "fail":
        pre = health(box)
        res.check("break_is_real", bool(pre) or sc.id in ("uv_deleted", "uv_corrupted", "node_missing", "node_corrupted", "entrypoint_deleted",
                                                          "entrypoint_not_executable", "webui_disabled", "tenant_yaml_mode_0664", "home_owned_by_root",
                                                          "home_dir_not_writable", "unit_deleted", "watchdog_unit_deleted", "unit_wrong_corvin_home",
                                                          "webui_unit_without_install_section", "linger_off"),
                  "the break left a green install (harness bug?)" if not pre else "; ".join(pre)[:300])
    got, out = repair(box, res, sc.how)
    probs = health(box)
    res.check("recovered", not probs, "; ".join(probs))
    data_intact(box, before, res)
    if CONTRACT:
        rc, o2 = box.sh('cd "$CK" && ./install.sh --check; echo "rc=$?"', timeout=300)
        res.check("check_green_after_repair", "rc=0" in o2, o2[-500:])
    if IDEMP_EACH:
        idempotent(box, res)
    res.notes.append(f"{time.time() - t0:.0f}s")
    return res


# ── special flows ──────────────────────────────────────────────────────────────────────────────
def flow_healthy_idempotent(box: Box) -> Result:
    res = Result("healthy_idempotent")
    before = data_before(box)
    res.check("healthy_at_start", not health(box), "; ".join(health(box)))
    if CONTRACT:
        rc, out = box.sh('cd "$CK" && ./install.sh --check; echo "rc=$?"', timeout=300)
        res.check("check_green", "rc=0" in out and "0 failed" in out, out[-500:])
    idempotent(box, res, label="idempotent")
    idempotent(box, res, label="idempotent2")
    data_intact(box, before, res)
    return res


def flow_port_foreign(box: Box) -> Result:
    res = Result("port_foreign")
    box.stop_all()
    rc, out = box.sh('setsid nohup "$T/bin/python" -m http.server 8765 --bind 127.0.0.1 >/dev/null 2>&1 < /dev/null & echo $! > /tmp/foreign.pid; sleep 2; cat /tmp/foreign.pid')
    pid = out.strip().splitlines()[-1]
    detect(box, ["port.8765"], res)
    fp_a = fingerprint(box)
    got, out = repair(box, res, "converge", stage="repair_while_blocked", expect_rc=None, timeout=900)
    res.check("repair_refuses_clearly", got != 0 and "8765" in out, f"exit {got}; tail {out[-400:]!r}")
    rc, alive = box.sh(f"kill -0 {pid} 2>/dev/null && echo alive")
    res.check("foreign_process_not_killed", "alive" in alive, "the installer must never kill a foreign process")
    fp_b = fingerprint(box)
    res.check("blocked_run_changed_nothing", not cl.diff_fingerprints(fp_a, fp_b), "; ".join(cl.diff_fingerprints(fp_a, fp_b)[:6]))
    box.sh(f"kill {pid}; sleep 1; true")
    repair(box, res, "converge", stage="repair_after_free")
    probs = health(box)
    res.check("recovered", not probs, "; ".join(probs))
    return res


def flow_disk_full(box: Box) -> Result:
    res = Result("disk_full")
    before = data_before(box)
    box.stop_all()
    # a tiny broken tool env (python dangling) on a small tmpfs: the rebuild cannot fit
    rc, out = box.sh(r'''set -e
TOOLS="$HOME/.local/share/uv/tools"
mkdir -p /tmp/skel/corvinos/bin && cp -a "$T/pyvenv.cfg" "$T/uv-receipt.toml" /tmp/skel/corvinos/ && cp -a "$T/bin/python" /tmp/skel/corvinos/bin/ 2>/dev/null || true
rm -rf "$HOME/.local/share/uv/python"; chown -R tester:tester /tmp/skel
rm -rf "$TOOLS"; mkdir -p "$TOOLS"; mount -t tmpfs -o size=96m tmpfs "$TOOLS"; cp -a /tmp/skel/corvinos "$TOOLS/"; chown -R tester:tester "$TOOLS"; rm -rf /tmp/skel; echo mounted''', root=True)
    res.check("fixture", "mounted" in out, out[-300:])
    detect(box, ["tool.python", "tool.env"], res)
    fp_a = fingerprint(box)
    got, out = repair(box, res, "converge", stage="repair", expect_rc=None, timeout=1500)
    res.check("fails_clearly", got != 0 and re.search(r"(?i)space|disk", out) is not None, f"exit {got}; tail {out[-500:]!r}")
    fp_b = fingerprint(box)
    diffs = cl.diff_fingerprints(fp_a, fp_b)
    res.check("old_state_kept", not diffs, "the failed rebuild must leave the old tool env as it was: " + "; ".join(diffs[:6]))
    rc, left = box.sh('ls "$HOME/.local/share/uv/tools" | tr "\\n" " "; ls "$HOME/.local/state/corvinos" | grep -c lock')
    res.check("no_partial_or_lock_left", "aside" not in left and left.strip().endswith("0"), left)
    box.sh("umount -l \"$HOME/.local/share/uv/tools\"; true", root=True)
    data_intact(box, before, res)
    return res


def flow_no_network(box: Box) -> Result:
    res = Result("no_network")
    before = data_before(box)
    box.stop_all()
    box.sh('rm -rf "$HOME/.local/share/uv/python"')
    box.sh("ip route show default > /tmp/route.saved; ip route del default; true", root=True)
    try:
        detect(box, ["tool.python"], res)
        fp_a = fingerprint(box)
        # empty download caches: with the shared warm caches uv/npm can finish a repair offline, which is no test of the failure path
        got, out = repair(box, res, "converge", stage="repair_offline", expect_rc=None, timeout=900,
                          env="export UV_CACHE_DIR=/tmp/nocache-uv UV_PYTHON_CACHE_DIR=/tmp/nocache-py npm_config_cache=/tmp/nocache-npm; ")
        res.check("fails_clearly", got != 0 and re.search(r"(?i)network", out) is not None, f"exit {got}; tail {out[-500:]!r}")
        fp_b = fingerprint(box)
        diffs = cl.diff_fingerprints(fp_a, fp_b)
        res.check("install_left_as_it_was", not diffs, "; ".join(diffs[:6]))
    finally:
        box.sh("ip route add $(cat /tmp/route.saved); true", root=True)
    repair(box, res, "converge", stage="repair_online")
    probs = health(box)
    res.check("recovered", not probs, "; ".join(probs))
    data_intact(box, before, res)
    return res


def flow_lock_live(box: Box) -> Result:
    res = Result("lock_held_by_live_process")
    box.sh('mkdir -p "$HOME/.local/state/corvinos/corvinos-setup.lock"; setsid bash -c "sleep 600; : install.sh" >/dev/null 2>&1 < /dev/null & echo $! > "$HOME/.local/state/corvinos/corvinos-setup.lock/pid"')
    fp_a = fingerprint(box)
    detect(box, ["env.lock"], res, kind="warn")
    got, out = repair(box, res, "converge", stage="second_installer", expect_rc=None, timeout=300)
    res.check("refuses_clearly", got != 0 and "another" in out.lower(), f"exit {got}; tail {out[-300:]!r}")
    fp_b = fingerprint(box)
    res.check("changed_nothing", not cl.diff_fingerprints(fp_a, fp_b), "; ".join(cl.diff_fingerprints(fp_a, fp_b)[:6]))
    box.sh('kill $(cat "$HOME/.local/state/corvinos/corvinos-setup.lock/pid") 2>/dev/null; true')
    repair(box, res, "converge", stage="after_owner_gone")
    res.check("recovered", not health(box), "; ".join(health(box)))
    return res


def flow_concurrent(box: Box) -> Result:
    res = Result("second_installer_while_one_runs")
    before = data_before(box)
    box.stop_all()
    box.sh('rm -rf "$HOME/.local/share/uv/python"')
    box.sh('cd "$CK"; setsid nohup ./install.sh > /tmp/first.log 2>&1 < /dev/null & echo started')
    for _ in range(40):
        rc, out = box.sh('cat "$HOME/.local/state/corvinos/corvinos-setup.lock/pid" 2>/dev/null')
        if out.strip().isdigit():
            break
        time.sleep(1)
    got, out = repair(box, res, "converge", stage="second", expect_rc=None, timeout=300)
    res.check("second_refuses_clearly", got != 0 and "another" in out.lower(), f"exit {got}; tail {out[-300:]!r}")
    for _ in range(300):
        rc, out = box.sh("tail -c 3000 /tmp/first.log | grep -E 'CorvinOS is ready|Error|did not come up' | head -1; [ -d $HOME/.local/state/corvinos/corvinos-setup.lock ] || echo LOCKGONE")
        if "LOCKGONE" in out:
            break
        time.sleep(5)
    rc, first = box.sh("grep -c 'CorvinOS is ready' /tmp/first.log; tail -c 300 /tmp/first.log")
    res.check("first_installer_completed", first.strip().splitlines()[0] == "1", first[-300:])
    res.check("recovered", not health(box), "; ".join(health(box)))
    data_intact(box, before, res)
    return res


def flow_root_run(box: Box) -> Result:
    res = Result("installer_run_as_root")
    box.sh(DATA_PLANT)
    fp_a = fingerprint(box)
    cmd = ('cd /home/tester/CorvinOS && HOME=/root SUDO_USER=tester timeout 600 ./install.sh; echo "rc=$?"; '
           'echo "ROOTOWNED=$(find /home/tester -user root 2>/dev/null | wc -l)"')
    rc, out = box.sh(cmd, root=True, timeout=900)
    logf(res, "root_run", out)
    got = int((re.findall(r"rc=(\d+)", out) or ["-1"])[-1])
    owned = int((re.findall(r"ROOTOWNED=(\d+)", out) or ["-1"])[-1])
    res.check("refuses_clearly", got not in (0, 124) and "root" in out.lower(), f"exit {got}; tail {out[-400:]!r}")
    res.check("no_root_owned_files_in_users_tree", owned == 0, f"{owned} files in /home/tester are owned by root afterwards")
    fp_b = fingerprint(box)
    res.check("changed_nothing", not cl.diff_fingerprints(fp_a, fp_b), "; ".join(cl.diff_fingerprints(fp_a, fp_b)[:6]))
    return res


def flow_chain_tamper(box: Box) -> Result:
    res = Result("audit_chain_tampered_is_reported_never_repaired")
    before = data_before(box)
    box.stop_all()
    rc, out = box.sh('C="$CH/tenants/_default/global/forge/audit.jsonl"; cp -p "$C" /tmp/chain.good; '
                     'N=$(wc -l < "$C"); [ "$N" -ge 4 ] || { echo TOOSHORT; exit 0; }; sed -i "2s/\\"event\\"/\\"evenT\\"/;2s/a/b/" "$C"; '
                     'cmp -s "$C" /tmp/chain.good && echo UNCHANGED || echo TAMPERED; sha256sum "$C" | cut -d" " -f1 > /tmp/chain.tampered.sha')
    res.check("fixture", "TAMPERED" in out, out[-300:])
    rc, o = box.sh('C="$CH/tenants/_default/global/forge/audit.jsonl"; N=$(wc -c < "$C"); echo "$N $(sha256sum "$C" | cut -d" " -f1)"')
    tamp_n, tamp_sha = o.split()[-2:]
    box.sh("systemctl --user reset-failed corvin-webui.service; systemctl --user start corvin-webui.service; sleep 25; true", timeout=200)
    detect(box, ["audit.findings", "svc.webui_active", "audit.chain"], res)
    got, out = repair(box, res, "converge", stage="repair_attempt", expect_rc=None, timeout=1500)
    res.check("fails_loudly", got != 0 and re.search(r"(?i)tripwire|audit chain|compliance|attention", out) is not None, f"exit {got}; tail {out[-500:]!r}")
    rc, same = box.sh(f'[ "$(head -c {tamp_n} "$CH/tenants/_default/global/forge/audit.jsonl" | sha256sum | cut -d" " -f1)" = "{tamp_sha}" ] && echo SAME')
    res.check("chain_not_touched", "SAME" in same, "the tampered prefix must stay byte-identical (it is evidence; the booting console may only append)")
    box.sh('systemctl --user stop corvin-watchdog corvin-webui; cp -p /tmp/chain.good "$CH/tenants/_default/global/forge/audit.jsonl"; systemctl --user start corvin-webui corvin-watchdog; true')   # the harness, not the installer, restores it
    repair(box, res, "converge", stage="repair_after_chain_restored")
    res.check("recovered", not health(box), "; ".join(health(box)))
    return res


def flow_ro_unit_dir(box: Box) -> Result:
    res = Result("read_only_unit_dir")
    before = data_before(box)
    box.sh('rm -f "$U/corvin-webui.service" "$U/default.target.wants/corvin-webui.service"; systemctl --user daemon-reload; chmod 555 "$U"')
    detect(box, ["env.writable", "svc.webui_unit"], res)
    fp_a = fingerprint(box)
    got, out = repair(box, res, "converge", stage="repair_blocked", expect_rc=None, timeout=600)
    res.check("fails_clearly", got != 0 and re.search(r"(?i)writable|permission|read-only|systemd", out) is not None, f"exit {got}; tail {out[-400:]!r}")
    res.check("changed_nothing", not cl.diff_fingerprints(fp_a, fingerprint(box)), "; ".join(cl.diff_fingerprints(fp_a, fingerprint(box))[:6]))
    box.sh('chmod 755 "$U"')
    repair(box, res, "converge", stage="repair_after_chmod")
    res.check("recovered", not health(box), "; ".join(health(box)))
    data_intact(box, before, res)
    return res


SPECIAL = {
    "healthy_idempotent": flow_healthy_idempotent,
    "port_foreign": flow_port_foreign,
    "disk_full": flow_disk_full,
    "no_network": flow_no_network,
    "lock_held_by_live_process": flow_lock_live,
    "second_installer_while_one_runs": flow_concurrent,
    "installer_run_as_root": flow_root_run,
    "audit_chain_tampered": flow_chain_tamper,
    "read_only_unit_dir": flow_ro_unit_dir,
}

ALL_IDS = ["healthy_idempotent"] + [s.id for s in SC] + [k for k in SPECIAL if k != "healthy_idempotent"]


# ── interrupted installs: fresh container each ─────────────────────────────────────────────────
INTERRUPTS = [
    # id, trigger (log regex or /proc cmdline substring), delay seconds, signal
    ("kill_during_uv_bootstrap", r"Bootstrapping the uv", 2, "KILL"),
    ("kill_during_node_bootstrap", r"Bootstrapping local Node.js runtime", 4, "KILL"),
    ("kill_during_package_install", r"Installing CorvinOS from", 25, "KILL"),
    ("term_during_package_install", r"Installing CorvinOS from", 25, "TERM"),
    ("kill_during_corvin_install", r"Provisioning dependencies", 45, "KILL"),
    ("kill_during_frontend_build", r"Frontend|npm run build|vite", 3, "KILL"),
    # (no "kill before the units" phase: the units are registered inside corvin-install, so by the time the
    #  installer announces the watchdog step the install is already complete - measured, see the README)
]


def fresh_box(name: str) -> Box:
    p = _host(CHAOS, "up", name, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    p = _host(CHAOS, "sync", name, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    box = Box(name)
    box.sh("mkdir -p ~/.config/corvin-voice && cp -a /cache/voice-models/. ~/.config/corvin-voice/ 2>/dev/null; true")
    _host("docker", "cp", str(HERE / "fingerprint.sh"), f"{name}:/home/tester/fingerprint.sh")
    _host("docker", "exec", name, "chown", "tester", "/home/tester/fingerprint.sh")
    return box


def flow_interrupted(iid: str, trigger: str, delay: int, sig: str) -> Result:
    res = Result(iid)
    box = fresh_box(NAME_B)
    try:
        box.sh('cd "$CK"; setsid nohup ./install.sh > ~/first.log 2>&1 < /dev/null & echo $! > ~/first.pid')   # NOT "cd && setsid &": that backgrounds a subshell and $! is the wrapper
        hit = False
        for _ in range(900):
            rc, out = box.sh(f"grep -a -E -m1 '{trigger}' ~/first.log >/dev/null && echo HIT; "
                             f"for d in /proc/[0-9]*; do tr '\\0' ' ' < $d/cmdline 2>/dev/null; echo; done | grep -a -E -m1 '{trigger}' | grep -v grep >/dev/null && echo HIT; true")
            if "HIT" in out:
                hit = True
                break
            time.sleep(2)
        res.check("trigger_reached", hit, f"never saw {trigger!r} in the install output")
        time.sleep(delay)
        box.sh(f'P=$(cat ~/first.pid); kill -{sig} -- -$P 2>/dev/null || kill -{sig} $P 2>/dev/null; sleep 3; '
               f'for d in /proc/[0-9]*; do c=$(tr "\\0" " " < $d/cmdline 2>/dev/null); case "$c" in *install.sh*|*"uv tool"*|*corvin-install*|*ensure-node*|*npm*) kill -9 ${{d#/proc/}} 2>/dev/null;; esac; done; true')
        detect(box, ["provision.complete", "tool.env", "uv.binary", "node.runtime", "svc.webui_unit", "http.console"], res)
        got, out = repair(box, res, "converge", stage="repair", timeout=2400)
        probs = health(box)
        res.check("recovered", not probs, "; ".join(probs))
        if CONTRACT:
            rc, o2 = box.sh('cd "$CK" && ./install.sh --check; echo "rc=$?"', timeout=300)
            res.check("check_green_after_repair", "rc=0" in o2, o2[-500:])
        idempotent(box, res)
    finally:
        _host(CHAOS, "rm", NAME_B)
    return res


def flow_read_only_home() -> Result:
    res = Result("read_only_home_fresh")
    box = fresh_box(NAME_B)
    try:
        box.sh("chmod 555 /home/tester", root=True)
        if CONTRACT:
            rc, out = box.sh('cd "$CK" && ./install.sh --check; echo "rc=$?"')
            res.check("check_reports", "rc=1" in out and "env.writable" in out, out[-500:])
        rc, out = box.sh('cd "$CK" && ./install.sh; echo "rc=$?"', timeout=300)
        got = int((re.findall(r"rc=(\d+)", out) or ["-1"])[-1])
        res.check("fails_clearly", got != 0 and re.search(r"(?i)state directory|not writable|read-only|permission", out) is not None, f"exit {got}; {out[-400:]!r}")
        rc, made = box.sh('find /home/tester -mindepth 1 -maxdepth 2 ! -path "/home/tester/CorvinOS*" ! -name ".bash*" ! -name ".profile" ! -name ".cache" ! -name .config ! -path "/home/tester/.config/*" ! -name fingerprint.sh | head')
        res.check("nothing_half_created", not made.strip(), made)
    finally:
        box.sh("chmod 755 /home/tester", root=True)
        _host(CHAOS, "rm", NAME_B)
    return res


# ── the tests ───────────────────────────────────────────────────────────────────────────────────
_STATE: dict = {}


@pytest.fixture(scope="session")
def box():
    assert free_gb() >= 12, f"only {free_gb()} GB free on / - the harness stops below 12 GB"
    b = Box(NAME)
    rc, out = b.sh('curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8765/console/')
    assert out.strip().endswith("200"), f"{NAME} has no running install (run chaos.sh up/sync + ./install.sh first): {out!r}"
    _host("docker", "cp", str(HERE / "fingerprint.sh"), f"{NAME}:/home/tester/fingerprint.sh")
    _host("docker", "exec", NAME, "chown", "tester", "/home/tester/fingerprint.sh")
    if not (CACHE / f"snap-{NAME}.tgz").exists():
        snapshot(b)
    return b


def _finish(res: Result, box: Box | None):
    record(res)
    if box is not None:
        restore(box)
    assert not res.failed, "failed stages: " + "; ".join(f"{k}: {res.stages[k]['detail'][:300]}" for k in res.failed)


@pytest.mark.parametrize("sid", [s for s in ALL_IDS if not ONLY or s in ONLY])
def test_scenario(box, sid):
    assert free_gb() >= 12, "disk guard"
    if sid in SPECIAL:
        res = SPECIAL[sid](box)
    else:
        res = run_standard(box, next(s for s in SC if s.id == sid))
    _finish(res, box)


@pytest.mark.parametrize("iid,trigger,delay,sig", [i for i in INTERRUPTS if not ONLY or i[0] in ONLY])
def test_interrupted(iid, trigger, delay, sig):
    assert free_gb() >= 12, "disk guard"
    _finish(flow_interrupted(iid, trigger, delay, sig), None)


@pytest.mark.skipif(bool(ONLY) and "read_only_home_fresh" not in ONLY, reason="not selected")
def test_read_only_home_fresh():
    assert free_gb() >= 12, "disk guard"
    _finish(flow_read_only_home(), None)

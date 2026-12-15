"""Core installation orchestrator.

Delegates every concern to a focused steps/ module. No hardcoded paths.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from corvinOS.shared.paths import corvin_home, voice_config_dir
from corvinOS.installer.service_manager import get_service_manager
from corvinOS.installer.bridge_manager import BridgeManager
from corvinOS.installer.steps import platform as _platform


def _robust_rmtree(path) -> list[str]:
    """Remove a directory tree resiliently — the fix for Windows uninstall
    crashing with ``PermissionError [WinError 32] … used by another process`` (a
    still-running console/bridge holds a handle on e.g. ``audit.jsonl``) or
    ``[WinError 5]`` (read-only files). Retries with backoff, clears the
    read-only bit, and — rather than raising — returns the list of paths it could
    NOT delete so the caller can guide the user. Never raises."""
    import os
    import stat as _stat
    path = Path(path)
    if not path.exists():
        return []
    leftover: list[str] = []

    def _handle(func, p, exc):  # works for both onexc (3.12+) and onerror
        for attempt in range(5):
            try:
                try:
                    os.chmod(p, _stat.S_IWRITE)  # clear read-only (WinError 5)
                    parent = os.path.dirname(p)  # unlink needs a writable parent
                    # Only relax perms on dirs INSIDE the tree being removed —
                    # never chmod the tree's external parent (e.g. ~ when
                    # deleting ~/.corvin), which would force it to 0700.
                    if parent and (Path(parent) == path or path in Path(parent).parents):
                        os.chmod(parent, _stat.S_IRWXU)
                except OSError:
                    pass
                func(p)                          # retry the failed unlink/rmdir
                return
            except FileNotFoundError:
                return
            except PermissionError:
                time.sleep(0.4 * (attempt + 1))  # locked (WinError 32) — brief wait
            except OSError:
                break
        leftover.append(str(p))

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_handle)
        else:  # pragma: no cover - older Pythons
            shutil.rmtree(path, onerror=lambda f, p, i: _handle(f, p, i))
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001 — uninstall must never crash on removal
        if path.exists():
            leftover.append(str(path))
    return leftover
from corvinOS.installer.steps import dependencies as _deps
from corvinOS.installer.steps import keys as _keys
from corvinOS.installer.steps import plugins as _plugins
from corvinOS.installer.steps import console as _console
from corvinOS.installer.steps import bridges as _bridges
from corvinOS.installer.steps import stt as _stt
from corvinOS.installer.steps import piper as _piper
from corvinOS.installer.steps import browser as _browser
from corvinOS.installer.steps import validate as _validate


_CONSOLE_MODULES = ("corvin_console.standalone:create_app", "corvin_gateway.app:")


def _under(path: str, roots: "list[Path]") -> bool:
    p = path.replace("/", "\\").lower()
    return any(p.startswith(str(r).replace("/", "\\").lower().rstrip("\\") + "\\") for r in roots)


def select_corvin_processes(procs: list[dict], own_pid: int, roots: "list[Path]") -> list[dict]:
    """The processes uninstall has to stop on Windows: same rules as install.ps1's Phase 5.

    A process qualifies when it is named corvin*, runs FROM one of ``roots`` (the corvinos tool
    venv, the Corvin home), or is a console (uvicorn on corvin_console / corvin_gateway) started
    from any venv. Only this user's session counts, and never this process or one of its
    ancestors: run from a console terminal, stopping the host would stop the uninstall.
    ``procs`` are Win32_Process rows (ProcessId, ParentProcessId, Name, ExecutablePath,
    CommandLine, SessionId).
    """
    by_pid = {int(p.get("ProcessId") or 0): p for p in procs}
    own = by_pid.get(own_pid)
    ancestors: set[int] = set()
    pid = own_pid
    while pid and pid not in ancestors:
        ancestors.add(pid)
        pid = int((by_pid.get(pid) or {}).get("ParentProcessId") or 0)
    session = own.get("SessionId") if own else None
    chosen = []
    for p in procs:
        pid = int(p.get("ProcessId") or 0)
        if pid in ancestors or pid == 0:
            continue
        if session is not None and p.get("SessionId") != session:
            continue
        name = str(p.get("Name") or "").lower()
        exe = str(p.get("ExecutablePath") or "")
        cmd = str(p.get("CommandLine") or "")
        if (name.startswith("corvin") or (exe and _under(exe, roots))
                or any(m in cmd for m in _CONSOLE_MODULES)):
            chosen.append(p)
    return chosen


def stop_windows_corvin_processes(roots: "list[Path]") -> tuple[int, list[str]]:
    """Stop the running CorvinOS processes (console, bridges, launchers) before anything is removed.

    Removing the console's files under a console that keeps running left it answering with
    no web interface (404 on /console/), still writing ~/.corvin, and holding the files
    uninstall then reported as locked. Returns (stopped count, notes).
    """
    script = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
              "ExecutablePath,CommandLine,SessionId | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, check=False, timeout=60, encoding="utf-8", errors="replace",
        ).stdout
        procs = json.loads(out or "[]")
        if isinstance(procs, dict):
            procs = [procs]
    except Exception as e:  # noqa: BLE001
        return 0, [f"could not list processes: {e}"]
    chosen = select_corvin_processes(procs, os.getpid(), roots)
    notes = []
    for p in chosen:
        pid = int(p["ProcessId"])
        # /T: corvinos-serve blocks on a uvicorn child that holds the port.
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, check=False)
        notes.append(f"{p.get('Name')} (PID {pid})")
    if chosen:
        time.sleep(2)  # let Windows release the file handles before the removal steps
    return len(chosen), notes


def _find_repo_root() -> Path:
    """Return the repo / install root.

    In a source-tree install: corvinOS/installer/core.py → ../../.. = repo root.
    In a pip-wheel install: corvinOS/ lives inside site-packages; the "repo root"
    concept does not apply for build artefacts, but we still need a writable
    location for runtime data.  Fall back to the user's home directory so that
    paths like _REPO_ROOT / "corvin_operator" / ... are at least predictable
    (they won't exist, but the code gracefully handles missing paths).
    """
    candidate = Path(__file__).resolve().parent.parent.parent
    # Source checkout → the repo root; pip-wheel install → the site-packages
    # dir (best-effort). Either way the caller gets a predictable base path;
    # `_is_source_checkout()` is what decides which of the two it is.
    return candidate


def _pyproject_project_name(pyproject: Path) -> str | None:
    """Return ``[project].name`` from a pyproject.toml, or ``None``.

    Uses ``tomllib`` where available (3.11+) and a deliberately narrow
    line-scanner on 3.10 — only the ``name = "..."`` key inside the
    ``[project]`` table is read, nothing else is interpreted.
    """
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:  # pragma: no cover — 3.10 only
        tomllib = None
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except Exception:  # noqa: BLE001 — malformed file → not a checkout
            return None
        project = data.get("project")
        if isinstance(project, dict) and isinstance(project.get("name"), str):
            return project["name"]
        return None
    in_project = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project and stripped.startswith("name"):
            key, _, value = stripped.partition("=")
            if key.strip() == "name":
                return value.strip().split("#", 1)[0].strip().strip("\"'")
    return None


def _is_source_checkout(root: Path) -> bool:
    """True iff ``root`` is a CorvinOS git/source checkout, not a wheel install.

    A checkout is recognised by ALL of: ``pyproject.toml`` at ``root`` whose
    ``[project].name`` is ``corvinos``, plus the ``core/`` and ``corvin_operator/``
    source directories next to it. A single marker is not enough — until
    2026-09-03 the wheel's ``sources`` mapping lifted core/gateway/pyproject.toml
    to the site-packages ROOT, and the old ``pyproject.toml``-exists check then
    took every pip install for a source tree: it ran npm frontend builds
    against site-packages, and `corvin-uninstall` suggested ``rm -rf
    <site-packages>`` (adversarial installation review, F2). A wheel can never
    satisfy all three markers: it ships no ``corvin_operator/`` directory (operator
    code is vendored under corvin_core/_vendor/) and no root pyproject.
    """
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return False
    if not (root / "core").is_dir() or not (root / "corvin_operator").is_dir():
        return False
    return _pyproject_project_name(pyproject) == "corvinos"


_REPO_ROOT = _find_repo_root()
# True when running from a pip-wheel install (no source tree present).
# Used to skip npm-based frontend builds that are already bundled in the wheel,
# and to keep `corvin-uninstall` from suggesting `rm -rf` of site-packages.
_IS_WHEEL_INSTALL = not _is_source_checkout(_REPO_ROOT)

# Systemd units that are always registered (not bridge-specific).
# Bridge units are derived dynamically from the installer manifest.
# Includes both the Python-installer name (corvin-voice-bridge-adapter) and
# the bridge.sh legacy name (corvin-adapter) so both are caught.
_SYSTEM_UNITS = [
    "corvin-adapter.service",
    "corvin-voice-bridge-adapter.service",
    "corvin-voice-bridge-watchdog.service",
    "corvin-voice-bridge-watchdog.timer",
    "corvin-session-timeout.service",
    "corvin-session-timeout.timer",
    "corvin-audit-verify.service",
    "corvin-audit-verify.timer",
    "corvin-user-style.service",
    "corvin-user-style.timer",
    "corvin-engine-canary.service",
    "corvin-engine-canary.timer",
    "corvin-supply-chain-weekly.service",
    "corvin-supply-chain-weekly.timer",
    "corvin-supply-chain-critical.service",
    "corvin-supply-chain-critical.timer",
    "corvin-ibc-maintain.service",
    "corvin-ibc-maintain.timer",
    "corvin-webui.service",
]


def _ask(prompt: str) -> str:
    """input() that answers "" (the prompt's default) instead of raising
    EOFError when stdin is closed or not a terminal — `corvin-uninstall`
    run from a script, a service, or `curl | sh` used to crash mid-way,
    after services were already removed but before data was handled."""
    try:
        return input(prompt)
    except EOFError:
        print()
        return ""


class CorvinInstaller:
    """Full installation orchestrator — driven by corvin-install / corvin-uninstall."""

    # All seven shipped channels. Kept in lockstep with
    # corvin_operator/bridges/shared/channels.py::BRIDGE_CHANNELS by
    # corvin_operator/bridges/shared/test_channel_list_ssot.py — this list held five
    # until 2026-07-28, so an installer run could never select Signal or Teams
    # even though both ship complete daemons and are startable from the Console.
    BRIDGES = ["discord", "whatsapp", "telegram", "slack", "email",
               "signal", "teams"]

    def __init__(self, interactive: bool = True, repo_root: "Path | None" = None, quick_install: bool = True):
        self.interactive = interactive
        self.quick_install = quick_install  # Skip API keys, bridges, 90s warmup
        # Injectable so tests can point destructive uninstall steps (in-repo
        # .corvin, web-next build artifacts) at a sandbox instead of the live
        # dev checkout — a real test run once wiped the production .corvin of
        # the running bridge through the module-global _REPO_ROOT.
        self.repo_root = Path(repo_root) if repo_root is not None else _REPO_ROOT
        self.corvin_home = corvin_home()
        self.voice_config = voice_config_dir()
        # Same injectability for the other roots uninstall() deletes from:
        # user systemd units and the Claude Code plugin cache/marketplace.
        self.systemd_user_dir = Path.home() / ".config" / "systemd" / "user"
        self.claude_plugins_dir = Path.home() / ".claude" / "plugins"
        # Windows autostart shortcut roots. ALSO injectable — uninstall()'s
        # WA-9 shortcut sweep read os.environ["APPDATA"/"USERPROFILE"] directly,
        # so a win32-mocked test with no env patch would unlink a Windows dev's
        # REAL Startup/Desktop CorvinOS.lnk (4th incarnation of the live-state
        # wipe class). Resolve from env at construction; tests point these at a
        # sandbox. None → the corresponding shortcut is skipped.
        _appdata = os.environ.get("APPDATA")
        _userprofile = os.environ.get("USERPROFILE")
        self.win_startup_dir = (
            Path(_appdata) / "Microsoft/Windows/Start Menu/Programs/Startup"
            if _appdata else None
        )
        self.win_desktop_dir = (
            Path(_userprofile) / "Desktop" if _userprofile else None
        )
        # Stops the running CorvinOS processes before uninstall removes anything (Windows).
        # Injectable like the roots above, and a no-op under pytest: a win32-mocked test on a
        # Windows dev box would otherwise stop the developer's live console.
        _uv_tools = os.environ.get("UV_TOOL_DIR") or (str(Path(_appdata) / "uv" / "tools") if _appdata else "")
        self.win_tool_dir = (Path(_uv_tools) / "corvinos") if _uv_tools else None
        self.win_stop_processes = (
            (lambda roots: (0, []))
            if "PYTEST_CURRENT_TEST" in os.environ else stop_windows_corvin_processes
        )
        self.service_manager = get_service_manager()
        self.bridge_manager = BridgeManager()
        self.selected_bridges: list[str] = []
        self.platform: _platform.PlatformInfo | None = None

    # ── Step 1: Detect platform ────────────────────────────────────────────

    def step_1_detect_platform(self) -> None:
        print("\n" + "=" * 60)
        print("CorvinOS Installer")
        print("=" * 60)
        print(f"Python  : {sys.version.split()[0]}")
        print(f"Repo    : {self.repo_root}")

        self.platform = _platform.detect()
        print(f"OS      : {self.platform.os_kind.value}")
        print(f"Pkg mgr : {self.platform.pkg_mgr.value}")
        print(f"systemd : {self.platform.has_systemd}")

        for w in self.platform.warnings:
            print(f"⚠ {w}")

    # ── Step 2: Create directories ─────────────────────────────────────────

    def step_2_create_directories(self) -> None:
        print("\n[Step 2] Creating directories...")
        # Tenant-native layout ONLY (ADR-0007). Until 2026-10-21 this list
        # also created a legacy top-level ``sessions/``: the adapter's
        # tenant migration then fired on the first boot of every fresh
        # install, wrote its ``tenant.path_migrated`` record into the legacy
        # ``global/forge/audit.jsonl`` and left a second live chain next to
        # the tenant chain (boot tripwire: ``audit_chain_split``, F10).
        # ``bridges/`` is a per-home root by design (ADR-0008), not legacy.
        tenant = self.corvin_home / "tenants" / "_default"
        dirs = [
            self.corvin_home,
            self.voice_config,
            self.corvin_home / "logs",
            self.corvin_home / "bridges",
            *(tenant / sub for sub in ("global", "sessions", "forge",
                                       "skill-forge", "voice", "cowork")),
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
            if sys.platform != "win32":
                d.chmod(0o700)
            print(f"  ✓ {d}")
        # Seed profile defaults on first run so learning + metaphors are on
        # immediately without requiring a /profile set command first.
        profile_file = self.voice_config / "profile.json"
        if not profile_file.exists():
            defaults = {"voice_audience_metaphors": "on", "voice_audience_learning": 3}
            profile_file.write_text(json.dumps(defaults, indent=2), encoding="utf-8")
            if sys.platform != "win32":
                profile_file.chmod(0o600)
            print(f"  ✓ {profile_file} (defaults seeded)")

    # ── Step 3: System dependencies (Node.js, ffmpeg, espeak-ng …) ────────

    def step_3_system_dependencies(self) -> None:
        print("\n[Step 3] System dependencies...")
        assert self.platform is not None
        _deps.ensure_system_tools(self.platform, interactive=self.interactive)
        _deps.ensure_node(self.platform, interactive=self.interactive)

    # ── Step 4: Install Claude Code CLI ───────────────────────────────────

    def step_4_install_claude_code(self) -> None:
        print("\n[Step 4] Claude Code CLI...")
        _deps.ensure_claude_code(interactive=self.interactive)

    # ── Step 5: Claude Code login ──────────────────────────────────────────

    def step_5_claude_login(self) -> None:
        print("\n[Step 5] Claude Code login...")
        _deps.ensure_claude_login(interactive=self.interactive)


    # ── Step 7: Speech-to-Text (pywhispercpp) ─────────────────────────────

    def step_7_setup_stt(self) -> None:
        print("\n[Step 7] Speech-to-Text (pywhispercpp)...")
        _stt.ensure_stt(self.voice_config, interactive=self.interactive)

    # ── Step 8: Text-to-Speech (Piper) ────────────────────────────────────

    def step_8_setup_piper(self) -> None:
        print("\n[Step 8] Text-to-Speech (edge-tts + Piper)...")
        # edge-tts is the keyless middle tier (OpenAI → edge → Piper); ensure it
        # explicitly so the fallback order holds even on non-standard interpreters.
        _piper.ensure_edge_tts()
        _piper.ensure_piper(self.voice_config, interactive=self.interactive)

    # ── Step 8b: Browser automation (Playwright + Chromium) ────────────────

    def step_8b_setup_browser(self) -> None:
        print("\n[Step 8b] Browser automation (Playwright + Chromium)...")
        # Fail-soft: agent browsing is a bonus, and Chromium is a large network
        # download — a failure here must never abort the install (ensure_browser
        # already prints an actionable manual command on any failure).
        try:
            _browser.ensure_browser(interactive=self.interactive)
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠ browser setup skipped: {exc}")
            # I1: `pip` / `playwright` are NOT on the user PATH of the
            # canonical uv-tool install — point at the entry point that is.
            print("  Manual: corvin-install --browser")

    # ── Step 9: API keys ───────────────────────────────────────────────────

    def step_9_api_keys(self) -> None:
        print("\n[Step 9] API keys...")
        existing = _keys.load_existing_keys()

        openai_key = _keys.prompt_openai_key(
            existing=existing.get("OPENAI_API_KEY", ""),
            interactive=self.interactive,
        )
        anthropic_key = _keys.prompt_anthropic_key(
            existing=existing.get("ANTHROPIC_API_KEY", ""),
            interactive=self.interactive,
        )

        extra: dict[str, str] = {}
        if claude_bin := shutil.which("claude"):
            extra["CLAUDE_BIN"] = claude_bin
        if piper_bin := shutil.which("piper"):
            extra["PIPER_BIN"] = piper_bin

        _keys.save_keys(openai_key, anthropic_key, extra, repo_root=self.repo_root)

    # ── Step 10: Select bridges ────────────────────────────────────────────

    def step_10_select_bridges(self) -> None:
        print("\n[Step 10] Select bridges...")
        print("  Bridges can be configured now or later via the web console.")
        print()

        # Bridge descriptions for user guidance
        bridge_descriptions = {
            "discord": "Chat via Discord",
            "whatsapp": "Chat via WhatsApp (QR-code pairing)",
            "telegram": "Chat via Telegram",
            "slack": "Chat via Slack",
            "email": "Receive tasks via email (IMAP/SMTP)",
            "signal": "Chat via Signal (signal-cli REST API)",
            "teams": "Chat via Microsoft Teams (Bot Framework)",
        }

        if not self.interactive:
            # Default to NO bridges on a non-interactive install. Selecting all
            # of them registered + started five token-less messenger services
            # that crash-loop until StartLimitBurst on a fresh box. Bridges are
            # configured later from the console once tokens exist.
            self.selected_bridges = []
            print("  Non-interactive: no bridges selected (configure later in console)")
            return

        # Ask if user wants to set up a bridge now
        print("  Do you want to set up a bridge now?")
        answer = input("  [Y/n]: ").strip().lower() or "y"

        if answer.startswith("n"):
            print()
            print("  ✓ Skipping bridge setup")
            print("  💡 You can configure bridges anytime via the web console:")
            print("     Settings → Bridges")
            self.selected_bridges = []
            return

        # Show numbered list of bridges
        print()
        print("  Available bridges:")
        for i, bridge in enumerate(self.BRIDGES, 1):
            desc = bridge_descriptions.get(bridge, "")
            print(f"    {i}. {bridge:<12} — {desc}")

        print()
        while True:
            _n = len(self.BRIDGES)
            choice = input(
                f"  Select a bridge [1-{_n}] or [a]ll or [n]one: ").strip().lower()

            if choice == "n":
                self.selected_bridges = []
                print("  ✓ No bridges selected")
                break
            elif choice == "a":
                self.selected_bridges = self.BRIDGES.copy()
                print(f"  ✓ Selected all: {', '.join(self.selected_bridges)}")
                break
            elif choice.isdigit() and 1 <= int(choice) <= len(self.BRIDGES):
                idx = int(choice) - 1
                self.selected_bridges = [self.BRIDGES[idx]]
                print(f"  ✓ Selected: {self.BRIDGES[idx]}")
                break
            else:
                print(f"  ✗ Invalid choice. Enter a number 1-{_n}, "
                      "'a' for all, or 'n' for none.")

        if self.selected_bridges:
            print()
            print("  Additional bridges can be set up anytime via:")
            print("    Settings → Bridges (in the web console)")

    # ── Step 11: Install bridge dependencies ──────────────────────────────

    def step_11_install_bridges(self) -> None:
        print("\n[Step 11] Installing bridge dependencies...")
        for bridge in self.selected_bridges:
            self.bridge_manager.create_venv(bridge)
            try:
                self.bridge_manager.install_bridge_python_deps(bridge)
            except Exception as e:
                print(f"  ⚠ Python deps for {bridge}: {e}")
            try:
                self.bridge_manager.install_bridge_node_deps(bridge)
            except Exception as e:
                print(f"  ⚠ Node deps for {bridge}: {e}")

    # ── Step 12: Configure bridge tokens ──────────────────────────────────

    def step_12_configure_bridges(self) -> None:
        if not self.selected_bridges:
            return
        print("\n[Step 12] Configuring bridge tokens...")
        _bridges.configure_bridges(
            self.repo_root,
            self.selected_bridges,
            interactive=self.interactive,
        )

    # ── Step 13: Web Console ───────────────────────────────────────────────

    def step_13_web_console(self) -> None:
        print("\n[Step 13] Web Console...")
        if _IS_WHEEL_INSTALL:
            print("  ✓ Console SPA pre-built in wheel — no npm build needed")
            return
        _console.install_python_deps()
        _console.build_frontend(self.repo_root)

    # ── Step 14: Register services ─────────────────────────────────────────

    def _webui_bind_host(self) -> str:
        """127.0.0.1 unless the operator opted in to a2a_lan_bind (Settings ->
        Features) — mirrors ops/launcher/corvin/cli.py::_default_bind_host().
        Best-effort: any failure to resolve the flag degrades to the
        loopback-only default, never to an accidentally-wide-open bind.
        Registering (or re-registering, e.g. on a package upgrade) the
        autostart service is the only point this is read — flipping the flag
        after the service is already registered does not retroactively
        rewrite it; the operator needs to re-run install / `corvin-service
        install` (or edit the unit by hand) for a running install to pick up
        a later flag change."""
        try:
            sys.path.insert(0, str(self.repo_root / "core" / "console"))
            from corvin_console import feature_flags as _ff  # noqa: PLC0415
            if _ff.is_enabled("a2a_lan_bind"):
                return "0.0.0.0"
        except Exception:  # noqa: BLE001
            pass
        return "127.0.0.1"

    def _service_env_vars(self) -> dict:
        """Environment= vars for EVERY unit / plist this installer writes.

        ``CORVIN_HOME`` is resolved once, here, in the installer process, and
        baked into the adapter, every bridge and the webui alike — one root for
        every writer of the hash chain. Until 2026-10-21 only the webui unit got
        it; the adapter unit started with no CORVIN_HOME and each of its modules
        resolved the root on its own (fresh-system review, F10).
        """
        sep = ";" if sys.platform == "win32" else ":"
        pythonpath_dirs = [
            "core/console", "core/gateway", "core/license", "core/compliance",
            "corvin_operator/forge", "corvin_operator/skill-forge",
            "core/plugins",
        ]
        # Only include dirs that actually exist (source-tree install).
        paths = [str(self.repo_root / d) for d in pythonpath_dirs if (self.repo_root / d).exists()]
        # CORVIN_PYTHON: the product's interpreter (this installer runs in the
        # corvinos tool venv). A README install on a bare system has no
        # `python3` on PATH, and every bridge daemon spawns the CLIs with it
        # (shared/js/python_bin.js resolves this first) — round 2, 2026-10-21.
        env: dict = {"CORVIN_HOME": str(self.corvin_home), "CORVIN_PYTHON": sys.executable}
        if paths:
            env["PYTHONPATH"] = sep.join(paths)
        return env

    def step_14_register_services(self) -> None:
        print("\n[Step 14] Registering services...")
        # On Windows, service registration requires administrator privileges.
        # Skip gracefully — the console can still run in the foreground.
        if sys.platform == "win32":
            print("  ℹ Windows: service registration requires admin rights — skipped")
            print("    Start services manually from the web console, or run with admin PowerShell:")
            print(f"      Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser")
            print(f"      corvin-install")
            return

        adapter_cmd = self._get_adapter_command()
        if not adapter_cmd:
            # INST-7: wheel install with no runnable adapter source — skip
            # rather than register a `-m corvin_operator...` command that collides with
            # the stdlib `operator` module and can never start.
            print("  ℹ Adapter source not found (wheel install) — skipping "
                  "adapter service registration")
        else:
            try:
                self.service_manager.install_service(
                    # Canonical unit name must match bridge.sh / validate.py, which
                    # control `corvin-voice-bridge-adapter.service`. service_manager
                    # prefixes `corvin-`, so the name passed here is voice-bridge-*.
                    name="voice-bridge-adapter",
                    command=adapter_cmd,
                    description="CorvinOS central adapter",
                    env_vars={k: v for k, v in self._service_env_vars().items() if k != "PYTHONPATH"},
                    auto_start=True,
                )
                print("  ✓ Adapter service registered")
            except Exception as e:
                print(f"  ⚠ Could not register adapter service: {e}")

        for bridge in self.selected_bridges:
            try:
                self.service_manager.install_service(
                    name=f"voice-bridge-{bridge}",
                    command=self._get_bridge_command(bridge),
                    description=f"CorvinOS {bridge} bridge",
                    env_vars={k: v for k, v in self._service_env_vars().items() if k != "PYTHONPATH"},
                    auto_start=True,
                )
                print(f"  ✓ {bridge} bridge service registered")
            except Exception as e:
                print(f"  ⚠ Could not register {bridge}: {e}")

        # Register the WebUI as a persistent service so it survives reboots.
        # Uses sys.executable (the pip venv Python) so this works for both
        # pip installs and source-tree installs that ran corvin-install.
        try:
            # WA-5/M1: quote the interpreter path so a user profile containing a
            # space (e.g. C:\Users\John Doe\...\python.exe) survives as ONE token
            # when the service managers re-tokenize this command
            # (shlex.split(..., posix=False)); an unquoted path tears at the space.
            # --timeout-graceful-shutdown 15: see ops/launcher/service_entry.py::_webui_command
            # (open chat WebSockets otherwise hold every restart for TimeoutStopSec).
            webui_cmd = (
                f'"{sys.executable}" -m uvicorn corvin_gateway.app:app'
                f" --host {self._webui_bind_host()} --port 8765 --log-level info"
                f" --timeout-graceful-shutdown 15"
            )
            # WA-19: a plain two-token command needs no shell quoting (unlike
            # inlining `python -c "..."` directly into a systemd unit / launchd
            # plist) — see _autoupdate_entrypoint.py's own docstring. Quoted
            # for the same reason as sys.executable above (a spaced profile
            # path must survive as one token).
            autoupdate_script = (
                Path(__file__).resolve().parents[2]
                / "ops" / "launcher" / "corvin" / "_autoupdate_entrypoint.py"
            )
            pre_exec = f'"{sys.executable}" "{autoupdate_script}"'
            self.service_manager.install_service(
                name="webui",
                command=webui_cmd,
                description="Corvin WebUI — gateway + console (uvicorn)",
                env_vars=self._service_env_vars(),
                auto_start=True,
                pre_exec=pre_exec,
            )
            print("  ✓ WebUI service registered (corvin-webui.service)")
            # M3: record that the init system now owns the WebUI (launchd
            # RunAtLoad / systemd) so step 17 waits for it instead of starting a
            # SECOND foreground instance that would fight it for port 8765.
            self._webui_service_registered = True
        except Exception as e:
            print(f"  ⚠ Could not register WebUI service: {e}")

    # ── Step 15: Start services ────────────────────────────────────────────

    def step_15_start_services(self) -> None:
        print("\n[Step 15] Starting services...")
        # 2026-08-02, reported live: a bridge configured during this same
        # wizard run (Step 13, configure_bridges) previously sat "configured
        # but never started" on Windows forever — step_14 skips systemd-style
        # service registration here (needs admin rights CorvinOS never
        # requires), and nothing else ever called the equivalent Windows
        # start path unless the operator separately clicked "Start" in the
        # web console. Fixed by calling the SAME detached-start +
        # Scheduled-Task-autostart engine the console's Start button already
        # uses (corvin_operator/bridges/bridge_manager.py) — hidden window
        # (DETACHED_PROCESS, see that module), durable across reboot
        # (ensure_windows_autostart), no new mechanism to keep in sync.
        if sys.platform == "win32":
            self._win32_start_services()
            return

        try:
            # restart_service, not start_service: on an existing system
            # `corvin-install` is the documented repair/upgrade path
            # (docs/troubleshooting.md) and the service is usually already
            # running with the OLD unit definition — `systemctl start`
            # against an active unit is a no-op, so the old process would
            # otherwise survive the upgrade untouched (2026-08-02 finding).
            self.service_manager.restart_service("voice-bridge-adapter")
            print("  ✓ Adapter started")
        except Exception as e:
            print(f"  ⚠ Failed to start adapter: {e}")

        for bridge in self.selected_bridges:
            try:
                self.service_manager.restart_service(f"voice-bridge-{bridge}")
                print(f"  ✓ {bridge} bridge started")
            except Exception as e:
                print(f"  ⚠ Failed to start {bridge}: {e}")

    def _win32_start_services(self) -> None:
        """Windows equivalent of the systemd/launchd branch above: start the
        adapter + every selected bridge detached (hidden, no window — see
        bridge_manager.py's DETACHED_PROCESS creationflags) and register each
        for Scheduled-Task autostart, using the EXACT same engine the web
        console's "Start bridge" button already calls. Never raises — every
        failure here is best-effort and reported, matching the
        try/except-per-service shape of the non-Windows branch; a failure
        must never abort the rest of the install."""
        bridges_dir = self.repo_root / "corvin_operator" / "bridges"
        bridges_dir_str = str(bridges_dir)
        if bridges_dir_str not in sys.path:
            sys.path.insert(0, bridges_dir_str)
        try:
            import bridge_manager as _bm  # type: ignore[import-not-found]
        except Exception as e:
            print(f"  ⚠ Could not load bridge_manager ({e}) — start bridges "
                  f"manually from the web console.")
            return

        try:
            adapter_status = _bm.ensure_adapter_detached()
            if adapter_status.get("ok"):
                print("  ✓ Adapter started" if not adapter_status.get("already_running")
                      else "  ✓ Adapter already running")
            else:
                print(f"  ⚠ Failed to start adapter: {adapter_status.get('error')}")
        except Exception as e:
            print(f"  ⚠ Failed to start adapter: {e}")

        for bridge in self.selected_bridges:
            try:
                status = _bm.start_channel_detached(bridge)
                if status.get("ok"):
                    print(f"  ✓ {bridge} bridge started" if not status.get("already_running")
                          else f"  ✓ {bridge} bridge already running")
                else:
                    print(f"  ⚠ Failed to start {bridge}: {status.get('error')}")
            except Exception as e:
                print(f"  ⚠ Failed to start {bridge}: {e}")

    # ── Step 16: Register Claude Code plugins ─────────────────────────────

    def step_16_register_plugins(self) -> None:
        _plugins.ensure_plugins(self.repo_root, interactive=self.interactive)

    # ── Step 17: Start Web Console server ─────────────────────────────────

    # Budget for the console to answer after a (re)start. The first boot of a
    # fresh install syncs the marketplace from GitHub and installs the default
    # plugins inside the lifespan; uvicorn binds the port only AFTER that, so
    # the old 15 s TCP wait (5 s in quick mode, while the message still said
    # "15 s") reported "did not respond" on every fresh install although the
    # console was up 0-8 s later (2026-10-21, three of three systems, F3). The
    # unit's own start timeout is 300 s; this waits for what install.sh's
    # final proof waits for — the SPA shell answering 200 — and says how long
    # it waited and what it last saw.
    CONSOLE_START_BUDGET_S = 120.0
    CONSOLE_PORT = 8765  # instance-overridable so a test can probe a private port

    def _console_http_status(self, path: str, timeout: float = 3.0) -> "int | None":
        """HTTP status of ``http://127.0.0.1:<port><path>`` or None (not listening)."""
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(  # noqa: S310 - loopback only
                    f"http://127.0.0.1:{self.CONSOLE_PORT}{path}", timeout=timeout) as r:
                return int(r.status)
        except urllib.error.HTTPError as exc:
            return int(exc.code)
        except Exception:  # noqa: BLE001 - refused, reset, timeout: not up yet
            return None

    def _wait_for_console(self, budget_s: float, label: str = "Web Console") -> bool:
        """Poll until the SPA shell answers 200 (healthz alone stays green
        while a console that booted without dist/ serves its 503 page)."""
        started = time.monotonic()
        last: "int | None" = None
        while time.monotonic() - started < budget_s:
            last = self._console_http_status("/console/")
            if last == 200:
                print(f"  ✓ {label} running on http://127.0.0.1:{self.CONSOLE_PORT}/console/ "
                      f"({time.monotonic() - started:.0f} s)")
                return True
            time.sleep(1.0)
        seen = "not listening" if last is None else f"last HTTP status {last}"
        print(f"  ⚠ {label} did not answer within {budget_s:.0f} s ({seen}) — "
              f"check: journalctl --user -u corvin-webui -n 100")
        return False

    def step_17_start_console(self, quick_mode: bool = False) -> None:
        print("\n[Step 17] Starting Web Console...")
        # Prefer the systemd service registered in step 14 so the server is
        # managed by the init system and survives reboots. Fall back to the
        # in-process Popen path on non-systemd platforms (macOS, Windows).
        if hasattr(self.service_manager, "_run_systemctl"):
            try:
                # restart_service — see step_15_start_services for why
                # start_service is unsafe here on an upgrade of an existing
                # install (2026-08-02 finding).
                self.service_manager.restart_service("webui")
                self._wait_for_console(self.CONSOLE_START_BUDGET_S)
                return
            except Exception as e:
                print(f"  ⚠ systemd start failed ({e}), falling back to foreground start")
        # macOS (M3): the launchd webui service (RunAtLoad) already started
        # uvicorn in step 14. Starting a SECOND foreground instance here would
        # _kill_port the launchd child, which KeepAlive respawns → both fight
        # for 8765 in a crash-loop. Wait for the launchd-managed server instead
        # of spawning our own.
        if sys.platform == "darwin" and getattr(self, "_webui_service_registered", False):
            if not self._wait_for_console(self.CONSOLE_START_BUDGET_S, label="WebUI (launchd)"):
                # The plist's StandardErrorPath — under the resolved runtime
                # root, not a hardcoded ~/.corvin (that is where it was until
                # 2026-10-21 while the agent wrote <checkout>/.corvin/logs/...).
                print(f"    launchd log: {self.corvin_home / 'logs' / 'launchd' / 'webui.err'}")
            return
        _console.start_server(self.repo_root)

    # ── Step 18: Save config + open browser ───────────────────────────────

    def step_18_finalise(self) -> None:
        print("\n[Step 18] Saving configuration...")
        config = {
            "installed_bridges": self.selected_bridges,
            "corvin_home": str(self.corvin_home),
            "voice_config": str(self.voice_config),
            "version": "0.1.0",
        }
        cfg_path = self.voice_config / "installer.json"
        cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        if sys.platform != "win32":
            cfg_path.chmod(0o600)
        print(f"  ✓ Config saved to {cfg_path}")

        url = "http://localhost:8765/console/"
        print(f"\n  Web Console  →  {url}")
        print("  Configure bridges and tokens: Settings → Bridges")

        self._mark_onboarding_complete()

    def _mark_onboarding_complete(self) -> None:
        """Mark first-run onboarding as done — same state the removed
        SetupGate wizard used to write via a "Finish" click (ADR-0120:
        ``_SETUP_COMPLETE_PATH`` + ``onboarding.json``). The console UI no
        longer gates the chat behind an onboarding wizard, so a finished
        install must set this state itself; otherwise `_onboarding_complete()`
        (``ops/launcher/corvin/cli.py``, ``core/console/corvin_console/routes/
        setup.py``) would stay permanently false and every `corvin serve`
        would keep printing a "First run" message that is no longer true.
        Best-effort: a failure here must never fail the install."""
        try:
            setup_complete_flag = self.voice_config / ".corvin_setup_complete"
            setup_complete_flag.parent.mkdir(parents=True, exist_ok=True)
            setup_complete_flag.touch()

            global_dir = self.corvin_home / "tenants" / "_default" / "global"
            global_dir.mkdir(parents=True, exist_ok=True)
            import datetime as _dt
            state = {
                "complete": True,
                "completed_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            }
            (global_dir / "onboarding.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"  ⚠ Could not mark onboarding complete: {e}")

    # ── Step 19: Validate installation ────────────────────────────────────

    def step_19_validate(self) -> None:
        assert self.platform is not None
        _validate.run_validation(
            voice_config_dir=self.voice_config,
            has_systemd=self.platform.has_systemd,
            selected_bridges=self.selected_bridges,
        )

    # ── Main entry points ──────────────────────────────────────────────────

    def install(self) -> None:
        """Run full installation (19 steps, or quick mode with steps 9–12 + 90s warmup skipped)."""
        try:
            mode = "QUICK" if self.quick_install else "FULL"
            print(f"\n[Installer Mode] {mode} (--quick-install={self.quick_install})")

            self.step_1_detect_platform()
            self.step_2_create_directories()
            self.step_3_system_dependencies()   # Node.js must be installed before Claude Code
            self.step_4_install_claude_code()
            self.step_5_claude_login()
            self.step_7_setup_stt()
            self.step_8_setup_piper()
            self.step_8b_setup_browser()        # optional — never hard-fails

            if not self.quick_install:
                self.step_9_api_keys()
                self.step_10_select_bridges()
                self.step_11_install_bridges()
                self.step_12_configure_bridges()
            else:
                print("\n[Step 9] Skipping API key setup (--quick-install mode)")
                print("[Step 10–12] Skipping bridge selection/installation/configuration (--quick-install mode)")
                self.selected_bridges = []  # No bridges in quick mode

            self.step_13_web_console()
            self.step_14_register_services()
            self.step_15_start_services()
            self.step_16_register_plugins()
            self.step_17_start_console(quick_mode=self.quick_install)
            self.step_18_finalise()
            self.step_19_validate()

            print("\n" + "=" * 60)
            print("✓ CorvinOS installation complete!")
            print("=" * 60)
        except Exception as e:
            import traceback
            print(f"\n✗ Installation failed: {e}")
            traceback.print_exc()
            sys.exit(1)

    def restore(self) -> None:
        """Force-rebuild the web console and restart all services.

        Steps:
          1. Load installed bridges from the installer manifest.
          2. Stop all managed services (adapter, bridges).
          3. Stop the webui (systemd unit or port kill, whichever applies).
          4. Clean-build the React frontend (removes dist/, then npm install + build).
          5. Restart the webui.
          6. Restart all managed services.
        """
        print("\n" + "=" * 60)
        print("CorvinOS Restore — full webui rebuild + service restart")
        print("=" * 60)

        # ── Step 1: Load bridge manifest ───────────────────────────────────
        cfg_path = self.voice_config / "installer.json"
        if cfg_path.exists():
            try:
                config = json.loads(cfg_path.read_text(encoding='utf-8'))
                self.selected_bridges = config.get("installed_bridges", [])
                print(f"\n  Manifest : {cfg_path}")
                print(f"  Bridges  : {', '.join(self.selected_bridges) or 'none'}")
            except Exception:
                print("  ⚠ Could not read manifest — assuming all bridges installed")
                self.selected_bridges = self.BRIDGES.copy()
        else:
            print("  ⚠ No installer manifest found — assuming all bridges installed")
            self.selected_bridges = self.BRIDGES.copy()

        # Also pick up any bridge services registered via bridge.sh / manually
        # that aren't tracked in installer.json (e.g. installed before manifest existed).
        if sys.platform != "win32":
            # self.systemd_user_dir (not a re-hardcoded local) so tests can
            # sandbox this scan — a shadowing local here previously made this
            # path always hit the REAL host's systemd dir regardless of the
            # instance attribute set up for testing.
            if self.systemd_user_dir.exists():
                for unit_file in sorted(self.systemd_user_dir.glob("corvin-voice-bridge-*.service")):
                    bridge_id = unit_file.stem.removeprefix("corvin-voice-bridge-")
                    if bridge_id not in self.selected_bridges:
                        self.selected_bridges.append(bridge_id)
                        print(f"  + Detected installed unit: {bridge_id}")

        # ── Step 2: Stop managed services ──────────────────────────────────
        print("\n[1/5] Stopping services...")
        managed_services = ["voice-bridge-adapter"] + [f"voice-bridge-{b}" for b in self.selected_bridges]
        for svc in managed_services:
            try:
                self.service_manager.stop_service(svc)
                print(f"  ✓ Stopped: {svc}")
            except Exception as e:
                print(f"  ⚠ Could not stop {svc}: {e}")

        # ── Step 3: Stop webui ─────────────────────────────────────────────
        print("\n[2/5] Stopping webui...")
        _webui_stopped_via_systemd = False
        if sys.platform != "win32":
            result = subprocess.run(
                ["systemctl", "--user", "stop", "corvin-webui.service"],
                capture_output=True, check=False,
            )
            if result.returncode == 0:
                print("  ✓ corvin-webui.service stopped")
                _webui_stopped_via_systemd = True
            else:
                print("  ℹ corvin-webui.service not running via systemd — killing port 8765")
        from corvinOS.installer.steps.console import _kill_port
        _kill_port(8765)
        print("  ✓ Port 8765 cleared")

        # ── Step 4: Clean-rebuild React frontend ───────────────────────────
        print("\n[3/5] Rebuilding web console frontend (clean)...")
        if _IS_WHEEL_INSTALL:
            print("  ✓ Console SPA pre-built in wheel — no rebuild needed")
        else:
            webnext = self.repo_root / "core" / "console" / "corvin_console" / "web-next"
            dist_dir = webnext / "dist"
            if dist_dir.exists():
                try:
                    shutil.rmtree(dist_dir)
                    print(f"  ✓ Removed {dist_dir}")
                except Exception as e:
                    print(f"  ⚠ Could not remove dist/: {e}")

            ok = _console.build_frontend(self.repo_root)
            if not ok:
                print("\n  ✗ Frontend build FAILED.")
                print(f"    cd {webnext} && npm install && npm run build")
                print("  Services will still be restarted — webui may show a 503 page.")

        # ── Step 5: Restart webui ──────────────────────────────────────────
        print("\n[4/5] Starting webui...")
        if _webui_stopped_via_systemd and sys.platform != "win32":
            # restart, not start: Step 3's `systemctl stop` above is
            # best-effort (its own failure only logs "not running via
            # systemd" and falls through to _kill_port) — if the stop
            # silently didn't take, `start` against a still-active unit is a
            # no-op and the pre-restore process would survive untouched,
            # reproducing the exact race restart_service() was added to
            # close elsewhere in this file (2026-08-02).
            # A unit that tripped its start limit refuses `restart` for the rest
            # of the window; clear it first (2026-10-21).
            subprocess.run(
                ["systemctl", "--user", "reset-failed", "corvin-webui.service"],
                capture_output=True, check=False,
            )
            result = subprocess.run(
                ["systemctl", "--user", "restart", "corvin-webui.service"],
                capture_output=True, check=False,
            )
            if result.returncode == 0:
                print("  ✓ corvin-webui.service started")
            else:
                print("  ⚠ systemd restart failed — falling back to direct launch")
                _console.start_server(self.repo_root)
        else:
            _console.start_server(self.repo_root)

        # ── Step 6: Restart managed services ──────────────────────────────
        print("\n[5/5] Restarting services...")
        for svc in managed_services:
            try:
                # restart_service, not start_service — same reasoning as the
                # webui restart above: Step 2's stop_service() call is only
                # best-effort (logged, not enforced), so a service that
                # didn't actually stop must still be replaced here rather
                # than silently surviving as a no-op start.
                self.service_manager.restart_service(svc)
                print(f"  ✓ Started: {svc}")
            except Exception as e:
                print(f"  ⚠ Could not start {svc}: {e}")

        print("\n" + "=" * 60)
        print("✓ Restore complete.")
        print("  Web Console  →  http://localhost:8765/console/")
        print("=" * 60)

    def uninstall(self, purge: bool = False) -> None:
        """Remove all services, plugins, runtime data, and config (11 steps).

        Args:
            purge: When True, delete all data directories without prompting.
        """
        print("\n" + "=" * 60)
        print("CorvinOS Uninstaller")
        print("=" * 60)

        # Load installer manifest to learn which bridges were installed.
        # Fall back to all known bridges when the manifest is absent (orphaned install).
        cfg_path = self.voice_config / "installer.json"
        if cfg_path.exists():
            try:
                config = json.loads(cfg_path.read_text(encoding='utf-8'))
                self.selected_bridges = config.get("installed_bridges", [])
                print(f"  Manifest: {cfg_path}")
                print(f"  Bridges : {', '.join(self.selected_bridges) or 'none'}")
            except Exception:
                print("  ⚠ Could not read manifest — assuming all bridges installed")
                self.selected_bridges = self.BRIDGES.copy()
        else:
            print("  ⚠ No installer manifest found — assuming all bridges installed")
            self.selected_bridges = self.BRIDGES.copy()

        # ── Step 1: Stop + remove services via service manager ────────────
        print("\n[1/11] Stopping and removing services...")
        if sys.platform == "win32":
            # Nothing below stops a console that install.ps1 started detached: schtasks /end
            # reaches only the task's own process. Measured 2026-12-16: after corvin-uninstall
            # the console kept serving its API with the web interface removed under it.
            roots = [r for r in (self.win_tool_dir, self.corvin_home) if r is not None]
            stopped, notes = self.win_stop_processes(roots)
            for note in notes:
                print(f"  ✓ Stopped: {note}" if stopped else f"  ⚠ {note}")
            if not notes:
                print("  ℹ No running CorvinOS process found")
        # "webui" included: step_14 registers it on Linux AND macOS — leaving
        # it out kept the console LaunchAgent/user-unit alive after
        # "uninstall" (macOS relaunched it at every login; WA-7 class).
        managed_services = (["voice-bridge-adapter", "webui"]
                            + [f"voice-bridge-{b}" for b in self.selected_bridges])
        for svc in managed_services:
            try:
                self.service_manager.stop_service(svc)
            except Exception:
                pass
            try:
                self.service_manager.uninstall_service(svc)
                print(f"  ✓ Removed service: {svc}")
            except Exception as e:
                print(f"  ⚠ Could not remove service {svc}: {e}")

        # ── Step 2: Remove remaining systemd unit files ────────────────────
        # Covers units installed by bridge.sh / corvin-install that may
        # not be tracked by the service manager (timers, watchdog, etc.).
        print("\n[2/11] Removing autostart entries (systemd units / Scheduled Task)...")
        if sys.platform != "win32":
            systemd_user = self.systemd_user_dir
            bridge_units = [
                f"corvin-voice-bridge-{b}.service" for b in self.selected_bridges
            ]
            all_units = _SYSTEM_UNITS + bridge_units

            found_files: list[Path] = []
            for unit in all_units:
                for candidate in (
                    systemd_user / unit,
                    systemd_user / "default.target.wants" / unit,
                ):
                    if candidate.exists():
                        found_files.append(candidate)

            if found_files:
                for unit_file in found_files:
                    try:
                        subprocess.run(
                            ["systemctl", "--user", "disable", "--now", unit_file.name],
                            capture_output=True,
                            check=False,
                        )
                        unit_file.unlink()
                        print(f"  ✓ Removed: {unit_file.name}")
                    except Exception as e:
                        print(f"  ⚠ Could not remove {unit_file.name}: {e}")
            else:
                print("  ℹ No named systemd service files found")

            # Glob sweep: catch any remaining corvin-*.service files not in the
            # known list (e.g. installed by bridge.sh, manually, or future units).
            swept = 0
            for leftover in sorted(systemd_user.glob("corvin-*.service")):
                try:
                    subprocess.run(
                        ["systemctl", "--user", "disable", "--now", leftover.name],
                        capture_output=True,
                        check=False,
                    )
                    leftover.unlink()
                    print(f"  ✓ Removed (sweep): {leftover.name}")
                    swept += 1
                except Exception as e:
                    print(f"  ⚠ Could not remove {leftover.name}: {e}")
            # Also clear any symlinks left in *.wants directories
            for wants_dir in systemd_user.glob("*.wants"):
                for link in sorted(wants_dir.glob("corvin-*.service")):
                    try:
                        link.unlink(missing_ok=True)
                        swept += 1
                    except Exception:
                        pass
            if swept:
                print(f"  ✓ Glob sweep removed {swept} additional file(s)")

            try:
                subprocess.run(
                    ["systemctl", "--user", "daemon-reload"],
                    capture_output=True,
                    check=False,
                )
            except Exception:
                pass

            # macOS falls into this non-win32 branch, where every systemctl
            # call is a silent no-op — sweep the LaunchAgents too, or the
            # console (KeepAlive=true) relaunches at every login after
            # "uninstall" (the same WA-7 class fixed for Windows below).
            if sys.platform == "darwin":
                la_dir = Path.home() / "Library" / "LaunchAgents"
                for plist in sorted(la_dir.glob("com.corvin.*.plist")):
                    try:
                        from corvinOS.installer.service_manager import launchd_bootout  # noqa: PLC0415
                        launchd_bootout(plist.stem, plist, [f"gui/{os.getuid()}", f"user/{os.getuid()}"], wait_s=3.0)
                        plist.unlink(missing_ok=True)
                        print(f"  ✓ Removed LaunchAgent: {plist.name}")
                    except Exception as e:
                        print(f"  ⚠ Could not remove {plist.name}: {e}")

            # WA-7 (POSIX): an opt-in Stufe-2 always-on service (ADR-0184) is a
            # ROOT-owned systemd system unit (/etc/systemd/system) or a macOS
            # LaunchDaemon (/Library/LaunchDaemons) — registered elevated and
            # NOT removable from this unprivileged uninstall. The sweeps above
            # only touch the user-level Stufe-1 units. Detect it and tell the
            # user to run `sudo corvin-service uninstall` first, else CorvinOS
            # keeps serving on 8765 after "uninstall" (parity with the Windows
            # branch below).
            try:
                from corvinOS.installer.system_service_manager import (  # noqa: PLC0415
                    get_system_service_manager,
                )
                if get_system_service_manager().status("webui") == "registered":
                    print("  ⚠ An always-on (Stufe 2) service is still registered. "
                          "It runs as root and cannot be removed here — first run:  "
                          "sudo corvin-service uninstall")
            except Exception:
                pass
        elif sys.platform == "win32":
            # install.ps1 (the standalone one-liner installer) registers a
            # persistent, infinite-restart, AtLogOn Scheduled Task named
            # "CorvinOS-Console" that self-upgrades on every boot. Nothing
            # here removed it (WindowsServiceManager's own task-name scheme,
            # "CorvinOS\\{name}", is a completely different naming convention
            # and its Windows service registration is skipped entirely — see
            # step 1 above), so "uninstalled" CorvinOS kept auto-restarting
            # and auto-updating forever (adversarial review finding).
            print("  Removing Windows Scheduled Task autostart...")
            for _task in ("CorvinOS-Console", r"\CorvinOS\CorvinOS-AutoRestart",
                          r"\CorvinOS\CorvinOS-AutoRestart-" + os.environ.get("USERNAME", "")):
                try:
                    query = subprocess.run(
                        ["schtasks", "/query", "/tn", _task],
                        capture_output=True, text=True, check=False, encoding="utf-8", errors="replace",
                    )
                    if query.returncode != 0:
                        print(f"  ℹ Scheduled Task not found: {_task}")
                        continue
                    subprocess.run(
                        ["schtasks", "/end", "/tn", _task],
                        capture_output=True, check=False,
                    )
                    delete = subprocess.run(
                        ["schtasks", "/delete", "/tn", _task, "/f"],
                        capture_output=True, text=True, check=False, encoding="utf-8", errors="replace",
                    )
                    if delete.returncode == 0:
                        print(f"  ✓ Removed Scheduled Task: {_task}")
                    else:
                        print(f"  ⚠ Could not remove Scheduled Task {_task}: "
                              f"{delete.stderr.strip()}")
                except Exception as e:
                    print(f"  ⚠ Could not remove Scheduled Task {_task}: {e}")

            # WA-9: install.ps1 falls back to a Startup-folder shortcut when
            # Register-ScheduledTask is denied (non-admin accounts on
            # managed/family/education Windows images), and always creates a
            # Desktop shortcut regardless. Neither is touched by the
            # schtasks cleanup above — remove them here so uninstall doesn't
            # leave a shortcut that still launches CorvinOS at every login.
            # Use the INJECTABLE shortcut roots resolved in __init__ (never
            # os.environ here) so a win32-mocked test can't unlink a real dev's
            # shortcuts — the roots default to APPDATA/USERPROFILE in production
            # but point at a sandbox under test (live-state-wipe class guard).
            for _root, _label in (
                (self.win_startup_dir, "Startup-folder shortcut"),
                (self.win_desktop_dir, "Desktop shortcut"),
            ):
                if _root is None:
                    continue
                _lnk = _root / "CorvinOS.lnk"
                try:
                    if _lnk.exists():
                        _lnk.unlink()
                        print(f"  ✓ Removed {_label}: {_lnk}")
                except Exception as e:
                    print(f"  ⚠ Could not remove {_label} {_lnk}: {e}")

            # WA-7: also sweep any per-bridge Scheduled Tasks left behind so a
            # bridge doesn't keep auto-launching after "uninstall".
            # self.BRIDGES, not a third hand-written copy: this sweep listed
            # five, so a Signal or Teams Scheduled Task kept auto-launching
            # the bridge after the user had uninstalled CorvinOS.
            for _bridge in self.BRIDGES:
                _bt = f"CorvinOS-Bridge-{_bridge}"
                try:
                    q = subprocess.run(
                        ["schtasks", "/query", "/tn", _bt],
                        capture_output=True, text=True, check=False, encoding="utf-8", errors="replace",
                    )
                    if q.returncode != 0:
                        continue
                    subprocess.run(
                        ["schtasks", "/end", "/tn", _bt],
                        capture_output=True, check=False,
                    )
                    d = subprocess.run(
                        ["schtasks", "/delete", "/tn", _bt, "/f"],
                        capture_output=True, text=True, check=False, encoding="utf-8", errors="replace",
                    )
                    if d.returncode == 0:
                        print(f"  ✓ Removed Scheduled Task: {_bt}")
                except Exception as e:
                    print(f"  ⚠ Could not remove Scheduled Task {_bt}: {e}")

            # WA-7: an opt-in Stufe-2 always-on service (ADR-0184) is registered
            # under an ELEVATED session and is not removable from this
            # unelevated uninstall — detect it and tell the user to run
            # `corvin-service uninstall` from an admin PowerShell first, else
            # CorvinOS keeps running after "uninstall".
            try:
                from corvinOS.installer.system_service_manager import (  # noqa: PLC0415
                    get_system_service_manager,
                )
                if get_system_service_manager().status("webui") == "registered":
                    print("  ⚠ An always-on (Stufe 2) service is still registered. "
                          "It runs elevated and cannot be removed here — first run "
                          "from an ADMIN PowerShell:  corvin-service uninstall")
            except Exception:
                pass
        else:
            print("  ℹ Not on Linux or Windows — skipping autostart cleanup")

        # ── Step 3: Unregister Claude Code plugins ─────────────────────────
        print("\n[3/11] Unregistering Claude Code plugins...")
        _claude = shutil.which("claude")
        if _claude:
            for plugin_id in (
                "voice@corvin-voice-local",
                "cowork@corvin-voice-local",
            ):
                try:
                    result = subprocess.run(
                        ["claude", "plugin", "uninstall", plugin_id],
                        capture_output=True,
                        text=True,
                        check=False, encoding="utf-8", errors="replace",
                    )
                    if result.returncode == 0:
                        print(f"  ✓ Unregistered plugin: {plugin_id}")
                    else:
                        print(f"  ⚠ Plugin not found (already removed?): {plugin_id}")
                except Exception as e:
                    print(f"  ⚠ Could not unregister {plugin_id}: {e}")
        else:
            print("  ℹ claude CLI not found — plugin entries left as-is")

        # ── Step 4: Remove Claude Code plugin cache ────────────────────────
        print("\n[4/11] Removing Claude Code plugin cache...")
        plugin_cache = self.claude_plugins_dir / "cache" / "corvin-voice-local"
        if plugin_cache.exists():
            try:
                cache_size_mb = sum(
                    f.stat().st_size for f in plugin_cache.rglob("*") if f.is_file()
                ) / (1024 * 1024)
                print(f"  Path: {plugin_cache}  ({cache_size_mb:.1f} MB)")
                if purge or _ask("  Delete plugin cache? [Y/n]: ").strip().lower() != "n":
                    leftover = _robust_rmtree(plugin_cache)
                    if not leftover:
                        print("  ✓ Removed plugin cache")
                    else:
                        print(f"  ⚠ Could not fully remove plugin cache — "
                              f"{len(leftover)} item(s) locked; delete "
                              f"{plugin_cache} manually.")
                else:
                    print("  ⚠ Kept plugin cache")
            except Exception as e:
                print(f"  ⚠ Could not remove plugin cache: {e}")
        else:
            print("  ℹ Plugin cache not found — nothing to remove")

        # ── Step 5: Remove Claude Code marketplace registration ────────────
        print("\n[5/11] Removing Claude Code marketplace registration...")
        known_marketplaces = self.claude_plugins_dir / "known_marketplaces.json"
        if known_marketplaces.exists():
            try:
                marketplaces = json.loads(known_marketplaces.read_text(encoding='utf-8'))
                if "corvin-voice-local" in marketplaces:
                    marketplaces.pop("corvin-voice-local", None)
                    known_marketplaces.write_text(
                        json.dumps(marketplaces, indent=2, ensure_ascii=False) + "\n",
                        encoding='utf-8'
                    )
                    print("  ✓ Removed marketplace registration: corvin-voice-local")
                else:
                    print("  ℹ Marketplace registration not found")
            except Exception as e:
                print(f"  ⚠ Could not update marketplace registration: {e}")
        else:
            print("  ℹ Marketplace file not found")

        # ── Step 6: Remove Web Console build artifacts ─────────────────────
        print("\n[6/11] Removing Web Console build artifacts...")
        if _IS_WHEEL_INSTALL:
            print("  ℹ pip-wheel install — SPA is inside the wheel, not a build artifact to remove")
            print("  ℹ To remove the package:  pip uninstall corvinos")
        else:
            webnext = self.repo_root / "core" / "console" / "corvin_console" / "web-next"
            for artifact_dir in (webnext / "dist", webnext / "node_modules"):
                if artifact_dir.exists():
                    try:
                        leftover = _robust_rmtree(artifact_dir)
                        if not leftover:
                            print(f"  ✓ Removed: {artifact_dir}")
                        else:
                            print(f"  ⚠ Could not fully remove {artifact_dir} — "
                                  f"{len(leftover)} item(s) locked")
                    except Exception as e:
                        print(f"  ⚠ Could not remove {artifact_dir}: {e}")
                else:
                    print(f"  ℹ Not found: {artifact_dir.name}")

        # ── Step 7: Remove bridge virtual environments ─────────────────────
        print("\n[7/11] Removing bridge virtual environments...")
        for bridge in self.selected_bridges:
            try:
                self.bridge_manager.cleanup_venv(bridge)
            except Exception as e:
                print(f"  ⚠ Could not clean venv for {bridge}: {e}")
        # Also catch orphaned venv dirs not tracked by the manifest
        bridges_root = self.corvin_home / "bridges"
        if bridges_root.exists():
            for venv_dir in bridges_root.glob("*/venv"):
                if venv_dir.is_dir():
                    try:
                        leftover = _robust_rmtree(venv_dir)
                        if not leftover:
                            print(f"  ✓ Removed orphaned venv: {venv_dir}")
                        else:
                            print(f"  ⚠ Could not fully remove {venv_dir} — "
                                  f"{len(leftover)} item(s) locked")
                    except Exception as e:
                        print(f"  ⚠ {e}")

        # ── Step 8: Reset onboarding + engine selection (always, not gated
        # behind purge/prompts below) ──────────────────────────────────────
        # Review finding (2026-07-12): a plain `corvin-uninstall` keeps the
        # onboarding-complete marker and the tenant's selected engine unless
        # the user opts into the Step 9/10 purge prompts below — so a
        # subsequent reinstall silently skips onboarding and reuses the old
        # engine, even though the whole point of uninstall+reinstall is a
        # clean slate. Unlike API keys (genuinely worth protecting behind a
        # confirmation prompt), these are just UI/session state with nothing
        # to lose, so they are reset unconditionally.
        #
        # 2026-08-03, reported live: also ALWAYS delete the hash-chained
        # audit log (audit.jsonl + .verified/.compact files) even if the user
        # declines to delete the entire ~/.corvin/ in Step 10. The audit
        # chain is not like API keys — it's an implementation detail that
        # MUST be fresh on every install. A defective, leftover audit.jsonl
        # from a prior install/crash causes the new installation's bootstrap
        # validation to refuse to run, leaving the user with "audit chain
        # integrity check failed" on startup and no clear recovery path
        # (other than a manual `rm -rf ~/.corvin`). Audit logs themselves
        # have no durable value (they're ephemeral compliance bookkeeping) —
        # only the chain's VALIDITY matters, and validity REQUIRES starting
        # fresh.
        print("\n[8/11] Resetting onboarding, engine selection, and audit chain...")
        removed_any = False
        setup_complete_flag = self.voice_config / ".corvin_setup_complete"
        if setup_complete_flag.exists():
            try:
                setup_complete_flag.unlink()
                print(f"  ✓ Removed {setup_complete_flag}")
                removed_any = True
            except OSError as e:
                print(f"  ⚠ Could not remove {setup_complete_flag}: {e}")
        tenants_dir = self.corvin_home / "tenants"
        if tenants_dir.is_dir():
            for tenant_dir in sorted(tenants_dir.iterdir()):
                global_dir = tenant_dir / "global"
                onboarding_json = global_dir / "onboarding.json"
                if onboarding_json.exists():
                    try:
                        onboarding_json.unlink()
                        print(f"  ✓ Removed {onboarding_json}")
                        removed_any = True
                    except OSError as e:
                        print(f"  ⚠ Could not remove {onboarding_json}: {e}")
                tenant_yaml = global_dir / "tenant.corvin.yaml"
                if tenant_yaml.exists():
                    try:
                        import yaml  # type: ignore[import-not-found]
                        doc = yaml.safe_load(tenant_yaml.read_text("utf-8")) or {}
                        spec = doc.get("spec") if isinstance(doc, dict) else None
                        if isinstance(spec, dict) and spec.pop("default_engine", None) is not None:
                            # Atomic write (mirrors the console's own
                            # _save_tenant_yaml): this file is read on every
                            # adapter turn, so a crash/Ctrl-C/AV-lock mid-write
                            # must never leave a truncated file behind.
                            tmp = tenant_yaml.with_suffix(".yaml.tmp")
                            tmp.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                            tmp.replace(tenant_yaml)
                            print(f"  ✓ Cleared default_engine in {tenant_yaml}")
                            removed_any = True
                    except Exception as e:
                        print(f"  ⚠ Could not reset engine selection in {tenant_yaml}: {e}")
        # Also ALWAYS delete the audit chain, even if the user declines to
        # remove the entire ~/.corvin/ in Step 10 below. The chain must be
        # fresh on every install (see docstring above).
        audit_removed = False
        tenants_dir = self.corvin_home / "tenants"
        if tenants_dir.is_dir():
            for tenant_dir in sorted(tenants_dir.iterdir()):
                global_dir = tenant_dir / "global"
                for audit_file in (global_dir / "audit.jsonl",
                                   global_dir / "audit.jsonl.verified",
                                   global_dir / "audit.jsonl.compact"):
                    if audit_file.exists():
                        try:
                            audit_file.unlink()
                            if not audit_removed:
                                print(f"  ✓ Cleared audit chain (always reset on uninstall)")
                                audit_removed = True
                        except OSError as e:
                            print(f"  ⚠ Could not remove {audit_file.name}: {e}")
        if not removed_any and not audit_removed:
            print("  ℹ Nothing to reset — no prior onboarding/engine state found")

        # ── Step 9: Remove voice config (~/.config/corvin-voice/) ──────────
        print("\n[9/11] Removing voice config directory...")
        print(f"  Path: {self.voice_config}")
        if self.voice_config.exists():
            try:
                config_size_mb = sum(
                    f.stat().st_size for f in self.voice_config.rglob("*") if f.is_file()
                ) / (1024 * 1024)
                print(
                    f"  Contains: API keys, service.env, config.json, "
                    f"Piper models ({config_size_mb:.1f} MB)"
                )
            except Exception:
                pass

            confirmed = purge or (
                _ask("  Delete voice config (API keys, secrets)? [y/N]: ").strip().lower() == "y"
            )
            if confirmed:
                leftover = _robust_rmtree(self.voice_config)
                if not leftover:
                    print(f"  ✓ Removed {self.voice_config}")
                else:
                    # Security-relevant: never claim the secrets are gone when
                    # they are not. A running process holding a handle (common on
                    # Windows) leaves API keys / service.env on disk.
                    print(f"  ⚠ Could NOT fully remove {self.voice_config} — "
                          f"{len(leftover)} item(s), which may include API keys / "
                          f"service.env, are locked and REMAIN ON DISK.")
                    print("     Close any running CorvinOS process (web console, "
                          "voice bridge, `corvinos-serve`) and re-run "
                          "`corvin-uninstall`,")
                    print(f"     or delete {self.voice_config} manually to remove "
                          f"the secrets.")
            else:
                print(f"  ⚠ Kept {self.voice_config}")
                print(f"     Run `rm -rf {self.voice_config}` manually to finish.")
        else:
            print("  ℹ Not found — nothing to remove")

        # ── Step 10: Remove Corvin home (~/.corvin/) ───────────────────────
        print("\n[10/11] Removing Corvin home directory...")
        print(f"  Path: {self.corvin_home}")
        if self.corvin_home.exists():
            try:
                home_size_mb = sum(
                    f.stat().st_size for f in self.corvin_home.rglob("*") if f.is_file()
                ) / (1024 * 1024)
                print(
                    f"  Contains: sessions, audit logs, forge tools, "
                    f"skill-forge ({home_size_mb:.1f} MB)"
                )
            except Exception:
                pass

            confirmed = purge or (
                _ask("  Delete Corvin home (audit logs, sessions, models)? [y/N]: ")
                .strip().lower() == "y"
            )
            if confirmed:
                leftover = _robust_rmtree(self.corvin_home)
                if not leftover:
                    print(f"  ✓ Removed {self.corvin_home}")
                else:
                    print(f"  ⚠ Removed most of {self.corvin_home}, but "
                          f"{len(leftover)} item(s) are locked by a running process.")
                    print("     Close any running CorvinOS window (web console, voice "
                          "bridge, `corvinos-serve`) and re-run `corvin-uninstall`,")
                    print(f"     or delete {self.corvin_home} manually.")
            else:
                print(f"  ⚠ Kept {self.corvin_home}")
                print(f"     Run `rm -rf {self.corvin_home}` manually to finish.")
        else:
            print(f"  ℹ {self.corvin_home} not found")

        # ── Step 11: Remove in-repo .corvin/ ──────────────────────────────
        print("\n[11/11] Removing in-repo Corvin directory...")
        repo_corvin = self.repo_root / ".corvin"
        if repo_corvin.exists():
            print(f"  Path: {repo_corvin}")
            confirmed = purge or (
                _ask("  Delete in-repo Corvin directory? [y/N]: ").strip().lower() == "y"
            )
            if confirmed:
                leftover = _robust_rmtree(repo_corvin)
                if not leftover:
                    print(f"  ✓ Removed {repo_corvin}")
                else:
                    print(f"  ⚠ Could not fully remove {repo_corvin} — "
                          f"{len(leftover)} item(s) locked; delete manually.")
            else:
                print(f"  ⚠ Kept {repo_corvin}")
                print(f"     Run `rm -rf {repo_corvin}` manually to finish.")
        else:
            print("  ℹ Not found — nothing to remove")

        print("\n" + "=" * 60)
        print("✓ CorvinOS uninstall complete")
        print("=" * 60)
        print("\nFinal step — remove the Python package:")
        print("  uv tool uninstall corvinos     (one-liner installer / uv installs)")
        print("  pip uninstall corvinOS -y      (plain pip installs)")
        print()
        # Only suggest deleting the repo checkout on a SOURCE-TREE install. On a
        # wheel/pip install self.repo_root resolves to site-packages, so this
        # hint would tell the user to `rm -rf` their whole Python environment
        # (deleting every installed package). The `uv tool / pip uninstall`
        # above is the correct removal for wheel installs.
        if not _IS_WHEEL_INSTALL:
            print("Optional — delete the repo directory:")
            print(f"  rm -rf {self.repo_root}")
            print()

    # ── private helpers ────────────────────────────────────────────────────

    def _get_adapter_command(self) -> "str | None":
        # Source-tree install: adapter.py lives in the repo checkout.
        adapter = self.repo_root / "corvin_operator" / "bridges" / "shared" / "adapter.py"
        if adapter.exists():
            # M1: quote both path components so a spaced install/repo path
            # (e.g. C:\Users\John Doe\...) survives re-tokenization intact.
            return f'"{sys.executable}" "{adapter}"'
        # Wheel install: `operator` is NOT importable as a package (it shadows
        # the stdlib `operator` module), so the old fallback
        # `-m corvin_operator.bridges.shared.adapter` could never start (INST-7). The
        # build hook (hatch_build.py) vendors the subtree into
        # corvin_console/_vendor/corvin_operator/…; resolve that real file instead.
        try:
            import importlib.util as _ilu  # noqa: PLC0415
            spec = _ilu.find_spec("corvin_console")
            if spec and spec.origin:
                vendored = (
                    Path(spec.origin).parent / "_vendor" / "corvin_operator"
                    / "bridges" / "shared" / "adapter.py"
                )
                if vendored.exists():
                    return f'"{sys.executable}" "{vendored}"'
        except Exception:
            pass
        # No runnable adapter found — signal the caller to SKIP registration
        # rather than register a command that can never start.
        return None

    def _get_bridge_command(self, bridge: str) -> str:
        daemon = self.repo_root / "corvin_operator" / "bridges" / bridge / "daemon.js"
        if daemon.exists():
            node = shutil.which("node")
            if node:
                # M1: quote both path components (node.exe and the daemon path)
                # so a spaced install path survives re-tokenization intact.
                return f'"{node}" "{daemon}"'
        return f'npm --prefix "{self.corvin_home / "bridges" / bridge}" start'

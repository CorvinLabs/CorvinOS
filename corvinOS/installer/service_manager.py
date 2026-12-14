"""Cross-platform service manager abstraction.

Supports:
- Linux: systemd user units (~/.config/systemd/user/)
- macOS: launchd plist (~Library/LaunchAgents/)
- Windows: Task Scheduler (schtasks.exe)

All services run in user-space (no sudo/elevation required).
"""

import json
import os
import platform
import shlex
import subprocess
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional


def _corvin_home_dir() -> Path:
    """CORVIN_HOME-aware runtime root (env → ~/.corvin). Kept local so the
    installer has no import dependency on the runtime path package."""
    env = os.environ.get("CORVIN_HOME")
    if env:
        return Path(os.path.expanduser(os.path.expandvars(env)))
    return Path.home() / ".corvin"


def _launchd_log_dir() -> Path:
    """Directory launchd agents write stdout/stderr into. Under CORVIN_HOME so
    it moves with a pinned runtime root instead of a hardcoded ~/.corvin."""
    return _corvin_home_dir() / "logs" / "launchd"


# ---------------------------------------------------------------------------
# launchd helpers (macOS) - shared by the LaunchAgent and LaunchDaemon managers
# ---------------------------------------------------------------------------
_LAUNCHD_PATH_REQUIRED = (
    "/opt/homebrew/bin", "/opt/homebrew/sbin",   # Apple-Silicon Homebrew
    "/usr/local/bin", "/usr/local/sbin",         # Intel Homebrew, pkg installers
    "/usr/bin", "/bin", "/usr/sbin", "/sbin",
)


def launchd_path(extra_env_path: Optional[str] = None) -> str:
    """PATH for a launchd job. A GUI/launchd session starts with only
    /usr/bin:/bin:/usr/sbin:/sbin, so the agent could not find node (the local
    runtime under CORVIN_HOME), uv tools or `claude` (~/.local/bin), nor
    Homebrew tools (ffmpeg ...). Order: local node, user bin dirs, the
    installing process's own PATH, then the Homebrew + system dirs."""
    home = Path.home()
    parts = [str(_corvin_home_dir() / "node" / "bin"), str(home / ".local" / "bin"),
             str(home / ".claude" / "local")]
    parts += (extra_env_path if extra_env_path is not None else os.environ.get("PATH", "")).split(os.pathsep)
    parts += list(_LAUNCHD_PATH_REQUIRED)
    seen, out = set(), []
    for d in parts:
        if d and os.path.isabs(d) and d not in seen:
            seen.add(d)
            out.append(d)
    return os.pathsep.join(out)


def xml_escape(v: object) -> str:
    return str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _launchctl(*args: str) -> "subprocess.CompletedProcess":
    return subprocess.run(["launchctl", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def launchd_is_loaded(label: str) -> bool:
    """Exact-label check (`launchctl list <label>` exits non-zero for an unknown
    job). A substring match on `launchctl list` also matched com.corvin.web for
    com.corvin.webui."""
    return _launchctl("list", label).returncode == 0


def launchd_bootout(label: str, plist: Path, domains: "list[str]", wait_s: float = 10.0) -> None:
    """Unload a job, idempotently: a job that is not loaded is not an error.
    Waits until launchd has really dropped it - a bootstrap right after a bootout
    of a running KeepAlive job otherwise fails with `5: Input/output error`."""
    import time
    for dom in domains:
        _launchctl("bootout", f"{dom}/{label}")
    _launchctl("unload", str(plist))          # legacy spelling; no-op when not loaded
    deadline = time.monotonic() + wait_s
    while launchd_is_loaded(label) and time.monotonic() < deadline:
        time.sleep(0.2)


def launchd_bootstrap(label: str, plist: Path, domains: "list[str]") -> None:
    """Load a job into the first domain that accepts it. gui/<uid> needs a login
    session (absent over ssh: error 125) - user/<uid> then, and the deprecated
    `load -w` as the last resort. Raises RuntimeError with launchd's own words."""
    import time
    errors = []
    _launchctl("enable", f"{domains[0]}/{label}")      # a job someone `disable`d refuses to load
    for dom in domains:
        for attempt in range(5):
            r = _launchctl("bootstrap", dom, str(plist))
            if r.returncode == 0:
                return
            errors.append(f"bootstrap {dom}: {(r.stderr or r.stdout).strip()}")
            if "125" in (r.stderr or "") or "Domain does not support" in (r.stderr or ""):
                break                                  # wrong domain, retrying cannot help
            time.sleep(0.5 * (attempt + 1))
    r = _launchctl("load", "-w", str(plist))
    if r.returncode == 0 and launchd_is_loaded(label):
        return
    errors.append(f"load -w: {(r.stderr or r.stdout).strip()}")
    raise RuntimeError("launchctl could not load " + label + ": " + "; ".join(errors))


class ServiceManager(ABC):
    """Abstract base for platform-specific service management."""

    @abstractmethod
    def install_service(
        self,
        name: str,
        command: str,
        description: str = "",
        auto_start: bool = True,
        env_vars: Optional[dict] = None,
        pre_exec: Optional[str] = None,
    ) -> None:
        """Register and optionally start a service.

        ``pre_exec``, when given, is a shell command run once before
        ``command`` on every service (re)start — best-effort, a failure here
        must never block the service from starting. Used to run the PyPI
        auto-update check so a newer CorvinOS release actually reaches users
        who rely on autostart and never invoke the CLI directly (WA-19).
        """
        pass

    @abstractmethod
    def start_service(self, name: str) -> None:
        """Start a service."""
        pass

    @abstractmethod
    def restart_service(self, name: str) -> None:
        """(Re)start a service so it picks up a just-rewritten unit/plist/task
        definition even if it was already running — unlike start_service(),
        which on some platforms (systemd) is a no-op against an active unit
        and would leave the OLD process (old ExecStart/env) running through
        an upgrade. Must behave correctly whether the service is currently
        running or stopped."""
        pass

    @abstractmethod
    def stop_service(self, name: str) -> None:
        """Stop a service."""
        pass

    @abstractmethod
    def enable_autostart(self, name: str) -> None:
        """Enable auto-start on system reboot."""
        pass

    @abstractmethod
    def disable_autostart(self, name: str) -> None:
        """Disable auto-start."""
        pass

    @abstractmethod
    def uninstall_service(self, name: str) -> None:
        """Remove/unregister a service."""
        pass

    @abstractmethod
    def status(self, name: str) -> str:
        """Return service status: 'running', 'stopped', 'not_found'."""
        pass

    @abstractmethod
    def is_active(self, name: str) -> bool:
        """Return True if service is currently running."""
        pass


class LinuxServiceManager(ServiceManager):
    """Linux systemd user-space service manager."""

    def __init__(self):
        self.systemd_user_dir = Path.home() / ".config" / "systemd" / "user"
        self.systemd_user_dir.mkdir(parents=True, exist_ok=True)

    def _service_file(self, name: str) -> Path:
        """Return path to systemd unit file."""
        return self.systemd_user_dir / f"corvin-{name}.service"

    def _run_systemctl(self, *args: str) -> None:
        """Run systemctl --user command."""
        cmd = ["systemctl", "--user"] + list(args)
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode != 0:
            raise RuntimeError(f"systemctl failed: {result.stderr}")
        # Reload after unit changes
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)

    def _enable_linger(self) -> None:
        """Enable systemd-logind linger for the current user.

        Without linger, a `systemctl --user` unit only (re)starts once the
        user logs back in after a reboot — the Scheduled-Task/LaunchAgent
        equivalents on Windows/macOS don't have this gap, so a fresh Linux
        install would otherwise be the one platform that silently doesn't
        survive a headless reboot (ADR-0184 Stufe-1 fix). Idempotent and
        best-effort: some restricted/container environments have no
        systemd-logind at all, so a failure here must not abort the install
        — the unit still works normally whenever the user IS logged in.
        """
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        if not user:
            return
        try:
            check = subprocess.run(
                ["loginctl", "show-user", user],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if check.returncode == 0 and "Linger=yes" in check.stdout:
                return  # already enabled
            subprocess.run(
                ["loginctl", "enable-linger", user],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
        except OSError:
            # `loginctl` doesn't exist at all (no systemd-logind — minimal
            # containers, some non-systemd distros, WSL1). Best-effort: the
            # unit still works correctly whenever the user is logged in, so
            # this must not break service registration.
            pass

    def install_service(
        self,
        name: str,
        command: str,
        description: str = "",
        auto_start: bool = True,
        env_vars: Optional[dict] = None,
        pre_exec: Optional[str] = None,
    ) -> None:
        """Create and enable a systemd user unit."""
        unit_file = self._service_file(name)

        service_lines = [
            "Type=simple",
        ]
        for key, value in (env_vars or {}).items():
            # Quote the value: systemd splits an unquoted Environment=
            # assignment at whitespace, so a repo/home path with a space
            # (PYTHONPATH, CORVIN_HOME) would be truncated. Escape any
            # embedded quote/backslash per systemd's rules.
            _esc = value.replace("\\", "\\\\").replace('"', '\\"')
            service_lines.append(f'Environment="{key}={_esc}"')
        if pre_exec:
            # WA-19: leading "-" means a failure here (offline, PyPI
            # unreachable, no newer release) must never block ExecStart —
            # the whole point is a silent, best-effort catch-up on every
            # (re)start, same contract as the auto-update code it invokes.
            service_lines.append(f"ExecStartPre=-{pre_exec}")
            # The auto-update ExecStartPre can run up to ~120s on a slow link
            # with dependency bumps. systemd's DEFAULT start timeout is 90s and
            # applies to the whole start job, so without an explicit widening a
            # slow upgrade at boot aborts the start → Restart loop →
            # StartLimitBurst exhausted → unit permanently failed until a manual
            # `systemctl start`. 300s clears the 120s internal cap.
            service_lines.append("TimeoutStartSec=300")
        service_lines += [
            f"ExecStart={command}",
            "Restart=on-failure",
            "RestartSec=10",
            "StandardOutput=journal",
            "StandardError=journal",
        ]

        unit_lines = [
            "[Unit]",
            f"Description={description or f'Corvin {name} service'}",
            "After=network-online.target",
            # Bounded restart (ADR-0184 Stufe-1): without a start-limit, a unit
            # stuck in a crash loop restarts every RestartSec forever. The cap
            # is 8 starts per 2-minute window — the same budget as the shipped
            # core/gateway/systemd/corvin-webui.service — after which systemd
            # stops trying and the failure is visible in `systemctl --user
            # status`. systemd counts EVERY start, deliberate ones too: with
            # the old 5-per-300 s the installer's start, the auto-update's
            # restart and three operator restarts within five minutes left
            # the console "start-limit-hit" for the rest of the window
            # (measured on a fresh system, 2026-10-21). A crash loop at
            # RestartSec=10 still stops within the window.
            "StartLimitIntervalSec=120",
            "StartLimitBurst=8",
            "",
            "[Service]",
            *service_lines,
            "",
            "[Install]",
            "WantedBy=default.target",
        ]

        unit_file.write_text("\n".join(unit_lines) + "\n", encoding="utf-8")
        unit_file.chmod(0o644)

        self._run_systemctl("daemon-reload")
        if auto_start:
            self._enable_linger()
            self.enable_autostart(name)

    def start_service(self, name: str) -> None:
        """Start a systemd user service."""
        self._run_systemctl("start", f"corvin-{name}.service")

    def restart_service(self, name: str) -> None:
        """`systemctl restart` starts a stopped unit exactly like `start`
        would, AND replaces an already-running one — unlike `start`, which is
        a no-op against an active unit and would otherwise leave the OLD
        process (old ExecStart/env, from before an upgrade rewrote the unit
        file) running indefinitely. Safe for both fresh-install and upgrade."""
        self._run_systemctl("restart", f"corvin-{name}.service")

    def stop_service(self, name: str) -> None:
        """Stop a systemd user service."""
        self._run_systemctl("stop", f"corvin-{name}.service")

    def enable_autostart(self, name: str) -> None:
        """Enable systemd user service auto-start."""
        self._run_systemctl("enable", f"corvin-{name}.service")

    def disable_autostart(self, name: str) -> None:
        """Disable systemd user service auto-start."""
        self._run_systemctl("disable", f"corvin-{name}.service")

    def uninstall_service(self, name: str) -> None:
        """Remove a systemd user service."""
        self.stop_service(name)
        self.disable_autostart(name)
        unit_file = self._service_file(name)
        unit_file.unlink(missing_ok=True)
        self._run_systemctl("daemon-reload")

    def status(self, name: str) -> str:
        """Return service status."""
        result = subprocess.run(
            ["systemctl", "--user", "is-active", f"corvin-{name}.service"],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
        return result.stdout.strip()

    def is_active(self, name: str) -> bool:
        """Check if service is running."""
        return self.status(name) == "active"


class DarwinServiceManager(ServiceManager):
    """macOS launchd service manager."""

    def __init__(self):
        self.launchagents_dir = Path.home() / "Library" / "LaunchAgents"
        self.launchagents_dir.mkdir(parents=True, exist_ok=True)

    def _plist_path(self, name: str) -> Path:
        """Return path to launchd plist file."""
        return self.launchagents_dir / f"com.corvin.{name}.plist"

    def _generate_plist(
        self, name: str, command: str, description: str,
        env_vars: Optional[dict] = None,
        pre_exec: Optional[str] = None,
    ) -> str:
        """Generate launchd plist XML."""
        # WA-5: shlex.split so a program path with spaces stays one token.
        parts = shlex.split(command)
        program = parts[0]
        arguments = parts[1:] if len(parts) > 1 else []

        # launchd runs ProgramArguments[0] with its own minimal PATH and does not
        # search it: a bare "npm"/"node"/"python3" can never start. Resolve it
        # with the PATH the job will get.
        job_path = launchd_path((env_vars or {}).get("PATH"))
        if not os.path.isabs(program):
            import shutil
            resolved = shutil.which(program, path=job_path)
            if not resolved:
                raise ValueError(f"cannot register {name!r}: {program!r} is not an absolute path "
                                 f"and was not found on {job_path}")
            program = resolved

        if pre_exec:
            # WA-19: launchd has no ExecStartPre equivalent for user agents —
            # fold the update check into the launched program itself via a
            # shell wrapper that execs into the real command afterwards, so
            # KeepAlive still tracks exactly one long-running process. A
            # failure in pre_exec must never block startup — `;` (not `&&`)
            # so the real command still execs even if the check errored.
            quoted_cmd = " ".join(shlex.quote(p) for p in ([program] + arguments))
            wrapped = f"{pre_exec}; exec {quoted_cmd}"
            program = "/bin/bash"
            arguments = ["-c", wrapped]

        # M6: XML-escape every interpolated value. A path/env value containing
        # `&`, `<` or `>` (e.g. a home under `/Users/q&a/`) would otherwise
        # produce an invalid plist that `launchctl load` rejects → no autostart.
        def _esc(v: object) -> str:
            return (str(v).replace("&", "&amp;")
                    .replace("<", "&lt;").replace(">", "&gt;"))

        # M4: honor CORVIN_HOME (not a hardcoded ~/.corvin) and use a dir the
        # installer actually creates (see install_service) — launchd does NOT
        # create intermediate dirs for StandardOutPath/StandardErrorPath, so an
        # absent dir silently loses all agent stdout/stderr (and on some macOS
        # versions fails the spawn outright).
        _log_dir = _launchd_log_dir()

        plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.corvin.{_esc(name)}</string>
    <key>Program</key>
    <string>{_esc(program)}</string>
"""
        # always: argv[0] + arguments (a job with only `Program` gets an empty argv[0])
        plist += "    <key>ProgramArguments</key>\n    <array>\n"
        plist += f"        <string>{_esc(program)}</string>\n"
        for arg in arguments:
            plist += f"        <string>{_esc(arg)}</string>\n"
        plist += "    </array>\n"

        env_all = dict(env_vars or {})
        env_all["PATH"] = job_path
        plist += "    <key>EnvironmentVariables</key>\n    <dict>\n"
        for key, value in env_all.items():
            plist += f"        <key>{_esc(key)}</key>\n        <string>{_esc(value)}</string>\n"
        plist += "    </dict>\n"

        plist += f"""    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>60</integer>
    <key>StandardOutPath</key>
    <string>{_esc(_log_dir)}/{_esc(name)}.out</string>
    <key>StandardErrorPath</key>
    <string>{_esc(_log_dir)}/{_esc(name)}.err</string>
</dict>
</plist>
"""
        return plist

    def install_service(
        self,
        name: str,
        command: str,
        description: str = "",
        auto_start: bool = True,
        env_vars: Optional[dict] = None,
        pre_exec: Optional[str] = None,
    ) -> None:
        """Create and load a launchd plist."""
        plist_file = self._plist_path(name)
        plist_content = self._generate_plist(name, command, description, env_vars, pre_exec)
        plist_file.write_text(plist_content, encoding="utf-8")
        plist_file.chmod(0o644)

        # M4: create the launchd log dir — launchd does not mkdir intermediate
        # dirs for StandardOutPath/StandardErrorPath, so without this the
        # agent's stdout/stderr is silently lost (or the spawn fails outright
        # on some macOS versions).
        try:
            _launchd_log_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        if auto_start:
            self.enable_autostart(name)

    def _label(self, name: str) -> str:
        return f"com.corvin.{name}"

    def _domains(self) -> "list[str]":
        uid = os.getuid()
        return [f"gui/{uid}", f"user/{uid}"]

    def start_service(self, name: str) -> None:
        """Start a launchd service (bootstraps it first when it is not loaded)."""
        label = self._label(name)
        if not launchd_is_loaded(label):
            self.enable_autostart(name)
            return
        r = _launchctl("kickstart", f"{self._domains()[0]}/{label}")
        if r.returncode != 0:
            r = _launchctl("start", label)
            if r.returncode != 0:
                raise RuntimeError(f"launchctl could not start {label}: {(r.stderr or r.stdout).strip()}")

    def restart_service(self, name: str) -> None:
        """Unload-then-load the plist — same sequence as enable_autostart(),
        which M2 already documented as needed for a re-install to pick up an
        updated plist even while the agent is currently loaded. Reusing it
        here (rather than stop_service+start_service) guarantees the CURRENT
        on-disk plist definition is what actually gets (re)loaded, not just a
        KeepAlive-triggered respawn of the previously-loaded one."""
        self.enable_autostart(name)

    def stop_service(self, name: str) -> None:
        """Stop a launchd service."""
        subprocess.run(
            ["launchctl", "stop", self._label(name)],
            capture_output=True,  # May fail if not running
        )

    def enable_autostart(self, name: str) -> None:
        """(Re)load the plist: bootout first (idempotent, waits for launchd),
        then bootstrap, so a re-install always runs the CURRENT definition."""
        plist_file = self._plist_path(name)
        if not plist_file.is_file():
            raise FileNotFoundError(f"{plist_file} does not exist - install_service() first")
        label = self._label(name)
        launchd_bootout(label, plist_file, self._domains())
        launchd_bootstrap(label, plist_file, self._domains())

    def disable_autostart(self, name: str) -> None:
        """Unload a launchd plist (not loaded = fine)."""
        launchd_bootout(self._label(name), self._plist_path(name), self._domains(), wait_s=5.0)

    def uninstall_service(self, name: str) -> None:
        """Remove a launchd service."""
        self.stop_service(name)
        self.disable_autostart(name)
        plist_file = self._plist_path(name)
        plist_file.unlink(missing_ok=True)

    def status(self, name: str) -> str:
        """Return service status (launchctl list)."""
        return "loaded" if launchd_is_loaded(self._label(name)) else "not_found"

    def is_active(self, name: str) -> bool:
        """Check if service is loaded."""
        return launchd_is_loaded(self._label(name))


def _dequote(token: str) -> str:
    """Strip one layer of surrounding double quotes from a token.

    M1: commands are built with the executable/path components double-quoted
    (e.g. ``"C:\\Users\\John Doe\\python.exe" -m uvicorn``) so a spaced path
    survives ``shlex.split(..., posix=False)`` as ONE token — but posix=False
    RETAINS those quotes. Strip them off the program token before it's re-quoted
    for the schtasks ``/tr`` string, so the /tr program is the clean path."""
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return token[1:-1]
    return token


class WindowsServiceManager(ServiceManager):
    """Windows Task Scheduler service manager."""

    def _task_name(self, name: str) -> str:
        """Return full Task Scheduler task name."""
        return f"CorvinOS\\{name}"

    def _run_schtasks(self, *args: str) -> None:
        """Run schtasks.exe command."""
        cmd = ["schtasks"] + list(args)
        result = subprocess.run(cmd, capture_output=True, text=True, shell=True, encoding="utf-8", errors="replace")
        if result.returncode != 0:
            raise RuntimeError(f"schtasks failed: {result.stderr}")

    def install_service(
        self,
        name: str,
        command: str,
        description: str = "",
        auto_start: bool = True,
        env_vars: Optional[dict] = None,
        pre_exec: Optional[str] = None,  # noqa: ARG002 — see docstring
    ) -> None:
        """Create a Task Scheduler task.

        ``pre_exec`` (WA-19 auto-update check) is accepted for interface
        parity with the Linux/macOS managers but intentionally unused here:
        this class isn't reachable from the real installer (Windows service
        registration is skipped in ``core.py::step_14_register_services`` —
        needs admin rights). The actual Windows autostart path is
        ``install.ps1``'s Scheduled Task + supervisor, which already runs its
        own one-shot ``uv tool upgrade corvinos`` per logon/boot.
        """
        task_name = self._task_name(name)

        # Create folder first
        subprocess.run(
            ["schtasks", "/create", "/tn", "CorvinOS", "/f"],
            capture_output=True,
        )

        # Create task.
        # WA-5/M1: quote the executable (first token) inside the /tr value so a
        # program path with spaces (e.g. C:\Program Files\...\python.exe) isn't
        # torn apart by Task Scheduler. Argument tokens keep their own double
        # quotes (a spaced script/adapter path stays one arg).
        # The command is passed as a LIST (shell=False): the double quotes are
        # LITERAL characters in the /tr argv element that schtasks stores, so
        # cmd.exe never parses them — a path containing a cmd metacharacter
        # (`&`, `|`, `(`, `)`, `^`) can no longer break out or inject. (An
        # f-string under shell=True mixed `\"`-toggling with cmd metachars.)
        parts = shlex.split(command, posix=False) or [command]
        program = _dequote(parts[0])
        tr_value = " ".join([f'"{program}"'] + list(parts[1:]))
        trigger = "onstart" if auto_start else "ondemand"
        subprocess.run(
            ["schtasks", "/create", "/tn", task_name, "/tr", tr_value,
             "/sc", trigger, "/f", "/rl", "highest"],
            check=True, capture_output=True,
        )

    def start_service(self, name: str) -> None:
        """Start a Task Scheduler task."""
        task_name = self._task_name(name)
        subprocess.run(
            ["schtasks", "/run", "/tn", task_name],
            shell=True,
            check=True,
            capture_output=True,
        )

    def restart_service(self, name: str) -> None:
        """Stop then start — /end best-effort (no-ops if not running), /run
        always launches fresh. This class isn't reachable from the real
        installer (see install_service docstring above); kept for interface
        parity with Linux/macOS."""
        self.stop_service(name)
        self.start_service(name)

    def stop_service(self, name: str) -> None:
        """Stop a Task Scheduler task."""
        task_name = self._task_name(name)
        subprocess.run(
            ["schtasks", "/end", "/tn", task_name],
            shell=True,
            capture_output=True,  # May fail if not running
        )

    def enable_autostart(self, name: str) -> None:
        """Enable the boot task (it already carries the /sc onstart trigger from
        install_service). Use /change /enable — NOT /tr "onstart": /tr sets the
        task's RUN COMMAND, so passing "onstart" there would clobber the program
        with a bogus command and break the task entirely."""
        task_name = self._task_name(name)
        subprocess.run(
            ["schtasks", "/change", "/tn", task_name, "/enable"],
            capture_output=True,
        )

    def disable_autostart(self, name: str) -> None:
        """Disable the boot task without deleting it (keeps its onstart trigger
        for a later re-enable). /disable, NOT /tr "ondemand" (see enable_autostart)."""
        task_name = self._task_name(name)
        subprocess.run(
            ["schtasks", "/change", "/tn", task_name, "/disable"],
            capture_output=True,
        )

    def uninstall_service(self, name: str) -> None:
        """Remove a Task Scheduler task."""
        task_name = self._task_name(name)
        self.stop_service(name)
        subprocess.run(
            ["schtasks", "/delete", "/tn", task_name, "/f"],
            capture_output=True,
        )

    def status(self, name: str) -> str:
        """Return task status."""
        task_name = self._task_name(name)
        result = subprocess.run(
            ["schtasks", "/query", "/tn", task_name],
            shell=True,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
        if "Ready" in result.stdout:
            return "ready"
        elif "Running" in result.stdout:
            return "running"
        return "not_found"

    def is_active(self, name: str) -> bool:
        """Check if task is currently running."""
        return "Running" in self.status(name)


def get_service_manager() -> ServiceManager:
    """Return platform-appropriate ServiceManager instance."""
    system = platform.system()
    if system == "Darwin":
        return DarwinServiceManager()
    elif system == "Windows":
        return WindowsServiceManager()
    else:
        return LinuxServiceManager()

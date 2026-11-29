"""Shared device fingerprint computation — single source of truth.

All three license callers (sob.py, session_refresh.py, validator.py) import
compute_device_fp() from here.  Having one canonical implementation eliminates
the three-formula divergence that caused SOB unsealing to fail on installations
without the corvin_license package (FND-LIC-07).

Formula:
  Primary:  sha256(corvin_license.trial.machine_fingerprint().encode())[:32]
  Fallback: sha256(sha256("{machine_id}:{hostname}:{mac}".encode())[:32].encode())[:32]
            anchored on /etc/machine-id — requires root to change on systemd.
  (The primary source, core/license/corvin_license, no longer exists, so the
  fallback is what runs; the formula is kept for seats already bound with it.)

compute_device_fp_hash() is the ADR-0700 §1 formula for the ``device_fp_hash``
claim (domain-separated machine identity, no MAC, no hostname).
"""
import hashlib
import socket
import uuid
from pathlib import Path


def compute_device_fp() -> str:
    """Return a stable 32-char hex device fingerprint."""
    try:
        import sys as _sys
        _core_lic = Path(__file__).resolve().parents[2] / "core" / "license"
        if str(_core_lic) not in _sys.path:
            _sys.path.insert(0, str(_core_lic))
        from corvin_license.trial import machine_fingerprint as _mfp  # type: ignore
        machine_fp = _mfp()
    except Exception:
        machine_id = ""
        for _mp in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                machine_id = Path(_mp).read_text(encoding="utf-8").strip()
                if machine_id:
                    break
            except Exception:
                pass
        hostname = "unknown"
        try:
            hostname = socket.gethostname()
        except Exception:
            pass
        mac = format(uuid.getnode(), "012x")
        machine_fp = hashlib.sha256(
            f"{machine_id}:{hostname}:{mac}".encode()
        ).hexdigest()[:32]
    return hashlib.sha256(machine_fp.encode()).hexdigest()[:32]


# ── ADR-0700 §1 machine-identity hash (claim ``device_fp_hash``) ─────────────
#
# SHA-256("corvin-license-fp-v1" || machine identifier), hex. The identifier is
# /etc/machine-id on Linux, IOPlatformUUID on macOS, MachineGuid on Windows,
# otherwise a random device_id persisted 0600 under
# <corvin_home>/global/license/device_id. No MAC, no hostname (ADR-0700 §1).
# The legacy compute_device_fp() above is kept unchanged: the server has
# recorded fingerprints made with it, and changing it would unbind every
# existing seat.

_FP_DOMAIN = b"corvin-license-fp-v1"


def _machine_identifier() -> str:
    import os
    import sys
    if sys.platform.startswith("linux"):
        for _mp in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                v = Path(_mp).read_text(encoding="utf-8").strip()
                if v:
                    return v
            except OSError:
                pass
    elif sys.platform == "darwin":
        try:
            import subprocess
            out = subprocess.run(
                ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout
            for line in out.splitlines():
                if "IOPlatformUUID" in line:
                    v = line.split("=", 1)[-1].strip().strip('"')
                    if v:
                        return v
        except Exception:  # noqa: BLE001 — fall back to the persisted id
            pass
    elif os.name == "nt":
        try:
            import winreg  # type: ignore[import-not-found]
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Microsoft\Cryptography") as k:
                v, _ = winreg.QueryValueEx(k, "MachineGuid")
                if isinstance(v, str) and v:
                    return v
        except Exception:  # noqa: BLE001
            pass
    return _persisted_device_id()


def _persisted_device_id() -> str:
    import os
    import secrets
    try:
        try:  # checkout layout
            from corvin_operator.forge.forge.paths import corvin_home  # type: ignore
        except ImportError:  # wheel layout (_vendor/corvin_operator/forge on sys.path)
            from forge.paths import corvin_home  # type: ignore
        base = Path(corvin_home())
    except Exception:  # noqa: BLE001
        base = Path(os.environ.get("CORVIN_HOME") or (Path.home() / ".corvin"))
    p = base / "global" / "license" / "device_id"
    try:
        v = p.read_text(encoding="utf-8").strip()
        if v:
            return v
    except OSError:
        pass
    p.parent.mkdir(parents=True, exist_ok=True)
    v = secrets.token_hex(16)
    try:
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:  # another process created it first — use theirs
        return p.read_text(encoding="utf-8").strip()
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(v)
    return v


def compute_device_fp_hash() -> str:
    """ADR-0700 §1 device fingerprint: hex SHA-256 over the domain prefix and
    the machine identifier. Raises when no identifier can be obtained."""
    ident = _machine_identifier()
    if not ident:
        raise RuntimeError("no machine identifier available")
    return hashlib.sha256(_FP_DOMAIN + ident.encode("utf-8")).hexdigest()

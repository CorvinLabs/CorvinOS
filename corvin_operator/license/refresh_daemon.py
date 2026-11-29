"""ADR-0703 §1.5 — Licensing refresh daemon.

Manages periodic refresh of license credentials (permit, JWT, MC) and merging
of Certificate Revocation Lists (CRL) and Artifact Signature Revocation Lists (ASRL).

Runs as a background daemon thread with cross-platform locking (fcntl on POSIX,
msvcrt on Windows) and monotonic counter protocol for transport idempotence.

State relocation: All instance-scoped licence state moves to corvin_home()/global/license/:
  - license.key        (class-L JWT credential)
  - permit_token       (server-issued permit)
  - crl.json           (Certificate Revocation List)
  - known_peers.json   (Peer discovery state)
  - device_id          (Device fingerprint binding)
  - refresh.lock       (Cross-platform lock file)
  - quota_*.json       (Per-tenant quota counters)

Refresh cadence:
  - Permit refresh:  every 3 hours (permit TTL 6h)
  - CRL merge:       every 1 hour
  - ASRL fetch:      every 1 day

Counter protocol:
  - Client persists n+1 to locked file with fsync + rename BEFORE sending
  - Server accepts strictly > last seen; treats == with same HMAC as idempotent replay
  - Lock unavailable (NFS/CIFS) = skip cycle + emit license.refresh_lock_unavailable
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:  # POSIX only; Windows uses msvcrt in _acquire_lock (a bare import
    import fcntl  # crashed the module on Windows, so no daemon ever ran there)
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_log = logging.getLogger("corvin.license.refresh_daemon")

# Timers (ADR-0703 §1.5)
PERMIT_REFRESH_INTERVAL = 3 * 3600      # 3 hours
CRL_MERGE_INTERVAL = 3600               # 1 hour
ASRL_FETCH_INTERVAL = 24 * 3600         # 1 day
LOCK_TIMEOUT = 5                        # seconds


@dataclass
class RefreshDaemonState:
    """Immutable state snapshot for a single refresh cycle."""
    cycle_count: int = 0
    last_crl_merge: int = field(default_factory=lambda: int(time.time()))
    last_asrl_fetch: int = field(default_factory=lambda: int(time.time()))
    last_permit_refresh: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "cycle_count": self.cycle_count,
            "last_crl_merge": self.last_crl_merge,
            "last_asrl_fetch": self.last_asrl_fetch,
            "last_permit_refresh": self.last_permit_refresh,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RefreshDaemonState:
        """Deserialize from JSON-compatible dict."""
        return cls(
            cycle_count=data.get("cycle_count", 0),
            last_crl_merge=data.get("last_crl_merge", int(time.time())),
            last_asrl_fetch=data.get("last_asrl_fetch", int(time.time())),
            last_permit_refresh=data.get("last_permit_refresh", int(time.time())),
        )


class RefreshWorkerThread(threading.Thread):
    """Background daemon thread for license refresh operations.

    Runs indefinitely with three independent cycles:
      1. Permit refresh (every 3 hours)
      2. CRL merge (every 1 hour)
      3. ASRL fetch (every 1 day)

    Acquires a cross-platform lock before each cycle to ensure single-writer
    guarantees across console, gateway, bridge, and compute processes.
    """

    def __init__(self, corvin_home: Path, state_file: Optional[Path] = None):
        """Initialize refresh worker.

        Args:
            corvin_home: Root directory for instance-scoped state
            state_file: Optional path to persist daemon state (default: global/license/state.json)
        """
        super().__init__(daemon=True, name="corvin-license-refresh")
        self.corvin_home = Path(corvin_home)
        self.license_dir = self.corvin_home / "global" / "license"
        self.state_file = state_file or (self.license_dir / "state.json")
        self.lock_file = self.license_dir / "refresh.lock"
        self.state = self._load_state()
        self._lock_failures: dict[str, int] = {}  # (reason) -> last_emit_time for de-duplication

    def _load_state(self) -> RefreshDaemonState:
        """Load persistent daemon state or create new."""
        try:
            if self.state_file.exists():
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                return RefreshDaemonState.from_dict(data)
        except Exception as exc:
            _log.warning("Failed to load daemon state: %s; starting fresh", exc)
        return RefreshDaemonState()

    def _save_state(self) -> None:
        """Persist daemon state to disk (best-effort)."""
        try:
            self.license_dir.mkdir(parents=True, exist_ok=True)
            # Atomic write: temp + rename
            tmp_file = self.state_file.parent / f".{self.state_file.name}.tmp"
            tmp_file.write_text(
                json.dumps(self.state.to_dict(), indent=2),
                encoding="utf-8"
            )
            os.chmod(tmp_file, 0o600)
            os.replace(tmp_file, self.state_file)
        except Exception as exc:
            _log.warning("Failed to save daemon state: %s", exc)

    def _acquire_lock(self) -> Optional[Any]:
        """Acquire cross-platform lock (fcntl/msvcrt).

        Returns file handle if successful, None if timeout or unavailable.
        """
        self.license_dir.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.lock_file), os.O_CREAT | os.O_WRONLY, 0o600)
            if sys.platform.startswith("win"):
                # Windows: msvcrt.locking
                import msvcrt as _msvcrt
                try:
                    _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                    return fd
                except OSError:
                    os.close(fd)
                    return None
            else:
                # POSIX: fcntl.flock (non-blocking)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except BlockingIOError:
                    os.close(fd)
                    return None
        except Exception as exc:
            _log.warning("Cannot acquire refresh lock: %s", exc)
            return None

    def _release_lock(self, fd: Any) -> None:
        """Release cross-platform lock."""
        if fd is None:
            return
        try:
            if sys.platform.startswith("win"):
                import msvcrt as _msvcrt
                try:
                    _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)
        except Exception as exc:
            _log.warning("Failed to release lock: %s", exc)

    def _increment_counter(self) -> int:
        """Increment and persist counter per counter protocol (ADR-0703 §1.5).

        Returns new counter value. Counter file: global/license/refresh_counter.json
        """
        counter_file = self.license_dir / "refresh_counter.json"
        try:
            self.license_dir.mkdir(parents=True, exist_ok=True)
            if counter_file.exists():
                data = json.loads(counter_file.read_text(encoding="utf-8"))
                n = data.get("n", 0)
            else:
                n = 0
            n += 1
            # Atomic write: temp + fsync + rename
            tmp_file = counter_file.parent / f".{counter_file.name}.tmp"
            tmp_file.write_text(json.dumps({"n": n}), encoding="utf-8")
            os.chmod(tmp_file, 0o600)
            # Ensure fsync before rename (counter protocol requirement)
            tmp_fd = os.open(str(tmp_file), os.O_RDONLY)
            try:
                os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)
            os.replace(tmp_file, counter_file)
            return n
        except Exception as exc:
            _log.warning("Failed to increment counter: %s", exc)
            return 0

    def _emit_lock_unavailable(self, reason: str) -> None:
        """Emit license.refresh_lock_unavailable with hourly de-duplication."""
        now = int(time.time())
        last_emit = self._lock_failures.get(reason, 0)
        if now - last_emit >= 3600:  # 1 hour
            try:
                # Import audit emitter
                import sys as _sys
                _bridges = Path(__file__).resolve().parents[2] / "bridges" / "shared"
                if str(_bridges) not in _sys.path:
                    _sys.path.insert(0, str(_bridges))
                from audit import audit_event  # type: ignore[import]
                audit_event("license.refresh_lock_unavailable", reason=reason)
                self._lock_failures[reason] = now
            except Exception:
                pass  # best-effort

    def _do_permit_refresh(self) -> None:
        """Perform permit refresh cycle (ADR-0703 §1.5).

        Calls session_refresh.refresh_once() to fetch new permit, re-mint JWT/MC.
        """
        now = int(time.time())
        if now - self.state.last_permit_refresh < PERMIT_REFRESH_INTERVAL:
            return  # Not yet time
        try:
            from . import session_refresh as _sr
            ok = _sr.refresh_once(timeout=10)
            if ok:
                self.state.last_permit_refresh = now
                _log.debug("Permit refreshed successfully")
            else:
                _log.debug("Permit refresh failed; will retry next cycle")
        except Exception as exc:
            _log.warning("Permit refresh error: %s", exc)

    def _do_crl_merge(self) -> None:
        """Hourly revocation re-check of the ACTIVE licence in this process.

        The signed ADR-0702 §2.4 CRL delta feed is not served yet, so the
        cycle uses the per-token revocation list the validator already trusts
        (``validator.revocation_status_fresh``): it re-fetches the list when the
        one held is older than the merge interval and deactivates the active
        licence on the spot if it has been revoked. It used to only log and mark
        the cycle complete, so a revoked token stayed active until restart.
        """
        now = int(time.time())
        if now - self.state.last_crl_merge < CRL_MERGE_INTERVAL:
            return  # Not yet time
        try:
            # Key-level revocation: keep the signed trust manifest (revoked_kids)
            # current — daily; nothing fetched it before (review 2026-11-27 A4).
            try:
                from . import manifest as _mf
                _mf.refresh_if_older_than(86400.0, self.corvin_home)
            except Exception as _mf_exc:  # noqa: BLE001 — best effort, never blocks
                _log.debug("trust manifest refresh failed: %s", _mf_exc)
            from . import validator as _v
            fresh = _v.revocation_status_fresh(float(CRL_MERGE_INTERVAL))
            if fresh:
                self.state.last_crl_merge = now
            else:
                _log.info("revocation re-check: no fresh list or licence revoked")
        except Exception as exc:
            _log.warning("revocation re-check error: %s", exc)

    def _do_asrl_fetch(self) -> None:
        """Perform ASRL fetch cycle (ADR-0703 §1.5).

        Fetches root-signed Artifact Signature Revocation List daily.
        Blocks revoked artifacts at load (license.asrl_revoked_artifact_blocked).
        Implementation delegated to license.crl module.
        """
        now = int(time.time())
        if now - self.state.last_asrl_fetch < ASRL_FETCH_INTERVAL:
            return  # Not yet time
        try:
            # Import ASRL handling logic (implementation in license.crl)
            from . import crl as _crl
            # Placeholder: the actual implementation would:
            # 1. Fetch ASRL from marketplace (GET /v1/asrl, unauthenticated)
            # 2. Verify root signature (monotonic serial per ADR-0703 §2.7)
            # 3. Store in global/license/asrl.json
            # 4. Audit license.asrl_stale if > 7 days
            # NOT IMPLEMENTED: the cycle is deliberately not recorded as done,
            # so state.json never claims an ASRL fetch that did not happen.
            _log.debug("ASRL fetch not implemented (ADR-0704 §4.8) — nothing fetched")
        except Exception as exc:
            _log.warning("ASRL fetch error: %s", exc)

    def run(self) -> None:
        """Main daemon loop."""
        _log.info("refresh_daemon: starting (3h permits, 1h CRL, 1d ASRL)")
        # Initial delay: wait 30s so boot is complete before first cycle
        time.sleep(30)
        while True:
            try:
                # Acquire lock for this cycle
                fd = self._acquire_lock()
                if fd is None:
                    self._emit_lock_unavailable("lock_unavailable")
                    time.sleep(60)
                    continue
                try:
                    # Increment counter (protocol requirement)
                    self._increment_counter()
                    # Run the three independent cycles
                    self._do_permit_refresh()
                    self._do_crl_merge()
                    self._do_asrl_fetch()
                    # Save state
                    self.state.cycle_count += 1
                    self._save_state()
                finally:
                    self._release_lock(fd)
            except Exception as exc:
                _log.error("refresh_daemon cycle error: %s", exc)
            # Check again every minute
            time.sleep(60)


# Global daemon reference
_daemon_thread: Optional[RefreshWorkerThread] = None
_daemon_lock = threading.Lock()


def start_background_daemon(corvin_home: Optional[str] = None) -> None:
    """Start the refresh daemon if not already running.

    Safe to call multiple times — only one thread is ever started.
    Called from:
      - session_refresh.boot_refresh()
      - gateway app._lifespan
      - console standalone._lifespan
      - adapter.py boot

    Args:
        corvin_home: Optional override for CORVIN_HOME (defaults to env/~/.corvin)
    """
    global _daemon_thread
    with _daemon_lock:
        if _daemon_thread is not None:
            return  # Already started
        # Determine corvin_home
        if corvin_home is None:
            # CORVIN_HOME when set (the boot's own home); otherwise the SAME home
            # the validator resolves (repo .corvin → ~/.corvin). The old
            # "CORVIN_HOME or ~/.corvin" watched a different home on a repo-local
            # install (review 2026-11-27 R2-A11).
            corvin_home = os.environ.get("CORVIN_HOME", "")
            if not corvin_home:
                try:
                    from . import validator as _v
                    corvin_home = str(_v._CORVIN_HOME_SNAPSHOT or _v._corvin_home_resolved())
                except Exception:  # noqa: BLE001
                    corvin_home = str(Path.home() / ".corvin")
        corvin_home_path = Path(corvin_home)
        # Check if credential exists (only start if licensed)
        credential_file = corvin_home_path / "global" / "license.key"
        if not credential_file.exists():
            _log.debug("no credential found; refresh daemon not started")
            return
        # Start daemon
        _daemon_thread = RefreshWorkerThread(corvin_home_path)
        _daemon_thread.start()
        _log.debug("refresh_daemon: background thread started")

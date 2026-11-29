"""Daily compute-unit quota counter — ADR-0094 M2.

Tracks how many compute_run invocations have been dispatched today,
keyed by UTC date string. Enforces compute_units_per_day against the
active licence limits before each compute job.

Storage:
    <corvin_home>/global/license/compute_quota.json   (mode 0600)
Format:
    {"2026-06-06": 7, "2026-06-07": 2}

Fail contract (LIC-2):
    On a persistent I/O error (after one retry), the decision depends on the
    limit shape:
      * finite limit (free tier)   → fail CLOSED (deny) — the counter is
        load-bearing; an unwritable counter must not grant unmetered access.
      * None (unlimited tier)      → fail OPEN (allow) — no quota to enforce, so
        an operational failure must never block.
    LicenseLimitError is always re-raised (intentional limit signal).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# LIC-1 + HIGH-002 FIX: the counter is a read-modify-write. On POSIX fcntl.flock gives
# cross-process safety, but on Windows fcntl is a no-op stub (below), so the
# only defence against the dominant race — the console threadpool servicing
# concurrent POST /compute/runs in ONE process — is this module-level lock.
# It serialises every read-modify-write so N concurrent requests cannot all
# read current=0 and each write 1, blowing past a 1/day cap.
# HIGH-002 INVARIANT: This lock MUST be held for the entire duration of:
#   1. _load(path) to read current count
#   2. Fetch limit via get_limit(feature)
#   3. Check (current + 1) > limit_int
#   4. _save(path) with incremented count
# The check and increment CANNOT be split across lock boundaries (HIGH-002 TOCTOU fix).
_INCREMENT_LOCK = threading.Lock()

_IS_WINDOWS = sys.platform.startswith("win")

try:
    import msvcrt  # type: ignore
except ImportError:  # non-Windows — no msvcrt module.
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl
except ImportError:  # Windows — no fcntl module.
    # This module is reachable from adapter.py/chat_runtime.py/dispatcher.py/
    # routes/compute*.py via lazy, function-local imports with no guaranteed
    # ordering against operator/forge's or corvin_console's own _wincompat
    # shim install — a bare top-level `import fcntl` here crashed the first
    # Windows caller to reach it with ModuleNotFoundError (adversarial review
    # finding; same bug class as the 17-module Windows sweep, this file was
    # missed). The lock is single-host advisory-only and quota writes are
    # already atomic via temp-file + os.replace, so a no-op is correctness-
    # preserving within one Windows process.
    import types as _types

    fcntl = _types.ModuleType("fcntl")  # type: ignore[assignment]
    fcntl.LOCK_EX = 2  # type: ignore[attr-defined]
    fcntl.LOCK_UN = 8  # type: ignore[attr-defined]
    fcntl.flock = lambda *_a, **_k: 0  # type: ignore[attr-defined]

_log = logging.getLogger("corvin.license.compute_quota")

from .limits import FREE_TIER, LicenseLimitError  # noqa: E402  # type: ignore


# ── Internal helpers ──────────────────────────────────────────────────────────

def _quota_path(corvin_home: Path, counter_file: str = "compute_quota.json") -> Path:
    return corvin_home / "global" / "license" / counter_file


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _cutoff_date() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")


def _load(path: Path) -> dict[str, int]:
    if not path.exists():
        return {}
    try:
        mode = path.stat().st_mode & 0o777
        # Windows: NTFS has no POSIX group/other bits, so st_mode always looks
        # permissive there regardless of real ACLs — skip the check.
        if not sys.platform.startswith("win") and mode & 0o077:
            # Log a warning but still read the data — returning {} would reset
            # the counter to 0 and allow an attacker with chmod access to bypass
            # the quota by repeatedly making the file world-readable.
            _log.warning(
                "compute_quota: file mode 0o%o too permissive (expected 0600) — "
                "mode will be corrected on next write",
                mode,
            )
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _exhausted_today()
        # Q1/Q2 (ADR-0144): exclude non-finite floats (inf/nan) — int(inf) → OverflowError,
        # int(nan) → ValueError, both would be caught by the outer except and return {},
        # which silently resets the quota. Explicit finite-check prevents the bypass.
        _ok = lambda v: ((isinstance(v, int) and not isinstance(v, bool))  # noqa: E731
                         or (isinstance(v, float) and v == v and abs(v) != float("inf")))
        today = _today_utc()
        if today in raw and not _ok(raw[today]):
            # TODAY's entry present but not a finite number: exhausted
            # (fail-closed) — dropping it read as 0 used (review 2026-11-27 R2-A12).
            return _exhausted_today()
        return {k: int(v) for k, v in raw.items() if _ok(v)}
    except Exception as exc:
        # A PRESENT but unreadable/corrupt counter counts as exhausted for today
        # (fail-closed). "Starting fresh" let anyone who could corrupt the file
        # reset the daily pool (review 2026-11-27 B13). Writes are atomic
        # renames, so a concurrent writer never produces a torn read here.
        _log.warning("compute_quota: load failed (%s) — treating today as exhausted", exc)
        return _exhausted_today()


def _exhausted_today() -> dict[str, int]:
    """Counter contents that read as 'daily limit reached' for any finite limit."""
    return {_today_utc(): 2 ** 31}


def _save(path: Path, data: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data, sort_keys=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cq.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _emit_quota_exceeded(
    *,
    channel: str,
    chat_key: str,
    requested: int,
    limit: int,
    tier: str,
    feature: str = "compute_units_per_day",
) -> None:
    """Best-effort audit event; never raises."""
    try:
        # corvin_operator/license/compute_quota.py -> corvin_operator/bridges/shared
        _shared = Path(__file__).resolve().parents[1] / "bridges" / "shared"
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        from audit import audit_event  # type: ignore
        audit_event(
            "compute.quota_exceeded",
            channel=channel,
            chat_key=chat_key,
            feature=feature,
            requested_value=requested,
            limit_value=limit,
            tier=tier,
        )
    except Exception as exc:  # noqa: BLE001 — never block the quota decision
        import logging  # noqa: PLC0415
        logging.getLogger(__name__).error(
            "compute.quota_exceeded audit not written: %s", type(exc).__name__)


# ── Public API ────────────────────────────────────────────────────────────────

def get_today_count(corvin_home: Path, counter_file: str = "compute_quota.json") -> int:
    """Return how many units have been used today. Fail-open: 0 on error."""
    try:
        data = _load(_quota_path(corvin_home, counter_file))
        return int(data.get(_today_utc(), 0))
    except Exception:
        return 0


def peek_exhausted(
    corvin_home: Path,
    *,
    channel: str = "",
    chat_key: str = "",
    feature: str = "compute_units_per_day",
    counter_file: str = "compute_quota.json",
    audit: bool = True,
) -> bool:
    """True when today's ``feature`` quota is ALREADY used up. Never consumes a unit.

    A fast-fail for callers that would otherwise spend real work before the authoritative
    :func:`increment_and_check` refuses them — the A2A worker ran the L44 classification
    (~15 s and a model call) for every task of an exhausted peer, only to reject it after.
    The authoritative gate stays where it is (a request refused by L44 must burn no unit);
    this only avoids the wasted work, so it can only ever say "exhausted" when it is:
    any error, an unreadable counter, an unlimited tier or a malformed limit answers False
    and leaves the decision to the real gate. An exhausted answer is audited exactly as the
    real gate audits it (``compute.quota_exceeded``).
    """
    try:
        from .validator import get_limit, active_tier  # type: ignore

        limit = get_limit(feature)
        if limit is None:
            return False
        limit_int = int(limit)
        current = max(0, int(_load(_quota_path(corvin_home, counter_file)).get(_today_utc(), 0)))
        if current < limit_int:
            return False
        if audit:
            _emit_quota_exceeded(channel=channel, chat_key=chat_key, requested=current + 1,
                                 limit=limit_int, tier=active_tier(), feature=feature)
        return True
    except Exception:  # noqa: BLE001 — a fast-fail must never block on its own failure
        return False


def increment_and_check(
    corvin_home: Path,
    *,
    channel: str = "",
    chat_key: str = "",
    feature: str = "compute_units_per_day",
    counter_file: str = "compute_quota.json",
) -> None:
    """Atomically increment today's counter and raise LicenseLimitError if over quota.

    Fail-open on I/O errors: operational failures never block the gated action.
    Only LicenseLimitError (intentional limit violation) is re-raised.

    Args:
        corvin_home: Tenant corvin home directory.
        channel: Bridge channel name (for audit event).
        chat_key: Chat key (for audit event).
        feature: License limit key to enforce (default compute_units_per_day;
                 ADR-0150: chat/design surfaces pass chat_turns_per_day).
        counter_file: Per-feature counter filename under global/license/.

    Raises:
        LicenseLimitError: Today's ``feature`` limit is exhausted.
    """
    try:
        _do_increment_and_check(
            corvin_home, channel=channel, chat_key=chat_key,
            feature=feature, counter_file=counter_file,
        )
        return
    except LicenseLimitError:
        raise  # intentional signal — always re-raise
    except Exception as exc:
        # LIC-2: retry ONCE. A transient error (brief lock contention, a
        # momentary FS hiccup) must not nuisance-block a legitimate free-tier
        # user; but a PERSISTENT quota-write failure must NOT fall open on a
        # finite limit (read-only license dir / inode exhaustion → unmetered
        # paid compute).
        try:
            _do_increment_and_check(
                corvin_home, channel=channel, chat_key=chat_key,
                feature=feature, counter_file=counter_file,
            )
            return
        except LicenseLimitError:
            raise
        except Exception as exc2:
            exc = exc2

        # Persistent failure. Decide fail-open vs fail-closed by the limit shape:
        #   finite limit (free tier)  → fail CLOSED (deny) — the counter is
        #                               load-bearing and we cannot prove we're
        #                               under quota.
        #   None (unlimited tier)     → fail OPEN (allow) — there is no quota to
        #                               enforce, so an I/O error must not block.
        # If the limit cannot be determined, treat it as finite (deny): the
        # default free tier IS finite, so the conservative choice is to deny.
        _limit_is_finite = True
        _limit_val: Any = None
        _tier = "free"
        try:
            from .validator import get_limit as _gl, active_tier as _at  # type: ignore
            _limit_val = _gl(feature)
            _limit_is_finite = _limit_val is not None
            _tier = _at()
        except Exception:
            _limit_is_finite = True  # cannot determine → finite → deny

        # Emit audit event so operators know the quota gate is degraded.
        try:
            _repo = Path(__file__).resolve().parents[2]
            _shared = _repo / "bridges" / "shared"
            if str(_shared) not in sys.path:
                sys.path.insert(0, str(_shared))
            from audit import audit_event  # type: ignore
            # Reason CODE, not str(exc): an OSError message can embed a filesystem
            # path (PII/infra leak). The exception type is the metadata-only signal.
            audit_event("compute.quota_gate_degraded",
                        severity="WARNING",
                        details={"reason": type(exc).__name__,
                                 "decision": "deny" if _limit_is_finite else "allow"})
        except Exception:
            pass

        if _limit_is_finite:
            _log.error(
                "compute_quota: gate error (%s) on a FINITE %s limit — denying "
                "(fail-closed, LIC-2)", type(exc).__name__, feature,
            )
            raise LicenseLimitError(
                feature, requested=None, limit=_limit_val, tier=_tier,
            )
        _log.warning(
            "compute_quota: gate error (%s) on an UNLIMITED tier — allowing "
            "through (fail-open)", type(exc).__name__,
        )


def _do_increment_and_check(
    corvin_home: Path,
    *,
    channel: str,
    chat_key: str,
    feature: str = "compute_units_per_day",
    counter_file: str = "compute_quota.json",
) -> None:
    from .validator import get_limit, active_tier  # type: ignore

    today = _today_utc()
    path = _quota_path(corvin_home, counter_file)
    path.parent.mkdir(parents=True, exist_ok=True)

    def _read_modify_write() -> None:
        data = _load(path)
        current = max(0, int(data.get(today, 0)))  # A4: floor clamp — negative file value ≠ bonus
        limit = get_limit(feature)

        if limit is not None:
            try:
                limit_int = int(limit)
            except (TypeError, ValueError):
                # Malformed limit in SesT (e.g. "unlimited" string instead of
                # None or int) — fail-closed rather than allowing through.
                # Without this, the ValueError propagates to the outer
                # `except Exception` handler which fails open.
                _log.warning(
                    "compute_quota: %s limit %r is not "
                    "numeric — treating as exceeded (fail-closed).", feature, limit
                )
                raise LicenseLimitError(
                    feature,
                    requested=current + 1,
                    limit=limit,
                    tier=active_tier(),
                )

            if (current + 1) > limit_int:
                tier = active_tier()
                _emit_quota_exceeded(
                    channel=channel,
                    chat_key=chat_key,
                    requested=current + 1,
                    limit=limit_int,
                    tier=tier,
                    feature=feature,
                )
                raise LicenseLimitError(
                    feature,
                    requested=current + 1,
                    limit=limit_int,
                    tier=tier,
                )

        data[today] = current + 1
        # Prune entries older than 7 days (prevents unbounded growth)
        cutoff = _cutoff_date()
        data = {k: v for k, v in data.items() if k >= cutoff}
        _save(path, data)

    lock_path = path.parent / f".{counter_file}.lock"
    lock_path.touch()

    # LIC-1: hold the module-level lock around the ENTIRE read-modify-write so
    # concurrent threadpool requests in one process are strictly serialised —
    # this is the only thing standing between the Windows no-op fcntl stub and a
    # multi-write race that blows past the cap. On POSIX we ALSO take the
    # advisory flock for cross-process safety (unchanged); on Windows we take an
    # msvcrt.locking() range lock on the same lock file for cross-process safety.
    with _INCREMENT_LOCK:
        if _IS_WINDOWS and msvcrt is not None:
            lf = open(lock_path, "a+", encoding="utf-8")
            try:
                lf.seek(0)
                _locked = False
                try:
                    msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
                    _locked = True
                except OSError:
                    # Could not obtain the cross-process OS lock (contention
                    # timeout / already held). The in-process _INCREMENT_LOCK
                    # still guarantees single-process correctness — proceed
                    # rather than fail the metered action.
                    _log.warning("compute_quota: msvcrt lock unavailable — relying on in-process lock only")
                _read_modify_write()
            finally:
                if _locked:
                    try:
                        lf.seek(0)
                        msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                    except OSError:
                        pass
                lf.close()
        else:
            with open(lock_path, encoding="utf-8") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                try:
                    _read_modify_write()
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)


def refund_one(
    corvin_home: Path,
    *,
    feature: str = "compute_units_per_day",
    counter_file: str = "compute_quota.json",
) -> None:
    """Give back ONE unit charged by a preceding increment_and_check that did not
    result in real work (e.g. the compute worker rejected the submission before
    running anything). Decrements today's counter, floored at 0. Fail-soft: any
    error is swallowed — a failed refund must never surface to the caller (worst
    case the user simply keeps the pre-existing over-charge).

    Symmetric with _do_increment_and_check: same on-disk counter, same lock file,
    same cross-process locking, so a refund cannot race an increment on another
    thread/process into an inconsistent count.
    """
    try:
        today = _today_utc()
        path = _quota_path(corvin_home, counter_file)
        path.parent.mkdir(parents=True, exist_ok=True)

        def _read_modify_write() -> None:
            data = _load(path)
            current = max(0, int(data.get(today, 0)))
            if current <= 0:
                return  # nothing to refund
            data[today] = current - 1
            cutoff = _cutoff_date()
            data = {k: v for k, v in data.items() if k >= cutoff}
            _save(path, data)

        lock_path = path.parent / f".{counter_file}.lock"
        lock_path.touch()
        with _INCREMENT_LOCK:
            if _IS_WINDOWS and msvcrt is not None:
                lf = open(lock_path, "a+", encoding="utf-8")
                try:
                    lf.seek(0)
                    _locked = False
                    try:
                        msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
                        _locked = True
                    except OSError:
                        pass
                    _read_modify_write()
                finally:
                    if _locked:
                        try:
                            lf.seek(0)
                            msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                        except OSError:
                            pass
                    lf.close()
            else:
                with open(lock_path, encoding="utf-8") as lf:
                    fcntl.flock(lf, fcntl.LOCK_EX)
                    try:
                        _read_modify_write()
                    finally:
                        fcntl.flock(lf, fcntl.LOCK_UN)
    except Exception as exc:  # noqa: BLE001 — refund is best-effort
        _log.debug("compute_quota: refund_one failed (non-fatal): %s", exc)


__all__ = [
    "get_today_count",
    "peek_exhausted",
    "increment_and_check",
    "refund_one",
    "LicenseLimitError",
]

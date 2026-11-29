"""Monotonic Time Guard — ADR-0144 Finding MED-1

Prevents clock-rollback attacks where expired tokens become valid again.

Persists the maximum-observed system time. If the clock resets below that,
reject the token as a clock-rollback event.

**Guard Invariant:**
  1. Persist max-seen timestamp in <corvin_home>/operator/license/monotonic.timestamp
  2. On each license validation, check: if `now < prior_max`, fail-closed
  3. Update max-seen to max(prior_max, now) after successful validation
"""

import json
import logging
import os
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("corvin.license.monotonic")


def _monotonic_timestamp_path() -> Path:
    """Path to persisted maximum-seen timestamp.

    Resolved with the VALIDATOR's own home (its import-time snapshot, else
    CORVIN_HOME → repo ``.corvin`` → ``~/.corvin``). This used to read only
    CORVIN_HOME or ``~/.corvin``, so on a repo-local install the rollback
    anchor lived in a different home than the licence it guards (review
    2026-11-27 A11).
    """
    corvin_home: "Path | None" = None
    try:
        from . import validator as _v  # noqa: PLC0415 — lazy: validator imports us
        corvin_home = _v._CORVIN_HOME_SNAPSHOT or _v._corvin_home_resolved()
    except Exception:  # noqa: BLE001
        corvin_home = None
    if corvin_home is None:
        if env := os.environ.get("CORVIN_HOME"):
            corvin_home = Path(env).expanduser()
        else:
            corvin_home = Path("~/.corvin").expanduser()
    return Path(corvin_home) / "corvin_operator" / "license" / "monotonic.timestamp"


#: A clock step back smaller than this (NTP slew/step, VM resume) is not a rollback.
ROLLBACK_TOLERANCE_S = 300


def _load_prior_max() -> Optional[int]:
    """The previously-persisted max timestamp, or None if absent/unusable.

    Never raises: a malformed file (a JSON list, a missing key, a non-number)
    used to raise TypeError/AttributeError out of load_license_from_env. An
    unusable file is treated as absent and rewritten — deleting it has the
    same effect, so this is the owner-local residual of a local anchor
    (ADR-0139/0140), not a new bypass.
    """
    ts_file = _monotonic_timestamp_path()
    if not ts_file.exists():
        return None
    try:
        data = json.loads(ts_file.read_text(encoding="utf-8"))
        v = data.get("max_timestamp") if isinstance(data, dict) else None
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("max_timestamp missing or not a number")
        return int(v)
    except Exception as e:  # noqa: BLE001
        log.warning(
            "monotonic_time: failed to parse %s: %s; treating as no prior state",
            ts_file, e
        )
        return None


def _persist_max(timestamp: int) -> None:
    """Persist the new maximum timestamp (atomic, mode 0600)."""
    ts_file = _monotonic_timestamp_path()
    data = {
        "max_timestamp": int(timestamp),
        "updated_at": time.time(),  # When this guard last updated
    }
    try:
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = ts_file.with_name(f"{ts_file.name}.{os.getpid()}.tmp")  # unique per writer (R3-A8)
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, ts_file)
    except OSError as e:
        log.warning("monotonic_time: failed to persist timestamp: %s", e)


def check_clock_rollback(current_time: Optional[int] = None,
                         token_exp: Optional[float] = None) -> bool:
    """
    Check whether a clock rollback could be reviving an expired token.

    **Returns:**
      - True if the token may be judged by the current clock
      - False if the clock is behind the highest time seen (beyond
        ``ROLLBACK_TOLERANCE_S``) AND the token would already be expired at
        that highest time — i.e. the rollback is what keeps it alive

    A token whose ``exp`` lies beyond the highest time seen is valid at the
    real time too, so a clock that is merely behind (NTP step, VM resume, a
    dual-boot RTC that ran ahead earlier) no longer rejects it (review
    2026-11-27 R2-A8). Without ``token_exp`` any rollback rejects (old rule).

    **Side effect:**
      - Persists `current_time` as the new max if it is higher
    """
    current_time = current_time or int(time.time())
    prior_max = _load_prior_max()

    if prior_max is None:
        # First check — no prior state. Persist and accept.
        _persist_max(current_time)
        return True

    if current_time < prior_max - ROLLBACK_TOLERANCE_S:
        if token_exp is not None and token_exp > prior_max:
            return True  # valid at the highest time seen too: nothing is revived
        log.error(
            "monotonic_time: CLOCK ROLLBACK detected! "
            "current=%d, prior_max=%d, delta=%ds — rejecting token",
            current_time, prior_max, (prior_max - current_time)
        )
        return False

    # Clock is monotonic (within tolerance). Update max and accept.
    if current_time > prior_max:
        _persist_max(current_time)

    return True

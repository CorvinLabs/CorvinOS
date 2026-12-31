"""Persistent Child Safety policy for one tenant.

Files (``<tenant_home>/child_safety/``):
  state.json      written ONLY by the console process (atomic replace); read by the enforcing hooks
  requests.jsonl  append-only queue of blocked items; written by hooks, read by the console

Nothing here stores prompt, reply, command or file content - a request records a category/tool class and
a rule id only. The parent password is stored as a salted scrypt hash and never leaves this module.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.paths import tenant_home  # the console and the hooks put the repo root on sys.path

SCHEMA = 1
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PROFILES = ("novice", "teen_10_15", "child_6_9")
MIN_PASSWORD = 8
MAX_PASSWORD = 128
MAX_WINDOWS_PER_DAY = 6
MAX_GRANT_MINUTES = 24 * 60
MAX_LOCK_MINUTES = 7 * 24 * 60
REQUEST_TTL_S = 7 * 24 * 3600
MAX_REQUESTS_LINES = 2000

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
_LOCK = threading.Lock()


class StateError(ValueError):
    """A refused operation; the message is safe to show to the person."""


def _dir(tenant_id: str) -> Path:
    return tenant_home(tenant_id) / "child_safety"


def _state_path(tenant_id: str) -> Path:
    return _dir(tenant_id) / "state.json"


def _requests_path(tenant_id: str) -> Path:
    return _dir(tenant_id) / "requests.jsonl"


MAX_CHILDREN = 8
ACTIVE_CHILD_TTL_S = 4 * 3600
PIN_RE = re.compile(r"\d{4,8}")


def new_pin(taken: set[str]) -> str:
    for _ in range(200):
        p = f"{secrets.randbelow(10000):04d}"
        if p not in taken:
            return p
    raise StateError("could not find a free PIN")


def validate_pin(pin: str, taken: set[str]) -> str:
    pin = str(pin or "").strip()
    if not PIN_RE.fullmatch(pin):
        raise StateError("a PIN is 4 to 8 digits")
    if pin in taken:
        raise StateError("another child already uses this PIN")
    return pin


def active_child(state: dict[str, Any], now: float | None = None) -> dict[str, Any] | None:
    """The child whose PIN was entered and has not expired, else None (then the tenant-wide policy applies)."""
    now = time.time() if now is None else now
    ac = state.get("active_child")
    if not isinstance(ac, dict) or ac.get("until", 0) <= now:
        return None
    return next((c for c in state.get("children", []) if c.get("id") == ac.get("id")), None)


def view_for(state: dict[str, Any], child: dict[str, Any] | None) -> dict[str, Any]:
    """The state as ``evaluate`` should see it: a child brings its own schedule and time zone."""
    if child is None:
        return state
    return {**state, "schedule": child["schedule"], "timezone": child["timezone"]}


NOTIFY_CHANNELS = ("in_app", "email", "telegram", "discord", "whatsapp", "slack", "signal", "teams")
NOTIFY_DETAILS = ("type", "details")
INCIDENT_TTL_S = 30 * 24 * 3600
MAX_INCIDENT_LINES = 3000
REPEAT_WINDOW_S = 600
REPORT_THROTTLE_S = 300
#: categories that are always reported when the parent switched that trigger on
SERIOUS = {"self_harm": "self_harm", "self_harm_instructions": "self_harm", "grooming": "grooming"}


def default_notify() -> dict[str, Any]:
    return {"enabled": False, "contact_name": "", "channel": "in_app", "address": "", "detail": "type",
            "triggers": {"self_harm": True, "grooming": True, "repeated": True}, "repeat_threshold": 5,
            "language": "en"}


def validate_notify(raw: Any) -> dict[str, Any]:
    """Return a clean notify block or raise StateError. The address is stored, never logged or audited."""
    if not isinstance(raw, dict):
        raise StateError("notification settings must be an object")
    base = default_notify()
    out = {**base, **{k: raw[k] for k in base if k in raw}}
    out["enabled"] = bool(out["enabled"])
    if out["channel"] not in NOTIFY_CHANNELS:
        raise StateError("unknown notification channel")
    if out["language"] not in ("en", "de"):
        raise StateError("unknown language")
    if out["detail"] not in NOTIFY_DETAILS:
        raise StateError("unknown level of detail")
    name, addr = str(out["contact_name"]).strip(), str(out["address"]).strip()
    if len(name) > 60 or len(addr) > 200 or any(ord(c) < 32 for c in name + addr):
        raise StateError("contact name or address is too long or contains control characters")
    if out["channel"] != "in_app" and out["enabled"] and not addr:
        raise StateError("an address is needed for this channel")
    if out["channel"] == "email" and addr and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr):
        raise StateError("that does not look like an email address")
    trig = out["triggers"]
    if not isinstance(trig, dict):
        raise StateError("triggers must be an object")
    out["triggers"] = {k: bool(trig.get(k, base["triggers"][k])) for k in base["triggers"]}
    try:
        thr = int(out["repeat_threshold"])
    except (TypeError, ValueError):
        raise StateError("the repeat threshold must be a number") from None
    if not 2 <= thr <= 50:
        raise StateError("the repeat threshold must be between 2 and 50")
    out.update({"contact_name": name, "address": addr, "repeat_threshold": thr})
    return out


def default_state() -> dict[str, Any]:
    return {
        "version": SCHEMA, "configured": False, "enabled": False, "profile": "child_6_9",
        "timezone": "local", "schedule": {d: [] for d in DAYS},
        "lock": {"mode": "none", "until": None},
        "grants": [], "resolved": {},
        "password": None, "recovery": None,
        "failures": {"count": 0, "locked_until": 0},
        "notify": default_notify(), "children": [], "active_child": None,
        "pin_failures": {"count": 0, "locked_until": 0},
        "updated": 0,
    }


def load(tenant_id: str) -> dict[str, Any]:
    p = _state_path(tenant_id)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default_state()
    if not isinstance(data, dict) or data.get("version") != SCHEMA:
        # Unreadable policy must not silently become "no protection".
        raise StateError("the Child Safety policy file is unreadable")
    base = default_state()
    base.update(data)
    return base


def save(tenant_id: str, state: dict[str, Any]) -> None:
    d = _dir(tenant_id)
    d.mkdir(parents=True, exist_ok=True)
    state["updated"] = int(time.time())
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _state_path(tenant_id))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def mutate(tenant_id: str, fn) -> Any:
    """Read-modify-write under a process lock (the console is the only writer)."""
    with _LOCK:
        st = load(tenant_id)
        out = fn(st)
        save(tenant_id, st)
        return out


# ---- password ---------------------------------------------------------------
def _hash(secret: str, salt: bytes) -> bytes:
    return hashlib.scrypt(secret.encode("utf-8"), salt=salt, n=_SCRYPT["n"], r=_SCRYPT["r"],
                          p=_SCRYPT["p"], maxmem=64 * 1024 * 1024, dklen=32)


def make_secret(secret: str) -> dict[str, Any]:
    salt = secrets.token_bytes(16)
    return {"scheme": "scrypt", **_SCRYPT, "salt": salt.hex(), "hash": _hash(secret, salt).hex()}


def check_secret(secret: str, record: dict[str, Any] | None) -> bool:
    if not record:
        return False
    try:
        salt = bytes.fromhex(record["salt"])
        good = bytes.fromhex(record["hash"])
    except (KeyError, ValueError):
        return False
    return hmac.compare_digest(_hash(secret, salt), good)


def validate_password(pw: str) -> None:
    if not isinstance(pw, str) or len(pw) < MIN_PASSWORD:
        raise StateError(f"the password needs at least {MIN_PASSWORD} characters")
    if len(pw) > MAX_PASSWORD:
        raise StateError(f"the password may have at most {MAX_PASSWORD} characters")
    if len(set(pw)) < 4:
        raise StateError("the password is too simple")


def new_recovery_code() -> str:
    raw = secrets.token_hex(10).upper()
    return "-".join(raw[i:i + 5] for i in range(0, 20, 5))


# ---- schedule ---------------------------------------------------------------
def _minutes(hhmm: str) -> int:
    try:
        h, m = hhmm.split(":")
        h, m = int(h), int(m)
    except (ValueError, AttributeError):
        raise StateError(f"invalid time {hhmm!r}, expected HH:MM") from None
    if not (0 <= m < 60) or not (0 <= h <= 24) or (h == 24 and m != 0):
        raise StateError(f"invalid time {hhmm!r}")
    return h * 60 + m


def validate_schedule(schedule: Any) -> dict[str, list[list[str]]]:
    if not isinstance(schedule, dict):
        raise StateError("schedule must be a mapping day -> windows")
    out: dict[str, list[list[str]]] = {d: [] for d in DAYS}
    for day, windows in schedule.items():
        if day not in DAYS:
            raise StateError(f"unknown day {day!r}")
        if not isinstance(windows, list) or len(windows) > MAX_WINDOWS_PER_DAY:
            raise StateError(f"{day}: at most {MAX_WINDOWS_PER_DAY} windows")
        spans = []
        for w in windows:
            if not (isinstance(w, (list, tuple)) and len(w) == 2):
                raise StateError(f"{day}: a window is [start, end]")
            a, b = _minutes(str(w[0])), _minutes(str(w[1]))
            if a >= b:
                raise StateError(f"{day}: start must be before end ({w[0]}-{w[1]})")
            spans.append((a, b, [str(w[0]), str(w[1])]))
        spans.sort()
        for (a1, b1, _), (a2, b2, _) in zip(spans, spans[1:]):
            if a2 < b1:
                raise StateError(f"{day}: windows overlap")
        out[day] = [s[2] for s in spans]
    return out


def validate_timezone(name: str) -> str:
    if name == "local":
        return name
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
    except Exception:
        raise StateError(f"unknown time zone {name!r}") from None
    return name


def _local_now(state: dict[str, Any], now: float) -> datetime:
    tz = state.get("timezone", "local")
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    if tz == "local":
        return dt.astimezone()
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(tz))
    except Exception:
        return dt.astimezone()


# ---- access decision --------------------------------------------------------
def schedule_active(state: dict[str, Any]) -> bool:
    return any(state.get("schedule", {}).get(d) for d in DAYS)


def evaluate(state: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Decide whether the protected person may use the system right now.

    Order: protection off > temporary unlock > lock > schedule. A parent's explicit action always beats
    the schedule, in both directions.
    """
    now = time.time() if now is None else now
    if not state.get("configured") or not state.get("enabled"):
        return {"allowed": True, "reason": "protection_off"}
    lock = state.get("lock") or {}
    until = lock.get("until")
    live = until is None or until > now
    if lock.get("mode") == "unlocked" and live and until is not None:
        return {"allowed": True, "reason": "parent_unlocked", "until": until}
    if lock.get("mode") == "locked" and live:
        return {"allowed": False, "reason": "parent_locked", "until": until}
    if schedule_active(state):
        local = _local_now(state, now)
        day = DAYS[local.weekday()]
        cur = local.hour * 60 + local.minute
        for a, b in state["schedule"].get(day, []):
            if _minutes(a) <= cur < _minutes(b):
                return {"allowed": True, "reason": "in_window", "until": None}
        return {"allowed": False, "reason": "outside_window", "until": None}
    return {"allowed": True, "reason": "no_schedule"}


def active_grant(state: dict[str, Any], kind: str, target: str, now: float | None = None,
                 child: str | None = None) -> bool:
    """A release applies to the child it was made for; one without a child applies to everybody."""
    now = time.time() if now is None else now
    return any(g.get("kind") == kind and g.get("target") == target and g.get("until", 0) > now
               and g.get("child") in (None, child) for g in state.get("grants", []))


# ---- requests (hook -> parent) ------------------------------------------------
def add_request(tenant_id: str, kind: str, target: str, rule_id: str, profile: str,
                now: float | None = None, child: str | None = None) -> str | None:
    """Queue a blocked item for the parent. Deduplicated: the same (kind, target) is not queued again while
    an identical request is still pending. Returns the new request id, or None when it was a duplicate."""
    now = time.time() if now is None else now
    p = _requests_path(tenant_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        for rec in _read_requests(tenant_id, now):
            if (rec["kind"] == kind and rec["target"] == target and rec.get("child") == child
                    and not rec.get("done")):
                return None
        rid = secrets.token_hex(6)
        line = json.dumps({"id": rid, "ts": int(now), "kind": kind, "target": target,
                           "rule_id": rule_id, "profile": profile, "child": child}, ensure_ascii=False)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return rid
    except OSError:
        return None


# ---- incidents (hook -> parent), metadata only -----------------------------------------------------------
def _incidents_path(tenant_id: str) -> Path:
    return _dir(tenant_id) / "incidents.jsonl"


def add_incident(tenant_id: str, kind: str, target: str, rule_id: str, profile: str,
                 now: float | None = None, child: str | None = None) -> None:
    """Record that something was blocked (kind: prompt/tool/response; target: a category or tool class).
    Never the text. Failure to write is swallowed: it must not turn a block into an error."""
    now = time.time() if now is None else now
    p = _incidents_path(tenant_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": secrets.token_hex(6), "ts": int(now), "kind": kind, "target": target,
                                 "rule_id": rule_id, "profile": profile, "child": child}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def incident_reason(notify: dict[str, Any], incidents: list[dict[str, Any]], inc: dict[str, Any]) -> str | None:
    """Why ``inc`` is worth reporting under the parent's triggers: 'self_harm', 'grooming', 'repeated' or None."""
    cat = SERIOUS.get(inc.get("target", ""))
    if cat is not None:
        return cat if notify["triggers"][cat] else None
    if not notify["triggers"]["repeated"]:
        return None
    near = sum(1 for j in incidents if j.get("target") == inc.get("target")
               and 0 <= inc["ts"] - j.get("ts", 0) <= REPEAT_WINDOW_S)
    return "repeated" if near >= notify["repeat_threshold"] else None


def read_incidents(tenant_id: str, now: float | None = None) -> list[dict[str, Any]]:
    now = time.time() if now is None else now
    try:
        lines = _incidents_path(tenant_id).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for ln in lines[-MAX_INCIDENT_LINES:]:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("id") and now - rec.get("ts", 0) <= INCIDENT_TTL_S:
            out.append(rec)
    return out


def _read_requests(tenant_id: str, now: float) -> list[dict[str, Any]]:
    p = _requests_path(tenant_id)
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    try:
        resolved = load(tenant_id).get("resolved", {})
    except StateError:
        resolved = {}
    out = []
    for ln in lines[-MAX_REQUESTS_LINES:]:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not rec.get("id") or now - rec.get("ts", 0) > REQUEST_TTL_S:
            continue
        rec["done"] = rec["id"] in resolved
        out.append(rec)
    return out


def pending_requests(tenant_id: str, now: float | None = None) -> list[dict[str, Any]]:
    now = time.time() if now is None else now
    return [r for r in _read_requests(tenant_id, now) if not r["done"]]


def compact_requests(tenant_id: str, now: float | None = None) -> None:
    """Drop expired lines and cap the file; called by the console, never by hooks."""
    now = time.time() if now is None else now
    keep = [r for r in _read_requests(tenant_id, now)]
    keep = keep[-500:]
    p = _requests_path(tenant_id)
    if not p.exists():
        return
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps({k: v for k, v in r.items() if k != "done"}, ensure_ascii=False) + "\n"
                           for r in keep), encoding="utf-8")
    os.replace(tmp, p)


def note_blocked_once(tenant_id: str, tag: str, window_s: int = 300, now: float | None = None) -> bool:
    """True at most once per ``window_s`` for ``tag`` (keeps the audit chain from flooding while locked)."""
    now = time.time() if now is None else now
    d = _dir(tenant_id)
    marker = d / f".noted-{hashlib.sha1(tag.encode()).hexdigest()[:10]}"
    try:
        d.mkdir(parents=True, exist_ok=True)
        if marker.exists() and now - marker.stat().st_mtime < window_s:
            return False
        marker.write_text("1")
        os.utime(marker, (now, now))
        return True
    except OSError:
        return True

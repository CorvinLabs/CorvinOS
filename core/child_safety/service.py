"""Parent-facing operations. The console routes are thin wrappers around these functions.

Security model
  * One parent password per tenant (scrypt). A recovery code is shown ONCE at setup.
  * A wrong password is counted persistently; from the 5th failure the door closes with exponential back-off
    (30 s doubling, capped at 1 h) - a restart does not reset it.
  * A correct password yields a parent token held in memory only (10 min, sliding). Every parent operation
    needs the token in addition to the console session, so the protected person - who sits in the same
    console session - cannot change the policy.
  * Every change is audited (metadata only); if the audit write fails the change is not made.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from . import audit, engines, state as st
from .state import StateError

TOKEN_TTL_S = 600
FAIL_FREE = 4              # failures before the back-off starts (the 5th fails into a lockout)
BACKOFF_BASE_S = 30
BACKOFF_MAX_S = 3600
LAYER_NAME = "corvinlabs.guardian"
LAYER_SRC = Path(__file__).resolve().parent / "layer"

_tokens: dict[str, tuple[str, float]] = {}
_tok_lock = threading.Lock()


# ---- layer provisioning -----------------------------------------------------------------------
def _layer_dir(tenant_id: str) -> Path:
    from core.paths import tenant_home
    return tenant_home(tenant_id) / "extensions" / LAYER_NAME


def provision_layer(tenant_id: str, enabled: bool) -> None:
    """Install the Guardian layer files for the tenant and (un)set its enable marker."""
    dest = _layer_dir(tenant_id)
    if not LAYER_SRC.is_dir():
        raise StateError("the Guardian layer package is missing from this installation")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Always refresh from the shipped package: an installed copy must pick up hook fixes (it is shipped
    # content, never edited by the parent).
    shutil.copytree(LAYER_SRC, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "tests"))
    marker = dest / ".enabled"
    if enabled:
        marker.write_text("1", encoding="utf-8")
    elif marker.exists():
        marker.unlink()


# ---- token handling -----------------------------------------------------------------------------
def _hash_tok(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def issue_token(tenant_id: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    tok = secrets.token_urlsafe(32)
    with _tok_lock:
        for k in [k for k, (_, exp) in _tokens.items() if exp < now]:
            del _tokens[k]
        _tokens[_hash_tok(tok)] = (tenant_id, now + TOKEN_TTL_S)
    return tok


def verify_token(tenant_id: str, token: str | None, now: float | None = None) -> bool:
    if not token:
        return False
    now = time.time() if now is None else now
    key = _hash_tok(token)
    with _tok_lock:
        rec = _tokens.get(key)
        if rec is None or rec[0] != tenant_id or rec[1] < now:
            _tokens.pop(key, None)
            return False
        _tokens[key] = (tenant_id, now + TOKEN_TTL_S)  # sliding
        return True


def end_session(token: str | None) -> None:
    if token:
        with _tok_lock:
            _tokens.pop(_hash_tok(token), None)


def revoke_all(tenant_id: str) -> None:
    with _tok_lock:
        for k in [k for k, (t, _) in _tokens.items() if t == tenant_id]:
            del _tokens[k]


# ---- status ---------------------------------------------------------------------------------------
def status(tenant_id: str, now: float | None = None) -> dict[str, Any]:
    """What the protected person (and the parent UI before login) may see. No secrets, no requests."""
    now = time.time() if now is None else now
    s = st.load(tenant_id)
    fails = s["failures"]
    child = st.active_child(s, now)
    return {
        "configured": bool(s["configured"]), "enabled": bool(s["enabled"]), "profile": s["profile"],
        "timezone": s["timezone"], "schedule": s["schedule"], "lock": s["lock"],
        # what applies to the person using the system right now: the child who entered a PIN, else the tenant policy
        "access": st.evaluate(st.view_for(s, child), now),
        "has_children": bool(s["children"]),
        "active_child": ({"name": child["name"], "profile": child["profile"], "until": s["active_child"]["until"]}
                         if child else None),
        "pin_locked_s": max(0, int(s["pin_failures"].get("locked_until", 0) - now)),
        "login_locked_s": max(0, int(fails.get("locked_until", 0) - now)),
        "profiles": list(st.PROFILES), "days": list(st.DAYS),
    }


# ---- authentication --------------------------------------------------------------------------------
def _check_not_locked_out(s: dict[str, Any], now: float) -> None:
    wait = int(s["failures"].get("locked_until", 0) - now)
    if wait > 0:
        raise StateError(f"too many attempts - try again in {wait} s")


def _register_failure(tenant_id: str, now: float) -> int:
    def m(s):
        f = s["failures"]
        f["count"] = int(f.get("count", 0)) + 1
        if f["count"] > FAIL_FREE:
            wait = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (f["count"] - FAIL_FREE - 1))
            f["locked_until"] = now + wait
        return f["count"], int(f.get("locked_until", 0) - now)

    count, locked = st.mutate(tenant_id, m)
    audit.emit("childsafety.auth_failed", tenant_id=tenant_id, failures=count)
    if locked > 0:
        audit.emit("childsafety.auth_lockout", tenant_id=tenant_id, failures=count, locked_s=locked)
    return count


def _reset_failures(tenant_id: str) -> None:
    st.mutate(tenant_id, lambda s: s["failures"].update({"count": 0, "locked_until": 0}))


def authenticate(tenant_id: str, password: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    s = st.load(tenant_id)
    if not s["configured"]:
        raise StateError("Child Safety is not set up yet")
    _check_not_locked_out(s, now)
    if not st.check_secret(password or "", s["password"]):
        _register_failure(tenant_id, now)
        raise StateError("wrong password")
    _reset_failures(tenant_id)
    audit.emit("childsafety.auth_ok", tenant_id=tenant_id)
    return issue_token(tenant_id, now)


# ---- setup / password -------------------------------------------------------------------------------
def setup(tenant_id: str, password: str, profile: str) -> dict[str, str]:
    if profile not in st.PROFILES:
        raise StateError(f"unknown profile {profile!r}")
    st.validate_password(password)
    code = st.new_recovery_code()

    def m(s):
        if s["configured"]:
            raise StateError("Child Safety is already set up")
        s.update({"configured": True, "enabled": True, "profile": profile,
                  "password": st.make_secret(password), "recovery": st.make_secret(code)})

    if st.load(tenant_id)["configured"]:
        raise StateError("Child Safety is already set up")
    engines.check_can_enable(tenant_id)   # T-0002: never "on" where the hooks cannot run
    audit.emit("childsafety.setup", tenant_id=tenant_id, profile=profile)  # no audit, no change
    st.mutate(tenant_id, m)
    provision_layer(tenant_id, enabled=True)
    return {"recovery_code": code, "token": issue_token(tenant_id)}


def change_password(tenant_id: str, old: str, new: str) -> None:
    st.validate_password(new)
    s = st.load(tenant_id)
    _check_not_locked_out(s, time.time())
    if not st.check_secret(old or "", s["password"]):
        _register_failure(tenant_id, time.time())
        raise StateError("wrong password")
    audit.emit("childsafety.password_changed", tenant_id=tenant_id)
    _reset_failures(tenant_id)
    st.mutate(tenant_id, lambda x: x.update({"password": st.make_secret(new)}))
    revoke_all(tenant_id)


def recover(tenant_id: str, recovery_code: str, new_password: str) -> dict[str, str]:
    """Reset the password with the one-time recovery code; returns a fresh recovery code and a token."""
    st.validate_password(new_password)
    s = st.load(tenant_id)
    if not s["configured"]:
        raise StateError("Child Safety is not set up yet")
    _check_not_locked_out(s, time.time())
    if not st.check_secret((recovery_code or "").strip().upper(), s["recovery"]):
        _register_failure(tenant_id, time.time())
        raise StateError("wrong recovery code")
    new_code = st.new_recovery_code()
    audit.emit("childsafety.recovery_used", tenant_id=tenant_id)
    st.mutate(tenant_id, lambda x: x.update({
        "password": st.make_secret(new_password), "recovery": st.make_secret(new_code),
        "failures": {"count": 0, "locked_until": 0}}))
    revoke_all(tenant_id)
    return {"recovery_code": new_code, "token": issue_token(tenant_id)}


# ---- policy -----------------------------------------------------------------------------------------
def set_config(tenant_id: str, *, profile: str | None = None, schedule: dict | None = None,
               timezone: str | None = None, enabled: bool | None = None) -> dict[str, Any]:
    cur = st.load(tenant_id)
    if not cur["configured"]:
        raise StateError("Child Safety is not set up yet")
    new_profile = cur["profile"] if profile is None else profile
    if new_profile not in st.PROFILES:
        raise StateError(f"unknown profile {new_profile!r}")
    new_sched = cur["schedule"] if schedule is None else st.validate_schedule(schedule)
    new_tz = cur["timezone"] if timezone is None else st.validate_timezone(timezone)
    new_enabled = cur["enabled"] if enabled is None else bool(enabled)
    if new_enabled and not cur["enabled"]:
        engines.check_can_enable(tenant_id)
    count = sum(len(v) for v in new_sched.values())
    audit.emit("childsafety.config_changed", tenant_id=tenant_id, profile=new_profile,
               enabled=new_enabled, window_count=count, timezone=new_tz)
    if cur["enabled"] and not new_enabled:
        audit.emit("childsafety.disabled", tenant_id=tenant_id)
    st.mutate(tenant_id, lambda s: s.update(
        {"profile": new_profile, "schedule": new_sched, "timezone": new_tz, "enabled": new_enabled}))
    provision_layer(tenant_id, enabled=new_enabled)
    return status(tenant_id)


def set_access(tenant_id: str, action: str, minutes: int | None = None,
               now: float | None = None) -> dict[str, Any]:
    """lock: block now (until ``minutes`` pass, or until unlocked when None). unlock: allow now for
    ``minutes`` regardless of schedule. clear: back to the schedule."""
    now = time.time() if now is None else now
    if action not in ("lock", "unlock", "clear"):
        raise StateError("action must be lock, unlock or clear")
    if action == "unlock" and not minutes:
        raise StateError("an unlock needs a duration in minutes")
    if minutes is not None and not (1 <= int(minutes) <= st.MAX_LOCK_MINUTES):
        raise StateError("minutes out of range")
    until = None if minutes is None else now + int(minutes) * 60
    mode = {"lock": "locked", "unlock": "unlocked", "clear": "none"}[action]
    audit.emit("childsafety.access_set", tenant_id=tenant_id, mode=mode, minutes=int(minutes or 0))
    st.mutate(tenant_id, lambda s: s.update({"lock": {"mode": mode, "until": until}}))
    return status(tenant_id, now)


# ---- requests / grants ---------------------------------------------------------------------------------
def _child_names(s: dict[str, Any]) -> dict[str, str]:
    return {c["id"]: c["name"] for c in s.get("children", [])}


def list_requests(tenant_id: str, now: float | None = None) -> dict[str, Any]:
    s = st.load(tenant_id)
    now = time.time() if now is None else now
    reqs = st.pending_requests(tenant_id, now)
    names = _child_names(s)
    for r in reqs:
        if r.get("child"):
            r["child_name"] = names.get(r["child"], "")
    if s["notify"]["detail"] == "details":
        # Context for the release decision: how often the same thing was blocked in the last day.
        inc = st.read_incidents(tenant_id, now)
        for r in reqs:
            r["hits_24h"] = sum(1 for i in inc if i.get("target") == r["target"] and now - i.get("ts", 0) <= 86400)
    return {"requests": reqs, "grants": [g for g in s["grants"] if g.get("until", 0) > now]}


# ---- children: one PIN each, own profile and schedule ---------------------------------------------------
def _public_child(c: dict[str, Any]) -> dict[str, Any]:
    return {k: c[k] for k in ("id", "name", "profile", "schedule", "timezone")}


def list_children(tenant_id: str) -> dict[str, Any]:
    s = st.load(tenant_id)
    ac = st.active_child(s)
    return {"children": [{**_public_child(c), "active": bool(ac and ac["id"] == c["id"])} for c in s["children"]],
            "max": st.MAX_CHILDREN}


def _clean_name(name: Any) -> str:
    n = str(name or "").strip()
    if not n or len(n) > 40 or any(ord(c) < 32 for c in n):
        raise StateError("a child needs a name of 1 to 40 characters")
    return n


def add_child(tenant_id: str, name: str, profile: str, pin: str | None = None) -> dict[str, Any]:
    """Create a child. Returns the child WITH its PIN once, so the parent can hand it over."""
    cur = st.load(tenant_id)
    if not cur["configured"]:
        raise StateError("Child Safety is not set up yet")
    if len(cur["children"]) >= st.MAX_CHILDREN:
        raise StateError(f"at most {st.MAX_CHILDREN} children")
    if profile not in st.PROFILES:
        raise StateError(f"unknown profile {profile!r}")
    name = _clean_name(name)
    if any(c["name"].lower() == name.lower() for c in cur["children"]):
        raise StateError("a child with this name already exists")
    taken = {c["pin"] for c in cur["children"]}
    pin = st.validate_pin(pin, taken) if pin else st.new_pin(taken)
    child = {"id": secrets.token_hex(4), "name": name, "profile": profile, "pin": pin,
             "schedule": {d: [] for d in st.DAYS}, "timezone": "local"}
    audit.emit("childsafety.child_added", tenant_id=tenant_id, child=child["id"], profile=profile)
    st.mutate(tenant_id, lambda s: s["children"].append(child))
    return {**_public_child(child), "pin": pin}


def _find(s: dict[str, Any], child_id: str) -> dict[str, Any]:
    c = next((c for c in s["children"] if c["id"] == child_id), None)
    if c is None:
        raise StateError("no such child")
    return c


def update_child(tenant_id: str, child_id: str, *, name: str | None = None, profile: str | None = None,
                 schedule: dict | None = None, timezone: str | None = None) -> dict[str, Any]:
    cur = st.load(tenant_id)
    c = _find(cur, child_id)
    new = {"name": c["name"] if name is None else _clean_name(name),
           "profile": c["profile"] if profile is None else profile,
           "schedule": c["schedule"] if schedule is None else st.validate_schedule(schedule),
           "timezone": c["timezone"] if timezone is None else st.validate_timezone(timezone)}
    if new["profile"] not in st.PROFILES:
        raise StateError(f"unknown profile {new['profile']!r}")
    if any(o["id"] != child_id and o["name"].lower() == new["name"].lower() for o in cur["children"]):
        raise StateError("a child with this name already exists")
    audit.emit("childsafety.child_updated", tenant_id=tenant_id, child=child_id, profile=new["profile"])

    def m(s):
        _find(s, child_id).update(new)

    st.mutate(tenant_id, m)
    return list_children(tenant_id)


def remove_child(tenant_id: str, child_id: str) -> dict[str, Any]:
    _find(st.load(tenant_id), child_id)
    audit.emit("childsafety.child_removed", tenant_id=tenant_id, child=child_id)

    def m(s):
        s["children"] = [c for c in s["children"] if c["id"] != child_id]
        if (s.get("active_child") or {}).get("id") == child_id:
            s["active_child"] = None
        s["grants"] = [g for g in s["grants"] if g.get("child") != child_id]

    st.mutate(tenant_id, m)
    return list_children(tenant_id)


def reveal_pin(tenant_id: str, child_id: str) -> str:
    """Show a child's PIN to the logged-in parent (a child may forget it). Every view is audited."""
    c = _find(st.load(tenant_id), child_id)
    audit.emit("childsafety.pin_viewed", tenant_id=tenant_id, child=child_id)
    return c["pin"]


def set_pin(tenant_id: str, child_id: str, pin: str | None = None) -> str:
    cur = st.load(tenant_id)
    _find(cur, child_id)
    taken = {c["pin"] for c in cur["children"] if c["id"] != child_id}
    new = st.validate_pin(pin, taken) if pin else st.new_pin(taken)
    audit.emit("childsafety.pin_changed", tenant_id=tenant_id, child=child_id)
    st.mutate(tenant_id, lambda s: _find(s, child_id).update({"pin": new}))
    return new


def child_enter(tenant_id: str, pin: str, now: float | None = None) -> dict[str, Any]:
    """A child types their PIN: from now on their profile and schedule apply (until they leave or it expires)."""
    now = time.time() if now is None else now
    s = st.load(tenant_id)
    if not s["configured"] or not s["children"]:
        raise StateError("no children are set up")
    wait = int(s["pin_failures"].get("locked_until", 0) - now)
    if wait > 0:
        raise StateError(f"too many attempts - try again in {wait} s")
    pin = str(pin or "").strip()
    match = next((c for c in s["children"] if hmac.compare_digest(c["pin"], pin)), None)
    if match is None:
        def bad(x):
            f = x["pin_failures"]
            f["count"] = int(f.get("count", 0)) + 1
            if f["count"] > FAIL_FREE:
                f["locked_until"] = now + min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (f["count"] - FAIL_FREE - 1))
            return f["count"], max(0, int(f.get("locked_until", 0) - now))

        count, locked = st.mutate(tenant_id, bad)
        audit.emit("childsafety.pin_failed", tenant_id=tenant_id, failures=count, locked_s=locked)
        raise StateError("wrong PIN")
    audit.emit("childsafety.child_entered", tenant_id=tenant_id, child=match["id"])
    st.mutate(tenant_id, lambda x: x.update({"pin_failures": {"count": 0, "locked_until": 0},
                                              "active_child": {"id": match["id"], "until": now + st.ACTIVE_CHILD_TTL_S}}))
    return status(tenant_id, now)


def child_leave(tenant_id: str, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    ac = st.active_child(st.load(tenant_id), now)
    if ac is not None:
        audit.emit("childsafety.child_left", tenant_id=tenant_id, child=ac["id"])
    st.mutate(tenant_id, lambda x: x.update({"active_child": None}))
    return status(tenant_id, now)


# ---- notifications to a trusted person -------------------------------------------------------------------
def _delivery(n: dict[str, Any], connected: set[str] | None) -> str:
    """'in_app' (no bridge needed), 'bridge' (the channel's bridge is connected here) or 'not_connected'."""
    if n["channel"] == "in_app":
        return "in_app"
    return "bridge" if connected is not None and n["channel"] in connected else "not_connected"


def get_notify(tenant_id: str, connected: set[str] | None = None) -> dict[str, Any]:
    n = st.load(tenant_id)["notify"]
    return {**n, "delivery": _delivery(n, connected)}


def set_notify(tenant_id: str, raw: dict[str, Any], connected: set[str] | None = None) -> dict[str, Any]:
    cur = st.load(tenant_id)
    if not cur["configured"]:
        raise StateError("Child Safety is not set up yet")
    new = st.validate_notify({**cur["notify"], **raw})
    audit.emit("childsafety.notify_changed", tenant_id=tenant_id, enabled=new["enabled"],
               channel=new["channel"], detail=new["detail"])
    st.mutate(tenant_id, lambda x: x.update({"notify": new}))
    provision_layer(tenant_id, enabled=cur["enabled"])  # refresh the hooks that record incidents
    return get_notify(tenant_id, connected)


def list_incidents(tenant_id: str, now: float | None = None, limit: int = 100) -> dict[str, Any]:
    """Incidents the parent chose to be told about, trimmed to the chosen level of detail. Never text."""
    now = time.time() if now is None else now
    n = st.load(tenant_id)["notify"]
    if not n["enabled"]:
        return {"enabled": False, "incidents": []}
    inc = st.read_incidents(tenant_id, now)
    names = _child_names(st.load(tenant_id))
    out = []
    for i in inc:
        reason = st.incident_reason(n, inc, i)
        if reason is None:
            continue
        item = {"id": i["id"], "ts": i["ts"], "target": i["target"], "reason": reason,
                "child_name": names.get(i.get("child") or "", "")}
        if n["detail"] == "details":
            item.update({"kind": i.get("kind"), "rule_id": i.get("rule_id"), "profile": i.get("profile")})
        out.append(item)
    out.sort(key=lambda x: x["ts"], reverse=True)
    return {"enabled": True, "detail": n["detail"], "contact_name": n["contact_name"],
            "channel": n["channel"], "incidents": out[:limit]}


def approve_request(tenant_id: str, request_id: str, minutes: int, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    if not (1 <= int(minutes) <= st.MAX_GRANT_MINUTES):
        raise StateError("minutes out of range")
    req = next((r for r in st.pending_requests(tenant_id, now) if r["id"] == request_id), None)
    if req is None:
        raise StateError("request not found or already handled")
    if req["kind"] == "access":
        raise StateError("a schedule block is released with 'unlock', not with a grant")
    audit.emit("childsafety.grant_created", tenant_id=tenant_id, kind=req["kind"],
               target=req["target"], minutes=int(minutes))

    def m(s):
        s["grants"] = [g for g in s["grants"] if g.get("until", 0) > now][-50:]
        s["grants"].append({"id": secrets.token_hex(6), "kind": req["kind"], "target": req["target"],
                            "until": now + int(minutes) * 60, "child": req.get("child")})
        s["resolved"][request_id] = {"decision": "approved", "ts": int(now)}
        _trim_resolved(s)

    st.mutate(tenant_id, m)
    return list_requests(tenant_id, now)


def deny_request(tenant_id: str, request_id: str, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    req = next((r for r in st.pending_requests(tenant_id, now) if r["id"] == request_id), None)
    if req is None:
        raise StateError("request not found or already handled")
    audit.emit("childsafety.request_denied", tenant_id=tenant_id, kind=req["kind"], target=req["target"])

    def m(s):
        s["resolved"][request_id] = {"decision": "denied", "ts": int(now)}
        _trim_resolved(s)

    st.mutate(tenant_id, m)
    return list_requests(tenant_id, now)


def revoke_grant(tenant_id: str, grant_id: str) -> None:
    st.mutate(tenant_id, lambda s: s.update({"grants": [g for g in s["grants"] if g.get("id") != grant_id]}))


def _trim_resolved(s: dict[str, Any]) -> None:
    if len(s["resolved"]) > 500:
        keep = sorted(s["resolved"].items(), key=lambda kv: kv[1].get("ts", 0))[-300:]
        s["resolved"] = dict(keep)

"""Layer 38 — A2A invite-code pairing (Console routes).

One-step user-friendly pairing flow on top of the existing HMAC key exchange.
No JSON file copying required — share a code, paste it, done.

Flow
----
1. Issuer (A): POST /remote-trigger/pair/generate
   Returns an invite_code (base64-encoded JSON with all 4 key pairs).

2. Redeemer (B): POST /remote-trigger/pair/redeem
   Decodes invite, installs local endpoint + origin files, then calls
   A's /remote-trigger/pair/accept (server-to-server, HMAC-signed).

3. Issuer (A): POST /remote-trigger/pair/accept   (public, HMAC-gated)
   Verifies one-time accept key, installs B's origin + endpoint files,
   deletes pending invite.

Result: fully bidirectional pairing — both sides can send and receive.

Security properties
-------------------
* Four independent HMAC-SHA256 key pairs (one per direction × role).
* One-time accept_key that is deleted on first use — no replay.
* ±300 s time window on the accept call.
* Pending invites stored at mode 0600; key material never logged.
* Path-gate and L16 audit chain are NOT bypassed — file writes go through
  normal OS primitives, not through forge/skill-forge.
"""
from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import contextlib
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

# Serialize all peer-count check+write pairs to prevent TOCTOU race where two
# concurrent pairing requests both read count=0 and both pass the a2a_peers_max
# limit, resulting in 2 peers registered against a free-tier limit of 1.
_pair_lock: threading.Lock = threading.Lock()

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from ..utils import atomic_write_json
from .. import audit as console_audit
from .. import auth as session_auth
from .. import feature_flags as _ff
from ..deps import require_csrf, require_session

# ── path helpers ──────────────────────────────────────────────────────

_THIS_DIR = Path(__file__).resolve().parent
_REPO = _THIS_DIR.parents[3]

_BRIDGES_SHARED = _REPO / "corvin_operator" / "bridges" / "shared"
if str(_BRIDGES_SHARED) not in sys.path:
    sys.path.insert(0, str(_BRIDGES_SHARED))

_OPERATOR = _REPO / "corvin_operator"
if str(_OPERATOR) not in sys.path:
    sys.path.insert(0, str(_OPERATOR))

try:
    from license.validator import get_limit as _lic_get_limit  # type: ignore[import]
except ImportError:
    try:
        from license.limits import FREE_TIER as _FREE_TIER  # type: ignore[import]
    except ImportError:
        _FREE_TIER: dict = {}
    _lic_get_limit = _FREE_TIER.get  # type: ignore[assignment]

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_COWORK_DIR = _REPO / "corvin_operator" / "cowork"
_ORIGINS_DEFAULT = _COWORK_DIR / "remote_origins"
_ENDPOINTS_DEFAULT = _COWORK_DIR / "remote_endpoints"
_PENDING_DEFAULT = _COWORK_DIR / "pending_invites"


def _origins_dir() -> Path:
    env = os.environ.get("REMOTE_ORIGINS_DIR")
    return Path(env) if env else _ORIGINS_DEFAULT


def _endpoints_dir() -> Path:
    env = os.environ.get("REMOTE_ENDPOINTS_DIR")
    return Path(env) if env else _ENDPOINTS_DEFAULT


def _pending_dir() -> Path:
    env = os.environ.get("REMOTE_PENDING_DIR")
    return Path(env) if env else _PENDING_DEFAULT


_PENDING_FRIENDSHIPS_DEFAULT = _COWORK_DIR / "remote_pending_friendships"


def _pending_friendships_dir() -> Path:
    """Issuer-side bookkeeping for the reciprocal friendship handshake — see
    a2a_friendship.save_pending_friendship / process_friendship_ack_request.
    Deliberately a SEPARATE directory from _pending_dir() (pending_invites,
    the older 3-step invite-code flow) — different record shape, different
    protocol."""
    env = os.environ.get("REMOTE_PENDING_FRIENDSHIPS_DIR")
    return Path(env) if env else _PENDING_FRIENDSHIPS_DEFAULT


# A connection id (friendship ``kid``, CLI-invite ``oid``) arrives inside a
# peer-authored token and becomes a FILE NAME below. Never compose such a path
# by hand: this refuses anything that is not a single, plain path component
# and re-checks that the result really sits directly inside ``directory``
# (2026-09-25, finding 1 — a token kid of ``../../x`` wrote outside the
# config directories).
_CONN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _is_valid_conn_id(conn_id: object) -> bool:
    return (isinstance(conn_id, str) and _CONN_ID_RE.fullmatch(conn_id) is not None
            and ".." not in conn_id)


def _conn_path(directory: Path, conn_id: str) -> Path:
    if not _is_valid_conn_id(conn_id):
        raise HTTPException(status_code=400, detail="invalid connection id")
    path = directory / f"{conn_id}.json"
    try:
        if path.resolve().parent != directory.resolve():
            raise HTTPException(status_code=400, detail="invalid connection id")
    except OSError as exc:
        raise HTTPException(status_code=400, detail="invalid connection id") from exc
    return path


def _conn_wake(kid: str | None = None) -> None:
    """Nudge the A2A connectivity manager (relay re-registration + an
    immediate upkeep pass for ``kid``). No-op when it is not running."""
    try:
        import a2a_connectivity as _conn  # type: ignore[import-not-found]
        _conn.wake(kid)
    except Exception:  # noqa: BLE001 — a nudge must never fail a request
        pass


def _conn_presence(cfgs: list[dict[str, Any]], now: float) -> dict[str, Any]:
    import a2a_connectivity as _conn  # type: ignore[import-not-found]  # noqa: PLC0415
    return _conn.presence(cfgs, now)


def _host_tenant(rec: session_auth.SessionRecord) -> str:
    """A2A is host-scoped (one identity, one key set per instance): chat
    turns stage token requests in the HOST tenant's directory
    (mcp_server uses CORVIN_TENANT_ID). A session of another tenant must
    neither see nor confirm them — same rule as a2a_feed._a2a_tenant."""
    host = (os.environ.get("CORVIN_TENANT_ID") or "_default").strip() or "_default"
    if rec.tenant_id != host:
        raise HTTPException(status_code=403, detail=f"A2A on this instance belongs to tenant {host!r}")
    return host


def _require_host_session(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> None:
    """Route dependency of every mutating A2A pairing/endpoint/origin route: those files are
    host-scoped, so a session of another tenant is refused (403) before the handler runs —
    the same rule the feed routes apply. The handler's own CSRF check is unchanged."""
    _host_tenant(rec)


def _staged_ttl_ok(value: Any) -> bool:
    import math  # noqa: PLC0415
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _advertised_port() -> int:
    try:
        import a2a_connectivity as _conn  # type: ignore[import-not-found]
        mgr = _conn.get_manager()
        if mgr is not None:
            return mgr.advertised_port()
        import a2a_ingress as _ing  # type: ignore[import-not-found]
        return _ing.load_config().port
    except Exception:  # noqa: BLE001
        return 8765


# ── Busy advisory lock → 503 ──────────────────────────────────────────

def _refuse_lock_busy(
    rec: session_auth.SessionRecord, action: str, target_kind: str, target_id: str
) -> HTTPException:
    """Turn a busy A2A registry / friendship-config lock into an audited 503.

    ``a2a_invite_registry._save`` and ``a2a_friendship.config_file_lock`` used
    to take an UNBOUNDED ``flock(LOCK_EX)``, so a wedged holder hung these
    console requests forever. Both are bounded now and raise a
    ``TimeoutError`` subclass at the deadline. 503 (not 500) because nothing
    was written and a retry is the correct client behaviour — same mapping as
    ``routes/workflows.py`` and ``infinite_session_api``. Content-free record:
    action + id only, never a token or a peer URL.
    """
    try:
        console_audit.action_failed(
            tenant_id=rec.tenant_id,
            sid_fingerprint=rec.sid_fingerprint,
            action=action,
            target_kind=target_kind,
            target_id=target_id,
            reason="lock_busy",
        )
    except Exception:  # noqa: BLE001 - the refusal must not depend on the audit sink
        pass
    return HTTPException(status_code=503, detail="lock_busy")


# ── crypto helpers ────────────────────────────────────────────────────

def _gen_key() -> str:
    return secrets.token_hex(32)


def _write_secure(path: Path, data: dict) -> None:
    atomic_write_json(path, data)


def _sign(key_hex: str, payload: str) -> str:
    key = bytes.fromhex(key_hex)
    return _hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def _verify(key_hex: str, payload: str, sig: str) -> bool:
    return _hmac.compare_digest(_sign(key_hex, payload), sig)


router = APIRouter()


@contextlib.contextmanager
def _pair_write_lock():
    """``_pair_lock`` (threads) + the cross-PROCESS config lock the issuer-side
    ack path uses for the same count-then-write (2026-09-25, round 2): with
    only the thread lock, a console import and a peer's ack could both count
    0 peers and both write, exceeding ``a2a_peers_max``. The bodies under this
    lock only write files — never call a helper that takes config_file_lock
    itself (flock on a second descriptor would block this same process)."""
    with _pair_lock:
        try:
            with _ft.config_file_lock(_origins_dir(), _endpoints_dir()):
                yield
        except _ft.FriendshipLockBusy:
            raise HTTPException(status_code=503, detail="lock_busy") from None


_NETWORK_DENIED_MSG = (
    "A2A is member-only on this install: pairing, pings and messages need a member seat. "
    "Until one is active, no token can be created or imported and nothing is sent."
)


def a2a_network_status(*, fresh: bool = False) -> dict[str, Any]:
    """``{"allowed": bool, "reason": str | None, "detail": str | None}`` — the ``a2a.network``
    verdict (member-only, gate 28ad07b54) as every console read reports it.

    READS reuse the gate's remembered verdict (``a2a_license_gate.network_status``, 30 s); a WRITE
    (``friendship/create``, ``friendship/import``, ``POST /a2a/feed/send``) passes ``fresh=True`` and
    asks the gate itself — a refused decision, not a status badge.

    Measured on two fresh (Free) installs, 2026-10-21: the import answered ``ok: true`` /
    ``UNREACHABLE``, the dialog said *peer can't reach you back — set your own A2A URL*, every
    ping wrote a deny record to the chain — and nothing said "member seat". Fail-closed like
    the gate itself: an unavailable checker reads as not allowed.
    """
    # A status read, not an enforcement point: the gate remembers the verdict for a short window
    # (``a2a_license_gate.STATUS_CACHE_TTL_S``) so the console's polls do not write a deny record
    # to the chain every 4 s on a Free install (round 2, 2026-10-21). Sends still re-check.
    try:
        import a2a_license_gate as _gate  # type: ignore[import-not-found]  # noqa: PLC0415
        if fresh:
            try:
                _gate.require_a2a_network(entry_point="console.a2a_pair")
                verdict: dict[str, Any] = {"allowed": True, "reason": None}
            except _gate.A2ANetworkDenied as exc:
                verdict = {"allowed": False, "reason": "licence_check_unavailable"
                           if "unavailable" in str(exc) else "member_seat_required"}
        else:
            verdict = _gate.network_status(entry_point="console.a2a_pair")
    except Exception:  # noqa: BLE001 — any failure is a refusal, never a pass
        verdict = {"allowed": False, "reason": "licence_check_unavailable"}
    if not verdict.get("allowed"):
        return {"allowed": False, "reason": str(verdict.get("reason") or "member_seat_required"),
                "detail": _NETWORK_DENIED_MSG}
    return {"allowed": True, "reason": None, "detail": None}


def _require_a2a_network_for_pairing() -> None:
    """402 before any pairing file is written on an install that cannot use the network.

    Same shape as the ``a2a_peers_max`` refusal below, so the console shows one kind of
    licence message. A pairing started here could never become ACTIVE (the receiver answers
    neither the ack nor a ping — CHANGELOG 2026-10-21) and would only fill the chain with
    deny records at every backoff step.
    """
    status = a2a_network_status(fresh=True)
    if status["allowed"]:
        return
    raise HTTPException(status_code=402, detail={
        "error": "license_limit", "feature": "a2a.network", "reason": status["reason"],
        "msg": status["detail"], "upgrade_url": "https://corvin-labs.com/pricing",
    })


def _peer_revoked(origin_path: Path) -> bool:
    """True when the PEER ended this pairing (its signed revoke notice stamped
    ``_peer_revoked_at`` — a2a_friendship._process_revoke_notice). Such a record can
    never carry a task again, so it holds no licence seat: until 2026-10-21 it did, and a
    Free install whose only peer re-issued a token answered 402 "at most 1 peer" to the
    re-pair while showing the dead one as merely UNREACHABLE."""
    try:
        return bool(json.loads(origin_path.read_text("utf-8")).get("_peer_revoked_at"))
    except Exception:  # noqa: BLE001 — unreadable: count it (fail-closed for the limit)
        return False


def _check_a2a_peers_max(excluding: str | None = None) -> None:
    """Raise HTTP 402 if a2a_peers_max licence limit is reached.

    MUST be called while holding _pair_lock to prevent TOCTOU races where two
    concurrent requests both read the same count and both pass before either
    writes an origin file. All callsites use ``with _pair_lock:`` covering both
    this check and the subsequent _write_secure() calls.

    ``excluding`` — the id whose origin file is about to be OVERWRITTEN: a
    re-import of a connection that already exists does not add a peer, so it
    must not be counted against its own admission (2026-09-25, finding 9).
    """
    _a2a_max = _lic_get_limit("a2a_peers_max")
    if _a2a_max is None:
        return  # unlimited (enterprise tier or licence not loaded)
    # Guard against malformed SesT tokens that encode integer limits as JSON bool
    # (e.g. a2a_peers_max: true). Treat bool True as limit=1, False as disabled.
    if isinstance(_a2a_max, bool):
        if not _a2a_max:
            raise HTTPException(status_code=402, detail={
                "error": "license_limit", "feature": "a2a_peers_max",
                "msg": "A2A pairing not available on this licence tier.",
                "upgrade_url": "https://corvin-labs.com/pricing",
            })
        _a2a_max = 1
    _existing = sum(
        1 for p in _origins_dir().glob("*.json")
        if (excluding is None or p.stem != excluding) and not _peer_revoked(p)
    ) if _origins_dir().exists() else 0
    if _existing >= _a2a_max:
        raise HTTPException(
            status_code=402,
            detail={
                "error": "license_limit",
                "feature": "a2a_peers_max",
                "existing": _existing,
                "msg": (
                    f"Free tier allows at most {_a2a_max} A2A peer(s) "
                    f"({_existing} registered). "
                    "Upgrade to Member plan for more peers."
                ),
                "upgrade_url": "https://corvin-labs.com/pricing",
            },
        )


# ── GET /remote-trigger/pair/my-info ──────────────────────────────────

@router.get("/remote-trigger/pair/my-info")
def pair_my_info(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """Return this instance's identity for display in the Pair UI."""
    meta: dict[str, Any] = {"instance_id": "", "label": ""}
    try:
        from instance_identity import instance_id_metadata  # type: ignore[import]
        meta = instance_id_metadata()
    except Exception:
        pass
    return {
        "instance_id": meta.get("instance_id", ""),
        "label": meta.get("label", ""),
        "tenant_id": rec.tenant_id,
    }


# ── POST /remote-trigger/pair/generate ────────────────────────────────

class GenerateRequest(BaseModel):
    label: str = Field(default="", max_length=64)
    url: str = Field(..., description="A2A receive URL of this instance")
    console_url: str = Field(..., description="Console base URL of this instance")
    peer_origin_id: str = Field(
        ...,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$",
        description="ID the peer should use for this instance",
    )
    max_ttl_s: int = Field(default=300, ge=10, le=3600)
    ttl_minutes: int = Field(default=60, ge=5, le=2880)


@router.post("/remote-trigger/pair/generate", dependencies=[Depends(_require_host_session)])
def pair_generate(
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    body: GenerateRequest,
) -> dict[str, Any]:
    """Generate a one-time bidirectional invite code."""
    _require_a2a_network_for_pairing()
    instance_id = ""
    try:
        from instance_identity import get_instance_id  # type: ignore[import]
        instance_id = get_instance_id()
    except Exception:
        pass

    accept_id = str(uuid.uuid4())
    expires_at = time.time() + body.ttl_minutes * 60

    # Four independent keys — one per direction × role.
    r2i_hmac = _gen_key()  # redeemer signs task envelopes → issuer verifies
    r2i_recv = _gen_key()  # issuer signs response envelopes → redeemer verifies
    i2r_hmac = _gen_key()  # issuer signs task envelopes → redeemer verifies
    i2r_recv = _gen_key()  # redeemer signs response envelopes → issuer verifies
    accept_key = _gen_key()  # one-time handshake key

    accept_url = (
        body.console_url.rstrip("/") + "/v1/console/remote-trigger/pair/accept"
    )

    invite: dict[str, Any] = {
        "v": 1,
        "accept_id": accept_id,
        "accept_url": accept_url,
        "issuer_instance_id": instance_id,
        "issuer_url": body.url,
        "issuer_label": body.label or "Corvin",
        "origin_id": body.peer_origin_id,
        "max_ttl_s": body.max_ttl_s,
        "r2i_hmac_key": r2i_hmac,
        "r2i_recv_key": r2i_recv,
        "i2r_hmac_key": i2r_hmac,
        "i2r_recv_key": i2r_recv,
        "accept_key": accept_key,
        "expires_at": expires_at,
    }

    # Persist pending invite (one-time; deleted on accept).
    _write_secure(_pending_dir() / f"{accept_id}.json", invite)

    # Record it in the SAME InviteRegistry the "Pending invites" list and the
    # revoke endpoint read. Until now only the CLI-token flow registered, so every
    # UI-generated code was invisible and unrevokable. accept_id is the ikey.
    import a2a_invite_registry as _reg  # type: ignore[import-not-found]
    try:
        _reg.InviteRegistry().create(_reg.InviteEntry(
            ikey=accept_id,
            oid=body.peer_origin_id,
            lbl=body.label or "",
            iat=time.time(),
            exp=expires_at,
            su=True,
        ))
    except _reg.InviteLockBusy:
        # Never hand out a code the registry cannot list or revoke.
        (_pending_dir() / f"{accept_id}.json").unlink(missing_ok=True)
        raise _refuse_lock_busy(rec, "a2a.pair.generate", "a2a_invite", accept_id) from None

    invite_code = base64.urlsafe_b64encode(
        json.dumps(invite).encode()
    ).decode()

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.pair.generate",
        target_kind="a2a_invite",
        target_id=accept_id,
    )
    return {
        "invite_code": invite_code,
        "accept_id": accept_id,
        "expires_at": expires_at,
        "accept_url": accept_url,
    }


# ── POST /remote-trigger/pair/redeem ──────────────────────────────────

class RedeemRequest(BaseModel):
    invite_code: str
    our_url: str = Field(..., description="Our A2A receive URL")
    our_console_url: str = Field(..., description="Our console base URL")
    our_label: str = Field(default="", max_length=64)
    our_origin_id: str = Field(
        ...,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$",
        description="ID we use for ourselves (issuer will store this)",
    )
    spawn_worker: bool = Field(default=False)


@router.post("/remote-trigger/pair/redeem", dependencies=[Depends(_require_host_session)])
async def pair_redeem(
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    body: RedeemRequest,
) -> dict[str, Any]:
    """Redeem an invite code: install local files and notify the issuer.

    State-mutating (registers a remote origin/endpoint), so it is
    CSRF-gated like every other console mutation — the SPA already
    attaches ``X-CSRF-Token`` on this call.
    """
    # Off the event loop: the class-N check may fetch the revocation list
    # (review 2026-11-27 R2-B5). HTTPException propagates unchanged.
    import asyncio as _asyncio  # noqa: PLC0415
    await _asyncio.to_thread(_require_a2a_network_for_pairing)

    # Decode invite
    try:
        raw = base64.urlsafe_b64decode(body.invite_code.strip().encode())
        invite = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid invite code — could not decode")

    if invite.get("v") != 1:
        raise HTTPException(status_code=422, detail="Unsupported invite version")

    if time.time() > invite.get("expires_at", 0):
        raise HTTPException(status_code=422, detail="Invite code has expired")

    try:
        accept_id: str = invite["accept_id"]
        accept_url: str = invite["accept_url"]
        issuer_url: str = invite["issuer_url"]
        issuer_instance_id: str = invite["issuer_instance_id"]
        issuer_label: str = invite.get("issuer_label", "Corvin")
        origin_id_for_issuer: str = invite["origin_id"]
    except KeyError as _ke:
        raise HTTPException(status_code=422, detail=f"Malformed invite: missing field {_ke}") from _ke
    if not re.fullmatch(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$", origin_id_for_issuer):
        raise HTTPException(status_code=422, detail="Malformed invite: invalid origin_id")
    try:
        r2i_hmac: str = invite["r2i_hmac_key"]
        r2i_recv: str = invite["r2i_recv_key"]
        i2r_hmac: str = invite["i2r_hmac_key"]
    except KeyError as _ke:
        raise HTTPException(status_code=422, detail=f"Malformed invite: missing field {_ke}") from _ke
    i2r_recv: str = invite["i2r_recv_key"]
    accept_key: str = invite["accept_key"]
    max_ttl_s: int = int(invite.get("max_ttl_s", 300))

    # Round 8: the invite names both URLs — the console POSTs to one and
    # stores the other — so both pass the same host gate as friendship
    # imports BEFORE any request or write.
    for _name, _raw in (("accept_url", accept_url), ("issuer_url", issuer_url)):
        _base = str(_raw or "").strip().rstrip("/")
        if _name == "issuer_url" and _base.endswith("/v1/a2a/receive"):
            _base = _base[: -len("/v1/a2a/receive")]
        _rej = _ft._ack_url_rejection_reason(_base) if _base else "empty_url"
        if _rej is not None:
            raise HTTPException(status_code=400, detail=f"invite {_name} rejected ({_rej})")

    our_instance_id = ""
    try:
        from instance_identity import get_instance_id  # type: ignore[import]
        our_instance_id = get_instance_id()
    except Exception:
        our_instance_id = str(uuid.uuid4())

    # ADR-0094: enforce a2a_peers_max before creating any pairing files.
    # Lock held across check+write to prevent TOCTOU (two concurrent redeems
    # both reading count=0 before either writes an origin file).
    with _pair_write_lock():
        # Round 8: the invite chooses this id. An existing connection is never
        # overwritten — nor deleted by the rollback below — so an invite cannot
        # take over or wipe another peer's pairing.
        if (_conn_path(_endpoints_dir(), origin_id_for_issuer).exists()
                or _conn_path(_origins_dir(), origin_id_for_issuer).exists()):
            raise HTTPException(status_code=409, detail="connection id already in use")
        _check_a2a_peers_max()

        # 1. Install endpoint file (we → issuer)
        ep_file = _endpoints_dir() / f"{origin_id_for_issuer}.json"
        _write_secure(ep_file, {
            "endpoint_id": origin_id_for_issuer,
            "url": issuer_url,
            "hmac_key": r2i_hmac,
            "recv_key": r2i_recv,
            "instance_id": issuer_instance_id,
            "enabled": True,
            "default_ttl_s": min(60, max_ttl_s),
            "label": issuer_label,
            "our_origin_id": body.our_origin_id,
        })

        # 2. Install origin file (issuer → we)
        orig_file = _origins_dir() / f"{origin_id_for_issuer}.json"
        _write_secure(orig_file, {
            "origin_id": origin_id_for_issuer,
            "hmac_key": i2r_hmac,
            "recv_key": i2r_recv,
            "enabled": True,
            "max_ttl_s": max_ttl_s,
            "allowed_personas": ["assistant"],
            "spawn_worker": body.spawn_worker,
        })

    # 3. Server-to-server: notify issuer with our connection info
    nonce = secrets.token_hex(16)
    ts = time.time()
    accept_payload: dict[str, Any] = {
        "accept_id": accept_id,
        "ts": ts,
        "nonce": nonce,
        "redeemer_instance_id": our_instance_id,
        "redeemer_url": body.our_url,
        "redeemer_label": body.our_label or "Corvin",
        "origin_id_for_us": body.our_origin_id,
    }
    payload_str = json.dumps(accept_payload, sort_keys=True)
    accept_payload["signature"] = _sign(accept_key, payload_str)

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(accept_url, json=accept_payload)
        if resp.status_code != 200:
            ep_file.unlink(missing_ok=True)
            orig_file.unlink(missing_ok=True)
            raise HTTPException(
                status_code=502,
                detail=f"Issuer rejected the pairing request (HTTP {resp.status_code}). "
                       f"Check that the console URL is reachable and the invite hasn't been used already.",
            )
    except HTTPException:
        raise
    except Exception as exc:
        ep_file.unlink(missing_ok=True)
        orig_file.unlink(missing_ok=True)
        raise HTTPException(
            status_code=502,
            detail="could not reach issuer",
        )

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.pair.redeem",
        target_kind="a2a_origin",
        target_id=origin_id_for_issuer,
    )
    return {
        "ok": True,
        "paired_with": origin_id_for_issuer,
        "issuer_label": issuer_label,
        "issuer_instance_id": issuer_instance_id,
        "our_origin_id": body.our_origin_id,
        "bidirectional": True,
    }


# ── POST /remote-trigger/pair/accept  (public, HMAC-gated) ───────────

class AcceptRequest(BaseModel):
    accept_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
    ts: float
    nonce: str
    redeemer_instance_id: str
    redeemer_url: str
    redeemer_label: str
    origin_id_for_us: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
    signature: str


@router.post("/remote-trigger/pair/accept")
def pair_accept(body: AcceptRequest) -> dict[str, Any]:
    """Server-to-server: redeemer calls this so the issuer installs pairing files.

    No session cookie required — authentication is via the one-time accept_key
    embedded in the pending invite.
    """
    _require_a2a_network_for_pairing()
    pending_file = _pending_dir() / f"{body.accept_id}.json"
    processed_file = _pending_dir() / f"{body.accept_id}.used"
    # Verify FIRST, claim SECOND. The invite used to be claimed (renamed) before the signature
    # was checked and restored afterwards; a flood of bad-signature calls then kept it in the
    # claimed state most of the time and the legitimate redeemer got 404 (measured 189 of 200
    # attempts, review 2026-10-21). Reading the pending file never consumes it; the rename
    # below is still the one-time-use point, so two VALID concurrent accepts resolve to one.
    try:
        invite = json.loads(pending_file.read_text("utf-8"))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Unknown or already-used invite")
    except Exception:
        raise HTTPException(status_code=500, detail="Could not read pending invite")

    if time.time() > invite.get("expires_at", 0):
        pending_file.unlink(missing_ok=True)
        raise HTTPException(status_code=410, detail="Invite expired")

    # A revoked invite must not be redeemable (revoke also removes the pending
    # file; this covers a revoke that raced a read).
    import a2a_invite_registry as _reg  # type: ignore[import-not-found]
    _entry = _reg.InviteRegistry().get(body.accept_id)
    if _entry is not None and _entry.get("revoked"):
        pending_file.unlink(missing_ok=True)
        raise HTTPException(status_code=410, detail="Invite revoked")

    accept_key: str = invite["accept_key"]
    check_payload: dict[str, Any] = {
        "accept_id": body.accept_id,
        "ts": body.ts,
        "nonce": body.nonce,
        "redeemer_instance_id": body.redeemer_instance_id,
        "redeemer_url": body.redeemer_url,
        "redeemer_label": body.redeemer_label,
        "origin_id_for_us": body.origin_id_for_us,
    }
    # A failed signature/timestamp check must NOT burn the invite: any unauthenticated
    # caller who learns the (uuid4) accept_id could otherwise break the legitimate
    # redeemer's pairing. Nothing has been claimed yet, so a bad caller changes nothing
    # and learns nothing (the secret accept_key never leaves the file).
    if not _verify(accept_key, json.dumps(check_payload, sort_keys=True), body.signature):
        raise HTTPException(status_code=403, detail="Invalid signature")

    if abs(time.time() - body.ts) > 300:
        raise HTTPException(status_code=422, detail="Timestamp out of ±300 s window")

    # The claim: exactly one valid accept wins the rename.
    try:
        os.rename(pending_file, processed_file)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Unknown or already-used invite")

    try:
        r2i_hmac: str = invite["r2i_hmac_key"]
        r2i_recv: str = invite["r2i_recv_key"]
        i2r_hmac: str = invite["i2r_hmac_key"]
        i2r_recv: str = invite["i2r_recv_key"]
    except KeyError as _ke:
        raise HTTPException(status_code=422, detail=f"Malformed invite: missing field {_ke}") from _ke
    max_ttl_s: int = int(invite.get("max_ttl_s", 300))
    redeemer_id = body.origin_id_for_us
    # Round 7: the redeemer chooses this id and the URL. The id is a filename
    # (validated), the URL is contacted later (same host gate as friendship
    # imports), and an EXISTING connection is never overwritten — an invite
    # holder must not be able to take over another peer's pairing.
    origin_file = _conn_path(_origins_dir(), redeemer_id)
    endpoint_file = _conn_path(_endpoints_dir(), redeemer_id)
    _base = str(body.redeemer_url or "").strip().rstrip("/")
    if _base.endswith("/v1/a2a/receive"):
        _base = _base[: -len("/v1/a2a/receive")]
    def _unconsume() -> None:
        # Round 8: a correctable 400/409 must not burn the invite (and must not
        # leave a ``.used`` file holding every pairing key on disk).
        try:
            os.rename(processed_file, pending_file)
        except OSError:
            processed_file.unlink(missing_ok=True)

    _url_rej = _ft._ack_url_rejection_reason(_base) if _base else "empty_url"
    if _url_rej is not None:
        _unconsume()
        raise HTTPException(status_code=400, detail=f"redeemer url rejected ({_url_rej})")

    # ADR-0094: issuer also enforces a2a_peers_max when installing its own
    # pairing files for the redeemer (redeemer already checked its own limit
    # in pair_redeem; this protects the issuer's peer count independently).
    # Lock held across check+write to prevent concurrent accept races.
    with _pair_write_lock():
        if origin_file.exists() or endpoint_file.exists():
            _unconsume()
            raise HTTPException(status_code=409, detail="connection id already in use")
        try:
            _check_a2a_peers_max()
        except HTTPException:
            processed_file.unlink(missing_ok=True)  # no key material left behind
            raise

        # Install origin file (redeemer → us)
        _write_secure(_origins_dir() / f"{redeemer_id}.json", {
            "origin_id": redeemer_id,
            "hmac_key": r2i_hmac,
            "recv_key": r2i_recv,
            "enabled": True,
            "max_ttl_s": max_ttl_s,
            "allowed_personas": ["assistant"],
            "spawn_worker": False,
        })

        # Install endpoint file (us → redeemer)
        _write_secure(_endpoints_dir() / f"{redeemer_id}.json", {
            "endpoint_id": redeemer_id,
            "url": body.redeemer_url,
            "hmac_key": i2r_hmac,
            "recv_key": i2r_recv,
            "instance_id": body.redeemer_instance_id,
            "enabled": True,
            "default_ttl_s": min(60, max_ttl_s),
            "label": body.redeemer_label,
        })

    # Delete processed invite — one-time use enforced.
    processed_file.unlink(missing_ok=True)
    try:
        _reg.InviteRegistry().claim(body.accept_id)  # list shows "accepted"
    except Exception:  # noqa: BLE001 — bookkeeping must not undo a completed pairing
        _log.warning("a2a invite registry: could not mark %s accepted", body.accept_id[:8])

    console_audit.action_performed(
        tenant_id="_default",
        sid_fingerprint="system",
        action="a2a.pair.accepted",
        target_kind="a2a_origin",
        target_id=redeemer_id,
    )
    return {"ok": True, "paired_with": redeemer_id}


# ── CLI-Token flow (ADR-0063) ─────────────────────────────────────────────
# These routes expose the simpler self-contained token format from ADR-0063.
# No server-to-server callback required — the token carries everything.


class CLIInviteRequest(BaseModel):
    url: str = Field(..., description="This instance's A2A base URL")
    origin_id: str = Field(
        ...,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$",
        description="origin_id the peer should register for this instance",
    )
    label: str = Field(default="", max_length=64)
    scope: str = Field(default="assistant", description="comma-separated personas")
    ttl_hours: float = Field(default=168.0, ge=0.1, le=8760, description="token validity in hours")
    single_use: bool = Field(default=False)
    spawn_worker: bool = Field(default=False)
    max_call_ttl_s: int = Field(default=300, ge=10, le=3600)


class CLIInviteResponse(BaseModel):
    token: str
    ikey: str
    oid: str
    exp: float | None


@router.post("/remote-trigger/pair/cli-invite", dependencies=[Depends(_require_host_session)])
def generate_cli_invite(
    body: CLIInviteRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    _csrf: Annotated[None, Depends(require_csrf)],
) -> CLIInviteResponse:
    """Generate an ADR-0063 CLI-style invite token."""
    _require_a2a_network_for_pairing()
    import a2a_invite as _inv  # type: ignore[import-not-found]
    import a2a_invite_registry as _reg  # type: ignore[import-not-found]
    from instance_identity import get_instance_id  # type: ignore[import-not-found]

    personas = [p.strip() for p in body.scope.split(",") if p.strip()] or ["assistant"]
    try:
        token, token_str = _inv.generate_invite(
            iid=get_instance_id(),
            origin_id=body.origin_id,
            url=body.url,
            allowed_personas=personas,
            max_ttl_s=body.max_call_ttl_s,
            ttl_seconds=body.ttl_hours * 3600,
            single_use=body.single_use,
            label=body.label or None,
            spawn_worker=body.spawn_worker,
        )
    except _inv.InviteError as exc:
        raise HTTPException(status_code=400, detail="invalid request") from exc

    registry = _reg.InviteRegistry()
    try:
        registry.create(_reg.InviteEntry(
            ikey=token.ikey,
            oid=token.oid,
            lbl=token.lbl or "",
            iat=token.iat,
            exp=token.exp,
            su=token.su,
        ))
    except _reg.InviteLockBusy:
        # The token was minted but never recorded — refuse, so the operator is
        # never handed a token the registry cannot revoke or single-use.
        raise _refuse_lock_busy(rec, "a2a.invite.created", "a2a_invite", token.ikey) from None
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.invite.created",
        target_kind="a2a_invite",
        target_id=token.ikey,
    )
    return CLIInviteResponse(token=token_str, ikey=token.ikey, oid=token.oid, exp=token.exp)


class CLIAcceptRequest(BaseModel):
    token: str = Field(..., description="ADR-0063 invite token string")
    overwrite: bool = Field(default=False)


class CLIAcceptResponse(BaseModel):
    ok: bool
    oid: str
    url: str
    personas: list[str]
    spawn_worker: bool
    exp: float | None


@router.post("/remote-trigger/pair/cli-accept", dependencies=[Depends(_require_host_session)])
def accept_cli_invite(
    body: CLIAcceptRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    _csrf: Annotated[None, Depends(require_csrf)],
) -> CLIAcceptResponse:
    """Accept an ADR-0063 CLI invite token and install origin + endpoint files."""
    _require_a2a_network_for_pairing()
    import a2a_invite as _inv  # type: ignore[import-not-found]
    import a2a_invite_registry as _reg  # type: ignore[import-not-found]
    from instance_identity import get_instance_id  # type: ignore[import-not-found]

    try:
        result = _inv.parse_invite(body.token.strip())
    except _inv.InviteError as exc:
        raise HTTPException(status_code=400, detail="invalid token") from exc

    token, payload_bytes, sig_bytes = result  # type: ignore[misc]

    local_iid = get_instance_id()
    registry: _reg.InviteRegistry | None = None
    if token.iid == local_iid:
        registry = _reg.InviteRegistry()
        if not _inv.verify_invite_sig(payload_bytes, sig_bytes):
            raise HTTPException(status_code=400, detail="invalid token signature")

    validation = _inv.validate_invite(token, registry=registry)
    if not validation.ok:
        raise HTTPException(status_code=400, detail="token rejected")
    if token.iid != local_iid:
        # A foreign token's URL is the issuer's unverified choice — same host
        # gate as every other pairing path, before any claim or write (round 9).
        _rej = _inv.endpoint_url_rejection_reason(token)
        if _rej is not None:
            raise HTTPException(status_code=400, detail=f"peer url rejected ({_rej})")

    origin_path = _conn_path(_origins_dir(), token.oid)
    endpoint_path = _conn_path(_endpoints_dir(), token.oid)
    if (origin_path.exists() or endpoint_path.exists()) and not body.overwrite:
        raise HTTPException(
            status_code=409,
            detail=f"origin/endpoint {token.oid!r} already exists; set overwrite=true to replace",
        )

    # ADR-0094: enforce a2a_peers_max before installing new pairing files.
    with _pair_write_lock():
        _check_a2a_peers_max(excluding=token.oid if origin_path.exists() else None)
        if registry is not None:
            # Claim the invite BEFORE installing anything, atomically (the
            # registry holds its lock across load-check-save): of two
            # concurrent accepts of a single-use invite exactly one wins.
            # Its verdict used to be ignored (2026-09-25, finding 7).
            try:
                claim = registry.claim(token.ikey)
            except _reg.InviteLockBusy:
                # Single-use bookkeeping did not land. Refuse rather than
                # report success: a token reported accepted but still
                # "pending" on disk is a replayable single-use invite.
                raise _refuse_lock_busy(
                    rec, "a2a.invite.accepted", "a2a_invite", token.ikey
                ) from None
            if claim in ("revoked", "already_accepted"):
                raise HTTPException(status_code=400, detail="token rejected")
        _write_secure(origin_path, _inv.invite_to_origin_dict(token))
        _write_secure(endpoint_path, _inv.invite_to_endpoint_dict(token, local_instance_id=local_iid))

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.invite.accepted",
        target_kind="a2a_origin",
        target_id=token.oid,
    )
    return CLIAcceptResponse(
        ok=True,
        oid=token.oid,
        url=token.url,
        personas=token.pa,
        spawn_worker=token.spawn_worker,
        exp=token.exp,
    )


class InviteListEntry(BaseModel):
    ikey: str
    oid: str
    lbl: str
    iat: float
    exp: float | None
    su: bool
    status: str


@router.get("/remote-trigger/pair/invites")
def list_invites(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """List all issued ADR-0063 invite tokens."""
    import a2a_invite_registry as _reg  # type: ignore[import-not-found]

    registry = _reg.InviteRegistry()
    entries = registry.list_all()
    return {
        "invites": [
            InviteListEntry(
                ikey=e.ikey,
                oid=e.oid,
                lbl=e.lbl,
                iat=e.iat,
                exp=e.exp,
                su=e.su,
                status=e.status,
            ).model_dump()
            for e in entries
        ]
    }


@router.delete("/remote-trigger/pair/invites/{ikey}", dependencies=[Depends(_require_host_session)])
def revoke_invite(
    ikey: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    _csrf: Annotated[None, Depends(require_csrf)],
) -> dict[str, Any]:
    """Revoke an issued ADR-0063 invite token by its ikey."""
    import a2a_invite_registry as _reg  # type: ignore[import-not-found]

    registry = _reg.InviteRegistry()
    try:
        ok = registry.revoke(ikey)
    except _reg.InviteLockBusy:
        raise _refuse_lock_busy(rec, "a2a.invite.revoked", "a2a_invite", ikey) from None
    if not ok:
        raise HTTPException(status_code=404, detail=f"invite {ikey!r} not found")
    # UI-generated invite codes (3-step flow): the ikey is the accept_id and the
    # secret material sits in the pending file. Revoking must make it unusable.
    if _UUID_RE.fullmatch(ikey):
        (_pending_dir() / f"{ikey}.json").unlink(missing_ok=True)
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.invite.revoked",
        target_kind="a2a_invite",
        target_id=ikey,
    )
    return {"ok": True, "ikey": ikey}


# ── ADR-0070: Friendship Token ────────────────────────────────────────────
# Optional-URL token-based pairing. Both peers run import; PENDING → ACTIVE
# once a URL is known.

import a2a_friendship as _ft  # type: ignore[import-not-found]
import endpoint_role as _endpoint_role  # type: ignore[import-not-found]  # ADR-2294
import a2a_chat_friendship_token as _pending_ft  # type: ignore[import-not-found]  # ADR-2216
import paths as _a2a_paths  # type: ignore[import-not-found]  # ADR-2216

import logging
_log = logging.getLogger(__name__)


# ── GET /remote-trigger/pair/my-url ──────────────────────────────────

@router.get("/remote-trigger/pair/my-url")
def get_my_a2a_url(
    request: Request,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """Return this instance's own A2A base URL.

    Also provides a suggested URL derived from the request's Host header
    when no URL has been configured yet.  The A2A receive endpoint lives
    on the same gateway server as the console, so the request origin is
    a reliable default candidate.
    """
    _ = rec
    stored = _ft.get_my_url()

    # Build a suggested URL when none is stored yet.
    # Priority (ADR-0258 Stage 2 inserts step 2 — mesh-VPN address — between
    # the reverse-proxy hint and the raw outbound-IP trick; the mesh address
    # is a STABLE address the operator deliberately set up, so it outranks
    # a plain local interface IP that changes on every network switch):
    #   1. X-Forwarded-Host (set by reverse proxies / Cloudflare)
    #   2. Tailscale/Headscale address, if the CLI is present (ADR-0258)
    #   3. Outbound IP of this machine (connect trick — no packet sent)
    #   4. Request Host header as last resort
    suggested: str | None = None
    if not stored:
        try:
            import socket as _socket
            scheme = request.headers.get("x-forwarded-proto", "http")

            # 1. Behind a reverse proxy / Cloudflare tunnel?
            fwd_host = request.headers.get("x-forwarded-host", "")
            mesh_addr = _ft.detect_mesh_vpn_address() if not fwd_host else ""
            if fwd_host:
                suggested = f"{scheme}://{fwd_host}"
            elif mesh_addr:
                # 2. Stable mesh-VPN address (ADR-0258 Stage 2).
                host_header = request.headers.get("host", "")
                port_str = "8765"
                if ":" in host_header:
                    _, port_str = host_header.rsplit(":", 1)
                port_part = f":{port_str}" if port_str not in ("80", "443") else ""
                suggested = f"{scheme}://{mesh_addr}{port_part}"
            else:
                # 3. Detect the machine's actual outbound IP (no packet sent).
                host_header = request.headers.get("host", "")
                # Extract port from Host header if present.
                if ":" in host_header:
                    _, port_str = host_header.rsplit(":", 1)
                else:
                    port_str = "80" if scheme == "http" else "443"
                try:
                    s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
                    s.connect(("8.8.8.8", 53))
                    real_ip = s.getsockname()[0]
                    s.close()
                    if real_ip and not real_ip.startswith("127.") and real_ip != "::1":
                        port_part = f":{port_str}" if port_str not in ("80", "443") else ""
                        suggested = f"{scheme}://{real_ip}{port_part}"
                    else:
                        # Fall back to Host header
                        if host_header:
                            suggested = f"{scheme}://{host_header}"
                except Exception:
                    if host_header:
                        suggested = f"{scheme}://{host_header}"
        except Exception:
            pass

    # Auto-save the suggested URL if nothing is stored yet.
    # The user can always override it via POST /my-url or the UI "Ändern" button.
    if not stored and suggested:
        try:
            _ft.set_my_url(suggested)
            stored = suggested
        except Exception:
            pass

    return {"url": stored, "suggested": suggested}


# ── POST /remote-trigger/pair/my-url ─────────────────────────────────

class MyUrlRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=512)


@router.post("/remote-trigger/pair/my-url", dependencies=[Depends(_require_host_session)])
def set_my_a2a_url(
    body: MyUrlRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Persist this instance's A2A base URL so it can be shown in the UI."""
    _ft.set_my_url(body.url)
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.config.url_set",
        target_kind="a2a_config",
        target_id="my_url",
    )
    return {"ok": True, "url": body.url.strip().rstrip("/")}


# ── ADR-0258 Stage 3 — relay URL config surface ────────────────────────
#
# Previously the only way to set this was ``CORVIN_A2A_RELAY_URL`` or
# hand-editing ``~/.corvin/global/remote_trigger/my_a2a_relay_url`` — no
# Console route existed at all, despite the ``a2a_relay_fallback`` feature
# flag's own description promising "Settings -> A2A -> Relay URL". This
# closes that gap so the relay fallback can be configured the same way
# every other A2A setting is: through the Console, CSRF-gated, audited.

def _validate_relay_url(raw: str) -> str:
    """Schema-check an operator-supplied relay URL.

    ws/wss only — the relay is a WebSocket store-and-forward service
    (a2a_relay.py), a different protocol from the http(s) direct A2A URLs,
    so this deliberately does NOT reuse ``_validate_endpoint_url``'s
    scheme allowlist. Raises HTTPException(400) on violation.
    """
    from urllib.parse import urlsplit
    url = raw.strip().rstrip("/")
    if not url or len(url) > 512:
        raise HTTPException(status_code=400, detail="relay URL must be 1-512 characters")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise HTTPException(status_code=400, detail="unparseable relay URL")
    if parts.scheme not in ("ws", "wss"):
        raise HTTPException(status_code=400, detail="relay URL must use ws:// or wss://")
    if not parts.hostname:
        raise HTTPException(status_code=400, detail="relay URL missing host")
    if parts.username or parts.password:
        raise HTTPException(status_code=400, detail="relay URL must not embed credentials")
    return url


@router.get("/remote-trigger/pair/relay-url")
def get_my_a2a_relay_url(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """Return this instance's configured relay URL and whether the
    ``a2a_relay_fallback`` feature flag is currently on for this tenant."""
    return {
        "url": _ft.get_my_relay_url(),
        "flag_enabled": _ff.is_enabled("a2a_relay_fallback", tenant_id=rec.tenant_id),
        # False = the built-in project relay (no operator choice made yet).
        "explicit": _ft.my_relay_url_is_explicit(),
    }


class RelayUrlRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=512)


@router.post("/remote-trigger/pair/relay-url", dependencies=[Depends(_require_host_session)])
def set_my_a2a_relay_url(
    body: RelayUrlRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Persist this instance's relay URL. Does NOT enable the feature flag —
    setting a relay URL while the flag is off is a documented no-op (see the
    flag's description); use the flag toggle in Settings, or the one-click
    ``/friendship/{kid}/enable-relay`` below, to actually activate it.
    ``"off"`` opts out of the built-in project relay."""
    if body.url.strip().lower() == _ft.RELAY_OFF:
        _ft.set_my_relay_url(_ft.RELAY_OFF)
        console_audit.action_performed(
            tenant_id=rec.tenant_id,
            sid_fingerprint=rec.sid_fingerprint,
            action="a2a.config.relay_url_set",
            target_kind="a2a_config",
            target_id="my_relay_url",
        )
        _conn_wake()
        return {"ok": True, "url": None}
    url = _validate_relay_url(body.url)
    _ft.set_my_relay_url(url)
    _conn_wake()
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.config.relay_url_set",
        target_kind="a2a_config",
        target_id="my_relay_url",
    )
    return {"ok": True, "url": url}


# ── POST /remote-trigger/pair/friendship/create ───────────────────────

class FriendshipCreateRequest(BaseModel):
    url: str = Field(default="", max_length=512, description="Own A2A base URL — optional")
    label: str = Field(default="", max_length=64)
    ttl_hours: float = Field(default=720.0, ge=0, description="0 = no expiry")
    personas: str = Field(default="", description="comma-separated persona list")
    max_call_ttl_s: int = Field(default=0, ge=0, le=3600)
    remember_url: bool = Field(default=False, description="Also save url as my-url")


class FriendshipCreateResponse(BaseModel):
    token: str
    kid: str
    expires: float | None


@router.post("/remote-trigger/pair/friendship/create", dependencies=[Depends(_require_host_session)])
def friendship_create(
    body: FriendshipCreateRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> FriendshipCreateResponse:
    """Generate a friendship token AND persist the issuer's half of the
    reciprocal handshake (a2a_friendship.save_pending_friendship) — without
    this, the issuer never learns the redeemer imported the token (a
    SEPARATE, unlinked token exchange in reverse was previously the only
    way to make the pairing bidirectional, found 2026-07-29). The pending
    record is single-use, consumed by the redeemer's ack (see
    /remote-trigger/pair/friendship/import and the /v1/a2a/friendship-ack
    wire endpoint)."""
    _require_a2a_network_for_pairing()
    url_val: str | None = body.url.strip().rstrip("/") or None
    # Never issue a token with no address when one is inferable. Previously
    # a blank form field produced url=None -> the token landed on the
    # importer's side as permanent "URL pending"/UNREACHABLE, with no way
    # to recover short of the issuer manually discovering their own LAN IP
    # and re-pairing. Fall back to the already-configured "My URL" first,
    # then to the same auto-detection GET /my-url already offers (mesh-VPN
    # address, else local outbound-interface IP) -- so a same-LAN pairing
    # (the common case this was reported against) just works without the
    # operator ever needing to know or type their own address.
    url_auto_detected = False
    if url_val is None:
        url_val = _ft.get_my_url()
        if url_val is None:
            url_val = _ft.suggest_my_url()
            url_auto_detected = bool(url_val)
    label_val: str | None = body.label.strip() or None
    ttl: float | None = body.ttl_hours * 3600 if body.ttl_hours > 0 else None
    personas: list[str] = (
        [p.strip() for p in body.personas.split(",") if p.strip()]
        if body.personas.strip() else []
    )
    max_ttl: int | None = body.max_call_ttl_s if body.max_call_ttl_s > 0 else None

    # The relay this instance listens on travels in the token, so a redeemer
    # that cannot reach us directly (loopback-bound install, NAT, firewall)
    # still completes the handshake with zero configuration.
    # Creating a friendship token IS the operator asking for connectivity:
    # the relay fallback is switched on here (same audited overlay the
    # Settings toggle writes) unless the operator opted out with relay "off".
    relay_for_token = _ft.get_my_relay_url()
    if relay_for_token and not _ff.is_enabled("a2a_relay_fallback", tenant_id=rec.tenant_id):
        _ff.set_enabled("a2a_relay_fallback", True, tenant_id=rec.tenant_id)
        console_audit.action_performed(
            tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
            action="a2a.relay.enabled_for_pairing", target_kind="a2a_config",
            target_id="a2a_relay_fallback",
        )

    try:
        token, token_str = _ft.create_friendship_token(
            url=url_val,
            label=label_val,
            ttl_seconds=ttl,
            personas=personas if personas else None,
            max_ttl_s=max_ttl,
            relay_url=relay_for_token,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid request") from exc

    try:
        _ft.save_pending_friendship(token, pending_dir=_pending_friendships_dir())
    except OSError as exc:
        raise HTTPException(status_code=500, detail="could not persist pending friendship") from exc
    # Claim the issuer relay route for the new token right away.
    _conn_wake()

    if (body.remember_url or url_auto_detected) and url_val:
        # Persist the just-auto-detected address too (matching GET /my-url's
        # own auto-save behavior) so it's visible under Settings -> A2A and
        # the next token created doesn't need to re-detect it.
        try:
            _ft.set_my_url(url_val)
        except OSError:
            pass

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.friendship.created",
        target_kind="a2a_friendship",
        target_id=token.kid,
    )
    return FriendshipCreateResponse(token=token_str, kid=token.kid, expires=token.expires)


# ── chat-native friendship-token staging (ADR-2216) ─────────────────────
# Two-step gate, same structural shape as a2a_feed.py's a2a_send confirm:
# the MCP tool (a2a_friendship_token_create) stages a REQUEST with no key
# material; only THIS route, gated by the same require_csrf dependency the
# MCP tool call cannot satisfy, actually calls create_friendship_token() and
# mints the shared key. (A worker with Bash on the same OS user can log in on
# loopback itself — the stated OS-isolation limit, layer-38 "Honest limits".)

class FriendshipTokenPendingPreview(BaseModel):
    pending_id: str
    label: str | None
    ttl_hours: float
    personas: list[str]
    created_at: float


class FriendshipTokenConfirmResponse(BaseModel):
    token: str
    kid: str
    expires: float | None
    label: str | None


@router.get("/remote-trigger/pair/friendship-token/pending")
def friendship_token_pending_list(
    # A read needs a session, not a CSRF token — require_csrf demands the
    # header on EVERY call including GET, which the frontend's read-only
    # list call never sends (matches a2a_feed.py's Session alias, which
    # gates CSRF on mutating methods only; this file predates that alias
    # and still calls require_csrf directly everywhere, which was correct
    # when every route here was a POST).
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> list[FriendshipTokenPendingPreview]:
    """List every non-expired chat-staged token request for this tenant —
    same discovery-surface rationale as a2a_feed's pending-send list."""
    tenant_dir = _a2a_paths.tenant_global_dir(_host_tenant(rec))
    records = _pending_ft.list_pending_token_requests(tenant_dir)
    return [
        FriendshipTokenPendingPreview(
            pending_id=r["pending_id"], label=r.get("label"),
            ttl_hours=r.get("ttl_hours", 720.0), personas=r.get("personas", []),
            created_at=r["created_at"],
        )
        for r in records
    ]


@router.get("/remote-trigger/pair/friendship-token/pending/{pending_id}")
def friendship_token_pending_peek(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    pending_id: str,
) -> FriendshipTokenPendingPreview:
    """Preview a chat-staged friendship-token request so the UI can render
    a confirm dialog before any key material exists."""
    tenant_dir = _a2a_paths.tenant_global_dir(_host_tenant(rec))
    record = _pending_ft.peek_pending_token_request(tenant_dir, pending_id)
    if record is None:
        raise HTTPException(status_code=404, detail="pending friendship-token request not found or expired")
    return FriendshipTokenPendingPreview(
        pending_id=record["pending_id"],
        label=record.get("label"),
        ttl_hours=record.get("ttl_hours", 720.0),
        personas=record.get("personas", []),
        created_at=record["created_at"],
    )


@router.post("/remote-trigger/pair/friendship-token/confirm/{pending_id}", dependencies=[Depends(_require_host_session)])
def friendship_token_confirm(
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    pending_id: str,
) -> FriendshipTokenConfirmResponse:
    """Turn a chat-staged friendship-token request into a real token.

    This is the ONLY code path that can mint a chat-requested friendship
    token — it requires the same session+CSRF dependency as
    ``friendship_create`` above, which a tool call from the MCP subprocess
    cannot provide. One-time use: the pending request is consumed on read.
    """
    _require_a2a_network_for_pairing()   # before the staged request is consumed
    tenant_dir = _a2a_paths.tenant_global_dir(_host_tenant(rec))
    preview = _pending_ft.peek_pending_token_request(tenant_dir, pending_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="pending friendship-token request not found, expired, or already confirmed")
    if not _staged_ttl_ok(preview.get("ttl_hours")):
        # Staged before staging refused it: ttl 0 would mint a token that
        # never expires from a card that never said so.
        raise HTTPException(status_code=422, detail="staged request has no valid expiry — create the token in the token dialog instead")
    record = _pending_ft.pop_pending_token_request(tenant_dir, pending_id)
    if record is None:
        raise HTTPException(status_code=404, detail="pending friendship-token request not found, expired, or already confirmed")
    ttl: float = float(record["ttl_hours"]) * 3600
    url_val = _ft.get_my_url()
    relay_for_token = _ft.get_my_relay_url()
    try:
        token, token_str = _ft.create_friendship_token(
            url=url_val,
            label=record.get("label"),
            ttl_seconds=ttl,
            personas=record.get("personas") or None,
            relay_url=relay_for_token,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail="could not create token") from exc
    try:
        _ft.save_pending_friendship(token, pending_dir=_pending_friendships_dir())
    except OSError as exc:
        raise HTTPException(status_code=500, detail="could not persist pending friendship") from exc
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="chat.friendship_token.sent",
        target_kind="a2a_friendship",
        target_id=token.kid,
    )
    return FriendshipTokenConfirmResponse(
        token=token_str, kid=token.kid, expires=token.expires, label=record.get("label"),
    )


@router.post("/remote-trigger/pair/friendship-token/discard/{pending_id}", dependencies=[Depends(_require_host_session)])
def friendship_token_discard(
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    pending_id: str,
) -> dict[str, Any]:
    """Reject a chat-staged token request (nothing is minted)."""
    tenant_dir = _a2a_paths.tenant_global_dir(_host_tenant(rec))
    if _pending_ft.pop_pending_token_request(tenant_dir, pending_id) is None:
        raise HTTPException(status_code=404, detail="pending friendship-token request not found, expired, or already handled")
    console_audit.action_performed(
        tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
        action="chat.friendship_token.discarded", target_kind="a2a_friendship",
        target_id=pending_id,
    )
    return {"discarded": True}


# ── POST /remote-trigger/pair/friendship/import ───────────────────────

class FriendshipImportRequest(BaseModel):
    token: str = Field(..., description="Friendship token string (corvin-a2a:ft1:…)")
    peer_url: str = Field(default="", max_length=512, description="Peer URL if not in token")
    overwrite: bool = Field(default=False)
    spawn_worker: bool = Field(default=False, description="Grant Executor permission (default: Observer)")


class FriendshipImportResponse(BaseModel):
    ok: bool
    kid: str
    state: str
    url: str | None
    label: str | None
    personas: list[str]
    expires: float | None
    # Reciprocal-handshake outcome (2026-07-29) — see module docstring at the
    # top of a2a_friendship.py's "Reciprocal friendship handshake" section.
    # peer_knows_us: the issuer (A) verified our ack and now has ITS OWN
    # origin+endpoint record for us — i.e. this is a genuinely bidirectional
    # pairing, not just a one-way import. False when we have no own A2A URL
    # configured yet (Settings → A2A → "My URL") or A could not be reached.
    peer_knows_us: bool = False
    # What happened to the token's relay (adopted / same / none / explicit /
    # rejected / kept_existing) — "rejected"/"kept_existing" mean this pairing
    # may not meet the issuer on a relay; the UI should say so.
    relay_decision: str = "none"
    peer_reports_reachable: bool = False


@router.post("/remote-trigger/pair/friendship/import", dependencies=[Depends(_require_host_session)])
def friendship_import(
    body: FriendshipImportRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> FriendshipImportResponse:
    """Import a friendship token: write origin + endpoint config files, then
    complete the pairing bidirectionally in the SAME round trip.

    Two checks now gate the reported ``state`` — url-presence alone is no
    longer sufficient for either side to claim a live connection (found
    2026-07-29, see a2a_friendship.py):

    1. We ping the issuer back (ADR-0199) — proves WE can reach THEM.
    2. If our own A2A URL is configured, we also send a signed reciprocal
       ack (a2a_friendship.send_friendship_ack) so the issuer writes ITS OWN
       record for us and pings US back — proving THEY can reach US. Without
       this, only step 1 ever ran and the issuer never learned we existed
       (a second, independent token exchange in reverse was the only
       workaround).
    """
    _require_a2a_network_for_pairing()
    try:
        token = _ft.parse_and_verify(body.token.strip())
    except _ft.FriendshipError as exc:
        raise HTTPException(status_code=400, detail="invalid token") from exc

    # Our OWN token (we issued it and it is still pending): importing it would
    # overwrite nothing useful and — with overwrite — rewrite the pairing to
    # point at ourselves. Only the other agent imports it (round 7).
    import a2a_binding as _bind  # type: ignore[import-not-found]
    _own_token = (
        _ft.load_pending_friendship(token.kid, pending_dir=_pending_friendships_dir()) is not None
        # after the pairing completed the pending record is gone — but the
        # token still carries OUR binding key
        or (token.bind_pub is not None and token.bind_pub == _bind.local_bind_pub())
    )
    if _own_token:
        raise HTTPException(status_code=409,
                            detail="this is your own token — send it to the other agent to import")

    # Override/set URL from request body if not embedded in token.
    peer_url_override = body.peer_url.strip().rstrip("/") or None
    if peer_url_override:
        from dataclasses import replace
        token = replace(token, url=peer_url_override)

    # The token URL is chosen by the ISSUER, and this side POSTs the ack to
    # it right away and keeps hello/ping-ing it for as long as the pairing
    # lives. Apply the same host gate the issuer applies to OUR address
    # (2026-09-25, finding 4 — a token naming 127.0.0.1 or 169.254.169.254
    # turned the redeemer into an SSRF client). LAN / Tailscale / global
    # addresses pass; loopback, link-local/metadata, unspecified, multicast
    # and reserved hosts do not.
    if token.url is not None:
        url_rejection = _ft._ack_url_rejection_reason(token.url)
        if url_rejection is not None:
            raise HTTPException(
                status_code=400, detail=f"peer url rejected ({url_rejection})",
            )

    origin_path = _conn_path(_origins_dir(), token.kid)
    endpoint_path = _conn_path(_endpoints_dir(), token.kid)
    if (origin_path.exists() or endpoint_path.exists()) and not body.overwrite:
        raise HTTPException(
            status_code=409,
            detail=f"connection {token.kid!r} already exists; set overwrite=true to replace",
        )

    # ADR-0094: enforce a2a_peers_max before installing new pairing files.
    # Snapshot what an overwrite replaces, so a refusal by the issuer (402
    # below) can put the previous state back instead of leaving a half pairing.
    previous: dict[Path, bytes | None] = {}
    with _pair_write_lock():
        _check_a2a_peers_max(excluding=token.kid if origin_path.exists() else None)
        for p in (origin_path, endpoint_path):
            try:
                previous[p] = p.read_bytes() if p.exists() else None
            except OSError:
                previous[p] = None
        origin_cfg = _ft.to_origin_dict(token, require_ibc=False)  # ADR-2099: permissive until P1 ships the audited exception path (operator 2026-10-06)
        if body.spawn_worker:
            origin_cfg["spawn_worker"] = True
        _write_secure(origin_path, origin_cfg)
        _write_secure(endpoint_path, _ft.to_endpoint_dict(token))

    # Zero-config rendezvous: the issuer told us which relay it listens on.
    # Adopt it unless this operator chose a relay (or "off") explicitly —
    # two peers on different relays can never meet there.
    # Host-gated, and never switched away from a relay other pairings already
    # use (round 3) — see a2a_friendship.adopt_token_relay.
    relay_decision = _ft.adopt_token_relay(token.relay_url, endpoints_dir=_endpoints_dir(),
                                           exclude_kid=token.kid)
    if token.relay_url and _ft.get_my_relay_url() == token.relay_url:
        if not _ff.is_enabled("a2a_relay_fallback", tenant_id=rec.tenant_id):
            _ff.set_enabled("a2a_relay_fallback", True, tenant_id=rec.tenant_id)
            console_audit.action_performed(
                tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
                action="a2a.relay.enabled_for_pairing", target_kind="a2a_config",
                target_id="a2a_relay_fallback",
            )

    state = "ACTIVE" if token.url is not None else "PENDING"
    peer_knows_us = False
    peer_reports_reachable = False

    # Our relay listener must hold the kid BEFORE the issuer's ping-back
    # (part of the ack round trip) can reach us through the relay.
    _conn_wake(token.kid)

    if token.url is not None or token.relay_url:
        # Note on ordering: the issuer (A) has NO record of us at all until a
        # successful ack completes (that write happens INSIDE
        # process_friendship_ack_request) — a ping FROM us TO them before the
        # ack would always fail (their origin registry has nothing to look up
        # yet), so this is the only correct order. The ack round trip itself
        # (an authenticated HTTP POST that must actually reach A and get a
        # verified signed response back) IS the proof of OUR->THEM
        # reachability; A's own ping-back to US (performed server-side,
        # inside the ack handler) is the proof of THEM->US reachability, and
        # travels back in the ack response's ``reachable`` field.
        my_own_url = _ft.get_my_url() or _ft.suggest_my_url(port=_advertised_port())
        if my_own_url and not _ft.get_my_url():
            try:
                _ft.set_my_url(my_own_url)
            except OSError:
                pass
        if my_own_url:
            ack_result = _ft.send_friendship_ack(token, my_url=my_own_url)
            if ack_result.get("error") == "http_402":
                # The issuer refused on ITS licence (a2a_peers_max): it will
                # never hold a record of us, so this is not a pairing — do not
                # answer ok:true over a one-way import (2026-09-25, finding 9).
                with _pair_write_lock():
                    for p, blob in previous.items():
                        try:
                            if blob is None:
                                p.unlink(missing_ok=True)
                            else:
                                atomic_write_json(p, json.loads(blob.decode("utf-8")))
                        except (OSError, ValueError):
                            p.unlink(missing_ok=True)
                try:
                    console_audit.action_failed(
                        tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
                        action="a2a.friendship.imported", target_kind="a2a_friendship",
                        target_id=token.kid, reason="peer_license_limit",
                    )
                except Exception:  # noqa: BLE001 - the refusal must not depend on the audit sink
                    pass
                raise HTTPException(status_code=402, detail={
                    "error": "license_limit", "feature": "a2a_peers_max", "side": "peer",
                    "msg": "The peer's licence does not allow another A2A connection.",
                })
            peer_knows_us = bool(ack_result.get("ok"))
            peer_reports_reachable = bool(ack_result.get("reachable"))
            if peer_knows_us:
                # Bind later repeat acks (the issuer's hello) to the instance
                # that just answered, verified by the recv_key signature.
                _ft.remember_peer_instance_id(
                    token.kid, ack_result.get("peer_instance_id"),
                    endpoints_dir=_endpoints_dir(), origins_dir=_origins_dir(),
                    peer_bind_pub=ack_result.get("peer_bind_pub"), via=ack_result.get("via"),
                )
            if token.url is None:
                state = "PENDING"  # the issuer's hello will bring its address
            else:
                state = "ACTIVE" if (peer_knows_us and peer_reports_reachable) else "UNREACHABLE"
        else:
            # We have no own URL configured (Settings -> A2A -> "My URL") —
            # the issuer can never be told about us, so this can only ever be
            # a one-way import. Do not claim ACTIVE on url-presence alone.
            state = "UNREACHABLE"

        with _pair_write_lock():
            for p in (origin_path, endpoint_path):
                if not p.exists():
                    continue
                cfg = json.loads(p.read_text("utf-8"))
                cfg["state"] = state
                cfg["_peer_knows_us"] = peer_knows_us
                cfg["_peer_reports_reachable"] = peer_reports_reachable
                if state != "PENDING":
                    # The verified ack round trip is the probe: it proves WE
                    # reach the issuer (peer_reports_reachable is the other
                    # direction and does not decide our presence of them).
                    _ft.stamp_probe(cfg, peer_knows_us, time.time())
                _write_secure(p, cfg)

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.friendship.imported",
        target_kind="a2a_friendship",
        target_id=token.kid,
    )
    # Whatever the first attempt achieved, the connectivity manager keeps
    # retrying (hello + ping, backoff) until both directions are proven.
    _conn_wake(token.kid)
    return FriendshipImportResponse(
        ok=True,
        kid=token.kid,
        state=state,
        url=token.url,
        label=token.label,
        personas=token.personas or ["assistant"],
        expires=token.expires,
        peer_knows_us=peer_knows_us,
        peer_reports_reachable=peer_reports_reachable,
        relay_decision=relay_decision,
    )


# ── POST /remote-trigger/pair/friendship/set-url ──────────────────────

class FriendshipSetUrlRequest(BaseModel):
    kid: str = Field(..., pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    peer_url: str = Field(..., min_length=1, max_length=512)


@router.post("/remote-trigger/pair/friendship/set-url", dependencies=[Depends(_require_host_session)])
def friendship_set_url(
    body: FriendshipSetUrlRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Upgrade a PENDING friendship connection to ACTIVE by providing the peer URL."""
    try:
        # A1 (2026-07-20): activate_connection is a read-modify-write on the
        # origin+endpoint files (sets state=ACTIVE / enabled=true) — hold
        # _pair_lock like every other RMW in this module so a concurrent
        # PATCH (e.g. enabled=false) is not silently overwritten. Cross-
        # process serialisation comes from config_file_lock inside
        # activate_connection itself.
        with _pair_lock:
            _ft.activate_connection(
                body.kid,
                body.peer_url.strip().rstrip("/"),
                origins_dir=_origins_dir(),
                endpoints_dir=_endpoints_dir(),
            )
    except _ft.FriendshipLockBusy:
        # Another writer holds the origin/endpoint config lock. Refuse — the
        # peer URL decides where A2A tasks are relayed, so a lost update here
        # is a routing change nobody asked for.
        raise _refuse_lock_busy(
            rec, "a2a.friendship.activated", "a2a_friendship", body.kid
        ) from None
    except _ft.FriendshipError as exc:
        raise HTTPException(status_code=404, detail="not found") from exc
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.friendship.activated",
        target_kind="a2a_friendship",
        target_id=body.kid,
    )
    return {"ok": True, "kid": body.kid, "state": "ACTIVE"}


# ── DELETE /remote-trigger/pair/friendship/{kid} ──────────────────────

@router.delete("/remote-trigger/pair/friendship/{kid}", dependencies=[Depends(_require_host_session)])
def friendship_revoke(
    kid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Delete a friendship connection (both origin and endpoint files)."""
    if not _ft.is_valid_kid(kid):
        raise HTTPException(status_code=400, detail="invalid kid")
    origin_path = _conn_path(_origins_dir(), kid)
    endpoint_path = _conn_path(_endpoints_dir(), kid)

    def _is_friendship(p: Path) -> bool:
        try:
            return bool(json.loads(p.read_text("utf-8")).get("_friendship"))
        except Exception:  # noqa: BLE001
            return False

    # Tell the peer while we still hold the keys: afterwards it has no way to
    # learn it authoritatively (our relay slot is gone, pings go unanswered)
    # and it would keep showing the connection as bidirectional. Network I/O,
    # so it runs BEFORE the lock below. Best-effort.
    notice = (_ft.send_revoke_notice(kid, endpoints_dir=_endpoints_dir())
              if _is_friendship(endpoint_path) else {"ok": False})

    # Everything that decides and deletes runs under the SAME cross-process
    # config lock as the first-ack / repeat-ack writers (2026-09-25, round 2):
    # unlocked, an ack past its re-check could re-create an enabled
    # connection right after revoke answered ok.
    try:
        with _ft.config_file_lock(_origins_dir(), _endpoints_dir(), _pending_friendships_dir()):
            # A created-but-never-redeemed token has no origin/endpoint yet —
            # only the issuer-side pending record that would accept its first
            # ack. That record IS the token's authority on this side, so
            # revoking deletes it (2026-09-25, finding 5).
            pending_deleted = _ft.delete_pending_friendship(
                kid, pending_dir=_pending_friendships_dir())
            found = _is_friendship(origin_path) or _is_friendship(endpoint_path)
            if not found and not pending_deleted:
                raise HTTPException(status_code=404, detail=f"connection {kid!r} not found")
            origin_path.unlink(missing_ok=True)
            endpoint_path.unlink(missing_ok=True)
    except _ft.FriendshipLockBusy:
        raise _refuse_lock_busy(rec, "a2a.friendship.revoked", "a2a_friendship", kid) from None
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.friendship.revoked",
        target_kind="a2a_friendship",
        target_id=kid,
    )
    return {"ok": True, "kid": kid, "pending_token_revoked": pending_deleted,
            "peer_notified": bool(notice.get("ok"))}


# ── GET /remote-trigger/pair/friendship/connections ───────────────────

@router.get("/remote-trigger/pair/friendship/connections")
def friendship_connections(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """List all friendship connections (PENDING + ACTIVE). ``network`` says whether this
    install may use the A2A network at all — a connection on a Free install is UNREACHABLE
    for that reason, not for a network one."""
    _ = rec
    seen: dict[str, dict[str, Any]] = {}
    cfgs_by_kid: dict[str, list[dict[str, Any]]] = {}

    for path in sorted(_origins_dir().glob("*.json")):
        try:
            cfg = json.loads(path.read_text("utf-8"))
        except Exception:
            continue
        if not cfg.get("_friendship"):
            continue
        kid = path.stem
        cfgs_by_kid.setdefault(kid, []).append(cfg)
        seen[kid] = {
            "kid": kid,
            "state": cfg.get("state") or "PENDING",
            # A4-RESIDUAL: sanitize the on-disk label on the way OUT too — a
            # pre-existing record (or one written before the sanitizer existed)
            # could carry a bidi override (U+202E) / ANSI escape that would
            # spoof the friendship name in the React UI.
            "label": _clean_label(cfg.get("label") or "") or None,
            "personas": cfg.get("allowed_personas", []),
            "url": None,
            "expires": cfg.get("_ft_expires"),
            # Reciprocal-handshake bookkeeping (2026-07-29) — see
            # a2a_friendship.py. Absent on connections paired before this
            # existed; defaults to False (unknown = not proven bidirectional).
            "peer_knows_us": bool(cfg.get("_peer_knows_us", False)),
            "peer_reports_reachable": bool(cfg.get("_peer_reports_reachable", False)),
            "via": cfg.get("_last_via"),
            # The peer's signed revoke notice (a2a_friendship._process_revoke_notice) — the
            # record is kept for the operator to remove; nothing can be sent over it.
            "peer_revoked_at": cfg.get("_peer_revoked_at"),
            # The peer's hello answer was "no member seat" (a2a_connectivity.refresh_friendship):
            # it is not "unreachable" and not "does not know us" — it cannot join the network.
            "peer_network_denied_at": cfg.get("_peer_network_denied_at"),
        }

    for path in sorted(_endpoints_dir().glob("*.json")):
        try:
            cfg = json.loads(path.read_text("utf-8"))
        except Exception:
            continue
        if not cfg.get("_friendship"):
            continue
        kid = path.stem
        cfgs_by_kid.setdefault(kid, []).append(cfg)
        url = cfg.get("url") or None
        if kid in seen:
            seen[kid]["url"] = url
            if not seen[kid].get("peer_revoked_at"):
                seen[kid]["peer_revoked_at"] = cfg.get("_peer_revoked_at")
            if not seen[kid].get("peer_network_denied_at"):
                seen[kid]["peer_network_denied_at"] = cfg.get("_peer_network_denied_at")
        else:
            seen[kid] = {
                "kid": kid,
                "state": cfg.get("state") or "PENDING",
                # A4-RESIDUAL: sanitize on the way out (see above).
                "label": _clean_label(cfg.get("label") or "") or None,
                "personas": [],
                "url": url,
                "expires": cfg.get("_ft_expires"),
                "peer_knows_us": bool(cfg.get("_peer_knows_us", False)),
                "peer_reports_reachable": bool(cfg.get("_peer_reports_reachable", False)),
                "via": cfg.get("_last_via"),
                "peer_network_denied_at": cfg.get("_peer_network_denied_at"),
            }

    # ``state`` is what the last writer claimed; ``presence`` is the measured,
    # aged answer the UI must use for online/offline (one rule, shared with
    # GET /a2a/feed). A missing state is no longer reported as ACTIVE.
    now = time.time()
    for kid, conn in seen.items():
        conn.update(_conn_presence(cfgs_by_kid.get(kid, []), now))
    connections = sorted(seen.values(), key=lambda c: c["kid"])
    return {"connections": connections, "count": len(connections), "network": a2a_network_status()}


# ── POST /remote-trigger/pair/friendship/{kid}/recheck ─────────────────

def _recheck_connection(kid: str) -> dict[str, Any]:
    """Core of the reachability recheck (ADR-0199 ping + ADR-0258 Stage 3
    relay fallback + reciprocal-ack retry). Shared by the manual
    ``/recheck`` route and the one-click ``/enable-relay`` flow below, so
    enabling relay for a peer immediately re-verifies it through the same
    path a plain recheck would use — see ``friendship_recheck``'s original
    docstring for the full behavioral rationale (state semantics,
    peer_knows_us refresh)."""
    endpoint_path = _conn_path(_endpoints_dir(), kid)
    if not endpoint_path.exists():
        raise HTTPException(status_code=404, detail="not found")

    try:
        cfg = json.loads(endpoint_path.read_text("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail="unreadable connection") from exc
    if not cfg.get("_friendship"):
        raise HTTPException(status_code=404, detail="not found")
    origin_path = _conn_path(_origins_dir(), kid)
    try:
        ocfg = json.loads(origin_path.read_text("utf-8")) if origin_path.exists() else {}
    except Exception:  # noqa: BLE001 — an unreadable origin cannot vouch for anything
        ocfg = {}
    if cfg.get("_operator_disabled") or ocfg.get("_operator_disabled"):
        # Switched off by the operator: no hello, no ping, no state write —
        # the same rule the connectivity manager follows.
        return {"ok": True, "kid": kid, "state": "DISABLED", "reachable": False,
                "peer_knows_us": bool(cfg.get("_peer_knows_us", False)), "via": None}
    if not cfg.get("url"):
        return {"ok": True, "kid": kid, "state": "PENDING", "reachable": False, "via": None}

    reachable = False
    via: str | None = None
    try:
        from remote_trigger_sender import (  # type: ignore[import-not-found]
            RemoteEndpointRegistry as _RER, RemoteTriggerSender as _RTS,
        )
        _sender = _RTS(_endpoints_dir(), _RER(_endpoints_dir()))
        ping_result = _sender.ping(kid, timeout_s=5)
        reachable = bool(ping_result.reachable)
        via = ping_result.via if reachable else None
    except Exception:  # noqa: BLE001 — reachability check is best-effort
        reachable = False

    peer_knows_us = bool(cfg.get("_peer_knows_us", False))
    peer_reports_reachable = bool(cfg.get("_peer_reports_reachable", False))
    # Retry the reciprocal ack whenever the issuer has not confirmed us —
    # NOT only after a successful ping. The ping is verified against the
    # issuer's origin record, which the issuer writes only when it processes
    # our ack; gating the ack on the ping was a deadlock that no recheck could
    # ever break (measured 2026-09-24: a pairing whose first ack was lost
    # stayed "peer can't reach you back" permanently). A signed ack response
    # is itself a reachability proof, so it also settles `reachable`.
    if not peer_knows_us:
        try:
            ack_result = _ft.retry_friendship_ack(kid, endpoints_dir=_endpoints_dir())
            peer_knows_us = bool(ack_result.get("ok"))
            peer_reports_reachable = bool(ack_result.get("reachable"))
            if peer_knows_us and not reachable:
                reachable = True
                via = ack_result.get("via") or "direct"
        except Exception:  # noqa: BLE001 — best-effort; a failed retry just leaves the hint showing
            pass

    # `state` stays purely about "can I ping them" (unchanged semantics —
    # see StateBadge's comment in agent-hub.tsx); peer_knows_us/
    # peer_reports_reachable are the SEPARATE bidirectional indicator the
    # frontend's PeerKnowsUsHint renders, refreshed above but intentionally
    # not folded into `state` itself.
    new_state = "ACTIVE" if reachable else "UNREACHABLE"
    probed_at = time.time()
    with _pair_write_lock():
        for p in (_conn_path(_origins_dir(), kid), endpoint_path):
            if not p.exists():
                continue
            try:
                pcfg = json.loads(p.read_text("utf-8"))
            except Exception:
                continue
            pcfg["state"] = new_state
            pcfg["_peer_knows_us"] = peer_knows_us
            pcfg["_peer_reports_reachable"] = peer_reports_reachable
            _ft.stamp_probe(pcfg, reachable, probed_at)
            # Sticky: only overwritten on a reachable check (a failed check
            # has no transport to report), so the UI can still show "last
            # seen via relay" immediately after a connection drops.
            if via is not None:
                pcfg["_last_via"] = via
            _write_secure(p, pcfg)

    return {
        "ok": True, "kid": kid, "state": new_state, "reachable": reachable,
        "peer_knows_us": peer_knows_us, "via": via,
    }


@router.post("/remote-trigger/pair/friendship/{kid}/recheck", dependencies=[Depends(_require_host_session)])
def friendship_recheck(
    kid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Re-verify reachability for an existing friendship connection (manual
    "recheck" action / periodic UI refresh) without redoing the whole token
    exchange. Pings the peer (ADR-0199, now with an ADR-0258 Stage 3 relay
    fallback) and updates ``state`` accordingly — ACTIVE only on a genuine
    signed pong, else UNREACHABLE.

    2026-08-02: also refreshes ``_peer_knows_us`` when it is currently
    false and the ping just succeeded — previously this field was ONLY ever
    set by the initial import's ack round trip, so a connection whose first
    ack attempt failed (issuer unreachable at import time, or — before the
    same fix — reachable only via a relay the ack itself never tried) kept
    showing "peer can't reach you back" in the UI forever, even after the
    issuer became reachable again. A successful ping alone does not prove
    the issuer has recorded US, so this re-runs the actual ack handshake
    (``retry_friendship_ack``) rather than inferring it from the ping.
    """
    if not _ft.is_valid_kid(kid):
        raise HTTPException(status_code=400, detail="invalid kid")
    return _recheck_connection(kid)


# ── POST /remote-trigger/pair/friendship/{kid}/enable-relay ────────────

class EnableRelayRequest(BaseModel):
    relay_url: str = Field(default="", max_length=512)


@router.post("/remote-trigger/pair/friendship/{kid}/enable-relay", dependencies=[Depends(_require_host_session)])
def friendship_enable_relay(
    kid: str,
    body: EnableRelayRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """One-click ADR-0258 Stage 3 opt-in, surfaced contextually in the
    pairing/recheck UI the moment a direct connection to THIS peer fails
    — instead of requiring the operator to separately discover the
    ``a2a_relay_fallback`` flag in Settings -> Features AND hand-edit an
    env var / config file for the relay URL (previously the only way to
    set one at all).

    This still goes through the SAME documented, audited, off-by-default
    feature flag — ``_ff.set_enabled`` writes to the identical tenant
    overlay the Settings toggle would, so it shows up there afterward with
    source="console" like any other manual change. Nothing is hidden or
    bypassed; this endpoint only collapses the number of manual steps an
    operator needs once they have decided, for this one peer, that a
    third-party relay seeing routing metadata (not content — see the
    flag's own description) is an acceptable trade-off.

    Deliberately instance-wide (the flag and relay URL are both
    instance-wide, per ADR-0258 v1 scope), not stored as a per-friendship
    override — the "for this peer" framing is a UX entry point, not a
    narrower trust boundary than what Stage 3 already provides.
    """
    # ADR-0702 §3.4 lists enable-relay among the pairing chokepoints
    # (member-only); it had no gate (review 2026-11-27 B8).
    _require_a2a_network_for_pairing()
    if not _ft.is_valid_kid(kid):
        raise HTTPException(status_code=400, detail="invalid kid")
    endpoint_path = _conn_path(_endpoints_dir(), kid)
    # 2026-09-24: an issued token whose ack never arrived has no endpoint
    # file yet — and is precisely the connection that needs the relay.
    pending_only = (not endpoint_path.exists()
                    and _ft.load_pending_friendship(kid, pending_dir=_pending_friendships_dir()) is not None)
    if not endpoint_path.exists() and not pending_only:
        raise HTTPException(status_code=404, detail="not found")

    relay_url = body.relay_url.strip()
    if relay_url:
        relay_url = _validate_relay_url(relay_url)
        _ft.set_my_relay_url(relay_url)

    if not _ft.get_my_relay_url():
        raise HTTPException(
            status_code=400,
            detail="no relay URL configured — pass relay_url or set one first via /relay-url",
        )

    _ff.set_enabled("a2a_relay_fallback", True, tenant_id=rec.tenant_id)

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.relay.enabled_for_peer",
        target_kind="a2a_friendship",
        target_id=kid,
    )

    _conn_wake(kid)
    if pending_only:
        return {"ok": True, "kid": kid, "state": "PENDING", "reachable": False,
                "peer_knows_us": False, "via": None, "relay_enabled": True}
    result = _recheck_connection(kid)
    result["relay_enabled"] = True
    return result


# ── GET /remote-trigger/a2a/diagnostics ───────────────────────────────

@router.get("/remote-trigger/a2a/diagnostics")
def a2a_diagnostics(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """One screen of truth for A2A connectivity: ingress listener, relay
    listener (connected, routes registered), advertised URL, and per
    connection the handshake/reachability state the connectivity manager
    last measured. Metadata only — never keys, never message content."""
    _ = rec
    import a2a_connectivity as _conn  # type: ignore[import-not-found]
    mgr = _conn.get_manager()
    connections: list[dict[str, Any]] = []
    for path in sorted(_endpoints_dir().glob("*.json")):
        try:
            cfg = json.loads(path.read_text("utf-8"))
        except Exception:
            continue
        if not cfg.get("_friendship"):
            continue
        connections.append({
            "kid": path.stem,
            "label": _clean_label(cfg.get("label") or "") or None,
            "state": cfg.get("state"),
            "peer_knows_us": bool(cfg.get("_peer_knows_us", False)),
            "peer_reports_reachable": bool(cfg.get("_peer_reports_reachable", False)),
            "via": cfg.get("_last_via"),
            "last_ok_at": cfg.get("_last_ok_at"),
            "last_check_at": cfg.get("_last_check_at"),
            "has_peer_url": bool(cfg.get("url")),
            "peer_revoked_at": cfg.get("_peer_revoked_at"),
            "peer_network_denied_at": cfg.get("_peer_network_denied_at"),
        })
    pending = sorted(p.stem for p in _pending_friendships_dir().glob("*.json")) \
        if _pending_friendships_dir().exists() else []
    return {
        "manager_running": mgr is not None,
        **(mgr.diagnostics() if mgr is not None else {
            "my_url": _ft.get_my_url(),
            "relay": {"enabled": _ff.is_enabled("a2a_relay_fallback", tenant_id=rec.tenant_id),
                      "url_configured": _ft.get_my_relay_url() is not None},
        }),
        "connections": connections,
        "pending_tokens": len(pending),
        "network": a2a_network_status(),
    }


# ── PATCH /remote-trigger/origins/{origin_id} ─────────────────────────


class OriginPatchRequest(BaseModel):
    spawn_worker: bool | None = Field(default=None)
    enabled: bool | None = Field(default=None)
    allowed_personas: list[str] | None = Field(default=None)
    max_ttl_s: int | None = Field(default=None, ge=10, le=86400)
    label: str | None = Field(default=None, max_length=80)
    # M2 tool policy (ADR-0144): deny-by-default in the receiver; these are
    # explicit per-connection opt-ins mirroring remote_trigger_receiver.
    allow_bash: bool | None = Field(default=None)
    allow_network: bool | None = Field(default=None)
    allow_read_files: bool | None = Field(default=None)
    allow_write_files: bool | None = Field(default=None)
    allow_subagents: bool | None = Field(default=None)


_ORIGIN_TOOL_FLAGS = (
    "allow_bash",
    "allow_network",
    "allow_read_files",
    "allow_write_files",
    "allow_subagents",
)


def _clean_label(raw: str) -> str:
    """Canonicalize a connection label. Delegates to the shared sanitizer
    (NFC-normalize, drop non-printable, trim, cap) so operator-set and
    peer-authored labels are canonicalized identically — see
    ``a2a_friendship.sanitize_label``."""
    return _ft.sanitize_label(raw, max_len=80)


def _validate_endpoint_url(raw: str) -> str:
    """A6 (2026-07-20): schema-check an operator-supplied endpoint URL —
    http/https only, non-empty host, no embedded credentials (userinfo).

    Deliberately NO L35 / danger-category egress gate here: outbound A2A
    peer POSTs never pass the L35 engine-egress gate (documented egress
    honesty — see ``a2a_friendship.update_endpoint_url``), and this URL is
    operator-set via an authenticated CSRF-protected console session, not
    peer-controlled. Raises HTTPException(400) on violation.
    """
    from urllib.parse import urlsplit
    url = raw.strip()
    try:
        parts = urlsplit(url)
        host = parts.hostname
        has_credentials = parts.username is not None or parts.password is not None
    except ValueError:
        parts = None
        host = None
        has_credentials = False
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not host
        or has_credentials
    ):
        raise HTTPException(
            status_code=400,
            detail="invalid url: must be http(s) with a host and no embedded credentials",
        )
    return url


@router.patch("/remote-trigger/origins/{origin_id}", dependencies=[Depends(_require_host_session)])
def patch_origin(
    origin_id: str,
    body: OriginPatchRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Update permission settings for an inbound origin."""
    # A8 (2026-07-20): ':' blocked too — 'C:foo' is drive-relative on Windows
    # and would escape the origins dir (peek_label applies the same rule).
    if (not origin_id or "/" in origin_id or "\\" in origin_id
            or ":" in origin_id or origin_id.startswith(".")):
        raise HTTPException(status_code=400, detail="invalid origin_id")
    if body.allowed_personas is not None:
        if len(body.allowed_personas) > 32 or any(
            not p or len(p) > 64 or not p.isprintable() for p in body.allowed_personas
        ):
            raise HTTPException(status_code=400, detail="invalid allowed_personas")
    origin_path = _origins_dir() / f"{origin_id}.json"
    # Hold _pair_lock across the read-modify-write so a concurrent PATCH or
    # pairing write can't cause a lost update (e.g. silently un-disabling an
    # origin, or resurrecting stale keys over a fresh re-pair). The file lock
    # (A2, 2026-07-20) extends the same guarantee across PROCESSES — the
    # bridge receiver and voice CLI rewrite these files too.
    changed: list[str] = []
    with _pair_lock, _ft.config_file_lock(_origins_dir()):
        if not origin_path.exists():
            raise HTTPException(status_code=404, detail=f"Origin {origin_id!r} not found")
        try:
            cfg = json.loads(origin_path.read_text("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Failed to read origin file") from exc
        if body.spawn_worker is not None:
            cfg["spawn_worker"] = body.spawn_worker
            changed.append(f"spawn_worker={body.spawn_worker}")
        if body.enabled is not None:
            cfg["enabled"] = body.enabled
            # An operator's disable must never be undone by a peer's hello
            # (a2a_friendship._awaiting_activation keys on this marker).
            if body.enabled:
                cfg.pop("_operator_disabled", None)
            else:
                cfg["_operator_disabled"] = True
            changed.append(f"enabled={body.enabled}")
        if body.allowed_personas is not None:
            cfg["allowed_personas"] = body.allowed_personas
            changed.append("allowed_personas")
        if body.max_ttl_s is not None:
            cfg["max_ttl_s"] = body.max_ttl_s
            changed.append(f"max_ttl_s={body.max_ttl_s}")
        if body.label is not None:
            cleaned = _clean_label(body.label)
            if cleaned:
                cfg["label"] = cleaned
            else:
                cfg.pop("label", None)
            changed.append("label")
        for flag in _ORIGIN_TOOL_FLAGS:
            val = getattr(body, flag)
            if val is not None:
                cfg[flag] = val
                changed.append(f"{flag}={val}")
        _write_secure(origin_path, cfg)
    # Record WHICH rights changed — granting a peer allow_bash must not look
    # like a label rename in the audit chain (values are non-PII booleans).
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.origin.updated",
        target_kind="a2a_origin",
        target_id=origin_id,
        trigger=",".join(changed) if changed else None,
    )
    return {
        "ok": True,
        "origin_id": origin_id,
        "spawn_worker": cfg.get("spawn_worker", False),
        "enabled": cfg.get("enabled", True),
        "allowed_personas": cfg.get("allowed_personas", []),
        "max_ttl_s": cfg.get("max_ttl_s"),
        # A4-RESIDUAL: when label is not in the patch body, this echoes the raw
        # on-disk value — sanitize it so a pre-existing bidi/ANSI label can't
        # spoof the UI in the PATCH response either.
        "label": _clean_label(cfg.get("label") or "") or None,
        **{flag: bool(cfg.get(flag, False)) for flag in _ORIGIN_TOOL_FLAGS},
    }


# ── DELETE /remote-trigger/origins/{origin_id} ────────────────────────


@router.delete("/remote-trigger/origins/{origin_id}", dependencies=[Depends(_require_host_session)])
def delete_origin(
    origin_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Delete an inbound origin config.

    Friendship origins (``_friendship: true``) must be removed via
    ``DELETE /remote-trigger/pair/friendship/{kid}`` instead.
    """
    if (not origin_id or "/" in origin_id or "\\" in origin_id
            or ":" in origin_id or origin_id.startswith(".")):
        raise HTTPException(status_code=400, detail="invalid origin_id")
    origin_path = _origins_dir() / f"{origin_id}.json"
    if not origin_path.exists():
        raise HTTPException(status_code=404, detail=f"Origin {origin_id!r} not found")
    try:
        cfg = json.loads(origin_path.read_text("utf-8"))
        if cfg.get("_friendship"):
            raise HTTPException(
                status_code=409,
                detail="Friendship origins must be revoked via "
                       "DELETE /remote-trigger/pair/friendship/{kid}",
            )
    except HTTPException:
        raise
    except Exception:
        pass  # unreadable file — still allow operator to clean up
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.origin.deleted",
        target_kind="a2a_origin",
        target_id=origin_id,
    )
    origin_path.unlink(missing_ok=True)
    return {"ok": True, "origin_id": origin_id}


# ── DELETE /remote-trigger/endpoints/{endpoint_id} ───────────────────


@router.delete("/remote-trigger/endpoints/{endpoint_id}", dependencies=[Depends(_require_host_session)])
def delete_endpoint(
    endpoint_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Delete an outbound endpoint config.

    Friendship endpoints must be removed via
    ``DELETE /remote-trigger/pair/friendship/{kid}`` instead.
    """
    if (not endpoint_id or "/" in endpoint_id or "\\" in endpoint_id
            or ":" in endpoint_id or endpoint_id.startswith(".")):
        raise HTTPException(status_code=400, detail="invalid endpoint_id")
    endpoint_path = _endpoints_dir() / f"{endpoint_id}.json"
    if not endpoint_path.exists():
        raise HTTPException(status_code=404, detail=f"Endpoint {endpoint_id!r} not found")
    try:
        cfg = json.loads(endpoint_path.read_text("utf-8"))
        if cfg.get("_friendship"):
            raise HTTPException(
                status_code=409,
                detail="Friendship endpoints must be revoked via "
                       "DELETE /remote-trigger/pair/friendship/{kid}",
            )
    except HTTPException:
        raise
    except Exception:
        pass
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.endpoint.deleted",
        target_kind="a2a_endpoint",
        target_id=endpoint_id,
    )
    endpoint_path.unlink(missing_ok=True)
    return {"ok": True, "endpoint_id": endpoint_id}


# ── PATCH /remote-trigger/endpoints/{endpoint_id} ────────────────────


class EndpointPatchRequest(BaseModel):
    label: str | None = Field(default=None, max_length=80)
    url: str | None = Field(default=None, max_length=512)
    enabled: bool | None = Field(default=None)
    default_ttl_s: int | None = Field(default=None, ge=10, le=86400)
    # Recovery after a peer LEGITIMATELY changed identity (instance-id rotate,
    # reinstall): forget the pinned peer instance so the next verified
    # response / hello re-binds. Operator action, audited like every PATCH.
    reset_instance_pin: bool = Field(default=False)


@router.patch("/remote-trigger/endpoints/{endpoint_id}", dependencies=[Depends(_require_host_session)])
def patch_endpoint(
    endpoint_id: str,
    body: EndpointPatchRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Update metadata for an outbound endpoint (label, URL, enabled, TTL)."""
    # A8 (2026-07-20): ':' blocked too — 'C:foo' is drive-relative on Windows
    # and would escape the endpoints dir (peek_label applies the same rule).
    if (not endpoint_id or "/" in endpoint_id or "\\" in endpoint_id
            or ":" in endpoint_id or endpoint_id.startswith(".")):
        raise HTTPException(status_code=400, detail="invalid endpoint_id")
    validated_url = _validate_endpoint_url(body.url) if body.url is not None else None
    endpoint_path = _endpoints_dir() / f"{endpoint_id}.json"
    # Same lost-update guard as patch_origin — a concurrent re-pair writing
    # this endpoint's keys must not be clobbered by a stale read-back. The
    # file lock (A2, 2026-07-20) extends the guarantee across PROCESSES
    # (bridge receiver reconnect updates, voice CLI set-url).
    changed: list[str] = []
    with _pair_lock, _ft.config_file_lock(_origins_dir(), _endpoints_dir()):
        if not endpoint_path.exists():
            raise HTTPException(status_code=404, detail=f"Endpoint {endpoint_id!r} not found")
        try:
            cfg = json.loads(endpoint_path.read_text("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Failed to read endpoint file") from exc
        if body.label is not None:
            changed.append("label")
            cleaned = _clean_label(body.label)
            if cleaned:
                cfg["label"] = cleaned
            else:
                cfg.pop("label", None)
        if validated_url is not None:
            changed.append("url")
            cfg["url"] = validated_url
        if body.enabled is not None:
            changed.append(f"enabled={body.enabled}")
            cfg["enabled"] = body.enabled
            if body.enabled:
                cfg.pop("_operator_disabled", None)
            else:
                cfg["_operator_disabled"] = True
        if body.reset_instance_pin:
            # A pair confirmed out of band (ADR-2295) is pinned by a fingerprint the two operators
            # compared; clearing the pin would let the next verified response re-bind it to
            # whoever answers first. Re-pair instead.
            _opath0 = _origins_dir() / f"{endpoint_id}.json"
            _oob = cfg.get("attestation") == "attested_out_of_band"
            if not _oob and _opath0.exists():
                try:
                    _oob = json.loads(_opath0.read_text("utf-8")).get("attestation") == "attested_out_of_band"
                except (OSError, ValueError):
                    _oob = True   # unreadable: fail closed
            if _oob:
                raise HTTPException(
                    status_code=409,
                    detail="This pairing was confirmed out of band; its identity pin cannot be "
                           "reset. Remove the pairing and pair again.")
            changed.append("reset_instance_pin")
            for _k in ("instance_id", "_peer_instance_id", "_instance_id_pin_source",
                       "_instance_id_pinned_at", "_peer_bind_pub"):
                cfg.pop(_k, None)
            # The same binding lives on the origin (repeat-ack sender check).
            _opath = _origins_dir() / f"{endpoint_id}.json"
            if _opath.exists():
                try:
                    _ocfg = json.loads(_opath.read_text("utf-8"))
                    _had = [_ocfg.pop(_k, None) for _k in ("_peer_instance_id", "_peer_bind_pub")]
                    if any(v is not None for v in _had):
                        _write_secure(_opath, _ocfg)
                except (OSError, ValueError):
                    pass
        if body.default_ttl_s is not None:
            changed.append("default_ttl_s")
            cfg["default_ttl_s"] = body.default_ttl_s
        _write_secure(endpoint_path, cfg)
    # WHICH fields changed (patch_origin does the same): a pin reset must not read like a rename.
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="a2a.endpoint.updated",
        target_kind="a2a_endpoint",
        target_id=endpoint_id,
        trigger=",".join(changed) if changed else None,
    )
    return {
        "ok": True,
        "endpoint_id": endpoint_id,
        # A4-RESIDUAL: sanitize the echoed on-disk label (see patch_origin).
        "label": _clean_label(cfg.get("label") or "") or None,
        "url": cfg.get("url"),
        "enabled": cfg.get("enabled", True),
        "default_ttl_s": cfg.get("default_ttl_s"),
    }


# ── PUT /remote-trigger/endpoints/{endpoint_id}/gdpr-role (ADR-2294) ──


class EndpointGdprRoleRequest(BaseModel):
    """The operator's statement of who the partner behind an endpoint is, legally.

    Both fields are required: ``organisation`` (1 to 80 characters, no markup) and ``gdpr_role``.
    ``unset`` withdraws a stated role. Nothing here is inferred from the peer.
    """
    model_config = {"extra": "forbid"}
    organisation: str = Field(min_length=1, max_length=200)
    gdpr_role: Literal["controller", "processor", "joint", "unset"]

    @field_validator("organisation")
    @classmethod
    def _organisation(cls, v: str) -> str:
        try:
            return _endpoint_role.normalise_organisation(v)
        except _endpoint_role.EndpointRoleError as exc:
            raise ValueError(str(exc)) from exc


@router.put("/remote-trigger/endpoints/{endpoint_id}/gdpr-role", dependencies=[Depends(_require_host_session)])
def put_endpoint_gdpr_role(
    endpoint_id: str,
    body: EndpointGdprRoleRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Record the organisation and GDPR role of an outbound endpoint (friendship endpoints included).

    Audit-first through ``endpoint_role.set_endpoint_role``: ``federation.endpoint_role_set`` (endpoint
    id, role, actor) commits before the record changes. Data classified above public goes to an
    endpoint only once its role is stated (the outbound rule in ``RemoteTriggerSender.send``).
    """
    if (not endpoint_id or "/" in endpoint_id or "\\" in endpoint_id
            or ":" in endpoint_id or endpoint_id.startswith(".")):
        raise HTTPException(status_code=400, detail="invalid endpoint_id")
    actor = "console:" + (re.sub(r"[^A-Za-z0-9_\-]", "", str(rec.sid_fingerprint or ""))[:64] or "session")
    try:
        with _pair_lock:
            out = _endpoint_role.set_endpoint_role(
                endpoint_id, organisation=body.organisation, gdpr_role=body.gdpr_role, actor=actor,
                tenant_id=rec.tenant_id, endpoints_dir=_endpoints_dir(),
            )
    except _endpoint_role.EndpointNotFound as exc:
        raise HTTPException(status_code=404, detail=f"Endpoint {endpoint_id!r} not found") from exc
    except _ft.FriendshipLockBusy as exc:
        raise HTTPException(status_code=503, detail="Connection settings are busy - try again") from exc
    except _endpoint_role.EndpointRoleError as exc:
        # The values were validated above, so this is the audit write or an unreadable record.
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"ok": True, **out}

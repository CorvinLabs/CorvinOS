"""License token verifier — ADR-0092 M1.

Ed25519 public-key verification, session-token loading, and the central
get_limit() / assert_limit() API that enforcement call-sites use.

The private signing key lives in 1Password (op://CorvinLabs/…).
Only the PUBLIC key is here — it can verify but never forge tokens.

Token discovery order (first non-empty wins):
  1. CORVIN_LICENSE_KEY env var       (legacy / OSS single-token)
  2. ~/.config/corvin-voice/session.key   (auto-written by refresh daemon)
  3. <corvin_home>/global/license.key
  4. tenant.corvin.yaml::spec.license_key (per-tenant override — not yet wired)

In-process trust boundary (ADR-0139)
------------------------------------
This module's enforcement state — the module-level ``_ACTIVE_LICENSE`` name,
the ``assert_limit`` / ``is_feature_allowed`` callables, and the env-var
snapshots — lives in the adapter's own Python interpreter. ADR-0138 raised the
bar against *external* attacks (PYTHONPATH injection, env-var mutation after
boot, filesystem races). It does NOT — and cannot — protect against arbitrary
*in-process* Python code, which can rebind ``_ACTIVE_LICENSE`` to a forged
dict, reach the proxied dict via ``gc.get_referents()``, or rebind the imported
``_lic_assert_limit`` alias in the adapter module. ``MappingProxyType`` (see
``_freeze_license``) blocks casual item-assignment on the proxy but is NOT a
security boundary against gc-underlay or name-rebind.

ADR-0139 accepts this as a documented limitation (Option C) with compensating
controls — the bwrap sandbox keeps Forge tool code out of this interpreter, the
L10 path-gate blocks Python-file writes to license modules, and MCP servers
(which DO load in-process) require operator vetting. The out-of-process enforcer
(Option A) is the earmarked long-term fix. Do NOT add partial ``__setattr__``
hardening (Option B) here — it only mitigates name-rebind, leaves the gc vector
open, and creates a false sense of security (ADR-0139 § "What must NOT happen").
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

try:
    # Package context (operator.license.validator). NB: a bare
    # `import corvin_operator.license...` can never work — `operator` is a stdlib
    # module that shadows the repo dir — so consumers load this module
    # top-level (e.g. custom_layer_gate after inserting operator/license on
    # sys.path). A bare relative import then raised "no known parent package"
    # at import time, taking the WHOLE module down → custom-layer license
    # limit defaulted to free-tier even on a paid licence. Fall back to the
    # absolute import (limits.py is on sys.path in the top-level case).
    from .limits import FREE_TIER, TIER_RESOURCE_LIMITS, LicenseLimitError
    from .monotonic_time import check_clock_rollback
except ImportError:
    from limits import FREE_TIER, TIER_RESOURCE_LIMITS, LicenseLimitError  # type: ignore[no-redef]
    from monotonic_time import check_clock_rollback  # type: ignore[no-redef]

log = logging.getLogger("corvin.license")

_FORGE_PATHS_PRIVATE_NAME = "_corvin_license_forge_paths"


def _forge_paths_module() -> Any:
    """The path-resolver module that owns ``tenant_audit_chain`` — whatever ``paths`` is.

    ``paths`` is not one module: ``forge/forge/paths.py``, ``bridges/shared/paths.py`` and
    ``cowork/lib/paths.py`` all load under that bare name, and whichever directory is first on
    ``sys.path`` (or was imported first) owns ``sys.modules["paths"]``. The cowork one has no
    ``tenant_audit_chain``, so ``from paths import tenant_audit_chain`` raised ImportError in
    any process that had loaded it first — inside try-blocks, so every license audit record
    and the chain-DNA seeding silently did not happen there.

    A ``paths`` already loaded that HAS the resolver is used as is (same module every other
    chain writer in the process uses). Otherwise ``forge/forge/paths.py`` is loaded from its
    file under a private name; ``sys.modules["paths"]`` is never replaced.
    """
    mod = sys.modules.get("paths")
    if mod is not None and callable(getattr(mod, "tenant_audit_chain", None)):
        return mod
    mod = sys.modules.get(_FORGE_PATHS_PRIVATE_NAME)
    if mod is not None:
        return mod
    import importlib.util  # noqa: PLC0415
    src = Path(__file__).resolve().parents[1] / "forge" / "forge" / "paths.py"
    spec = importlib.util.spec_from_file_location(_FORGE_PATHS_PRIVATE_NAME, src)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the path resolver from {src}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_FORGE_PATHS_PRIVATE_NAME] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(_FORGE_PATHS_PRIVATE_NAME, None)
        raise
    return mod



def _log_non_numeric_limit(
    feature: str,
    limit: Any,
    exc: Exception,
    tier: str,
) -> None:
    """Emit a WARNING and raise LicenseLimitError for a malformed numeric limit."""
    log.warning(
        "license: assert_limit(%r) — limit value %r is not numeric (%s); "
        "treating as exceeded (fail-closed). Check SesT signing tool.",
        feature, limit, exc,
    )
    _audit("license.limit_exceeded", feature=feature, tier=tier)
    raise LicenseLimitError(feature, tier=tier)

# ── Public key (Ed25519 DER, base64url) ──────────────────────────────────────
# This is NOT a secret.  Anyone can read it; it only verifies, never signs.
# Replace with the real CorvinLabs public key before shipping.
# Placeholder value is a valid but non-functional Ed25519 public key.
CORVIN_PUBLIC_KEY_B64: str = (
    "MCowBQYDK2VwAyEARuefomX8OXo0fiWeu1iPqqCaKgz2B5eg/mOYXY0iEUs="
)

# FND-22: known shipped PLACEHOLDER operator keys. A build that never replaced
# CORVIN_PUBLIC_KEY_B64 must NOT verify operator tokens against it — if the
# matching private half is a known/test key, anyone could forge operator tokens.
# _verify_ed25519 fails closed (Free tier) when the active operator key is one
# of these. Replace with the real CorvinLabs key before shipping.
_PLACEHOLDER_OPERATOR_PUBKEYS: frozenset = frozenset({
    "MCowBQYDK2VwAyEARuefomX8OXo0fiWeu1iPqqCaKgz2B5eg/mOYXY0iEUs=",
})


def _make_operator_key_fn() -> "tuple[Any, Any]":
    """Capture operator public key + placeholder set in a closure.

    Reassigning CORVIN_PUBLIC_KEY_B64 or _PLACEHOLDER_OPERATOR_PUBKEYS at
    module scope has no effect on verification — both are snapshotted here at
    module load time.  Extracting them requires inspecting the closure cells,
    not a trivial attribute read.  (ADR-0144 / ADR-0139 defence-in-depth.)
    """
    _key = CORVIN_PUBLIC_KEY_B64
    _placeholders = _PLACEHOLDER_OPERATOR_PUBKEYS

    def _get_operator_key() -> str:
        return _key

    def _is_placeholder(k: str) -> bool:
        return k in _placeholders

    return _get_operator_key, _is_placeholder


_get_operator_pubkey_b64, _is_placeholder_key = _make_operator_key_fn()

# LIC-4: known shipped PLACEHOLDER / test session pubkeys. _is_placeholder_key
# guards ONLY the operator-key branches (kid absent / non-sess-lic); the
# sess-*/lic-* branches verify against SESSION_SERVER_KEY_RING with no such
# guard — so a build that ever shipped a placeholder/test key in the ring would
# grant the member tier to anyone holding the (public) test private half.
# Mirror the operator guard for the session branch. The current real sess-v1
# key is intentionally NOT listed here (it is a production key). The known
# shipped operator placeholder value is listed defensively: its private half is
# a well-known/test key, so it must never verify a session token either.
_PLACEHOLDER_SESSION_PUBKEYS: frozenset = frozenset({
    "MCowBQYDK2VwAyEARuefomX8OXo0fiWeu1iPqqCaKgz2B5eg/mOYXY0iEUs=",
})


def _make_session_placeholder_fn() -> "Any":
    """Closure-capture the placeholder session set (parity with the operator fn)."""
    _placeholders = _PLACEHOLDER_SESSION_PUBKEYS

    def _is_placeholder_session(k: "str | None") -> bool:
        return k is not None and k in _placeholders

    return _is_placeholder_session


_is_placeholder_session_key = _make_session_placeholder_fn()

# Server-issued session-permit signing key ring (ADR-0098 P3).
#
# Maps kid → DER-encoded Ed25519 public key (standard base64).
# Keys are rotated every 90 days.  During a rotation window BOTH the old and
# new keys are present so in-flight permits stay valid.  Remove an old key
# after its 90-day overlap period has expired.
#
# Rotation procedure (run on the Corvin-Features server):
#   1. python scripts/rotate_session_key.py  → prints new kid + public key
#   2. Add the new entry to SESSION_SERVER_KEY_RING in this file
#   3. Update CURRENT_SESSION_KID in Corvin-Features signing.py to the new kid
#   4. Ship a new CorvinOS release — old installs continue to work via the overlap
#   5. After 90 days: remove the old kid entry and push a maintenance release
#
# Any published "crack kit" that replaces sess-v1 stops working when the server
# starts signing with a new kid.  Old permits verify with the old key until removed.
SESSION_SERVER_KEY_RING: "types.MappingProxyType[str, str]" = types.MappingProxyType({
    "sess-v1": "MCowBQYDK2VwAyEAGd/9rorTQ+kWfYsablfa4eD6RYl1MKhANivIRjozCK4=",
    # "sess-v2": "<new key after first rotation>",  # add here during next rotation
})
# Frozen at module load — any attempt to add/replace a key raises TypeError.
# An in-process attacker who replaces a key here can validate forged tokens
# that bypass the canary entirely; MappingProxyType blocks that mutation path.

# Convenience alias — the primary key used by the current server.
SESSION_SERVER_PUBLIC_KEY_B64: str = SESSION_SERVER_KEY_RING["sess-v1"]

# Legacy licence-token kids that are DEFINED as aliases of a session key
# (ADR-0704 §2 key table: "lic-v1, ibc-v1 — legacy aliases of the sess-v1
# public key"). This is the only way a lic-* kid reaches a sess-* key.
_LIC_KID_ALIASES: "types.MappingProxyType[str, str]" = types.MappingProxyType({
    "lic-v1": "sess-v1",
})

_GRACE_PERIOD_SECONDS = 6 * 3600   # ADR-0098: reduced from 7d to 6h to match session TTL

# ── Module-level active licence (set once at boot) ───────────────────────────
_ACTIVE_LICENSE: dict[str, Any] | None = None
_LICENSE_LOADED_AT: float = 0.0

# ── Tamper-canary (ADR-0144 in-process hardening) ────────────────────────────
# A salted SHA-256 of _ACTIVE_LICENSE is computed every time the license is set.
# _verified_license() re-derives the hash and compares — any mutation via
# gc.get_referents() or name-rebind that forgets to update the canary is detected
# and falls back to FREE_TIER with a CRITICAL audit event.
# This is NOT a cryptographic guarantee against a determined in-process attacker
# (ADR-0139 § "in-process trust boundary") but it makes the attack multi-step and
# leaves a CRITICAL audit trail.
import hashlib as _hashlib
import json as _json
_ACTIVE_LICENSE_CANARY: "str | None" = None  # updated by _set_active_license()
# Sentinel for serialization failures on a non-None licence.
# Consistent failures compare equal (same sentinel = same object());
# a gc-mutation that changes serializability yields a different value → detected.
_CANARY_UNCOMPUTABLE: object = object()

# ── Reload rate limiter ───────────────────────────────────────────────────────
# Prevents rapid-cycle reload attacks via the console /license/apply endpoint.
#
# Serialised by _RELOAD_LOCK. reload_from_disk() mutates PROCESS-WIDE state
# (_ACTIVE_LICENSE and the OTA feature root key) and every authenticated console
# request reaches it through auth.py::_compute_lic_proof, so it genuinely runs
# concurrently on a busy console — a panel load fires ~10 requests at once. Two
# threads interleaving inside it left the throttle's own bookkeeping
# (_LAST_RELOAD_AT / _LAST_LOADED_TOKEN_HASH) inconsistent and let several
# reloads through the cooldown at once.
_RELOAD_LOCK = threading.RLock()
_LAST_RELOAD_AT: float = 0.0
_MIN_RELOAD_INTERVAL_SECONDS: float = 5.0
# Throttled reloads are AGGREGATED into ONE ``license.reload_throttled`` chain
# record per window (2026-09-07: per-call emission made this event 30% of the
# live chain — every console poll inside the 5 s cooldown wrote a record).
_THROTTLE_AUDIT_WINDOW_S: float = 300.0
_THROTTLED_SINCE_AUDIT: int = 0
_THROTTLE_WINDOW_STARTED_AT: float = 0.0
# Hash of the on-disk token content as of the last successful (non-throttled)
# reload. The throttle above only makes sense for redundant re-reads of the
# SAME content — reload_from_disk() is also called on every authenticated
# session op (auth.py::_compute_lic_proof "cheap to call per session op"), so
# throttling unconditionally silently swallows the one reload that actually
# matters: the explicit console "Apply Key" reload immediately after writing
# a NEW token, which in real usage almost always lands inside the cooldown
# window opened by an incidental per-request call moments earlier.
_LAST_LOADED_TOKEN_HASH: str | None = None
# Log the placeholder-operator-key state ONCE per process — it's a stable Free-tier
# config state, and logging it CRITICAL on every operator-token verification spammed
# the log (1500+ CRITICAL lines observed on a running instance) and drowned the real
# integrity signal. The fail-closed behaviour (return None) is unchanged.
_PLACEHOLDER_KEY_WARNED: bool = False

# ── Revocation fingerprint cache (ADR-0102 individual-token revocation) ──────
# Per-token revocation is checked against Corvin-Features /v1/licenses/revoked.
# The result is cached locally so a brief network outage at boot does not
# permanently deny a legitimate licence holder.
_FEATURES_BASE_URL_DEFAULT: str = "https://corvin-features-production.up.railway.app"
_REVOCATION_CACHE_TTL_SECONDS: float = 3600.0  # 1 hour
_REVOCATION_CLOCK_SKEW_S: float = 300.0
_REVOCATION_PAGE_LIMIT: int = 1000     # Corvin-Features default page size
_REVOCATION_MAX_PAGES: int = 200       # bound: 200k revocations  # cache ts may lead the clock by at most this
# Timestamp of the revocation list the current decision rests on (fresh fetch
# or cache), None when no list was obtained. Read by revocation_status_fresh().
_REVOCATION_LIST_TS: "float | None" = None
# Revocation fingerprints of the licence behind _ACTIVE_LICENSE (the active
# token + the licence JWT on disk), set on activation; see _licence_fps().
_ACTIVE_TOKEN_FP: "frozenset[str] | None" = None
# Monotonic time of the last FAILED revocation fetch (backoff for class N).
_REVOCATION_FETCH_FAILED_AT: float = float("-inf")  # no failure yet
_REVOCATION_FETCH_BACKOFF_S: float = 300.0
# Wall-clock end of the active licence's validity (exp, subscription end, or the
# grace end); None for a licence set without an exp (test seams only).
_ACTIVE_VALID_UNTIL: "float | None" = None

# ── Env-var snapshots — write-once at load_license_from_env() time ────────────
# ADR-0138 M1 C1/C2/C4: freeze path derivation so post-boot env mutations
# cannot redirect CORVIN_HOME / XDG_CONFIG_HOME / VOICE_AUDIT_PATH to an
# attacker-controlled directory.  All internal helpers use these instead of
# live os.environ reads once load_license_from_env() has been called.
_CORVIN_HOME_SNAPSHOT: "Path | None" = None
_CONFIG_DIR_SNAPSHOT: "Path | None" = None
_AUDIT_PATH_SNAPSHOT: "Path | None" = None
# (tier, DNA seed) last written to the chain as license.chain_dna_seeded. Those
# records (and the CLAG gate's audit.cit_issued) mark a licence TAKING EFFECT, so
# they are written only when this changes. reload_from_disk() runs on every
# authenticated console request (one per 5 s throttle window); re-seeding the
# same token wrote ~1 350 identical records/hour on 2026-09-26.
_LAST_SEEDED_STATE: "tuple[str, str] | None" = None
_LICENSE_INITIALIZED: bool = False  # ADR-0138 M1 F2: idempotency guard
# Set when the first load_license_from_env() has RETURNED (``_LICENSE_INITIALIZED``
# is set at its START). Readers use it to wait for a load in progress.
_LICENSE_LOAD_DONE: bool = False

# ADR-0138 review: snapshot CORVIN_INTEGRATION_TEST at module import time so
# post-boot os.environ mutations cannot satisfy the force=True escape-hatch guard.
_INTEGRATION_TEST_SNAP: bool = bool(os.environ.get("CORVIN_INTEGRATION_TEST"))

# ADR-0144 Fix B1 (validator parity): snapshot CORVIN_FEATURES_URL + CORVIN_TEST_MODE
# at import time and honour the env override ONLY under CORVIN_TEST_MODE=1. The
# revocation endpoint (_fetch_revoked_fps) is an enforcement path: a post-boot
# CORVIN_FEATURES_URL mutation must NOT be able to redirect it to a dead/mock host
# and nullify ADR-0102 per-token revocation (the sole server-side kill switch for a
# cancelled/charged-back subscription's still-unexpired token). Mirrors the hardening
# already applied in session_refresh._features_server / mcp_server / corvin_a2a.
_TEST_MODE_SNAPSHOT: str = os.environ.get("CORVIN_TEST_MODE", "")
_FEATURES_URL_SNAPSHOT: str = os.environ.get("CORVIN_FEATURES_URL", _FEATURES_BASE_URL_DEFAULT)


def _features_base_url() -> str:
    """Return the Corvin-Features base URL (trailing slash stripped).

    The CORVIN_FEATURES_URL override is accepted ONLY under CORVIN_TEST_MODE=1
    (both snapshotted at import); in production the hardcoded default is used so
    a post-boot env mutation cannot redirect an enforcement fetch to an
    attacker-controlled endpoint. Parity with session_refresh._features_server().
    """
    if _TEST_MODE_SNAPSHOT == "1":
        return _FEATURES_URL_SNAPSHOT.rstrip("/")
    return _FEATURES_BASE_URL_DEFAULT.rstrip("/")


def _corvin_home_resolved() -> "Path":
    """Resolve the runtime home: CORVIN_HOME env → repo marker (<repo>/.corvin)
    → ~/.corvin. Mirrors forge.paths.corvin_home() so the license layer agrees
    with every other reader/writer when run from a repo checkout WITHOUT a
    CORVIN_HOME env (the license key was otherwise looked up under ~/.corvin
    while the rest of the system used <repo>/.corvin) — path-audit 2026-06-25
    #MED1. The import-time snapshot still wins for the ADR-0139 redirect
    guarantee; this only fixes WHICH home is snapshotted/falled-back to."""
    env = os.environ.get("CORVIN_HOME", "").strip()
    if env:
        return Path(os.path.expanduser(os.path.expandvars(env)))
    here = Path(__file__).resolve()
    for parent in [here, *here.parents]:
        if (parent / ".corvin_repo").exists() or (parent / "plugins").is_dir():
            return parent / ".corvin"
    return Path.home() / ".corvin"


def _freeze_license(obj: Any) -> Any:
    """Recursively wrap dicts in MappingProxyType to raise the bar on mutation.

    ADR-0138 M1 F1 blocks the casual mutation path: a read-only proxy makes
    ``validator._ACTIVE_LICENSE["tier"] = "enterprise"`` raise ``TypeError``.

    This is NOT a security boundary (ADR-0139). ``MappingProxyType`` does not
    seal the underlying dict against ``gc.get_referents()``, and the proxy can
    be replaced wholesale via a name-rebind (``validator._ACTIVE_LICENSE = {...}``).
    Both remain reachable by any in-process Python code and are accepted
    limitations under ADR-0139's in-process trust boundary (see module docstring).
    Do not represent this freeze as protection against in-process attackers.
    """
    if isinstance(obj, dict):
        return types.MappingProxyType({k: _freeze_license(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(_freeze_license(item) for item in obj)
    return obj


def _unproxy(obj: Any) -> Any:
    """Recursively materialise MappingProxyType/tuple back to dict/list for hashing."""
    if isinstance(obj, types.MappingProxyType):
        return {k: _unproxy(v) for k, v in obj.items()}
    if isinstance(obj, tuple):
        return [_unproxy(i) for i in obj]
    return obj


def _make_compute_canary() -> "Any":
    """Build the canary function with the salt captured in a closure.

    The salt is NOT exposed as a module-level attribute.  Reading it requires
    inspecting _compute_canary.__closure__[N].cell_contents — more effort than
    the trivial ``license.validator._CANARY_SALT`` attribute read that would be
    needed if the salt were module-level.  This raises the practical bar for
    in-process attacks without changing the fundamental ADR-0139 trust boundary.

    ADR-0139 accepted in-process boundary
    ─────────────────────────────────────
    Any Python code running in the adapter's interpreter can bypass the canary
    by rebinding one or more of the following module-level names.  These vectors
    are explicitly accepted; the compensating controls are L10 path-gate, bwrap
    (Forge tools never run in-process), and mandatory MCP-server vetting.

      • ``_compute_canary``      — rebinding to ``lambda x: _ACTIVE_LICENSE_CANARY``
                                  makes the canary check trivially pass for any
                                  value of ``_ACTIVE_LICENSE`` (2-rebind bypass;
                                  does NOT require knowledge of the closure salt).
      • ``_verified_license``   — 1-rebind bypass of ALL public enforcement APIs
                                  (get_limit, assert_limit, active_tier, …).
      • ``assert_limit``        — 1-rebind bypass of the enforcement gate used by
                                  flow_runner and remote_trigger_receiver.
      • ``get_limit``           — 1-rebind bypass of per-feature limit lookup.
      • ``FREE_TIER``           — 1-rebind bypass of the free-tier fallback; also
                                  reachable via gc.get_referents(FREE_TIER) mutation.
      • ``TIER_RESOURCE_LIMITS``— 1-rebind bypass of tier-level defaults.
      • ``_GRACE_PERIOD_SECONDS``— 1-rebind allows permanently accepting expired tokens.
      • ``_get_operator_pubkey_b64``— 1-rebind lets attacker-signed JWTs pass Ed25519.
      • ``_is_placeholder_key`` — 1-rebind deactivates the placeholder-key guard.
      • ``_LICENSE_INITIALIZED`` — 1-rebind (to False) re-enables load_license_from_env,
                                  allowing env-var token injection after boot.
      • ``SESSION_SERVER_KEY_RING``— gc.get_referents mutation can inject an attacker
                                  Ed25519 key into the key ring for SesT verification.

    This list is the authoritative acceptance record for ADR-0139.  No individual
    countermeasure exists for any entry above; the out-of-process enforcer (Option A
    in ADR-0139) is the only structural fix — not yet implemented.
    """
    _salt = os.urandom(32)   # closure-captured; not accessible as a module attr

    def _compute(lic: Any) -> "str | object | None":
        """Derive a salted SHA-256 fingerprint of the active licence dict.

        Returns None when lic is None (no licence loaded = canary not applicable).
        Returns _CANARY_UNCOMPUTABLE when serialization fails for a non-None
        licence — consistent failures compare equal; a gc-mutation that changes
        serializability yields a different value and is detected.
        """
        if lic is None:
            return None
        try:
            raw = _json.dumps(_unproxy(lic), sort_keys=True, default=str).encode()
            return _hashlib.sha256(_salt + raw).hexdigest()
        except Exception:  # noqa: BLE001
            return _CANARY_UNCOMPUTABLE

    return _compute


_compute_canary = _make_compute_canary()


def _set_active_license(raw: "dict[str, Any] | None", token: "str | None" = None) -> None:
    """Atomically set _ACTIVE_LICENSE and its tamper-canary.

    ALWAYS call this instead of assigning _ACTIVE_LICENSE directly — the canary
    must stay in sync with the value or get_limit() detects tampering, falls back
    to FREE_TIER, and emits a CRITICAL audit event.

    ``token`` (the signed token the claims came from) records the revocation
    fingerprint of the active licence; the claims' ``exp`` (plus the session
    permit grace window when already past) and ``subscription_active_until``
    record when it stops being valid, so a long-running process drops to Free
    at that moment instead of at its next restart.
    """
    global _ACTIVE_LICENSE, _ACTIVE_LICENSE_CANARY, _ACTIVE_TOKEN_FP, _ACTIVE_VALID_UNTIL
    _ACTIVE_TOKEN_FP = _licence_fps(token) if (raw is not None and token) else None
    _ACTIVE_VALID_UNTIL = _valid_until(raw) if raw is not None else None
    if raw is not None:
        try:
            _ACTIVE_LICENSE = _freeze_license(raw)
        except RecursionError:
            # A crafted JWT with ~500 levels of nesting triggers Python's recursion
            # limit in _freeze_license / _unproxy.  Reject the token rather than
            # crashing and locking the process at free-tier permanently.
            log.warning(
                "license: token payload nesting exceeds recursion limit — "
                "rejected (ADR-0144 F-05).  Free tier active."
            )
            _ACTIVE_LICENSE = None
    else:
        _ACTIVE_LICENSE = None
    if _ACTIVE_LICENSE is None:
        _ACTIVE_TOKEN_FP = None
        _ACTIVE_VALID_UNTIL = None
    _ACTIVE_LICENSE_CANARY = _compute_canary(_ACTIVE_LICENSE)


def _valid_until(claims: "dict[str, Any]") -> "float | None":
    """Wall-clock end of validity for a set of claims (None = no exp claim)."""
    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    end = float(exp)
    if end < time.time() and claims.get("type") == "session_permit":
        end += _GRACE_PERIOD_SECONDS  # activated inside the permit grace window
    sal = claims.get("subscription_active_until")
    if isinstance(sal, (int, float)) and not isinstance(sal, bool):
        end = min(end, float(sal))
    return end


# ── Audit helper ─────────────────────────────────────────────────────────────

def _audit(event_type: str, **details: Any) -> None:
    """Emit a licence event to the L16 hash-chained audit log.

    Best-effort: never raises.  Allowed fields: tier, jti (8 chars), feature,
    limit_value, requested_value.  Never log the full token string.
    """
    try:
        _here = Path(__file__).resolve()
        shared = _here.parents[2] / "bridges" / "shared"
        if str(shared) not in sys.path:
            sys.path.insert(0, str(shared))
        from audit import audit_event  # type: ignore[import]
        # audit_event is (event_type, *, details=..., severity=..., channel=...):
        # it has NO domain kwargs. Forwarding tier/jti/feature/reason/... as bare
        # kwargs raises TypeError, which the except below would SILENTLY SWALLOW —
        # dropping every license-enforcement audit event that carries a detail
        # field (invalid/expired/over-limit/device-mismatch/...). Pass the domain
        # fields via details= instead (audit_event strips reserved keys itself).
        # Severity comes from the _VOICE_EVENT_SEVERITY registry per event_type.
        # R6 #7: canonicalize the tier at this single chokepoint so EVERY license
        # audit event surfaces the canonical tier (member/free) into the L16
        # chain, never a raw legacy name like "universal". Fixes ~10 call sites at
        # the root instead of per-site.
        _det = dict(details)
        if _det.get("tier"):
            try:
                _det["tier"] = canonical_tier(str(_det["tier"]))
            except Exception:  # noqa: BLE001
                pass
        audit_event(event_type, details=_det)
    except Exception:  # noqa: BLE001
        log.debug("license audit emit failed (non-fatal): %s", event_type)


def _engage_tamper_response(reason: str) -> None:
    """Fire the ADR-0154 M4 (compliant) tamper response. Best-effort, never raises."""
    try:
        from .tamper_response import engage as _tr_engage
        _tr_engage(reason)
    except Exception:  # noqa: BLE001
        log.debug("tamper_response engage failed (non-fatal)")


def _set_feature_root_key(license_jwt: "str | None") -> None:
    """Install the ADR-0154 OTA feature root key. Best-effort, never raises.

    Mirrors the LSAD chain-DNA seeding: a paid token installs the paid root,
    no token installs the public free-tier root. The lattice keeps working with
    stable keys on free tier, so M3 sessions / M5 path-gate never break when no
    license is present.
    """
    try:
        from .feature_lattice import set_feature_root_key as _fl_set
        _fl_set(license_jwt)
    except Exception:  # noqa: BLE001
        log.debug("feature_lattice root-key install failed (non-fatal)")


# ── Token verification ────────────────────────────────────────────────────────

def _b64_decode(s: str) -> bytes:
    pad = s + "==" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(pad)


def _verify_ed25519(token: str) -> dict[str, Any] | None:
    """Verify an Ed25519-signed CORVIN token and return the claims, or None.

    Key selection (ADR-0095 M1 / ADR-0098 P3 / ADR-0102, CVE-CORVIN-003 — see
    the inline routing comment below for the authoritative table):
      kid absent       → CORVIN_PUBLIC_KEY_B64 (operator-issued tokens)
      kid "sess-*"     → SESSION_SERVER_KEY_RING (server session permits)
      kid "lic-*"      → SESSION_SERVER_KEY_RING (server license JWTs; falls
                         back to "sess-v1" when the exact kid is absent)
      any other value  → CORVIN_PUBLIC_KEY_B64 (legacy operator tokens)

    Revoked kids (from the trust manifest) are rejected before signature
    verification; for lic-* tokens the resolved fallback kid is also checked.
    """
    try:
        from cryptography.exceptions import InvalidSignature  # type: ignore
    except ImportError:
        log.warning(
            "license: 'cryptography' package not installed — "
            "token verification disabled, Free tier applies."
        )
        return None

    if not isinstance(token, str) or not token.startswith("CORVIN-"):
        return None
    raw = token[len("CORVIN-"):]
    parts = raw.split(".")
    if len(parts) != 3:
        return None
    header_b64, payload_b64, sig_b64 = parts

    # Decode header first to determine which key to use.
    try:
        header = json.loads(_b64_decode(header_b64))
        kid = header.get("kid")  # no default — absent kid routes to operator key (CVE-CORVIN-003)
    except Exception:  # noqa: BLE001
        return None
    # A non-string or empty kid is refused here, before any routing (R3-A6): it
    # used to raise AttributeError at kid.startswith, after the reload had already
    # updated its token hash.
    if kid is not None and (not isinstance(kid, str) or not kid):
        return None

    # Key routing (ADR-0098 P3 + ADR-0102, CVE-CORVIN-003):
    #   kid absent       → CORVIN_PUBLIC_KEY_B64 (operator-issued tokens from signer.py)
    #   kid "sess-*"     → SESSION_SERVER_KEY_RING (server session permits)
    #   kid "lic-*"      → SESSION_SERVER_KEY_RING (server license JWTs, same keypair)
    #   any other value  → CORVIN_PUBLIC_KEY_B64 (legacy operator tokens)
    # ADR-0139: initialise before the branch chain so the revocation check below
    # never hits UnboundLocalError. Without this default the sess-* branch left
    # the name unbound; the resulting error was swallowed by the broad except
    # around the revocation check, silently skipping revocation for the most
    # common token type (server session permits) — a revocation bypass.
    _extra_revocation_kid = None
    if kid is None:
        pub_key_b64 = _get_operator_pubkey_b64()
    elif kid.startswith("sess-"):
        pub_key_b64 = SESSION_SERVER_KEY_RING.get(kid)
        if pub_key_b64 is None:
            log.warning("license: unknown session key kid=%r — key ring may need update", kid)
            return None
        # LIC-4: refuse a placeholder/test session key — mirrors the operator guard.
        if _is_placeholder_session_key(pub_key_b64):
            log.critical(
                "license: session key kid=%r is a SHIPPED PLACEHOLDER/test key — "
                "refusing to verify session tokens (Free tier).", kid,
            )
            _audit("license.invalid_token", reason="placeholder_session_key")
            return None
    elif kid.startswith("lic-"):
        # ADR-0704 §2: a lic-* kid never resolves to sess-* by default. Only the
        # explicitly listed legacy alias (lic-v1 = the sess-v1 public key) does;
        # any other lic-* kid must be present in the ring itself. The former
        # catch-all fallback let ANY "lic-<anything>" verify against sess-v1.
        # Version-exact: lic-vN is the licence-token name of the sess-vN key
        # (Corvin-Features derives it from CURRENT_SESSION_KID), so a rotation
        # that adds sess-v2 to the ring also accepts lic-v2 — but lic-v2 never
        # falls back to sess-v1 (review 2026-11-27 R2-A7).
        _alias = _LIC_KID_ALIASES.get(kid)
        if _alias is None:
            _m = re.fullmatch(r"lic-v(\d+)", kid)
            if _m:
                _alias = f"sess-v{_m.group(1)}"
        pub_key_b64 = SESSION_SERVER_KEY_RING.get(kid) or (
            SESSION_SERVER_KEY_RING.get(_alias) if _alias else None
        )
        if pub_key_b64 is None:
            log.warning("license: unknown licence key kid=%r — key ring may need update", kid)
            _audit("license.invalid_token", reason="unknown_kid")
            return None
        # LIC-4: refuse a placeholder/test session key — mirrors the operator guard.
        if _is_placeholder_session_key(pub_key_b64):
            log.critical(
                "license: lic-* token resolved to a SHIPPED PLACEHOLDER/test session "
                "key (kid=%r) — refusing to verify (Free tier).", kid,
            )
            _audit("license.invalid_token", reason="placeholder_session_key")
            return None
        # ADR-0138 review: if lic-* fell back to sess-v1, track both so the
        # revocation check below also tests the resolved key identity.
        _extra_revocation_kid = None if kid in SESSION_SERVER_KEY_RING else _alias
    else:
        pub_key_b64 = _get_operator_pubkey_b64()

    # A2 (ADR-0138 M6): check revoked_kids from trust manifest.
    # A stale revocation list can only MISS new revocations, never legitimately
    # un-revoke a kid — so honour the last-known list regardless of staleness.
    # ADR-0138 review: for lic-* tokens that fall back to sess-v1, also check
    # "sess-v1" against revoked_kids — otherwise rotating to a "lic-FORGED" kid
    # permanently bypasses revocation of the underlying sess-v1 key.
    if kid is not None:
        try:
            # The union of every kid any verified manifest ever revoked
            # (manifest.revoked_kids) — a rollback or a stale cache cannot
            # un-revoke a kid (review 2026-11-27 A4).
            from .manifest import revoked_kids as _rkids
            _rk = _rkids(_CORVIN_HOME_SNAPSHOT)
            _kids_to_check = {kid}
            if _extra_revocation_kid is not None:
                _kids_to_check.add(_extra_revocation_kid)
            if _kids_to_check & _rk:
                log.warning(
                    "license: kid=%r (resolved: %s) in manifest revoked_kids — rejecting token",
                    kid, sorted(_kids_to_check),
                )
                _audit("license.invalid_token")
                return None
        except Exception as _e_rev:  # noqa: BLE001
            # P2-B (security review 2026-06-18): emit a WARNING when the
            # revocation manifest is unreachable. A persistent failure may
            # indicate a network block intended to keep a revoked token alive.
            log.warning(
                "license: revocation manifest unavailable (%s) — "
                "continuing with stale/empty list; new revocations may be missed",
                type(_e_rev).__name__,
            )

    # FND-22: refuse a placeholder operator key — a build that shipped it
    # unchanged must not accept operator tokens (potential forgery vector).
    if _is_placeholder_key(pub_key_b64):
        global _PLACEHOLDER_KEY_WARNED  # noqa: PLW0603
        if not _PLACEHOLDER_KEY_WARNED:
            log.critical(
                "license: operator public key is the SHIPPED PLACEHOLDER — refusing "
                "to verify operator tokens (Free tier). Set CORVIN_PUBLIC_KEY_B64 to "
                "the real CorvinLabs key. (logged once per process)"
            )
            _PLACEHOLDER_KEY_WARNED = True
        return None

    try:
        from cryptography.hazmat.primitives.serialization import load_der_public_key
        pub = load_der_public_key(_b64_decode(pub_key_b64))
        signing_input = f"{header_b64}.{payload_b64}".encode()
        sig = _b64_decode(sig_b64)
        pub.verify(sig, signing_input)
    except (InvalidSignature, Exception):  # noqa: BLE001
        return None

    try:
        claims = json.loads(_b64_decode(payload_b64))
    except Exception:  # noqa: BLE001
        return None

    return claims


def _check_instance_id_bound(claims: dict[str, Any]) -> bool:
    """Return True when the token's instance_id_bound matches the local installation.

    A licence may embed ``limits.instance_id_bound`` (legacy) or the ADR-0704
    §4.5 ``instance_id`` claim to enforce one installation per seat. If neither
    claim is present the token is not bound to an installation.

    Fail-closed: if the local instance_id cannot be read the binding check
    fails and the caller degrades to Free tier.

    Two claim shapes bind a token to an installation and BOTH are enforced
    when present: the legacy ``limits.instance_id_bound`` and the ADR-0704
    §4.5 licence-JWT claim ``instance_id`` (top level, in clear). Reading only
    the legacy name left a contract-conformant licence JWT unbound.
    """
    _limits = claims.get("limits")
    _legacy = _limits.get("instance_id_bound") if isinstance(_limits, dict) else None
    _adr = claims.get("instance_id")
    bound_ids = [b for b in (_legacy, _adr) if b is not None]
    if not bound_ids:
        return True  # not bound — valid on any installation
    if not all(isinstance(b, str) and b for b in bound_ids):
        return False  # a present but malformed binding claim never passes
    try:
        corvin_home = _CORVIN_HOME_SNAPSHOT or _corvin_home_resolved()
        iid_file = corvin_home / "global" / "instance_id.json"
        if not iid_file.exists():
            return False  # no instance_id on record → reject binding
        # ADR-0138 M3 D1: world/group-readable instance_id.json indicates possible
        # tampering — reject binding check rather than trusting a potentially
        # attacker-controlled UUID. Skipped on Windows: NTFS has no POSIX
        # group/other bits, so st_mode reports a permissive-looking value there
        # regardless of the file's real ACLs — this would reject every bound
        # licence on every Windows install.
        if not sys.platform.startswith("win") and iid_file.stat().st_mode & 0o077:
            log.warning("license: instance_id.json has permissive mode — possible tamper, rejecting binding")
            _audit("license.instance_id_mode_error")
            return False
        data: dict[str, Any] = json.loads(iid_file.read_text(encoding="utf-8"))
        local_id: str = data.get("instance_id", "")
        if not isinstance(local_id, str) or not local_id:
            return False
        return all(hmac.compare_digest(local_id, b) for b in bound_ids)
    except Exception:  # noqa: BLE001
        return False  # cannot verify → reject


def _device_fp_module() -> Any:
    """Import the sibling ``device_fp`` module under whichever name this
    package was loaded as (``license.*`` or ``corvin_operator.license.*``).

    A bare ``from device_fp import ...`` only worked when the package directory
    itself happened to be on ``sys.path``; in a package import it raised
    ModuleNotFoundError and every device-bound session permit was rejected.
    """
    try:
        from . import device_fp as _m  # type: ignore[no-redef]
        return _m
    except ImportError:
        import device_fp as _m  # type: ignore[no-redef]
        return _m


def _local_device_fp() -> str:
    """Compute device fingerprint from hardware.

    Delegates to device_fp.compute_device_fp() — single source of truth
    shared with sob.py and session_refresh.py (FND-LIC-07 fix).
    """
    return _device_fp_module().compute_device_fp()


def _check_device_fp(claims: dict[str, Any]) -> bool:
    """Return True when the session permit's device_fp matches this machine.

    If the permit contains no device_fp claim (pre-ADR-0098 subscriptions or
    free-tier tokens) the check is skipped and True is returned.
    Fail-closed: if the local fingerprint cannot be computed, returns False.

    The ADR-0700 §1 / ADR-0704 §4.5 claim ``device_fp_hash`` (domain-separated
    machine-identity hash) is enforced whenever a token carries it, on every
    token type; the legacy ``device_fp`` claim is enforced as before. A token
    carrying both must match both.
    """
    if "device_fp_hash" in claims:
        _want = claims.get("device_fp_hash")
        try:
            _have = _device_fp_module().compute_device_fp_hash()
            _ok = (isinstance(_want, str) and bool(_want)
                   and hmac.compare_digest(_want, _have))
        except Exception as exc:  # noqa: BLE001 — cannot compute → reject
            log.warning("license: device_fp_hash check failed (%s) — Free tier active.", exc)
            _ok = False
        if not _ok:
            _audit(
                "license.device_fp_mismatch",
                jti=str(claims.get("jti", ""))[:8],
                tier=claims.get("tier", ""),
            )
            return False
        if not claims.get("device_fp"):
            return True
    permit_device_fp: str | None = claims.get("device_fp")
    if not permit_device_fp:
        # member is single-device (ADR-0098), but ONLY the device-bound
        # session_permit carries device_fp. The long-lived emailed
        # type:"license" entitlement token is NOT device-bound by design and
        # never carries one — failing it closed wrongly rejected EVERY legitimate
        # member license (review R1 #14, cross-repo: Corvin-Features mints
        # type:"license" without device_fp). Scope the member fail-closed to the
        # session_permit, where absent device_fp really is an issuance bug.
        # Compare the CANONICAL tier (review R1 #12): a legacy tier="universal"
        # session_permit canonicalizes to "member" and must NOT bypass the
        # single-device binding (the literal "member" check let it through).
        #
        # HIGH-001 (commit 343b8b5b) extended this gate to type:"license" as a
        # "device binding asymmetry" fix and was REVERTED on 2026-09-14: the
        # asymmetry is the token LIFECYCLE, not a hole. Corvin-Features mints the
        # emailed entitlement in license_issuance._make_license_jwt() with exactly
        # {type,tier,customer_id,customer_fp,seat,order_fp} and never a device_fp —
        # the device is unknown at purchase time. The device identity first exists
        # at /v1/subscriptions/activate, which takes that license JWT PLUS a
        # machine_fp and mints the device-bound session_permit; seat enforcement
        # lives there (SubscriptionStore.activate → DeviceAlreadyBound). Demanding
        # the claim one step earlier does not make member single-device, it makes it
        # zero-device: every paying member was rejected at "Apply Key", and because
        # the console writes license.key only after this check passes, the key could
        # never be stored, so session_refresh never had a token to activate with —
        # the gate locked out the only path that could have produced a device_fp.
        # Same failure class as wiring user_backend deny into the credential-less
        # local-login path (see CLAUDE.md). Keep the fail-closed gate on the
        # session_permit, where an absent device_fp really is an issuance bug.
        if (canonical_tier(str(claims.get("tier", ""))) == "member"
                and claims.get("type") == "session_permit"):
            log.warning(
                "license: member-tier %s missing device_fp claim — "
                "expected device binding per ADR-0098. Free tier active.",
                claims.get("type", "unknown"),
            )
            _audit(
                "license.device_fp_missing",
                jti=str(claims.get("jti", ""))[:8],
                tier="member",
                token_type=claims.get("type", "unknown"),
            )
            return False
        return True  # emailed license / legacy non-device-bound token — valid on any machine
    try:
        import hmac as _hmac
        local_fp = _local_device_fp()
        match = _hmac.compare_digest(permit_device_fp, local_fp)
        if not match:
            log.warning(
                "license: session permit device_fp mismatch — "
                "this permit was issued for a different device. Free tier active."
            )
            _audit(
                "license.device_fp_mismatch",
                jti=str(claims.get("jti", ""))[:8],
                tier=claims.get("tier", ""),
            )
        return match
    except Exception as exc:
        log.warning("license: device_fp check failed (%s) — Free tier active.", exc)
        return False


def _fetch_revoked_fps_uncached(force: bool = False) -> list[str] | None:
    """Fetch the per-token fingerprint revocation list from Corvin-Features.

    Returns the list of revoked token fingerprints on success, or None when
    the endpoint is unreachable and no usable cache exists.  The result is
    written to a local cache file so the last-known revocation list survives
    process restarts and brief network outages.

    Individual token revocation (ADR-0102): Corvin-Features adds a SHA-256[:32]
    fingerprint to GET /v1/licenses/revoked on subscription cancellation.  The
    trust manifest checks key-level (kid) revocation; this function checks the
    per-token level so a cancelled subscription cannot be used until the signing
    key is rotated.
    """
    import urllib.request as _urllib_req  # stdlib — no extra deps
    import urllib.error as _urllib_err

    global _REVOCATION_LIST_TS
    corvin_home = _CORVIN_HOME_SNAPSHOT or _corvin_home_resolved()
    cache_dir = corvin_home / "global" / "license"
    cache_file = cache_dir / ".revoked_fps_cache.json"

    # Try to serve from a fresh-enough cache first (skipped when ``force``).
    cached = _read_revocation_cache(cache_file)
    if not force and cached is not None:
        fps_c, ts_c = cached
        if time.time() - ts_c < _REVOCATION_CACHE_TTL_SECONDS:
            _REVOCATION_LIST_TS = ts_c
            _set_fetch_outcome(True)
            return fps_c

    # Fetch a fresh list from Corvin-Features. Enforcement path: the base URL is
    # test-mode-gated + import-snapshotted (see _features_base_url) so a post-boot
    # CORVIN_FEATURES_URL mutation cannot redirect revocation to a mock/dead host.
    base_url = _features_base_url()
    try:
        # Keyset-paginated (Corvin-Features FEAT-B2: since + since_id, next_since
        # + next_id). One un-paged request saw only the oldest page, so every
        # newer revocation was invisible once the list outgrew it (review
        # 2026-11-27 R2-A4). Bounded: a list longer than the page cap is
        # treated as unusable (fail-closed for class N), never as complete.
        from urllib.parse import urlencode as _urlencode
        fps = []
        since, since_id = 0, None
        for _page in range(_REVOCATION_MAX_PAGES):
            q = {"since": since, "limit": _REVOCATION_PAGE_LIMIT}
            if since_id is not None:
                q["since_id"] = since_id
            url = f"{base_url}/v1/licenses/revoked?{_urlencode(q)}"
            with _urllib_req.urlopen(url, timeout=5) as resp:  # noqa: S310 (http allowed for internal endpoint)
                data = json.loads(resp.read())
            page = data.get("revoked") if isinstance(data, dict) else None
            # A malformed answer is NOT "nothing is revoked" — treat it as no answer.
            if not isinstance(page, list) or not all(isinstance(x, str) for x in page):
                raise ValueError("malformed revocation list")
            fps.extend(page)
            nxt = data.get("next_since")
            if nxt is None:
                break
            since, since_id = nxt, data.get("next_id")
        else:
            raise ValueError("revocation list exceeds the page cap")
        fps = sorted(set(fps))
        now_ts = time.time()
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            # Atomic: a concurrent reader never sees a torn file (R3-A5).
            _tmp = cache_file.with_name(f".revoked_fps_cache.{os.getpid()}.tmp")
            _tmp.write_text(json.dumps({"ts": now_ts, "fps": fps}), encoding="utf-8")
            os.replace(_tmp, cache_file)
        except Exception:
            pass
        _REVOCATION_LIST_TS = now_ts
        _set_fetch_outcome(True)
        return list(fps)
    except Exception as exc:
        _set_fetch_outcome(False)
        log.warning(
            "license: revocation list unavailable (%s) — using stale cache if available",
            type(exc).__name__,
        )
        # Fall back to the stale cache. Its real age is recorded, so a caller
        # that needs a FRESH list (class N, see revocation_status_fresh) can
        # refuse it; class L accepts it (ADR-0700 §3: an authority outage never
        # affects features on the member's own machine).
        if cached is not None:
            _REVOCATION_LIST_TS = cached[1]
            return cached[0]
        _REVOCATION_LIST_TS = None
        return None  # no cache, no network → caller decides


_REVOC_FETCH_LOCK = threading.RLock()
_LAST_FETCH_OK: bool = True


def _set_fetch_outcome(ok: bool) -> None:
    global _LAST_FETCH_OK
    _LAST_FETCH_OK = ok


def _fetch_revoked_fps(force: bool = False) -> list[str] | None:
    """The revocation list, fetched at most once per backoff window.

    One lock covers the fetch AND the timestamp it sets, so a caller always
    reads the timestamp of the list it was given (review 2026-11-27 R3-A10).
    After a failed fetch no further network call is made for
    _REVOCATION_FETCH_BACKOFF_S (R3-A4): a blackholed authority costs one
    timeout per window, not one per licence read under _RELOAD_LOCK.
    """
    global _REVOCATION_FETCH_FAILED_AT
    with _REVOC_FETCH_LOCK:
        if time.monotonic() - _REVOCATION_FETCH_FAILED_AT < _REVOCATION_FETCH_BACKOFF_S:
            corvin_home = _CORVIN_HOME_SNAPSHOT or _corvin_home_resolved()
            cached = _read_revocation_cache(corvin_home / "global" / "license" / ".revoked_fps_cache.json")
            if cached is not None:
                global _REVOCATION_LIST_TS
                _REVOCATION_LIST_TS = cached[1]
                return list(cached[0])
            return None
        result = _fetch_revoked_fps_uncached(force=force)
        if not _LAST_FETCH_OK:
            _REVOCATION_FETCH_FAILED_AT = time.monotonic()
        return result


def _read_revocation_cache(cache_file: Path) -> "tuple[list[str], float] | None":
    """(fps, ts) from the local revocation cache, or None when absent/unusable.

    A timestamp in the future (beyond clock skew) or a non-list body is rejected:
    either would otherwise make a hand-edited cache look fresh forever.
    """
    try:
        if not cache_file.exists():
            return None
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        ts = float(cached.get("ts", 0))
        fps = cached.get("fps", [])
        if not isinstance(fps, list) or not all(isinstance(x, str) for x in fps):
            return None
        if ts <= 0:
            return None
        if ts > time.time() + _REVOCATION_CLOCK_SKEW_S:
            # Future-dated (clock rollback or a bad write): its revoked fps still
            # count — a revocation never becomes invalid — but its age is unknown,
            # so the caller must refetch (age 0 = stale). Review 2026-11-27 R3-A5.
            return list(fps), 0.0
        return list(fps), ts
    except Exception:  # noqa: BLE001
        return None


def _token_fp(token: str) -> str:
    """The per-token revocation fingerprint (SHA-256[:32]) Corvin-Features lists."""
    import hashlib as _hl_fp
    return _hl_fp.sha256(token.encode()).hexdigest()[:32]


def _licence_fps(token: str) -> "frozenset[str]":
    """Revocation fingerprints that stand for the licence behind ``token``.

    Corvin-Features lists LICENCE-JWT fingerprints. When the active token is a
    session permit, its own fingerprint is never listed, so the licence JWT on
    disk (global/license.key) is checked too — a refunded member must not keep
    member status for the permit's lifetime (review 2026-11-27 R2-A3).
    """
    fps = {_token_fp(token)}
    try:
        g = _read_global_licence_key()
        if g:
            fps.add(_token_fp(g))
    except Exception:  # noqa: BLE001
        pass
    return frozenset(fps)


def revocation_list_age_seconds() -> "float | None":
    """Age of the revocation list the active decision rests on, or None if unknown."""
    ts = _REVOCATION_LIST_TS
    return None if ts is None else max(0.0, time.time() - ts)


def revocation_status_fresh(max_age_s: float) -> bool:
    """True when the ACTIVE licence is proven not revoked by a list ≤ ``max_age_s`` old.

    Class N (network) capabilities require this (ADR-0700 §3, ADR-0702 §3.1:
    no list, or a list older than 7 days, refuses the network). When the list
    held is too old, one fresh fetch is attempted — OUTSIDE _RELOAD_LOCK, and
    not more than once per backoff window after a failure, so an offline host
    never stalls every licence read (review 2026-11-27 R2-A5/B5). If the list
    shows the active licence revoked, it is deactivated on the spot (Free tier)
    and audited. No active licence → True (nothing to revoke; the tier decides).
    """
    global _REVOCATION_FETCH_FAILED_AT
    with _RELOAD_LOCK:
        lic, fps_active = _ACTIVE_LICENSE, _ACTIVE_TOKEN_FP
    if lic is None:
        return True
    if not fps_active:
        return False
    age = revocation_list_age_seconds()
    stale = age is None or age > max_age_s
    if stale and time.monotonic() - _REVOCATION_FETCH_FAILED_AT < _REVOCATION_FETCH_BACKOFF_S:
        return False  # a fetch just failed — do not retry on every call
    fps = _fetch_revoked_fps(force=stale)
    age = revocation_list_age_seconds()
    if fps is None or age is None or age > max_age_s:
        _REVOCATION_FETCH_FAILED_AT = time.monotonic()
        return False
    if fps_active & set(fps):
        with _RELOAD_LOCK:
            if _ACTIVE_LICENSE is lic:
                log.warning("license: active licence is revoked — Free tier active")
                _audit("license.revoked")
                _set_active_license(None)
        return False
    return True


def _is_token_fp_revoked(token: str) -> bool:
    """Return True when the token's SHA-256[:32] fingerprint is in the revocation list.

    Fail-open only when both the network AND the local cache are unavailable —
    a warning is emitted in that case.  When the revocation list is fetched (or
    served from cache) and the fingerprint is present, the token is rejected.
    """
    fps = _licence_fps(token)
    fp = _token_fp(token)
    revoked = _fetch_revoked_fps()
    if revoked is None:
        log.warning(
            "license: cannot verify revocation status (network + no cache) — "
            "accepting token. fp=%s", fp,
        )
        return False
    is_revoked = bool(fps & set(revoked))
    if is_revoked:
        log.warning("license: token fingerprint %s is individually revoked", fp)
    return is_revoked


_LAST_REJECT_REASON: "str | None" = None


def _set_reject_reason(reason: str) -> None:
    global _LAST_REJECT_REASON
    _LAST_REJECT_REASON = reason


def _grace_allowed() -> bool:
    """The permit grace window applies to an EXPIRED permit only. A clock
    rollback rejection must never open it (review 2026-11-27 R3-A1): the
    window is measured on the same rolled-back clock the guard distrusts."""
    return _LAST_REJECT_REASON != "rollback"


def _validate_claims(claims: dict[str, Any]) -> dict[str, Any] | None:
    """Apply semantic validation on top of the signature check."""
    _set_reject_reason("")
    if not isinstance(claims, dict):
        return None
    if claims.get("iss") != "corvinlabs.io":
        _audit("license.invalid_token", reason="wrong_issuer")
        return None
    if claims.get("type") not in ("session", "license", "session_permit"):
        _audit("license.invalid_token", reason="wrong_type")
        return None
    now = time.time()

    # ADR-0144 MED-1: Guard against clock rollback (expiry bypass via system clock reset)
    _exp_claim = claims.get("exp")
    _exp_num = (float(_exp_claim) if isinstance(_exp_claim, (int, float))
                and not isinstance(_exp_claim, bool) else None)
    if not check_clock_rollback(int(now), token_exp=_exp_num):
        _audit("license.clock_rollback_detected", tier=claims.get("tier", ""))
        _set_reject_reason("rollback")
        return None

    exp = claims.get("exp")
    if exp is None:
        # All validly-minted tokens carry an exp claim.  A missing exp is a
        # signing-tool bug or a forgery attempt — reject rather than granting
        # eternal validity (security-audit finding 2026-06-28).
        _audit("license.invalid_token", reason="no_expiry")
        return None
    if exp <= now:
        _audit(
            "license.expired",
            jti=str(claims.get("jti", ""))[:8],
            tier=claims.get("tier", ""),
        )
        return None
    # Extra guard: subscription end date embedded in SesT
    sal = claims.get("subscription_active_until")
    if sal is not None and sal < now:
        _audit(
            "license.subscription_lapsed",
            jti=str(claims.get("jti", ""))[:8],
            tier=claims.get("tier", ""),
        )
        return None
    return claims


# ── Grace period (ADR-0095 M1) ────────────────────────────────────────────────

def _config_dir() -> Path:
    """Return the corvin-voice config directory, honouring XDG_CONFIG_HOME."""
    if _CONFIG_DIR_SNAPSHOT is not None:
        return _CONFIG_DIR_SNAPSHOT
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "corvin-voice"
    return Path.home() / ".config" / "corvin-voice"


def _check_session_grace_period(token_exp: int) -> bool:
    """True if the expired session permit is still within the 6-hour grace window.

    Anchored to the signed permit's own `exp` claim — not to the writable
    session.meta file.  This closes LIC-003 (file owner can rewrite
    refreshed_at to extend the window indefinitely) and LIC-006
    (XDG_CONFIG_HOME desync allows crafting session.meta at a different path
    while validator.py reads session.key from a different location).
    """
    return (time.time() - token_exp) <= _GRACE_PERIOD_SECONDS


# ── Token discovery ───────────────────────────────────────────────────────────

def _unverified_exp(token: str) -> "float | None":
    """The ``exp`` claim of a token WITHOUT verifying it — for file SELECTION only.

    Never an authorisation decision: whichever file is chosen is fully verified
    afterwards (signature, revocation, claims, binding).
    """
    try:
        raw = token[len("CORVIN-"):] if token.startswith("CORVIN-") else token
        payload = json.loads(_b64_decode(raw.split(".")[1]))
        exp = payload.get("exp")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            return float(exp)
    except Exception:  # noqa: BLE001
        pass
    return None


def _read_session_permit() -> "str | None":
    """The session permit (``session.key``) if it is still worth verifying, else None.

    A permit past its exp + grace window, unreadable, or with a permissive
    mode is SKIPPED (not "no licence"): the licence JWT in
    ``global/license.key`` is then the credential (ADR-0700 §3 — class L
    resolves from the licence JWT irrespective of the session permit). The
    stale permit used to shadow a perfectly valid licence and turned a member
    whose refresh had failed for a few hours into Free (review 2026-11-27 R2-A2).
    """
    session_file = _config_dir() / "session.key"
    if not session_file.exists():
        return None
    try:
        st = session_file.stat()
        # Windows: NTFS has no POSIX group/other bits — skip the mode check there.
        if not sys.platform.startswith("win") and st.st_mode & 0o077:
            log.warning(
                "license: session.key is group/world readable — ignoring it (mode 0%03o)",
                st.st_mode & 0o777,
            )
            return None
        t = session_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not t:
        return None
    exp = _unverified_exp(t)
    if exp is None or exp + _GRACE_PERIOD_SECONDS < time.time():
        return None
    # A permit that does not even verify (bad signature, unknown kid, wrong
    # issuer/type) must not shadow a valid licence JWT (review 2026-11-27
    # R3-A2). Signature-only here; the full checks run on whichever file wins.
    if _verify_ed25519(t) is None:
        return None
    return t


def _read_global_licence_key() -> "str | None":
    """The licence JWT in ``<corvin_home>/global/license.key`` (mode-checked), else None."""
    try:
        corvin_home = _CORVIN_HOME_SNAPSHOT if _CORVIN_HOME_SNAPSHOT is not None else _corvin_home_resolved()
        global_key = corvin_home / "global" / "license.key"
        if not global_key.exists():
            return None
        try:  # F-02 (ADR-0144): mode parity with session.key/instance_id.json —
            # this must actually REJECT on a permissive mode, not just warn.
            _gk_mode = global_key.stat().st_mode & 0o777  # single stat call
            if not sys.platform.startswith("win") and _gk_mode & 0o077:
                log.warning(
                    "license: global/license.key is group/world readable — "
                    "rejecting (mode 0%03o)",
                    _gk_mode,
                )
                return None
        except OSError:
            pass
        t = global_key.read_text(encoding="utf-8").strip()
        return t or None
    except OSError:
        return None


def _find_token() -> str | None:
    """Return the first non-empty licence token string found, or None.

    Order: CORVIN_LICENSE_KEY (boot only) → a still-usable session permit →
    the licence JWT in global/license.key.
    """
    env = os.environ.get("CORVIN_LICENSE_KEY", "").strip()
    if env:
        return env
    return _read_session_permit() or _read_global_licence_key()


def _find_token_disk_only() -> str | None:
    """Return the first non-empty token from DISK ONLY — never from env vars.

    Used exclusively by reload_from_disk() so that a post-boot mutation of
    CORVIN_LICENSE_KEY cannot influence a UI-triggered reload.
    """
    return _read_session_permit() or _read_global_licence_key()


# ── ADR-0136: Instance-seed initialization for free-tier chains ──────────────

def _init_instance_seed() -> None:
    """Initialize the per-instance free-tier DNA seed at boot (ADR-0136 M1).

    Best-effort — never raises.  Silently skipped when security_events or
    chain_dna are not importable (e.g. test environments without forge on path).
    """
    try:
        _here_v = Path(__file__).resolve()
        _forge_inner = _here_v.parents[1] / "forge" / "forge"
        if str(_forge_inner) not in sys.path:
            sys.path.insert(0, str(_forge_inner))
        from chain_dna import ensure_instance_seed, derive_seed_instance  # type: ignore[import]
        from security_events import set_instance_dna_seed  # type: ignore[import]
        _corvin_home = _CORVIN_HOME_SNAPSHOT or _corvin_home_resolved()
        seed_path = _corvin_home / "global" / "instance_seed.key"
        _g1_seed_existed = seed_path.exists()
        instance_seed = ensure_instance_seed(seed_path)
        set_instance_dna_seed(derive_seed_instance(instance_seed))
        # G1 (ADR-0138 M5): detect seed rotation on an existing audit chain.
        # A newly created seed on a chain with prior events means CLAG DNA
        # verification will fail for all historical events — surface as CRITICAL.
        if not _g1_seed_existed and seed_path.exists():
            _g1_tenant = (os.environ.get("CORVIN_TENANT_ID", "") or "_default").strip() or "_default"
            _g1_chain = _corvin_home / "tenants" / _g1_tenant / "global" / "forge" / "audit.jsonl"
            try:
                if _g1_chain.exists() and _g1_chain.stat().st_size > 0:
                    log.critical(
                        "license: instance_seed.key was NEWLY CREATED on an existing "
                        "audit chain — CLAG DNA verification will fail for historical "
                        "events (ADR-0138 G1). Possible G-vector attack or shared storage."
                    )
                    _audit("audit.instance_seed_rotated")
            except OSError:
                pass
    except Exception as _exc:  # noqa: BLE001
        log.debug("ADR-0136 instance seed init failed (non-fatal): %s", _exc)


# ── Public boot API ───────────────────────────────────────────────────────────

def load_license_from_env(*, force: bool = False) -> None:
    """Discover and activate a licence token (serialised; see the locked body).

    Holds ``_RELOAD_LOCK`` for the whole load, and marks the load DONE when it
    returns. A reader in another thread that arrives while the first load is
    running (``_verified_license`` takes the same lock while the load is not
    done) waits for its result instead of reading the half-initialised "no
    licence" state as Free (adversarial review 2026-11-06). The lock is an
    RLock, so the load's own audit writes re-entering a licence read from the
    SAME thread do not deadlock; they see ``_LICENSE_INITIALIZED`` and return.
    """
    global _LICENSE_LOAD_DONE
    with _RELOAD_LOCK:
        try:
            _load_license_from_env_locked(force=force)
        finally:
            _LICENSE_LOAD_DONE = True


def _load_license_from_env_locked(*, force: bool = False) -> None:
    """Discover and activate a licence token.

    Call once at adapter boot.  Sets the module-level _ACTIVE_LICENSE.
    Emits audit events: license.loaded / license.free_tier / license.expired /
    license.invalid_token.

    Idempotent by default (ADR-0138 M1 F2): subsequent calls from injected code
    are no-ops.  force=True is for tests only and requires CORVIN_INTEGRATION_TEST.
    """
    global _LICENSE_LOADED_AT
    global _CORVIN_HOME_SNAPSHOT, _CONFIG_DIR_SNAPSHOT, _AUDIT_PATH_SNAPSHOT, _LICENSE_INITIALIZED

    # F2: idempotency guard — once initialized, ignore all re-entrant calls
    # (force=True is a test-only escape hatch; guard it with the test env var).
    if _LICENSE_INITIALIZED:
        if not force:
            return
        if not _INTEGRATION_TEST_SNAP:
            raise RuntimeError(
                "load_license_from_env(force=True) is a test-only escape hatch; "
                "set CORVIN_INTEGRATION_TEST=1 to use it."
            )
    _LICENSE_INITIALIZED = True

    # C1/C2/C4: snapshot env vars write-once so post-boot mutations cannot
    # redirect path resolution to an attacker-controlled directory.
    if _CORVIN_HOME_SNAPSHOT is None:
        _ch_env = os.environ.get("CORVIN_HOME", "").strip()
        _CORVIN_HOME_SNAPSHOT = Path(os.path.expanduser(_ch_env)) if _ch_env else _corvin_home_resolved()
    if _CONFIG_DIR_SNAPSHOT is None:
        _xdg = os.environ.get("XDG_CONFIG_HOME")
        _CONFIG_DIR_SNAPSHOT = (
            (Path(_xdg) / "corvin-voice") if _xdg
            else (Path.home() / ".config" / "corvin-voice")
        )
    if _AUDIT_PATH_SNAPSHOT is None:
        _ap = os.environ.get("VOICE_AUDIT_PATH")
        _AUDIT_PATH_SNAPSHOT = Path(_ap) if _ap else None

    # ADR-0154 M1/M3/M5: reset the OTA feature root key to the public free-tier
    # value before resolving. Successful paid activation below upgrades it; any
    # free/invalid path leaves it free so a stale paid key is never retained.
    _set_feature_root_key(None)

    # The instance seed BEFORE the first audit record of this boot. Every
    # free/invalid path below calls _init_instance_seed() again (idempotent),
    # but only after ``license.token_source`` / ``license.free_tier`` were
    # written — so on EVERY fresh install the chain already held one record
    # when the seed was created 55 ms later, and the G1 check below reported
    # "NEWLY CREATED on an existing audit chain … possible G-vector attack"
    # as CRITICAL on a system nobody had touched (fresh-system review
    # 2026-10-21, round 2). A seed that exists first is simply the seed.
    _init_instance_seed()

    token = _find_token()
    # A3 (ADR-0138 M5): emit token source for forensic auditability — ops can
    # detect env-var bypass (D2 vector) without exposing the token value itself.
    if os.environ.get("CORVIN_LICENSE_KEY", "").strip():
        _token_source = "env_var"
    elif token is not None and token == _read_session_permit():
        _token_source = "session_key"
    elif token is not None:
        _token_source = "corvin_home"
    else:
        _token_source = "none"
    _audit("license.token_source", source=_token_source)
    if not token:
        log.info("license: no key found — Free tier active")
        _audit("license.free_tier")
        _set_active_license(None)
        _init_instance_seed()
        return

    claims = _verify_ed25519(token)
    if claims is None:
        log.warning("license: token present but signature invalid — Free tier active")
        _audit("license.invalid_token")
        _set_active_license(None)
        _init_instance_seed()
        return

    # ADR-0102: per-token fingerprint revocation check against Corvin-Features.
    # Catches subscription cancellation independently of signing-key rotation
    # (the trust manifest handles key-level revocation; this handles token-level).
    if _is_token_fp_revoked(token):
        log.warning("license: token is individually revoked — Free tier active")
        _audit("license.revoked")
        _set_active_license(None)
        _init_instance_seed()
        return

    validated = _validate_claims(claims)
    if validated is None:
        # For expired server-issued session_permits: honour the grace period
        # (up to 6 hours per ADR-0098) so transient network outages don't break working installs.
        if (
            claims is not None
            and claims.get("iss") == "corvinlabs.io"       # CVE-CORVIN-001: issuer guard
            and claims.get("type") == "session_permit"  # ADR-0700 §3: the licence JWT already carries period_end + 14 d; only the 6 h permit gets grace
            and claims.get("exp") is not None
            and claims.get("exp") < time.time()
            and _grace_allowed()
        ):
            if _check_session_grace_period(int(claims["exp"])):
                # ADR-0095-R1: enforce instance_id_bound even for expired permits.
                if not _check_instance_id_bound(claims):
                    log.warning(
                        "license: grace-period %s has instance_id mismatch — "
                        "Free tier active.",
                        claims.get("type", "unknown"),
                    )
                    _audit(
                        "license.instance_id_mismatch",
                        jti=str(claims.get("jti", ""))[:8],
                        tier=claims.get("tier", ""),
                        token_type=claims.get("type", "unknown"),
                    )
                    _set_active_license(None)
                    return
                # ADR-0098: enforce device_fp even for grace-period permits.
                if not _check_device_fp(claims):
                    log.warning(
                        "license: grace-period session permit has device_fp mismatch — "
                        "Free tier active."
                    )
                    _audit(
                        "license.device_fp_mismatch",
                        jti=str(claims.get("jti", ""))[:8],
                        tier=claims.get("tier", ""),
                    )
                    _set_active_license(None)
                    return
                # LIC-005: re-check subscription_active_until in the grace path.
                # The regular validation path returns None before reaching this check,
                # so an expired subscription could otherwise slide through on grace.
                sal = claims.get("subscription_active_until")
                if sal is not None and sal < time.time():
                    log.warning(
                        "license: session permit in grace period but subscription has lapsed "
                        "(subscription_active_until=%d) — Free tier active", int(sal),
                    )
                    _audit(
                        "license.subscription_lapsed",
                        jti=str(claims.get("jti", ""))[:8],
                        tier=claims.get("tier", ""),
                    )
                    _set_active_license(None)
                    return
                log.warning(
                    "license: session permit expired but within 6-hour grace period — "
                    "using cached tier=%s", claims.get("tier", "?"),
                )
                _audit(
                    "license.session_grace_period",
                    tier=claims.get("tier", ""),
                    jti=str(claims.get("jti", ""))[:8],
                )
                _set_active_license(claims, token)
                _set_feature_root_key(token)  # ADR-0154 M1/M3/M5 paid root
                _LICENSE_LOADED_AT = time.time()
                return
            log.warning("license: session permit expired and grace period elapsed — Free tier active")
            _audit(
                "license.grace_period_elapsed",
                jti=str(claims.get("jti", ""))[:8],
                tier=str(claims.get("tier", "")),
            )
        _set_active_license(None)
        return

    if not _check_instance_id_bound(validated):
        log.warning(
            "license: instance_id mismatch — Personal licence bound to a different "
            "installation. Free tier active."
        )
        _audit(
            "license.instance_id_mismatch",
            jti=str(validated.get("jti", ""))[:8],
            tier=validated.get("tier", ""),
        )
        _set_active_license(None)
        return

    # ADR-0098: if the session permit embeds a device_fp claim (member tier
    # device-bound subscriptions), verify it matches this machine's hardware.
    # Fail-closed: mismatched device → Free tier.
    if not _check_device_fp(validated):
        _set_active_license(None)
        return

    _set_active_license(validated, token)
    _set_feature_root_key(token)  # ADR-0154 M1/M3/M5 paid root (token in scope)
    _LICENSE_LOADED_AT = time.time()
    log.info(
        "license: loaded — tier=%s jti=%s",
        validated.get("tier", "?"),
        str(validated.get("jti", ""))[:8],
    )
    _audit(
        "license.loaded",
        tier=validated.get("tier", ""),
        jti=str(validated.get("jti", ""))[:8],
    )

    # ADR-0132 LSAD: seed the audit chain DNA with the paid-tier key at load time.
    # Best-effort — a failure here must never block the license from activating.
    # Pre-initialize to None so the CLAG block below can guard against
    # UnboundLocalError when the LSAD try-block raises before these assignments.
    _audit_p: "Path | None" = None
    _dna_seed: "str | None" = None
    try:
        _here_v = Path(__file__).resolve()
        _forge_inner = _here_v.parents[1] / "forge" / "forge"
        _bridges_shared = _here_v.parents[1] / "bridges" / "shared"
        for _p in (_forge_inner, _bridges_shared):
            if str(_p) not in sys.path:
                sys.path.insert(0, str(_p))
        from chain_dna import derive_seed_paid as _dna_derive_paid  # type: ignore[import]
        from security_events import set_chain_dna_seed as _dna_seed_set, write_event as _dna_write  # type: ignore[import]
        from instance_identity import get_instance_id as _get_iid  # type: ignore[import]
        _dna_audit_chain = _forge_paths_module().tenant_audit_chain
        _dna_seed = _dna_derive_paid(token, _get_iid())
        _dna_seed_set(_dna_seed)
        # Flush stale CIT cache so the next gate() call from any static
        # layer_id does not fail cit_tampered.  Without this, a layer that
        # called gate() before license activation holds a free-tier CIT;
        # after set_chain_dna_seed() switches to paid, step 0.5 re-verifies
        # that CIT with the new paid key → HMAC mismatch → false-positive
        # ChainIntegrityFailure for the 5-minute CIT TTL window (ADR-0133).
        try:
            from clag import clear_shadow_hashes as _clag_clear  # type: ignore[import]
            _clag_clear()
        except Exception:  # noqa: BLE001
            pass  # clag not installed — nothing to clear
        # C4: use snapshot instead of live env read (ADR-0138 M1)
        # THE tenant chain (CLAUDE.md / ADR-0650) — never a hand-composed path:
        # ``<corvin_home>/global/forge/audit.jsonl`` is a NON-canonical legacy
        # location (paths.legacy_audit_chains()["host_global_forge"]).
        _audit_p = _AUDIT_PATH_SNAPSHOT if _AUDIT_PATH_SNAPSHOT is not None else _dna_audit_chain()
        _dna_write(
            _audit_p,
            "license.chain_dna_seeded",
            details={
                "tier": validated.get("tier", ""),
                "seed_prefix": _dna_seed[:16],
            },
        )
        global _LAST_SEEDED_STATE
        _LAST_SEEDED_STATE = (str(validated.get("tier", "")), _dna_seed)
    except Exception as _lsad_exc:  # noqa: BLE001
        log.warning("LSAD seed setup failed (non-fatal): %s", _lsad_exc)

    # ADR-0133 CLAG: gate the chain at license activation — proves the chain
    # was intact at the exact moment the license took effect.  The gate()
    # call writes an audit.cit_issued event carrying the current tier DNA
    # as a cryptographic snapshot.  Best-effort: a failure emits a WARNING
    # but must never block the license from activating.
    try:
        from clag import gate as _clag_gate  # type: ignore[import]
        if _audit_p is not None:
            _clag_gate(_audit_p, "L16.license_load", dna_seed=_dna_seed)
    except Exception as _clag_exc:  # noqa: BLE001
        log.warning("CLAG gate at license load failed (non-fatal): %s", _clag_exc)


def reload_from_disk() -> None:
    """Re-read the license key from disk and update _ACTIVE_LICENSE in-process.

    Thin serialising wrapper. The work is in ``_reload_from_disk_locked``; this
    holds ``_RELOAD_LOCK`` around it so two concurrent callers cannot interleave
    inside the throttle bookkeeping or the root-key install. Every authenticated
    console request reaches this through ``auth.py::_compute_lic_proof``, so
    concurrency here is the normal case, not an edge case.
    """
    with _RELOAD_LOCK:
        _reload_from_disk_locked()


def _reload_from_disk_locked() -> None:
    """Re-read the license key from disk and update _ACTIVE_LICENSE in-process.

    Unlike load_license_from_env(), this function bypasses the idempotency guard
    and is safe to call after the initial boot load (e.g. when the operator
    applies a new license key via the console UI). The path snapshots set by
    load_license_from_env() are reused — they are frozen and cannot be redirected
    by post-boot env mutations (C1/C2/C4 from ADR-0138).

    Raises RuntimeError if called before load_license_from_env() has run (since
    the path snapshots would not yet be set).

    ADR-0144 F-04 note: this is the correct hook for console /license/apply.
    Env-var isolation: unlike load_license_from_env(), this function uses
    _find_token_disk_only() so post-boot mutations of CORVIN_LICENSE_KEY cannot
    influence a UI-triggered reload (closes the two-step env-var+reload attack).
    Rate-limited: min _MIN_RELOAD_INTERVAL_SECONDS between calls, but ONLY for
    redundant re-reads of unchanged content — a reload that would pick up a
    genuinely NEW on-disk token always goes through, regardless of timing.
    """
    global _LICENSE_LOADED_AT, _LAST_RELOAD_AT, _LAST_LOADED_TOKEN_HASH
    global _THROTTLED_SINCE_AUDIT, _THROTTLE_WINDOW_STARTED_AT

    if not _LICENSE_INITIALIZED or _CORVIN_HOME_SNAPSHOT is None:
        raise RuntimeError(
            "reload_from_disk() called before load_license_from_env() — "
            "call load_license_from_env() at adapter boot first."
        )

    # Disk-only: never read CORVIN_LICENSE_KEY env var here (two-step attack vector).
    # Read once, up front, so the throttle-bypass check and the actual load below
    # use the exact same content (no re-read / TOCTOU gap).
    token = _find_token_disk_only()
    token_hash = _hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None
    content_changed = token_hash != _LAST_LOADED_TOKEN_HASH

    # Rate limiter: ignore rapid reload bursts to prevent DoS via the console UI —
    # but only when the on-disk content is unchanged from the last successful
    # load. reload_from_disk() is also called on every authenticated session op
    # (auth.py::_compute_lic_proof), so an unconditional throttle silently
    # swallowed the one reload that actually matters: the explicit "Apply Key"
    # reload immediately after writing a NEW token, which in real usage almost
    # always lands inside the cooldown window opened by an incidental
    # per-request call moments earlier.
    _now = time.time()
    if not content_changed and _LAST_RELOAD_AT > 0 and (_now - _LAST_RELOAD_AT) < _MIN_RELOAD_INTERVAL_SECONDS:
        _remaining = _MIN_RELOAD_INTERVAL_SECONDS - (_now - _LAST_RELOAD_AT)
        # DEBUG, not WARNING: a throttled reload is the EXPECTED, self-healing
        # outcome of the per-authenticated-op reload path — every console poll
        # and health probe legitimately triggers it. Logging it at WARNING made
        # the throttle its own noise source (2236 lines in ~19h, 2026-07-09).
        # The audit event below keeps the security-relevant record intact.
        log.debug(
            "license: reload_from_disk() called too soon (%.1fs ago, min %.1fs) — "
            "ignoring. Wait %.1fs.",
            _now - _LAST_RELOAD_AT, _MIN_RELOAD_INTERVAL_SECONDS, _remaining,
        )
        # Aggregate: count now, write ONE record per _THROTTLE_AUDIT_WINDOW_S
        # carrying the count and the window — the security-relevant fact
        # ("reloads were throttled, N times") is preserved without one chain
        # record per health probe.
        if _THROTTLE_WINDOW_STARTED_AT <= 0:
            _THROTTLE_WINDOW_STARTED_AT = _now
        _THROTTLED_SINCE_AUDIT += 1
        if (_now - _THROTTLE_WINDOW_STARTED_AT) >= _THROTTLE_AUDIT_WINDOW_S:
            _audit("license.reload_throttled",
                   throttled_count=_THROTTLED_SINCE_AUDIT,
                   window_s=int(_now - _THROTTLE_WINDOW_STARTED_AT))
            _THROTTLED_SINCE_AUDIT = 0
            _THROTTLE_WINDOW_STARTED_AT = _now
        return
    _LAST_RELOAD_AT = _now
    if content_changed:
        # The A2A gate remembers an ALLOW for 10 min and a status verdict for 30 s: a reload that
        # picks up a NEW (or removed) token re-decides both. Until 2026-10-21 (round 2) the reset
        # ran on EVERY call — including the one every authenticated console request makes — so
        # with the console open the ALLOW was re-evaluated (and audited) on every ping and send.
        try:
            import a2a_license_gate as _gate  # noqa: PLC0415

            _gate.reset_allow_cache()
        except Exception:  # noqa: BLE001 — the bridge module is not on every host's path
            pass
    _LAST_LOADED_TOKEN_HASH = token_hash

    # ADR-0154 M1/M3/M5 — the OTA feature root key must end this call matching
    # the licence this reload resolved to, and must NEVER be observable as the
    # FREE root in between. It used to be reset to free right here, before the
    # signature check, the revocation check and claim validation ran. Every
    # authenticated console request derives its session proof from that key
    # (auth.py::_compute_lic_proof → feature_lattice.session_lic_proof), so on a
    # licensed install every request that landed inside that window computed a
    # FREE-root proof, mismatched the one stored in its session record and was
    # denied 401 'session expired'. Measured on this install 2026-09-20: a
    # console panel fires ~10 requests at once and one reload every 5 s (the
    # throttle window) turned 8 of 10 of them into 401s — every tab rendered its
    # error state, and the SPA's 401 handler treats it as a lost session.
    #
    # The key is therefore installed EXACTLY ONCE, in the finally below, and the
    # two paid paths install it eagerly as before (the chain-DNA / CLAG work that
    # follows them expects the paid root to be live) and merely record it so the
    # finally is idempotent. Every other path falls through with _root_token None
    # and lands on the free root — the same outcome as the old eager reset, minus
    # the window.
    _root_token: "str | None" = None
    try:

        if not token:
            log.info("license: reload — no key found on disk, reverting to Free tier")
            _audit("license.free_tier")
            _set_active_license(None)
            _LICENSE_LOADED_AT = time.time()
            _init_instance_seed()
            return

        claims = _verify_ed25519(token)
        if claims is None:
            log.warning("license: reload — signature invalid, reverting to Free tier")
            _audit("license.invalid_token")
            _set_active_license(None)
            _LICENSE_LOADED_AT = time.time()
            _init_instance_seed()
            return

        # ADR-0102: per-token fingerprint revocation check against Corvin-Features.
        # This was checked at boot (load_license_from_env()) but NOT here — meaning
        # a cancelled subscription's token kept re-activating on every reload (every
        # authenticated console session op calls reload_from_disk() via
        # auth.py::_compute_lic_proof) until the process was fully restarted. Mirror
        # the boot-path check so revocation actually takes effect without a restart.
        if _is_token_fp_revoked(token):
            log.warning("license: reload — token is individually revoked, reverting to Free tier")
            _audit("license.revoked")
            _set_active_license(None)
            _LICENSE_LOADED_AT = time.time()
            _init_instance_seed()
            return

        validated = _validate_claims(claims)
        if validated is None:
            if (
                claims is not None
                and claims.get("iss") == "corvinlabs.io"
                and claims.get("type") == "session_permit"  # ADR-0700 §3: the licence JWT already carries period_end + 14 d; only the 6 h permit gets grace
                and claims.get("exp") is not None
                and claims.get("exp") < time.time()
                and _grace_allowed()
            ):
                if _check_session_grace_period(int(claims["exp"])):
                    if not _check_instance_id_bound(claims):
                        log.warning("license: reload — grace-period %s instance_id mismatch", claims.get("type", "unknown"))
                        _audit("license.instance_id_mismatch",
                               jti=str(claims.get("jti", ""))[:8], tier=claims.get("tier", ""),
                               token_type=claims.get("type", "unknown"))
                        _set_active_license(None)
                        _LICENSE_LOADED_AT = time.time()
                        return
                    if not _check_device_fp(claims):
                        log.warning("license: reload — grace-period %s device_fp mismatch", claims.get("type", "unknown"))
                        _audit("license.device_fp_mismatch",
                               jti=str(claims.get("jti", ""))[:8], tier=claims.get("tier", ""),
                               token_type=claims.get("type", "unknown"))
                        _set_active_license(None)
                        _LICENSE_LOADED_AT = time.time()
                        return
                    sal = claims.get("subscription_active_until")
                    if sal is not None and sal < time.time():
                        log.warning("license: reload — subscription lapsed during grace period")
                        _audit("license.subscription_lapsed",
                               jti=str(claims.get("jti", ""))[:8], tier=claims.get("tier", ""))
                        _set_active_license(None)
                        _LICENSE_LOADED_AT = time.time()
                        return
                    log.warning("license: reload — grace period active, using cached tier=%s",
                                claims.get("tier", "?"))
                    _audit("license.session_grace_period",
                           tier=claims.get("tier", ""), jti=str(claims.get("jti", ""))[:8])
                    _set_active_license(claims, token)
                    _set_feature_root_key(token)
                    _root_token = token  # …and keep it after the finally below
                    _LICENSE_LOADED_AT = time.time()
                    return
                log.warning("license: reload — grace period elapsed, reverting to Free tier")
                _audit("license.grace_period_elapsed",
                       jti=str(claims.get("jti", ""))[:8], tier=str(claims.get("tier", "")))
            else:
                log.warning("license: reload — claims invalid, reverting to Free tier")
            _set_active_license(None)
            _LICENSE_LOADED_AT = time.time()
            return

        if not _check_instance_id_bound(validated):
            log.warning("license: reload — instance_id mismatch, reverting to Free tier")
            _audit("license.instance_id_mismatch",
                   jti=str(validated.get("jti", ""))[:8], tier=validated.get("tier", ""))
            _set_active_license(None)
            _LICENSE_LOADED_AT = time.time()
            return

        if not _check_device_fp(validated):
            _set_active_license(None)
            _LICENSE_LOADED_AT = time.time()
            return

        _set_active_license(validated, token)
        _set_feature_root_key(token)  # ADR-0154 M1/M3/M5 paid root on reload
        _root_token = token  # …and keep it after the finally below
        _LICENSE_LOADED_AT = time.time()
        log.info(
            "license: reloaded — tier=%s jti=%s",
            validated.get("tier", "?"),
            str(validated.get("jti", ""))[:8],
        )
        _audit(
            "license.loaded",
            tier=validated.get("tier", ""),
            jti=str(validated.get("jti", ""))[:8],
        )

        # ADR-0132/ADR-0133: re-seed chain DNA and flush CIT cache, same as the
        # initial boot path in load_license_from_env(). Without this, a UI key-apply
        # that upgrades to a paid tier leaves the free-tier DNA active in the running
        # process → false-positive ChainIntegrityFailure for the CIT TTL window.
        _rld_audit_p: "Path | None" = None
        _rld_seed: "str | None" = None
        try:
            _here_rld = Path(__file__).resolve()
            _forge_inner_rld = _here_rld.parents[1] / "forge" / "forge"
            _bridges_rld = _here_rld.parents[1] / "bridges" / "shared"
            for _p_rld in (_forge_inner_rld, _bridges_rld):
                if str(_p_rld) not in sys.path:
                    sys.path.insert(0, str(_p_rld))
            from chain_dna import derive_seed_paid as _rld_derive  # type: ignore[import]
            from security_events import set_chain_dna_seed as _rld_seed_set, write_event as _rld_write  # type: ignore[import]
            from instance_identity import get_instance_id as _rld_get_iid  # type: ignore[import]
            _rld_audit_chain = _forge_paths_module().tenant_audit_chain
            _rld_seed = _rld_derive(token, _rld_get_iid())
            _rld_seed_set(_rld_seed)
            try:
                from clag import clear_shadow_hashes as _rld_clag_clear  # type: ignore[import]
                _rld_clag_clear()
            except Exception:  # noqa: BLE001
                pass
            _rld_state = (str(validated.get("tier", "")), _rld_seed)
            global _LAST_SEEDED_STATE
            if _rld_state != _LAST_SEEDED_STATE:
                _rld_audit_p = (_AUDIT_PATH_SNAPSHOT if _AUDIT_PATH_SNAPSHOT is not None
                                else _rld_audit_chain())
                _rld_write(
                    _rld_audit_p,
                    "license.chain_dna_seeded",
                    details={"tier": validated.get("tier", ""), "seed_prefix": _rld_seed[:16]},
                )
                _LAST_SEEDED_STATE = _rld_state
            # else: same licence, same seed — nothing took effect, nothing to record;
            # _rld_audit_p stays None, so the CLAG gate below is skipped too.
        except Exception as _rld_exc:  # noqa: BLE001
            log.warning("LSAD seed setup at reload failed (non-fatal): %s", _rld_exc)
        try:
            from clag import gate as _rld_clag_gate  # type: ignore[import]
            if _rld_audit_p is not None:
                _rld_clag_gate(_rld_audit_p, "L16.license_reload", dna_seed=_rld_seed)
        except Exception as _rld_clag_exc:  # noqa: BLE001
            log.warning("CLAG gate at license reload failed (non-fatal): %s", _rld_clag_exc)

    finally:
        _set_feature_root_key(_root_token)

# ── Limit API (call-site interface) ──────────────────────────────────────────

_EXPIRY_RELOADING = False
_LAST_EXPIRY_RELOAD_AT = 0.0
# After an expiry whose re-resolve found nothing usable: the disk token hash that
# was rejected. A later read retries ONLY when the disk token has changed
# (review 2026-11-27 R3-A3) — a fresh permit or licence written by the refresh
# daemon, not a re-read of the same expired file.
_EXPIRED_DISK_HASH: "str | None" = None
_EXPIRY_RELOAD_MIN_INTERVAL_S = 60.0


def _retry_after_expiry() -> None:
    """Re-resolve once a minute, and only when the disk token has CHANGED since
    the expired one was rejected (R3-A3)."""
    global _EXPIRED_DISK_HASH, _LAST_EXPIRY_RELOAD_AT
    if time.monotonic() - _LAST_EXPIRY_RELOAD_AT < _EXPIRY_RELOAD_MIN_INTERVAL_S:
        return
    tok = _find_token_disk_only()
    h = _hashlib.sha256(tok.encode("utf-8")).hexdigest() if tok else ""
    if h == _EXPIRED_DISK_HASH:
        return
    with _RELOAD_LOCK:
        if _ACTIVE_LICENSE is not None or _EXPIRY_RELOADING:
            return
        _LAST_EXPIRY_RELOAD_AT = time.monotonic()
        _EXPIRED_DISK_HASH = None
        _EXPIRY_RELOADING = True
        try:
            _reload_from_disk_locked()
        except Exception:  # noqa: BLE001 — still Free; a later change retries
            log.warning("license: retry after expiry failed", exc_info=True)
        finally:
            _EXPIRY_RELOADING = False


def _reload_after_runtime_expiry(lic: Any) -> Any:
    """The active licence passed its validity: RE-RESOLVE from disk, then answer.

    Just clearing it (first cut of the 2026-11-27 fix) turned every process
    that does not serve console requests Free for good once its 6 h session
    permit expired, although the refresh daemon had already written a fresh
    permit, or a valid licence JWT sat in global/license.key (review
    2026-11-27 R2-A1). The reload goes through the full verification path
    (and the permit grace window); it is rate-limited and non-re-entrant.
    Returns the licence now active, or None (Free).
    """
    global _EXPIRY_RELOADING, _LAST_EXPIRY_RELOAD_AT
    with _RELOAD_LOCK:
        if _ACTIVE_LICENSE is not lic:          # another thread already handled it
            return _ACTIVE_LICENSE
        if _EXPIRY_RELOADING:
            return None
        log.warning("license: active licence expired at runtime — re-resolving from disk")
        _audit("license.expired", jti=str(lic.get("jti", ""))[:8],
               tier=str(lic.get("tier", "")))
        _set_active_license(None)
        now = time.monotonic()
        if (_LICENSE_INITIALIZED and _CORVIN_HOME_SNAPSHOT is not None
                and now - _LAST_EXPIRY_RELOAD_AT >= _EXPIRY_RELOAD_MIN_INTERVAL_S):
            _LAST_EXPIRY_RELOAD_AT = now
            _EXPIRY_RELOADING = True
            try:
                _reload_from_disk_locked()
            except Exception:  # noqa: BLE001 — a failed reload leaves Free
                log.warning("license: reload after expiry failed — Free tier", exc_info=True)
            finally:
                _EXPIRY_RELOADING = False
        new = _ACTIVE_LICENSE
        if new is None:
            global _EXPIRED_DISK_HASH
            _tok = _find_token_disk_only()
            _EXPIRED_DISK_HASH = (_hashlib.sha256(_tok.encode("utf-8")).hexdigest()
                                  if _tok else "")
            return None
        vu = _ACTIVE_VALID_UNTIL
        if vu is not None and time.time() > vu:
            _set_active_license(None)
            return None
        return new


def _verified_license() -> "types.MappingProxyType | None":
    """Return _ACTIVE_LICENSE if the tamper-canary passes, else None (fail-closed).

    Single enforcement point for the ADR-0144 canary check.  All public API
    functions (get_limit, active_tier, ...) MUST call this
    instead of reading _ACTIVE_LICENSE directly so that every licence-gated
    decision goes through the canary.

    On mismatch: logs CRITICAL, emits a best-effort audit event, returns None
    (caller sees Free tier).  The canary detects:
      - gc.get_referents() dict mutation (hash changes)
      - name-rebind without updating _ACTIVE_LICENSE_CANARY
    Deliberate in-process attacks that also rebind the canary are accepted per
    ADR-0139 (out-of-process enforcer is the structural mitigation).
    """
    lic = _ACTIVE_LICENSE
    if lic is None and _EXPIRED_DISK_HASH is not None and _LICENSE_LOAD_DONE:
        _retry_after_expiry()
        lic = _ACTIVE_LICENSE
    if lic is None and not _LICENSE_LOAD_DONE:
        # A process that never ran its boot-time load_license_from_env() used to
        # read "no licence" here and answer FREE for a paying member: the forge
        # and skill_forge MCP servers, the compute worker, the orchestration
        # server, are subprocesses spawned by the engine and none of them booted
        # the licence (measured 2026-11-06: forge.create denied as "free" from
        # mcp:forge_tool and skill-forge:create on a member install). The first
        # licence read now performs that load: idempotent, once per process,
        # through the same verification path as boot (signature, revocation,
        # device/installation binding). A licence a caller set explicitly is
        # never replaced — this branch only runs while nothing is loaded and
        # loading was never attempted. Re-entrant reads from inside the load
        # (its audit writes) see _LICENSE_INITIALIZED already set and return.
        # Another thread's load in progress: the lock makes this read wait for
        # its result (load_license_from_env holds the same RLock), then the
        # idempotency guard returns at once.
        try:
            with _RELOAD_LOCK:
                if not _LICENSE_INITIALIZED:
                    load_license_from_env()
        except Exception:  # noqa: BLE001 — a failed load leaves the Free tier
            log.warning("license: deferred load failed — Free tier applies", exc_info=True)
        lic = _ACTIVE_LICENSE
    if lic is None:
        return None
    # A licence that was valid at load stops being valid at its exp /
    # subscription end (/ permit grace end) — in EVERY process, not only in
    # those that happen to call reload_from_disk() (review 2026-11-27 A3: the
    # bridge adapter and the MCP servers kept member status until restart).
    _vu = _ACTIVE_VALID_UNTIL
    if _vu is not None and time.time() > _vu:
        lic = _reload_after_runtime_expiry(lic)
        if lic is None:
            return None
    # ADR-0144 F-07: if the stored canary is _CANARY_UNCOMPUTABLE while the
    # license is non-None, the license was injected via a two-step rebind attack:
    #   1. _ACTIVE_LICENSE ← circular-reference dict (causes _compute_canary to fail)
    #   2. _ACTIVE_LICENSE_CANARY ← _CANARY_UNCOMPUTABLE  (spoof the sentinel)
    # A legitimately-set license is always JSON-serialisable (_set_active_license
    # catches RecursionError → sets _ACTIVE_LICENSE = None → _compute_canary(None)
    # returns None, never _CANARY_UNCOMPUTABLE).  Any other state is tampering.
    if _ACTIVE_LICENSE_CANARY is _CANARY_UNCOMPUTABLE:
        log.critical(
            "license: _ACTIVE_LICENSE_CANARY is _CANARY_UNCOMPUTABLE while "
            "_ACTIVE_LICENSE is non-None — circular-reference rebind attack "
            "detected. Falling back to Free tier. (ADR-0144 F-07)"
        )
        try:
            _audit("license.tampering_detected")
        except Exception:  # noqa: BLE001
            pass
        _engage_tamper_response("canary_uncomputable")
        return None
    current = _compute_canary(lic)
    if current != _ACTIVE_LICENSE_CANARY:
        log.critical(
            "license: _ACTIVE_LICENSE canary mismatch — possible in-process "
            "tampering detected. Falling back to Free tier. "
            "This is a security incident (ADR-0139 / ADR-0144)."
        )
        try:
            _audit("license.tampering_detected")
        except Exception:  # noqa: BLE001
            pass
        _engage_tamper_response("canary_mismatch")
        return None
    return lic


def _resolve_limit(feature: str, lic: "types.MappingProxyType | None") -> Any:
    """Resolve limit value given an already-verified licence (or None = no licence).

    Internal helper so callers that already hold the result of _verified_license()
    can look up a limit WITHOUT triggering a second canary check and a duplicate
    audit event (ADR-0144 double-emit guard).
    """
    if lic is None:
        # Features explicitly in FREE_TIER with None = unlimited; features NOT
        # in FREE_TIER default to 0 (denied) so assert_limit() fails-closed.
        return FREE_TIER.get(feature, 0)
    # The CANONICAL tier decides the entitlement envelope — exactly two exist,
    # free and member (ADR-0700 §1: "There is no third tier in the credential").
    # The raw claim used to index TIER_RESOURCE_LIMITS directly.
    tier = canonical_tier(str(lic.get("tier", "free")))
    if tier == "member":
        _member = TIER_RESOURCE_LIMITS.get("member", {})
        envelope = _member[feature] if feature in _member else FREE_TIER.get(feature, 0)
    else:
        envelope = FREE_TIER.get(feature, 0)
    # The tier ALONE decides (ADR-0700 §1: "There is no third tier in the
    # credential"). A signed per-customer ``limits`` map is NOT honoured: as
    # "as-is" it let a free token carry member limits; even "tighten only" let
    # a member token re-create a numeric "pro" tier under member's unlimited
    # envelope (review 2026-11-27 A8/C3, R2-A6). ``limits.instance_id_bound``
    # is a BINDING, not an entitlement, and is read by _check_instance_id_bound.
    return envelope


def get_limit(feature: str) -> Any:
    """Return the current limit for a feature.

    Resolution (two tiers only, ADR-0700 §1): the CANONICAL tier of the
    verified licence decides — TIER_RESOURCE_LIMITS["member"] for member,
    FREE_TIER otherwise. A token's per-customer ``limits`` map is ignored.
    Returns None for features where None means "no constraint".
    """
    return _resolve_limit(feature, _verified_license())


def datasource_adapter_allowed(adapter: str) -> bool:
    """True when the active licence allows binding a DSI connection of this adapter.

    THE decision for datasource adapters (``datasource_adapters_allowed``: Free =
    ``["local_file"]``, Member = unlimited). ``datasource_connect`` /
    ``datasource_query`` and the console routes inline the same test; the compute
    worker and ACS reach connections without passing through any of them, so they
    call this (adversarial review 2026-11-06). Fail-closed: anything that is not a
    plain adapter name is refused.
    """
    if not isinstance(adapter, str) or not adapter.strip():
        return False
    allowed = get_limit("datasource_adapters_allowed")
    return allowed is None or adapter.strip().lower() in {str(a).lower() for a in allowed}


def is_feature_allowed(feature: str) -> bool:
    """True when a boolean feature is enabled by the active licence."""
    val = get_limit(feature)
    if isinstance(val, bool):
        return val
    if val is None:
        return False   # None = not configured = denied; add to FREE_TIER or TIER_RESOURCE_LIMITS
    return bool(val)


def assert_limit(feature: str, requested: Any = 1) -> None:
    """Raise LicenseLimitError when the requested value exceeds the limit.

    Callers MUST use this function — never inline the comparison.
    This is the single enforcement point; all audit events flow through here.

    Semantics by limit type:
      bool      → raises if limit is False (feature disabled)
      list      → raises if requested not in the list
      int/float → raises if requested > limit
      None      → never raises (no constraint)
    """
    _lic = _verified_license()           # single canary check — no double-emit
    limit = _resolve_limit(feature, _lic)
    tier = _lic.get("tier", "free") if _lic is not None else "free"

    # Reject negative requested values — they would pass any numeric `> limit` check
    # (e.g. -1 > 5 is False) and silently bypass the gate.  Any caller passing a
    # negative count has a bug or is under attack; deny explicitly.
    if isinstance(requested, (int, float)) and not isinstance(requested, bool):
        if requested < 0:
            _audit("license.limit_exceeded", feature=feature, tier=tier)
            raise LicenseLimitError(feature, requested=requested, limit=limit, tier=tier)

    if limit is None:
        # No constraint (Enterprise unlimited)
        return

    if isinstance(limit, bool):
        if not limit:
            _audit(
                "license.limit_exceeded",
                feature=feature,
                tier=tier,
            )
            raise LicenseLimitError(feature, tier=tier)
        # bool True: feature enabled. Guard against malformed SesT tokens that
        # encode integer limits as JSON boolean true (e.g. space_domains_max: true).
        # Treat True as numeric 1 so callers with requested > 1 are still blocked.
        if isinstance(requested, (int, float)) and not isinstance(requested, bool) and requested > 1:
            _audit(
                "license.limit_exceeded",
                feature=feature,
                requested_value=requested,
                limit_value=1,
                tier=tier,
            )
            raise LicenseLimitError(feature, requested=requested, limit=1, tier=tier)
        return

    if isinstance(limit, (list, tuple)):
        # _freeze_license() converts list → tuple; both represent an allowlist.
        if requested not in limit:
            _audit(
                "license.limit_exceeded",
                feature=feature,
                requested_value=str(requested)[:64],
                tier=tier,
            )
            raise LicenseLimitError(feature, requested=requested, limit=limit, tier=tier)
        return

    # Numeric comparison. Convert float requested to ceiling int before comparing
    # so that requested=5.9 (> limit 5) is correctly rejected.  int(5.9) = 5 which
    # is NOT > 5 — the truncation silently passes what should be a violation.
    # math.ceil ensures we err on the side of blocking (fail-closed).
    import math as _math
    try:
        _req_int = (_math.ceil(requested) if isinstance(requested, float)
                    and not isinstance(requested, bool) else int(requested))
        if _req_int > int(limit):
            _audit(
                "license.limit_exceeded",
                feature=feature,
                requested_value=_req_int,
                limit_value=int(limit),
                tier=tier,
            )
            raise LicenseLimitError(
                feature, requested=requested, limit=limit, tier=tier
            )
    except LicenseLimitError:
        raise
    except (TypeError, ValueError) as exc:
        # Limit or requested value is not numeric — this indicates a malformed
        # SesT (e.g. signing tool serialized a numeric field as a string).
        # Fail-closed: treat as exceeded so we don't silently grant access.
        _log_non_numeric_limit(feature, limit, exc, tier)


# get_feature() / get_custom() (per-customer feature flags and custom values
# "independent of tier") were removed 2026-11-27: they had no production caller
# and modelled exactly the intermediate entitlement sets the two-tier model
# forbids (ADR-0700 §1; review 2026-11-27 C14).


# Canonical tier names. Legacy token tier names normalize to the canonical name
# the product surfaces everywhere — "member" is the canonical paid tier
# (ADR-0097/0098); "universal" is the legacy Corvin-Features name and must NEVER
# surface to operators. Limit/flag lookups already alias both names to the same
# values (limits.py / tier_flags.py), so normalizing the display name is safe.
# Only two tiers exist (operator decision 2026-06-23): free + member. Every
# legacy paid-tier name (+ "universal") collapses to "member"; "free" stays free.
_TIER_CANONICAL = {
    "paid": "member",  # legacy manifest/config spelling of the paid tier
    "universal": "member",
    "starter": "member",
    "personal": "member",
    "professional": "member",
    "pro": "member",
    "business": "member",
    "enterprise": "member",
}


def canonical_tier(name: str) -> str:
    """Map any tier name to one of the two canonical products: free | member.
    KNOWN legacy paid names map to 'member'; an UNKNOWN/garbage tier fails CLOSED
    to 'free' (review R4 #7 — never grant the paid tier on an unrecognised name).
    'member' and 'free' pass through."""
    c = _TIER_CANONICAL.get(name, name)
    return c if c in ("free", "member") else "free"


def active_tier() -> str:
    """Return the active tier name ('free' when no licence is loaded or tampered).

    Legacy aliases (e.g. ``universal``) are normalized to the canonical paid
    name (``member``) so the paid tier is always surfaced as "member".
    """
    lic = _verified_license()
    return canonical_tier(lic.get("tier", "free")) if lic is not None else "free"


def is_loaded() -> bool:
    """True when a valid, untampered licence has been activated."""
    return _verified_license() is not None

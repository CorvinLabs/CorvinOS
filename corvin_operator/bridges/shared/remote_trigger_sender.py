"""Layer 38 — RemoteTriggerSender (outbound A2A).

Bidirectional companion to :mod:`remote_trigger_receiver`. Where the
receiver authenticates incoming TaskEnvelopes from a trusted origin, the
sender builds and signs outgoing TaskEnvelopes for delivery to a remote
Corvin receiver. Same cryptographic primitives, mirror direction.

Architecture
------------

The receiver knows trusted *origins* (who is allowed to call us).
The sender knows trusted *endpoints* (who we are allowed to call).
Identity goes both ways:

  - On send, we attach our local ``instance_id`` to the TaskEnvelope
    (``sender_instance_id`` field) so the receiver can pin the caller.
  - On receive, the ResponseEnvelope carries the receiver's
    ``instance_id`` so the sender can verify which remote Corvin
    actually answered (defence against a swapped receiver behind the
    same URL).

Audit contract (L16 hash chain, three new event types):

  ============================= ======== =========================================
  Event                         Severity Emitted
  ============================= ======== =========================================
  ``A2A.envelope_sent``         INFO     After HMAC sign, before HTTP
  ``A2A.response_received``     INFO     After successful response verification
  ``A2A.response_rejected``     WARNING  Signature mismatch, transport error,
                                          or instance_id pin mismatch
  ``A2A.reconnect_sent``        INFO     ADR-0198: send_reconnect() got a signed
                                          "ok" response
  ``A2A.reconnect_send_failed`` WARNING  ADR-0198: send_reconnect() transport
                                          error, bad signature, or rejection
  ``A2A.ping_result``           INFO/WARN ADR-0199: one event per ping() call
                                          (reachable → INFO, else WARNING)
  ``A2A.relay_fallback_used``   INFO     ADR-0258: send()'s direct HTTP POST
                                          provably did not reach the peer
                                          (TransportError.maybe_delivered is
                                          False) and the relay delivered it; or
                                          ping()'s direct probe failed
  ``A2A.instance_pinned``       INFO     2026-09-25: first verified response
                                          pinned a friendship endpoint's peer
                                          instance_id (TOFU)
  ============================= ======== =========================================

Response trust (2026-09-25): friendship keys are symmetric, so a response
signed by THIS instance's own receiver verifies like the peer's. send() and
ping() reject any signed response whose ``instance_id`` is our own (reflection
guard, reason ``self_response``), enforce an endpoint's ``instance_id`` pin on
both paths, and TOFU-pin friendship endpoints on the first verified response.

Audit ``details`` allow-list (enforced fail-closed by
``_assert_audit_details_safe`` — the ADR-0197 backstop; free-form values
are dropped and replaced with ``"redacted"``):
  ``endpoint_id``, ``task_id``, ``instance_id_match``, ``status``,
  ``duration_ms``, ``reason``, ``ttl_s``, ``nonce_prefix``,
  ``http_status``, ``error_category``, ``error_detail``,
  ``attachments_count``, ``our_chain_tail``, ``peer_chain_tail``,
  ``match``, ``reachable``, ``source`` (ADR-0197/0199), ``via``
  (closed enum ``direct``/``relay``, 2026-09-25).

``error_detail`` values come exclusively from the fixed template set
(``_ERROR_DETAIL_TEMPLATES``) or the closed exception-type-name allowlist
(``_ALLOWED_EXC_TYPE_NAMES``) — never ``str(exc)`` verbatim (ADR-0197 §2).

Never in ``details``: ``instruction``, ``result_schema``, response
``data``, ``signature``, ``hmac_key``, ``recv_key``, full nonce, URL,
HTTP headers, response body bytes, raw exception text.

CI lint: module MUST NOT ``import anthropic``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import http.client
import json
import os
import re as _re
import secrets
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# ── Forge security_events (audit-chain writer) ────────────────────────────
_forge_se: Any = None
try:
    _forge_parent = Path(__file__).resolve().parents[2] / "forge"
    if str(_forge_parent) not in sys.path:
        sys.path.insert(0, str(_forge_parent))
    from forge import security_events as _forge_se  # type: ignore[import-not-found]
except Exception:
    _forge_se = None

# ── audit_path / instance_identity (shared modules) ───────────────────────
try:
    from audit import audit_path  # type: ignore[import-not-found]
except ImportError:
    _shared = Path(__file__).resolve().parent
    if str(_shared) not in sys.path:
        sys.path.insert(0, str(_shared))
    from audit import audit_path  # type: ignore[import-not-found]

try:
    from instance_identity import get_instance_id  # type: ignore[import-not-found]
except ImportError:
    _shared = Path(__file__).resolve().parent
    if str(_shared) not in sys.path:
        sys.path.insert(0, str(_shared))
    from instance_identity import get_instance_id  # type: ignore[import-not-found]

# ADR-2292: the closed usage block of a signed response (shared with the receiver).
try:
    import a2a_usage  # type: ignore[import-not-found]
except ImportError:
    _shared = Path(__file__).resolve().parent
    if str(_shared) not in sys.path:
        sys.path.insert(0, str(_shared))
    import a2a_usage  # type: ignore[import-not-found]

# Shared label sanitizer (A4 defense-in-depth, 2026-07-20): labels stored
# BEFORE the ingestion sanitizer existed may still carry ANSI escapes / bidi
# overrides — sanitize again at every read-side delivery point.
try:
    from a2a_friendship import sanitize_label as _sanitize_label  # type: ignore[import-not-found]
except ImportError:
    _shared = Path(__file__).resolve().parent
    if str(_shared) not in sys.path:
        sys.path.insert(0, str(_shared))
    from a2a_friendship import sanitize_label as _sanitize_label  # type: ignore[import-not-found]

# ADR-2294: the GDPR-role rule of every outbound send (classified data needs a stated role).
import endpoint_role as _endpoint_role  # type: ignore[import-not-found]  # noqa: E402  (shared dir is on sys.path above)
# ADR-2287: references to large objects and the signed object-pull op.
import a2a_attachments as a2a_attachments_mod  # type: ignore[import-not-found]  # noqa: E402
import a2a_objects  # type: ignore[import-not-found]  # noqa: E402

# ── IBC attestation (ADR-0103 Protocol v7 / IBC concept) ─────────────────
try:
    from instance_identity import (  # type: ignore[import-not-found]
        get_ibc_jwt as _get_ibc_jwt,
        sign_payload as _sign_payload,
        build_canonical_payload as _build_canonical_payload,
        _decode_corvin_claims_unverified,
    )
    _IBC_AVAILABLE = True
except ImportError:
    _IBC_AVAILABLE = False


# ── Endpoint registry resolution ──────────────────────────────────────────
_REMOTE_ENDPOINTS_ENV = "REMOTE_ENDPOINTS_DIR"


def _default_endpoints_dir() -> Path:
    """<repo_root>/operator/cowork/remote_endpoints.

    2026-08-04: anchors off the INSTALLED ``corvin_console`` package's own
    location first, when importable — mirrors the identical fix (same
    rationale) in ``remote_trigger_receiver.py::_default_repo_relative()``;
    see that docstring for the full story of the divergence this closes.
    Falls back to the original 2026-08-01 repo-marker walk (a minimal
    standalone deployment with no ``corvin_console`` available at all), and
    finally to a directory next to this file, matching
    ``paths.py::_repo_root()``'s own fallback shape.
    """
    try:
        import corvin_console as _cc  # type: ignore[import-not-found]
        _cc_file = getattr(_cc, "__file__", None)
        if _cc_file:
            _anchor = Path(_cc_file).resolve().parents[3]
            return _anchor / "corvin_operator" / "cowork" / "remote_endpoints"
    except Exception:
        pass
    here = Path(__file__).resolve()
    for parent in [here, *here.parents]:
        if (parent / ".corvin_repo").exists() or (parent / "plugins").is_dir():
            return parent / "corvin_operator" / "cowork" / "remote_endpoints"
    return here.parent / "cowork" / "remote_endpoints"


_REMOTE_ENDPOINTS_DEFAULT = _default_endpoints_dir()

# Default outbound timeouts; operators may override per call.
_DEFAULT_TIMEOUT_S = 30
_DEFAULT_TTL_S = 60
# 2026-09-25: a send() without an explicit timeout used to wait 30 s while the
# peer's worker is allowed ttl_s (60 s default) of wall time
# (a2a_worker.spawn_worker timeout=ttl_s). Every task taking 30-60 s therefore
# reported timeout_transport although the peer finished it — and the relay
# fallback then re-sent the identical envelope. The default now covers the
# worker's budget plus overhead (spawn, audit, response signing, transit):
# max(_DEFAULT_TIMEOUT_S, ttl_s + _TIMEOUT_MARGIN_S). An explicit timeout_s
# is always honoured as given.
_TIMEOUT_MARGIN_S = 15
# TCP connect (+TLS handshake) budget, separate from the read budget above: a
# dead host must fail fast as "not delivered" so the relay fallback still gets
# its turn inside the caller's patience, while a slow worker gets the full
# read budget.
_CONNECT_TIMEOUT_S = 10

# Maximum response body the sender will read from a remote receiver.
# The attachment cap is 16 files and 1 MiB raw IN TOTAL (a2a_attachments.MAX_ATTACHMENTS_TOTAL_BYTES),
# never 16 x 1 MiB: a valid response carrying the maximum is about 1.4 MiB of base64 plus the
# envelope, well under 2 MiB of JSON. Measured per transport (T-0301,
# test_a2a_attachment_limit_measured_e2e.py): 1 048 576 raw bytes is the accepted maximum on both
# direct HTTP and the relay, in both directions; the transports themselves would carry up to
# 3 069 KiB raw (the 4 MiB envelope cap of a2a_http_server and of the relay plaintext). We cap the
# read at 6 MiB to leave headroom without accepting unbounded streams.
# Rogue receivers that stream more raise TransportError("response_too_large")
# (ADR-0099 iter-5 finding MED-IT5-03).
_MAX_RESPONSE_BYTES = 6 * 1024 * 1024  # 6 MiB


# ── No-redirect opener (SSRF hardening, 2026-07-19) ────────────────────────
#
# The default urllib opener silently FOLLOWS 3xx redirects. A paired peer with
# a valid global stored URL could therefore 302 our signed POST (or ping) to
# http://127.0.0.1 / 169.254.169.254 — turning an authenticated peer into an
# SSRF pivot despite the danger-category host gate on the STORED url. We route
# every outbound A2A POST/ping through an opener whose redirect handler refuses
# to follow: a 3xx becomes an ``HTTPError`` (categorised as a transport error),
# never a silent internal fetch.
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None  # do not follow — urlopen raises HTTPError for the 3xx


def _nudge_presence(endpoint_id: str) -> None:
    """A delivery that could not reach the peer is a presence observation.

    Presence is decided by the connectivity manager's probe (``a2a_connectivity.presence``:
    the newest check wins, a probe runs every ``PRESENCE_INTERVAL_S`` = 60 s). Without this
    nudge the feed kept showing a peer whose console had just refused the connection as
    "online" for up to a minute after the sender reported the failure (measured between
    two fresh installs, 2026-10-21). ``wake(kid)`` makes that connection's ping due now;
    the probe stamps the failed check and the next feed read says "offline". Best effort:
    no manager (CLI process, tests) is a no-op.
    """
    try:
        import a2a_connectivity  # noqa: PLC0415  # bridges/shared alias of core.a2a.a2a_connectivity
        a2a_connectivity.wake(endpoint_id)
    except Exception:  # noqa: BLE001 — a presence nudge never changes a send's outcome
        pass


class _ConnectTimeoutMixin:
    """Split connect/read timeouts for http.client connections.

    urllib applies ONE ``timeout`` to connect and to every read. The sender
    needs them apart (2026-09-25): whether a failure happened BEFORE the
    request reached the peer decides whether the relay fallback may run (see
    TransportError.maybe_delivered), so a dead host must fail inside a short
    connect budget and surface as a pre-send URLError, while an accepted
    request waits the full read budget."""

    _corvin_connect_timeout: "float | None" = None

    def connect(self):  # noqa: D401
        ct = self._corvin_connect_timeout
        if ct is None:
            return super().connect()  # type: ignore[misc]
        read_timeout = self.timeout  # type: ignore[attr-defined]
        self.timeout = ct  # type: ignore[attr-defined]
        try:
            super().connect()  # type: ignore[misc]  # TCP (+TLS handshake for https)
        finally:
            self.timeout = read_timeout  # type: ignore[attr-defined]
        sock = getattr(self, "sock", None)
        if sock is not None:
            sock.settimeout(read_timeout)


class _HTTPConnCT(_ConnectTimeoutMixin, http.client.HTTPConnection):
    pass


class _HTTPSConnCT(_ConnectTimeoutMixin, http.client.HTTPSConnection):
    pass


def _conn_factory(cls: Any, connect_timeout: "float | None") -> Any:
    def _make(host: str, **kwargs: Any) -> Any:
        conn = cls(host, **kwargs)
        conn._corvin_connect_timeout = connect_timeout
        return conn
    return _make


class _SplitTimeoutHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):  # noqa: D401
        return self.do_open(
            _conn_factory(_HTTPConnCT, getattr(req, "_corvin_connect_timeout", None)), req)


class _SplitTimeoutHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):  # noqa: D401
        kwargs: dict = {"context": self._context}
        if "_check_hostname" in self.__dict__:  # Python <= 3.11 signature
            kwargs["check_hostname"] = self._check_hostname
        return self.do_open(
            _conn_factory(_HTTPSConnCT, getattr(req, "_corvin_connect_timeout", None)),
            req, **kwargs)


_NO_REDIRECT_OPENER = urllib.request.build_opener(
    _NoRedirect, _SplitTimeoutHTTPHandler, _SplitTimeoutHTTPSHandler)


# ── Exceptions ────────────────────────────────────────────────────────────

class SendError(Exception):
    """Base for outbound A2A errors. The reason is audit-only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EndpointError(SendError):
    """Registry / config issue (unknown, disabled, world-readable)."""


#: TransportError reasons that PROVE the request never reached a receiver —
#: nothing to replay, nothing possibly executing. See TransportError.
_NOT_DELIVERED_REASONS = frozenset({
    "connection_failed",
    "relay_fallback_disabled", "relay_not_configured",
    "relay_endpoint_config_incomplete",
})
#: HTTP statuses that prove no A2A receiver accepted the request: the route is
#: absent / the method is wrong / the server is not the one addressed — e.g.
#: the peer's old IP now answered by another box. The receiver route itself
#: never answers these for an envelope (a2a_http_server / gateway app).
_NOT_DELIVERED_HTTP = frozenset({404, 405, 421})


class TransportError(SendError):
    """HTTP transport failure (timeout, refused, non-200 body).

    ``maybe_delivered`` (2026-09-25) — whether the request may have reached
    the peer's receiver. The relay fallback re-sends the IDENTICAL envelope
    (same nonce), so it may only run when this is False: after a read timeout
    the peer is typically still executing the task, rejects the second copy
    as a nonce replay, and the caller saw a "rejected" for a task that was in
    fact running. Inferred from the reason when not given: only pre-send
    failures (connect refused / DNS / connect timeout / body never fully
    sent / relay not even attempted) and routing-miss statuses are "not
    delivered"; every post-send failure (read timeout, 5xx, oversize or
    invalid response) is conservatively "maybe delivered".
    """

    def __init__(self, reason: str, http_status: int | None = None, *,
                 maybe_delivered: bool | None = None) -> None:
        super().__init__(reason)
        self.http_status = http_status
        if maybe_delivered is None:
            maybe_delivered = not (
                reason in _NOT_DELIVERED_REASONS
                or (http_status is not None and http_status in _NOT_DELIVERED_HTTP)
            )
        self.maybe_delivered = maybe_delivered


def _relay_fallback_enabled() -> bool:
    """Is the ``a2a_relay_fallback`` flag on for this process's tenant?

    A subprocess that cannot import ``corvin_core`` (an MCP server or CLI with
    a narrow PYTHONPATH) used to read the ImportError as "flag off": the relay
    was skipped and a peer that is only reachable through it failed as
    ``unreachable``, although the same instance's pings used the relay fine.
    The operator's overlay file is the flag's source of truth, so read it
    directly when the resolver is missing. Never raises.
    """
    try:
        from corvin_core import feature_flags as _ff  # type: ignore[import-not-found]  # noqa: PLC0415
        return bool(_ff.is_enabled("a2a_relay_fallback"))
    except ImportError:
        pass
    except Exception:  # noqa: BLE001 — a broken resolver degrades to the overlay
        pass
    try:
        tenant = os.environ.get("CORVIN_TENANT_ID") or "_default"
        if not _re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", tenant):
            return False
        home = os.environ.get("CORVIN_HOME") or str(Path.home() / ".corvin")
        overlay = Path(home) / "tenants" / tenant / "global" / "features.json"
        flags = json.loads(overlay.read_text(encoding="utf-8")).get("flags", {})
        return flags.get("a2a_relay_fallback") is True
    except Exception:  # noqa: BLE001 — missing/unreadable overlay = dark
        return False


class ResponseVerificationError(SendError):
    """Signature mismatch, malformed response, or instance_id pin miss."""


# ── Endpoint registry ─────────────────────────────────────────────────────

class RemoteEndpointRegistry:
    """Per-call config loader for outbound endpoints.

    File layout: ``operator/cowork/remote_endpoints/<endpoint_id>.json``,
    mode 0600. Schema::

        {
          "endpoint_id":    "<id>",          # must match filename
          "url":            "http://host:port/v1/a2a/receive",
          "hmac_key":       "<hex>",         # local→remote: signs outbound
          "recv_key":       "<hex>",         # remote→local: verifies inbound
          "instance_id":    "<uuid-or-empty>",  # pin (empty = any)
          "enabled":        true,
          "default_ttl_s":  60
        }
    """

    def __init__(self, endpoints_dir: Path | str | None = None) -> None:
        env = os.environ.get(_REMOTE_ENDPOINTS_ENV)
        if env:
            self._dir = Path(env)
        elif endpoints_dir is not None:
            self._dir = Path(endpoints_dir)
        else:
            self._dir = _REMOTE_ENDPOINTS_DEFAULT

    def load(self, endpoint_id: str) -> dict:
        # Path-traversal guard (same shape as OriginRegistry).
        if (
            not endpoint_id
            or "/" in endpoint_id
            or "\\" in endpoint_id
            or endpoint_id.startswith(".")
            or ":" in endpoint_id
        ):
            raise EndpointError("invalid_endpoint_id")

        path = self._dir / f"{endpoint_id}.json"
        if not path.exists():
            raise EndpointError("unknown_endpoint")

        # No-op on Windows: NTFS has no POSIX group/other bits, so
        # os.stat().st_mode always reports a permissive-looking value there
        # regardless of the file's real ACLs — the check would otherwise
        # reject EVERY endpoint file unconditionally (confirmed: CPython's
        # nt stat mirrors the owner bits onto group/other, so this bitmask
        # can never be zero for an existing, readable file on Windows),
        # making outbound A2A send() 100% non-functional. Same guard as
        # instance_identity.py::_validate_mode_strict, applied here because
        # this check gates every RemoteEndpointRegistry.load() call — i.e.
        # every A2A send — not just identity-file reads.
        if not sys.platform.startswith("win"):
            file_stat = path.stat()
            if file_stat.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise EndpointError("endpoint_file_world_readable")

        with path.open("r", encoding="utf-8") as fh:
            config = json.load(fh)

        # ADR-2295: an offline pair this side's operator has not confirmed (out-of-band
        # fingerprint) is refused on its state alone, whatever `enabled` says. Checked
        # first so the refusal names the real cause.
        # Same rule as a2a_offline_pairing.is_unconfirmed: a record of the new flow
        # (pairing_mode offline) is unconfirmed unless oob_state == confirmed, so
        # deleting oob_state does not make a pending pair a legacy one (review F3).
        if ((config.get("pairing_mode") == "offline" or "oob_state" in config)
                and config.get("oob_state") != "confirmed"):
            raise EndpointError("endpoint_offline_pair_unconfirmed")
        # The PEER ended this pairing (its signed revoke notice stamped `_peer_revoked_at`,
        # a2a_friendship._process_revoke_notice): nothing is sent to it any more. The console
        # already counts such a record as holding no licence seat.
        if config.get("_peer_revoked_at"):
            raise EndpointError("endpoint_peer_revoked")
        if not config.get("enabled", False):
            raise EndpointError("endpoint_disabled")

        required = {"endpoint_id", "url", "hmac_key", "recv_key"}
        missing = required - set(config.keys())
        if missing:
            raise EndpointError(f"missing_fields:{','.join(sorted(missing))}")

        # Sanity: endpoint_id inside the file must match the filename.
        if config["endpoint_id"] != endpoint_id:
            raise EndpointError("endpoint_id_mismatch")

        return config

    def list_ids(self) -> list[str]:
        """List configured endpoint_ids (sorted). Best-effort; ignores
        unreadable files."""
        if not self._dir.exists():
            return []
        out: list[str] = []
        for entry in sorted(self._dir.iterdir()):
            if entry.is_file() and entry.suffix == ".json":
                out.append(entry.stem)
        return out

    def peek_label(self, endpoint_id: str) -> str:
        """Best-effort label read WITHOUT the load() gates (works for
        disabled endpoints too). Returns \"\" when unreadable/absent.

        The stored value is re-sanitized on read (A4, 2026-07-20): records
        written before the ingestion sanitizer existed may carry raw
        peer-token labels, and this is a delivery point (MCP
        ``a2a_list_endpoints``, ``resolve()``, CLI listings)."""
        if (
            not endpoint_id
            or "/" in endpoint_id
            or "\\" in endpoint_id
            or endpoint_id.startswith(".")
            or ":" in endpoint_id
        ):
            return ""
        path = self._dir / f"{endpoint_id}.json"
        try:
            with path.open("r", encoding="utf-8") as fh:
                return _sanitize_label(json.load(fh).get("label") or "")
        except Exception:
            return ""

    @staticmethod
    def _norm(s: str) -> str:
        """Canonical comparison form: NFC + casefold + strip. Two labels that
        render identically MUST compare equal here, otherwise a homoglyph/NFD
        twin (peer-authored labels are only length-capped upstream) would
        evade the ambiguity guard and misroute a signed task."""
        import unicodedata as _ud
        return _ud.normalize("NFC", s).casefold().strip()

    def resolve(self, name: str) -> str:
        """Resolve a user/agent-supplied reference (endpoint_id OR connection
        name/label) to an endpoint_id.

        Resolution order: exact id → unique label → unique id-prefix. An
        exact endpoint_id match wins deterministically (ids are
        operator-assigned and unique; a peer-controlled label must not be
        able to shadow a foreign id — A3, 2026-07-20). Below that, any
        collision that points at *different* endpoints raises
        ``EndpointError("ambiguous_endpoint_ref")`` rather than silently
        picking one — a signed task must never go to a guessed peer. Falls
        through to the original name (so ``load()`` reports 'unknown_endpoint'
        with full context) only when nothing matches.
        """
        if not name or not self._dir.exists():
            return name

        ids = self.list_ids()
        q = self._norm(name)

        exact_id = name if (self._dir / f"{name}.json").exists() else None

        label_matches = {
            eid for eid in ids
            if (lbl := self.peek_label(eid)) and self._norm(lbl) == q
        }
        prefix_matches = {eid for eid in ids if self._norm(eid).startswith(q)}

        # Collect every distinct endpoint the reference could designate,
        # honoring precedence but treating any conflict across match types
        # as ambiguous (F1/F2 misrouting: label shadowing a prefix, etc.).
        if exact_id is not None:
            # A3 (2026-07-20): the exact endpoint_id match wins DETERMINISTICALLY.
            # endpoint_ids are operator-assigned and unique; labels are
            # peer-controlled (sanitized but content-free). If a colliding
            # label could make the exact-id reference ambiguous, a peer that
            # sets its label equal to ANOTHER peer's id would render that
            # victim unaddressable via CLI and MCP — a peer-triggerable
            # availability DoS. Labels are therefore consulted only when no
            # exact id match exists; label↔label collisions below stay
            # fail-closed ambiguous.
            return exact_id

        if len(label_matches) > 1:
            raise EndpointError(f"ambiguous_endpoint_ref:{name}")
        if len(label_matches) == 1:
            (only_label,) = tuple(label_matches)
            if prefix_matches - {only_label}:
                raise EndpointError(f"ambiguous_endpoint_ref:{name}")
            return only_label

        if len(prefix_matches) == 1:
            return next(iter(prefix_matches))

        return name


# ── Error Taxonomy (ADR-0197) ─────────────────────────────────────────────

class ErrorCategory:
    """ADR-0197: Typed error categories for A2A send/ping failures.

    Replaces generic "error" status with specific categories that help callers
    decide what to do next (retry, fallback, diagnostic) without guessing.
    """
    UNREACHABLE = "unreachable"                # connection_failed: DNS/refused/TLS
    TIMEOUT_TRANSPORT = "timeout_transport"    # Sender-side connect/read timeout
    TIMEOUT_REMOTE = "timeout_remote"          # Receiver-side worker/engine timeout
    REJECTED = "rejected"                      # Receiver explicitly rejected (TTL, revocation, rate limit, house-rules)
    FILTERED = "filtered"                      # House-rules (L44) blocked the instruction
    AUTH_FAILED = "auth_failed"                # Bad/missing signature, task_id mismatch
    HTTP_ERROR = "http_error"                  # HTTP 4xx/5xx before A2A logic
    PROTOCOL_ERROR = "protocol_error"          # Invalid/oversized response JSON
    INTERNAL_ERROR = "internal_error"          # Catch-all: exceptions, system errors

    # All known values for validation
    ALL = {
        UNREACHABLE, TIMEOUT_TRANSPORT, TIMEOUT_REMOTE, REJECTED, FILTERED,
        AUTH_FAILED, HTTP_ERROR, PROTOCOL_ERROR, INTERNAL_ERROR,
    }


# ── Sender ────────────────────────────────────────────────────────────────

def reconnect_bind_canonical(kid: str, new_url: str, nonce: str, bind_ts: int,
                             sender_pub: str) -> bytes:
    """What a reconnect push's binding MAC covers (sender and receiver).
    ``bind_ts`` (round 7): without a time in the MAC a recorded push could be
    re-signed with a fresh envelope ``issued_at`` once its nonce aged out of
    the replay store — the receiver checks it against the same ±300 s window.
    ``sender_pub`` (round 9): both ends derive the SAME binding secret, so
    without a direction a push A sent to B verified at A too — a token holder
    could reflect it and re-point A's endpoint for B at A itself. The sender's
    binding public key names the direction; each side knows it (its own key /
    the stored ``_peer_bind_pub``)."""
    return (f"corvin-a2a-reconnect|{kid}|{sender_pub}|{new_url}|{nonce}|{bind_ts}"
            .encode("utf-8"))


#: Mirrors a2a_worker.MAX_INSTRUCTION_BYTES (the receiver's cap, after NFKC).
MAX_INSTRUCTION_BYTES = 16 * 1024
# Must match a2a_worker.ATTACHMENTS_ONLY_INSTRUCTION.
ATTACHMENTS_ONLY_INSTRUCTION = "Please look at the attached file(s)."


#: Default result_schema for a send() without one: the worker's free-text
#: reply, which ``a2a_worker.parse_worker_output`` wraps as ``{"output": ...}``.
CHAT_RESULT_SCHEMA: dict = {
    "type": "object",
    "properties": {"output": {"type": "string"}},
}


@dataclass
class SendResult:
    """Outcome of a sender.send() call (ADR-0197 typed errors).

    Attributes
    ----------
    ok            : bool   — True iff response verified and status not in ("rejected", "timeout")
    status        : str    — "ok" | "filtered" | "rejected" | "timeout" | "error" (legacy; see error_category)
    task_id       : str
    instance_id   : str    — receiver instance_id from the response
    instance_id_match : bool — receiver matched the pinned instance_id (or
                              no pin configured)
    data          : dict   — filtered response data, or {} on error
    attachments   : list   — list of Attachment dicts returned by receiver
                              (already digest-verified)
    duration_ms   : int
    error_category : str | None — ADR-0197: specific failure reason (e.g. "unreachable", "auth_failed")
    error_detail   : str | None — Sanitized error detail (max 256 chars), never raw exception text
    """
    ok: bool
    status: str
    task_id: str
    instance_id: str
    instance_id_match: bool
    data: dict
    attachments: list
    duration_ms: int
    error_category: str | None = None
    error_detail: str | None = None
    # The request may have reached the peer (read timeout after send, 5xx,
    # relay "delivered, no answer"): the peer may be running the task. Not a
    # failure to retry blindly — a resend runs it a second time.
    maybe_delivered: bool = False
    # ADR-0116 anchors of this exchange (ADR-2232 exposes them to callers):
    # our chain tail sent in the envelope, the peer's tail from its signed
    # response. "" = unavailable. Lets a cross-peer trace cite both chains.
    our_chain_tail: str = ""
    peer_chain_tail: str = ""
    # ADR-2292: the peer's engine-attested usage block from the SIGNED response, re-checked
    # against the closed shape (a2a_usage.parse_usage_block); ``{}`` when the peer sent none
    # (an old receiver, or an engine that reported no model) or the block was malformed.
    # Token counts and a model id only — never a price: the requester prices them itself.
    usage: dict = field(default_factory=dict)
    # ADR-2287: output files above the inline cap, as SIGNED references
    # ``{name, mime, size, sha256, classification, ref_id, inline: false}`` (shape-checked by
    # ``a2a_objects.validate_reference``). Fetch the bytes with :meth:`RemoteTriggerSender.pull_object`.
    # ``attachments`` above stays inline-only, so every existing reader is unchanged.
    attachment_refs: list = field(default_factory=list)


@dataclass
class ObjectPullResult:
    """Outcome of :meth:`RemoteTriggerSender.pull_object` (ADR-2287).

    ``ok`` only when every chunk verified and the final sha256 equals the signed reference's.
    ``reason`` is a closed code from ``a2a_objects.REFUSALS`` on failure. ``data`` holds the bytes
    when no ``dest`` was given; with ``dest`` the verified object is at ``path`` and ``data`` is None.
    """
    ok: bool
    reason: str = ""
    size: int = 0
    sha256: str = ""
    data: "bytes | None" = None
    path: "str | None" = None
    via: str = "direct"
    duration_ms: int = 0


@dataclass
class PingResult:
    """Outcome of a sender.ping() call (ADR-0199 lightweight liveness check).

    Attributes
    ----------
    reachable      : bool   — True iff peer returned a SIGNED, verified response
    source         : str    — "network_probe" (a "heartbeat_cache" fast path is
                              a future, receiver-side iteration; the sender-side
                              stub was removed 2026-07-19 — it referenced a
                              nonexistent symbol and an in-memory cross-process
                              cache cannot work)
    error_category : str | None — ADR-0197: failure reason if reachable=False
    error_detail   : str | None — Template-based error detail (ADR-0197 §2)
    task_capacity  : str | None — "available" | "limit_reached" as the peer reports it
                              (ADR-2242 §8); None for a peer that does not say
    duration_ms    : int    — Wall time spent (network: 2-10s max)
    via            : str    — "direct" or "relay" (ADR-0258 Stage 3) — which
                              transport actually answered. Console surfaces
                              this so an operator can see a connection is
                              alive only via relay fallback, not just ACTIVE.
    """
    reachable: bool
    source: str
    error_category: str | None = None
    error_detail: str | None = None
    duration_ms: int = 0
    via: str = "direct"
    task_capacity: str | None = None


# ── ADR-0197 §2: FIXED TEMPLATE SET for error_detail ──────────────────────
# error_detail (SendResult / PingResult / audit) is ALWAYS drawn from this
# closed set of fixed strings — never str(exc) verbatim, never interpolated
# peer-controlled text. Denylist-style regex scrubbing was rejected during
# the 2026-07-19 adversarial review: it leaked API tokens (sk-ant-…),
# Bearer JWTs, Discord UIDs (17-19 digit numbers), hostnames
# (host.fritz.box:8443) and 64-char hex keys straight into audit.jsonl.
# An allowlist of templates cannot leak by construction.
_ERROR_DETAIL_GENERIC = "error_detail_unavailable"
# The peer's signed revoke notice ended this pairing: say so, not "unavailable" (that text also
# covers a disabled endpoint, which the operator can re-enable - this one cannot be).
_PEER_REVOKED_DETAIL = "The partner ended this pairing - pair again to resume"

# ADR-2295: an offline pair this side's operator has not confirmed (oob_state pending).
_OFFLINE_PAIR_UNCONFIRMED_DETAIL = (
    "Offline pair not confirmed on this side - compare the fingerprint with the "
    "other operator and run corvin-a2a pair-confirm"
)
_ERROR_DETAIL_TEMPLATES = frozenset({
    "Response body exceeded maximum size",
    "HTTP error",
    "Unable to reach endpoint (DNS/connection refused)",
    "HTTP request timeout",
    "Response is not valid JSON",
    "Response is not a JSON object",
    "Response signature verification failed",
    "Response encoding error",
    "Receiver key configuration error",
    "Endpoint config unavailable",
    "Instance ID mismatch",
    "Invalid attachment",
    "Invalid response attachment",
    "unexpected_receiver_status",
    "Unsigned ping response rejected",
    "Peer rejected ping",
    # 2026-09-25 (reflection guard / relay taxonomy)
    "Response originated from this instance",
    "Message exceeds relay size limit",
    "Relay response timeout",
    "Relay transport error",
    # a2a.network is a member-only capability (ADR-0700 §2.1) — the local gate
    # refused before anything left this machine.
    "A2A network requires a member seat",
    _OFFLINE_PAIR_UNCONFIRMED_DETAIL,
    _PEER_REVOKED_DETAIL,
    _ERROR_DETAIL_GENERIC,
})
# WHY a peer's worker path refused a task (a2a_worker.WorkerResult.reason_code, carried in
# the signed response data). Fixed texts only: a peer-supplied string is never shown or
# audited verbatim. Each text says who has to act and what to look at.
_WORKER_REFUSAL_TEXT: dict[str, str] = {
    "data_flow": "The peer's data-flow gate blocked the task (its data class is not allowed for the peer's engine)",
    "gate_error": "A safety gate on the peer failed and refused the task (fail-closed) - try again later",
    "gate": "The peer refused the task: its engine credentials cannot be handed to a task with file or "
            "shell access (the peer's operator can grant this origin a narrower tool set)",
    "egress": "The peer's network-egress policy blocks its agent engine",
    "house_rules": "The peer's acceptable-use gate refused the task",
    "house_rules_unavailable": "The peer's acceptable-use gate is unavailable and refused the task (fail-closed) - "
                               "check the peer's installation",
    "quota": "The peer's daily compute limit is used up (only a peer on the free pool has one - a lapsed licence "
             "or an operator-lowered pool, 10 agent tasks per day shared with its own chat; it resets at 00:00 UTC) "
             "- try again tomorrow, or have the peer's operator renew its licence",
    "license": "The peer's licence check failed",
    "attachments": "The peer could not store the attachments",
    "engine_unavailable": "The peer's agent engine could not start - check that Claude Code is installed "
                          "and signed in on the peer",
    "engine_failed": "The peer's agent engine failed to run the task (for example a usage limit or a "
                     "sign-in problem on the peer) - try again later",
    "engine_error": "The peer's agent engine reported an error while working on the task",
    "engine_usage_limit": "The peer's agent engine hit its usage limit - the task was not run; "
                          "send it again after the limit resets (do not retry right away)",
    "engine_auth": "The peer's agent engine is not signed in or its login expired - "
                   "the peer's operator has to sign in again before tasks can run",
    "refused": "The peer refused the task",
}
#: A rejection that names no reason at all — an older peer build, or a refusal path that
#: predates reason codes. Says so instead of leaving the operator with a bare "rejected".
_OPAQUE_REFUSAL_TEXT = ("The peer refused the task without naming a reason (an older build, or it no longer recognises "
                        "this connection). Check its audit log for house_rules.* / A2A.engine_spawned, its engine "
                        "sign-in and its licence (a peer whose licence lapsed falls back to the free pool of 10 agent "
                        "tasks per day and refuses the 11th until 00:00 UTC)")

# Closed rejection reasons a signed "rejected" may carry (review R3) — the
# fixed texts _PUBLIC_REJECTION_TEXT maps them to are templates like the rest.
_ERROR_DETAIL_TEMPLATES = frozenset(_ERROR_DETAIL_TEMPLATES) | frozenset(_WORKER_REFUSAL_TEXT.values()) | frozenset({
    _OPAQUE_REFUSAL_TEXT,
    "The peer only accepts verified CorvinOS instances (Corvin Labs identity certificate) and this "
    "instance has none - without a licence, the peer's operator has to allow this connection by "
    "setting require_ibc to false on their side",
    "The peer reports this instance's identity or pairing as revoked - pair again",
    "The peer is rate-limiting this connection - try again shortly",
    "The peer saw this message before (replay protection)",
    "The clocks of the two instances differ too much - check the system time on both",
    "The peer does not allow this kind of request on this connection",
    "The peer has disabled this connection",
    "The peer's licence allows no more A2A connections",
    "The peer requires a verified build this instance cannot provide",
    "The peer is busy with other tasks - try again in a moment",
    "The peer did not accept this group message (not a member there, or the group is unknown to it)",
    # ADR-2294: refused locally - classified data to an endpoint whose GDPR role is unset.
    *_endpoint_role.refusal_texts(),
})

# ADR-0197 §2: the only non-template content ever emitted as error_detail is
# an exception *type name*, allowlist-validated against this closed set.
# Unknown / user-defined exception types collapse to "internal_error".
_ALLOWED_EXC_TYPE_NAMES = frozenset({
    # Local SendError family
    "SendError", "EndpointError", "TransportError", "ResponseVerificationError",
    # OS / socket layer
    "OSError", "ConnectionError", "ConnectionResetError",
    "ConnectionRefusedError", "ConnectionAbortedError", "BrokenPipeError",
    "TimeoutError", "InterruptedError", "PermissionError",
    "FileNotFoundError", "gaierror", "herror", "timeout",
    # TLS
    "SSLError", "SSLCertVerificationError", "SSLEOFError", "CertificateError",
    # urllib / http.client
    "URLError", "HTTPError", "InvalidURL", "RemoteDisconnected",
    "IncompleteRead", "BadStatusLine", "LineTooLong", "HTTPException",
    # Parsing / runtime
    "ValueError", "TypeError", "KeyError", "AttributeError",
    "JSONDecodeError", "UnicodeDecodeError", "UnicodeError",
    "MemoryError", "OverflowError", "RecursionError",
})


def _safe_exc_type_name(exc: "BaseException | str") -> str:
    """Closed-set exception type name, or "internal_error" for unknown types."""
    name = exc if isinstance(exc, str) else exc.__class__.__name__
    return name if name in _ALLOWED_EXC_TYPE_NAMES else "internal_error"


def _sanitize_error(reason: str | None) -> str | None:
    """ADR-0197 §2: template-gate an error detail string.

    Returns the input only when it is a member of the fixed template set or
    an allowlisted exception type name; everything else — including raw
    exception text, tokens, hostnames, UIDs — collapses to the generic
    template. This is allowlist (fail-closed), not denylist scrubbing.
    """
    if not reason:
        return None
    text = str(reason)
    if text in _ERROR_DETAIL_TEMPLATES or text in _ALLOWED_EXC_TYPE_NAMES:
        return text
    if text == "internal_error":
        return text
    return _ERROR_DETAIL_GENERIC


_NETWORK_DENIED_DETAIL = "A2A network requires a member seat"


def _network_denied(entry_point: str) -> str | None:
    """``a2a.network`` gate (ADR-0700 §2.1): a fixed error_detail, or None if allowed.

    Fail-closed — a missing or broken gate module is a refusal, never a pass.
    """
    try:
        try:
            import a2a_license_gate as _gate  # type: ignore[import-not-found]  # noqa: PLC0415
        except ImportError:
            from corvin_operator.bridges.shared import a2a_license_gate as _gate  # noqa: PLC0415
        _gate.require_a2a_network(entry_point=entry_point)
    except Exception:  # noqa: BLE001 — any failure, incl. a missing module, denies
        return _NETWORK_DENIED_DETAIL
    return None


# ── ADR-0197 fail-closed audit backstop (analogous to telemetry _assert_safe) ─
# Every audited details dict passes through _assert_audit_details_safe before
# it reaches the hash chain. Free-form values are DROPPED (replaced with
# "redacted"), never raised on — the send path must not fail because of the
# backstop.
_AUDIT_ALLOWED_KEYS = frozenset({
    "endpoint_id", "task_id", "instance_id_match", "status", "duration_ms",
    "reason", "ttl_s", "nonce_prefix", "http_status", "error_category",
    "error_detail", "attachments_count", "our_chain_tail", "peer_chain_tail",
    "match", "reachable", "source",
    # which transport carried the exchange — closed enum, see _AUDIT_VIA_VALUES.
    # Was missing, so ping_result's via landed in the chain as "redacted".
    "via",
    # ADR-2292: the peer's signed usage block as scalars (four ints + a model id that must
    # match a2a_usage.MODEL_ID_RE, checked in _is_safe_audit_value).
    "model_id", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    # ADR-2294: the payload grade of a locally refused send (PUBLIC/INTERNAL/CONFIDENTIAL/SECRET).
    "data_class",
    # ADR-2287 A2A.object_fetched: an 8-char ref-id prefix, the object size, a 16-hex digest prefix.
    "ref_prefix", "size", "sha_prefix",
})
_AUDIT_VIA_VALUES = frozenset({"direct", "relay"})
_AUDIT_STATUS_VALUES = frozenset({
    "sent", "ok", "error", "rejected", "filtered", "timeout",
})
# reason: enum-ish machine token, must start with a letter (rejects digit-only
# Discord UIDs and most hex keys), optional ":sub_token,sub_token" suffix
# (missing_fields:hmac_key,recv_key / transport_error:OSError). Length caps
# reject 64-char hex keys and JWTs.
_AUDIT_REASON_RE = _re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,47}(:[A-Za-z0-9_,]{1,48})?$")
# ids / prefixes / source: uuid-, hex-, or enum-shaped, no dots (rejects
# hostnames), no spaces, bounded length.
_AUDIT_ENUMISH_RE = _re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


def _is_safe_audit_value(key: str, value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        # 2026-07-19 fix: do NOT blanket-trust numerics. A Discord-UID-shaped
        # int (17-19 digits) previously short-circuited to True BEFORE the
        # per-key regex, so its string form was redacted but the int form
        # leaked verbatim. Bound the magnitude: 10^13 is generous for every
        # legitimate numeric audit field (ttl_s, http_status, duration_ms of a
        # single op, counters, epoch-ms timestamps ~1.7e12) yet well below
        # snowflake range (smallest Discord IDs ~4e15). Non-finite floats
        # (inf/NaN) fail the comparison and are redacted.
        try:
            return abs(value) < 10**13
        except (TypeError, ValueError):
            return False
    if not isinstance(value, str):
        return False
    if value == "":
        return True
    if key == "error_category":
        return value in ErrorCategory.ALL
    if key == "error_detail":
        return (value in _ERROR_DETAIL_TEMPLATES
                or value in _ALLOWED_EXC_TYPE_NAMES
                or value == "internal_error")
    if key == "status":
        return value in _AUDIT_STATUS_VALUES
    if key == "via":
        return value in _AUDIT_VIA_VALUES
    if key == "reason":
        return bool(_AUDIT_REASON_RE.match(value))
    if key == "model_id":
        return a2a_usage.valid_model_id(value)
    return bool(_AUDIT_ENUMISH_RE.match(value))


def _assert_audit_details_safe(details: dict) -> dict:
    """Fail-closed backstop: allowlisted keys + enum/typename-shaped values only.

    On violation the offending value is replaced with "redacted" — the event
    still lands in the chain (visibility), the free-form payload does not.
    Never raises.
    """
    try:
        safe: dict = {}
        for k, v in dict(details).items():
            key = k if isinstance(k, str) else "redacted_key"
            if key not in _AUDIT_ALLOWED_KEYS:
                safe[key[:64]] = "redacted"
                continue
            safe[key] = v if _is_safe_audit_value(key, v) else "redacted"
        return safe
    except Exception:
        return {"reason": "audit_details_redacted"}


class RemoteTriggerSender:
    """Builds + signs TaskEnvelopes, posts them, verifies responses.

    Thread-safe: each call is self-contained; the registry reads its
    config file per call (no in-process cache).
    """

    def __init__(
        self,
        endpoints_dir: Path | None = None,
        registry: RemoteEndpointRegistry | None = None,
        *,
        instance_id: str | None = None,
        forge_se: Any = None,
    ) -> None:
        self._registry = registry or RemoteEndpointRegistry(endpoints_dir)
        # Cache instance_id at construction time so multiple senders in
        # the same process can attest distinct identities (E2E tests).
        if instance_id is not None:
            self._instance_id = instance_id
        else:
            try:
                self._instance_id = get_instance_id()
            except Exception:
                self._instance_id = ""
        # Injected forge_se for test isolation (avoids module-level patch conflicts).
        self._inst_forge_se = forge_se

    # ── Public API ────────────────────────────────────────────────────

    @staticmethod
    def _sanitize_error(reason: str | None) -> str | None:
        """ADR-0197: Delegate to module-level _sanitize_error for consistent PII redaction."""
        return _sanitize_error(reason)

    @staticmethod
    def _categorize_transport_error(exc: TransportError) -> tuple[str, str]:
        """ADR-0197: Map TransportError to (error_category, error_detail).

        Reasons generated by _http_post:
          - "response_too_large" → PROTOCOL_ERROR
          - "http_XXX" (status code) → HTTP_ERROR
          - "connection_failed" → UNREACHABLE
          - "timeout" → TIMEOUT_TRANSPORT
          - "invalid_response_json:..." → PROTOCOL_ERROR
          - "transport_error:..." → INTERNAL_ERROR
        """
        reason = str(exc.reason or "transport_error")

        if reason == "response_too_large":
            return ErrorCategory.PROTOCOL_ERROR, RemoteTriggerSender._sanitize_error(
                "Response body exceeded maximum size"
            )
        elif reason.startswith("http_"):
            # http_XXX format; the numeric status travels in the separate
            # http_status audit field — the detail stays a fixed template.
            return ErrorCategory.HTTP_ERROR, RemoteTriggerSender._sanitize_error(
                "HTTP error"
            )
        elif reason == "connection_failed":
            return ErrorCategory.UNREACHABLE, RemoteTriggerSender._sanitize_error(
                "Unable to reach endpoint (DNS/connection refused)"
            )
        elif reason == "timeout":
            return ErrorCategory.TIMEOUT_TRANSPORT, RemoteTriggerSender._sanitize_error(
                "HTTP request timeout"
            )
        elif reason.startswith("invalid_response_json"):
            return ErrorCategory.PROTOCOL_ERROR, RemoteTriggerSender._sanitize_error(
                "Response is not valid JSON"
            )
        elif reason == "relay_error:message_too_large":
            return ErrorCategory.PROTOCOL_ERROR, RemoteTriggerSender._sanitize_error(
                "Message exceeds relay size limit"
            )
        elif reason == "relay_response_invalid":
            return ErrorCategory.PROTOCOL_ERROR, RemoteTriggerSender._sanitize_error(
                "Relay transport error"
            )
        elif reason.startswith("relay_error:"):
            # Invariant relied on by retrying callers (multi_instance_sync):
            # UNREACHABLE only when the relay provably did not deliver.
            if getattr(exc, "maybe_delivered", True):
                return ErrorCategory.TIMEOUT_TRANSPORT, RemoteTriggerSender._sanitize_error(
                    "Relay response timeout"
                )
            return ErrorCategory.UNREACHABLE, RemoteTriggerSender._sanitize_error(
                "Relay transport error"
            )
        else:
            # ADR-0197 §2 catch-all: emit ONLY the allowlisted exception type
            # name — never the free-form reason string (which may embed
            # str(exc) with tokens/hostnames from lower layers).
            return ErrorCategory.INTERNAL_ERROR, _safe_exc_type_name(exc)

    @staticmethod
    def _categorize_verification_error(exc: ResponseVerificationError) -> tuple[str, str]:
        """ADR-0197: Map ResponseVerificationError to (error_category, error_detail).

        Reasons generated by _verify_response:
          - "response_not_object" → PROTOCOL_ERROR
          - "missing_signature" → AUTH_FAILED
          - "canonical_encode_failed:..." → PROTOCOL_ERROR
          - "bad_recv_key:..." → INTERNAL_ERROR
          - "bad_signature" → AUTH_FAILED
          - "task_id_mismatch" → AUTH_FAILED
        """
        reason = str(exc.reason or "verification_failed")

        if reason == "response_not_object":
            return ErrorCategory.PROTOCOL_ERROR, RemoteTriggerSender._sanitize_error(
                "Response is not a JSON object"
            )
        elif reason in ("missing_signature", "bad_signature", "task_id_mismatch"):
            return ErrorCategory.AUTH_FAILED, RemoteTriggerSender._sanitize_error(
                "Response signature verification failed"
            )
        elif reason.startswith("canonical_encode_failed"):
            return ErrorCategory.PROTOCOL_ERROR, RemoteTriggerSender._sanitize_error(
                "Response encoding error"
            )
        elif reason.startswith("bad_recv_key"):
            return ErrorCategory.INTERNAL_ERROR, RemoteTriggerSender._sanitize_error(
                "Receiver key configuration error"
            )
        else:
            # ADR-0197 §2 catch-all: allowlisted exception type name only.
            return ErrorCategory.INTERNAL_ERROR, _safe_exc_type_name(exc)

    @staticmethod
    def _categorize_response_status(status: str) -> tuple[str | None, str | None, bool]:
        """ADR-0197: Map response status to (error_category, error_detail, ok).

        Receiver-side status values:
          - "ok" → (None, None, True)
          - "timeout" → (TIMEOUT_REMOTE, None, False)
          - "rejected" → (REJECTED, None, False)
          - "filtered" → (FILTERED, None, False)
          - other → (INTERNAL_ERROR, detail, False)
        """
        status = str(status or "error").lower().strip()

        if status == "ok":
            return None, None, True
        elif status == "timeout":
            return ErrorCategory.TIMEOUT_REMOTE, None, False
        elif status == "rejected":
            return ErrorCategory.REJECTED, None, False
        elif status == "filtered":
            return ErrorCategory.FILTERED, None, False
        else:
            # Unknown/unexpected status from receiver. The peer-supplied
            # status string is NEVER interpolated into error_detail — a
            # malicious receiver could inject arbitrary text into audit
            # records otherwise (2026-07-19 adversarial finding). Fixed
            # template, no interpolation.
            return ErrorCategory.INTERNAL_ERROR, RemoteTriggerSender._sanitize_error(
                "unexpected_receiver_status"
            ), False

    def send(
        self,
        endpoint_id: str,
        instruction: str,
        *,
        result_schema: dict | None = None,
        ttl_s: int | None = None,
        timeout_s: int | None = None,
        attachments: list | None = None,
        purpose_id: str | None = None,
        attestation: dict | None = None,
        group_id: str | None = None,
        task_id: str | None = None,
        feed_task_recorded: bool = False,
        federation: dict | None = None,
        thread_ref: dict | None = None,
        outbox_deadline_s: int | None = None,
        outbox_retry: bool = False,
        attachments_by_reference: bool = False,
    ) -> SendResult:
        """Send a signed TaskEnvelope and record the exchange in the A2A feed.

        ``outbox_deadline_s`` (T-0252, ADR-2300 step 2): a plain-text message that could not be delivered
        because the peer is offline or did not answer is KEPT in ``a2a_outbox`` for up to this many
        seconds and resent when the peer is back; the feed then shows "waiting" instead of a failure.
        ``outbox_retry`` is set only by ``a2a_outbox.drain`` for its own attempts.

        ``thread_ref`` (ADR-2235 Phase 1) labels the OUTBOUND feed record's
        author for the peer-thread UI — e.g. a moderated conversation's
        turn-prompt is generated by our own agent/framing, not typed by the
        operator, and must not render as "You". ``None`` (the default, every
        caller but ``conversation.py``) keeps today's rendering: the plain
        composer send IS operator-authored text.

        ``task_id`` + ``feed_task_recorded``: the console records the outbound
        message ("queued") the moment it accepts it, before the job waits for
        a send-pool worker — otherwise a message queued behind a hung peer
        was invisible and lost on restart (review R3). It then passes the same
        task_id here so the reply joins that record.

        See :meth:`_send_impl` for the protocol. The feed write (a2a_feed.py)
        happens after the send on EVERY return path and is best-effort: it can
        never change the result.
        """
        # a2a.network is member-only (ADR-0700 §2.1): refuse before anything is
        # recorded or sent. Every outbound caller — console, MCP a2a_send, CLI,
        # conversations, groups — comes through here.
        _denied = _network_denied("remote_trigger_sender.send")
        if _denied:
            refused = SendResult(
                ok=False, status="rejected", task_id=task_id or str(uuid.uuid4()),
                instance_id="", instance_id_match=False, data={}, attachments=[],
                duration_ms=0, error_category=ErrorCategory.REJECTED,
                error_detail=_sanitize_error(_denied),
            )
            # The console records the outbound row BEFORE calling send (feed_task_recorded):
            # without a response row it stayed "queued" forever on a Free install (2026-10-21).
            if feed_task_recorded and group_id is None:
                _record_feed_response(endpoint_id, refused, None)
            return refused
        # The receiver refuses instructions over 16 KiB (after NFKC) as an
        # "injection attempt" — refuse locally with a clear reason instead of
        # sending it and leaving a false security signal on the peer (round 7).
        try:
            import unicodedata as _ud  # noqa: PLC0415
            if len(_ud.normalize("NFKC", instruction or "").encode("utf-8")) > MAX_INSTRUCTION_BYTES:
                return SendResult(
                    ok=False, status="error", task_id=str(uuid.uuid4()),
                    instance_id="", instance_id_match=False, data={}, attachments=[],
                    duration_ms=0, error_category=ErrorCategory.PROTOCOL_ERROR,
                    error_detail="Message too long (max 16 KiB)",
                )
        except Exception:  # noqa: BLE001
            pass
        # ADR-2294: classified data needs a stated GDPR role on the endpoint. Refused before anything
        # is recorded as sent or leaves this machine; public data is unaffected.
        refused = self.outbound_refusal(endpoint_id, instruction, task_id=task_id)
        if refused is not None:
            if feed_task_recorded and group_id is None:
                _record_feed_response(endpoint_id, refused, None)
            return refused
        # A caller that declares no schema is having a conversation: accept the
        # worker's prose reply. The receiver deliberately answers an EMPTY
        # schema with {} (it only ever releases declared fields), so without
        # this every chat reply — Agent Hub, MCP a2a_send, the CLI — arrived
        # as an empty "filtered" response. An explicit schema (even {}) wins.
        if result_schema is None:
            result_schema = CHAT_RESULT_SCHEMA
        if attachments_by_reference:
            # ADR-2287: opt-in, merged into the schema the caller already has (or the default one).
            # The default schema itself is never replaced by anything else.
            result_schema = {**result_schema, "attachments_by_reference": True}
        task_id = task_id or str(uuid.uuid4())
        # The connection name travels with every feed record, so a
        # conversation stays readable after the connection is revoked.
        try:
            peer_label = (self._registry.load(endpoint_id) or {}).get("label")
        except Exception:  # noqa: BLE001 — unknown/disabled endpoint: no label
            peer_label = None
        # A group message lives in the group's own store (chat_group_store);
        # copying it into the 1:1 A2A feed showed group text in the peer's
        # direct conversation and kept it there after the group was deleted.
        # ADR-2232: a federation catalog request is control-plane, not a
        # conversation — it never enters the 1:1 feed. A federated TASK does.
        in_feed = group_id is None and not (
            isinstance(federation, dict) and federation.get("op") == "catalog")
        if in_feed and not feed_task_recorded:
            _record_feed_task(endpoint_id, task_id, instruction, attachments, peer_label, thread_ref)
        # Files without text: send a stand-in instruction so a receiver that
        # predates the worker-side substitution does not refuse it as an
        # empty-instruction injection (round 8). The feed keeps what was typed.
        wire_instruction = instruction
        if not (instruction or "").strip() and attachments:
            wire_instruction = ATTACHMENTS_ONLY_INSTRUCTION
        poller = _StagePoller(self, endpoint_id, task_id, ttl_s) if in_feed else None
        if poller is not None:
            poller.start()
        result = None
        try:
            result = self._send_impl(
                endpoint_id, wire_instruction,
                result_schema=result_schema, ttl_s=ttl_s, timeout_s=timeout_s,
                attachments=attachments, purpose_id=purpose_id,
                attestation=attestation, task_id=task_id, group_id=group_id,
                federation=federation,
            )
        finally:
            if poller is not None:
                poller.finish(result)
        kept = False
        if outbox_deadline_s is not None and in_feed and result is not None:
            kept = self._keep_in_outbox(endpoint_id, task_id, instruction, result, outbox_deadline_s,
                                        attachments=attachments, group_id=group_id,
                                        federation=federation)
        if in_feed and not kept:
            # An outbox attempt that failed in a way the outbox resolves (peer offline / no answer)
            # writes no row: the "waiting" row stays until the next attempt or the deadline.
            retried_unresolved = outbox_retry and not result.ok and (
                result.error_category in (ErrorCategory.UNREACHABLE, ErrorCategory.TIMEOUT_TRANSPORT)
                or bool(getattr(result, "maybe_delivered", False)))
            if not retried_unresolved:
                _record_feed_response(endpoint_id, result, peer_label)
        return result

    def outbound_refusal(self, endpoint_id: str, instruction: str, *,
                         task_id: str | None = None) -> "SendResult | None":
        """ADR-2294 outbound rule: a refused :class:`SendResult` (and one ``A2A.outbound_refused``
        record), or ``None`` when the send may proceed.

        Anything classified above ``PUBLIC`` toward an endpoint whose ``gdpr_role`` is ``unset`` is
        refused with ``endpoint_role_unset``. ``send`` calls this first; ``federation.delegate`` calls
        it before its own audit-first record so a refused task is never recorded as delegated. An
        endpoint that cannot be loaded is left to ``_send_impl``, which reports it.
        """
        try:
            cfg = self._registry.load(endpoint_id)
        except Exception:  # noqa: BLE001 - unknown/disabled endpoint: _send_impl refuses it
            return None
        reason, grade = _endpoint_role.outbound_refusal(cfg, instruction)
        if reason is None:
            return None
        tid = task_id or str(uuid.uuid4())
        self._audit_best_effort(
            "A2A.outbound_refused", "WARNING",
            {"endpoint_id": endpoint_id, "task_id": tid, "reason": reason, "status": "rejected",
             "data_class": grade},
        )
        return SendResult(
            ok=False, status="rejected", task_id=tid, instance_id="", instance_id_match=False,
            data={"reason": reason}, attachments=[], duration_ms=0,
            error_category=ErrorCategory.REJECTED,
            error_detail=_sanitize_error(_endpoint_role.refusal_text(grade)),
        )

    def _keep_in_outbox(self, endpoint_id: str, task_id: str, instruction: str, result: "SendResult",
                        deadline_s: int, *, attachments: list | None, group_id: str | None,
                        federation: dict | None) -> bool:
        """T-0252 / ADR-2300 step 2: keep a failed chat message for a later attempt.

        Only plain text (no attachments, group or federation traffic) and only a failure the outbox can
        resolve safely: the peer was unreachable, or no answer arrived in time (``a2a_outbox.drain`` then
        asks the peer with the signed stage query before it ever resends). Returns True when kept; the
        caller then writes no failure row — the feed API reports the entry as waiting (``waiting_view``).
        """
        try:
            if result.ok or attachments or group_id is not None or federation is not None:
                return False
            cat = result.error_category
            if cat not in (ErrorCategory.UNREACHABLE, ErrorCategory.TIMEOUT_TRANSPORT):
                return False
            import a2a_outbox as _outbox  # type: ignore[import-not-found]  # noqa: PLC0415
            maybe = bool(getattr(result, "maybe_delivered", False)) or cat == ErrorCategory.TIMEOUT_TRANSPORT
            entry = _outbox.enqueue(endpoint_id, task_id, instruction, deadline_s=deadline_s,
                                    maybe_delivered=maybe,
                                    elapsed_s=float(getattr(result, "duration_ms", 0) or 0) / 1000.0)
            if entry is None:
                return False
            self._audit_best_effort(
                "A2A.outbox_enqueued", "INFO",
                {"endpoint_id": endpoint_id, "task_id": task_id, "reason": str(cat),
                 "deadline_s": int(deadline_s)})
            return True
        except Exception:  # noqa: BLE001 — the outbox must never turn a failure into an exception
            return False

    def _send_impl(
        self,
        endpoint_id: str,
        instruction: str,
        *,
        result_schema: dict | None = None,
        ttl_s: int | None = None,
        timeout_s: int | None = None,
        attachments: list | None = None,
        purpose_id: str | None = None,
        attestation: dict | None = None,
        task_id: str | None = None,
        group_id: str | None = None,
        federation: dict | None = None,
    ) -> SendResult:
        """Send a signed TaskEnvelope to a registered endpoint.

        v3: ``attachments`` may be a list of
        :class:`a2a_attachments.Attachment` instances OR dicts in the
        same shape. Caps + name rules + digest are validated locally
        before sending; cap violations raise locally rather than burn a
        round-trip.

        Returns a :class:`SendResult`. Never raises on remote/transport
        failure — those land in the audit chain and surface as
        ``ok=False`` with a non-``"ok"`` status.
        """
        from a2a_attachments import (  # local import — circular-free
            Attachment, AttachmentError, validate_attachments,
        )

        start = time.time()
        task_id = task_id or str(uuid.uuid4())
        nonce = secrets.token_hex(32)

        # ── Normalize + validate outbound attachments BEFORE we sign ──
        att_dicts: list[dict] = []
        if attachments:
            for raw in attachments:
                if isinstance(raw, Attachment):
                    att_dicts.append(raw.to_dict())
                elif isinstance(raw, dict):
                    att_dicts.append(raw)
                else:
                    raise TypeError(
                        f"attachment must be Attachment or dict, "
                        f"got {type(raw).__name__}"
                    )
            try:
                validate_attachments(att_dicts)
            except AttachmentError as exc:
                # Local validation failure — surface as error result;
                # no audit event because the envelope never left.
                return SendResult(
                    ok=False, status="error", task_id=task_id,
                    instance_id="", instance_id_match=False,
                    data={}, attachments=[],
                    duration_ms=_ms(start),
                    error_category=ErrorCategory.PROTOCOL_ERROR,
                    error_detail=self._sanitize_error("Invalid attachment"),
                )

        # 1) Resolve endpoint config
        try:
            cfg = self._registry.load(endpoint_id)
        except EndpointError as exc:
            self._audit_best_effort(
                "A2A.response_rejected", "WARNING",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "reason": exc.reason, "status": "error",
                 "duration_ms": _ms(start)},
            )
            return SendResult(
                ok=False, status="error", task_id=task_id,
                instance_id="", instance_id_match=False, data={},
                attachments=[], duration_ms=_ms(start),
                error_category=ErrorCategory.INTERNAL_ERROR,
                error_detail=self._sanitize_error(
                    _OFFLINE_PAIR_UNCONFIRMED_DETAIL
                    if exc.reason == "endpoint_offline_pair_unconfirmed"
                    else _PEER_REVOKED_DETAIL if exc.reason == "endpoint_peer_revoked"
                    else "Endpoint config unavailable"),
            )

        ttl_s = int(ttl_s if ttl_s is not None else cfg.get("default_ttl_s", _DEFAULT_TTL_S))
        if timeout_s is None:
            # Not shorter than the peer's worker budget — see _TIMEOUT_MARGIN_S.
            timeout_s = max(_DEFAULT_TIMEOUT_S, ttl_s + _TIMEOUT_MARGIN_S)

        # ADR-0103 M2: build network membership attestation block.
        # Best-effort — if no SesT is available or crypto library missing,
        # the block is omitted and the receiver handles the grace period.
        net_att = self._build_network_attestation(cfg)

        # ADR-0116 M4: capture sender chain tail for cross-peer anchoring.
        # Best-effort — if unavailable, the envelope is sent without the field.
        # Prefer the injected instance se (test isolation) over the module-level
        # import so unit tests with a forge_se mock don't produce raw MagicMock
        # values that would be included in audit details.
        _forge_se_for_tail = self._inst_forge_se if self._inst_forge_se is not None else _forge_se
        sender_chain_tail: str | None = None
        if _forge_se_for_tail is not None:
            try:
                _raw = _forge_se_for_tail.get_audit_chain_tail(audit_path())
                if isinstance(_raw, str):
                    sender_chain_tail = _raw
            except Exception:  # noqa: BLE001
                pass
        if sender_chain_tail is None:
            self._audit_best_effort(
                "A2A.chain_tail_unavailable", "WARNING",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "reason": "chain_tail_read_failed"},
            )

        # ADR-0117 M4: sender_genesis_hash for chain DNA verification.
        sender_genesis_hash: str | None = None
        try:
            from nbac import get_genesis_hash as _get_genesis_hash  # noqa: PLC0415
            _gh = _get_genesis_hash(audit_path())
            if isinstance(_gh, str):
                sender_genesis_hash = _gh
        except Exception:  # noqa: BLE001
            pass

        # ADR-0077 C-2 + ADR-0078 Phase 1 + ADR-0103 M2 + ADR-0116 M4 + ADR-0117 M4:
        # include purpose_id, IAC attestation, network attestation,
        # sender_chain_tail (chain anchoring), and sender_genesis_hash (chain DNA).
        envelope = self._build_envelope(
            task_id=task_id,
            nonce=nonce,
            origin_id=cfg.get("origin_id_for_send")
                       or cfg.get("our_origin_id")
                       or self._instance_id,
            instruction=instruction,
            # ADR-2287: references are OPT-IN (``attachments_by_reference`` in send()); no caller
            # adds the flag by default, so the console feed, groups, outbox, federation and MCP keep
            # the inline files plus the ``attachments_dropped`` report (review finding 5).
            result_schema=result_schema or {},
            ttl_s=ttl_s,
            hmac_key_hex=cfg["hmac_key"],
            sender_instance_id=self._instance_id,
            attachments=att_dicts,
            purpose_id=purpose_id,
            attestation=attestation,
            network_attestation=net_att,
            sender_chain_tail=sender_chain_tail,
            sender_genesis_hash=sender_genesis_hash,
            group_id=group_id,
            federation=federation,
        )

        # 2) Audit envelope_sent (before HTTP); include chain_anchor_sent.
        self._audit_best_effort(
            "A2A.envelope_sent", "INFO",
            {"endpoint_id": endpoint_id, "task_id": task_id,
             "nonce_prefix": nonce[:8], "ttl_s": ttl_s,
             "attachments_count": len(att_dicts),
             "status": "sent"},
        )
        if sender_chain_tail is not None:
            self._audit_best_effort(
                "A2A.chain_anchor_sent", "INFO",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "nonce_prefix": nonce[:8],
                 "our_chain_tail": sender_chain_tail[:16]},
            )

        # 3) HTTP POST — with an ADR-0258 Stage 3 relay fallback on failure.
        # The relay attempt reuses the IDENTICAL envelope (just AEAD-wrapped
        # for transit) and returns the same shape _http_post does, so
        # everything below (signature verification, instance_id pin,
        # audit) is unchanged regardless of which transport actually
        # delivered it. Inert (raises immediately) when the feature flag is
        # off or no relay is configured — a direct-only deployment sees
        # byte-identical behavior to before this stage existed.
        #
        # 2026-09-25: the fallback runs ONLY when the direct attempt provably
        # never reached the peer (TransportError.maybe_delivered is False).
        # After a read timeout / 5xx / oversize response the peer may be
        # executing the task: re-sending the same envelope (same nonce) is
        # rejected there as a replay and was reported to the caller as
        # "rejected" while the real task was still running.
        via = "direct"
        try:
            raw = self._http_post(cfg["url"], envelope, timeout_s)
        except TransportError as direct_exc:
            failure: TransportError = direct_exc
            if not direct_exc.maybe_delivered:
                _note_via(endpoint_id, "relay")  # ADR-2242: the stage poller starts there
                try:
                    raw = self._relay_post(cfg, endpoint_id, envelope, timeout_s)
                    via = "relay"
                    self._audit_best_effort(
                        "A2A.relay_fallback_used", "INFO",
                        {"endpoint_id": endpoint_id, "task_id": task_id,
                         "reason": direct_exc.reason, "via": "relay",
                         "duration_ms": _ms(start)},
                    )
                    failure = None  # type: ignore[assignment]
                except TransportError as relay_exc:
                    # Report the relay's failure once the relay was actually
                    # tried (it is the later, more informative one — e.g. a
                    # too-large message, or "delivered, no answer", which must
                    # NOT read as unreachable). If the relay was never tried
                    # (flag off / not configured) the direct failure stands.
                    if relay_exc.reason not in _NOT_DELIVERED_REASONS:
                        failure = relay_exc
                        via = "relay"
            if failure is not None:
                error_cat, error_det = self._categorize_transport_error(failure)
                self._audit_best_effort(
                    "A2A.response_rejected", "WARNING",
                    {"endpoint_id": endpoint_id, "task_id": task_id,
                     "reason": failure.reason, "status": "error",
                     "http_status": failure.http_status,
                     "error_category": error_cat,
                     "error_detail": error_det,
                     "via": via,
                     "duration_ms": _ms(start)},
                )
                _nudge_presence(endpoint_id)
                return SendResult(
                    ok=False, status="error", task_id=task_id,
                    instance_id="", instance_id_match=False, data={},
                    attachments=[], duration_ms=_ms(start),
                    error_category=error_cat,
                    error_detail=error_det,
                    maybe_delivered=bool(getattr(failure, "maybe_delivered", False)),
                )

        # 4) Verify response signature + task_id binding
        try:
            response, _resp_is_signed = self._verify_response(
                raw, cfg["recv_key"], expected_task_id=task_id,
            )
        except ResponseVerificationError as exc:
            # ADR-0197: Map response verification error to specific category before auditing
            error_cat, error_det = self._categorize_verification_error(exc)
            self._audit_best_effort(
                "A2A.response_rejected", "WARNING",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "reason": exc.reason, "status": "error",
                 "error_category": error_cat,
                 "error_detail": error_det,
                 "duration_ms": _ms(start)},
            )
            return SendResult(
                ok=False, status="error", task_id=task_id,
                instance_id="", instance_id_match=False, data={},
                attachments=[], duration_ms=_ms(start),
                error_category=error_cat,
                error_detail=error_det,
            )

        # 5) instance_id pin check — signed responses only.
        # For unsigned legacy rejections (ADR-0077 C-5 backward compat) the
        # instance_id was stripped by _verify_response (CRIT-SENDER-01); the
        # pin check is skipped because the response is inherently untrusted —
        # applying the pin check would surface "instance_id_mismatch" instead
        # of the real cause ("bad hmac_key → rejected").
        # The peer identity the friendship handshake authenticated
        # (_peer_instance_id, HMAC-bound) is a pin too — otherwise whoever
        # answered first (e.g. a leaked-token holder racing on the shared relay
        # kid) got TOFU-pinned over it and locked the real peer out.
        pinned = cfg.get("instance_id", "") or cfg.get("_peer_instance_id", "") or ""
        received_iid = str(response.get("instance_id", ""))
        # 5a) Reflection guard (2026-09-25, HIGH). Friendship keys are
        # SYMMETRIC: both peers hold the same hmac_key/recv_key, so a response
        # signed by OUR OWN receiver verifies here exactly like the peer's. A
        # network attacker (or the shared-kid relay fan-out) can reflect our
        # envelope into our own /v1/a2a/receive and hand back that signed
        # answer — and with no pin on a friendship endpoint it was accepted
        # as the peer's. A response carrying our own instance_id is never the
        # peer's answer.
        if _resp_is_signed and self._instance_id and received_iid == self._instance_id:
            self._audit_best_effort(
                "A2A.response_rejected", "WARNING",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "reason": "self_response", "status": "error",
                 "instance_id_match": False, "via": via,
                 "error_category": ErrorCategory.AUTH_FAILED,
                 "error_detail": self._sanitize_error("Response originated from this instance"),
                 "duration_ms": _ms(start)},
            )
            return SendResult(
                ok=False, status="error", task_id=task_id,
                instance_id=received_iid, instance_id_match=False,
                data={}, attachments=[], duration_ms=_ms(start),
                error_category=ErrorCategory.AUTH_FAILED,
                error_detail=self._sanitize_error("Response originated from this instance"),
            )
        if _resp_is_signed and pinned and received_iid != pinned:
            self._audit_best_effort(
                "A2A.response_rejected", "WARNING",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "reason": "instance_id_mismatch", "status": "error",
                 "instance_id_match": False, "via": via,
                 "error_category": ErrorCategory.AUTH_FAILED,
                 "error_detail": self._sanitize_error("Instance ID mismatch"),
                 "duration_ms": _ms(start)},
            )
            return SendResult(
                ok=False, status="error", task_id=task_id,
                instance_id=received_iid, instance_id_match=False,
                data={}, attachments=[], duration_ms=_ms(start),
                error_category=ErrorCategory.AUTH_FAILED,
                error_detail=self._sanitize_error("Instance ID mismatch"),
            )

        instance_id_match = (not pinned) or (received_iid == pinned)
        if _resp_is_signed and not pinned:
            self._tofu_pin_instance(cfg, endpoint_id, received_iid)
        status = str(response.get("status", "rejected"))
        data = dict(response.get("data", {}))

        # 6) Verify response attachments (digest, name, caps). An UNSIGNED legacy rejection
        # (ADR-0077 C-5) proves nothing about its body: usage, inline files and object
        # references are taken from a signed response only (ADR-2292/ADR-2287).
        resp_attachments_raw = (response.get("attachments", []) or []) if _resp_is_signed else []
        verified_refs: list[dict] = []
        try:
            # ADR-2287: references (``inline: false``) are shape-checked on their own; the inline
            # caps and digest checks apply to the inline files exactly as before. The count cap
            # covers the whole list.
            if not isinstance(resp_attachments_raw, list):
                raise AttachmentError("attachments_not_list")
            if len(resp_attachments_raw) > a2a_attachments_mod.MAX_ATTACHMENTS_COUNT:
                raise AttachmentError("attachments_too_many")
            _inline_raw = [a for a in resp_attachments_raw if not a2a_objects.is_reference(a)]
            for _r in resp_attachments_raw:
                if a2a_objects.is_reference(_r):
                    try:
                        verified_refs.append(a2a_objects.validate_reference(_r))
                    except ValueError as _rexc:
                        raise AttachmentError("reference_invalid") from _rexc
            verified_atts = validate_attachments(_inline_raw)
        except AttachmentError as exc:
            self._audit_best_effort(
                "A2A.response_rejected", "WARNING",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "reason": f"attachment_{exc.reason}", "status": "error",
                 "duration_ms": _ms(start)},
            )
            return SendResult(
                ok=False, status="error", task_id=task_id,
                instance_id=received_iid, instance_id_match=False,
                data={}, attachments=[], duration_ms=_ms(start),
                error_category=ErrorCategory.PROTOCOL_ERROR,
                error_detail=self._sanitize_error("Invalid response attachment"),
            )

        # ADR-2292: read only AFTER the HMAC check above, so the block is the peer's signed statement.
        usage_block = (a2a_usage.parse_usage_block(response.get("usage"))
                       if _resp_is_signed else a2a_usage.parse_usage_block(None))
        self._audit_best_effort(
            "A2A.response_received", "INFO",
            {"endpoint_id": endpoint_id, "task_id": task_id,
             "instance_id_match": instance_id_match,
             "status": status,
             "attachments_count": len(verified_atts),
             "via": via,
             "duration_ms": _ms(start),
             **a2a_usage.audit_fields(usage_block)},
        )

        # ADR-0116 M4: emit chain_anchor_verified when receiver includes its
        # chain tail in the ResponseEnvelope.  Best-effort (never blocks result).
        # Read ONLY from a signed response: an unsigned legacy rejection is attacker-controlled
        # and must neither write an anchor record nor reach SendResult.peer_chain_tail.
        _receiver_tail = response.get("receiver_chain_tail") if _resp_is_signed else ""
        if isinstance(_receiver_tail, str) and _receiver_tail:
            self._audit_best_effort(
                "A2A.chain_anchor_verified", "INFO",
                {"endpoint_id": endpoint_id, "task_id": task_id,
                 "peer_chain_tail": _receiver_tail[:16],
                 "match": True},
            )

        # ADR-0197: Map response status to error_category
        error_cat, error_det, is_ok = self._categorize_response_status(status)
        if status == "rejected":
            # A signed rejection may name a CLOSED reason (receiver:
            # public_rejection_reason). Only known tokens map, to fixed text —
            # a peer-supplied string is never shown or audited verbatim.
            reason_text = _PUBLIC_REJECTION_TEXT.get(str(data.get("reason") or ""))
            if reason_text:
                error_det = self._sanitize_error(reason_text)
            elif not data.get("reason"):
                # A pairing/permission refusal is caught by the explicit tokens above; a
                # bare rejection of a task that passed those is the case the operator
                # could not tell apart from "peer is down" until now.
                error_det = self._sanitize_error(_OPAQUE_REFUSAL_TEXT)
        return SendResult(
            ok=is_ok,
            status=status,
            task_id=task_id,
            instance_id=received_iid,
            instance_id_match=instance_id_match,
            data=data,
            attachments=[a.to_dict() for a in verified_atts],
            duration_ms=_ms(start),
            error_category=error_cat,
            error_detail=error_det,
            our_chain_tail=sender_chain_tail or "",
            peer_chain_tail=_receiver_tail if isinstance(_receiver_tail, str) else "",
            usage=usage_block,
            attachment_refs=verified_refs,
        )

    def send_reconnect(self, endpoint_id: str, new_url: str, *,
                        timeout_s: int = _DEFAULT_TIMEOUT_S) -> bool:
        """ADR-0198: proactively push a signed "my URL changed" notification.

        Reuses the endpoint's existing pairing HMAC key — no new credential.
        Fail-soft: never raises.

        Return value = DELIVERED, not accepted (2026-07-19 retry-storm fix):
        returns True as soon as the peer returned a cryptographically SIGNED
        response — meaning it received our new URL — REGARDLESS of whether it
        accepted (``status == "ok"``) or signed-rejected it. Only a genuinely
        unreachable peer (transport error, bad/absent signature) returns False.
        The caller persists the new IP once ANY peer delivered, so a peer that
        signs-rejects (and will reject again on retry) does not cause an
        unbounded 5-minute re-broadcast storm growing both audit chains.
        """
        start = time.time()
        # a2a.network is member-only (ADR-0700 §2.1): nothing is pushed to a peer.
        if _network_denied("remote_trigger_sender.send_reconnect"):
            return False
        try:
            cfg = self._registry.load(endpoint_id)
        except EndpointError as exc:
            self._audit_best_effort(
                "A2A.reconnect_send_failed", "WARNING",
                {"endpoint_id": endpoint_id, "reason": exc.reason,
                 "duration_ms": _ms(start)},
            )
            return False

        _nonce = secrets.token_hex(32)
        _new = new_url.strip().rstrip("/")[:512]
        _reconnect: dict = {"new_url": _new}
        # Binding proof (ADR-2064 round 4): the receiver only re-points a
        # BOUND pairing, and once it knows our binding key it wants a MAC the
        # token cannot produce.
        try:
            import a2a_binding as _bind  # noqa: PLC0415
            _pub = _bind.clean_pub(cfg.get("_peer_bind_pub"))
            _own = _bind.local_bind_pub()
            if _pub and _own:
                _bts = int(time.time())
                _mac = _bind.bind_mac(_pub, endpoint_id, reconnect_bind_canonical(
                    endpoint_id, _new, _nonce, _bts, _own))
                if _mac:
                    _reconnect["bind_mac"] = _mac
                    _reconnect["bind_ts"] = _bts
        except Exception:  # noqa: BLE001
            pass
        envelope = self._build_envelope(
            task_id=str(uuid.uuid4()),
            nonce=_nonce,
            origin_id=cfg.get("origin_id_for_send") or cfg.get("our_origin_id") or self._instance_id,
            instruction="",
            result_schema={},
            ttl_s=int(cfg.get("default_ttl_s", _DEFAULT_TTL_S)),
            hmac_key_hex=cfg["hmac_key"],
            sender_instance_id=self._instance_id,
            reconnect=_reconnect,
        )
        try:
            raw = self._http_post(cfg["url"], envelope, timeout_s)
            response, is_signed = self._verify_response(
                raw, cfg["recv_key"], expected_task_id=envelope["task_id"],
            )
        except (TransportError, ResponseVerificationError) as exc:
            self._audit_best_effort(
                "A2A.reconnect_send_failed", "WARNING",
                {"endpoint_id": endpoint_id, "reason": exc.reason,
                 "duration_ms": _ms(start)},
            )
            return False

        # An unsigned legacy rejection (ADR-0077 C-5) proves nothing about
        # whether the *paired* peer heard us — treat it as NOT delivered so the
        # IP stays pending, exactly like an unreachable peer.
        if not is_signed:
            self._audit_best_effort(
                "A2A.reconnect_send_failed", "WARNING",
                {"endpoint_id": endpoint_id, "reason": "unsigned_response",
                 "duration_ms": _ms(start)},
            )
            return False

        ok = str(response.get("status", "rejected")) == "ok"
        # Delivered = a signed response arrived (accept OR reject). The audit
        # event still distinguishes accepted from rejected for visibility, but
        # persistence is driven by delivery, not acceptance.
        self._audit_best_effort(
            "A2A.reconnect_sent" if ok else "A2A.reconnect_send_failed",
            "INFO" if ok else "WARNING",
            {"endpoint_id": endpoint_id,
             "reason": "" if ok else str(response.get("status", "rejected")),
             "duration_ms": _ms(start)},
        )
        return True

    def ping(self, endpoint_id: str, timeout_s: float | None = None, *, audit: bool = True) -> PingResult:
        """ADR-0199: Lightweight peer-liveness check (a2a_ping).

        Signed network probe with ±30s freshness window (no nonce store).
        Timeout clamped to [2, 10]s; default 5s.

        Note (2026-07-19): the ADR-0199 §2 heartbeat-cache fast path is
        deliberately NOT implemented on the sender side. It requires
        receiver-side last-seen heartbeat records that do not exist yet;
        the earlier stub imported a nonexistent symbol and was a silent
        dead path. Future iteration — see ADR-0199.

        Returns PingResult with reachable (bool), source ("network_probe"),
        error_category/error_detail (ADR-0197) if reachable=False.
        One ``A2A.ping_result`` audit event is emitted per call (closed
        enum values only — same safe audit path as send()). ``audit=False``
        is for the connectivity manager's routine presence probe (one per
        connection per minute): it audits reachability TRANSITIONS itself
        (``A2A.connection_state``) instead of every unchanged outcome.
        """
        start = time.time()

        # a2a.network is member-only (ADR-0700 §2.1) — no probe leaves the machine.
        _denied = _network_denied("remote_trigger_sender.ping")
        if _denied:
            return PingResult(
                reachable=False, source="network_probe",
                error_category=ErrorCategory.REJECTED,
                error_detail=_sanitize_error(_denied), duration_ms=0,
            )

        # Clamp timeout_s to [2, 10], default 5
        if timeout_s is None:
            timeout_s = 5
        else:
            timeout_s = max(2, min(10, timeout_s))

        # Network probe: signed request + signed-response verification
        try:
            _out: dict = {}
            ok, error_cat, error_det, via = self._http_ping_probe(
                endpoint_id, timeout_s=timeout_s, audit=audit, out=_out
            )
            _cap = (_out.get("response") or {}).get("task_capacity") if ok else None
            result = PingResult(
                reachable=ok,
                source="network_probe",
                error_category=error_cat if not ok else None,
                error_detail=error_det if not ok else None,
                duration_ms=_ms(start),
                via=via,
                task_capacity=_cap if _cap in ("available", "limit_reached") else None,
            )
        except Exception as exc:
            # Catch-all: any unexpected error maps to INTERNAL_ERROR with an
            # allowlisted exception type name (ADR-0197 §2) — never str(exc).
            result = PingResult(
                reachable=False,
                source="network_probe",
                error_category=ErrorCategory.INTERNAL_ERROR,
                error_detail=_safe_exc_type_name(exc),
                duration_ms=_ms(start),
                via="direct",
            )

        # ADR-0199: one audit event per ping outcome. endpoint_id is the
        # pairing kid (pseudonym), consistent with the other A2A events;
        # every value is a closed enum / bool / int — backstop-validated.
        if not audit:
            return result
        self._audit_best_effort(
            "A2A.ping_result",
            "INFO" if result.reachable else "WARNING",
            {"endpoint_id": endpoint_id,
             "reachable": result.reachable,
             "source": result.source,
             "via": result.via,
             "error_category": result.error_category,
             "duration_ms": result.duration_ms},
        )
        return result

    def _http_ping_probe(
        self, endpoint_id: str, timeout_s: float = 5, audit: bool = True,
        *, task_id: str | None = None, out: dict | None = None,
        prefer_relay: bool = False, object_pull: dict | None = None,
    ) -> tuple[bool, str | None, str | None, str]:
        """ADR-0199: Signed ping request-response (network probe).

        Returns: (reachable, error_category, error_detail, via)
        - reachable=True: peer responded with valid signature
        - reachable=False: error_category=UNREACHABLE|TIMEOUT_TRANSPORT|AUTH_FAILED|...
        - via: "direct" or "relay" — which transport actually delivered the
          probe. Always "direct" on a failure (the direct attempt is the one
          whose error_category is reported; a relay attempt that also failed
          contributes nothing distinguishable here).
        """
        start = time.time()

        try:
            cfg = self._registry.load(endpoint_id)
        except EndpointError as exc:
            error_cat, error_det = self._categorize_transport_error(exc)
            return False, error_cat, error_det, "direct"

        # Build ping request: {ping_id, issued_at, origin_id, signature}
        ping_request = self._ping_request(cfg, self._instance_id)
        ping_id, issued_at, origin_id = (ping_request["ping_id"], ping_request["issued_at"],
                                         ping_request["origin_id"])
        if object_pull is not None:
            # ADR-2287 object-pull op: its own HMAC over the ping's three fields + op + arguments
            # (a2a_objects.pull_canonical), so a captured pull cannot be re-aimed at another object
            # or range; the ping id is its one-time request id (the holder refuses a second use).
            ping_request["object_pull"] = dict(object_pull)
            ping_request["pull_sig"] = a2a_objects.sign_pull(
                cfg["hmac_key"], ping_id=ping_id, issued_at=issued_at, origin_id=origin_id,
                ref_id=object_pull["ref_id"], offset=object_pull["offset"],
                length=object_pull["length"])
        if task_id:
            # ADR-2242 task-stage query: the ping's own signature above stays over the
            # original three fields, so a peer that predates this just ignores the extra
            # keys and answers a plain pong. The query itself is authenticated by a
            # second HMAC that also covers task_id (a captured ping cannot be
            # re-aimed at another task).
            ping_request["task_id"] = str(task_id)[:128]
            ping_request["task_sig"] = _hmac.new(
                bytes.fromhex(cfg["hmac_key"]),
                json.dumps({"ping_id": ping_id, "issued_at": issued_at,
                            "origin_id": origin_id, "task_id": ping_request["task_id"]},
                           separators=(",", ":"), sort_keys=True).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()

        # POST to /v1/a2a/ping. cfg["url"] is the full RECEIVE url
        # (".../v1/a2a/receive") — strip that suffix to get the base, then
        # append the ping route. Naive rstrip("/") + "/v1/a2a/ping" produced
        # ".../v1/a2a/receive/v1/a2a/ping" → permanent 404 (2026-07-19 fix).
        base = cfg["url"].rstrip("/")
        if base.endswith("/v1/a2a/receive"):
            base = base[: -len("/v1/a2a/receive")]
        ping_url = base.rstrip("/") + "/v1/a2a/ping"

        # ADR-0258 Stage 3 relay fallback (2026-08-02) — mirrors send()'s
        # Stage 1→3 ladder exactly. Without this, a peer only reachable via
        # relay could never be reported as reachable by ping()/Recheck, even
        # once a relay was correctly configured and enabled on both sides —
        # the console's UNREACHABLE badge would never clear.
        #
        # Unlike send(), a ping is idempotent and nonce-free (±30 s freshness
        # only), so a relay retry after ANY direct failure is harmless — the
        # delivered-or-not gate that protects send() is not needed here.
        via = "direct"
        relay_cfg = dict(cfg, _sender_instance_id=self._instance_id)
        if prefer_relay and _via_hint(endpoint_id) == "relay":
            # A poller that already knows the direct route is dead must not pay its
            # connect timeout on every probe (a LAN peer that moved takes ~10 s to fail).
            try:
                raw = self._relay_ping(relay_cfg, endpoint_id, ping_request, timeout_s)
                via = "relay"
            except TransportError:
                try:
                    raw = self._http_post(ping_url, ping_request, timeout_s)
                except TransportError as direct_exc:
                    error_cat, error_det = self._categorize_transport_error(direct_exc)
                    return False, error_cat, error_det, "direct"
        else:
            try:
                raw = self._http_post(ping_url, ping_request, timeout_s)
            except TransportError as direct_exc:
                try:
                    # The relay payload's self-delivery marker / instance tag must
                    # be THIS sender's identity (an explicit instance_id may differ
                    # from the process identity — e2e hosts, tests).
                    raw = self._relay_ping(relay_cfg, endpoint_id, ping_request, timeout_s)
                    via = "relay"
                    if audit:
                        self._audit_best_effort(
                            "A2A.relay_fallback_used", "INFO",
                            {"endpoint_id": endpoint_id, "reason": direct_exc.reason,
                             "source": "ping", "via": "relay"},
                        )
                except TransportError as exc:
                    error_cat, error_det = self._categorize_transport_error(direct_exc)
                    return False, error_cat, error_det, "direct"

        # Verify response signature with recv_key
        try:
            response, is_signed = self._verify_response(
                raw, cfg["recv_key"], expected_task_id=ping_id
            )
        except ResponseVerificationError as exc:
            error_cat, error_det = self._categorize_verification_error(exc)
            return False, error_cat, error_det, via

        # ADR-0199 §4: ping is authenticated — non-negotiable. The legacy
        # unsigned-rejection tolerance in _verify_response (ADR-0077 C-5)
        # MUST NOT confer reachable=True: an unsigned response proves only
        # that *something* answered, not that the paired peer did. Forgeable
        # liveness was a 2026-07-19 HIGH finding.
        if not is_signed:
            return False, ErrorCategory.AUTH_FAILED, self._sanitize_error(
                "Unsigned ping response rejected"
            ), via

        # Verify response shape: {ok, instance_id, protocol_version, server_time}
        if not response.get("ok"):
            # Peer rejected the ping (shouldn't happen for valid ping)
            return False, ErrorCategory.REJECTED, self._sanitize_error(
                "Peer rejected ping"
            ), via

        # Reflection guard + pin (2026-09-25, HIGH) — same reasoning as
        # send() step 5a: with symmetric friendship keys our OWN receiver's
        # signed ping answer verifies here, so a reflected probe reported a
        # dead peer as reachable. The pin was never checked on ping at all.
        received_iid = str(response.get("instance_id") or "")
        if self._instance_id and received_iid == self._instance_id:
            return False, ErrorCategory.AUTH_FAILED, self._sanitize_error(
                "Response originated from this instance"
            ), via
        # The peer identity the friendship handshake authenticated
        # (_peer_instance_id, HMAC-bound) is a pin too — otherwise whoever
        # answered first (e.g. a leaked-token holder racing on the shared relay
        # kid) got TOFU-pinned over it and locked the real peer out.
        pinned = cfg.get("instance_id", "") or cfg.get("_peer_instance_id", "") or ""
        if pinned and received_iid != pinned:
            return False, ErrorCategory.AUTH_FAILED, self._sanitize_error(
                "Instance ID mismatch"
            ), via
        if not pinned:
            self._tofu_pin_instance(cfg, endpoint_id, received_iid)

        # Success
        _note_via(endpoint_id, via)
        if out is not None:
            out["response"] = response
            out["via"] = via
        return True, None, None, via

    def task_status(self, endpoint_id: str, task_id: str, timeout_s: float = 8) -> dict:
        """ADR-2242: ask the peer how far ``task_id`` has come (signed, content-free).

        Returns ``{reachable, supported, stage, stage_seq, reason, via}``. ``supported`` is
        False when the peer answered a plain pong (no ``task_stage``) — an older build.
        ``stage`` is ``"unknown"`` when the peer has no record of the task (yet, or ever).
        Never raises."""
        res: dict = {"reachable": False, "supported": False, "stage": "unknown",
                     "stage_seq": 0, "reason": "", "via": "direct"}
        # a2a.network is member-only (ADR-0702 §3.3): a status probe is a signed
        # message to a peer like ping(), so it passes the same gate (review
        # 2026-11-27 B7 — it called _http_ping_probe directly).
        if _network_denied("remote_trigger_sender.task_status"):
            res["reason"] = "license_required"
            return res
        try:
            out: dict = {}
            ok, _cat, _det, via = self._http_ping_probe(
                endpoint_id, timeout_s=max(2, min(10, timeout_s)), audit=False,
                task_id=task_id, out=out, prefer_relay=True)
            res["via"] = via
            if not ok:
                return res
            res["reachable"] = True
            ts = out.get("response", {}).get("task_stage")
            if isinstance(ts, dict) and ts.get("stage") in _STAGE_VOCAB:
                res["supported"] = True
                res["stage"] = ts["stage"]
                res["stage_seq"] = int(ts.get("stage_seq") or 0)
                r = str(ts.get("reason") or "")
                res["reason"] = r if _re.fullmatch(r"[a-z_]{0,24}", r) else ""
        except Exception:  # noqa: BLE001
            pass
        return res

    # ── ADR-2287: pull a referenced object ────────────────────────────

    @staticmethod
    def _ping_request(cfg: dict, instance_id: str) -> dict:
        """A fresh signed ping ``{ping_id, issued_at, origin_id, signature}`` (ADR-0199)."""
        ping_request = {
            "ping_id": str(uuid.uuid4()),
            "issued_at": int(time.time()),
            "origin_id": cfg.get("origin_id_for_send") or cfg.get("our_origin_id") or instance_id,
        }
        canonical = json.dumps(ping_request, separators=(",", ":"), sort_keys=True)
        ping_request["signature"] = _hmac.new(
            bytes.fromhex(cfg["hmac_key"]), canonical.encode("utf-8"), hashlib.sha256,
        ).hexdigest()
        return ping_request

    def _object_pull_request(self, endpoint_id: str, ref_id: str, offset: int, length: int,
                             timeout_s: float = 10) -> tuple[bool, dict | None, str | None, str]:
        """One signed ``object-pull`` over the ping transport (direct, relay fallback, the relay
        first once it is known to be the route). Returns ``(answered, verified_response, error_category,
        via)``; the response's signature, task-id echo, reflection guard and instance pin are already
        checked by :meth:`_http_ping_probe`."""
        out: dict = {}
        ok, cat, _det, via = self._http_ping_probe(
            endpoint_id, timeout_s=max(2, min(30, timeout_s)), audit=False, out=out, prefer_relay=True,
            object_pull={"ref_id": ref_id, "offset": int(offset), "length": int(length)})
        return ok, (out.get("response") if ok else None), cat, via

    def pull_object(self, endpoint_id: str, ref: dict, *, dest: "Path | str | None" = None,
                    timeout_s: float = 10) -> ObjectPullResult:
        """Fetch the bytes of a reference from ``endpoint_id`` (the holder that issued it), chunk by
        chunk over the signed ``object-pull`` op, and accept them only if the final sha256 equals the
        SIGNED reference's. With ``dest`` the bytes stream to ``<dest>.part`` and are renamed into
        place only after the digest matched; a refused pull leaves nothing behind. Never raises.

        Refusals (closed, ``a2a_objects.REFUSALS``): ``object_bad_reference``, ``object_too_large``
        (above this instance's own ceiling — a holder cannot make us fetch more), the holder's codes
        (``object_unavailable``, ``object_pull_replayed``, ``object_pull_budget_exhausted``,
        ``object_classification_exceeded``, ``object_egress_denied``, ``object_bad_range``),
        ``object_pull_unsupported`` (the holder answered a plain pong: a build without the op),
        ``object_bad_chunk``, ``object_digest_mismatch``, ``object_unreachable``, ``object_auth_failed``.
        One ``A2A.object_fetched`` record per call: prefixes, size, status, reason — never a name."""
        start = time.time()
        via = "direct"
        size, sha = 0, ""
        part: "Path | None" = None
        target = Path(dest) if dest is not None else None

        def _done(reason: str, data: "bytes | None" = None, path: "str | None" = None) -> ObjectPullResult:
            if part is not None and reason:
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
            self._audit_best_effort(
                "A2A.object_fetched", "INFO" if not reason else "WARNING",
                {"endpoint_id": endpoint_id, "ref_prefix": str((ref or {}).get("ref_id", ""))[:8],
                 "size": size, "sha_prefix": sha[:16], "status": "ok" if not reason else "rejected",
                 "reason": reason, "via": via, "duration_ms": _ms(start)})
            return ObjectPullResult(ok=not reason, reason=reason, size=size, sha256=sha, data=data,
                                    path=path, via=via, duration_ms=_ms(start))

        try:
            ref = a2a_objects.validate_reference(ref)
        except ValueError:
            return _done("object_bad_reference")
        size, sha = int(ref["size"]), ref["sha256"]
        if _network_denied("remote_trigger_sender.pull_object"):
            return _done("object_unreachable")
        if size > a2a_objects.operator_max_bytes():
            return _done("object_too_large")
        h = hashlib.sha256()
        buf = bytearray() if target is None else None
        fh = None
        try:
            if target is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_name(f".{target.name}.{secrets.token_hex(4)}.part")
                fh = open(part, "xb")
            offset = 0
            while offset < size:
                length = min(a2a_objects.CHUNK_MAX_BYTES, size - offset)
                resp, reason = None, ""
                for _attempt in range(3):
                    ok, resp, cat, via = self._object_pull_request(endpoint_id, ref["ref_id"], offset,
                                                                    length, timeout_s)
                    if ok:
                        reason = ""
                        break
                    reason = ("object_auth_failed" if cat == ErrorCategory.AUTH_FAILED
                              else "object_unreachable")
                    if cat == ErrorCategory.AUTH_FAILED:
                        break
                    time.sleep(0.5 * (_attempt + 1))
                if reason or resp is None:
                    return _done(reason or "object_unreachable")
                refusal = resp.get("object_refusal")
                chunk = resp.get("object_chunk")
                if refusal is not None:
                    return _done(refusal if refusal in a2a_objects.REFUSALS else "object_unavailable")
                if not isinstance(chunk, dict):
                    return _done("object_pull_unsupported")
                try:
                    data = base64.b64decode(str(chunk.get("data_b64", "")), validate=True)
                except Exception:  # noqa: BLE001
                    return _done("object_bad_chunk")
                if (chunk.get("ref_id") != ref["ref_id"] or chunk.get("offset") != offset
                        or chunk.get("length") != length or len(data) != length):
                    return _done("object_bad_chunk")
                h.update(data)
                if fh is not None:
                    fh.write(data)
                else:
                    buf += data  # type: ignore[operator]
                offset += length
            if not _hmac.compare_digest(h.hexdigest(), sha):
                return _done("object_digest_mismatch")
            if fh is not None:
                fh.close()
                fh = None
                os.replace(part, target)  # type: ignore[arg-type]
                part = None
                return _done("", path=str(target))
            return _done("", data=bytes(buf))  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001 — never raises; a local I/O fault is not the peer's refusal
            return _done("object_bad_chunk")
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass

    # ── Internals ─────────────────────────────────────────────────────

    def _tofu_pin_instance(self, cfg: dict, endpoint_id: str, received_iid: str) -> None:
        """Trust-on-first-use instance pin for a FRIENDSHIP endpoint.

        Friendship endpoints are written without an ``instance_id`` pin (the
        token carries none), so any holder of the shared key could answer for
        the peer. After the FIRST verified, non-self response the peer's
        instance_id is persisted as the pin; every later send()/ping() then
        rejects a different responder (step 5 / ping pin check).

        Scope, deliberately narrow:
          - only ``_friendship`` endpoints — a hand-configured endpoint's empty
            pin means "any" by the documented schema and is left alone;
          - only a uuid/enum-shaped id that is not our own;
          - the read-modify-write runs under a2a_friendship.config_file_lock
            (the cross-process lock every endpoint-file writer takes) and is
            skipped unless the file still holds the SAME pairing keys with no
            pin — a concurrent re-pair or operator edit always wins;
          - best-effort: a busy lock / unwritable dir just skips; the next
            verified response tries again. Never raises, never fails a send.

        Recovery if a peer legitimately changes identity (operator-initiated
        ``corvin-instance-id rotate``, or a lost CORVIN_HOME): re-pair, or clear
        ``instance_id`` in ``remote_endpoints/<kid>.json``.
        """
        try:
            if (not cfg.get("_friendship") or cfg.get("instance_id")
                    or cfg.get("_peer_instance_id")):
                return  # already pinned (explicitly or by the handshake)
            if not received_iid or not _re.fullmatch(r"[A-Za-z0-9_\-]{8,64}", received_iid):
                return
            if self._instance_id and received_iid == self._instance_id:
                return
            ep_dir = getattr(self._registry, "_dir", None)
            if ep_dir is None:
                return
            ep_dir = Path(ep_dir)
            import a2a_friendship as _ft  # type: ignore[import-not-found]  # noqa: PLC0415
            path = ep_dir / f"{endpoint_id}.json"
            with _ft.config_file_lock(ep_dir):
                if not path.exists():
                    return
                current = json.loads(path.read_text("utf-8"))
                if (not isinstance(current, dict) or not current.get("_friendship")
                        or current.get("instance_id")
                        or current.get("hmac_key") != cfg.get("hmac_key")
                        or current.get("recv_key") != cfg.get("recv_key")):
                    return
                current["instance_id"] = received_iid
                current["_instance_id_pin_source"] = "tofu"
                current["_instance_id_pinned_at"] = int(time.time())
                _ft._atomic_write(path, current)
            self._audit_best_effort(
                "A2A.instance_pinned", "INFO",
                {"endpoint_id": endpoint_id, "reason": "tofu_first_response",
                 "source": "sender"},
            )
        except Exception:  # noqa: BLE001 — pinning is hardening, never a send failure
            return

    @staticmethod
    def _load_sest() -> str | None:
        """Load the local Session Token (SesT / license JWT).

        Returns the raw JWT string, or None when unavailable.
        Mirrors the lookup order of ``validator._find_token()``:
        1. CORVIN_LICENSE_KEY env var
        2. ~/.config/corvin-voice/session.key  (written by session-refresh daemon)
        3. <corvin_home>/global/license.key
        """
        token = os.environ.get("CORVIN_LICENSE_KEY", "").strip()
        if token:
            return token
        # Session key written by the refresh daemon (highest-priority disk source)
        try:
            session_key = Path.home() / ".config" / "corvin-voice" / "session.key"
            if session_key.exists():
                t = session_key.read_text("utf-8").strip()
                if t:
                    return t
        except Exception:
            pass
        try:
            home = Path(os.environ.get("CORVIN_HOME", "") or (Path.home() / ".corvin"))
            key_file = home / "global" / "license.key"
            if key_file.exists():
                return key_file.read_text("utf-8").strip()
        except Exception:
            pass
        return None

    # ADR-0141 Tier 2 — per-boot cache of the local layer_integrity_hash. Keyed
    # on the (path, mtime) fingerprint of the mandatory layer files so an edit
    # to any of them invalidates the cache without a restart.
    _li_hash_cache: "tuple[tuple, str] | None" = None

    @staticmethod
    def _compute_layer_integrity_hash() -> "str | None":
        """Return the local ``layer_integrity_hash`` (Tier 2), or None if the
        integrity module is unavailable. Cached per boot, invalidated on mtime
        change of any mandatory layer file."""
        try:
            import layer_integrity as _li  # type: ignore
        except Exception:
            return None
        try:
            root = _li._repo_root()
            fp = tuple(
                (name, (root / rel).stat().st_mtime_ns if (root / rel).is_file() else 0)
                for name, rel in sorted(_li.MANDATORY_LAYER_FILES.items())
            )
        except Exception:
            fp = ()
        cache = RemoteTriggerSender._li_hash_cache
        if cache is not None and cache[0] == fp:
            return cache[1]
        try:
            h = _li.compute_layer_integrity_hash()
        except Exception:
            return None
        RemoteTriggerSender._li_hash_cache = (fp, h)
        return h

    @staticmethod
    def _build_network_attestation(endpoint_cfg: dict) -> dict | None:
        """ADR-0103 M2: build the network_attestation block for a TaskEnvelope.

        Returns None when:
        - No SesT is available (free / unlicensed instance).
        - The ``cryptography`` package is not installed.
        - The SesT is not a valid 3-part JWT.

        The block is included in the HMAC payload so it cannot be stripped
        or replaced in transit.
        """
        sest = RemoteTriggerSender._load_sest()
        if not sest:
            return None

        # 2026-09-25 (HIGH): only a genuine RS256 JWT is a SesT. _load_sest()
        # falls back to <CORVIN_HOME>/global/license.key, which on a licensed
        # install is the "CORVIN-"-prefixed EdDSA (Ed25519) LICENCE JWT — it
        # also splits into three dot-parts, so the block was built from it,
        # and every receiver's RS256 check against a2a_network_pubkey.pem
        # failed: network_attestation_bad_sig, i.e. every task from every
        # licensed instance signed-rejected by every peer. Any other token
        # shape now omits the block, which receivers accept during the
        # manifest grace period (the documented "no SesT" path).
        if not _is_rs256_jwt(sest):
            return None
        parts = sest.split(".")

        try:
            import hashlib as _hl
            import base64 as _b64

            header_payload = parts[0] + "." + parts[1]
            sest_fp = _hl.sha256(header_payload.encode("ascii")).hexdigest()
            # The JWT signature is base64url-encoded without padding.
            # We store it as-is so the receiver can decode it directly.
            sest_sig = parts[2]
        except Exception:
            return None

        pairing_id = str(endpoint_cfg.get("pairing_id", ""))

        block = {
            "sest_fp": sest_fp,
            "sest_sig": sest_sig,
            "pairing_id": pairing_id,
            "attested_at": time.time(),
        }
        # ADR-0141 Tier 2 (Protocol v7): fold in the local layer_integrity_hash.
        # The whole block is HMAC-covered by _build_envelope, so the hash cannot
        # be stripped or altered in transit. Receivers that pre-date v7 ignore
        # the extra fields (additive, backward-compatible read).
        li_hash = RemoteTriggerSender._compute_layer_integrity_hash()
        if li_hash:
            block["layer_integrity_hash"] = li_hash
            block["protocol_version"] = 7
        return block

    @staticmethod
    def _build_envelope(
        *,
        task_id: str,
        nonce: str,
        origin_id: str,
        instruction: str,
        result_schema: dict,
        ttl_s: int,
        hmac_key_hex: str,
        sender_instance_id: str,
        attachments: list | None = None,
        purpose_id: str | None = None,
        attestation: dict | None = None,
        network_attestation: dict | None = None,
        sender_chain_tail: str | None = None,
        sender_genesis_hash: str | None = None,
        reconnect: dict | None = None,
        group_id: str | None = None,
        federation: dict | None = None,
    ) -> dict:
        env: dict = {
            "task_id": task_id,
            "nonce": nonce,
            "issued_at": time.time(),
            "origin_id": origin_id,
            "instruction": instruction,
            "result_schema": result_schema,
            "ttl_s": ttl_s,
            "signature": "",
            "sender_instance_id": sender_instance_id,
            "attachments": list(attachments or []),
        }
        # ADR-0077 C-2: purpose_id — included in HMAC when present.
        if purpose_id is not None:
            env["purpose_id"] = str(purpose_id)[:64]
        # ADR-0078 Phase 1: sender_attestation — included in HMAC when present.
        # v4 receivers that don't know this field ignore it (unknown fields
        # do not break HMAC because v4 receivers also omit it from their
        # canonical payload when absent).
        if attestation is not None and isinstance(attestation, dict):
            env["sender_attestation"] = attestation
        # ADR-0103 M2: network_attestation — separate from sender_attestation
        # (IAC, ADR-0078). Included in HMAC when present so it cannot be
        # stripped or swapped in transit. Receivers that pre-date M2 ignore
        # the field (additive, backward-compatible read). M2 receivers require
        # it after the grace period expires.
        if network_attestation is not None and isinstance(network_attestation, dict):
            env["network_attestation"] = network_attestation
        # ADR-0116 M4: sender_chain_tail — hash of sender's last audit record,
        # included in HMAC so it cannot be stripped or replaced in transit.
        # Receivers that pre-date ADR-0116 ignore the field (additive).
        if sender_chain_tail is not None and isinstance(sender_chain_tail, str):
            env["sender_chain_tail"] = sender_chain_tail
        # ADR-0117 M4: sender_genesis_hash — SHA-256 hash of this instance's
        # genesis block, included in HMAC. Lets the receiver verify chain DNA
        # (same network) before accepting the task. Backward-compatible: receivers
        # that pre-date ADR-0117 ignore the field.
        if sender_genesis_hash is not None and isinstance(sender_genesis_hash, str):
            env["sender_genesis_hash"] = sender_genesis_hash
        # ADR-0198: reconnect — proactive "my URL changed" push. Included in
        # HMAC when present. Compat (corrected 2026-07-19): pre-ADR-0198
        # receivers do NOT ignore the field — their canonical payload omits
        # the unknown key, so the HMAC mismatches and they hard-reject the
        # envelope with bad_signature. Accepted fail-closed behaviour: no
        # half-applied reconnects on old peers; send_reconnect() is
        # fail-soft and simply reports False.
        if reconnect is not None and isinstance(reconnect, dict):
            env["reconnect"] = reconnect
        # ADR-2218: group_id — cross-instance group chat context. Included in
        # HMAC when present so it cannot be stripped or swapped in transit.
        # Receivers that pre-date ADR-2218 ignore the field (additive,
        # backward-compatible read — canonical_payload() omits it when None).
        if group_id is not None and isinstance(group_id, str):
            env["group_id"] = group_id[:256]
        # ADR-2232: federation control field — HMAC-covered like reconnect.
        # A pre-ADR-2232 receiver rejects it (bad_signature), never half-applies.
        if federation is not None and isinstance(federation, dict):
            env["federation"] = dict(federation)
        # IBC concept (Protocol v7): instance_attestation — binds this envelope to
        # the sender's Instance Binding Certificate (IBC).  Included in HMAC when
        # present so it cannot be stripped or swapped in transit.  Receivers that
        # pre-date v7 ignore the field (additive, backward-compatible read).
        # Only set protocol_version=7 at the top-level envelope when IBC succeeds;
        # default is 6 (prior behaviour).
        if _IBC_AVAILABLE:
            try:
                ibc_jwt = _get_ibc_jwt()
                if ibc_jwt:
                    canonical = _build_canonical_payload(
                        task_id=env["task_id"],
                        origin_id=env["origin_id"],
                        issued_at=env["issued_at"],
                        nonce=env["nonce"],
                        instruction=instruction,
                    )
                    sig = _sign_payload(canonical)
                    # Read jti without verifying (verified at bind time). The IBC
                    # is a CORVIN-<h>.<p>.<s> token, which PyJWT cannot parse.
                    ibc_decoded = _decode_corvin_claims_unverified(ibc_jwt)
                    # GDPR Art. 6(1)(b) basis: the full IBC JWT is transmitted to
                    # peers as part of the A2A pairing contract. Peers are trusted
                    # operators under the same pairing agreement; the `email` claim
                    # identifies the operator entity (not an end-user), and the
                    # transmission is necessary for mutual identity verification
                    # under the contractual relationship established at pairing time.
                    # Future milestone (ADR-0145 §5): add a `ibc_public_claims`
                    # projection with only `sub`+`instance_pubkey`+`jti` for
                    # deployments with stricter data-minimisation requirements.
                    env["instance_attestation"] = {
                        "ibc_jti": ibc_decoded.get("jti", ""),
                        "ed25519_sig": sig,
                        "ibc_snapshot": ibc_jwt,
                    }
            except Exception as _ibc_exc:  # noqa: BLE001
                # Non-fatal: IBC attestation fails gracefully.
                print(
                    f"[a2a_sender] WARNING: IBC attestation failed (sending without): "
                    f"{_ibc_exc}",
                    file=sys.stderr, flush=True,
                )
        # ADR-0153 M5 — Protocol v8: inject corvin_id_jwt (best-effort).
        # The CorvinID JWT is the operator identity credential issued by Corvin Labs.
        # It is included in the HMAC payload so it cannot be stripped or swapped in
        # transit. Receivers that pre-date v8 ignore the field (additive, backward-
        # compatible). Never blocks sending: any failure silently skips the field.
        if _IBC_AVAILABLE:
            try:
                ibc_jwt_raw = _get_ibc_jwt()
                if ibc_jwt_raw:
                    env["corvin_id_jwt"] = str(ibc_jwt_raw)[:8192]
                    # NOTE: do NOT set env["protocol_version"] = 8 here.
                    # protocol_version is not a declared TaskEnvelope dataclass field.
                    # canonical_payload() uses dataclasses.asdict() which only serialises
                    # declared fields, so any top-level key outside the dataclass is absent
                    # from the receiver's HMAC computation → signature mismatch on every
                    # v8 envelope. PROTOCOL_VERSION is declared as a module constant
                    # (receiver.PROTOCOL_VERSION = 8) for capability discovery; it is not
                    # a per-envelope wire field. (ADR-0153 M5 fix)
            except Exception:  # noqa: BLE001
                pass  # best-effort only — never block sending
        payload = {k: v for k, v in env.items() if k != "signature"}
        sig = _hmac.new(
            bytes.fromhex(hmac_key_hex),
            json.dumps(
                payload, sort_keys=True, separators=(",", ":"),
                ensure_ascii=True,
            ).encode(),
            hashlib.sha256,
        ).hexdigest()
        env["signature"] = sig
        return env

    @staticmethod
    def _relay_post(cfg: dict, endpoint_id: str, envelope: dict, timeout_s: int) -> dict:
        """ADR-0258 Stage 3 — relay fallback for the direct HTTP POST.

        Returns the SAME shape ``_http_post`` would (a parsed, still-signed
        response dict) so ``_verify_response`` works completely unchanged —
        the relay is a drop-in ALTERNATIVE TRANSPORT for the identical
        envelope, never a different protocol. Raises ``TransportError`` on
        any failure (feature flag off, no relay configured, connect/
        registration/delivery failure, timeout, or response decrypt
        failure) so the caller's existing ``except TransportError`` handling
        already covers both transports with one code path.

        Routing-id note: the pairing's ``kid`` is SHARED and IDENTICAL on
        both sides (by construction — see a2a_friendship._derive_channel_
        keys), so it cannot ALSO serve as this sender's own reply-to
        routing id without colliding with the peer's own listen
        registration. This call therefore registers under a fresh,
        per-request ephemeral id (`"<kid>:reply:<task_id>"`, random
        registration credential) that only needs to live for the duration
        of this one exchange — the receiver's RelayListener echoes back
        whatever "from_kid" the request declared, so this resolves
        correctly without either side needing to know the other's
        instance_id.
        """
        if not _relay_fallback_enabled():
            raise TransportError("relay_fallback_disabled")

        import a2a_friendship as _ft  # type: ignore[import-not-found]  # noqa: PLC0415

        relay_url = _ft.get_my_relay_url()
        if not relay_url:
            raise TransportError("relay_not_configured")

        hmac_key = cfg.get("hmac_key", "")
        to_kid = cfg.get("endpoint_id") or endpoint_id
        if not hmac_key or not to_kid:
            raise TransportError("relay_endpoint_config_incomplete")

        task_id = envelope.get("task_id", "")
        import secrets as _secrets  # noqa: PLC0415
        # One reply slot per ATTEMPT, not per task id (T-0252): the relay pins a slot to the random
        # credential of whoever registered it first, so a second attempt for the same task_id —
        # the outbox's resend, or a user's — was refused with ``auth_key_mismatch`` for as long as
        # the first attempt's slot lived (60 s idle). The suffix keeps the kid within the relay's
        # 128-character limit or is left out.
        my_kid = f"{to_kid}:reply:{task_id}"
        _suffix = ":" + _secrets.token_hex(4)
        if len(my_kid) + len(_suffix) <= 128:
            my_kid += _suffix
        import a2a_relay as _relay  # type: ignore[import-not-found]  # noqa: PLC0415
        my_relay_auth_key = _secrets.token_hex(32)  # ephemeral, single-use — no TOFU needed

        # T-0252 / ADR-2300: tell the peer when we stop waiting. A copy that sits in the relay
        # queue while the peer is offline would otherwise run after we reported a timeout, with
        # nobody to read the answer (and a resend would run it a second time). A COPY carries the
        # stamp: the signed envelope is untouched, and the stamp rides inside the AEAD payload.
        stamped = dict(envelope)
        stamped[_relay.DELIVER_BY_KEY] = round(time.time() + float(timeout_s), 3)

        return _relay_round_trip(
            relay_url=relay_url, hmac_key=hmac_key, to_kid=to_kid, my_kid=my_kid,
            my_relay_auth_key=my_relay_auth_key, payload=stamped,
            correlation_id=task_id, timeout_s=timeout_s,
            sender_instance_id=str(envelope.get("sender_instance_id") or ""),
        )

    @staticmethod
    def _relay_ping(cfg: dict, endpoint_id: str, ping_request: dict, timeout_s: int) -> dict:
        """ADR-0258 Stage 3 — relay fallback for the ping probe (ADR-0199).

        Same transport as ``_relay_post`` (AEAD-wrapped delivery through the
        configured relay, inert when the feature flag is off or no relay is
        configured), but keyed on ``ping_id`` rather than ``task_id`` for the
        ephemeral reply-slot and relay correlation, since ping_request has no
        ``task_id`` field.

        Stamps a transport-only ``_relay_sender_instance_id`` into the
        plaintext AFTER the ping's own HMAC signature is computed — this key
        is NOT part of the signed canonical (ping_request's signature covers
        only ``{ping_id, issued_at, origin_id}``, unchanged), so it cannot
        affect the direct-HTTP path or any receiver's signature verification.
        It exists solely so the receiving ``RelayListener`` can detect and
        drop a self-delivered ping — the shared-kid routing ambiguity
        ADR-0261 already closed for task envelopes via the (signed)
        ``sender_instance_id`` field, applied here without a wire-format
        change since ping_request has no signed slot for it.
        """
        if not _relay_fallback_enabled():
            raise TransportError("relay_fallback_disabled")

        import a2a_friendship as _ft  # type: ignore[import-not-found]  # noqa: PLC0415

        relay_url = _ft.get_my_relay_url()
        if not relay_url:
            raise TransportError("relay_not_configured")

        hmac_key = cfg.get("hmac_key", "")
        to_kid = cfg.get("endpoint_id") or endpoint_id
        if not hmac_key or not to_kid:
            raise TransportError("relay_endpoint_config_incomplete")

        ping_id = ping_request.get("ping_id", "")
        my_kid = f"{to_kid}:reply:{ping_id}"

        import secrets as _secrets  # noqa: PLC0415
        my_relay_auth_key = _secrets.token_hex(32)  # ephemeral, single-use — no TOFU needed

        my_instance_id = str(cfg.get("_sender_instance_id") or "")
        if not my_instance_id:
            try:
                import instance_identity as _iid  # type: ignore[import-not-found]  # noqa: PLC0415
                my_instance_id = _iid.get_instance_id()
            except Exception:  # noqa: BLE001
                my_instance_id = ""

        relay_payload = dict(ping_request)
        relay_payload["_relay_sender_instance_id"] = my_instance_id

        return _relay_round_trip(
            relay_url=relay_url, hmac_key=hmac_key, to_kid=to_kid, my_kid=my_kid,
            my_relay_auth_key=my_relay_auth_key, payload=relay_payload,
            correlation_id=ping_id, timeout_s=timeout_s,
            sender_instance_id=my_instance_id,
        )

    @staticmethod
    def _http_post(url: str, envelope: dict, timeout_s: int) -> dict:
        """POST ``envelope``; return the parsed response.

        Every TransportError carries ``maybe_delivered`` (see TransportError):
        False for failures that happen before the request is on the wire —
        an unusable URL (e.g. a PENDING endpoint's empty url), DNS, connect
        refused, connect/TLS timeout (bounded by _CONNECT_TIMEOUT_S), or a
        request body that could not be fully sent (urllib wraps all of these
        in URLError, raised from inside ``h.request``). Everything after the
        request was sent — waiting for/reading the response — is
        maybe-delivered, as is any 5xx.
        """
        body = json.dumps(envelope).encode()
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "corvin-a2a/1.0"},
                method="POST",
            )
        except Exception as exc:  # noqa: BLE001 — ValueError: unknown url type (empty url)
            raise TransportError(
                "transport_error:" + _safe_exc_type_name(exc), maybe_delivered=False,
            ) from exc
        req._corvin_connect_timeout = min(float(timeout_s), float(_CONNECT_TIMEOUT_S))  # type: ignore[attr-defined]
        try:
            # urlopen(timeout=N) sets a *per-recv()* socket timeout, NOT a
            # total-transfer timeout. A rogue receiver that trickles bytes can
            # hold the connection open indefinitely. We enforce a hard wall-clock
            # deadline and a body size cap to prevent both attacks
            # (ADR-0099 iter-5 findings HIGH-IT5-02 and MED-IT5-03).
            deadline = time.monotonic() + timeout_s
            # No-redirect opener (2026-07-19): a 3xx from the peer raises
            # HTTPError below rather than being silently followed to an
            # internal address.
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout_s) as resp:
                chunks: list[bytes] = []
                total = 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("total_transfer_timeout")
                    # Tighten per-recv timeout to remaining wall time so the
                    # last read does not extend past the deadline.
                    try:
                        sock = resp.fp.raw._sock  # type: ignore[attr-defined]
                        sock.settimeout(min(remaining, float(timeout_s)))
                    except AttributeError:
                        pass
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_RESPONSE_BYTES:
                        raise TransportError("response_too_large")
                    chunks.append(chunk)
                raw = b"".join(chunks)
        except TransportError:
            raise
        except urllib.error.HTTPError as exc:
            raise TransportError(
                f"http_{exc.code}", http_status=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            # Raised from inside h.request(): connect, TLS, or sending the
            # body failed — the receiver never got a complete request.
            raise TransportError("connection_failed", maybe_delivered=False) from exc
        except TimeoutError as exc:
            # Read timeout while waiting for/reading the response: the request
            # was sent and may be executing (connect timeouts arrive as
            # URLError above).
            raise TransportError("timeout", maybe_delivered=True) from exc
        except (http.client.InvalidURL, ValueError) as exc:
            # Rejected while building the connection — nothing was sent.
            raise TransportError(
                "transport_error:" + _safe_exc_type_name(exc), maybe_delivered=False,
            ) from exc
        except Exception as exc:
            # ADR-0197 §2: reason carries ONLY the allowlisted exception type
            # name. str(exc) can embed the target URL/host and must never
            # reach SendResult or audit details (2026-07-19 finding).
            raise TransportError(
                "transport_error:" + _safe_exc_type_name(exc), maybe_delivered=True,
            ) from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            # ADR-0197 §2: no str(exc) — the decode error message quotes the
            # (peer-controlled) response body.
            raise TransportError("invalid_response_json") from exc

    @staticmethod
    def _verify_response(
        response: dict,
        recv_key_hex: str,
        *,
        expected_task_id: "str | None" = None,
    ) -> "tuple[dict, bool]":
        """Verify the HMAC signature on a ResponseEnvelope.

        Returns ``(response_dict, is_signed)`` where ``is_signed`` is
        ``True`` for a properly HMAC-verified response and ``False`` for
        the unsigned legacy-rejection path (ADR-0077 C-5 backward compat).
        The caller MUST skip the instance_id pin check when ``is_signed``
        is False (ADR-0099 iter-3 CRIT-SENDER-01).

        ``expected_task_id``: when provided, the response ``task_id`` must
        match exactly — prevents a rogue receiver replaying a HMAC-valid
        response from a different past task (ADR-0099 iter-4 HIGH-IT4-01).

        The distinction:
          * Signed rejection (v4 receiver): verified normally → (response, True).
          * Unsigned rejection + empty data (v3 receiver): accepted as
            ``status="rejected"``; instance_id stripped → (sanitized, False).
          * Unsigned rejection + non-empty data, or unsigned non-rejection:
            ResponseVerificationError.
        """
        if not isinstance(response, dict):
            raise ResponseVerificationError("response_not_object")
        sig = response.get("signature")
        status = response.get("status", "")
        data = response.get("data", {})

        if not isinstance(sig, str) or not sig:
            # ADR-0077 C-5: unsigned response — only tolerate the legacy
            # v3 fail-silent pattern (rejected + empty data).
            if (
                status == "rejected"
                and isinstance(data, dict) and not data
            ):
                # Legacy unsigned rejection from v3 receiver. Accept but
                # strip instance_id: an unsigned response MUST NOT carry an
                # instance_id, because an attacker could include the pinned
                # UUID to forge instance_id_match=True in the audit trail
                # (ADR-0099 iter-3 finding CRIT-SENDER-01).
                sanitized = {k: v for k, v in response.items()
                             if k != "instance_id"}
                sanitized["instance_id"] = ""
                return sanitized, False
            raise ResponseVerificationError("missing_signature")

        payload = {k: v for k, v in response.items() if k != "signature"}
        try:
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"),
                ensure_ascii=True,
            ).encode()
        except (TypeError, ValueError) as exc:
            # ADR-0197 §2: fixed reason, no str(exc) (can quote payload text).
            raise ResponseVerificationError("canonical_encode_failed") from exc
        try:
            key = bytes.fromhex(recv_key_hex)
        except ValueError as exc:
            # ADR-0197 §2: fixed reason, no str(exc) (can quote key material).
            raise ResponseVerificationError("bad_recv_key") from exc
        expected = _hmac.new(key, canonical, hashlib.sha256).hexdigest()
        # isascii() first: compare_digest raises on a non-ASCII str, and a
        # peer-supplied signature must yield a verification error, not a crash.
        if not sig.isascii() or not _hmac.compare_digest(expected, sig.lower()):
            raise ResponseVerificationError("bad_signature")

        # Bind response to the sent task_id — prevents a rogue receiver from
        # replaying an old HMAC-valid response as the answer to a new task
        # (ADR-0099 iter-4 finding HIGH-IT4-01).
        if expected_task_id is not None:
            resp_task_id = response.get("task_id", "")
            if resp_task_id != expected_task_id:
                raise ResponseVerificationError("task_id_mismatch")

        return response, True

    def _audit_best_effort(self, event_type: str, severity: str, details: dict) -> None:
        try:
            se = self._inst_forge_se if self._inst_forge_se is not None else _forge_se
            if se is None:
                return
            path = audit_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            # ADR-0197: fail-closed backstop (analogous to telemetry
            # _assert_safe) — free-form values are dropped, never sent.
            se.write_event(
                path, event_type,
                severity=severity, tool="", run_id="",
                details=_assert_audit_details_safe(details), hash_chain=True,
            )
        except Exception:
            pass


def _ms(start: float) -> int:
    return int((time.time() - start) * 1000)


def _is_rs256_jwt(token: str) -> bool:
    """True iff ``token`` is a compact JWS whose protected header declares
    ``alg == "RS256"`` — the only algorithm a2a_network_pubkey.pem verifies.
    Nothing is stripped or repaired: a ``CORVIN-`` prefix, an EdDSA/other
    alg, or an undecodable header all return False."""
    import base64 as _b64  # noqa: PLC0415
    if not isinstance(token, str):
        return False
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return False
    try:
        seg = parts[0]
        header = json.loads(_b64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
    except Exception:  # noqa: BLE001 — not base64url JSON (e.g. "CORVIN-eyJ...")
        return False
    return isinstance(header, dict) and header.get("alg") == "RS256"


def _run_coro_blocking(make_coro: Any) -> Any:
    """Run ``make_coro()`` to completion from SYNC code, whatever thread.

    ``asyncio.run`` raises "cannot be called from a running event loop" when
    the calling thread already runs one — i.e. whenever send()/ping() is
    called (synchronously) from async code: A2ATaskEnvelope.dispatch, any
    route handler, a lifespan task. That failure was swallowed into
    ``relay_error:internal_error`` BEFORE any network I/O, so the relay path
    was simply dead for every async caller. With no running loop in this
    thread (worker threads, CLI) asyncio.run is used as before; otherwise the
    coroutine runs on a private loop in a helper thread and this call blocks
    until it finishes — the same blocking contract as the direct HTTP path.
    """
    import asyncio as _asyncio  # noqa: PLC0415
    try:
        _asyncio.get_running_loop()
    except RuntimeError:
        return _asyncio.run(make_coro())
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = _asyncio.run(make_coro())
        except BaseException as exc:  # noqa: BLE001 — re-raised in the caller
            box["error"] = exc

    t = threading.Thread(target=_runner, name="a2a-relay-client", daemon=True)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("result")


#: RelayTransportError reason heads that may flow into TransportError reasons
#: (and from there into audit ``reason``) — a closed set, never a relay string.
_RELAY_REASON_HEADS = frozenset({
    "message_too_large", "connect_failed", "registration_timeout",
    "registration_failed", "delivery_dropped", "relay_rejected",
    "response_timeout", "connection_lost", "malformed_response",
})


def _relay_round_trip(
    *, relay_url: str, hmac_key: str, to_kid: str, my_kid: str,
    my_relay_auth_key: str, payload: dict, correlation_id: str,
    timeout_s: float, sender_instance_id: str,
) -> dict:
    """Shared relay transport for _relay_post/_relay_ping: AEAD-wrap
    ``payload``, deliver it, return the decrypted, still-signed response.

    Raises TransportError whose reason is ``relay_error:<head>`` from the
    closed _RELAY_REASON_HEADS set, carrying the relay client's
    ``maybe_delivered`` verdict (see TransportError)."""
    import a2a_friendship as _ft  # type: ignore[import-not-found]  # noqa: PLC0415
    import a2a_relay as _relay  # type: ignore[import-not-found]  # noqa: PLC0415

    try:
        nonce_hex, ct_hex = _ft.encrypt_for_relay(
            hmac_key, json.dumps(payload).encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — local, nothing left the process
        raise TransportError("relay_error:" + _safe_exc_type_name(exc),
                             maybe_delivered=False) from exc
    tag = _relay.instance_tag(to_kid, sender_instance_id) if sender_instance_id else None

    try:
        result = _run_coro_blocking(lambda: _relay.relay_deliver_and_wait(
            relay_url=relay_url, my_kid=my_kid, my_relay_auth_key=my_relay_auth_key,
            to_kid=to_kid, nonce_hex=nonce_hex, ciphertext_hex=ct_hex,
            task_id=correlation_id, timeout_s=timeout_s, from_instance_tag=tag,
        ))
    except _relay.RelayTransportError as exc:
        head = str(exc.reason).split(":", 1)[0]
        head = head if head in _RELAY_REASON_HEADS else "internal_error"
        raise TransportError("relay_error:" + head,
                             maybe_delivered=bool(exc.maybe_delivered)) from exc
    except Exception as exc:  # noqa: BLE001 — failed before/while starting the client
        raise TransportError("relay_error:" + _safe_exc_type_name(exc),
                             maybe_delivered=False) from exc

    try:
        resp_plain = _ft.decrypt_from_relay(hmac_key, result["nonce"], result["ciphertext"])
        return json.loads(resp_plain)
    except Exception as exc:  # noqa: BLE001 — RelayDecryptError, KeyError, JSONDecodeError
        raise TransportError("relay_response_invalid", maybe_delivered=True) from exc


_PUBLIC_REJECTION_TEXT: dict[str, str] = {
    # The fix is on the PEER's side (its origin file for this connection), so
    # the text says who acts — "this instance has none" alone sent operators
    # after a licence they do not need (2026-10-06).
    "identity_required": "The peer only accepts verified CorvinOS instances "
                         "(Corvin Labs identity certificate) and this instance has none - "
                         "without a licence, the peer's operator has to allow this connection "
                         "by setting require_ibc to false on their side",
    "identity_revoked": "The peer reports this instance's identity or pairing as revoked - pair again",
    "rate_limited": "The peer is rate-limiting this connection - try again shortly",
    "replay": "The peer saw this message before (replay protection)",
    "clock_skew": "The clocks of the two instances differ too much - check the system time on both",
    "purpose_not_allowed": "The peer does not allow this kind of request on this connection",
    "disabled": "The peer has disabled this connection",
    "peer_limit": "The peer's licence allows no more A2A connections",
    "integrity_required": "The peer requires a verified build this instance cannot provide",
    "busy": "The peer is busy with other tasks - try again in a moment",
    "group_message_refused": "The peer did not accept this group message "
                             "(not a member there, or the group is unknown to it)",
    **_WORKER_REFUSAL_TEXT,
}


# ── ADR-2242: task-stage polling ──────────────────────────────────────────

_STAGE_VOCAB = frozenset({"unknown", "delivered", "accepted", "processing",
                          "completed", "failed", "rejected", "timeout"})
_STAGE_TERMINAL = frozenset({"completed", "failed", "rejected", "timeout"})
_VIA_HINTS: dict[str, tuple[str, float]] = {}
_NO_STAGE_SUPPORT: dict[str, float] = {}
_HINT_TTL_S = 600
_POLLER_SLOTS = threading.BoundedSemaphore(8)
_POLL_MAX_S = 900


def _note_via(endpoint_id: str, via: str) -> None:
    """Remember which transport last worked for a peer (the poller starts there)."""
    if len(_VIA_HINTS) > 256:
        _VIA_HINTS.clear()
    _VIA_HINTS[str(endpoint_id)[:128]] = (via, time.time())


def _via_hint(endpoint_id: str) -> str:
    v = _VIA_HINTS.get(str(endpoint_id)[:128])
    return v[0] if v and time.time() - v[1] < _HINT_TTL_S else ""


class _StagePoller:
    """Asks the peer how far a task has come while ``send()`` blocks on the answer.

    Runs in a daemon thread, one per in-flight 1:1 task (bounded). Observed stages go
    to the feed's stage log; the UI reads them from there. It outlives ``send()`` only
    when the answer never arrived (``unconfirmed``/timeout) — then it keeps asking until
    the task is terminal, the peer has never heard of it, or the TTL window ends — so an
    unconfirmed message resolves to the truth instead of a dead end.
    """

    def __init__(self, sender: "RemoteTriggerSender", endpoint_id: str, task_id: str,
                 ttl_s: int | None) -> None:
        self._s, self._ep, self._tid = sender, endpoint_id, task_id
        self._deadline = time.time() + min(_POLL_MAX_S, (ttl_s or 300) + 120)
        self._done = threading.Event()
        self._final: Any = None
        self._held = False

    def start(self) -> bool:
        try:
            if time.time() - _NO_STAGE_SUPPORT.get(self._ep, 0.0) < _HINT_TTL_S:
                return False
            if not _POLLER_SLOTS.acquire(blocking=False):
                return False
            self._held = True
            threading.Thread(target=self._run, name="a2a-stage-poll", daemon=True).start()
            return True
        except Exception:  # noqa: BLE001
            if self._held:
                _POLLER_SLOTS.release()
                self._held = False
            return False

    def finish(self, result: Any) -> None:
        self._final = result
        self._done.set()

    def _observe(self, stage: str, seq: int, reason: str, via: str, last: str | None) -> None:
        import a2a_feed  # type: ignore[import-not-found]  # noqa: PLC0415
        a2a_feed.observe_stage(peer_id=self._ep, task_id=self._tid, stage=stage,
                               stage_seq=seq, reason=reason)
        self._s._audit_best_effort(
            "A2A.task_status_queried", "INFO",
            {"endpoint_id": self._ep, "task_id": self._tid, "stage": stage, "via": via})

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:  # noqa: BLE001 — a status ticker must never hurt a send
            pass
        finally:
            if self._held:
                self._held = False
                _POLLER_SLOTS.release()

    def _loop(self) -> None:
        interval, fails, unknown, last = 2.5, 0, 0, None
        time.sleep(1.5)  # the envelope is on its way; an earlier query only says "unknown"
        while time.time() < self._deadline:
            fin = self._final if self._done.is_set() else None
            if self._done.is_set():
                if fin is not None and getattr(fin, "ok", False):
                    self._observe("completed", 0, "", "direct", last)
                    return
                if fin is not None and getattr(fin, "status", "") in ("rejected", "timeout"):
                    self._observe(fin.status, 0, "", "direct", last)
                    return
                if fin is None or not getattr(fin, "maybe_delivered", False):
                    return  # provably never delivered (or the send blew up): nothing to follow
            res = self._s.task_status(self._ep, self._tid)
            if res["reachable"] and not res["supported"]:
                _NO_STAGE_SUPPORT[self._ep] = time.time()
                return
            if not res["reachable"]:
                fails += 1
                if self._done.is_set() and fails >= 3:
                    return
                interval = min(interval * 1.5, 15.0)
            else:
                fails = 0
                stage = res["stage"]
                if stage == "unknown":
                    unknown += 1
                    if self._done.is_set() and unknown >= 6:
                        return  # the peer never heard of it
                else:
                    unknown = 0
                    if stage != last:
                        self._observe(stage, res["stage_seq"], res["reason"], res["via"], last)
                        last = stage
                    if stage in _STAGE_TERMINAL:
                        return
                interval = min(interval * 1.2, 6.0 if not self._done.is_set() else 10.0)
            self._done.wait(interval)


def _record_feed_task(
    endpoint_id: str, task_id: str, instruction: str, attachments: list | None,
    peer_label: str | None = None, thread_ref: dict | None = None,
) -> None:
    """Write the outbound task into the A2A feed before sending (best-effort),
    so the Agent Hub shows it while the peer is still working."""
    try:
        import a2a_feed  # type: ignore[import-not-found]
        a2a_feed.record(
            direction="out", kind="task", peer_id=endpoint_id,
            task_id=task_id, text=instruction, status="sent",
            attachments=attachments, peer_label=peer_label, thread_ref=thread_ref,
        )
    except Exception:
        pass


def _record_feed_response(endpoint_id: str, result: "SendResult",
                          peer_label: str | None = None) -> None:
    """Write the peer's response (or the failure) into the A2A feed."""
    try:
        import a2a_feed  # type: ignore[import-not-found]
        unconfirmed = not result.ok and getattr(result, "maybe_delivered", False)
        a2a_feed.record(
            direction="in", kind="response", peer_id=endpoint_id,
            task_id=result.task_id, data=result.data,
            # "unconfirmed", not "error": the peer may have run it (review R3).
            status="unconfirmed" if unconfirmed else result.status,
            attachments=result.attachments, duration_ms=result.duration_ms,
            error=(("Delivery unconfirmed — the peer may have received and run it. "
                    "Check with the peer before sending it again.")
                   if unconfirmed else (result.error_detail if not result.ok else None)),
            peer_label=peer_label,
        )
    except Exception:
        pass


__all__ = [
    "RemoteEndpointRegistry",
    "RemoteTriggerSender",
    "SendError",
    "EndpointError",
    "TransportError",
    "ResponseVerificationError",
    "SendResult",
    "CHAT_RESULT_SCHEMA",
]

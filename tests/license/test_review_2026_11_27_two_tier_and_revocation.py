"""Licence review 2026-11-27 — regression tests for the fixed findings.

Two operator rules are pinned here, together with the token-chain fixes:

* TWO TIERS ONLY — free and member. No module may define, rank, issue or derive
  a third tier or an intermediate entitlement set, also in a fork that mints its
  own tokens (signed per-customer ``limits`` may only tighten a tier).
* A2A STAYS IN CORE — its gate and transport live in corvin_operator/bridges/
  shared, are never a plugin extension point, and the test shim that forces the
  member tier never ships in the wheel.

Token-chain tests sign REAL tokens with a generated Ed25519 key placed in the
session key ring; the revocation list is served by a REAL local HTTP server.
The validator's verification path runs unmodified.
"""
from __future__ import annotations

import base64
import http.server
import json
import threading
import time
import types
from pathlib import Path

import pytest

from corvin_operator.license import capability_api as capi
from corvin_operator.license import limits as lim
from corvin_operator.license import validator as v

REPO = Path(__file__).resolve().parents[2]


# ── helpers ──────────────────────────────────────────────────────────────────

def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@pytest.fixture()
def signer(monkeypatch):
    """A generated Ed25519 key installed as the session key ring (sess-v1)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub = _b64url(priv.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    monkeypatch.setattr(v, "SESSION_SERVER_KEY_RING", types.MappingProxyType({"sess-v1": pub}))

    def _mint(claims: dict, kid: str = "lic-v1") -> str:
        h = _b64url(json.dumps({"alg": "EdDSA", "kid": kid}).encode())
        p = _b64url(json.dumps(claims).encode())
        sig = priv.sign(f"{h}.{p}".encode())
        return f"CORVIN-{h}.{p}.{_b64url(sig)}"

    return _mint


@pytest.fixture(autouse=True)
def _clean_validator(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / "global" / "license").mkdir(parents=True)
    monkeypatch.setattr(v, "_CORVIN_HOME_SNAPSHOT", home)
    monkeypatch.setattr(v, "_REVOCATION_LIST_TS", None)
    monkeypatch.setattr(v, "_REVOCATION_FETCH_FAILED_AT", float("-inf"))
    v._set_active_license(None)
    yield home
    v._set_active_license(None)


def _member_claims(**extra) -> dict:
    c = {"iss": "corvinlabs.io", "type": "license", "tier": "member",
         "jti": "t-2026-11-27", "exp": int(time.time()) + 3600}
    c.update(extra)
    return c


class _RevokedServer:
    """A real HTTP server answering GET /v1/licenses/revoked with keyset paging
    (since / since_id → next_since / next_id), like Corvin-Features FEAT-B2."""

    def __init__(self, revoked: list[str], page: int = 1000):
        rows = [(i, fp) for i, fp in enumerate(revoked)]

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                from urllib.parse import parse_qs, urlsplit
                parts = urlsplit(self.path)
                if parts.path != "/v1/licenses/revoked":
                    self.send_response(404)
                    self.end_headers()
                    return
                q = parse_qs(parts.query)
                start = int(q.get("since_id", ["-1"])[0]) + 1
                chunk = rows[start:start + page]
                more = start + page < len(rows)
                body = {"revoked": [fp for _, fp in chunk],
                        "next_since": (1 if more else None),
                        "next_id": (str(chunk[-1][0]) if more else None)}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *a):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


# ── TWO TIERS ONLY ───────────────────────────────────────────────────────────

def test_capability_matrix_has_exactly_free_and_member_columns():
    for cap, row in lim.CAPABILITIES.items():
        assert set(row) == {"class", "free", "member"}, cap


def test_every_tier_resource_table_is_member_or_an_identical_alias():
    member = dict(lim.TIER_RESOURCE_LIMITS["member"])
    for name, row in lim.TIER_RESOURCE_LIMITS.items():
        assert dict(row) == member, f"{name} is a distinct tier table"
        assert v.canonical_tier(name) == "member"


@pytest.mark.parametrize("name", ["free", "member", "pro", "enterprise", "Member",
                                  "gold", "", "tier_c", "paid", "team"])
def test_canonical_tier_only_ever_answers_free_or_member(name):
    assert v.canonical_tier(name) in ("free", "member")
    if name not in ("member", "paid", "universal", "starter", "personal", "professional",
                    "pro", "business", "enterprise"):
        assert v.canonical_tier(name) == "free"


def test_capability_api_tier_enum_is_two_tiers():
    assert {t.value for t in capi.Tier} == {"free", "member"}


def test_local_credential_authority_has_no_third_tier():
    from core.licensing.authority_server import TIER_RANK
    from core.licensing.member_credential import LicenseTier
    assert set(TIER_RANK) == {"free", "member"}
    assert {t.value for t in LicenseTier} == {"free", "member"}


def test_dead_third_tier_modules_are_gone():
    assert not list((REPO / "core" / "compliance").glob("licensing/*.py"))
    assert not (REPO / "core" / "licensing" / "licensing_1_0_0.py").exists()


def test_sob_issuer_refuses_a_third_tier():
    from corvin_operator.license import sob_issuer
    for bad in ("pro", "enterprise", "business"):
        with pytest.raises(ValueError):
            sob_issuer._default_limits(bad)


def test_skill_binding_unknown_required_tier_fails_closed():
    from core.skills.license_binding import LicenseBindingValidator
    assert set(LicenseBindingValidator.TIER_HIERARCHY) == {"free", "member", "paid"}
    assert LicenseBindingValidator.TIER_HIERARCHY["paid"] == LicenseBindingValidator.TIER_HIERARCHY["member"]


def test_signed_per_customer_limits_never_change_the_tier_entitlement():
    # A free token claiming member limits stays free (no intermediate tier).
    free_wide = types.MappingProxyType({"tier": "free", "limits": types.MappingProxyType(
        {"compute_units_per_day": None, "workflows_max": 999})})
    assert v._resolve_limit("compute_units_per_day", free_wide) == lim.FREE_TIER["compute_units_per_day"]
    assert v._resolve_limit("workflows_max", free_wide) == lim.FREE_TIER["workflows_max"]
    # A member token cannot re-create a numeric "pro" tier either.
    member_capped = types.MappingProxyType({"tier": "member", "limits": types.MappingProxyType(
        {"compute_units_per_day": 500})})
    assert v._resolve_limit("compute_units_per_day", member_capped) is None
    # A legacy alias resolves through the canonical member envelope.
    assert v._resolve_limit("compute_units_per_day", types.MappingProxyType({"tier": "pro"})) is None
    assert v.canonical_tier("paid") == "member"


def test_member_only_feature_configs():
    from corvin_operator.license.capability import Capability

    class _S:
        def __init__(self, c):
            self._c = c

        def get_claims(self):
            return self._c

    feats = {"data_residency": {"zones": ["eu-west-1"]}}
    assert Capability(_S({"tier": "free", "features": feats})).get_feature_config("data_residency") is None
    assert Capability(_S({"tier": "member", "features": feats})).get_feature_config("data_residency") == feats["data_residency"]


# ── A2A STAYS IN CORE ────────────────────────────────────────────────────────

def test_a2a_modules_live_in_core_bridges_shared():
    shared = REPO / "corvin_operator" / "bridges" / "shared"
    for mod in ("a2a_license_gate.py", "remote_trigger_sender.py",
                "remote_trigger_receiver.py", "a2a_relay.py", "a2a_http_server.py"):
        assert (shared / mod).is_file(), mod


def test_a2a_gate_and_transport_are_never_extension_points():
    from core.plugins.corvin_plugins import extension_points as ep
    for name in ("a2a.license_gate", "a2a.transport", "license.capability",
                 "a2a.signature_verification", "a2a.attestation_verify"):
        assert name in ep._NEVER_EXTENSIBLE
        assert name not in ep.KNOWN_EXTENSION_POINTS


def test_member_tier_test_shim_never_ships_in_the_wheel():
    text = (REPO / "hatch_build.py").read_text(encoding="utf-8")
    assert '"a2a_test_tier.py"' in text


# ── token chain ──────────────────────────────────────────────────────────────

def test_lic_v1_alias_verifies_but_an_arbitrary_lic_kid_does_not(signer):
    good = signer(_member_claims(), kid="lic-v1")
    assert v._verify_ed25519(good) is not None
    forged_kid = signer(_member_claims(), kid="lic-anything")
    assert v._verify_ed25519(forged_kid) is None


def test_adr_instance_id_claim_binds_the_token(_clean_validator):
    iid = _clean_validator / "global" / "instance_id.json"
    iid.write_text(json.dumps({"instance_id": "this-install"}), encoding="utf-8")
    iid.chmod(0o600)
    assert v._check_instance_id_bound({"instance_id": "this-install"}) is True
    assert v._check_instance_id_bound({"instance_id": "other-install"}) is False
    # legacy + ADR claim both present: both must match
    assert v._check_instance_id_bound(
        {"instance_id": "this-install", "limits": {"instance_id_bound": "other"}}) is False


def test_adr_device_fp_hash_claim_binds_the_token():
    here = v._device_fp_module().compute_device_fp_hash()
    assert v._check_device_fp({"device_fp_hash": here, "tier": "member", "type": "license"}) is True
    assert v._check_device_fp({"device_fp_hash": "0" * 64, "tier": "member", "type": "license"}) is False


def test_a_licence_expires_at_runtime_not_only_at_reload(monkeypatch):
    v._set_active_license(_member_claims(exp=int(time.time()) + 60), "CORVIN-x.y.z")
    assert v.active_tier() == "member"
    real = time.time
    monkeypatch.setattr(v.time, "time", lambda: real() + 120)
    assert v.active_tier() == "free"


def test_grace_window_is_for_session_permits_only():
    expired = int(time.time()) - 60
    assert v._valid_until({"type": "license", "exp": expired}) == expired
    assert v._valid_until({"type": "session_permit", "exp": expired}) == expired + v._GRACE_PERIOD_SECONDS


def test_future_dated_revocation_cache_keeps_its_fps_but_is_stale(_clean_validator):
    """A future-dated cache still counts its revocations (a revocation never becomes
    invalid), but its age is unknown, so it is treated as stale (ts 0) (R3-A5)."""
    cache = _clean_validator / "global" / "license" / ".revoked_fps_cache.json"
    cache.write_text(json.dumps({"ts": time.time() + 10 * 86400, "fps": ["abc"]}), encoding="utf-8")
    assert v._read_revocation_cache(cache) == (["abc"], 0.0)


# ── class N needs a fresh proof of non-revocation (through require_capability) ─

def _activate_member(signer) -> str:
    token = signer(_member_claims())
    claims = v._verify_ed25519(token)
    assert claims is not None
    v._set_active_license(claims, token)
    return token


def test_class_n_is_denied_when_revocation_cannot_be_proven(signer, monkeypatch):
    _activate_member(signer)
    monkeypatch.setattr(v, "_features_base_url", lambda: "http://127.0.0.1:9")
    with pytest.raises(capi.LicenseDenied) as exc:
        capi.require_capability("a2a.network", tenant_id="_default", entry_point="test")
    assert exc.value.reason == "revocation_unverified"
    # Class L is unaffected by an authority outage (ADR-0700 §3).
    capi.require_capability("compute.run", tenant_id="_default", entry_point="test")


def test_class_n_is_allowed_with_a_fresh_list_and_revoked_token_drops_to_free(signer, monkeypatch):
    token = _activate_member(signer)
    srv = _RevokedServer([])
    try:
        monkeypatch.setattr(v, "_features_base_url", lambda: srv.url)
        d = capi.require_capability("a2a.network", tenant_id="_default", entry_point="test")
        assert d.tier is capi.Tier.MEMBER
    finally:
        srv.close()
    srv2 = _RevokedServer([v._token_fp(token)])
    try:
        monkeypatch.setattr(v, "_features_base_url", lambda: srv2.url)
        monkeypatch.setattr(v, "_REVOCATION_LIST_TS", time.time() - 8 * 86400)  # stale → refetch
        with pytest.raises(capi.LicenseDenied):
            capi.require_capability("a2a.network", tenant_id="_default", entry_point="test")
        assert v.active_tier() == "free"
    finally:
        srv2.close()


# ── quota counters fail closed on corruption ─────────────────────────────────

def test_corrupt_compute_counter_reads_as_exhausted(tmp_path):
    from corvin_operator.license import compute_quota as cq
    p = tmp_path / "compute_quota.json"
    p.write_text("{not json", encoding="utf-8")
    p.chmod(0o600)
    assert cq._load(p)[cq._today_utc()] >= 2 ** 31


def test_corrupt_trial_state_reads_as_exhausted(tmp_path):
    from core.compute.corvin_compute import license_gate as lg
    sp = lg._trial_state_path(tmp_path)
    sp.parent.mkdir(parents=True)
    sp.write_text("{not json", encoding="utf-8")
    sp.chmod(0o600)
    assert lg._load_trial_state(tmp_path).iterations_used >= lg.TRIAL_ITERATION_CAP


def test_compute_gate_never_licenses_a_non_member_tier():
    from core.compute.corvin_compute import license_gate as lg
    assert lg._licensed("pro").tier == "member"
    assert lg._licensed("pro").fabric_allowed is False
    assert lg._licensed("gold").allowed is False


# ── marketplace install gate is live (it was dead: a nonexistent import) ─────

def test_marketplace_install_licence_gate_is_importable_and_active():
    from core.console.corvin_console.routes import marketplace_install as mi
    assert mi._LICENSING_AVAILABLE is True


def test_revocation_list_is_paged_to_the_end(monkeypatch):
    """A revocation on page 2 is seen (the un-paged fetch saw only page 1)."""
    srv = _RevokedServer([f"fp{i:04d}" for i in range(5)] + ["late-one"], page=3)
    try:
        monkeypatch.setattr(v, "_features_base_url", lambda: srv.url)
        monkeypatch.setattr(v, "_REVOCATION_PAGE_LIMIT", 3)
        fps = v._fetch_revoked_fps(force=True)
        assert "late-one" in fps and len(fps) == 6
    finally:
        srv.close()


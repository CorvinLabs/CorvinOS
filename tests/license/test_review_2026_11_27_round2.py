"""Licence review 2026-11-27, round 2 — regression tests.

Token-chain cases sign REAL tokens with a generated key in the session key ring.
The two entry-point cases run REAL subprocesses through the shipped CLIs.
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from corvin_operator.license import monotonic_time as mt
from corvin_operator.license import validator as v

REPO = Path(__file__).resolve().parents[2]


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@pytest.fixture()
def keys(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub = _b64url(priv.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ))

    def mint(claims: dict, kid: str) -> str:
        h = _b64url(json.dumps({"alg": "EdDSA", "kid": kid}).encode())
        p = _b64url(json.dumps(claims).encode())
        return f"CORVIN-{h}.{p}.{_b64url(priv.sign(f'{h}.{p}'.encode()))}"

    return pub, mint


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / "global" / "license").mkdir(parents=True)
    cfg = tmp_path / "xdg" / "corvin-voice"
    cfg.mkdir(parents=True)
    monkeypatch.setattr(v, "_CORVIN_HOME_SNAPSHOT", home)
    monkeypatch.setattr(v, "_config_dir", lambda: cfg)
    monkeypatch.setattr(v, "_REVOCATION_LIST_TS", None)
    monkeypatch.setattr(v, "_REVOCATION_FETCH_FAILED_AT", float("-inf"))
    v._set_active_license(None)
    yield home, cfg
    v._set_active_license(None)


def _write(p: Path, text: str) -> None:
    p.write_text(text, encoding="utf-8")
    p.chmod(0o600)


# ── token selection: a stale permit never shadows a valid licence JWT ────────

def test_a_permit_past_its_grace_is_skipped_for_the_licence_jwt(_home):
    home, cfg = _home
    stale = {"exp": int(time.time()) - v._GRACE_PERIOD_SECONDS - 60}
    _write(cfg / "session.key", "CORVIN-" + _b64url(b"{}") + "." + _b64url(json.dumps(stale).encode()) + ".x")
    _write(home / "global" / "license.key", "CORVIN-licence-jwt")
    assert v._find_token_disk_only() == "CORVIN-licence-jwt"


def test_a_fresh_permit_is_still_preferred(_home, monkeypatch):
    home, cfg = _home
    fresh = {"exp": int(time.time()) + 3600}
    permit = "CORVIN-" + _b64url(b"{}") + "." + _b64url(json.dumps(fresh).encode()) + ".x"
    # A permit that verifies (signature stubbed here) is still preferred. One
    # that does not verify no longer shadows the licence JWT (R3-A2).
    monkeypatch.setattr(v, "_verify_ed25519", lambda t: dict(fresh) if t == permit else None)
    _write(cfg / "session.key", permit)
    _write(home / "global" / "license.key", "CORVIN-licence-jwt")
    assert v._find_token_disk_only() == permit


# ── revocation covers the licence JWT behind a permit ────────────────────────

def test_licence_fingerprints_include_the_licence_jwt_on_disk(_home):
    home, _ = _home
    _write(home / "global" / "license.key", "CORVIN-licence-jwt")
    fps = v._licence_fps("CORVIN-a-permit")
    assert v._token_fp("CORVIN-licence-jwt") in fps
    assert v._token_fp("CORVIN-a-permit") in fps


# ── lic-vN resolves to sess-vN version-exactly ───────────────────────────────

def test_lic_v2_verifies_against_sess_v2_and_never_falls_back(keys, monkeypatch):
    pub, mint = keys
    claims = {"iss": "corvinlabs.io", "type": "license", "tier": "member",
              "exp": int(time.time()) + 3600}
    monkeypatch.setattr(v, "SESSION_SERVER_KEY_RING", types.MappingProxyType({"sess-v2": pub}))
    assert v._verify_ed25519(mint(claims, "lic-v2")) is not None
    monkeypatch.setattr(v, "SESSION_SERVER_KEY_RING", types.MappingProxyType({"sess-v1": pub}))
    assert v._verify_ed25519(mint(claims, "lic-v2")) is None  # no fallback to sess-v1


# ── runtime expiry re-resolves instead of leaving the process Free ───────────

def test_runtime_expiry_reloads_a_valid_licence_from_disk(keys, monkeypatch, _home):
    pub, mint = keys
    home, _ = _home
    monkeypatch.setattr(v, "SESSION_SERVER_KEY_RING", types.MappingProxyType({"sess-v1": pub}))
    monkeypatch.setattr(v, "_LICENSE_INITIALIZED", True)
    monkeypatch.setattr(v, "_is_token_fp_revoked", lambda _t: False)
    monkeypatch.setattr(v, "_LAST_EXPIRY_RELOAD_AT", 0.0)
    monkeypatch.setattr(v, "_LAST_RELOAD_AT", 0.0)
    good = mint({"iss": "corvinlabs.io", "type": "license", "tier": "member",
                 "jti": "fresh", "exp": int(time.time()) + 3600}, "lic-v1")
    _write(home / "global" / "license.key", good)
    # The ACTIVE licence is an expired one (e.g. a permit that ran out).
    v._set_active_license({"tier": "member", "jti": "old", "exp": int(time.time()) - 1,
                           "type": "license"}, "CORVIN-old")
    assert v.active_tier() == "member"
    assert v._ACTIVE_LICENSE.get("jti") == "fresh"


# ── clock rollback: tolerance + "only if it would revive" ────────────────────

def test_small_clock_step_back_is_tolerated(_home, monkeypatch):
    home, _ = _home
    monkeypatch.setattr(mt, "_monotonic_timestamp_path", lambda: home / "mono.json")
    now = int(time.time())
    mt._persist_max(now + 120)
    assert mt.check_clock_rollback(now, token_exp=now + 60) is True


def test_rollback_rejects_only_a_token_it_would_revive(_home, monkeypatch):
    home, _ = _home
    monkeypatch.setattr(mt, "_monotonic_timestamp_path", lambda: home / "mono.json")
    now = int(time.time())
    mt._persist_max(now + 86400)
    assert mt.check_clock_rollback(now, token_exp=now + 3600) is False      # expired at max
    assert mt.check_clock_rollback(now, token_exp=now + 2 * 86400) is True  # valid at max too


def test_malformed_monotonic_file_never_raises(_home, monkeypatch):
    home, _ = _home
    p = home / "mono.json"
    monkeypatch.setattr(mt, "_monotonic_timestamp_path", lambda: p)
    for body in ("[1, 2]", "{}", '{"max_timestamp": "x"}', "not json"):
        p.write_text(body, encoding="utf-8")
        assert mt.check_clock_rollback(int(time.time())) is True


# ── manifest floor: corrupt floor refuses updates, missing order refused ─────

def test_corrupt_manifest_floor_refuses_updates(_home):
    from corvin_operator.license import manifest as mf
    home, _ = _home
    fp = mf._floor_path(home)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text("not json", encoding="utf-8")
    assert mf._accept_into_floor(home, {"serial": 5, "revoked_kids": []}) is False


def test_manifest_without_order_is_refused_once_a_floor_exists(_home):
    from corvin_operator.license import manifest as mf
    home, _ = _home
    assert mf._accept_into_floor(home, {"serial": 3, "revoked_kids": ["k1"]}) is True
    assert mf._accept_into_floor(home, {"revoked_kids": []}) is False
    assert "k1" in mf.revoked_kids(home)


# ── counters: a present non-numeric value for today is exhausted ─────────────

def test_compute_counter_with_a_string_for_today_is_exhausted(tmp_path):
    from corvin_operator.license import compute_quota as cq
    p = tmp_path / "compute_quota.json"
    _write(p, json.dumps({cq._today_utc(): "9"}))
    assert cq._load(p)[cq._today_utc()] >= 2 ** 31


# ── E2E: the workflows CLI charges compute before any engine starts ──────────

def test_workflow_cli_refuses_when_the_free_daily_pool_is_spent(tmp_path):
    home = tmp_path / "corvin-home"
    (home / "global" / "license").mkdir(parents=True)
    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    q = home / "global" / "license" / "compute_quota.json"
    _write(q, json.dumps({today: 10_000}))
    env = {k: val for k, val in os.environ.items() if not k.startswith("CORVIN_LICENSE")}
    env.update({
        "CORVIN_HOME": str(home),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        # exactly what the bridge's /workflow run command sets
        "PYTHONPATH": str(REPO / "core" / "workflows"),
    })
    r = subprocess.run(
        [sys.executable, "-m", "corvin_workflows", "run", "news_sentiment"],
        capture_output=True, text=True, timeout=120, env=env, cwd=str(tmp_path),
    )
    assert r.returncode == 5, (r.returncode, r.stdout[-400:], r.stderr[-800:])
    assert "compute quota refused" in r.stderr


# ── E2E: the A2A test host refuses outside a throwaway home ──────────────────

def test_a2a_e2e_host_refuses_a_non_throwaway_home(tmp_path):
    not_tmp = REPO / ".pytest_a2a_host_refusal_probe"  # inside the checkout, never throwaway
    env = dict(os.environ, CORVIN_HOME=str(not_tmp))
    r = subprocess.run(
        [sys.executable, str(REPO / "corvin_operator" / "bridges" / "shared" / "a2a_e2e_host.py"),
         "--control-port", "1"],
        capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp_path),
    )
    assert r.returncode == 2, (r.returncode, r.stderr[-400:])
    assert "refused" in r.stderr
    assert not not_tmp.exists()  # nothing was created under the refused home

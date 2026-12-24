"""ADR-2362 (Corvin-Knowledge) — tenant backup & restore, real HTTP through the real
router (TestClient), a real local git remote, real files under a sandboxed
CORVIN_HOME. Session/CSRF are overridden the same way
test_cost_optimize_settings_e2e.py does it; ``verify_reauth`` is a plain
helper (not a FastAPI dependency) so the restore/restart tests present the
matching ``re_auth_token`` in the body instead of overriding anything.
"""
from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO / "core" / "console"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from corvin_console import auth as session_auth  # noqa: E402
from corvin_console import deps as console_deps  # noqa: E402
from corvin_console.routes import tenant_backup as tb_route  # noqa: E402

BASE = "/v1/console/tenant-backup"
RE_AUTH = "test-sid_fingerprint"  # matches _record()'s default for that field


def _record(tenant_id: str = "_default") -> session_auth.SessionRecord:
    values: dict[str, object] = {}
    for f in dataclasses.fields(session_auth.SessionRecord):
        if f.default is not dataclasses.MISSING:
            continue
        ann = str(f.type)
        if "float" in ann:
            values[f.name] = 1_000_000.0 + (3600 if f.name == "expires_at" else 0)
        elif "bool" in ann:
            values[f.name] = False
        elif f.name == "tier":
            tier = getattr(session_auth, "Tier", None)
            values[f.name] = next(iter(tier)) if tier else "owner"
        elif f.name == "tenant_id":
            values[f.name] = tenant_id
        else:
            values[f.name] = f"test-{f.name}"
    return session_auth.SessionRecord(**values)  # type: ignore[arg-type]


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    monkeypatch.delenv("CORVIN_TENANT_ID", raising=False)
    yield tmp_path


@pytest.fixture()
def bare_remote(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)],
                    check=True, capture_output=True)
    return remote


def _client(tenant: str = "_default", *, overrides: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(tb_route.router, prefix="/v1/console")
    if overrides:
        app.dependency_overrides[console_deps.require_session] = lambda: _record(tenant)
        app.dependency_overrides[console_deps.require_csrf] = lambda: _record(tenant)
    return TestClient(app)


def _seed_config(home: Path, repo_url: str, tenant: str = "_default") -> None:
    g = home / "tenant_backup_state" / tenant
    g.mkdir(parents=True, exist_ok=True)
    (g / "config.json").write_text(
        json.dumps({"repo_url": repo_url, "branch": "main", "last_backup": None, "last_restore": None}),
        encoding="utf-8",
    )


def _write_tenant_data(home: Path, tenant: str = "_default") -> None:
    root = home / "tenants" / tenant
    (root / "skills" / "my_skill").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "my_skill" / "SKILL.md").write_text("# hi", encoding="utf-8")
    (root / "global").mkdir(parents=True, exist_ok=True)
    (root / "global" / "features.json").write_text('{"x": 1}', encoding="utf-8")
    # The live hash chain — tenant_audit_chain()'s real path, two levels
    # under global/. Must survive a restore untouched and must never reach
    # the backup repo (it is excluded via _excluded_relpaths(), not a
    # hand-typed "global/audit.jsonl" that the real resolver wouldn't match).
    (root / "global" / "forge").mkdir(parents=True, exist_ok=True)
    (root / "global" / "forge" / "audit.jsonl").write_text('{"event_type": "do-not-touch"}\n', encoding="utf-8")


def test_status_reports_unconfigured_by_default(home):
    body = _client().get(f"{BASE}/status").json()
    assert body["configured"] is False
    assert body["repo_url"] is None


def test_put_config_rejects_anything_but_an_exact_github_https_url(home):
    c = _client()
    for bad in [
        "ext::sh -c 'touch /tmp/pwned'",
        "file:///etc/passwd",
        "git@github.com:veegee82/tenant-shumway.git",
        "https://github.com/veegee82/tenant-shumway; rm -rf /",
        "https://evil.example.com/veegee82/tenant-shumway",
        "-u/bin/sh",
    ]:
        r = c.put(f"{BASE}/config", json={"repo_url": bad})
        assert r.status_code == 400, (bad, r.status_code, r.text)
    body = _client().get(f"{BASE}/status").json()
    assert body["configured"] is False


def test_put_config_accepts_a_real_github_url_and_persists_it(home):
    c = _client()
    r = c.put(f"{BASE}/config", json={"repo_url": "https://github.com/veegee82/tenant-shumway", "branch": "main"})
    assert r.status_code == 200, r.text
    body = _client().get(f"{BASE}/status").json()
    assert body["configured"] is True
    assert body["repo_url"] == "https://github.com/veegee82/tenant-shumway"


def test_unauthenticated_requests_never_reach_the_handler(home):
    c = _client(overrides=False)
    assert c.get(f"{BASE}/status").status_code in (401, 403)
    assert c.put(f"{BASE}/config", json={"repo_url": "https://github.com/a/b"}).status_code in (401, 403)
    assert c.post(f"{BASE}/backup").status_code in (401, 403)
    assert c.post(f"{BASE}/restore", json={"confirm": True}).status_code in (401, 403)


def test_backup_pushes_live_tenant_data_into_the_remote(home, bare_remote):
    _write_tenant_data(home)
    _seed_config(home, f"file://{bare_remote}")
    r = _client().post(f"{BASE}/backup")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True
    assert body["commit"]

    status = _client().get(f"{BASE}/status").json()
    assert status["last_backup"]["commit"] == body["commit"]

    # Prove the push actually reached the remote, independent of our own cache.
    out = subprocess.run(
        ["git", "show", "main:skills/my_skill/SKILL.md"],
        cwd=str(bare_remote), capture_output=True, text=True, check=True,
    ).stdout
    assert out == "# hi"
    # The live hash chain was never cloned into the backup.
    show_audit = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "main"],
        cwd=str(bare_remote), capture_output=True, text=True, check=True,
    ).stdout
    assert "global/forge/audit.jsonl" not in show_audit


def test_backup_twice_with_no_changes_reports_changed_false(home, bare_remote):
    _write_tenant_data(home)
    _seed_config(home, f"file://{bare_remote}")
    c = _client()
    first = c.post(f"{BASE}/backup").json()
    assert first["changed"] is True
    second = c.post(f"{BASE}/backup").json()
    assert second["changed"] is False
    assert second["commit"] is None


def test_restore_round_trips_through_a_real_remote_and_merges_by_default(home, bare_remote):
    _write_tenant_data(home)
    _seed_config(home, f"file://{bare_remote}")
    c = _client()
    assert c.post(f"{BASE}/backup").json()["changed"] is True

    # Simulate the 2026-12-18 incident: live tenant wiped.
    tenant_root = home / "tenants" / "_default"
    (tenant_root / "skills" / "my_skill" / "SKILL.md").unlink()
    extra_live_only = tenant_root / "skills" / "live_only_skill"
    extra_live_only.mkdir(parents=True)
    (extra_live_only / "SKILL.md").write_text("still here", encoding="utf-8")

    r = c.post(f"{BASE}/restore", json={"confirm": True, "re_auth_token": RE_AUTH})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["restart_required"] is True
    assert body["mode"] == "merge"

    assert (tenant_root / "skills" / "my_skill" / "SKILL.md").read_text(encoding="utf-8") == "# hi"
    # Merge mode: a live-only file that was never in the backup survives.
    assert extra_live_only.exists()
    # The live hash chain was never touched by the restore.
    chain_file = tenant_root / "global" / "forge" / "audit.jsonl"
    assert chain_file.exists()
    assert json.loads(chain_file.read_text().splitlines()[0])["event_type"] == "do-not-touch"

    status = _client().get(f"{BASE}/status").json()
    assert status["last_restore"]["mode"] == "merge"


def test_restore_full_mode_removes_live_only_extras(home, bare_remote):
    _write_tenant_data(home)
    _seed_config(home, f"file://{bare_remote}")
    c = _client()
    c.post(f"{BASE}/backup")
    tenant_root = home / "tenants" / "_default"
    extra = tenant_root / "skills" / "live_only_skill"
    extra.mkdir(parents=True)
    (extra / "SKILL.md").write_text("gone after full restore", encoding="utf-8")

    r = c.post(f"{BASE}/restore", json={"confirm": True, "mode": "full", "re_auth_token": RE_AUTH})
    assert r.status_code == 200, r.text
    assert not extra.exists()


def test_restore_without_confirm_is_refused_and_changes_nothing(home, bare_remote):
    _write_tenant_data(home)
    _seed_config(home, f"file://{bare_remote}")
    c = _client()
    c.post(f"{BASE}/backup")
    tenant_root = home / "tenants" / "_default"
    (tenant_root / "skills" / "my_skill" / "SKILL.md").write_text("tampered", encoding="utf-8")

    r = c.post(f"{BASE}/restore", json={"re_auth_token": RE_AUTH})
    assert r.status_code == 400
    assert (tenant_root / "skills" / "my_skill" / "SKILL.md").read_text() == "tampered"


def test_restore_with_wrong_reauth_token_is_refused(home, bare_remote):
    _write_tenant_data(home)
    _seed_config(home, f"file://{bare_remote}")
    c = _client()
    c.post(f"{BASE}/backup")
    r = c.post(f"{BASE}/restore", json={"confirm": True, "re_auth_token": "wrong"})
    assert r.status_code == 403


def test_restore_with_no_repo_configured_is_refused(home):
    r = _client().post(f"{BASE}/restore", json={"confirm": True, "re_auth_token": RE_AUTH})
    assert r.status_code == 400


def test_every_mutation_is_audited_on_the_tenant_chain(home, bare_remote):
    from core.paths.tenant import tenant_audit_chain
    _write_tenant_data(home)
    _seed_config(home, f"file://{bare_remote}")
    c = _client()
    c.post(f"{BASE}/backup")
    c.post(f"{BASE}/restore", json={"confirm": True, "re_auth_token": RE_AUTH})

    chain = tenant_audit_chain("_default")
    types = [json.loads(l)["event_type"] for l in chain.read_text(encoding="utf-8").splitlines()]
    for expected in (
        "tenant_backup.backup_started", "tenant_backup.backup_completed",
        "tenant_backup.restore_started", "tenant_backup.restore_snapshot_created",
        "tenant_backup.restore_completed",
    ):
        assert expected in types, (expected, types)

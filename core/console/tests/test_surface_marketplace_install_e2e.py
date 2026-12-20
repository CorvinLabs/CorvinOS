"""A shared IDE window installs from the Marketplace too (ADR-2366 point 3; T-0662).

A Corvin-Marketplace directory with only ``plugin.yaml`` (``plugin_type: surface``, ``surface_file``) and a
``.corvin-surface.json`` installs through the normal Marketplace install route - the real sketch window from the
sibling checkout - and its window is listed for the IDE; the same checker as a file import refuses a ``frame`` file.
Real HTTP through the console app, sandboxed home.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_CANDIDATES = [Path(os.environ["CORVIN_MARKETPLACE_CHECKOUT"])] if os.environ.get("CORVIN_MARKETPLACE_CHECKOUT") else []
_CANDIDATES += [_REPO.parent / "Corvin-Marketplace", Path.home() / "projects" / "Corvin-Marketplace"]
_MARKETPLACE = next((p for p in _CANDIDATES if (p / "plugins" / "buildin" / "integration" / "sketch_window").is_dir()),
                    _CANDIDATES[-1])
_SKETCH_DIR = _MARKETPLACE / "plugins" / "buildin" / "integration" / "sketch_window"
_INSTALL = "/v1/console/api/v1/marketplace/plugins/plugin:buildin-integration-{name}/install"
_PURGED = ("corvin_console", "corvin_gateway", "forge")


@contextmanager
def _console(tmp: Path, buildin_root: Path, index: Path):
    home = tmp / "home"
    for d in ("global/auth", "global/forge", "global/console/sessions"):
        (home / "tenants" / "_default" / d).mkdir(parents=True, exist_ok=True)
    keys = ("CORVIN_HOME", "CORVIN_TENANT_ID", "VOICE_AUDIT_PATH", "FORGE_ROOT", "CORVIN_MARKETPLACE_ROOT",
            "CORVIN_MARKETPLACE_INDEX")
    prev = {k: os.environ.get(k) for k in keys}
    os.environ.update({"CORVIN_HOME": str(home), "CORVIN_TENANT_ID": "_default",
                       "CORVIN_MARKETPLACE_ROOT": str(buildin_root), "CORVIN_MARKETPLACE_INDEX": str(index)})
    os.environ.pop("VOICE_AUDIT_PATH", None)
    os.environ.pop("FORGE_ROOT", None)
    saved = {k: v for k, v in sys.modules.items() if k.startswith(_PURGED)}
    try:
        for k in list(sys.modules):
            if k.startswith(_PURGED):
                del sys.modules[k]
        from corvin_console import auth as _auth
        from corvin_console.app import router
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        rec = _auth.create_session(tenant_id="_default", token_fingerprint="fp-mkt")
        app = FastAPI()
        app.include_router(router, prefix="/v1/console")
        c = TestClient(app, raise_server_exceptions=False)
        c.cookies.set("corvin_console_sid", rec.sid)
        c.headers.update({"X-CSRF-Token": _auth.derive_csrf_token(rec.csrf_secret, rec.sid)})
        for flag in ("plugin_console_surface", "plugin_runtime_lifecycle"):
            assert c.put(f"/v1/console/settings/features/{flag}", json={"enabled": True}).status_code == 200
        yield c, home
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k in list(sys.modules):
            if k.startswith(_PURGED):
                del sys.modules[k]
        sys.modules.update(saved)


def _chain(home: Path) -> str:
    p = home / "tenants" / "_default" / "global" / "forge" / "audit.jsonl"
    return p.read_text(encoding="utf-8") if p.is_file() else ""


@unittest.skipUnless(_SKETCH_DIR.is_dir(), f"the sketch window directory is not at {_SKETCH_DIR}")
class SurfaceMarketplaceInstallE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_sketch_window_installs_from_the_marketplace_and_is_listed(self):
        with _console(self.tmp, _MARKETPLACE / "plugins" / "buildin", _MARKETPLACE / "index" / "plugins.json") as (c, home):
            r = c.post(_INSTALL.format(name="sketch_window"), json={"wait": True, "enable_after_install": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json().get("status"), "completed", r.text)
            surfaces = c.get("/v1/console/ide/surfaces").json()["surfaces"]
            self.assertEqual([(s["plugin_id"], s["plugin_type"], s["origin"]) for s in surfaces],
                             [("sketch_window", "surface", "vetted")])
            self.assertIn("tool", json.dumps(surfaces[0]["content"]))
            chain = _chain(home)
            self.assertIn("plugin.ide_surface.registered", chain)
            self.assertIn('"source": "marketplace"', chain)
            self.assertNotIn("Draw what you mean", chain, "no window text in the audit chain")

    def test_a_frame_file_refuses_the_install(self):
        root = self.tmp / "mkt" / "buildin"
        bad = root / "integration" / "bad_window"
        shutil.copytree(_SKETCH_DIR, bad)
        (bad / "plugin.yaml").write_text((bad / "plugin.yaml").read_text(encoding="utf-8")
                                         .replace("plugin_id: sketch_window", "plugin_id: bad_window"), encoding="utf-8")
        doc = json.loads((bad / "sketch_window.corvin-surface.json").read_text(encoding="utf-8"))
        doc["surface"]["content"] = {"kind": "frame", "src": "https://example.invalid"}
        sys.path.insert(0, str(_REPO / "core" / "plugins"))
        from corvin_plugins import surface_pack
        doc.pop("integrity")
        doc["integrity"] = {"sha256": surface_pack.digest(doc)}
        (bad / "sketch_window.corvin-surface.json").write_text(json.dumps(doc), encoding="utf-8")
        idx = json.loads((_MARKETPLACE / "index" / "plugins.json").read_text(encoding="utf-8"))
        entry = json.loads((bad / "plugin.json").read_text(encoding="utf-8"))
        entry["id"] = "plugin:buildin-integration-bad_window"
        idx["plugins"].append(entry)
        idx["by_id"][entry["id"]] = entry   # the index is the install allowlist (by_id is what the installer reads)
        (self.tmp / "index.json").write_text(json.dumps(idx), encoding="utf-8")
        with _console(self.tmp, root, self.tmp / "index.json") as (c, _home):
            r = c.post(_INSTALL.format(name="bad_window"), json={"wait": True})
            body = json.dumps(r.json())
            self.assertNotEqual(r.json().get("status"), "completed", body)
            self.assertIn("frame", body)
            self.assertEqual(c.get("/v1/console/ide/surfaces").json()["surfaces"], [])


if __name__ == "__main__":
    unittest.main()

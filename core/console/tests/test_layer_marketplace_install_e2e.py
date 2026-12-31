"""A ``plugin_type: layer`` plugin installs, enables, switches off and uninstalls through the Marketplace (T-0003).

Real HTTP through the console app, sandboxed home, a synthetic Corvin-Marketplace directory. The layer's files must
land in the tenant's ``extensions/<name>/`` with the ``.enabled`` marker following the plugin's state; a layer whose
hook script points outside the plugin is refused; and a layer that declares ``layer_uninstall_guard:
parent_confirmation`` leaves (or is switched off) only with a valid Child Safety parent token while protection is ON.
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
_BASE = "/v1/console/api/v1/marketplace/plugins/plugin:buildin-security_compliance-{name}"
_PURGED = ("corvin_console", "corvin_gateway", "forge", "core.child_safety")

_PLUGIN_YAML = """plugin_id: {pid}
plugin_type: layer
version: 1.0.0
display_name: {pid}
description: "test layer"
origin: vetted
boot_layer: installed
locality: local
network_egress: none
egress_hosts: []
pii_risk: low
requires_consent: false
audit_required: true
infrastructure_plugin: false
orchestration_support: false
layer_dir: layer
{extra}"""

_LAYER_YAML = """name: acme.{pid}
version: "0.1.0"
description: "test layer"
author: acme
license: Apache-2.0
scope: tenant
hooks:
  - {{event: PreToolUse, script: {script}, priority: 50}}
"""


def _make_plugin(root: Path, pid: str, *, extra: str = "", script: str = "hooks/gate.py") -> dict:
    d = root / "security_compliance" / pid
    (d / "layer" / "hooks").mkdir(parents=True)
    (d / "plugin.yaml").write_text(_PLUGIN_YAML.format(pid=pid, extra=extra), encoding="utf-8")
    (d / "layer" / "layer.yaml").write_text(_LAYER_YAML.format(pid=pid, script=script), encoding="utf-8")
    (d / "layer" / "hooks" / "gate.py").write_text("# test hook\n", encoding="utf-8")
    return {"id": f"plugin:buildin-security_compliance-{pid}", "type": "plugin", "name": pid, "version": "1.0.0",
            "tier": "buildin", "category": "security_compliance", "plugin_type": "layer"}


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
        rec = _auth.create_session(tenant_id="_default", token_fingerprint="fp-layer")
        app = FastAPI()
        app.include_router(router, prefix="/v1/console")
        c = TestClient(app, raise_server_exceptions=False)
        c.cookies.set("corvin_console_sid", rec.sid)
        c.headers.update({"X-CSRF-Token": _auth.derive_csrf_token(rec.csrf_secret, rec.sid)})
        assert c.put("/v1/console/settings/features/plugin_runtime_lifecycle", json={"enabled": True}).status_code == 200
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


class LayerMarketplaceInstallE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "mkt" / "buildin"
        entries = [
            _make_plugin(self.root, "plainlayer"),
            _make_plugin(self.root, "guardedlayer", extra="layer_uninstall_guard: parent_confirmation\n"),
            _make_plugin(self.root, "escapelayer", script="../../../outside.py"),
            _make_plugin(self.root, "futurelayer", extra='requires_corvinos: ">=99.0.0"\n'),
            _make_plugin(self.root, "oldenoughlayer", extra='requires_corvinos: ">=1.0.0"\n'),
            _make_plugin(self.root, "oddspeclayer", extra='requires_corvinos: "~2.0"\n'),
        ]
        idx = {"version": "2.0", "plugins": entries, "by_id": {e["id"]: e for e in entries}}
        self.index = self.tmp / "index.json"
        self.index.write_text(json.dumps(idx), encoding="utf-8")

    def _ext(self, home: Path, pid: str) -> Path:
        return home / "tenants" / "_default" / "extensions" / f"acme.{pid}"

    def test_install_enable_disable_uninstall_moves_the_layer_files_and_marker(self):
        with _console(self.tmp, self.root, self.index) as (c, home):
            r = c.post(_BASE.format(name="plainlayer") + "/install", json={"wait": True, "enable_after_install": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json().get("status"), "completed", r.text)
            self.assertTrue(r.json().get("enabled"), r.text)
            ext = self._ext(home, "plainlayer")
            self.assertTrue((ext / "layer.yaml").is_file() and (ext / "hooks" / "gate.py").is_file())
            self.assertTrue((ext / ".enabled").exists(), "the enabled plugin enables the layer")
            r = c.patch(_BASE.format(name="plainlayer") + "/disable")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse((ext / ".enabled").exists(), "disabling the plugin switches the layer off")
            r = c.patch(_BASE.format(name="plainlayer") + "/enable")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue((ext / ".enabled").exists())
            r = c.post(_BASE.format(name="plainlayer") + "/uninstall", json={})
            self.assertEqual(r.status_code, 409, "the lifecycle still demands a disable before an uninstall")
            self.assertTrue(ext.exists())
            c.patch(_BASE.format(name="plainlayer") + "/disable")
            r = c.post(_BASE.format(name="plainlayer") + "/uninstall", json={})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(ext.exists(), "uninstall removes the layer directory")

    def test_a_hook_outside_the_plugin_refuses_the_install_and_leaves_no_record(self):
        with _console(self.tmp, self.root, self.index) as (c, home):
            r = c.post(_BASE.format(name="escapelayer") + "/install", json={"wait": True})
            self.assertNotEqual(r.json().get("status"), "completed", r.text)
            self.assertFalse(self._ext(home, "escapelayer").exists())
            reg = home / "tenants" / "_default" / "plugins" / "registry.yaml"
            self.assertNotIn("escapelayer", reg.read_text(encoding="utf-8") if reg.is_file() else "")

    def test_a_plugin_that_needs_a_newer_corvinos_is_refused_with_a_plain_message(self):
        with _console(self.tmp, self.root, self.index) as (c, home):
            from corvin_console import plugin_compat
            self.assertFalse(plugin_compat.running_version().startswith("0.0.0"), "the check needs a real version")
            r = c.post(_BASE.format(name="futurelayer") + "/install", json={"wait": True})
            self.assertNotEqual(r.json().get("status"), "completed", r.text)
            self.assertIn("needs CorvinOS 99.0.0 or newer", r.text)
            self.assertFalse(self._ext(home, "futurelayer").exists())
            reg = home / "tenants" / "_default" / "plugins" / "registry.yaml"
            self.assertNotIn("futurelayer", reg.read_text(encoding="utf-8") if reg.is_file() else "")
            r = c.post(_BASE.format(name="oldenoughlayer") + "/install", json={"wait": True})
            self.assertEqual(r.json().get("status"), "completed", r.text)
            r = c.post(_BASE.format(name="oddspeclayer") + "/install", json={"wait": True})
            self.assertNotEqual(r.json().get("status"), "completed", "an unreadable requirement fails closed")
            self.assertIn("not understood", r.text)

    def test_a_guarded_layer_needs_the_parent_only_while_protection_is_on(self):
        with _console(self.tmp, self.root, self.index) as (c, home):
            name = "guardedlayer"
            r = c.post(_BASE.format(name=name) + "/install", json={"wait": True, "enable_after_install": True})
            self.assertEqual(r.json().get("status"), "completed", r.text)
            ext = self._ext(home, name)
            from core.child_safety import service
            service.setup("_default", "correct horse battery", "novice")     # protection ON from here
            r = c.post(_BASE.format(name=name) + "/uninstall", json={})
            self.assertEqual(r.status_code, 403, r.text)
            self.assertIn("parent_confirmation_required", r.text)
            self.assertTrue(ext.exists(), "a refused uninstall removes nothing")
            r = c.patch(_BASE.format(name=name) + "/disable")
            self.assertEqual(r.status_code, 403, r.text)
            self.assertTrue((ext / ".enabled").exists(), "a refused disable keeps the layer on")
            r = c.post(_BASE.format(name=name) + "/uninstall", json={"parent_token": "not-a-token"})
            self.assertEqual(r.status_code, 403, r.text)
            token = service.authenticate("_default", "correct horse battery")
            r = c.patch(_BASE.format(name=name) + "/disable", json={"parent_token": token})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse((ext / ".enabled").exists(), "with the parent's token the layer can be switched off")
            r = c.post(_BASE.format(name=name) + "/uninstall", json={"parent_token": token})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(ext.exists())
            chain = (home / "tenants" / "_default" / "global" / "forge" / "audit.jsonl").read_text(encoding="utf-8")
            self.assertIn("marketplace.layer_change_refused", chain)

    def test_an_unknown_guard_name_fails_closed(self):
        entry = _make_plugin(self.root, "oddlayer", extra="layer_uninstall_guard: nonsense\n")
        idx = json.loads(self.index.read_text(encoding="utf-8"))
        idx["by_id"][entry["id"]] = entry
        idx["plugins"].append(entry)
        self.index.write_text(json.dumps(idx), encoding="utf-8")
        with _console(self.tmp, self.root, self.index) as (c, home):
            c.post(_BASE.format(name="oddlayer") + "/install", json={"wait": True})
            r = c.post(_BASE.format(name="oddlayer") + "/uninstall", json={})
            self.assertEqual(r.status_code, 403, r.text)
            self.assertTrue(self._ext(home, "oddlayer").exists())


if __name__ == "__main__":
    unittest.main()

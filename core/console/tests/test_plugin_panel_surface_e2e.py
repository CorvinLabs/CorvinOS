"""A plugin's own panel reaches the console - through the real install, manifest and panel routes.

A marketplace plugin that ships ``panel/surface.yaml`` + the entry HTML used to appear in the sidebar as the generic
plugin inspector: nothing copied its page to where the console serves generated panels, and its ``console_panel`` named
no ``element_kind``. Now, installing it publishes the page under ``plugin-<id>`` in the console's panel store, the
manifest declares an ``iframe`` pointing at it, the route serves it sandboxed, and uninstalling removes it again.

Driven over HTTP against the real console router (same harness as the private-source e2e). A plugin without a panel, one
whose entry escapes ``panel/`` and one over the size cap each keep the inspector and publish nothing.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adr_2331_private_plugin_sources_e2e as _base  # noqa: E402
from test_adr_2331_private_plugin_sources_e2e import _BASE, MANIFEST, _sandbox  # noqa: E402

MARK = "CYBER-SURFACE-MARKER-7F3A"


def _tree(tmp: Path, pid: str, *, entry: str | None = "index.html", html: str | None = None, surface: bool = True) -> str:
    plugins = tmp / "apps" / "plugins"
    d = plugins / "contributor" / "orchestration" / pid
    (d / "panel").mkdir(parents=True)
    (d / "plugin.yaml").write_text(MANIFEST.format(pid=pid))
    if surface:
        (d / "panel" / "surface.yaml").write_text(
            f"kind: web_surface\nid: {pid}\ntitle: {pid}\nentry: {entry}\n", encoding="utf-8")
    if html is not None:
        (d / "panel" / "index.html").write_text(html, encoding="utf-8")
    return str(plugins)


class PluginPanelSurfaceE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        # The marketplace checkout is not needed: point the trusted root at an empty temp tree so the plugin under
        # test is found through the private root only (no sibling repo, no network).
        self._saved = _base._MKT_BUILDIN
        self._hosts = os.environ.get("CORVIN_ALLOWED_HOSTS")
        os.environ["CORVIN_ALLOWED_HOSTS"] = "testserver"   # TestClient's Host header
        _base._MKT_BUILDIN = self.tmp / "mkt" / "plugins" / "buildin"
        _base._MKT_BUILDIN.mkdir(parents=True)

    def tearDown(self):
        _base._MKT_BUILDIN = self._saved
        if self._hosts is None:
            os.environ.pop("CORVIN_ALLOWED_HOSTS", None)
        else:
            os.environ["CORVIN_ALLOWED_HOSTS"] = self._hosts
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _install(self, client, hdr, pid):
        r = client.post(f"{_BASE}/plugin:contributor-orchestration-{pid}/install", json={"wait": True}, headers=hdr)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotEqual(r.json().get("status"), "failed", r.text)
        ok = client.post(f"/v1/console/plugins/{pid}/enable", json={"consent_granted": True}, headers=hdr)
        self.assertEqual(ok.status_code, 200, ok.text)

    def _panel(self, client, pid):
        man = client.get("/v1/console/capabilities/manifest").json()
        return next(p for p in man["panels"] if p["id"] == f"plugin-{pid}")

    def test_install_publishes_the_page_declares_the_iframe_and_uninstall_retracts_it(self):
        roots = _tree(self.tmp, "surf_demo", html=f"<!doctype html><title>t</title><p>{MARK}</p>")
        with _sandbox(self.tmp, roots) as (client, hdr, _home):
            self._install(client, hdr, "surf_demo")
            el = self._panel(client, "surf_demo")["element"]
            self.assertEqual(el["kind"], "iframe", el)
            self.assertEqual(el["src"], "/v1/console/panels/plugin-surf-demo/index.html")
            r = client.get(el["src"])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn(MARK, r.text)
            self.assertIn("sandbox allow-scripts", r.headers["content-security-policy"])
            self.assertNotIn("plugin-surf-demo", [p["id"] for p in client.get("/v1/console/panels").json()["panels"]])
            self.assertEqual(client.post("/v1/console/plugins/surf_demo/disable", json={}, headers=hdr).status_code, 200)
            gone = client.delete("/v1/console/plugins/surf_demo", headers=hdr)      # the plugins router's route
            self.assertEqual(gone.status_code, 200, gone.text)
            self.assertEqual(client.get(el["src"]).status_code, 404)

    def test_the_marketplace_uninstall_route_retracts_it_too(self):
        roots = _tree(self.tmp, "surf_two", html=f"<p>{MARK}</p>")
        with _sandbox(self.tmp, roots) as (client, hdr, _home):
            self._install(client, hdr, "surf_two")
            src = self._panel(client, "surf_two")["element"]["src"]
            self.assertEqual(client.get(src).status_code, 200)
            self.assertEqual(client.post("/v1/console/plugins/surf_two/disable", json={}, headers=hdr).status_code, 200)
            r = client.post(f"{_BASE}/plugin:contributor-orchestration-surf_two/uninstall", json={}, headers=hdr)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(client.get(src).status_code, 404)

    def test_no_panel_directory_keeps_the_inspector(self):
        roots = _tree(self.tmp, "plain_demo", surface=False)
        with _sandbox(self.tmp, roots) as (client, hdr, _home):
            self._install(client, hdr, "plain_demo")
            self.assertEqual(self._panel(client, "plain_demo")["element"]["kind"], "plugin-inspector")
            self.assertEqual(client.get("/v1/console/panels/plugin-plain-demo/index.html").status_code, 404)

    def test_an_entry_outside_panel_and_an_oversize_page_publish_nothing(self):
        for pid, entry, html in (("esc_demo", "../plugin.yaml", "x"), ("big_demo", "index.html", "a" * (256 * 1024 + 1))):
            roots = _tree(self.tmp / pid, pid, entry=entry, html=html)
            with _sandbox(self.tmp / pid, roots) as (client, hdr, _home):
                self._install(client, hdr, pid)
                self.assertEqual(self._panel(client, pid)["element"]["kind"], "plugin-inspector", pid)
                slug = pid.replace("_", "-")
                self.assertEqual(client.get(f"/v1/console/panels/plugin-{slug}/index.html").status_code, 404, pid)


if __name__ == "__main__":
    unittest.main()

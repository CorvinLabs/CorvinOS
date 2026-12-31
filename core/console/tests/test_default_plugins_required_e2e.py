"""E2E: the office suite (incl. Mail & Calendar) and Child Safety are always installed.

Same call path as a booting host (``default_plugins.provision``), then the real HTTP surface.
Needs the plugin sources (CORVIN_MARKETPLACE_ROOT or a sibling Corvin-Marketplace checkout).
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402

_OFFICE = {"paint", "slides", "documents", "sheets", "mail"}
_REQUIRED = _OFFICE | {"child_safety"}


class RequiredPluginsAlwaysInstalled(unittest.TestCase):
    def setUp(self):
        from corvin_console import default_plugins
        from corvin_console.routes import marketplace_resolve

        self.dp = default_plugins
        self.entries = [e for e in default_plugins.load_list() if e["registry_id"] in _REQUIRED]
        for e in self.entries:
            try:
                marketplace_resolve.resolve_builtin_dir(e["index_id"])
            except Exception as exc:  # noqa: BLE001
                self.skipTest(f"plugin source not reachable: {e['index_id']}: {exc}")
        self.tmp = Path(tempfile.mkdtemp(prefix="required-plugins-"))

    def _records(self):
        from corvin_plugins.state import TenantRegistry

        return TenantRegistry.load(tenant_id="_default").records

    def test_the_list_marks_every_office_app_and_child_safety_as_required(self):
        self.assertEqual({e["registry_id"] for e in self.entries if e["required"]}, _REQUIRED)

    def test_installed_kept_and_child_safety_not_removable(self):
        with _sandbox(self.tmp) as (client, csrf, _home, _):
            h = {"X-CSRF-Token": csrf}
            results = {r["index_id"]: r for r in self.dp.provision("_default", entries=self.entries)}
            self.assertEqual({r["status"] for r in results.values()}, {"installed"}, results)
            records = self._records()
            self.assertEqual(set(records) & _REQUIRED, _REQUIRED)
            self.assertEqual({p for p in _REQUIRED if records[p].enabled}, _REQUIRED - {"mail"})
            self.assertTrue(records["mail"].consent_required(), "mail holds personal data: the operator enables it")

            routes = {p["route"].strip("/") for p in client.get("/v1/console/capabilities/manifest").json()["panels"]}
            self.assertLessEqual({"paint", "slides", "documents", "sheets", "mail", "child-safety"}, routes)

            off = client.post("/v1/console/plugins/child_safety/disable", headers=h, json={})
            self.assertEqual(off.status_code, 403, off.text)
            gone = client.delete("/v1/console/plugins/child_safety", headers=h)
            self.assertIn(gone.status_code, (403, 409), gone.text)
            self.assertTrue(self._records()["child_safety"].enabled)

            # An office app the operator removed comes back on the next boot.
            self.assertEqual(client.post("/v1/console/plugins/documents/disable", headers=h, json={}).status_code, 200)
            removed = client.delete("/v1/console/plugins/documents", headers=h)
            self.assertIn(removed.status_code, (200, 204), removed.text)
            self.assertNotIn("documents", self._records())
            again = {r["index_id"]: r for r in self.dp.provision("_default", entries=self.entries)}
            self.assertEqual(again["plugin:buildin-media-documents"]["status"], "installed", again)
            self.assertTrue(self._records()["documents"].enabled)

            # An older install that had Child Safety switched off gets it back on.
            from corvin_plugins.state import TenantRegistry
            from corvin_console.routes import marketplace_install

            with marketplace_install._lifecycle("_default")._mutation() as reg:
                reg.records["child_safety"] = reg.records["child_safety"].with_enabled(False)
            self.assertFalse(TenantRegistry.load(tenant_id="_default").records["child_safety"].enabled)
            self.dp.provision("_default", entries=self.entries)
            self.assertTrue(self._records()["child_safety"].enabled)


if __name__ == "__main__":
    unittest.main()

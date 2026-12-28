"""E2E: a plugin added to the standard list while the host is running appears in the sidebar without a restart.

Real console app, real provisioner thread, real marketplace source. Needs the plugin source (sibling
Corvin-Marketplace checkout or CORVIN_MARKETPLACE_ROOT). Also: every first-party plugin with a sidebar page
is on the standard list, so a new one cannot be forgotten.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402

#: First-party plugins with a panel that a fresh install deliberately does not get.
_NOT_STANDARD = {"daily_start"}  # set up on demand, when the person asks for Daily Start by name

_HEAD = "schema: 1\nplugins:\n"
_PAINT = ("  - index_id: plugin:buildin-media-paint\n    registry_id: paint\n    name: Paint\n"
          '    min_version: "1.0.0"\n    enable: true\n')


class PluginsAppearWhileTheHostRuns(unittest.TestCase):
    def test_an_entry_added_later_is_installed_and_listed_without_a_restart(self):
        from corvin_console import default_plugins as dp
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir("plugin:buildin-media-paint")
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Paint plugin source not reachable: {exc}")
        tmp = Path(tempfile.mkdtemp(prefix="plugins-live-"))
        listing = tmp / "default_plugins.yaml"
        listing.write_text("schema: 1\nplugins: []\n", encoding="utf-8")
        with _sandbox(tmp) as (client, _, _home, _), mock.patch.object(dp, "LIST_PATH", listing), \
                mock.patch.object(dp, "WATCH_S", 0.1), mock.patch.dict(os.environ, {"CORVIN_DEFAULT_PLUGINS_IN_TESTS": "1"}):

            def routes():
                panels = client.get("/v1/console/capabilities/manifest").json()["panels"]
                return [p["route"].strip("/") for p in panels]

            dp._stop.clear()
            dp._started.discard("_default")
            try:
                self.assertTrue(dp.start("_default"))
                time.sleep(0.5)
                self.assertNotIn("paint", routes())
                listing.write_text(_HEAD + _PAINT, encoding="utf-8")  # an update brings a new plugin
                deadline = time.monotonic() + 30
                while "paint" not in routes() and time.monotonic() < deadline:
                    time.sleep(0.2)
                self.assertIn("paint", routes())
            finally:
                dp._stop.set()
                dp._started.discard("_default")
                time.sleep(0.3)
                dp._stop.clear()


class AnUpdateReachesAnInstalledPlugin(unittest.TestCase):
    def test_a_raised_min_version_reloads_the_downloaded_source_of_an_installed_plugin(self):
        from corvin_console import default_plugins as dp
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir("plugin:buildin-media-paint")
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Paint plugin source not reachable: {exc}")
        entry = [e for e in dp.load_list() if e["registry_id"] == "paint"]
        newer = [{**entry[0], "min_version": "99.0.0"}]
        boot = marketplace_resolve._bootstrap
        with _sandbox(Path(tempfile.mkdtemp(prefix="plugins-update-"))), \
                mock.patch.object(boot, "marketplace_source_is_managed", lambda: True), \
                mock.patch.object(boot, "ensure_marketplace_source") as sync:
            self.assertEqual(dp.provision("_default", entries=entry)[0]["status"], "installed")
            sync.reset_mock()
            self.assertEqual(dp.provision("_default", entries=entry)[0]["status"], "already_offered")
            self.assertEqual(sync.call_count, 0)
            dp.provision("_default", entries=newer)
            sync.assert_called_once_with(force=True)


class EveryFirstPartyPanelIsAStandardPlugin(unittest.TestCase):
    def test_no_buildin_plugin_with_a_page_is_missing_from_the_list(self):
        import yaml

        from corvin_console import default_plugins as dp
        from corvin_plugins import bootstrap

        root = bootstrap._marketplace_root()
        manifests = sorted(root.glob("*/*/plugin.yaml")) if root.is_dir() else []
        if not manifests:
            self.skipTest("no marketplace source")
        with_page = {m["plugin_id"] for m in (yaml.safe_load(p.read_text(encoding="utf-8")) for p in manifests)
                     if m.get("console_panel")}
        listed = {e["registry_id"] for e in dp.load_list()}
        self.assertEqual(sorted(with_page - listed - _NOT_STANDARD), [],
                         "add the plugin to default_plugins.yaml, or name it in _NOT_STANDARD with a reason")


if __name__ == "__main__":
    unittest.main()

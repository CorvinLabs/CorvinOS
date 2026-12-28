"""E2E: Paint is installed AND enabled by boot, with no operator step (like CorvinTV and the Knowledge Graph).

Same call path as a booting host: ``default_plugins.provision`` -> tenant plugin registry -> the real HTTP
surface. Proves the sidebar entry in the capability manifest and that the page's canvas routes answer.
Needs the plugin source (sibling Corvin-Marketplace checkout or CORVIN_MARKETPLACE_ROOT).
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402

_PAINT = "plugin:buildin-media-paint"


class PaintIsProvisionedAndEnabledByBoot(unittest.TestCase):
    def setUp(self):
        from corvin_console import default_plugins
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir(_PAINT)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Paint plugin source not reachable (buildin tier): {exc}")
        self.dp = default_plugins
        self.tmp = Path(tempfile.mkdtemp(prefix="paint-boot-"))

    def test_fresh_tenant_gets_paint_in_the_sidebar_and_can_draw(self):
        entries = [e for e in self.dp.load_list() if e["index_id"] == _PAINT]
        self.assertEqual([(e["registry_id"], e["enable"]) for e in entries], [("paint", True)])
        with _sandbox(self.tmp) as (client, csrf, home, _):
            result = self.dp.provision("_default", entries=entries)[0]
            # "skipped" here means the published Marketplace has an older Paint than default_plugins.yaml asks for
            self.assertEqual(result["status"], "installed", result)
            self.assertEqual((result["status"], result["enabled"], result["requires_consent"]),
                             ("installed", True, False), result)

            panels = client.get("/v1/console/capabilities/manifest").json()["panels"]
            paint = [p for p in panels if p["route"].strip("/") == "paint"]
            self.assertEqual([(p["title"], p["element"]["component"]) for p in paint], [("Paint", "PaintPage")])

            base, headers = "/v1/console/canvas", {"X-CSRF-Token": csrf}
            canvas = client.post(f"{base}/sets/project/paint", json={"title": "First"}, headers=headers).json()
            stroke = {"points": [[0, 0], [9, 9]], "color": "#000", "width": 2, "shape": "star", "fill": True}
            drawn = client.post(f"{base}/project/paint/{canvas['canvas_id']}/ops", headers=headers, json={
                "op": "add_stroke_layer", "base_version": 0,
                "layer": {"layer_id": "a", "type": "stroke_group", "created_at": 1, "strokes": [stroke]}})
            self.assertEqual(drawn.status_code, 200, drawn.text)
            self.assertEqual(drawn.json()["layers"][0]["strokes"][0]["shape"], "star")

            self.assertEqual(self.dp.provision("_default", entries=entries)[0]["status"], "already_offered")

    def test_a_copy_from_an_earlier_installation_is_loaded_again(self):
        from corvin_console.routes import marketplace_resolve

        boot = marketplace_resolve._bootstrap
        source = marketplace_resolve.resolve_builtin_dir(_PAINT)
        cache = self.tmp / "marketplace-cache" / "plugins" / "buildin"
        (cache / "media").mkdir(parents=True)                       # downloaded before Paint existed
        (self.tmp / ".synced_at").write_text(str(time.time()))  # ... and still "current"
        downloads = []

        def download(target):
            downloads.append(target)
            shutil.copytree(source, cache / "media" / "paint")

        entries = [e for e in self.dp.load_list() if e["index_id"] == _PAINT]
        with _sandbox(self.tmp), mock.patch.dict(os.environ), \
                mock.patch.object(boot, "_marketplace_sibling_dir", lambda: self.tmp / "no-checkout"), \
                mock.patch.object(boot, "_marketplace_cache_dir", lambda: cache.parents[1]), \
                mock.patch.object(boot, "_download_and_extract_marketplace", download):
            os.environ.pop("CORVIN_MARKETPLACE_ROOT", None)
            result = self.dp.provision("_default", entries=entries)[0]
        self.assertEqual((result["status"], result.get("enabled"), len(downloads)), ("installed", True, 1), result)


if __name__ == "__main__":
    unittest.main()

"""E2E: Slides is installed and enabled by boot, and the panel's real HTTP surface and the agent's tool work on
the same deck, end in a real .pptx, and leave audit records.

Needs the plugin source (sibling Corvin-Marketplace checkout or CORVIN_MARKETPLACE_ROOT) and python-pptx.
"""
from __future__ import annotations

import importlib.util
import io
import json
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402

_SLIDES = "plugin:buildin-media-slides"
_BASE = "/v1/console/slides/decks"


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))


@unittest.skipUnless(importlib.util.find_spec("pptx"), "python-pptx not installed")
class SlidesEndToEnd(unittest.TestCase):
    def setUp(self):
        from corvin_console import default_plugins
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir(_SLIDES)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Slides plugin source not reachable: {exc}")
        self.dp = default_plugins
        self.tmp = Path(tempfile.mkdtemp(prefix="slides-boot-"))

    def test_person_and_agent_build_one_deck_and_download_it(self):
        entries = [e for e in self.dp.load_list() if e["index_id"] == _SLIDES]
        with _sandbox(self.tmp) as (client, csrf, home, _):
            headers = {"X-CSRF-Token": csrf}
            # before the plugin is there, the surface does not exist
            self.assertEqual(client.get(_BASE).status_code, 404)

            result = self.dp.provision("_default", entries=entries)[0]
            self.assertEqual((result["status"], result.get("enabled")), ("installed", True), result)
            panels = client.get("/v1/console/capabilities/manifest").json()["panels"]
            self.assertEqual([p["element"]["component"] for p in panels if p["route"].strip("/") == "slides"],
                             ["SlidesPage"])

            self.assertIn(client.post(_BASE, json={"title": "No token"}).status_code, (401, 403))
            deck = client.post(_BASE, json={"title": "Q3 Review"}, headers=headers).json()
            url = f"{_BASE}/{deck['deck_id']}"

            def ops(body, version):
                return client.post(f"{url}/ops", headers=headers, json={"ops": body, "base_version": version})

            deck = ops([{"op": "add_slide", "slide_id": "s1", "title": "Hello", "notes": "Hi"}], 0).json()
            # a request body can never name a server file
            refused = ops([{"op": "add_element", "slide_id": "s1", "element": {
                "type": "image", "file": "/etc/hostname", "x": 0, "y": 0, "w": 1, "h": 1}}], deck["version"])
            self.assertEqual(refused.status_code, 400, refused.text)

            media = client.post(f"{url}/media", headers=headers, data={"slide_id": "s1", "kind": "image"},
                                files={"file": ("x.exe", _png(), "application/octet-stream")})
            self.assertEqual(media.status_code, 200, media.text)
            asset = media.json()["slides"][0]["elements"][0]["asset"]
            self.assertTrue(asset.endswith(".png"), asset)
            self.assertEqual(client.get(f"{url}/assets/{asset}").content, _png())
            self.assertEqual(client.get(f"{url}/assets/..%2Fdeck.json").status_code, 404)

            canvas = client.post(f"/v1/console/canvas/sets/project/slides-{deck['deck_id']}",
                                 json={"title": "D"}, headers=headers).json()
            stroke = {"points": [[0, 0], [90, 90]], "color": "#000000", "width": 2, "shape": "star"}
            client.post(f"/v1/console/canvas/project/slides-{deck['deck_id']}/{canvas['canvas_id']}/ops",
                        headers=headers, json={"op": "add_stroke_layer", "base_version": 0, "layer": {
                            "layer_id": "a", "type": "stroke_group", "strokes": [stroke]}})
            drawn = client.post(f"{url}/drawing", headers=headers,
                                json={"slide_id": "s1", "canvas_id": canvas["canvas_id"]})
            self.assertEqual(drawn.status_code, 200, drawn.text)

            # the agent's tool works on the same deck, through the same audited door
            from forge import slides_tools

            shown = slides_tools.call("_default", {"action": "show", "deck_id": deck["deck_id"]})
            added = slides_tools.call("_default", {
                "action": "apply", "deck_id": deck["deck_id"], "base_version": shown["version"],
                "ops": [{"op": "add_slide", "slide_id": "s2", "title": "From the agent"}]})
            self.assertEqual(added["slide_ids"], ["s1", "s2"])
            with self.assertRaisesRegex(ValueError, "inside your workspace"):
                slides_tools.call("_default", {"action": "apply", "deck_id": deck["deck_id"], "ops": [
                    {"op": "add_element", "slide_id": "s1",
                     "element": {"type": "image", "file": "/etc/hostname", "x": 0, "y": 0, "w": 1, "h": 1}}]})
            with self.assertRaisesRegex(ValueError, "run show again"):
                slides_tools.call("_default", {"action": "apply", "deck_id": deck["deck_id"], "base_version": 0,
                                               "ops": [{"op": "remove_slide", "slide_id": "s1"}]})

            undone = client.post(f"{url}/undo", headers=headers).json()
            self.assertEqual([s["slide_id"] for s in undone["slides"]], ["s1"])

            exported = client.get(f"{url}/export")
            self.assertEqual(exported.status_code, 200, exported.text)
            self.assertIn("Q3 Review.pptx", exported.headers["content-disposition"].replace("%20", " "))
            with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
                xml = archive.read("ppt/slides/slide1.xml").decode()
            self.assertIn('prst="star5"', xml)
            self.assertIn("<p:pic>", xml)

            # the exported file opens again as a new deck, and can be its own design template
            opened = client.post("/v1/console/slides/import", headers=headers, files={
                "file": ("Q3 again.pptx", exported.content, "application/octet-stream")})
            self.assertEqual(opened.status_code, 200, opened.text)
            self.assertEqual((opened.json()["title"], opened.json()["slides"][0]["title"]), ("Q3 again", "Hello"))
            self.assertIsInstance(opened.json()["report"], list)
            themed = ops([{"op": "set_theme", "theme": "dark"}], deck["version"])
            self.assertEqual(themed.json()["theme"], "dark", themed.text)
            templated = client.post(f"{url}/template", headers=headers, files={
                "file": ("corp.pptx", exported.content, "application/octet-stream")})
            self.assertEqual(templated.status_code, 200, templated.text)
            self.assertTrue(templated.json()["template"].endswith(".pptx"))
            self.assertEqual(client.get(f"{url}/export").status_code, 200)
            broken = client.post("/v1/console/slides/import", headers=headers,
                                 files={"file": ("x.pptx", b"nope", "application/octet-stream")})
            self.assertEqual(broken.status_code, 400, broken.text)
            self.assertEqual(len(client.get(_BASE).json()["decks"]), 2)

            chain = home / "tenants" / "_default" / "global" / "forge" / "audit.jsonl"
            events = [json.loads(line) for line in chain.read_text().splitlines()]
            names = {e["event_type"] for e in events}
            self.assertLessEqual({"slides.deck_created", "slides.ops_applied", "slides.op_refused",
                                  "slides.undone", "slides.exported", "slides.deck_imported"}, names)
            self.assertNotIn("Q3 Review", json.dumps([e for e in events if e["event_type"].startswith("slides.")]))

            # "Delete" moves the deck into the storage trash: hidden in the app, restorable there
            self.assertEqual(client.delete(url, headers=headers).status_code, 200)
            self.assertNotIn(deck["deck_id"], [d["deck_id"] for d in client.get(_BASE).json()["decks"]])


if __name__ == "__main__":
    unittest.main()

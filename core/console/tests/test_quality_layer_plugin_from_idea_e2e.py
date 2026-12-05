"""E2E: the Console's Quality page switches the corvin-plugin-from-idea skill (through real HTTP).

``plugin_from_idea`` is a quality layer (category "quality", default ON). Its consumer is the capability map that every
turn's system prompt carries: while the layer is ON the map names the skill's absolute SKILL.md, while it is OFF (the
layer switch or the master switch) the map does not advertise it. The skill is NOT injected into every turn.

The route is driven with a real session and CSRF token; the map is rendered by the production renderer
(``capability_map.render_capability_map``) against the same sandboxed CORVIN_HOME the route wrote to.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _audit_events, _sandbox  # noqa: E402

_REPO = Path(__file__).resolve().parents[3]
for _p in (_REPO / "corvin_operator" / "cowork" / "lib", _REPO / "corvin_operator" / "bridges" / "shared"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

_SKILL_MD = _REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "SKILL.md"


def _map() -> str:
    import importlib

    import capability_map  # type: ignore[import-not-found]
    importlib.reload(capability_map)
    return capability_map.render_capability_map()


class PluginFromIdeaIsAQualityLayer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pfi-layer-"))

    def test_listed_under_quality_default_on_and_the_switch_drives_the_capability_map(self):
        with _sandbox(self.tmp) as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            snap = client.get("/v1/console/quality-layers")
            self.assertEqual(snap.status_code, 200, snap.text)
            layer = {x["id"]: x for x in snap.json()["layers"]}["plugin_from_idea"]
            self.assertEqual(layer["category"], "quality")
            self.assertTrue(layer["configured"], "enabled by default")
            self.assertTrue(layer["description"])
            self.assertIn(str(_SKILL_MD), _map(), "ON: the capability map names the skill file")

            off = client.put("/v1/console/quality-layers/layers/plugin_from_idea", json={"enabled": False}, headers=h)
            self.assertEqual(off.status_code, 200, off.text)
            self.assertFalse({x["id"]: x for x in off.json()["layers"]}["plugin_from_idea"]["configured"])
            self.assertNotIn(str(_SKILL_MD), _map(), "OFF: no longer advertised")
            self.assertIn("quality_layers.layer.set", "\n".join(str(e) for e in _audit_events(home)))

            on = client.put("/v1/console/quality-layers/layers/plugin-from-idea", json={"enabled": True}, headers=h)
            self.assertEqual(on.status_code, 200, on.text)
            self.assertTrue({x["id"]: x for x in on.json()["layers"]}["plugin_from_idea"]["configured"])
            self.assertIn(str(_SKILL_MD), _map(), "ON again: advertised again")

            # the master switch silences it too, and switching it back restores it
            self.assertEqual(client.put("/v1/console/quality-layers/master", json={"enabled": False}, headers=h).status_code, 200)
            self.assertNotIn(str(_SKILL_MD), _map())
            self.assertEqual(client.put("/v1/console/quality-layers/master", json={"enabled": True}, headers=h).status_code, 200)
            self.assertIn(str(_SKILL_MD), _map())

    def test_a_change_needs_the_csrf_token(self):
        with _sandbox(self.tmp) as (client, csrf, home, _):
            r = client.put("/v1/console/quality-layers/layers/plugin_from_idea", json={"enabled": False})
            self.assertEqual(r.status_code, 403, r.text)
            self.assertIn(str(_SKILL_MD), _map())


if __name__ == "__main__":
    unittest.main()

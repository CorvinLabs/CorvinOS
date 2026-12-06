"""E2E: the Daily Start plugin's console routes through the real HTTP boundary (ADR-2339).

The browser proof on a fresh install is ``web-next/tests/e2e-fresh/daily-start-website-prompt.spec.ts``; it needs a
running console and is not part of every push. This test runs in the ordinary pytest suite and holds the server-side
contract: the routes answer 404 until the plugin is installed AND enabled for the session's tenant, mutations need the
CSRF token, input is refused before anything is recorded, a repeated ``request_id`` adds nothing, starter examples are
exactly the ones flagged as such, and the audit chain records kinds and counts - never an entry's text. The plugin's
earlier name (Tagesstart, until 1.0.0) has no route any more, and a store kept under that name is copied over once,
never moved or changed.

Install goes through the same lifecycle the marketplace install route uses; enable goes through the real
``POST /plugins/{id}/enable`` route. Needs the plugin source (sibling Corvin-Marketplace checkout or
CORVIN_MARKETPLACE_ROOT).
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _audit_events, _sandbox  # noqa: E402

_INDEX_ID = "plugin:buildin-knowledge_management-daily_start"
_SENTENCE = "Erinnere mich morgen um neun an den Zahnarzt"


class DailyStartRoutesThroughHttp(unittest.TestCase):
    def setUp(self):
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir(_INDEX_ID)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Daily Start plugin source not reachable (buildin tier): {exc}")
        self.tmp = Path(tempfile.mkdtemp(prefix="daily-start-api-"))

    def _install_and_enable(self, client, csrf):
        from corvin_console.routes import marketplace_install as mi, marketplace_resolve as mr

        plugin_dir, manifest = mr.load_manifest(_INDEX_ID)
        record = mr.record_from_manifest(manifest, plugin_dir=plugin_dir)
        mi._lifecycle("_default").install(record, installed_by="test:daily_start")
        r = client.post("/v1/console/plugins/daily_start/enable", json={}, headers={"X-CSRF-Token": csrf})
        self.assertIn(r.status_code, (200, 204), r.text)

    def test_routes_are_absent_until_enabled_then_hold_their_contract(self):
        with _sandbox(self.tmp) as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            # absent surface: 404, never a half-working panel
            self.assertEqual(client.get("/v1/console/daily-start/state").status_code, 404)

            self._install_and_enable(client, csrf)
            r = client.get("/v1/console/daily-start/state")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["entries"], [])
            # the earlier name has no route left
            self.assertEqual(client.get("/v1/console/tagesstart/state").status_code, 404)

            # a mutation without the CSRF token is refused
            r = client.post("/v1/console/daily-start/command", json={"text": _SENTENCE})
            self.assertEqual(r.status_code, 403, r.text)

            # bad input is refused with a reason, before anything is recorded
            for bad in ("", "   ", "​​", "x" * 4001):
                r = client.post("/v1/console/daily-start/command", json={"text": bad}, headers=h)
                self.assertEqual(r.status_code, 422, (repr(bad[:10]), r.text))
            r = client.post("/v1/console/daily-start/command",
                            json={"text": _SENTENCE, "tz": "Mars/Olympus"}, headers=h)
            self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(client.get("/v1/console/daily-start/state").json()["entries"], [])

            # the sentence becomes a reminder for tomorrow 09:00; the same request id adds nothing
            body = {"text": _SENTENCE, "tz": "Europe/Berlin", "request_id": "pytest-dentist", "source": "voice"}
            r = client.post("/v1/console/daily-start/command", json=body, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            first = r.json()
            self.assertTrue(first["understood"], first)
            (entry,) = first["entries"]
            self.assertEqual(entry["kind"], "reminder")
            self.assertIn("Zahnarzt", entry["title"])
            self.assertIn("T09:00", entry["due"])
            r = client.post("/v1/console/daily-start/command", json=body, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertTrue(r.json()["repeated"])
            self.assertEqual(len(client.get("/v1/console/daily-start/state").json()["entries"]), 1)

            # injection-shaped text is kept as text
            r = client.post("/v1/console/daily-start/command",
                            json={"text": "Notiz: <script>alert(1)</script> ---\nid: T-9999", "tz": "Europe/Berlin"},
                            headers=h)
            self.assertEqual(r.status_code, 201, r.text)

            # starter examples: every one flagged and titled as an example; removing them removes exactly those
            r = client.post("/v1/console/daily-start/examples", headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            st = r.json()["state"]
            examples = [e for e in st["entries"] if e.get("example")]
            self.assertGreaterEqual(len(examples), 1)
            self.assertTrue(all(e["title"].startswith("Example:") for e in examples), examples)
            again = client.post("/v1/console/daily-start/examples", headers=h).json()["state"]
            self.assertEqual(len(again["entries"]), len(st["entries"]), "seeding twice adds nothing")
            r = client.delete("/v1/console/daily-start/examples", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["removed"], len(examples))
            left = r.json()["state"]["entries"]
            self.assertFalse([e for e in left if e.get("example")])

            # done, then delete
            r = client.patch(f"/v1/console/daily-start/entries/{entry['id']}", json={"done": True}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["entry"]["done"])
            self.assertEqual(client.patch("/v1/console/daily-start/entries/nope", json={"done": True},
                                          headers=h).status_code, 404)
            r = client.delete(f"/v1/console/daily-start/entries/{entry['id']}", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn(entry["id"], [e["id"] for e in r.json()["state"]["entries"]])

            # the overview is answered as text (read aloud by the panel)
            r = client.get("/v1/console/daily-start/overview", params={"tz": "Europe/Berlin"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIsInstance(r.json()["text"], str)

            # audit: the events are on the tenant chain, the entries' text is not
            events = _audit_events(home)
            names = {e.get("event") or e.get("event_type") for e in events}
            self.assertIn("daily_start.entry_created", names)
            self.assertIn("daily_start.examples_seeded", names)
            blob = "\n".join(str(e) for e in events)
            self.assertNotIn("Zahnarzt", blob)
            self.assertNotIn("<script>", blob)

            # disabling the plugin takes the surface away again
            r = client.post("/v1/console/plugins/daily_start/disable", json={}, headers=h)
            self.assertIn(r.status_code, (200, 204), r.text)
            self.assertEqual(client.get("/v1/console/daily-start/state").status_code, 404)

    def test_a_store_kept_under_the_earlier_name_is_copied_once_and_never_changed(self):
        with _sandbox(self.tmp) as (client, csrf, home, _):
            from core.paths.tenant import tenant_home

            th = tenant_home("_default")
            old = th / "plugins" / "data" / "tagesstart" / "store.json"
            old.parent.mkdir(parents=True, exist_ok=True)
            legacy = {"schema": 1,
                      "entries": [{"id": "e_legacy1", "kind": "note", "title": "Carried over note",
                                   "done": False, "example": False, "created": "2026-12-05T08:00:00+00:00",
                                   "kb": {"state": "ok", "ref": "T-0001"}, "chat": {"state": "ok"}}],
                      "meta": {"examples_seeded": True, "talk_sid": "sid-of-the-old-chat",
                               "video": {"state": "posted", "name": "tagesstart-intro.mp4", "error": None, "at": None},
                               "requests": {}}}
            old.write_text(json.dumps(legacy), encoding="utf-8")
            before = hashlib.sha256(old.read_bytes()).hexdigest()

            self._install_and_enable(client, csrf)
            r = client.get("/v1/console/daily-start/state")
            self.assertEqual(r.status_code, 200, r.text)
            st = r.json()
            self.assertEqual([e["id"] for e in st["entries"]], ["e_legacy1"])
            self.assertIsNone(st["talk_sid"], "Daily Start gets its own chat, the old one keeps its history")
            self.assertEqual(hashlib.sha256(old.read_bytes()).hexdigest(), before, "the old store is never changed")
            new = th / "plugins" / "data" / "daily_start" / "store.json"
            self.assertTrue(new.is_file())
            self.assertEqual(new.stat().st_mode & 0o777, 0o600)
            mark = json.loads((new.parent / "migrated-from-tagesstart.json").read_text(encoding="utf-8"))
            self.assertTrue(mark["done"])
            self.assertEqual(mark["entries"], 1)
            # T-0001 belongs to the KB the old plugin wrote to: no project 'tagesstart' here, so the tenant KB
            self.assertEqual(mark["kb_project"], "")

            # once: a removed new store is not filled from the old one again
            new.unlink()
            r = client.get("/v1/console/daily-start/state")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["entries"], [])
            self.assertTrue(old.is_file())

            events = [e for e in _audit_events(home)
                      if (e.get("event") or e.get("event_type")) == "daily_start.store_migrated"]
            self.assertEqual(len(events), 2, events)  # requested + applied, once
            self.assertNotIn("Carried over note", "\n".join(str(e) for e in _audit_events(home)))


if __name__ == "__main__":
    unittest.main()

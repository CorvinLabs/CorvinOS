"""E2E: Daily Start review round 3 - through the real HTTP boundary, with the real plugin and REAL throwaway knowledge bases.

Same set-up as ``test_daily_start_kb_mirror_e2e.py``. What must hold:

* R3-B5 - examples seeded WITHOUT the person's zone (a chat build runs on the server and does not know the browser's zone)
  are ``floating``: kept out of the knowledge base, shown at their wall-clock hour, and fixed in the browser's zone by the
  panel's first ``POST /sync {"tz"}`` (or a command / example request that carries ``tz``) - then written. WITH a zone
  they are fixed at once (the build script may send either);
* R3-B7 - whether a welcome-video failure is the request's fault (422) or the source's (502) comes from the error's
  ``kind``, never from its sentence: "The video took too long to download" is 502, not 422.
"""
from __future__ import annotations

import io
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402
import test_daily_start_kb_mirror_e2e as _base  # noqa: E402
from test_daily_start_kb_mirror_e2e import _P, _project, _register  # noqa: E402


class DailyStartRound3ThroughHttp(_base.DailyStartKbMirrorThroughHttp):
    """Inherits the set-up (bound throwaway KB, plugin check) and helpers; runs its own tests only."""

    for _name in [n for n in dir(_base.DailyStartKbMirrorThroughHttp) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    @staticmethod
    def _video():
        """The plugin's video module AS THE APP USES IT: the sandbox imports the console afresh, so the route module is
        the one in ``sys.modules`` now - not the one this file imported at collection time."""
        return sys.modules["corvin_console.routes.daily_start_api"]._core()["video"]

    def _ready(self, client, csrf, home):
        self._enable(client, csrf)
        ds = _project(self.tmp / "p", "daily-start")
        _register(home, [("daily-start", ds)])
        return {"X-CSRF-Token": csrf}, ds

    @staticmethod
    def _reminder(state):
        return next(e for e in state["entries"] if e["kind"] == "reminder")

    # ── R3-B5 ───────────────────────────────────────────────────────────────
    def test_examples_without_a_zone_float_and_the_panels_zone_fixes_them_before_the_kb(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h, ds = self._ready(client, csrf, home)
            r = client.post(f"{_P}/examples", headers=h)                       # the chat build: no zone
            self.assertEqual(r.status_code, 201, r.text)
            st = r.json()["state"]
            rem = self._reminder(st)
            self.assertTrue(rem.get("floating"), rem)
            self.assertEqual(st["floating"], 1, st)
            titles = [t[0] for t in self.kb.tasks(ds / "docs").values()]
            self.assertNotIn("Example: Drink a glass of water", titles, "not written with a provisional time")
            self.assertEqual(len(titles), 5, titles)                            # the other five examples are written

            # the panel's first load sends the browser's zone
            r = client.post(f"{_P}/sync", json={"tz": "Pacific/Auckland"}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["pinned"], 1)
            st = r.json()["state"]
            rem = self._reminder(st)
            self.assertRegex(rem["due"], r"T15:00\+13:00$", rem)
            self.assertNotIn("floating", rem)
            self.assertEqual(st["floating"], 0, st)
            self.assertEqual(st["owed"], 0, st)
            tasks = self.kb.tasks(ds / "docs")
            self.assertIn("Example: Drink a glass of water", [t[0] for t in tasks.values()])
            # once fixed it stays fixed - another zone later changes nothing
            r = client.post(f"{_P}/sync", json={"tz": "Europe/Berlin"}, headers=h)
            self.assertEqual(r.json()["pinned"], 0)
            self.assertRegex(self._reminder(r.json()["state"])["due"], r"T15:00\+13:00$")
            # a sync without a zone, a bad zone
            self.assertEqual(client.post(f"{_P}/sync", headers=h).json()["pinned"], 0)
            # a zone the host cannot resolve is "no zone" since round 5 (R5-3): the sync runs, nothing is fixed
            r = client.post(f"{_P}/sync", json={"tz": "Mars/Olympus"}, headers=h)
            self.assertEqual((r.status_code, r.json()["pinned"], r.json()["zone_unknown"]), (200, 0, "Mars/Olympus"))
            self.assertEqual(client.post(f"{_P}/sync", json={"tz": "Mars/Olympus;rm"}, headers=h).status_code, 422)

    def test_a_command_with_the_browsers_zone_fixes_floating_examples_too(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h, _ds = self._ready(client, csrf, home)
            client.post(f"{_P}/examples", headers=h)
            res = self._cmd(client, h, "Note: hello")                         # _cmd sends tz Europe/Berlin
            rem = self._reminder(res["state"])
            self.assertRegex(rem["due"], r"T15:00\+01:00$", rem)
            self.assertNotIn("floating", rem)

    def test_examples_with_a_zone_are_fixed_at_once(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h, ds = self._ready(client, csrf, home)
            st = client.post(f"{_P}/examples", json={"tz": "Pacific/Auckland"}, headers=h).json()["state"]
            rem = self._reminder(st)
            self.assertRegex(rem["due"], r"T15:00\+13:00$", rem)
            self.assertNotIn("floating", rem)
            self.assertEqual(len(self.kb.tasks(ds / "docs")), 6)

    # ── R3-B7 ───────────────────────────────────────────────────────────────
    def test_a_slow_video_download_is_the_sources_fault_502_not_a_bad_request(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h, _ds = self._ready(client, csrf, home)
            video = self._video()

            class Trickle(io.BytesIO):
                def read(self, n=-1):
                    time.sleep(0.15)
                    return b"\x00"

            with mock.patch.object(video, "TOTAL_DEADLINE_S", 0.4), \
                    mock.patch.object(video, "_default_opener", lambda url: Trickle()):
                r = client.post(f"{_P}/welcome-video", json={"source": "https://corvin-labs.com/intro.mp4"}, headers=h)
            self.assertEqual(r.status_code, 502, r.text)
            self.assertIn("took too long", r.json()["detail"]["message"])
            # a source the request names wrongly stays 422 - including the one whose sentence says "too long"
            r = client.post(f"{_P}/welcome-video", json={"source": "https://corvin-labs.com/" + "a" * 520}, headers=h)
            self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(r.json()["detail"]["message"], "The video source is too long.")
            r = client.post(f"{_P}/welcome-video", json={"source": "http://corvin-labs.com/v.mp4"}, headers=h)
            self.assertEqual(r.status_code, 422, r.text)

    def test_a_plugin_without_error_kinds_is_judged_by_its_exact_refusals_only(self):
        """An older plugin (no ``kind``): only its exact refusal sentences are 422 - "took too long" is 502 there too."""
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h, _ds = self._ready(client, csrf, home)
            video = self._video()

            def raise_without_kind(msg):
                def fetch(*a, **kw):
                    err = video.VideoSourceError(msg)
                    del err.kind
                    raise err
                return fetch

            for msg, code in (("The video took too long to download (more than 60 s).", 502),
                              ("The video source is too long.", 422),
                              ("Invalid video source: this server is not allowed.", 422),
                              ("The video is not reachable (HTTP 404).", 502)):
                with mock.patch.object(video, "fetch_to", raise_without_kind(msg)):
                    r = client.post(f"{_P}/welcome-video", json={"source": "https://corvin-labs.com/v.mp4", "force": True},
                                    headers=h)
                self.assertEqual(r.status_code, code, (msg, r.text))


if __name__ == "__main__":
    unittest.main()

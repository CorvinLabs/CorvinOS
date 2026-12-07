"""E2E: Daily Start review round 5 (R5-3) - through the real HTTP boundary, with the real plugin and a REAL throwaway KB.

Chromium reports the browser zone ``Etc/Unknown`` on some hosts. The panel's first load sends it with ``POST /sync`` and
``POST /examples``; the host answered 422 and the load failed. Now a zone the host cannot resolve is "no zone" there:
the sync runs, floating examples stay floating ("15:00, your time") and the name comes back as ``zone_unknown``. A
command still needs a zone it can resolve - it is refused with a sentence that says what to do, never placed in another
zone; the panel (1.2.4) sends the browser's UTC offset instead, which the host resolves.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402
import test_daily_start_round3_e2e as _r3  # noqa: E402
from test_daily_start_kb_mirror_e2e import _P  # noqa: E402


class DailyStartRound5ThroughHttp(_r3.DailyStartRound3ThroughHttp):
    """Inherits the set-up and helpers; runs its own tests only."""

    for _name in [n for n in dir(_r3.DailyStartRound3ThroughHttp) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def test_an_unknown_browser_zone_never_breaks_the_panels_load(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h, ds = self._ready(client, csrf, home)
            r = client.post(f"{_P}/examples", json={"tz": "Etc/Unknown"}, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(r.json()["zone_unknown"], "Etc/Unknown")
            self.assertTrue(self._reminder(r.json()["state"]).get("floating"))          # not fixed in a guessed zone

            r = client.post(f"{_P}/sync", json={"tz": "Etc/Unknown"}, headers=h)          # the panel's first load
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["pinned"], r.json()["zone_unknown"]), (0, "Etc/Unknown"))
            st = r.json()["state"]
            self.assertEqual(st["floating"], 1, st)
            titles = [t[0] for t in self.kb.tasks(ds / "docs").values()]
            self.assertEqual(len(titles), 5, titles)                                    # the sync wrote the rest
            self.assertNotIn("Example: Drink a glass of water", titles)

            # the command: refused with a sentence (no zone to place "tomorrow at 9" in), nothing stored
            r = client.post(f"{_P}/command", json={"text": "Remind me tomorrow at 9 to call", "tz": "Etc/Unknown"},
                            headers=h)
            self.assertEqual(r.status_code, 422, r.text)
            self.assertIn("UTC offset", r.text)
            self.assertEqual(client.get(f"{_P}/state", headers=h).json()["entries"].__len__(), 6)

            # what the 1.2.4 panel sends instead: the browser's UTC offset - placed, and the example fixed in it.
            # The offset is chosen so the local time is around noon: "tomorrow" said 00:00-04:00 is a note by design
            # (R5-B5), so a fixed offset made this test fail for four hours of every day.
            off_h = (12 - datetime.now(timezone.utc).hour + 11) % 24 - 11
            off = f"{'+' if off_h >= 0 else '-'}{abs(off_h):02d}:00"
            r = client.post(f"{_P}/command", json={"text": "Remind me tomorrow at 9 to call", "tz": off}, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertTrue(r.json()["entries"][0]["due"].endswith(f"T09:00{off}"), r.json()["entries"][0])
            rem = self._reminder(r.json()["state"])
            self.assertTrue(rem["due"].endswith(f"T15:00{off}"), rem)

            # a malformed zone is still a bad request
            self.assertEqual(client.post(f"{_P}/sync", json={"tz": "Etc/Unknown;x"}, headers=h).status_code, 422)


if __name__ == "__main__":
    unittest.main()

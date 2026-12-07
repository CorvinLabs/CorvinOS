"""E2E: Daily Start review round 4 - through the real HTTP boundary, with the real plugin and a REAL throwaway knowledge base.

Same set-up as ``test_daily_start_round3_e2e.py``. What must hold: two panel loads at once (two ``POST /sync {"tz"}``) fix
the floating examples ONCE and audit ONE ``daily_start.entry_changed to=zone_fixed`` (requested + applied) - the second
finds nothing floating and writes nothing. Before, the check ran outside any lock and both requests audited a fix.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402
import test_daily_start_round3_e2e as _r3  # noqa: E402
from test_daily_start_kb_mirror_e2e import _P  # noqa: E402


class DailyStartRound4ThroughHttp(_r3.DailyStartRound3ThroughHttp):
    """Inherits the set-up and helpers; runs its own tests only."""

    for _name in [n for n in dir(_r3.DailyStartRound3ThroughHttp) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def test_two_panel_loads_at_once_audit_one_zone_fix(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h, _ds = self._ready(client, csrf, home)
            st = client.post(f"{_P}/examples", headers=h).json()["state"]       # the chat build: no zone, one floating
            self.assertEqual(st["floating"], 1, st)

            route = sys.modules["corvin_console.routes.daily_start_api"]
            svc_cls = route._core()["service"].DailyStart
            real_pin, real_chain = svc_cls.pin_floating, route._chain
            records = []

            def slow_pin(self_, tz):                     # widen the window between "is anything floating?" and the fix
                time.sleep(0.6)
                return real_pin(self_, tz)

            def chain(tenant_id, event, **details):
                if details.get("to") == "zone_fixed":
                    records.append(details.get("outcome"))
                return real_chain(tenant_id, event, **details)

            results = []
            go = threading.Barrier(2)

            def load():
                go.wait()
                r = client.post(f"{_P}/sync", json={"tz": "Europe/Berlin"}, headers=h)
                results.append((r.status_code, r.json().get("pinned")))

            with mock.patch.object(svc_cls, "pin_floating", slow_pin), mock.patch.object(route, "_chain", chain):
                threads = [threading.Thread(target=load) for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(60)
            self.assertEqual(sorted(results), [(200, 0), (200, 1)], results)
            self.assertEqual(records, ["requested", "applied"], records)
            st = client.get(f"{_P}/state", headers=h).json()
            self.assertEqual(st["floating"], 0, st)
            rem = self._reminder(st)
            self.assertRegex(rem["due"], r"T15:00\+01:00$", rem)


if __name__ == "__main__":
    unittest.main()

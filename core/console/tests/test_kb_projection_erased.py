"""ADR-2337 review rounds 5-6: how the projector remembers erased members and when it may clear a card's assignee.

These are the pure decision functions of ``corvin_console.kb_projection`` (the HTTP-level behaviour is proven in
``test_kb_team_members_e2e.py`` and ``tests/e2e/test_project_graph_scope_e2e.py``):

* a green export is authoritative - an id it shows as a live member is no longer "erased" on that board (a project id
  re-used by a new project whose M-0001 is someone else);
* erasures are per board: M-0001 of one board is never rewritten on another;
* an unreadable project registry is no proof that a project was taken off the board.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402


def _payload(assignee: str, mid: str = "M-0001") -> dict:
    return {"ok": True, "items": [{"ref": "kb:u1", "assignee_id": mid, "assignee": assignee, "collaborators": ["x"]}]}


class ErasedMembersPerBoard(unittest.TestCase):
    def test_reconcile_sanitize_and_scope(self):
        with _sandbox(Path(tempfile.mkdtemp())):
            from corvin_console import kb_projection as kp
            kp._erased.clear()
            kp._erased[("_default", "alpha")] = {"M-0001"}
            # another board's M-0001 is untouched
            other = _payload("carol")
            kp._sanitize("_default", "beta", other)
            kp._sanitize("_default", None, other)
            self.assertEqual(other["items"][0]["assignee"], "carol")
            # the board that erased it shows "former member" and keeps no collaborator labels
            stale = _payload("octocat")
            kp._sanitize("_default", "alpha", stale)
            self.assertEqual(stale["items"][0]["assignee"], "former member")
            self.assertNotIn("collaborators", stale["items"][0])
            # a re-used id: a green export shows M-0001 as a live member -> no longer erased there
            kp._reconcile("_default", "alpha", _payload("hubot"))
            self.assertEqual(kp._erased[("_default", "alpha")], set())
            fresh = _payload("hubot")
            kp._sanitize("_default", "alpha", fresh)
            self.assertEqual(fresh["items"][0]["assignee"], "hubot")
            # a red export proves nothing
            kp._erased[("_default", "alpha")] = {"M-0001"}
            kp._reconcile("_default", "alpha", {**_payload("hubot"), "ok": False})
            self.assertEqual(kp._erased[("_default", "alpha")], {"M-0001"})
            kp._erased.clear()

    def test_an_unreadable_registry_is_no_deliberate_removal(self):
        with _sandbox(Path(tempfile.mkdtemp())) as (_c, _csrf, home, _):
            from corvin_console import kb_projection as kp
            reg = kp.project_registry_path("_default")
            reg.parent.mkdir(parents=True, exist_ok=True)
            reg.write_text("{not json", encoding="utf-8")
            self.assertIsNone(kp._deliberately_unprojected("_default"))
            reg.write_text('{"projects": []}', encoding="utf-8")
            self.assertEqual(kp._deliberately_unprojected("_default"), (set(), set()))


if __name__ == "__main__":
    unittest.main()

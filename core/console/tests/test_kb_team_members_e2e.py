"""E2E: team members and attributed work on a knowledge-base board (ADR-2337), through the real console routes.

A fixture knowledge base (real git, the real ``kb.py``; ``CORVIN_KB_SCRIPTS`` points at a worktree to prove an
engine change before it is merged) is bound to a sandboxed console. Every step is an HTTP request against
``/v1/console/task-tracking/...`` and runs the real ``kb`` subprocess:

* members are added through the console (``kb member add``), the register holds the login, items hold ids;
* ``kb-assign`` sets a card's assignee in the KB, the card follows by projection, a board PATCH is 409 kb_owned;
* a new KB item can be created with an assignee (``kb new --assignee``);
* ``kb-history`` and ``kb/week`` answer from the KB's audit log;
* GitHub verification asks a LOOPBACK stub (never the real GitHub): a wrong token, a foreign account and a
  non-loopback override are refused; a match verifies the member and the console's later writes carry it;
* erase (Art. 17) turns the card into "former member";
* the core chain carries ``task_item.kb_assign`` / ``team.member_changed`` with ids only: no login, no token.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kb_projection_e2e import _KB_SRC, _kb, _sandbox, _sh  # noqa: E402
from test_admin_route import _audit_events  # noqa: E402

_URL = "/v1/console/task-tracking"
GOOD_TOKEN = "ghp_test_token_for_octocat_0123456789"
REDIRECT_TOKEN = "ghp_test_token_that_gets_redirected_000"


class _GitHubStub(http.server.BaseHTTPRequestHandler):
    """GET /user: 200 {"login": "OctoCat"} for GOOD_TOKEN, 401 otherwise."""
    seen: list[str] = []

    def do_GET(self):  # noqa: N802
        _GitHubStub.seen.append(self.path)
        if self.path == "/user" and self.headers.get("Authorization") == f"Bearer {REDIRECT_TOKEN}":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/user" and self.headers.get("Authorization") == f"Bearer {GOOD_TOKEN}":
            body = json.dumps({"login": "OctoCat", "id": 1}).encode()
            self.send_response(200)
        else:
            body = b'{"message":"Bad credentials"}'
            self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: D102
        pass


@unittest.skipUnless((_KB_SRC / "kb.py").is_file(), "needs the Corvin-Knowledge checkout next to CorvinOS")
class KbTeamMembersE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        kb = self.kb = self.tmp / "kb-repo"
        (kb / "scripts").mkdir(parents=True)
        for f in ("kb.py", "kb_model.py", "kb_lib.py"):
            shutil.copy(_KB_SRC / f, kb / "scripts" / f)
        (kb / "kb" / "_meta").mkdir(parents=True)
        (kb / "kb" / "_meta" / "sources.yaml").write_text(
            "sources:\n  - name: kb\n    root: kb\n    writable: true\n    dirs:\n"
            "      initiatives: initiative\n      epics: epic\n      tasks: task\n", encoding="utf-8")
        (kb / ".gitignore").write_text("kb/.lock\nkb/graph/\n", encoding="utf-8")
        _sh("git", "init", "-q", "-b", "main", cwd=kb)
        _sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=kb)
        self.ini = _kb(kb, "new", "initiative", "--title", "Team work")
        self.epic = _kb(kb, "new", "epic", "--title", "Shared board", "--initiative", self.ini["id"])
        self.task = _kb(kb, "new", "task", "--title", "Build it", "--epic", self.epic["id"], "--dod", "it runs")
        os.environ["CORVIN_KB_REPO"] = str(kb)
        self.stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GitHubStub)
        threading.Thread(target=self.stub.serve_forever, daemon=True).start()
        os.environ["CORVIN_GITHUB_API_BASE"] = f"http://127.0.0.1:{self.stub.server_address[1]}"
        _GitHubStub.seen = []

    def tearDown(self):
        self.stub.shutdown()
        os.environ.pop("CORVIN_KB_REPO", None)
        os.environ.pop("CORVIN_GITHUB_API_BASE", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _card_by_id(self, client, item_id):
        return client.get(f"{_URL}/items/{item_id}").json()["item"]

    def _card(self, client, uid):
        r = client.get(f"{_URL}/items")
        self.assertEqual(r.status_code, 200, r.text)
        return next(i for i in r.json()["items"] if i.get("external_ref") == f"kb:{uid}")

    def test_members_assign_history_week_verify_erase(self):
        with _sandbox(self.tmp) as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "ok")

            # members through the console; the register holds logins, the response only ids
            r = client.post(f"{_URL}/team/members", json={"login": "octocat", "name": "Octo"}, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(r.json(), {"member_id": "M-0001"})
            self.assertEqual(client.post(f"{_URL}/team/members", json={"login": "mona"}, headers=h).json()["member_id"], "M-0002")
            r = client.post(f"{_URL}/team/members", json={"login": "bad login"}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            r = client.post(f"{_URL}/team/members", json={"login": "octocat"}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)                       # already a member
            ms = client.get(f"{_URL}/team/members").json()
            self.assertEqual([(m["member_id"], m["github_login"]) for m in ms["members"]],
                             [("M-0001", "octocat"), ("M-0002", "mona")])
            self.assertIsNone(ms["me"])

            # assign through the KB; the card follows; the board cannot write it
            card = self._card(client, self.task["uid"])
            r = client.post(f"{_URL}/items/{card['id']}/kb-assign", json={"assignee": "octocat",
                                                                           "collaborators": ["mona"]}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["assignee"], r.json()["assignee_id"], r.json()["collaborator_ids"]),
                             ("octocat", "M-0001", ["M-0002"]))
            text = next((self.kb / "kb" / "tasks").glob(f"{self.task['id']}-*.md")).read_text(encoding="utf-8")
            self.assertIn("assignee: M-0001", text)
            self.assertNotIn("octocat", text.lower())
            card = self._card(client, self.task["uid"])
            self.assertEqual(card["assignee"], "octocat")
            r = client.patch(f"{_URL}/items/{card['id']}", json={"version": card["version"], "assignee": "someone"},
                             headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertTrue(r.json()["detail"]["kb_owned"])
            r = client.post(f"{_URL}/items/{card['id']}/kb-assign", json={"assignee": "stranger"}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("not a team member", r.json()["detail"]["message"])

            # a new KB task with an assignee, in one `kb new`
            epic_card = self._card(client, self.epic["uid"])
            r = client.post(f"{_URL}/items", json={"kind": "task", "title": "Second", "parent_id": epic_card["id"],
                                                   "assignee": "mona"}, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(r.json()["assignee"], "mona")
            second_id = r.json()["id"]

            # history and week, from the KB's audit log
            r = client.post(f"{_URL}/items/{card['id']}/kb-transition", json={"to": "in_progress"}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            hist = client.get(f"{_URL}/items/{card['id']}/kb-history").json()["history"]
            self.assertEqual([(x["op"], x.get("field"), x.get("to_login", x.get("to"))) for x in hist],
                             [("new", None, None), ("assign", "assignee", "octocat"),
                              ("assign", "collaborators", ["mona"]), ("transition", "status", "in_progress")])
            wk = client.get(f"{_URL}/kb/week").json()
            people = {p["login"]: [x["id"] for x in p["in_progress"]] for p in wk["people"]}
            self.assertEqual(people, {"octocat": [self.task["id"]]})
            self.assertEqual(client.get(f"{_URL}/kb/week", params={"week": "2026-49"}).status_code, 409)

            # GitHub verification against the loopback stub
            r = client.post(f"{_URL}/team/members/M-0001/verify", json={"token": "wrong"}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("rejected the token", r.json()["detail"]["message"])
            r = client.post(f"{_URL}/team/members/M-0002/verify", json={"token": GOOD_TOKEN}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("different GitHub account", r.json()["detail"]["message"])
            r = client.post(f"{_URL}/team/members/M-0001/verify", json={"token": GOOD_TOKEN}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json(), {"member_id": "M-0001", "verified": True, "me": "M-0001"})
            ms = client.get(f"{_URL}/team/members").json()
            self.assertEqual(ms["me"], "M-0001")
            self.assertTrue(ms["members"][0]["verified"])
            self.assertEqual(oct(os.stat(home / "tenants" / "_default" / "global" / "team_identity.json").st_mode)[-3:], "600")
            # the console's next write is attributed to the proven member
            r = client.post(f"{_URL}/items/{card['id']}/kb-transition", json={"to": "blocked", "reason": "waiting"},
                            headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            last = json.loads((self.kb / "kb" / "audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual((last["op"], last.get("member")), ("transition", "M-0001"))

            # a redirect is never followed: the token would travel with it (urllib keeps Authorization)
            r = client.post(f"{_URL}/team/members/M-0002/verify", json={"token": REDIRECT_TOKEN}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("redirect", r.json()["detail"]["message"])
            self.assertNotIn("/elsewhere", _GitHubStub.seen)

            # the board's own item history records THAT the assignee changed, never the login (ADR-2337 D2)
            detail = client.get(f"{_URL}/items/{card['id']}").json()
            self.assertNotIn("octocat", json.dumps(detail["history"]).lower())

            # unverify: the console stops attributing its writes to that member at once
            r = client.post(f"{_URL}/team/members/M-0001/unverify", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIsNone(client.get(f"{_URL}/team/members").json()["me"])
            r = client.post(f"{_URL}/items/{card['id']}/kb-transition", json={"to": "in_progress"}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            last = json.loads((self.kb / "kb" / "audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(last["op"], "transition")
            self.assertNotIn("member", last)

            # erase: the login leaves the register, the card reads "former member"
            r = client.post(f"{_URL}/team/members/M-0001/erase", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self._card(client, self.task["uid"])["assignee"], "former member")
            self.assertIsNone(client.get(f"{_URL}/team/members").json()["me"])
            reg = (self.kb / "kb" / "_meta" / "members.yaml").read_text(encoding="utf-8")
            self.assertNotIn("octocat", reg.lower())
            self.assertEqual(client.post(f"{_URL}/team/members/M-0001/nonsense", headers=h).status_code, 409)
            # an id with a trailing newline (%0A) is not an id: refused before the engine, never half-applied
            self.assertEqual(client.post(f"{_URL}/team/members/M-0002%0A/deactivate", headers=h).status_code, 409)

            # the core chain: both events, ids and enums only; no login, name or token anywhere it writes
            events = _audit_events(home)
            kinds = [e.get("event_type") or e.get("event") for e in events]
            self.assertIn("task_item.kb_assign", kinds)
            self.assertIn("team.member_changed", kinds)
            chain = (home / "tenants" / "_default" / "global" / "forge" / "audit.jsonl").read_text(encoding="utf-8")
            for secret in ("octocat", "mona", "Octo", GOOD_TOKEN):
                self.assertNotIn(secret.lower(), chain.lower(), secret)
            for p in list(home.rglob("*")) + list(self.kb.rglob("*")):
                if p.is_file() and ".git" not in p.parts:
                    self.assertNotIn(GOOD_TOKEN, p.read_text(encoding="utf-8", errors="replace"), p)
            self.assertTrue(all(path == "/user" for path in _GitHubStub.seen))
            # ...and the erase did not write the login into the board history either
            detail = client.get(f"{_URL}/items/{card['id']}").json()
            self.assertNotIn("octocat", json.dumps(detail).lower())
            # a card BORN with an assignee (create with assignee): erasing that member leaves no login in its history
            self.assertEqual(client.post(f"{_URL}/team/members/M-0002/erase", headers=h).status_code, 200)
            detail = client.get(f"{_URL}/items/{second_id}").json()
            self.assertEqual(detail["item"]["assignee"], "former member")
            self.assertNotIn("mona", json.dumps(detail).lower())
            # the hash chain still verifies after member changes and the erase (ADR-2337: erase never rewrites it)
            from forge import security_events as se
            ok, problems = se.verify_chain(home / "tenants" / "_default" / "global" / "forge" / "audit.jsonl")
            self.assertTrue(ok, problems)

    def test_a_card_opens_with_its_full_description_from_the_kb_file(self):
        """The task board's detail view reads the item's whole Markdown body (initiative, epic and task) through
        ``GET /items/{id}/kb-body`` - ``kb export`` carries no body, so this is the only path that shows it."""
        with _sandbox(self.tmp) as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "ok")
            # a task made through the console without a description gets a full ticket, not a one-liner
            epic_card = self._card(client, self.epic["uid"])
            r = client.post(f"{_URL}/items", json={"kind": "task", "title": "Console made", "parent_id": epic_card["id"]},
                            headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            made = r.json()["id"]
            r = client.post(f"{_URL}/items", json={"kind": "initiative", "title": "Console initiative"}, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            made_ini = r.json()["id"]
            r = client.post(f"{_URL}/items", json={"kind": "epic", "title": "Console epic", "parent_id": made_ini}, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            made_epic = r.json()["id"]
            for card_id, must in ((made, ("## Summary", "## Definition of Done", "## Acceptance criteria", "## Open questions")),
                                  (made_epic, ("## Goal", "## Definition of Done", "## Acceptance criteria")),
                                  (made_ini, ("## Goal", "## Definition of Done", "## Success criteria")),
                                  (epic_card["id"], ("## Goal",)),               # made outside the console: its own body
                                  (self._card(client, self.ini["uid"])["id"], ("# I-01",))):
                r = client.get(f"{_URL}/items/{card_id}/kb-body")
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                for section in must:
                    self.assertIn(section, body["body"])
                self.assertFalse(body["body"].startswith("---"), "frontmatter must not be part of the shown description")
                self.assertTrue(body["path"].startswith("kb/") and not body["truncated"], body)
            self.assertEqual(client.get(f"{_URL}/items/does-not-exist/kb-body").status_code, 404)

    def test_a_non_loopback_api_override_is_refused(self):
        with _sandbox(self.tmp) as (client, csrf, _home, _):
            h = {"X-CSRF-Token": csrf}
            client.post(f"{_URL}/kb/sync", headers=h)
            client.post(f"{_URL}/team/members", json={"login": "octocat"}, headers=h)
            os.environ["CORVIN_GITHUB_API_BASE"] = "http://example.invalid"
            r = client.post(f"{_URL}/team/members/M-0001/verify", json={"token": GOOD_TOKEN}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("loopback", r.json()["detail"]["message"])
            self.assertEqual(_GitHubStub.seen, [])


    def test_an_engine_without_members_answers_with_a_sentence_and_keeps_board_values(self):
        """A knowledge base still on an engine before ADR-2337 (e.g. Knowledge Graph plugin 1.3.0): the team routes and
        a create with an assignee name the update instead of printing argparse output, and the projection leaves a
        card's assignee alone instead of clearing it."""
        import subprocess
        old = subprocess.run(["git", "-C", str(_KB_SRC.parent), "show", "9b7f4a6d^:scripts/kb.py"],
                             capture_output=True, text=True)
        if old.returncode != 0:
            self.skipTest("the pre-ADR-2337 engine is not in this Corvin-Knowledge checkout's history")
        (self.kb / "scripts" / "kb.py").write_text(old.stdout, encoding="utf-8")
        with _sandbox(self.tmp) as (client, csrf, _home, _):
            h = {"X-CSRF-Token": csrf}
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "ok")
            r = client.get(f"{_URL}/team/members")
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("update the Knowledge Graph plugin", r.json()["detail"]["message"])
            epic_card = self._card(client, self.epic["uid"])
            r = client.post(f"{_URL}/items", json={"kind": "task", "title": "x", "parent_id": epic_card["id"],
                                                   "assignee": "octocat"}, headers=h)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("update the Knowledge Graph plugin", r.json()["detail"]["message"])
            self.assertNotIn("usage:", r.text)
            # a value written on the card before (here: straight into the store) survives the next projection
            from core.task_tracking import store as _store
            card = self._card(client, self.task["uid"])
            with _store.connect("_default") as conn:
                conn.execute("UPDATE items SET assignee='bob' WHERE id=?", (card["id"],))
            client.post(f"{_URL}/kb/sync", headers=h)
            self.assertEqual(self._card(client, self.task["uid"])["assignee"], "bob")

    def test_upgrade_keeps_a_board_set_assignee_recoverable_and_identity_is_bound_to_the_repository(self):
        """ADR-2337 upgrade path: a card's assignee set on the board BEFORE the KB owned the field is replaced by the
        projection, but its old value stays readable in the card's history; and a proven identity belongs to the
        knowledge base it was proven against - re-pointing the board at another repository starts unproven."""
        from core.task_tracking import store as _store
        with _sandbox(self.tmp) as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "ok")
            card = self._card(client, self.task["uid"])
            with _store.connect("_default") as conn:   # what the create dialog / PATCH could write before ADR-2337
                conn.execute("UPDATE items SET assignee='alice' WHERE id=?", (card["id"],))
            client.post(f"{_URL}/kb/sync", headers=h)
            self.assertIsNone(self._card(client, self.task["uid"])["assignee"])
            deltas = [x.get("delta") for x in client.get(f"{_URL}/items/{card['id']}").json()["history"]]
            self.assertIn({"assignee": ["alice", None]}, deltas)

            client.post(f"{_URL}/team/members", json={"login": "octocat"}, headers=h)
            r = client.post(f"{_URL}/team/members/M-0001/verify", json={"token": GOOD_TOKEN}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(client.get(f"{_URL}/team/members").json()["me"], "M-0001")
            other = self.tmp / "other-kb"
            shutil.copytree(self.kb, other)                  # same ids, a different repository
            os.environ["CORVIN_KB_REPO"] = str(other)
            self.assertIsNone(client.get(f"{_URL}/team/members").json()["me"])
            os.environ["CORVIN_KB_REPO"] = str(self.kb)
            self.assertEqual(client.get(f"{_URL}/team/members").json()["me"], "M-0001")

            reg = self.kb / "kb" / "_meta" / "members.yaml"
            good = reg.read_text(encoding="utf-8")
            # an invalid register (a merge conflict) attributes nothing for a while - and the binding survives it
            reg.write_text("<<<<<<< HEAD\n" + good, encoding="utf-8")
            self.assertIsNone(client.get(f"{_URL}/team/members").json()["me"])
            reg.write_text(good, encoding="utf-8")
            self.assertEqual(client.get(f"{_URL}/team/members").json()["me"], "M-0001")
            # the same id now naming another login (a re-used register): not the proven person, the binding is dropped
            reg.write_text(good.replace("github_login: octocat", "github_login: someoneelse"), encoding="utf-8")
            self.assertIsNone(client.get(f"{_URL}/team/members").json()["me"])
            reg.write_text(good, encoding="utf-8")
            self.assertIsNone(client.get(f"{_URL}/team/members").json()["me"])   # dropped stays dropped: verify again

            # erase while the knowledge base is red: the stored last-good export is scrubbed, the card follows anyway
            r = client.post(f"{_URL}/items/{card['id']}/kb-assign", json={"assignee": "octocat"}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            bad = next((self.kb / "kb" / "tasks").glob(f"{self.task['id']}-*.md"))
            text = bad.read_text(encoding="utf-8")
            from test_kb_projection_e2e import _quiesce_projector
            _quiesce_projector()
            bad.write_text(text.replace("status: open", "status: bogus", 1), encoding="utf-8")
            _sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "red", cwd=self.kb)
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "blocked")
            # ...and the console restarts while the KB is red (a new process: empty in-memory state, review R3)
            sys.modules["corvin_console.kb_projection"]._state.clear()
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "blocked")
            self.assertEqual(client.post(f"{_URL}/team/members/M-0001/erase", headers=h).status_code, 200)
            self.assertEqual(self._card(client, self.task["uid"])["assignee"], "former member")
            state = (home / "tenants" / "_default" / "global" / "task_tracking" / "kb_projection.json").read_text(encoding="utf-8")
            self.assertNotIn("octocat", state.lower())

    def test_an_erase_made_outside_the_console_reaches_a_red_board(self):
        """Erased with the CLI (or by another install sharing the KB) while this board is red: the kept last-good
        export learns it from the register, and the card stops showing the login (review R4)."""
        from test_kb_projection_e2e import _quiesce_projector
        with _sandbox(self.tmp) as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            client.post(f"{_URL}/kb/sync", headers=h)
            client.post(f"{_URL}/team/members", json={"login": "octocat"}, headers=h)
            card = self._card(client, self.task["uid"])
            self.assertEqual(client.post(f"{_URL}/items/{card['id']}/kb-assign", json={"assignee": "octocat"},
                                         headers=h).status_code, 200)
            _quiesce_projector()
            bad = next((self.kb / "kb" / "tasks").glob(f"{self.task['id']}-*.md"))
            bad.write_text(bad.read_text(encoding="utf-8").replace("status: open", "status: bogus", 1), encoding="utf-8")
            _sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "red", cwd=self.kb)
            _kb(self.kb, "member", "erase", "M-0001")              # the CLI, not the console route
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "blocked")
            client.post(f"{_URL}/kb/sync", headers=h)                 # the next tick repairs the card from the kept export
            self.assertEqual(self._card(client, self.task["uid"])["assignee"], "former member")
            state = (home / "tenants" / "_default" / "global" / "task_tracking" / "kb_projection.json").read_text(encoding="utf-8")
            self.assertNotIn("octocat", state.lower())

    def test_an_unbound_board_keeps_no_login_and_gets_it_back_when_bound_again(self):
        """Once the knowledge base is no longer projected, nothing would rewrite a card's login - an erase made there
        later would leave it on the board. Such cards lose the value; a re-bound board projects it again (review R5)."""
        with _sandbox(self.tmp) as (client, csrf, _home, _):
            h = {"X-CSRF-Token": csrf}
            client.post(f"{_URL}/kb/sync", headers=h)
            client.post(f"{_URL}/team/members", json={"login": "octocat"}, headers=h)
            card = self._card(client, self.task["uid"])
            self.assertEqual(client.post(f"{_URL}/items/{card['id']}/kb-assign", json={"assignee": "octocat"},
                                         headers=h).status_code, 200)
            os.environ["CORVIN_KB_REPO"] = str(self.tmp / "not-a-kb")
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "off")
            # one "off" pass is not enough (a moment of a missing kb.py must not churn the cards)...
            self.assertEqual(self._card_by_id(client, card["id"])["assignee"], "octocat")
            # ...the second one in a row clears the KB-derived value
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "off")
            detail = client.get(f"{_URL}/items/{card['id']}").json()
            self.assertIsNone(detail["item"]["assignee"])
            self.assertNotIn("octocat", json.dumps(detail).lower())
            os.environ["CORVIN_KB_REPO"] = str(self.kb)
            self.assertEqual(client.post(f"{_URL}/kb/sync", headers=h).json()["state"], "ok")
            self.assertEqual(self._card(client, self.task["uid"])["assignee"], "octocat")

    def test_an_archived_card_and_a_board_value_from_before(self):
        """A card removed from the KB is archived WITHOUT its KB-derived login (no later erase could reach it); a value
        the board set before the KB owned the field is never cleared by the unprojected-board rule (review R6)."""
        from test_kb_projection_e2e import _quiesce_projector
        from core.task_tracking import store as _store
        with _sandbox(self.tmp) as (client, csrf, _home, _):
            h = {"X-CSRF-Token": csrf}
            client.post(f"{_URL}/kb/sync", headers=h)
            client.post(f"{_URL}/team/members", json={"login": "octocat"}, headers=h)
            card = self._card(client, self.task["uid"])
            client.post(f"{_URL}/items/{card['id']}/kb-assign", json={"assignee": "octocat"}, headers=h)
            _quiesce_projector()
            f = next((self.kb / "kb" / "tasks").glob(f"{self.task['id']}-*.md"))
            _sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "rm", "-q", str(f), cwd=self.kb)
            _sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "removed", cwd=self.kb)
            client.post(f"{_URL}/kb/sync", headers=h)
            gone = self._card_by_id(client, card["id"])
            self.assertEqual((gone["status"], gone["assignee"]), ("archived", None))
            # a task CANCELLED in the KB (archived on the board, still exported) and later deleted from it (review R7)
            t2 = _kb(self.kb, "new", "task", "--title", "Cancelled later deleted", "--epic", self.epic["id"])
            client.post(f"{_URL}/kb/sync", headers=h)
            c2 = self._card(client, t2["uid"])
            client.post(f"{_URL}/items/{c2['id']}/kb-assign", json={"assignee": "octocat"}, headers=h)
            r = client.post(f"{_URL}/items/{c2['id']}/kb-transition", json={"to": "archived", "reason": "not needed"}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self._card_by_id(client, c2["id"])["assignee"], "octocat")
            _quiesce_projector()
            f2 = next((self.kb / "kb" / "tasks").glob(f"{t2['id']}-*.md"))
            _sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "rm", "-q", str(f2), cwd=self.kb)
            _sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "removed cancelled", cwd=self.kb)
            client.post(f"{_URL}/kb/sync", headers=h)
            self.assertIsNone(self._card_by_id(client, c2["id"])["assignee"])
            # a board value from before ADR-2337 on another KB card survives two "off" passes
            epic = self._card(client, self.epic["uid"])
            with _store.connect("_default") as conn:
                conn.execute("UPDATE items SET assignee='alice' WHERE id=?", (epic["id"],))
            os.environ["CORVIN_KB_REPO"] = str(self.tmp / "not-a-kb")
            client.post(f"{_URL}/kb/sync", headers=h)
            client.post(f"{_URL}/kb/sync", headers=h)
            self.assertEqual(self._card_by_id(client, epic["id"])["assignee"], "alice")
            os.environ["CORVIN_KB_REPO"] = str(self.kb)

if __name__ == "__main__":
    unittest.main()

"""ADR-2343 (amended) - Corvin commits what IT writes into a project, also when the assistant writes it in a chat turn.

Real HTTP API, real sessions, real git, real knowledge-base engine, and ``chat_runtime.stream_turn`` against a REAL subprocess (the
fake claude CLI of the background-scope tests, ``CORVIN_CLAUDE_BIN``) that writes files into the attached project the way the real
assistant's Write tool does.

What must hold:
* the files a turn writes into the attached project are committed when the turn ends - once, with the chat's title in the message,
  and an audit record that carries a file COUNT, never a name;
* whatever the person had changed or staged before the turn stays exactly as it was, and is not part of that commit;
* a project the assistant may only READ gets no commit, and a chat that is not attached gets none either;
* adopting a plain folder commits the one file Corvin wrote into it (project.yaml) and nothing else.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_REPO = HERE.parents[1]
for _p in (HERE, _REPO / "core" / "console", _REPO / "core" / "console" / "tests", _REPO / "corvin_operator" / "bridges" / "shared",
           _REPO / "corvin_operator" / "bridges" / "shared" / "tests", _REPO / "corvin_operator" / "forge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bgscope_testkit as kit  # noqa: E402
import test_projects_api_e2e as api  # noqa: E402
from test_admin_route import _audit_events  # noqa: E402

_URL = "/v1/console/projects"


def _drain(agen):
    async def _collect():
        return [ev async for ev in agen]
    return asyncio.run(_collect())


@unittest.skipIf(sys.platform.startswith("win"), "POSIX process semantics in the harness")
class ProjectAutosaveTurnE2E(api.ProjectsApiE2E):

    def setUp(self):
        super().setUp()
        from corvin_console import projects_service as svc
        svc._AUTOSAVE_ACTIVE.clear()                          # module state: a failed test must not poison the next one
        self.addCleanup(svc._AUTOSAVE_ACTIVE.clear)

    def _attach_new_chat(self, c, pid):
        from corvin_console import chat_runtime
        sess = chat_runtime.create_session("_default", title="Autosave chat")
        r = c.own.post(f"{_URL}/{pid}/attach", json={"session_id": sess.sid}, headers={"X-CSRF-Token": c.own_csrf})
        self.assertEqual(r.status_code, 200, r.text)
        return sess

    def _turn(self, sess, writes, delete=()):
        """One real turn; the fake CLI writes *writes* ({abs path: text}) and removes *delete* right after it read the prompt."""
        import house_rules
        from corvin_console import chat_runtime
        env = {
            **kit.fake_env(self.tmp, "plain_no_children", speedup=40.0),
            "FAKE_CLAUDE_WRITE_FILES": json.dumps([{"path": str(p), "content": t} for p, t in writes.items()]
                                                  + [{"path": str(p), "delete": True} for p in delete]),
            "CORVIN_OS_ENGINE": "claude_code",
            # the console refuses to start a turn when Claude Code is not signed in; the fake CLI needs no login
            "ANTHROPIC_API_KEY": "placeholder-for-the-sign-in-probe",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(house_rules, "_house_rules_classifier", lambda *a, **k: ("", 1.0, "benign")):
            return _drain(chat_runtime.stream_turn(sess, "write the notes"))

    @staticmethod
    def _git(root: Path, *a: str) -> str:
        return api._git(root, *a).strip()

    def _project(self, c, access):
        _plan, r = self._create(c, "Autosave probe", assistant_access=access)
        self.assertEqual(r.status_code, 201, r.text)
        proj = r.json()["project"]
        root = Path(proj["path"])
        self.assertEqual(self._git(root, "status", "--porcelain"), "", "a new project starts clean")
        return proj["id"], root

    # ── the turn ────────────────────────────────────────────────

    def test_files_written_in_a_turn_are_committed_and_the_persons_own_changes_are_not(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            sess = self._attach_new_chat(c, pid)
            (root / "mine.txt").write_text("my own work, not committed by anyone else")        # dirty BEFORE the turn
            (root / "staged.txt").write_text("staged by the person")
            self._git(root, "add", "staged.txt")
            before = self._git(root, "rev-parse", "HEAD")
            events = self._turn(sess, {root / "docs" / "notes" / "idea.md": "# Idea\n", root / "src" / "new.py": "print('x')\n"})
            self.assertEqual(events[-1].get("type"), "done", events[-3:])
            head = self._git(root, "rev-parse", "HEAD")
            self.assertNotEqual(head, before, "the turn's files were not committed")
            self.assertEqual(self._git(root, "log", "-1", "--format=%s"), 'project: chat "Autosave chat"')
            committed = set(self._git(root, "show", "--name-only", "--format=", "HEAD").splitlines())
            self.assertEqual(committed, {"docs/notes/idea.md", "src/new.py"})
            status = self._git(root, "status", "--porcelain").splitlines()
            self.assertIn("?? mine.txt", status)
            self.assertIn("A  staged.txt", status, "the person's staged file must stay staged")
            self.assertEqual(len(status), 2, status)
            rec = [e for e in _audit_events(c.home) if e.get("event_type") == "project.autosaved"]
            outcomes = [(e.get("details") or e).get("outcome") for e in rec]
            self.assertEqual(outcomes, ["requested", "committed"], "audit-first: the request is on the chain before the commit")
            d = rec[-1].get("details") or rec[-1]
            self.assertEqual((d.get("files"), d.get("trigger")), (2, "chat"))
            self.assertNotIn("idea.md", json.dumps(rec), "the audit record must carry a count, not a file name")

    def test_a_read_only_project_gets_no_commit(self):
        with self._ctx() as c:
            pid, root = self._project(c, "read")
            sess = self._attach_new_chat(c, pid)
            before = self._git(root, "rev-parse", "HEAD")
            self._turn(sess, {root / "docs" / "x.md": "x\n"})
            self.assertEqual(self._git(root, "rev-parse", "HEAD"), before)
            self.assertIn("?? docs/x.md", self._git(root, "status", "--porcelain").splitlines())

    def test_a_chat_that_is_not_attached_commits_nothing(self):
        with self._ctx() as c:
            _pid, root = self._project(c, "write")
            from corvin_console import chat_runtime
            sess = chat_runtime.create_session("_default", title="Loose chat")
            before = self._git(root, "rev-parse", "HEAD")
            self._turn(sess, {root / "docs" / "y.md": "y\n"})
            self.assertEqual(self._git(root, "rev-parse", "HEAD"), before)

    def test_a_turn_that_writes_nothing_makes_no_commit(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            sess = self._attach_new_chat(c, pid)
            before = self._git(root, "rev-parse", "HEAD")
            self._turn(sess, {})
            self.assertEqual(self._git(root, "rev-parse", "HEAD"), before)

    def test_a_deletion_a_secret_and_a_rebase_in_progress_are_not_committed(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            sess = self._attach_new_chat(c, pid)
            before = self._git(root, "rev-parse", "HEAD")
            # the person removes a tracked file while the turn runs (here: the fake CLI does it in the turn's name)
            events = self._turn(sess, {root / "docs" / "ok.md": "fine\n",
                                       root / "secrets" / "id.pem": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"},
                                delete=[root / "README.md"])
            self.assertEqual(events[-1].get("type"), "done")
            self.assertNotEqual(self._git(root, "rev-parse", "HEAD"), before)
            committed = set(self._git(root, "show", "--name-only", "--format=", "HEAD").splitlines())
            self.assertEqual(committed, {"docs/ok.md"}, committed)
            status = self._git(root, "status", "--porcelain").splitlines()
            self.assertIn("D README.md", [ln.strip() for ln in status], "a deletion is left for Save, not committed as Corvin's")
            self.assertTrue(any("secrets/" in ln for ln in status), "a key stays out of the commit")
            # a rebase that starts while the turn runs: the commit step looks again and commits nothing
            from corvin_console import projects_service as svc
            real = svc._usable_repo
            calls = {"n": 0}

            def usable(r):
                calls["n"] += 1
                return real(r) if calls["n"] == 1 else False        # the snapshot sees a clean repository, the finish a busy one
            head = self._git(root, "rev-parse", "HEAD")
            with mock.patch.object(svc, "_usable_repo", usable):
                self._turn(sess, {root / "docs" / "during-rebase.md": "x\n"})
            self.assertEqual(self._git(root, "rev-parse", "HEAD"), head)

    def test_overlapping_turns_commit_once_when_the_last_one_ends(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            svc = c.svc
            snap1 = svc.autosave_begin("_default", pid, write_only=True)
            j1 = svc.autosave_join("_default", pid, snap1)
            (root / "docs" / "from-a.md").write_text("a\n")
            snap2 = svc.autosave_begin("_default", pid, write_only=True)      # the second turn starts after a's file exists
            j2 = svc.autosave_join("_default", pid, snap2)
            (root / "docs" / "from-b.md").write_text("b\n")
            head = self._git(root, "rev-parse", "HEAD")
            self.assertEqual(svc.autosave_finish("_default", pid, j1, 'chat "A"', "chat"), [], "the first to finish commits nothing")
            self.assertEqual(self._git(root, "rev-parse", "HEAD"), head)
            done = svc.autosave_finish("_default", pid, j2, 'chat "B"', "chat")
            self.assertEqual(sorted(done), ["docs/from-a.md", "docs/from-b.md"], "the last commits what both wrote")
            self.assertEqual(self._git(root, "log", "-1", "--format=%s"), 'project: chat "B"')

    def test_a_stale_entry_and_an_abandoned_turn_never_block_or_mis_commit(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            svc = c.svc
            key = ("_default", pid)
            # abandoned: a turn that joined but could not even start its commit releases its place
            j = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))
            svc.autosave_abandon("_default", pid, j)
            self.assertNotIn(key, svc._AUTOSAVE_ACTIVE)
            (root / "docs" / "after-abandon.md").write_text("x\n")
            j2 = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))
            (root / "docs" / "second.md").write_text("y\n")
            self.assertEqual(svc.autosave_finish("_default", pid, j2, 'chat "B"', "chat"), ["docs/second.md"],
                             "the new turn is the only one: it commits, and nothing is stuck")
            # stale: turn A ran past the limit, turn B replaced its entry; A's finish must neither decrement nor commit B's work
            a = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))
            for t in svc._AUTOSAVE_ACTIVE[key]["live"]:
                svc._AUTOSAVE_ACTIVE[key]["live"][t] -= svc._AUTOSAVE_STALE_S + 5     # A's token is older than the limit
            b = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))
            (root / "docs" / "b-half-written.md").write_text("b\n")
            head = self._git(root, "rev-parse", "HEAD")
            self.assertEqual(svc.autosave_finish("_default", pid, a, 'chat "A"', "chat"), [])
            self.assertEqual(self._git(root, "rev-parse", "HEAD"), head, "A's finish must not commit B's work mid-turn")
            self.assertEqual(len(svc._AUTOSAVE_ACTIVE[key]["live"]), 1, "B still holds its place")
            self.assertEqual(svc.autosave_finish("_default", pid, b, 'chat "B"', "chat"), ["docs/b-half-written.md"],
                             "what was already there when B began is not B's")

    def test_more_new_files_than_the_cap_are_left_for_save(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            sess = self._attach_new_chat(c, pid)
            before = self._git(root, "rev-parse", "HEAD")
            with mock.patch.object(c.svc, "_AUTOSAVE_MAX_FILES", 1):
                self._turn(sess, {root / "docs" / "one.md": "1\n", root / "docs" / "two.md": "2\n"})
            self.assertEqual(self._git(root, "rev-parse", "HEAD"), before)
            self.assertEqual(len([ln for ln in self._git(root, "status", "--porcelain").splitlines() if "docs/" in ln]), 2)

    def test_a_file_that_vanishes_or_cannot_be_read_does_not_stop_the_check(self):
        with self._ctx() as c:
            _pid, root = self._project(c, "write")
            from corvin_console import project_team
            (root / "docs" / "gone.md").write_text("x\n")
            (root / "docs" / "real.md").write_text("y\n")
            real_open = Path.open

            def flaky(p, *a, **k):
                if p.name == "gone.md":
                    raise FileNotFoundError(p)               # vanished between the listing and the read
                return real_open(p, *a, **k)
            with mock.patch.object(Path, "open", flaky):
                left = project_team._left_out(root, ["docs/gone.md", "docs/real.md"])
            self.assertEqual(left, [])

    def test_a_second_cancel_during_the_commit_still_closes_the_turn(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            sess = self._attach_new_chat(c, pid)
            from corvin_console import chat_runtime

            async def cancelled(_sess, _pending):
                raise asyncio.CancelledError()               # the second cancel, arriving while the commit is awaited

            async def run():
                import house_rules
                env = {**kit.fake_env(self.tmp, "plain_no_children", speedup=40.0), "CORVIN_OS_ENGINE": "claude_code",
                       "ANTHROPIC_API_KEY": "placeholder-for-the-sign-in-probe"}
                with mock.patch.dict(os.environ, env), mock.patch.object(house_rules, "_house_rules_classifier", lambda *a, **k: ("", 1.0, "benign")), \
                        mock.patch.object(chat_runtime, "_turn_commit_finish", cancelled):
                    try:
                        async for _ev in chat_runtime.stream_turn(sess, "hello"):
                            pass
                    except asyncio.CancelledError:
                        return "cancelled"
                    return "finished"
            self.assertEqual(asyncio.run(run()), "cancelled")
            self.assertFalse(sess._in_turn, "the close block must run even when the commit step is cancelled")
            self.assertEqual(sess.attachment_parts, "unset")

    def test_a_join_that_is_abandoned_twice_releases_once(self):
        with self._ctx() as c:
            pid, _root = self._project(c, "write")
            svc = c.svc
            a = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))
            b = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))
            svc.autosave_abandon("_default", pid, a)
            svc.autosave_abandon("_default", pid, a)         # the same turn released again: a no-op, never B's place
            self.assertEqual(len(svc._AUTOSAVE_ACTIVE[("_default", pid)]["live"]), 1, "B still holds its place")
            svc.autosave_abandon("_default", pid, b)
            self.assertNotIn(("_default", pid), svc._AUTOSAVE_ACTIVE)

    def test_a_hung_turn_loses_its_place_even_while_other_chats_keep_joining(self):
        with self._ctx() as c:
            pid, root = self._project(c, "write")
            svc = c.svc
            key = ("_default", pid)
            hung = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))
            for t in svc._AUTOSAVE_ACTIVE[key]["live"]:
                svc._AUTOSAVE_ACTIVE[key]["live"][t] -= svc._AUTOSAVE_STALE_S + 5       # it never reports back
            ok = svc.autosave_join("_default", pid, svc.autosave_begin("_default", pid, write_only=True))   # a later chat joins
            (root / "docs" / "later.md").write_text("x\n")
            self.assertEqual(svc.autosave_finish("_default", pid, ok, 'chat "later"', "chat"), ["docs/later.md"],
                             "the hung turn no longer holds the project's commits back")
            self.assertEqual(svc.autosave_finish("_default", pid, hung, 'chat "hung"', "chat"), [], "when it finally ends it commits nothing")

    # ── adopt ───────────────────────────────────────────────────

    def test_adopting_a_plain_folder_commits_project_yaml_and_nothing_else(self):
        with self._ctx() as c:
            folder = c.root / "existing-code"
            folder.mkdir()
            (folder / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            self._git(folder, "init", "-q", "-b", "main")
            self._git(folder, "add", "-A")
            self._git(folder, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "init")
            (folder / "wip.txt").write_text("work in progress of the person")
            r = c.own.post(f"{_URL}/adopt", json={"location": str(folder), "title": "Existing code"}, headers={"X-CSRF-Token": c.own_csrf})
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(self._git(folder, "log", "-1", "--format=%s"), "project: adopt this folder")
            self.assertEqual(set(self._git(folder, "show", "--name-only", "--format=", "HEAD").splitlines()), {"project.yaml"})
            self.assertEqual(self._git(folder, "status", "--porcelain").splitlines(), ["?? wip.txt"])

    def test_adopting_a_folder_that_is_not_a_git_repository_still_works(self):
        with self._ctx() as c:
            folder = c.root / "no-git"
            folder.mkdir()
            (folder / "a.txt").write_text("a")
            r = c.own.post(f"{_URL}/adopt", json={"location": str(folder)}, headers={"X-CSRF-Token": c.own_csrf})
            self.assertEqual(r.status_code, 201, r.text)
            self.assertTrue((folder / "project.yaml").is_file())


# unittest would otherwise run every inherited test of ProjectsApiE2E again under this class
for _name in [n for n in dir(api.ProjectsApiE2E) if n.startswith("test_")]:
    setattr(ProjectAutosaveTurnE2E, _name, None)

if __name__ == "__main__":
    unittest.main()

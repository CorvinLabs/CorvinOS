"""E2E: Daily Start review round 2 - through the real HTTP boundary, with REAL throwaway knowledge bases.

Same set-up as ``test_daily_start_kb_mirror_e2e.py`` (``kb_init.py`` of the Knowledge Graph plugin in a temp folder, a
sandboxed ``CORVIN_HOME``; the operator's Corvin-Knowledge is never a target). What must hold:

* R2-B3 - after ``kb_project`` changes, deleting or finishing an entry whose task lives in the EARLIER project changes that
  task there (when that project is still registered, on the task with the recorded uid); when the earlier project is gone
  the change is impossible for good ("detached") and the state says so instead of "still to be written";
* R2-B6 - creating a task is idempotent per entry: a ``kb new task`` that wrote the task and still failed (timeout), and a
  crash after the write but before the store was saved, both end with ONE task (found by the entry's key line in the task
  body); the host retries a create only for a vanished epic and only after looking for the key;
* R2-5 - a Daily Start plugin older than 1.2.0 (host protocol 1: ``kb_create`` -> id string, ``kb_done(id)``) gets no
  knowledge-base writes at all - its entries stay in the plugin with "update the plugin" - instead of a dict stored as a
  task id;
* R2-B10 - the starter examples are created in the person's time zone (``POST /examples {"tz": ...}``).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402
import test_daily_start_kb_mirror_e2e as _base  # noqa: E402
from test_daily_start_kb_mirror_e2e import _INDEX_ID, _P, _git_env, _project, _register  # noqa: E402


class DailyStartRound2ThroughHttp(_base.DailyStartKbMirrorThroughHttp):
    """Inherits the set-up (bound throwaway KB, plugin check) and helpers; runs its own tests only."""

    # the parent's tests run in their own file, not again here
    for _name in [n for n in dir(_base.DailyStartKbMirrorThroughHttp) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    # ── R2-B3 ───────────────────────────────────────────────────────────────
    def test_status_changes_reach_the_earlier_project_and_a_vanished_one_is_said_plainly(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            ds = _project(self.tmp / "p", "daily-start")
            other = _project(self.tmp / "p", "other")
            _register(home, [("daily-start", ds), ("other", other)])
            a = self._cmd(client, h, "Note: delete me later")["entries"][0]
            b = self._cmd(client, h, "Goal: finish me later")["entries"][0]
            self.assertEqual((a["kb"]["where"], b["kb"]["where"]), ("project:daily-start", "project:daily-start"))

            r = client.post("/v1/console/plugins/daily_start/settings", json={"settings": {"kb_project": "other"}}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            other_before = self.kb.tasks(other / "docs")
            self.assertEqual(client.delete(f"{_P}/entries/{a['id']}", headers=h).status_code, 200)
            r = client.patch(f"{_P}/entries/{b['id']}", json={"done": True}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            st = r.json()["state"]
            self.assertEqual(st["owed"], 0, st)                                  # not "1 entry still to be written"
            mine = self.kb.tasks(ds / "docs")
            self.assertEqual(mine[a["kb"]["ref"]][1], "cancelled", "the delete reached the earlier project")
            self.assertEqual(mine[b["kb"]["ref"]][1], "done", "the done reached the earlier project")
            self.assertEqual(self.kb.tasks(other / "docs"), other_before, "the current project is untouched")

            # an entry whose project is no longer registered: the change is impossible for good, and said so
            c = self._cmd(client, h, "Goal: written to other")["entries"][0]
            self.assertEqual(c["kb"]["where"], "project:other")
            _register(home, [("daily-start", ds)])
            client.post("/v1/console/plugins/daily_start/settings", json={"settings": {"kb_project": "daily-start"}}, headers=h)
            r = client.patch(f"{_P}/entries/{c['id']}", json={"done": True}, headers=h)
            kb = r.json()["entry"]["kb"]
            self.assertEqual(kb["done_state"], "detached", kb)
            self.assertIn("no longer", kb["error"])
            st = r.json()["state"]
            self.assertEqual(st["owed"], 0, st)
            self.assertEqual(st.get("status_detached"), 1, st)
            self.assertEqual(st.get("owed_new"), 0, st)
            # retrying does nothing and does not change the verdict
            st = client.post(f"{_P}/sync", headers=h).json()["state"]
            self.assertEqual((st["owed"], st.get("status_detached")), (0, 1), st)

    def test_a_status_change_waits_while_the_earlier_project_is_briefly_unusable(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            ds = _project(self.tmp / "p", "daily-start")
            other = _project(self.tmp / "p", "other")
            _register(home, [("daily-start", ds), ("other", other)])
            a = self._cmd(client, h, "Note: wait for me")["entries"][0]
            client.post("/v1/console/plugins/daily_start/settings", json={"settings": {"kb_project": "other"}}, headers=h)
            from corvin_console import kb_projection
            with mock.patch.object(kb_projection, "project_kbs", return_value=[]):
                st = client.delete(f"{_P}/entries/{a['id']}", headers=h).json()["state"]
            self.assertEqual(st["owed"], 1, st)
            self.assertEqual(st.get("owed_status"), 1, st)
            self.assertEqual(st.get("owed_status_where"), ["project:daily-start"], st)
            st = client.post(f"{_P}/sync", headers=h).json()["state"]
            self.assertEqual(st["owed"], 0, st)
            self.assertEqual(self.kb.tasks(ds / "docs")[a["kb"]["ref"]][1], "cancelled")

    # ── R2-B6 ───────────────────────────────────────────────────────────────
    def _new_task_calls(self, calls):
        return [c for c in calls if c[:2] == ("new", "task")]

    def test_a_create_that_wrote_and_then_failed_leaves_one_task(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            ds = _project(self.tmp / "p", "daily-start")
            _register(home, [("daily-start", ds)])
            from corvin_console import projects_service
            real = projects_service._project_kb_run
            calls = []

            def timeout_after_write(docs, *args, **kw):
                calls.append(args)
                rc, out = real(docs, *args, **kw)
                if args[:2] == ("new", "task") and len(self._new_task_calls(calls)) == 1:
                    return 1, {"error": "timed out after 120 s"}         # the task WAS written
                return rc, out
            with mock.patch.object(projects_service, "_project_kb_run", side_effect=timeout_after_write):
                e = self._cmd(client, h, "Note: written once")["entries"][0]
                for _ in range(2):
                    client.post(f"{_P}/sync", headers=h)
            tasks = self.kb.tasks(ds / "docs")
            self.assertEqual([t for t in tasks.values() if t[0] == "Written once"].__len__(), 1, tasks)
            self.assertEqual(len(self._new_task_calls(calls)), 1, "no second 'kb new task' for the same entry")
            st = client.get(f"{_P}/state").json()
            (got,) = st["entries"]
            self.assertEqual(got["kb"]["state"], "ok", got)
            self.assertIn(got["kb"]["ref"], tasks)
            self.assertTrue(got["kb"]["uid"])

    def test_a_task_written_before_a_crash_is_taken_over_not_written_again(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            e = self._cmd(client, h, "Note: survived a crash")["entries"][0]     # no project yet: kept in the plugin
            self.assertEqual(e["kb"]["state"], "unavailable")
            ds = _project(self.tmp / "p", "daily-start")
            docs = ds / "docs"
            # the earlier run wrote the task (same key line in the body) and crashed before the store was saved
            ini = self.kb.ok(docs, "new", "initiative", "--title=Daily Start")["id"]
            ep = self.kb.ok(docs, "new", "epic", "--title=Notes", f"--initiative={ini}")["id"]
            # a decoy that only MENTIONS the id in its title is not the entry's task (written first: the lower id)
            decoy = self.kb.ok(docs, "new", "task", f"--title=About {e['id']}", f"--epic={ep}", "--dod=x")
            body = f"Daily Start entry (note).\n\n- kind: note\n- daily start id: {e['id']}\n"
            pre = self.kb.ok(docs, "new", "task", "--title=survived a crash", f"--epic={ep}", "--dod=x", f"--body={body}")
            self.assertLess(decoy["id"], pre["id"])
            _register(home, [("daily-start", ds)])
            st = client.post(f"{_P}/sync", headers=h).json()["state"]
            (got,) = st["entries"]
            self.assertEqual(got["kb"]["ref"], pre["id"], got)
            self.assertEqual(sum(1 for t in self.kb.tasks(docs).values() if t[0] == "survived a crash"), 1)

    def test_the_host_retries_a_create_only_for_a_vanished_epic(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            ds = _project(self.tmp / "p", "daily-start")
            _register(home, [("daily-start", ds)])
            from corvin_console import projects_service
            real = projects_service._project_kb_run
            calls = []

            def fail_without_write(docs, *args, **kw):
                calls.append(args)
                if args[:2] == ("new", "task") and len(self._new_task_calls(calls)) == 1:
                    return 1, {"error": "engine crashed"}                  # nothing written
                return real(docs, *args, **kw)
            with mock.patch.object(projects_service, "_project_kb_run", side_effect=fail_without_write):
                e = self._cmd(client, h, "Note: no blind retry")["entries"][0]
            self.assertEqual(e["kb"]["state"], "failed", e)
            self.assertEqual(len(self._new_task_calls(calls)), 1, "an ordinary failure is not retried inside the host")
            st = client.post(f"{_P}/sync", headers=h).json()["state"]
            self.assertEqual(st["entries"][0]["kb"]["state"], "ok")

            # the epic vanished behind the cache: the host looks for the key first, then retries once with a fresh epic
            docs = ds / "docs"
            first = st["entries"][0]
            epic = self.kb.tasks(docs)[first["kb"]["ref"]][2]
            for p in (docs / "kb" / "epics").glob(f"{epic}-*.md"):
                p.unlink()
            for p in (docs / "kb" / "tasks").glob("*.md"):
                p.unlink()
            subprocess.run(["git", "-C", str(docs), "add", "-A"], env=_git_env(), check=True)
            subprocess.run(["git", "-C", str(docs), "commit", "-qm", "epic gone"], env=_git_env(), check=True)
            e2 = self._cmd(client, h, "Note: fresh epic")["entries"][0]
            self.assertEqual(e2["kb"]["state"], "ok", e2)
            self.assertEqual(sum(1 for t in self.kb.tasks(docs).values() if t[0] == "Fresh epic"), 1)

    # ── R2-5 ────────────────────────────────────────────────────────────────
    def _old_plugin(self) -> Path:
        """A Daily Start 1.1.0 stand-in: host protocol 1 exactly as 1.1.0 used it - ``kb["ref"] = host.kb_create(e)``,
        ``host.kb_cancel(ref, reason)``, ``host.kb_done(ref)``, no ``HOST_API``, no ``locks``. Parser/textsafe/video are the
        current ones (unchanged contract)."""
        from corvin_console.routes import marketplace_resolve
        new = marketplace_resolve.resolve_builtin_dir(_INDEX_ID)
        old = self.tmp / "daily_start_110"
        shutil.copytree(new, old)
        (old / "src" / "daily_start_core" / "service.py").write_text(textwrap.dedent('''
            import secrets
            from dataclasses import dataclass
            from datetime import datetime, timezone
            from . import parse as ps
            from .store import Store
            from .textsafe import clean_command
            EPIC_TITLES = {"goal": "Daily goals", "shopping": "Shopping list", "reminder": "Reminders", "note": "Notes"}

            class HostUnavailable(RuntimeError):
                pass

            @dataclass
            class CommandResult:
                entries: list
                reply: str
                understood: bool
                repeated: bool

            def kb_body(entry):
                return "Daily Start entry.\\n"

            class DailyStart:
                def __init__(self, store_path, host=None, now=None):
                    self.store = Store(store_path)
                    self.host = host

                def state(self):
                    data = self.store.load()
                    live = [e for e in data["entries"] if not e.get("deleted")]
                    kb = {}
                    for e in live:
                        s = (e.get("kb") or {}).get("state", "pending")
                        kb[s] = kb.get(s, 0) + 1
                    return {"entries": live, "examples_seeded": False, "examples": 0, "talk_sid": None, "video": None,
                            "kb": kb, "owed": 0}

                def command(self, text, tz=None, source="panel", request_id=None, lang="en"):
                    now = datetime.now(timezone.utc).astimezone(tz)
                    res = ps.parse_command(text, now)
                    with self.store.lock:
                        data = self.store.load()
                        new = [{"id": "e_" + secrets.token_hex(6), "kind": p.kind, "title": p.title, "due": None,
                                "done": False, "deleted": False, "kb": {"state": "pending", "ref": None, "error": None},
                                "talk": {"state": "ok"}} for p in res.entries]
                        data["entries"].extend(new)
                        self.store.save(data)
                    self.sync()
                    got = [e for e in self.store.load()["entries"] if e["id"] in {n["id"] for n in new}]
                    return CommandResult(got, "ok", res.understood, False)

                def delete(self, entry_id):
                    with self.store.lock:
                        data = self.store.load()
                        for e in data["entries"]:
                            if e["id"] == entry_id:
                                e["deleted"] = True
                        self.store.save(data)
                    self.sync()
                    return True

                def set_done(self, entry_id, done):
                    with self.store.lock:
                        data = self.store.load()
                        e = next(x for x in data["entries"] if x["id"] == entry_id)
                        e["done"] = done
                        if done and e["kb"].get("ref"):
                            e["kb"]["done_state"] = "pending"
                        self.store.save(data)
                    self.sync()
                    return e

                def sync(self, intro=False):
                    with self.store.lock:
                        data = self.store.load()
                        for e in data["entries"]:
                            kb = e["kb"]
                            try:
                                if e.get("deleted") and kb.get("ref"):
                                    self.host.kb_cancel(kb["ref"], "Removed in Daily Start")
                                    kb["state"] = "cancelled"
                                elif not e.get("deleted") and kb.get("state") in ("pending", "failed", "unavailable") \\
                                        and not kb.get("ref"):
                                    kb["ref"] = self.host.kb_create(e)
                                    kb["state"], kb["error"] = "ok", None
                                if not e.get("deleted") and kb.get("done_state") == "pending" and kb.get("ref"):
                                    self.host.kb_done(kb["ref"])
                                    kb["done_state"] = "done"
                            except HostUnavailable as exc:
                                kb["state"], kb["error"] = "unavailable", str(exc)[:200]
                            except Exception as exc:
                                kb["state"], kb["error"] = "failed", f"{type(exc).__name__}: {exc}"[:200]
                        self.store.save(data)
                    return {"kb_written": 0}

                def seed_examples(self):
                    return {"created": 0}
            '''), encoding="utf-8")
        return old

    def test_an_older_plugin_gets_no_knowledge_base_writes_and_says_update(self):
        old = self._old_plugin()
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            ds = _project(self.tmp / "p", "daily-start")
            _register(home, [("daily-start", ds)])
            from corvin_console.routes import daily_start_api
            with mock.patch.object(daily_start_api, "plugin_dir", return_value=old):
                r = client.post(f"{_P}/command", json={"text": "Note: from an old plugin", "tz": "Europe/Berlin"}, headers=h)
                self.assertEqual(r.status_code, 201, r.text)
                (e,) = r.json()["entries"]
                self.assertIsNone(e["kb"]["ref"], e)                          # never a dict stored as the task id
                self.assertEqual(e["kb"]["state"], "unavailable", e)
                self.assertIn("update the plugin", e["kb"]["error"])
                st = r.json()["state"]
                self.assertIsNone(st["kb_target"])
                self.assertIn("update the plugin", st["kb_unavailable"])
                self.assertEqual(self.kb.tasks(ds / "docs"), {}, "an old plugin writes nothing into the project KB")
                self.assertEqual(client.delete(f"{_P}/entries/{e['id']}", headers=h).status_code, 200)
                self.assertEqual(client.post(f"{_P}/examples", json={"tz": "Europe/Berlin"}, headers=h).status_code, 201)
            self.assertEqual(self.kb.tasks(ds / "docs"), {})

    # ── R2-B10 ──────────────────────────────────────────────────────────────
    def test_examples_are_made_in_the_browsers_time_zone(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            r = client.post(f"{_P}/examples", json={"tz": "Pacific/Auckland"}, headers=h)
            self.assertEqual(r.status_code, 201, r.text)
            rem = next(e for e in r.json()["state"]["entries"] if e["kind"] == "reminder")
            self.assertRegex(rem["due"], r"T15:00\+13:00$", rem)
            # a zone the host cannot resolve is "no zone" since round 5 (R5-3): seeded floating, named back
            r = client.post(f"{_P}/examples", json={"tz": "Mars/Olympus"}, headers=h)
            self.assertEqual((r.status_code, r.json()["zone_unknown"]), (201, "Mars/Olympus"), r.text)
            # the panel of an older console sends no body: still accepted (host zone)
            self.assertEqual(client.post(f"{_P}/examples", headers=h).status_code, 201)


if __name__ == "__main__":
    unittest.main()

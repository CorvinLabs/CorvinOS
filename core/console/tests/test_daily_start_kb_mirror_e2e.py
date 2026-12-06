"""E2E: Daily Start's knowledge-base and chat mirrors through the real HTTP boundary, with REAL knowledge bases.

``test_daily_start_api_e2e.py`` runs without any knowledge base, so every mirror there is "unavailable" and the host's
knowledge-base code never runs. Here the knowledge bases are real, throwaway ones made by the Knowledge Graph plugin's own
``kb_init.py`` (Corvin-Marketplace ``plugins/buildin/knowledge_management/corvin_knowledge/src``) in a temp folder:

* a BOUND knowledge base with the engine (``CORVIN_KB_REPO``) - the tenant's own KB, whose engine runs project KBs;
* project folders whose ``docs/`` is a knowledge base without an engine, registered in the sandboxed project registry.

The operator's Corvin-Knowledge is never a target: ``CORVIN_KB_REPO`` names the throwaway KB and ``CORVIN_HOME`` is a temp
folder. What must hold (review round 1 of the Daily Start plugin):

* B5 - without the project ``daily-start`` an entry is NOT written into the tenant's own knowledge base; it stays in the
  plugin (``unavailable``) and the state says how to get the project;
* B7 - once the project exists, ``POST /sync`` writes what was kept;
* B4 - the initiative "Daily Start" is matched exactly (not "Daily Start planning"), and an epic only under it;
* B1 - after the target project changes, a delete or done never touches a task with the same id in the other knowledge
  base; it is carried out in the knowledge base the task lives in (R2-B3, ``test_daily_start_round2_e2e.py``); a task the
  knowledge base no longer has is never "done";
* B10 - parallel first entries make ONE chat "Daily Start";
* C3 - a host without a time-zone database refuses an IANA name it cannot resolve (422) instead of using another zone;
* B6 - a Tagesstart store with another schema is not carried over; an interrupted carry-over is completed; carried-over
  tasks record where they live.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402

_INDEX_ID = "plugin:buildin-knowledge_management-daily_start"
_KG_INDEX_ID = "plugin:buildin-knowledge_management-corvin_knowledge"
_P = "/v1/console/daily-start"


def _kg_src() -> Path | None:
    from corvin_console.routes import marketplace_resolve

    try:
        return marketplace_resolve.resolve_builtin_dir(_KG_INDEX_ID) / "src"
    except Exception:  # noqa: BLE001
        return None


def _git_env() -> dict:
    env = dict(os.environ)
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.invalid")
    return env


def _kb_init(target: Path, *, engine: bool) -> None:
    src = _kg_src()
    args = [sys.executable, str(src / "kb_init.py"), "--target", str(target)] + ([] if engine else ["--no-engine"])
    r = subprocess.run(args, capture_output=True, text=True, env=_git_env(), timeout=120)
    if r.returncode != 0:
        raise AssertionError(f"kb_init failed: {r.stdout}\n{r.stderr}")


class Kb:
    """The engine of the bound knowledge base, run against any knowledge base (exactly as the console does)."""

    def __init__(self, bound: Path) -> None:
        self.engine = bound / "scripts" / "kb.py"

    def __call__(self, repo: Path, *args: str):
        r = subprocess.run([sys.executable, str(self.engine), "--repo", str(repo), *args], capture_output=True,
                           text=True, env=_git_env(), timeout=120)
        out = (r.stdout or r.stderr).strip()
        try:
            return r.returncode, json.loads(out)
        except ValueError:
            return r.returncode, out

    def ok(self, repo: Path, *args: str):
        rc, out = self(repo, *args)
        assert rc == 0, (args, out)
        return out

    def tasks(self, repo: Path) -> dict:
        """{id: (title, status, parent)} of every task in ``repo``."""
        out = {}
        for p in sorted((repo / "kb" / "tasks").glob("*.md")) if (repo / "kb" / "tasks").is_dir() else []:
            rc, shown = self(repo, "show", p.stem.split("-", 2)[0] + "-" + p.stem.split("-", 2)[1])
            if rc == 0 and isinstance(shown, dict):
                out[shown["id"]] = (shown["title"], shown["status"], shown.get("parent"))
        return out


def _project(root: Path, pid: str) -> Path:
    proj = root / pid
    (proj / "docs").mkdir(parents=True)
    (proj / "project.yaml").write_text(f"schema: 1\nid: {pid}\ntenant: _default\nfeatures:\n  kb: true\n", encoding="utf-8")
    _kb_init(proj / "docs", engine=False)
    return proj


def _register(home: Path, projects: list) -> None:
    reg = home / "tenants" / "_default" / "projects" / "registry.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"schema": 1, "projects": [
        {"id": pid, "path": str(p), "template": "test@1", "added_at": "2026-12-06T00:00:00Z"} for pid, p in projects]}),
        encoding="utf-8")


class DailyStartKbMirrorThroughHttp(unittest.TestCase):
    def setUp(self):
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir(_INDEX_ID)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Daily Start plugin source not reachable (buildin tier): {exc}")
        if _kg_src() is None or not (_kg_src() / "kb_init.py").is_file():
            self.skipTest("Knowledge Graph plugin source (kb_init.py) not reachable")
        self.tmp = Path(tempfile.mkdtemp(prefix="daily-start-kb-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bound = self.tmp / "bound"
        _kb_init(self.bound, engine=True)
        self.kb = Kb(self.bound)
        saved = os.environ.get("CORVIN_KB_REPO")
        os.environ["CORVIN_KB_REPO"] = str(self.bound)
        self.addCleanup(lambda: os.environ.pop("CORVIN_KB_REPO", None) if saved is None
                        else os.environ.__setitem__("CORVIN_KB_REPO", saved))
        from corvin_console.routes import daily_start_api

        daily_start_api._kb_cache.clear()

    def _enable(self, client, csrf):
        from corvin_console.routes import marketplace_install as mi, marketplace_resolve as mr

        plugin_dir, manifest = mr.load_manifest(_INDEX_ID)
        mi._lifecycle("_default").install(mr.record_from_manifest(manifest, plugin_dir=plugin_dir),
                                          installed_by="test:daily_start")
        r = client.post("/v1/console/plugins/daily_start/enable", json={}, headers={"X-CSRF-Token": csrf})
        self.assertIn(r.status_code, (200, 204), r.text)

    def _cmd(self, client, h, text, **extra):
        r = client.post(f"{_P}/command", json={"text": text, "tz": "Europe/Berlin", **extra}, headers=h)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_without_the_project_nothing_reaches_the_tenant_kb_and_it_is_written_once_the_project_exists(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            before = self.kb.tasks(self.bound)
            res = self._cmd(client, h, "Remind me tomorrow at nine about the dentist")
            (e,) = res["entries"]
            self.assertEqual(e["kb"]["state"], "unavailable", e)
            self.assertIsNone(res["state"]["kb_target"])
            self.assertIn("no Daily Start project", res["state"]["kb_unavailable"])
            self.assertEqual(res["state"]["kb_project"], "daily-start")
            self.assertEqual(self.kb.tasks(self.bound), before, "B5: the tenant's own KB must not receive the entry")
            self.assertFalse((self.bound / "kb" / "initiatives").is_dir() and list((self.bound / "kb" / "initiatives").glob("*.md")))

            # B4 decoys in the project KB: a fuzzy initiative name and a same-named epic under another initiative
            proj = _project(self.tmp / "p", "daily-start")
            docs = proj / "docs"
            self.kb.ok(docs, "new", "initiative", "--title=Daily Start planning")
            other = self.kb.ok(docs, "new", "initiative", "--title=Other work")["id"]
            decoy_epic = self.kb.ok(docs, "new", "epic", "--title=Reminders", f"--initiative={other}")["id"]
            _register(home, [("daily-start", proj)])

            r = client.post(f"{_P}/sync", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            st = r.json()["state"]
            self.assertEqual(st["kb_target"], "project:daily-start")
            (e,) = st["entries"]
            self.assertEqual(e["kb"]["state"], "ok", e)                     # B7: kept, then written
            self.assertEqual(e["kb"]["where"], "project:daily-start")
            self.assertTrue(e["kb"]["uid"])
            self.assertEqual(st["owed"], 0)
            title, status, parent = self.kb.tasks(docs)[e["kb"]["ref"]]
            self.assertEqual(title, "The dentist")
            self.assertNotEqual(parent, decoy_epic, "B4: an epic of another initiative is never used")
            epic = self.kb.ok(docs, "show", parent)
            ini = self.kb.ok(docs, "show", epic["parent"])
            self.assertEqual(ini["title"], "Daily Start", "B4: the initiative is matched exactly")
            self.assertEqual(self.kb.tasks(self.bound), before)

    def test_the_initiative_and_epics_are_matched_exactly(self):
        """B4 on its own: a registered project whose KB holds a fuzzy-named initiative and a same-named epic elsewhere."""
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            proj = _project(self.tmp / "p", "daily-start")
            docs = proj / "docs"
            self.kb.ok(docs, "new", "initiative", "--title=Daily Start planning")
            other = self.kb.ok(docs, "new", "initiative", "--title=Other work")["id"]
            decoy = self.kb.ok(docs, "new", "epic", "--title=Notes", f"--initiative={other}")["id"]
            _register(home, [("daily-start", proj)])
            e = self._cmd(client, h, "Note: exact match")["entries"][0]
            self.assertEqual(e["kb"]["state"], "ok", e)
            parent = self.kb.tasks(docs)[e["kb"]["ref"]][2]
            self.assertNotEqual(parent, decoy)
            ini = self.kb.ok(docs, "show", self.kb.ok(docs, "show", parent)["parent"])
            self.assertEqual(ini["title"], "Daily Start")

    def test_a_changed_target_never_touches_a_task_of_another_kb(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            ds = _project(self.tmp / "p", "daily-start")
            other = _project(self.tmp / "p", "other")
            # the other project's KB has its own T-0001.. with the same ids Daily Start's tasks get
            i = self.kb.ok(other / "docs", "new", "initiative", "--title=Other")["id"]
            ep = self.kb.ok(other / "docs", "new", "epic", "--title=Other epic", f"--initiative={i}")["id"]
            for n in range(3):
                self.kb.ok(other / "docs", "new", "task", f"--title=Foreign {n}", f"--epic={ep}", "--dod=x")
            _register(home, [("daily-start", ds), ("other", other)])

            a = self._cmd(client, h, "Note: to be deleted")["entries"][0]
            b = self._cmd(client, h, "Goal: to be done")["entries"][0]
            self.assertEqual((a["kb"]["state"], b["kb"]["state"]), ("ok", "ok"))
            foreign_before = self.kb.tasks(other / "docs")
            self.assertIn(a["kb"]["ref"], foreign_before, "the same id exists in the other KB - the trap")

            r = client.post("/v1/console/plugins/daily_start/settings", json={"settings": {"kb_project": "other"}}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            r = client.delete(f"{_P}/entries/{a['id']}", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            r = client.patch(f"{_P}/entries/{b['id']}", json={"done": True}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self.kb.tasks(other / "docs"), foreign_before, "B1: the other KB's tasks are untouched")
            # R2-B3: both are carried out right away where the tasks LIVE (daily-start, still registered), on the right tasks
            st = client.get(f"{_P}/state").json()
            self.assertEqual(st["owed"], 0, st)
            mine = self.kb.tasks(ds / "docs")
            self.assertEqual(mine[a["kb"]["ref"]][1], "cancelled")
            self.assertEqual(mine[b["kb"]["ref"]][1], "done")
            # and switching back changes nothing more anywhere
            client.post("/v1/console/plugins/daily_start/settings", json={"settings": {"kb_project": "daily-start"}}, headers=h)
            r = client.post(f"{_P}/sync", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["state"]["owed"], 0, r.json()["state"])
            self.assertEqual(self.kb.tasks(ds / "docs"), mine)
            self.assertEqual(self.kb.tasks(other / "docs"), foreign_before)

    def test_a_task_the_kb_no_longer_has_is_never_reported_done(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            ds = _project(self.tmp / "p", "daily-start")
            _register(home, [("daily-start", ds)])
            e = self._cmd(client, h, "Goal: vanishing")["entries"][0]
            docs = ds / "docs"
            path = next((docs / "kb" / "tasks").glob(f"{e['kb']['ref']}-*.md"))
            path.unlink()
            subprocess.run(["git", "-C", str(docs), "commit", "-qam", "gone"], env=_git_env(), check=True)
            r = client.patch(f"{_P}/entries/{e['id']}", json={"done": True}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            kb = r.json()["entry"]["kb"]
            self.assertEqual(kb["done_state"], "detached", kb)
            self.assertIn("no longer in", kb["error"])

    def test_parallel_first_entries_make_one_chat(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            from corvin_console import chat_runtime

            real = chat_runtime.create_session

            def slow_create(*a, **kw):
                import time
                time.sleep(0.3)
                return real(*a, **kw)
            codes = []
            with mock.patch.object(chat_runtime, "create_session", slow_create):
                ts = [threading.Thread(target=lambda n=n: codes.append(client.post(
                    f"{_P}/command", json={"text": f"Note: parallel {n}", "tz": "Europe/Berlin"}, headers=h).status_code))
                    for n in range(3)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(30)
            self.assertEqual(codes, [201, 201, 201])
            chats = [s for s in chat_runtime.list_sessions("_default") if s.title == "Daily Start"]
            self.assertEqual(len(chats), 1, [s.sid for s in chats])
            st = client.get(f"{_P}/state").json()
            self.assertEqual(st["talk_sid"], chats[0].sid)
            self.assertTrue(all(e["talk"]["state"] == "ok" for e in st["entries"]), st["entries"])

    def test_a_lost_chat_turn_is_owed_not_ok(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            from corvin_console import chat_runtime

            with mock.patch.object(chat_runtime, "_append_turn", side_effect=OSError("disk full")):
                e = self._cmd(client, h, "Note: lost turn")["entries"][0]
            self.assertEqual(e["talk"]["state"], "pending", e)
            r = client.post(f"{_P}/sync", headers=h)
            (e,) = r.json()["state"]["entries"]
            self.assertEqual(e["talk"]["state"], "ok", e)

    def test_without_a_time_zone_database_an_iana_name_is_refused_not_replaced(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            from corvin_console.routes import daily_start_api
            from zoneinfo import ZoneInfoNotFoundError

            def no_db(name):
                raise ZoneInfoNotFoundError(name)
            with mock.patch.object(daily_start_api, "ZoneInfo", side_effect=no_db), \
                    mock.patch("zoneinfo.available_timezones", return_value=set()):
                r = client.post(f"{_P}/command", json={"text": "Remind me tomorrow at nine about the dentist",
                                                       "tz": "Europe/Berlin"}, headers=h)
                self.assertEqual(r.status_code, 422, r.text)
                self.assertIn("tzdata", r.text)
                self.assertEqual(client.get(f"{_P}/state").json()["entries"], [])
                r = client.post(f"{_P}/command", json={"text": "Remind me tomorrow at nine about the dentist",
                                                       "tz": "+01:00"}, headers=h)
                self.assertEqual(r.status_code, 201, r.text)
                self.assertTrue(r.json()["entries"][0]["due"].endswith("T09:00+01:00"), r.json()["entries"][0])
                r = client.post(f"{_P}/command", json={"text": "Note: x", "tz": "Mars/Olympus"}, headers=h)
                self.assertEqual(r.status_code, 422, r.text)

    def test_berlin_reminders_keep_their_local_hour_across_daylight_saving(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            self._enable(client, csrf)
            res = self._cmd(client, h, "Remind me tomorrow at nine about the dentist")
            self.assertRegex(res["entries"][0]["due"], r"T09:00\+0[12]:00$")

    def _legacy(self, home_th: Path, schema=1, refs=True) -> Path:
        old = home_th / "plugins" / "data" / "tagesstart" / "store.json"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(json.dumps({"schema": schema, "entries": [
            {"id": "e_old1", "kind": "note", "title": "Old note", "done": False, "example": False,
             "kb": {"state": "ok", "ref": "T-0001", "error": None} if refs else {"state": "pending"},
             "talk": {"state": "ok"}}], "meta": {"examples_seeded": True, "requests": {}}}), encoding="utf-8")
        return old

    def test_a_store_with_another_schema_is_not_carried_over(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            from core.paths.tenant import tenant_home

            th = tenant_home("_default")
            self._legacy(th, schema=2)
            self._enable(client, csrf)
            st = client.get(f"{_P}/state").json()
            self.assertEqual(st["entries"], [])
            new_dir = th / "plugins" / "data" / "daily_start"
            self.assertFalse(list(new_dir.glob("store.json.corrupt-*")), "nothing copied, so nothing set aside")
            self.assertFalse((new_dir / "migrated-from-tagesstart.json").exists())

    def test_carried_over_tasks_record_their_kb_and_an_interrupted_carry_over_is_completed(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            from core.paths.tenant import tenant_home

            th = tenant_home("_default")
            self._legacy(th)
            self._enable(client, csrf)
            st = client.get(f"{_P}/state").json()
            (e,) = st["entries"]
            self.assertEqual(e["kb"]["where"], "tenant")
            # the tenant KB is not Daily Start's any more: deleting the entry leaves that task alone, the entry goes
            h = {"X-CSRF-Token": csrf}
            r = client.delete(f"{_P}/entries/{e['id']}", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["state"]["entries"], [])
            self.assertEqual(r.json()["state"]["owed"], 0)

            # an interrupted carry-over: the store was written, the final mark was not
            d = th / "plugins" / "data" / "daily_start"
            mark = d / "migrated-from-tagesstart.json"
            m = json.loads(mark.read_text(encoding="utf-8"))
            m["done"] = False
            mark.write_text(json.dumps(m), encoding="utf-8")
            client.get(f"{_P}/state")
            self.assertTrue(json.loads(mark.read_text(encoding="utf-8"))["done"])

    def test_an_older_carry_over_without_recorded_kb_uses_the_mark_even_when_unfinished(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            from core.paths.tenant import tenant_home
            from corvin_console.routes import daily_start_api

            th = tenant_home("_default")
            d = th / "plugins" / "data" / "daily_start"
            d.mkdir(parents=True)
            (d / "store.json").write_text(json.dumps({"schema": 1, "entries": [
                {"id": "e_m1", "kind": "note", "title": "Migrated", "done": False, "deleted": False,
                 "kb": {"state": "ok", "ref": "T-0001", "error": None}, "talk": {"state": "ok"}}],
                "meta": {"examples_seeded": True, "requests": {}}}), encoding="utf-8")
            (d / "migrated-from-tagesstart.json").write_text(json.dumps(
                {"from": "tagesstart", "entries": 1, "done": False, "kb_project": ""}), encoding="utf-8")
            self.assertEqual(daily_start_api._legacy_where("_default"), "tenant")
            self.assertEqual(daily_start_api._kb_project("_default"), "daily-start")


if __name__ == "__main__":
    unittest.main()

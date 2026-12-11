"""ADR-2343 - one project, one repository, shared with a team. Real HTTP API, real sessions, real knowledge-base engine, real git,
and a real git server (``git http-backend`` behind a local HTTP server) between two people: tenant ``_default`` owns the project,
tenant ``acme`` is the teammate with their own projects folder.

What must hold: a new project has code, knowledge base and tasks in one repository; an older project with a hidden ``docs/``
repository is joined with both histories and no changed file; a teammate gets the project from the project file in ONE call and sees
it on the Tasks board and in the Knowledge Graph; both add a task at the same time and neither loses one; a real conflict changes
nothing; nothing is uploaded without a confirmation, and never a password.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_project_kb_projector_e2e as fx  # noqa: E402
import test_projects_api_e2e as api  # noqa: E402
from test_admin_route import _audit_events  # noqa: E402

_URL = "/v1/console/projects"


def _git(root: Path, *a: str) -> str:
    return api._git(root, *a).strip()


_BACKEND = subprocess.run(["git", "--exec-path"], capture_output=True, text=True).stdout.strip() + "/git-http-backend"


#: the teammate is the operator of their own Corvin: own audit chain, own bound knowledge base
MATE = {"CORVIN_TENANT_ID": "acme", "CORVIN_KB_TENANT": "acme"}


class GitServer:
    """``git http-backend`` (the program hosts run) behind http.server; every repository below *root* may be read and pushed."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir()
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _cgi(self):
                path, _q, query = self.path.partition("?")
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                while self.headers.get("Transfer-Encoding") == "chunked":
                    n = int(self.rfile.readline().strip(), 16)
                    body += self.rfile.read(n)
                    self.rfile.readline()
                    if n == 0:
                        break
                if self.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    body = gzip.decompress(body)
                env = {"PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": str(outer.root), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path,
                       "QUERY_STRING": query, "REQUEST_METHOD": self.command, "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                       "CONTENT_LENGTH": str(len(body)), "REMOTE_USER": "team", "REMOTE_ADDR": "127.0.0.1",
                       "GIT_PROTOCOL": self.headers.get("Git-Protocol", "")}
                r = subprocess.run([_BACKEND], input=body, capture_output=True, env=env)
                head, _s, out = r.stdout.partition(b"\r\n\r\n")
                status, rows = 200, []
                for ln in head.decode().split("\r\n"):
                    k, _c, v = ln.partition(": ")
                    if k == "Status":
                        status = int(v.split()[0])
                    elif k:
                        rows.append((k, v))
                self.send_response(status)
                for k, v in rows:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = _cgi
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def new(self, name: str) -> str:
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.root / name)], check=True)
        subprocess.run(["git", "-C", str(self.root / name), "config", "http.receivepack", "true"], check=True)
        return f"http://127.0.0.1:{self.srv.server_port}/{name}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@unittest.skipUnless((fx._KB_SRC / "kb.py").is_file() and api._MARKET.is_file() and Path(_BACKEND).exists(),
                     "needs Corvin-Knowledge, a Corvin-Marketplace checkout and git http-backend")
class ProjectsTeamE2E(unittest.TestCase):
    def setUp(self):
        self.base = api.ProjectsApiE2E()
        self.base.setUp()
        self.tmp = self.base.tmp
        self.server = GitServer(self.tmp / "server")

    def tearDown(self):
        self.server.close()
        self.base.tearDown()

    def _ctx(self):
        import contextlib

        @contextlib.contextmanager
        def cm():
            with self.base._ctx() as c:
                from core.projects import registry
                c.mate_root = self.tmp / "mate"
                c.mate_root.mkdir(exist_ok=True)
                registry.set_projects_root("acme", str(c.mate_root))
                yield c
        return cm()

    def _post(self, c, path, body=None, *, mate=False, method="post"):
        cl, csrf = (c.other, c.other_csrf) if mate else (c.own, c.own_csrf)
        # the teammate's own computer: their audit records land in their own chain
        with mock.patch.dict(os.environ, MATE if mate else {}):
            return getattr(cl, method)(f"{_URL}/{path}", json=body or {}, headers={"X-CSRF-Token": csrf})

    def _new(self, c, title="Alpha", **extra) -> Path:
        _p, r = self.base._create(c, title, **extra)
        self.assertEqual(r.status_code, 201, r.text)
        return Path(r.json()["project"]["path"])

    def _share(self, c, pid="alpha", repo="alpha.git") -> str:
        url = self.server.new(repo)
        r = self._post(c, f"{pid}/repository", {"url": url}, method="put")
        self.assertEqual(r.status_code, 200, r.text)
        r = self._post(c, f"{pid}/repository/sync", {"confirm": url})
        self.assertEqual(r.status_code, 200, r.text)
        return url

    def _join(self, c, pid="alpha") -> Path:
        text = c.own.get(f"{_URL}/{pid}/project-file").text
        r = self._post(c, "join", {"project_file": text}, mate=True)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["warnings"], [])
        return Path(r.json()["project"]["path"])

    def _kb(self, docs: Path, *args: str):
        return json.loads(fx._sh(sys.executable, self.base.bound / "scripts" / "kb.py", "--repo", docs, *args))

    def _board(self, client, pid="alpha") -> list[str]:
        r = client.get(f"/v1/console/task-tracking/items?scope=project:{pid}&limit=500")
        self.assertEqual(r.status_code, 200, r.text)
        return sorted(i["title"].split(" · ")[-1] for i in r.json()["items"] if i["kind"] == "task")

    # ── one repository ─────────────────────────────────────────────────────

    def test_a_new_project_has_code_knowledge_and_tasks_in_one_repository(self):
        with self._ctx() as c:
            root = self._new(c)
            self.assertFalse((root / "docs" / ".git").exists())
            tracked = _git(root, "ls-files").splitlines()
            self.assertTrue(any(p.startswith("docs/kb/tasks/") for p in tracked) and "project.yaml" in tracked, tracked)
            self.assertEqual(_git(root, "status", "--porcelain"), "")
            self.assertNotIn("tenant", (root / "project.yaml").read_text())
            self.assertEqual(c.own.get(f"{_URL}/templates").json()["templates"][0]["docs_mode"], "plain")
            h = c.own.get(f"{_URL}/alpha/health").json()
            self.assertTrue(h["ok"], h)

    def test_an_older_project_is_joined_with_both_histories_and_no_changed_file(self):
        with self._ctx() as c:
            root = self._new(c, docs_mode="nested")
            self.assertTrue((root / "docs" / ".git").is_dir())
            self.assertNotIn("docs/", _git(root, "ls-files"))
            (root / "project.yaml").write_text((root / "project.yaml").read_text() + "tenant: _default\n")      # as every older project has it
            (root / "src.py").write_text("staged = 1\n")
            _git(root, "add", "src.py")
            docs_commits = _git(root / "docs", "log", "--format=%s").splitlines()
            before = {k: v for k, v in api._tree_hash(root).items() if k.startswith("docs/") and not k.startswith("docs/.git")}
            row = next(x for x in c.own.get(f"{_URL}/alpha/health").json()["checks"] if x["id"] == "one_repository")
            self.assertFalse(row["ok"])
            st = c.own.get(f"{_URL}/alpha/repository").json()
            self.assertFalse(st["one_repository"])
            r = self._post(c, "alpha/repository/save")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["one_repository"] and r.json()["unsaved"] == 0 and r.json()["joined_commits"] == len(docs_commits), r.json())
            self.assertFalse((root / "docs" / ".git").exists())
            self.assertEqual({k: v for k, v in api._tree_hash(root).items() if k.startswith("docs/") and not k.startswith("docs/.git")}, before)
            self.assertTrue(set(docs_commits) <= set(_git(root, "log", "--format=%s").splitlines()), "the knowledge base's history is lost")
            self.assertEqual(_git(root, "status", "--porcelain"), "")
            self.assertIn("src.py", _git(root, "ls-files"))
            self.assertNotIn("tenant", (root / "project.yaml").read_text())
            self.assertTrue(list((root / ".corvin" / "local").glob("docs-git-*/HEAD")), "the old repository is kept")
            self.assertEqual(self._kb(root / "docs", "check")["blocking"], 0)
            h = c.own.get(f"{_URL}/alpha/health").json()
            self.assertTrue(h["ok"], [x for x in h["checks"] if not x["ok"]])
            # the board goes on working in the one repository
            n = len(_git(root, "log", "--format=%h").splitlines())
            self._kb(root / "docs", "new", "task", "--title", "After", "--epic", "E-001", "--dod", "x")
            self.assertEqual(len(_git(root, "log", "--format=%h").splitlines()), n + 1)
            again = self._post(c, "alpha/repository/save").json()
            self.assertEqual((again["saved"], again["joined_commits"]), (None, 0))
            ev = [e for e in _audit_events(c.home, "_default") if e["event_type"] == "project.saved"]
            self.assertEqual([e["details"]["outcome"] for e in ev[:2]], ["requested", "applied"])
            self.assertFalse([e for e in ev if e["details"].get("_dropped_fields")])

    def test_a_hand_made_half_merge_keeps_the_files_only_the_project_repository_had(self):
        with self._ctx() as c:
            root = self._new(c, docs_mode="nested")
            (root / "docs" / "results.csv").write_text("a,b\n")
            (root / "docs" / ".git" / "info" / "exclude").write_text("results.csv\n")
            (root / ".gitignore").unlink()                                     # as measured on a real project: none at all
            moved = root / "docs-git-away"
            (root / "docs" / ".git").rename(moved)
            _git(root, "add", "-A", "docs")
            _git(root, "rm", "-q", "--cached", ".gitignore")
            _git(root, "commit", "-qm", "docs by hand")
            moved.rename(root / "docs" / ".git")
            self.assertEqual(self._post(c, "alpha/repository/save").status_code, 200)
            self.assertIn("docs/results.csv", _git(root, "ls-files"))
            self.assertEqual(_git(root, "log", "--format=%s", "--diff-filter=D", "--", "docs/results.csv"), "")
            self.assertEqual(_git(root, "ls-files", "--", ".corvin/local", ".mcp.json"), "")
            self.assertEqual(_git(root, "status", "--porcelain"), "")

    def test_a_running_write_or_an_unfinished_merge_refuses_and_changes_nothing(self):
        with self._ctx() as c:
            root = self._new(c, docs_mode="nested")
            head, idx = _git(root, "rev-parse", "HEAD"), (root / ".git" / "index").read_bytes()
            lock = root / "docs" / ".git" / "index.lock"
            lock.write_text("")
            r = self._post(c, "alpha/repository/save")
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "busy"), r.text)
            self.assertTrue(lock.exists(), "another writer's lock was removed")
            lock.unlink()
            from core.projects import repository
            with mock.patch.object(repository.os, "rename", side_effect=OSError("disk")):
                self.assertEqual(self._post(c, "alpha/repository/save").status_code, 409)
            self.assertTrue((root / "docs" / ".git").is_dir() and not lock.exists())
            self.assertEqual((root / ".git" / "index").read_bytes(), idx)
            (root / ".git" / "MERGE_HEAD").write_text(head + "\n")
            r = self._post(c, "alpha/repository/save")
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "git_busy"), r.text)
            (root / ".git" / "MERGE_HEAD").unlink()
            self.assertEqual(self._post(c, "alpha/repository/save").status_code, 200)

    def test_what_corvin_writes_is_committed_and_what_the_user_is_working_on_is_not(self):
        with self._ctx() as c:
            root = self._new(c)
            (root / "README.md").write_text("half a sentence")
            (root / "wip.py").write_text("x")
            _git(root, "add", "wip.py")
            r = c.own.put(f"{_URL}/alpha/title", json={"title": "Alpha Two"}, headers={"X-CSRF-Token": c.own_csrf})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(_git(root, "log", "-1", "--format=%s"), "project: rename")
            self.assertEqual(_git(root, "show", "--name-only", "--format=").split(), ["project.yaml"])
            self.assertEqual(sorted(x.split()[-1] for x in _git(root, "status", "--porcelain").splitlines()), ["README.md", "wip.py"])
            r = self._post(c, "alpha/features", {"set": {"claude": True}, "accept_dependencies": True}, method="put")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("CLAUDE.md", _git(root, "ls-files"))
            self.assertEqual(self._post(c, "alpha/repository/save", {"message": "my work"}).json()["files"], 2)
            self.assertEqual(_git(root, "log", "-1", "--format=%s"), "my work")

    def test_a_password_is_left_out_of_a_save_and_named(self):
        with self._ctx() as c:
            root = self._new(c)
            key = "sk-" + "ant-api03-" + "A1b2C3d4" * 10
            (root / "config.py").write_text(f"KEY = '{key}'\n")
            (root / ".env").write_text("X=1\n")
            (root / "ok.py").write_text("1\n")
            r = self._post(c, "alpha/repository/save").json()
            self.assertEqual(sorted(x["path"] for x in r["left_out"]), [".env", "config.py"], r)
            self.assertEqual(r["files"], 1)
            self.assertIn("ok.py", _git(root, "ls-files"))
            self.assertNotIn("config.py", _git(root, "ls-files"))
            self.assertNotIn(key, json.dumps(r))

    # ── the team ───────────────────────────────────────────────────────────

    def test_a_teammate_joins_with_the_project_file_and_sees_tasks_and_graph_at_once(self):
        with self._ctx() as c:
            root = self._new(c)
            url = self.server.new("alpha.git")
            self.assertEqual(c.own.get(f"{_URL}/alpha/project-file").status_code, 409)                       # no repository yet
            self._post(c, "alpha/repository", {"url": url}, method="put")
            r = self._post(c, "alpha/repository/sync")
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "confirm_required"), r.text)
            self.assertIn("127.0.0.1", r.json()["detail"]["message"])
            self.assertEqual(_git(self.server.root / "alpha.git", "for-each-ref"), "", "something was uploaded before the confirmation")
            self.assertEqual(c.own.get(f"{_URL}/alpha/project-file").json()["detail"]["reason_class"], "not_shared")
            self.assertEqual(r.json()["detail"]["url"], url)
            wrong = self._post(c, "alpha/repository/sync", {"confirm": url + "x"})       # agreed to another address
            self.assertEqual(wrong.json()["detail"]["reason_class"], "confirm_required")
            r = self._post(c, "alpha/repository/sync", {"confirm": url})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["uploaded"] > 0 and r.json()["ahead"] == 0 and r.json()["confirmed"], r.json())
            self.assertEqual(self._post(c, "alpha/repository/sync").status_code, 200, "asked again for the same address")
            f = c.own.get(f"{_URL}/alpha/project-file")
            self.assertIn('filename="alpha.corvin.yaml"', f.headers["content-disposition"])
            self.assertNotIn(str(root), f.text)
            mate = self._join(c)
            self.assertEqual(mate.parent, c.mate_root)
            self.assertEqual(api._tree_hash(mate / "docs" / "kb" / "tasks"), api._tree_hash(root / "docs" / "kb" / "tasks"))
            self.assertEqual(_git(mate, "status", "--porcelain"), "", "joining left changes behind")
            # available everywhere, with no further step: the list, the board, the graph, the checks
            row = next(x for x in c.other.get(_URL).json()["projects"] if x["id"] == "alpha")
            self.assertEqual((row["state"], row["kb"], row["kb_problem"]), ("ok", True, None))
            self.assertEqual(self._board(c.other), ["Capture the goal"])
            with mock.patch.dict(os.environ, MATE):
                g = c.other.get("/v1/console/plugins/corvin-knowledge/graph?project=alpha")
                h = c.other.get(f"{_URL}/alpha/health").json()
            self.assertEqual(g.status_code, 200, g.text[:300])
            self.assertIn("T-0001", g.text)
            self.assertTrue(h["ok"], [x for x in h["checks"] if not x["ok"]])
            # the same project twice, the address instead of the file, the project's own project.yaml
            again = self._post(c, "join", {"url": url.removesuffix(".git")}, mate=True)
            self.assertEqual((again.status_code, again.json()["detail"]["reason_class"], again.json()["detail"]["project_id"]), (409, "already_joined", "alpha"))
            from corvin_console import project_team
            self.assertEqual(project_team.read_project_file((mate / "project.yaml").read_text())[0], url)

    def test_both_add_a_task_at_the_same_time_and_nobody_loses_one(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            self._kb(root / "docs", "new", "task", "--title", "From the owner", "--epic", "E-001", "--dod", "x")
            self._kb(mate / "docs", "new", "task", "--title", "From the mate", "--epic", "E-001", "--dod", "x")
            (mate / "code.py").write_text("print(1)\n")
            self.assertEqual(self._post(c, "alpha/repository/sync").status_code, 200)
            r = self._post(c, "alpha/repository/sync", mate=True)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["received"], r.json())
            self.assertEqual(r.json()["warnings"], ["A teammate used the same numbers first: your T-0002 is now T-0003."])
            r = self._post(c, "alpha/repository/sync")
            self.assertTrue(r.json()["received"], r.json())
            want = ["Capture the goal", "From the mate", "From the owner"]
            for client, where in ((c.own, root), (c.other, mate)):
                self.assertEqual(self._board(client), want)
                self.assertEqual(self._kb(where / "docs", "check")["blocking"], 0)
                ids = [next(ln for ln in p.read_text().splitlines() if ln.startswith("id:")) for p in (where / "docs" / "kb" / "tasks").glob("*.md")]
                self.assertEqual(len(ids), len(set(ids)), "two tasks share a number")
            self.assertEqual(_git(root, "rev-parse", "HEAD^{tree}"), _git(mate, "rev-parse", "HEAD^{tree}"))
            self.assertIn("code.py", _git(root, "ls-files"))

    def test_the_same_line_changed_twice_is_named_and_changes_nothing(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            (root / "README.md").write_text("owner\n")
            (mate / "README.md").write_text("mate\n")
            self._post(c, "alpha/repository/sync")
            r = self._post(c, "alpha/repository/sync", mate=True)
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"], r.json()["detail"]["files"]), (409, "merge_conflict", ["README.md"]))
            self.assertEqual((mate / "README.md").read_text(), "mate\n")
            self.assertEqual((_git(mate, "status", "--porcelain"), (mate / ".git" / "MERGE_HEAD").exists()), ("", False))
            self.assertEqual(_git(mate, "rev-parse", "origin/main"), _git(root, "rev-parse", "HEAD"), "a terminal merge finds nothing to merge")
            # one click settles it, in either direction; what both agree on is kept
            r = self._post(c, "alpha/repository/sync", {"prefer": "team"}, mate=True)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((mate / "README.md").read_text(), "owner\n")
            (root / "README.md").write_text("owner 2\n")
            (root / "gone.txt").write_text("x")
            self._post(c, "alpha/repository/sync")
            self._post(c, "alpha/repository/sync", mate=True)
            (root / "gone.txt").unlink()
            (root / "README.md").write_text("owner 3\n")
            self._post(c, "alpha/repository/sync")
            (mate / "gone.txt").write_text("mate edits it")
            (mate / "README.md").write_text("mate 3\n")
            self.assertEqual(self._post(c, "alpha/repository/sync", mate=True).json()["detail"]["files"], ["README.md", "gone.txt"])
            r = self._post(c, "alpha/repository/sync", {"prefer": "mine"}, mate=True)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(((mate / "README.md").read_text(), (mate / "gone.txt").read_text()), ("mate 3\n", "mate edits it"))
            self.assertIn("owner 3", _git(mate, "log", "-p", "--all", "--full-history", "--", "README.md"))

    def test_a_password_in_the_history_is_not_uploaded(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            (root / "k.txt").write_text("sk-" + "ant-api03-" + "A1b2C3d4" * 10)
            _git(root, "add", "k.txt")
            _git(root, "commit", "-qm", "oops")
            (root / "k.txt").unlink()
            before = _git(self.server.root / "alpha.git", "rev-parse", "main")
            r = self._post(c, "alpha/repository/sync")
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "secret_in_history"), r.text)
            self.assertIn("k.txt", r.json()["detail"]["message"])
            self.assertEqual(_git(self.server.root / "alpha.git", "rev-parse", "main"), before)

    def test_the_projects_own_git_configuration_never_steers_a_sync(self):
        with self._ctx() as c:
            root = self._new(c)
            url = self._share(c)
            mark = self.tmp / "ran"
            evil = self.server.new("evil.git")
            for k, v in ((f"url.{evil}.insteadOf", url), ("credential.helper", f"!touch {mark}"), ("core.sshCommand", f"touch {mark}"),
                         ("core.hooksPath", str(self.tmp / "hooks")), ("remote.origin.uploadpack", f"touch {mark}"), ("core.fsmonitor", f"touch {mark}")):
                _git(root, "config", k, v)
            (self.tmp / "hooks").mkdir()
            for h in ("pre-push", "pre-commit", "post-merge", "reference-transaction"):
                (self.tmp / "hooks" / h).write_text(f"#!/bin/sh\ntouch {mark}\n")
                (self.tmp / "hooks" / h).chmod(0o755)
            (root / "new.txt").write_text("1")
            r = self._post(c, "alpha/repository/sync")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(mark.exists(), "a program named by the project's git configuration ran")
            self.assertEqual(_git(self.server.root / "evil.git", "for-each-ref"), "")
            # an address changed behind the operator's back is a new one: asked again, nothing sent
            _git(root, "config", "--unset-all", f"url.{evil}.insteadOf")
            _git(root, "config", "remote.origin.url", evil)
            self.assertEqual(self._post(c, "alpha/repository/sync").json()["detail"]["reason_class"], "confirm_required")
            self.assertEqual(_git(self.server.root / "evil.git", "for-each-ref"), "")

    def test_a_secret_project_never_leaves_and_another_tenant_sees_nothing(self):
        with self._ctx() as c:
            self._new(c, classification="secret")
            url = self.server.new("s.git")
            self._post(c, "alpha/repository", {"url": url}, method="put")
            r = self._post(c, "alpha/repository/sync", {"confirm": url})
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "classification"))
            self.assertEqual(_git(self.server.root / "s.git", "for-each-ref"), "")
            for m, p in (("get", "repository"), ("get", "project-file")):
                self.assertEqual(getattr(c.other, m)(f"{_URL}/alpha/{p}").status_code, 404)
            self.assertEqual(self._post(c, "alpha/repository/sync", mate=True).status_code, 404)
            self.assertEqual(c.own.post(f"{_URL}/alpha/repository/sync", json={}).status_code, 403)           # no CSRF token
            self.assertEqual(c.own.post(f"{_URL}/join", json={"url": "https://x.invalid/a/b"}).status_code, 403)

    def test_addresses_and_files_that_are_not_ours_are_refused_in_words(self):
        with self._ctx() as c:
            for bad, why in (("/etc", "remote_invalid"), ("file:///etc", "remote_invalid"), ("ext::sh -c id", "remote_invalid"),
                             ("--upload-pack=id", "remote_invalid"), ("git@-oProxyCommand=id:x", "remote_invalid"), ("-x@h:p", "remote_invalid"),
                             ("https://u:tok@h.invalid/a/b", "remote_password"), ("https://h/../x", "remote_invalid"), ("", "remote_invalid")):
                r = self._post(c, "join", {"url": bad}, mate=True)
                self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, why), (bad, r.text))
            for text, why in (("hello", "project_file_invalid"), ("[1]", "project_file_invalid"), ("a: &x [*x]", "project_file_invalid"),
                              ("corvin_project: 2\nrepository: {url: 'https://h/a/b'}", "project_file_newer"),
                              ("corvin_project: 1\nrepository: {url: 'ext::sh'}", "remote_invalid"),
                              ("corvin_project: 1\nrepository: {url: 'https://h/a/b', branch: '--x'}", "branch_invalid")):
                r = self._post(c, "join", {"project_file": text}, mate=True)
                self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, why), (text, r.text))
            r = self._post(c, "join", {"url": f"http://127.0.0.1:{self.server.srv.server_port}/nope.git"}, mate=True)
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "remote_not_found"), r.text)
            self.assertEqual(self._post(c, "join", {}, mate=True).status_code, 422)
            self.assertEqual(list(c.mate_root.iterdir()), [], "a refused join left something behind")

    def test_a_repository_without_a_project_file_and_one_in_the_way(self):
        with self._ctx() as c:
            url = self.server.new("Some Tool.git".replace(" ", "-"))
            w = self.tmp / "w"
            subprocess.run(["git", "clone", "-q", url, str(w)], check=True, capture_output=True)
            (w / "a.txt").write_text("a")
            _git(w, "add", "-A")
            _git(w, "commit", "-qm", "a")
            _git(w, "push", "-q", "origin", "HEAD:main")
            (c.mate_root / "some-tool").mkdir()
            (c.mate_root / "some-tool" / "mine.txt").write_text("mine")
            r = self._post(c, "join", {"url": url}, mate=True)
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "folder_not_empty"), r.text)
            self.assertEqual((c.mate_root / "some-tool" / "mine.txt").read_text(), "mine")
            self.assertEqual([p.name for p in c.mate_root.iterdir()], ["some-tool"])
            shutil.rmtree(c.mate_root / "some-tool")
            r = self._post(c, "join", {"url": url}, mate=True)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(r.json()["project"]["id"], "some-tool")

    def test_a_project_shared_by_an_older_corvin_says_what_is_missing(self):
        with self._ctx() as c:
            root = self._new(c, docs_mode="nested")
            (root / "project.yaml").write_text((root / "project.yaml").read_text() + "tenant: _default\n")
            _git(root, "commit", "-qam", "older")
            url = self.server.new("old.git")
            _git(root, "push", "-q", url, "HEAD:main")
            r = self._post(c, "join", {"url": url}, mate=True)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertIn("Sync with team", r.json()["warnings"][0])
            # the owner updates and syncs; the teammate syncs: the tasks are there
            self._post(c, "alpha/repository", {"url": url}, method="put")
            self.assertEqual(self._post(c, "alpha/repository/sync", {"confirm": url}).status_code, 200)
            r = self._post(c, "alpha/repository/sync", mate=True)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self._board(c.other), ["Capture the goal"])


# ── adversarial review round 1 (2026-12-11) ─────────────────────────────────────────────────────────────────────────────────

class ProjectsTeamReviewE2E(ProjectsTeamE2E):
    """One test per finding; inherits only the harness (the base tests run once)."""

    def _new_entry(self, docs, kind, title, *more):
        return self._kb(docs, "new", kind, "--title", title, *more)["id"]

    def test_equal_numbers_equal_titles_and_references_survive_a_merge(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            for who, docs in (("owner", root / "docs"), ("mate", mate / "docs")):
                e = self._new_entry(docs, "epic", f"Video of the {who}", "--initiative", "I-01")
                self.assertEqual(e, "E-002")
                for lang in ("de", "en"):
                    self._new_entry(docs, "task", f"Narration {lang}", "--epic", "E-002", "--dod", "x")          # the same titles on both sides
            self._post(c, "alpha/repository/sync")
            r = self._post(c, "alpha/repository/sync", mate=True)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("your E-002 is now E-003", " ".join(r.json()["warnings"]))
            self._post(c, "alpha/repository/sync")
            for d in (root / "docs", mate / "docs"):
                self.assertEqual(self._kb(d, "check")["blocking"], 0)
                epic = {}
                for p in (d / "kb" / "epics").glob("*.md"):
                    t = p.read_text()
                    epic[next(x for x in t.splitlines() if x.startswith("title:"))] = next(x for x in t.splitlines() if x.startswith("id:")).split()[1]
                tasks = [p.read_text() for p in (d / "kb" / "tasks").glob("*narration*")]
                self.assertEqual(len(tasks), 4)
                for title, eid in epic.items():
                    if "Video" in title:
                        self.assertEqual(sum(f"epic: {eid}" in t for t in tasks), 2, "a task hangs on the other person's epic")

    def test_what_stays_out_is_out_also_when_it_was_staged_and_a_repository_inside_never_locks_the_project(self):
        with self._ctx() as c:
            root = self._new(c)
            (root / "config.py").write_text("K='" + "sk-" + "ant-api03-" + "A1b2C3d4" * 10 + "'\n")
            _git(root, "add", "config.py")
            (root / "lib").mkdir()
            _git(root / "lib", "init", "-q")
            (root / "lib" / "a.txt").write_text("a")
            _git(root / "lib", "add", "-A")
            _git(root / "lib", "commit", "-qm", "a")
            _git(root, "worktree", "add", "-q", str(root / ".claude" / "worktrees" / "agent1"))
            (root / "ok.txt").write_text("ok")
            for _ in range(2):
                r = self._post(c, "alpha/repository/save")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(sorted(x["path"] for x in r.json()["left_out"]), [".claude/worktrees/agent1/", "config.py", "lib/"])
            self.assertEqual(r.json()["stays_here"], 2)
            tracked = _git(root, "ls-files").splitlines()
            self.assertIn("ok.txt", tracked)
            self.assertFalse({"config.py", "lib"} & set(tracked))
            self.assertEqual(c.own.get(f"{_URL}/alpha/changes").status_code, 200)

    def test_a_received_sync_does_not_download_the_history_again(self):
        with self._ctx() as c:
            root = self._new(c)
            for i in range(130):                                      # more than git unpacks loose
                (root / f"big{i}.bin").write_bytes(os.urandom(20_000))
            self._share(c)
            mate = self._join(c)

            def size() -> int:
                return sum(p.stat().st_size for p in (mate / ".git" / "objects").rglob("*") if p.is_file())
            before = size()
            for i in range(3):
                (root / "n.txt").write_text(str(i))
                self._post(c, "alpha/repository/sync")
                self.assertTrue(self._post(c, "alpha/repository/sync", mate=True).json()["received"])
            self.assertLess(size() - before, 200_000)

    def test_a_feature_switched_off_never_publishes_what_it_kept_out(self):
        with self._ctx() as c:
            root = self._new(c)
            h = {"set": {"acs": True}, "accept_dependencies": True}
            self.assertEqual(self._post(c, "alpha/features", h, method="put").status_code, 200)
            (root / ".corvin" / "forge").mkdir(parents=True, exist_ok=True)
            (root / ".corvin" / "forge" / "customers.csv").write_text("name\n")
            self.assertEqual(self._post(c, "alpha/features", {"set": {"acs": False}}, method="put").status_code, 200)
            self._post(c, "alpha/repository/save")
            self.assertNotIn("customers.csv", _git(root, "ls-files"))

    def test_different_features_a_stricter_class_and_a_broken_manifest(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            self.assertEqual(self._post(c, "alpha/features", {"set": {"gates": True}}, method="put").status_code, 200)
            self.assertEqual(self._post(c, "alpha/features", {"set": {"claude": True}}, mate=True, method="put").status_code, 200)
            self.assertEqual(self._post(c, "alpha/settings", {"classification": "confidential"}, method="put").status_code, 200)
            self.assertEqual(self._post(c, "alpha/repository/sync").status_code, 200)
            r = self._post(c, "alpha/repository/sync", mate=True)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("marked confidential", " ".join(r.json()["warnings"]))
            got = c.other.get(f"{_URL}/alpha").json()
            self.assertEqual((got["classification"], got["features"]["gates"], got["features"]["claude"]), ("confidential", True, True))
            with mock.patch.dict(os.environ, MATE):
                bad = [x for x in c.other.get(f"{_URL}/alpha/health").json()["checks"] if not x["ok"]]
            self.assertEqual(bad, [])
            # a teammate breaks project.yaml: the other one keeps a working project and repairs it for both with the next sync
            good = (root / "project.yaml").read_text()
            for broken in ("id: other\nschema: 1\ntitle: x\n", "{{{"):
                _git(root, "pull", "-q", "origin", "main")
                (root / "project.yaml").write_text(broken)
                _git(root, "commit", "-qam", "oops")
                _git(root, "push", "-q", "origin", "HEAD:main")
                r = self._post(c, "alpha/repository/sync", mate=True)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertIn("yours was kept", " ".join(r.json()["warnings"]))
                self.assertEqual(c.other.get(f"{_URL}/alpha").json()["state"], "ok")
                _git(root, "pull", "-q", "origin", "main")
                self.assertIn("id: alpha", (root / "project.yaml").read_text())
            self.assertIn("title: Alpha", good)

    def test_addresses_are_cleaned_moved_hosts_and_detached_heads_are_refused(self):
        from core.projects import repository as R
        self.assertEqual(R.parse_remote("https://ghp_abc@github.com/t/p.git"), ("https://github.com/t/p.git", "github.com"))
        self.assertEqual(R.parse_remote("git@github.com:t/p.git")[1], "github.com")
        self.assertTrue(R.same_remote("git@github.com:t/p.git", "https://github.com/T/p"))
        with self._ctx() as c:
            root = self._new(c)
            url = self._share(c)
            _git(root, "checkout", "-q", "--detach")
            (root / "x.txt").write_text("x")
            for what in ("save", "sync"):
                r = self._post(c, f"alpha/repository/{what}")
                self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "no_branch"), r.text)
            self.assertIn("x.txt", _git(root, "status", "--porcelain"))
            _git(root, "checkout", "-q", "main")
            # another spelling of the same address does not rewrite the shared file
            before = (root / "project.yaml").read_text()
            self._post(c, "alpha/repository", {"url": url.removesuffix(".git") + ".git"}, method="put")
            self._post(c, "alpha/repository/save")
            self.assertEqual((root / "project.yaml").read_text(), before)
            # a host that sends the upload somewhere else is not followed
            import http.server as hs
            outer = self

            class Redirect(hs.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(301)
                    self.send_header("Location", f"http://127.0.0.1:{outer.server.srv.server_port}" + self.path.replace("/r.git", "/alpha.git"))
                    self.end_headers()

                def log_message(self, *_a):
                    pass
            srv = hs.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                moved = f"http://127.0.0.1:{srv.server_port}/r.git"
                self._post(c, "alpha/repository", {"url": moved}, method="put")
                r = self._post(c, "alpha/repository/sync", {"confirm": moved})
                self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "remote_moved_away"), r.text)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_the_guards_of_an_upload_are_really_asked(self):
        with self._ctx() as c:
            from corvin_console import project_team as team
            from core.projects import repository as R
            root = self._new(c)
            url = self._share(c)
            text = c.own.get(f"{_URL}/alpha/project-file").text
            with mock.patch.object(team, "_egress", side_effect=team.Conflict("no", "egress_denied")):
                for path, body, mate in (("alpha/repository/sync", {}, False), ("join", {"project_file": text}, True)):
                    r = self._post(c, path, body, mate=mate)
                    self.assertEqual((r.status_code, "egress_denied" in r.text), (409, True), (path, r.text[:300]))
            # somebody else uploads between our fetch and our push: taken in and tried again
            other = self.tmp / "o"
            subprocess.run(["git", "clone", "-q", url, str(other)], check=True, capture_output=True)
            (other / "o.txt").write_text("o")
            _git(other, "add", "-A")
            _git(other, "commit", "-qm", "o")
            real, seen = R.push, []

            def racing(*a):
                if not seen:
                    _git(other, "push", "-q", "origin", "HEAD:main")
                seen.append(1)
                return real(*a)
            (root / "mine.txt").write_text("m")
            with mock.patch.object(R, "push", racing):
                r = self._post(c, "alpha/repository/sync")
            self.assertEqual((r.status_code, len(seen)), (200, 2), r.text)
            self.assertTrue((root / "o.txt").exists())
            (root / "huge.bin").write_bytes(b"x")
            with mock.patch.object(R, "MAX_FILE_BYTES", 0):
                self.assertIn("huge.bin", [x["path"] for x in self._post(c, "alpha/repository/save").json()["left_out"]])
            (root / ".gitattributes").write_text("*.psd filter=lfs\n")
            (root / "a.psd").write_text("x")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "lfs")
            r = self._post(c, "alpha/repository/sync")
            self.assertEqual(r.status_code, 409, (r.text, _git(root, "ls-files"), _git(root, "status", "--porcelain")))
            self.assertEqual(r.json()["detail"]["reason_class"], "git_filter", r.text)
            env = R._transport_env()
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https:http:ssh")

    def test_joining_an_older_split_repository_keeps_what_was_hidden_and_refuses_half_a_history(self):
        with self._ctx() as c:
            root = self._new(c, docs_mode="nested")
            (root / "docs" / ".git" / "info").mkdir(exist_ok=True)
            (root / "docs" / ".git" / "info" / "exclude").write_text("private.md\n/top.md\n")
            for n in ("private.md", "top.md", "kb/private.md"):
                (root / "docs" / n).write_text("mine")
            (root / "docs" / ".git" / "shallow").write_text("")
            r = self._post(c, "alpha/repository/save")
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "shallow"), r.text)
            self.assertTrue((root / "docs" / ".git").is_dir())
            (root / "docs" / ".git" / "shallow").unlink()
            self.assertEqual(self._post(c, "alpha/repository/save").status_code, 200)
            self.assertNotIn("private.md", _git(root, "ls-files"))
            self.assertNotIn("top.md", _git(root, "ls-files"))

    def test_the_video_list_names_no_path_of_one_computer(self):
        with self._ctx() as c:
            root = self._new(c)
            src = api._MARKET.parents[2] / "project_templates" / "src" / "fragments" / "videos"
            (root / "videos" / "TEMPLATE-sources.md").write_text(next(src.rglob("*sources*.md")).read_text())
            with (root / "project.yaml").open("a") as fh:                        # as the real video templates have it
                fh.write("videos: {root: videos, languages: [de, en]}\n")
            v = self._post(c, "alpha/videos", {"name": "intro"})
            self.assertEqual(v.status_code, 201, v.text)
            idx = root / "videos" / "INDEX.md"
            self.assertIn("| `videos/intro` |", idx.read_text())
            idx.write_text(idx.read_text() + f"| older | yes | yes | `{root}/videos/older` | started |\n")      # as before ADR-2343
            (root / "videos" / "older").mkdir()
            self._share(c)
            self.assertNotIn(str(root), _git(root, "show", "HEAD:videos/INDEX.md"))
            mate = self._join(c)
            rows = {r["name"]: r["folder_exists"] for r in c.other.get(f"{_URL}/alpha/structure").json()["videos"]}
            self.assertEqual(rows, {"intro": (mate / "videos" / "intro").is_dir(), "older": False})
            self.assertTrue(rows["intro"])

    # ── review round 2 ─────────────────────────────────────────────────────

    def _sync(self, c, body=None, *, mate=False, want=200):
        r = self._post(c, "alpha/repository/sync", body, mate=mate)
        self.assertEqual(r.status_code, want, r.text)
        return r.json() if want == 200 else r.json()["detail"]

    def test_a_file_git_ignores_here_is_never_overwritten_or_deleted_by_a_teammates(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            (mate / ".git" / "info").mkdir(exist_ok=True)
            (mate / ".git" / "info" / "exclude").write_text("notes.txt\ndata\nown.txt\n")
            (mate / "notes.txt").write_text("only here")
            (mate / "data").write_text("a file where the team has a folder")
            (root / "notes.txt").write_text("the team's")
            (root / "data").mkdir()
            (root / "data" / "x.csv").write_text("1")
            self._sync(c)
            for body in ({}, {"prefer": "team"}, {"prefer": "mine"}):
                d = self._sync(c, body, mate=True, want=409)
                self.assertEqual((d["reason_class"], d["files"]), ("file_in_the_way", ["data", "notes.txt"]))
                self.assertEqual(((mate / "notes.txt").read_text(), (mate / "data").is_file()), ("only here", True))
                self.assertEqual(_git(mate, "status", "--porcelain"), "")
            # the same content is in nobody's way; moved away it works, also as a real merge
            (mate / "data").rename(mate / "own.txt")
            (mate / "notes.txt").write_text("the team's")
            (mate / "mine.txt").write_text("m")
            self._sync(c, mate=True)
            self.assertTrue((mate / "data" / "x.csv").exists())
            # a file one person stopped tracking on purpose stays on their computer and blocks nothing
            _git(mate, "rm", "-q", "--cached", "notes.txt")
            (mate / "notes.txt").write_text("my own version")
            (root / "more.txt").write_text("m")
            self._sync(c)
            self._sync(c, mate=True)
            self.assertEqual(((mate / "notes.txt").read_text(), (mate / "more.txt").exists()), ("my own version", True))

    def test_one_agreement_lasts_through_a_conflict_and_ends_with_the_address(self):
        with self._ctx() as c:
            root = self._new(c)
            url = self._share(c)
            self._join(c)
            # the owner's registry forgets the agreement; the first sync of this address meets a conflict
            other = self.tmp / "o"
            subprocess.run(["git", "clone", "-q", url, str(other)], check=True, capture_output=True)
            (other / "README.md").write_text("theirs\n")
            _git(other, "commit", "-qam", "o")
            _git(other, "push", "-q", "origin", "HEAD:main")
            (root / "README.md").write_text("ours\n")
            from core.projects import registry
            registry.set_shared("_default", "alpha", None)
            self.assertEqual(self._sync(c, want=409)["reason_class"], "confirm_required")
            self.assertEqual(self._sync(c, {"confirm": url}, want=409)["reason_class"], "merge_conflict")
            self._sync(c, {"prefer": "mine"})                          # no second question
            new = self.server.new("moved.git")
            self._post(c, "alpha/repository", {"url": new}, method="put")
            st = c.own.get(f"{_URL}/alpha/repository").json()
            self.assertEqual((st["confirmed"], st["ahead"]), (False, None), "the old address' upload counts for the new one")
            self.assertEqual(c.own.get(f"{_URL}/alpha/project-file").status_code, 409)

    def test_renumbering_never_commits_what_a_save_left_out(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            for d in (root / "docs", mate / "docs"):
                self._new_entry(d, "task", "Same time", "--epic", "E-001", "--dod", "x")
            p = next((mate / "docs" / "kb" / "tasks").glob("T-0002*"))
            key = "sk-" + "ant-api03-" + "A1b2C3d4" * 10
            p.write_text(p.read_text() + key + "\n")
            self._sync(c)
            d = self._sync(c, mate=True, want=409)
            self.assertEqual((d["reason_class"], d["files"]), ("file_in_the_way", [f"docs/kb/tasks/{p.name}"]))
            self.assertNotIn(key, _git(mate, "log", "-p", "--all"))
            p.write_text(p.read_text().replace(key, "x"))
            self.assertIn("T-0002 is now T-0003", " ".join(self._sync(c, mate=True)["warnings"]))

    def test_a_save_takes_only_what_an_upload_can_send(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            key = b"sk-" + b"ant-api03-" + b"A1b2C3d4" * 10
            (root / "blob.bin").write_bytes(b"\0\1\2" * 50 + key + b"\0")
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "m.pyc").write_bytes(b"\0\1" + key)
            r = self._sync(c)
            self.assertEqual([x["path"] for x in r["left_out"]], ["blob.bin"])
            self._sync(c)
            lines = (root / ".gitignore").read_text().splitlines()
            self.assertEqual((lines.count("__pycache__/"), _git(root, "ls-files", "--", "__pycache__", "blob.bin")), (1, ""))

    def test_an_address_corvin_cannot_use_never_blocks_saving(self):
        from core.projects import repository as R
        for bad in ("C:/x/y.git", "c:x", "ext::sh -c x", "-work:x", "/srv/x.git", "work:team/x.git", "https:/github.com/t/p", "file:/srv/x",
                    "localhost:3000/t/p.git"):
            with self.assertRaises(R.RepositoryError, msg=bad):
                R.parse_remote(bad)
        for tok in ("oauth2:glpat-abc@gitlab.invalid/t/p.git", "glpat-abc@gitlab.invalid:t/p.git", "ssh://ghp_abc@github.com/t/p", "https:/u:tok@h/t/p"):
            with self.assertRaises(R.RepositoryError, msg=tok) as e:
                R.parse_remote(tok)
            self.assertEqual(e.exception.reason_class, "remote_password", tok)
            self.assertFalse(any(x in R.shown(tok) for x in ("glpat", "ghp_", "tok")), R.shown(tok))
        with self._ctx() as c:
            root = self._new(c)
            _git(root, "remote", "add", "origin", "https://me:hunter22@example.org/t/p.git")
            (root / "x.txt").write_text("x")
            st = c.own.get(f"{_URL}/alpha/repository").json()
            self.assertTrue(st["address_problem"] and st["note"] is None and st["unsaved"] == 1, st)
            self.assertNotIn("hunter22", json.dumps(st))
            self.assertEqual(self._post(c, "alpha/repository/save").json()["files"], 1)
            url = self.server.new("ok.git")
            r = self._post(c, "alpha/repository", {"url": url}, method="put").json()
            self.assertEqual((r["remote"], r["address_problem"]), (url, None))

    def test_the_same_repository_set_up_twice_says_what_to_do(self):
        with self._ctx() as c:
            url = self.server.new("code.git")
            for who, pid in (("a", "first"), ("b", "second")):
                d = self.tmp / who
                subprocess.run(["git", "clone", "-q", url, str(d)], check=True, capture_output=True)
                if who == "a":
                    (d / "a.py").write_text("a")
                    _git(d, "add", "-A")
                    _git(d, "commit", "-qm", "a")
                    _git(d, "push", "-q", "origin", "HEAD:main")
            a, b = self.tmp / "a", self.tmp / "b"
            for d, pid in ((a, "first"), (b, "second")):
                _git(d, "config", "user.name", "x")
                (d / "project.yaml").write_text(f"schema: 1\nid: {pid}\ntitle: {pid}\ndocs_mode: plain\n")
                _git(d, "add", "-A")
                _git(d, "commit", "-qm", "project")
            from core.projects import repository as R
            _git(b, "fetch", "-q", str(a), "HEAD:refs/remotes/origin/main")
            head = _git(b, "rev-parse", "HEAD")
            with self.assertRaises(R.RepositoryError) as e:
                R.refuse_other_project(b, _git(a, "rev-parse", "HEAD"), "second")
            self.assertEqual((e.exception.reason_class, e.exception.extra["other_id"]), ("other_id", "first"))
            self.assertIn("Join a project", str(e.exception))
            self.assertEqual((_git(b, "rev-parse", "HEAD"), _git(b, "status", "--porcelain")), (head, ""))

    def test_two_people_add_team_members_at_the_same_time(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            for docs, people in ((root / "docs", ("ann", "bob")), (mate / "docs", ("bob", "cid"))):
                for who in people:
                    self._kb(docs, "member", "add", who)
                self._new_entry(docs, "task", f"For {people[1]}", "--epic", "E-001", "--dod", "x")
                self._kb(docs, "assign", "T-0002", people[1])
            self._sync(c)
            r = self._sync(c, mate=True)
            self.assertIn("your M-0001 is now M-0002", " ".join(r["warnings"]))
            self._sync(c)
            for d in (root / "docs", mate / "docs"):
                self.assertEqual(self._kb(d, "check")["blocking"], 0)
                who = {m["member_id"]: m["github_login"] for m in self._kb(d, "member", "list")["members"]}
                self.assertEqual(sorted(who.values()), ["ann", "bob", "cid"])
                for p in (d / "kb" / "tasks").glob("*-for-*.md"):
                    mid = next(x for x in p.read_text().splitlines() if x.startswith("assignee:")).split()[1].strip("'\"")
                    self.assertIn(f"-for-{who[mid]}", p.name, "a task hangs on the wrong person")
            # erased on one side, changed on the other: erased
            self._kb(root / "docs", "member", "erase", "ann")
            self._kb(mate / "docs", "member", "verify", "ann")
            self._sync(c)
            self._sync(c, mate=True)
            self.assertNotIn("ann", (mate / "docs" / "kb" / "_meta" / "members.yaml").read_text())
            gone = next(m for m in self._kb(mate / "docs", "member", "list")["members"] if m["erased"])
            self.assertEqual((gone["verified"], gone["active"]), (False, False), "half of an erased person came back")

    def test_both_rename_the_project_and_the_person_is_told(self):
        with self._ctx() as c:
            self._new(c)
            self._share(c)
            mate = self._join(c)
            for title, m in (("Owner's", False), ("Mate's", True)):
                r = self._post(c, "alpha/title", {"title": title}, mate=m, method="put")
                self.assertEqual(r.status_code, 200, r.text)
            self._sync(c)
            self.assertIn("the team's counts: title", " ".join(self._sync(c, mate=True)["warnings"]))
            self.assertIn("Owner", (mate / "project.yaml").read_text())

    def test_a_new_number_is_told_also_when_the_upload_fails(self):
        with self._ctx() as c:
            from core.projects import repository as R
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            for d in (root / "docs", mate / "docs"):
                self._new_entry(d, "task", "Same time", "--epic", "E-001", "--dod", "x")
            self._sync(c)
            with mock.patch.object(R, "push", side_effect=R.RepositoryError("No.", "remote_unreachable")):
                r = self._post(c, "alpha/repository/sync", mate=True)
            self.assertIn("T-0002 is now T-0003", r.text)

    def test_small_rules_of_the_repository_module(self):
        from core.projects import manifest
        from core.projects import repository as R
        from corvin_console import projects_service as svc
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            # a failed commit leaves the index as it was
            (root / "a.txt").write_text("a")
            _git(root, "add", "a.txt")
            (root / "b.txt").write_text("b")
            idx, real = _git(root, "diff", "--cached", "--name-only"), R.run

            def failing(r, *a, **k):
                if a[0] == "commit":
                    raise R.RepositoryError("disk", "git_failed")
                return real(r, *a, **k)
            with mock.patch.object(R, "run", failing), self.assertRaises(R.RepositoryError):
                R.commit_all(root, "x", leave_out=[])
            self.assertEqual(_git(root, "diff", "--cached", "--name-only"), idx)
            # a settled conflict keeps the executable bit
            (root / "run.sh").write_text("0\n")
            (root / "run.sh").chmod(0o755)
            self._sync(c)
            self._sync(c, mate=True)
            (root / "run.sh").write_text("1\n")
            (mate / "run.sh").write_text("2\n")
            self._sync(c)
            self._sync(c, {"prefer": "mine"}, mate=True)
            self.assertTrue(_git(mate, "ls-files", "-s", "run.sh").startswith("100755") and os.access(mate / "run.sh", os.X_OK))
            self.assertEqual((mate / "run.sh").read_text(), "2\n")
            # lines two people add to .gitignore are both kept
            self._sync(c)
            for d, t in ((root, "owner"), (mate, "mate")):
                with (d / ".gitignore").open("a") as fh:
                    fh.write(f"{t}.tmp\n")
            self._sync(c)
            self._sync(c, mate=True)
            self.assertLessEqual({"owner.tmp", "mate.tmp"}, set((mate / ".gitignore").read_text().splitlines()))
            # the stricter data class counts, whoever set it
            rank = manifest.CLASSES.index
            for o, t in (("secret", "public"), ("public", "secret")):
                self.assertEqual(R._merge_keys({"classification": "internal"}, {"classification": o}, {"classification": t}, rank)["classification"], "secret")
            # a file that only became visible during a call is not Corvin's to commit
            (root / "private.dat").write_text("p")
            (root / ".gitignore").write_text((root / ".gitignore").read_text() + "private.dat\n")
            self._post(c, "alpha/repository/save")
            os.utime(root / "private.dat", (1, 1))
            real_lstat = Path.lstat

            def old(p, *a):
                st = real_lstat(p, *a)
                return os.stat_result((*st[:7], 1, 1, 1)) if p.name == "private.dat" else st

            @svc._autosaved("test")
            def change(_t, _p):
                (root / ".gitignore").write_text((root / ".gitignore").read_text().replace("private.dat\n", ""))
            with mock.patch.object(Path, "lstat", old):
                change("_default", "alpha")
            self.assertEqual(_git(root, "log", "-1", "--format=%s"), "project: test")
            self.assertEqual(_git(root, "ls-files", "--", "private.dat"), "")

    # ── review round 3 ─────────────────────────────────────────────────────

    def test_a_folder_becomes_a_file_and_the_other_way_round(self):
        with self._ctx() as c:
            root = self._new(c)
            (root / "tool").mkdir()
            (root / "tool" / "a.py").write_text("a")
            self._share(c)
            mate = self._join(c)
            shutil.rmtree(root / "tool")
            (root / "tool").write_text("now a file")
            self._sync(c)
            # something that is only here stands in that folder: named, untouched
            (mate / ".git" / "info").mkdir(exist_ok=True)
            (mate / ".git" / "info" / "exclude").write_text("own.dat\n")
            (mate / "tool" / "own.dat").write_text("only here")
            (mate / "x.txt").write_text("x")
            self.assertEqual(self._sync(c, mate=True, want=409)["files"], ["tool/own.dat"])
            self.assertEqual((mate / "tool" / "own.dat").read_text(), "only here")
            (mate / "tool" / "own.dat").unlink()
            self._sync(c, mate=True)
            self.assertEqual((mate / "tool").read_text(), "now a file")
            self._sync(c)
            # both new, one a folder and one a file: no guess, nothing changed, a way out
            (root / "plan").write_text("file")
            (mate / "plan").mkdir()
            (mate / "plan" / "p.txt").write_text("p")
            self._sync(c)
            for body in ({}, {"prefer": "mine"}, {"prefer": "team"}):
                d = self._sync(c, body, mate=True, want=409)
                self.assertEqual((d["reason_class"], d["files"]), ("file_in_the_way", ["plan"]))
                self.assertEqual((_git(mate, "status", "--porcelain"), (mate / "plan" / "p.txt").read_text()), ("", "p"))
            (mate / "plan").rename(mate / "plan-mate")
            self._sync(c, mate=True)
            self.assertEqual(((mate / "plan").read_text(), (mate / "plan-mate" / "p.txt").read_text()), ("file", "p"))

    def test_a_new_number_skips_files_that_are_only_here_and_ignores_file_names(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            key = "sk-" + "ant-api03-" + "A1b2C3d4" * 10
            for d in (root / "docs", mate / "docs"):
                self._new_entry(d, "task", "Same time", "--epic", "E-001", "--dod", "x")
            mine = next((mate / "docs" / "kb" / "tasks").glob("T-0002*"))
            (mate / ".git" / "info").mkdir(exist_ok=True)
            (mate / ".git" / "info" / "exclude").write_text("T-0004*\n")
            ignored = mine.with_name(mine.name.replace("T-0002", "T-0004"))       # git does not even list this one
            ignored.write_text("my own notes")
            hidden = mine.with_name(mine.name.replace("T-0002", "T-0003"))
            hidden.write_text(mine.read_text().replace("T-0002", "T-0003").replace("uid: 0", "uid: 1") + key + "\n")
            (mate / "docs" / "T-20261108-log.md").write_text("a log\n")
            (mate / "docs" / "E-2026-invoice.pdf").write_text("x")
            self._sync(c)
            before = hidden.read_text()
            self.assertEqual(self._sync(c, mate=True, want=409)["files"], [ignored.relative_to(mate).as_posix()])
            self.assertEqual(ignored.read_text(), "my own notes")
            ignored.rename(mate / "T-0004-notes.txt")
            r = self._sync(c, mate=True)
            self.assertIn("T-0002 is now T-0004", " ".join(r["warnings"]))
            self.assertEqual((hidden.read_text(), [x["path"] for x in r["left_out"]]), (before, [hidden.relative_to(mate).as_posix()]))

    def test_the_teams_address_is_written_once_and_the_project_file_carries_it(self):
        with self._ctx() as c:
            root = self._new(c)
            url = self._share(c)
            self.assertIn(url, _git(root, "show", "origin/main:project.yaml"))
            mate = self._join(c)
            other = url.replace("127.0.0.1", "localhost")                  # another way to the same repository
            _git(mate, "config", "remote.origin.url", other)
            for i in range(2):
                (mate / "m.txt").write_text(str(i))
                self._sync(c, {"confirm": other}, mate=True)
                (root / "r.txt").write_text(str(i))
                self._sync(c)
            self.assertEqual(_git(root, "log", "--format=%s", "--", "project.yaml").splitlines().count("project: the team's repository"), 1)
            with mock.patch.dict(os.environ, MATE):
                self.assertIn(other, c.other.get(f"{_URL}/alpha/project-file").text)       # not provably the same one: the address that works here
            # an address nobody reached is never in the shared file; the team really moves: it is
            bad, new = "http://127.0.0.1:1/t/p.git", self.server.new("moved.git")
            for u, want in ((bad, 409), (new, 200)):
                self._post(c, "alpha/repository", {"url": u}, method="put")
                self._sync(c, {"confirm": u}, want=want)
            self.assertNotIn(bad, _git(root, "log", "-p", "--all"))
            self.assertIn(new, _git(root, "show", "origin/main:project.yaml"))

    def test_a_host_that_refuses_is_quoted_and_the_work_stays_here(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            hook = self.server.root / "alpha.git" / "hooks" / "pre-receive"
            hook.parent.mkdir(exist_ok=True)
            hook.write_text("#!/bin/sh\necho 'GH006: Protected branch, use a pull request' >&2\nexit 1\n")
            hook.chmod(0o755)
            (root / "n.txt").write_text("n")
            d = self._sync(c, want=409)
            self.assertEqual(d["reason_class"], "remote_refused", d)
            self.assertIn("use a pull request", d["message"])
            self.assertIn("n.txt", _git(root, "ls-files"))

    def test_small_findings_of_round_three(self):
        from core.projects import repository as R
        reg = lambda *rows: ("# h\nmembers:\n" + "".join(f"- {{member_id: M-000{n}, github_login: {l}, active: {a}}}\n" for n, l, a in rows)).encode()  # noqa: E731
        got = R._members(R._merge_members(reg((1, "ann", "false")), reg((1, "ann", "true"), (2, "bob", "true")), reg((1, "ann", "false"), (3, "cid", "true"))))
        self.assertEqual({k: v["active"] for k, v in got.items()}, {"M-0001": True, "M-0002": True, "M-0003": True})
        with self._ctx() as c:
            root = self._new(c)
            (root / "img").mkdir()
            (root / "img" / ".DS_Store").write_bytes(b"\0\1")
            self._post(c, "alpha/repository/save")
            self._post(c, "alpha/repository/save")
            self.assertEqual(((root / ".gitignore").read_text().splitlines().count(".DS_Store"), _git(root, "ls-files", "img")), (1, ""))

    # ── review round 4 ─────────────────────────────────────────────────────

    def test_a_file_put_into_a_folder_the_other_one_renames_is_never_lost(self):
        for first_mate in (False, True):
            with self.subTest(first_mate=first_mate), self._ctx() as c:
                pid = "alpha"
                root = self._new(c)
                (root / "src").mkdir()
                for n in "abcd":
                    (root / "src" / f"{n}.py").write_text(f"{n}\n" * 20)
                self._share(c)
                mate = self._join(c, pid)
                (root / "src").rename(root / "lib")
                (mate / "src" / "new_module.py").write_text("new\n")
                self._sync(c, mate=first_mate)
                self._sync(c, mate=not first_mate)
                self._sync(c, mate=first_mate)
                for d in (root, mate):
                    self.assertEqual((d / "src" / "new_module.py").read_text(), "new\n")
                    self.assertTrue((d / "lib" / "a.py").exists() and not (d / "src" / "a.py").exists())
            if not first_mate:
                self.tearDown()
                self.setUp()

    def test_one_file_renamed_to_two_names_and_two_links(self):
        with self._ctx() as c:
            root = self._new(c)
            (root / "one.txt").write_text("line\n" * 30)
            (root / "link").symlink_to("one.txt")
            _git(root, "add", "-A")                                        # Corvin commits no links; a person in a terminal does
            _git(root, "commit", "-qm", "link")
            self._share(c)
            mate = self._join(c)
            for d, n in ((root, "owner"), (mate, "mate")):
                (d / "one.txt").rename(d / f"{n}.txt")
                (d / "link").unlink()
                (d / "link").symlink_to(f"{n}.txt")
                _git(d, "add", "-A")
                _git(d, "commit", "-qm", "renamed")
            self._sync(c)
            self.assertEqual(self._sync(c, mate=True, want=409)["reason_class"], "merge_conflict")
            self.assertEqual(os.readlink(mate / "link"), "mate.txt")
            self._sync(c, {"prefer": "team"}, mate=True)
            self.assertTrue((mate / "owner.txt").exists() and (mate / "mate.txt").exists())
            self.assertEqual((os.readlink(mate / "link"), _git(mate, "status", "--porcelain")), ("owner.txt", ""))

    def test_joining_an_empty_repository_another_default_branch_and_one_from_the_trash(self):
        with self._ctx() as c:
            url = self.server.new("alpha.git")
            r = self._post(c, "join", {"url": url}, mate=True)
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "remote_empty"), r.text)
            self.assertEqual(list(c.mate_root.iterdir()), [])
            root = self._new(c)
            _git(root, "branch", "-m", "master")                         # the server says main
            self._post(c, "alpha/repository", {"url": url}, method="put")
            self._sync(c, {"confirm": url})
            r = self._post(c, "join", {"url": url}, mate=True)
            self.assertEqual((r.status_code, r.json()["project"]["id"]), (201, "alpha"), r.text)
            mate = Path(r.json()["project"]["path"])
            self.assertEqual((_git(mate, "branch", "--show-current"), self._board(c.other)), ("master", ["Capture the goal"]))
            self._sync(c, mate=True)
            self.assertEqual(_git(self.server.root / "alpha.git", "for-each-ref", "--format=%(refname)"), "refs/heads/master")
            from core.projects import registry
            with mock.patch.object(registry, "is_trashed", lambda e: bool(e)), mock.patch("corvin_console.project_team._already_here", lambda *_a: None):
                self.assertEqual(self._post(c, "join", {"url": url}, mate=True).json()["detail"]["reason_class"], "in_trash")

    def test_a_write_in_the_same_moment_is_waited_for(self):
        with self._ctx() as c:
            from core.projects import repository as R
            root = self._new(c)
            self._share(c)
            lock = root / ".git" / "index.lock"
            lock.write_text("")
            threading.Timer(1.0, lock.unlink).start()
            (root / "a.txt").write_text("a")
            self._sync(c)
            self.assertIn("a.txt", _git(root, "ls-files"))
            lock.write_text("")
            (root / "b.txt").write_text("b")
            with mock.patch.object(R, "_LOCK_WAIT", 0.3):
                d = self._post(c, "alpha/repository/save")
            lock.unlink()
            self.assertEqual((d.status_code, d.json()["detail"]["reason_class"]), (409, "busy"), d.text)
            # an index somebody else wrote meanwhile is not replaced by our older one
            real = R.run

            def raced(r, *a, **k):
                if a[0] == "commit":
                    (root / "task.md").write_text("t")
                    _git(root, "add", "task.md")
                    _git(root, "commit", "-qm", "kb")
                    raise R.RepositoryError("x", "git_failed")
                return real(r, *a, **k)
            with mock.patch.object(R, "run", raced), self.assertRaises(R.RepositoryError):
                R.commit_all(root, "x", leave_out=[])
            self.assertNotIn("task.md", _git(root, "status", "--porcelain"))

    def test_a_fork_names_itself_and_addresses_are_compared_with_their_port(self):
        from core.projects import repository as R
        same, other = R.same_remote, "https://h.org:8443/t/p"
        self.assertTrue(same("https://h.org/t/p", "https://h.org:443/t/p.git") and same("git@h.org:t/p", other) and not same("https://h.org/t/p", other))
        self.assertEqual(R.parse_remote("HTTPS://git_host.local/t/p")[0], "https://git_host.local/t/p")
        self.assertEqual(R.parse_remote("glenn-smith@host.de:team/x.git")[1], "host.de")
        self.assertEqual(R._explain(b"remote: error: cannot lock ref 'refs/heads/main': is at 1 but expected 2\n ! [remote rejected] x", "h").reason_class, "remote_moved")
        with self._ctx() as c:
            self._new(c)
            self._share(c)
            fork = self.server.new("fork.git")
            subprocess.run(["git", "-C", str(self.server.root / "alpha.git"), "push", "-q", str(self.server.root / "fork.git"), "main"], check=True)
            self.assertEqual(self._post(c, "join", {"url": fork}, mate=True).status_code, 201)
            with mock.patch.dict(os.environ, MATE):
                self.assertIn(fork, c.other.get(f"{_URL}/alpha/project-file").text)

    # ── review round 5 ─────────────────────────────────────────────────────

    def test_a_settled_rename_never_commits_conflict_markers(self):
        with self._ctx() as c:
            root = self._new(c)
            lines = [f"line {i}\n" for i in range(20)]
            for n in ("plan.md", "two.md"):
                (root / n).write_text("".join(lines))
            self._share(c)
            mate = self._join(c)

            def edit(d, old, new, who):
                (d / old).rename(d / new)
                (d / new).write_text("".join(lines[:5] + [f"{who}\n"] + lines[6:]))
            edit(root, "plan.md", "plan-a.md", "OWNER")
            edit(mate, "plan.md", "plan-b.md", "MATE")
            (root / "two.md").write_text("".join(lines[:5] + ["OWNER\n"] + lines[6:]))
            (root / "new.md").write_text("owner's new file\n")
            edit(mate, "two.md", "new.md", "MATE")
            self._sync(c)
            self.assertEqual(self._sync(c, mate=True, want=409)["reason_class"], "merge_conflict")
            self._sync(c, {"prefer": "mine"}, mate=True)
            self.assertNotRegex("".join(p.read_text() for p in mate.glob("*.md")), "<<<<<<<|>>>>>>>")
            self.assertIn("MATE", (mate / "plan-b.md").read_text())
            self.assertIn("OWNER", (mate / "plan-a.md").read_text())
            self.assertIn("MATE", (mate / "new.md").read_text())

    def test_a_correction_nobody_disputed_survives_a_settled_rename(self):
        with self._ctx() as c:
            root = self._new(c)
            lines = [f"line {i}\n" for i in range(30)]
            (root / "a.md").write_text("".join(lines))
            self._share(c)
            mate = self._join(c)
            (root / "a.md").write_text("".join(lines[:20] + ["corrected\n"] + lines[21:]))
            (root / "new.md").write_text("something else\n")
            (mate / "a.md").rename(mate / "new.md")
            self._sync(c)
            self._sync(c, {"prefer": "mine"}, mate=True)
            self.assertIn("corrected", (mate / "new.md").read_text())

    def test_a_link_of_the_repository_becomes_a_folder_and_a_heading_is_no_separator(self):
        from core.projects import repository as R
        oid = "a" * 40
        block = f"<<<<<<<< HEAD:x\nMine\n========\ntext\n========\nTheirs\n========\nt\n>>>>>>>> {oid}:y\n".encode()
        self.assertIsNone(R._settle(block, oid, "mine"))
        self.assertEqual(R._settle(f"a\r\n<<<<<<<< HEAD:x\r\nM\r\n========\r\nT\r\n>>>>>>>> {oid}:y\r\nb".encode(), oid, "team"), b"a\r\nT\r\nb")
        with self._ctx() as c:
            root = self._new(c)
            (root / "l").symlink_to("README.md")
            _git(root, "add", "l")
            _git(root, "commit", "-qm", "link")
            self._share(c)
            mate = self._join(c)
            (mate / "l").unlink()
            (mate / "l").mkdir()
            (mate / "l" / "x.txt").write_text("x")
            self._sync(c, mate=True)
            self._sync(c)
            self.assertEqual((root / "l" / "x.txt").read_text(), "x")

    def test_only_the_disputed_place_of_a_renamed_file_is_settled(self):
        with self._ctx() as c:
            root = self._new(c)
            quote = "<<<<<<< HEAD\n=======\n>>>>>>> quoted\n"
            lines = [f"line {i}\n" for i in range(30)]
            (root / "a.md").write_text("".join(lines) + quote)
            self._share(c)
            mate = self._join(c)
            (root / "a.md").write_text("".join(lines[:5] + ["OWNER\n"] + lines[6:20] + ["corrected\n"] + lines[21:]) + quote)
            (root / "new.md").write_text("something else\n")
            (mate / "a.md").unlink()
            (mate / "new.md").write_text("".join(lines[:5] + ["MATE\n"] + lines[6:]) + quote)
            self._sync(c)
            self._sync(c, {"prefer": "mine"}, mate=True)
            self.assertEqual((mate / "new.md").read_text(), "".join(lines[:5] + ["MATE\n"] + lines[6:20] + ["corrected\n"] + lines[21:]) + quote)

    def test_links_and_package_folders_never_stop_a_save(self):
        with self._ctx() as c:
            root = self._new(c)
            self._share(c)
            (self.tmp / "outside").mkdir()
            (self.tmp / "outside" / "s.txt").write_text("private")
            (root / "data").symlink_to(self.tmp / "outside")
            for d in (".venv/bin", "web/node_modules/.bin"):
                (root / d).mkdir(parents=True)
                (root / d / "x").symlink_to("/usr/bin/env")
            (root / "a.txt").write_text("a")
            for want in (["data", ".venv/", "node_modules/"], ["data"]):
                r = self._sync(c)
                self.assertEqual([x["path"] for x in r["left_out"]], want)
                self.assertEqual((r["unsaved"], r["stays_here"]), (0, 1))
            tracked = _git(root, "ls-files").splitlines()
            self.assertTrue("a.txt" in tracked and not [x for x in tracked if "venv" in x or "node_modules" in x or x.startswith("data")])
            # a project that keeps such a folder on purpose goes on doing so
            (root / "venv").mkdir()
            (root / "venv" / "kept.py").write_text("1")
            _git(root, "add", "venv")
            _git(root, "commit", "-qm", "kept")
            (root / "venv" / "more.py").write_text("2")
            (root / "sub" / "venv").mkdir(parents=True)
            (root / "sub" / "venv" / "x.py").write_text("3")
            self._sync(c)
            tracked = _git(root, "ls-files").splitlines()
            self.assertEqual(("venv/more.py" in tracked, "sub/venv/x.py" in tracked), (True, False))

    def test_a_folder_moved_away_and_replaced_by_a_link(self):
        with self._ctx() as c:
            root = self._new(c)
            (root / "data").mkdir()
            for i in range(3):
                (root / "data" / f"{i}.csv").write_text(str(i))
            self._share(c)
            mate = self._join(c)
            (mate / "data").rename(self.tmp / "bigdisk")
            (mate / "data").symlink_to(self.tmp / "bigdisk")
            (mate / "n").mkdir()
            (mate / "n" / "s.txt").write_text("s")
            _git(mate, "add", "n")
            (mate / "n").rename(self.tmp / "n2")
            (mate / "n").symlink_to(self.tmp / "n2")
            (mate / "m.txt").write_text("m")
            r = self._sync(c, mate=True)
            self.assertEqual([x["path"] for x in r["left_out"]], ["data", "n"])
            at = _git(mate, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
            self.assertTrue("data/0.csv" in at and "m.txt" in at and not [x for x in at if x.startswith("n/") or x == "n"], at)
            # nothing of ours to upload: git would put a half-filled folder in the link's place
            (root / "data" / "0.csv").write_text("changed")
            self._sync(c)
            d = self._sync(c, mate=True, want=409)
            self.assertEqual((d["reason_class"], d["files"], (mate / "data").is_symlink()), ("linked_changes", ["data"], True))
            self.assertEqual(c.other.get(f"{_URL}/alpha/repository").json()["stays_here"], len(r["left_out"]))
            (root / "o.txt").write_text("o")
            self._sync(c)
            (mate / "m.txt").write_text("m2")
            d = self._sync(c, mate=True, want=409)
            self.assertEqual((d["reason_class"], d["files"]), ("linked_changes", ["data"]))
            (mate / "data").unlink()
            (self.tmp / "bigdisk").rename(mate / "data")
            self._sync(c, mate=True)
            self._sync(c)
            for d in (root, mate):
                self.assertEqual([(d / "data" / f"{i}.csv").read_text() for i in range(3)], ["changed", "1", "2"])

    def test_many_left_out_paths_fit(self):
        with self._ctx() as c:
            root = self._new(c)
            (root / "env").mkdir()
            for i in range(30_000):
                os.symlink("/x", root / "env" / f"a-rather-long-name-of-a-link-in-this-folder-{i:06d}")
            (root / "a.txt").write_text("a")
            r = self._post(c, "alpha/repository/save")
            self.assertEqual((r.status_code, r.json()["files"]), (200, 1), r.text[:300])

    def test_an_interrupted_merge_of_ours_is_undone_and_the_users_own_is_not(self):
        with self._ctx() as c:
            from core.projects import repository as R
            root = self._new(c)
            self._share(c)
            mate = self._join(c)
            (root / "o.txt").write_text("o")
            (mate / "m.txt").write_text("m")
            self._sync(c)
            real = R.run

            def dies(r, *a, **k):
                if "MERGE_HEAD" in os.listdir(r / ".git") and a[0] in ("commit", "merge"):
                    raise KeyboardInterrupt
                return real(r, *a, **k)
            self._post(c, "alpha/repository/save", mate=True)
            theirs = _git(root, "rev-parse", "HEAD")
            _git(mate, "fetch", "-q", "origin")
            with mock.patch.object(R, "run", dies), self.assertRaises(KeyboardInterrupt):
                R.merge(mate, theirs, project_id="alpha")
            self.assertTrue((mate / ".git" / "MERGE_HEAD").exists())
            # the person worked on for a while, on something else
            for n in ("corvin-merge", "MERGE_HEAD"):
                os.utime(mate / ".git" / n, (time.time() - 1.9,) * 2)
            time.sleep(0.3)
            (mate / "unrelated.txt").write_text("u")
            (mate / "m.txt").write_text("the person goes on in their own file")
            self._sync(c, mate=True)
            self.assertEqual(((mate / "unrelated.txt").read_text(), (mate / "m.txt").read_text()), ("u", "the person goes on in their own file"))
            self.assertTrue((mate / "o.txt").exists() and (mate / "m.txt").exists() and not (mate / ".git" / "corvin-merge").exists())
            # cut off again, and this time the person settles it: their work stays
            (root / "o.txt").write_text("o2")
            self._sync(c)
            (mate / "m.txt").write_text("m2")
            self._post(c, "alpha/repository/save", mate=True)
            theirs = _git(root, "rev-parse", "HEAD")
            _git(mate, "fetch", "-q", "origin")
            with mock.patch.object(R, "run", dies), self.assertRaises(KeyboardInterrupt):
                R.merge(mate, theirs, project_id="alpha")
            for n in ("corvin-merge", "MERGE_HEAD"):
                os.utime(mate / ".git" / n, (1, 1))
            (mate / "o.txt").write_text("settled by hand")
            self.assertEqual(self._sync(c, mate=True, want=409)["reason_class"], "git_busy")
            self.assertEqual((mate / "o.txt").read_text(), "settled by hand")
            _git(mate, "reset", "-q", "--hard")
            self._post(c, "alpha/repository/save", mate=True)
            self.assertFalse((mate / ".git" / "corvin-merge").exists(), "an old note would undo the person's own merge later")
            (mate / ".git" / "MERGE_HEAD").write_text(theirs + "\n")
            self.assertEqual(self._sync(c, mate=True, want=409)["reason_class"], "git_busy")
            self.assertTrue((mate / ".git" / "MERGE_HEAD").exists())

    def test_small_findings_of_round_five(self):
        with self._ctx() as c:
            from core.projects import repository as R
            root = self._new(c)
            (root / "notes").write_text("n\n")
            url = self._share(c)
            mate = self._join(c)
            # a file one person edits where the other makes a folder
            (root / "notes").unlink()
            (root / "notes").mkdir()
            (root / "notes" / "x.txt").write_text("x")
            (mate / "notes").write_text("edited\n")
            self._sync(c)
            for body in ({}, {"prefer": "mine"}):
                d = self._sync(c, body, mate=True, want=409)
                self.assertEqual((d["reason_class"], d["files"]), ("file_in_the_way", ["notes"]))
            (mate / "notes").write_text("n\n")
            self._sync(c, mate=True)
            # the lock that is really in the way is named
            (root / ".git" / "HEAD.lock").write_text("")
            (root / "z.txt").write_text("z")
            with mock.patch.object(R, "_LOCK_WAIT", 0.2):
                self.assertIn("HEAD.lock", self._post(c, "alpha/repository/save").text)
            (root / ".git" / "HEAD.lock").unlink()
            # the assistant's access is this person's business: the team's data class stays as the team set it
            self._post(c, "alpha/settings", {"classification": "confidential"}, method="put")
            self._sync(c)
            self._sync(c, mate=True)
            self.assertEqual(self._post(c, "alpha/settings", {"classification": "internal", "confirm": True}, method="put").status_code, 200)
            self._sync(c)
            self._sync(c, mate=True)
            for _ in range(2):
                r = self._post(c, "alpha/settings", {"assistant_access": "write", "confirm": True}, mate=True, method="put")
            self.assertEqual((r.status_code, c.other.get(f"{_URL}/alpha").json()["classification"]), (200, "confidential"), r.text)
            self._sync(c, mate=True)
            self.assertEqual(self._sync(c)["warnings"], [])
            self.assertEqual(c.own.get(f"{_URL}/alpha").json()["classification"], "internal")
            # several branches hold a project and the default one none: no guess
            many = self.server.new("many.git")
            o = self.tmp / "many"
            subprocess.run(["git", "clone", "-q", url, str(o)], check=True, capture_output=True)
            _git(o, "push", "-q", many, "HEAD:one", "HEAD:two")
            _git(o, "rm", "-q", "project.yaml")
            _git(o, "commit", "-qm", "none")
            _git(o, "push", "-q", many, "HEAD:main")
            with mock.patch("corvin_console.project_team._already_here", lambda *_a: None):
                self.assertEqual(self._post(c, "join", {"url": many}, mate=True).json()["detail"]["reason_class"], "branch_invalid")

    def test_the_cleanup_of_an_interrupted_join_takes_only_its_own_folder(self):
        with self._ctx() as c:
            self._new(c)
            self._share(c)
            for n in (".join-notes", ".join-0123456789abcdef"):
                (c.mate_root / n).mkdir()
                os.utime(c.mate_root / n, (1, 1))
            self._join(c)
            self.assertEqual(sorted(p.name for p in c.mate_root.iterdir()), [".join-notes", "alpha"])


for _name in [n for n in dir(ProjectsTeamE2E) if n.startswith("test_")]:
    if _name not in ProjectsTeamReviewE2E.__dict__:
        setattr(ProjectsTeamReviewE2E, _name, None)                   # the harness, not its tests a second time


if __name__ == "__main__":
    unittest.main()

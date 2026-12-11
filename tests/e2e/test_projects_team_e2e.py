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
        r = self._post(c, f"{pid}/repository/sync", {"confirm": True})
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
            r = self._post(c, "alpha/repository/sync", {"confirm": True})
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
            self.assertTrue(r.json()["received"] and r.json()["warnings"] == [], r.json())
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
            self._post(c, "alpha/repository", {"url": self.server.new("s.git")}, method="put")
            r = self._post(c, "alpha/repository/sync", {"confirm": True})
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
                             ("https://u:tok@github.com/a/b", "remote_password"), ("https://h/../x", "remote_invalid"), ("", "remote_invalid")):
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
            self.assertEqual(self._post(c, "alpha/repository/sync", {"confirm": True}).status_code, 200)
            r = self._post(c, "alpha/repository/sync", mate=True)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self._board(c.other), ["Capture the goal"])


if __name__ == "__main__":
    unittest.main()

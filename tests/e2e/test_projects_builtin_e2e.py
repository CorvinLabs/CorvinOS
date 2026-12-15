"""The built-in "Corvin" project (CONCEPT-0129): Corvin itself is a project on every install, in the list, in the chat menu, in the
explorer and the change view. Real HTTP, a real bound knowledge base (a git repo), real sessions for two tenants.

What must hold: it is first in the list, marked built in, never removable, renameable, movable, settable or repairable (409 builtin) and the
id can never be taken by a user project; its structure, changes and activity read the tenant's OWN knowledge base; another tenant sees ITS
own knowledge base and never ours; attaching it to a chat gives the assistant WRITE access (ADR-2348) minus the files kb.py alone writes, and
goes through the same gates; a tenant whose knowledge base does not exist yet gets a reason that says what to do (and attach waits for one
being created); the board and graph scopes accept it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_projects_api_e2e as base  # noqa: E402
from test_projects_ops_e2e import _Base  # noqa: E402

_URL = base._URL


@unittest.skipUnless(base._MARKET.is_file(), "needs the Marketplace checkout")
class BuiltinCorvin(_Base):
    def test_it_is_first_marked_built_in_and_protected_from_every_mutation(self):
        with self._ctx() as c:
            self._new(c, "A user project")
            lst = c.own.get(_URL).json()["projects"]
            self.assertEqual([p["id"] for p in lst][0], "corvin")
            corvin = lst[0]
            self.assertTrue(corvin["builtin"])
            self.assertEqual((corvin["state"], corvin["title"], corvin["classification"], corvin["assistant_access"]),
                             ("ok", "Corvin", "internal", "write"))
            self.assertTrue(corvin["attachable"])
            self.assertEqual(len(lst), 2)
            h = self._h(c)
            for method, url, body in (("delete", f"{_URL}/corvin", None), ("put", f"{_URL}/corvin/title", {"title": "x"}),
                                      ("post", f"{_URL}/corvin/move", {"location": str(c.root / "elsewhere")}),
                                      ("put", f"{_URL}/corvin/settings", {"assistant_access": "write", "confirm": True}),
                                      ("put", f"{_URL}/corvin/features", {"set": {"acs": True}, "accept_dependencies": True}),
                                      ("post", f"{_URL}/corvin/repair", {}), ("post", f"{_URL}/corvin/videos", {"name": "abc"})):
                r = getattr(c.own, method)(url, headers=h, **({"json": body} if body is not None else {}))
                self.assertEqual(r.status_code, 409, (method, url, r.text))
                self.assertEqual(r.json()["detail"]["reason_class"], "builtin", (method, url))
            # the id is reserved for users: plan and adopt cannot take it
            p = c.own.post(f"{_URL}/plan", json={"template": "demo", "title": "Corvin"}, headers=h).json()
            self.assertNotEqual(p["project_id"], "corvin")
            self.assertEqual(c.own.post(f"{_URL}/plan", json={"template": "demo", "title": "x", "project_id": "corvin"}, headers=h).status_code, 400)

    def test_it_reads_the_tenants_own_knowledge_base_and_nobody_elses(self):
        with self._ctx() as c:
            d = c.own.get(f"{_URL}/corvin").json()
            self.assertEqual(Path(d["path"]).resolve(), self.bound.resolve())
            self.assertIn("kb", d["active"])
            names = [e["path"] for e in c.own.get(f"{_URL}/corvin/structure").json()["entries"]]
            self.assertIn("kb", names)
            (self.bound / "notes").mkdir(exist_ok=True)
            (self.bound / "notes" / "NOTE-9999-x.md").write_text("hello\n")
            ch = c.own.get(f"{_URL}/corvin/changes").json()
            hit = [f for f in ch["files"] if f["path"] == "notes/NOTE-9999-x.md"]
            self.assertTrue(hit and hit[0]["links"] == [{"id": "NOTE-9999", "kind": "knowledge"}], ch["files"])
            self.assertIn("hello", c.own.get(f"{_URL}/corvin/changes/file", params={"path": "notes/NOTE-9999-x.md"}).json()["text"])
            self.assertTrue(c.own.get(f"{_URL}/corvin/activity").status_code == 200)
            # the other tenant has no bound knowledge base of the operator: its Corvin tile must not point at ours
            o = c.other.get(f"{_URL}/corvin")
            if o.status_code == 200:
                self.assertNotEqual(Path(o.json()["path"]).resolve(), self.bound.resolve(), "another tenant was shown our knowledge base")
            self.assertEqual(c.other.get(f"{_URL}/corvin/changes/file", params={"path": "notes/NOTE-9999-x.md"}).status_code in (404, 400, 409), True)

    def _chat(self, c):
        r0 = c.own.post("/v1/console/chat/sessions", json={"title": "x"}, headers=self._h(c))
        return (r0.json().get("session") or {}).get("sid") or r0.json().get("sid") or r0.json().get("session_id")

    def test_attaching_it_to_a_chat_gives_write_access_and_goes_through_the_same_gates(self):
        from core.projects import attachment, builtin
        with self._ctx() as c:
            h = self._h(c)
            sid = self._chat(c)
            r = c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("can create and change", r.json()["note"])
            self.assertEqual(c.own.get(f"{_URL}/corvin").json()["assistant_access"], "write")
            parts = attachment.spawn_parts("_default", sid, class_allows=lambda x: True)
            self.assertEqual((parts["project_id"], parts["access"], parts["classification"]), ("corvin", "write", "internal"))
            base_ = attachment.deny_base(os.path.abspath(str(self.bound)))
            self.assertFalse([d for d in parts["deny"] if d.endswith(f"(/{base_}/**)")], f"the whole KB is still write-denied: {parts['deny']}")
            for rel in builtin.KB_CONTROL:          # the engine, governance and audit files stay kb.py's alone
                for tool in ("Write", "Edit", "NotebookEdit"):
                    self.assertIn(f"{tool}(/{base_}/{rel})", parts["deny"])
            self.assertIsNone(parts["mcp_config"])
            self.assertEqual(c.own.get(f"{_URL}/chat-attachment", params={"session_id": sid}).json()["project_id"], "corvin")
            # the assistant is told it may work there, and that identity and status go through the KB's own (pinned, absolute) kb.py
            from corvin_console import chat_runtime
            block = chat_runtime._attached_project_block(chat_runtime.get_session("_default", sid))
            self.assertIn("Corvin's own knowledge base and you may work in it", block)
            root_ = parts["add_dir"]
            self.assertIn(f"python3 {Path(root_) / 'scripts' / 'kb.py'} --repo {root_} new", block)
            self.assertNotIn("read-only for you", block)
            self.assertIsNone(attachment.spawn_parts("_default", sid, class_allows=lambda x: False), "the data-flow gate still decides")
            # its protection cannot be changed - not even lowered back to read
            r = c.own.put(f"{_URL}/corvin/settings", json={"assistant_access": "read"}, headers=h)
            self.assertEqual((r.status_code, r.json()["detail"]["reason_class"]), (409, "builtin"))

    def test_a_user_project_attached_read_only_stays_read_only(self):
        from core.projects import attachment
        with self._ctx() as c:
            pid, root = self._new(c, "Plain user project")
            self.assertEqual(c.own.get(f"{_URL}/{pid}").json()["assistant_access"], "read")
            sid = self._chat(c)
            r = c.own.post(f"{_URL}/{pid}/attach", json={"session_id": sid}, headers=self._h(c))
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("cannot change", r.json()["note"])
            parts = attachment.spawn_parts("_default", sid, class_allows=lambda x: True)
            base_ = attachment.deny_base(os.path.abspath(str(root)))
            self.assertEqual(parts["access"], "read")
            for tool in ("Write", "Edit", "NotebookEdit"):
                self.assertIn(f"{tool}(/{base_}/**)", parts["deny"])

    def test_without_a_knowledge_base_the_list_and_attach_say_what_to_do(self):
        from unittest import mock
        with self._ctx() as c:
            from corvin_console import kb_projection      # the sandboxed console's module (it re-imports the console)
            sid = self._chat(c)
            env = {k: v for k, v in os.environ.items() if k != "CORVIN_KB_REPO"}
            cases = (("absent", "install_plugin", "not installed"), ("installed", "enable_plugin", "not enabled"))
            for state, hint, words in cases:
                with mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch("core.projects.builtin.repo", return_value=None), \
                        mock.patch.object(kb_projection, "kg_plugin_state", return_value=state), \
                        mock.patch.object(kb_projection, "ensure_started"):
                    b = c.own.get(_URL).json()["projects"][0]
                    self.assertEqual((b["id"], b["state"], b["attachable"], b["hint"]), ("corvin", "pending", False, hint), b)
                    self.assertIn(words, b["reason"])
                    self.assertIn("Marketplace", b["reason"])
                    self.assertEqual(b["assistant_access"], "write")
                    r = c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c))
                    self.assertEqual(r.status_code, 409, r.text)
                    d = r.json()["detail"]
                    self.assertEqual((d["reason_class"], d["hint"], d["message"]), ("builtin_pending", hint, b["reason"]))
                    self.assertNotIn("only a project in state ok", d["message"])
            # a recorded kb_init failure is named, with its error
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("core.projects.builtin.repo", return_value=None), \
                    mock.patch.object(kb_projection, "kg_plugin_state", return_value="enabled"), \
                    mock.patch.object(kb_projection, "ensure_started"), \
                    mock.patch.dict(kb_projection._kg_failed, {"_default": (1e18, {"status": "error", "error": "plugin source not found"})}):
                d = c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c)).json()["detail"]
                self.assertEqual(d["hint"], "kb_init_failed")
                self.assertIn("plugin source not found", d["message"])

    def test_attach_waits_for_a_knowledge_base_that_is_being_created(self):
        from unittest import mock
        from core.projects import attachment
        import time
        kicked: dict[str, float] = {}

        def kick(tenant):                # attach starts the projector; its first tick creates the KB about a second later
            kicked.setdefault(tenant, time.monotonic())

        def appears(tenant):
            t0 = kicked.get(tenant)
            return self.bound if t0 is not None and time.monotonic() - t0 > 1.0 else None

        with self._ctx() as c:
            from corvin_console import kb_projection      # the sandboxed console's module (it re-imports the console)
            sid = self._chat(c)
            env = {k: v for k, v in os.environ.items() if k != "CORVIN_KB_REPO"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("core.projects.builtin.repo", side_effect=appears), \
                    mock.patch.object(kb_projection, "kg_plugin_state", return_value="enabled"), \
                    mock.patch.object(kb_projection, "ensure_started", side_effect=kick) as started:
                r = c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c))
                self.assertEqual(r.status_code, 200, r.text)
                started.assert_called_with("_default")
                self.assertEqual(attachment.attached("_default", sid), "corvin")

    def test_the_board_and_graph_scopes_accept_it(self):
        with self._ctx() as c:
            r = c.own.get("/v1/console/task-tracking/items", params={"scope": "project:corvin"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(c.own.get("/v1/console/task-tracking/items", params={"scope": "project:nope"}).status_code, 404)

    def test_its_knowledge_counts_follow_the_knowledge_bases_own_layout(self):
        """REVIEW-0067 M1: the built-in KB keeps its kinds at the repository root (decisions/, concepts/, kb/tasks ...), as its
        kb/_meta/sources.yaml says; the counts must come from there, not from a project's docs/ layout."""
        (self.bound / "kb" / "_meta" / "sources.yaml").write_text(
            "sources:\n  - name: kb\n    root: .\n    writable: true\n    dirs:\n"
            "      decisions: decision\n      concepts: concept\n      implementation-plans: plan\n      implementation: plan\n"
            "      adversarial-reviews: review\n      notes: note\n"
            "      kb/initiatives: initiative\n      kb/epics: epic\n      kb/tasks: task\n"
            "  - name: elsewhere\n    root: ../outside\n    dirs:\n      decisions: decision\n", encoding="utf-8")
        for d, n in (("decisions", 5), ("concepts", 2), ("implementation-plans", 1), ("implementation", 2), ("notes", 1)):
            (self.bound / d).mkdir(exist_ok=True)
            for i in range(n):
                (self.bound / d / f"X-{i:04d}-x.md").write_text("---\nid: x\n---\n")
        (self.tmp / "outside" / "decisions").mkdir(parents=True)
        (self.tmp / "outside" / "decisions" / "ADR-9-x.md").write_text("x\n")
        with self._ctx() as c:
            counts = c.own.get(f"{_URL}/corvin/structure").json()["kb_counts"]
            self.assertEqual({k: counts.get(k) for k in ("decisions", "concepts", "implementation-plans", "notes",
                                                         "adversarial-reviews", "initiatives", "epics", "tasks")},
                             {"decisions": 5, "concepts": 2, "implementation-plans": 3, "notes": 1, "adversarial-reviews": 0,
                              "initiatives": 1, "epics": 1, "tasks": 1})


if __name__ == "__main__":
    unittest.main()

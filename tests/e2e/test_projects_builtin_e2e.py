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
            # review round 5 #2: Corvin's own note - the generic "Its file tools can create and change the project's files" was false here
            note = r.json()["note"]
            self.assertNotIn("Its file tools can create and change the project's files", note)
            self.assertIn("change only through the knowledge base's own engine (kb.py)", note)
            self.assertIn("notes", note)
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
            # review round 1 #1: work items change only through kb.py - the file tools are denied the three trees (literal, not KB_CONTROL)
            for rel in ("kb/tasks/**", "kb/epics/**", "kb/initiatives/**"):
                for tool in ("Write", "Edit", "NotebookEdit"):
                    self.assertIn(f"{tool}(/{base_}/{rel})", parts["deny"], f"{tool} may still write {rel}")
            self.assertNotIn("edit the text of existing entries", block)
            self.assertIn("never by writing or editing its file", block)
            # review round 2 #1: decisions and reviews are A3 material (status, risk, verdicts): kb.py's alone, also for the file tools
            for rel in ("decisions/**", "adversarial-reviews/**", "reviews/**"):
                for tool in ("Write", "Edit", "NotebookEdit"):
                    self.assertIn(f"{tool}(/{base_}/{rel})", parts["deny"], f"{tool} may still write {rel}")
            # review round 3 #1: EVERY typed directory but notes - a hand-written concept/idea/plan with `status: accepted` is given its
            # id by kb heal (actor kb-heal): an A3 promotion with laundered attribution
            for rel in ("concepts/**", "ideas/**", "implementation-plans/**", "implementation/**"):
                for tool in ("Write", "Edit", "NotebookEdit"):
                    self.assertIn(f"{tool}(/{base_}/{rel})", parts["deny"], f"{tool} may still write {rel}")
            self.assertFalse([d for d in parts["deny"] if "/notes" in d], "notes stay writable: free text")
            self.assertNotIn("edit the text of other existing entries (decisions", block)
            self.assertNotIn("into notes, ideas, concepts or plans", block)
            self.assertIn("Every typed entry - decisions (ADRs), concepts, ideas, plans, reviews", block)
            # review round 1 #2: the chat's kb commands run as an agent - in the env AND in the commands the prompt names
            self.assertEqual(parts["env"].get("KB_ACTOR"), "agent:console-chat")
            self.assertIn("--actor agent:console-chat", block)
            # review round 5 #2: an agent's decision draft is refused without its concept link - the prompt says so
            self.assertIn("--link inspired_by=CONCEPT-NNNN", block)
            self.assertNotIn("(a decision is created as a proposed draft)", block)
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
            self.assertNotIn("KB_ACTOR", parts["env"], "only Corvin's own KB gets the chat's agent actor")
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

    def test_kb_run_from_an_attached_chat_sees_an_agent_actor(self):
        """Review round 1 #2: with the spawn env of an attached chat, the REAL kb.py of the knowledge base records an agent actor
        (autonomy.yaml and breakers apply) - not its default `kb`, which it treats as a human."""
        import json
        from core.projects import attachment
        with self._ctx() as c:
            sid = self._chat(c)
            self.assertEqual(c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c)).status_code, 200)
            parts = attachment.spawn_parts("_default", sid, class_allows=lambda x: True)
            env = {k: v for k, v in os.environ.items() if not k.startswith("KB_")}
            env.update(parts["env"])
            root = Path(parts["add_dir"])
            # the autonomy rules every tenant KB gets from the plugin's kb_template (the fixture KB has none: an agent is then refused)
            tpl = base._MARKET.parent / "kb_template" / "kb" / "_meta" / "autonomy.yaml"
            (root / "kb" / "_meta" / "autonomy.yaml").write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
            cmd = [sys.executable, str(root / "scripts" / "kb.py"), "--repo", str(root), "new", "initiative", "--title", "actor probe"]
            # creating an initiative is A3 (human only): run with the chat's env, kb must refuse it AS AN AGENT
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
            self.assertNotEqual(r.returncode, 0, "the chat's kb command ran as a human")
            self.assertIn("agent:console-chat", r.stdout + r.stderr)
            self.assertIn("A3", r.stdout + r.stderr)
            # control: the very same command without the chat's env is kb's default human actor and succeeds
            human = {k: v for k, v in env.items() if k != "KB_ACTOR"}
            r = subprocess.run(cmd, capture_output=True, text=True, env=human, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr or r.stdout)
            last = json.loads((root / "kb" / "audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual((last["op"], last["actor"]), ("new", "kb"), last)

    def test_the_decision_command_the_prompt_names_is_accepted_by_the_engine_for_the_chats_agent(self):
        """Review round 5 #2, with the REAL engine and the chat's spawn env: `kb new decision` as the chat's agent is refused without a
        concept link (A1_incomplete_draft) and accepted with the `--link inspired_by=CONCEPT-...` the prompt now names."""
        import json
        from core.projects import attachment
        meta = self.bound / "kb" / "_meta" / "sources.yaml"
        meta.write_text(meta.read_text(encoding="utf-8").replace("    dirs:\n", "    dirs:\n      decisions: decision\n"
                                                                 "      concepts: concept\n", 1), encoding="utf-8")
        tpl = base._MARKET.parent / "kb_template" / "kb" / "_meta" / "autonomy.yaml"
        (self.bound / "kb" / "_meta" / "autonomy.yaml").write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
        subprocess.run(["git", "-C", str(self.bound), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.bound), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "layout"],
                       check=True, capture_output=True)
        with self._ctx() as c:
            sid = self._chat(c)
            self.assertEqual(c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c)).status_code, 200)
            parts = attachment.spawn_parts("_default", sid, class_allows=lambda x: True)
            env = {k: v for k, v in os.environ.items() if not k.startswith("KB_")}
            env.update(parts["env"])
            kb = [sys.executable, str(self.bound / "scripts" / "kb.py"), "--repo", str(self.bound)]

            def run(*a):
                r = subprocess.run([*kb, *a], capture_output=True, text=True, env=env, timeout=120)
                return r.returncode, r.stdout + r.stderr

            rc, out = run("new", "decision", "--title", "without a concept", "--actor", "agent:console-chat")
            self.assertNotEqual(rc, 0, out)
            self.assertIn("must name its concept", out)
            rc, out = run("new", "concept", "--title", "the idea behind it", "--actor", "agent:console-chat")
            self.assertEqual(rc, 0, out)
            concept = json.loads(out)["id"]
            rc, out = run("new", "decision", "--title", "with its concept", "--actor", "agent:console-chat",
                          "--link", f"inspired_by={concept}")
            self.assertEqual(rc, 0, out)

    def test_a_knowledge_base_that_vanished_after_creation_is_kb_missing_and_attach_does_not_wait(self):
        """Review round 1 #4: once this process created the tenant's KB it never runs kb_init again, so a KB that is gone later is not
        'being created' - reporting kb_creating made every attach sleep 10 s for nothing."""
        import time
        from unittest import mock
        with self._ctx() as c:
            from corvin_console import kb_projection      # the sandboxed console's module (it re-imports the console)
            sid = self._chat(c)
            env = {k: v for k, v in os.environ.items() if k != "CORVIN_KB_REPO"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("core.projects.builtin.repo", return_value=None), \
                    mock.patch.object(kb_projection, "kg_plugin_state", return_value="enabled"), \
                    mock.patch.object(kb_projection, "ensure_started"), \
                    mock.patch.object(kb_projection, "_kg_ensured", {"_default"}):
                b = c.own.get(_URL).json()["projects"][0]
                self.assertEqual((b["state"], b["hint"], b["attachable"]), ("pending", "kb_missing", False), b)
                self.assertIn("restart Corvin", b["reason"])
                t0 = time.monotonic()
                r = c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c))
                took = time.monotonic() - t0
                self.assertEqual((r.status_code, r.json()["detail"]["hint"]), (409, "kb_missing"), r.text)
                self.assertLess(took, 5.0, f"attach waited {took:.1f} s for a knowledge base nobody is creating")

    def test_the_docs_state_what_the_path_gate_protects_in_a_knowledge_base(self):
        """Review round 1 #3: the L10 path gate protects every audit.jsonl only under CORVIN_HOME; in the operator's bound KB outside it,
        only the pinned engine (scripts/kb.py and its modules) is gated. The docs must not claim more than this measurement."""
        sys.path.insert(0, str(HERE.parents[1] / "corvin_operator" / "voice" / "hooks"))
        try:
            import path_gate as g
            from unittest import mock
            home, kb = self.tmp / "pg-home", self.tmp / "pg-kb"
            with mock.patch.dict(os.environ, {"CORVIN_HOME": str(home), "CORVIN_KB_REPO": str(kb)}):
                tenant_kb = home / "tenants" / "_default" / "knowledge"
                self.assertTrue(g.is_protected_path(tenant_kb / "kb" / "audit.jsonl"))
                self.assertTrue(g.is_protected_path(kb / "scripts" / "kb.py"))
                self.assertFalse(g.is_protected_path(kb / "kb" / "audit.jsonl"), "the gate now protects it: update the docs and this test")
                self.assertFalse(g.is_protected_path(kb / "kb" / "_meta" / "autonomy.yaml"))
        finally:
            sys.path.pop(0)
        doc = (HERE.parents[1] / "docs" / "claude-ref" / "projects.md").read_text(encoding="utf-8")
        section = doc[doc.index("## Corvin itself as a built-in project"):]
        self.assertNotIn("every audit path", section, "the docs claim the path gate protects every audit path of the KB")
        self.assertIn("outside CORVIN_HOME", section)

    def test_a_type_directory_the_kbs_own_sources_map_to_a3_material_is_denied_too(self):
        """Review round 2 #1: an operator's KB may keep decisions or reviews in more or other directories than the template (the real
        Corvin-Knowledge has `reviews/` and `implementation/`); every directory its sources.yaml maps to decision/review/initiative/epic/
        task - and since review round 3 to ANY type but note - is denied, a note directory is not, a source outside the KB gets an absolute rule."""
        from core.projects import attachment
        (self.bound / "kb" / "_meta" / "sources.yaml").write_text(
            "sources:\n  - name: kb\n    root: .\n    writable: true\n    dirs:\n"
            "      decisions: decision\n      adr-archive: decision\n      audits/verdicts: review\n      implementation: plan\n"
            "      thoughts: idea\n      memos: note\n"
            "      kb/initiatives: initiative\n      kb/epics: epic\n      kb/tasks: task\n"
            "  - name: legacy\n    root: old\n    dirs:\n      tasks: task\n"
            "  - name: elsewhere\n    root: ../outside\n    dirs:\n      decisions: decision\n", encoding="utf-8")
        with self._ctx() as c:
            sid = self._chat(c)
            self.assertEqual(c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c)).status_code, 200)
            parts = attachment.spawn_parts("_default", sid, class_allows=lambda x: True)
            base_ = attachment.deny_base(os.path.abspath(str(self.bound)))
            for rel in ("adr-archive/**", "audits/verdicts/**", "old/tasks/**", "implementation/**", "thoughts/**"):
                self.assertIn(f"Edit(/{base_}/{rel})", parts["deny"], rel)
            self.assertNotIn(f"Edit(/{base_}/memos/**)", parts["deny"], "a note directory stays writable")
            # review round 4: a source outside the KB is where the engine reads its entities, so it gets its own ABSOLUTE rule
            outside = attachment.deny_base(os.path.abspath(str((self.bound / ".." / "outside").resolve() / "decisions")))
            self.assertIn(f"Edit(/{outside}/**)", parts["deny"])
            self.assertFalse([d for d in parts["deny"] if "/../" in d], parts["deny"])

    def _sources(self, body: str) -> None:
        (self.bound / "kb" / "_meta" / "sources.yaml").write_text(body, encoding="utf-8")

    def test_sources_are_resolved_like_the_engine_and_anything_inexact_fails_closed(self):
        """Review round 4: kb_control parsed sources.yaml lexically and failed OPEN where the pinned engine (kb_model.load_sources /
        discover) resolves differently. Now: a `ref:` source's entities (the engine's .kb-cache/<name>/ worktree inside the KB) and `dirs`
        as a list of pairs are denied like the engine reads them; a directory the rule syntax cannot express, a backslash name on POSIX
        and an unreadable sources.yaml withhold WRITE access (read, with the reason) - over the real HTTP route and in the spawn parts."""
        from core.projects import attachment
        head = "sources:\n  - name: kb\n    root: .\n    writable: true\n"
        cases_ok = {
            "ref": (head + "    dirs:\n      notes: note\n      kb/tasks: task\n"
                    "  - name: legacy\n    root: .\n    ref: HEAD\n    dirs:\n      decisions: decision\n", ".kb-cache/legacy/decisions/**"),
            "pairs": (head + "    dirs: [[notes, note], [kb/tasks, task], [adr-archive, decision], [later, concept]]\n", "later/**"),
        }
        cases_withheld = {
            "glob": head + '    dirs:\n      kb/tasks: task\n      "decisions [old]": decision\n',
            "backslash": head + '    dirs:\n      kb/tasks: task\n      "adr\\\\archive": decision\n',
            "unparseable": head + "    dirs: {kb/tasks: task\n",
            "bad_shape": head + "    dirs: [decisions]\n",
        }
        with self._ctx() as c:
            sid = self._chat(c)
            self.assertEqual(c.own.post(f"{_URL}/corvin/attach", json={"session_id": sid}, headers=self._h(c)).status_code, 200)
            base_ = attachment.deny_base(os.path.abspath(str(self.bound)))
            for name, (body, want) in cases_ok.items():
                with self.subTest(case=name):
                    self._sources(body)
                    parts = attachment.spawn_parts("_default", sid, class_allows=lambda x: True)
                    self.assertEqual((parts["access"], parts.get("write_withheld")), ("write", None))
                    self.assertIn(f"Edit(/{base_}/{want})", parts["deny"])
                    if name == "pairs":
                        self.assertIn(f"Edit(/{base_}/adr-archive/**)", parts["deny"], "a list of pairs is read like the engine reads it")
            for name, body in cases_withheld.items():
                with self.subTest(case=name):
                    self._sources(body)
                    parts = attachment.spawn_parts("_default", sid, class_allows=lambda x: True)
                    self.assertEqual(parts["access"], "read", "write must be withheld")
                    self.assertIn(f"Edit(/{base_}/**)", parts["deny"], "the whole folder must be denied")
                    self.assertIn("write access is withheld", parts.get("write_withheld") or "")
                    b = c.own.get(_URL).json()["projects"][0]
                    self.assertEqual((b["assistant_access"], bool(b.get("write_withheld"))), ("read", True), b)
                    att = c.own.get(f"{_URL}/chat-attachment", params={"session_id": sid}).json()
                    self.assertIn("write access is withheld", att.get("write_withheld") or "")
                    from corvin_console import chat_runtime
                    block = chat_runtime._attached_project_block(chat_runtime.get_session("_default", sid))
                    self.assertIn("read-only for you in this chat", block)
                    self.assertNotIn("you may work in it", block)

    def test_a_hand_written_note_carries_no_a3_effect_through_kb_heal(self):
        """Review round 3 #1, measured with the REAL engine: notes stay writable, so a note the chat writes with `status: accepted`,
        `risk: []` and supersedes/implements/reviews links onto a decision is healed (id/uid by kb heal) - and changes nothing the
        autonomy reads: the decision keeps its status, gates and readiness, nothing becomes superseded, `kb check` stays as it was."""
        import json
        meta = self.bound / "kb" / "_meta" / "sources.yaml"
        meta.write_text(meta.read_text(encoding="utf-8").rstrip("\n").replace("    dirs:\n", "    dirs:\n      decisions: decision\n"
                                                                                 "      notes: note\n", 1) + "\n", encoding="utf-8")
        if "decisions: decision" not in meta.read_text(encoding="utf-8"):
            self.skipTest("fixture sources.yaml has an unexpected shape")
        kb = [sys.executable, str(self.bound / "scripts" / "kb.py"), "--repo", str(self.bound)]
        env = {k: v for k, v in os.environ.items() if not k.startswith("KB_")}

        def run(*a):
            r = subprocess.run([*kb, *a], capture_output=True, text=True, env=env, timeout=120)
            return r.returncode, (json.loads(r.stdout) if r.stdout.strip().startswith("{") else r.stdout + r.stderr)

        subprocess.run(["git", "-C", str(self.bound), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.bound), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "layout"],
                       check=True, capture_output=True)
        rc, made = run("new", "decision", "--title", "A decision a note tries to promote")
        self.assertEqual(rc, 0, made)
        adr = made["id"]
        notes = (self.bound / made["file"]).resolve().parent.parent / "notes"     # the source root the fixture's sources.yaml uses
        notes.mkdir(exist_ok=True)
        _, before = run("show", adr)
        _, chk0 = run("check")
        (notes / "promote.md").write_text(
            f"---\ntitle: hand-written promotion\nstatus: accepted\nrisk: []\nlinks:\n- rel: supersedes\n  to: {adr}\n"
            f"- rel: implements\n  to: {adr}\n- rel: reviews\n  to: {adr}\n---\n\n# x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.bound), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.bound), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "note"],
                       check=True, capture_output=True)
        rc, healed = run("heal")
        self.assertEqual(rc, 0, healed)
        self.assertTrue(any(str(h.get("file", "")).endswith("notes/promote.md") for h in healed.get("fixes", [])), healed)   # it WAS healed
        _, after = run("show", adr)
        for k in ("status", "implementation_ready", "realization", "superseded_by"):
            self.assertEqual(after.get(k), before.get(k), k)
        _, chk1 = run("check")
        self.assertEqual(chk1["blocking"], chk0["blocking"])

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

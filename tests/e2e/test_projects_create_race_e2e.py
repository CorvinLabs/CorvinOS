"""Creating a project: what a user sees afterwards must be complete (the 'sometimes it is not created properly' report).

Three checks, all through the REAL catalogue and the REAL routes:

* while the board projector runs its project pass in a tight loop (a project is registered BEFORE its files and seed tasks
  exist, and its knowledge base is visible to the projector as soon as the scaffold wrote ``docs/kb/_meta/sources.yaml``),
  every created project must have its manifest, its seed tasks and a consistent, fully committed knowledge base;
* every template makes a project whose health is green (the one red check is the compute worker of a template that needs one,
  which is the machine's state, not the project's);
* every title a person really types either makes a complete project or is refused with a sentence - never a 500.

The race window was exercised (the projector saw the projects while they were being made) and produced no defect; these
tests keep it that way. They did not find the intermittent failure the user described - see the commit that adds them.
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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "core" / "console" / "tests"))
from _projects_fixtures import sandbox_home_env  # noqa: E402
import test_project_kb_projector_e2e as fx  # noqa: E402
from test_admin_route import _sandbox  # noqa: E402

_MARKET = fx._projects_root() / "Corvin-Marketplace" / "plugins" / "buildin" / "knowledge_management"
_SRC = _MARKET / "project_templates" / "src"
_KB_INIT = _MARKET / "corvin_knowledge" / "src" / "kb_init.py"
_URL = "/v1/console/projects"
_ENABLED = {"corvin_knowledge": "enabled", "project_templates": "enabled", "video_producer": "enabled"}
ROUNDS = int(os.environ.get("CORVIN_CREATE_RACE_ROUNDS", "3"))


@unittest.skipUnless((fx._KB_SRC / "kb.py").is_file() and _SRC.is_dir() and "--no-engine" in _KB_INIT.read_text(),
                     "needs Corvin-Knowledge and the Corvin-Marketplace plugins")
class CreateWhileProjecting(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._home_env = sandbox_home_env(self.tmp)
        self._home_env.__enter__()
        self.bound = self.tmp / "bound"
        fx._kb_init(self.bound, engine=True)
        fx._seed(self.bound, "bound")
        self.saved = os.environ.get("CORVIN_KB_REPO")
        os.environ["CORVIN_KB_REPO"] = str(self.bound)

    def tearDown(self):
        self._home_env.__exit__(None, None, None)
        os.environ.pop("CORVIN_KB_REPO", None) if self.saved is None else os.environ.__setitem__("CORVIN_KB_REPO", self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _state(self, root: Path, project: dict) -> list[str]:
        """Everything a finished project must be - returns the list of problems (empty = fine)."""
        bad: list[str] = []
        loc = Path(project["path"])
        if not (loc / "project.yaml").is_file():
            bad.append("project.yaml missing")
        docs = loc / "docs"
        tasks = list((docs / "kb" / "tasks").glob("T-*.md")) if (docs / "kb" / "tasks").is_dir() else []
        if project.get("template", "").startswith("software-development") and len(tasks) < 2:
            bad.append(f"seed tasks missing ({len(tasks)})")
        if (docs / ".git").exists():
            st = subprocess.run(["git", "-C", str(docs), "status", "--porcelain"], capture_output=True, text=True).stdout.strip()
            if st:
                bad.append(f"docs/ has uncommitted files: {st[:120]}")
            log = subprocess.run(["git", "-C", str(docs), "log", "--oneline"], capture_output=True, text=True).stdout.strip()
            if not log:
                bad.append("docs/ has no commit")
        if (docs / "kb").is_dir():
            r = subprocess.run([sys.executable, str(fx._KB_SRC / "kb.py"), "--repo", str(docs), "check"],
                               capture_output=True, text=True)
            try:
                if json.loads(r.stdout).get("blocking"):
                    bad.append("kb check is red")
            except ValueError:
                bad.append(f"kb check unreadable: {r.stderr[-120:]}")
        return bad

    def test_every_project_is_complete_when_the_projector_runs_meanwhile(self):
        with _sandbox(self.tmp / "s") as (client, csrf, _home, _):
            # the sandbox re-imports the console modules: take them from INSIDE it (the patches must hit the live ones)
            from core.projects import registry
            from corvin_console import kb_projection as kp
            from corvin_console import projects_service as svc
            hdr = {"X-CSRF-Token": csrf}
            root = self.tmp / "projects"
            root.mkdir(exist_ok=True)
            registry.set_projects_root("_default", str(root))
            stop = threading.Event()
            errors: list[str] = []
            seen: dict[str, int] = {"passes": 0, "saw_project": 0}

            def projector():
                while not stop.is_set():
                    try:
                        res = kp.sync_projects("_default")
                        seen["passes"] += 1
                        if isinstance(res, dict) and res.get("projects"):
                            seen["saw_project"] += 1
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{type(exc).__name__}: {exc}"[:160])

            with mock.patch.object(svc, "template_source", lambda t: _SRC), \
                    mock.patch.object(svc, "plugin_state", lambda t, p: _ENABLED.get(p, "absent")), \
                    mock.patch.object(svc, "kb_init_script", lambda: _KB_INIT):
                th = threading.Thread(target=projector, daemon=True)
                th.start()
                failures: list[str] = []
                try:
                    n = 0
                    for r in range(ROUNDS):
                        for tpl in ("software-development", "data-science", "knowledge-only", "video-engineering"):
                            n += 1
                            plan = client.post(f"{_URL}/plan", json={"template": tpl, "title": f"Race {tpl} {r}"}, headers=hdr)
                            self.assertEqual(plan.status_code, 200, plan.text)
                            made = client.post(_URL, json={"plan_id": plan.json()["plan_id"]}, headers=hdr)
                            if made.status_code != 201:
                                failures.append(f"{tpl}#{r}: HTTP {made.status_code} {made.text[:200]}")
                                continue
                            bad = self._state(root, made.json()["project"])
                            if bad:
                                failures.append(f"{tpl}#{r}: {'; '.join(bad)}")
                finally:
                    stop.set()
                    th.join(timeout=60)
            print("projector passes:", seen)
            self.assertGreater(seen["saw_project"], 0, f"the race window was never exercised: {seen}")
            self.assertEqual(errors, [], f"the projector pass raised: {errors[:3]}")
            self.assertEqual(failures, [], "projects not created correctly:\n" + "\n".join(failures))


    def test_a_fresh_project_reports_a_healthy_state_for_every_template(self):
        """What the Projects page shows right after 'Create' must be healthy - no check red or missing on a project that
        was just made from an unmodified template."""
        with _sandbox(self.tmp / "s") as (client, csrf, _home, _):
            from core.projects import registry
            from corvin_console import projects_service as svc
            hdr = {"X-CSRF-Token": csrf}
            root = self.tmp / "projects"
            root.mkdir(exist_ok=True)
            registry.set_projects_root("_default", str(root))
            problems: list[str] = []
            with mock.patch.object(svc, "template_source", lambda t: _SRC), \
                    mock.patch.object(svc, "plugin_state", lambda t, p: _ENABLED.get(p, "absent")), \
                    mock.patch.object(svc, "kb_init_script", lambda: _KB_INIT), \
                    mock.patch.object(svc, "compute_worker_reachable", lambda tenant: True):    # the machine's state, not the project's
                templates = [t["id"] for t in client.get(f"{_URL}/templates").json()["templates"]]
                self.assertGreaterEqual(len(templates), 9, templates)
                for tpl in templates:
                    plan = client.post(f"{_URL}/plan", json={"template": tpl, "title": f"Health {tpl}"}, headers=hdr)
                    self.assertEqual(plan.status_code, 200, plan.text)
                    made = client.post(_URL, json={"plan_id": plan.json()["plan_id"]}, headers=hdr)
                    self.assertEqual(made.status_code, 201, made.text)
                    pid = made.json()["project"]["id"]
                    health = client.get(f"{_URL}/{pid}/health")
                    self.assertEqual(health.status_code, 200, health.text)
                    for name, c in (health.json().get("checks") or {}).items() if isinstance(health.json().get("checks"), dict) \
                            else [(c.get("id") or c.get("name"), c) for c in (health.json().get("checks") or [])]:
                        state = c.get("state") or c.get("status") or c.get("ok")
                        if state not in ("ok", True, "pass", "passed"):
                            problems.append(f"{tpl}: {name} = {state} {str(c)[:100]}")
            self.assertEqual(problems, [], "\n".join(problems))

    def test_any_title_a_person_types_either_makes_a_complete_project_or_is_refused_with_a_sentence(self):
        """Titles a user really types (umlauts, symbols, very long, reserved words, only punctuation, an existing name):
        never a 500, never a project that was registered but is not usable."""
        titles = ["Plugin + Panel", "Über uns", "Größe & Übersicht", "日本語プロジェクト", "My project!", "  spaced   out  ",
                  "con", "nul", "COM1", "a" * 120, "x" * 200, "???", "---", "2026", "Q3 / Q4 plan", "name.with.dots.",
                  "tab\there", "emoji 🚀 launch", "Ünïcödé-Çäsé", "My project!", "my-project"]
        with _sandbox(self.tmp / "s") as (client, csrf, _home, _):
            from core.projects import registry
            from corvin_console import projects_service as svc
            hdr = {"X-CSRF-Token": csrf}
            root = self.tmp / "projects"
            root.mkdir(exist_ok=True)
            registry.set_projects_root("_default", str(root))
            problems: list[str] = []
            with mock.patch.object(svc, "template_source", lambda t: _SRC), \
                    mock.patch.object(svc, "plugin_state", lambda t, p: _ENABLED.get(p, "absent")), \
                    mock.patch.object(svc, "kb_init_script", lambda: _KB_INIT):
                for t in titles:
                    plan = client.post(f"{_URL}/plan", json={"template": "software-development", "title": t}, headers=hdr)
                    if plan.status_code >= 500:
                        problems.append(f"{t!r}: plan HTTP {plan.status_code} {plan.text[:120]}")
                        continue
                    if plan.status_code != 200:
                        if not plan.json().get("detail"):
                            problems.append(f"{t!r}: refused without a reason: {plan.text[:120]}")
                        continue
                    made = client.post(_URL, json={"plan_id": plan.json()["plan_id"]}, headers=hdr)
                    if made.status_code != 201:
                        problems.append(f"{t!r}: create HTTP {made.status_code} {made.text[:160]}")
                        continue
                    proj = made.json()["project"]
                    bad = self._state(root, proj)
                    got = client.get(f"{_URL}/{proj['id']}")
                    if got.status_code != 200:
                        bad.append(f"registered project not readable: HTTP {got.status_code}")
                    if bad:
                        problems.append(f"{t!r} -> {proj['id']!r}: {'; '.join(bad)}")
            self.assertEqual(problems, [], "\n".join(problems))

if __name__ == "__main__":
    unittest.main()

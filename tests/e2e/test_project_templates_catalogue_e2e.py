"""T-0354 / T-0356 / ADR-2315 - the REAL template catalogue (the Corvin-Marketplace plugin
``project_templates``), driven through the projects API.

Only the seams to the tenant (which plugin is enabled) are stubbed; the catalogue is the plugin's own
``src/`` from the sibling Marketplace checkout, the knowledge base scaffold is the real
``kb_init --no-engine``, seeding goes through the bound KB's real engine, git is real.

What must hold: the catalogue is valid and requires-closed; every template creates a project whose
fresh ``kb check`` is blocking 0; the seeded work matches the template; committed files carry no
absolute path; the machine-local MCP block appears with ``acs`` and only there; nothing a feature
switches off is deleted; the user's own block in CLAUDE.md survives.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "core" / "console" / "tests"))
from _projects_fixtures import sandbox_home_env  # noqa: E402
import test_project_kb_projector_e2e as fx  # noqa: E402
from test_admin_route import _sandbox  # noqa: E402

from core.projects import fragments as F  # noqa: E402

_MARKET = fx._projects_root() / "Corvin-Marketplace" / "plugins" / "buildin" / "knowledge_management"
_SRC = _MARKET / "project_templates" / "src"
_KB_INIT = _MARKET / "corvin_knowledge" / "src" / "kb_init.py"
_URL = "/v1/console/projects"
_ENABLED = {"corvin_knowledge": "enabled", "project_templates": "enabled", "video_producer": "enabled"}


@unittest.skipUnless((fx._KB_SRC / "kb.py").is_file() and _SRC.is_dir() and "--no-engine" in _KB_INIT.read_text(),
                     "needs Corvin-Knowledge and the Corvin-Marketplace plugins (project_templates, corvin_knowledge with --no-engine)")
class TemplateCatalogueE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._home_env = sandbox_home_env(self.tmp)       # the temp dir is the own home (ADR-2321 10a)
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

    def _sandboxed(self):
        import contextlib

        @contextlib.contextmanager
        def cm():
            with _sandbox(self.tmp / "s") as (client, csrf, home, _):
                from core.projects import registry
                from corvin_console import projects_service as svc
                root = self.tmp / "projects"
                root.mkdir(exist_ok=True)
                registry.set_projects_root("_default", str(root))
                with mock.patch.object(svc, "template_source", lambda t: _SRC), \
                        mock.patch.object(svc, "plugin_state", lambda t, p: _ENABLED.get(p, "absent")), \
                        mock.patch.object(svc, "kb_init_script", lambda: _KB_INIT):
                    yield client, {"X-CSRF-Token": csrf}, root
        return cm()

    def _create(self, client, hdr, template: str, title: str, **extra):
        p = client.post(f"{_URL}/plan", json={"template": template, "title": title, **extra}, headers=hdr)
        self.assertEqual(p.status_code, 200, p.text)
        self.assertTrue(p.json()["ready"], p.json())
        r = client.post(_URL, json={"plan_id": p.json()["plan_id"]}, headers=hdr)
        self.assertEqual(r.status_code, 201, r.text)
        return p.json()

    # ── the catalogue itself ───────────────────────────────────────────────

    def test_the_catalogue_is_valid_closed_and_free_of_absolute_paths(self):
        cat = F.load_catalogue(_SRC)
        self.assertEqual(F.validate_catalogue(cat), [])
        self.assertEqual(sorted(cat.templates), ["data-science", "knowledge-only", "legal-compliance", "marketing-campaign",
                                                 "plugin-and-panel", "product-management", "research-compute", "sales-account",
                                                 "software-development", "video-engineering"])
        self.assertEqual(cat.skipped, {})                       # this host understands every template of its own catalogue
        self.assertEqual(set(cat.fragments), {"core", "kb", "tasks", "graph", "gates", "claude", "ldd", "experiments",
                                              "acs", "videos", "video_producer", "directory", "dashboard",
                                              "software", "datasci", "marketing", "product", "sales", "legal", "plugdev"})
        for t in cat.templates.values():                       # every default AND offered set is requires-closed
            self.assertEqual(set(F.closure(cat, t.features)), set(t.features), t.id)
            self.assertEqual(set(F.closure(cat, t.offered)), set(t.offered), t.id)
        for f in cat.fragments.values():                       # no machine path may live in a template file
            for p in f.root.rglob("*"):
                if p.is_file() and p.suffix in (".md", ".yaml", ".gitignore"):
                    text = p.read_text(encoding="utf-8")
                    for bad in ("/home/", "C:\\Users", "/Users/", "shumway"):
                        self.assertNotIn(bad, text, f"{p} contains {bad}")
        self.assertEqual(sorted(cat.fragments["acs"].mcp), ["corvin_orchestration", "forge", "skill_forge"])

    # ── real creation ──────────────────────────────────────────────────────

    def test_video_engineering_creates_a_ready_project(self):
        with self._sandboxed() as (c, hdr, root):
            tpl = [t for t in c.get(f"{_URL}/templates").json()["templates"] if t["id"] == "video-engineering"][0]
            self.assertIn("video_producer", tpl["features"])
            self.assertNotIn("acs", tpl["features"])
            self.assertIn("acs", tpl["offered"])
            p = self._create(c, hdr, "video-engineering", "Plumbline explainer")
            proj = root / p["project_id"]
            chk = json.loads(fx._sh(sys.executable, self.bound / "scripts" / "kb.py", "--repo", proj / "docs", "check"))
            self.assertEqual(chk["blocking"], 0, chk)
            for rel in ("README.md", "CLAUDE.md", "videos/INDEX.md", "videos/TEMPLATE-sources.md", "project.yaml"):
                self.assertTrue((proj / rel).is_file(), rel)
            self.assertFalse((proj / ".mcp.json").exists(), "acs is not on in this template")
            self.assertFalse((proj / "docs" / "scripts").exists())
            tasks = sorted(p_.read_text(encoding="utf-8").split("title:", 1)[1].splitlines()[0].strip().strip("'\"")
                           for p_ in (proj / "docs" / "kb" / "tasks").glob("*.md"))
            self.assertEqual(tasks, ["Capture the project goal and audience as an idea", "Check the Video Producer connection",
                                     "Create the first video", "Run the first acceptance"])
            man = (proj / "project.yaml").read_text(encoding="utf-8")
            # the template pins no videos folder: the host chooses it from where the project lives (REVIEW-0068 #1)
            self.assertNotIn("root:", man)
            self.assertIn("- de", man)
            self.assertIn("peers: []", man)
            tracked = fx._sh("git", "-C", proj, "ls-files").split()
            self.assertEqual(fx._sh("git", "-C", proj, "status", "--porcelain"), "")
            for rel in tracked:
                text = (proj / rel).read_text(encoding="utf-8", errors="replace")
                for bad in (str(self.tmp), str(Path.home()), "/home/"):
                    self.assertNotIn(bad, text, f"{rel} carries a machine path")
            claude = (proj / "CLAUDE.md").read_text(encoding="utf-8")
            for needle in ("## Working rules", "## Knowledge base (docs/)", "## Gates", "## LDD", "## Videos", "## Video Producer", "## Peer directory"):
                self.assertIn(needle, claude)
            self.assertNotIn("Agentic compute", claude)
            self.assertIn(".corvin/local/kb-commands.md", claude)
            self.assertIn(str(self.bound / "scripts" / "kb.py"), (proj / ".corvin/local/kb-commands.md").read_text())

    def test_the_other_templates_create_and_check_green(self):
        with self._sandboxed() as (c, hdr, root), mock.patch(
                "corvin_console.projects_service.compute_worker_reachable", lambda tenant: True):
            for tpl, title in (("knowledge-only", "Notes"), ("research-compute", "Probe study")):
                p = self._create(c, hdr, tpl, title)
                proj = root / p["project_id"]
                chk = json.loads(fx._sh(sys.executable, self.bound / "scripts" / "kb.py", "--repo", proj / "docs", "check"))
                self.assertEqual(chk["blocking"], 0, (tpl, chk))
                self.assertEqual(c.get(f"{_URL}/{p['project_id']}/health").json()["ok"], True, tpl)
            ko = root / "notes"
            self.assertFalse((ko / "CLAUDE.md").exists(), "claude is not part of knowledge-only")
            self.assertFalse((ko / "videos").exists())
            rc = root / "probe-study"
            self.assertTrue((rc / ".mcp.json").is_file())
            mcp = json.loads((rc / ".mcp.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(mcp["mcpServers"]), ["corvin_orchestration", "forge", "skill_forge"])
            env = mcp["mcpServers"]["corvin_orchestration"]["env"]
            self.assertEqual(env["CORVIN_TENANT_ID"], "_default")
            self.assertIn(os.pathsep, env["PYTHONPATH"])
            self.assertEqual(oct((rc / ".mcp.json").stat().st_mode & 0o777), "0o600")
            tracked = fx._sh("git", "-C", rc, "ls-files").split()
            self.assertNotIn(".mcp.json", tracked)
            self.assertTrue((rc / "docs/data/experiments/README.md").is_file())
            self.assertIn("Agentic compute", (rc / "CLAUDE.md").read_text(encoding="utf-8"))

    def test_every_role_template_creates_a_green_project_with_its_role_seed_files_and_defaults(self):
        """CONCEPT-0127: the six role templates added in plugin 1.1.0 create real projects with their role's files,
        their role/class/access defaults, a green fresh kb check and a healthy doctor."""
        expect = {  # template -> (title, role, class, access, a seed file the role must bring)
            "software-development": ("Billing service", "software", "internal", "write", "engineering/ARCHITECTURE.md"),
            "data-science": ("Churn model", "data_science", "confidential", "write", "reports/REPORT-TEMPLATE.md"),
            "marketing-campaign": ("Spring launch", "marketing", "internal", "write", "campaigns/BRIEF-TEMPLATE.md"),
            "product-management": ("Mobile app", "product", "internal", "write", "product/PRD-TEMPLATE.md"),
            "sales-account": ("Acme account", "sales", "confidential", "read", "accounts/ACCOUNT-PLAN-TEMPLATE.md"),
            "legal-compliance": ("Vendor contracts", "legal", "confidential", "read", "clauses/CLAUSE-LIBRARY.md"),
            "plugin-and-panel": ("Weather panel", "extension", "internal", "write", "plugin/plugin.yaml"),
        }
        with self._sandboxed() as (c, hdr, root), mock.patch(
                "corvin_console.projects_service.compute_worker_reachable", lambda tenant: True):
            for tpl, (title, role, cls, acc, seed) in expect.items():
                p = self._create(c, hdr, tpl, title)
                pid = p["project_id"]
                proj = root / pid
                self.assertTrue((proj / seed).is_file(), (tpl, seed))
                chk = json.loads(fx._sh(sys.executable, self.bound / "scripts" / "kb.py", "--repo", proj / "docs", "check"))
                self.assertEqual(chk["blocking"], 0, (tpl, chk))
                got = c.get(f"{_URL}/{pid}").json()
                self.assertEqual((got["role"], got["classification"], got["assistant_access"]), (role, cls, acc), tpl)
                self.assertEqual(c.get(f"{_URL}/{pid}/health").json()["ok"], True, tpl)
                claude = (proj / "CLAUDE.md").read_text(encoding="utf-8")
                self.assertIn({"software": "## Software engineering", "data_science": "## Data science", "marketing": "## Marketing",
                               "product": "## Product management", "sales": "## Sales", "legal": "## Legal and compliance",
                               "extension": "## Plugin and panel"}[role], claude)
                for bad in ("/home/", "shumway"):
                    self.assertNotIn(bad, claude)

    def test_a_host_that_does_not_know_the_new_role_keeps_the_other_nine_templates(self):
        """The skew that broke the wizard: the plugin is updated from the marketplace before the host is. A host whose closed role
        list lacks 'extension' must leave out 'plugin-and-panel' only - the real catalogue, the real loader."""
        from core.projects import manifest as _m
        old_roles = tuple(r for r in _m.ROLES if r != "extension")
        with mock.patch.object(_m, "ROLES", old_roles):
            cat = F.load_catalogue(_SRC)
        self.assertEqual(sorted(cat.skipped), ["plugin-and-panel"])
        self.assertEqual(len(cat.templates), 9)
        self.assertEqual(F.validate_catalogue(cat), [])

    def test_the_plugin_and_panel_project_is_a_working_scaffold(self):
        """The 'Plugin and panel' template: the scaffold's own files are consistent with each other (the manifest, the provider
        and the panel name the same plugin), the panel can be shown in the sandbox the console uses, and the project's own test
        passes when a CorvinOS environment is available."""
        import yaml
        with self._sandboxed() as (c, hdr, root):
            p = self._create(c, hdr, "plugin-and-panel", "Weather panel")
            proj = root / p["project_id"]
            # creating the project is enough: it is listed under "Plugins", disabled, without loading its code
            nav = c.get("/v1/console/capabilities/manifest").json()["nav_groups"]
            listed = next(g for g in nav if g["id"] == "marketplace")["items"]
            self.assertIn({"panel_id": f"plugin-{p['project_id']}"}, listed)
            record = next(x for x in c.get("/v1/console/plugins").json()["plugins"] if x["plugin_id"] == p["project_id"])
            self.assertFalse(record["enabled"])
            man = yaml.safe_load((proj / "plugin" / "plugin.yaml").read_text(encoding="utf-8"))
            self.assertEqual(man["plugin_id"], p["project_id"])
            self.assertEqual(man["console_panel"]["route"], p["project_id"])
            self.assertEqual(man["network_egress"], "none")
            self.assertNotIn("element_kind", man["console_panel"])             # no custom panel mount until the console has one
            src = (proj / "plugin" / "provider.py").read_text(encoding="utf-8")
            self.assertIn(f'plugin_id = "{p["project_id"]}"', src)
            self.assertNotIn("{{", src)
            surface = json.loads((proj / "plugin" / "panel" / "surface.yaml").read_text(encoding="utf-8"))
            self.assertEqual(surface, {"kind": "web_surface", "id": p["project_id"], "title": "Weather panel", "entry": "index.html"})
            html = (proj / "plugin" / "panel" / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("{{", html)
            self.assertLessEqual(len(html.encode("utf-8")), 256 * 1024)
            # the very lint the Plugin Forge applies to a generated panel: no external script, no <base>
            from corvin_operator.skill_creator import plugin_creator as pc
            self.assertIsNone(pc._EXTERNAL_SCRIPT.search(html))
            self.assertIsNone(pc._BASE_TAG.search(html))
            claude = (proj / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("corvin plugin types", claude)
            # the scaffold's own test passes without CorvinOS installed (it skips the lifecycle test then) and with it
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(proj / "plugin" / "tests")],
                               capture_output=True, text=True, cwd=str(proj))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_every_template_title_plans_in_the_managed_workspace(self):
        """REVIEW-0068 #6: the shipped default storage is managed, where an id with a path-gate hint word is refused. A user who
        names the project after its template must get through; a typed hint word is refused with the word named."""
        with self._sandboxed() as (client, hdr, root):
            for tid, tpl in F.load_catalogue(_SRC).templates.items():
                with self.subTest(template=tid):
                    p = client.post(f"{_URL}/plan", json={"template": tid, "title": tpl.title, "storage": "managed"}, headers=hdr)
                    self.assertEqual(p.status_code, 200, f"{tid} ({tpl.title!r}): {p.text}")
            bad = client.post(f"{_URL}/plan", json={"template": "research-compute", "title": "Compute lab", "storage": "managed"},
                              headers=hdr)
            self.assertEqual(bad.status_code, 422, bad.text)
            self.assertEqual(bad.json()["detail"]["reason_class"], "hint_word")
            self.assertIn("'compute'", bad.json()["detail"]["message"])

    def test_acs_warns_about_the_worker_and_the_licence_it_cannot_verify(self):
        with self._sandboxed() as (c, hdr, root):
            from corvin_console import projects_service as svc
            with mock.patch.object(svc, "compute_worker_reachable", lambda tenant: False):
                p = c.post(f"{_URL}/plan", json={"template": "research-compute", "title": "Warn probe"}, headers=hdr).json()
                self.assertTrue(any("not reachable" in w for w in p["warnings"]), p["warnings"])
                self.assertTrue(any("licence tier" in w for w in p["warnings"]), p["warnings"])
                self.assertTrue(p["ready"], "a warning must not refuse the creation")
            with mock.patch.object(svc, "compute_worker_reachable", lambda tenant: True):
                p = c.post(f"{_URL}/plan", json={"template": "research-compute", "title": "Warn probe two"}, headers=hdr).json()
                self.assertFalse(any("not reachable" in w for w in p["warnings"]), p["warnings"])
                self.assertTrue(any("licence tier" in w for w in p["warnings"]))
                q = c.post(f"{_URL}/plan", json={"template": "video-engineering", "title": "No acs here"}, headers=hdr).json()
                self.assertFalse([w for w in q["warnings"] if "agentic compute" in w], "acs is off in this template")
                r = c.post(_URL, json={"plan_id": p["plan_id"]}, headers=hdr)
                self.assertEqual(r.status_code, 201, r.text)
                pid = p["project_id"]
                self.assertTrue(next(x for x in c.get(f"{_URL}/{pid}/health").json()["checks"] if x["id"] == "compute_worker")["ok"])
            with mock.patch.object(svc, "compute_worker_reachable", lambda tenant: False):
                h = c.get(f"{_URL}/{pid}/health").json()
                self.assertFalse(next(x for x in h["checks"] if x["id"] == "compute_worker")["ok"])
                self.assertFalse(h["ok"])

    def test_switching_acs_on_and_off_keeps_every_file_and_the_users_own_block(self):
        with self._sandboxed() as (c, hdr, root):
            p = self._create(c, hdr, "video-engineering", "Toggle probe")
            pid, proj = p["project_id"], root / p["project_id"]
            cl = proj / "CLAUDE.md"
            mine = "\n\nMine: keep this, äöü.\n"
            cl.write_text(cl.read_text(encoding="utf-8").replace("<!-- user:begin -->\n\n<!-- user:end -->",
                                                                 "<!-- user:begin -->" + mine + "<!-- user:end -->"), encoding="utf-8")
            r = c.put(f"{_URL}/{pid}/features", json={"set": {"acs": True}}, headers=hdr)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue((proj / ".mcp.json").is_file())
            self.assertIn("## Agentic compute", cl.read_text(encoding="utf-8"))
            r = c.put(f"{_URL}/{pid}/features", json={"set": {"acs": False}}, headers=hdr)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue((proj / ".mcp.json").is_file(), "switching off deleted a file")
            self.assertTrue((proj / ".corvin/forge/README.md").is_file())
            self.assertNotIn("## Agentic compute", cl.read_text(encoding="utf-8"))     # the generated section is gone after repair
            self.assertIn("<!-- user:begin -->" + mine + "<!-- user:end -->", cl.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

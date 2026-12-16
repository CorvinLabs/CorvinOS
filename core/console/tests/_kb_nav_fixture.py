"""Throwaway knowledge bases for the IDE-navigation tests (ADR-2352).

Never the operator's Corvin-Knowledge: the engine files (``kb.py``, ``kb_model.py``, ``kb_lib.py``) are COPIED from the
sibling checkout into a temp folder (the same pattern as ``test_corvin_knowledge_doc_route_e2e.py``), every entity is
created with the real ``kb.py new`` and every graph with the real ``kb.py index``.

* :func:`bound_kb` - a KB with the engine (the tenant's own KB, bound through ``CORVIN_KB_REPO`` in-process only);
* :func:`project_kb` - a registered project's ``docs/`` KB without an engine (indexed by the bound engine, like the console);
* :func:`register` - the sandboxed project registry of one tenant.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_corvin_knowledge_graph_panel_e2e import _KB_SCRIPTS  # noqa: E402

_SOURCES = ("sources:\n  - name: kb\n    root: .\n    writable: true\n    dirs:\n"
            "      decisions: decision\n      concepts: concept\n      kb/initiatives: initiative\n"
            "      kb/epics: epic\n      kb/tasks: task\n")
_GITIGNORE = "__pycache__/\n*.py[cod]\nkb/graph/\nkb/.lock\n.kb-cache/\nkb/.txn\nkb/.txn.tmp\n.kbw-*\n"


def engine_available() -> bool:
    return all((_KB_SCRIPTS / f).is_file() for f in ("kb.py", "kb_model.py", "kb_lib.py"))


def git_env() -> dict:
    env = dict(os.environ)
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.invalid")
    env.pop("CORVIN_KB_REPO", None)
    return env


def sh(*args, cwd=None) -> str:
    r = subprocess.run([str(a) for a in args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=git_env(), timeout=180)
    if r.returncode != 0:
        raise AssertionError(f"{args} -> {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r.stdout


class Kb:
    """One knowledge base folder, driven by an engine (its own or the bound one)."""

    def __init__(self, repo: Path, engine: Path) -> None:
        self.repo, self.engine = repo, engine

    def run(self, *args) -> dict:
        return json.loads(sh(sys.executable, self.engine, "--repo", self.repo, *args))

    def new(self, kind: str, title: str, *extra: str) -> dict:
        return self.run("new", kind, "--title", title, *extra)

    def index(self) -> None:
        sh(sys.executable, self.engine, "--repo", self.repo, "index")

    def file_of(self, ident: str) -> Path:
        for p in self.repo.rglob(f"{ident}-*.md"):
            if "graph" not in p.parts:
                return p
        raise AssertionError(f"no file for {ident}")

    def set_fields(self, ident: str, **fields) -> None:
        """Replace (or add) top-level frontmatter keys of an entity file - a hand edit, like an author's."""
        p = self.file_of(ident)
        text = p.read_text(encoding="utf-8")
        head, rest = text[3:].split("\n---", 1)
        lines = head.strip("\n").split("\n")
        out, skip = [], False
        for line in lines:
            key = line.split(":", 1)[0] if re.match(r"^[A-Za-z_]+:", line) else None
            if key is not None:
                skip = key in fields
            if not skip:
                out.append(line)
        for k, v in fields.items():
            out.append(f"{k}: {json.dumps(v)}")
        p.write_text("---\n" + "\n".join(out) + "\n---" + rest, encoding="utf-8")


def _init_repo(path: Path) -> None:
    (path / "kb" / "_meta").mkdir(parents=True, exist_ok=True)
    (path / "kb" / "_meta" / "sources.yaml").write_text(_SOURCES, encoding="utf-8")
    (path / "kb" / "audit.jsonl").write_text("", encoding="utf-8")
    (path / ".gitignore").write_text(_GITIGNORE, encoding="utf-8")
    sh("git", "init", "-q", "-b", "main", cwd=path)
    sh("git", "add", "-A", cwd=path)
    sh("git", "commit", "-q", "-m", "init", cwd=path)


def bound_kb(path: Path) -> Kb:
    """A KB with its own copied engine. Returns :class:`Kb` with ``ids`` filled by :func:`populate`."""
    (path / "scripts").mkdir(parents=True)
    for f in ("kb.py", "kb_model.py", "kb_lib.py"):
        (path / "scripts" / f).write_text((_KB_SCRIPTS / f).read_text(encoding="utf-8"), encoding="utf-8")
    _init_repo(path)
    return Kb(path, path / "scripts" / "kb.py")


def project_kb(root: Path, pid: str, tenant: str, engine: Path) -> Kb:
    """A project folder (``project.yaml`` with the KB feature on) whose ``docs/`` is a KB without an engine."""
    root.mkdir(parents=True)
    (root / "project.yaml").write_text(f"schema: 1\nid: {pid}\ntenant: {tenant}\nfeatures:\n  kb: true\n", encoding="utf-8")
    docs = root / "docs"
    docs.mkdir()
    _init_repo(docs)
    return Kb(docs, engine)


def register(home: Path, tenant: str, projects: list) -> None:
    reg = home / "tenants" / tenant / "projects" / "registry.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"schema": 1, "projects": [
        {"id": pid, "path": str(p), "template": "test@1", "added_at": "2026-12-16T00:00:00Z"} for pid, p in projects]}),
        encoding="utf-8")


def populate(kb: Kb) -> dict:
    """The entities every navigation test relies on. Returns their ids/uids."""
    base = kb.new("decision", "Navigation base decision")
    dep = kb.new("decision", "Navigation dependent decision")
    con = kb.new("concept", "Navigation concept")
    ini = kb.new("initiative", "Navigation initiative")
    epi = kb.new("epic", "Navigation epic", "--initiative", ini["id"])
    task = kb.new("task", "Navigation task", "--epic", epi["id"])
    kb.set_fields(base["id"], paths=["core/console/corvin_console/kb_nav_index.py", "core/plugins/", "scripts/*.py",
                                     "repo:Corvin-Marketplace/plugins/buildin/integration/ide_chat/**"],
                  docs=["docs/claude-ref/layer-plugins.md"], commits=["c836f779b"], renumbered_from=["ADR-0999"])
    kb.set_fields(dep["id"], depends_on=[base["id"]], supersedes=[],
                  links=[{"rel": "depends_on", "to": base["id"]}, {"rel": "implements", "to": con["id"]}],
                  paths=["core/console/corvin_console/routes/plugins_corvin_knowledge_api.py"])
    kb.set_fields(con["id"], paths=["core/console/tests/**"])
    kb.set_fields(task["id"], done_evidence={"call_site": "core/console/corvin_console/kb_nav_index.py",
                                             "e2e_test": "core/console/tests/test_kb_nav_anchors_e2e.py",
                                             "commit": "c836f779b0000000000000000000000000000000",
                                             "exit_code": "0", "repo": "CorvinOS"})
    kb.index()
    return {"base": base, "dep": dep, "concept": con, "initiative": ini, "epic": epi, "task": task}


def rewrite_graph_path(kb: Kb, ident: str, new_path: str) -> None:
    p = kb.repo / "kb" / "graph" / "entities.jsonl"
    rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    for r in rows:
        if r.get("id") == ident:
            r["path"] = new_path
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def chain_records(home: Path, tenant: str, event: str) -> list:
    chain = home / "tenants" / tenant / "global" / "forge" / "audit.jsonl"
    if not chain.is_file():
        return []
    out = []
    for line in chain.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("event_type") == event or rec.get("event") == event:
            out.append(rec)
    return out


def chain_path(home: Path, tenant: str) -> Path:
    return home / "tenants" / tenant / "global" / "forge" / "audit.jsonl"


# ── shared test base ──────────────────────────────────────────────────────────────────────────────────────

import contextlib  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402

URL = "/v1/console/plugins/corvin-knowledge"
TENANT_A, TENANT_B = "_default", "tenantb"


@unittest.skipUnless(engine_available(), "needs the Corvin-Knowledge engine files next to CorvinOS (copied, never written)")
class NavCase(unittest.TestCase):
    """Tenant A (``_default``, the operator tenant) owns the bound KB (``corvin``) and project ``alpha``; tenant B owns
    project ``beta``. Built once per class with the real engine; every test gets a fresh sandbox home."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="kb-nav-"))
        cls.bound = bound_kb(cls.tmp / "bound")
        cls.ids = populate(cls.bound)
        cls.alpha_root = cls.tmp / "projects" / "alpha"
        cls.alpha = project_kb(cls.alpha_root, "alpha", TENANT_A, cls.bound.engine)
        cls.alpha_ids = {"d": cls.alpha.new("decision", "Alpha project decision")}
        cls.alpha.set_fields(cls.alpha_ids["d"]["id"], paths=["src/alpha.py"])
        cls.beta_root = cls.tmp / "projects" / "beta"
        cls.beta = project_kb(cls.beta_root, "beta", TENANT_B, cls.bound.engine)
        cls.beta_ids = {"d": cls.beta.new("decision", "Beta tenant secret decision")}
        cls.beta.set_fields(cls.beta_ids["d"]["id"], paths=["src/beta_only.py"])
        # tenant B has no bound KB of its own, so the console has no engine to index beta with: indexed here, as the
        # projector of an install with an engine would have done
        cls.beta.index()
        cls.alpha.index()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @contextlib.contextmanager
    def sandbox(self):
        """``(clients, home)``: real console router, real sessions of both tenants, sandboxed home and chain."""
        from test_admin_route import _sandbox  # noqa: PLC0415

        root = Path(tempfile.mkdtemp(dir=self.tmp))
        with _sandbox(root, tenants=(TENANT_A, TENANT_B)) as (_c, _csrf, home, clients):
            register(home, TENANT_A, [("alpha", self.alpha_root)])
            register(home, TENANT_B, [("beta", self.beta_root)])
            with mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(self.bound.repo)}):
                yield clients, home

    def anchors(self, client, project="corvin", **headers):
        return client.get(f"{URL}/anchors", params={"project": project}, headers=headers)

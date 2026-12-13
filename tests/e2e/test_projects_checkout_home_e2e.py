"""A source checkout that holds its own, git-ignored Corvin home can be adopted as a project (ADR-2321 amendment 2026-12-13).

Operator report: opening the folder ``CorvinOS`` (a checkout whose repo-local ``CORVIN_HOME`` is ``<checkout>/.corvin``) and pressing
"Set up project" in the IDE answered "This is Corvin's own data; projects cannot live here.". The rule (check 5) refused every target
that is inside, equal to or ABOVE a Corvin home. The amendment keeps all three refusals except one: ADOPTING a git work tree whose
Corvin home lies strictly inside it, is ignored by git and holds no tracked file (nothing of it can ever be committed).

Layer 1 (this class, real HTTP): the console's adopt route, real git, real filesystem, sandboxed HOME/CORVIN_HOME. The home of the
checkout is added to the rule's list of homes (the sandbox home must stay where the console reads its sessions).
Layer 2 (``RealEnvironment``): a child process with the REAL ``CORVIN_HOME=<checkout>/.corvin`` - no mock at all.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "core" / "console" / "tests"))
from test_projects_location_e2e import LocationBase, _URL  # noqa: E402

REPO = HERE.parents[1]
_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run([*_GIT, *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout


def _checkout(root: Path, *, ignore: bool, track_inside: bool = False, via: str = "gitignore") -> Path:
    """A git work tree at *root* with a repo-local ``.corvin`` folder; ``via`` = where the ignore rule lives."""
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    (root / "main.py").write_text("print('hi')\n")
    (root / ".corvin" / "tenants" / "_default").mkdir(parents=True)
    (root / ".corvin" / "tenants" / "_default" / "audit.jsonl").write_text("{}\n")
    if ignore and via == "gitignore":
        (root / ".gitignore").write_text(".corvin/\n")
    elif ignore and via == "exclude":                      # .git/info/exclude: local, not part of the project
        (root / ".git" / "info").mkdir(exist_ok=True)
        (root / ".git" / "info" / "exclude").write_text(".corvin/\n")
    _git(root, "add", "-A")
    if track_inside:
        _git(root, "add", "-f", ".corvin/tenants/_default/audit.jsonl")
    _git(root, "commit", "-q", "-m", "init")
    return root


class CheckoutHome(LocationBase):
    def _adopt(self, c, loc: Path):
        return c.own.post(f"{_URL}/adopt", json={"location": str(loc)}, headers=c.h)

    def _with_home(self, home: Path):
        from core.projects import registry
        real = registry._corvin_homes
        return mock.patch.object(registry, "_corvin_homes", lambda: [*real(), home])

    def test_a_checkout_with_an_ignored_home_is_adopted_and_the_home_is_never_committed(self):
        with self._ctx() as c:
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "CorvinOS", ignore=True)
            with self._with_home(repo / ".corvin"):
                r = self._adopt(c, repo)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertTrue((repo / "project.yaml").is_file())
            committed = _git(repo, "ls-files").split()
            self.assertNotIn(".corvin/tenants/_default/audit.jsonl", committed)
            self.assertFalse([p for p in committed if p.startswith(".corvin/")], committed)

    def test_the_same_checkout_without_the_ignore_is_still_refused(self):
        with self._ctx() as c:
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "Unignored", ignore=False)
            from core.projects import registry
            with self._with_home(repo / ".corvin"):
                r = self._adopt(c, repo)
            self.assertEqual(r.status_code, 422, r.text)
            d = r.json()["detail"]
            self.assertEqual(d["reason_class"], "corvin_home")
            self.assertEqual(d["message"], registry.ABOVE_HOME_SENTENCE)
            self.assertFalse((repo / "project.yaml").exists())

    def test_a_tracked_file_inside_the_home_is_refused(self):
        with self._ctx() as c:
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "Tracked", ignore=True, track_inside=True)
            with self._with_home(repo / ".corvin"):
                r = self._adopt(c, repo)
            self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(r.json()["detail"]["reason_class"], "corvin_home")
            self.assertFalse((repo / "project.yaml").exists())

    def test_a_folder_that_is_not_a_git_work_tree_is_refused(self):
        with self._ctx() as c:
            t = Path(os.environ["HOME"])
            plain = t / "code" / "Plain"
            (plain / ".corvin").mkdir(parents=True)
            (plain / ".gitignore").write_text(".corvin/\n")
            with self._with_home(plain / ".corvin"):
                r = self._adopt(c, plain)
            self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(r.json()["detail"]["reason_class"], "corvin_home")

    def test_the_home_itself_and_anything_inside_it_stay_refused_for_adopt_and_create(self):
        from core.projects import registry
        with self._ctx() as c:
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "CorvinOS", ignore=True)
            home = repo / ".corvin"
            with self._with_home(home):
                for target in (home, home / "tenants", home / "tenants" / "_default"):
                    for purpose in ("adopt", "create"):
                        with self.assertRaises(registry.ProjectPathError) as cm:
                            registry.validate_location("_default", str(target), purpose=purpose)
                        self.assertEqual(cm.exception.reason_class, "corvin_home", (target, purpose))
                # the ignored-home exception is for ADOPT only: a NEW project in the checkout is not offered it
                with self.assertRaises(registry.ProjectPathError) as cm:
                    registry.validate_location("_default", str(repo), purpose="create")
                self.assertEqual(cm.exception.reason_class, "corvin_home")

    def test_a_dot_git_file_is_never_trusted(self):
        """A `.git` FILE (a worktree, a submodule) points at a git directory elsewhere; its ignore rules are not this folder's."""
        from core.projects import registry
        with self._ctx():
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "Pointer", ignore=True)
            elsewhere = t / "code" / "Pointer-gitdir"
            os.rename(repo / ".git", elsewhere)
            (repo / ".git").write_text(f"gitdir: {elsewhere}\n")
            with self._with_home(repo / ".corvin"):
                with self.assertRaises(registry.ProjectPathError) as cm:
                    registry.validate_location("_default", str(repo), purpose="adopt")
                self.assertEqual(cm.exception.reason_class, "corvin_home")

    def test_a_home_that_is_a_link_out_of_the_checkout_is_refused(self):
        from core.projects import registry
        if os.name == "nt":
            self.skipTest("symlink creation needs privileges on Windows")
        with self._ctx():
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "Out", ignore=True)
            real = t / "code" / "Out-real-home"
            real.mkdir()
            (real / "audit.jsonl").write_text("{}\n")
            for child in (repo / ".corvin").rglob("*"):
                pass
            shutil.rmtree(repo / ".corvin")
            os.symlink(real, repo / ".corvin", target_is_directory=True)
            with self._with_home(repo / ".corvin"):
                with self.assertRaises(registry.ProjectPathError) as cm:
                    registry.validate_location("_default", str(repo), purpose="adopt")
                self.assertEqual(cm.exception.reason_class, "corvin_home")

    def test_only_a_gitignore_of_the_checkout_counts_not_a_local_exclude(self):
        from core.projects import registry
        with self._ctx():
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "Local", ignore=True, via="exclude")
            with self._with_home(repo / ".corvin"):
                with self.assertRaises(registry.ProjectPathError) as cm:
                    registry.validate_location("_default", str(repo), purpose="adopt")
                self.assertEqual(cm.exception.reason_class, "corvin_home")

    def test_nothing_below_a_corvin_folder_is_ever_committed_even_if_the_gitignore_is_emptied_later(self):
        """The guarantee must not rest on one line of a file the assistant can edit: Save and the autosave leave `.corvin/**` out."""
        from corvin_console import project_team
        with self._ctx():
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "Later", ignore=True)
            (repo / ".gitignore").write_text("")                      # the rule is gone
            left = project_team._left_out(repo, [".corvin/tenants/_default/audit.jsonl", "main.py"])
            self.assertEqual([x["path"] for x in left], [".corvin/tenants/_default/audit.jsonl"])
            self.assertIn("never committed", left[0]["reason"])
            self.assertIsNone(project_team._stays_here(repo, "main.py"))
            self.assertIsNotNone(project_team._stays_here(repo, "a/.corvin/x"))

    def test_a_linked_dot_git_is_never_trusted(self):
        from core.projects import registry
        if os.name == "nt":
            self.skipTest("symlink creation needs privileges on Windows")
        with self._ctx():
            t = Path(os.environ["HOME"])
            repo = _checkout(t / "code" / "Linked", ignore=True)
            real_git = t / "code" / "Linked-git"
            os.rename(repo / ".git", real_git)
            os.symlink(real_git, repo / ".git", target_is_directory=True)
            with self._with_home(repo / ".corvin"):
                with self.assertRaises(registry.ProjectPathError) as cm:
                    registry.validate_location("_default", str(repo), purpose="adopt")
                self.assertEqual(cm.exception.reason_class, "corvin_home")


class RealEnvironment(unittest.TestCase):
    """Layer 2: a child process whose ``CORVIN_HOME`` really is ``<checkout>/.corvin`` - the operator's layout, no mock."""

    def _ask(self, repo: Path, home_dir: Path, purpose: str) -> dict:
        code = textwrap.dedent("""
            import json, sys
            from core.projects import registry
            try:
                p = registry.validate_location("_default", sys.argv[1], purpose=sys.argv[2])
                print(json.dumps({"ok": True, "path": str(p)}))
            except registry.ProjectPathError as e:
                print(json.dumps({"ok": False, "reason_class": e.reason_class, "message": str(e)}))
        """)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CORVIN_", "FORGE_"))}
        env.update({
            "HOME": str(home_dir), "USERPROFILE": str(home_dir), "XDG_DATA_HOME": str(home_dir / "data"),
            "XDG_CONFIG_HOME": str(home_dir / "cfg"), "CORVIN_HOME": str(repo / ".corvin"),
            "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8",
        })
        r = subprocess.run([sys.executable, "-I", "-c", code, str(repo), purpose], capture_output=True, text=True, timeout=120,
                           env=env, cwd=str(home_dir))
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_the_operators_layout_is_accepted_for_adopt_and_refused_without_the_ignore(self):
        with tempfile.TemporaryDirectory() as td:
            home_dir = Path(td) / "user"
            home_dir.mkdir()
            good = _checkout(home_dir / "projects" / "CorvinOS", ignore=True)
            ok = self._ask(good, home_dir, "adopt")
            self.assertTrue(ok["ok"], ok)
            self.assertEqual(Path(ok["path"]).resolve(), good.resolve())
            bad = _checkout(home_dir / "projects" / "NoIgnore", ignore=False)
            no = self._ask(bad, home_dir, "adopt")
            self.assertFalse(no["ok"])
            self.assertEqual(no["reason_class"], "corvin_home")
            self.assertIn(".gitignore", no["message"])
            created = self._ask(good, home_dir, "create")
            self.assertFalse(created["ok"], "create is never offered the exception")
            self.assertEqual(created["reason_class"], "corvin_home")


if __name__ == "__main__":
    unittest.main()

"""ADR-2346 through the console's real adopt route: a project.yaml that names another knowledge-base folder is refused BEFORE anything is
registered, with a sentence the IDE can show; the default (and a project.yaml with no kb section) is adopted as before.

Real HTTP (the console app), real filesystem, sandboxed HOME/CORVIN_HOME (``LocationBase``).
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "core" / "console" / "tests"))
from test_projects_location_e2e import LocationBase, _URL  # noqa: E402


def _folder_with_manifest(root: Path, pid: str, kb: str | None) -> Path:
    root.mkdir(parents=True)
    (root / "main.py").write_text("print('hi')\n")
    text = f"schema: 1\nid: {pid}\ntitle: App {pid}\n" + (f"kb:\n  folder: {kb}\n" if kb is not None else "")
    (root / "project.yaml").write_text(text)
    return root


class KbFolder(LocationBase):
    def _adopt(self, c, loc: Path):
        return c.own.post(f"{_URL}/adopt", json={"location": str(loc)}, headers=c.h)

    def test_another_folder_is_refused_before_anything_is_registered(self):
        with self._ctx() as c:
            loc = _folder_with_manifest(Path(os.environ["HOME"]) / "code" / "with-own-docs", "with-own-docs", ".corvin-kb")
            r = self._adopt(c, loc)
            self.assertGreaterEqual(r.status_code, 400, r.text)
            self.assertLess(r.status_code, 500, r.text)
            self.assertIn("not supported yet", r.text)
            self.assertNotIn("ADR-", r.text, "shipped text carries no ADR ids")
            listed = c.own.get(_URL, headers=c.h).json()
            ids = [p.get("id") for p in (listed.get("projects", listed) if isinstance(listed, dict) else listed)]
            self.assertNotIn("with-own-docs", ids, "nothing was registered")

    def test_a_path_as_folder_is_refused(self):
        with self._ctx() as c:
            loc = _folder_with_manifest(Path(os.environ["HOME"]) / "code" / "escape", "escape", "../outside")
            r = self._adopt(c, loc)
            self.assertGreaterEqual(r.status_code, 400, r.text)
            self.assertIn("kb.folder", r.text)

    def test_the_default_folder_and_no_kb_section_are_adopted_as_before(self):
        with self._ctx() as c:
            home = Path(os.environ["HOME"]) / "code"
            for pid, kb in (("plain-default", None), ("explicit-docs", "docs")):
                r = self._adopt(c, _folder_with_manifest(home / pid, pid, kb))
                self.assertEqual(r.status_code, 201, r.text)
                self.assertEqual(r.json().get("id"), pid)


if __name__ == "__main__":
    unittest.main()

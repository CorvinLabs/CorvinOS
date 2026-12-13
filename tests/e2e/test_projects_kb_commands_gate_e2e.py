"""The knowledge-base command sheet of a new project runs through the REAL path gate (measured 2026-12-13).

Before: ``.corvin/local/kb-commands.md`` told the assistant to define ``kb() { python3 '<engine>' --repo '<docs>' "$@"; }``. The path gate
recognises the pinned ``kb.py`` only as one plain command, so that helper - and any quoted engine path - was refused ("AST gate blocked
Python execution"): the assistant could not run ``kb`` in a project at all. Now every line of the sheet is one complete plain command.

The gate is the unmodified hook, started as a real subprocess with a sandboxed CORVIN_HOME, XDG_CONFIG_HOME and anchor key
(a test never writes the live audit chain). The test needs the pinned engine at its pinned path, so it skips where that is absent.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
GATE = REPO / "corvin_operator" / "voice" / "hooks" / "path_gate.py"
ENGINE = Path("/home/shumway/projects/Corvin-Knowledge/scripts/kb.py")


def _gate(command: str, tmp: Path) -> tuple[int, str]:
    key = tmp / "anchor.key"
    if not key.exists():
        key.write_text("k" * 32)
        os.chmod(key, 0o600)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp), "CORVIN_HOME": str(tmp / "home"), "XDG_CONFIG_HOME": str(tmp / "xdg"),
           "CORVIN_AUDIT_ANCHOR_KEY": str(key), "CORVIN_TENANT_ID": "_default"}
    (tmp / "home").mkdir(exist_ok=True)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp), "session_id": "kb-sheet"}
    r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=120, cwd=str(tmp))
    return r.returncode, r.stderr.strip()[:200]


@unittest.skipUnless(ENGINE.is_file(), "needs the pinned knowledge-base engine at its pinned path")
class KbCommandSheet(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(REPO))

    def _commands(self, docs: str) -> list[str]:
        from core.projects import fragments
        text = fragments._kb_commands({"paths.kb_engine": str(ENGINE), "paths.docs": docs}).decode()
        block = re.search(r"```bash\n(.*?)```", text, re.S).group(1)
        return [ln for ln in block.splitlines() if ln.strip()]

    def test_every_line_of_the_sheet_is_accepted_by_the_real_gate(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            docs = tmp / "proj" / "docs"
            docs.mkdir(parents=True)
            lines = self._commands(str(docs))
            self.assertEqual(len(lines), 5, lines)
            for ln in lines:
                self.assertNotIn("()", ln)
                self.assertTrue(ln.startswith(("python3 ", "python ")), ln)
                cmd = ln.replace("<words>", "x").replace("in_progress|blocked|done|cancelled", "in_progress")
                rc, err = _gate(cmd, tmp)
                self.assertEqual(rc, 0, (cmd, err))

    def test_the_old_function_form_is_what_the_gate_refused(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            docs = tmp / "proj" / "docs"
            docs.mkdir(parents=True)
            old = f"kb() {{ python3 '{ENGINE}' --repo '{docs}' \"$@\"; }}; kb find x"
            rc, err = _gate(old, tmp)
            self.assertEqual(rc, 2, "the function form must stay refused: if this passes the sheet may use it again")
            self.assertIn("AST gate", err)

    def test_a_path_with_a_space_is_quoted_and_the_sheet_says_what_to_do(self):
        from core.projects import fragments
        text = fragments._kb_commands({"paths.kb_engine": str(ENGINE), "paths.docs": "/home/u/My Projects/x/docs"}).decode()
        self.assertIn("--repo '/home/u/My Projects/x/docs'", text)
        self.assertIn("no spaces", text)

    def test_a_hostile_folder_name_stays_text(self):
        from core.projects import fragments
        text = fragments._kb_commands({"paths.kb_engine": "C:/eng/kb.py", "paths.docs": "C:/p/x$(echo INJECTED)'q/docs"}).decode()
        self.assertIn("--repo 'C:/p/x$(echo INJECTED)'\\''q/docs'", text)

    def test_the_interpreter_is_python_on_windows_and_python3_elsewhere(self):
        from unittest import mock

        from core.projects import fragments
        for name, want in (("nt", "python "), ("posix", "python3 ")):
            with mock.patch.object(fragments.os, "name", name):
                text = fragments._kb_commands({"paths.kb_engine": "/e/kb.py", "paths.docs": "/p/docs"}).decode()
            first = re.search(r"```bash\n(.*?)\n", text, re.S).group(1)
            self.assertTrue(first.startswith(want), (name, first))


if __name__ == "__main__":
    unittest.main()

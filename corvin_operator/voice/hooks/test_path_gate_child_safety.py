"""The Child Safety policy store and the extension hooks are not writable by the agent (a protected person
must not be able to ask the agent to undo their own restrictions). Every denied case has an allowed control.

Plain unittest, so it runs under pytest and ``python -m unittest`` alike."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

_HOOK = Path(__file__).resolve().parent
if str(_HOOK) not in sys.path:
    sys.path.insert(0, str(_HOOK))

import path_gate as pg  # type: ignore  # noqa: E402

HOME = Path.home() / ".corvin"
STATE = str(HOME / "tenants" / "_default" / "child_safety" / "state.json")
HOOK = str(HOME / "tenants" / "_default" / "extensions" / "corvinlabs.guardian" / "hooks" / "tool_gate.py")
MARKER = str(HOME / "tenants" / "_default" / "extensions" / "corvinlabs.guardian" / ".enabled")
CONTROL = str(HOME / "tenants" / "_default" / "notes" / "state.json")


def _write(path: str) -> tuple[bool, str]:
    return pg.check({"tool_name": "Write", "tool_input": {"file_path": path, "content": "x"}})


def _bash(cmd: str) -> tuple[bool, str]:
    return pg.check({"tool_name": "Bash", "tool_input": {"command": cmd}})


class ChildSafetyStoresAreProtected(unittest.TestCase):
    def test_write_tool_is_denied(self):
        for path in (STATE, HOOK, MARKER):
            with self.subTest(path=path):
                self.assertFalse(_write(path)[0])

    def test_control_path_is_allowed(self):
        self.assertTrue(_write(CONTROL)[0])

    def test_shell_writes_are_denied(self):
        for cmd in (f'echo "{{}}" > "{STATE}"', f'rm "{MARKER}"', f'sed -i s/enabled/x/ "{STATE}"'):
            with self.subTest(cmd=cmd):
                self.assertFalse(_bash(cmd)[0])

    # No shell control case: every shell write under ~/.corvin is already denied by the broader forge rule, so an
    # "allowed" shell path would prove nothing about Child Safety. The Write-tool cases above are the specific ones
    # (before this change `Write` to child_safety/state.json and extensions/** was ALLOWED).


if __name__ == "__main__":
    unittest.main()

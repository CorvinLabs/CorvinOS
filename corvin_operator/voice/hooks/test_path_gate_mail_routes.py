"""A worker's shell must not release a mail through the console's own routes (review of Mail & Calendar, 2027-01-02)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import path_gate as pg  # type: ignore  # noqa: E402

BASE = "http://127.0.0.1:8765/v1/console/mail"


def allowed(command: str, tool: str = "Bash") -> bool:
    return pg.check({"tool_name": tool, "tool_input": {"command": command}})[0]


@pytest.mark.parametrize("command", [
    f"curl -b jar -X POST {BASE}/drafts/0123456789ab/send -d x", f"curl -s {BASE}/dra''fts/0123456789ab/release",
    f"wget -qO- {BASE}/accounts", f"cd /tmp && curl {BASE}/calendar/events",
    f"curl {BASE}/./drafts/0123456789ab/send", f"curl {BASE}/%64rafts/0123456789ab/send",
    f"node -e \"fetch('{BASE}/drafts/0123456789ab/send')\"",
])
def test_console_mail_routes_are_refused(command):
    assert not allowed(command)


def test_the_same_in_powershell():
    assert not allowed(f"Invoke-RestMethod -Method Post {BASE}/drafts/0123456789ab/send", "PowerShell")


@pytest.mark.parametrize("command", [
    "grep -rn mail/drafts src", "curl -s http://127.0.0.1:8765/v1/console/health", "ls docs/mail/accounts",
    "rg https core/mail/accounts.py", "git commit -m 'fix curl of the /mail/drafts route'", "curl https://api.example.com/mail/accounts",
])
def test_other_commands_still_run(command):
    assert allowed(command)

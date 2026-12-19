"""corvin-ide MCP server: lets the assistant steer the IDE (VS Code ...) its chat is open in.

A thin loopback client: the console holds the chat socket the IDE is connected to, so this subprocess asks
``POST /v1/console/ide/act`` and the console relays to the IDE, which checks its own ``corvinos.ide.control``
setting and, for changing/dangerous actions, asks its person. Auth is the per-turn token (``CORVIN_IDE_TOKEN``)
sent as ``X-Corvin-Ide-Token``; it names the chat, so a turn can only reach its own IDE.
"""
from __future__ import annotations

import json
import os
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

_HTTP_TIMEOUT = 170.0  # the IDE may park an approval prompt for its person (console waits up to 150 s)
_DEFAULT_BASE_URL = "http://127.0.0.1:8765"

mcp = FastMCP("corvin-ide")


def _call(method: str, path: str, body: dict | None = None) -> dict[str, Any]:
    token = os.environ.get("CORVIN_IDE_TOKEN", "").strip()
    if not token:
        return {"ok": False, "error": "IDE control is only available from a console chat whose IDE is connected. Do not retry."}
    base = (os.environ.get("CORVIN_IDE_BASE_URL") or _DEFAULT_BASE_URL).rstrip("/")
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT) as c:
            r = c.request(method, base + path, headers={"X-Corvin-Ide-Token": token}, json=body)
    except httpx.TransportError as e:
        return {"ok": False, "error": f"could not reach the console: {e}"}
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except Exception:  # noqa: BLE001
            detail = None
        return {"ok": False, "error": str(detail) if detail else f"HTTP {r.status_code}"}
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "unreadable answer"}


@mcp.tool()
def ide_actions() -> str:
    """List the IDE actions this chat's IDE currently offers (depends on its corvinos.ide.control setting)."""
    return json.dumps(_call("GET", "/v1/console/ide/status"), ensure_ascii=False)


@mcp.tool()
def ide_run(action: str, args: dict | None = None) -> str:
    """Run one IDE action, e.g. ide.info, editor.active, tabs.list, diagnostics, file.read {path,startLine,endLine},
    file.open {path,line}, view.show, layout.sidebar, layout.panel, decision.layout, browser.watch (shows the agent's
    corvin-browser session inside the IDE), edit.replace {path,find,replace} (asks the user), terminal.run {command}
    and command.run {command,args} (always ask the user). Call ide_actions first to see what is allowed. The user
    may decline: then ok is false and you must not retry the same thing."""
    return json.dumps(_call("POST", "/v1/console/ide/act", {"action": action, "args": args or {}}), ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()

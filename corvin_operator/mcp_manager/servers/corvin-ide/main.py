"""corvin-ide MCP server: lets the assistant steer the IDE (VS Code ...) its chat is open in.

A thin loopback client: the console holds the chat socket the IDE is connected to, so this subprocess asks
``POST /v1/console/ide/act`` and the console relays to the IDE, which checks its own ``corvinos.ide.control``
setting and, for changing/dangerous actions, asks its person. Auth is the per-turn token (``CORVIN_IDE_TOKEN``)
sent as ``X-Corvin-Ide-Token``; it names the chat, so a turn can only reach its own IDE.

Autonomous IDE control (ADR-2369): when the person armed it in VS Code (a level from ``corvinos.ide.autonomy``, for one chat
and a bounded time), some actions run without a question; the answer then carries ``mode: "autonomous"``. No level lets
the assistant send a chat message, rate, consent, install or license anything, run a terminal or a command unasked, or
touch a frame window or a sensitive field - such a request is refused (``mode: "refused"``) or asked as usual.
"""
from __future__ import annotations

import json
import os
from typing import Any

import httpx
try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # mcp 2.x renamed FastMCP to MCPServer (the installed runtime carries mcp 2.4; the server died at import)
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore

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
    """Run one action in the IDE (VS Code) this chat is open in. Call ide_actions first: only what it lists is allowed now.

    Look: ide.info; editor.active; tabs.list; diagnostics {path?}; file.read {path, startLine?, endLine?} (unsaved text included).
    Arrange: file.open {path, line?, col?, endLine?}; view.show {view: explorer|search|git|debug|extensions|problems|terminal|output|chat|decision};
    layout.sidebar {side: left|right, open?}; layout.panel {open?}; decision.layout {to: tab|window|dock};
    browser.watch (shows your corvin-browser session live in the IDE; it also opens by itself when you use that browser).
    Plugin windows: surface.open {plugin, place?}; surface.focus {plugin}; surface.close {plugin}.
    Inside an OPEN plugin window, declared elements only (ADR-2367) - call surface.read {plugin} first: it lists the fields, buttons and
    tool elements with their ids, whether each is controllable, and the window's rev (a field marked sensitive shows only whether it is
    filled). Then: surface.fill {plugin, element, value, rev} sets a field (nothing is sent); surface.press {plugin, action, rev} presses
    a button - the window's action runs exactly as on a click, a chat prompt lands in the chat's input box for the user to send;
    surface.tool {plugin, element, op, args?, rev} runs an operation a tool element offers (sketch: get, load {drawing}, clear, undo).
    Every fill, press and changing tool operation is asked in VS Code first. A changed rev means the window changed: read it again.
    Never available: frame windows, the rating, the AI notice, dialogs, the chat's own input and send.
    Change, after the user says yes: edit.replace {path, startLine, endLine, text} replaces whole lines (1-based, inclusive) and does not save.
    Run, after a yes each time: terminal.run {command} (one line, at most 1000 characters, output is not returned); command.run {id, args?: array}.
    Paths are relative to the open folder. If the user declines, ok is false: do not ask again for the same thing."""
    return json.dumps(_call("POST", "/v1/console/ide/act", {"action": action, "args": args or {}}), ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()

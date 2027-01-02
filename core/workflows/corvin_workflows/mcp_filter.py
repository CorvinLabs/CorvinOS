"""stdio MCP filter: a workflow node sees and calls only the tools it was granted.

The CLI's own allow/deny lists are not enough - an operator's settings may allow a whole server.
This process sits between the CLI and one server and enforces the grant itself.

    python mcp_filter.py tool_a,tool_b -- <server command...>

Two rules go beyond the name: a step may execute only tools it created over this connection (or was granted by
name), never any registered tool; and it never replaces one. ``scope`` is dropped, because every scope has its own
registry and the server looks in its root first: a tool created in another scope under a taken name would have
passed the check while the EXISTING tool ran (adversarial review, 2027-01-02).
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import Any

CREATE, EXECUTE = "forge_tool", "forge_exec"


def check_call(params: dict[str, Any], allowed: set[str], created: set[str]) -> str | None:
    """Reason to refuse a tools/call, or None. May tighten ``params`` in place."""
    name = params.get("name")
    args = params.get("arguments")
    if name not in allowed:
        return f"tool {name!r} is not granted to this workflow step"
    if name == CREATE and isinstance(args, dict):
        if args.get("overwrite"):
            return "a workflow step may not overwrite an existing tool; choose another name"
        args.pop("overwrite", None)
        args.pop("scope", None)
    if name == EXECUTE:
        target = args.get("name") if isinstance(args, dict) else None
        if target not in created and target not in allowed:
            return f"a workflow step may only run tools it created itself or was granted by name, not {target!r}"
    return None


def main(argv: list[str]) -> int:
    allowed = set(argv[0].split(","))
    command = argv[argv.index("--") + 1:]
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    out_lock = threading.Lock()
    created: set[str] = set()
    creating: dict[str, str] = {}  # request id -> tool name, until the server confirms it

    def send(line: bytes) -> None:
        with out_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    def from_server() -> None:
        for line in child.stdout:  # type: ignore[union-attr]
            try:
                msg = json.loads(line)
                result = msg.get("result")
                name = creating.pop(json.dumps(msg.get("id")), None) if "id" in msg else None
                if name and isinstance(result, dict) and not result.get("isError"):
                    created.add(name)
                if isinstance(result, dict) and isinstance(result.get("tools"), list):
                    result["tools"] = [t for t in result["tools"] if t.get("name") in allowed]
                    line = (json.dumps(msg) + "\n").encode()
            except (ValueError, AttributeError):
                pass
            send(line)

    reader = threading.Thread(target=from_server, daemon=True)
    reader.start()
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
        except ValueError:
            continue  # never pass on what cannot be checked
        if not isinstance(msg, dict):
            continue  # a batch would slip past the check below
        if msg.get("method") == "tools/call":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            refusal = check_call(params, allowed, created)
            if refusal:
                send((json.dumps({"jsonrpc": "2.0", "id": msg.get("id"),
                                  "error": {"code": -32601, "message": refusal}}) + "\n").encode())
                continue
            if params.get("name") == CREATE and isinstance(params.get("arguments"), dict):
                creating[json.dumps(msg.get("id"))] = str(params["arguments"].get("name"))
        child.stdin.write((json.dumps(msg) + "\n").encode())  # type: ignore[union-attr]
        child.stdin.flush()  # type: ignore[union-attr]
    child.stdin.close()  # type: ignore[union-attr]
    child.wait(timeout=30)
    reader.join(timeout=5)
    return child.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

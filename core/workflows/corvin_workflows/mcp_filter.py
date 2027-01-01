"""stdio MCP filter: a workflow node sees and calls only the tools it was granted.

The CLI's own allow/deny lists are not enough - an operator's settings may allow ``mcp__forge__*``
wholesale. This process sits between the CLI and one server and enforces the grant itself.

    python mcp_filter.py tool_a,tool_b -- <server command...>
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading


def main(argv: list[str]) -> int:
    allowed = set(argv[0].split(","))
    command = argv[argv.index("--") + 1:]
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    out_lock = threading.Lock()

    def send(line: bytes) -> None:
        with out_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    def from_server() -> None:
        for line in child.stdout:  # type: ignore[union-attr]
            try:
                msg = json.loads(line)
                tools = msg["result"]["tools"]
                msg["result"]["tools"] = [t for t in tools if t.get("name") in allowed]
                line = (json.dumps(msg) + "\n").encode()
            except (ValueError, KeyError, TypeError):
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
            name = (msg.get("params") or {}).get("name")
            if name not in allowed:
                send((json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "error": {
                    "code": -32601, "message": f"tool {name!r} is not granted to this workflow step"}}) + "\n").encode())
                continue
        child.stdin.write((json.dumps(msg) + "\n").encode())  # type: ignore[union-attr]
        child.stdin.flush()  # type: ignore[union-attr]
    child.stdin.close()  # type: ignore[union-attr]
    child.wait(timeout=30)
    reader.join(timeout=5)
    return child.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

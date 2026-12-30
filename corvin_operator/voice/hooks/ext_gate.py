"""ext_gate — runs installed layer extensions (ADR-0142 hooks) for the engine.

Bridges Claude Code's PreToolUse / UserPromptSubmit hook events to
``ExtensionRegistry.run_hooks`` so marketplace layers (e.g. the Guardian layer)
actually get consulted. Before this script nothing in production called
``run_pre_tool_use``.

Contract
  * stdin : hook payload JSON (``hook_event_name``, ``tool_name``, ``tool_input``, ``prompt``)
  * deny  : PreToolUse -> permissionDecision=deny JSON; UserPromptSubmit -> decision=block JSON
  * exit 0 when no ENABLED extension subscribes to the event (zero cost for installs without layers)
  * an internal error blocks (exit 2) ONLY if an enabled ``fail_mode: closed`` extension exists;
    otherwise it is a silent allow, so a bug here can never brick a plain install.

Never writes hook input/output content anywhere.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_SHARED = Path(__file__).resolve().parents[2] / "bridges" / "shared"
_EVENTS = {"PreToolUse", "UserPromptSubmit"}


_REPO = Path(__file__).resolve().parents[3]


def _registry():
    # repo root: layer hooks import core.* (e.g. core.child_safety); a missing import denies (fail_mode: closed)
    sys.path.insert(0, str(_REPO))
    sys.path.insert(0, str(_SHARED))
    sys.path.insert(0, str(_SHARED.parents[1] / "forge"))
    import extension_registry as reg  # type: ignore
    tenant = os.environ.get("CORVIN_TENANT_ID") or "_default"
    r = reg.ExtensionRegistry(tenant_id=tenant)
    r.discover()
    return reg, r, tenant


def _subscribers(r, event: str):
    return [m for m in r.list_extensions()
            if m.enabled and any(h.event == event for h in m.hooks)]


def _deny(event: str, reason: str) -> None:
    if event == "UserPromptSubmit":
        out = {"decision": "block", "reason": reason}
    else:
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                      "permissionDecision": "deny",
                                      "permissionDecisionReason": reason}}
    sys.stdout.write(json.dumps(out, ensure_ascii=False))


def main() -> int:
    closed_present = False
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        event = str(payload.get("hook_event_name") or "PreToolUse")
        if event not in _EVENTS:
            return 0
        reg, r, tenant = _registry()
        subs = _subscribers(r, event)
        if not subs:
            return 0
        closed_present = any(m.fail_mode == "closed" for m in subs)
        ctx = reg.HookContext(tenant_id=tenant, session_id=str(payload.get("session_id") or ""))
        if event == "UserPromptSubmit":
            res = r.run_user_prompt_submit(str(payload.get("prompt") or ""), ctx)
        else:
            ti = payload.get("tool_input")
            res = r.run_pre_tool_use(str(payload.get("tool_name") or ""),
                                     ti if isinstance(ti, dict) else {}, ctx)
        if res.is_deny:
            _deny(event, res.reason or "denied")
        return 0
    except Exception:  # noqa: BLE001
        if closed_present:
            sys.stderr.write("ext_gate: internal error, blocking (fail_mode=closed layer active)\n")
            return 2
        return 0


if __name__ == "__main__":
    sys.exit(main())

"""Which AI engines can carry the Guardian layer (T-0002).

The Guardian hooks (UserPromptSubmit, PreToolUse) run through Claude Code's native hook
mechanism (``corvin_operator/voice/hooks/hooks.json`` -> ``ext_gate.py``). Codex, OpenCode and
Copilot declare ``hooks: teb_brokered`` in the capability matrix, but the TEB hook dispatcher has
no production caller - on those engines the layer would be a silent no-op. So:

* enabling Child Safety is refused while the tenant's OS engine has no native hooks
  (``check_can_enable``, raised as a ``StateError`` the parent sees on the page), and
* a turn whose engine has no native hooks is refused while protection is on
  (``refusal_for_engine``, called at the bridge's engine dispatch).
"""
from __future__ import annotations

import os
from typing import Any

from . import state as st
from .state import StateError

# Engines whose hook path is native and wired. Everything else - including an engine this
# module does not know - counts as "no hooks" (fail-closed).
NATIVE_HOOK_ENGINES = frozenset({"claude_code"})
_ALIASES = {"": "claude_code", "claude": "claude_code", "claude-code": "claude_code",
            "claudecode": "claude_code"}

REFUSAL = ("Child Safety is on, and this chat's AI engine ({engine}) cannot run its safety checks. "
           "The answer was not generated. A parent can switch the AI engine to Claude Code in "
           "Settings - AI Engines.")


def normalize(engine_id: Any) -> str:
    raw = str(engine_id or "").strip().lower()
    return _ALIASES.get(raw, raw)


def engine_has_hooks(engine_id: Any) -> bool:
    return normalize(engine_id) in NATIVE_HOOK_ENGINES


def configured_engine(tenant_id: str) -> str:
    """The tenant's OS engine as the bridge resolves its floor: CORVIN_OS_ENGINE, then
    ``spec.default_engine`` in tenant.corvin.yaml, then claude_code."""
    env = os.environ.get("CORVIN_OS_ENGINE", "").strip()
    if env:
        return normalize(env)
    try:
        import yaml  # noqa: PLC0415
        from core.paths import tenant_home  # noqa: PLC0415
        p = tenant_home(tenant_id) / "tenant.corvin.yaml"
        if p.is_file():
            spec = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("spec") or {}
            val = spec.get("default_engine")
            if isinstance(val, str) and val.strip():
                return normalize(val)
    except Exception:  # noqa: BLE001 - unreadable config: the runtime gate still decides per turn
        pass
    return "claude_code"


def check_can_enable(tenant_id: str) -> None:
    """Raise a parent-visible StateError when protection cannot work on the configured engine."""
    eng = configured_engine(tenant_id)
    if not engine_has_hooks(eng):
        raise StateError(
            f"Child Safety cannot protect on the AI engine '{eng}': it has no safety hooks. "
            "Switch the AI engine to Claude Code in Settings - AI Engines, then turn Child Safety on.")


def protection_on(tenant_id: str) -> bool:
    try:
        s = st.load(tenant_id)
    except Exception:  # noqa: BLE001 - state unreadable: treat as on (fail-closed)
        return True
    return bool(s.get("configured")) and bool(s.get("enabled"))


def refusal_for_engine(tenant_id: str, engine_id: Any) -> str | None:
    """The refusal text for a turn on ``engine_id``, or None when it may run."""
    if engine_has_hooks(engine_id) or not protection_on(tenant_id):
        return None
    return REFUSAL.format(engine=normalize(engine_id) or "unknown")

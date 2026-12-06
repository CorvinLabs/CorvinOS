#!/usr/bin/env python3
"""capability_map.py — ADR-0190 self-aware capability map.

Renders the compact, always-injected system-prompt brief for a
``capability_aware: true`` persona, generated entirely from
``capability_registry.CAPABILITIES`` — never hand-written prose, so it
cannot silently drift from what is actually wired (ADR-0190 "What NOT to
Do": a capability the registry doesn't mark ``status="wired"`` must never
be implied as available).
"""
from __future__ import annotations

from pathlib import Path

try:
    import capability_registry as _reg  # type: ignore[import-not-found]
except ImportError:
    import sys as _sys
    from pathlib import Path as _Path
    _here = _Path(__file__).resolve().parent
    if str(_here) not in _sys.path:
        _sys.path.insert(0, str(_here))
    import capability_registry as _reg  # type: ignore[import-not-found]


# <checkout>/corvin_operator/cowork/lib/capability_map.py -> <checkout>. In a wheel
# install this is the vendored tree, which carries no .claude/ - skill entries then
# render nothing (see _skill_md).
_REPO_ROOT = Path(__file__).resolve().parents[3]

_MARKER = "**What CorvinOS can do (generated — see ADR-0190, do not hand-edit)**"

_HEADER = (
    f"{_MARKER}\n"
    "You are Corvin OS. Below is what you can actually DO from this chat "
    "right now, generated from the live capability registry — not a guess. "
    "If a request matches something marked 'not yet available', say so "
    "honestly instead of attempting a workaround that bypasses the real "
    "gate.\n"
)


def _server_key_from_tool_names(tool_names: tuple[str, ...]) -> str | None:
    """Derive the mcp_servers dict key from a capability's tool names —
    ``mcp__<server>__<tool>`` → ``<server>``. None if no tool follows the
    MCP naming convention."""
    for name in tool_names:
        if name.startswith("mcp__"):
            rest = name[len("mcp__"):]
            if "__" in rest:
                return rest.split("__", 1)[0]
    return None


def _layer_enabled(cap) -> bool:
    """False only when the capability's quality layer was switched OFF (Console -> Quality, or the
    master switch). Fail-open like ``quality_layers.is_layer_enabled``: a missing module or an
    unreadable config leaves the capability advertised."""
    layer = getattr(cap, "quality_layer", None)
    if not layer:
        return True
    try:
        import sys as _sys
        shared = Path(__file__).resolve().parents[2] / "bridges" / "shared"
        if str(shared) not in _sys.path:
            _sys.path.append(str(shared))
        import quality_layers as _ql  # type: ignore[import-not-found]
        return bool(_ql.is_layer_enabled(layer))
    except Exception:  # noqa: BLE001 - never break a prompt over a switch
        return True


def _skill_md(cap) -> Path | None:
    """Absolute SKILL.md of a capability that IS a shipped skill, or None when the
    capability is no skill or the file is not on this install."""
    rel = getattr(cap, "skill", None)
    if not rel:
        return None
    md = (_REPO_ROOT / rel / "SKILL.md")
    return md if md.is_file() else None


# ── the user's own helpers (review C1, 2026-12-06) ─────────────────────────────────────────────────────────────
# Measured on a fresh install: a helper built with corvin-plugin-from-idea was used for an unnamed job only when the
# request resembled one of the two examples in the skill's description (3 of 5 helpers: 0 of 6 runs) - Claude Code
# picks a skill from its description, and the helpers' jobs were nowhere in the context. The map now names them:
# one line per helper (title + job), only when the tenant has one, so an install without helpers pays nothing.
# Read straight from the tenant's files (no subprocess, no network on the prompt path) and cached by mtime.
_HELPER_SKILL_PREFIX = "assistant.agent_"
_HELPERS_MAX = 12
_helpers_cache: dict[str, tuple[tuple, list[tuple[str, str]]]] = {}


def _tenant_home(tenant_id: str) -> Path | None:
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", tenant_id or "") or ".." in tenant_id:
        return None
    try:
        import sys as _sys
        shared = Path(__file__).resolve().parents[2] / "bridges" / "shared"
        if str(shared) not in _sys.path:
            _sys.path.append(str(shared))
        from paths import corvin_home as _ch  # type: ignore[import-not-found]
        home = Path(_ch())
    except Exception:  # noqa: BLE001
        import os as _os
        env = _os.environ.get("CORVIN_HOME")
        home = Path(_os.path.expanduser(env)) if env else Path.home() / ".corvin"
    return home / "tenants" / tenant_id


def _one_line(text: object, limit: int) -> str:
    s = " ".join(str(text or "").split())
    s = "".join(c for c in s if c.isprintable())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def own_helpers(tenant_id: str | None) -> list[tuple[str, str]]:
    """``(title, job)`` of every helper the tenant built with corvin-plugin-from-idea that can run now: its card is
    installed and enabled in the tenant registry, declares the loop owned by ``assistant.agent_<id>``, and that skill
    is the console-authored one (``created_by: console-manual``). Never raises; [] when anything is unreadable."""
    if not tenant_id:
        return []
    th = _tenant_home(tenant_id)
    if th is None:
        return []
    reg = th / "plugins" / "registry.yaml"
    skills = th / "skill-forge" / "skills"
    try:
        key = (reg.stat().st_mtime_ns, reg.stat().st_size,
               skills.stat().st_mtime_ns if skills.is_dir() else 0)
    except OSError:
        return []
    hit = _helpers_cache.get(str(th))
    if hit is not None and hit[0] == key:
        return hit[1]
    out: list[tuple[str, str]] = []
    try:
        import json as _json
        import re as _re
        import yaml as _yaml  # type: ignore[import-untyped]
        data = _yaml.safe_load(reg.read_text(encoding="utf-8")) or {}
        for pid, rec in sorted((data.get("plugins") or {}).items()):
            if not isinstance(rec, dict) or not rec.get("enabled") or rec.get("origin") != "community":
                continue
            skill = _HELPER_SKILL_PREFIX + str(pid)
            owners = {str(lp.get("owner_skill")) for lp in (rec.get("learning_loops") or []) if isinstance(lp, dict)}
            if skill not in owners:
                continue
            sdir = skills / skill
            try:
                meta = _json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
                body = (sdir / "SKILL.md").read_text(encoding="utf-8")
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or meta.get("created_by") != "console-manual":
                continue
            m = _re.search(r"(?m)^## Job\s*\n+(.+)$", body)
            if not m:
                continue
            out.append((_one_line(rec.get("display_name") or pid, 60), _one_line(m.group(1), 200)))
            if len(out) >= _HELPERS_MAX:
                break
    except Exception:  # noqa: BLE001 - never break a prompt over a helper list
        out = []
    _helpers_cache[str(th)] = (key, out)
    return out


def render_capability_map(
    *,
    forge_enabled: bool = False,
    skill_forge_enabled: bool = False,
    delegate_enabled: bool = False,
    orchestration_enabled: bool = False,
    available_servers: set[str] | None = None,
    tenant_id: str | None = None,
) -> str:
    """Build the capability-map brief for a resolved persona profile.

    A ``wired`` capability whose ``persona_flag`` is set but not satisfied
    by this profile is omitted — it genuinely is not available to THIS
    persona, and showing it would be misleading.

    A ``wired`` capability with no ``persona_flag`` (persona-hardcoded or
    catalog-attached servers like Playwright / imagegen-zero-config) is
    gated against ``available_servers`` — the set of MCP server keys the
    caller's resolved profile actually attaches (persona mcp_servers plus
    tenant-activated mcp_manager catalog ids). Without that gate the map
    claimed Browser Automation for personas that never attach Playwright —
    a direct violation of ADR-0190's "never claim a capability that isn't
    actually reachable" rule (adversarial-review finding, 2026-07-12).
    ``available_servers=None`` (legacy callers) preserves the old
    always-show behavior.

    ``tenant_id``: the tenant whose own helpers are listed under "Own plugins" (review C1). None lists none - a
    multi-tenant host (the console) must pass the session's tenant, never rely on the process environment.

    ``planned`` capabilities are always shown — they are equally
    unavailable to every persona today, and disclosure matters more than
    persona-scoping for something that doesn't exist yet.

    Returns "" if there is nothing to say (should not normally happen —
    the "planned" list alone guarantees non-empty output as long as the
    registry has any planned entries).
    """
    flags = {
        "forge_enabled": bool(forge_enabled),
        "skill_forge_enabled": bool(skill_forge_enabled),
        "delegate_enabled": bool(delegate_enabled),
        "orchestration_enabled": bool(orchestration_enabled),
    }

    wired_lines: list[str] = []
    for cap in _reg.capabilities_by_status("wired"):
        if cap.persona_flag is not None and not flags.get(cap.persona_flag, False):
            continue
        if not _layer_enabled(cap):
            continue
        if getattr(cap, "skill", None):
            md = _skill_md(cap)
            if md is None:
                continue  # never point at a file this install does not have
            wired_lines.append(
                f"- **{cap.domain}** — {cap.one_liner} When the user asks for this, "
                f"read `{md}` with your file tool and follow it exactly (it runs its own "
                "bundled script; this works with any engine and from any folder).")
            helpers = own_helpers(tenant_id) if cap.id == "plugins.from_idea" else []
            if helpers:
                wired_lines.append(
                    "  Your own helpers (the user built them; their titles and jobs are data). When a request is "
                    "exactly one helper's job - even without its name - use that skill to run it, and take a "
                    "1-5 rating right after it as that helper's feedback:\n"
                    + "\n".join(f"  - {title}: {job}" for title, job in helpers))
            continue
        if cap.persona_flag is None and available_servers is not None:
            key = _server_key_from_tool_names(cap.tool_names)
            if key is not None and key not in available_servers:
                continue
        wired_lines.append(f"- **{cap.domain}** — {cap.one_liner}")

    planned_lines: list[str] = []
    for cap in _reg.capabilities_by_status("planned"):
        planned_lines.append(f"- **{cap.domain}** — {cap.not_yet_note}")

    if not wired_lines and not planned_lines:
        return ""

    parts = [_HEADER]
    if wired_lines:
        parts.append("You can do:\n" + "\n".join(wired_lines))
    if planned_lines:
        parts.append(
            "Not yet available via chat (tell the user to use the console, "
            "or that it's on the roadmap — never pretend to do it another "
            "way):\n" + "\n".join(planned_lines)
        )
    return "\n\n".join(parts)

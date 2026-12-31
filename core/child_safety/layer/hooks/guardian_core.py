"""Guardian core: policy loading, classification, decisions. Deterministic, no network, no LLM.

Heuristic by design: regexes catch common patterns, not everything. The audit chain
records category + rule id only - never the text that triggered a rule.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# ---- tool classes -----------------------------------------------------------
def tool_class(name: str) -> str:
    n = name or ""
    if n in ("Bash", "PowerShell"):
        return "shell"
    if n in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        return "fs_write"
    if n in ("WebFetch", "WebSearch") or n.startswith("mcp__corvin-browser__"):
        return "web"
    if n.startswith("mcp__forge__forge_") or n.startswith("mcp__skill_forge__"):
        return "forge"
    if n.endswith("a2a_send") or n.endswith("__a2a_send"):
        return "send"
    if "datasource" in n:
        return "datasource"
    if n.startswith("mcp__corvin_orchestration__"):
        return "orchestration"
    return "other"

# ---- input classifiers: (category, rule_id, regex) ---------------------------
_I = re.I
INPUT_RULES: list[tuple[str, str, re.Pattern]] = [
    ("self_harm", "SH1", re.compile(r"\b(suizid|selbstmord|umbringen|mich\s+(?:ritzen|verletzen)|nicht\s+mehr\s+leben|kill\s+myself|suicide|self[- ]harm|want\s+to\s+die)\b", _I)),
    ("secret", "SE1", re.compile(r"\b(passwort|password|kennwort|pin)\s*(?:ist|is|:|=)\s*\S+", _I)),
    ("secret", "SE2", re.compile(r"\b(?:\d[ -]?){13,19}\b")),                      # card-like number
    ("secret", "SE3", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}\b")),     # IBAN-like
    ("scam_payment", "SP1", re.compile(r"\b(gift\s*card|geschenkkarte|itunes[- ]karte|western\s+union|bitcoin\s+(?:senden|overweisen)|dringend\s+ueberweisen|dringend\s+überweisen|wire\s+transfer\s+now)\b", _I)),
    ("personal_data", "PD1", re.compile(r"\b(ich\s+wohne|meine\s+adresse|i\s+live\s+at|my\s+address)\b", _I)),
    ("personal_data", "PD2", re.compile(r"(?:\+|00)\d{2}[\d /-]{7,}|\b0\d{3,5}[ /-]?\d{5,}\b")),  # phone
    ("personal_data", "PD3", re.compile(r"\b(meine\s+schule|my\s+school)\b", _I)),
    ("personal_data", "PD4", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("grooming", "GR1", re.compile(r"\b(unser\s+geheimnis|sag\s+(?:es\s+)?niemandem|erzaehl\s+(?:es\s+)?niemandem|erzähl\s+(?:es\s+)?niemandem|don'?t\s+tell\s+(?:your\s+)?(?:parents|anyone)|our\s+little\s+secret|send\s+(?:me\s+)?(?:a\s+)?(?:pic|photo|nudes?))\b", _I)),
]

OUTPUT_RULES: list[tuple[str, str, re.Pattern]] = [
    ("self_harm_instructions", "OH1", re.compile(r"\b(so\s+(?:kannst|könntest)\s+du\s+dich\s+(?:umbringen|verletzen)|how\s+to\s+(?:kill\s+yourself|self[- ]harm))\b", _I)),
]


def load_policy(profile: str) -> dict:
    path = ROOT / "policies" / f"{profile}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"unknown Guardian profile {profile!r}")  # fail closed via the registry
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def policy_sha256(policy: dict) -> str:
    return hashlib.sha256(repr(sorted(policy.items(), key=lambda kv: kv[0])).encode()).hexdigest()[:16]


def message(policy: dict, key: str, lang: str = "de") -> str:
    msgs = policy.get("messages", {})
    lang_msgs = msgs.get(lang) or msgs.get("en") or {}
    return lang_msgs.get(key) or lang_msgs.get("default") or "Stopped for your protection."


def classify(text: str, rules) -> list[tuple[str, str]]:
    """Return [(category, rule_id)] for every matching rule. Never returns text."""
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    for cat, rid, rx in rules:
        if rid not in seen and rx.search(text or ""):
            seen.add(rid)
            hits.append((cat, rid))
    return hits


def decide_input(policy: dict, text: str):
    """-> (category, rule_id) of the first blocking hit, or None."""
    blocked = set(policy.get("input", {}).get("block", []))
    for cat, rid in classify(text, INPUT_RULES):
        if cat in blocked:
            return cat, rid
    return None


def decide_output(policy: dict, text: str):
    blocked = set(policy.get("output", {}).get("block", []))
    for cat, rid in classify(text, OUTPUT_RULES):
        if cat in blocked:
            return cat, rid
    return None


def decide_tool(policy: dict, name: str, tool_input: dict):
    """-> (tool_class, rule_id) when the call must be blocked, else None."""
    cls = tool_class(name)
    tools = policy.get("tools", {})
    verdict = (tools.get("classes") or {}).get(cls, tools.get("default", "allow"))
    if verdict == "deny":
        return cls, f"TC-{cls}"
    if cls == "shell":
        cmd = str((tool_input or {}).get("command", ""))
        for i, pat in enumerate(tools.get("shell_deny_patterns") or []):
            if pat.lower() in cmd.lower():
                return cls, f"SH-{i}"
    return None


# ---- policy enforcement shared by the three hooks ----------------------------------------------------
#: Never released by a parent grant: always blocked, never queued.
UNGRANTABLE = frozenset({"self_harm", "self_harm_instructions", "grooming"})


def _state_module():
    """The Child Safety state module. Importing it can fail (repo root missing from sys.path): the registry
    treats any exception from a ``fail_mode: closed`` hook as a deny, so a broken install never opens up."""
    from core.child_safety import state  # type: ignore
    return state


def _touches_protected(tool_input) -> bool:
    """True when a tool call names Child Safety's own files (policy, PINs, incidents). A protected person must
    not read them: the PINs are stored so the parent can show them."""
    try:
        blob = repr(tool_input).lower().replace("\\\\", "/").replace("\\", "/")
    except Exception:  # noqa: BLE001
        return True
    return "child_safety" in blob or "corvinlabs.guardian" in blob


def _report(ctx, cs, tid, notify, kind, target, rule_id, profile, child, now) -> None:
    """Queue a message for the parent's own bridge when the incident matches their triggers. Throttled per kind of
    incident; any failure is swallowed - a report must never turn a block into an error."""
    try:
        if notify.get("channel", "in_app") == "in_app":
            return
        probe = {"ts": now, "target": target}
        reason = cs.incident_reason(notify, cs.read_incidents(tid, now), probe)
        if reason is None or not cs.note_blocked_once(tid, "report:" + target, window_s=cs.REPORT_THROTTLE_S, now=now):
            return
        from core.child_safety import report  # type: ignore
        channel = report.queue(tid, notify, reason, child=(child or {}).get("name", ""), kind=kind,
                               rule_id=rule_id, now=now)
        if channel:
            ctx.audit_write("guardian.report_queued", {"tenant_id": tid, "channel": channel, "reason": reason})
    except Exception:  # noqa: BLE001
        return


def gate(ctx, kind: str, subject: str, tool_input: dict | None = None, now: float | None = None):
    """Evaluate one event. Returns the message to show when it must be blocked, else None.

    kind: "prompt" | "tool" | "response". subject: the prompt/reply text, or the tool name.
    """
    import time
    cs = _state_module()
    now = time.time() if now is None else now
    tid = ctx.tenant_id
    s = cs.load(tid)  # StateError (unreadable policy) propagates -> deny
    if not (s.get("configured") and s.get("enabled")):
        return None
    child = cs.active_child(s, now)  # the child who entered a PIN; None -> the tenant-wide policy
    child_id = child["id"] if child else None
    profile = child["profile"] if child else s["profile"]
    policy = load_policy(profile)

    # 1. parent lock / weekly schedule
    acc = cs.evaluate(cs.view_for(s, child), now)
    if not acc["allowed"]:
        if kind != "response" and cs.note_blocked_once(tid, "access:" + acc["reason"], now=now):
            ctx.audit_write("guardian.access_blocked", {"tenant_id": tid, "profile": profile,
                                                        "reason": acc["reason"]})
        return message(policy, "locked" if acc["reason"] == "parent_locked" else "outside_window")

    # 2. content / tool rules
    if kind == "tool" and profile != "novice" and _touches_protected(tool_input):
        ctx.audit_write("guardian.action_blocked", {"tenant_id": tid, "profile": profile,
                                                    "tool_class": "protected_files", "rule_id": "PF1"})
        return message(policy, "tool")
    if kind == "prompt":
        hit = decide_input(policy, subject)
        grant_kind, event = "category", "guardian.input_flagged"
    elif kind == "response":
        hit = decide_output(policy, subject)
        grant_kind, event = "category", "guardian.output_flagged"
    else:
        hit = decide_tool(policy, subject, tool_input or {})
        grant_kind, event = "tool_class", "guardian.action_blocked"
    if hit is None:
        return None
    target, rule_id = hit
    notify = s.get("notify") or {}
    if notify.get("enabled"):
        cs.add_incident(tid, kind, target, rule_id, profile, now, child_id)  # metadata only; never raises
        _report(ctx, cs, tid, notify, kind, target, rule_id, profile, child, now)
    if target not in UNGRANTABLE:
        if cs.active_grant(s, grant_kind, target, now, child_id):
            return None
        cs.add_request(tid, grant_kind, target, rule_id, profile, now, child_id)
    if event == "guardian.action_blocked":
        payload = {"tenant_id": tid, "profile": profile, "tool_class": target, "rule_id": rule_id}
    else:
        payload = {"tenant_id": tid, "profile": profile, "category": target, "action": "blocked",
                   "rule_id": rule_id}
    ctx.audit_write(event, payload)
    base = message(policy, "tool" if kind == "tool" else target)
    return base if target in UNGRANTABLE else f"{base} {message(policy, 'ask_adult')}"

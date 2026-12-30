"""Chat-spoken model pin (ADR pending) — "nutze opus 5.6" / "/model opus-5-6".

Lets the user override the OS-turn model for ONE task or for the rest of a
chat session, entirely by typing it — no console UI, no tenant-YAML edit.
The pin is read back into ``profile["model"]`` by ``_resolve_chat_profile``
(adapter.py), which is Tier 2 of ``model_selector.resolve_os_model_with_source``
— above the tenant-wide Tier 2.5 default, below the operator's global
``CORVIN_OS_MODEL_OVERRIDE`` kill-switch. With no pin set, resolution falls
through to the Tier 2.9 complexity classifier / Tier 3 autoselect, i.e. the
general case is automatic routing, exactly as it was before Tier 2.5 ever
existed — this module does not change that default, it only adds a way to
set an explicit, chat-scoped exception to it.

Storage: a small JSON file in the chat's own, already-isolated session
directory. Every function here takes that directory as a plain ``Path`` —
resolving WHICH directory a (channel, chat_key, tenant_id) maps to is
``adapter._session_dir``'s job (hashing, collision claims, legacy-path
migration); duplicating that here would risk silently landing the pin in a
directory the chat's own history does not use. Never the shared
``bridges/<channel>/settings.json`` the daemon re-reads on every message
either: a casually-spoken pin must not race that file or touch every other
chat's profile.

Scope:
  * ``session`` (default) — stays pinned until changed, cleared, or ``/new``.
  * ``once`` — the next turn only ("... für diese Aufgabe"). Reading never
    consumes it; the surface calls :func:`consume_once` for the turn it serves.
  * ``nutze opus: <task>`` — a once pin for the task in the SAME message.

A version this install does not know is never pinned (every turn would fail):
the newest model of that family is pinned instead, and the reply says so.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Final

try:
    from . import model_selector as _ms  # type: ignore
except ImportError:
    import model_selector as _ms  # type: ignore

try:
    from .status_markers import icon as _icon  # type: ignore
except ImportError:
    from status_markers import icon as _icon  # type: ignore

_PIN_FILE_NAME: Final[str] = "model_pin.json"

_FAMILY = r"(opus|sonnet|haiku|fable)"
_VERSION = r"(?:\s*[-. ]?\s*([0-9]+(?:[.,\-][0-9]+)*))?"

_FILL = r"(?:(?:bitte|jetzt|mal|wieder|ab\s+(?:jetzt|sofort)|please|now)\s+)*"
_DET = r"(?:(?:diese[nrsm]?|die|den|der|das|the|this|my)\s+)?(?:(?:ganze|gesamte|whole|entire)[nrs]?\s+)?"
_SESSION = (r"(?:(?:f[uü]r|in|for)\s+" + _DET +
            r"(?:session|sitzung|chat|gespr[aä]ch|unterhaltung|conversation))")
_TASK = (r"(?:(?:f[uü]r|bei|for)\s+" + _DET + r"(?:(?:n[aä]chste|folgende|next)[nrs]?\s+)?"
         r"(?:aufgabe|task|antwort|frage|nachricht|question|answer|message)"
         r"|einmal|nur\s+einmal|just\s+once|only\s+once|once)")
_SCOPE = r"(?:(?:(?P<session%d>" + _SESSION + r")|(?P<task%d>" + _TASK + r"))(?:\s+|(?=[.!:]|$)))?"
_VERB = (r"(?:nutze|nutz|benutze|benutz|verwende|nimm|use|switch(?:\s+over)?\s+to|"
         r"wechs(?:le|el)\s+(?:zu|auf)|pinne?|set\s+model\s+to|model(?:l)?\s*[:=])")

# Anchored at the start: "ich nutze Opus in meinem Plan" is an ordinary turn.
# After the directive only the end of the message or ":" + a task may follow.
_SET_RE: Final[re.Pattern] = re.compile(
    r"^" + _FILL + _VERB + r"\s+" + _FILL + (_SCOPE % (1, 1)) + _FILL +
    r"(?:(?:das\s+|the\s+)?model(?:l)?\s+)?(?:claude\s+)?" + _FAMILY + _VERSION +
    r"(?:\s+|(?=[.!:]|$))" + _FILL + (_SCOPE % (2, 2)) + _FILL +
    r"(?:ein\b\s*)?(?:[.!]*\s*$|:\s*(?P<rest>\S.*)$)",
    re.IGNORECASE | re.DOTALL,
)

# A bare word only counts while a pin exists; otherwise it is ordinary chat.
_BARE_CLEAR_RE: Final[re.Pattern] = re.compile(
    r"^(?:automatisch|automatik|auto(?:matic)?|routing)\s*[.!]?\s*$", re.IGNORECASE,
)
_CLEAR_RE: Final[re.Pattern] = re.compile(
    r"^" + _FILL + r"(?:(?:nutze|nutz|benutze|verwende|nimm|use|switch\s+(?:back\s+)?to|"
    r"set\s+model\s+to|zur[uü]ck\s+zum?)\s+" + _FILL +
    r"(?:(?:das\s+)?(?:automatische[sn]?\s+)?(?:model(?:l)?[\s\-]?)?routing|"
    r"automatisch|automatik|auto(?:matic)?(?:\s+routing)?)|"
    r"unpin|entferne\s+(?:den\s+)?(?:model[\s\-]?)?pin|reset\s+model)\s*[.!]?\s*$",
    re.IGNORECASE,
)

_SLASH_RE: Final[re.Pattern] = re.compile(r"^/model(?:\s+(.*))?$", re.IGNORECASE)

# Every directive is short; the patterns backtrack quadratically on long runs of filler words or blanks.
_MAX_DIRECTIVE_CHARS: Final[int] = 200

_GERMAN_RE: Final[re.Pattern] = re.compile(
    r"\b(?:nutze?|benutze?|verwende|nimm|wechs(?:le|el)|pinne|bitte|jetzt|f[uü]r|diese[nrsm]?|einmal|"
    r"automatisch\w*|automatik|zur[uü]ck|entferne)\b", re.IGNORECASE)


def _say(text: str, german: str, english: str) -> str:
    """The reply in the language of the directive; English when it names none (``/model opus``)."""
    return german if _GERMAN_RE.search(text[:_MAX_DIRECTIVE_CHARS]) else english


def _pin_path(session_dir: "Path | str") -> Path:
    return Path(session_dir) / _PIN_FILE_NAME


def _resolve_candidate(family: str, version: str | None,
                       engine_id: str) -> "tuple[str | None, bool]":
    """``(model_id, version_was_unknown)`` for a family + optional version."""
    family = family.lower()
    newest = _ms.tier_model(family)
    if family not in newest:  # tier_model falls back to another family
        return None, False
    if not version:
        return newest, False
    raw = f"claude-{family}-{version.replace('.', '-').replace(',', '-')}"
    known = _ms.resolve_registry_id(raw, engine_id)
    if known or raw == newest:
        return known or raw, False
    return newest, True


def parse_directive(text: str) -> "tuple[str, dict] | None":
    """``("set", {...})``, ``("clear", {...})`` or ``None`` (an ordinary turn)."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    if len(stripped) > _MAX_DIRECTIVE_CHARS:
        # Only "<directive>: <task>" can be longer; the task itself never matters here.
        head, colon, task = stripped[:_MAX_DIRECTIVE_CHARS].partition(":")
        if not colon:
            return None
        stripped = f"{head}: {task.strip()[:1] or 'x'}"

    m = _SLASH_RE.match(stripped)
    if m:
        parts = (m.group(1) or "").split()
        scope = "session"
        if parts and parts[-1].lower() in {"once", "einmal"}:
            scope = "once"
            parts = parts[:-1]
        model = " ".join(parts).strip()
        if not model or model.lower() in {"auto", "automatic", "off", "clear"}:
            return ("clear", {})
        fm = re.match(r"^" + _FAMILY + r"(?:[-. ]+([0-9][0-9.,\-]*))?$", model, re.IGNORECASE)
        if fm:
            return ("set", {"family": fm.group(1), "version": fm.group(2), "scope": scope})
        return ("set", {"literal": model, "scope": scope})

    if _BARE_CLEAR_RE.match(stripped):
        return ("clear", {})
    if _CLEAR_RE.match(stripped):
        return ("clear", {})

    m = _SET_RE.match(stripped)
    if m:
        family, version = [g for g in m.groups() if g and g.lower() in
                           {"opus", "sonnet", "haiku", "fable"}][0], None
        vm = re.search(family + _VERSION, stripped, re.IGNORECASE)
        if vm:
            version = vm.group(1)
        session = m.group("session1") or m.group("session2")
        task = m.group("task1") or m.group("task2")
        rest = m.group("rest")
        scope = "once" if task or (rest and not session) else "session"
        data = {"family": family, "version": version, "scope": scope}
        if rest:
            data["with_task"] = True
        return ("set", data)

    return None


def _audit(tenant_id: str, channel: str, model: str, scope: str) -> None:
    try:
        from forge.security_events import write_event  # type: ignore  # noqa: PLC0415
        try:
            from .paths import tenant_audit_chain  # type: ignore  # noqa: PLC0415
        except ImportError:
            from paths import tenant_audit_chain  # type: ignore  # noqa: PLC0415
        write_event(tenant_audit_chain(tenant_id), "chat.model_pin_changed",
                    details={"tenant_id": tenant_id, "channel": channel,
                             "model": model, "scope": scope})
    except Exception:  # noqa: BLE001 — audit fault must not cost the turn
        pass


def handle_directive(
    text: str, *, session_dir: "Path | str", engine_id: str = "claude_code",
    tenant_id: str = "_default", channel: str = "",
) -> "str | None":
    """A reply that ends the turn, or ``None`` to run a normal engine turn
    (no directive, or ``nutze opus: <task>``). Never raises."""
    try:
        parsed = parse_directive(text)
        if parsed is None:
            return None
        action, data = parsed
        path = _pin_path(session_dir)

        if action == "clear":
            if _BARE_CLEAR_RE.match(text.strip()) and not path.exists():
                return None
            path.unlink(missing_ok=True)
            _audit(tenant_id, channel, "", "auto")
            return _icon("done") + " " + _say(
                text, "Model-Pin entfernt — dieser Chat routet wieder automatisch (Komplexität je Nachricht).",
                "Model pin removed — this chat is routed automatically again (by the complexity of each message).")

        unknown = False
        model = data.get("literal")
        if model:
            # Only an id this install knows goes on: it reaches the CLI and the immutable audit record.
            fm = re.fullmatch(r"claude-" + _FAMILY + r"-([0-9][0-9.\-]{0,20})", model, re.IGNORECASE)
            model = _ms.resolve_registry_id(model, engine_id)
            if not model and fm:
                data = {**data, "family": fm.group(1), "version": fm.group(2)}
                model, unknown = _resolve_candidate(data["family"], data["version"], engine_id)
        else:
            model, unknown = _resolve_candidate(data["family"], data.get("version"), engine_id)
        if not model:
            return _icon("warning") + " " + _say(
                text, "Diesen Model-Namen kenne ich nicht. Beispiele: `nutze opus`, `nutze sonnet für diese "
                "Aufgabe`, `/model auto`.",
                "I do not know this model name. Examples: `use opus`, `use sonnet for this task`, `/model auto`.")

        scope = data.get("scope", "session")
        pin = {"model": model, "scope": scope, "set_at": time.time()}
        # A one-task pin must not end the chat's own pin: consume_once() puts it back.
        before = _load(session_dir)
        after = before.get("model") if before.get("scope") == "session" else before.get("then")
        if scope == "once" and isinstance(after, str) and after:
            pin["then"] = after
        path.parent.mkdir(parents=True, exist_ok=True)
        _write(path, pin)
        _audit(tenant_id, channel, model, scope)

        if data.get("with_task"):
            return None
        note = ""
        if unknown:
            name = f"{data['family'].capitalize()} {data['version']}"
            note = _icon("warning") + " " + _say(
                text, f"{name} kenne ich hier nicht, ich nehme das neueste Model dieser Familie.",
                f"I do not know {name} here, so I use the newest model of that family.") + "\n"
        if scope == "once":
            then = pin.get("then")
            return f"{note}{_icon('done')} " + _say(
                text, f"Die nächste Antwort läuft auf **{model}**, danach "
                + (f"wieder auf **{then}**." if then else "wieder automatisches Routing."),
                f"The next answer runs on **{model}**, then "
                + (f"**{then}** again." if then else "automatic routing again."))
        return f"{note}{_icon('done')} " + _say(
            text, f"Model für diesen Chat gepinnt auf **{model}** — bis `automatisch`, `/model auto` oder `/new`.",
            f"This chat is pinned to **{model}** — until `automatic`, `/model auto` or `/new`.")
    except Exception as exc:  # noqa: BLE001 — a pin fault must never break the turn
        return _icon("warning") + " " + _say(text, f"Model-Pin fehlgeschlagen ({type(exc).__name__}).",
                                             f"Model pin failed ({type(exc).__name__}).")


def _write(path: Path, pin: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".model_pin.", suffix=".tmp", dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(pin, fh)
    os.replace(tmp, path)


def read_pin(session_dir: "Path | str") -> "str | None":
    """The pinned model for this chat, or ``None``. Never consumes."""
    data = _load(session_dir)
    model = data.get("model")
    return model.strip() if isinstance(model, str) and model.strip() else None


def consume_once(session_dir: "Path | str") -> None:
    """End a ``once`` pin after the turn it applies to has read it; the chat's own pin applies again."""
    pin = _load(session_dir)
    if pin.get("scope") == "once":
        try:
            if isinstance(pin.get("then"), str) and pin["then"]:
                _write(_pin_path(session_dir), {"model": pin["then"], "scope": "session", "set_at": time.time()})
            else:
                _pin_path(session_dir).unlink(missing_ok=True)
        except OSError:
            pass


def _load(session_dir: "Path | str") -> dict:
    try:
        data = json.loads(_pin_path(session_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}

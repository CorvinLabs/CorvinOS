"""voice_language.py — the language a voice summary is made AND spoken in.

One decision per summary, made on the server from the user's own words, with an
explicit chain and an explicit last resort — never a silent default. Before this
module the console decided the language in five places that disagreed: the chat
page guessed it from the ANSWER with a de/en regex (Spanish/French answers fell
to the configured language, i.e. English on a fresh `en` install), `/voice/tts`
re-resolved it de/en-only (anything else became German), the automatic task
recap collapsed every non-de/en chat to German text AND a German voice, and the
session recap generated Chinese text and spoke it with the German voice.

The chain (first step that yields a language wins; `source` names it):

=====  ======================  ==========================================================
 #     source                  what
=====  ======================  ==========================================================
 1     ``operator_pin``        the operator's explicit ``display_language`` pin
                               (ADR-0650 amendment 2026-10-21: only the operator's pin
                               is canonical; the installer's locale seed is not)
 2     ``user_message``        the user's message this summary answers (the user turn
                               before the matching answer; else the newest user turn)
 3     ``recent_user_turns``   the chat's earlier user turns, newest first
 4     ``answer_text``         the answer/summary text itself (ADR-0650 priority 3)
 5     ``caller_hint``         the language the caller sent (the chat page's or IDE's
                               UI language), only when it sent one explicitly
 6     ``configured_default``  the configured language (installer seed or pin)
 7     ``last_resort``         :data:`LAST_RESORT_LANG` ("en"), logged and reported
=====  ======================  ==========================================================

Detection is :func:`core.language.detect_language_detail` — deterministic, the
DOMINANT language of the prose, code and identifiers removed (the mixed-language
rule is documented there). A step that cannot decide (empty, "OK", code only)
passes to the next one; nothing inside the detector defaults to a language.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from core.language import detect_language_detail

_log = logging.getLogger("console.voice_language")

#: The explicit, documented last resort (step 7). Reached only when no step above
#: yields a language: no pin, no decidable user text, answer or caller language,
#: and no configured default (an install that was never seeded).
LAST_RESORT_LANG = "en"

#: How many earlier user turns step 3 looks at.
RECENT_USER_TURNS = 6

SOURCES = ("operator_pin", "user_message", "recent_user_turns", "answer_text",
           "caller_hint", "configured_default", "last_resort")


@dataclass(frozen=True)
class VoiceLanguageDecision:
    lang: str
    """Normalised BCP-47 code: "de", "en", "zh-Hans", "ja", ..."""
    source: str
    """One of :data:`SOURCES`."""
    basis: str = ""
    """How a detected step decided (``words`` / ``script:han`` ...); "" otherwise."""
    tried: tuple[str, ...] = field(default=())
    """Every step that ran before the winner, with why it passed — for the log."""

    def as_dict(self) -> dict[str, Any]:
        return {"lang": self.lang, "source": self.source, "basis": self.basis}


def normalise(code: str) -> str:
    """"zh"/"zh-cn" → "zh-Hans", "zh-tw" → "zh-Hant", other codes: base subtag
    lower-cased ("de-DE" → "de"); "" for anything that is not a language tag."""
    c = (code or "").strip().replace("_", "-")
    if not c or not all(part.isalnum() for part in c.split("-")):
        return ""
    low = c.lower()
    if low in ("zh", "zh-hans", "zh-cn", "zh-sg"):
        return "zh-Hans"
    if low in ("zh-hant", "zh-tw", "zh-hk"):
        return "zh-Hant"
    base = low.split("-")[0]
    return base if 2 <= len(base) <= 3 and base.isalpha() else ""


def resolve(*, pin: str = "", user_text: str = "", recent_user_texts: Iterable[str] = (),
            answer_text: str = "", caller_hint: str = "",
            configured_default: str = "") -> VoiceLanguageDecision:
    """Walk the documented chain. Pure: every input is passed in."""
    tried: list[str] = []
    p = normalise(pin)
    if p:
        return VoiceLanguageDecision(p, "operator_pin", "", tuple(tried))
    tried.append("operator_pin: none")

    det = detect_language_detail(user_text or "")
    if det is not None:
        return VoiceLanguageDecision(normalise(det.lang), "user_message", det.basis, tuple(tried))
    tried.append("user_message: " + ("undecidable" if (user_text or "").strip() else "none"))

    n = 0
    for text in recent_user_texts:
        n += 1
        det = detect_language_detail(text or "")
        if det is not None:
            return VoiceLanguageDecision(normalise(det.lang), "recent_user_turns", det.basis, tuple(tried))
    tried.append(f"recent_user_turns: {n} undecidable" if n else "recent_user_turns: none")

    det = detect_language_detail(answer_text or "")
    if det is not None:
        return VoiceLanguageDecision(normalise(det.lang), "answer_text", det.basis, tuple(tried))
    tried.append("answer_text: " + ("undecidable" if (answer_text or "").strip() else "none"))

    h = normalise(caller_hint)
    if h:
        return VoiceLanguageDecision(h, "caller_hint", "", tuple(tried))
    tried.append("caller_hint: none")

    d = normalise(configured_default)
    if d:
        return VoiceLanguageDecision(d, "configured_default", "", tuple(tried))
    tried.append("configured_default: none")

    _log.warning("voice language: no step decided (%s) — using the documented last resort %r",
                 "; ".join(tried), LAST_RESORT_LANG)
    return VoiceLanguageDecision(LAST_RESORT_LANG, "last_resort", "", tuple(tried))


def _profile_languages(profile_module: Any) -> tuple[str, str]:
    """(operator pin, configured default) from bridges/shared/profile.py; ("", "")
    when the module is unavailable. The pin is ONLY the operator's choice."""
    if profile_module is None:
        return "", ""
    pin = default = ""
    try:
        pin_fn = getattr(profile_module, "display_language_pin", None)
        pin = str((pin_fn() if pin_fn is not None
                   else profile_module.load().get("display_language")) or "")
    except Exception:  # noqa: BLE001 — a broken profile never breaks voice
        pin = ""
    try:
        def_fn = getattr(profile_module, "display_language_default", None)
        default = str((def_fn() if def_fn is not None
                       else profile_module.load().get("display_language")) or "")
    except Exception:  # noqa: BLE001
        default = ""
    return pin, default


def _user_texts(tenant_id: str, sid: str, answer_text: str) -> tuple[str, list[str]]:
    """(the user message the answer replies to, earlier user messages newest first)
    from the chat's persisted turn log. Only turns a gate cleared carry text."""
    try:
        from . import chat_runtime as _cr  # noqa: PLC0415 — avoid an import cycle
        turns = _cr.read_turns(tenant_id, sid, limit=80)
    except Exception:  # noqa: BLE001 — the language is advisory
        return "", []
    users: list[tuple[int, str]] = []
    anchor: Optional[int] = None
    want = " ".join((answer_text or "").split())
    for i, turn in enumerate(turns):
        role = turn.get("role")
        try:
            text = _cr._turn_text(turn).strip()
        except Exception:  # noqa: BLE001
            text = ""
        if role == "user" and text:
            users.append((i, text))
        elif role == "assistant" and want and " ".join(text.split()) == want:
            anchor = i
    if not users:
        return "", []
    if anchor is not None:
        before = [u for u in users if u[0] < anchor]
        if before:
            first = before[-1]
            # BEFORE, not the whole turn list: a user turn that happened AFTER
            # the matched answer (the chat moved on before an owed/delayed
            # summary was actually generated) is not "earlier user turns" and
            # must not be offered to the language-resolution chain as if it
            # were — it previously leaked in here via reversed(users).
            rest = [t for i, t in reversed(before) if i != first[0]]
            return first[1], rest[:RECENT_USER_TURNS]
    newest = users[-1]
    return newest[1], [t for _i, t in reversed(users[:-1])][:RECENT_USER_TURNS]


def resolve_for_chat(*, tenant_id: str, sid: Optional[str], answer_text: str = "",
                     caller_hint: str = "", profile_module: Any = None,
                     user_text: str = "") -> VoiceLanguageDecision:
    """The decision for a summary of chat *sid* (or of a sid-less text)."""
    pin, default = _profile_languages(profile_module)
    recent: list[str] = []
    if sid and not user_text:
        user_text, recent = _user_texts(tenant_id, sid, answer_text)
    elif sid:
        _first, recent = _user_texts(tenant_id, sid, "")
        recent = [t for t in [_first, *recent] if t and t != user_text][:RECENT_USER_TURNS]
    decision = resolve(pin=pin, user_text=user_text, recent_user_texts=recent,
                       answer_text=answer_text, caller_hint=caller_hint,
                       configured_default=default)
    _log.info("voice language %s (source=%s%s)", decision.lang, decision.source,
              f", {decision.basis}" if decision.basis else "")
    return decision


def summarizer_pivot(lang: str) -> str:
    """summarize.py's ``--lang`` takes only de/en (it picks the instruction
    templates); the real language always travels in ``--output-language``."""
    return "de" if normalise(lang) == "de" else "en"

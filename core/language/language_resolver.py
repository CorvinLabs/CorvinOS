"""Language Priority Resolver — Single source of truth for turn language.

ADR-0643 (or similar): Language Priority Architecture
  1. Profile Setting (display_language) — CANONICAL, if set
  2. Input Language (user text) — OVERRIDE, if no profile
  3. Response Language (Claude's answer) — FALLBACK
  4. System Default ("en") — last resort

This module centralizes language resolution across:
  - TTS (Voice Summary playback language)
  - Output formatting (Deutsch vs English)
  - ACP Skills context injection
  - Summary Generator language
  - Audit trail (what language did we resolve for this turn?)

Never flip mid-session: resolution happens ONCE per turn, stored in metadata.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class LanguageSource(str, Enum):
    """Where the language decision came from."""
    PROFILE = "profile"          # display_language setting
    INPUT = "input"              # Detected from user text
    RESPONSE = "response"         # Detected from Claude's response
    SYSTEM = "system"             # Fallback default


@dataclass(frozen=True)
class LanguageContext:
    """Immutable language decision for one turn.

    Used across TTS, Summary Generator, ACP, Audit trail.
    """
    resolved_lang: str
    """BCP-47 language code: "de", "en", "zh-Hans", "ja", etc."""

    source: LanguageSource
    """Where this decision came from (profile/input/response/system)."""

    confidence: float
    """Confidence score [0.0, 1.0]. Profile=1.0, Input=0.95, Response=0.85, System=0.5."""

    profile_set: bool
    """Was profile.display_language actually set? (vs. resolved from input)."""

    def __repr__(self) -> str:
        return (
            f"LanguageContext(lang={self.resolved_lang!r}, "
            f"source={self.source.value!r}, confidence={self.confidence:.2f}, "
            f"profile_set={self.profile_set})"
        )


@dataclass(frozen=True)
class Detection:
    """What :func:`detect_language_detail` found, and on what evidence."""
    lang: str
    """BCP-47 code ("de", "en", "zh-Hans", "ja", ...)."""
    basis: str
    """``script:<name>`` (a non-Latin script dominates) or ``words`` (Latin
    function words + diacritics)."""
    confidence: float


# ── Mixed-language rule (2026-12-16) ────────────────────────────────────────
# The language of a message is its DOMINANT language. Code does not count:
# fenced blocks, inline code, URLs, file paths and identifiers
# (snake_case, camelCase, dotted.names, call()s) are removed before anything is
# measured, so "Wie gebe ich in `print_hello()` den String aus?" is German.
# Quoted natural-language text still counts, by its share: a German question
# quoting four Chinese characters stays German, because one Han character is
# weighed like 0.6 of a word (Chinese words average ~1.7 characters) and the
# Latin words outnumber it. Before this rule ONE Han character anywhere flipped
# the whole message to Chinese.
_FENCED_RE = re.compile(r"```.*?(?:```|$)|~~~.*?(?:~~~|$)", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_URL_RE = re.compile(r"\b(?:https?|ftp|file)://\S+|\bwww\.\S+", re.I)
_IDENT_CHARS_RE = re.compile(r"[_\\/=<>{}\[\]|#$@]|::|->|\(\)|[a-z][A-Z]|\w\.\w|\d[A-Za-z]|[A-Za-z]\d")
_EDGE_PUNCT = ".,;:!?\"'“”‘’«»()[]¿¡…"

_SCRIPTS: tuple[tuple[str, "re.Pattern[str]", float], ...] = (
    # name, character class, weight of ONE character in "word units"
    ("han", re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]"), 0.6),
    ("kana", re.compile(r"[぀-ゟ゠-ヿ]"), 0.6),
    ("hangul", re.compile(r"[가-힯ᄀ-ᇿ]"), 0.5),
    ("arabic", re.compile(r"[؀-ۿ]"), 0.2),
    ("hebrew", re.compile(r"[֐-׿]"), 0.2),
    ("cyrillic", re.compile(r"[Ѐ-ӿ]"), 0.2),
    ("greek", re.compile(r"[Ͱ-Ͽ]"), 0.2),
    ("thai", re.compile(r"[฀-๿]"), 0.3),
    ("devanagari", re.compile(r"[ऀ-ॿ]"), 0.2),
)
_SCRIPT_LANG = {"hangul": "ko", "arabic": "ar", "hebrew": "he", "cyrillic": "ru",
                "greek": "el", "thai": "th", "devanagari": "hi"}
_LATIN_WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ž]+(?:'[A-Za-zÀ-ÿ]+)?")

# Function words per Latin-script language. A word may appear in several lists;
# the score splits naturally and the distinctive words decide.
_LATIN_WORDS: dict[str, frozenset[str]] = {
    "en": frozenset("the and or is are was were have has had this that these those with for you your "
                    "what why how can could would should will not be do does did it its of to my we they "
                    "please explain from about which there".split()),
    "de": frozenset("der die das und ist sind nicht ich du wir sie er es mit auf für ein eine einen einem "
                    "warum wie was bitte kannst kann mir mich mein dein den dem des zu auch oder wenn "
                    "aber noch schon dass ob sehr hier".split()),
    "fr": frozenset("le les la est et je tu nous vous pourquoi que qui avec pour une des du pas ce cette "
                    "peux peut mon ma il elle sont dans sur mais très où comment c'est m'expliquer".split()),
    "es": frozenset("el los las la es y yo por qué que con para una del no cómo puedes puede mi está son "
                    "en pero muy dónde porque explicarme".split()),
    "it": frozenset("il lo gli la è e che per con una non sono perché come puoi può mi della del nel "
                    "anche questo questa".split()),
    "pt": frozenset("o os as a é e que com para uma não você por porque como do da dos das no na em "
                    "isso este esta pode".split()),
    "nl": frozenset("de het een en is niet ik jij wij met voor waarom hoe wat van dat dit zijn op "
                    "ook maar kun kunt".split()),
}
# Diacritics: (characters, {lang: weight per occurrence}). Unique markers weigh
# more than ones several languages share.
_LATIN_MARKS: tuple[tuple[str, dict[str, float]], ...] = (
    ("äöüß", {"de": 1.5}),
    ("ñ¿¡", {"es": 2.0}),
    ("œêîûëïŒ", {"fr": 1.5}),
    ("ãõ", {"pt": 2.0}),
    ("ç", {"fr": 0.6, "pt": 0.6}),
    ("é", {"fr": 0.4, "es": 0.3, "pt": 0.3, "it": 0.2}),
    ("áíóú", {"es": 0.5, "pt": 0.4, "it": 0.2}),
    ("àè", {"fr": 0.5, "it": 0.5, "pt": 0.2}),
    ("òì", {"it": 1.0}),
    ("âô", {"fr": 0.5, "pt": 0.5}),
)
# Below this many characters of measurable text a Latin word score is noise
# (only diacritics may still decide); "Hi", "OK" are not a language.
_MIN_LATIN_SCORING_CHARS = 10
_MIN_LATIN_SCORE = 1.5


def strip_code(text: str) -> str:
    """The prose of *text*: fenced/inline code, URLs and identifier-shaped tokens removed."""
    t = _FENCED_RE.sub(" ", text or "")
    t = _INLINE_CODE_RE.sub(" ", t)
    t = _URL_RE.sub(" ", t)
    kept = []
    for tok in t.split():
        core = tok.strip(_EDGE_PUNCT)
        # Only ASCII-shaped tokens can be identifiers. A CJK sentence has no
        # spaces, so it is ONE token, and "版本1.2" must not delete it whole.
        ascii_share = sum(ch.isascii() for ch in core) / len(core) if core else 0.0
        if core and ascii_share >= 0.8 and _IDENT_CHARS_RE.search(core):
            continue
        kept.append(tok)
    return " ".join(kept)


def _latin_scores(sample: str) -> dict[str, float]:
    low = sample.lower()
    words = [w.lower() for w in _LATIN_WORD_RE.findall(sample)]
    scores = {lang: 0.0 for lang in _LATIN_WORDS}
    for w in words:
        for lang, vocab in _LATIN_WORDS.items():
            if w in vocab:
                scores[lang] += 1.0
    for chars, weights in _LATIN_MARKS:
        n = sum(low.count(c.lower()) for c in chars)
        if n:
            for lang, wgt in weights.items():
                scores[lang] += n * wgt
    return scores


def detect_language_detail(text: str) -> Optional[Detection]:
    """Deterministic language detection by dominance (no LLM, no network).

    1. Code, URLs and identifiers are removed (:func:`strip_code`).
    2. Every script is measured in "word units"; the script with the most units
       dominates. Han + kana is Japanese once kana make up >= 10 % of the CJK
       characters, otherwise Chinese (``zh-Hans``).
    3. When Latin dominates, function words and diacritics of de/en/fr/es/it/pt/nl
       are scored; the winner needs >= 1.5 points and a strict lead. A German
       umlaut weighs 1.5, so "Das ist schön" is German while "The Zürich office
       is open" stays English.

    Returns None when the text carries no decidable language (empty, too short,
    code only, a tie) — callers then go to their NEXT documented source; there is
    no hidden default inside the detector.
    """
    prose = strip_code(text or "")
    if not prose.strip():
        return None
    counts = {name: len(rx.findall(prose)) for name, rx, _w in _SCRIPTS}
    units = {name: counts[name] * w for name, _rx, w in _SCRIPTS}
    cjk_units = units["han"] + units["kana"]
    latin_words = _LATIN_WORD_RE.findall(prose)
    latin_units = float(len(latin_words))

    script_best = None
    best_units = 0.0
    if cjk_units > 0:
        script_best, best_units = "cjk", cjk_units
    for name in _SCRIPT_LANG:
        if units[name] > best_units:
            script_best, best_units = name, units[name]

    def _script_detection() -> Optional[Detection]:
        if script_best is None:
            return None
        if script_best == "cjk":
            han, kana = counts["han"], counts["kana"]
            if kana and kana >= 0.1 * (han + kana):
                return Detection("ja", "script:kana", 0.95)
            if han:
                return Detection("zh-Hans", "script:han", 0.95)
            return None
        return Detection(_SCRIPT_LANG[script_best], f"script:{script_best}", 0.95)

    if script_best is not None and best_units >= latin_units:
        return _script_detection()

    latin_text = " ".join(latin_words)
    scores = _latin_scores(prose)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    (top, top_s), (_second, second_s) = ranked[0], ranked[1]
    marks_only = len(latin_text) < _MIN_LATIN_SCORING_CHARS
    if marks_only:
        # Too little text for word statistics: only a diacritic may decide.
        mark_scores = _latin_scores(" ".join(w for w in latin_words if not w.isascii()))
        ranked = sorted(mark_scores.items(), key=lambda kv: kv[1], reverse=True)
        (top, top_s), (_second, second_s) = ranked[0], ranked[1]
    if top_s >= _MIN_LATIN_SCORE and top_s > second_s:
        margin = top_s - second_s
        return Detection(top, "words", 0.9 if margin >= 2 else 0.75)
    # A short follow-up ("And in English?") carries one function word and
    # nothing that contradicts it: enough, at low confidence, from 3 words on.
    if not marks_only and top_s >= 1 and second_s == 0 and len(latin_words) >= 3:
        return Detection(top, "words", 0.6)
    # Latin undecidable: a smaller non-Latin script share is still a language.
    return _script_detection()


def detect_language(text: str, fallback: str = "en") -> str:
    """Detect language from text.

    The dominant language of the prose (code and identifiers removed), see
    :func:`detect_language_detail`; *fallback* when it carries none.

    Returns BCP-47 code.
    """
    found = detect_language_detail(text) if text else None
    return found.lang if found is not None else fallback


class LanguageResolver:
    """Single source of truth for language resolution.

    Priority order:
      1. Profile setting (display_language) — CANONICAL, if set
      2. Input language (user text) — OVERRIDE, if no profile
      3. Response language (Claude's answer) — FALLBACK
      4. System default ("en") — last resort

    Once resolved, the language should be CACHED and reused for the entire turn
    (TTS, Summary Generator, ACP context, audit trail).
    """

    def __init__(self, profile_lang: Optional[str], system_default: str = "en"):
        """Initialize resolver with profile setting.

        Args:
            profile_lang: User's display_language setting (e.g., "de", "en", "zh-Hans").
                         If set, this is the CANONICAL language for the session.
            system_default: Fallback language when detection fails (default: "en").
        """
        self.profile_lang = profile_lang
        self.system_default = system_default
        # Normalize profile lang (backend sometimes does "zh" → "zh-Hans")
        if self.profile_lang and self.profile_lang.strip():
            self.profile_lang = self._normalize_lang(self.profile_lang.strip())
        else:
            self.profile_lang = None

    @staticmethod
    def _normalize_lang(lang: str) -> str:
        """Normalize BCP-47 codes.

        Examples:
          "de" → "de"
          "en" → "en"
          "zh" → "zh-Hans"  (backend convention)
          "pt" → "pt"
        """
        if lang == "zh":
            return "zh-Hans"
        return lang.lower().strip()

    def resolve(
        self,
        user_text: str,
        response_text: str = "",
        force_input_detection: bool = False
    ) -> LanguageContext:
        """Resolve language in priority order.

        Args:
            user_text: The user's input (for input-language detection).
            response_text: Claude's response (for response-language fallback).
            force_input_detection: If True, ignore profile and detect from input.
                                  (Rare; used for override testing.)

        Returns:
            LanguageContext with resolved language, source, and confidence.
        """

        # 1. Profile is CANONICAL
        if self.profile_lang and not force_input_detection:
            return LanguageContext(
                resolved_lang=self.profile_lang,
                source=LanguageSource.PROFILE,
                confidence=1.0,
                profile_set=True
            )

        # 2. Input language (user text)
        input_lang = detect_language(user_text, fallback="")
        if input_lang:
            return LanguageContext(
                resolved_lang=input_lang,
                source=LanguageSource.INPUT,
                confidence=0.95,
                profile_set=False
            )

        # 3. Response language (Claude's answer) — fallback
        response_lang = detect_language(response_text, fallback="")
        if response_lang:
            return LanguageContext(
                resolved_lang=response_lang,
                source=LanguageSource.RESPONSE,
                confidence=0.85,
                profile_set=False
            )

        # 4. System default
        return LanguageContext(
            resolved_lang=self.system_default,
            source=LanguageSource.SYSTEM,
            confidence=0.5,
            profile_set=False
        )

    def resolve_for_tts(
        self,
        user_text: str,
        response_text: str
    ) -> str:
        """Convenience: resolve and return just the language code.

        Used by TTS playback, Summary Generator, etc.
        """
        ctx = self.resolve(user_text, response_text)
        return ctx.resolved_lang

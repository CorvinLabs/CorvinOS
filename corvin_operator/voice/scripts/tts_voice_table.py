"""tts_voice_table.py — which voice speaks which language, per TTS provider.

ONE table, read by say.py (the synthesis chain every surface uses: console, bridges,
CorvinTV through native_tts) and by the console (``routes/voice.py``: the in-process
OpenAI tier and the Settings → Voice "voice for your language" row). Before this file the
choice lived in three places that disagreed: say.py picked ``nova``/``shimmer`` per
language, the console's in-process OpenAI tier spoke EVERY language with ``nova`` on
``tts-1`` and no accent hint, and edge-tts fell back to the English voice ``en-US-AriaNeural``
for a language it had no entry for — German or Chinese text read by an English voice,
silently.

Rules this table encodes:

* **Same language first.** Every provider is asked for a voice of the REQUESTED language.
  A provider without one is skipped (``edge_voice()`` returns None) so the next provider
  can speak it natively; the language is never changed on the way down the chain.
* **OpenAI is multilingual.** Its voices speak every language the model knows; what makes
  it sound native is the model and an ``instructions`` accent hint. On OpenAI's public
  endpoint, with no model pinned by the operator, ``gpt-4o-mini-tts`` (takes
  ``instructions``) is tried first and ``tts-1`` second (a key whose project has no access to
  the newer model answers HTTP 400/404). A custom OpenAI-compatible endpoint or Azure keeps
  ``tts-1`` (there the model is a deployment name the operator chooses), and an operator's
  ``CORVIN_TTS_OPENAI_MODEL`` always wins.
* **The documented last resort** is the ONLY place the language may change: when no provider
  could speak the language with a voice of its own, say.py speaks it with any installed
  offline (Piper) model and says so (``say.py: last_resort=...``). Nothing else falls back to
  English.

Operator overrides keep their precedence: a profile ``tts_voice[_<lang>]`` (passed as say.py's
voice argument) beats the OpenAI voice here, ``CORVIN_EDGE_VOICE_<LANG>`` beats the edge voice,
``CORVIN_PIPER_MODEL_<LANG>`` / ``config.json`` the Piper model, ``CORVIN_TTS_PROVIDER`` /
the profile's ``tts_provider`` the order.

Stdlib only, no I/O: say.py runs in whatever interpreter has a TTS provider installed.
"""
from __future__ import annotations

from typing import Optional

API_VERSION = 1

#: Provider order when nothing is pinned (say.py::_AUTO_CHAIN mirrors it).
AUTO_CHAIN = ("openai", "edge", "piper")

#: OpenAI models tried in order on the public endpoint when the operator pinned none.
OPENAI_MODELS = ("gpt-4o-mini-tts", "tts-1")
#: The model for an operator-chosen OpenAI-compatible endpoint / Azure without a pinned model.
OPENAI_LEGACY_MODEL = "tts-1"
#: HTTP statuses that mean "this MODEL is not available to this key" — try the next model.
OPENAI_MODEL_RETRY_STATUSES = frozenset({400, 404})
#: Voices the OpenAI speech endpoint accepts (``tts-1`` set; ``gpt-4o-mini-tts`` accepts more).
OPENAI_VOICES = frozenset({
    "alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse",
})
#: The documented last resort, named in say.py's ``last_resort=`` marker.
LAST_RESORT = "piper-other-language"

# code -> (language name, accent region, OpenAI voice, edge-tts neural voice)
# OpenAI voices: the long-standing female defaults (nova for German, shimmer otherwise —
# say.py's choice since 2026-07). Edge voices: the native neural voice of the locale.
_TABLE: dict[str, tuple[str, str, str, Optional[str]]] = {
    "de": ("German", "Germany", "nova", "de-DE-KatjaNeural"),
    "en": ("English", "the United States", "shimmer", "en-US-AriaNeural"),
    "zh-hans": ("Mandarin Chinese", "mainland China (Putonghua)", "shimmer", "zh-CN-XiaoxiaoNeural"),
    "zh-hant": ("Mandarin Chinese", "Taiwan", "shimmer", "zh-TW-HsiaoChenNeural"),
    "ja": ("Japanese", "Japan (standard Tokyo accent)", "shimmer", "ja-JP-NanamiNeural"),
    "ko": ("Korean", "Seoul", "shimmer", "ko-KR-SunHiNeural"),
    "fr": ("French", "France", "shimmer", "fr-FR-DeniseNeural"),
    "es": ("Spanish", "Spain", "shimmer", "es-ES-ElviraNeural"),
    "ar": ("Arabic", "Egypt", "shimmer", "ar-EG-SalmaNeural"),
    "ru": ("Russian", "Russia", "shimmer", "ru-RU-SvetlanaNeural"),
    "hi": ("Hindi", "India", "shimmer", "hi-IN-SwaraNeural"),
    "it": ("Italian", "Italy", "shimmer", "it-IT-ElsaNeural"),
    "pt": ("Portuguese", "Brazil", "shimmer", "pt-BR-FranciscaNeural"),
    "nl": ("Dutch", "the Netherlands", "shimmer", "nl-NL-ColetteNeural"),
    "pl": ("Polish", "Poland", "shimmer", "pl-PL-ZofiaNeural"),
    "sv": ("Swedish", "Sweden", "shimmer", "sv-SE-SofieNeural"),
    "tr": ("Turkish", "Turkey", "shimmer", "tr-TR-EmelNeural"),
    "he": ("Hebrew", "Israel", "shimmer", "he-IL-HilaNeural"),
    "cs": ("Czech", "the Czech Republic", "shimmer", "cs-CZ-VlastaNeural"),
    "da": ("Danish", "Denmark", "shimmer", "da-DK-ChristelNeural"),
    "fi": ("Finnish", "Finland", "shimmer", "fi-FI-NooraNeural"),
    "nb": ("Norwegian Bokmal", "Norway", "shimmer", "nb-NO-PernilleNeural"),
    "el": ("Greek", "Greece", "shimmer", "el-GR-AthinaNeural"),
    "ro": ("Romanian", "Romania", "shimmer", "ro-RO-AlinaNeural"),
    "hu": ("Hungarian", "Hungary", "shimmer", "hu-HU-NoemiNeural"),
    "th": ("Thai", "Thailand", "shimmer", "th-TH-PremwadeeNeural"),
    "vi": ("Vietnamese", "Vietnam", "shimmer", "vi-VN-HoaiMyNeural"),
    "id": ("Indonesian", "Indonesia", "shimmer", "id-ID-GadisNeural"),
    "ms": ("Malay", "Malaysia", "shimmer", "ms-MY-YasminNeural"),
    "uk": ("Ukrainian", "Ukraine", "shimmer", "uk-UA-PolinaNeural"),
    # Further languages: each voice below was listed by the live Edge service on 2026-12-17
    # (edge_tts.list_voices), so a language is never read by another language's voice.
    "sk": ("Slovak", "Slovakia", "shimmer", "sk-SK-ViktoriaNeural"),
    "bg": ("Bulgarian", "Bulgaria", "shimmer", "bg-BG-KalinaNeural"),
    "hr": ("Croatian", "Croatia", "shimmer", "hr-HR-GabrijelaNeural"),
    "sl": ("Slovenian", "Slovenia", "shimmer", "sl-SI-PetraNeural"),
    "ca": ("Catalan", "Catalonia", "shimmer", "ca-ES-JoanaNeural"),
    "fa": ("Persian", "Iran", "shimmer", "fa-IR-DilaraNeural"),
    "lt": ("Lithuanian", "Lithuania", "shimmer", "lt-LT-OnaNeural"),
    "lv": ("Latvian", "Latvia", "shimmer", "lv-LV-EveritaNeural"),
    "et": ("Estonian", "Estonia", "shimmer", "et-EE-AnuNeural"),
    "sr": ("Serbian", "Serbia", "shimmer", "sr-RS-SophieNeural"),
    "af": ("Afrikaans", "South Africa", "shimmer", "af-ZA-AdriNeural"),
    "sw": ("Swahili", "Kenya", "shimmer", "sw-KE-ZuriNeural"),
    "ta": ("Tamil", "India", "shimmer", "ta-IN-PallaviNeural"),
    "bn": ("Bengali", "India", "shimmer", "bn-IN-TanishaaNeural"),
    "ur": ("Urdu", "Pakistan", "shimmer", "ur-PK-UzmaNeural"),
    "is": ("Icelandic", "Iceland", "shimmer", "is-IS-GudrunNeural"),
    "ka": ("Georgian", "Georgia", "shimmer", "ka-GE-EkaNeural"),
    "az": ("Azerbaijani", "Azerbaijan", "shimmer", "az-AZ-BanuNeural"),
    "mk": ("Macedonian", "North Macedonia", "shimmer", "mk-MK-MarijaNeural"),
    "sq": ("Albanian", "Albania", "shimmer", "sq-AL-AnilaNeural"),
    "ga": ("Irish", "Ireland", "shimmer", "ga-IE-OrlaNeural"),
    "cy": ("Welsh", "Wales", "shimmer", "cy-GB-NiaNeural"),
    "mt": ("Maltese", "Malta", "shimmer", "mt-MT-GraceNeural"),
    "kk": ("Kazakh", "Kazakhstan", "shimmer", "kk-KZ-AigulNeural"),
    "ne": ("Nepali", "Nepal", "shimmer", "ne-NP-HemkalaNeural"),
    "si": ("Sinhala", "Sri Lanka", "shimmer", "si-LK-ThiliniNeural"),
    "te": ("Telugu", "India", "shimmer", "te-IN-ShrutiNeural"),
    "mr": ("Marathi", "India", "shimmer", "mr-IN-AarohiNeural"),
    "gu": ("Gujarati", "India", "shimmer", "gu-IN-DhwaniNeural"),
    "kn": ("Kannada", "India", "shimmer", "kn-IN-SapnaNeural"),
    "ml": ("Malayalam", "India", "shimmer", "ml-IN-SobhanaNeural"),
}
#: The EXACT locale first, for the edge tier only (the OpenAI model speaks one voice for all regions):
#: an Austrian German answer gets the Austrian voice, a Canadian French one the Canadian voice.
#: Same live-list provenance as above; the base voice of the language is the fallback.
_EDGE_REGIONAL: dict[str, str] = {
    "de-at": "de-AT-IngridNeural", "de-ch": "de-CH-LeniNeural",
    "en-gb": "en-GB-HollieNeural", "en-au": "en-AU-NatashaNeural", "en-ca": "en-CA-ClaraNeural",
    "en-in": "en-IN-NeerjaNeural", "en-ie": "en-IE-EmilyNeural",
    "es-mx": "es-MX-DaliaNeural", "es-ar": "es-AR-ElenaNeural", "es-us": "es-US-PalomaNeural",
    "fr-ca": "fr-CA-SylvieNeural", "fr-ch": "fr-CH-ArianeNeural", "fr-be": "fr-BE-CharlineNeural",
    "pt-pt": "pt-PT-RaquelNeural", "nl-be": "nl-BE-DenaNeural",
    "zh-hk": "zh-HK-HiuGaaiNeural",
    "ar-sa": "ar-SA-ZariyahNeural", "ar-ae": "ar-AE-FatimaNeural",
}
_ALIASES = {
    "zh": "zh-hans", "zh-cn": "zh-hans", "zh-sg": "zh-hans",
    "zh-tw": "zh-hant", "zh-hk": "zh-hant",
    # "no" is the macro-language code the console dropdown and the detector emit.
    "no": "nb",
}
#: Voice for an OpenAI request in a language this table does not list (the model is
#: multilingual; the instruction below tells it to keep the text's own language).
OPENAI_GENERIC_VOICE = "shimmer"


def normalise(lang: str) -> str:
    """Lower-cased BCP-47 key of the table ("zh-Hans" -> "zh-hans", "zh" -> "zh-hans",
    "de-DE" -> "de-de"). Unknown codes pass through lower-cased."""
    code = (lang or "").strip().lower().replace("_", "-")
    return _ALIASES.get(code, code)


def _entry(lang: str) -> Optional[tuple[str, str, str, Optional[str]]]:
    code = normalise(lang)
    if code in _TABLE:
        return _TABLE[code]
    base = _ALIASES.get(code.split("-")[0], code.split("-")[0])
    return _TABLE.get(base)


def known(lang: str) -> bool:
    """True when the table lists *lang* (by full code or base subtag)."""
    return _entry(lang) is not None


def language_name(lang: str) -> str:
    e = _entry(lang)
    return e[0] if e else ""


def edge_voice(lang: str) -> Optional[str]:
    """The native edge-tts neural voice for *lang*, or None when edge has none — the
    chain then moves on to the next provider for the SAME language."""
    regional = _EDGE_REGIONAL.get((lang or "").strip().lower().replace("_", "-"))
    if regional:
        return regional
    e = _entry(lang)
    return e[3] if e else None


def openai_voice(lang: str) -> str:
    e = _entry(lang)
    return e[2] if e else OPENAI_GENERIC_VOICE


def openai_instructions(lang: str) -> str:
    """The accent/language hint for models that take ``instructions``."""
    e = _entry(lang)
    if e is None:
        return ("Read the text aloud in the language it is written in, with the natural "
                "pronunciation of a native speaker of that language. Do not translate it.")
    name, region = e[0], e[1]
    return (f"Speak {name} as a native speaker from {region}, with natural {name} "
            f"pronunciation and intonation. Do not translate the text; read it as written.")


def supports_instructions(model: str) -> bool:
    return (model or "").strip().lower().startswith("gpt-4o")


def is_accented(model: str, lang: str) -> bool:
    """True when *model* speaks *lang* with an English accent.

    OpenAI's voices are English-native; what makes them sound native in another language
    is the ``instructions`` accent hint, which only the ``gpt-4o`` family takes. A model
    without it (the ``tts-1`` family) reads German, French, Chinese ... with an English
    accent: audible, and exactly what a key whose project cannot use ``gpt-4o-mini-tts``
    (HTTP 400/404) falls back to. English itself is never accented.
    """
    base = (lang or "").strip().lower().split("-")[0].split("_")[0]
    return bool(base) and base != "en" and not supports_instructions(model)


def defers_to_native(model: str, lang: str, *, pinned: bool = False) -> bool:
    """Should the OpenAI tier step aside for *model* and *lang*?

    Yes when the model would only speak the language with an accent, the language has a
    NATIVE edge voice, and the operator did not pin the model (a pinned model is their
    instruction). The accented OpenAI voice is then a LATER fallback - after edge, before
    an offline voice of another language - never the first choice.
    """
    return (not pinned) and is_accented(model, lang) and edge_voice(lang) is not None


def openai_models(pinned_model: str = "", base_url: str = "") -> tuple[str, ...]:
    """The models to try, in order: the operator's pin alone; ``tts-1`` alone on an
    operator-chosen endpoint; otherwise :data:`OPENAI_MODELS`."""
    pinned = (pinned_model or "").strip()
    if pinned:
        return (pinned,)
    if (base_url or "").strip():
        return (OPENAI_LEGACY_MODEL,)
    return OPENAI_MODELS


def plan(lang: str, *, pinned_model: str = "", base_url: str = "",
         voice_override: str = "") -> list[dict]:
    """The per-provider choice for *lang*, in chain order (no availability check —
    the console adds that). Piper's model is resolved by say.py from config.json."""
    override = (voice_override or "").strip().lower()
    models = openai_models(pinned_model, base_url)
    return [
        {"provider": "openai", "lang": lang, "model": models[0],
         "voice": override if override in OPENAI_VOICES else openai_voice(lang),
         "accent_hint": supports_instructions(models[0]), "native": True},
        {"provider": "edge", "lang": lang, "model": "", "voice": edge_voice(lang) or "",
         "accent_hint": False, "native": edge_voice(lang) is not None},
        {"provider": "piper", "lang": lang, "model": "", "voice": "",
         "accent_hint": False, "native": None},
    ]

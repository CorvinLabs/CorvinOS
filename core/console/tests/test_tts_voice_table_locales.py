"""The edge-tts voice follows the EXACT locale of the answer, and every language has a voice of its own.

say.py (the synthesis chain behind the console, the bridges and the IDE plugins) asks tts_voice_table for the voice. A regional
variant (de-AT, fr-CA, en-GB, ...) gets the voice of that region, the base language the voice of its standard region, and
a language the table lists is never read by another language's voice. say.py's `_edge_voice_for` is the real entry the chain
calls; the operator override CORVIN_EDGE_VOICE_<LANG> keeps its precedence.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[3] / "corvin_operator" / "voice" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import tts_voice_table as T  # noqa: E402


def _say():
    spec = importlib.util.spec_from_file_location("say_under_test", _SCRIPTS / "say.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REGIONAL = {
    "de-AT": "de-AT-", "de-CH": "de-CH-", "en-GB": "en-GB-", "en-AU": "en-AU-", "en-CA": "en-CA-", "en-IN": "en-IN-",
    "es-MX": "es-MX-", "es-AR": "es-AR-", "fr-CA": "fr-CA-", "fr-CH": "fr-CH-", "fr-BE": "fr-BE-", "pt-PT": "pt-PT-",
    "nl-BE": "nl-BE-", "zh-HK": "zh-HK-", "ar-SA": "ar-SA-", "ar-AE": "ar-AE-",
}
BASE = {"de": "de-DE-", "en": "en-US-", "fr": "fr-FR-", "es": "es-ES-", "pt": "pt-BR-", "it": "it-IT-", "zh": "zh-CN-",
        "zh-Hant": "zh-TW-", "ja": "ja-JP-", "ko": "ko-KR-", "ru": "ru-RU-", "no": "nb-NO-", "sk": "sk-SK-", "bg": "bg-BG-",
        "hr": "hr-HR-", "sl": "sl-SI-", "ca": "ca-ES-", "fa": "fa-IR-", "sw": "sw-KE-", "ta": "ta-IN-"}


@pytest.mark.parametrize("code,prefix", sorted(REGIONAL.items()))
def test_a_regional_answer_gets_the_voice_of_its_own_region(code, prefix):
    assert T.edge_voice(code).startswith(prefix)
    assert T.edge_voice(code.replace("-", "_")).startswith(prefix), "underscore spelling of the locale"
    assert T.edge_voice(code.lower()).startswith(prefix)


@pytest.mark.parametrize("code,prefix", sorted(BASE.items()))
def test_a_base_language_gets_the_voice_of_its_standard_region(code, prefix):
    assert T.edge_voice(code).startswith(prefix)


def test_every_listed_language_has_a_voice_of_that_language():
    for code, entry in T._TABLE.items():
        voice = entry[3]
        assert voice, code
        assert voice.split("-")[0] == code.split("-")[0] or code in ("nb", "zh-hans", "zh-hant"), (code, voice)
    for code, voice in T._EDGE_REGIONAL.items():
        assert voice.lower().startswith(code), (code, voice)


def test_an_unlisted_language_has_no_edge_voice_so_the_chain_stays_in_its_language():
    assert T.edge_voice("xx") is None
    assert T.edge_voice("") is None


def test_say_py_uses_the_same_table_and_the_operator_override_wins(monkeypatch):
    say = _say()
    monkeypatch.delenv("CORVIN_EDGE_VOICE_DE_AT", raising=False)
    assert say._edge_voice_for("de-AT") == "de-AT-IngridNeural"
    assert say._edge_voice_for("de") == "de-DE-KatjaNeural"
    monkeypatch.setenv("CORVIN_EDGE_VOICE_DE_AT", "de-AT-JonasNeural")
    assert say._edge_voice_for("de-AT") == "de-AT-JonasNeural"
    assert say._edge_voice_for("de") == "de-DE-KatjaNeural"

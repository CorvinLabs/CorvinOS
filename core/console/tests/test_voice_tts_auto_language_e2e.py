"""POST /v1/console/voice/tts with lang="auto": the voice follows the language of the ANSWER.

IDE plugins (VS Code, JetBrains) used to send the IDE's display language as `lang`, so an
English-UI editor read a German answer with the English voice. With ``lang="auto"`` the console
resolves the language from the answer text itself (function-word detector over every supported
language, then an unambiguous script, then the caller's ``lang_hint``, then "en") and uses that
one language for the summary pin, the voice and the ``X-Corvin-Lang`` header.

The tests go through the real HTTP boundary (FastAPI TestClient against the real voice router,
request validation and the TTS slot included). Only the two paid/networked subprocesses
(summarize.py, say.py) are replaced, because they are what records the language the route chose.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_CONSOLE = Path(__file__).resolve().parents[1]
if str(_CONSOLE) not in sys.path:
    sys.path.insert(0, str(_CONSOLE))

from corvin_console.routes import voice as V  # noqa: E402
from corvin_console.deps import require_csrf  # noqa: E402


class _Rec:
    tenant_id = "_default"
    sid_fingerprint = "abcd1234"


# One natural sentence pair per language the detector supports, plus scripts it only names by alphabet.
ANSWERS: dict[str, str] = {
    "de": "Ich habe die Datei geändert und die Tests laufen jetzt wieder durch, weil der Fehler in der Konfiguration lag.",
    "en": "I changed the file and the tests are passing again, because the problem was in the configuration of the build.",
    "fr": "J'ai modifié le fichier et les tests passent de nouveau, parce que le problème venait de la configuration.",
    "es": "He cambiado el archivo y las pruebas vuelven a pasar, porque el problema estaba en la configuración del proyecto.",
    "it": "Ho modificato il file e i test ora passano di nuovo, perché il problema era nella configurazione del progetto.",
    "pt": "Eu alterei o arquivo e os testes voltaram a passar, porque o problema estava na configuração do projeto.",
    "nl": "Ik heb het bestand gewijzigd en de tests slagen weer, omdat het probleem in de configuratie van het project zat.",
    "pl": "Zmieniłem plik i testy znowu przechodzą, ponieważ problem leżał w konfiguracji projektu, a nie w kodzie.",
    "ru": "Я изменил файл, и теперь тесты снова проходят, потому что проблема была в настройках проекта, а не в коде.",
    "ja": "ファイルを変更したので、テストは再び成功しています。問題はプロジェクトの設定にありました。",
    "zh": "我修改了这个文件，现在测试又通过了，因为问题出在项目的配置里，而不是代码本身。",
    "ko": "파일을 수정했고 이제 테스트가 다시 통과합니다. 문제는 코드가 아니라 프로젝트 설정에 있었기 때문입니다.",
    "ar": "لقد قمت بتعديل الملف والآن تنجح الاختبارات من جديد، لأن المشكلة كانت في إعدادات المشروع وليس في الشيفرة.",
    "tr": "Dosyayı değiştirdim ve testler yeniden geçiyor, çünkü sorun kodda değil projenin yapılandırmasındaydı.",
    "sv": "Jag har ändrat filen och testerna går igenom igen, eftersom problemet låg i projektets konfiguration och inte i koden.",
    "da": "Jeg har ændret filen, og testene kører igennem igen, fordi problemet lå i projektets konfiguration og ikke i koden.",
    "fi": "Muutin tiedostoa ja testit menevät taas läpi, koska ongelma oli projektin asetuksissa eikä itse koodissa.",
    "el": "Άλλαξα το αρχείο και τα τεστ περνούν ξανά, επειδή το πρόβλημα ήταν στις ρυθμίσεις του έργου και όχι στον κώδικα.",
    "cs": "Změnil jsem soubor a testy opět procházejí, protože problém byl v konfiguraci projektu a ne v samotném kódu.",
    # Scripts that name one language on their own:
    "th": "ฉันแก้ไขไฟล์แล้ว และตอนนี้การทดสอบผ่านอีกครั้ง เพราะปัญหาอยู่ที่การตั้งค่าของโปรเจกต์",
    "he": "שיניתי את הקובץ ועכשיו הבדיקות עוברות שוב, כי הבעיה הייתה בהגדרות של הפרויקט ולא בקוד עצמו.",
    "hi": "मैंने फ़ाइल बदल दी है और अब परीक्षण फिर से सफल हो रहे हैं, क्योंकि समस्या कोड में नहीं बल्कि प्रोजेक्ट की सेटिंग में थी।",
}

CODE_HEAVY_GERMAN = (
    "Ich habe die Funktion angepasst, damit sie den Wert nicht mehr doppelt berechnet und die Tests wieder laufen:\n"
    "```python\n"
    "def total(items):\n    return sum(i.price for i in items if i.is_active and i.has_stock)\n"
    "```\n"
    "Danach habe ich die Konfiguration geprüft und den Fehler in der Datei gefunden, den wir gesucht haben."
)


@pytest.fixture()
def spoken(monkeypatch):
    """Records what the route handed to summarize.py and say.py; yields (client, calls)."""
    calls: dict[str, list] = {"summarize": [], "say": []}

    def fake_run(cmd, **kwargs):
        name = Path(cmd[1]).name
        if name == "strip_for_tts.py":
            return subprocess.CompletedProcess(cmd, 0, stdout=kwargs.get("input", "") or "", stderr="")
        if name == "summarize.py":
            calls["summarize"].append(list(cmd))
            # The real summarizer writes the summary in --output-language; the stand-in keeps the answer's own
            # sentence, so the spoken text is in that language too (the voice follows the text that is spoken).
            return subprocess.CompletedProcess(cmd, 0, stdout=(kwargs.get("input") or "")[:200], stderr="")
        if name == "say.py":
            calls["say"].append(list(cmd))
            out = Path(cmd[2])
            out.write_bytes(b"ID3" + b"\0" * 256)
            return subprocess.CompletedProcess(cmd, 0, stdout=str(out), stderr="say.py: provider=edge\n")
        raise AssertionError(f"unexpected subprocess: {cmd}")

    monkeypatch.setattr(V.subprocess, "run", fake_run)
    monkeypatch.setattr(V, "_try_openai_tts", lambda *a, **k: None)   # force the say.py chain: it is what takes `lang`
    monkeypatch.setattr(V, "_resolve_tts_provider", lambda: None)
    monkeypatch.setattr("corvin_console.routes._compute_license_gate.enforce_voice_summaries", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(V.router, prefix="/v1/console")
    app.dependency_overrides[require_csrf] = lambda: _Rec()
    return TestClient(app), calls


def _post(client, text, **extra):
    return client.post("/v1/console/voice/tts", json={"text": text, "lang": "auto", **extra})


def _base(code: str) -> str:
    """The language family of a code: the console reports "zh-Hans" / "no", the table below uses the family."""
    return code.lower().split("-")[0]


def _say_lang(calls) -> str:
    # argv: [python, say.py, out_path, text, lang, voice, provider]
    return calls["say"][-1][4]


def _output_language(calls) -> str:
    argv = calls["summarize"][-1]
    return argv[argv.index("--output-language") + 1]


@pytest.mark.parametrize("code", sorted(ANSWERS))
def test_every_supported_language_is_spoken_in_its_own_voice(spoken, code):
    """The IDE says "en" (wrong on purpose): the answer's language still wins."""
    client, calls = spoken
    hint = "en" if code != "en" else "de"
    r = _post(client, ANSWERS[code], lang_hint=hint)
    assert r.status_code == 200, r.text
    assert _base(r.headers["x-corvin-lang"]) == code
    assert _base(_say_lang(calls)) == code
    assert _base(_output_language(calls)) == code     # the spoken summary is written in that language, too


def test_the_language_set_under_voice_wins_over_the_answer_and_the_ui(spoken, monkeypatch):
    client, calls = spoken
    from corvin_console import voice_language as vl
    monkeypatch.setattr(vl, "_profile_languages", lambda _p: ("de", "de"))
    record = V.subprocess.run

    def translating_run(cmd, **kwargs):
        done = record(cmd, **kwargs)
        if Path(cmd[1]).name == "summarize.py":      # the real one writes in --output-language
            return subprocess.CompletedProcess(cmd, 0, stdout=ANSWERS["de"], stderr="")
        return done

    monkeypatch.setattr(V.subprocess, "run", translating_run)
    r = _post(client, ANSWERS["en"], lang_hint="en")
    assert _base(r.headers["x-corvin-lang"]) == "de" and _base(_say_lang(calls)) == "de"
    assert _base(_output_language(calls)) == "de"      # the summary is WRITTEN in the set language
    assert r.headers.get("x-corvin-lang-source") == "operator_pin"


def test_the_summarize_route_uses_the_set_language_over_the_request(monkeypatch):
    from corvin_console import voice_language as vl
    monkeypatch.setattr(vl, "_profile_languages", lambda _p: ("de", "de"))
    assert V._summarize_lang("en", ANSWERS["en"]) == "de"


def test_code_blocks_do_not_decide_the_language(spoken):
    client, calls = spoken
    r = _post(client, CODE_HEAVY_GERMAN, lang_hint="en")
    assert _base(r.headers["x-corvin-lang"]) == "de"
    assert _base(_say_lang(calls)) == "de"


def test_a_text_that_names_no_language_falls_back_to_the_hint(spoken):
    client, calls = spoken
    r = _post(client, "OK 👍 42", lang_hint="fr-CA")
    assert _base(r.headers["x-corvin-lang"]) == "fr"
    assert _base(_say_lang(calls)) == "fr"
    assert r.headers.get("x-corvin-lang-source") == "caller_hint"


def test_without_text_evidence_and_without_hint_the_documented_default_decides(spoken, monkeypatch):
    client, calls = spoken
    from corvin_console import voice_language as vl
    monkeypatch.setattr(vl, "_profile_languages", lambda _p: ("", ""))     # nothing configured: the last resort
    r = _post(client, "42 + 1 = 43")
    assert _base(r.headers["x-corvin-lang"]) == "en"
    assert r.headers.get("x-corvin-lang-source") == "last_resort"
    monkeypatch.setattr(vl, "_profile_languages", lambda _p: ("", "pt"))   # a configured default beats the last resort
    assert _base(_post(client, "42 + 1 = 43").headers["x-corvin-lang"]) == "pt"


def test_chinese_script_variants_keep_their_voice_family(spoken):
    client, calls = spoken
    r = _post(client, "OK", lang_hint="zh-Hant")
    assert r.headers["x-corvin-lang"].lower() == "zh-hant"


def test_an_explicit_language_stays_a_hint_for_other_callers(spoken):
    """The web console and bridges keep sending a concrete code: it is the caller's hint (step 5 of
    voice_language's chain), exactly as before this change - only lang="auto" puts the answer first."""
    client, calls = spoken
    r = client.post("/v1/console/voice/tts", json={"text": "OK 👍 42", "lang": "en"})
    assert r.status_code == 200
    assert _base(r.headers["x-corvin-lang"]) == "en"
    assert r.headers.get("x-corvin-lang-source") == "caller_hint"
    assert _base(_say_lang(calls)) == "en"


def test_a_malformed_hint_is_rejected_at_the_boundary(spoken):
    client, _ = spoken
    r = _post(client, ANSWERS["de"], lang_hint="de; rm -rf /")
    assert r.status_code == 422




def test_resolver_contract():
    from corvin_console import voice_language as vl
    assert _base(vl.resolve(answer_text=ANSWERS["ja"]).lang) == "ja"
    assert vl.resolve(caller_hint="pt-BR").lang == "pt"
    assert vl.resolve().lang == "en"


def test_a_short_answer_on_a_german_install_is_not_read_in_the_ide_ui_language(spoken, monkeypatch):
    """"Erledigt." names no language. An English VS Code must not turn it into an English voice."""
    client, calls = spoken
    from corvin_console import voice_language as vl
    monkeypatch.setattr(vl, "_profile_languages", lambda _p: ("", "de"))    # the installer's seed: German system
    r = _post(client, "Erledigt.", lang_hint="en")
    assert _base(r.headers["x-corvin-lang"]) == "de"
    assert _base(_say_lang(calls)) == "de"


def test_read_aloud_segments_follow_the_text_not_the_requested_language(spoken):
    client, calls = spoken
    r = client.post("/v1/console/voice/segment", json={"text": ANSWERS["de"], "lang": "en", "index": 0, "sid": "segtest"})
    assert r.status_code == 200, r.text
    assert r.headers["x-corvin-lang"] == "de" and _say_lang(calls) == "de"

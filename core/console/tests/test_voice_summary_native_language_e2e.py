"""The voice summary is made and spoken in the USER's language, with a native voice.

Operator requirement (2026-12-16): the summary's language comes from the user's
language; German must sound German, English English, Chinese Chinese; no silent
fallback to English — an explicit, documented last resort only.

Every test drives the REAL entry points — ``POST /v1/console/voice/tts``,
``GET /v1/console/voice/status``, the automatic task/session recap pipelines —
over a real chat session and its real turn log. Only two things are stood in:
summarize.py's LLM call (it answers in the language it was asked for) and the
network/audio of each TTS provider. say.py itself runs IN-PROCESS for real
(its chain, its per-language voice table, its exact-model gate, its last
resort): the stand-in for ``subprocess.run`` calls ``say.main()`` with the exact
argv the console built, and only ``_try_openai`` / ``_try_edge`` / ``_try_piper``
are replaced by recorders. Before the 2026-12-16 change the cases below failed:
Spanish/French were spoken by ``en-US-AriaNeural``, a German message quoting
four Chinese characters was summarised in Chinese, zh/es/fr/ja task recaps were
made in German and read by ``de-DE-KatjaNeural``, the in-process OpenAI tier
spoke every language as ``tts-1``/``nova`` without an accent hint.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_REPO = Path(__file__).resolve().parents[3]
for _p in ("core/console", "corvin_operator/bridges/shared", "corvin_operator/forge", ""):
    _path = str(_REPO / _p) if _p else str(_REPO)
    if _path not in sys.path:
        sys.path.insert(0, _path)

import corvin_console.chat_runtime as cr  # noqa: E402
from corvin_console import deps  # noqa: E402
from corvin_console.routes import voice as V  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore")

_SAY = V._VOICE_SCRIPTS / "say.py"


def _norm(code: str) -> str:
    """Local twin of voice_language.normalise, so the route tests below also run
    (and fail, as the negative control) against a tree without that module."""
    c = (code or "").strip().lower()
    if c in ("zh", "zh-hans", "zh-cn"):
        return "zh-Hans"
    return c.split("-")[0]


def _vl():
    from corvin_console import voice_language  # noqa: PLC0415
    return voice_language


def detect_language_detail(text):
    from core.language import detect_language_detail as _d  # noqa: PLC0415
    return _d(text)

CASES = {
    "de": ("Kannst du mir bitte erklären, warum der Himmel blau ist?",
           "Der Himmel ist blau, weil das Sonnenlicht an den Molekülen der Luft gestreut wird."),
    "en": ("Can you please explain why the sky is blue?",
           "The sky is blue because sunlight is scattered by the molecules in the air."),
    "zh-Hans": ("请解释一下为什么天空是蓝色的？", "天空是蓝色的，因为阳光被空气中的分子散射。"),
    "es": ("¿Puedes explicarme por qué el cielo es azul?",
           "El cielo es azul porque la luz del sol se dispersa en las moléculas del aire."),
    "fr": ("Peux-tu m'expliquer pourquoi le ciel est bleu ?",
           "Le ciel est bleu parce que la lumière du soleil est diffusée par les molécules de l'air."),
    "ja": ("空が青いのはなぜですか？説明してください。", "空が青いのは、太陽の光が空気中の分子によって散乱されるからです。"),
}
MIXED = ("Wie gebe ich in meiner Funktion `print_hello()` den String \"你好世界\" aus? Bitte erkläre es kurz.",
         "Du gibst den String mit `print(\"你好世界\")` aus. Achte darauf, dass die Datei UTF-8 ist.")
SUMMARY = {
    "de": "Kurz gesagt: Blaues Licht wird stärker gestreut als rotes Licht.",
    "en": "In short: blue light is scattered more strongly than red light.",
    "zh-Hans": "简而言之：蓝光比红光散射得更强。",
    "es": "En resumen: la luz azul se dispersa más que la luz roja.",
    "fr": "En bref : la lumière bleue est davantage diffusée que la lumière rouge.",
    "ja": "要するに、青い光は赤い光よりも強く散乱されます。",
}
EDGE_NATIVE = {"de": "de-DE-KatjaNeural", "en": "en-US-AriaNeural", "zh-Hans": "zh-CN-XiaoxiaoNeural",
               "es": "es-ES-ElviraNeural", "fr": "fr-FR-DeniseNeural", "ja": "ja-JP-NanamiNeural"}


def _load_say():
    spec = importlib.util.spec_from_file_location(f"_say_native_{uuid.uuid4().hex[:6]}", _SAY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Profile:
    """bridges/shared/profile.py stand-in: a fresh `en` install (installer seed,
    no operator pin) unless a test sets ``pin``/``voices``."""
    pin = ""
    default = "en"
    voices: dict = {}

    @classmethod
    def load(cls, *a, **k):
        return {"display_language": cls.pin or cls.default, **cls.voices}

    @classmethod
    def display_language_pin(cls):
        return cls.pin

    @classmethod
    def display_language_default(cls):
        return cls.pin or cls.default

    @staticmethod
    def for_tts_audience(lang):
        return ""


class World:
    """Records what each stage was asked to do."""

    def __init__(self, say_mod):
        self.say = say_mod
        self.summarize: list[dict] = []
        self.say_runs: list[dict] = []
        self.provider_calls: list[tuple[str, str, str]] = []  # (provider, lang, voice)
        self.ok = {"openai": False, "edge": True, "piper": True}
        self.exact_piper: set[str] = set()
        self.any_piper = True
        self.summarize_ok = True

    # summarize.py stand-in: answers in the --output-language it was given
    def summarize_run(self, cmd, kw):
        out = cmd[cmd.index("--output-language") + 1] if "--output-language" in cmd else ""
        base = cmd[cmd.index("--lang") + 1]
        self.summarize.append({"lang": base, "output_language": out, "cmd": list(cmd)})
        if not self.summarize_ok:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
        want = _norm(out or base)
        return subprocess.CompletedProcess(cmd, 0, stdout=SUMMARY.get(want, f"[{want}]") + "\n", stderr="")

    # say.py, for real, in-process
    def say_run(self, cmd, kw):
        names = [Path(str(c)).name for c in cmd]
        i = names.index("say.py")
        argv = ["say.py", *[str(c) for c in cmd[i + 1:]]]
        say = self.say
        world = self

        def rec(name):
            def _f(out_path, text, lang, *rest):
                if name == "edge":
                    voice = say._edge_voice_for(lang)
                    if not voice:
                        return False
                elif name == "openai":
                    voice = say._openai_voice_for(lang, rest[0] if rest else None)
                else:
                    model = say._piper_model_for(lang)
                    if model is None:
                        return False
                    voice = model.stem
                world.provider_calls.append((name, lang, voice))
                if not world.ok[name]:
                    return False
                getattr(say, "_CHOSEN", {}).update({"voice": voice, "model": ""})
                Path(out_path).write_bytes(b"ID3" + b"\x00" * 64)
                return True
            return _f

        say._try_openai = rec("openai")
        say._try_edge = rec("edge")
        say._try_piper = rec("piper")
        say._request_missing_piper_model = lambda lang: "stubbed"
        exact = {_norm(x) for x in self.exact_piper}
        say._piper_model_exact = (lambda lang: Path(f"/models/{lang}-native.onnx")
                                  if _norm(lang) in exact else None)

        def _piper_model_for(lang):
            if _norm(lang) in exact:
                return Path(f"/models/{lang}-native.onnx")
            return Path("/models/en_US-lessac-medium.onnx") if world.any_piper else None
        say._piper_model_for = _piper_model_for
        getattr(say, "_CHOSEN", {}).clear()
        old_argv = sys.argv
        err, out = io.StringIO(), io.StringIO()
        sys.argv = argv
        try:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                say.main()
        finally:
            sys.argv = old_argv
        self.say_runs.append({"lang": argv[3], "voice_arg": argv[4] if len(argv) > 4 else "",
                              "stderr": err.getvalue()})
        return subprocess.CompletedProcess(cmd, 0, stdout=out.getvalue(), stderr=err.getvalue())

    def run(self, cmd, **kw):
        names = [Path(str(c)).name for c in cmd]
        if "strip_for_tts.py" in names:
            return subprocess.CompletedProcess(cmd, 0, stdout=kw.get("input", ""), stderr="")
        if "summarize.py" in names:
            return self.summarize_run(cmd, kw)
        if "say.py" in names:
            return self.say_run(cmd, kw)
        raise AssertionError(f"unexpected subprocess: {cmd[:3]}")


@pytest.fixture()
def world(monkeypatch):
    for k in ("CORVIN_TTS_PROVIDER", "CORVIN_TTS_LOCAL_ONLY", "CORVIN_TTS_OPENAI_MODEL",
              "CORVIN_TTS_OPENAI_BASE_URL", "OPENAI_BASE_URL", "CORVIN_SAY_NO_FALLBACK"):
        monkeypatch.delenv(k, raising=False)
    for k in list(__import__("os").environ):
        if k.startswith(("CORVIN_EDGE_VOICE_", "CORVIN_PIPER_MODEL_")):
            monkeypatch.delenv(k, raising=False)
    _Profile.pin, _Profile.default, _Profile.voices = "", "en", {}
    monkeypatch.setattr(V, "_profile_module", _Profile)
    monkeypatch.setattr(V, "_PROFILE_OK", True)
    import provider_keys as _pk
    monkeypatch.setattr(_pk, "resolve_key", lambda name: None)  # zero-config: no OpenAI key
    monkeypatch.setattr("corvin_console.routes._compute_license_gate.enforce_voice_summaries",
                        lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "openai", None)
    w = World(_load_say())
    monkeypatch.setattr(V.subprocess, "run", w.run)
    V._openai_tts_forget_verdict()
    return w


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(V.router, prefix="/v1/console")
    rec = SimpleNamespace(tenant_id="_default", sid_fingerprint="fp", tier="owner")
    app.dependency_overrides[deps.require_csrf] = lambda: rec
    app.dependency_overrides[deps.require_session] = lambda: rec
    return TestClient(app)


def _chat(user: str, answer: str, *extra_user: str):
    sess = cr.create_session("_default", title=f"vl-{uuid.uuid4().hex[:6]}")
    for u in extra_user:
        cr._append_turn(sess, "user", [{"kind": "text", "text": u}])
        cr._append_turn(sess, "assistant", [{"kind": "text", "text": "…"}], cli_spawned=True)
    cr._append_turn(sess, "user", [{"kind": "text", "text": user}])
    cr._append_turn(sess, "assistant", [{"kind": "text", "text": answer}], cli_spawned=True)
    return sess


def _tts(client, text, sid=None, lang=None, **extra):
    body = {"text": text, **({"sid": sid} if sid else {}), **({"lang": lang} if lang else {}), **extra}
    r = client.post("/v1/console/voice/tts", json=body)
    assert r.status_code == 200, (r.status_code, r.text, r.headers)
    return r


# ── 1. Detection (the mixed-language rule included) ─────────────────────────

@pytest.mark.parametrize("text,expected", [
    (CASES["de"][0], "de"), (CASES["en"][0], "en"), (CASES["zh-Hans"][0], "zh-Hans"),
    (CASES["es"][0], "es"), (CASES["fr"][0], "fr"), (CASES["ja"][0], "ja"),
    (MIXED[0], "de"),                                  # dominant German; quoted 4 Han chars + code don't flip it
    ("Please fix `数据处理()` in 数据.py, it crashes on empty input.", "en"),
    ("这个函数 `parse_config()` 为什么会报错？", "zh-Hans"),   # code is not counted, the Chinese prose is
    ("And in English?", "en"),
    ("Das ist schön", "de"), ("The Zürich office is open", "en"),
])
def test_detector_picks_the_dominant_language(text, expected):
    found = detect_language_detail(text)
    assert found is not None and _norm(found.lang) == expected, (text, found)


@pytest.mark.parametrize("text", ["", "   ", "OK", "Hi", "42 7 1999",
                                  "```python\nprint(compute(x))\n```", "`foo_bar()` src/main.py --verbose"])
def test_undecidable_text_has_no_language_inside_the_detector(text):
    """Empty / too short / code only → None: the CHAIN decides, never a hidden default."""
    assert detect_language_detail(text) is None


# ── 2. The explicit chain ───────────────────────────────────────────────────

def test_chain_steps_and_the_explicit_last_resort():
    assert _vl().resolve(pin="de", user_text=CASES["en"][0]).source == "operator_pin"
    d = _vl().resolve(user_text=CASES["fr"][0], answer_text=CASES["de"][1])
    assert (d.lang, d.source) == ("fr", "user_message")
    d = _vl().resolve(user_text="OK", recent_user_texts=["ok", CASES["es"][0]])
    assert (d.lang, d.source) == ("es", "recent_user_turns")
    d = _vl().resolve(user_text="👍", answer_text=CASES["ja"][1])
    assert (d.lang, d.source) == ("ja", "answer_text")
    d = _vl().resolve(user_text="OK", caller_hint="zh")
    assert (d.lang, d.source) == ("zh-Hans", "caller_hint")
    d = _vl().resolve(user_text="OK", configured_default="de")
    assert (d.lang, d.source) == ("de", "configured_default")
    d = _vl().resolve(user_text="OK")
    assert (d.lang, d.source) == (_vl().LAST_RESORT_LANG, "last_resort")
    assert d.tried and d.tried[-1] == "configured_default: none"


# ── 3. /voice/tts through the real route: the user's language, a native voice ─

@pytest.mark.parametrize("lang", list(CASES))
def test_voice_tts_speaks_the_users_language_with_its_native_voice(world, client, lang):
    user, answer = CASES[lang]
    sess = _chat(user, answer)
    # The chat page sends its own guess ("en" here: the fallback of a fresh `en`
    # install) — the server decides from the user's message.
    r = _tts(client, answer, sid=sess.sid, lang="en")
    assert world.summarize[-1]["output_language"] == lang
    assert world.say_runs[-1]["lang"] == lang
    assert r.headers["x-corvin-lang"] == lang
    assert r.headers["x-corvin-lang-source"] == "user_message"
    assert r.headers["x-corvin-tts-provider"] == "say.py:edge"
    assert r.headers["x-corvin-tts-voice"] == EDGE_NATIVE[lang]


def test_mixed_language_message_is_summarised_in_its_dominant_language(world, client):
    sess = _chat(*MIXED)
    r = _tts(client, MIXED[1], sid=sess.sid, lang="zh")   # the page's regex says zh (one Han char)
    assert world.summarize[-1]["output_language"] == "de"
    assert r.headers["x-corvin-lang"] == "de"
    assert r.headers["x-corvin-tts-voice"] == "de-DE-KatjaNeural"


def test_short_message_falls_back_to_the_earlier_user_turns(world, client):
    sess = _chat("OK", SUMMARY["es"], CASES["es"][0])
    r = _tts(client, SUMMARY["es"], sid=sess.sid, lang="en")
    assert (r.headers["x-corvin-lang"], r.headers["x-corvin-lang-source"]) == ("es", "recent_user_turns")


def test_sidless_caller_without_language_signal_uses_the_documented_last_resort(world, client):
    _Profile.default = ""                                   # never seeded
    r = _tts(client, "42", system_generated=True)
    assert (r.headers["x-corvin-lang"], r.headers["x-corvin-lang-source"]) == ("en", "last_resort")


def test_operator_language_pin_wins(world, client):
    _Profile.pin = "de"
    sess = _chat(*CASES["en"])
    r = _tts(client, CASES["en"][1], sid=sess.sid, lang="en")
    assert world.summarize[-1]["output_language"] == "de"
    assert (r.headers["x-corvin-lang"], r.headers["x-corvin-lang-source"]) == ("de", "operator_pin")
    assert r.headers["x-corvin-tts-voice"] == "de-DE-KatjaNeural"


# ── 4. Fallback inside the SAME language, then the explicit last resort ────

@pytest.mark.parametrize("lang", ["de", "zh-Hans", "es"])
def test_edge_unavailable_moves_to_piper_in_the_same_language(world, client, lang):
    world.ok["edge"] = False
    world.exact_piper = {lang}
    sess = _chat(*CASES[lang])
    r = _tts(client, CASES[lang][1], sid=sess.sid, lang="en")
    assert r.headers["x-corvin-tts-provider"] == "say.py:piper"
    assert r.headers["x-corvin-tts-voice"] == f"{lang}-native"
    assert r.headers["x-corvin-lang"] == lang
    assert "x-corvin-tts-last-resort" not in r.headers
    assert all(call[1] == lang for call in world.provider_calls), world.provider_calls


def test_no_same_language_voice_reaches_the_documented_last_resort(world, client):
    world.ok["edge"] = False                     # offline
    world.exact_piper = set()                    # only the English offline voice is installed
    sess = _chat(*CASES["de"])
    r = _tts(client, CASES["de"][1], sid=sess.sid)
    assert r.headers["x-corvin-tts-provider"] == "say.py:piper"
    assert r.headers["x-corvin-tts-last-resort"] == "piper-other-language"
    assert r.headers["x-corvin-lang"] == "de"     # the language is reported honestly


def test_no_path_speaks_german_or_chinese_with_an_english_voice(world, client):
    """Every reachable non-last-resort path for de/zh text uses a voice of that language."""
    for lang in ("de", "zh-Hans"):
        for edge_ok, exact in ((True, set()), (False, {lang})):
            world.ok["edge"], world.exact_piper = edge_ok, exact
            world.provider_calls.clear()
            sess = _chat(*CASES[lang])
            r = _tts(client, CASES[lang][1], sid=sess.sid, lang="en")
            assert "x-corvin-tts-last-resort" not in r.headers
            voice = r.headers["x-corvin-tts-voice"]
            assert not voice.lower().startswith(("en-", "en_")), (lang, voice)
    # say.py's edge tier used to answer en-US-AriaNeural for any unlisted language
    assert world.say._edge_voice_for("yo") is None
    assert world.say._edge_voice_for("de") == "de-DE-KatjaNeural"


def test_unavailable_summary_speaks_the_raw_text_in_its_own_language(world, client):
    """No summary → the raw answer is spoken; its voice follows ITS language."""
    world.summarize_ok = False
    _Profile.pin = "de"                              # decided: German …
    sess = _chat(*CASES["zh-Hans"])
    r = _tts(client, CASES["zh-Hans"][1], sid=sess.sid)
    assert (r.headers["x-corvin-lang"], r.headers["x-corvin-lang-source"]) == ("zh-Hans", "spoken_text")
    assert r.headers["x-corvin-tts-voice"] == "zh-CN-XiaoxiaoNeural"


# ── 5. The user's own OpenAI key: model, voice and accent hint per language ─

class _FakeSpeech:
    def __init__(self, store, fail_models=()):
        self.store, self.fail_models = store, set(fail_models)

    def create(self, **kw):
        self.store.append({k: v for k, v in kw.items() if k != "input"})
        if kw["model"] in self.fail_models:
            err = RuntimeError("model not found")
            err.status_code = 404
            raise err
        return types.SimpleNamespace(content=b"OggS" + b"\x00" * 32)


@pytest.fixture()
def own_key(monkeypatch, world):
    calls: list[dict] = []
    state = {"fail": ()}
    fake = types.SimpleNamespace(OpenAI=lambda **kw: types.SimpleNamespace(
        audio=types.SimpleNamespace(speech=_FakeSpeech(calls, state["fail"]))))
    monkeypatch.setitem(sys.modules, "openai", fake)
    import provider_keys as _pk
    monkeypatch.setattr(_pk, "resolve_key", lambda n: "sk-test-fake" if n == "tts_openai_api_key" else None)
    return SimpleNamespace(calls=calls, state=state)


@pytest.mark.parametrize("lang,name", [("de", "German"), ("zh-Hans", "Mandarin Chinese"), ("ja", "Japanese")])
def test_own_openai_key_uses_the_accent_aware_model_per_language(world, client, own_key, lang, name):
    sess = _chat(*CASES[lang])
    r = _tts(client, CASES[lang][1], sid=sess.sid, lang="en")
    call = own_key.calls[-1]
    assert call["model"] == "gpt-4o-mini-tts"
    assert name in call["instructions"] and "native speaker" in call["instructions"]
    assert call["voice"] == ("nova" if lang == "de" else "shimmer")
    assert r.headers["x-corvin-tts-provider"] == "openai"
    assert (r.headers["x-corvin-tts-model"], r.headers["x-corvin-lang"]) == ("gpt-4o-mini-tts", lang)


def test_a_key_without_the_new_model_does_not_fall_back_to_the_accented_tts1_but_to_the_native_voice(world, client, own_key):
    """tts-1 has no accent hint: it reads French with an English accent. The tier steps aside (no verdict) and say.py's native voice speaks."""
    world.say._model_denied_marker("gpt-4o-mini-tts").unlink(missing_ok=True)       # the refusal marker is per sandbox, not per test
    own_key.state["fail"] = ("gpt-4o-mini-tts",)
    before = len(own_key.calls)
    sess = _chat(*CASES["fr"])
    r = _tts(client, CASES["fr"][1], sid=sess.sid)
    asked = [c["model"] for c in own_key.calls[before:]]
    assert asked == ["gpt-4o-mini-tts"], f"tts-1 is never asked for French: {asked}"
    assert r.headers["x-corvin-tts-provider"] == "say.py:edge", r.headers
    assert V._openai_tts_fresh_verdict() is None, "stepping aside is not a failure of the tier"
    world.say._model_denied_marker("gpt-4o-mini-tts").unlink(missing_ok=True)


def test_a_key_without_the_new_model_still_uses_tts1_for_english_where_it_is_native(world, client, own_key):
    world.say._model_denied_marker("gpt-4o-mini-tts").unlink(missing_ok=True)
    own_key.state["fail"] = ("gpt-4o-mini-tts",)
    before = len(own_key.calls)
    sess = _chat(*CASES["en"])
    r = _tts(client, CASES["en"][1], sid=sess.sid)
    assert [c["model"] for c in own_key.calls[before:]] == ["gpt-4o-mini-tts", "tts-1"]
    assert "instructions" not in own_key.calls[-1]
    assert r.headers["x-corvin-tts-model"] == "tts-1"
    assert V._openai_tts_fresh_verdict() is None
    world.say._model_denied_marker("gpt-4o-mini-tts").unlink(missing_ok=True)


def test_operator_pins_still_win(world, client, own_key, monkeypatch):
    _Profile.voices = {"tts_voice_de": "onyx"}
    monkeypatch.setenv("CORVIN_TTS_OPENAI_MODEL", "tts-1-hd")
    sess = _chat(*CASES["de"])
    r = _tts(client, CASES["de"][1], sid=sess.sid)
    assert (own_key.calls[-1]["voice"], own_key.calls[-1]["model"]) == ("onyx", "tts-1-hd")
    assert "instructions" not in own_key.calls[-1]
    assert r.headers["x-corvin-tts-voice"] == "onyx"
    # a pinned provider still reaches say.py untouched (no cloud call)
    monkeypatch.setenv("CORVIN_TTS_PROVIDER", "edge")
    n = len(own_key.calls)
    r = _tts(client, CASES["de"][1], sid=sess.sid)
    assert len(own_key.calls) == n and r.headers["x-corvin-tts-provider"] == "say.py:edge"


# ── 6. Automatic recaps and the on-demand session recap ────────────────────

@pytest.mark.parametrize("lang", ["zh-Hans", "es", "ja"])
def test_task_recap_is_made_and_spoken_in_the_chats_language(world, lang):
    user, answer = CASES[lang]
    sess = _chat(user, answer)
    assert V.generate_and_persist_task_summary("_default", sess.sid, f"t{uuid.uuid4().hex[:8]}",
                                               user_text=user, answer_text=answer)
    assert world.summarize[-1]["output_language"] == lang
    assert world.say_runs[-1]["lang"] == lang
    item = V.list_task_summaries("_default", sess.sid)[0]
    assert (item["lang"], item.get("lang_source")) == (lang, "user_message")


def test_session_recaps_speak_the_language_they_were_made_in(world, client):
    sess = _chat(*CASES["zh-Hans"])
    assert V.generate_and_persist_session_summary("_default", sess.sid, trigger="auto")
    assert world.summarize[-1]["output_language"] == "zh-Hans"
    assert world.say_runs[-1]["lang"] == "zh-Hans"
    r = client.post("/v1/console/voice/session-summary", json={"sid": sess.sid, "lang": "de"})
    assert r.status_code == 200, r.text
    assert world.say_runs[-1]["lang"] == "zh-Hans"
    assert r.headers["x-corvin-lang"] == "zh-Hans"


# ── 7. Readiness: the Voice page sees which voice speaks the language ──────

def test_voice_status_reports_the_voice_plan(world, client, monkeypatch):
    monkeypatch.setattr(V, "_say_module", world.say)
    monkeypatch.setattr(V, "_SAY_STATUS_OK", True)
    world.say.provider_status = lambda: {
        "openai": {"ready": False, "package_installed": False, "model_present": None,
                   "key_configured": False, "detail": "no key"},
        "edge": {"ready": True, "package_installed": True, "model_present": None,
                 "key_configured": None, "detail": "ready"},
        "piper": {"ready": True, "package_installed": True, "model_present": True,
                  "key_configured": None, "detail": "ready"}}
    world.say._piper_model_exact = lambda lang: None
    monkeypatch.setattr(V, "_offline_voice_status", lambda tid: V.OfflineVoiceStatus())
    plan = client.get("/v1/console/voice/status", params={"lang": "zh"}).json()["voice_plan"]
    assert (plan["lang"], plan["language"], plan["source"]) == ("zh-Hans", "Mandarin Chinese", "query")
    assert plan["speaks_with"] == "edge"
    steps = {s["provider"]: s for s in plan["steps"]}
    assert steps["edge"]["voice"] == "zh-CN-XiaoxiaoNeural"
    assert (steps["openai"]["model"], steps["openai"]["accent_hint"]) == ("gpt-4o-mini-tts", True)
    assert steps["piper"]["native"] is False
    default_plan = client.get("/v1/console/voice/status").json()["voice_plan"]
    assert (default_plan["lang"], default_plan["source"]) == ("en", "configured_default")

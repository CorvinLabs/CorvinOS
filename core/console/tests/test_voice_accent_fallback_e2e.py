"""A German answer is never read with an English accent while a native voice can speak it.

Root cause (measured by reading the chain, reproduced here): a key whose OpenAI project cannot use `gpt-4o-mini-tts` (HTTP 400/404) fell back to
`tts-1` with the English-native voice `nova`, which reads German with an English accent - on every machine with such a key, a fresh Windows
install included. Now the accented model steps aside for the native edge voice and comes back only AFTER edge, before any offline voice of another
language; the console tells its client which tiers were passed over and why (`X-Corvin-TTS-Skipped`).

Real say.py subprocess (stand-ins only for the paid/networked SDKs), the real HTTP route for the header.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[3] / "corvin_operator" / "voice" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
_CONSOLE = Path(__file__).resolve().parents[1]
if str(_CONSOLE) not in sys.path:
    sys.path.insert(0, str(_CONSOLE))

import tts_voice_table as T  # noqa: E402


# ---- the shared rule ---------------------------------------------------------------------------------------------------------------

def test_a_model_without_the_accent_hint_is_accented_for_every_language_but_english():
    assert T.is_accented("tts-1", "de") and T.is_accented("tts-1-hd", "fr-CA") and T.is_accented("tts-1", "zh-Hans")
    assert not T.is_accented("tts-1", "en") and not T.is_accented("tts-1", "en-GB"), "English is native"
    assert not T.is_accented("gpt-4o-mini-tts", "de"), "the gpt-4o family takes the accent instructions"
    assert not T.is_accented("tts-1", ""), "no language: nothing to say"


def test_the_openai_tier_defers_only_when_a_native_voice_exists_and_the_model_was_not_pinned():
    assert T.defers_to_native("tts-1", "de") is True
    assert T.defers_to_native("tts-1", "de", pinned=True) is False, "a pinned model is the operator's instruction"
    assert T.defers_to_native("gpt-4o-mini-tts", "de") is False
    assert T.defers_to_native("tts-1", "en") is False
    assert T.defers_to_native("tts-1", "xx") is False, "no edge voice for the language: the accented one is all there is"


# ---- the real say.py, with stand-in SDKs ---------------------------------------------------------------------------------------------

def _stand_ins(tmp: Path, *, openai_models: dict[str, int], edge: str) -> Path:
    """A directory first on PYTHONPATH with fake `openai` and `edge_tts` packages. openai_models: model -> HTTP status it answers (0 = works);
    edge: "ok" | "fail" (raises TimeoutError)."""
    d = tmp / "fakes"
    (d / "openai").mkdir(parents=True, exist_ok=True)
    (d / "openai" / "__init__.py").write_text(
        "import os\n"
        f"STATUS = {openai_models!r}\n"
        "class RateLimitError(Exception): pass\n"
        "class _Resp:\n"
        "    def read(self): return b'OggS' + b'\\0' * 64\n"
        "class _Speech:\n"
        "    def create(self, model, voice, input, response_format=None, instructions=None, **kw):\n"
        "        open(os.environ['FAKE_LOG'], 'a').write(f'openai model={model} voice={voice} instr={bool(instructions)}\\n')\n"
        "        st = STATUS.get(model, 0)\n"
        "        if st:\n"
        "            e = Exception('denied'); e.status_code = st; raise e\n"
        "        return _Resp()\n"
        "class _Audio:\n"
        "    speech = _Speech()\n"
        "class OpenAI:\n"
        "    def __init__(self, **kw): self.audio = _Audio()\n"
    )
    (d / "edge_tts").mkdir(exist_ok=True)
    (d / "edge_tts" / "__init__.py").write_text(
        "import os\n"
        f"MODE = {edge!r}\n"
        "class Communicate:\n"
        "    def __init__(self, text, voice):\n"
        "        open(os.environ['FAKE_LOG'], 'a').write(f'edge voice={voice}\\n'); self.voice = voice\n"
        "    async def save(self, path):\n"
        "        if MODE == 'fail': raise TimeoutError()\n"
        "        open(path, 'wb').write(b'ID3' + b'\\0' * 64)\n"
    )
    return d


def _say(tmp: Path, lang: str, *, openai_models, edge, env=None):
    fakes = _stand_ins(tmp, openai_models=openai_models, edge=edge)
    out = tmp / "out.mp3"
    log = tmp / "calls.log"
    log.write_text("")
    cfg = tmp / "cfg"
    full = {**os.environ, "PYTHONPATH": f"{fakes}{os.pathsep}{_SCRIPTS}", "FAKE_LOG": str(log), "OPENAI_API_KEY": "sk-test-fake", "VOICE_CONFIG_DIR": str(cfg),
            "CORVIN_VOICE_NO_AUTO_MODELS": "1", "PYTHONIOENCODING": "utf-8"}
    for k in ("CORVIN_TTS_OPENAI_MODEL", "CORVIN_TTS_PROVIDER", "CORVIN_TTS_LOCAL_ONLY", "OPENAI_BASE_URL", "CORVIN_TTS_OPENAI_BASE_URL"):
        full.pop(k, None)
    full.update(env or {})
    r = subprocess.run([sys.executable, str(_SCRIPTS / "say.py"), str(out), "Hallo! Wie kann ich dir helfen?", lang, ""], capture_output=True, text=True, env=full, timeout=60)
    calls = [ln for ln in log.read_text().splitlines() if ln]
    return r, calls, out


def test_a_key_without_gpt_4o_mini_tts_speaks_german_with_edge_not_with_the_accented_model(tmp_path):
    r, calls, out = _say(tmp_path, "de", openai_models={"gpt-4o-mini-tts": 404}, edge="ok")
    assert r.returncode == 0, r.stderr
    assert "say.py: provider=edge" in r.stderr, r.stderr
    assert "say.py: voice=de-DE-KatjaNeural" in r.stderr, "the native German neural voice"
    assert not any(c.startswith("openai model=tts-1") for c in calls), f"tts-1 was never asked for German: {calls}"
    assert "OpenAI TTS deferred" in r.stderr
    assert out.exists() and out.read_bytes().startswith(b"ID3")


def test_the_accented_model_comes_back_after_edge_and_before_any_other_language_voice(tmp_path):
    r, calls, out = _say(tmp_path, "de", openai_models={"gpt-4o-mini-tts": 404}, edge="fail")
    assert r.returncode == 0, r.stderr
    assert "say.py: provider=openai" in r.stderr, r.stderr
    assert "say.py: model=tts-1" in r.stderr
    assert "last_resort" not in r.stderr, "no English offline voice was needed"
    assert calls.index("edge voice=de-DE-KatjaNeural") < [i for i, c in enumerate(calls) if c.startswith("openai model=tts-1")][0], calls
    assert out.read_bytes().startswith(b"OggS")


def test_english_and_a_pinned_model_are_left_alone(tmp_path):
    r, calls, _ = _say(tmp_path, "en", openai_models={"gpt-4o-mini-tts": 404}, edge="ok")
    assert "say.py: provider=openai" in r.stderr and "say.py: model=tts-1" in r.stderr, "English is native in tts-1"
    (tmp_path / "b").mkdir()
    r2, calls2, _ = _say(tmp_path / "b", "de", openai_models={}, edge="ok", env={"CORVIN_TTS_OPENAI_MODEL": "tts-1"})
    assert "say.py: provider=openai" in r2.stderr and "say.py: model=tts-1" in r2.stderr, "the operator pinned tts-1: it is used, no stepping aside"


def test_a_refused_model_is_not_asked_again_within_the_hour(tmp_path):
    r1, calls1, _ = _say(tmp_path, "de", openai_models={"gpt-4o-mini-tts": 404}, edge="ok")
    assert any(c.startswith("openai model=gpt-4o-mini-tts") for c in calls1), "asked once"
    marker = tmp_path / "cfg" / ".openai-model-denied-gpt-4o-mini-tts"
    assert marker.exists(), "and remembered"
    r2, calls2, _ = _say(tmp_path, "de", openai_models={"gpt-4o-mini-tts": 404}, edge="ok")
    assert not any(c.startswith("openai model=") for c in calls2), f"no second failed round-trip: {calls2}"
    assert "say.py: provider=edge" in r2.stderr


def test_a_pinned_provider_keeps_the_accented_voice(tmp_path):
    r, calls, _ = _say(tmp_path, "de", openai_models={"gpt-4o-mini-tts": 404}, edge="ok", env={"CORVIN_TTS_PROVIDER": "openai"})
    assert "say.py: provider=openai" in r.stderr and "say.py: model=tts-1" in r.stderr, "the operator pinned openai: their instruction"


def test_the_offline_voice_is_fetched_while_the_network_works_and_never_under_local_only(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("say_prefetch", _SCRIPTS / "say.py")
    say = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(say)
    asked = []
    monkeypatch.setattr(say, "_request_missing_piper_model", lambda lang: asked.append(lang) or "started")
    monkeypatch.setattr(say, "_piper_model_exact", lambda lang: None)
    monkeypatch.delenv("CORVIN_VOICE_NO_AUTO_MODELS", raising=False)
    say._maybe_prefetch_offline_voice("de", False)
    assert asked == ["de"], "German is spoken, no German offline voice: fetch it now"
    say._maybe_prefetch_offline_voice("en-GB", False)
    say._maybe_prefetch_offline_voice("de", True)
    assert asked == ["de"], "English needs none; CORVIN_TTS_LOCAL_ONLY asks for no download"
    monkeypatch.setenv("CORVIN_VOICE_NO_AUTO_MODELS", "1")
    say._maybe_prefetch_offline_voice("fr", False)
    assert asked == ["de"], "the operator's switch"
    monkeypatch.delenv("CORVIN_VOICE_NO_AUTO_MODELS")
    monkeypatch.setattr(say, "_piper_model_exact", lambda lang: Path("/x/de.onnx"))
    say._maybe_prefetch_offline_voice("de", False)
    assert asked == ["de"], "an offline voice already there: nothing to fetch"


# ---- the console: the skip reasons reach the client ------------------------------------------------------------------------------

def test_say_skips_is_a_closed_vocabulary_of_tier_reasons():
    from corvin_console.routes import voice as V
    err = ("say.py: OpenAI TTS model gpt-4o-mini-tts unavailable (status=404) — trying tts-1\n"
           "say.py: OpenAI TTS deferred - model tts-1 would speak 'de' with an accent; a native voice goes first\n"
           "say.py: edge-tts failed: TimeoutError\n"
           "say.py: no Piper voice for 'de' on disk — skipping (same language next)\n"
           "say.py: edge-tts failed: TimeoutError\n"
           "say.py: some line with the spoken text Hallo Welt\n")
    assert V._say_skips(err) == "openai=model_unavailable_404;openai=accent_deferred;edge=TimeoutError;piper=no_model"
    assert V._say_skips("") == "" and V._say_skips(None) == ""
    assert V._say_skips("say.py: no OPENAI_API_KEY — skipping OpenAI TTS\nsay.py: edge-tts not installed (pip install edge-tts)") == "openai=no_key;edge=not_installed"
    assert "Hallo" not in V._say_skips(err), "never a spoken word"
    many = "\n".join(f"say.py: edge-tts failed: E{i}" for i in range(20))
    assert len(V._say_skips(many).split(";")) == 6, "at most six"


def test_the_skip_reasons_ride_on_the_http_response(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from corvin_console.routes import voice as V
    from corvin_console.deps import require_csrf

    class Rec:
        tenant_id = "_default"
        sid_fingerprint = "abcd1234"

    def fake_run(cmd, **kw):
        name = Path(cmd[1]).name
        if name == "strip_for_tts.py":
            return subprocess.CompletedProcess(cmd, 0, stdout=kw.get("input", "") or "", stderr="")
        if name == "summarize.py":
            return subprocess.CompletedProcess(cmd, 0, stdout=(kw.get("input") or "")[:200], stderr="")
        out = Path(cmd[2]); out.write_bytes(b"ID3" + b"\0" * 64)
        return subprocess.CompletedProcess(cmd, 0, stdout=str(out), stderr="say.py: edge-tts failed: TimeoutError\nsay.py: provider=openai\nsay.py: model=tts-1\n")

    monkeypatch.setattr(V.subprocess, "run", fake_run)
    monkeypatch.setattr(V, "_try_openai_tts", lambda *a, **k: None)
    monkeypatch.setattr(V, "_resolve_tts_provider", lambda: None)
    monkeypatch.setattr("corvin_console.routes._compute_license_gate.enforce_voice_summaries", lambda *a, **k: None)
    app = FastAPI(); app.include_router(V.router, prefix="/v1/console"); app.dependency_overrides[require_csrf] = lambda: Rec()
    r = TestClient(app).post("/v1/console/voice/tts", json={"text": "Hallo! Wie kann ich dir helfen? Ich lese Code und führe Tests aus.", "lang": "auto"})
    assert r.status_code == 200
    assert r.headers["x-corvin-tts-skipped"] == "edge=TimeoutError"
    assert r.headers["x-corvin-tts-provider"] == "say.py:openai" and r.headers["x-corvin-tts-model"] == "tts-1"

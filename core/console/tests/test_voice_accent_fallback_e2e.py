"""The speaking order is OpenAI, Edge, Piper - also for a key that may only use the older OpenAI model.

Such a key (HTTP 400/404 for `gpt-4o-mini-tts`) falls back to `tts-1` inside the OpenAI step. From 2026-12-18 to 2026-12-29 that model stepped
aside for the native edge voice because it reads German with an accent; the operator decided that the order holds everywhere. The console tells
its client which tiers were passed over and why (`X-Corvin-TTS-Skipped`).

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


def test_openai_speaks_first_even_when_only_the_older_model_is_allowed(tmp_path):
    r, calls, out = _say(tmp_path, "de", openai_models={"gpt-4o-mini-tts": 404}, edge="ok")
    assert r.returncode == 0, r.stderr
    assert "say.py: provider=openai" in r.stderr and "say.py: model=tts-1" in r.stderr, r.stderr
    assert not any(c.startswith("edge") for c in calls), calls
    assert out.read_bytes().startswith(b"OggS")


def test_edge_speaks_when_openai_cannot_and_piper_is_asked_last(tmp_path):
    down = {"gpt-4o-mini-tts": 401, "tts-1": 401}
    r, calls, _ = _say(tmp_path, "de", openai_models=down, edge="ok")
    assert "say.py: provider=edge" in r.stderr and "voice=de-DE-KatjaNeural" in r.stderr, r.stderr
    assert [c.split()[0] for c in calls] == ["openai", "edge"]
    (tmp_path / "b").mkdir()
    for pin in ({}, {"CORVIN_TTS_PROVIDER": "openai"}):
        r, calls, _ = _say(tmp_path / "b", "de", openai_models=down, edge="fail", env=pin)
        at = [r.stderr.find(s) for s in ("OpenAI TTS failed", "edge-tts failed", "Piper")]
        assert -1 not in at and at == sorted(at), r.stderr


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
    assert [c.split()[1] for c in calls2] == ["model=tts-1"], f"no second failed round-trip: {calls2}"
    assert "say.py: provider=openai" in r2.stderr


def test_a_pinned_provider_uses_the_older_model_too(tmp_path):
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
           "say.py: edge-tts failed: TimeoutError\n"
           "say.py: no Piper voice for 'de' on disk — skipping (same language next)\n"
           "say.py: edge-tts failed: TimeoutError\n"
           "say.py: some line with the spoken text Hallo Welt\n")
    assert V._say_skips(err) == "openai=model_unavailable_404;edge=TimeoutError;piper=no_model"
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

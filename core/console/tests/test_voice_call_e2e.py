"""Voice call end to end: real speech (Piper) through the real WebSocket into real Whisper.

No speech model is mocked. Skipped where the local models are not installed.
"""
from __future__ import annotations

import base64
import contextlib
import io
import os
import shutil
import socket
import subprocess
import threading
import time
import sys
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (_REPO, _REPO / "core" / "console", _REPO / "corvin_operator" / "voice" / "scripts",
           _REPO / "corvin_operator" / "bridges" / "shared", _REPO / "corvin_operator" / "forge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from corvin_console import voice_call as vc  # noqa: E402

_MODELS = Path.home() / ".config" / "corvin-voice"


def _speech(text: str) -> bytes:
    """PCM16 mono 16 kHz of ``text`` with silence around it."""
    with wave.open(io.BytesIO(vc._piper(text, "de"))) as w:
        rate = w.getframerate()
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32)
    n = int(len(samples) * vc.SAMPLE_RATE / rate)
    out = np.interp(np.linspace(0, len(samples) - 1, n), np.arange(len(samples)), samples).astype("<i2")
    silence = np.zeros(vc.SAMPLE_RATE, dtype="<i2")
    return np.concatenate([silence // 1, out, silence]).tobytes()


# ── engine ───────────────────────────────────────────────────────────────────

def test_endpointer_cuts_one_utterance_and_ignores_clicks():
    t = np.arange(vc.SAMPLE_RATE) / vc.SAMPLE_RATE
    tone = (np.sin(2 * np.pi * 220 * t) * 8000).astype("<i2").tobytes()
    quiet = b"\x00\x00" * vc.SAMPLE_RATE
    ep = vc.Endpointer()
    kinds = [k for k, _ in ep.feed(quiet + tone + quiet)]
    assert kinds == ["speech_start", "utterance"]
    click = tone[: vc.SAMPLE_RATE // 10]  # 50 ms
    assert [k for k, _ in vc.Endpointer().feed(quiet + click + quiet)] == []


@pytest.mark.parametrize("said,kind", [
    ("Hallo!", "smalltalk"), ("Hörst du mich?", "smalltalk"), ("Danke.", "smalltalk"),
    ("Tschüss!", "hangup"), ("Äh", "ignore"), ("[Musik]", "ignore"),
    ("Danke, und jetzt lösche die alte Datei.", "delegate"),
    ("Welche Aufgaben sind offen?", "delegate"),
])
def test_classify(said, kind):
    assert vc.classify(said, "de")[0] == kind


def test_spoken_slash_command_is_neutralised():
    assert vc.classify("/new bitte alles", "de") == ("delegate", "new bitte alles")


def test_speakable_drops_markup_and_shortens():
    text = "## Fertig\n- **Alles** grün, siehe [Log](http://x/y).\n```py\nprint(1)\n```\n" + "Noch ein Satz. " * 60
    out = vc.speakable(text, "de")
    assert out.startswith("Fertig Alles grün, siehe Log.")
    assert "print" not in out and "http" not in out and "**" not in out
    assert len(out) < 400 and out.endswith("Der Rest steht im Chat.")


# ── socket ───────────────────────────────────────────────────────────────────

@pytest.fixture
def models(tmp_path, monkeypatch):
    """Sandboxed CorvinOS home whose voice folder points at the installed speech models."""
    if not (_MODELS / "piper-models").is_dir() or not (_MODELS / "whisper-models").is_dir():
        pytest.skip("local speech models not installed")
    pytest.importorskip("piper")
    pytest.importorskip("pywhispercpp")
    cfg = tmp_path / "voice"
    cfg.mkdir()
    for name in ("piper-models", "whisper-models"):
        (cfg / name).symlink_to(_MODELS / name)
    monkeypatch.setenv("VOICE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CORVIN_TTS_LOCAL_ONLY", "1")
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path / "corvin"))


@pytest.fixture
def call(models, monkeypatch):
    from fastapi import FastAPI  # noqa: PLC0415
    from fastapi.testclient import TestClient  # noqa: PLC0415
    from corvin_console import chat_runtime  # noqa: PLC0415
    from corvin_console.routes import voice_call as route  # noqa: PLC0415

    monkeypatch.setattr(route, "_lang", lambda: "de")
    sess = chat_runtime.create_session("_default")
    rec = MagicMock(tenant_id="_default", sid_fingerprint="fp-voice-call")
    app = FastAPI()
    app.include_router(route.router, prefix="/v1/console")
    with patch.object(route.session_auth, "load_session", return_value=rec):
        client = TestClient(app)
        client.cookies.set("corvin_console_sid", "valid")
        yield MagicMock(client=client, url=f"/v1/console/chat/sessions/{sess.sid}/voice-call",
                        sess=sess, rt=chat_runtime)


def _stream(ws, pcm: bytes) -> None:
    for i in range(0, len(pcm), 3200):
        ws.send_bytes(pcm[i:i + 3200])


def _until(ws, kind: str) -> list[dict]:
    seen = []
    while not seen or seen[-1]["type"] != kind:
        seen.append(ws.receive_json())
        assert seen[-1]["type"] != "error", seen[-1]
    return seen


def test_work_is_handed_to_the_chat_and_its_answer_is_spoken(call):
    with call.client.websocket_connect(call.url) as ws:
        _until(ws, "ready")
        _stream(ws, _speech("Welche Aufgaben sind heute noch offen?"))
        events = _until(ws, "audio")
        delegate = next(e for e in events if e["type"] == "delegate")
        assert "Aufgaben" in delegate["text"] and "offen" in delegate["text"]
        assert events[-1]["kind"] == "ack"

        ws.send_json({"type": "announce", "text": "**Drei** Aufgaben sind offen."})
        answer = _until(ws, "audio")[-1]
        assert answer["text"] == "Drei Aufgaben sind offen."
        assert base64.b64decode(answer["wav"])[:4] == b"RIFF"


def test_small_talk_is_answered_locally_and_recorded(call):
    with call.client.websocket_connect(call.url) as ws:
        _until(ws, "ready")
        _stream(ws, _speech("Hallo, wie geht es dir?"))
        events = _until(ws, "audio")
        assert not any(e["type"] == "delegate" for e in events), events
        assert events[-1]["kind"] == "smalltalk"
    turns = call.rt._turns_path(call.sess.tenant_id, call.sess.sid).read_text(encoding="utf-8")
    assert "Bestens, danke." in turns


def test_foreign_origin_and_missing_session_are_closed(call):
    from starlette.websockets import WebSocketDisconnect  # noqa: PLC0415

    with call.client.websocket_connect(call.url, headers={"origin": "https://evil.example"}) as ws:
        with pytest.raises(WebSocketDisconnect) as err:
            ws.receive_json()
    assert err.value.code == 4403
    with call.client.websocket_connect("/v1/console/chat/sessions/nope/voice-call") as ws:
        with pytest.raises(WebSocketDisconnect) as err:
            ws.receive_json()
    assert err.value.code == 4404


def test_route_is_mounted_in_the_console_app():
    from fastapi import FastAPI  # noqa: PLC0415
    from fastapi.testclient import TestClient  # noqa: PLC0415
    from starlette.websockets import WebSocketDisconnect  # noqa: PLC0415
    from corvin_console import app as console_app  # noqa: PLC0415

    app = FastAPI()
    app.include_router(console_app.router, prefix="/v1/console")
    client = TestClient(app, base_url="http://127.0.0.1")
    with client.websocket_connect("/v1/console/chat/sessions/x/voice-call") as ws:
        with pytest.raises(WebSocketDisconnect) as err:
            ws.receive_json()
    assert err.value.code == 4401


_PLUGIN = Path.home() / "projects" / "Corvin-Marketplace" / "plugins" / "buildin" / "integration" / "ide_chat" / "vscode"


def _wav_file(tmp_path: Path, said: str) -> Path:
    wav = tmp_path / "mic.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(vc.SAMPLE_RATE)
        w.writeframes(_speech(said))
    return wav


@contextlib.contextmanager
def _sandbox_console(monkeypatch):
    """The real console router on a free local port; never the live one."""
    import uvicorn  # noqa: PLC0415
    from fastapi import FastAPI  # noqa: PLC0415
    from corvin_console import app as console_app  # noqa: PLC0415
    from corvin_console.routes import voice_call as route  # noqa: PLC0415

    monkeypatch.setattr(route, "_lang", lambda: "de")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = FastAPI()
    app.include_router(console_app.router, prefix="/v1/console")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert time.monotonic() < deadline, "sandbox console did not start"
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)


@pytest.mark.parametrize("said,expected", [("Welche Aufgaben sind noch offen?", "delegate"), ("Hallo!", "smalltalk")])
def test_vscode_plugin_call_against_a_sandbox_console(models, tmp_path, monkeypatch, said, expected):
    """The plugin's own VoiceCall (node) over a real server socket: login, chat, audio in, audio out."""
    script = _PLUGIN / "test" / "voiceCall.live.mjs"
    if not script.exists() or not shutil.which("node"):
        pytest.skip("ide_chat plugin checkout or node not available")
    wav = _wav_file(tmp_path, said)
    with _sandbox_console(monkeypatch) as url:
        run = subprocess.run(["node", str(script), str(wav), expected], capture_output=True, text=True,
                             timeout=90, env={**os.environ, "CORVIN_URL": url})
    assert run.returncode == 0, run.stdout + run.stderr


def test_call_uses_a_fast_model_although_dictation_would_pick_a_large_one(models, monkeypatch):
    monkeypatch.delenv("CORVIN_STT_LOCAL_MODEL", raising=False)
    assert "medium" not in vc.stt_model_file().name


def test_a_model_that_cannot_load_ends_the_call_with_an_error(call, monkeypatch):
    def broken(_lang):
        raise ValueError("model file is damaged")

    monkeypatch.setattr(vc, "warm_up", broken)
    with call.client.websocket_connect(call.url) as ws:
        assert ws.receive_json()["type"] == "error"


def test_greeting_before_small_talk_stays_small_talk():
    assert vc.classify("Hallo, wie geht es dir?", "de")[0] == "smalltalk"
    assert vc.classify("Hallo, lösche die alte Datei.", "de")[0] == "delegate"


def test_a_quiet_microphone_still_reaches_the_chat(call):
    loud = np.frombuffer(_speech("Welche Aufgaben sind heute noch offen?"), dtype="<i2")
    quiet = (loud * 0.08).astype("<i2").tobytes()
    with call.client.websocket_connect(call.url) as ws:
        _until(ws, "ready")
        _stream(ws, quiet)
        delegate = next(e for e in _until(ws, "audio") if e["type"] == "delegate")
    assert "Aufgaben" in delegate["text"]


def test_the_call_uses_the_voice_summary_chain(models, monkeypatch):
    from corvin_console.routes import voice as route  # noqa: PLC0415

    monkeypatch.delenv("CORVIN_TTS_LOCAL_ONLY")
    order = []
    monkeypatch.setattr(route, "_resolve_tts_provider", lambda: "openai")
    monkeypatch.setattr(route, "_resolve_tts_voice", lambda lang: "nova")
    monkeypatch.setattr(route, "_try_openai_tts", lambda text, lang, voice, tenant: order.append((voice, lang)) or None)
    monkeypatch.setattr(route, "_say_cmd", lambda out, text, lang: order.append("say.py") or ["false"])
    assert vc.synthesize("Die Kette fällt bis Piper durch.", "de")[:4] == b"RIFF"
    assert order == [("nova", "de"), "say.py"]


def _tone(seconds: float, level: int = 8000) -> bytes:
    t = np.arange(int(vc.SAMPLE_RATE * seconds)) / vc.SAMPLE_RATE
    return (np.sin(2 * np.pi * 220 * t) * level).astype("<i2").tobytes()


def test_a_short_call_out_ends_sooner_than_a_sentence():
    quiet = lambda s: b"\x00\x00" * int(vc.SAMPLE_RATE * s)  # noqa: E731
    for speech, pause, ends in ((0.4, 0.6, True), (2.0, 0.6, False), (2.0, 0.85, True)):
        kinds = [k for k, _ in vc.Endpointer().feed(quiet(1) + _tone(speech) + quiet(pause))]
        assert ("utterance" in kinds) is ends, (speech, pause)


def test_noise_under_a_loud_voice_does_not_keep_the_turn_open():
    quiet = b"\x00\x00" * vc.SAMPLE_RATE
    noise = _tone(1.2, level=500)          # well above the quiet room, far below the voice
    kinds = [k for k, _ in vc.Endpointer().feed(quiet + _tone(2.0, level=16000) + noise)]
    assert "utterance" in kinds


@pytest.mark.parametrize("text,open_end", [
    ("Schreib mir eine Funktion und", True), ("Ich möchte, dass,", True), ("Kannst du mir den", True),
    ("Lies die Datei und starte die Tests.", False), ("Mach das.", False), ("Kommst du mit?", False),
])
def test_unfinished(text, open_end):
    assert vc.unfinished(text) is open_end


@pytest.mark.parametrize("heard,sent", [
    (["Schreib eine Funktion und", "teste sie."], "Schreib eine Funktion und teste sie."),
    (["Schreib eine Funktion und"], "Schreib eine Funktion und"),
])
def test_a_thinking_pause_does_not_split_the_request(call, monkeypatch, heard, sent):
    seen = []

    def fake_transcribe(pcm, _lang):       # one word group per tone heard so far
        if pcm.count(b"\x00\x00") == len(pcm) // 2:
            return ""
        seen.append(len(pcm))
        return " ".join(heard[:len(seen)])

    monkeypatch.setattr(vc, "transcribe", fake_transcribe)
    quiet = b"\x00\x00" * vc.SAMPLE_RATE
    with call.client.websocket_connect(call.url) as ws:
        _until(ws, "ready")
        for _ in heard:
            _stream(ws, quiet + _tone(1.5) + quiet)
        delegates = [e for e in _until(ws, "audio") if e["type"] == "delegate"]
    assert [e["text"] for e in delegates] == [sent]


_JETBRAINS = Path(os.environ.get("CORVIN_JETBRAINS_DIR") or _PLUGIN.parent / "jetbrains")
_JBR = Path("/snap/pycharm-professional/current")


@pytest.mark.parametrize("said,expected", [("Welche Aufgaben sind noch offen?", "delegate"), ("Hallo!", "smalltalk")])
def test_jetbrains_plugin_call_against_a_sandbox_console(models, tmp_path, monkeypatch, said, expected):
    """The JetBrains plugin's VoiceCall (Java) over a real server socket."""
    javac, gson = _JBR / "jbr" / "bin" / "javac", _JBR / "lib" / "intellij.libraries.gson.jar"
    if not (_JETBRAINS / "src" / "test" / "java").is_dir() or not javac.exists():
        pytest.skip("JetBrains plugin checkout or JDK not available")
    src = f"{_JETBRAINS}/src/main/java:{_JETBRAINS}/src/test/java"
    main = _JETBRAINS / "src" / "test" / "java" / "com" / "corvinlabs" / "corvinos" / "chat" / "VoiceCallE2E.java"
    if not main.exists():
        pytest.skip("this checkout of the JetBrains plugin has no voice call")
    out = tmp_path / "classes"
    subprocess.run([str(javac), "--release", "21", "-encoding", "UTF-8", "-cp", str(gson), "-sourcepath", src,
                    "-d", str(out), str(main)], check=True, capture_output=True, timeout=120)
    wav = _wav_file(tmp_path, said)
    with _sandbox_console(monkeypatch) as url:
        run = subprocess.run([str(javac.parent / "java"), "-cp", f"{out}:{gson}",
                              "com.corvinlabs.corvinos.chat.VoiceCallE2E", url, str(wav), expected],
                             capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stdout + run.stderr

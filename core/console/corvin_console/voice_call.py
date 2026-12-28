"""Local voice-call engine: endpointing, speech recognition, instant replies, speech output.

Speech is recognised on this host (whisper.cpp). Replies are spoken by the same chain as the voice
summary (OpenAI, Edge, Piper): the first two send the spoken TEXT to that provider;
``CORVIN_TTS_LOCAL_ONLY=1`` or a ``piper`` pin keeps it local. Work is never done here: an utterance that is not small talk
is handed back to the client, which sends it as an ordinary chat message through
the chat's own gates.
"""
from __future__ import annotations

import io
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import wave
from collections import deque
from pathlib import Path

import numpy as np

_log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
_FRAME = SAMPLE_RATE // 50  # 20 ms
_FRAME_BYTES = _FRAME * 2


class Endpointer:
    """Cuts a continuous PCM16 mono 16 kHz stream into utterances (energy based)."""

    START_FRAMES = 5       # 100 ms of voice starts an utterance
    END_FRAMES_SHORT = 28  # 560 ms of silence ends a short call-out ("ja", "stopp", "hallo")
    END_FRAMES = 40        # 800 ms ends a longer sentence: people pause more inside those
    SHORT_VOICED = 40      # up to 800 ms of voice counts as short
    MIN_VOICED = 12        # less than 240 ms of voice is a click, not speech
    MAX_FRAMES = 30 * 50   # 30 s
    PREROLL = 15           # 300 ms kept from before the start

    def __init__(self) -> None:
        self.assistant_speaking = False
        self._floor = 0.004
        self._rest = b""
        self._preroll: deque[bytes] = deque(maxlen=self.PREROLL)
        self._reset()

    def _reset(self) -> None:
        self._frames: list[bytes] = []
        self._run = 0
        self._silence = 0
        self._voiced = 0
        self._peak = 0.0
        self._active = False

    @property
    def active(self) -> bool:
        """True while somebody is speaking."""
        return self._active

    def feed(self, pcm: bytes) -> list[tuple[str, bytes]]:
        """Return ``("speech_start", b"")`` and ``("utterance", pcm)`` events."""
        events: list[tuple[str, bytes]] = []
        data = self._rest + pcm
        usable = len(data) - len(data) % _FRAME_BYTES
        self._rest = data[usable:]
        for off in range(0, usable, _FRAME_BYTES):
            frame = data[off:off + _FRAME_BYTES]
            samples = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(samples * samples)))
            # low floor: a microphone turned down to ~10 % still has to start an utterance
            threshold = max(self._floor * 3.0, 0.005)
            if self.assistant_speaking:
                threshold *= 2.5  # residual echo must not interrupt the reply
            voiced = rms > threshold
            if not self._active:
                if voiced:
                    self._run += 1
                else:
                    self._run = 0
                    self._floor = 0.95 * self._floor + 0.05 * min(rms, 0.05)
                self._preroll.append(frame)
                if self._run >= self.START_FRAMES:
                    self._active = True
                    self._frames = list(self._preroll)
                    self._voiced = self._run
                    events.append(("speech_start", b""))
                continue
            self._frames.append(frame)
            # Going on needs less than starting (soft word endings), but more than the room noise under a loud voice.
            self._peak = max(self._peak, rms)
            if rms > max(threshold * 0.7, self._peak * 0.08):
                self._voiced += 1
                self._silence = 0
            else:
                self._silence += 1
            end = self.END_FRAMES_SHORT if self._voiced <= self.SHORT_VOICED else self.END_FRAMES
            if self._silence >= end or len(self._frames) >= self.MAX_FRAMES:
                if self._voiced >= self.MIN_VOICED:
                    events.append(("utterance", b"".join(self._frames)))
                self._preroll.clear()
                self._reset()
        return events


# ── What to do with an utterance ─────────────────────────────────────────────

# Whisper invents these on noise or silence.
_HALLUCINATION = re.compile(
    r"^\W*(untertitel|vielen dank f(ü|ue)rs zu(schauen|h(ö|oe)ren)|thanks for watching|"
    r"subtitles by|amara\.org)", re.I)
_FILLER = re.compile(r"^(ä+h*m*|h+m+|uh+m*|um+|mhm+)$", re.I)

# A sentence that stops on one of these is not finished: the speaker is thinking.
_OPEN_END = re.compile(
    r"(,|\.\.\.|…|-|\b(und|oder|aber|weil|dass|wenn|denn|sowie|sondern|damit|ob|also|den|dem|einen|einem|eine|ein|"
    r"ä+h+m*|and|or|but|because|that|if|the|a|an|uh+m*)\b[.!]?)\s*$", re.I)


def unfinished(text: str) -> bool:
    """True when the words so far ask for a continuation."""
    clean = text.strip()
    return bool(clean) and not clean.endswith("?") and bool(_OPEN_END.search(clean))


# Whole-utterance matches only: "danke, und jetzt lösche X" must be delegated.
_INTENTS: tuple[tuple[str, str, str, str], ...] = (
    ("hangup", r"(bitte )?(leg(e)? auf|auflegen|anruf beenden|tsch(ü|ue)ss|bis sp(ä|ae)ter|hang up|end (the )?call|goodbye|bye)",
     "Bis später!", "Talk soon!"),
    ("smalltalk", r"(hallo|hi|hey|guten (morgen|tag|abend)|servus|moin|hello)( corvin)?",
     "Hallo! Was liegt an?", "Hello! What can I do for you?"),
    ("smalltalk", r"((hallo|hey) )?(h(ö|oe)rst du mich|kannst du mich (h(ö|oe)ren|verstehen)|bist du (noch )?da|can you hear me|are you there)",
     "Ja, ich höre dich gut.", "Yes, I can hear you."),
    ("smalltalk", r"(danke|vielen dank|dankesch(ö|oe)n|super danke|danke sch(ö|oe)n|thanks|thank you)( dir)?",
     "Sehr gern!", "You're welcome!"),
    ("smalltalk", r"(wie geht('?s| es) dir|how are you)",
     "Bestens, danke. Womit fangen wir an?", "Doing great, thanks. Where shall we start?"),
)


def classify(text: str, lang: str) -> tuple[str, str]:
    """``(kind, payload)``: ignore · smalltalk · hangup (payload = reply) · delegate (payload = text)."""
    clean = text.strip()
    bare = " ".join(re.sub(r"[^\w\s']", " ", clean.lower()).split())
    if (not bare or _FILLER.match(bare) or _HALLUCINATION.match(clean)
            or clean.startswith(("[", "(", "*"))):
        return "ignore", ""
    # "Hallo, wie geht es dir?" is still small talk.
    rest = re.sub(r"^(hallo|hi|hey|servus|moin|hello)( corvin)? ", "", bare)
    for kind, pattern, de, en in _INTENTS:
        if re.fullmatch(pattern, bare) or re.fullmatch(pattern, rest):
            return kind, de if lang == "de" else en
    # A spoken sentence must never be read as a slash command.
    return "delegate", clean.lstrip("/ ")


def speakable(text: str, lang: str, limit: int = 350) -> str:
    """The first sentences of a chat answer, without markup; the rest stays on screen."""
    out = re.sub(r"```.*?(```|\Z)", " ", text, flags=re.S)
    out = re.sub(r"(?m)^\s*\|.*$", " ", out)
    out = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", out)
    out = re.sub(r"https?://\S+", " ", out)
    out = re.sub(r"(?m)^\s*(#{1,6}|>|[-*+]|\d+\.)\s+", "", out)
    out = re.sub(r"[*_`~]|[\U0001F000-\U0001FAFF☀-➿]️?", "", out)
    out = " ".join(out.split())
    more = "Der Rest steht im Chat." if lang == "de" else "The rest is in the chat."
    if not out:
        return more if text.strip() else ""
    if len(out) <= limit:
        return out
    picked = ""
    for sentence in re.split(r"(?<=[.!?:])\s+", out):
        if len(picked) + len(sentence) > limit:
            break
        picked = f"{picked} {sentence}".strip()
    return f"{picked or out[:limit].rsplit(' ', 1)[0]} {more}"


ACK = {"de": "Alles klar.", "en": "All right."}   # short: the plugin cannot listen while it plays


def phrase_lang(lang: str) -> str:
    """The fixed phrases exist in German and English; any other language hears the English ones."""
    return "de" if lang == "de" else "en"


# ── Local models ─────────────────────────────────────────────────────────────

_tts_lock = threading.Lock()
_voices: dict[str, object] = {}
_cache: dict[tuple[str, str, str], bytes] = {}


def _voice_model(lang: str) -> Path | None:
    from stt.local_whisper import _resolve_voice_config_dir  # noqa: PLC0415 - voice scripts on sys.path

    models = _resolve_voice_config_dir() / "piper-models"
    prefix = "de_" if lang == "de" else "en_"
    found = sorted(models.glob(f"{prefix}*.onnx"), key=lambda p: (not p.stem.endswith("medium"), p.name))
    return found[0] if found else None


def availability(lang: str) -> str | None:
    """None when a call can run, otherwise the reason it cannot."""
    try:
        import piper  # noqa: F401, PLC0415
        from stt.local_whisper import LocalWhisperProvider  # noqa: PLC0415
    except ImportError:
        return "Local speech packages are not installed (piper, whisper). Finish the setup under Settings → Voice."
    if not LocalWhisperProvider().is_available():
        return "The local speech recognition is not installed. Finish the setup under Settings → Voice."
    if _voice_model(lang) is None:
        return "No local Piper voice for this language is downloaded. Finish the setup under Settings → Voice."
    return None


def _ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # noqa: PLC0415
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return ""


def _to_wav(audio: bytes) -> bytes | None:
    """Every client of the call plays WAV."""
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        return None
    with tempfile.TemporaryDirectory(prefix="corvin_call_tts_") as tmp:
        src, wav = Path(tmp) / "speech.bin", Path(tmp) / "speech.wav"
        src.write_bytes(audio)
        subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", str(src), "-ac", "1", str(wav)],
                       check=True, capture_output=True, timeout=20)
        return wav.read_bytes()


def _summary_chain(text: str, lang: str, tenant_id: str) -> bytes | None:
    """The voice summary's own provider chain (OpenAI, then say.py: Edge, Piper) with its pins,
    profile voice and local-only rule; None so that the in-process Piper voice speaks."""
    try:
        from .routes import voice as route  # noqa: PLC0415

        provider = route._resolve_tts_provider()
        if provider in (None, "openai"):
            audio = route._try_openai_tts(text, lang, route._resolve_tts_voice(lang), tenant_id)
            if audio is not None:
                return _to_wav(audio)
        with tempfile.TemporaryDirectory(prefix="corvin_call_say_") as tmp:
            out = Path(tmp) / "say.opus"
            proc = subprocess.run(route._say_cmd(out, text, lang), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", env=route._say_env(), timeout=30)
            if proc.returncode != 0 or not out.is_file() or not out.stat().st_size:
                return None
            return _to_wav(out.read_bytes())
    except Exception as exc:  # noqa: BLE001 - type only: a message could quote the spoken text
        _log.warning("voice call: voice chain failed (%s), using the local voice", type(exc).__name__)
        return None


def synthesize(text: str, lang: str, tenant_id: str = "_default") -> bytes:
    """WAV bytes. Short fixed phrases are cached so they play without delay."""
    key = (lang, text, tenant_id)
    if key in _cache:
        return _cache[key]
    data = _summary_chain(text, lang, tenant_id)
    if data is None:
        return _piper(text, lang)  # not cached: the chain is tried again next time
    if len(text) <= 60 and len(_cache) < 64:
        _cache[key] = data
    return data


def _piper(text: str, lang: str) -> bytes:
    from piper import PiperVoice  # noqa: PLC0415

    with _tts_lock:
        voice = _voices.get(lang)
        if voice is None:
            model = _voice_model(lang)
            if model is None:
                raise RuntimeError("no local voice model")
            voice = _voices[lang] = PiperVoice.load(str(model))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            voice.synthesize_wav(text, wav)
    return buf.getvalue()


# A call needs a reply in about a second. The dictation default may be `medium`, which takes ~7 s per utterance on a CPU.
_FAST_STT_MODELS = ("base-q5_1", "base", "small-q5_1", "small", "tiny-q5_1", "tiny")
_stt_lock = threading.Lock()
_stt_models: dict[str, object] = {}


def stt_model_file() -> Path | None:
    """The fast Whisper model the call uses, or None when only slow ones are downloaded."""
    from stt.local_whisper import _resolve_voice_config_dir  # noqa: PLC0415

    models = _resolve_voice_config_dir() / "whisper-models"
    return next((p for p in (models / f"ggml-{n}.bin" for n in _FAST_STT_MODELS) if p.is_file()), None)


def transcribe(pcm: bytes, lang: str) -> str:
    """Recognise one utterance with a local model only (no cloud fallback)."""
    model_file = stt_model_file()
    if model_file is not None:
        from pywhispercpp.model import Model  # noqa: PLC0415
        from stt.local_whisper import _default_threads  # noqa: PLC0415

        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        peak = float(np.max(np.abs(samples), initial=0.0))
        if 0.005 < peak < 0.15:
            samples = samples * (0.5 / peak)  # a quiet microphone is recognised much better when levelled
        with _stt_lock:  # whisper.cpp inference is not thread safe
            model = _stt_models.get(str(model_file))
            if model is None:
                model = _stt_models[str(model_file)] = Model(
                    str(model_file), n_threads=_default_threads(), print_progress=False, print_realtime=False)
            return " ".join(s.text.strip() for s in model.transcribe(samples, language=lang)).strip()

    from stt.local_whisper import LocalWhisperProvider  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="corvin_call_") as tmp:
        path = Path(tmp) / "utterance.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(pcm)
        return LocalWhisperProvider().transcribe(path, lang=lang, timeout_s=60).text.strip()


def warm_up(lang: str, tenant_id: str = "_default") -> None:
    """Load the model before the caller says the first word."""
    synthesize(ACK[phrase_lang(lang)], phrase_lang(lang), tenant_id)
    transcribe(b"\x00\x00" * SAMPLE_RATE, lang)

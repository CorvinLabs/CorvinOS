"""Voice REST endpoints — STT + TTS for the web messenger (ADR-0037 Iter 3b).

Endpoints
---------
  POST /v1/console/voice/transcribe   audio blob (multipart) → text
  POST /v1/console/voice/tts          {text, lang?} → audio/ogg blob

STT delegates to ``corvin_operator/voice/scripts/stt/`` (the same provider
chain bridges use). TTS first summarizes and resolves the user's
provider/voice pins, then synthesizes via an in-process OpenAI branch
(only when the resolved provider is OpenAI and CORVIN_TTS_LOCAL_ONLY
permits cloud egress) with ``corvin_operator/voice/scripts/say.py`` as the
subprocess fallback chain (openai → edge → piper).

Audit policy (load-bearing — CLAUDE.md § Layer 23):
    voice.transcribed audit emits METADATA ONLY, never transcript text.
This module never writes ``text`` to any audit field. The same goes
for TTS — only ``len(text)`` is logged.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import random
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status as http_status
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from .. import auth as session_auth
from .. import audit as console_audit
from .. import voice_interpreter as _voice_interpreter
from ..deps import require_csrf, require_session

import logging
from corvin_core.process_signals import run_tree_safe as _run_tree_safe  # Windows: no hang on timeout
_log = logging.getLogger(__name__)


_THIS_DIR = Path(__file__).resolve().parent
_REPO = _THIS_DIR.parents[3]
# Source-tree path; in a wheel install corvin_operator/* is vendored under
# corvin_console/_vendor/corvin_operator/* (hatch_build.py) and _REPO points at
# site-packages/.. where no corvin_operator/ exists — so say.py was "not found" and TTS
# failed on every pip install. Resolve to whichever layout actually has the files.
_VENDOR_OPERATOR = _THIS_DIR.parent / "_vendor" / "corvin_operator"


def _resolve_operator_dir(*parts: str) -> Path:
    repo = _REPO.joinpath("corvin_operator", *parts)
    if repo.is_dir():
        return repo
    vendored = _VENDOR_OPERATOR.joinpath(*parts)
    return vendored if vendored.is_dir() else repo


_VOICE_SCRIPTS = _resolve_operator_dir("voice", "scripts")
_STT_DIR = _VOICE_SCRIPTS / "stt"
_VOICE_SHARED = _resolve_operator_dir("bridges", "shared")

if str(_VOICE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_VOICE_SCRIPTS))
if str(_VOICE_SHARED) not in sys.path:
    sys.path.insert(0, str(_VOICE_SHARED))

try:
    from stt import transcribe as _stt_transcribe  # noqa: E402
    from stt import STTError, STTTimeout, STTProviderUnavailable  # noqa: E402
    _STT_OK = True
except Exception:  # pragma: no cover
    _stt_transcribe = None  # type: ignore[assignment]
    STTError = STTTimeout = STTProviderUnavailable = Exception  # type: ignore[misc,assignment]
    _STT_OK = False

try:
    # say.py's ``provider_status()`` (ADR-0185 M4) — imported as a module
    # (not shelled out to, unlike the TTS synth path below) purely for the
    # cheap, non-mocked status probe the Console status panel needs.
    import say as _say_module  # noqa: E402 — voice/scripts/say.py
    _SAY_STATUS_OK = True
except Exception:  # pragma: no cover
    _say_module = None  # type: ignore[assignment]
    _SAY_STATUS_OK = False

try:
    import profile as _profile_module  # noqa: E402 — bridges/shared/profile.py
    _PROFILE_OK = True
except Exception:  # pragma: no cover
    _profile_module = None  # type: ignore[assignment]
    _PROFILE_OK = False

try:
    # Language detection for Smart Hybrid voice-language resolution (BUG-1.2)
    sys.path.insert(0, str(_VOICE_SCRIPTS))
    from detect_lang import detect_confident as _detect_confident_de_en  # noqa: E402
    from detect_lang import score as _score_lang_words  # noqa: E402
    _DETECT_LANG_OK = True
except Exception:  # pragma: no cover
    _detect_confident_de_en = None  # type: ignore[assignment]
    _score_lang_words = None  # type: ignore[assignment]
    _DETECT_LANG_OK = False

try:
    # i18n for BCP-47 normalization
    sys.path.insert(0, str(_VOICE_SHARED))
    import i18n as _i18n  # noqa: E402 — bridges/shared/i18n.py
    _I18N_OK = True
except Exception:  # pragma: no cover
    _i18n = None  # type: ignore[assignment]
    _I18N_OK = False


router = APIRouter()


# Concurrent TTS syntheses allowed per console process. voice_tts/voice_segment
# were plain sync `def`s, so FastAPI ran them in Starlette's anyio threadpool
# (40 tokens, never overridden) and each held its token for up to
# _TTS_SUMMARIZE_TIMEOUT_S + _tts_timeout_for(text) (150 s + a length-scaled
# synthesis cap, so minutes for a long recap) with no cap.
# 40 concurrent /voice/tts calls therefore drained the pool and stalled EVERY
# other sync route in the console — the same "froze the whole console" class the
# voice_transcribe comment above was written to fix, except nothing bounded who
# else could fill the pool. They are async now: waiters park on the event loop
# (cheap) instead of squatting a thread, and the blocking body runs in the pool
# only once a slot is free.
_TTS_MAX_CONCURRENCY = int(os.environ.get("CORVIN_TTS_MAX_CONCURRENCY", "4"))
# Waiting forever would just move the queue instead of bounding it. A caller that
# cannot get a slot in time is told "no audio" (204) — TTS is an optional
# enhancement and degrading silently is this module's established contract.
# ROBUST FALLBACK (2026-07-28): Dynamic timeout based on text length (longer text = more wait time).
# Base 20s for short summaries, +2s per 500 chars up to max 45s. Avoids "Voice synthesis unavailable"
# on long voice summaries / session recaps. Exceeding max_wait means aggressive truncation.
_TTS_SLOT_WAIT_BASE_S = float(os.environ.get("CORVIN_TTS_SLOT_WAIT_BASE_S", "20"))
_TTS_SLOT_WAIT_MAX_S = float(os.environ.get("CORVIN_TTS_SLOT_WAIT_MAX_S", "45"))

_tts_sem: "asyncio.Semaphore | None" = None
_tts_sem_lock = threading.Lock()

# Session-recap SUMMARIZE phase gets its own (smaller) bound, separate from
# the TTS slots: it runs a ~120 s LLM subprocess in the shared anyio
# threadpool (default 40 tokens, shared with every sync route in the
# console). Unbounded, ~40 parallel recap clicks would drain that pool and
# stall the whole console — the exact incident class the TTS semaphore's own
# history documents. It must NOT hold a TTS slot for those 120 s either
# (that starved the automatic turn voice, refutation finding 2026-07-17), so
# it is a second, independent semaphore.
_RECAP_SUMMARIZE_MAX_CONCURRENCY = int(
    os.environ.get("CORVIN_RECAP_SUMMARIZE_MAX_CONCURRENCY", "2"))

_recap_sem: "asyncio.Semaphore | None" = None
_recap_sem_lock = threading.Lock()


def _get_tts_semaphore() -> "asyncio.Semaphore":
    """Lazily create the semaphore — it must be bound to the running loop, and
    there is none at import time."""
    global _tts_sem
    if _tts_sem is None:
        with _tts_sem_lock:
            if _tts_sem is None:
                _tts_sem = asyncio.Semaphore(_TTS_MAX_CONCURRENCY)
    return _tts_sem


def _get_recap_semaphore() -> "asyncio.Semaphore":
    global _recap_sem
    if _recap_sem is None:
        with _recap_sem_lock:
            if _recap_sem is None:
                _recap_sem = asyncio.Semaphore(_RECAP_SUMMARIZE_MAX_CONCURRENCY)
    return _recap_sem


def _compute_tts_wait_timeout(text_len: int) -> float:
    """Compute dynamic TTS slot-wait timeout based on text length.

    Longer texts require more synthesis time. Formula:
      base 20s + (text_len / 500) * 2s, clamped to [base, max]

    Rationale: TTS synthesis is O(text_len). A 400-char summary uses ~5-8s.
    A 4000-char full text uses ~15-20s. Adding dynamic wait prevents false
    "voice synthesis unavailable" timeouts on long voice-summaries and session
    recaps. If this still exceeds max, fallback to aggressive truncation.
    """
    extra = (text_len / 500) * 2
    timeout = _TTS_SLOT_WAIT_BASE_S + extra
    return min(timeout, _TTS_SLOT_WAIT_MAX_S)


async def _run_with_tts_slot(
    sync_fn, *args, no_slot_log: str = "", text_len: int = 0
) -> Response:
    """Bounded async wrapper shared by every synthesis route (voice_tts,
    voice_session_summary, voice_segment): acquire a synthesis slot with a
    bounded wait, run the actual (blocking) work in the threadpool, always
    release. Each route's own log message on a slot-acquire timeout is kept
    caller-specific (they describe what gets skipped in different terms);
    voice_session_summary passes none, silently 204ing like the others did
    before this was consolidated.

    ROBUST FALLBACK (2026-07-28): text_len enables dynamic timeout. Longer
    texts get more wait time up to max, preventing false timeouts on long
    voice summaries / session recaps (ADR feedback: Voice must be robust).
    """
    wait_timeout = _compute_tts_wait_timeout(text_len)
    try:
        await asyncio.wait_for(_get_tts_semaphore().acquire(), wait_timeout)
    except asyncio.TimeoutError:
        if no_slot_log:
            _log.warning(no_slot_log)
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)
    try:
        return await run_in_threadpool(sync_fn, *args)
    finally:
        _get_tts_semaphore().release()


def _publish_voice_live_event(tenant_id: str, sid: str | None, resp: Response, *, label: str,
                              msg_id: str | None = None, turn_id: str | None = None) -> None:
    """Push the just-archived voice file onto the session's live WS stream.

    Best-effort / must never raise: TTS itself already succeeded (or degraded
    to 204) by the time this runs, and a live-attach hiccup must not turn that
    into a request failure. No-op when there is no sid (recap/summary callers
    that never pass one) or the archive write failed — ``_persist_turn_voice``
    signals that by omitting X-Corvin-Voice-File, exactly like the existing
    204-on-failure contract this route already follows everywhere else.
    """
    if not sid:
        return
    name = resp.headers.get("X-Corvin-Voice-File")
    if not name:
        return
    try:
        from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load
        _cr.publish_voice_event(sid, _cr.voice_dir(tenant_id, sid) / name, label,
                                msg_id=msg_id, turn_id=turn_id)
    except Exception:  # noqa: BLE001
        pass


def _detect_audio_mime(data: bytes) -> str:
    """Detect audio MIME type from magic bytes.

    say.py may produce OGG-Opus (OpenAI) or MP3 (edge-tts). We detect
    the actual format so the browser receives the correct Content-Type
    and can play it without relying on a hard-coded assumption.
    """
    if data[:4] == b"OggS":
        return "audio/ogg"
    # MP3: ID3 tag header, or sync word 0xFF 0xFB/0xF3/0xFA
    if data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:4] == b"fLaC":
        return "audio/flac"
    return "audio/ogg"  # safe default — the browser will try to decode


# TTS synthesis subprocess wall-clock cap, for a SHORT text. TTS is an optional
# enhancement, so the floor is deliberately tight — a hung/misconfigured provider
# must not stall the turn. say.py's per-provider timeout
# (CORVIN_TTS_PROVIDER_TIMEOUT_S, default 10s base) sits well under this so the
# auto-chain can try each provider and still finish within the budget.
_TTS_TIMEOUT_S = float(os.environ.get("CORVIN_TTS_TIMEOUT_S", "25"))

# …and the LENGTH TERM. Synthesis cost is proportional to the text, so a flat cap
# cannot fit both a 20-char greeting and a 1000-char summary. Measured on this
# link (2026-09-20) edge-tts needs ~6.5s per 1000 chars at its worst and varies
# ~4x run to run; say.py sizes its own chain deadline from the same length
# (say.py::total_budget_for). Under the old flat pair — 25s outer over a flat 22s
# chain over a flat 10s edge cap — a real voice summary of ~1000 chars simply
# could not be synthesized on a slow link: /voice/tts kept answering its designed
# silent 204 with "edge-tts failed: TimeoutError" and, with no OpenAI key and no
# Piper model, nothing caught it. That is what "TTS im Chat geht nicht" was after
# the cp1252 stdin hang was fixed.
#
# SSOT INVARIANT: this must stay strictly ABOVE say.py's own chain deadline for
# EVERY length, or the console SIGKILLs a synthesis say.py still believes it has
# budget for — the orphaned-Piper-grandchild failure VOICE-10 fixed. The margin
# below is what keeps the two curves apart. Guard: tests/test_voice_tts_budget.py.
_TTS_TIMEOUT_PER_1K_S = float(
    os.environ.get("CORVIN_TTS_TIMEOUT_PER_1K_S", "32"))
_TTS_TIMEOUT_MARGIN_S = 4.0


def _tts_timeout_for(text: str) -> float:
    """Outer subprocess cap for synthesizing *text*.

    Mirrors ``say.py::total_budget_for`` (2 x per-provider + teardown) and then
    adds a margin, so say.py always hits its own deadline first and degrades the
    documented way (silent skip + a stderr reason) instead of being killed.

    The env floor ``CORVIN_TTS_TIMEOUT_S`` still applies as the BASE, so an
    operator who raised it keeps that raise and gains the length term on top.

    ``CORVIN_TTS_TOTAL_BUDGET_S`` is read HERE as well, not only by say.py: it is
    an absolute pin on the child's chain deadline, so the invariant only holds if
    the parent tracks it. Without this branch an operator pinning a long chain
    budget would get the one failure the invariant exists to prevent.
    """
    scaled = (_TTS_TIMEOUT_S
              + _TTS_TIMEOUT_PER_1K_S * (len(text) / 1000.0))
    try:
        pinned = float(os.environ.get("CORVIN_TTS_TOTAL_BUDGET_S", "") or 0)
    except ValueError:
        pinned = 0.0
    return max(scaled, pinned) + _TTS_TIMEOUT_MARGIN_S

# OpenAI TTS in-process timeout (shorter than subprocess timeout since no fork overhead)
_OPENAI_TTS_TIMEOUT_S = float(os.environ.get("CORVIN_OPENAI_TTS_TIMEOUT_S", "8"))

_MAX_AUDIO_BYTES = 25 * 1024 * 1024   # 25 MiB hard cap
_ALLOWED_AUDIO_TYPES = (
    "audio/webm", "audio/ogg", "audio/mp4", "audio/x-m4a",
    "audio/mpeg", "audio/wav", "audio/x-wav",
    "video/webm",  # MediaRecorder on Chromium reports video/webm even audio-only
)
_DEFAULT_LANGS = ("de", "en")


def _strip_mime_params(ct: str | None) -> str:
    """Drop any `;param=value` suffix from a Content-Type header.

    Browsers send things like ``audio/webm;codecs=opus`` — the base
    type is what our allowlist gates on.
    """
    if not ct:
        return ""
    return ct.split(";", 1)[0].strip().lower()


def _stt_unavailable_message() -> str:
    """Translate an STT-unavailable failure into a safe, actionable message.

    ADR-0185 Decision 4 / Must-NOT: a resolver failure must never surface
    as the raw ``{"detail": "no STT provider available; chain=...; "
    "failures=..."}`` JSON it used to (that string embeds internal
    provider names and failure reasons and is not something an end user
    can act on). This calls the same ``provider_status()`` introspection
    the Console's voice-status panel uses, so the reason shown here is
    never out of sync with what that panel shows — and it never echoes
    the resolver's own exception text.
    """
    local_ready = openai_ready = False
    model_missing = package_missing = False
    if _STT_OK:
        try:
            from stt import provider_status as _stt_provider_status  # noqa: PLC0415
            status = _stt_provider_status()
            local = status.get("local", {})
            openai = status.get("openai", {})
            local_ready = bool(local.get("ready"))
            openai_ready = bool(openai.get("ready"))
            package_missing = local.get("package_installed") is False
            model_missing = (
                local.get("package_installed") is True
                and local.get("model_present") is False
            )
        except Exception:  # noqa: BLE001 — message must never raise
            pass

    if local_ready or openai_ready:
        # Transient failure (provider was ready a moment ago, e.g. a
        # revoked key or a mid-call crash) — don't claim total absence.
        return (
            "Speech-to-text failed unexpectedly. Please try again, or open "
            "Settings → Voice to check provider status."
        )
    if model_missing:
        return (
            "Speech-to-text isn't ready yet — the local speech model hasn't "
            "finished downloading, and no OpenAI API key is configured. "
            "Open Settings → Voice to check status or retry the download."
        )
    if package_missing and not openai_ready:
        return (
            "Speech-to-text isn't set up yet — no local speech engine and no "
            "API key configured. Open Settings → Voice to finish setup."
        )
    return (
        "Speech-to-text isn't available right now. Open Settings → Voice to "
        "check provider status and finish setup."
    )


# ── Status (ADR-0185 M4) ────────────────────────────────────────────────


class ProviderStatus(BaseModel):
    """Per-provider status row for the Console voice-status panel."""
    ready: bool = Field(description="Usable right now")
    package_installed: bool = Field(description="Underlying package/binary importable")
    model_present: bool | None = Field(
        None, description="Local model file present on disk; null if not applicable",
    )
    key_configured: bool | None = Field(
        None, description="API key resolvable; null if not applicable",
    )
    detail: str = Field(description="Short, human-readable, non-leaky status line")


class OfflineVoiceStatus(BaseModel):
    """The offline (Piper) voice for the operator's display language."""
    lang: str = ""
    # ready · queued · downloading · missing · failed · engine_missing ·
    # online_only (no Piper voice exists) · unavailable
    state: str = "unavailable"
    model: str | None = None
    done: int | None = None
    total: int | None = None
    error: str | None = None


class VoicePlanStep(BaseModel):
    """One provider's choice for the plan's language (tts_voice_table.py)."""
    provider: str
    voice: str = ""
    model: str = ""
    accent_hint: bool = False
    # True: a voice of this language; False: the provider has none (skipped);
    # None: not known without trying (no offline voice reported).
    native: bool | None = None
    ready: bool = False


class VoicePlan(BaseModel):
    """Which voice speaks a language on this install, in chain order."""
    lang: str
    language: str = ""
    # Where `lang` came from: query · operator_pin · configured_default · last_resort
    source: str
    # The provider expected to speak it ("" = none ready: the last resort applies)
    speaks_with: str = ""
    steps: list[VoicePlanStep] = Field(default_factory=list)
    last_resort: str = ""


class VoiceStatusResponse(BaseModel):
    stt: dict[str, ProviderStatus] = Field(default_factory=dict)
    tts: dict[str, ProviderStatus] = Field(default_factory=dict)
    offline_voice: OfflineVoiceStatus | None = None
    voice_plan: VoicePlan | None = None
    ffmpeg: str = ""


def _safe_provider_status(name: str, info: dict) -> ProviderStatus:
    """Build a ``ProviderStatus`` from a provider's raw status dict without
    ever letting a schema mismatch (missing/extra/wrong-typed key) turn into
    an uncaught ``ValidationError`` — and therefore a real 500 — for the
    whole ``/voice/status`` response. A single malformed entry degrades to a
    safe, honest "status unavailable" row instead of taking every other
    provider's status down with it (ADR-0185 review finding: the same class
    of two-call-sites-silently-disagree drift this repo has hit before).
    """
    try:
        return ProviderStatus(**info)
    except Exception as exc:  # noqa: BLE001
        _log.warning("malformed status for provider %r", name, exc_info=True)
        return ProviderStatus(
            ready=False,
            package_installed=False,
            model_present=None,
            key_configured=None,
            detail=f"status unavailable ({exc.__class__.__name__})",
        )


@router.get("/voice/status", response_model=VoiceStatusResponse)
def voice_status(
    _rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    lang: Annotated[str | None, Query(min_length=2, max_length=10,
                                      pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")] = None,
) -> VoiceStatusResponse:
    """Per-provider STT/TTS readiness for the Voice settings page.

    Cheap introspection only (package-import checks, model-file
    existence, API-key presence) — never triggers a transcription or a
    speech synthesis call. Where a PAST synthesis already settled the question
    (``_openai_status_apply_verdict``), that observation is preferred over the
    configuration guess, because configuration cannot see an egress block.
    """
    stt_raw: dict[str, dict] = {}
    if _STT_OK:
        try:
            from stt import provider_status as _stt_provider_status  # noqa: PLC0415
            stt_raw = _stt_provider_status()
        except Exception:  # noqa: BLE001
            _log.warning("STT status probe failed", exc_info=True)

    # Speech input: engine there, model missing → fetch it now (the setup check polls this route).
    local = stt_raw.get("local")
    if local and local.get("package_installed") and local.get("model_present") is False:
        from .. import voice_provision  # noqa: PLC0415
        if voice_provision.self_heal_stt(tenant_id=_rec.tenant_id) == "downloading":
            stt_raw["local"] = {**local, "detail": "downloading the speech model…"}

    tts_raw: dict[str, dict] = {}
    if _SAY_STATUS_OK and _say_module is not None:
        try:
            tts_raw = _say_module.provider_status()
        except Exception:  # noqa: BLE001
            _log.warning("TTS status probe failed", exc_info=True)

    tts = {name: _safe_provider_status(name, info) for name, info in tts_raw.items()}
    _openai_status_apply_verdict(tts)
    offline = _offline_voice_status(_rec.tenant_id)
    _piper_status_apply_language(tts, offline)
    return VoiceStatusResponse(
        stt={name: _safe_provider_status(name, info) for name, info in stt_raw.items()},
        tts=tts,
        offline_voice=offline,
        voice_plan=_voice_plan(lang, tts),
        ffmpeg=_bundled_ffmpeg(),
    )


def _voice_plan(query_lang: str | None, tts: dict[str, ProviderStatus]) -> VoicePlan | None:
    """The voice each provider would use for *query_lang* (default: the
    operator's pin, else the configured language, else the last resort) and
    which provider is expected to speak it. Introspection only: no synthesis.
    Best-effort — a failure leaves the field out, never the status."""
    try:
        from .. import voice_language as _vl  # noqa: PLC0415
        import tts_voice_table as _vt  # noqa: PLC0415
        if query_lang and _vl.normalise(query_lang):
            code, source = _vl.normalise(query_lang), "query"
        else:
            pin, default = _vl._profile_languages(_profile_module if _PROFILE_OK else None)
            d = _vl.resolve(pin=pin, configured_default=default)
            code, source = d.lang, d.source
        base_url, _v, _m = _openai_tts_endpoint()
        pinned_voice = _resolve_tts_voice(code) or ""
        steps: list[VoicePlanStep] = []
        for row in _vt.plan(code, pinned_model=_openai_tts_pinned_model(), base_url=base_url,
                            voice_override=pinned_voice):
            name = row["provider"]
            st = tts.get(name)
            step = VoicePlanStep(provider=name, voice=row["voice"], model=row["model"],
                                 accent_hint=bool(row["accent_hint"]), native=row["native"],
                                 ready=bool(st.ready) if st is not None else False)
            if name == "edge":
                env_voice = os.environ.get(f"CORVIN_EDGE_VOICE_{code.upper().replace('-', '_')}", "").strip()
                if env_voice:
                    step.voice, step.native = env_voice, True
            if name == "piper":
                model = None
                if _say_module is not None:
                    try:
                        model = _say_module._piper_model_exact(code)
                    except Exception:  # noqa: BLE001
                        model = None
                step.voice = model.stem if model is not None else ""
                step.native = model is not None
                step.ready = step.ready and model is not None
            steps.append(step)
        pinned = _resolve_tts_provider()
        order = ([pinned] if pinned else []) + [p for p in _vt.AUTO_CHAIN if p != pinned]
        by_name = {st.provider: st for st in steps}
        speaks = next((p for p in order if p in by_name and by_name[p].ready
                       and by_name[p].native is not False), "")
        return VoicePlan(lang=code, language=_vt.language_name(code), source=source,
                         speaks_with=speaks, steps=[by_name[p] for p in order if p in by_name],
                         last_resort=_vt.LAST_RESORT)
    except Exception:  # noqa: BLE001
        _log.warning("voice plan failed", exc_info=True)
        return None


def _bundled_ffmpeg() -> str:
    """The ffmpeg this install ships, for a local client that records the microphone and has
    none on PATH (a fresh Windows or macOS). The route answers loopback sessions only."""
    try:
        import imageio_ffmpeg  # noqa: PLC0415
        return imageio_ffmpeg.get_ffmpeg_exe() or ""
    except Exception:  # noqa: BLE001 — a status poll must never fail on this
        return ""


def _display_language() -> str:
    """The operator's configured language, or "" when none is set."""
    if _PROFILE_OK and _profile_module is not None:
        try:
            return str(_profile_module.load().get("display_language") or "")
        except Exception:  # noqa: BLE001
            pass
    return ""


def _offline_voice_status(tenant_id: str) -> OfflineVoiceStatus:
    """Status of the display language's offline voice — and, when it has no
    usable model, start fetching it (self-healing, rate-limited in
    voice_provision). English is kept too: it is the fallback language."""
    from .. import voice_provision  # noqa: PLC0415
    lang = _display_language() or "en"
    st = voice_provision.self_heal(lang, tenant_id=tenant_id)
    if voice_provision.normalise(lang) != "en":
        voice_provision.self_heal("en", tenant_id=tenant_id)
    keep = {k: st.get(k) for k in OfflineVoiceStatus.model_fields if k in st}
    return OfflineVoiceStatus(**keep)


def _piper_status_apply_language(tts: dict[str, ProviderStatus], offline: OfflineVoiceStatus) -> None:
    """``say.provider_status()`` reports Piper "ready" when a model for ANY
    language is on disk. For the operator that is a false "ready": a Swedish
    display language with only the German model installed speaks Swedish text
    through a German voice. Narrow the row to the language actually in use."""
    row = tts.get("piper")
    if row is None or offline.state == "unavailable":
        return
    lang = offline.lang or "?"
    if offline.state == "ready":
        upd = {"ready": row.package_installed, "model_present": True,
               "detail": f"ready — {offline.model or lang} ({lang})"}
    elif offline.state in ("queued", "downloading"):
        pct = (f" {offline.done * 100 // offline.total}%"
               if offline.done and offline.total else "")
        upd = {"ready": False, "model_present": False,
               "detail": f"downloading the {lang} voice{pct}…"}
    elif offline.state == "online_only":
        upd = {"ready": False, "model_present": None,
               "detail": f"no offline voice exists for {lang} — the online voices speak it"}
    elif offline.state == "engine_missing":
        upd = {"ready": False, "package_installed": False,
               "detail": "offline speech engine missing — reinstalling it"}
    else:
        upd = {"ready": False, "model_present": False,
               "detail": (f"{lang} voice download failed — retry below"
                          if offline.state == "failed" else f"no {lang} voice yet — fetching it")}
    tts["piper"] = row.model_copy(update=upd)


class VoiceProvisionRequest(BaseModel):
    lang: str | None = Field(None, min_length=2, max_length=10,
                             pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")
    model_config = {"extra": "forbid"}


@router.get("/voice/provision", response_model=OfflineVoiceStatus)
def voice_provision_status(
    _rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    lang: str | None = None,
) -> OfflineVoiceStatus:
    """Offline-voice state for *lang* (default: the display language). Read-only."""
    from .. import voice_provision  # noqa: PLC0415
    st = voice_provision.status(lang or _display_language() or "en")
    return OfflineVoiceStatus(**{k: st.get(k) for k in OfflineVoiceStatus.model_fields if k in st})


@router.post("/voice/provision", response_model=OfflineVoiceStatus)
def voice_provision_start(
    body: VoiceProvisionRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> OfflineVoiceStatus:
    """Download the offline voice for *lang* now (default: the display
    language). Returns at once; poll GET /voice/provision for progress."""
    from .. import voice_provision  # noqa: PLC0415
    st = voice_provision.provision(body.lang or _display_language() or "en",
                                   tenant_id=rec.tenant_id,
                                   sid_fingerprint=rec.sid_fingerprint, trigger="manual")
    return OfflineVoiceStatus(**{k: st.get(k) for k in OfflineVoiceStatus.model_fields if k in st})


def _openai_status_apply_verdict(tts: dict[str, ProviderStatus]) -> None:
    """Correct the ``openai`` row with what synthesis actually observed.

    ``say.py::provider_status()`` can only see configuration (key resolvable,
    package importable) and is contractually forbidden from synthesizing, so on
    an install where the endpoint is unreachable it reports ``ready: "ready"``
    forever. That claim is what made a blocked paid tier look like a Corvin bug.

    Only a DEFINITIVE, still-fresh observation overrides the row: no evidence
    means the row is passed through untouched (do not invent a failure), and a
    transient error means the tier may well work on the next call. ``ready``
    drops to false because the field's own contract is "usable right now", which
    a 403 settles; ``key_configured`` is left alone, because the key IS
    configured — that is precisely the confusing part worth showing.
    """
    row = tts.get("openai")
    if row is None:
        return
    v = _openai_tts_fresh_verdict()
    if v is None or not v.definitive:
        return
    when = time.strftime("%H:%M", time.localtime(v.wall))
    tts["openai"] = row.model_copy(update={
        "ready": False,
        "detail": (f"not reachable: {v.host} returned HTTP {v.status} "
                   f"({v.exc_type}) at {when} — model/deployment {v.model!r}"),
    })


# ── STT ───────────────────────────────────────────────────────────────


@router.post("/voice/transcribe")
async def voice_transcribe(
    audio: Annotated[UploadFile, File(description="Recorded audio blob")],
    lang: Annotated[str | None, Form(min_length=2, max_length=8,
                                     pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")] = None,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)] = ...,
) -> dict[str, Any]:
    if not _STT_OK:
        raise HTTPException(
            http_status.HTTP_503_SERVICE_UNAVAILABLE,
            "STT module not importable",
        )
    base_ct = _strip_mime_params(audio.content_type)
    if base_ct and base_ct not in _ALLOWED_AUDIO_TYPES:
        raise HTTPException(
            http_status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"unsupported audio type: {audio.content_type}",
        )

    # Read in bounded chunks and stop the moment the cap is passed. `await
    # audio.read()` materialised the WHOLE upload in RAM and only then measured
    # it, so the 25 MiB cap cost a 2 GB allocation to enforce against a 2 GB
    # POST. The Content-Length middleware (standalone.py) rejects the honest case
    # earlier; this is the backstop for a missing or lying header.
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await audio.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_AUDIO_BYTES:
            raise HTTPException(
                http_status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                f"audio exceeds {_MAX_AUDIO_BYTES} bytes",
            )
        chunks.append(chunk)
    blob = b"".join(chunks)
    if not blob:
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "empty audio")

    # Persist to a tempfile — providers want a path, not a handle.
    suffix = ".webm" if base_ct.endswith("webm") else (
        ".ogg" if base_ct.endswith("ogg") else (
            ".m4a" if "mp4" in base_ct or "m4a" in base_ct else (
                ".mp3" if base_ct.endswith("mpeg") else (
                    ".wav" if "wav" in base_ct else ".bin"
                )
            )
        )
    )
    with tempfile.NamedTemporaryFile(prefix="corvin_stt_", suffix=suffix, delete=False) as fh:
        fh.write(blob)
        path = Path(fh.name)

    t0 = time.monotonic()
    try:
        try:
            # _stt_transcribe is a synchronous, CPU/IO-heavy call (local Whisper
            # budget is up to 120 s, and the very first call on a fresh install may
            # also download the GGML model in-band). Calling it directly on the
            # asyncio loop froze the ENTIRE console — every SSE chat stream, healthz,
            # and other tab — for the duration. Offload to the threadpool so the
            # loop stays responsive (voice_tts is already a sync def for the same
            # reason; this route must stay async for the awaited UploadFile.read()).
            result = await run_in_threadpool(_stt_transcribe, path, lang=lang)
        except STTTimeout as e:
            await asyncio.to_thread(
                console_audit.action_failed,
                tenant_id=rec.tenant_id,
                sid_fingerprint=rec.sid_fingerprint,
                action="voice.transcribe",
                target_kind="voice",
                target_id="web",
                reason="timeout",
            )
            _log.warning("STT timeout", exc_info=True)
            raise HTTPException(http_status.HTTP_504_GATEWAY_TIMEOUT, "upstream timeout")
        except (STTProviderUnavailable, STTError) as e:
            await asyncio.to_thread(
                console_audit.action_failed,
                tenant_id=rec.tenant_id,
                sid_fingerprint=rec.sid_fingerprint,
                action="voice.transcribe",
                target_kind="voice",
                target_id="web",
                reason="provider-error",
            )
            _log.warning("STT error", exc_info=True)
            # ADR-0185 Decision 4 / Must-NOT: never surface the resolver's raw
            # "no STT provider available; chain=...; failures=..." exception
            # text to the chat transcript — translate it to an actionable,
            # non-leaky message instead. The full exception is already
            # logged above (exc_info=True) for operators.
            raise HTTPException(
                http_status.HTTP_502_BAD_GATEWAY, _stt_unavailable_message(),
            ) from e
    finally:
        try:
            path.unlink()
        except OSError:
            pass

    elapsed_ms = int((time.monotonic() - t0) * 1000)

    # ── METADATA-ONLY audit (CLAUDE.md § Layer 23) ────────────────────
    # Text must NEVER appear in any audit field.
    await asyncio.to_thread(
        console_audit.action_performed,
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="voice.transcribed",
        target_kind="voice",
        target_id="web",
    )

    return {
        "ok":          True,
        "text":        result.text,
        "lang":        result.lang,
        "provider":    result.provider,
        "elapsed_ms":  elapsed_ms,
        "bytes":       len(blob),
    }


# ── TTS ───────────────────────────────────────────────────────────────


def _resolve_tts_provider() -> str | None:
    """Return the user-configured TTS provider, or None for auto-chain.

    Returns one of: "openai", "edge", "piper", None.
    None means say.py will use its automatic chain (openai → edge → piper).

    The operator-level env var ``CORVIN_TTS_PROVIDER`` takes FINAL precedence
    (over the profile). say.py honours it too, but the in-process OpenAI branch
    in ``_voice_tts_sync`` runs BEFORE say.py — so it MUST be resolved here or a
    ``CORVIN_TTS_PROVIDER=piper`` (or ``edge``) pin would silently ship reply
    text to OpenAI's cloud despite the operator pinning a local provider. Env
    wins over profile; ``auto`` means "no pin, use the auto-chain".
    """
    env_provider = os.environ.get("CORVIN_TTS_PROVIDER", "").strip()
    if env_provider and env_provider != "auto":
        return env_provider
    if env_provider == "auto":
        return None
    if not _PROFILE_OK or _profile_module is None:
        return None
    try:
        profile = _profile_module.load()
        provider = profile.get("tts_provider")
        if isinstance(provider, str) and provider.strip() and provider.strip() != "auto":
            return provider.strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _resolve_tts_voice(lang: str) -> str | None:
    """Return the user's profile-configured TTS voice for the given language.

    Priority:
      1. tts_voice_<lang-prefix>  (e.g. tts_voice_de, tts_voice_en)
      2. tts_voice                (global fallback voice)
      3. None                     → say.py uses its own language-based default

    This ensures the voice the user selected in the console settings is always
    honoured instead of being overridden by the language-based default in say.py.
    """
    if not _PROFILE_OK or _profile_module is None:
        return None
    try:
        profile = _profile_module.load()
        prefix = lang.lower().split("-")[0]          # "zh-Hans" → "zh"
        lang_key = f"tts_voice_{prefix}"
        voice = profile.get(lang_key) or profile.get("tts_voice")
        if isinstance(voice, str) and voice.strip():
            return voice.strip()
    except Exception:  # noqa: BLE001
        pass
    return None


# ADR-0194 Phase 3 — hard cap on the full read-aloud. One click must never turn a
# pathological wall of text into an unbounded synthesis bill; the client is told the
# real count via X-Corvin-Voice-Segments and stops there.
_MAX_VOICE_SEGMENTS = 24
_TTS_PROVIDER_CHAR_LIMIT = 4000  # OpenAI TTS-1 hard cap is 4096; stay under it
_TTS_SUMMARIZE_MAX_CHARS = 400   # same default build_voice_summary() uses for bridges
# Shortest prefix worth keeping when a sentence boundary is found — a period at
# character 5 would collapse a summary to "Hi." and is worse than a mid-word cut.
_TTS_MIN_SENTENCE_CUT = 80


def _cut_at_sentence_boundary(text: str, limit: int,
                              min_cut: int = _TTS_MIN_SENTENCE_CUT) -> str:
    """Bound ``text`` to ``limit`` chars, ending at a sentence boundary when one
    exists late enough in the window; otherwise a hard cut.

    Live report 2026-08-04 — "the voice summary in the Console chat sometimes
    gets cut off / doesn't come out complete". `_voice_tts_sync` clamped the
    SUMMARY with a bare ``text[:limit]`` slice, unlike its own two neighbouring
    fallback branches which already cut at a boundary. That mattered because
    ``summarize.py::adaptive_target()`` scales the target to ~85% of the ORIGINAL
    answer with no hard cap ("completeness wins"), so a long answer legitimately
    produces a summary longer than the provider limit — and the raw slice then
    cut it mid-word, which TTS reads aloud as a broken-off sentence.

    The fix was specified by `test_voice_summary_truncation_boundary.py` in
    4f76526 but the helper was never written, so that whole module raised
    AttributeError and the duplicated inline logic stayed in two places. Now all
    THREE truncation sites go through here (found in the R6/R7 review sweep).
    """
    if len(text) <= limit:
        return text
    cut = text[:limit]
    dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if dot > min_cut:
        return cut[:dot + 1].strip()
    return cut
# summarize.py's OWN internal budget is the CLI stage (90s, see summarize.py's
# _SUMMARY_CLI_TIMEOUT_S) followed by the in-process structural fallback; the
# local Hermes stage was removed (ADR-2091). The wrapper keeps its 150s cap: a
# shorter one would cut off a legitimate in-progress CLI attempt before
# summarize.py's own fallback chain runs, and the value
# matches adapter.py::build_voice_summary's identical 150s parent-cap
# convention for the exact same subprocess (bridge/console parity). Raised
# from 120s with VOICE-F8 — at 120s the child CLI budget had to be 45s, below
# its measured ~50s median, so every summary degraded to near-verbatim.
_TTS_SUMMARIZE_TIMEOUT_S = float(os.environ.get("CORVIN_TTS_SUMMARIZE_TIMEOUT_S", "150"))


def _resolve_voice_output_language(candidate_text: str) -> str:
    """Resolve the language voice summaries should be generated in.

    Smart Hybrid approach (BUG-1.2 fix — Language-Routing):
    1. If user has explicitly set `display_language` → use that (User FIRST)
    2. If not set → auto-detect from text (Text-First for new users)
    3. If detection fails → fallback to "de" (default)

    Mirrors adapter.py::_resolve_voice_output_language exactly for console parity.
    """
    # ── (1) User preference IF explicitly set ────────────────────────────────
    output_language = ""
    if _PROFILE_OK and _profile_module is not None:
        try:
            # The operator's pin only — the installer's locale seed is a
            # default (profile.seed_display_language), applied in step (3).
            pin_fn = getattr(_profile_module, "display_language_pin", None)
            raw = (pin_fn() if pin_fn is not None
                   else _profile_module.load().get("display_language")) or ""
            if raw:  # Only if explicitly set by user
                if _I18N_OK and _i18n is not None:
                    output_language = _i18n.normalise(raw)
                    if output_language:
                        return output_language  # User preference is authoritative
        except Exception:  # noqa: BLE001
            pass

    # ── (2) Auto-detect from text (for unseeded profiles) ────────────────────
    if _DETECT_LANG_OK and _detect_confident_de_en is not None:
        detected = _detect_confident_de_en(candidate_text)
        if detected:
            return detected

    # ── (3) Fallback: the installer's seed (system locale), then German ──────
    if _PROFILE_OK and _profile_module is not None:
        try:
            seeded = getattr(_profile_module, "display_language_default", lambda: "")() or ""
            if seeded and _I18N_OK and _i18n is not None:
                output_language = _i18n.normalise(seeded)
                if output_language:
                    return output_language
        except Exception:  # noqa: BLE001
            pass
    return "de"


def _tts_audience_block(lang: str) -> str:
    """The layer-12 listener-profile block for ``summarize.py --audience``,
    resolved exactly like ``adapter.py::build_voice_summary()`` does.

    Returns "" when no audience fields are set (or the profile module is
    unavailable), which makes ``--audience`` be omitted entirely — the
    summarizer then behaves exactly as before.
    """
    if not _PROFILE_OK or _profile_module is None:
        return ""
    try:
        return _profile_module.for_tts_audience(lang) or ""
    except Exception:  # noqa: BLE001 — a broken profile must never break TTS
        return ""


def _summarize_for_speech(text: str, lang: str, *,
                          output_lang: str | None = None) -> str | None:
    """Best-effort condensation of *text* into a real, faithful spoken
    summary (learnings/metaphor annex included, per the user's audience
    settings) via ``summarize.py`` — the SAME script the standalone
    ``/voice/summarize`` endpoint and every messenger bridge's
    ``adapter.py::build_voice_summary()`` already use. Returns ``None`` on
    any failure (missing script, timeout, empty output) so the caller can
    fall back to the raw text — this must never break TTS, only improve it.

    PRE-STRIPS code blocks via strip_for_tts.py (--mode code-only) BEFORE
    passing to summarize.py — mirrors the exact preprocessing that
    adapter.py::build_voice_summary() does. Failure to strip falls back to
    raw text (fail-soft). This ensures the LLM-summarizer sees clean prose
    without code-blocks / table-noise that would distract it.

    LANGUAGE ROUTING (BUG-1.2 fix): Uses smart-hybrid language resolution:
    user display_language → auto-detect from text → fallback to de.
    """
    summarize_path = _VOICE_SCRIPTS / "summarize.py"
    stripper_path = _VOICE_SCRIPTS / "strip_for_tts.py"
    if not summarize_path.exists():
        return None

    # Pre-strip code blocks so summarize.py sees clean prose (adapter.py parity).
    cleaned_text = text
    if stripper_path.exists():
        try:
            clean_env = {k: v for k, v in os.environ.items()
                         if k not in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_BASE')}
            pre = subprocess.run(
                [sys.executable, str(stripper_path), "--mode", "code-only"],
                input=text, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=10, check=True, env=clean_env,
            ).stdout.strip()
            # Explicit check: if stripper consumed all content, fall back to raw text.
            if pre:
                cleaned_text = pre
            else:
                _log.debug("voice_tts: strip_for_tts returned empty — using raw text")
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as e:
            _log.debug("voice_tts: strip_for_tts failed (%s) — using raw text", type(e).__name__)
            # Fall through to raw text
            pass

    # The caller's decision (voice_language.resolve_for_chat: the user's
    # language through the documented chain) when it made one; the legacy
    # resolution otherwise (pin → de/en detection → seed → de).
    if output_lang:
        from .. import voice_language as _vl  # noqa: PLC0415
        resolved_lang = output_lang
        pivot = _vl.summarizer_pivot(output_lang)
    else:
        resolved_lang = _resolve_voice_output_language(cleaned_text)
        pivot = resolved_lang if resolved_lang in ("de", "en") else "de"

    cmd = [sys.executable, str(summarize_path),
           "--lang", pivot,
           "--max-chars", str(_TTS_SUMMARIZE_MAX_CHARS)]
    # The docstring above promised the annex "per the user's audience settings"
    # since this helper was written, but --audience was never actually passed:
    # the console voice has therefore NEVER spoken the LERN-ZUGABE / metaphor
    # annex, while every messenger bridge did (adapter.py::build_voice_summary
    # passes it). Same profile, same block, same summarizer — bridge parity.
    #
    # 2026-07-24: use resolved_lang everywhere, not the frontend `lang` param.
    # The audience block and the OUTPUT-LANGUAGE pin were keyed off `lang`
    # (body.lang) while --lang was keyed off resolved_lang (server-side profile
    # resolution) — the two could disagree, so the summary language and the
    # audience-block language could drift apart.
    audience = _tts_audience_block(resolved_lang)
    if audience:
        cmd += ["--audience", audience]
    # Always pin the output language — de/en included. summarize.py now emits an
    # explicit OUTPUT-LANGUAGE directive for every locale, so this is what
    # guarantees "always the profile language" even when the answer text is in a
    # different language. Previously omitted for de/en, which let an English
    # answer be summarised — and spoken — in English for a German-pinned user.
    #
    # Precedence: the profile-resolved language wins (resolved_lang prefers an
    # explicit profile pin). If that only yielded a de/en base (no pin / weak
    # detect) but the frontend passed an explicit non-de/en locale, honour that
    # so multi-language users don't regress to the pivot.
    out_lang = resolved_lang or "de"
    if (not output_lang and out_lang in ("de", "en") and lang
            and lang.split("-")[0] not in ("de", "en")):
        out_lang = lang
    cmd += ["--output-language", out_lang]
    try:
        proc = subprocess.run(
            cmd,
            input=cleaned_text, capture_output=True, text=True,
            # PIN THE CODEC — do not drop this (2026-09-20, measured live).
            # `text=True` alone encodes stdin with the LOCALE encoding, which is
            # cp1252 on a German Windows install. The moment the reply carries any
            # character cp1252 cannot map — an emoji is the common case, Claude
            # opens with 👋 constantly — subprocess's stdin writer thread dies with
            # UnicodeEncodeError. That is NOT an OSError, so it escapes
            # `Popen._stdin_write` BEFORE `stdin.close()`, the child's stdin never
            # reaches EOF, summarize.py blocks on `sys.stdin.read()` forever and
            # this call burns the FULL timeout below. Measured on the live console:
            # /voice/tts took 154s for a reply starting with 👋 versus 38s for the
            # identical text without it — long past any browser's patience, which
            # is what "TTS im Chat geht nicht" actually was. The exception is
            # raised in a daemon THREAD, so nothing surfaces here: the traceback
            # goes to the server's stderr and this code just sees a timeout.
            encoding="utf-8", errors="replace",
            timeout=_TTS_SUMMARIZE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        _log.warning("voice_tts: summarize.py timed out after %.0fs — "
                     "speaking the raw (truncated) text instead",
                     _TTS_SUMMARIZE_TIMEOUT_S)
        return None
    except OSError as exc:
        _log.warning("voice_tts: could not start summarize.py (%s) — "
                     "speaking the raw (truncated) text instead", exc)
        return None
    if proc.returncode != 0:
        _log.warning("voice_tts: summarize.py exited %d — speaking the raw "
                     "(truncated) text instead. stderr tail: %s",
                     proc.returncode, proc.stderr.strip()[-400:])
        return None
    summary = proc.stdout.strip()
    if not summary:
        return None
    if "[summarize] degraded:" in proc.stderr:
        _log.info("voice_tts: summarize.py used its degraded (near-verbatim) "
                  "fallback this turn — both LLM backends were unavailable.")
    return summary


class TtsRequest(BaseModel):
    # No max_length here — the handler truncates to _TTS_PROVIDER_CHAR_LIMIT so
    # long responses (e.g. code blocks) degrade gracefully instead of returning
    # a 422. For long responses the caller should pre-summarize via /voice/summarize.
    text: str = Field(..., min_length=1, max_length=50000)
    # Any BCP-47 code is accepted (e.g. "de", "en", "zh", "ja", "fr").
    lang: str = Field("de", min_length=2, max_length=10,
                      pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")
    # ADR-0194 Phase 1 — when the caller names its chat session, the synthesised
    # audio is ARCHIVED into that session's workdir instead of being thrown away,
    # so the turn keeps a replayable <audio> player. Optional: every other caller
    # (e.g. a caller with no active session) simply omits it and gets today's
    # behaviour. Pattern-bounded because it becomes a path component downstream.
    sid: str | None = Field(None, min_length=1, max_length=128,
                            pattern=r"^[A-Za-z0-9_-]+$")
    # Only meaningful with lang="auto" (IDE plugins): the caller's own best guess
    # (the IDE's display language). It is the fallback when the answer text itself
    # names no language — never a reason to override a language the text names.
    lang_hint: str | None = Field(None, min_length=2, max_length=10,
                                  pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")
    # System-generated content (e.g. welcome greeting from setup) — when True,
    # TTS skips summarization and goes directly to synthesis. This ensures trusted
    # system-generated strings like localized welcome prompts are never misclassified
    # or blocked (ADR-0194 Phase 2 voice trust model).
    system_generated: bool = Field(False)
    # The chat message the audio belongs to, when the caller knows it (the per-message
    # "Voice summary" button). Echoed in the live "voice" event so the player attaches
    # to the CLICKED message, not to the newest turn (review SRF-10). Opaque to the
    # server; never a path component.
    msg_id: str | None = Field(None, min_length=1, max_length=128,
                               pattern=r"^[A-Za-z0-9_:.-]+$")
    # ADR-2349 — one owner per spoken summary. A client that speaks a finished chat
    # turn names the turn (`result.turn_id`); the console lets ONE client speak it:
    # a refused client gets 204 + `X-Corvin-Voice-Owner: other` and nothing is
    # synthesised. `origin` says this client sent the turn. Omitted: not arbitrated
    # (an explicit "Voice summary" click, the welcome greeting, a client that predates it).
    turn_id: str | None = Field(None, min_length=1, max_length=128,
                                pattern=r"^[A-Za-z0-9_:.-]+$")
    origin: bool = Field(False)
    model_config = {"extra": "forbid"}


# ADR-0194 Phase 1 — archive the turn's spoken audio into the session workdir.
# say.py ALREADY wrote an audio file; this route used to read the bytes and delete
# it. Keeping a copy under <workdir>/voice/<key>.<ext> makes it an ordinary chat
# artifact for free: served inline by the workdir route, rendered as a real <audio>
# player by ArtifactCard, rehydrated on reload, and erased with the session
# (Layer 33/36). Costs no extra synthesis and no turn latency — this route runs
# AFTER the turn's `done`.
_AUDIO_EXT_BY_MIME = {
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/flac": ".flac",
}


# Interpreter resolution is SSOT'd in voice_interpreter.py — it used to be
# defined here only, and voice_summary_orchestration.py carried an
# independent, simpler copy that hardcoded a bare "python3" and silently lost
# OpenAI TTS on any install where the first python3 on PATH lacked the
# `openai` package (2026-09-25 finding). _say_interpreter is kept as a thin
# wrapper so every existing call site / docstring reference below still
# resolves.
def _say_interpreter() -> list[str]:
    """argv prefix that runs say.py in an environment which HAS a TTS provider.

    See voice_interpreter.say_interpreter — this module's copy is the
    canonical implementation every other say.py caller in corvin_console
    imports.
    """
    return _voice_interpreter.say_interpreter(_VOICE_SCRIPTS)


def _say_cmd(out_path: "Path", text: str, lang: str) -> list[str]:
    """Build say.py's argv — the ONE definition of a subtle positional contract.

    say.py takes `<out_path> <text> [<lang> [<voice> [<provider>]]]`. The voice slot
    must ALWAYS be present (empty string = "use the default") or a pinned provider
    slides into argv[4] and is silently read as a voice NAME.

    The text is scrubbed of NUL and other C0 control characters (tab/newline
    excepted) because they cannot travel through argv at all: subprocess raises
    ValueError("embedded null byte") BEFORE exec. voice_tts catches only
    TimeoutExpired, so that escaped as a 500 and the frontend rendered a red
    "TTS failed" banner — breaking the deliberate design (204-on-failure
    everywhere else) that a TTS problem never surfaces as an error to the user.
    Control characters are unspeakable anyway; dropping them loses nothing.

    INTERPRETER CHOICE (see _say_interpreter). The console's OWN interpreter is
    used whenever it can already import a network TTS provider; `uv run` is only
    the fallback for an environment that cannot. It used to be the other way
    round, guarded by a `shutil.which("uv")` whose RESULT WAS DISCARDED inside
    `except (OSError, TypeError)` — which never fires, because `which()` returns
    None rather than raising. So the sys.executable branch was dead code and
    every install took `uv run`, resolving a project by walking up from whatever
    CWD the console happened to be started in. Outside a checkout that is no
    project at all: uv then runs say.py in a bare ephemeral env with no
    edge-tts, the provider chain comes up empty, and the endpoint answers the
    designed silent 204 — i.e. voice is simply mute on a fresh install, with no
    error anywhere. Preferring the running interpreter removes the CWD
    dependency entirely.
    """
    safe_text = "".join(
        ch for ch in text
        if ch in "\t\n" or (ord(ch) >= 0x20 and ord(ch) != 0x7F)
    )
    voice = _resolve_tts_voice(lang)
    provider = _resolve_tts_provider()

    cmd = [*_say_interpreter(), str(_VOICE_SCRIPTS / "say.py"),
           str(out_path), safe_text, lang, voice or ""]

    if provider:
        cmd.append(provider)
    return cmd


# The OpenAI TTS-1 voice names the in-process branch accepts verbatim. A
# profile ``tts_voice`` that is NOT one of these (e.g. an edge neural voice
# like "de-DE-KatjaNeural") cannot be honoured by OpenAI — the branch then
# falls back to "nova" rather than sending a doomed request. say.py's own
# ``_openai_voice_for`` passes any override verbatim; the closed set here is
# deliberately stricter because an in-process API error would burn the
# timeout budget before the say.py chain even starts.
_OPENAI_TTS_VOICES = frozenset({
    "alloy", "ash", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer",
})

# V6: once-per-process dedup for the in-process OpenAI TTS failure WARNING —
# a permanently dead PAID tier was invisible at DEBUG, but warning on every
# turn would spam the log. Benign data race under the threadpool: worst case
# is one extra WARNING.
_openai_tts_warned_once = False


# ── What the console last OBSERVED about the OpenAI tier ────────────────────
#
# ``say.py::provider_status()`` is documented cheap introspection — key present
# plus package importable, "NEVER synthesizes audio" — which is the right
# contract for a status poll and the reason the Voice panel reported
# ``openai: {"ready": true, "detail": "ready"}`` on an install where the tier
# cannot produce a single byte. Measured 2026-09-22: every
# ``api.openai.com/v1/audio/speech`` request returns 403 from the corporate TLS
# proxy (category "Generative AI and ML Applications"), the console spoke with
# edge, and the panel still claimed the paid tier was usable.
#
# Adding a network probe to the status route is the wrong repair: it would put a
# blocking call on a page poll and re-measure what the synthesis path already
# knows. So the synthesis path RECORDS its outcome here and the status route
# READS it. Nothing else changes.
#
# This is evidence, never configuration — hence ``_OPENAI_TTS_VERDICT_TTL_S``.
# A granted proxy exception, a fixed deployment name or a restored network must
# take effect on the next call without an operator restarting anything, so an
# observation that stops being current stops counting. Benign data race under
# the threadpool, exactly like ``_openai_tts_warned_once``: the value is a
# single immutable reference, worst case is one stale read.
_OPENAI_TTS_VERDICT_TTL_S = float(
    os.environ.get("CORVIN_TTS_OPENAI_VERDICT_TTL_S", "600"))

# HTTP statuses that will NOT fix themselves on the next attempt: a policy
# block, a rejected key, a wrong endpoint/deployment. 429 and 5xx are
# deliberately absent — retrying those is correct, and suppressing a paid tier
# because it was busy once would be a silent downgrade.
_OPENAI_TTS_DEFINITIVE_STATUSES = frozenset({"401", "403", "404"})


@dataclass(frozen=True)
class _OpenAITTSVerdict:
    """One observation of the in-process OpenAI TTS tier. Content-free by
    construction: only a hostname, a model/deployment name, an exception class
    and an HTTP status — never the key and never ``str(e)``, which can embed the
    request payload, i.e. the text being spoken."""
    at: float          # time.monotonic() — freshness
    wall: float        # time.time()      — display
    host: str
    model: str
    exc_type: str
    status: str        # HTTP status as a string; "" when there was none
    definitive: bool


_openai_tts_verdict: "_OpenAITTSVerdict | None" = None


def _openai_tts_record_failure(*, exc_type: str, status: str,
                               host: str, model: str) -> None:
    """Remember that the tier just failed, and whether that is a verdict."""
    global _openai_tts_verdict
    _openai_tts_verdict = _OpenAITTSVerdict(
        at=time.monotonic(), wall=time.time(), host=host, model=model,
        exc_type=exc_type, status=str(status or ""),
        definitive=str(status or "") in _OPENAI_TTS_DEFINITIVE_STATUSES,
    )


def _openai_tts_record_success() -> None:
    """The tier worked — drop any recorded failure so the panel recovers."""
    global _openai_tts_verdict
    _openai_tts_verdict = None


def _openai_tts_forget_verdict() -> None:
    """Test seam: start from "nothing observed"."""
    global _openai_tts_verdict
    _openai_tts_verdict = None


def _openai_tts_fresh_verdict() -> "_OpenAITTSVerdict | None":
    """The current observation, or None when there is none or it has expired."""
    v = _openai_tts_verdict
    if v is None:
        return None
    if (time.monotonic() - v.at) > _OPENAI_TTS_VERDICT_TTL_S:
        return None
    return v


# ── OpenAI TTS endpoint resolution (ADR-less setting, like every other
#    CORVIN_TTS_* knob) ──────────────────────────────────────────────────────
#
# Both OpenAI tiers used to hardcode the public endpoint and ``model="tts-1"``,
# which made the tier unusable wherever api.openai.com is unreachable — even
# with a perfectly valid key and an APPROVED OpenAI-compatible endpoint
# available. Measured 2026-09-21 on a corporate-proxied install: every request
# to api.openai.com returns HTTP 403 from the TLS proxy with category
# "Generative AI and ML Applications", i.e. a deliberate data-governance block
# that points at approved internal AI systems instead. There was no way to
# point the tier at one of those.
#
# Azure OpenAI is the common shape of such an approved endpoint, and it is NOT
# reachable by a plain base_url swap: it authenticates with an ``api-key``
# header instead of a bearer token, requires an ``api-version``, and addresses
# the model by DEPLOYMENT name in the URL path. Hence the flavour split below.
_AZURE_OPENAI_HOST_SUFFIX = ".openai.azure.com"
# Azure's TTS-capable data-plane version. Overridable because Azure retires
# versions on its own schedule and an install may be pinned to another one.
_AZURE_OPENAI_DEFAULT_API_VERSION = "2024-05-01-preview"


def _openai_tts_endpoint() -> "tuple[str, str, str]":
    """``(base_url, api_version, model)`` for the OpenAI TTS tier.

    ``base_url`` is "" for OpenAI's public endpoint (the SDK default), so the
    out-of-the-box behaviour is byte-identical to before this existed.

    ``CORVIN_TTS_OPENAI_BASE_URL`` is read first, then ``OPENAI_BASE_URL`` —
    the SDK's own convention, honoured so an operator who already exported it
    for other OpenAI traffic is not silently ignored here. ``model`` must be
    configurable for the same reason the base URL must: on Azure the model IS
    the deployment name, which the operator chooses, so a hardcoded "tts-1"
    cannot address it.

    Resolved through ``provider_keys.resolve_by_env_var`` — process env →
    secrets.enc → ``service.env`` — NOT bare ``os.environ``. That is what lets
    the endpoint live next to the key the operator already saved, be picked up
    live without restarting the console (bare env would require a restart with
    the variable exported, which on an autostarted install means editing the
    scheduled task), and stay overridable by an explicit export. Falls back to
    ``os.environ`` if the resolver is unavailable, so this can never be the
    reason TTS stops working.
    """
    def _setting(name: str) -> str:
        try:
            import provider_keys as _pk  # noqa: PLC0415
            return (_pk.resolve_by_env_var(name) or "").strip()
        except Exception:  # noqa: BLE001
            return (os.environ.get(name) or "").strip()

    base_url = _setting("CORVIN_TTS_OPENAI_BASE_URL") or _setting("OPENAI_BASE_URL")
    api_version = (_setting("CORVIN_TTS_OPENAI_API_VERSION")
                   or _AZURE_OPENAI_DEFAULT_API_VERSION)
    model = _setting("CORVIN_TTS_OPENAI_MODEL") or "tts-1"
    return base_url, api_version, model


def _openai_tts_pinned_model() -> str:
    """The OpenAI TTS model the OPERATOR chose (``CORVIN_TTS_OPENAI_MODEL``), or "".

    ``_openai_tts_endpoint`` answers ``tts-1`` when none is set (its callers
    need a name for diagnostics); the model ORDER — the operator's pin alone,
    else the table's per-language preference — needs to know whether one was
    set at all (tts_voice_table.openai_models)."""
    try:
        import provider_keys as _pk  # noqa: PLC0415
        return (_pk.resolve_by_env_var("CORVIN_TTS_OPENAI_MODEL") or "").strip()
    except Exception:  # noqa: BLE001
        return (os.environ.get("CORVIN_TTS_OPENAI_MODEL") or "").strip()


def _openai_tts_base_url_rejected(base_url: str, tenant_id: str) -> "str | None":
    """Why this base URL must not be used, or None when it may be.

    Two independent checks, both fail-CLOSED for the OpenAI tier specifically
    (returning a reason only skips a best-effort tier — say.py still runs — so
    refusing is cheap and sending credentials somewhere unintended is not):

    1. **https only.** A base URL is where an API KEY is sent. ``http://`` would
       put it on the wire in clear text. Loopback is exempt: an OpenAI-compatible
       server on 127.0.0.1 is a legitimate (and egress-free) configuration, and
       it is what the E2E test drives.
    2. **L35 egress policy.** Pointing TTS at an operator-chosen host is exactly
       the decision the egress gate governs, so it is asked — via the same
       ``load_egress_gate_for_tenant`` / ``validate_or_raise`` pair that
       ``routes/models.py::_egress_denied`` uses, rather than a second
       allowlist. Same semantics as there: fail-OPEN when the gate is absent or
       errors (an unconfigured install must keep working), honour an EXPLICIT
       denial. The gate emits its own ``egress.approved`` / ``egress.blocked``
       audit records onto the L16 chain.
    """
    from urllib.parse import urlparse  # noqa: PLC0415

    parsed = urlparse(base_url)
    host = parsed.hostname or ""
    if not host:
        return "no host in CORVIN_TTS_OPENAI_BASE_URL"
    is_loopback = host in ("127.0.0.1", "::1", "localhost")
    if parsed.scheme != "https" and not is_loopback:
        return f"scheme '{parsed.scheme or 'none'}' is not https (would send the API key in clear text)"
    if is_loopback:
        return None  # no egress to gate
    try:
        from egress_gate import load_egress_gate_for_tenant  # type: ignore[import]  # noqa: PLC0415
        gate = load_egress_gate_for_tenant(tenant_id or "_default")
        if gate is None:
            return None
        try:
            gate.validate_or_raise(host, engine_id="voice_tts_openai")
        except Exception as e:  # noqa: BLE001 — explicit denial
            return f"L35 egress policy blocks '{host}' ({str(e)[:120]})"
        return None
    except Exception:  # noqa: BLE001 — gate absent/broken: fail OPEN, matching
        # the twin routes/models.py::_egress_denied. A SINGLE try around both
        # the gate LOAD and the validate() call used to treat any gate-loading
        # error (not just ImportError) as an explicit denial — the opposite of
        # this function's own docstring ("fail-OPEN when the gate is absent or
        # errors"), permanently disabling the OpenAI TTS tier for an
        # operator-approved endpoint on a load error that has nothing to do
        # with policy.
        return None


def _say_model_denied_recently(model: str) -> bool:
    """say.py's marker for a model the key was refused (HTTP 400/404) in the last hour; False when say.py cannot be imported."""
    try:
        return bool(_say_module._model_denied_recently(model))
    except Exception:  # noqa: BLE001
        return False


def _say_mark_model_denied(model: str) -> None:
    try:
        _say_module._mark_model_denied(model)
    except Exception:  # noqa: BLE001
        pass


def _try_openai_tts(text: str, lang: str, voice: "str | None",
                    tenant_id: str = "_default",
                    chosen: "dict[str, str] | None" = None) -> "bytes | None":
    """Direct OpenAI TTS call, in-process. Returns audio bytes or None on failure.

    Mirrors ``adapter.py::_try_openai_tts`` (the messenger bridges' twin):

    * **CORVIN_TTS_LOCAL_ONLY=1 disables it entirely** — OpenAI TTS ships the
      reply text to OpenAI's cloud, which is forbidden under the EU local-only
      egress guarantee (L35 / EU_PRODUCTION). Returning None falls through to
      say.py, which enforces the same flag on its openai AND edge tiers.
    * **timeout + no retries** — without these the SDK defaults to 600 s with
      retries; a degraded network would park the request threadpool worker in
      TTS for minutes before say.py's chain is even attempted.
    * *text* must be the SUMMARIZED speech text and *voice* the profile-resolved
      voice — the caller (``_voice_tts_sync``) runs ``_summarize_for_speech`` and
      ``_resolve_tts_voice`` first, so this branch speaks exactly what the
      say.py chain would speak.

    Voice, model and accent hint for *lang* come from
    ``voice/scripts/tts_voice_table.py`` — the table say.py speaks from too:
    the profile voice when it is a real OpenAI voice, else the table's voice
    for the language; the operator's ``CORVIN_TTS_OPENAI_MODEL`` alone, else
    ``gpt-4o-mini-tts`` (with the language/accent ``instructions``) then
    ``tts-1`` when the key cannot use the newer model (HTTP 400/404). When
    *chosen* is given it receives the voice and model that spoke.

    Best-effort only — any failure returns None and must never break TTS.
    """
    # EU local-only egress guarantee — checked FIRST, before any key resolution,
    # exactly like the adapter twin (adapter.py::_try_openai_tts).
    if os.environ.get("CORVIN_TTS_LOCAL_ONLY") == "1":
        return None

    try:
        import openai as openai_module
    except ImportError:
        return None  # openai package not installed, skip to say.py

    try:
        import provider_keys as _pk  # noqa: PLC0415
        key = _pk.resolve_key("tts_openai_api_key")
    except Exception:  # noqa: BLE001
        return None

    if not (key or "").strip():
        return None  # no key configured, skip to say.py

    import tts_voice_table as _vt  # noqa: PLC0415 — voice/scripts, on sys.path

    # Honour the user's profile voice when it names a real OpenAI voice;
    # anything else (edge/piper voice names, unset) takes the table's voice for
    # the language (it was a fixed "nova" for every language before 2026-12-16).
    openai_voice = (voice or "").strip().lower()
    if openai_voice not in _OPENAI_TTS_VOICES:
        openai_voice = _vt.openai_voice(lang)

    base_url, api_version, model = _openai_tts_endpoint()
    models = list(_vt.openai_models(_openai_tts_pinned_model(), base_url))
    model = models[0]
    pinned_model = bool(_openai_tts_pinned_model())
    # a model this key was refused a moment ago (say.py keeps the same marker): not asked again
    while len(models) > 1 and model != models[-1] and _say_model_denied_recently(model):
        model = models[models.index(model) + 1]
    if base_url:
        reason = _openai_tts_base_url_rejected(base_url, tenant_id)
        if reason is not None:
            # Not once-per-process: a misconfigured endpoint is an operator
            # error they must be able to see, and it costs no network call.
            _log.warning("OpenAI TTS endpoint refused (will try say.py): %s",
                         reason)
            return None

    try:
        is_azure = base_url and _AZURE_OPENAI_HOST_SUFFIX in base_url.lower()
        if is_azure:
            # Azure: api-key header + api-version + deployment-as-model. The
            # SDK's AzureOpenAI client handles all three; a plain OpenAI client
            # pointed at the same URL 401s on every request.
            client = openai_module.AzureOpenAI(
                api_key=key, azure_endpoint=base_url, api_version=api_version,
                timeout=_OPENAI_TTS_TIMEOUT_S, max_retries=0,
            )
        else:
            # base_url="" → the SDK's own default (api.openai.com), so the
            # unconfigured path is unchanged.
            client = openai_module.OpenAI(
                api_key=key, timeout=_OPENAI_TTS_TIMEOUT_S, max_retries=0,
                **({"base_url": base_url} if base_url else {}),
            )
        while True:
            # A model that would speak this language with an English accent (tts-1 for German) steps aside for the native edge voice
            # that say.py tries next (tts_voice_table.defers_to_native); say.py brings the accented one back after edge, before any
            # offline voice of another language. Not a failure of the tier: nothing is recorded.
            if _vt.defers_to_native(model, lang, pinned=pinned_model):
                _log.info("in-process OpenAI TTS deferred: model %s would speak '%s' with an accent; the native voice goes first", model, lang)
                return None
            try:
                response = client.audio.speech.create(
                    model=model,
                    voice=openai_voice,
                    input=text[:_TTS_PROVIDER_CHAR_LIMIT],  # OpenAI TTS-1 hard cap 4096
                    speed=1.0,
                    **({"instructions": _vt.openai_instructions(lang)}
                       if _vt.supports_instructions(model) else {}),
                )
                break
            except Exception as e:  # noqa: BLE001
                # This MODEL is not available to the key — same voice, same
                # language, next model; not a verdict on the tier.
                if (getattr(e, "status_code", None) in _vt.OPENAI_MODEL_RETRY_STATUSES
                        and model != models[-1]):
                    _say_mark_model_denied(model)
                    model = models[models.index(model) + 1]
                    continue
                raise
        _openai_tts_record_success()
        if chosen is not None:
            chosen.update({"voice": openai_voice, "model": model})
        return response.content
    except Exception as e:  # noqa: BLE001
        # WARNING once per process, DEBUG afterwards (V6). CONTENT-FREE:
        # type + HTTP status only — str(e) can embed the request payload,
        # i.e. the text being spoken (compliance: no PII/prompt in logs).
        global _openai_tts_warned_once
        level = logging.DEBUG if _openai_tts_warned_once else logging.WARNING
        _openai_tts_warned_once = True
        # The endpoint is part of the diagnosis, not noise: the same
        # PermissionDeniedError means "your key is wrong" against OpenAI and
        # "your proxy blocks this category" against a corporate egress path,
        # and without the host the two are indistinguishable in the log. A
        # hostname is neither PII nor a secret; the key and str(e) stay out.
        from urllib.parse import urlparse  # noqa: PLC0415
        _host = (urlparse(base_url).hostname if base_url else None) or "api.openai.com"
        _log.log(level, "in-process OpenAI TTS failed (will try say.py): "
                 "%s status=%s endpoint=%s model=%s",
                 type(e).__name__, getattr(e, "status_code", ""), _host, model)
        # Record it so the two surfaces that need this outcome can read it
        # instead of re-measuring: /voice/status (stop reporting "ready") and
        # _say_env (stop asking the subprocess to repeat a blocked round-trip).
        # The WARNING above is deduped once-per-process; this is not, so the
        # reason stays retrievable long after the log line went quiet.
        _openai_tts_record_failure(
            exc_type=type(e).__name__,
            status=str(getattr(e, "status_code", "") or ""),
            host=_host, model=model,
        )
        return None


def _say_env() -> dict[str, str]:
    """os.environ plus the OpenAI TTS/STT keys resolved through the console's OWN
    canonical resolver, injected under the env-var names say.py reads.

    Why this matters — the reported "I saved an OpenAI key and TTS still fails":
    say.py resolves its key from its OWN environment and, failing that, from
    ``VOICE_CONFIG_DIR/service.env`` — where VOICE_CONFIG_DIR is derived from
    say.py's OWN HOME/XDG_CONFIG_HOME. When the console runs under systemd with a
    different HOME/XDG than the shell that BYOK wrote the key from, say.py's
    fallback reads the WRONG service.env, finds no key, and silently skips OpenAI
    (→ edge/piper → possibly 204 "unavailable"). The console, in contrast,
    resolves the key against the RIGHT service_env_path. Handing say.py the value
    directly removes its dependency on re-deriving that path in a child process.

    Only fills a name the environment does NOT already carry, so an operator's
    explicit env-var export is never overridden. Best-effort: a resolver failure
    must never break TTS, so it just leaves the env as-is.
    """
    env = dict(os.environ)
    try:
        import provider_keys as _pk  # noqa: PLC0415 — bridges/shared, on sys.path
    except Exception:  # noqa: BLE001
        return env
    # say.py reads CORVIN_TTS_OPENAI_KEY / OPENAI_API_KEY; whisper reads
    # CORVIN_STT_OPENAI_KEY / OPENAI_API_KEY. Resolve the dedicated names.
    for key_name, env_var in (("tts_openai_api_key", "CORVIN_TTS_OPENAI_KEY"),
                              ("stt_openai_api_key", "CORVIN_STT_OPENAI_KEY")):
        if (env.get(env_var) or "").strip():
            continue  # an explicit export wins — never clobber it
        try:
            val = _pk.resolve_key(key_name)
        except Exception:  # noqa: BLE001
            val = None
        if val:
            env[env_var] = val

    # The ENDPOINT travels too, for the same reason the key does: say.py
    # re-derives its own configuration in a child process, so a console
    # configured against an approved OpenAI-compatible endpoint would hand
    # say.py's openai tier the PUBLIC one — which is precisely the unreachable
    # host the setting exists to avoid. Both tiers must aim at the same place,
    # or the subprocess fallback silently contradicts the in-process branch.
    # Only set what the environment does not already carry (an explicit export
    # wins), and only after the console has validated it above.
    # The MODEL travels only when the operator pinned one: otherwise say.py
    # applies the same per-language model order (tts_voice_table) the
    # in-process tier does — injecting the "tts-1" diagnostic default here
    # would pin the subprocess to it.
    _base_url, _api_version, _model = _openai_tts_endpoint()
    for env_var, val in (("CORVIN_TTS_OPENAI_BASE_URL", _base_url),
                         ("CORVIN_TTS_OPENAI_API_VERSION", _api_version),
                         ("CORVIN_TTS_OPENAI_MODEL", _openai_tts_pinned_model())):
        if val and not (env.get(env_var) or "").strip():
            env[env_var] = val

    # Hand over what the in-process tier JUST measured, so the child does not
    # repeat a round-trip that is already known to be refused. Before this, a
    # single console TTS call paid the blocked request TWICE — once here, then
    # again in say.py, which re-derives its configuration and had no way to
    # learn the outcome. Per-call and expiring by construction (a fresh verdict
    # only, and only a definitive one): the tier is never pinned off, so a
    # granted egress exception or a switch to an approved endpoint takes effect
    # on the next call with no restart and no config change.
    _v = _openai_tts_fresh_verdict()
    if (_v is not None and _v.definitive
            and not (env.get("CORVIN_TTS_OPENAI_UNREACHABLE") or "").strip()):
        env["CORVIN_TTS_OPENAI_UNREACHABLE"] = "1"
    return env


def _tts_failed_response(proc: "subprocess.CompletedProcess[str]", stage: str) -> Response:
    """Degrade to 204 (playback skipped), but STOP throwing away why.

    say.py writes the concrete per-provider reason to stderr — "no OPENAI_API_KEY",
    "openai package not installed", "OpenAI TTS failed: <API error>", "edge-tts:
    <network error>". The console used to discard it, so a user who "saved a key
    and TTS still doesn't work" — and whoever debugs it — had nothing to go on but
    a generic banner. The reason now lands in the log AND on an
    ``X-Corvin-Voice-Reason`` header (204 stays 204, so the silent-degradation UX
    is unchanged; the header is diagnostic only, never rendered as an error).
    """
    tail = (proc.stderr or "").strip().splitlines()
    reason = tail[-1][:200] if tail else f"no diagnostic ({stage})"
    _log.warning("voice_tts: no audio (%s) — say.py said: %s", stage,
                 " | ".join(t.strip() for t in tail[-4:]) or "(silent)")
    # HTTP headers are latin-1 only (Starlette encodes strictly): a stderr
    # line carrying '…', '→' or CJK raised UnicodeEncodeError and turned
    # the designed silent-204 degradation into a 500. Replace instead.
    reason = reason.encode("latin-1", "replace").decode("latin-1")
    return Response(status_code=http_status.HTTP_204_NO_CONTENT,
                    headers={"X-Corvin-Voice-Reason": reason})


# Tier names say.py can report. A closed set, matched fail-closed: the value
# lands in an HTTP header, so an unrecognised token from a future say.py must
# never be echoed through unvalidated.
_SAY_TIERS = frozenset({"openai", "edge", "piper"})
_SAY_PROVIDER_MARKER = "say.py: provider="


def _say_provider(stderr: str) -> str:
    """Which say.py tier actually synthesized, per its ``provider=`` marker.

    say.py leads with openai and falls back to edge then piper, so "the
    subprocess produced audio" says nothing about WHICH of the three spoke —
    and X-Corvin-TTS-Provider used to report the literal string "say.py", i.e.
    the mechanism rather than the provider. That made the configured priority
    chain unverifiable from outside the box (found 2026-09-21).

    Returns ``say.py:<tier>`` when the marker is present, and plain ``say.py``
    when it is not — an older say.py, or a caller that did not capture stderr.
    Deliberately NOT inferred from the chain order on absence: a guess that
    reads like a measurement is worse than admitting the tier is unknown, and
    keeping the bare-mechanism answer is also what lets a test stub say.py
    without having to imitate its diagnostics.
    """
    tier = ""
    for line in (stderr or "").splitlines():
        line = line.strip()
        if line.startswith(_SAY_PROVIDER_MARKER):
            tier = line[len(_SAY_PROVIDER_MARKER):].strip()  # last marker wins
    return f"say.py:{tier}" if tier in _SAY_TIERS else "say.py"


# Why a tier did not speak, from say.py's own stderr lines, as a CLOSED vocabulary (``tier=reason``): the plugin and the Voice panel can say
# "edge=TimeoutError" instead of nothing. Content-free by say.py's contract (type names and statuses only); matched against fixed shapes
# because the values land in an HTTP header.
_SAY_SKIP_PATTERNS = (
    (re.compile(r"no OPENAI_API_KEY"), "openai=no_key"),
    (re.compile(r"skipping OpenAI TTS — caller reports"), "openai=unreachable"),
    (re.compile(r"openai package not installed"), "openai=not_installed"),
    (re.compile(r"OpenAI TTS model \S+ unavailable \(status=(\d{3})\)"), "openai=model_unavailable_{0}"),
    (re.compile(r"OpenAI TTS deferred"), "openai=accent_deferred"),
    (re.compile(r"OpenAI TTS failed: ([A-Za-z0-9_]{1,40})"), "openai={0}"),
    (re.compile(r"edge-tts not installed"), "edge=not_installed"),
    (re.compile(r"edge-tts has no voice for"), "edge=no_voice"),
    (re.compile(r"edge-tts produced empty output"), "edge=empty"),
    (re.compile(r"edge-tts failed: ([A-Za-z0-9_]{1,40})"), "edge={0}"),
    (re.compile(r"no Piper voice for '[^']*' on disk"), "piper=no_model"),
    (re.compile(r"piper binary not found"), "piper=not_installed"),
    (re.compile(r"piper-tts Python API failed \(([A-Za-z0-9_]{1,40})\)"), "piper={0}"),
    (re.compile(r"disabled by CORVIN_TTS_LOCAL_ONLY"), "cloud=local_only"),
)


def _say_skips(stderr: str) -> str:
    """The tiers say.py passed over and why, as ``openai=model_unavailable_404;edge=TimeoutError`` (at most six, in order, no repeats)."""
    seen: list[str] = []
    for line in (stderr or "").splitlines():
        for rx, tpl in _SAY_SKIP_PATTERNS:
            m = rx.search(line)
            if m:
                item = tpl.format(*m.groups())
                if item not in seen:
                    seen.append(item)
                break
    return ";".join(seen[:6])


_SAY_CHOICE_RE = re.compile(r"^say\.py: (voice|model|last_resort)=([A-Za-z0-9_.:-]{1,80})\s*$")


def _say_choice(stderr: str) -> dict[str, str]:
    """The voice / model / last-resort markers say.py printed for the tier that
    spoke (``say.py: voice=…``). Content-free by say.py's contract; matched
    against a closed shape because the values land in HTTP headers."""
    out: dict[str, str] = {}
    for line in (stderr or "").splitlines():
        m = _SAY_CHOICE_RE.match(line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _cleanup_tts_tmp(out_path: "Path") -> None:
    """Unlink a say.py temp target AND its ``.wav`` sibling. Best-effort.

    say.py's Piper tier synthesizes into ``out_path.with_suffix(".wav")``
    before replacing it onto ``out_path``; when the outer subprocess timeout
    SIGKILLs say.py mid-synthesis that sibling survives. The old ``finally``
    blocks unlinked only the ``.opus`` target, so ``corvin_tts_*.wav`` files
    accumulated in the tempdir (V2b, review 2026-07-20).
    """
    for p in (out_path, out_path.with_suffix(".wav")):
        try:
            p.unlink()
        except OSError:
            pass


def _serve_tts_response(rec: session_auth.SessionRecord, body: TtsRequest,
                        data: bytes, provider: str,
                        voice_meta: "dict[str, str] | None" = None) -> Response:
    """Format TTS response consistently (mime type detection, archiving, audit).

    *voice_meta* (``lang`` / ``lang_source`` / ``voice`` / ``model`` /
    ``last_resort``) is the language decision and the voice that spoke it; it
    rides on ``X-Corvin-Lang`` and the ``X-Corvin-Lang-Source`` /
    ``X-Corvin-TTS-Voice`` / ``X-Corvin-TTS-Model`` / ``X-Corvin-TTS-Last-Resort``
    headers so the choice is observable from outside the box."""
    mime = _detect_audio_mime(data)
    _voice_file = (_persist_turn_voice(rec.tenant_id, body.sid, body.text, data, mime)
                   if body.sid else None)
    meta = voice_meta or {}
    _headers = {"Content-Length": str(len(data)),
                "X-Corvin-Lang": meta.get("lang") or body.lang,
                "X-Corvin-TTS-Format": mime,
                "X-Corvin-TTS-Provider": provider}
    for key, header in (("lang_source", "X-Corvin-Lang-Source"), ("voice", "X-Corvin-TTS-Voice"),
                        ("model", "X-Corvin-TTS-Model"), ("last_resort", "X-Corvin-TTS-Last-Resort"),
                        ("skipped", "X-Corvin-TTS-Skipped")):
        if meta.get(key):
            _headers[header] = str(meta[key]).encode("latin-1", "replace").decode("latin-1")
    if _voice_file:
        _headers["X-Corvin-Voice-File"] = _voice_file

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="voice.tts",
        target_kind="voice",
        target_id="web",
    )
    return Response(content=data, media_type=mime, headers=_headers)


def _persist_turn_voice(tenant_id: str, sid: str, text: str,
                        data: bytes, mime: str, suffix: str = "") -> "str | None":
    """Write this turn's audio into the session's voice archive. Best-effort.

    The extension follows the SNIFFED mime, never say.py's argv suffix: say.py
    emits OGG-Opus (OpenAI) / MP3 (edge) / WAV (piper) and does NOT transcode, so
    a hard-coded ".opus" would hand the browser a mislabelled container.

    Archiving must never break playback — any failure returns None and the caller
    still serves the audio.
    """
    try:
        from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load
        # Only archive into a session that actually exists; never create stray dirs
        # for an unknown/expired sid.
        if not _cr._workdir(tenant_id, sid).exists():
            return None
        vdir = _cr.voice_dir(tenant_id, sid)
        vdir.mkdir(parents=True, exist_ok=True)
        dest = vdir / f"{_cr.voice_key(text)}{suffix}{_AUDIO_EXT_BY_MIME.get(mime, '.ogg')}"
        # The tmp name must be unique PER WRITE, not per process. It was a pure
        # function of (tenant, sid, key, suffix, mime), so two concurrent
        # writers of the SAME segment (a double-click, or the client's
        # play-N/fetch-N+1 pipeline retrying) opened the same .tmp in "wb" with
        # independent offsets and replace() atomically published a torn file —
        # replace() is atomic only if the SOURCE is private. A pid suffix does
        # NOT fix it: voice_tts/voice_segment are sync `def`s, so FastAPI runs
        # them in its threadpool — the colliding writers are threads of the SAME
        # process and share the pid. uuid4 is unique per call.
        tmp = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_bytes(data)
            tmp.replace(dest)  # atomic — a half-written file must never be served
        except Exception:
            # Don't leave the partial behind on ENOSPC/EIO: a stale .tmp is
            # picked up by nothing now (the finders skip it) but it would sit
            # in the session dir forever.
            tmp.unlink(missing_ok=True)
            raise
        # Keep the session's archive under its ceiling (GDPR Art. 5(1)(e)); an
        # evicted turn simply loses its player and re-synthesises on replay.
        # keep=dest.name so a mis-set tiny cap can't delete the audio we just
        # made — that would burn a synthesis per turn and never show a player.
        _cr.prune_voice_archive(tenant_id, sid, keep=dest.name)
        return dest.name
    except Exception:  # noqa: BLE001
        return None


_VOICE_OWNER_HEADER = "X-Corvin-Voice-Owner"


def _claim_voice(rec: session_auth.SessionRecord, sid: str, key: str, origin: bool) -> bool:
    """True when this client may speak ``key`` (voice_claims.py: the first claim wins; the sender's
    voice belongs to the sender while it is connected)."""
    from .. import live_turns as _live_turns  # noqa: PLC0415
    from .. import voice_claims as _vc  # noqa: PLC0415
    granted, _reason = _vc.claim(
        rec.tenant_id, sid, key, origin=origin,
        sender_connected=lambda token: _live_turns.is_connected(rec.tenant_id, sid, token))
    return granted


class VoiceClaimRequest(BaseModel):
    sid: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    key: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_:.-]+$")
    model_config = {"extra": "forbid"}


@router.post("/voice/claim")
async def voice_claim(
    body: VoiceClaimRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, bool]:
    """Ask to play audio that already exists (a task recap), once across every client of the chat
    (ADR-2349). The turn summary does not come here: ``/voice/tts`` arbitrates it with its own request."""
    return {"granted": _claim_voice(rec, body.sid, body.key, False)}


@router.post("/voice/tts")
async def voice_tts(
    body: TtsRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> Response:
    """Bounded async wrapper — see _TTS_MAX_CONCURRENCY. The synthesis itself is
    unchanged and still runs in the threadpool, but only once a slot is free."""
    if body.sid and body.turn_id and not _claim_voice(rec, body.sid, body.turn_id, body.origin):
        # Another client speaks this turn (ADR-2349): no synthesis, no archive, no second voice.
        return Response(status_code=204, headers={_VOICE_OWNER_HEADER: "other"})
    wait_timeout = _compute_tts_wait_timeout(len(body.text or ""))
    resp = await _run_with_tts_slot(
        _voice_tts_sync, body, rec,
        no_slot_log=(
            f"voice_tts: no synthesis slot within {wait_timeout:.0f}s "
            f"({_TTS_MAX_CONCURRENCY} concurrent) — skipping playback for this turn"
        ),
        text_len=len(body.text or ""),
    )
    # Live-attach the just-archived player onto the open chat WS (ADR-0194
    # live-replay) — additive to, and independent of, the ephemeral playTts()
    # auto-speak-once path above; runs back on the event loop (not the sync
    # threadpool worker), so it's safe to touch the asyncio-based pub/sub here.
    _publish_voice_live_event(rec.tenant_id, body.sid, resp, label="voice", msg_id=body.msg_id,
                              turn_id=body.turn_id)
    return resp


def _voice_tts_sync(
    body: TtsRequest,
    rec: session_auth.SessionRecord,
) -> Response:
    """TTS pipeline: summarize → resolve provider + voice → OpenAI in-process
    when the resolved provider is OpenAI (pinned "openai", or no pin — say.py's
    auto-chain leads with openai anyway) → say.py subprocess fallback.

    Why the in-process OpenAI branch exists at all: say.py shells out to system
    Python which may not have pip installed. Calling OpenAI directly avoids that
    fragility (and the fork overhead). But it is a PARITY branch, not a shortcut:
    it runs AFTER summarization and provider/voice resolution, so it speaks the
    same condensed summary with the same resolved voice the say.py chain would —
    and it is skipped entirely when the user pinned a non-OpenAI provider
    (e.g. piper) or CORVIN_TTS_LOCAL_ONLY=1 forbids cloud egress (see
    _try_openai_tts). On any failure the say.py chain (openai → edge → piper,
    with its own local-only enforcement) runs unchanged.
    """
    # Speak a real, condensed summary (learnings/metaphor annex included, same
    # as every messenger bridge via adapter.py::build_voice_summary) instead of
    # the raw answer text — see _summarize_for_speech's docstring for why this
    # was previously missing here. Falls back to a blind truncation at the
    # provider character limit (OpenAI TTS-1: 4096 chars, edge-tts: ~8000) if
    # summarization is unavailable or fails; this must never block TTS.
    # ADR-0194 LIC-VOICETTS-SPAWN-01: this route spawns the SAME paid Haiku
    # `claude -p` that /voice/summarize meters with enforce_chat_turns — and it
    # was not metered at all, so the gate was one endpoint away from being routed
    # around. Charged on the voice axis, NOT chat's: this route runs
    # automatically once per turn, so the chat axis would bill every turn twice.
    # Unlimited on every tier today, so this is a no-op until a tier says
    # otherwise. Before the summarize spawn, fail-closed.
    from ._compute_license_gate import enforce_voice_summaries  # noqa: PLC0415
    enforce_voice_summaries(
        rec.tenant_id, rec.sid_fingerprint, audit_action="voice.tts",
    )

    # For system-generated content (e.g. the welcome greeting), skip
    # summarization and use the text directly. System text is trusted and
    # should never be misclassified or blocked by gates. Summarization is an
    # expensive LLM call that adds no value for pre-composed system messages.
    #
    # Gated on the EXPLICIT flag only — `or not body.sid` was removed
    # (2026-07-29): sid is optional for reasons unrelated to trust (ADR-0194
    # Phase 1 — any caller without a chat session simply omits it), so that
    # clause skipped summarization for ANY sid-less request regardless of
    # whether its text was actually system-generated. A real user-answer TTS
    # call that happens not to pass sid would have silently regressed to
    # reading the raw, un-summarized, un-localized answer verbatim — the
    # exact bug the 2026-07-24 unconditional-summarization fix eliminated
    # (caught by test_voice_tts_speaks_the_summary_not_the_raw_text, which
    # constructs a sid-less TtsRequest for an ordinary long answer).
    # The language the summary is MADE and SPOKEN in — one decision, from the
    # user's own words, through the documented chain (voice_language.py). The
    # request's `lang` is only the caller's hint (step 5): the chat page guesses
    # it from the answer with a de/en regex, the IDE sends its UI language.
    # System text (the welcome greeting) is pre-localised and never re-written,
    # so its own language decides.
    _decision = _voice_tts_language(body, rec)
    if body.system_generated:
        _raw = " ".join((body.text or "").split())
        tts_text = _cut_at_sentence_boundary(
            _raw, _TTS_SUMMARIZE_MAX_CHARS * 2).strip()
    else:
        # summarize.py now BOUNDS even its degraded (no-LLM) fallback to the spoken
        # budget (2026-07-24) — it can no longer return the whole answer, so the
        # common path is always a short summary. The `or body.text` branch is the
        # last-ditch case where summarize.py could not run at all (spawn failure);
        # even then we must not read the whole answer word-for-word, so it is bounded
        # to a spoken size here rather than clamped only at the 4096 provider limit.
        _summary = _summarize_for_speech(body.text, _decision.lang if body.lang.lower() == _AUTO_LANG else body.lang,
                                         output_lang=_decision.lang)
        if _summary:
            # The bug the live report described: this was a bare
            # `_summary[:_TTS_PROVIDER_CHAR_LIMIT]`, so an oversized LLM summary
            # (legitimate — adaptive_target scales to ~85% of the answer with no
            # cap) was spoken with its last sentence sliced mid-word.
            tts_text = _cut_at_sentence_boundary(_summary, _TTS_PROVIDER_CHAR_LIMIT)
        else:
            # No summary at all — bound the raw answer to roughly the spoken budget
            # at a sentence boundary instead of speaking up to 4096 raw chars.
            _raw = " ".join((body.text or "").split())
            tts_text = _cut_at_sentence_boundary(
                _raw, _TTS_SUMMARIZE_MAX_CHARS * 2).strip()

    # Resolve the user's pins ONCE, before choosing a synthesis path. Before
    # this restructure the OpenAI branch ran FIRST — on raw un-summarized text,
    # with a hardcoded "nova" voice, ignoring a pinned tts_provider (a piper pin
    # still went to OpenAI's cloud) and ignoring CORVIN_TTS_LOCAL_ONLY (an L35
    # violation under EU local-only deployments).
    # The voice must match the text it reads: when what is spoken is in another
    # language than decided (summarize.py's degraded near-verbatim fallback, or
    # no summary at all), the SPOKEN text's own language picks the voice.
    lang, lang_source = _spoken_language(tts_text, _decision)
    provider = _resolve_tts_provider()
    voice = _resolve_tts_voice(lang)

    # In-process OpenAI only when the resolved provider IS OpenAI: an explicit
    # "openai" pin, or no pin at all — say.py's auto-chain leads with openai, so
    # with a key configured this is the same tier without the fork overhead.
    # Any other pin (piper, edge) must reach say.py untouched.
    if provider in (None, "openai"):
        _chosen: dict[str, str] = {}
        _tts_data = _try_openai_tts(tts_text, lang, voice, rec.tenant_id, chosen=_chosen)
        if _tts_data is not None:
            return _serve_tts_response(rec, body, _tts_data, "openai",
                                       {"lang": lang, "lang_source": lang_source, **_chosen})

    # Fallback: say.py (openai, edge-tts, piper, or degraded)
    say_path = _VOICE_SCRIPTS / "say.py"
    if not say_path.exists():
        raise HTTPException(http_status.HTTP_503_SERVICE_UNAVAILABLE,
                            "say.py not found")

    # Fallback to say.py subprocess (edge-tts, piper)
    with tempfile.NamedTemporaryFile(prefix="corvin_tts_", suffix=".opus", delete=False) as fh:
        out_path = Path(fh.name)

    try:
        cmd = _say_cmd(out_path, tts_text, lang)
        proc = subprocess.run(
            # say.py takes the text on ARGV (Unicode-safe on Windows), so only the
            # DECODE side matters here — but it matters: `text=True` alone decodes
            # the child's stderr with cp1252, and a diagnostic line carrying a
            # non-cp1252 byte would raise inside this call and turn a working
            # synthesis into a 500. Pin it, like every other spawn in this module.
            cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=_say_env(),
            # Length-scaled — see _tts_timeout_for. A flat cap made every long
            # summary unsynthesizable on a slow link.
            timeout=_tts_timeout_for(tts_text),
        )
        if proc.returncode != 0:
            console_audit.action_failed(
                tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
                action="voice.tts", target_kind="voice", target_id="web",
                reason="say-exit-nonzero",
            )
            return _tts_failed_response(proc, "say-exit-nonzero")

        size = out_path.stat().st_size if out_path.exists() else 0
        if size == 0 or not proc.stdout.strip():
            return _tts_failed_response(proc, "all-providers-failed")
        data = out_path.read_bytes()
    except subprocess.TimeoutExpired as exc:
        console_audit.action_failed(
            tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
            action="voice.tts", target_kind="voice", target_id="web",
            reason="timeout",
        )
        # V1: this was the ONE degrade path returning a bare 204 without the
        # X-Corvin-Voice-Reason diagnostic surface. Route it through
        # _tts_failed_response with a synthetic "timeout" line appended to
        # whatever say.py managed to write to stderr before the kill.
        stderr_txt = exc.stderr or ""
        if isinstance(stderr_txt, (bytes, bytearray)):
            stderr_txt = stderr_txt.decode("utf-8", "replace")
        stderr_txt = ((stderr_txt.rstrip() + "\n") if stderr_txt.strip() else "") \
            + (f"timeout: say.py exceeded "
               f"{_tts_timeout_for(tts_text):g}s for {len(tts_text)} chars")
        return _tts_failed_response(
            subprocess.CompletedProcess(cmd, -1, stdout="", stderr=stderr_txt),
            "say-timeout",
        )
    finally:
        _cleanup_tts_tmp(out_path)

    return _serve_tts_response(rec, body, data, _say_provider(proc.stderr),
                               {"lang": lang, "lang_source": lang_source,
                                **_say_choice(proc.stderr), "skipped": _say_skips(proc.stderr)})


_AUTO_LANG_DETECT_CHARS = 6000
# Scripts that name ONE language we have a voice for. Used only after the
# function-word detector (detect_lang) was unsure; shared scripts (Cyrillic, Arabic,
# Han without kana, Latin) are deliberately absent — a script alone never names them.
_SCRIPT_LANGS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("ja", re.compile(r"[\u3040-\u30ff]")),      # kana: Japanese only
    ("ko", re.compile(r"[\uac00-\ud7af]")),      # Hangul
    ("th", re.compile(r"[\u0e00-\u0e7f]")),      # Thai
    ("he", re.compile(r"[\u0590-\u05ff]")),      # Hebrew
    ("hi", re.compile(r"[\u0900-\u097f]")),      # Devanagari
    ("el", re.compile(r"[\u0370-\u03ff]")),      # Greek
    ("zh", re.compile(r"[\u4e00-\u9fff]")),      # Han with no kana around it
)


def _script_language(text: str) -> str | None:
    """The language a text's script alone names, or None. First script with a
    clear majority of the letters wins; order puts kana before Han on purpose."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return None
    for code, rx in _SCRIPT_LANGS:
        hits = len(rx.findall(text))
        if hits and hits * 3 >= len(letters):      # at least a third of the letters
            return code
    return None


# Languages whose function words overlap so much that the detector's "confident" bar
# (a distinctive-word margin) often cannot be met. For a VOICE a best guess is better
# than falling back to the IDE language, so a second, weaker stage takes the clear
# point leader; a tie between near-identical languages is settled by the caller's hint.
_GUESS_MIN_HITS = 4
_GUESS_MIN_LEAD = 2
_NEAR_TWINS = ({"da", "no"},)


def _best_guess_language(sample: str, hint: str | None) -> str | None:
    if not (_DETECT_LANG_OK and _score_lang_words is not None):
        return None
    try:
        scores = _score_lang_words(sample)
    except Exception:  # noqa: BLE001
        return None
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    if not ranked or ranked[0][1] < _GUESS_MIN_HITS:
        return None
    top, top_hits = ranked[0]
    rivals = [c for c, n in ranked[1:] if n == top_hits]
    if rivals:
        tied = {top, *rivals}
        if any(tied <= twins for twins in _NEAR_TWINS):
            h = (hint or "").lower().split("-")[0]
            h = "no" if h in ("nb", "nn") else h
            return h if h in tied else sorted(tied)[0]
        return None                                  # an unexplained tie names nothing
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    return top if top_hits - runner_up >= _GUESS_MIN_LEAD else None


def _answer_language(answer_text: str, hint: str | None = None) -> str | None:
    """The language of the ANSWER text, or None when the text names none.

    Function-word detector over every supported language (code blocks stripped) ->
    an unambiguous script -> the clear point leader of the same word scores
    (da/no, whose words overlap, are settled by `hint`). `core.language` is NOT used
    here: it misreads pl/cs as pt and tr/sv/fi as de.
    """
    sample = (answer_text or "")[:_AUTO_LANG_DETECT_CHARS]
    if _DETECT_LANG_OK and _detect_confident_de_en is not None:
        try:
            detected = _detect_confident_de_en(sample)
        except Exception:  # noqa: BLE001 — detection must never break TTS
            detected = None
        if detected:
            return detected
    scripted = _script_language(sample)
    if scripted:
        return scripted
    return _best_guess_language(sample, hint)


_AUTO_LANG = "auto"


def _voice_tts_language(body: TtsRequest, rec: session_auth.SessionRecord):
    """The voice_language decision for one /voice/tts request."""
    from .. import voice_language as _vl  # noqa: PLC0415
    profile = _profile_module if _PROFILE_OK else None
    hint = body.lang if "lang" in body.model_fields_set else ""
    if body.system_generated:
        # Pre-localised system text is spoken as written: its own language
        # first, never re-decided by a pin or the chat's turns. Checked BEFORE
        # lang=="auto" below — this flag must win even when a caller also sends
        # lang="auto", or a short pre-localised greeting whose own language is
        # undecidable would fall through to the auto branch's resolve_for_chat,
        # which IS swayable by the chat's pin/history (the exact thing this
        # branch exists to prevent). normalise() already turns a "auto"
        # caller_hint into a no-op, same as any other non-BCP-47 string.
        pin_default = _vl._profile_languages(profile)
        return _vl.resolve(answer_text=body.text, caller_hint=hint,
                           configured_default=pin_default[1] or pin_default[0])
    pinned = _vl.normalise(_vl._profile_languages(profile)[0])
    if pinned:
        # The language set under Voice always wins: the summary is written and spoken in it.
        return _vl.VoiceLanguageDecision(pinned, "operator_pin", "")
    if body.lang.lower() == _AUTO_LANG:
        # lang="auto" (IDE plugins), no language set: the voice speaks the language of the
        # ANSWER, not the IDE's UI language (only the fallback when the answer names none).
        found = _answer_language(body.text, body.lang_hint)
        if found:
            return _vl.VoiceLanguageDecision(_vl.normalise(found), "answer_text", "voice_detector")
        # The answer names no language ("Erledigt."): the user's own words and the
        # configured language come BEFORE the hint. The hint is the IDE's UI language -
        # an English VS Code on a German machine read such answers with the English voice.
        decision = _vl.resolve_for_chat(tenant_id=rec.tenant_id, sid=body.sid, answer_text=body.text,
                                        caller_hint="", profile_module=profile)
        if decision.source == "last_resort" and _vl.normalise(body.lang_hint or ""):
            return _vl.VoiceLanguageDecision(_vl.normalise(body.lang_hint), "caller_hint", "")
        return decision
    return _vl.resolve_for_chat(tenant_id=rec.tenant_id, sid=body.sid, answer_text=body.text,
                                caller_hint=hint, profile_module=profile)


def _spoken_language(text: str, decision) -> "tuple[str, str]":
    """(language, source) for the voice: the decision, unless the text actually
    being spoken is decidably in another language (then that one, source
    ``spoken_text``) — a German voice never reads Chinese text."""
    from .. import voice_language as _vl  # noqa: PLC0415
    from core.language import detect_language_detail  # noqa: PLC0415
    if getattr(decision, "basis", "") == "voice_detector":
        # decided from the answer by the all-language detector, and the summary was written in exactly that
        # language (--output-language): the weaker detector below must not move the voice (it reads tr as de).
        return decision.lang, decision.source
    found = detect_language_detail(text or "")
    if found is not None:
        spoken = _vl.normalise(found.lang)
        if spoken and spoken.split("-")[0] != decision.lang.split("-")[0]:
            _log.info("voice_tts: spoken text is %s, not the decided %s — the voice follows the text",
                      spoken, decision.lang)
            return spoken, "spoken_text"
    return decision.lang, decision.source


# ── Session recap — a spoken recap of a WHOLE session, not one turn ─────────
# User-requested feature: a button next to the voice-replay controls that
# recaps the session's goal/method/current-state, understandable rather than
# theoretical, and that DELIBERATELY comes back worded differently every time
# it's pressed (rotating "angle" below) — the opposite of every other voice
# endpoint's determinism convention, and intentionally so; see
# corvin_operator/voice/scripts/summarize.py's generate_session_recap() docstring.

_SESSION_RECAP_MAX_CHARS = 700
# Budget for the built User:/Assistant: transcript fed to the LLM — well
# under SummarizeRequest's 20000-char precedent, since a session recap only
# needs the SHAPE of the conversation (goal, method, outcome), not every
# word of every turn.
_SESSION_RECAP_TRANSCRIPT_BUDGET = 20000

_SESSION_RECAP_ANGLES_DE = [
    "Beginne mit dem eigentlichen Ziel der Session und ob es erreicht wurde.",
    "Beginne mit der Methode bzw. dem Vorgehen, das benutzt wurde.",
    "Beginne mit dem größten Fortschritt oder der wichtigsten Erkenntnis.",
    "Beginne mit einer überraschenden Wendung oder einem Umweg im Verlauf.",
    "Beginne mit dem aktuellen Stand — wo die Sache gerade steht.",
]
_SESSION_RECAP_ANGLES_EN = [
    "Start with the actual goal of the session and whether it was reached.",
    "Start with the method or approach that was used.",
    "Start with the biggest progress made or the key insight.",
    "Start with a surprising turn or detour along the way.",
    "Start with the current state — where things stand right now.",
]


class SessionSummaryRequest(BaseModel):
    sid: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    lang: str = Field("de", min_length=2, max_length=10,
                      pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")
    model_config = {"extra": "forbid"}


def _build_session_transcript(tenant_id: str, sid: str, *,
                              budget: int = _SESSION_RECAP_TRANSCRIPT_BUDGET) -> str:
    """User:/Assistant: transcript of the whole session, for the recap LLM
    call — NOT for display anywhere. Goals are usually stated in the first
    exchange and the current state in the most recent one, so when the full
    transcript doesn't fit the budget, the first exchange and as much of the
    tail as fits are kept; the middle (the least essential part for a recap)
    is what gets dropped, never the start or the end.
    """
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load
    # Never feed the recap model text no gate cleared (refused turns, /btw
    # notes that did not reach the model) — summarize.py has no gate.
    turns = _cr.summarizable_turns(_cr.read_turns(tenant_id, sid))
    lines: list[str] = []
    for turn in turns:
        role = turn.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _cr._turn_text(turn).strip()
        if not text:
            continue
        label = "User" if role == "user" else "Assistant"
        lines.append(f"{label}: {text}")
    if not lines:
        return ""
    full = "\n\n".join(lines)
    if len(full) <= budget:
        return full
    # Head lines are clamped to a quarter of the budget each: an oversized
    # first message (a large paste) used to consume the whole budget — or blow
    # straight past it, since `remaining` went negative and only the TAIL was
    # dropped. The recap then covered only the first exchange (the "current
    # state" the docstring promises never to drop was gone), and a >128 KiB
    # head crashed summarize.py's `claude -p <payload>` argv spawn (E2BIG).
    head = [ln[: budget // 4] for ln in lines[:2]]
    head_text = "\n\n".join(head)
    remaining = budget - len(head_text) - 20
    tail_lines: list[str] = []
    tail_len = 0
    for line in reversed(lines[2:]):
        if tail_len + len(line) > remaining:
            break
        tail_lines.insert(0, line)
        tail_len += len(line) + 2
    return head_text + "\n\n[...]\n\n" + "\n\n".join(tail_lines)


@router.post("/voice/session-summary")
async def voice_session_summary(
    body: SessionSummaryRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> Response:
    """Two-phase: the summarize LLM call runs OUTSIDE the synthesis slot.

    The summarize alone may take up to _TTS_SUMMARIZE_TIMEOUT_S (120 s); a
    recap holding one of the _TTS_MAX_CONCURRENCY slots through it meant a
    few parallel recap clicks could starve every concurrent turn's
    /voice/tts past its 20 s slot wait — silent 204s for the automatic turn
    voice. Only the say.py phase actually contends for TTS resources, so
    only it takes a slot (mirroring voice_tts's semaphore gating). The
    summarize phase is NOT unbounded either — it holds one of
    _RECAP_SUMMARIZE_MAX_CONCURRENCY recap slots so parallel clicks cannot
    drain the shared anyio threadpool (see the semaphore's comment).
    """
    try:
        await asyncio.wait_for(_get_recap_semaphore().acquire(), _TTS_SLOT_WAIT_BASE_S)
    except asyncio.TimeoutError:
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)
    try:
        text_result = await run_in_threadpool(_voice_session_summary_text, body, rec)
    finally:
        _get_recap_semaphore().release()
    if isinstance(text_result, Response):
        return text_result
    recap_text, lang = text_result
    return await _run_with_tts_slot(
        _voice_session_summary_tts, body, rec, recap_text, lang,
        text_len=len(recap_text or ""))


def _voice_session_summary_sync(
    body: SessionSummaryRequest,
    rec: session_auth.SessionRecord,
) -> Response:
    """Both phases in one synchronous call. The slot seam lives in the async
    route above — this composition is the full pipeline for tests and any
    future sync caller."""
    text_result = _voice_session_summary_text(body, rec)
    if isinstance(text_result, Response):
        return text_result
    return _voice_session_summary_tts(body, rec, *text_result)


def _voice_session_summary_text(
    body: SessionSummaryRequest,
    rec: session_auth.SessionRecord,
) -> "Response | tuple[str, str]":
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load

    if _cr.get_session(rec.tenant_id, body.sid) is None:
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    # Same voice-axis metering as /voice/tts and /voice/summarize — this is
    # the SAME paid Haiku claude -p spawn class, just given a whole
    # transcript instead of one reply. See ADR-0194 LIC-VOICETTS-SPAWN-01.
    from ._compute_license_gate import enforce_voice_summaries  # noqa: PLC0415
    enforce_voice_summaries(
        rec.tenant_id, rec.sid_fingerprint, audit_action="voice.session_summary",
    )

    transcript = _build_session_transcript(rec.tenant_id, body.sid)
    if not transcript:
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    summarize_path = _VOICE_SCRIPTS / "summarize.py"
    if not summarize_path.exists():
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    # `lang` only picks which of the two hand-written angle templates
    # (de/en) supplies the leading hook; it is NOT the caller's requested
    # locale. body.lang (validated BCP-47-shaped by SessionSummaryRequest)
    # is that locale — passed through unmodified below via --output-language
    # (mirrors _summarize_for_speech's identical split) and to _say_cmd for
    # TTS voice selection. Collapsing body.lang itself to de/en here (as this
    # endpoint used to) silently spoke every zh-Hans/fr/ja session recap in
    # German — the templates' own hardcoded language (found 2026-07-16).
    # 2026-12-16: the recap's language is the CHAT's (voice_language chain:
    # pin → the user's turns → … → explicit last resort); the page's `lang` is
    # only the caller's hint. It is passed as --output-language always and the
    # recap is spoken in it (see _voice_session_summary_tts).
    from .. import voice_language as _vl  # noqa: PLC0415
    _decision = _vl.resolve_for_chat(
        tenant_id=rec.tenant_id, sid=body.sid,
        caller_hint=body.lang if "lang" in body.model_fields_set else "",
        profile_module=_profile_module if _PROFILE_OK else None)
    out_lang = _decision.lang
    lang = _vl.summarizer_pivot(out_lang)
    angle = random.choice(_SESSION_RECAP_ANGLES_DE if lang == "de" else _SESSION_RECAP_ANGLES_EN)

    cmd = [sys.executable, str(summarize_path),
           "--session-recap-mode",
           "--lang", lang,
           "--max-chars", str(_SESSION_RECAP_MAX_CHARS),
           "--angle", angle,
           "--output-language", out_lang]
    try:
        proc = subprocess.run(
            cmd,
            input=transcript,
            capture_output=True, text=True,
            # Pin the codec — see the long note in _summarize_for_speech. A chat
            # TRANSCRIPT is the single most emoji-dense text this console owns, so
            # this was the site that failed most reliably: the writer thread died,
            # the child never saw EOF, the call hit TimeoutExpired below and the
            # route returned a silent 204. 204 is the DESIGNED "voice off" answer,
            # so the session voice summary simply never played and no error was
            # shown anywhere.
            encoding="utf-8", errors="replace",
            timeout=_TTS_SUMMARIZE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        console_audit.action_failed(
            tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
            action="voice.session_summary", target_kind="voice", target_id="web",
            reason="timeout",
        )
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    if proc.returncode != 0 or not proc.stdout.strip():
        console_audit.action_failed(
            tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
            action="voice.session_summary", target_kind="voice", target_id="web",
            # rc=0 + empty stdout is the "both recap LLM backends unavailable"
            # path (generate_session_recap returns "") — labelling it
            # exit-nonzero sent the operator debugging the wrong thing.
            reason=("summarize-exit-nonzero" if proc.returncode != 0
                    else "summarize-empty-output"),
        )
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    return proc.stdout.strip()[:_TTS_PROVIDER_CHAR_LIMIT], out_lang


def _voice_session_summary_tts(
    body: SessionSummaryRequest,
    rec: session_auth.SessionRecord,
    recap_text: str,
    lang: str,
) -> Response:
    with tempfile.NamedTemporaryFile(prefix="corvin_tts_", suffix=".opus", delete=False) as fh:
        out_path = Path(fh.name)
    try:
        # The recap's own language (the chat's, decided in
        # _voice_session_summary_text) — never the de/en template pivot.
        cmd2 = _say_cmd(out_path, recap_text, lang)
        proc2 = subprocess.run(cmd2, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               env=_say_env(),
                               # A session recap is the LONGEST text this module
                               # ever speaks, so it is the site a flat cap hurt
                               # most — and its timeout branch answers a silent
                               # 204, i.e. the voice summary just never played.
                               timeout=_tts_timeout_for(recap_text))
        if proc2.returncode != 0:
            return Response(status_code=http_status.HTTP_204_NO_CONTENT)
        size = out_path.stat().st_size if out_path.exists() else 0
        if size == 0 or not proc2.stdout.strip():
            return Response(status_code=http_status.HTTP_204_NO_CONTENT)
        data = out_path.read_bytes()
    except subprocess.TimeoutExpired:
        console_audit.action_failed(
            tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
            action="voice.session_summary", target_kind="voice", target_id="web",
            reason="tts-timeout",
        )
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)
    finally:
        _cleanup_tts_tmp(out_path)

    console_audit.action_performed(
        tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
        action="voice.session_summary", target_kind="voice", target_id="web",
    )
    mime = _detect_audio_mime(data)
    # Deliberately NOT archived via _persist_turn_voice: that helper is keyed
    # by voice_key(text) — a hash of the SOURCE text — so the same content
    # always maps to the same archive slot. A session recap has no stable
    # source text (it's regenerated fresh, worded differently, every click),
    # so there is no stable key to file it under; archiving it under a
    # made-up key would either collide across clicks (overwriting the
    # previous recap) or require a whole second, session-recap-specific
    # archive/pruning/erasure scheme for a lightweight, ephemeral feature
    # that doesn't need permanence. Play once, gone — same UX contract as
    # every other voice failure path (204, never an error banner).
    return Response(content=data, media_type=mime, headers={
        "Content-Length": str(len(data)),
        "X-Corvin-Lang": lang,
        "X-Corvin-TTS-Format": mime,
    })


# ─────────────────────────────────────────────────────────────────────────────
# Automatic, persisted session voice summary
#
# The route above regenerates a session recap on every button click and
# deliberately never archives it (see its docstring) — there is no stable
# key to file a reworded-every-time recap under, and nothing needed one to
# survive past the response. This section is the opposite half: an
# AUTOMATIC background regeneration, keyed by (tenant_id, sid) alone — one
# fixed file pair per chat, always overwritten — that exists so a user can
# come back later (another tab, another login) and still hear the chat's
# recap without having been present to click anything.
# ─────────────────────────────────────────────────────────────────────────────

#: Skip auto-regeneration unless the chat gained at least this many turns
#: since its last summary — a fast back-and-forth chat would otherwise pay
#: for a fresh transcript-summarise + TTS subprocess pair on every reply.
_AUTO_SUMMARY_MIN_TURN_DELTA = 3

_SESSION_SUMMARY_META_NAME = "session-summary.meta.json"


def _session_summary_paths(tenant_id: str, sid: str) -> "tuple[Path, Path]":
    """(directory, meta-file path) for the chat's persisted voice summary."""
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load
    d = _cr.session_summary_dir(tenant_id, sid)
    return d, d / _SESSION_SUMMARY_META_NAME


def _session_summary_failed(tenant_id: str, sid: str, reason: str) -> bool:
    """Audit a failed persisted-summary generation and return False.

    Every `return False` path of generate_and_persist_session_summary goes
    through here: before this, six of the eight exits were silent, so a chat
    that never got a summary was indistinguishable from one that was never
    tried (measured 2026-10-13: 10 of 38 chats without a summary, 3 failure
    records in the whole audit chain).
    """
    console_audit.action_failed(
        tenant_id=tenant_id, sid_fingerprint="system",
        action="voice.session_summary", target_kind="voice", target_id=sid,
        reason=reason,
    )
    return False


def sessions_missing_summary(tenant_id: str) -> "list[str]":
    """Sids of this tenant's chats that have answered turns but no persisted
    summary, newest activity first — the backfill worklist."""
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load
    owed = []
    for sess in _cr.list_sessions(tenant_id):
        if sess.turn_count <= 0:
            continue
        if _session_summary_paths(tenant_id, sess.sid)[1].exists():
            continue
        owed.append(sess)
    owed.sort(key=lambda x: getattr(x, "last_active_at", 0) or 0, reverse=True)
    return [x.sid for x in owed]


def should_auto_generate_session_summary(tenant_id: str, sid: str, turn_count: int) -> bool:
    """True when this chat has no summary yet, or has gained enough new
    turns since the last one to justify the paid regeneration."""
    _dir, meta_path = _session_summary_paths(tenant_id, sid)
    if not meta_path.exists():
        return turn_count > 0
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    last = meta.get("turn_count_at_generation")
    if not isinstance(last, int):
        return True
    return (turn_count - last) >= _AUTO_SUMMARY_MIN_TURN_DELTA


def chat_language(tenant_id: str, sid: str) -> str:
    """The language an AUTOMATIC recap of this chat is made AND spoken in — see
    :func:`chat_language_decision` for the chain and its source."""
    return chat_language_decision(tenant_id, sid).lang


def chat_language_decision(tenant_id: str, sid: str, *, user_text: str = "",
                           answer_text: str = ""):
    """voice_language's documented chain for a chat: operator pin → the user's
    message (*user_text*, else the newest user turn) → earlier user turns → the
    answer → the configured language (installer seed or pin) → the explicit last
    resort ``en``. History: until 2026-10-21 every automatic recap was German;
    until 2026-12-16 the turn's stored ``language_context`` decided, and any
    language other than de/en was then collapsed to German text AND a German
    voice (measured: zh/es/fr/ja task recaps in German)."""
    from .. import voice_language as _vl  # noqa: PLC0415
    return _vl.resolve_for_chat(tenant_id=tenant_id, sid=sid, user_text=user_text,
                                answer_text=answer_text,
                                profile_module=_profile_module if _PROFILE_OK else None)


def generate_and_persist_session_summary(
    tenant_id: str, sid: str, *, lang: str | None = None, trigger: str = "auto",
) -> bool:
    """Generate a fresh whole-session recap and persist it durably.

    Runs the SAME two-phase pipeline as the on-demand route above
    (transcript -> summarize.py -> say.py), but instead of streaming the
    audio back to one caller, writes it to a fixed (tenant_id, sid)-keyed
    file pair that survives the request — and the login session — that
    triggered it. Always overwrites: one summary per chat, never a growing
    archive, so deleting the chat already deletes this with it (no separate
    pruning/erasure scheme needed).

    Best-effort by design: this is meant to run off a turn's critical path
    (see chat_runtime._spawn_session_summary_auto), so any failure is logged
    and returns False — it must never surface as a chat-facing error.
    """
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load

    sess = _cr.get_session(tenant_id, sid)
    if sess is None:
        return _session_summary_failed(tenant_id, sid, "no-session")
    if lang:
        lang_source = "caller"
    else:
        _decision = chat_language_decision(tenant_id, sid)
        lang, lang_source = _decision.lang, _decision.source

    try:
        # Same voice-axis metering as the on-demand route — see its call for
        # the ADR-0194 LIC-VOICETTS-SPAWN-01 rationale. "system" mirrors the
        # sid_fingerprint="system" convention used by other server-triggered
        # (not request-triggered) audit events (voice_provision.py, a2a_pair.py).
        from ._compute_license_gate import enforce_voice_summaries  # noqa: PLC0415
        enforce_voice_summaries(tenant_id, "system", audit_action="voice.session_summary")
    except HTTPException:
        return _session_summary_failed(tenant_id, sid, "license-gate")

    transcript = _build_session_transcript(tenant_id, sid)
    if not transcript:
        return _session_summary_failed(tenant_id, sid, "empty-transcript")

    summarize_path = _VOICE_SCRIPTS / "summarize.py"
    if not summarize_path.exists():
        return _session_summary_failed(tenant_id, sid, "summarize-missing")

    # The pivot (de/en) only picks summarize.py's instruction templates; the
    # recap is MADE in `lang` (--output-language, always) and SPOKEN in it. It
    # used to be spoken in the pivot: a Chinese recap read by the German voice.
    from .. import voice_language as _vl  # noqa: PLC0415
    pivot = _vl.summarizer_pivot(lang)
    angle = random.choice(
        _SESSION_RECAP_ANGLES_DE if pivot == "de" else _SESSION_RECAP_ANGLES_EN)
    cmd = [sys.executable, str(summarize_path),
           "--session-recap-mode",
           "--lang", pivot,
           "--max-chars", str(_SESSION_RECAP_MAX_CHARS),
           "--angle", angle,
           "--output-language", lang]
    try:
        proc = subprocess.run(
            cmd, input=transcript, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_TTS_SUMMARIZE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return _session_summary_failed(tenant_id, sid, "timeout")
    if proc.returncode != 0 or not proc.stdout.strip():
        return _session_summary_failed(
            tenant_id, sid,
            "summarize-exit-nonzero" if proc.returncode != 0 else "summarize-empty-output")
    recap_text = proc.stdout.strip()[:_TTS_PROVIDER_CHAR_LIMIT]

    with tempfile.NamedTemporaryFile(prefix="corvin_tts_", suffix=".opus", delete=False) as fh:
        out_path = Path(fh.name)
    try:
        cmd2 = _say_cmd(out_path, recap_text, lang)
        proc2 = subprocess.run(cmd2, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", env=_say_env(),
                               timeout=_tts_timeout_for(recap_text))
        if proc2.returncode != 0:
            return _session_summary_failed(tenant_id, sid, "tts-exit-nonzero")
        size = out_path.stat().st_size if out_path.exists() else 0
        if size == 0 or not proc2.stdout.strip():
            return _session_summary_failed(tenant_id, sid, "tts-empty-output")
        data = out_path.read_bytes()
    except subprocess.TimeoutExpired:
        return _session_summary_failed(tenant_id, sid, "tts-timeout")
    finally:
        _cleanup_tts_tmp(out_path)

    mime = _detect_audio_mime(data)
    ext = _AUDIO_EXT_BY_MIME.get(mime, ".ogg")
    vdir, meta_path = _session_summary_paths(tenant_id, sid)
    try:
        vdir.mkdir(parents=True, exist_ok=True)
        # Clear any stale file(s) from a previous regeneration under a
        # DIFFERENT extension — the TTS provider (and therefore the sniffed
        # format) can change between runs, and a fixed name alone would
        # leave an orphaned audio file the new meta never points at.
        for stale in vdir.glob("session-summary.*"):
            if stale.name != _SESSION_SUMMARY_META_NAME:
                stale.unlink(missing_ok=True)
        audio_name = f"session-summary{ext}"
        # uuid4 tmp name, same reasoning as _persist_turn_voice: a unique
        # name PER WRITE (not per process) so two concurrent regenerations
        # (e.g. auto-trigger racing a future manual "regenerate now") cannot
        # tear each other's file via replace() on a shared tmp path.
        audio_tmp = vdir / f"{audio_name}.{uuid.uuid4().hex}.tmp"
        audio_tmp.write_bytes(data)
        audio_tmp.replace(vdir / audio_name)  # atomic — never serve a torn file

        meta = {
            "sid": sid,
            "tenant_id": tenant_id,
            "created_at": time.time(),
            "lang": lang,
            "lang_source": lang_source,
            "voice": _say_choice(proc2.stderr).get("voice", ""),
            "text": recap_text,
            "mime": mime,
            "audio_file": audio_name,
            "turn_count_at_generation": sess.turn_count,
        }
        meta_tmp = meta_path.with_name(f"{meta_path.name}.{uuid.uuid4().hex}.tmp")
        meta_tmp.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
        meta_tmp.replace(meta_path)
    except OSError:
        _log.warning("session summary persist failed for %s:%s", tenant_id, sid, exc_info=True)
        return _session_summary_failed(tenant_id, sid, "persist-failed")

    # Full history: the fixed pair above is only the LATEST recap. Every
    # generation is also kept (timestamped audio + one JSONL row), never
    # pruned — it lives in the chat's own dir, so deleting the chat deletes it.
    # Best-effort: history must never fail the summary itself.
    try:
        _append_summary_history(vdir, data, ext, meta)
    except OSError:
        _log.warning("session summary history append failed for %s:%s",
                     tenant_id, sid, exc_info=True)

    console_audit.action_performed(
        tenant_id=tenant_id, sid_fingerprint="system",
        action="voice.session_summary", target_kind="voice", target_id=sid,
        trigger=trigger,
    )
    return True


_SESSION_SUMMARY_HISTORY_NAME = "summary-history.jsonl"  # not "session-summary.*": the stale-file sweep globs that
_SESSION_SUMMARY_HISTORY_DIR = "history"


def _append_summary_history(vdir: "Path", data: bytes, ext: str, meta: "dict[str, Any]") -> None:
    hdir = vdir / _SESSION_SUMMARY_HISTORY_DIR
    hdir.mkdir(parents=True, exist_ok=True)
    # ms timestamp + uuid: unique per write, so racing generations never collide.
    stamp = f"{int(meta['created_at'] * 1000)}-{uuid.uuid4().hex[:8]}"
    audio_name = f"session-summary-{stamp}{ext}"
    tmp = hdir / f"{audio_name}.{uuid.uuid4().hex}.tmp"
    tmp.write_bytes(data)
    tmp.replace(hdir / audio_name)
    row = {
        "created_at": meta["created_at"], "lang": meta.get("lang"),
        "text": meta.get("text", ""), "mime": meta.get("mime"),
        "audio_file": f"{_SESSION_SUMMARY_HISTORY_DIR}/{audio_name}",
        "turn_count_at_generation": meta.get("turn_count_at_generation"),
    }
    # One O_APPEND write of one line: atomic for concurrent appenders.
    fd = os.open(vdir / _SESSION_SUMMARY_HISTORY_NAME,
                 os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def read_session_summary_history(tenant_id: str, sid: str) -> "list[dict[str, Any]]":
    """Every recap ever generated for this chat, oldest first."""
    from .. import chat_runtime as _cr  # noqa: PLC0415
    vdir, _meta = _session_summary_paths(tenant_id, sid)
    path = vdir / _SESSION_SUMMARY_HISTORY_NAME
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        row["audio_url"] = (f"/v1/console/chat/sessions/{sid}/workdir/"
                            f"{_cr._VOICE_SUMMARY_SUBDIR}/{row.get('audio_file', '')}")
        out.append(row)
    return out


def list_session_summaries(tenant_id: str) -> "list[dict[str, Any]]":
    """Every chat in this tenant with a persisted voice summary, newest
    first — the feed for a cross-chat "Voice Summaries" library. Reachable
    for as long as the chat itself exists, independent of which login
    session was active when the summary was generated (ADR-0007: identity
    here is tenant_id, this install's single-tenant local-login has no
    separate durable user_id — see auth.SessionRecord)."""
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load

    out: list[dict[str, Any]] = []
    for sess in _cr.list_sessions(tenant_id):
        _dir, meta_path = _session_summary_paths(tenant_id, sess.sid)
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        audio_file = meta.get("audio_file")
        if not audio_file:
            continue
        out.append({
            "sid": sess.sid,
            "title": sess.title or "Untitled chat",
            "created_at": meta.get("created_at"),
            "lang": meta.get("lang"),
            "lang_source": meta.get("lang_source"),
            "voice": meta.get("voice"),
            "text": meta.get("text", ""),
            "audio_url": (
                f"/v1/console/chat/sessions/{sess.sid}/workdir/"
                f"{_cr._VOICE_SUMMARY_SUBDIR}/{audio_file}"
            ),
        })
    out.sort(key=lambda e: e["created_at"] or 0, reverse=True)
    return out


@router.get("/voice/summaries")
def list_voice_summaries(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """Every chat in this tenant with a persisted, automatically-generated
    voice summary — playable via the returned ``audio_url`` (the existing
    generic ``/chat/sessions/{sid}/workdir/...`` file route), independent of
    which chat tab is open or which login session generated it."""
    items = list_session_summaries(rec.tenant_id)
    return {"tenant_id": rec.tenant_id, "count": len(items), "summaries": items}


@router.get("/voice/summaries/{sid}/history")
def voice_summary_history(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """All recaps ever generated for one chat (timestamped), oldest first."""
    from .. import chat_runtime as _cr  # noqa: PLC0415
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid) or _cr.get_session(rec.tenant_id, sid) is None:
        raise HTTPException(404, "session not found")
    items = read_session_summary_history(rec.tenant_id, sid)
    return {"sid": sid, "count": len(items), "history": items}


# ─────────────────────────────────────────────────────────────────────────────
# Per-task voice summaries — one persisted recap per completed task
# ─────────────────────────────────────────────────────────────────────────────
#
# The chat-level recap above is one file pair per CHAT, overwritten on every
# regeneration: with several tasks in one chat, a finished task's audio is gone
# as soon as the next task completes. A task summary is keyed by task_id, so
# each completed task keeps its own audio and survives task switches and
# console restarts (it lives in the chat's workdir, next to the task record).

_TASK_SUMMARY_SUBDIR = "tasks"
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _task_summary_dir(tenant_id: str, sid: str) -> Path:
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load
    return _cr.session_summary_dir(tenant_id, sid) / _TASK_SUMMARY_SUBDIR


# A completed task is owed a summary from the moment its marker is written
# (``<task_id>.pending``, next to the result): the marker holds the clipped
# exchange, so a console restart, a failed TTS or an exhausted quota never
# loses the obligation — the next attempt (or the sweep at the next chat
# connection) picks it up. It is removed on success or after the last attempt.
_PENDING_SUFFIX = ".pending"
_TASK_SUMMARY_MAX_ATTEMPTS = 3
_MARKER_USER_CLIP = 5_000
_MARKER_ANSWER_CLIP = 15_000


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Atomic tmp+rename write, world/group-unreadable from creation.

    Every caller writes a ``.pending`` marker or a task/session summary meta
    file carrying up to ``_MARKER_ANSWER_CLIP`` chars of the user's own chat
    text — the same class of content chat_runtime._write_meta explicitly opens
    at 0o600 for. ``Path.write_text`` instead left the tmp (and therefore,
    after the rename, the final) file at the process umask's default mode —
    world-readable (0o644) under the common 0o022 umask.
    """
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(data, sort_keys=True).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp.replace(path)


def owe_task_summary(tenant_id: str, sid: str, task_id: str, *,
                     user_text: str, answer_text: str,
                     completed_at: float | None = None,
                     lang: str | None = None) -> bool:
    """Durably record that *task_id* is owed a voice summary. Idempotent: a
    task that already has its summary, or an existing marker, is left alone
    (a marker keeps its attempt count)."""
    if not _TASK_ID_RE.fullmatch(task_id):
        return False
    ddir = _task_summary_dir(tenant_id, sid)
    marker = ddir / f"{task_id}{_PENDING_SUFFIX}"
    if marker.exists() or (ddir / f"{task_id}.json").exists():
        return True
    try:
        ddir.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(marker, {
            "task_id": task_id, "attempts": 0, "created_at": time.time(),
            # When the TASK finished (not when its summary got made): the console
            # uses it to tell "already heard live" from "finished while away".
            "completed_at": completed_at if completed_at is not None else time.time(),
            "user_text": user_text[:_MARKER_USER_CLIP],
            "answer_text": answer_text[:_MARKER_ANSWER_CLIP],
            # The chat's language at completion, so a retry after a restart
            # speaks the same language the turn was in.
            "lang": lang or chat_language_decision(
                tenant_id, sid, user_text=user_text, answer_text=answer_text).lang,
        })
    except OSError:
        _log.warning("task summary marker failed for %s:%s/%s", tenant_id, sid, task_id,
                     exc_info=True)
        console_audit.action_failed(
            tenant_id=tenant_id, sid_fingerprint="system", action="voice.task_summary",
            target_kind="voice", target_id=task_id, reason="marker-write-failed")
        return False
    return True


def pending_task_summaries(tenant_id: str) -> list[tuple[str, str]]:
    """(sid, task_id) of every owed-but-not-yet-delivered summary of the tenant."""
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load
    out: list[tuple[str, str]] = []
    for sess in _cr.list_sessions(tenant_id):
        ddir = _task_summary_dir(tenant_id, sess.sid)
        if ddir.is_dir():
            out.extend((sess.sid, m.name[: -len(_PENDING_SUFFIX)])
                       for m in ddir.glob(f"*{_PENDING_SUFFIX}"))
    return out


def run_owed_task_summary(tenant_id: str, sid: str, task_id: str) -> str:
    """One attempt at an owed summary: ``done`` | ``retry`` | ``gave_up`` | ``none``
    (no marker). Blocking — callers run it in a worker thread."""
    # Defense in depth, same as owe_task_summary and generate_and_persist_task_summary
    # (both validate task_id before touching the filesystem) — this entry point is
    # module-level and did not, so a future caller passing an unsanitised task_id
    # (today's only callers pass ids already validated when the marker was created,
    # or filenames from pending_task_summaries' own glob) would resolve `marker`
    # outside _task_summary_dir.
    if not _TASK_ID_RE.fullmatch(task_id):
        return "none"
    marker = _task_summary_dir(tenant_id, sid) / f"{task_id}{_PENDING_SUFFIX}"
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        user_text, answer_text = str(data["user_text"]), str(data["answer_text"])
        attempts = int(data.get("attempts", 0)) + 1
        completed_at = float(data["completed_at"]) if data.get("completed_at") else None
        lang = str(data.get("lang") or "") or None
    except (OSError, ValueError, KeyError, TypeError):
        return "none"
    if generate_and_persist_task_summary(
            tenant_id, sid, task_id, user_text=user_text, answer_text=answer_text,
            completed_at=completed_at, lang=lang):
        marker.unlink(missing_ok=True)
        return "done"
    if attempts >= _TASK_SUMMARY_MAX_ATTEMPTS:
        marker.unlink(missing_ok=True)
        console_audit.action_failed(
            tenant_id=tenant_id, sid_fingerprint="system", action="voice.task_summary",
            target_kind="voice", target_id=task_id, reason="gave-up-after-retries")
        return "gave_up"
    data["attempts"] = attempts
    try:
        _write_json_atomic(marker, data)
    except OSError:
        _log.warning("task summary marker update failed for %s:%s/%s",
                     tenant_id, sid, task_id, exc_info=True)
    return "retry"


def _write_task_meta(ddir: Path, task_id: str, meta: dict[str, Any]) -> None:
    ddir.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(ddir / f"{task_id}.json", meta)


def _persisted_task_text(ddir: Path, task_id: str) -> str:
    """Summary text of a task whose audio is still missing ("" when none). Lets a
    retry after a TTS failure skip the paid summarize phase."""
    try:
        meta = json.loads((ddir / f"{task_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return "" if meta.get("audio_file") else str(meta.get("text") or "")


def generate_and_persist_task_summary(
    tenant_id: str, sid: str, task_id: str, *,
    user_text: str, answer_text: str, lang: str | None = None,
    completed_at: float | None = None,
) -> bool:
    """Summarise ONE completed task and persist its audio under its task_id.

    Same two-phase pipeline as generate_and_persist_session_summary (summarize.py
    -> say.py), but the transcript is just this task's exchange and the output
    is keyed by task_id, so a later task never overwrites it. Blocking: callers
    run it in a worker thread, off the turn's critical path. Every failure is
    audited and returns False — it never surfaces as a chat-facing error.
    """
    action = "voice.task_summary"

    def _fail(reason: str) -> bool:
        console_audit.action_failed(
            tenant_id=tenant_id, sid_fingerprint="system",
            action=action, target_kind="voice", target_id=task_id, reason=reason,
        )
        return False

    if not _TASK_ID_RE.fullmatch(task_id):
        return _fail("invalid-task-id")
    if not answer_text.strip():
        return _fail("empty-answer")

    try:
        from ._compute_license_gate import enforce_voice_summaries  # noqa: PLC0415
        enforce_voice_summaries(tenant_id, "system", audit_action=action)
    except HTTPException:
        return False

    ddir = _task_summary_dir(tenant_id, sid)
    if lang:
        lang_source = "caller"
    else:
        _decision = chat_language_decision(tenant_id, sid, user_text=user_text,
                                           answer_text=answer_text)
        lang, lang_source = _decision.lang, _decision.source
    # summarize.py's --lang is only the de/en template pivot; the recap is MADE
    # (--output-language) and SPOKEN in `lang`. Until 2026-12-16 every non-de/en
    # chat got a German recap read by the German voice.
    from .. import voice_language as _vl  # noqa: PLC0415
    resolved_lang = _vl.summarizer_pivot(lang)
    # A retry after a TTS failure already has its text: do not pay for it twice.
    recap_text = _persisted_task_text(ddir, task_id)
    if not recap_text:
        summarize_path = _VOICE_SCRIPTS / "summarize.py"
        if not summarize_path.exists():
            return _fail("summarizer-missing")

        budget = _SESSION_RECAP_TRANSCRIPT_BUDGET
        transcript = (f"User: {user_text.strip()[: budget // 4]}\n\n"
                      f"Assistant: {answer_text.strip()[: budget * 3 // 4]}")
        angle = random.choice(
            _SESSION_RECAP_ANGLES_DE if resolved_lang == "de" else _SESSION_RECAP_ANGLES_EN)
        cmd = [sys.executable, str(summarize_path),
               "--session-recap-mode",
               "--lang", resolved_lang,
               "--max-chars", str(_SESSION_RECAP_MAX_CHARS),
               "--angle", angle,
               "--output-language", lang]
        try:
            proc = subprocess.run(
                cmd, input=transcript, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=_TTS_SUMMARIZE_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return _fail("timeout")
        if proc.returncode != 0 or not proc.stdout.strip():
            return _fail("summarize-exit-nonzero" if proc.returncode != 0
                         else "summarize-empty-output")
        recap_text = proc.stdout.strip()[:_TTS_PROVIDER_CHAR_LIMIT]
    # Text first: a failed or timed-out TTS must not throw the summary away.
    try:
        _write_task_meta(ddir, task_id, {
            "sid": sid, "tenant_id": tenant_id, "task_id": task_id,
            "created_at": time.time(), "completed_at": completed_at,
            "lang": lang, "lang_source": lang_source, "text": recap_text,
            "mime": None, "audio_file": None,
        })
    except OSError:
        _log.warning("task summary text persist failed for %s:%s/%s",
                     tenant_id, sid, task_id, exc_info=True)

    with tempfile.NamedTemporaryFile(prefix="corvin_tts_", suffix=".opus", delete=False) as fh:
        out_path = Path(fh.name)
    try:
        proc2 = subprocess.run(_say_cmd(out_path, recap_text, lang),
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace", env=_say_env(),
                               timeout=_tts_timeout_for(recap_text))
        # `not proc2.stdout.strip()` is say.py's documented failure signal (0 +
        # empty stdout = all providers failed) and every sibling TTS call site in
        # this file checks it — this one didn't, so a provider that wrote a
        # partial/corrupt file before failing (e.g. _try_edge's exception path,
        # which does not unlink its output on failure) was archived and served
        # as if it were a successful synthesis.
        if (proc2.returncode != 0 or not proc2.stdout.strip()
                or not out_path.exists() or out_path.stat().st_size == 0):
            return _fail("tts-failed")
        data = out_path.read_bytes()
    except subprocess.TimeoutExpired:
        return _fail("tts-timeout")
    finally:
        _cleanup_tts_tmp(out_path)

    mime = _detect_audio_mime(data)
    ext = _AUDIO_EXT_BY_MIME.get(mime, ".ogg")
    meta_path = ddir / f"{task_id}.json"
    try:
        ddir.mkdir(parents=True, exist_ok=True)
        # Only a re-run of THIS task can carry an older audio file under another
        # extension; the tmp files of a concurrent write are left alone.
        for stale in ddir.glob(f"{task_id}.*"):
            if not stale.name.endswith((".json", ".tmp", _PENDING_SUFFIX)):
                stale.unlink(missing_ok=True)
        audio_name = f"{task_id}{ext}"
        audio_tmp = ddir / f"{audio_name}.{uuid.uuid4().hex}.tmp"
        audio_tmp.write_bytes(data)
        audio_tmp.replace(ddir / audio_name)  # atomic — never serve a torn file
        meta = {
            "sid": sid,
            "tenant_id": tenant_id,
            "task_id": task_id,
            "created_at": time.time(),
            "completed_at": completed_at,
            "lang": lang,
            "lang_source": lang_source,
            "voice": _say_choice(proc2.stderr).get("voice", ""),
            "text": recap_text,
            "mime": mime,
            "audio_file": audio_name,
        }
        meta_tmp = meta_path.with_name(f"{meta_path.name}.{uuid.uuid4().hex}.tmp")
        meta_tmp.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
        meta_tmp.replace(meta_path)
    except OSError:
        _log.warning("task summary persist failed for %s:%s/%s", tenant_id, sid, task_id,
                     exc_info=True)
        return _fail("persist-failed")

    console_audit.action_performed(
        tenant_id=tenant_id, sid_fingerprint="system",
        action=action, target_kind="voice", target_id=task_id,
    )
    return True


def list_task_summaries(tenant_id: str, sid: str | None = None) -> list[dict[str, Any]]:
    """Every persisted task summary of this tenant (or of one chat), newest
    first. Reads only what is on disk — nothing held in memory — so a summary
    is reachable after a task switch, a console restart or a new login."""
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load

    sessions = _cr.list_sessions(tenant_id)
    if sid is not None:
        sessions = [s for s in sessions if s.sid == sid]
    out: list[dict[str, Any]] = []
    for sess in sessions:
        ddir = _task_summary_dir(tenant_id, sess.sid)
        if not ddir.is_dir():
            continue
        for meta_path in ddir.glob("*.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            audio_file = meta.get("audio_file")
            if not audio_file and not meta.get("text"):
                continue
            out.append({
                "sid": sess.sid,
                "task_id": meta.get("task_id"),
                "title": sess.title or "Untitled chat",
                "created_at": meta.get("created_at"),
                # Falls back to created_at for summaries made before the field existed.
                "completed_at": meta.get("completed_at") or meta.get("created_at"),
                "lang": meta.get("lang"),
                # Where the language came from and the voice that read it
                # (voice_language chain; absent on summaries made before 2026-12-16).
                "lang_source": meta.get("lang_source"),
                "voice": meta.get("voice"),
                "text": meta.get("text", ""),
                # None = the text exists but its audio is still owed (TTS failed).
                "audio_url": (
                    f"/v1/console/chat/sessions/{sess.sid}/workdir/"
                    f"{_cr._VOICE_SUMMARY_SUBDIR}/{_TASK_SUMMARY_SUBDIR}/{audio_file}"
                ) if audio_file else None,
            })
    out.sort(key=lambda e: e["created_at"] or 0, reverse=True)
    return out


@router.get("/voice/task-summaries")
def list_voice_task_summaries(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    sid: str | None = Query(None, max_length=128),
) -> dict[str, Any]:
    """Persisted per-task voice summaries, newest first; optionally one chat's
    only (``?sid=``). Each carries ``task_id`` and a playable ``audio_url``."""
    if sid is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid):
        raise HTTPException(404, "session not found")
    items = list_task_summaries(rec.tenant_id, sid)
    # `now`: the server clock, so the client compares completed_at against ITS
    # own notion of "live" without trusting the browser's clock.
    return {"tenant_id": rec.tenant_id, "count": len(items), "now": time.time(),
            "summaries": items}


class VoiceSegmentRequest(BaseModel):
    # The FULL answer text — the server splits it; the client never round-trips
    # segment text, so the split can evolve without a frontend change.
    text: str = Field(..., min_length=1, max_length=200000)
    lang: str = Field("de", min_length=2, max_length=10,
                      pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")
    sid: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    index: int = Field(0, ge=0, le=_MAX_VOICE_SEGMENTS - 1)
    model_config = {"extra": "forbid"}


@router.post("/voice/segment")
async def voice_segment(
    body: VoiceSegmentRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> Response:
    """Bounded async wrapper — see _TTS_MAX_CONCURRENCY. A read-aloud fires one
    of these per segment, so this route is the easier of the two to pile up."""
    wait_timeout = _compute_tts_wait_timeout(len(body.text))
    resp = await _run_with_tts_slot(
        _voice_segment_sync, body, rec,
        no_slot_log=(
            f"voice_segment: no synthesis slot within {wait_timeout:.0f}s — "
            "ending the read-aloud playlist here"
        ),
        text_len=len(body.text),
    )
    # Live-attach this segment's player, labelled the same way attach_voice_
    # artifacts numbers it on reload ("voice i/n"), so a mid-playlist reload
    # doesn't relabel a segment that's already visible live.
    _idx_hdr = resp.headers.get("X-Corvin-Voice-Index")
    _total_hdr = resp.headers.get("X-Corvin-Voice-Segments")
    _label = f"voice {int(_idx_hdr) + 1}/{_total_hdr}" if _idx_hdr and _total_hdr else "voice"
    _publish_voice_live_event(rec.tenant_id, body.sid, resp, label=_label)
    return resp


def _voice_segment_sync(
    body: VoiceSegmentRequest,
    rec: session_auth.SessionRecord,
) -> Response:
    """Speak ONE segment of the FULL answer (ADR-0194 Phase 3).

    `/voice/tts` speaks a ≤400-char SUMMARY — by construction a long answer is
    never actually read out. This serves the other rendering: the whole text, split
    by `chat_runtime.split_for_speech`, one segment per request.

    One segment per request is what makes it progressive without inventing any
    concurrency: the client plays segment 0 while fetching segment 1, so audio
    starts in seconds instead of after the whole answer is synthesised — and every
    request stays inside the same bounded say.py budget /voice/tts already uses. No
    background threads, no polling, no job state to reap.

    204 = "no such segment" (index past the end) or "no audio" (provider down) —
    the client stops the playlist. Like /voice/tts, TTS failure is never an error
    banner: it is an optional enhancement, not the task result.
    """
    from .. import chat_runtime as _cr  # noqa: PLC0415 — avoid import cycle at module load

    segments = _cr.split_for_speech(body.text)
    if not segments or body.index >= len(segments):
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)
    total = min(len(segments), _MAX_VOICE_SEGMENTS)
    if body.index >= total:
        # Bounded on purpose: a pathological wall of text must not turn one click
        # into an unbounded synthesis bill. The client is told the real cap via
        # X-Corvin-Voice-Segments and simply stops there.
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    _seg_text = segments[body.index][:_TTS_PROVIDER_CHAR_LIMIT]

    # The voice follows the text being read; the request's language is only used when the
    # whole answer names none (a short segment alone often cannot).
    seg_lang = _answer_language(body.text, body.lang) or body.lang

    with tempfile.NamedTemporaryFile(prefix="corvin_seg_", suffix=".opus", delete=False) as fh:
        out_path = Path(fh.name)
    try:
        proc = subprocess.run(
            # Clamp exactly like /voice/tts does. split_for_speech is documented
            # to emit an oversized token WHOLE rather than cut it (a sliced URL
            # is unspeakable), so the segmenter's own cap is explicitly allowed
            # to be exceeded — which left this route with no guard at all. A
            # segment past the provider limit makes say.py exit non-zero -> 204,
            # and playFull reads 204 as end-of-playlist, so ONE oversized
            # segment silently truncates the whole read-aloud from there on.
            _say_cmd(out_path, _seg_text, seg_lang),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            # Length-scaled from the SAME clamped string that is synthesized, not
            # from the unclamped segment — see _tts_timeout_for.
            env=_say_env(), timeout=_tts_timeout_for(_seg_text),
        )
        # `not proc.stdout.strip()` is say.py's DOCUMENTED failure signal
        # ("0 + empty stdout -> silently disabled / all providers failed", say.py
        # module docstring) and it had zero consumers. It matters because a
        # provider can fail AFTER creating the file: _try_edge's exception path
        # returns False without unlinking out_path, so a partial clip survives
        # with a non-zero size and rc=0 — and was served as a successful
        # synthesis AND archived into the session for replay.
        if (proc.returncode != 0 or not proc.stdout.strip()
                or not out_path.exists() or out_path.stat().st_size == 0):
            return Response(status_code=http_status.HTTP_204_NO_CONTENT)
        data = out_path.read_bytes()
    except subprocess.TimeoutExpired:
        console_audit.action_failed(
            tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
            action="voice.segment", target_kind="voice", target_id="web",
            reason="timeout",
        )
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)
    finally:
        _cleanup_tts_tmp(out_path)

    console_audit.action_performed(
        tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
        action="voice.segment", target_kind="voice", target_id="web",
    )
    mime = _detect_audio_mime(data)
    # Archived alongside the summary under the SAME turn key, suffixed by index, so
    # the whole read-aloud is replayable later and dies with the session.
    name = _persist_turn_voice(rec.tenant_id, body.sid, body.text, data, mime,
                               suffix=f"-f{body.index:02d}")
    headers = {"Content-Length": str(len(data)),
               "X-Corvin-Lang": seg_lang,
               "X-Corvin-TTS-Format": mime,
               "X-Corvin-Voice-Segments": str(total),
               "X-Corvin-Voice-Index": str(body.index)}
    if name:
        headers["X-Corvin-Voice-File"] = name
    return Response(content=data, media_type=mime, headers=headers)


# ── Voice Summarize ──────────────────────────────────────────────────────────

class SummarizeRequest(BaseModel):
    """Summarize a response for TTS playback."""
    text: str = Field(..., min_length=1, max_length=20000)
    # None → the language of the TEXT (operator pin → detection → the install
    # default), like every other voice surface. It defaulted to "de", so an
    # English text summarised without an explicit lang came back in German
    # (measured on a fresh `en` install, round 2, 2026-10-21).
    lang: str | None = Field(default=None, description="Language: 'de' or 'en'; omitted = the text's own language")
    max_chars: int = Field(default=400, ge=100, le=2000)


class SummarizeResponse(BaseModel):
    """Summarized text for voice output."""
    summary: str
    original_len: int
    summary_len: int


def _summarize_lang(requested: str | None, text: str) -> str:
    """The base prompt summarize.py gets: ``de`` or ``en``. An explicit de/en wins;
    otherwise the text's own language through the shared resolver (operator pin →
    confident de/en detection → the installer's seed → system locale), ``en`` for
    anything that is not German — never a hardcoded German default."""
    from .. import voice_language as _vl  # noqa: PLC0415
    pinned = _vl.normalise(_vl._profile_languages(_profile_module if _PROFILE_OK else None)[0])
    if pinned:
        return _vl.summarizer_pivot(pinned)
    req = (requested or "").strip().lower()
    if req in ("de", "en"):
        return req
    resolved = (_resolve_voice_output_language(text) or "").lower()
    return "de" if resolved.startswith("de") else "en"


@router.post("/voice/summarize", response_model=SummarizeResponse)
def voice_summarize(
    body: SummarizeRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> SummarizeResponse:
    """Summarize response text for voice output (Layer 12 voice summary).

    Takes a full response, generates a TTS-friendly summary using Claude,
    and returns the shortened version so the user can hear the key points
    instead of a full transcript.
    """
    summarize_path = _VOICE_SCRIPTS / "summarize.py"
    if not summarize_path.exists():
        raise HTTPException(
            http_status.HTTP_503_SERVICE_UNAVAILABLE,
            "summarize.py not found"
        )

    # ADR-0150 LIC-VOICESUMM-SPAWN-01: voice summarize spawns a paid Haiku
    # `claude -p` (plus an optional dialectic-judge second spawn = up to 2x).
    # Metered before the subprocess, fail-closed.
    #
    # ADR-0194: moved from the chat_turns_per_day axis to the voice axis. /voice/tts
    # spawns the IDENTICAL summarizer and could not be put on the chat axis (it runs
    # automatically once per turn — charging it there would bill every chat turn
    # twice), so a chat-axis gate here meant the two endpoints had different meters
    # and the cheaper one was simply a way around this one. Same spend, same axis.
    from ._compute_license_gate import enforce_voice_summaries  # noqa: PLC0415
    enforce_voice_summaries(
        rec.tenant_id, rec.sid_fingerprint, audit_action="voice.summarize",
    )

    lang = _summarize_lang(body.lang, body.text)

    try:
        # Call summarize.py with stdin input
        proc = _run_tree_safe(
            [
                sys.executable,
                str(summarize_path),
                "--lang", lang,
                "--max-chars", str(body.max_chars),
            ],
            input=body.text,
            capture_output=True,
            text=True,
            # Pin the codec — see _summarize_for_speech. Same hang, same cause.
            encoding="utf-8", errors="replace",
            timeout=30,
        )

        if proc.returncode != 0:
            console_audit.action_failed(
                tenant_id=rec.tenant_id,
                sid_fingerprint=rec.sid_fingerprint,
                action="voice.summarize",
                target_kind="voice",
                target_id="web",
                reason="summarize-exit-nonzero",
            )
            raise HTTPException(
                http_status.HTTP_502_BAD_GATEWAY,
                f"summarize failed (rc={proc.returncode})"
            )

        summary = proc.stdout.strip()
        if not summary:
            console_audit.action_failed(
                tenant_id=rec.tenant_id,
                sid_fingerprint=rec.sid_fingerprint,
                action="voice.summarize",
                target_kind="voice",
                target_id="web",
                reason="summarize-empty-output",
            )
            fallback = body.text[:body.max_chars].strip()
            return SummarizeResponse(
                summary=fallback,
                original_len=len(body.text),
                summary_len=len(fallback),
            )

        console_audit.action_performed(
            tenant_id=rec.tenant_id,
            sid_fingerprint=rec.sid_fingerprint,
            action="voice.summarize",
            target_kind="voice",
            target_id="web",
        )

        return SummarizeResponse(
            summary=summary,
            original_len=len(body.text),
            summary_len=len(summary),
        )

    except subprocess.TimeoutExpired:
        console_audit.action_failed(
            tenant_id=rec.tenant_id,
            sid_fingerprint=rec.sid_fingerprint,
            action="voice.summarize",
            target_kind="voice",
            target_id="web",
            reason="timeout",
        )
        raise HTTPException(
            http_status.HTTP_504_GATEWAY_TIMEOUT,
            "summarize timeout"
        )

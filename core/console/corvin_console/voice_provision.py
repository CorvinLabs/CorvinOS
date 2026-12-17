"""Runtime provisioning of the offline (Piper) voice for the operator's language.

Before this existed, changing Settings → Voice → Display language downloaded
nothing: the installer fetched ONE model (the install-time locale), and every
other language either spoke through that wrong-language model or fell silent
the moment the network tiers were unreachable — while the status panel said
"ready", because it checked for ANY model on disk.

Three triggers call ``provision()``; all return immediately (the download runs
on a daemon thread in ``corvinOS.shared.voice_models``):
  * ``PUT /profile`` when ``display_language`` changes        (trigger=language_change)
  * ``GET /voice/status`` when the current language has no
    usable model — self-healing, rate-limited                  (trigger=self_heal)
  * ``POST /voice/provision`` — the panel's retry button       (trigger=manual)

Every finished download is audited through the existing, already-allowlisted
``console.action_performed`` / ``console.action_failed`` events
(action=``voice.model_provision``, target_kind=``voice_model``, target_id=<lang>).
The failure reason is a fixed category, never the exception text.
"""
from __future__ import annotations

import logging
import threading
import time

from . import audit as console_audit

_log = logging.getLogger(__name__)

# One failed self-heal attempt per language per this many seconds: a machine
# that is offline must not re-download on every 30 s status poll.
_SELF_HEAL_BACKOFF_S = 600.0
_last_self_heal: dict[str, float] = {}
_lock = threading.Lock()

try:  # the corvinOS package ships in the same install; guard anyway
    from corvinOS.shared import voice_models as _vm
except Exception:  # noqa: BLE001
    _vm = None
    _log.warning("voice_models unavailable — offline voices cannot be provisioned", exc_info=True)


def available() -> bool:
    return _vm is not None


def normalise(lang: str | None) -> str:
    return _vm.normalise_lang(lang) if _vm else (lang or "").split("-")[0].lower()


def status(lang: str | None) -> dict:
    if _vm is None:
        return {"lang": normalise(lang), "state": "unavailable"}
    return _vm.language_status(lang or "en")


def _reason(job: dict) -> str:
    err = (job.get("error") or "").lower()
    if "engine" in err:
        return "engine-install-failed"
    if "incomplete" in err:
        return "incomplete-download"
    if "no offline voice" in err:
        return "no-offline-voice"
    return "download-failed"


def _egress_denied(tenant_id: str) -> str | None:
    """Ask the L35 egress gate whether the model host may be contacted — the
    same gate/semantics as routes/voice.py::_openai_tts_base_url_rejected:
    fail-OPEN when no gate is configured, honour an EXPLICIT denial. The
    download ships no user content (it fetches a public model), so
    CORVIN_TTS_LOCAL_ONLY does not apply; an egress lockdown does."""
    from urllib.parse import urlparse  # noqa: PLC0415
    host = urlparse(_vm.HF_BASE).hostname or ""
    try:
        from egress_gate import load_egress_gate_for_tenant  # type: ignore[import]  # noqa: PLC0415
        gate = load_egress_gate_for_tenant(tenant_id or "_default")
        if gate is None:
            return None
        gate.validate_or_raise(host, engine_id="voice_model_download")
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 — explicit denial
        return host
    return None


def provision(lang: str | None, *, tenant_id: str, sid_fingerprint: str, trigger: str) -> dict:
    """Start (or report) the download of *lang*'s offline voice. Never raises."""
    if _vm is None or not lang:
        return status(lang)
    st = status(lang)
    if st.get("state") in ("ready", "online_only", "queued", "downloading"):
        return st
    blocked = _egress_denied(tenant_id)
    if blocked:
        console_audit.action_denied(
            tenant_id=tenant_id, sid_fingerprint=sid_fingerprint,
            action="voice.model_provision", target_kind="voice_model",
            target_id=st.get("lang", ""), reason="egress-policy")
        return {**st, "state": "failed",
                "error": f"the egress policy does not allow downloads from {blocked}"}

    def _done(job: dict) -> None:
        try:
            if job.get("state") == "ready":
                console_audit.action_performed(
                    tenant_id=tenant_id, sid_fingerprint=sid_fingerprint,
                    action="voice.model_provision", target_kind="voice_model",
                    target_id=job.get("lang", ""), trigger=trigger)
            else:
                console_audit.action_failed(
                    tenant_id=tenant_id, sid_fingerprint=sid_fingerprint,
                    action="voice.model_provision", target_kind="voice_model",
                    target_id=job.get("lang", ""), reason=_reason(job))
        except Exception:  # noqa: BLE001 — audit failure must not kill the worker
            _log.warning("voice model audit failed", exc_info=True)

    try:
        return _vm.request(lang, on_done=_done)
    except Exception:  # noqa: BLE001
        _log.warning("voice model provisioning could not start", exc_info=True)
        return status(lang)


def self_heal(lang: str | None, *, tenant_id: str) -> dict:
    """Provision *lang* if it has no usable model — at most once per backoff."""
    st = status(lang)
    if st.get("state") not in ("missing", "failed", "engine_missing"):
        return st
    key = st.get("lang", "")
    now = time.monotonic()
    with _lock:
        if now - _last_self_heal.get(key, -_SELF_HEAL_BACKOFF_S) < _SELF_HEAL_BACKOFF_S:
            return st
        _last_self_heal[key] = now
    return provision(lang, tenant_id=tenant_id, sid_fingerprint="system", trigger="self_heal")


# ── Speech input (whisper) ──────────────────────────────────────────────────
# The installer fetches the whisper model once. When that download broke off (or the
# machine was offline) speech input stayed "not ready" until someone re-ran the
# installer. The status check now fetches it itself, like the offline voice.
_STT_MIN_BYTES = 30 * 1024 * 1024      # the smallest tier is ~57 MB; an error page is kilobytes
_STT_RETRY_S = 60.0                    # a broken-off download is tried again soon: the setup check is waiting
_stt_job: dict = {"thread": None, "last": None}


def _fetch_whisper(model: str, models_dir) -> None:
    """Download into a private file, then move: a half-written file never counts as a model.

    urllib, not pywhispercpp's ``requests`` downloader: it trusts the operating system's
    certificates (a company TLS proxy breaks the other one) and it lets an HTTP error
    or a short body be told apart from a model."""
    import os  # noqa: PLC0415
    import shutil  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415
    from urllib.request import urlopen  # noqa: PLC0415

    from pywhispercpp.utils import _get_model_url  # noqa: PLC0415

    models_dir = Path(models_dir)
    models_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".fetch-", dir=models_dir)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out, urlopen(_get_model_url(model), timeout=60) as resp:  # noqa: S310 - fixed https URL
            expected = int(resp.headers.get("content-length") or 0)
            shutil.copyfileobj(resp, out, 1024 * 1024)
        size = tmp.stat().st_size
        if size < _STT_MIN_BYTES or (expected and size != expected):
            raise OSError("incomplete download")
        os.replace(tmp, models_dir / f"ggml-{model}.bin")
    finally:
        tmp.unlink(missing_ok=True)


def self_heal_stt(*, tenant_id: str) -> str:
    """Fetch the whisper model when the engine is installed but no model is on disk.
    Returns "downloading", "ready", or "" (nothing to do / not possible). Never raises."""
    try:
        from stt.local_whisper import (  # type: ignore[import]  # noqa: PLC0415
            _default_local_model, _models_dir, _usable_present_model)
        if _usable_present_model():
            return "ready"
        with _lock:
            thread = _stt_job["thread"]
            if thread is not None and thread.is_alive():
                return "downloading"
            now = time.monotonic()
            if _stt_job["last"] is not None and now - _stt_job["last"] < _STT_RETRY_S:
                return ""
            if _vm is None or _egress_denied(tenant_id):
                return ""
            model, models_dir = _default_local_model(), _models_dir()
            _stt_job["last"] = now

            def _work() -> None:
                ok = False
                try:
                    _fetch_whisper(model, models_dir)
                    ok = True
                except Exception as e:  # noqa: BLE001
                    _log.warning("speech input model download failed: %s", type(e).__name__)
                try:
                    kw = dict(tenant_id=tenant_id, sid_fingerprint="system", action="voice.model_provision",
                              target_kind="voice_model", target_id=f"whisper-{model}")
                    if ok:
                        console_audit.action_performed(**kw, trigger="self_heal")
                    else:
                        console_audit.action_failed(**kw, reason="download-failed")
                except Exception:  # noqa: BLE001
                    _log.warning("voice model audit failed", exc_info=True)

            _stt_job["thread"] = threading.Thread(target=_work, name="stt-model", daemon=True)
            _stt_job["thread"].start()
            return "downloading"
    except Exception:  # noqa: BLE001 — a status poll must never fail on this
        _log.warning("speech input model check failed", exc_info=True)
        return ""

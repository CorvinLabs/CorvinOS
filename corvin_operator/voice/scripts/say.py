#!/usr/bin/env python3
"""TTS helper — text → audio file (OGG-Opus, MP3, or WAV).

Provider chain (first available wins, unless pinned):
  1. OpenAI TTS-1  — best quality; needs OPENAI_API_KEY; cloud (US).
  2. edge-tts      — Microsoft Edge TTS; no key; internet (HTTPS/EU-MS).
                     pip install edge-tts
  3. Piper         — fully local, no internet, no key; GDPR/air-gap safe.
                     pip install piper-tts  OR install piper binary.
                     Models: ~/.config/corvin-voice/piper-models/
  4. silent skip   — exit 0 + empty stdout; caller falls through to text-only.

Pin a provider via CORVIN_TTS_PROVIDER=openai|edge|piper (operator env)
or via the tts_provider field in the user profile (console settings).

The whole chain runs under a wall-clock deadline that SCALES WITH THE TEXT
(``total_budget_for()``; absolute pin via CORVIN_TTS_TOTAL_BUDGET_S), kept
strictly below the console's outer subprocess budget (routes/voice.py::
_tts_timeout_for, computed from the same length): each provider attempt is
clamped to the remaining budget, and a provider with too little budget left is
skipped with a stderr note. It used to be a flat 22s under a flat outer 25s,
which silently made every long summary unsynthesizable — see
_PROVIDER_TIMEOUT_PER_1K_S for the measurements.

Set CORVIN_SAY_NO_FALLBACK=1 to make a PINNED provider hard-fail (no
auto-chain fallback) when it can't produce audio — a strict/isolation mode
used by tests to prove a specific tier actually works instead of being masked
by a later tier (VOICE-1). Default (unset) keeps the fall-through behaviour.

Usage:
    say.py <out_path> <text> [<lang> [<voice> [<provider>]]]

    lang      — BCP-47 code (e.g. "de", "en", "zh", "ja").  Default: "de".
    voice     — explicit OpenAI voice name; ignored by edge/piper.
    provider  — pin to one of: openai, edge, piper, auto. Default: auto.

Exit codes:
    0  + path on stdout  → success, audio written to <out_path>
    0  + empty stdout    → silently disabled / all providers failed.
    2                    → usage error (bad argv).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

# The language -> voice table (tts_voice_table.py, next to this file). This script
# is run directly (its dir is sys.path[0]) and also loaded by path from tests and
# the console, where it may not be.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import tts_voice_table as _voice_table  # noqa: E402


def _use_os_trust_store() -> None:
    """Make the network TTS providers (OpenAI, edge-tts) verify TLS against the
    OPERATING-SYSTEM trust store instead of certifi's bundled CA list.

    On a corporate/managed machine an outbound-TLS-inspecting proxy re-signs
    every HTTPS connection with an internal root CA that lives in the OS trust
    store but is ABSENT from certifi's `cacert.pem`. edge-tts (aiohttp) and the
    OpenAI client then fail their handshake to `speech.platform.bing.com` /
    `api.openai.com` with `CERTIFICATE_VERIFY_FAILED: unable to get local issuer
    certificate` — swallowed content-free by `_try_edge` as
    `edge-tts failed: ClientConnectorCertificateError`, so the console just
    returns a silent 204 and no voice summary is ever spoken (2026-09-15 live
    finding on [CORPORATE-PROXY]). `truststore` reads the OS store (which HAS the
    corporate root), so verification still happens — it is NOT disabled — it is
    merely anchored where the corporate CA actually is. Piper is local and
    unaffected.

    `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` are NOT an alternative here: edge-tts
    builds its context as `ssl.create_default_context(cafile=certifi.where())`
    (`edge_tts/communicate.py`), and an explicit `cafile=` overrides those env
    vars. Injection is the only lever that reaches it without patching the dep.

    The console process does its own injection in
    `core/console/corvin_console/standalone.py::_use_os_trust_store`, which does
    NOT cover this file: say.py runs as a separate SUBPROCESS, so it must anchor
    its own trust. "Console fine, TTS silent" is the expected shape of that gap.

    Guarded: a missing `truststore` (older/vendored env) or any injection error
    leaves the default certifi behaviour exactly as before — this only ever ADDS
    a working trust path, never removes verification.
    """
    try:
        import truststore  # type: ignore[import-not-found]
        truststore.inject_into_ssl()
    except Exception:  # noqa: BLE001 — never let trust-store setup break TTS boot
        pass


# Anchor TLS trust to the OS store before any provider opens a socket (edge-tts
# creates its aiohttp SSL context lazily at synth time, so injecting at import
# is early enough). See _use_os_trust_store for why this is load-bearing behind
# a TLS-inspecting corporate proxy. Guard: tests/test_voice_tls_trust_store.py.
_use_os_trust_store()

# V2-RESIDUAL (2026-07-20): anchor the total-deadline clock at MODULE IMPORT,
# not in main(). On a slow (e.g. cold Windows) interpreter start, the seconds
# spent booting + importing say.py's own deps count against the console's outer
# 25s subprocess budget but NOT against a deadline captured later in main() — so
# the internal 22s deadline could expire only AFTER the console's SIGKILL,
# orphaning the Piper grandchild. Capturing here (as early as this module runs)
# folds say.py's import cost into the budget, guaranteeing self-termination
# before the outer kill. Only the fixed interpreter-boot slice stays uncounted.
_PROCESS_START_MONOTONIC = time.monotonic()


def _resolve_voice_config_dir() -> Path:
    """SSOT for the corvin-voice config dir — byte-identical to
    forge.paths.voice_config_dir(): VOICE_CONFIG_DIR → XDG_CONFIG_HOME → ~/.config,
    uniform on every platform. Guard: tests/test_voice_config_ssot.py.
    """
    override = os.environ.get("VOICE_CONFIG_DIR", "").strip()
    if override:
        return Path(os.path.expanduser(os.path.expandvars(override)))
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else (Path.home() / ".config")
    return base / "corvin-voice"


VOICE_CONFIG_DIR = _resolve_voice_config_dir()

# Per-provider wall-clock cap, for a SHORT text. Network providers (OpenAI,
# edge-tts) can otherwise block indefinitely — e.g. edge-tts hanging on its
# Microsoft websocket on a fresh/headless install — which used to stall the whole
# TTS call until the caller's outer timeout fired. Keeping each provider short
# lets the auto-chain fail fast to the next provider (or to silent text-only)
# within budget.
_PROVIDER_TIMEOUT_S = float(os.environ.get("CORVIN_TTS_PROVIDER_TIMEOUT_S", "10"))

# …PLUS this much per 1000 characters. Synthesis is not a constant-cost call:
# the provider streams audio proportional to the text, so ONE flat cap cannot fit
# both a 20-char greeting and a 1000-char summary. Measured on a corporate,
# TLS-intercepting link (2026-09-20), whole say.py process, edge-tts tier, German:
#
#      150 chars … 3.1 s / 4.1 s        900 chars …  6.4 s /  6.5 s
#      400 chars … 3.9 s / 4.6 s       1800 chars …  3.5 s / 14.8 s
#
# Two facts come out of that table. Latency GROWS with length (~6.5 s per 1000
# chars at the worst end), and it VARIES ~4x for byte-identical input. The old
# flat 10 s therefore comfortably passed a short greeting and failed a real
# ~1000-char voice summary INTERMITTENTLY — which is precisely what "TTS im Chat
# geht nicht" still was after the 2026-09-20 cp1252 hang was fixed: /voice/tts
# answered its designed silent 204 carrying "edge-tts failed: TimeoutError" for
# roughly half the turns, and with no OpenAI key and no Piper model downloaded
# there was no tier left to catch it. 14 s/1000 is ~2x the measured worst slope,
# i.e. headroom for the variance rather than a fit to the mean.
_PROVIDER_TIMEOUT_PER_1K_S = float(
    os.environ.get("CORVIN_TTS_PROVIDER_TIMEOUT_PER_1K_S", "14"))

# Piper binary gets a longer per-attempt cap than the network providers — a
# local first-run synth loads the model from disk (VOICE-10 chose 20s).
_PIPER_TIMEOUT_S = 20.0

# Total wall-clock budget for the WHOLE provider chain. Per-provider caps
# alone don't protect the caller: they SUM to more than any one of them while the
# console applies an outer subprocess budget (routes/voice.py::_TTS_TIMEOUT_S).
# When the sum overran, the console SIGKILLed say.py mid-Piper — orphaning the
# Piper grandchild and leaving the sibling corvin_tts_*.wav behind. say.py
# enforces its OWN deadline, strictly below the console's, so it always finishes
# (or degrades to the documented silent skip) before the caller kills it.
#
# Scales with the text for the same reason the per-provider cap does: room for a
# failed network attempt, then a second one, plus Piper's local synth.
_TOTAL_BUDGET_S = float(os.environ.get("CORVIN_TTS_TOTAL_BUDGET_S", "0") or 0) or None
_DEADLINE_MARGIN_S = 1.0  # reserved for our own teardown before the deadline
_MIN_ATTEMPT_S = 1.0      # don't even start a provider with less than this

# Seconds of the chain budget held back for the LOCAL Piper tier whenever it is
# still ahead in the chain and has a model for the language. Without it, two
# network tiers that hang (offline laptop with a stale DNS cache, a proxy that
# blackholes instead of refusing — routine on Citrix/corporate desktops) spend
# the whole budget and Piper is skipped with "<1 s left": the one tier that
# needs no network never got to speak. Network tiers are clamped instead.
_PIPER_RESERVE_S = float(os.environ.get("CORVIN_TTS_PIPER_RESERVE_S", "8"))


def network_budget(remaining_s: "float | None", total_budget_s: float,
                   piper_pending: bool) -> "float | None":
    """Remaining seconds a NETWORK tier may use: the chain's remaining budget
    minus Piper's reserve while Piper is still to come. Capped at a third of
    the total so a tiny operator-pinned budget is not handed entirely to Piper."""
    if remaining_s is None or not piper_pending:
        return remaining_s
    return remaining_s - min(_PIPER_RESERVE_S, total_budget_s / 3.0)


def provider_timeout_for(text: str) -> float:
    """Per-attempt cap for a network provider synthesizing *text*.

    ``CORVIN_TTS_PROVIDER_TIMEOUT_S`` remains the BASE, not the whole value, so
    an operator who raised it still gets the length term on top.
    """
    return _PROVIDER_TIMEOUT_S + _PROVIDER_TIMEOUT_PER_1K_S * (len(text) / 1000.0)


def total_budget_for(text: str) -> float:
    """Whole-chain deadline for *text*: two network attempts plus teardown.

    ``CORVIN_TTS_TOTAL_BUDGET_S``, when set, is an absolute pin and wins — that
    is the operator escape hatch, and the console honours the same shape.

    SSOT: ``routes/voice.py::_tts_timeout_for`` must stay strictly ABOVE this for
    every length, or the console SIGKILLs a synthesis say.py still believes it
    has budget for. Guard: ``tests/test_voice_tts_budget.py``.
    """
    if _TOTAL_BUDGET_S is not None:
        return _TOTAL_BUDGET_S
    return 2.0 * provider_timeout_for(text) + 2.0


def _clamped_timeout(provider_timeout_s: float,
                     remaining_s: "float | None") -> "float | None":
    """Effective timeout for the next provider attempt under the total budget.

    ``remaining_s=None`` means "no deadline" — the provider timeout passes
    through unchanged. Returns ``None`` when the remaining budget (minus the
    safety margin) is too small to plausibly complete an attempt: the caller
    must SKIP the provider (with a stderr note for the failure-reason
    surface) instead of starting work the console's outer timeout would
    SIGKILL mid-flight.
    """
    if remaining_s is None:
        return provider_timeout_s
    usable = remaining_s - _DEADLINE_MARGIN_S
    if usable < _MIN_ATTEMPT_S:
        return None
    return min(provider_timeout_s, usable)


# ── OpenAI helpers ────────────────────────────────────────────────────

def _clean_env_value(v: str) -> str:
    """Normalise a dotenv value: strip a trailing ` # comment`, then
    surrounding whitespace and matching quotes.

    MUST stay byte-identical to provider_keys._clean_env_value — this used to
    be a from-scratch reimplementation that stripped ALL leading/trailing
    quote characters (`str.strip(chars)` semantics) instead of a single
    matched leading+trailing pair, so e.g. a value ending in one stray
    apostrophe (`sk-test'`) was cleaned differently by the two "must match"
    implementations. Mirrored verbatim now; see the parity guard in
    tests/test_secrets_ssot.py.
    """
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    v = v.split(" #", 1)[0].split("\t#", 1)[0].strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


# WA-22: single canonical source of truth (operator/bridges/shared/secrets.py)
# — service.env is the ONE config file consulted; the second, independently
# maintained ~/.config/corvin-voice/.env is retired (nothing writes to it
# post-consolidation, and it drifted from service.env on every install this
# was audited on). This function stays a private, import-independent copy
# (say.py must keep working when invoked standalone with no PYTHONPATH set
# up) but MUST stay byte-identical to secrets.resolve_key("tts_openai_api_key")
# — see the parity guard in tests/test_secrets_ssot.py.
_CANDIDATES = ("CORVIN_TTS_OPENAI_KEY", "OPENAI_API_KEY", "OPENAI_APIKEY")


def _load_key_from_env_files() -> str | None:
    f = VOICE_CONFIG_DIR / "service.env"
    if not f.exists():
        return None
    found: dict[str, str] = {}
    try:
        for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            # Handle shell-style `export KEY=value` lines (bridge.sh /
            # voice_lib.sh write these); without stripping the prefix the key
            # became "export OPENAI_API_KEY" and never matched, so a shell
            # service.env silently yielded no TTS key (path-audit 2026-07-06).
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            k, _, v = line.partition("=")
            k = k.strip()
            if k in _CANDIDATES:
                cleaned = _clean_env_value(v)
                if cleaned and k not in found:
                    found[k] = cleaned
    except OSError:
        return None
    for k in _CANDIDATES:
        if found.get(k):
            return found[k]
    return None


def _resolve_key() -> str | None:
    # Every candidate checked against env first (dedicated, then general,
    # then legacy alias) before any is checked against the file — an
    # explicit env-var override always beats anything in service.env.
    for k in _CANDIDATES:
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    return _load_key_from_env_files()


def _openai_voice_for(lang: str, voice: str | None = None) -> str:
    """Map BCP-47 lang to an OpenAI voice, or use an explicit override.

    The default comes from tts_voice_table.py (female presets: nova for German,
    shimmer otherwise — unchanged since 2026-07). The user can still override it
    via tts_voice in the console settings (passed as *voice*)."""
    if voice:
        return voice
    return _voice_table.openai_voice(lang)


# What the tier that spoke used (voice, model), reported on stderr by main() so
# the caller can show it (routes/voice.py reads the markers). Content-free.
_CHOSEN: dict[str, str] = {}


# The OpenAI tier set itself aside this call for a native edge voice (see _try_openai, allow_accent): main() tries it again as a LATER fallback
# when nothing native spoke.
_OPENAI_ACCENT_DEFERRED = {"hit": False}
# Whether the OpenAI tier may use a model that speaks the language with an accent in THIS pass of the chain. main() sets it per pass (False for
# the first, True for the late one); a direct caller never sets it, and the default is the old behaviour. Module state rather than a new call
# argument, so a caller that replaces `_try_openai` with the old five-argument shape keeps working.
_CHAIN_ALLOW_ACCENT = {"on": True}

# A key whose project cannot use a model answers HTTP 400/404 for it every time; remembering that for a while saves the failed round-trip on every
# summary. Per model, one hour, next to the other voice state (never a pin: it expires, and a different key is tried again).
_MODEL_DENIED_TTL_S = 3600.0


def _model_denied_marker(model: str) -> Path:
    safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in (model or ""))[:60] or "model"
    return VOICE_CONFIG_DIR / f".openai-model-denied-{safe}"


def _model_denied_recently(model: str) -> bool:
    try:
        m = _model_denied_marker(model)
        return m.exists() and time.time() - m.stat().st_mtime < _MODEL_DENIED_TTL_S
    except OSError:
        return False


def _mark_model_denied(model: str) -> None:
    try:
        m = _model_denied_marker(model)
        m.parent.mkdir(parents=True, exist_ok=True)
        m.touch()
    except OSError:
        pass


def _try_openai(out_path: Path, text: str, lang: str, voice: str | None,
                timeout_s: "float | None" = None, allow_accent: "bool | None" = None) -> bool:
    """Attempt OpenAI TTS. Returns True on success, False on any failure.

    ``allow_accent=False`` (None: whatever main() set for this pass, True for a direct caller): a model that would speak *lang* with an English accent
    (``tts-1`` for a non-English language, tts_voice_table.defers_to_native) is not used while a native edge voice exists -
    the tier steps aside and main() tries it again after edge, before any voice of another language. A model the operator
    pinned is never set aside, and a direct caller keeps the old behaviour (``allow_accent`` defaults to True)."""
    if timeout_s is None:
        # Length-scaled, not flat: see _PROVIDER_TIMEOUT_PER_1K_S. A direct
        # caller (test, voice-doctor) must get the same budget main() computes,
        # or it measures a tier that behaves differently in production.
        timeout_s = provider_timeout_for(text)

    # The parent already tried this endpoint on this very call and was refused
    # definitively (401/403/404 — the twin of routes/voice.py's verdict, injected
    # by _say_env). Repeating it would pay a second blocked round-trip and delay
    # the tier that can actually speak, for an outcome that is already known.
    # This is a PER-CALL hint, never a pin: the parent's observation expires, so
    # a granted egress exception or an approved endpoint is picked up on the next
    # call with no restart. Skipping is only ever a fallback decision — a
    # PINNED provider must still fail loudly (see _CANDIDATES/CORVIN_SAY_NO_FALLBACK
    # in main()), which is why this returns False rather than raising.
    if allow_accent is None:
        allow_accent = _CHAIN_ALLOW_ACCENT["on"]
    if (os.environ.get("CORVIN_TTS_OPENAI_UNREACHABLE") or "").strip() == "1":
        sys.stderr.write(
            "say.py: skipping OpenAI TTS — caller reports the endpoint is "
            "unreachable (refused this call; not retried in this subprocess)\n")
        return False

    key = _resolve_key()
    if not key:
        sys.stderr.write("say.py: no OPENAI_API_KEY — skipping OpenAI TTS\n")
        return False
    try:
        from openai import OpenAI, RateLimitError  # type: ignore[import-not-found]
    except ImportError:
        sys.stderr.write("say.py: openai package not installed — skipping\n")
        return False

    # Endpoint override — the twin of routes/voice.py::_openai_tts_endpoint,
    # which is also what INJECTS these three vars into this process's env
    # (_say_env). Without it this tier would keep aiming at api.openai.com
    # while the console's in-process tier aims at the operator's approved
    # endpoint: the subprocess fallback would silently contradict the branch it
    # is supposed to back up. Empty base_url → the SDK default, unchanged.
    base_url = (os.environ.get("CORVIN_TTS_OPENAI_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL") or "").strip()
    api_version = (os.environ.get("CORVIN_TTS_OPENAI_API_VERSION")
                   or "2024-05-01-preview").strip()
    # Models in preference order (tts_voice_table.openai_models): the operator's
    # CORVIN_TTS_OPENAI_MODEL alone; tts-1 alone on an operator-chosen endpoint;
    # else gpt-4o-mini-tts (takes an accent/language `instructions` hint) then
    # tts-1 for a key whose project cannot use the newer model (HTTP 400/404).
    models = list(_voice_table.openai_models(
        os.environ.get("CORVIN_TTS_OPENAI_MODEL") or "",
        os.environ.get("CORVIN_TTS_OPENAI_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or ""))
    model = models[0]
    pinned_model = bool((os.environ.get("CORVIN_TTS_OPENAI_MODEL") or "").strip())
    while len(models) > 1 and model != models[-1] and _model_denied_recently(model):
        model = models[models.index(model) + 1]            # a model this key was refused a moment ago: not asked again
    # https-only, loopback excepted — a base URL is where the API KEY is sent.
    # The console validates this too (and additionally asks the L35 egress
    # gate, which this standalone script has no access to), but say.py is also
    # run directly by voice-doctor and by hand, so it cannot rely on that.
    if base_url:
        from urllib.parse import urlparse
        _p = urlparse(base_url)
        if _p.scheme != "https" and (_p.hostname or "") not in (
                "127.0.0.1", "::1", "localhost"):
            sys.stderr.write(
                f"say.py: refusing OpenAI base URL with scheme "
                f"'{_p.scheme or 'none'}' — https required (the API key would "
                "travel in clear text)\n")
            return False

    # Retry with exponential backoff on RateLimitError (429)
    max_retries = 2
    for attempt in range(max_retries + len(models)):
        if not allow_accent and _voice_table.defers_to_native(model, lang, pinned=pinned_model):
            sys.stderr.write(
                f"say.py: OpenAI TTS deferred - model {model} would speak '{lang}' with an accent; a native voice goes first\n")
            _OPENAI_ACCENT_DEFERRED["hit"] = True
            return False
        try:
            # max_retries=0: disable SDK retries to protect the outer 25s route
            # budget (VOICE-10). We handle RateLimitError with manual backoff.
            if base_url and ".openai.azure.com" in base_url.lower():
                # Azure authenticates with an api-key header, needs an
                # api-version, and addresses the model by DEPLOYMENT name — a
                # plain OpenAI client on the same URL 401s every request.
                from openai import AzureOpenAI  # type: ignore[import-not-found]
                client = AzureOpenAI(
                    api_key=key, azure_endpoint=base_url,
                    api_version=api_version,
                    timeout=timeout_s, max_retries=0,
                )
            else:
                client = OpenAI(api_key=key, timeout=timeout_s, max_retries=0,
                                **({"base_url": base_url} if base_url else {}))
            _voice_name = _openai_voice_for(lang, voice)
            _extra = ({"instructions": _voice_table.openai_instructions(lang)}
                      if _voice_table.supports_instructions(model) else {})
            resp = client.audio.speech.create(
                model=model,
                voice=_voice_name,
                input=text,
                response_format="opus",
                **_extra,
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(resp.read())
            _CHOSEN.update({"voice": _voice_name, "model": model})
            return True
        except RateLimitError as e:
            if attempt < max_retries:
                # Exponential backoff: 1s, 2s, 4s
                # VOICE-10: must stay under 22s total budget; 1+2+4 = 7s max
                wait_time = 2 ** attempt
                import time
                time.sleep(wait_time)
                continue
            # All retries exhausted
            sys.stderr.write(
                f"say.py: OpenAI TTS failed after {max_retries + 1} attempts: "
                f"RateLimitError status=429\n"
            )
            return False
        except Exception as e:  # noqa: BLE001
            # This MODEL is not available to the key (400/404) and another one
            # is left: same language, same voice, next model — not a failure yet.
            if (getattr(e, "status_code", None) in _voice_table.OPENAI_MODEL_RETRY_STATUSES
                    and model != models[-1]):
                sys.stderr.write(
                    f"say.py: OpenAI TTS model {model} unavailable "
                    f"(status={getattr(e, 'status_code', '')}) — trying {models[models.index(model) + 1]}\n")
                _mark_model_denied(model)
                model = models[models.index(model) + 1]
                continue
            # CONTENT-FREE: SDK exception str()s can embed the request payload —
            # i.e. the text being spoken. Type + HTTP status only (2026-07-17).
            # The endpoint belongs in the diagnosis: the same
            # PermissionDeniedError means "bad key" against OpenAI and "your
            # proxy blocks this category" against a corporate egress path. A
            # hostname is neither PII nor a secret; the key and str(e) stay out.
            from urllib.parse import urlparse
            _host = (urlparse(base_url).hostname if base_url else None) \
                or "api.openai.com"
            sys.stderr.write(
                f"say.py: OpenAI TTS failed: {type(e).__name__} "
                f"status={getattr(e, 'status_code', '')} "
                f"endpoint={_host} model={model}\n"
            )
            return False


# ── edge-tts helpers ──────────────────────────────────────────────────

# BCP-47 → Microsoft Edge neural voice: tts_voice_table.py (edge_voice). Every
# voice there was synthesised against the live service on 2026-12-16; the old
# pl-PL-AgnieszkaNeural no longer exists (NoAudioReceived) and is now ZofiaNeural.
# Operators can override per language via CORVIN_EDGE_VOICE_<LANG>.


def _edge_voice_for(lang: str) -> "str | None":
    """Return the edge-tts neural voice for a BCP-47 code, or None.

    Checks CORVIN_EDGE_VOICE_<LANG> env override first (e.g.
    CORVIN_EDGE_VOICE_DE=de-DE-ConradNeural for a male German voice).

    None when edge has no voice for the language. It used to answer
    en-US-AriaNeural then, i.e. read e.g. Swahili text with an English voice
    before Piper or the last resort had a chance; now the edge tier is skipped
    and the chain moves on IN THE SAME LANGUAGE.
    """
    lc = lang.lower()
    env_key = f"CORVIN_EDGE_VOICE_{lc.upper().replace('-', '_')}"
    env_val = os.environ.get(env_key)
    if env_val and env_val.strip():
        return env_val.strip()
    return _voice_table.edge_voice(lc)


# Microsoft's speech host resets a share of the TLS handshakes within 0.1 s while the next connect works
# (measured 2026-12-19 on Windows: 4 of 15 calls, ConnectionResetError). One attempt per call made every fourth
# summary fall to another voice, and a CorvinTV job with no offline voice fail altogether.
_EDGE_CONNECT_ATTEMPTS = 5
_EDGE_RETRY_PAUSE_S = 0.15


def _edge_connection_dropped(e: BaseException) -> bool:
    """True for a connection that broke and is worth another try. Not for an unknown host (offline), a refused
    certificate, an HTTP answer or a timeout: those say the same thing again and only cost the next tier time."""
    import ssl  # noqa: PLC0415
    if isinstance(e, (asyncio.TimeoutError, ssl.SSLCertVerificationError)):
        return False
    try:
        import aiohttp  # noqa: PLC0415
    except ImportError:
        return isinstance(e, ConnectionError)
    if isinstance(e, (aiohttp.ClientConnectorCertificateError,
                      getattr(aiohttp, "ClientConnectorDNSError", aiohttp.ClientConnectorCertificateError))):
        return False
    return isinstance(e, (aiohttp.ClientConnectionError, ConnectionError))


def _try_edge(out_path: Path, text: str, lang: str,
              timeout_s: "float | None" = None) -> bool:
    """Attempt edge-tts (HTTPS, no API key). Returns True on success."""
    if timeout_s is None:
        # Length-scaled — see the twin note in _try_openai.
        timeout_s = provider_timeout_for(text)
    try:
        import edge_tts  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        sys.stderr.write("say.py: edge-tts not installed (pip install edge-tts) — no TTS fallback\n")
        return False

    voice = _edge_voice_for(lang)
    if not voice:
        sys.stderr.write(f"say.py: edge-tts has no voice for '{lang}' — skipping (same language next)\n")
        return False

    give_up_at = time.monotonic() + timeout_s

    async def _run() -> None:
        # All attempts share the ONE budget of this tier: a retry never makes the chain longer.
        for attempt in range(1, _EDGE_CONNECT_ATTEMPTS + 1):
            left = give_up_at - time.monotonic()
            if left <= 0:
                raise asyncio.TimeoutError
            try:
                # a Communicate object streams once, so every attempt needs its own.
                # edge-tts writes MP3; the caller detects format via magic bytes.
                # Bounded so a hung Microsoft websocket can't block the whole TTS call.
                await asyncio.wait_for(
                    edge_tts.Communicate(text, voice).save(str(out_path)), timeout=left,
                )
                return
            except Exception as e:  # noqa: BLE001
                pause = _EDGE_RETRY_PAUSE_S * attempt
                if (attempt == _EDGE_CONNECT_ATTEMPTS or not _edge_connection_dropped(e)
                        or give_up_at - time.monotonic() <= pause + _MIN_ATTEMPT_S):
                    raise
                await asyncio.sleep(pause)

    try:
        asyncio.run(_run())
        size = out_path.stat().st_size if out_path.exists() else 0
        if size == 0:
            sys.stderr.write("say.py: edge-tts produced empty output\n")
            return False
        _CHOSEN.update({"voice": voice, "model": ""})
        return True
    except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001
        # CONTENT-FREE: type name only — the websocket error can quote the
        # SSML request, which carries the spoken text (2026-07-17).
        sys.stderr.write(f"say.py: edge-tts failed: {type(e).__name__}\n")
        # Communicate.save() streams the MP3 incrementally, so a failure after
        # the stream started (a dropped connection, the per-call timeout) can
        # leave a non-empty but truncated file at out_path — same class of bug
        # the Piper tier above already guards against ("Drop the stray partial
        # WAV and fall through"). Without this, a caller that checks only
        # out_path's existence/size (not say.py's documented stdout contract)
        # could archive and serve the truncated clip as a successful synthesis.
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False


# ── Piper helpers ─────────────────────────────────────────────────────

# BCP-47 prefix → Piper model stem. This is the fallback table used only for
# manual/pre-ADR-0185 setups (config.json + env override are consulted first in
# _piper_model_for); a model file is expected at PIPER_MODEL_DIR/<stem>.onnx
# (+ <stem>.onnx.json).
#
# SSOT INVARIANT (VOICE-6): these stems must stay byte-identical to the names
# corvin-install actually downloads — the last path segment of each entry in
# installer/steps/piper.py::_MODELS. They previously disagreed for 8/12
# languages (de: thorsten vs kerstin; en: amy vs lessac; es/fr/it/nl/pl/zh),
# so corvin-install reported a successful download that say.py's fallback could
# then never find. The SSOT is now corvinOS/shared/voice_models.py::PIPER_VOICES;
# this table must hold the last path segment of every entry there.
# Guard: test_say.sh + tests/test_installer_piper.py.
_PIPER_MODELS: dict[str, str] = {
    "de":  "de_DE-kerstin-low",
    "en":  "en_US-lessac-medium",
    "es":  "es_ES-sharvard-medium",
    "fr":  "fr_FR-siwis-medium",
    "it":  "it_IT-paola-medium",
    "nl":  "nl_NL-mls-medium",
    "pl":  "pl_PL-gosia-medium",
    "pt":  "pt_BR-faber-medium",
    "ru":  "ru_RU-irina-medium",
    "tr":  "tr_TR-dfki-medium",
    "uk":  "uk_UA-lada-x_low",
    "zh":  "zh_CN-huayan-x_low",
    "sv":  "sv_SE-nst-medium",
    "da":  "da_DK-talesyntese-medium",
    "no":  "no_NO-talesyntese-medium",
    "cs":  "cs_CZ-jirka-medium",
    "fi":  "fi_FI-harri-medium",
    "el":  "el_GR-rapunzelina-low",
    "ar":  "ar_JO-kareem-medium",
}

_PIPER_MODEL_DIR = Path(
    os.environ.get("CORVIN_PIPER_MODEL_DIR")
    or (VOICE_CONFIG_DIR / "piper-models")
)


def _piper_model_from_config(lang: str) -> Path | None:
    """Read piper_model_<lang> from config.json — the SSOT `corvin-install`
    (installer/steps/piper.py) actually writes to (ADR-0185 fix).

    Without this, say.py fell back to its own hardcoded ``_PIPER_MODELS``
    stem table below, which used DIFFERENT model names than the installer
    downloads for 8 of 12 languages (including de/en) — corvin-install would
    report a successful download that say.py could then never find at
    runtime. Mirrors the already-correct lookup in
    ``adapter.py::_try_piper_tts``.
    """
    try:
        cfg = json.loads((VOICE_CONFIG_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    lc = lang.lower()
    # Language-exact lookups only ("de-de" also tries its "de" primary tag —
    # the installer writes primary-tag keys). NO any-model/lang_default
    # fallback here: returning the German model for an English request spoke
    # English text through Kerstin and, worse, shadowed a correct
    # English model sitting in the stem-table tier below (review finding).
    # Cross-language fallback is a deliberate last resort in _piper_model_for.
    path_str = (
        cfg.get(f"piper_model_{lc}")
        or cfg.get(f"piper_model_{lc.split('-')[0]}")
    )
    if not path_str:
        return None
    p = Path(path_str)
    return p if p.exists() else None


def _piper_model_for(lang: str) -> Path | None:
    """Return the .onnx model path for a BCP-47 code, or None if not found.

    Resolution order: explicit env override, then config.json (what
    corvin-install actually wrote), then the legacy hardcoded stem table
    below (manual/pre-ADR-0185 setups that placed a model file by hand).
    """
    lc = lang.lower()
    env_key = f"CORVIN_PIPER_MODEL_{lc.upper().replace('-', '_')}"
    env_path = os.environ.get(env_key)
    if env_path:
        p = Path(env_path)
        return p if p.exists() else None

    from_config = _piper_model_from_config(lc)
    if from_config is not None:
        return from_config

    stem = (
        _PIPER_MODELS.get(lc)
        or _PIPER_MODELS.get(lc.split("-")[0])
    )
    if stem:
        model = _PIPER_MODEL_DIR / f"{stem}.onnx"
        if model.exists():
            return model

    # No model for THIS language: none. Another language's model must never read the
    # text (a German answer in an English accent is worse than silence). Fetch the
    # right one in the background so the next synthesis has it.
    sys.stderr.write(f"say.py: no Piper model for '{lang}' — not reading it with another language's voice\n")
    _request_missing_piper_model(lang)
    return None


# Re-request a missing model at most this often (the download itself is one
# detached process; voice_models serialises concurrent requests per language).
_MISSING_MODEL_REQUEST_INTERVAL_S = 600.0


def _request_missing_piper_model(lang: str) -> str:
    """Fetch the offline voice for *lang* in a DETACHED process the first time
    the wrong-language last resort is taken for it, at most once per
    ``_MISSING_MODEL_REQUEST_INTERVAL_S`` (marker file next to the models).

    The installer only fetches the install-time language and the console only
    provisions on a Settings change. With the installer's seed being a default
    rather than a pin (2026-10-21) a German chat on an ``en`` install is normal —
    and when edge-tts is unreachable its recap was spoken by the English Piper
    voice, every time, with nothing ever fetching the German one (measured on a
    fresh system, round 2). Returns ``started`` | ``recent`` | ``unknown_lang`` |
    ``unavailable`` | ``failed``; never raises. Same detached shape as
    ``lang_cli._provision_voice``.
    """
    import importlib.util  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    code = (lang or "").strip().lower()
    if not code:
        return "unknown_lang"
    try:
        spec = importlib.util.find_spec("corvinOS.shared.voice_models")
    except (ImportError, ValueError):
        spec = None
    if spec is None:
        return "unavailable"
    try:
        from corvinOS.shared import voice_models as _vm  # noqa: PLC0415
        if _vm.stem_for(code) is None:
            return "unknown_lang"
    except Exception:  # noqa: BLE001
        return "unavailable"
    marker = _PIPER_MODEL_DIR / f".fetch-requested-{code.replace('/', '_')}"
    try:
        if marker.exists() and time.time() - marker.stat().st_mtime < _MISSING_MODEL_REQUEST_INTERVAL_S:
            return "recent"
        _PIPER_MODEL_DIR.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, "-m", "corvinOS.shared.voice_models", code], **kw)
    except OSError:
        return "failed"
    sys.stderr.write(f"say.py: fetching the Piper model for '{code}' in the background\n")
    return "started"


def _piper_model_exact(lang: str) -> Path | None:
    """A model for exactly *lang* (no wrong-language last resort) — what the
    budget reservation keys on: reserving time for a Piper that would only
    speak another language's voice is not worth starving a network tier."""
    try:
        lc = lang.lower()
        env_path = os.environ.get(f"CORVIN_PIPER_MODEL_{lc.upper().replace('-', '_')}")
        if env_path:
            return Path(env_path) if Path(env_path).exists() else None
        found = _piper_model_from_config(lc)
        if found is not None:
            return found
        stem = _PIPER_MODELS.get(lc) or _PIPER_MODELS.get(lc.split("-")[0])
        cand = _PIPER_MODEL_DIR / f"{stem}.onnx" if stem else None
        return cand if cand is not None and cand.exists() else None
    except Exception:  # noqa: BLE001
        return None


def _resolve_piper_binary() -> str | None:
    """Locate the piper binary the same way the synth path and adapter do —
    PIPER_BIN (only if it exists) → PATH → next to the interpreter.

    Single SSOT so provider_status()/voice_doctor report exactly what the
    synth path will use: PATH-only probes reported "not installed" on the
    uv-tool installs this resolution was added for (review finding).
    """
    import shutil as _shutil  # noqa: PLC0415
    env_bin = os.environ.get("PIPER_BIN")
    piper_bin = (
        (env_bin if (env_bin and Path(env_bin).exists()) else None)
        or _shutil.which("piper")
        or _shutil.which("piper-tts")
    )
    if not piper_bin:
        exe_dir = Path(sys.executable).parent
        for cand in ("piper", "piper.exe"):
            if (exe_dir / cand).exists():
                return str(exe_dir / cand)
    return piper_bin


def _try_piper(out_path: Path, text: str, lang: str,
               timeout_s: "float | None" = None) -> bool:
    """Attempt Piper TTS (fully local). Returns True on success.

    Tries the Python piper-tts package first, then the piper binary.
    Model files must be present in PIPER_MODEL_DIR (default:
    ~/.config/corvin-voice/piper-models/). ``timeout_s`` bounds the piper
    BINARY tier; the in-process piper-tts package tier has no timeout hook
    (bounded instead by the caller skipping Piper entirely when the total
    budget is low — see _clamped_timeout).
    """
    if timeout_s is None:
        timeout_s = _PIPER_TIMEOUT_S
    model_path = _piper_model_for(lang)
    if model_path is None:
        sys.stderr.write(
            f"say.py: no Piper model for '{lang}' in {_PIPER_MODEL_DIR} — "
            f"download from https://github.com/rhasspy/piper/releases\n"
        )
        return False

    # ── Try Python piper-tts package ──────────────────────────────────
    try:
        from piper import PiperVoice  # type: ignore[import-not-found]
        import wave

        voice = PiperVoice.load(str(model_path), config_path=str(model_path) + ".json")
        wav_path = out_path.with_suffix(".wav")
        # piper-tts >= 1.4.1 renamed the WAV writer: synthesize() is now a
        # generator yielding AudioChunks and its 2nd positional arg is a
        # SynthesisConfig, NOT the wave file. Passing the wave handle there wrote
        # zero frames → wave close raised "# channels not specified". Use the
        # dedicated WAV writer, which the pinned versions expose.
        with wave.open(str(wav_path), "wb") as wav_file:
            voice.synthesize_wav(text, wav_file)
        wav_path.replace(out_path)  # replace (not rename): overwrite-safe on Windows
        _CHOSEN.update({"voice": model_path.stem, "model": ""})
        return True
    except ImportError:
        pass  # fall through to binary
    except Exception as e:  # noqa: BLE001
        # Don't give up on Piper here — the binary tier below is an independent
        # code path (older/newer API surface) and is the whole point of the
        # offline fallback. Drop the stray partial WAV and fall through.
        # CONTENT-FREE: type name only, never str(e) (2026-07-17).
        sys.stderr.write(
            f"say.py: piper-tts Python API failed ({type(e).__name__}) "
            f"— trying piper binary\n"
        )
        try:
            out_path.with_suffix(".wav").unlink(missing_ok=True)
        except OSError:
            pass

    # ── Try piper binary ──────────────────────────────────────────────
    import shutil
    import subprocess as _sp

    piper_bin = _resolve_piper_binary()
    if not piper_bin:
        sys.stderr.write("say.py: piper binary not found (pip install piper-tts)\n")
        return False

    wav_path = out_path.with_suffix(".wav")
    try:
        # VOICE-10: keep this UNDER the caller's outer TTS budget
        # (routes/voice.py::_tts_timeout_for, >= 25s for any length). A 120s
        # inner cap meant the outer timeout fired first and killed a slow first
        # Piper run inconsistently (orphaned subprocess, no clean fallback). The
        # default (_PIPER_TIMEOUT_S == 20s) stays below even the shortest outer
        # budget yet is ample for a local Piper synth once the model is loaded;
        # main()'s total-deadline clamp shrinks it further when earlier providers
        # ate into the budget. Piper is local, so unlike the network tiers it does
        # NOT need the length term — model load, not streaming, dominates.
        # input as UTF-8 BYTES (not text=True): text mode encodes stdin with
        # the locale codec — cp1252 on Windows — which mojibakes umlauts and
        # raises UnicodeEncodeError for ru/uk/zh/tr, exactly the languages in
        # the model table. Mirrors the adapter's piper call.
        _no_window = 0
        if sys.platform == "win32":
            _no_window = getattr(_sp, "CREATE_NO_WINDOW", 0)
        result = _sp.run(
            [piper_bin, "--model", str(model_path), "--output_file", str(wav_path)],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=timeout_s,
            creationflags=_no_window,
        )
        if result.returncode != 0:
            # CONTENT-FREE: piper echoes its input line on some error paths,
            # so forwarding stderr could leak the spoken text. Return code
            # only (2026-07-17).
            sys.stderr.write(
                f"say.py: piper binary failed: rc={result.returncode}\n"
            )
            return False
        size = wav_path.stat().st_size if wav_path.exists() else 0
        if size == 0:
            sys.stderr.write("say.py: piper binary produced empty output\n")
            return False
        wav_path.replace(out_path)  # replace (not rename): overwrite-safe on Windows
        _CHOSEN.update({"voice": model_path.stem, "model": ""})
        return True
    except Exception as e:  # noqa: BLE001
        # CONTENT-FREE: type + errno (E2BIG vs EPERM stays diagnosable)
        # — a CalledProcessError-style str() would embed argv (2026-07-17).
        sys.stderr.write(
            f"say.py: piper binary error: {type(e).__name__} "
            f"errno={getattr(e, 'errno', '')}\n"
        )
        try:
            wav_path.unlink(missing_ok=True)  # don't accumulate orphan WAVs
        except OSError:
            pass
        return False


# ── Status introspection (ADR-0185 M4) ─────────────────────────────────


def provider_status() -> dict[str, dict]:
    """Structured per-engine status for the Console voice-status panel.

    Cheap introspection only — NEVER synthesizes audio, NEVER raises.
    Mirrors ``stt/resolver.py::provider_status()``'s shape so the Console
    can render STT and TTS rows the same way:

      ready:              bool       — usable right now
      package_installed:  bool       — underlying package/binary present
      model_present:      bool|None  — local voice model on disk (None: n/a)
      key_configured:     bool|None  — API key resolvable (None: n/a)
      detail:             str        — short, human-readable, non-leaky status
    """
    status: dict[str, dict] = {}

    # -- openai -- (own try/except: a probe failure here must never wipe out
    # the edge/piper rows below — each provider is isolated, matching
    # stt/resolver.py::provider_status()'s pattern, ADR-0185 review finding)
    try:
        key = _resolve_key()
        try:
            import openai  # type: ignore[import-not-found]  # noqa: F401
            package_installed = True
        except ImportError:
            package_installed = False
        ready = bool(key) and package_installed
        if ready:
            detail = "ready"
        elif not key:
            detail = "no API key configured"
        else:
            detail = "openai package not installed"
        status["openai"] = {
            "ready": ready,
            "package_installed": package_installed,
            "model_present": None,
            "key_configured": bool(key),
            "detail": detail,
        }
    except Exception as exc:  # noqa: BLE001 — status probe must never crash
        status["openai"] = {
            "ready": False,
            "package_installed": False,
            "model_present": None,
            "key_configured": None,
            "detail": f"status probe failed ({exc.__class__.__name__})",
        }

    # -- edge-tts --
    try:
        try:
            import edge_tts  # type: ignore[import-not-found]  # noqa: F401
            edge_installed = True
        except ImportError:
            edge_installed = False
        status["edge"] = {
            "ready": edge_installed,
            "package_installed": edge_installed,
            "model_present": None,
            "key_configured": None,
            "detail": "ready (needs internet at synth time)" if edge_installed
                      else "edge-tts not installed",
        }
    except Exception as exc:  # noqa: BLE001 — status probe must never crash
        status["edge"] = {
            "ready": False,
            "package_installed": False,
            "model_present": None,
            "key_configured": None,
            "detail": f"status probe failed ({exc.__class__.__name__})",
        }

    # -- piper --
    try:
        try:
            import piper  # type: ignore[import-not-found]  # noqa: F401
            piper_installed = True
        except ImportError:
            # Same resolution as the synth path (PIPER_BIN + interpreter
            # neighbor), not a bare PATH probe — otherwise status reports
            # "not installed" on uv-tool installs where the synth path works.
            piper_installed = _resolve_piper_binary() is not None
        model_present = any(
            # Exact per-language lookup: _piper_model_for's last resort returns
            # ANY model and writes "falling back ... (wrong-language speech)" to
            # stderr — once per language without a model, on every status call.
            _piper_model_exact(lang) is not None for lang in _PIPER_MODELS
        )
        ready = piper_installed and model_present
        if ready:
            detail = "ready"
        elif not piper_installed:
            detail = "piper not installed"
        else:
            detail = "no Piper voice model downloaded yet"
        status["piper"] = {
            "ready": ready,
            "package_installed": piper_installed,
            "model_present": model_present,
            "key_configured": None,
            "detail": detail,
        }
    except Exception as exc:  # noqa: BLE001 — status probe must never crash
        status["piper"] = {
            "ready": False,
            "package_installed": False,
            "model_present": None,
            "key_configured": None,
            "detail": f"status probe failed ({exc.__class__.__name__})",
        }

    return status


# ── Entry point ───────────────────────────────────────────────────────

# Ordered provider list for the "auto" chain.
_AUTO_CHAIN = ("openai", "edge", "piper")

# Extensions we accept as a plausible synthesis target. Everything the three
# providers can actually emit, plus the common containers callers convert to.
_AUDIO_EXTS = {
    ".opus", ".ogg", ".oga", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".webm",
}


def _looks_like_swapped_args(out_path_arg: str) -> bool:
    """True when argv[1] reads like the TEXT, not the output path.

    say.py's positional order is ``<out_path> <text>`` — callers who invert
    it silently created Ogg files literally NAMED after the spoken sentence
    ("Das ist Test Nummer 1." landed as a repo-root file, found 2026-07-17).
    Heuristic: no known audio extension AND shaped like a sentence
    (contains whitespace and ends in sentence punctuation — note a trailing
    "." is NOT a suffix to pathlib, so ".opus"-style paths never match).
    Real callers (routes/voice.py::_say_cmd, daemon.js) always pass
    extension-carrying paths, which short-circuit on the extension check.
    """
    p = Path(out_path_arg)
    if p.suffix.lower() in _AUDIO_EXTS:
        return False
    stripped = out_path_arg.strip()
    has_ws = any(c.isspace() for c in stripped)
    return has_ws and stripped.endswith((".", "!", "?", "…"))


def _maybe_prefetch_offline_voice(lang: str, local_only: bool) -> None:
    """After any tier spoke a non-English language: make sure an OFFLINE voice of that language is on its way.

    The wrong-language last resort (an English Piper voice reading German) happens exactly when the network tiers are unreachable AND no
    offline voice of the language exists - and the fetch used to start only AFTER that first miss. Here it starts while the network works
    (detached, at most once per _MISSING_MODEL_REQUEST_INTERVAL_S, see _request_missing_piper_model). Never under CORVIN_TTS_LOCAL_ONLY
    (no download is asked for there) and never with CORVIN_VOICE_NO_AUTO_MODELS=1. Best effort: never raises.
    """
    try:
        base = (lang or "").strip().lower().split("-")[0].split("_")[0]
        if not base or base == "en" or local_only:
            return
        if (os.environ.get("CORVIN_VOICE_NO_AUTO_MODELS") or "").strip() == "1":
            return
        if _piper_model_exact(lang) is not None:
            return
        _request_missing_piper_model(lang)
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    if len(sys.argv) < 3:
        sys.stderr.write(
            "usage: say.py <out_path> <text> [<lang> [<voice> [<provider>]]]\n"
        )
        return 2
    if _looks_like_swapped_args(sys.argv[1]):
        sys.stderr.write(
            "say.py: argv[1] looks like spoken text, not an audio out-path "
            "(no audio extension, sentence-shaped) — arguments swapped?\n"
            "usage: say.py <out_path> <text> [<lang> [<voice> [<provider>]]]\n"
        )
        return 2
    if sys.argv[1].startswith("-"):
        # say.py has no flags. A caller passing "--lang de --out x text" made
        # it write the word "de" to a file named "--lang" in its CWD (SRF-5).
        sys.stderr.write(
            "say.py: argv[1] starts with '-' — say.py takes no flags.\n"
            "usage: say.py <out_path> <text> [<lang> [<voice> [<provider>]]]\n"
        )
        return 2
    _OPENAI_ACCENT_DEFERRED["hit"] = False                  # per call (a long-lived importer runs main() more than once)
    _CHAIN_ALLOW_ACCENT["on"] = True
    out_path = Path(sys.argv[1]).expanduser()
    text = sys.argv[2]
    lang = sys.argv[3] if len(sys.argv) > 3 else "de"
    voice_override = sys.argv[4] if len(sys.argv) > 4 else None
    # Provider: argv[5] beats env var (profile-level beats operator-level
    # only for the explicit-pin case; env is the operator override).
    provider_arg = sys.argv[5].strip().lower() if len(sys.argv) > 5 else ""
    provider_env = os.environ.get("CORVIN_TTS_PROVIDER", "").strip().lower()
    # argv wins over env so the caller (voice.py) can pass the user-profile
    # preference while operators can still override with the env var.
    provider = provider_arg or provider_env or "auto"

    if not text.strip():
        return 0

    # EU local-only egress guarantee: openai + edge both ship text to a cloud
    # (OpenAI / Microsoft), so they are disabled when CORVIN_TTS_LOCAL_ONLY=1
    # (EU_PRODUCTION). Enforced in _run so it covers BOTH the pinned-provider
    # path and the auto-chain — previously only voice_lib.sh honored the flag.
    local_only = os.environ.get("CORVIN_TTS_LOCAL_ONLY", "0") == "1"

    # Total-deadline budget (V2): whatever the chain does, it must finish
    # before the console's outer subprocess timeout SIGKILLs us — see the
    # _TOTAL_BUDGET_S comment above. Anchored at module import
    # (_PROCESS_START_MONOTONIC), not "now", so a slow interpreter start eats
    # into the budget instead of pushing the deadline past the outer SIGKILL
    # (V2-RESIDUAL 2026-07-20). Sized from THIS text's length, because that is
    # what the synthesis time is proportional to (2026-09-20).
    total_budget_s = total_budget_for(text)
    deadline = _PROCESS_START_MONOTONIC + total_budget_s

    # Piper still ahead of us with a usable model? Then the network tiers
    # must leave it time (see _PIPER_RESERVE_S).
    piper_ready = _piper_model_exact(lang) is not None
    piper_done = {"ran": False}

    def _run(name: str, *, same_language: bool = True, allow_accent: bool = False) -> bool:
        if local_only and name in ("openai", "edge"):
            sys.stderr.write(
                f"say.py: provider '{name}' disabled by CORVIN_TTS_LOCAL_ONLY\n"
            )
            return False
        base_timeout = (_PIPER_TIMEOUT_S if name == "piper"
                        else provider_timeout_for(text))
        remaining = deadline - time.monotonic()
        if name == "piper":
            piper_done["ran"] = True
        else:
            remaining = network_budget(remaining, total_budget_s,
                                       piper_ready and not piper_done["ran"])
        timeout_s = _clamped_timeout(base_timeout, remaining)
        if timeout_s is None:
            sys.stderr.write(
                f"say.py: skipping provider '{name}' — total TTS budget "
                f"({total_budget_s:g}s for {len(text)} chars) exhausted\n"
            )
            return False
        if name == "openai":
            _CHAIN_ALLOW_ACCENT["on"] = allow_accent
            return _try_openai(out_path, text, lang, voice_override, timeout_s)
        if name == "edge":
            return _try_edge(out_path, text, lang, timeout_s)
        if name == "piper":
            if same_language and _piper_model_exact(lang) is None:
                # Same language first: an other-language Piper voice is the
                # documented LAST resort (below), never a step of the chain.
                sys.stderr.write(f"say.py: no Piper voice for '{lang}' on disk — skipping "
                                 "(same language next)\n")
                _request_missing_piper_model(lang)
                return False
            return _try_piper(out_path, text, lang, timeout_s)
        return False

    def _succeeded(name: str) -> int:
        """Hand the path to the caller, naming the tier that actually spoke.

        The tier goes to STDERR on purpose: stdout is the contract — the
        out-path and nothing else — and both callers (routes/voice.py::
        _voice_tts_sync, daemon.js) read it as a bare path, so a second stdout
        line would be parsed as part of the filename. stderr is already
        captured by every caller for the per-provider failure reasons.

        Without this marker the chain was unobservable from outside: the
        console could only label a subprocess synthesis "say.py", so an
        operator who configured openai → edge → piper had no way to see which
        tier served — X-Corvin-TTS-Provider named the mechanism, not the
        provider (found 2026-09-21 while proving the chain end-to-end).
        """
        sys.stderr.write(f"say.py: provider={name}\n")
        _maybe_prefetch_offline_voice(lang, local_only)
        if _CHOSEN.get("voice"):
            sys.stderr.write(f"say.py: voice={_CHOSEN['voice']}\n")
        if _CHOSEN.get("model"):
            sys.stderr.write(f"say.py: model={_CHOSEN['model']}\n")
        sys.stdout.write(str(out_path))
        return 0

    strict = os.environ.get("CORVIN_SAY_NO_FALLBACK", "").strip().lower() in (
        "1", "true", "yes", "on",
    )

    if provider != "auto":
        # Preferred provider first; on failure fall through to the auto-chain so
        # voice always works even if the configured provider is temporarily broken
        # (e.g. missing API key, network outage, not installed).
        if _run(provider, allow_accent=True):                # a pinned provider is the operator's instruction: no stepping aside
            return _succeeded(provider)
        if strict and provider == "piper" and _run("piper", same_language=False):
            sys.stderr.write(f"say.py: last_resort={_voice_table.LAST_RESORT}\n")
            return _succeeded("piper")
        if strict:
            # No-fallback (VOICE-1 isolation): a pinned provider must hard-fail
            # instead of masking a dead tier behind the auto-chain. Silent skip
            # (exit 0 + empty stdout) — the caller/test sees "no audio from the
            # pinned tier", never a phantom success written by a different tier.
            sys.stderr.write(
                f"say.py: pinned provider '{provider}' failed and "
                "CORVIN_SAY_NO_FALLBACK is set — not falling back\n"
            )
            return 0
        sys.stderr.write(
            f"say.py: preferred provider '{provider}' failed — falling back to auto-chain\n"
        )

    # Auto chain: openai → edge → piper, every tier in the REQUESTED language.
    for name in _AUTO_CHAIN:
        if _run(name):
            return _succeeded(name)

    # An accented OpenAI voice (tts-1 for a non-English language) was set aside above for the native edge voice, and nothing native spoke
    # (edge unreachable, no offline voice of this language): a German answer in an English-accented voice still beats the same answer
    # in an English OFFLINE voice, so it comes before the last resort - and the marker says it was the accented one.
    if _OPENAI_ACCENT_DEFERRED["hit"] and _run("openai", allow_accent=True):
        return _succeeded("openai")

    # The documented last resort (tts_voice_table.LAST_RESORT) — the only step
    # that may change the language: no provider could speak it with a voice of
    # its own, so any installed offline voice reads it (wrong accent beats
    # silence offline), and the marker says so.
    if _piper_model_exact(lang) is None and _run("piper", same_language=False):
        sys.stderr.write(f"say.py: last_resort={_voice_table.LAST_RESORT}\n")
        return _succeeded("piper")

    # All providers failed — caller falls back to text-only delivery.
    return 0


if __name__ == "__main__":
    sys.exit(main())

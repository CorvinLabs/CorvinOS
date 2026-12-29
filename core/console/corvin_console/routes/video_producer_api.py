"""FastAPI routes for the Video Producer plugin.

The plugin source (models / storage / skill / async_runner) lives in the
marketplace (buildin/media/corvintv/src; contributor/media/video_producer/src before 1.7.0) and is loaded here as ONE
private package. Every route is tenant-scoped: each tenant has its own store
under ``tenant_home(rec.tenant_id)/video_producer`` and its own settings, so
no tenant can list, read or download another tenant's jobs.

What a job process gets, and the console does not: the console's stored OpenAI TTS key and the
bundled-ffmpeg bin directory travel in the ``env=`` of the job spawn (``_job_env``) and are never
written to ``os.environ`` (review 2026-10-21, T-0245 / PLG-11). Playwright's Chromium is installed
only on an explicit operator request (``POST /video/web-slides/install``), never from a GET.
"""

from __future__ import annotations

import asyncio
import collections
import importlib
import importlib.util
import inspect
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..deps import require_session_csrf_on_mutation

logger = logging.getLogger(__name__)

# ── Plugin loading ───────────────────────────────────────────────────────────

# Loaded under ONE private package name. Until 2026-10-03 the modules were also
# registered as the bare top-level names "models", "storage" and "skill", so any
# later `import models` anywhere in the console process got the video
# producer's module instead.
_PLUGIN_PKG = "corvin_video_producer_plugin"

# How jobs are executed: "process" = one OS process (own process group) per job via the plugin's
# ProcessJobRunner (PLAN-0946 R1); "thread" = the in-process thread pool. One line to flip back.
# R1a go (2026-10-10, ADR-2247): process is the default - a job can be killed (cancel, budget), a thread
# cannot. An installed plugin that predates ProcessJobRunner falls back to threads.
_JOB_RUNNER = "process"

_repo_root = Path(__file__).resolve().parents[4]

# The host's shared bridge modules this route imports (``provider_keys``, ``video_job_store``). Appended
# ONCE at import - never inserted at position 0 from a request handler (review 2026-10-21): the front of
# ``sys.path`` decides what every later bare import anywhere in the console process resolves to.
_SHARED_DIR = _repo_root / "corvin_operator" / "bridges" / "shared"
if _SHARED_DIR.is_dir() and str(_SHARED_DIR) not in sys.path:
    sys.path.append(str(_SHARED_DIR))


# Where the plugin source sits inside a Corvin-Marketplace checkout. CorvinTV (until 1.6.0 "Video Producer") moved
# from the contributor tier to the first-party buildin tier on 2026-10-19; the old place stays as a fallback so a
# marketplace checkout that has not been updated yet keeps working.
_PLUGIN_SRC_REL = (
    Path("plugins") / "buildin" / "media" / "corvintv" / "src",
    Path("plugins") / "contributor" / "media" / "video_producer" / "src",
)


def _plugin_locations() -> List[tuple]:
    from core.paths.tenant import corvin_home  # honours CORVIN_HOME

    home = corvin_home()
    locs = [
        (home / "tenants" / "_default" / "plugins" / "instances" / "video_producer" / "src", "installed-instance"),
        (home / "plugins" / "media" / "video_producer" / "src", "installed-media"),
        (home / "plugins" / "video_producer" / "src", "installed"),
    ]
    roots = [(_repo_root.parent / "Corvin-Marketplace", "sibling-marketplace")]
    env_root = os.environ.get("CORVIN_MARKETPLACE_ROOT")
    if env_root:
        roots.append((Path(env_root), "dev-env"))
        # bootstrap reads the same variable as the BUILDIN tier directory (.../plugins/buildin), the fresh-install
        # harness and the pre-push mode set it that way: the plugin is then <root>/media/corvintv/src
        locs.append((Path(env_root) / "media" / "corvintv" / "src", "dev-env-buildin"))
    # A fresh install has no sibling checkout: the marketplace install syncs the repo
    # from GitHub into <home>/marketplace-cache (bootstrap.ensure_marketplace_source),
    # and that is the ONLY place the plugin source exists there. Until this entry was
    # added the loader never looked in it, so install -> enable -> panel all worked and
    # every /video/* call answered 503.
    roots.append((home / "marketplace-cache" / "Corvin-Marketplace", "github-cache"))
    for root, kind in roots:
        for rel in _PLUGIN_SRC_REL:
            locs.append((root / rel, kind))
    return locs


def _load_plugin():
    for src, kind in _plugin_locations():
        if not (src / "__init__.py").is_file() or not (src / "storage.py").is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location(
                _PLUGIN_PKG, src / "__init__.py", submodule_search_locations=[str(src)],
            )
            pkg = importlib.util.module_from_spec(spec)
            sys.modules[_PLUGIN_PKG] = pkg
            spec.loader.exec_module(pkg)
            models = importlib.import_module(f"{_PLUGIN_PKG}.models")
            storage = importlib.import_module(f"{_PLUGIN_PKG}.storage")
        except Exception as e:  # noqa: BLE001
            logger.warning("video producer plugin at %s (%s) failed to import: %s", src, kind, type(e).__name__)
            for name in [n for n in sys.modules if n == _PLUGIN_PKG or n.startswith(_PLUGIN_PKG + ".")]:
                sys.modules.pop(name, None)
            continue
        runner_mod = None
        try:
            runner_mod = importlib.import_module(f"{_PLUGIN_PKG}.async_runner")
        except Exception as e:  # noqa: BLE001 — read routes still work without the producer
            _note_runner_missing(f"{type(e).__name__} importing async_runner")
        logger.info("video producer plugin loaded from %s", kind)
        global _PLUGIN_SRC, _LOADED_AT, _LOADED_ENTRY
        _PLUGIN_SRC, _LOADED_AT, _LOADED_ENTRY = src, time.monotonic(), None
        getter = None
        if runner_mod is not None:
            getter = runner_mod.get_runner
            if _JOB_RUNNER == "process" and hasattr(runner_mod, "get_process_runner"):
                entry = src / "job_main.py"
                if entry.is_file():
                    getter, _LOADED_ENTRY = _process_runner_getter(runner_mod), entry
                else:  # a process runner would spawn a path that is not there: refuse jobs, retry the load
                    getter = None
                    _note_runner_missing("job_main.py is missing")
        if getter is not None:
            _note_runner_present()
        return models.VideoJob, storage.get_storage, getter, kind
    return None, None, None, None


def _process_runner_getter(runner_mod):
    """The process runner of THIS load. Built here, through the plugin's public ``ProcessJobRunner(env=...)``,
    with the console's job environment (``_JobEnv``, resolved at every spawn) - so the stored TTS key and the
    bundled-ffmpeg PATH reach the job process and nothing else. A plugin build whose runner does not take
    ``env`` gets its own singleton, and its jobs inherit the console's environment as before (the stored key
    is then NOT available to them; the thread runner of a pre-process-runner build is the same)."""
    cls = getattr(runner_mod, "ProcessJobRunner", None)
    try:
        takes_env = cls is not None and "env" in inspect.signature(cls.__init__).parameters
    except (TypeError, ValueError):
        takes_env = False
    if not takes_env:
        return runner_mod.get_process_runner
    holder: Dict[str, Any] = {}
    lock = threading.Lock()

    def get_runner():
        if "runner" not in holder:
            with lock:
                if "runner" not in holder:
                    holder["runner"] = cls(env=_JobEnv())
        return holder["runner"]

    return get_runner


class _JobEnv(collections.abc.Mapping):
    """The job environment as a live mapping: the runner copies it (``dict(env)``) at EVERY spawn, so a key
    the operator stores after the runner was built reaches the next job. ``dict()`` calls ``keys()`` once
    and then ``__getitem__`` per key; the snapshot ``keys()`` takes is what the items are read from
    (per thread - the event loop and the runner's reaper thread spawn independently)."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _snapshot(self, fresh: bool) -> Dict[str, str]:
        snap = None if fresh else getattr(self._local, "snap", None)
        if snap is None:
            snap = self._local.snap = _job_env()
        return snap

    def keys(self):
        return self._snapshot(fresh=True).keys()

    def __getitem__(self, key: str) -> str:
        return self._snapshot(fresh=False)[key]

    def __iter__(self):
        return iter(self._snapshot(fresh=True))

    def __len__(self) -> int:
        return len(self._snapshot(fresh=True))


# F3 (ADR-2247, T-0093): NOTHING is loaded at import. The plugin is third-party-style code; importing the
# console must not execute it, and no tenant may cause it to be executed without having enabled it. The
# only way in is ``_ensure_plugin(tenant_id)``, which loads the source once - and only for a tenant whose
# registry has the plugin installed AND enabled. Until then these stay None and every route answers 404
# (the router gate) or 503 (the source is missing).
VideoJob = _get_storage = get_runner = PLUGIN_SOURCE = None
_load_lock = threading.Lock()
# The directory the loaded source came from. A marketplace resync replaces <home>/marketplace-cache whole (and
# CorvinTV moved tier on 2026-10-19), so the files under a long-running console can vanish: every job then
# started ``python <gone>/job_main.py`` and died with "exit code 2". ``_ensure_plugin`` reloads from wherever
# the source is now; the runners of a retired load keep their running jobs and stay reachable for cancel.
_PLUGIN_SRC: Optional[Path] = None
# The job entry point the loaded process runner spawns (``<src>/job_main.py``); None for a load without one
# (thread runner, or no runner). Its disappearance is what "the source is gone" means for a complete load.
_LOADED_ENTRY: Optional[Path] = None
# Runners of retired loads, kept so their running jobs stay cancellable - at most this many, oldest dropped
# (a console that reloaded the plugin a hundred times must not hold a hundred runners, review PLG-10).
_MAX_RETIRED_RUNNERS = 8
_RETIRED_RUNNER_GETTERS: "collections.deque[Any]" = collections.deque(maxlen=_MAX_RETIRED_RUNNERS)
# A load whose runner did not import (e.g. caught mid-resync, or a source without job_main.py) is retried
# after this long, then with the wait doubled on every failed retry up to the cap - never on every request.
_RUNNER_RETRY_S = 30.0
_RUNNER_RETRY_CAP_S = 600.0
_runner_retry_s = _RUNNER_RETRY_S   # the current wait
_runner_missing_warned = False      # the missing-runner state was logged; cleared when the runner is back
_LOADED_AT = 0.0

PLUGIN_ID = "video_producer"


def _enabled_for(tenant_id: str) -> bool:
    """Installed AND enabled in THIS tenant's registry. Fail-closed: an unreadable registry is "no"."""
    from .capabilities import _plugin_is_enabled  # noqa: PLC0415

    return bool(tenant_id) and _plugin_is_enabled(tenant_id, PLUGIN_ID)


def _ensure_plugin(tenant_id: str) -> bool:
    """Load the plugin source on demand, for a tenant that enabled it; True iff ``tenant_id`` did.

    The gate is here, in the one primitive every path goes through (router gate, ``_store`` - also reached
    from ``video_learning_api``, which has no router gate -, the style module loader and the boot audit),
    not at each caller. Loading is retried while nothing is loaded (a fresh install has no source until
    the marketplace sync) and is a no-op once it succeeded. A tenant that did not enable the plugin never
    triggers a load - even when another tenant already did, it gets False and no access.
    """
    global VideoJob, _get_storage, get_runner, PLUGIN_SOURCE
    if not _enabled_for(tenant_id):
        return False
    if _get_storage is None or _plugin_reload_reason():
        with _load_lock:
            reason = _plugin_reload_reason()
            if _get_storage is None or reason:
                opened = _retire_loaded_plugin(reason or "first_load")
                VideoJob, _get_storage, get_runner, PLUGIN_SOURCE = _load_plugin()
                _reopen_stores(opened)
    return True


def _plugin_reload_reason() -> Optional[str]:
    """Why the loaded source must be loaded again, or None.

    ``source_gone`` - the files the load came from are no longer there (a marketplace resync, a tier
    move), or the job entry point the loaded runner spawns vanished: reload at once, with a warning.
    ``runner_retry`` - the load came without a usable runner (no ``async_runner``, no ``job_main.py``;
    e.g. caught mid-resync) and the current wait is over: 30 s after the load, then 60, 120 ... at most
    10 min between attempts (``_note_runner_missing``). Until 2026-10-21 such a load was retried on EVERY
    request after 30 s - a warning and a full re-import per request, for ever (review PLG-10)."""
    src = _PLUGIN_SRC
    if src is None:
        return None
    if not ((src / "__init__.py").is_file() and (src / "storage.py").is_file()):
        return "source_gone"
    if get_runner is not None:
        return "source_gone" if _LOADED_ENTRY is not None and not _LOADED_ENTRY.is_file() else None
    return "runner_retry" if time.monotonic() - _LOADED_AT > _runner_retry_s else None


def _plugin_needs_reload() -> bool:
    return _plugin_reload_reason() is not None


def _note_runner_missing(why: str) -> None:
    """A load without a usable job runner: log it ONCE per missing state, and lengthen the retry wait on
    every failed retry (30 s -> 60 -> ... -> 10 min). Read routes keep working without the runner."""
    global _runner_retry_s, _runner_missing_warned
    if _runner_missing_warned:
        _runner_retry_s = min(_runner_retry_s * 2, _RUNNER_RETRY_CAP_S)
        logger.debug("video producer runner still unavailable (%s); next retry in %.0f s", why, _runner_retry_s)
        return
    _runner_missing_warned = True
    logger.warning("video producer runner unavailable (%s): jobs cannot be started; retrying in %.0f s",
                   why, _runner_retry_s)


def _note_runner_present() -> None:
    """A load with a runner: the retry wait starts over and a recovery is logged once."""
    global _runner_retry_s, _runner_missing_warned
    if _runner_missing_warned:
        logger.info("video producer runner available again")
    _runner_missing_warned = False
    _runner_retry_s = _RUNNER_RETRY_S


def _retire_loaded_plugin(reason: str) -> List[str]:
    """Forget the loaded source so ``_load_plugin`` resolves it afresh. Caller holds ``_load_lock``.
    Returns the store bases this console had already opened (see ``_reopen_stores``). Only a vanished
    source is worth a warning; a runner retry is routine (and its getter, None, is not retired)."""
    global VideoJob, _get_storage, get_runner, PLUGIN_SOURCE, _PLUGIN_SRC, _LOADED_ENTRY
    if _PLUGIN_SRC is None:
        return []
    if reason == "source_gone":
        logger.warning("video producer plugin source %s (%s) is gone or incomplete; reloading",
                       _PLUGIN_SRC, PLUGIN_SOURCE)
    else:
        logger.debug("video producer plugin %s (%s): reloading (%s)", _PLUGIN_SRC, PLUGIN_SOURCE, reason)
    if get_runner is not None:
        _RETIRED_RUNNER_GETTERS.append(get_runner)
    opened = list(getattr(sys.modules.get(f"{_PLUGIN_PKG}.storage"), "_stores", None) or [])
    for name in [n for n in sys.modules if n == _PLUGIN_PKG or n.startswith(_PLUGIN_PKG + ".")]:
        sys.modules.pop(name, None)
    VideoJob = _get_storage = get_runner = PLUGIN_SOURCE = _PLUGIN_SRC = _LOADED_ENTRY = None
    return opened


def _reopen_stores(bases: List[str]) -> None:
    """Re-open, in the fresh load, the stores the retired one had open - WITHOUT the first-open sweep. That
    sweep closes every non-terminal job as "interrupted" (it is meant for a console that just started), and on
    Windows, where job locks do not exist, it would close the jobs this very console is still running."""
    if _get_storage is None:
        return
    for base in bases:
        try:
            _get_storage(base, mark_interrupted=False)
        except TypeError:  # a plugin build without the keyword: leave the store to its first use
            return
        except Exception as e:  # noqa: BLE001
            logger.warning("video producer: store not re-opened after reload (%s)", type(e).__name__)


def _cancel_in_any_runner(job_id: str) -> Optional[bool]:
    """Cancel through the current runner, then through those of a retired load (their jobs still run).
    None: no runner here can cancel at all."""
    seen = False
    for getter in [get_runner, *reversed(_RETIRED_RUNNER_GETTERS)]:
        cancel = getattr(getter() if getter else None, "cancel_job", None)
        if cancel is None:
            continue
        seen = True
        if cancel(job_id):
            return True
    return False if seen else None


async def _require_plugin_enabled(rec=Depends(require_session_csrf_on_mutation)):
    """The API lives and dies with the plugin: installed AND enabled for THIS tenant.

    The router is mounted unconditionally, so without this gate an uninstalled (or
    merely installed, consent not yet given) Video Producer still accepted jobs — and
    every job sends its narration text to Google TTS. Fail-closed: an unreadable
    registry means "not enabled". 404, like every other absent surface.
    """
    if not await asyncio.to_thread(_ensure_plugin, rec.tenant_id):
        raise HTTPException(status_code=404, detail="The Video Producer plugin is not installed and enabled for this tenant")
    return rec


router = APIRouter(
    dependencies=[Depends(require_session_csrf_on_mutation), Depends(_require_plugin_enabled)],
    prefix="/video", tags=["video-producer"],
)

_SessionRec = Depends(require_session_csrf_on_mutation)
_JOB_ID_RE = re.compile(r"^job_[0-9a-f]{8}$")
_SCENE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_TASK_CHARS = 4000
_MAX_SOURCE_CHARS = 20_000
_MAX_SOURCES = 4
_MAX_DESIGNS = 12
_MAX_DESIGN_CHARS = 8_000_000
_MAX_SOURCES_TOTAL = 40_000
_MAX_UPLOAD_BYTES = 2 * 1024 * 1024
_SCENE_NARRATION_CHARS = 600
_MEASURE_WINDOW = 100
_UNAVAILABLE = "Video Producer plugin not available"


def _tenant_base(rec) -> Path:
    from core.paths.tenant import tenant_home  # validates the tenant id

    return tenant_home(rec.tenant_id) / "video_producer"


def _store(rec):
    # also reached from video_learning_api, which has no router gate: the enabled check is in _ensure_plugin
    if not _ensure_plugin(rec.tenant_id):
        raise HTTPException(status_code=404, detail="The Video Producer plugin is not installed and enabled for this tenant")
    if not _get_storage:
        raise HTTPException(status_code=503, detail=_UNAVAILABLE)
    store = _get_storage(str(_tenant_base(rec)))
    if getattr(store, "interrupted_ids", None):  # a route opened the store before the boot audit did
        _drain_interrupted(rec.tenant_id, store)
    return store


def _check_job_id(job_id: str) -> None:
    if not _JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=404, detail="Job not found")


_SLUG_WORD_RE = re.compile(r"[a-z0-9]+")


def _video_slug_hint(task_text: str) -> str:
    """A first guess at a project video's folder name from its brief: the first few words, kebab-case.
    ``video_job_target`` still de-duplicates it (D5) and falls back to ``video`` for an empty hint."""
    words = _SLUG_WORD_RE.findall(task_text.lower())[:6]
    return "-".join(words)[:40]


def _inside(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
        return True
    except (ValueError, OSError):
        return False


def _own_file(rec, raw_path: Optional[str]) -> Optional[Path]:
    """A stored artifact path, but only if it lies inside THIS tenant's store."""
    if not raw_path:
        return None
    p = Path(raw_path)
    if not _inside(p, _tenant_base(rec)) or not p.is_file():
        return None
    return p


# ── Models ───────────────────────────────────────────────────────────────────

class SourceItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    text: str = Field(..., min_length=1, max_length=_MAX_SOURCE_CHARS)


class DesignItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
    svg: str = Field(..., min_length=1, max_length=_MAX_DESIGN_CHARS)


class CreateJobRequest(BaseModel):
    task: str = Field(..., max_length=_MAX_TASK_CHARS)
    # Revision: a change request against a produced video of this tenant. The original stays.
    base_job_id: Optional[str] = Field(None, max_length=32)
    # Source material extracted from attachments (POST /video/attachments/extract).
    sources: List[SourceItem] = Field(default_factory=list, max_length=_MAX_SOURCES)
    # PLAN-0945: absent = the tenant's default style (else built-in); "corvin" = built-in; else one of THIS tenant's styles.
    style_id: Optional[str] = Field(None, max_length=32)
    # CorvinTV cinematic mode: a film of continuous animated acts instead of slides. Absent/"slides" = unchanged.
    mode: Literal["slides", "cinematic"] = "slides"
    cinematic_minutes: Optional[int] = Field(None, ge=1, le=30)
    cinematic_langs: Optional[List[str]] = Field(None, max_length=2)
    # The user's own designs (Penpot SVG exports) the film may show; the plugin sanitises each one on import.
    designs: List[DesignItem] = Field(default_factory=list, max_length=_MAX_DESIGNS)
    # CONCEPT-0137: a named video recipe (Marketing, Code debugging, ...). Absent = the tenant's default
    # (a revision keeps the standard one); "standard" = the previous behaviour. Slide mode only.
    video_template: Optional[str] = Field(None, max_length=32, pattern=r"^[a-z][a-z0-9_]{1,31}$")
    # ADR-2336: the options of the `website` template (a narrated tour of the page whose address is in the brief)
    website_langs: Optional[List[Literal["en", "de"]]] = Field(None, max_length=2)
    website_minutes: Optional[int] = Field(None, ge=1, le=15)
    # CONCEPT-0147 D2: binds the job to a project; its result is filed into the project's own
    # repository instead of staying in the tenant's video_producer folder only. Refused (409) unless
    # the project's `videos` feature is on. A revision keeps the base job's project (req ignored then).
    project_id: Optional[str] = Field(None, max_length=28, pattern=r"^[a-z0-9][a-z0-9-]{0,27}$")


class JobResponse(BaseModel):
    id: str
    task: str
    revision_of: Optional[str] = None
    status: str
    created_at: str
    percent: int = 0
    current_step: Optional[str] = None
    current_scene: Optional[int] = None
    total_scenes: Optional[int] = None


class JobDetailResponse(JobResponse):
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    error_message: Optional[str] = None
    storyboard: Optional[dict] = None
    video_output_path: Optional[str] = None
    encoding_status: Optional[str] = None
    encoding_progress: int = 0
    quality_score: Optional[float] = None
    timing_issues: Optional[List[dict]] = None


class SceneFeedbackRequest(BaseModel):
    feedback_type: Literal["approve", "reject"]
    reason: Optional[str] = Field(None, max_length=500)
    confidence: float = Field(0.5, ge=0.0, le=1.0)
    quality_rating: Optional[int] = Field(None, ge=1, le=5)


class SettingsRequest(BaseModel):
    output_folder: Optional[str] = None
    tts_engine: Optional[Literal["auto"]] = None
    max_duration_minutes: Optional[int] = Field(None, ge=1, le=60)
    # ADR-2249 D4 (T-0113): the tenant's website-capture switch; persisted, default off
    capture_enabled: Optional[bool] = None


# Narration engines the producer really has (skill.SUPPORTED_TTS_ENGINES). Since CorvinTV 1.8.0 there is
# exactly one: "auto" = the CorvinOS TTS chain chat TTS speaks with (corvin_console.native_tts -> say.py:
# openai -> edge -> piper; CORVIN_TTS_PROVIDER and the tenant profile pin it, CORVIN_TTS_LOCAL_ONLY keeps it
# on Piper). The job report names the provider that spoke each scene. A record that still stores a
# pre-1.8 value ("openai", "gtts") reads as "auto" here and in the plugin.
_TTS_ENGINES = ["auto"]
_DEFAULT_SETTINGS = {"tts_engine": "auto", "max_duration_minutes": 60}
# The panel's names -> the plugin's settings_schema keys (plugin.yaml). The tenant's plugin
# registry record (``<tenant>/plugins/registry.yaml``) is the ONLY store: until 2026-10-24 the
# panel kept these two in a process-memory dict that reset on restart, was never audited and
# disagreed with the plugin's own ``tts_engine`` setting.
_PLUGIN_SETTING_KEYS = {"tts_engine": "tts_engine", "max_duration_minutes": "max_video_length_minutes"}


def _stored_settings(tenant_id: str) -> Dict[str, Any]:
    """The tenant's narration engine and maximum length, read from the plugin registry record.
    An absent or invalid value falls back to the default (never raises: the panel must render)."""
    out = dict(_DEFAULT_SETTINGS)
    try:
        from .plugins import _load  # noqa: PLC0415

        raw = dict(getattr(_load(tenant_id).records.get(PLUGIN_ID), "settings", None) or {})
    except Exception:  # noqa: BLE001
        return out
    if raw.get("tts_engine") in _TTS_ENGINES:
        out["tts_engine"] = raw["tts_engine"]
    n = raw.get(_PLUGIN_SETTING_KEYS["max_duration_minutes"])
    if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 60:
        out["max_duration_minutes"] = n
    return out


def _store_settings(tenant_id: str, changes: Dict[str, Any]) -> None:
    """Persist ``changes`` into the plugin record's settings through the plugin lifecycle (schema
    validated, locked registry write, ``plugin.config_changed`` recorded). Raises on any failure."""
    from .plugins import PluginLifecycle  # noqa: PLC0415

    lifecycle = PluginLifecycle(tenant_id=tenant_id, lifecycle_enabled=True)
    current = dict(lifecycle._registry().get(PLUGIN_ID).settings or {})
    for name, value in changes.items():
        current[_PLUGIN_SETTING_KEYS[name]] = value
    lifecycle.set_settings(PLUGIN_ID, current)


def _precheck_settings(tenant_id: str, changes: Dict[str, Any]) -> None:
    """Validate the merged settings against the plugin's schema BEFORE the audit record is written."""
    from .plugins import PluginLifecycle, SettingsValidator  # noqa: PLC0415

    record = PluginLifecycle(tenant_id=tenant_id, lifecycle_enabled=True)._registry().get(PLUGIN_ID)
    merged = dict(record.settings or {})
    for name, value in changes.items():
        merged[_PLUGIN_SETTING_KEYS[name]] = value
    SettingsValidator(record.settings_schema).validate(merged)


def _tenant_settings(rec) -> Dict[str, Any]:
    s = _stored_settings(rec.tenant_id)
    web_slides = _web_slides_state()
    return {
        **s,
        # Fixed: videos always land in the tenant's own store. A settable
        # folder let any session aim every tenant's output at any directory
        # the console process can write (e.g. the audit-chain directory).
        "output_folder": str(_tenant_base(rec) / "videos"),
        "output_folder_editable": False,
        "tts_engines": list(_TTS_ENGINES),
        # What this host can actually do, so the panel can say so instead of a job failing later.
        "openai_configured": _openai_configured(),
        # The engine jobs really run with (always the CorvinOS chain since CorvinTV 1.8.0)
        "effective_tts_engine": _effective_tts_engine(s["tts_engine"]),
        # ... and its provider order on this host (say.py's provider_status: openai / edge / piper)
        "tts_chain": _native_tts_status(),
        "web_slides_available": web_slides["available"],
        # ... and why not: package_missing | browser_missing | install_running (POST /video/web-slides/install)
        "web_slides": web_slides,
        # Website capture (ADR-2249 D4): usable only when the switch is on AND an egress policy exists
        "capture_enabled": _capture_enabled(rec),
        "capture_policy_configured": _capture_egress_gate(rec.tenant_id) is not None,
        # ... and only on a host that can capture at all (Chrome, posix_spawn, own addresses known)
        "capture_host_problem": _capture_host_problem(),
    }


def _capture_host_problem() -> Optional[str]:
    """None when this host can capture, else the plugin's closed reason (no_browser | unsupported)."""
    try:
        return importlib.import_module(f"{_PLUGIN_PKG}.capture").host_support()
    except Exception:  # noqa: BLE001 - no capture module on this build
        return "unsupported"


# ── Jobs ─────────────────────────────────────────────────────────────────────

def _claude_bin() -> Optional[str]:
    """The claude CLI the console itself spawns (``CORVIN_CLAUDE_BIN`` pin, PATH, known install dirs,
    Windows shims), None when there is none."""
    pinned = (os.environ.get("CORVIN_CLAUDE_BIN") or "").strip()
    if pinned:
        return pinned if os.path.isfile(pinned) and os.access(pinned, os.X_OK) else None
    found = shutil.which("claude")
    if found:
        return found
    try:  # the same resolver the console chat spawns (known install dirs, nvm, Windows shims)
        import helper_model  # type: ignore  # bridges/shared, same import as chat_runtime
        cand = helper_model.resolve_claude_bin()
        return cand if os.path.isfile(cand) and os.access(cand, os.X_OK) else None
    except Exception:  # noqa: BLE001 - best effort
        return None


def _claude_cli_available() -> bool:
    return _claude_bin() is not None


_NO_CLAUDE_DETAIL = ("CorvinTV writes every storyboard with the native Claude Code engine, and no `claude` CLI "
                     "was found on this host. Install Claude Code, sign in once (`claude` in a terminal), and try again.")


def _storyboard_backend(tenant_id: str, chat_key: str, task: str) -> tuple:
    """Where the storyboard LLM calls go: ALWAYS this host's native Claude Code engine (the signed-in
    ``claude`` CLI the console already runs), CorvinTV 1.8.0. There is no other backend - no API-key
    path, no local model - and no fallback: a host without the CLI has the job refused here, before
    it starts (503, ``_NO_CLAUDE_DETAIL``), and a CLI that fails mid-job fails the job with the reason.
    The task text goes to api.anthropic.com, so the job needs the L35 egress gate AND the L34
    classification of the task under the ``claude_code`` engine; any refusal or doubt refuses it.
    The model is the console's routing decision for this tier (``model_selector.tier_model``).
    Sonnet, not Opus: on the real storyboard prompt both produced fully valid, equally varied
    template choices, Sonnet in ~14 s for ~$0.03 vs ~17-42 s for ~$0.06 (measured 2026-10-08,
    ADR-2238 amendment)."""
    if not _claude_cli_available():
        raise HTTPException(status_code=503, detail=_NO_CLAUDE_DETAIL)
    try:
        from spawn_gates import check_l34, check_l35  # type: ignore  # path set up by _spawn_gates
        refusal = check_l35("claude_code", tenant_id, channel="web", chat_key=chat_key)
        if refusal is None:
            refusal = check_l34("claude_code", tenant_id, prompt=task, persona="assistant",
                                channel="web", chat_key=chat_key)
        if refusal is not None:
            raise HTTPException(status_code=403, detail=refusal)
        import model_selector  # type: ignore  # bridges/shared, same import as chat_runtime
        return "claude_cli", model_selector.tier_model("sonnet")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — any doubt → the job is refused, never sent on unchecked
        logger.warning("video producer: storyboard backend check failed (%s) — job refused", type(e).__name__)
        raise HTTPException(status_code=503, detail="The storyboard route could not be checked; the job was not started") from e


# The gate must name the host the narration really goes to (ADR-2211): the engine id picks
# the host in egress_gate.DEFAULT_ENGINE_HOSTS and the floor in data_classification.
# "auto" (the CorvinOS chain) leads with OpenAI and may fall through to edge-tts, so both hosts must be
# admitted; Piper is local. "openai" stays as the measurement gate's key (_MEASURE_GATE_ENGINE).
_TTS_GATE_ENGINE = {"openai": "video_producer_openai", "auto": "video_producer_openai"}
_TTS_EXTRA_GATE_ENGINES = {"auto": ("video_producer_edge",)}


def _tts_egress_refusal(tts_engine: str, tenant_id: str, chat_key: str) -> Optional[str]:
    """Refusal text if an additional host the chosen engine may reach is not admitted, else None."""
    extra = _TTS_EXTRA_GATE_ENGINES.get(tts_engine, ())
    if not extra:
        return None
    from spawn_gates import check_l35  # type: ignore  # path set up by _spawn_gates

    for engine_id in extra:
        refusal = check_l35(engine_id, tenant_id, channel="web", chat_key=chat_key)
        if refusal is not None:
            return refusal
    return None


def _grounding_audit(tenant_id: str, event: str, details: Dict[str, Any]) -> bool:
    """Write a grounding decision to the tenant chain; False if it did not commit."""
    try:
        from .. import _bootstrap  # noqa: PLC0415
        from forge.security_events import write_event  # type: ignore[import-not-found]  # noqa: PLC0415

        write_event(_bootstrap.forge_paths.tenant_audit_chain(tenant_id), event,
                    details={"tenant_id": tenant_id, **details})
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("video producer: grounding audit write failed (%s)", type(e).__name__)
        return False


_audit = _grounding_audit  # same tenant-chain writer for every video_producer.* event


def _grounding_for_job(tenant_id: str, chat_key: str, job_id: str, task: str, backend: str,
                       tts_engine: str) -> tuple:
    """(pack, status) for a job — PLAN-0942 D1/D2/D7.

    The knowledge base and the code are the OPERATOR's: only the tenant the KB belongs
    to (``CORVIN_KB_TENANT``, default ``_default``) can get a pack. The plugin builds it;
    this host decides: per decision the L34 heuristic (secret/PII shapes) under every
    engine the text may reach, then the whole pack through L44 + capabilities + L34 at
    the declared class INTERNAL + L35. Released and refused packs are audited
    (ids, digest, size — never text) BEFORE the job may use them."""
    try:
        from ..kb_projection import kb_repo, kb_tenant  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return None, None
    if tenant_id != kb_tenant():
        return None, None
    try:
        g = importlib.import_module(f"{_PLUGIN_PKG}.grounding")
    except Exception:  # noqa: BLE001 — an older plugin without grounding
        return None, None
    if not g.is_candidate_task(task):
        return None, None
    kb = kb_repo()
    if kb is None:
        return None, {"status": "unavailable", "reason": "no_knowledge_base"}
    roots = [g.CodeRoot(_repo_root)]
    market = _repo_root.parent / "Corvin-Marketplace"
    if (market / ".git").exists():
        roots.append(g.CodeRoot(market, "Corvin-Marketplace/", ("plugins/buildin/",)))
    try:
        pack = g.build_pack(task, kb, roots, deadline_s=8.0)
    except Exception as e:  # noqa: BLE001
        logger.warning("video producer: grounding pack failed (%s)", type(e).__name__)
        return None, {"status": "unavailable", "reason": "pack_build_failed"}
    if pack is None:
        return None, None

    from spawn_gates import check_l34  # type: ignore  # path set up by _spawn_gates
    from .._spawn_gates import check_console_spawn_or_refusal  # noqa: PLC0415

    engines = ["claude_code", _TTS_GATE_ENGINE[tts_engine], *_TTS_EXTRA_GATE_ENGINES.get(tts_engine, ())]
    keep, dropped = [], []
    for sec in pack["sections"]:
        try:
            refused = any(check_l34(e, tenant_id, prompt=sec["text"], persona="assistant", channel="web",
                                    chat_key=chat_key) is not None for e in engines)
        except Exception:  # noqa: BLE001 — doubt drops the decision
            refused = True
        (dropped if refused else keep).append(sec["id"])
    base = {"job_id": job_id, "engines": ",".join(engines)}
    if not keep:
        _grounding_audit(tenant_id, "video_producer.grounding_refused",
                         {**base, "entity_ids": ",".join(dropped), "gate": "l34_per_decision"})
        return None, {"status": "refused", "reason": "l34"}
    pack = g.with_sections(pack, keep)
    text = g.render_pack(pack)
    digest = g.pack_digest(pack)[:16]
    for engine in engines:
        refusal = check_console_spawn_or_refusal(
            text, tenant_id=tenant_id, persona="assistant", channel="web", chat_key=chat_key,
            engine_id=engine, classification="INTERNAL",
        )
        if refusal is not None:
            _grounding_audit(tenant_id, "video_producer.grounding_refused",
                             {**base, "entity_ids": ",".join(keep), "pack_sha256": digest, "chars": len(text),
                              "gate": f"pack:{engine}"})
            return None, {"status": "refused", "reason": "pack_gate"}
    if not _grounding_audit(tenant_id, "video_producer.grounding_released",
                            {**base, "entity_ids": ",".join(keep), "dropped_ids": ",".join(dropped),
                             "pack_sha256": digest, "chars": len(text)}):
        return None, {"status": "unavailable", "reason": "audit_write_failed"}
    return pack, None


def _stored_openai_key() -> Optional[str]:
    """The OpenAI TTS key this console knows - RESOLVED, never exported. The process environment first
    (the two names the plugin reads; an operator's own export always wins), then the console's own store
    (Setup / BYOK: ``secrets.enc``, ``service.env``) through ``provider_keys.resolve_key``.

    Until 2026-10-21 the stored key was promoted into ``os.environ`` by a plain GET of the settings, and
    every later child process of the console - OS workers and their MCP servers included - inherited it
    (review PLG-05). It now reaches exactly one process, the video job, through ``_job_env``."""
    direct = (os.environ.get("CORVIN_TTS_OPENAI_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    if direct:
        return direct
    try:
        import provider_keys  # type: ignore[import-not-found]  # noqa: PLC0415 - bridges/shared, on sys.path

        return (provider_keys.resolve_key("tts_openai_api_key") or "").strip() or None
    except Exception:  # noqa: BLE001 - no store, no key: the edge-tts tier narrates
        return None


def _openai_configured() -> bool:
    """A TTS key is available to a job: in this process's environment or stored by the console itself."""
    return _stored_openai_key() is not None


def _job_env() -> Dict[str, str]:
    """The environment a video JOB process is spawned with (``ProcessJobRunner(env=...)``): the console's
    own, plus what only the job may have - the stored OpenAI TTS key under the name say.py reads (an
    export already in the environment is left as it is), the claude CLI the console resolved, pinned as
    ``CORVIN_CLAUDE_BIN`` so the job's storyboard calls run exactly the binary the console's own chat
    spawns (a service PATH often lacks it), and, on a host without a system ffmpeg, the console-local bin
    directory holding the bundled binary at the front of PATH. Nothing here is ever written to
    ``os.environ``; OS workers are spawned from the untouched console environment."""
    env = dict(os.environ)
    if not (env.get("CORVIN_TTS_OPENAI_KEY") or env.get("OPENAI_API_KEY")):
        key = _stored_openai_key()
        if key:
            env["CORVIN_TTS_OPENAI_KEY"] = key
    if not (env.get("CORVIN_CLAUDE_BIN") or "").strip():
        claude = _claude_bin()
        if claude:
            env["CORVIN_CLAUDE_BIN"] = claude
    bin_dir = _ffmpeg_bin_dir()
    if bin_dir is not None:
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    return env


def _effective_tts_engine(tts_engine: str) -> str:
    """The engine a job really runs with: the CorvinOS TTS chain ("auto") whatever an older record
    stored - "openai"/"gtts" were CorvinTV's own engines before 1.8.0 and no longer exist."""
    return "auto"


def _native_tts_status() -> Dict[str, Any]:
    """The CorvinOS TTS chain on this host: its provider order and each provider's readiness
    (say.py ``provider_status``, configuration only - no network), {} when it cannot be read."""
    try:
        from .. import native_tts  # noqa: PLC0415

        return {"order": list(native_tts.AUTO_CHAIN), "pinned": native_tts.pinned_provider(),
                "providers": {k: {"ready": bool(v.get("ready")), "detail": str(v.get("detail") or "")[:120]}
                              for k, v in native_tts.status().items()}}
    except Exception:  # noqa: BLE001 - the panel must render
        return {}


# Microsoft changed the Read-Aloud handshake: edge-tts < 7.3.1 gets HTTP 403 and produces no
# audio (measured 2026-10-17 with 7.2.8), so an importable but old package is NOT a working one.
_EDGE_TTS_MIN = (7, 3, 1)


def _edge_tts_current() -> bool:
    """edge-tts is importable AND new enough to still be accepted by the service."""
    if importlib.util.find_spec("edge_tts") is None:
        return False
    try:
        from importlib.metadata import version  # noqa: PLC0415

        parts = tuple(int(p) for p in re.findall(r"\d+", version("edge-tts"))[:3])
    except Exception:  # noqa: BLE001 - unknown version: treat as current, the chain still falls through
        return True
    return parts >= _EDGE_TTS_MIN


def _ensure_edge_tts() -> bool:
    """edge-tts importable and current? The package is installed by bootstrap.sh / install.sh
    (``edge-tts>=7.3.1`` is pinned in pyproject and uv.lock). Until 2026-10-21 this function ran
    an unpinned ``pip install --upgrade`` from the public index inside the request that found it
    missing — a supply-chain and availability hazard (up to six minutes blocking on a blackholed
    network). A missing or outdated package is now reported with the command to run, never run."""
    return _edge_tts_current()


def _playwright_browsers_dir() -> Path:
    """Where Playwright keeps its browser builds on this host (the same rules as Playwright itself)."""
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env == "0":  # browsers live inside the package
        import playwright  # type: ignore[import-not-found]  # noqa: PLC0415

        return Path(playwright.__file__).resolve().parent / "driver" / "package" / ".local-browsers"
    if env:
        return Path(env)
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "ms-playwright"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def _playwright_chromium_dirs() -> Optional[List[str]]:
    """The browser directories THIS playwright package launches (``chromium_headless_shell-<rev>``, ``chromium-<rev>``),
    from its own ``browsers.json``; None when that cannot be read."""
    import json  # noqa: PLC0415

    try:
        import playwright  # type: ignore[import-not-found]  # noqa: PLC0415

        spec = Path(playwright.__file__).resolve().parent / "driver" / "package" / "browsers.json"
        revs = {b["name"]: str(b["revision"]) for b in json.loads(spec.read_text(encoding="utf-8"))["browsers"]}
        return [f"{name.replace('-', '_')}-{revs[name]}" for name in ("chromium-headless-shell", "chromium")
                if name in revs]
    except Exception:  # noqa: BLE001
        return None


def _chromium_build_present() -> bool:
    """The Chromium build THIS playwright package launches is on disk. The package alone used to be reported as
    "available": on an install whose browser download had failed (the installer's step 8b is fail-soft) the panel
    said yes while every slide silently fell back to the classic slide. So did any ``chromium*`` directory - also one
    left behind by an older playwright: after a playwright upgrade (1243 on disk, 1248 wanted, 2026-10-19) every
    slide degraded."""
    try:
        base = _playwright_browsers_dir()
        wanted = _playwright_chromium_dirs()
        if not wanted:
            return any(p.is_dir() and p.name.startswith("chromium") for p in base.iterdir())
        return (base / wanted[0]).is_dir()
    except (OSError, ImportError):
        return False


def _web_slides_state() -> Dict[str, Any]:
    """What the panel shows: ``{"available": bool, "reason": None | "package_missing" | "browser_missing" |
    "install_running"}``. Animated web slides need the ``playwright`` package AND its Chromium build. A probe,
    nothing more: until 2026-10-21 a missing build started a ~150 MB ``playwright install`` thread from every GET
    that found it - offline, an 1800 s subprocess per console restart (review PLG-11). Installing the browser is
    the operator's explicit action: ``POST /video/web-slides/install``."""
    if importlib.util.find_spec("playwright") is None:
        return {"available": False, "reason": "package_missing"}
    if _chromium_build_present():
        return {"available": True, "reason": None}
    with _chromium_install_lock:
        running = bool(_chromium_install["running"])
    return {"available": False, "reason": "install_running" if running else "browser_missing"}


def _web_slides_available() -> bool:
    return bool(_web_slides_state()["available"])


_BROWSER_OK_TTL_S = 600.0
_browser_ok_at: Optional[float] = None  # when the launch probe last succeeded in this process


def _browser_problem(pillow_ok: bool) -> Optional[str]:
    """Why no job that draws in Chromium can run on this host, or None. Asked before a job exists: the job's own
    preflight finds the same thing only after it was accepted. ``pillow_ok``: the mode has a plain-slide form, so the
    operator's opt-in (``CORVINTV_ALLOW_PILLOW``) lets it pass. The files first (cheap, exact reasons), then the plugin's
    real launch probe (a success is reused for ten minutes); a probe that merely timed out on a busy host is no proof."""
    env = None
    try:
        env = importlib.import_module(f"{_PLUGIN_PKG}.environment")
    except ImportError:  # a plugin build older than its own host check
        pass
    if pillow_ok and env is not None and env.pillow_allowed():
        return None
    reason = _web_slides_state()["reason"]
    if reason == "package_missing":
        return ("the playwright package, which is not installed in the console environment "
                f"({sys.executable} -m pip install playwright, then {sys.executable} -m playwright install chromium)")
    if reason == "install_running":
        return "the Chromium browser, which is being installed right now; try again in a few minutes"
    if reason is not None:
        return ("the Chromium browser, which is not installed on this host. Install it in CorvinTV's Settings, or run "
                f"{sys.executable} -m playwright install chromium")
    if env is None:
        return None
    global _browser_ok_at
    if _browser_ok_at is not None and time.monotonic() - _browser_ok_at < _BROWSER_OK_TTL_S:
        return None
    res = env.ensure_chromium(repair=False)  # explicit: older plugin builds download by default, unaudited
    if res.get("ok"):
        _browser_ok_at = time.monotonic()
        return None
    if res.get("timed_out"):
        return None
    return (f"a working Chromium browser, but it does not start on this host: {str(res.get('reason') or 'unknown reason')[:300]}. "
            f"Try {sys.executable} -m playwright install --with-deps chromium")


# The one Chromium install this console may be running: never two at once, never from a GET.
_chromium_install: Dict[str, Any] = {"running": False, "started_at": None, "last_outcome": None}
_chromium_install_lock = threading.Lock()
_PLAYWRIGHT_DOWNLOAD_HOST = "cdn.playwright.dev"
_DOWNLOAD_PROBE_TIMEOUT_S = 3.0


def _playwright_download_host() -> str:
    """Where ``playwright install`` fetches from: Playwright's own ``PLAYWRIGHT_DOWNLOAD_HOST`` override (a URL
    or a bare host) when set, else its CDN."""
    raw = (os.environ.get("PLAYWRIGHT_DOWNLOAD_HOST") or "").strip()
    if raw:
        host = urlsplit(raw if "://" in raw else "https://" + raw).hostname
        if host:
            return host
    return _PLAYWRIGHT_DOWNLOAD_HOST


def _download_host_reachable() -> bool:
    """A short TCP connect to the download host: offline, the install is refused up front instead of a
    subprocess that gives up after 1800 s. Not a gate on what the install then downloads."""
    try:
        with socket.create_connection((_playwright_download_host(), 443), timeout=_DOWNLOAD_PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


def _start_chromium_install(tenant_id: str) -> bool:
    """``playwright install chromium chromium-headless-shell`` in a daemon thread, one at a time; its end is
    recorded as ``video_producer.web_slides_install_finished`` (ok | failed, duration, error class). False when
    an install is already running. Until it lands, slides use the classic renderer, which the panel says."""
    with _chromium_install_lock:
        if _chromium_install["running"]:
            return False
        _chromium_install.update(running=True, started_at=time.monotonic(), last_outcome=None)

    def _run() -> None:
        cmd = [sys.executable, "-m", "playwright", "install", "chromium", "chromium-headless-shell"]
        outcome, error_class = "ok", None
        try:
            # deadline-exempt: operator-requested, runs in the background thread
            subprocess.run(cmd, check=True, timeout=1800, capture_output=True)
            logger.info("video producer: Playwright Chromium installed")
        except Exception as e:  # noqa: BLE001
            outcome, error_class = "failed", type(e).__name__
            logger.warning("video producer: Playwright Chromium install failed (%s)", error_class)
        finally:
            # recorded BEFORE the state is released: the install is not over until the chain says so
            with _chromium_install_lock:
                started = _chromium_install["started_at"] or time.monotonic()
            details: Dict[str, Any] = {"outcome": outcome, "duration_s": round(time.monotonic() - started, 1)}
            if error_class:
                details["error_class"] = error_class
            _audit(tenant_id, "video_producer.web_slides_install_finished", details)
            with _chromium_install_lock:
                _chromium_install.update(running=False, last_outcome=outcome)

    threading.Thread(target=_run, daemon=True, name="vp-chromium-install").start()
    return True


# The console-local directory holding the bundled ffmpeg under the name the plugin calls, once made.
_ffmpeg_bin: Optional[Path] = None


def _ffmpeg_bin_dir() -> Optional[Path]:
    """``<corvin_home>/bin`` with ``ffmpeg`` -> the static binary of the ``imageio-ffmpeg`` wheel, for a host whose
    PATH has no ffmpeg; None when the system has one or the wheel is not installed. The home comes from
    ``core.paths.tenant.corvin_home()`` (CORVIN_HOME, else the repo-local root, else ``~/.corvin``), never composed
    from the environment here. A dangling link (the wheel was removed) or one pointing at an older wheel is
    replaced - ``exists()`` is False for a dangling symlink, so the old code's ``symlink`` raised and its fallback
    copied the binary onto the link. The directory is put on the JOB's PATH by ``_job_env``; the console's own PATH
    is never touched by a request (review PLG-11)."""
    global _ffmpeg_bin
    if shutil.which("ffmpeg"):
        return None
    if _ffmpeg_bin is not None and shutil.which("ffmpeg", path=str(_ffmpeg_bin)):
        return _ffmpeg_bin
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]  # noqa: PLC0415
        from core.paths.tenant import corvin_home  # noqa: PLC0415

        exe = Path(imageio_ffmpeg.get_ffmpeg_exe())
        shim_dir = corvin_home() / "bin"
        shim_dir.mkdir(parents=True, exist_ok=True)
        shim = shim_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if shim.is_symlink() and (not shim.exists() or shim.resolve() != exe.resolve()):
            shim.unlink()
        if not shim.exists():
            try:
                os.symlink(exe, shim)
            except (OSError, NotImplementedError, AttributeError):
                shutil.copy2(exe, shim)
                shim.chmod(0o755)
        if not shutil.which("ffmpeg", path=str(shim_dir)):
            return None
        _ffmpeg_bin = shim_dir
        return shim_dir
    except Exception as e:  # noqa: BLE001
        logger.warning("video producer: bundled ffmpeg unavailable (%s)", type(e).__name__)
        return None


def _ensure_ffmpeg() -> bool:
    """A job can call a bare ``ffmpeg``: the system has one on PATH, or the bundled one is in the directory
    ``_job_env`` puts at the front of the job's PATH."""
    return bool(shutil.which("ffmpeg")) or _ffmpeg_bin_dir() is not None


def _missing_runtime_dependencies(tts_engine: str = "auto") -> List[str]:
    """What a job needs on THIS host that is not there: a narration voice of the CorvinOS TTS
    chain (say.py with at least one ready provider: an OpenAI key, a current edge-tts, or Piper
    with a voice model), Pillow (classic slides) and ffmpeg (assembly). The plugin runs inside the
    console process, so a marketplace install cannot add Python packages to it — better a
    named refusal now than a job that dies 40 s in. The browser depends on the job's mode and is
    checked separately (``_browser_problem``).
    ffmpeg falls back to the bundled imageio-ffmpeg binary; edge-tts is never installed from here
    (see ``_ensure_edge_tts``), a missing or outdated one is named with its install command."""
    missing: List[str] = []
    providers = (_native_tts_status().get("providers") or {})
    ready = {name for name, p in providers.items() if p.get("ready")}
    if "edge" in ready and not _ensure_edge_tts():
        ready.discard("edge")  # importable but older than 7.3.1: Microsoft answers 403
    if not providers:
        missing.append("the CorvinOS TTS chain (corvin_operator/voice/scripts/say.py) - reinstall CorvinOS")
    elif not ready:
        missing.append("a narration voice of the CorvinOS TTS chain: an OpenAI TTS key, edge-tts "
                       "(pip install 'edge-tts>=7.3.1' into the console environment) or a Piper voice model")
    if importlib.util.find_spec("PIL") is None:
        missing.append("Pillow (pip install 'Pillow>=10.0.0' into the console environment)")
    if not _ensure_ffmpeg():
        missing.append("ffmpeg (system binary on PATH, or pip install 'imageio-ffmpeg>=0.5.1' into the console environment)")
    return missing


# ── Revisions, sources, attachments ──────────────────────────────────────────

def _vjs():
    """The host's job-store module (``corvin_operator/bridges/shared/video_job_store.py``): the two
    sidecars (owners, revisions) under one locked read-modify-write, a job's files, its deletion and
    the store's size. The GDPR erasure layer ``L-video-producer`` uses the same module, so a job is
    deleted the same way by the operator and by an Art. 17 request (ADR-2247 R3)."""
    import video_job_store  # type: ignore[import-not-found]  # noqa: PLC0415 - bridges/shared, on sys.path

    return video_job_store


def _revisions(rec) -> Dict[str, str]:
    """job id -> the job it revises (tenant-scoped sidecar; the plugin's job record is untouched)."""
    return {k: v for k, v in _vjs().read_map(_tenant_base(rec), _vjs().REVISIONS_FILE).items()
            if _JOB_ID_RE.match(v)}


def _record_revision(rec, job_id: str, base_job_id: str) -> None:
    _vjs().record_revision(_tenant_base(rec), job_id, base_job_id)


def _job_owner(rec) -> str:
    """The principal that creates a job, as written to ``owners.json`` and matched by the erasure
    layer. The console has no per-user login today: the only live login is local-login, the tenant's
    owner (tier ``owner``), so a console job belongs to ``console-owner:<tenant>``. The first
    credential login that gets built must name its user here. Never a name, never an e-mail."""
    return f"console-owner:{rec.tenant_id}"


# ── Storage quota (ADR-2247 R3) ──────────────────────────────────────────────
# Per tenant, from tenant.corvin.yaml ``spec.video_producer.storage_quota_gb`` (default 5). The whole
# store counts (records, videos, styles). A new job is refused while the store is at or above it.
_DEFAULT_QUOTA_GB = 5.0
_MAX_QUOTA_GB = 100_000.0


def _storage_quota_gb(tenant_id: str) -> float:
    from core.paths.tenant import tenant_home  # noqa: PLC0415

    path = tenant_home(tenant_id) / "global" / "tenant.corvin.yaml"
    try:
        if not path.is_file():
            return _DEFAULT_QUOTA_GB
        import yaml  # noqa: PLC0415

        spec = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("spec") or {}
        raw = (spec.get("video_producer") or {}).get("storage_quota_gb") if isinstance(spec, dict) else None
    except Exception as e:  # noqa: BLE001 - an unreadable file must not lift the quota
        logger.warning("video producer: tenant config unreadable (%s); default storage quota", type(e).__name__)
        return _DEFAULT_QUOTA_GB
    if raw is None:
        return _DEFAULT_QUOTA_GB
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not (0 < raw <= _MAX_QUOTA_GB):
        logger.warning("video producer: spec.video_producer.storage_quota_gb is not a positive number; default used")
        return _DEFAULT_QUOTA_GB
    return float(raw)


def _storage(rec) -> Dict[str, Any]:
    quota_gb = _storage_quota_gb(rec.tenant_id)
    quota = int(quota_gb * 1024 ** 3)
    used = _vjs().store_usage_bytes(_tenant_base(rec))
    return {"used_bytes": used, "quota_bytes": quota, "quota_gb": quota_gb, "full": used >= quota}


def _fmt_size(n: int) -> str:
    if n < 1024 ** 2:
        return f"{n / 1024:.0f} KB"
    if n < 1024 ** 3:
        return f"{n / 1024 ** 2:.2f} MB"
    return f"{n / 1024 ** 3:.2f} GB"


_SKILL_ID = "os.video_producer"

# ADR-0534: a rating is accepted only for a skill that really ran in the last 24 h (reality check
# against the tenant's own `skill_executed` learning events). A production is an execution, so the
# host records one when the job reaches an end state - the job's own record is the ground truth,
# never the start (a job that never ran must not make feedback valid). The plugin cannot do it: it
# has no access to the learning store, and in process mode it is a different process.
_EXEC_POLL_S = 2.0
_EXEC_WATCH_MAX_S = 3 * 3600
_FEEDBACK_WINDOW_S = 24 * 3600


def _write_execution_event(tenant_id: str, job, meta: Optional[dict]) -> Optional[str]:
    from core.learning.event_store import EventStore  # noqa: PLC0415
    from core.learning.learning_events import EventType, LearningEvent  # noqa: PLC0415
    from core.paths.tenant import tenant_home  # noqa: PLC0415

    meta = meta if isinstance(meta, dict) else {}
    started, done = getattr(job, "started_at", None), getattr(job, "completed_at", None)
    seconds = round((done - started).total_seconds(), 1) if started and done else None
    event = LearningEvent.create(
        event_type=EventType.SKILL_EXECUTED,
        skill_id=_SKILL_ID,
        tenant_id=tenant_id,
        # ids, counts and enums only - never the task text, narration or an error message
        signal={"task_id": job.id, "status": job.status, "seconds": seconds,
                "output": {"job_id": job.id, "status": job.status, "scenes": meta.get("scenes"),
                           "language": meta.get("language"), "tts_provider": meta.get("tts_provider_used")}},
        lom="corvin_console.routes.video_producer_api:_record_job_execution",
    )
    return EventStore(tenant_home(tenant_id), tenant_id=tenant_id).write_event(event)


def _record_job_execution(tenant_id: str, job_id: str, storage_base: str,
                           template_id: Optional[str] = None, model_name: Optional[str] = None) -> None:
    """Wait for the job to end, then record that the Video Producer ran (audit-first). Runs on its
    own daemon thread: it must outlive the request's event loop (a test client closes that loop with
    the request) and it is bound to the host process exactly like the job it watches."""
    try:
        storage = _get_storage(storage_base)
        deadline = time.monotonic() + _EXEC_WATCH_MAX_S
        job = None
        while time.monotonic() < deadline:
            job = storage.get_job(job_id)
            if job is None:
                return  # deleted (DELETE /jobs/{id} or an erasure): nothing left to record
            if job.status in _TERMINAL:
                break
            time.sleep(_EXEC_POLL_S)
        else:
            logger.warning("[%s] job did not end within the watch window; no execution recorded", job_id)
            return
        try:
            _audit_job_end(tenant_id, job, storage, "watcher")
        except Exception as e:  # noqa: BLE001 - best-effort: the learning record below still runs
            logger.error("[%s] lifecycle record failed (%s)", job_id, type(e).__name__)
        out = storage.get_video_output(job_id)
        if job.status == "complete" and getattr(job, "project_id", None) and getattr(job, "video_slug", None):
            try:
                _file_job_into_project(tenant_id, job, out, template_id, model_name)
            except Exception as e:  # noqa: BLE001 - the tenant's own copy is unaffected either way
                logger.error("[%s] could not file the video into project %s (%s)", job_id, job.project_id, type(e).__name__)
        ref = _write_execution_event(tenant_id, job, getattr(out, "metadata", None))
        if not ref:
            logger.error("[%s] execution event not recorded: feedback for this job will be refused", job_id)
    except Exception as e:  # noqa: BLE001 - never takes the host down; the cost is a refused rating
        logger.error("[%s] execution event not recorded (%s)", job_id, type(e).__name__)


def _file_job_into_project(tenant_id: str, job, out, template_id: Optional[str], model_name: Optional[str]) -> None:
    """CONCEPT-0147 D2/D4/D5: copy a project-bound job's finished video (and poster, if rendered) into
    the project's own repository and record its provenance. Best-effort and never raises past its
    caller: the tenant's own copy (``out.video_path``) exists either way, so a failure here costs the
    project filing, never the video itself."""
    from .. import projects_service as _proj  # noqa: PLC0415

    if out is None or not out.video_path:
        logger.error("[%s] job completed with no video output; nothing to file into project %s", job.id, job.project_id)
        return
    video_path = Path(out.video_path)
    if not video_path.is_file():
        logger.error("[%s] recorded video_path does not exist on disk; nothing to file", job.id)
        return
    poster_path = None
    for name in ("scene_001.png", "scene_000.png"):
        cand = video_path.parent / "scenes" / name
        if cand.is_file():
            poster_path = cand
            break
    lang = str((out.metadata or {}).get("language") or "en")
    result = _proj.file_produced_video(
        tenant_id, job.project_id, job.video_slug,
        video_src=video_path, poster_src=poster_path, lang=lang,
        template_id=template_id or "standard", job_id=job.id,
        source_ref=f"CorvinTV job {job.id}", model_names=[model_name] if model_name else [],
    )
    if not result.get("filed"):
        logger.warning("[%s] video not filed into project %s: %s", job.id, job.project_id, result.get("reason"))
    elif result.get("warn_large"):
        logger.warning("[%s] video filed into project %s at %.1f MB (above the 25 MB guidance)",
                        job.id, job.project_id, result.get("size_bytes", 0) / 1e6)


def _watch_job_execution(tenant_id: str, job_id: str, storage_base: str,
                          template_id: Optional[str] = None, model_name: Optional[str] = None) -> None:
    threading.Thread(target=_record_job_execution, args=(tenant_id, job_id, storage_base, template_id, model_name),
                     name=f"vp-exec-{job_id}", daemon=True).start()


# ── Job lifecycle audit (ADR-2247 R2b) ───────────────────────────────────────
# The HOST writes video_producer.job_started|completed|failed|cancelled|degraded to the tenant's
# chain from what it observes: the runner accepted the job, the job's record became terminal (the
# record is written by the job process or by the runner's reaper - the host only reads it), the
# job's own report.json, and the closed reason vocabulary of the store. The plugin never gets audit
# access. Ids, counts, durations and closed enums only - never the task, a narration or a message.
# Best-effort, unlike the grounding events: a chain write that does not commit is logged and counted
# (``lifecycle_audit_failures`` in /video/overview) and never stops or fails a video.
_LIFECYCLE_REASONS = frozenset({"interrupted", "cancelled", "child_exit", "budget", "job_error", "start_failed"})
_LIFECYCLE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:+\-]{1,64}$")
_LIFECYCLE_MAX_REPORT_BYTES = 128 * 1024
_LIFECYCLE_SEEN_MAX = 4096
_lifecycle_lock = threading.Lock()
# (tenant, job) pairs whose terminal record THIS process wrote: one terminal event per job
_lifecycle_terminal: "collections.OrderedDict[tuple, str]" = collections.OrderedDict()
_lifecycle_failures = 0


def _lifecycle_audit(tenant_id: str, event: str, details: Dict[str, Any]) -> bool:
    global _lifecycle_failures
    ok = _audit(tenant_id, event, {k: v for k, v in details.items() if v is not None})
    if not ok:
        with _lifecycle_lock:
            _lifecycle_failures += 1
        logger.error("[%s] lifecycle record %s not written to the chain (counted; the job is unaffected)",
                     details.get("job_id"), event)
    return ok


def lifecycle_audit_failures() -> int:
    with _lifecycle_lock:
        return _lifecycle_failures


def _claim_terminal(tenant_id: str, job_id: str, event: str) -> Optional[str]:
    """Reserve the one terminal record of a job. Returns None when the claim is new, else the event
    an earlier observer already wrote."""
    key = (tenant_id, job_id)
    with _lifecycle_lock:
        prev = _lifecycle_terminal.get(key)
        if prev is not None:
            return prev
        _lifecycle_terminal[key] = event
        while len(_lifecycle_terminal) > _LIFECYCLE_SEEN_MAX:
            _lifecycle_terminal.popitem(last=False)
    return None


def _lc_token(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _LIFECYCLE_TOKEN_RE.match(value) else None


def _lc_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _report_facts(storage, job_id: str) -> Dict[str, Any]:
    """Numbers and closed identifiers from the job's own report.json (schema 1). A missing,
    oversized or malformed report gives nothing - never an exception, never text."""
    import json  # noqa: PLC0415

    path = Path(storage.videos_dir) / job_id / "report.json"
    try:
        if path.is_symlink() or path.stat().st_size > _LIFECYCLE_MAX_REPORT_BYTES:
            return {}
        rep = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(rep, dict) or rep.get("job_id") != job_id:
        return {}
    scenes = [s for s in rep.get("scenes") or [] if isinstance(s, dict)]
    degr = [d for d in rep.get("degradations") or [] if isinstance(d, dict)]
    verdicts = {s.get("verdict") for s in rep.get("signals") or [] if isinstance(s, dict)}
    verdict = next((v for v in ("fail", "warn", "pass") if v in verdicts), None)
    tiers = sorted({t for t in (_lc_token(s.get("tts_tier")) for s in scenes) if t})
    kinds = sorted({k for k in (_lc_token(d.get("kind")) for d in degr) if k})
    ds = rep.get("degraded_scenes") if isinstance(rep.get("degraded_scenes"), dict) else {}
    total = rep.get("total_seconds")
    return {
        "plugin_version": _lc_token(rep.get("plugin_version")),
        "scene_count": len(scenes),
        "web_scenes": sum(1 for s in scenes if s.get("renderer") == "web"),
        "pillow_scenes": sum(1 for s in scenes if s.get("renderer") == "pillow"),
        "tts_tiers": ",".join(tiers) or None,
        "degradation_count": len(degr),
        "degraded_scenes": _lc_int(ds.get("n")),
        "degradation_kinds": ",".join(kinds) or None,
        "verdict": verdict,
        "failed_stage": _lc_token(rep.get("failed_stage")),
        "error_class": _lc_token(rep.get("error_class")),
        "report_seconds": round(float(total), 1) if isinstance(total, (int, float)) and not isinstance(total, bool) else None,
    }


def _audit_job_end(tenant_id: str, job, storage, observed_by: str) -> Optional[str]:
    """Write the one terminal lifecycle record of ``job`` (its record is terminal). Returns the event
    written, or None when another observer had already written it."""
    status = getattr(job, "status", None)
    if status not in _TERMINAL:
        return None
    event = {"complete": "video_producer.job_completed", "cancelled": "video_producer.job_cancelled"}.get(
        status, "video_producer.job_failed")
    prev = _claim_terminal(tenant_id, job.id, event)
    if prev is not None and (prev == event or status == "cancelled"):
        return None  # the cancel route already recorded this end
    reason = getattr(job, "reason", None)
    if status == "error":
        reason = reason if reason in _LIFECYCLE_REASONS else "job_error"
    elif status == "cancelled":
        reason = "cancelled"
    else:
        reason = None
    facts = _report_facts(storage, job.id)
    started, done = getattr(job, "started_at", None), getattr(job, "completed_at", None)
    duration = round((done - started).total_seconds(), 1) if started and done else facts.get("report_seconds")
    details = {"job_id": job.id, "runner": _JOB_RUNNER, "status": status, "reason": reason,
               "duration_s": duration, "observed_by": observed_by,
               **{k: v for k, v in facts.items() if k not in ("report_seconds", "degradation_kinds")}}
    _lifecycle_audit(tenant_id, event, details)
    _finish_capture_record(tenant_id, job, storage)
    if status == "complete" and facts.get("degradation_count"):
        _lifecycle_audit(tenant_id, "video_producer.job_degraded", {
            "job_id": job.id, "degradation_count": facts["degradation_count"],
            "degraded_scenes": facts.get("degraded_scenes"), "scene_count": facts.get("scene_count"),
            "degradation_kinds": facts.get("degradation_kinds"), "verdict": facts.get("verdict")})
    return event


def _drain_interrupted(tenant_id: str, storage) -> int:
    """Audit every job the store's first open in this process closed as ``interrupted`` (its console
    died mid-job). ``take_interrupted_ids`` hands each id out once, so a job gets exactly one record."""
    take = getattr(storage, "take_interrupted_ids", None)
    if take is None:  # an installed plugin older than R2b
        return 0
    n = 0
    for job_id in take():
        if not _JOB_ID_RE.match(str(job_id)) or _claim_terminal(tenant_id, job_id, "video_producer.job_failed"):
            continue
        job = storage.get_job(job_id)
        started, done = getattr(job, "started_at", None), getattr(job, "completed_at", None)
        _lifecycle_audit(tenant_id, "video_producer.job_failed", {
            "job_id": job_id, "runner": _JOB_RUNNER, "status": "error", "reason": "interrupted",
            "observed_by": "boot",
            "duration_s": round((done - started).total_seconds(), 1) if started and done else None})
        n += 1
    return n


def audit_interrupted_jobs() -> int:
    """At host start: open every tenant's existing video store once, which closes the jobs a killed
    console left running, and audit each one (``job_failed reason=interrupted``). Both hosts call this
    at boot (``start_boot_audit``) - not lazily on the first route, which would leave the record
    unwritten until somebody opened the panel. Returns the number of records written."""
    from core.paths.tenant import corvin_home, tenant_home  # noqa: PLC0415

    root = corvin_home() / "tenants"
    if not root.is_dir():
        return 0
    n = 0
    for d in sorted(root.iterdir()):
        base = d / "video_producer"
        if not (base / "jobs").is_dir():
            continue  # never create a store for a tenant that has none
        try:
            tenant_id = d.name
            if tenant_home(tenant_id).resolve() != d.resolve():  # validates the id
                continue
            # F3: only a tenant that has the plugin enabled loads it; a disabled tenant's interrupted jobs
            # are closed and audited by the first store open after it enables the plugin again (_store)
            if not _ensure_plugin(tenant_id) or not _get_storage:
                continue
            n += _drain_interrupted(tenant_id, _get_storage(str(base)))
        except Exception as e:  # noqa: BLE001 - one tenant's damaged store must not stop the others
            logger.warning("video producer: boot lifecycle audit skipped a tenant (%s)", type(e).__name__)
    return n


def start_boot_audit() -> None:
    """Run ``audit_interrupted_jobs`` on a daemon thread: a held job lock costs the store open up to
    the plugin's INTERRUPT_GRACE_S, which must not delay the host's start."""
    def _run() -> None:
        try:
            n = audit_interrupted_jobs()
            if n:
                logger.warning("video producer: %d interrupted job(s) closed and audited at start", n)
        except Exception as e:  # noqa: BLE001
            logger.warning("video producer: boot lifecycle audit failed (%s)", type(e).__name__)

    threading.Thread(target=_run, name="vp-boot-audit", daemon=True).start()


def _feedback_refusal_detail(job) -> str:
    """Why a rating was not recorded, as far as the host can tell."""
    done = getattr(job, "completed_at", None)
    if done is not None and (datetime.now() - done).total_seconds() > _FEEDBACK_WINDOW_S:
        return "This video was produced more than 24 hours ago; ratings are only accepted for recent productions"
    if getattr(job, "status", None) not in _TERMINAL:
        return "Rate a video once it has been produced"
    return "Feedback could not be recorded"


_LANG_NAMES = {"de": "German", "en": "English"}

# One tenant cannot fill the host's job workers (three, shared by every tenant) or queue without
# bound, each job spending TTS money (review 2026-10-10).
_MAX_ACTIVE_JOBS_PER_TENANT = 2
_ACTIVE_JOBS_LOCK = threading.Lock()
_TERMINAL = frozenset({"complete", "error", "cancelled"})


# Jobs this process is starting right now: saved, not yet accepted by the runner.
_STARTING: set = set()
# How long an unowned job record must have been untouched before it counts as abandoned. Only another console process on
# the same store can be inside this window; this one is covered by ``_STARTING``.
_ORPHAN_GRACE_S = 60.0


def _runner_owns(job_id: str) -> bool:
    """A runner of this process has the job (running or queued), or cannot say - then it is left alone."""
    for getter in [get_runner, *_RETIRED_RUNNER_GETTERS]:
        runner = getter() if getter else None
        if runner is None:
            continue
        ask = getattr(runner, "is_job_running", None)
        if ask is None or ask(job_id):
            return True
    return False


def _is_orphan(tenant_id: str, storage, job) -> bool:
    """An open job that nothing will ever finish: no runner has it, no process holds its lock, and its record has not
    been written for the grace period."""
    from core.paths.tenant import tenant_home  # noqa: PLC0415

    if job is None or job.status in _TERMINAL or job.id in _STARTING or _runner_owns(job.id):
        return False
    if _vjs().job_is_live(tenant_home(tenant_id) / "video_producer", job.id):
        return False
    try:
        return time.time() - (Path(storage.jobs_dir) / f"{job.id}.json").stat().st_mtime >= _ORPHAN_GRACE_S
    except OSError:
        return False


def _close_unowned(tenant_id: str, storage, job_id: str, *, cancelled: bool = False):
    """End a job nobody runs, through the store's one write path (a record that turned terminal meanwhile stays as it
    is), and record the end. Returns the stored job."""
    def _end(j) -> None:
        j.status = "cancelled" if cancelled else "error"
        j.error_message = "Cancelled." if cancelled else "The production of this video was never started or was cut off."
        j.completed_at = datetime.now()

    before = storage.get_job(job_id)
    if before is None:
        return None
    reason = "cancelled" if cancelled else ("start_failed" if before.status == "pending" else "interrupted")
    job, _applied = storage.advance_job(job_id, _end, reason=reason)
    drop = getattr(storage, "drop_intermediate_frames", None)
    if job is not None and job.status != "complete" and drop is not None:
        drop(job_id)
    if job is not None:
        _audit_job_end(tenant_id, job, storage, "route")
    return job


def _recover_orphans(tenant_id: str, storage) -> int:
    """Close every orphan of the store, so that it neither blocks new videos nor shows as being produced."""
    n = 0
    for job in storage.list_jobs(limit=1_000_000):
        try:
            if _is_orphan(tenant_id, storage, job):
                logger.warning("[%s] no process produces this open job; closed", job.id)
                _close_unowned(tenant_id, storage, job.id)
                n += 1
        except Exception as e:  # noqa: BLE001 - one damaged job must not block the others
            logger.error("[%s] abandoned job not closed (%s)", job.id, type(e).__name__)
    return n


def _active_job_count(storage) -> int:
    return sum(n for status, n in storage.count_by_status().items() if status not in _TERMINAL)


def _revision_brief(base_job, instruction: str, lang: Optional[str] = None) -> str:
    """The task text of a revision: the previous storyboard plus the change request. ``lang`` is the
    base video's measured narration language (its output metadata); it is named, not left implied."""
    sb = getattr(base_job, "storyboard", None)
    scenes = list(getattr(sb, "scenes", None) or [])
    if not scenes:
        raise HTTPException(status_code=409, detail="The video to revise has no storyboard")
    lines = []
    for i, sc in enumerate(scenes, 1):
        narr = " ".join((getattr(sc, "narration_text", "") or "").split())[:_SCENE_NARRATION_CHARS]
        lines.append(f"Scene {i} [{getattr(sc, 'template', None) or getattr(sc, 'kind', '')}]: {narr}")
    return (
        "REVISION OF AN EXISTING VIDEO. Produce the video again with the change request applied. Keep every scene "
        "the request does not touch (same template, same content, same narration) and keep the narration language "
        "of the current storyboard; change only what is asked.\n"
        + (f"Narration language: {_LANG_NAMES[lang]} - every scene, also the changed ones.\n" if lang in _LANG_NAMES else "")
        +
        f"Original task: {' '.join((base_job.task or '').split())[:1500]}\n"
        "Current storyboard:\n" + "\n".join(lines) + "\n"
        f"Change request: {instruction}"
    )


def _sources_block(sources) -> str:
    if not sources:
        return ""
    if sum(len(x.text) for x in sources) > _MAX_SOURCES_TOTAL:
        raise HTTPException(status_code=413, detail=f"Source material is limited to {_MAX_SOURCES_TOTAL} characters in total")
    parts = [f"--- SOURCE MATERIAL {i} ({x.name}) ---\n{x.text}" for i, x in enumerate(sources, 1)]
    return ("\n\nSOURCE MATERIAL (attached by the operator; use it as the factual basis of the video, "
            "do not invent beyond it):\n" + "\n".join(parts))


_TEXT_EXT = {".txt", ".md", ".markdown", ".json", ".csv", ".log", ".yaml", ".yml"}
#: A code tour starts from code: source files are read as plain text, like the documents above.
_CODE_EXT = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".java", ".kt", ".kts", ".go", ".rs", ".c", ".h",
    ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".scala", ".sh", ".ps1", ".bat", ".sql", ".html", ".css",
    ".scss", ".vue", ".svelte", ".xml", ".toml", ".ini", ".cfg", ".gradle", ".proto", ".graphql", ".tf", ".rst", ".diff", ".patch",
}
_PDF_SEM = threading.BoundedSemaphore(1)
_PDF_TIMEOUT_S = 30
_PDF_MAX_PAGES = 200
_PDF_MEM_BYTES = 512 * 1024 * 1024



def _extract_text(name: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    if ext in _TEXT_EXT or ext in _CODE_EXT:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=415, detail=f"{name}: not valid UTF-8 text") from None
    if ext == ".pdf":
        import shutil as _sh  # noqa: PLC0415
        import subprocess  # noqa: PLC0415

        exe = _sh.which("pdftotext")
        if not exe:
            raise HTTPException(status_code=415, detail="PDF extraction needs pdftotext (poppler-utils) on this host")
        # A 0.5 MB PDF with one deflated content stream drove pdftotext to 2.5 GB for 30 s
        # (review 2026-10-10): one extraction at a time, bounded memory/CPU/pages/output.
        if not _PDF_SEM.acquire(timeout=_PDF_TIMEOUT_S):
            raise HTTPException(status_code=429, detail="Another PDF is being read; try again in a moment")
        try:
            argv = [exe, "-q", "-l", str(_PDF_MAX_PAGES), "-enc", "UTF-8", "-", "-"]
            if os.name == "posix" and _sh.which("sh"):
                # rlimits via the shell (preexec_fn is unsafe in a threaded server); exe and args are
                # positional parameters, never part of the script text
                # macOS has no address-space limit (`ulimit -v` fails there): the read goes on with the CPU, time and page limits
                mem = f"ulimit -v {_PDF_MEM_BYTES // 1024}"
                if not sys.platform.startswith("linux"):
                    mem = f"{{ {mem} 2>/dev/null || true; }}"
                argv = ["sh", "-c", f'{mem} && ulimit -t {_PDF_TIMEOUT_S} && exec "$@"', "pdftotext", *argv]
            r = subprocess.run(argv, input=data, capture_output=True, timeout=_PDF_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=422, detail=f"{name}: PDF extraction timed out") from None
        finally:
            _PDF_SEM.release()
        if r.returncode != 0:
            raise HTTPException(status_code=422, detail=f"{name}: not a readable PDF")
        return r.stdout[: _MAX_SOURCE_CHARS * 4].decode("utf-8", "replace")
    raise HTTPException(status_code=415, detail=f"{name}: unsupported type (text, Markdown, source code, JSON, CSV, YAML or PDF)")


@router.post("/attachments/extract")
async def extract_attachments(files: List[UploadFile] = File(...), rec=_SessionRec):
    """Turn uploads into source-material text. Nothing is stored; the text travels with the job request,
    where the pre-spawn gates (L44, L34, L35) see it as part of the task."""
    if not files or len(files) > _MAX_SOURCES:
        raise HTTPException(status_code=400, detail=f"Attach 1 to {_MAX_SOURCES} files")
    out = []
    for f in files:
        name = Path(f.filename or "attachment").name[:120] or "attachment"
        data = await f.read(_MAX_UPLOAD_BYTES + 1)
        if not data:
            raise HTTPException(status_code=400, detail=f"{name}: empty file")
        if len(data) > _MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"{name}: larger than 2 MiB")
        text = (await asyncio.to_thread(_extract_text, name, data)).replace("\x00", "").strip()
        if not text:
            raise HTTPException(status_code=422, detail=f"{name}: no text found")
        out.append({"name": name, "text": text[:_MAX_SOURCE_CHARS], "chars": len(text), "truncated": len(text) > _MAX_SOURCE_CHARS})
    return {"sources": out}


@router.post("/jobs")
async def create_video_job(req: CreateJobRequest, request: Request, rec=_SessionRec):
    """Create a job and start production in the background (non-blocking)."""
    shown = (req.task or "").strip()
    if not shown:
        raise HTTPException(status_code=400, detail="Task cannot be empty")
    base_job = None
    if req.mode == "cinematic" and req.base_job_id:  # a revision brief edits a slide storyboard; a film starts from a fresh brief
        raise HTTPException(status_code=409, detail="A cinematic film cannot be a revision; describe the change in a new brief")
    if req.base_job_id:
        _check_job_id(req.base_job_id)
        if req.video_template and await asyncio.to_thread(_is_website_template, req.video_template):
            raise HTTPException(status_code=422, detail="A website tour cannot be a revision; start a new one from the page address")
    task = shown
    # CONCEPT-0147 D2: a project-bound job is refused (409) before anything else is read or spent
    # unless the project's own `videos` feature is on; its result's target slug is reserved now.
    project_target: Optional[Dict[str, Any]] = None
    if req.project_id and not req.base_job_id:
        from .. import projects_service as _proj  # noqa: PLC0415

        try:
            project_target = await asyncio.to_thread(_proj.video_job_target, rec.tenant_id, req.project_id, _video_slug_hint(shown))
        except _proj.Conflict as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        except _proj.ProjectsError as e:
            raise HTTPException(status_code=422, detail=str(e)) from None
    if not VideoJob or not _get_storage:
        raise HTTPException(status_code=503, detail=_UNAVAILABLE)
    if not get_runner:
        # Refuse instead of saving a job that nothing will ever run.
        raise HTTPException(status_code=503, detail="Video production is not available on this build (runner missing)")
    if req.base_job_id:
        base_job = _store(rec).get_job(req.base_job_id)
        if not base_job:
            raise HTTPException(status_code=404, detail="The video to revise was not found")
        if base_job.status != "complete":
            raise HTTPException(status_code=409, detail="Only a produced video can be revised")
        base_out = _store(rec).get_video_output(base_job.id)
        base_lang = ((getattr(base_out, "metadata", None) or {}).get("language")) if base_out else None
        task = _revision_brief(base_job, shown, base_lang)
        base_project, base_slug = getattr(base_job, "project_id", None), getattr(base_job, "video_slug", None)
        if base_project and base_slug:
            from .. import projects_service as _proj  # noqa: PLC0415

            try:  # the base video's folder is taken, so the revision gets the next free name (<slug>-2)
                project_target = await asyncio.to_thread(_proj.video_job_target, rec.tenant_id, base_project, base_slug)
            except _proj.ProjectsError as e:  # project removed or its videos switched off since: the revision itself still works
                logger.warning("revision of %s is not filed into project %s (%s)", base_job.id, base_project, type(e).__name__)
    task += _sources_block(req.sources)
    store_use = await asyncio.to_thread(_storage, rec)
    if store_use["full"]:
        raise HTTPException(status_code=409, detail=(
            f"Video storage is full ({_fmt_size(store_use['used_bytes'])} of {_fmt_size(store_use['quota_bytes'])} used). "
            "Delete videos you no longer need to produce a new one."))
    web_style = await asyncio.to_thread(_resolve_job_style, rec, req.style_id, req.base_job_id)
    template_id = await asyncio.to_thread(
        _resolve_job_template, rec, req.video_template, req.mode, bool(req.base_job_id),
        project_target is not None and base_job is None,
    )
    website = await asyncio.to_thread(_is_website_template, template_id)
    settings = _tenant_settings(rec)
    settings["tts_engine"] = await asyncio.to_thread(_effective_tts_engine, settings["tts_engine"])
    missing = await asyncio.to_thread(_missing_runtime_dependencies, settings["tts_engine"])
    browser = await asyncio.to_thread(_browser_problem, not website and req.mode != "cinematic")
    if browser:
        missing.append(browser)
    if missing:
        raise HTTPException(status_code=503, detail="Video production needs: " + "; ".join(missing))
    tour_gate = None
    if website:  # ADR-2336: the page address in the brief passes the website-capture policy BEFORE anything is fetched
        tour_gate = await _website_tour_gate(rec, request, shown)

    job_id = f"job_{uuid.uuid4().hex[:8]}"
    chat_key = f"video:{job_id}"

    # Pre-spawn gates (L44 acceptable-use, capabilities, L34 classification,
    # L35 egress) — the same function every console spawn site calls. The
    # task text becomes narration sent to the TTS provider on every job, so the
    # gate runs under the engine profile of the chosen narration engine (US cloud).
    from .._spawn_gates import check_console_spawn_or_refusal  # noqa: PLC0415

    refusal = await asyncio.to_thread(
        check_console_spawn_or_refusal, task,
        tenant_id=rec.tenant_id, persona="assistant", channel="web",
        chat_key=chat_key, engine_id=_TTS_GATE_ENGINE[settings["tts_engine"]],
    )
    if refusal is None:
        refusal = await asyncio.to_thread(_tts_egress_refusal, settings["tts_engine"], rec.tenant_id, chat_key)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)

    backend, model = await asyncio.to_thread(_storyboard_backend, rec.tenant_id, chat_key, task)
    if website:  # the page is the source of a tour: no knowledge-base grounding, no attachments' facts
        grounding_pack, grounding_status = None, None
    else:
        grounding_pack, grounding_status = await asyncio.to_thread(
            _grounding_for_job, rec.tenant_id, chat_key, job_id, task, backend, settings["tts_engine"],
        )
    # audit-first: the record exists before the style can reach a pixel
    # (a plain job that never chose a style - no default, no style_id - has nothing to record)
    if (web_style is not None or req.style_id == _BUILTIN_STYLE_ID) and not _audit(
            rec.tenant_id, "video_producer.style_applied",
            {"job_id": job_id, "style_id": web_style.id if web_style is not None else _BUILTIN_STYLE_ID}):
        raise HTTPException(status_code=503, detail="The style could not be recorded; the job was not started")
    storage = _store(rec)
    job = VideoJob(id=job_id, task=shown, status="pending",
                    project_id=(base_job.project_id if base_job is not None else req.project_id) if project_target is not None else None,
                    video_slug=project_target["slug"] if project_target is not None else None)
    if _active_job_count(storage) >= _MAX_ACTIVE_JOBS_PER_TENANT:
        await asyncio.to_thread(_recover_orphans, rec.tenant_id, storage)
    with _ACTIVE_JOBS_LOCK:  # count + save is one step, so two parallel requests cannot both pass
        if _active_job_count(storage) >= _MAX_ACTIVE_JOBS_PER_TENANT:
            raise HTTPException(status_code=429, detail=(
                f"{_MAX_ACTIVE_JOBS_PER_TENANT} videos are already being produced for this workspace; "
                "start the next one when one of them has finished"))
        _STARTING.add(job_id)
        try:
            storage.save_job(job)
        except BaseException:
            _STARTING.discard(job_id)
            raise
    try:
        return await _start_saved_job(rec, req, storage, job, task, base_job, settings, backend, model, web_style,
                                      template_id, tour_gate, grounding_pack, grounding_status)
    except asyncio.CancelledError:  # the request was cut off between saving the job and handing it to the runner
        if not _runner_owns(job_id):  # off the loop (it writes the chain); shielded: a second cancel must not stop it
            await asyncio.shield(asyncio.to_thread(_close_unowned, rec.tenant_id, storage, job_id))
        raise
    finally:
        _STARTING.discard(job_id)


async def _start_saved_job(rec, req, storage, job, task: str, base_job, settings: Dict[str, Any], backend, model, web_style,
                           template_id: str, tour_gate, grounding_pack, grounding_status) -> Dict[str, Any]:
    """The second half of ``create_video_job``: the job is on disk; record its owner and hand it to the runner."""
    job_id, website = job.id, tour_gate is not None
    try:
        # who created it: per-user erasure attributes the job by this entry, never by its free text
        await asyncio.to_thread(_vjs().record_owner, _tenant_base(rec), job_id, _job_owner(rec))
        if req.base_job_id:
            await asyncio.to_thread(_record_revision, rec, job_id, req.base_job_id)
    except Exception as e:  # noqa: BLE001 - a job without an owner could not be erased per user
        logger.error("[%s] owner not recorded (%s); job withdrawn", job_id, type(e).__name__)
        await asyncio.to_thread(_vjs().delete_job, _tenant_base(rec), job_id)
        raise HTTPException(status_code=503, detail="The job could not be recorded; it was not started") from None

    config: Dict[str, Any] = {
        "storage_base": str(_tenant_base(rec)),
        "tts_engine": settings["tts_engine"],
        # A pre-1.8 CorvinTV still has a gTTS tier of its own: never admitted (the host gates only the
        # CorvinOS chain's hosts). CorvinTV 1.8.0+ ignores the key.
        "tts_gtts_allowed": False,
        "max_duration_minutes": settings["max_duration_minutes"],
        "storyboard_backend": backend,
        "storyboard_model": model,
    }
    if web_style is not None:
        config["web_style"] = web_style
    if template_id != _STANDARD_TEMPLATE_ID and not website:
        config["video_template"] = template_id
    if website:
        config.update(mode="website", website_url=tour_gate["url"], website_egress=tour_gate["egress"],
                      website_console_names=tour_gate["console_names"])
        if req.website_langs:
            config["website_langs"] = req.website_langs
        if req.website_minutes:
            config["website_minutes"] = req.website_minutes
    if req.mode == "cinematic":
        config["mode"] = "cinematic"
        if req.cinematic_minutes:
            config["cinematic_minutes"] = req.cinematic_minutes
        if req.cinematic_langs:
            config["cinematic_langs"] = req.cinematic_langs
        if req.designs:
            config["cinematic_designs"] = {d.name: d.svg for d in req.designs}
    if base_job is not None:
        # revision_locality (ADR-2247, information): the job compares its storyboard with the base video's
        config["revision_base_narrations"] = [str(getattr(sc, "narration_text", "") or "")
                                              for sc in (getattr(getattr(base_job, "storyboard", None), "scenes", None) or [])]
    if grounding_pack is not None:
        config["grounding_pack"] = grounding_pack
    elif grounding_status is not None:
        config["grounding_status"] = grounding_status
    try:
        if website:
            await asyncio.to_thread(_write_capture_sidecar, storage, job_id, tour_gate["audit"])
        await get_runner().start_job(job_id, task, config)
    except Exception as e:  # noqa: BLE001
        logger.error("[%s] could not start job (%s)", job_id, type(e).__name__)
        job.status = "error"
        job.error_message = "The job could not be started."
        job.completed_at = datetime.now()
        storage.save_job(job)
        if _claim_terminal(rec.tenant_id, job_id, "video_producer.job_failed") is None:
            await asyncio.to_thread(_lifecycle_audit, rec.tenant_id, "video_producer.job_failed", {
                "job_id": job_id, "runner": _JOB_RUNNER, "status": "error", "reason": "start_failed",
                "observed_by": "route"})
        raise HTTPException(status_code=500, detail="Failed to start the job") from None

    # the runner accepted the job (process mode: spawned or queued behind the cap) - lifecycle start
    await asyncio.to_thread(_lifecycle_audit, rec.tenant_id, "video_producer.job_started", {
        "job_id": job_id, "runner": _JOB_RUNNER, "tts_engine": settings["tts_engine"],
        "storyboard_backend": backend, "is_revision": bool(req.base_job_id),
        "grounded": grounding_pack is not None, "styled": web_style is not None, "mode": req.mode,
        "video_template": template_id,
        "max_duration_minutes": settings["max_duration_minutes"],
        # CONCEPT-0147 D2: never the project's other fields, just the id the job is bound to
        "project_id": job.project_id})
    _watch_job_execution(rec.tenant_id, job_id, config["storage_base"], template_id=template_id, model_name=model)
    return {"job_id": job_id, "status": "pending", "created_at": job.created_at.isoformat()}


@router.get("/jobs/{job_id}")
def get_job_status(job_id: str, rec=_SessionRec):
    _check_job_id(job_id)
    job = _store(rec).get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobDetailResponse(
        id=job.id,
        task=job.task,
        revision_of=_revisions(rec).get(job.id),
        status=job.status,
        created_at=job.created_at.isoformat(),
        started_at=job.started_at.isoformat() if job.started_at else None,
        completed_at=job.completed_at.isoformat() if job.completed_at else None,
        error_message=job.error_message,
        video_output_path=job.video_output_path,
        percent=getattr(job, "percent", 0),
        current_step=getattr(job, "current_step", None),
        current_scene=getattr(job, "current_scene", None),
        total_scenes=getattr(job, "total_scenes", None),
    )


@router.get("/jobs")
def list_jobs(limit: int = 20, offset: int = 0, rec=_SessionRec):
    if limit <= 0 or limit > 100:
        raise HTTPException(status_code=400, detail="Limit must be between 1 and 100")
    if offset < 0:
        raise HTTPException(status_code=400, detail="Offset cannot be negative")
    storage = _store(rec)
    jobs = storage.list_jobs(limit=limit, offset=offset)
    revs = _revisions(rec)
    return {
        "jobs": [
            JobResponse(
                id=j.id,
                task=j.task,
                revision_of=revs.get(j.id),
                status=j.status,
                created_at=j.created_at.isoformat(),
                percent=getattr(j, "percent", 0),
                current_step=getattr(j, "current_step", None),
                current_scene=getattr(j, "current_scene", None),
                total_scenes=getattr(j, "total_scenes", None),
            )
            for j in jobs
        ],
        "count": len(jobs),
        "offset": offset,
        "limit": limit,
        "total": storage.get_job_count(),
    }


@router.get("/jobs/{job_id}/progress")
def get_job_progress(job_id: str, rec=_SessionRec):
    _check_job_id(job_id)
    job = _store(rec).get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id": job_id,
        "status": job.status,
        "encoding_progress": getattr(job, "percent", 0),
        "current_scene": getattr(job, "current_scene", None),
        "total_scenes": getattr(job, "total_scenes", None),
        "current_step": getattr(job, "current_step", None),
        # Reported from a real run: a failed job (e.g. "the playwright package is not installed in
        # this Python; fix: ...") only ever showed "Open the console for details" to a caller that
        # polls this lightweight route, even though JobDetailResponse (GET /jobs/{id}) already carries
        # the same `error_message` the job object holds - this route just never read it. Always
        # present (None off the error path), matching JobDetailResponse's own Optional[str] shape.
        "error_message": getattr(job, "error_message", None),
    }


_CANCEL_WAIT_S = 8.0   # the runner's SIGTERM grace (5 s) plus the reap


@router.post("/jobs/{job_id}/cancel")
async def cancel_video_job(job_id: str, rec=_SessionRec):
    """Stop a job that is being produced (ADR-2247, PLAN-0946 R1b). Session + CSRF (router dependency),
    tenant-scoped through the tenant's own store: another tenant's job id is a 404, like any absent job.

    Process mode kills the job's whole process group - the job process, ffmpeg and any Chromium that
    outlived its driver - SIGTERM, then SIGKILL after the grace period, and the runner records
    ``cancelled``. Thread mode flags the job's budget and stops its in-flight external call. The answer
    is the job's state after the kill, waited for up to a few seconds; ``cancelling`` means the
    runner has been told and the record is not terminal yet."""
    _check_job_id(job_id)
    storage = _store(rec)
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in _TERMINAL:
        raise HTTPException(status_code=409, detail=f"The job has already ended ({job.status})")
    # the runner is process-wide, the store is the tenant's: ownership was proven by the lookup above
    cancelled = await asyncio.to_thread(_cancel_in_any_runner, job_id)
    if not cancelled and await asyncio.to_thread(_is_orphan, rec.tenant_id, storage, job):
        closed = await asyncio.to_thread(lambda: _close_unowned(rec.tenant_id, storage, job_id, cancelled=True))
        return {"job_id": job_id, "status": closed.status if closed is not None else "cancelled"}
    if cancelled is None:
        raise HTTPException(status_code=501, detail="This build cannot cancel a running video job")
    if not cancelled:
        raise HTTPException(status_code=409, detail="The job is not running in this console process")
    end = time.monotonic() + _CANCEL_WAIT_S
    state = job.status
    while time.monotonic() < end:
        cur = await asyncio.to_thread(storage.get_job, job_id)
        state = cur.status if cur else state
        if state in _TERMINAL:
            break
        await asyncio.sleep(0.1)
    outcome = state if state in _TERMINAL else "cancelling"
    # One terminal record per job (ADR-2247 R2b): the route writes job_cancelled when the kill is
    # done or under way and claims the job's end, so the watcher does not write it twice. A job that
    # finished before the kill landed ("complete"/"error") is left to the watcher, which records what
    # really happened. Best-effort: a failed chain write never un-cancels a job.
    if outcome in ("cancelled", "cancelling") and \
            _claim_terminal(rec.tenant_id, job_id, "video_producer.job_cancelled") is None:
        await asyncio.to_thread(_lifecycle_audit, rec.tenant_id, "video_producer.job_cancelled", {
            "job_id": job_id, "runner": _JOB_RUNNER, "outcome": outcome, "status": "cancelled",
            "reason": "cancelled", "observed_by": "route"})
    return {"job_id": job_id, "status": outcome}


@router.delete("/jobs/{job_id}")
def delete_video_job(job_id: str, rec=_SessionRec):
    """Delete a finished job whole (ADR-2247 R3): its record, ``videos/<id>/`` (scenes, audio,
    posters, caches, the MP4 and the report), run directory, thumbnails and its entries in the
    ``owners.json`` / ``revisions.json`` sidecars. Session + CSRF (router dependency); the tenant
    comes from the session, so another tenant's job id is a 404 like any absent job. A job that is
    still being produced is a 409 - cancel it first. Audit-first: ``video_producer.job_deleted`` is
    written to the tenant chain before anything is removed; a record that does not commit keeps the
    job (503). No bulk delete."""
    _check_job_id(job_id)
    storage = _store(rec)
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    base = _tenant_base(rec)
    vjs = _vjs()
    if _is_orphan(rec.tenant_id, storage, job):
        job = _close_unowned(rec.tenant_id, storage, job_id) or job
    if job.status not in _TERMINAL or vjs.job_is_live(base, job_id):
        raise HTTPException(status_code=409, detail="The video is still being produced; cancel it first")
    files, size = vjs.job_footprint(base, job_id)
    if not _audit(rec.tenant_id, "video_producer.job_deleted",
                  {"job_id": job_id, "status": job.status, "files_removed": files, "bytes_freed": size}):
        raise HTTPException(status_code=503, detail="The deletion could not be recorded; the video was kept")
    try:
        files, size = vjs.delete_job(base, job_id)
    except Exception as e:  # noqa: BLE001 - the record goes last, so the job is still listed and can be retried
        logger.error("[%s] deletion incomplete (%s)", job_id, type(e).__name__)
        raise HTTPException(status_code=500, detail="The video could not be deleted completely; try again") from None
    return {"job_id": job_id, "deleted": True, "files_removed": files, "bytes_freed": size}


# ── CorvinTV YouTube channel ─────────────────────────────────────────────────
# The official CorvinTV channel, grouped by playlist. Read from YouTube's public pages / RSS feeds
# (no key); cached for an hour; a failed fetch serves the last good copy. The intro video plays once
# per tenant after the plugin is installed (marker file in the tenant's video store).

_YT_CHANNEL_ID = "UCTbkHE5eP6C7uUsATTgDYcQ"
_YT_INTRO_ID = "cOU39DEQNpI"
_YT_TTL_S = 3600
_YT_UA = "Mozilla/5.0 (compatible; CorvinOS)"
_YT_COOKIE = "CONSENT=YES+1; SOCS=CAI"
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
_yt_cache: Dict[str, Any] = {"at": 0.0, "data": None}
_yt_lock = threading.Lock()


_YT_HOST = "www.youtube.com"


def _yt_refused(tenant_id: str) -> bool:
    """L35 for the channel list: True when the tenant's egress policy does not let the console reach YouTube. No policy
    means allowed, as for every spawn site (``egress_gate.check_engine_egress``); an error of the gate means refused.
    The gate writes its own egress.* record."""
    try:
        try:
            from corvin_operator.bridges.shared.egress_gate import load_egress_gate_for_tenant  # noqa: PLC0415
        except ImportError:
            from egress_gate import load_egress_gate_for_tenant  # type: ignore[import]  # noqa: PLC0415
        gate = load_egress_gate_for_tenant(tenant_id)
        return gate is not None and not gate.validate(_YT_HOST, engine_id="video_producer_youtube").allowed
    except Exception as e:  # noqa: BLE001
        logger.warning("video producer: egress gate failed for the YouTube list, not fetched (%s)", type(e).__name__)
        return True


def _yt_get(url: str) -> str:
    import urllib.request  # noqa: PLC0415

    class _SameHost(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # the gate allowed this one host
            parts = urlsplit(newurl)
            if parts.scheme != "https" or parts.hostname != _YT_HOST:
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    req = urllib.request.Request(url, headers={"User-Agent": _YT_UA, "Cookie": _YT_COOKIE, "Accept-Language": "en"})
    with urllib.request.build_opener(_SameHost).open(req, timeout=10) as r:  # noqa: S310 - fixed https youtube.com URLs only
        return r.read(4_000_000).decode("utf-8", "replace")


def _yt_playlists() -> List[Dict[str, str]]:
    import json  # noqa: PLC0415

    html = _yt_get(f"https://www.youtube.com/channel/{_YT_CHANNEL_ID}/playlists")
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
    if not m:
        return []
    found: Dict[str, str] = {}

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            lv = o.get("lockupViewModel")
            if isinstance(lv, dict) and _YT_ID_RE.match(str(lv.get("contentId") or "")) and str(lv.get("contentId")).startswith("PL"):
                title = (((lv.get("metadata") or {}).get("lockupMetadataViewModel") or {}).get("title") or {}).get("content")
                if title:
                    found.setdefault(lv["contentId"], str(title)[:120])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(json.loads(m.group(1)))
    return [{"id": k, "title": v} for k, v in found.items()]


def _yt_feed(query: str) -> List[Dict[str, str]]:
    import xml.etree.ElementTree as ET  # noqa: PLC0415

    ns = {"a": "http://www.w3.org/2005/Atom", "y": "http://www.youtube.com/xml/schemas/2015"}
    root = ET.fromstring(_yt_get(f"https://www.youtube.com/feeds/videos.xml?{query}"))
    out = []
    for e in root.findall("a:entry", ns):
        vid = (e.findtext("y:videoId", default="", namespaces=ns) or "").strip()
        if _YT_ID_RE.match(vid):
            out.append({"id": vid, "title": (e.findtext("a:title", default="", namespaces=ns) or "")[:200],
                        "published": (e.findtext("a:published", default="", namespaces=ns) or "")[:25]})
    return out


def _yt_build() -> Dict[str, Any]:
    groups = []
    seen: set = set()
    for pl in _yt_playlists():
        try:
            vids = _yt_feed(f"playlist_id={pl['id']}")
        except Exception:  # noqa: BLE001 - one broken playlist must not hide the others
            continue
        seen.update(v["id"] for v in vids)
        groups.append({"id": pl["id"], "title": pl["title"], "videos": vids})
    try:
        rest = [v for v in _yt_feed(f"channel_id={_YT_CHANNEL_ID}") if v["id"] not in seen]
    except Exception:  # noqa: BLE001
        rest = []
    if rest:
        groups.append({"id": "", "title": "More videos", "videos": rest})
    return {"channel_id": _YT_CHANNEL_ID, "intro_id": _YT_INTRO_ID, "playlists": groups}


def _yt_channel() -> Dict[str, Any]:
    with _yt_lock:
        if _yt_cache["data"] and time.time() - _yt_cache["at"] < _YT_TTL_S:
            return _yt_cache["data"]
        try:
            data = _yt_build()
            if data["playlists"]:
                _yt_cache.update(at=time.time(), data=data)
                return data
        except Exception:  # noqa: BLE001
            logger.warning("YouTube channel fetch failed", exc_info=True)
        if _yt_cache["data"]:
            return _yt_cache["data"]
        return {"channel_id": _YT_CHANNEL_ID, "intro_id": _YT_INTRO_ID, "playlists": [], "error": "unreachable"}


def _yt_intro_marker(rec) -> Path:
    return _tenant_base(rec) / ".youtube_intro_seen"


@router.get("/youtube/channel")
async def youtube_channel(rec=_SessionRec):
    if await asyncio.to_thread(_yt_refused, rec.tenant_id):
        # asked per tenant and before the shared cache; no intro either, it would play from YouTube
        return {"channel_id": _YT_CHANNEL_ID, "intro_id": _YT_INTRO_ID, "playlists": [], "intro_pending": False,
                "error": "unavailable_by_policy",
                "detail": f"This workspace's egress policy does not allow {_YT_HOST}"}
    data = dict(await asyncio.to_thread(_yt_channel))
    data["intro_pending"] = not _yt_intro_marker(rec).exists()
    return data


@router.post("/youtube/intro-seen")
def youtube_intro_seen(rec=_SessionRec):
    marker = _yt_intro_marker(rec)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(datetime.utcnow().isoformat(), encoding="utf-8")
    return {"intro_pending": False}


# ── Settings ─────────────────────────────────────────────────────────────────

@router.get("/settings")
def get_settings(rec=_SessionRec):
    return _tenant_settings(rec)


@router.put("/settings")
def update_settings(req: SettingsRequest, rec=_SessionRec):
    current = _tenant_settings(rec)
    if req.output_folder is not None and req.output_folder != current["output_folder"]:
        raise HTTPException(status_code=400, detail="The output folder is fixed to this tenant's video directory")
    changes = {k: v for k, v in (("tts_engine", req.tts_engine), ("max_duration_minutes", req.max_duration_minutes))
               if v is not None and v != current[k]}
    if changes:
        try:
            _precheck_settings(rec.tenant_id, changes)
        except Exception as e:  # noqa: BLE001 - the schema or the registry refused it; nothing was written
            raise HTTPException(status_code=422, detail="The setting was rejected by the plugin's settings schema") from e
        details: Dict[str, Any] = {"changed": sorted(changes)}
        for k in changes:
            details[k], details[f"previous_{k}"] = changes[k], current[k]
        # audit-first: the record exists before the setting changes
        if not _audit(rec.tenant_id, "video_producer.settings_changed", details):
            raise HTTPException(status_code=503, detail="The change could not be recorded; the settings were kept")
        try:
            _store_settings(rec.tenant_id, changes)
        except Exception as e:  # noqa: BLE001
            logger.warning("video producer: settings write failed (%s)", type(e).__name__)
            raise HTTPException(status_code=503, detail="The settings could not be saved") from e
    if req.capture_enabled is not None and req.capture_enabled != _capture_enabled(rec):
        # audit-first: the record exists before the switch changes
        if not _audit(rec.tenant_id, "video_producer.capture_setting_changed", {"enabled": req.capture_enabled}):
            raise HTTPException(status_code=503, detail="The change could not be recorded; the setting was kept")
        _write_capture_switch(rec, req.capture_enabled)
    return {"status": "ok", "settings": _tenant_settings(rec)}


# ── Artifacts ────────────────────────────────────────────────────────────────

@router.post("/web-slides/install")
async def install_web_slides_browser(rec=_SessionRec):
    """Install the Chromium build Playwright needs for animated web slides - on the operator's explicit request.

    A GET never installs anything (``_web_slides_state`` only reports ``browser_missing``). The download is
    ~150 MB from Playwright's CDN; a short reachability pre-check refuses it up front when the console is
    offline. Audit-first: ``video_producer.web_slides_install_requested`` (outcome: started |
    refused_offline | already_available | already_running | package_missing) commits before the subprocess
    starts; the thread closes it with ``web_slides_install_finished``. Session + CSRF (router dependency).
    202 ``started`` / ``running``, 200 ``already_available``, 409 no playwright package, 503 offline."""
    state = await asyncio.to_thread(_web_slides_state)

    def _record(outcome: str, **extra: Any) -> bool:
        return _audit(rec.tenant_id, "video_producer.web_slides_install_requested", {"outcome": outcome, **extra})

    if state["reason"] == "package_missing":
        await asyncio.to_thread(_record, "package_missing")
        raise HTTPException(status_code=409, detail=(
            "The playwright package is not installed in the console environment (pip install playwright); "
            "there is nothing to install a browser for"))
    if state["available"]:
        await asyncio.to_thread(_record, "already_available")
        return JSONResponse({"status": "already_available"}, status_code=200)
    if state["reason"] == "install_running":
        await asyncio.to_thread(_record, "already_running")
        return JSONResponse({"status": "running"}, status_code=202)
    host = _playwright_download_host()
    if not await asyncio.to_thread(_download_host_reachable):
        await asyncio.to_thread(_record, "refused_offline", host=host)
        raise HTTPException(status_code=503, detail=(
            f"The Playwright download host {host} is not reachable from this console; the browser was not installed"))
    if not await asyncio.to_thread(_record, "started", host=host):
        raise HTTPException(status_code=503, detail="The install could not be recorded; it was not started")
    if not _start_chromium_install(rec.tenant_id):
        return JSONResponse({"status": "running"}, status_code=202)
    return JSONResponse({"status": "started"}, status_code=202)


def _video_output(rec, job_id: str):
    _check_job_id(job_id)
    out = _store(rec).get_video_output(job_id)
    if not out:
        raise HTTPException(status_code=404, detail="Video not found")
    return out


@router.get("/videos/{job_id}/download")
def download_video(job_id: str, rec=_SessionRec):
    from fastapi.responses import FileResponse  # noqa: PLC0415

    path = _own_file(rec, _video_output(rec, job_id).video_path)
    if path is None:
        raise HTTPException(status_code=404, detail="Video file not found")
    return FileResponse(str(path), media_type="video/mp4", filename=f"video_{job_id}.mp4")


@router.post("/jobs/{job_id}/youtube")
def upload_to_youtube(job_id: str, rec=_SessionRec):
    """Not built: no upload runs, so nothing is reported as queued."""
    _video_output(rec, job_id)
    raise HTTPException(status_code=501, detail="YouTube upload is not available on this build")


def _job_dict(job) -> dict:
    """The stored job as a plain dict, timestamps as ISO."""
    data = dict(job.to_dict()) if hasattr(job, "to_dict") else dict(vars(job))
    for k in ("created_at", "started_at", "completed_at"):
        v = data.get(k)
        if hasattr(v, "isoformat"):
            data[k] = v.isoformat()
    return data


def _output_dict(video_output) -> Optional[dict]:
    if video_output is None:
        return None
    return dict(video_output.to_dict()) if hasattr(video_output, "to_dict") else dict(vars(video_output))


# Sync handlers: measure() runs ffprobe subprocesses, which must not block
# the event loop — FastAPI runs a plain `def` in its worker threadpool.
@router.get("/jobs/{job_id}/quality-metrics")
def get_quality_metrics(job_id: str, rec=_SessionRec):
    _check_job_id(job_id)
    storage = _store(rec)
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    from ..video_quality import measure  # noqa: PLC0415

    # The job's production report lives in THIS tenant's store (the session's tenant, never env);
    # a directory that resolves outside it is not read.
    job_dir = Path(storage.videos_dir) / job_id
    if not _inside(job_dir, _tenant_base(rec)):
        job_dir = None
    return measure(_job_dict(job), _output_dict(storage.get_video_output(job_id)), job_dir=job_dir, with_report=True)


# ── Post-hoc measurement (ADR-2247 cue_alignment, PLAN-0946 R5, T-0094) ─────────────────────

# whisper-1 receives the narration AUDIO of the job: the gate runs under the OpenAI speech profile -
# the same engine id the job's own OpenAI TTS is gated under (``_TTS_GATE_ENGINE["openai"]``).
_MEASURE_GATE_ENGINE = _TTS_GATE_ENGINE["openai"]
_MEASURE_SIGNALS = ("cue_alignment",)
_MEASURING: set = set()
_MEASURING_LOCK = threading.Lock()
_REFUSED_REASON = "refused by the pre-spawn gates (L44/L34/L35)"


def _plugin_signals():
    try:
        sg = importlib.import_module(f"{_PLUGIN_PKG}.signals")
    except Exception:  # noqa: BLE001 - an older plugin without post-hoc signals
        return None
    return sg if hasattr(sg, "measure_posthoc") else None


def _openai_key() -> Optional[str]:
    return _stored_openai_key()


def _ms(value: Any) -> Optional[int]:
    return int(round(float(value) * 1000)) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


@router.post("/jobs/{job_id}/measure")
async def measure_video_job(job_id: str, rec=_SessionRec):
    """Run the post-hoc ``cue_alignment`` signal on a finished job, on the operator's explicit request.

    The narration audio of every scene goes to OpenAI whisper-1, so the request passes the SAME pre-spawn
    gates as the job's own OpenAI TTS (L44 acceptable use, capabilities, L34 classification of the
    narration, L35 egress to the OpenAI host); a grounded job's narration is classified ``INTERNAL``, the
    class its pack was released under, so its audio goes only where its text already went. A refusal is
    not an error: the signal is recorded as ``skip`` with the reason, in the report and in the answer.
    Audit-first: ``video_producer.measure_started`` commits before any audio leaves (no commit, no call);
    ``measure_refused`` / ``measure_completed`` close it. Ids, counts and numbers only - never narration.
    Session + CSRF (router dependency); the tenant comes from the session, another tenant's job is a 404."""
    _check_job_id(job_id)
    storage = _store(rec)
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != "complete":
        raise HTTPException(status_code=409, detail="Only a produced video can be measured")
    job_dir = Path(storage.videos_dir) / job_id
    if not _inside(job_dir, _tenant_base(rec)) or not job_dir.is_dir():
        raise HTTPException(status_code=404, detail="Video not found")
    sg = _plugin_signals()
    if sg is None:
        raise HTTPException(status_code=501, detail="This build of the Video Producer has no post-hoc measurement")
    out = storage.get_video_output(job_id)
    metadata = dict(getattr(out, "metadata", None) or {}) if out else {}
    scenes = sg.storyboard_scene_dicts(getattr(job, "storyboard", None))
    if not scenes:
        raise HTTPException(status_code=409, detail="The video has no storyboard to measure against")
    grounded = (metadata.get("grounding") or {}).get("status") in ("grounded", "grounded_with_unverified")
    base = {"job_id": job_id, "signal": "cue_alignment"}
    key = (rec.tenant_id, job_id)
    with _MEASURING_LOCK:
        if key in _MEASURING:
            raise HTTPException(status_code=409, detail="This video is already being measured")
        _MEASURING.add(key)
    try:
        refusal = None
        gate = None
        if not _openai_key():
            refusal, gate = "No OpenAI key is configured on this host (CORVIN_TTS_OPENAI_KEY or OPENAI_API_KEY).", "no_key"
        else:
            from .._spawn_gates import check_console_spawn_or_refusal  # noqa: PLC0415

            narration = "\n".join(s["narration_text"] for s in scenes if s["narration_text"])
            refusal = await asyncio.to_thread(
                check_console_spawn_or_refusal, narration, tenant_id=rec.tenant_id, persona="assistant",
                channel="web", chat_key=f"video:{job_id}:measure", engine_id=_MEASURE_GATE_ENGINE,
                classification="INTERNAL" if grounded else None,
            )
            gate = "pre_spawn" if refusal is not None else None
        if refusal is not None:
            reason = "no OpenAI key on this host" if gate == "no_key" else _REFUSED_REASON
            result = await asyncio.to_thread(sg.measure_posthoc, job_dir, job.storyboard, metadata,
                                             only=_MEASURE_SIGNALS, refused=reason)
            await asyncio.to_thread(_audit, rec.tenant_id, "video_producer.measure_refused",
                                    {**base, "gate": gate, "stored": bool(result.get("stored"))})
            return {"job_id": job_id, "measured": False, "refusal": refusal, "signals": result["signals"],
                    "stored": bool(result.get("stored"))}
        if not await asyncio.to_thread(_audit, rec.tenant_id, "video_producer.measure_started", {
                **base, "engine": _MEASURE_GATE_ENGINE, "classification": "INTERNAL" if grounded else "classified",
                "scenes": len(scenes)}):
            raise HTTPException(status_code=503, detail="The measurement could not be recorded; nothing was sent")
        api_key = _openai_key()
        result = await asyncio.to_thread(sg.measure_posthoc, job_dir, job.storyboard, metadata,
                                         transcribe=lambda mp3: sg.whisper_words(mp3, api_key), only=_MEASURE_SIGNALS)
        recd = next((r for r in result["signals"] if r.get("id") == "cue_alignment"), {})
        detail = recd.get("detail") or {}
        await asyncio.to_thread(_audit, rec.tenant_id, "video_producer.measure_completed", {
            **base, "verdict": recd.get("verdict"), "matched": (recd.get("basis") or {}).get("n"),
            "items": (recd.get("basis") or {}).get("of"), "median_ms": _ms(recd.get("value")),
            "p90_ms": _ms(detail.get("p90_s")), "stored": bool(result.get("stored"))})
        return {"job_id": job_id, "measured": True, "signals": result["signals"], "stored": bool(result.get("stored"))}
    finally:
        with _MEASURING_LOCK:
            _MEASURING.discard(key)


@router.get("/overview")
def get_overview(rec=_SessionRec):
    """This tenant's library at a glance. Counts span ALL jobs; runtime, size
    and the mean checklist share are measured over the newest
    ``measure_window`` complete jobs (the denominator is named)."""
    from ..video_quality import ffprobe_available, measure  # noqa: PLC0415

    storage = _store(rec)
    by_status = storage.count_by_status()
    runtime = 0.0
    size = 0
    shares: list = []
    last = None
    for j in storage.list_jobs(limit=_MEASURE_WINDOW, offset=0):
        if j.status == "complete":
            q = measure(_job_dict(j), _output_dict(storage.get_video_output(j.id)))
            runtime += q["summary"]["rendered_s"] or 0
            size += q["summary"]["size_bytes"] or 0
            if q["container"] and q["score"]["share"] is not None:
                shares.append(q["score"]["share"])
        ts = j.completed_at or j.created_at
        if ts and (last is None or ts > last):
            last = ts
    return {
        "jobs_total": sum(by_status.values()),
        "by_status": by_status,
        "videos": by_status.get("complete", 0),
        "measure_window": _MEASURE_WINDOW,
        "runtime_s": round(runtime, 1),
        "size_bytes": size,
        "measured_videos": len(shares),
        "mean_score_share": round(sum(shares) / len(shares), 3) if shares else None,
        "last_activity": last.isoformat() if hasattr(last, "isoformat") else last,
        "ffprobe_available": ffprobe_available(),
        "plugin_source": PLUGIN_SOURCE,
        # lifecycle records that did not reach the chain since this console started (ADR-2247 R2b)
        "lifecycle_audit_failures": lifecycle_audit_failures(),
        # the whole store against the tenant's quota (spec.video_producer.storage_quota_gb, default 5)
        "storage": _storage(rec),
    }


def _scene_png(rec, job_id: str, name: str) -> Optional[Path]:
    out = _video_output(rec, job_id)
    if not out.video_path:
        return None
    return _own_file(rec, str(Path(out.video_path).parent / "scenes" / name))


@router.get("/videos/{job_id}/poster")
def get_poster(job_id: str, rec=_SessionRec):
    """The first rendered slide as the video's poster."""
    from fastapi.responses import FileResponse  # noqa: PLC0415

    for name in ("scene_001.png", "scene_000.png"):
        p = _scene_png(rec, job_id, name)
        if p is not None:
            return FileResponse(str(p), media_type="image/png")
    raise HTTPException(status_code=404, detail="No poster for this video")


@router.get("/videos/{job_id}/scenes/{index}/slide")
def get_scene_slide(job_id: str, index: int, rec=_SessionRec):
    from fastapi.responses import FileResponse  # noqa: PLC0415

    if index < 1 or index > 999:
        raise HTTPException(status_code=400, detail="scene index out of range")
    p = _scene_png(rec, job_id, f"scene_{index:03d}.png")
    if p is None:
        raise HTTPException(status_code=404, detail="No slide for this scene")
    return FileResponse(str(p), media_type="image/png")


# ── Feedback ─────────────────────────────────────────────────────────────────

@router.post("/jobs/{job_id}/scenes/{scene_id}/feedback")
async def submit_scene_feedback(
    job_id: str,
    scene_id: str,
    feedback: SceneFeedbackRequest,
    rec=_SessionRec,
):
    """Record operator feedback for one scene in the learning loop (ADR-0314).

    Validated at the boundary (422 on a bad type/range), recorded audit-first
    on the tenant's own store, and the response says whether it WAS recorded —
    503 when it was not. The free-text reason is never echoed or persisted.
    """
    _check_job_id(job_id)
    if not _SCENE_ID_RE.match(scene_id):
        raise HTTPException(status_code=400, detail="invalid scene id")
    job = _store(rec).get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    from .feedback_emitter_helper import emit_feedback_event

    audit_ref = await emit_feedback_event(
        skill_id=_SKILL_ID,
        task_id=job_id,
        tenant_id=rec.tenant_id,
        outcome_feedback={"approve": "yes", "reject": "no"}[feedback.feedback_type],
        quality_rating=feedback.quality_rating,
        reason=feedback.reason,
        confidence=feedback.confidence,
        source="user",
        lom="corvin_console.routes.video_producer_api:submit_scene_feedback",
        scene_id=scene_id,
    )
    if not audit_ref:
        raise HTTPException(status_code=503, detail=_feedback_refusal_detail(job))
    return {
        "job_id": job_id,
        "scene_id": scene_id,
        "feedback_type": feedback.feedback_type,
        "status": "recorded",
        "audit_ref": audit_ref,
    }


# ── Styles (PLAN-0945 P2) ────────────────────────────────────────────────────
# A style is the tenant's own look (palette, fonts, logo, decoration, a logo mark).
# The client is never trusted: ids, timestamps and provenance are server-made, every draft is fully
# re-validated by the plugin, and a job can only ever name a style by an id that resolves in THIS
# tenant's store - no client path, no client tokens.

_BUILTIN_STYLE_ID = "corvin"
_BUILTIN_STYLE_NAME = "CorvinOS"
_MAX_STYLE_UPLOAD_BYTES = 25 * 1024 * 1024
_MAX_STYLE_JSON_BYTES = 8 * 1024 * 1024  # two 2 MiB PNGs as base64 plus the tokens, with headroom
_DRAFT_PLACEHOLDER_ID = "sty_00000000"
_STYLE_NOT_FOUND = "Style not found"
# One browser per preview, at most this many at once on the whole host.
_preview_slots = threading.BoundedSemaphore(2)
# Deck imports are CPU-bound (zip + XML + image work): two at a time host-wide, and a bounded
# queue behind them, so a burst of uploads cannot starve the event loop's thread pool.
_IMPORT_RUNNING = 2
_IMPORT_MAX_INFLIGHT = 8  # running + waiting
_import_slots = threading.BoundedSemaphore(_IMPORT_RUNNING)
_import_lock = threading.Lock()
_import_inflight = 0
# Acceptable-use verdicts for brand text, so a debounced preview does not respawn the classifier
# on every keystroke: (tenant, sha256(name+wordmark)) -> (monotonic time, refusal or None).
_GATE_CACHE_MAX = 128
_GATE_CACHE_TTL_S = 600.0
_gate_cache: "collections.OrderedDict[tuple, tuple]" = collections.OrderedDict()
_gate_cache_lock = threading.Lock()


_MOD_UNAVAILABLE = {"video_templates": "Video templates are not available on this build",
                    "asset_store": "Uploaded images are not available on this build",
                    "capture": "Website capture is not available on this build",
                    "website.plan": "Website tours are not available on this build"}


def _style_mod(name: str):
    # every caller is a route behind the router gate, which already loaded the plugin for its tenant
    if not _get_storage:
        raise HTTPException(status_code=503, detail=_UNAVAILABLE)
    try:
        return importlib.import_module(f"{_PLUGIN_PKG}.{name}")
    except ImportError:
        detail = _MOD_UNAVAILABLE.get(name, "Custom styles are not available on this build")
        raise HTTPException(status_code=501, detail=detail) from None


def _style_store(rec):
    return _style_mod("style_store").StyleStore(str(_tenant_base(rec)))


def _now_iso() -> str:
    from datetime import datetime, timezone  # noqa: PLC0415

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_own_style(rec, style_id: str):
    """One of THIS tenant's styles; the same 404 for an unknown id, a malformed id and another tenant's id."""
    sm, sp = _style_mod("style_store"), _style_mod("style_pack")
    if not isinstance(style_id, str) or not sp.ID_RE.fullmatch(style_id):
        raise HTTPException(status_code=404, detail=_STYLE_NOT_FOUND)
    try:
        return sm.StyleStore(str(_tenant_base(rec))).load(style_id)
    except sm.StyleNotFound:
        raise HTTPException(status_code=404, detail=_STYLE_NOT_FOUND) from None
    except sp.StyleError:
        raise HTTPException(status_code=409, detail="This style is damaged on disk; delete it and import it again") from None


def _resolve_job_style(rec, style_id: Optional[str], base_job_id: Optional[str]):
    """The Style object a job renders with, or None for the built-in Corvin look."""
    if style_id == _BUILTIN_STYLE_ID:
        return None
    if style_id is not None:
        return _load_own_style(rec, style_id)
    if base_job_id:
        # A revision keeps the look of the video it revises: the copy that travelled with it.
        # (A base without a snapshot was built-in, so the tenant default does not apply to it.)
        sm, sp = _style_mod("style_store"), _style_mod("style_pack")
        try:
            return sm.load_snapshot(_store(rec).videos_dir / base_job_id / "style")
        except sp.StyleError:
            # Never fall back to the built-in look: the video was NOT built-in, it just cannot be read.
            raise HTTPException(
                status_code=409,
                detail="The original video's style could not be read; pick a style explicitly.",
            ) from None
    default = _style_store(rec).get_default()
    if not default:
        return None
    try:
        return _load_own_style(rec, default)
    except HTTPException:
        # A damaged tenant default must not stop jobs that never asked for it; the styles list
        # reports it as default_style_error. An EXPLICIT style_id above still answers 409.
        logger.warning("video producer: the tenant default style is unreadable; using the built-in look")
        return None


async def _read_json_body(request, limit: int = _MAX_STYLE_JSON_BYTES) -> dict:
    import json  # noqa: PLC0415

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="Request body is too large")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(status_code=413, detail="Request body is too large")
    try:
        body = json.loads(bytes(buf).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(status_code=400, detail="Body must be JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    return body


def _draft_style(wire: Any, style_id: str = _DRAFT_PLACEHOLDER_ID):
    sp = _style_mod("style_pack")
    try:
        return sp.draft_from_wire(wire, style_id=style_id, imported_at=_now_iso())
    except sp.StyleError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    except (TypeError, ValueError, RecursionError, AttributeError, KeyError):
        # Defence in depth: a malformed token shape is the client's mistake, never a 500.
        raise HTTPException(status_code=422, detail="The style draft is malformed") from None


async def _brand_text_refusal(rec, style, chat_key: str, *, cached: bool) -> Optional[str]:
    """The acceptable-use verdict on the name + wordmark (they end up on screen in every video)."""
    import hashlib  # noqa: PLC0415
    import time  # noqa: PLC0415

    text = f"{style.name}\n{style.wordmark}".strip()
    key = (rec.tenant_id, hashlib.sha256(text.encode("utf-8")).hexdigest())
    if cached:
        with _gate_cache_lock:
            hit = _gate_cache.get(key)
            if hit and time.monotonic() - hit[0] < _GATE_CACHE_TTL_S:
                _gate_cache.move_to_end(key)
                return hit[1]
    from .._spawn_gates import check_console_spawn_or_refusal  # noqa: PLC0415

    refusal = await asyncio.to_thread(
        check_console_spawn_or_refusal, text,
        tenant_id=rec.tenant_id, persona="assistant", channel="web",
        chat_key=chat_key, engine_id="video_producer",
    )
    if cached:
        with _gate_cache_lock:
            _gate_cache[key] = (time.monotonic(), refusal)
            _gate_cache.move_to_end(key)
            while len(_gate_cache) > _GATE_CACHE_MAX:
                _gate_cache.popitem(last=False)
    return refusal


async def _previews(style, themes: Optional[List[str]] = None) -> Dict[str, Any]:
    """Three sample slides in the style's look as data: URIs. Never raises for render problems."""
    mod = _style_mod("style_preview")
    if not _preview_slots.acquire(blocking=False):
        return {"previews": [], "notes": ["Previews are busy right now; try again in a moment."]}
    try:
        return await mod.render_previews(style, themes=themes)
    finally:
        _preview_slots.release()


def _public_style(style) -> Dict[str, Any]:
    return style.public()


# ── Video templates (CONCEPT-0137) ───────────────────────────────────────────

_STANDARD_TEMPLATE_ID = "standard"


def _vt_mod():
    """The plugin's video_templates module; 501 on a CorvinTV build that predates it."""
    return _style_mod("video_templates")


def _template_default_file(rec) -> Path:
    return _tenant_base(rec) / "template_default"


def _read_template_default(rec) -> str:
    """The tenant's remembered template id; the standard one when nothing valid is stored (never raises)."""
    try:
        raw = _template_default_file(rec).read_text(encoding="ascii").strip()
        t = _vt_mod().get(raw)
        return t.id if t.available and getattr(t, "mode", "slides") == "slides" else _STANDARD_TEMPLATE_ID
    except Exception:  # noqa: BLE001 - absent, unreadable, unknown or unavailable: the standard recipe
        return _STANDARD_TEMPLATE_ID


def _write_template_default(rec, template_id: str) -> None:
    path = _template_default_file(rec)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".template_default.")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(template_id)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


#: CONCEPT-0147 D3: the code-fit default for a job started from a project, in place of the tenant default.
_PROJECT_DEFAULT_TEMPLATE_ID = "code_tour"


def _resolve_job_template(rec, requested: Optional[str], mode: str, is_revision: bool, project_bound: bool = False) -> str:
    """The template id a job runs with. Explicit > project default (``code_tour``, project-bound new
    videos only) > tenant default (new videos only) > standard. A film has no slide recipe; an
    unknown or unavailable template is refused with its reason."""
    if requested is None and (is_revision or mode == "cinematic"):
        return _STANDARD_TEMPLATE_ID
    if requested is None and project_bound:
        requested = _PROJECT_DEFAULT_TEMPLATE_ID
    if requested is None:
        requested = _read_template_default(rec)
    if requested == _STANDARD_TEMPLATE_ID:
        return requested
    if mode == "cinematic":
        raise HTTPException(status_code=422, detail="A video template applies to slide videos, not to cinematic films")
    vt = _vt_mod()
    try:
        chosen = vt.usable(requested)
    except vt.TemplateError as e:
        raise HTTPException(status_code=409 if "not available" in str(e) else 422, detail=str(e)) from None
    if getattr(chosen, "mode", "slides") != "slides" and is_revision:  # ADR-2336: a tour starts from a page, never from a video
        raise HTTPException(status_code=422, detail="A website tour cannot be a revision; start a new one from the page address")
    return chosen.id


@router.get("/templates")
def list_video_templates(rec=_SessionRec):
    vt = _vt_mod()
    return {
        "templates": [t.public() for t in vt.load_all().values()],
        "default_template_id": _read_template_default(rec),
        "standard_template_id": _STANDARD_TEMPLATE_ID,
    }


class DefaultTemplateRequest(BaseModel):
    template_id: str = Field(..., max_length=32, pattern=r"^[a-z][a-z0-9_]{1,31}$")


@router.put("/templates/default")
def set_default_template(req: DefaultTemplateRequest, rec=_SessionRec):
    vt = _vt_mod()
    try:
        chosen = vt.usable(req.template_id)
    except vt.TemplateError as e:
        raise HTTPException(status_code=409 if "not available" in str(e) else 422, detail=str(e)) from None
    if getattr(chosen, "mode", "slides") != "slides":
        raise HTTPException(status_code=422, detail="A website tour needs a page address in every brief, so it cannot be the default template")
    previous = _read_template_default(rec)
    if chosen.id != previous:
        # audit-first: the record exists before the default changes
        if not _audit(rec.tenant_id, "video_producer.template_default_changed",
                      {"template_id": chosen.id, "previous_template_id": previous}):
            raise HTTPException(status_code=503, detail="The change could not be recorded; the default was kept")
        try:
            _write_template_default(rec, chosen.id)
        except OSError as e:
            logger.warning("video producer: template default write failed (%s)", type(e).__name__)
            raise HTTPException(status_code=503, detail="The default could not be saved") from None
    return {"default_template_id": chosen.id}


@router.get("/styles")
def list_styles(rec=_SessionRec):
    sm = _style_mod("style_store")
    store = sm.StyleStore(str(_tenant_base(rec)))
    default_id = store.get_default()
    default_error = None
    if default_id:
        try:
            store.load(default_id)
        except Exception:  # noqa: BLE001 - any failure to read it means jobs fall back to the built-in look
            default_error = "The default style is damaged; videos use the built-in look until you delete it or pick another."
    return {
        "styles": [_public_style(st) for st in store.list()],
        "default_style_id": default_id,
        "default_style_error": default_error,
        "builtin": {"id": _BUILTIN_STYLE_ID, "name": _BUILTIN_STYLE_NAME},
        "limits": {"max_styles": sm.MAX_STYLES, "max_upload_bytes": _MAX_STYLE_UPLOAD_BYTES},
    }


def _looks_like_svg(data: bytes) -> bool:
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head)


@router.post("/styles/import")
async def import_style(file: UploadFile = File(...), rec=_SessionRec):
    """Read a PowerPoint deck's look into a DRAFT. Stateless: the upload is held in memory for this
    request only (Starlette may spool a large multipart body to its own temp file, which is removed
    when the request closes) and nothing is stored until the draft is committed."""
    import hashlib  # noqa: PLC0415

    sp = _style_mod("style_pack")
    buf = bytearray()
    too_big = False
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        buf += chunk
        if len(buf) > _MAX_STYLE_UPLOAD_BYTES:
            too_big = True  # stop reading: the bytes held so far are all that is hashed and counted
            break
    data = bytes(buf)
    size = len(data)
    digest = hashlib.sha256(data).hexdigest()[:12]
    # ADR-2257: a Penpot board exported as SVG is the second source of a style; sniffed, never the extension
    is_svg = _looks_like_svg(data)
    fmt = "penpot_svg" if is_svg else "pptx"
    name = Path(file.filename or ("board.svg" if is_svg else "deck.pptx")).name[:120]

    def refuse(status: int, message: str, warnings: int = 0):
        if not _audit(rec.tenant_id, "video_producer.style_imported",
                      {"bytes": size, "warning_count": warnings, "sha256_prefix": digest, "outcome": "refused",
                       "format": fmt}):
            raise HTTPException(status_code=503, detail="The import could not be recorded")
        raise HTTPException(status_code=status, detail=message)

    if too_big:
        refuse(413, "The file is larger than 25 MB")
    if not data:
        refuse(400, "The file is empty")
    if not is_svg and not data.startswith(b"PK\x03\x04"):
        refuse(415, "This is not a PowerPoint (.pptx or .potx) or a Penpot SVG file")
    imp = _style_mod("penpot_import") if is_svg else _style_mod("style_import_pptx")
    import_fn = imp.import_penpot if is_svg else imp.import_pptx
    global _import_inflight
    with _import_lock:
        busy = _import_inflight >= _IMPORT_MAX_INFLIGHT
        if not busy:
            _import_inflight += 1
    if busy:
        raise HTTPException(status_code=429, detail="Too many imports are running; try again in a moment",
                            headers={"Retry-After": "5"})

    def _import_bounded():
        # The slot is held and released inside the worker thread, so a cancelled request cannot leak it.
        global _import_inflight
        try:
            with _import_slots:
                return import_fn(data, name)
        finally:
            with _import_lock:
                _import_inflight -= 1

    try:
        result = await asyncio.to_thread(_import_bounded)
    except sp.StyleError as e:  # PptxImportError and PenpotImportError are ones
        refuse(422, str(e))
    except Exception as e:  # noqa: BLE001 - a hostile deck must not become a 500 with internals
        logger.warning("video producer: style import failed (%s)", type(e).__name__)
        refuse(422, "The design could not be read" if is_svg else "The deck could not be read")
    del data, buf
    style = result.style
    if not _audit(rec.tenant_id, "video_producer.style_imported",
                  {"bytes": size, "warning_count": len(style.warnings), "sha256_prefix": digest, "outcome": "accepted",
                   "format": fmt}):
        raise HTTPException(status_code=503, detail="The import could not be recorded")
    pv = await _previews(style)
    return {"draft": sp.draft_to_wire(style), "previews": pv["previews"], "notes": [*result.notes, *pv["notes"]]}


@router.post("/styles/preview")
async def preview_draft(request: Request, rec=_SessionRec):
    body = await _read_json_body(request)
    style = _draft_style(body.get("draft"))
    refusal = await _brand_text_refusal(rec, style, "video-style:preview", cached=True)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)
    return await _previews(style)


@router.post("/styles", status_code=201)
async def save_style(request: Request, rec=_SessionRec):
    body = await _read_json_body(request)
    set_default = body.get("set_default", False)
    if not isinstance(set_default, bool):
        raise HTTPException(status_code=422, detail="set_default must be true or false")
    sm = _style_mod("style_store")
    store = sm.StyleStore(str(_tenant_base(rec)))
    style_id = store.new_id()
    style = _draft_style(body.get("draft"), style_id)
    if len(store.ids()) >= sm.MAX_STYLES:
        raise HTTPException(status_code=409, detail=f"At most {sm.MAX_STYLES} styles per tenant; delete one first")
    refusal = await _brand_text_refusal(rec, style, f"video-style:{style_id}", cached=False)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)
    if not _audit(rec.tenant_id, "video_producer.style_saved",
                  {"style_id": style_id, "source_kind": style.source.get("kind", "tokens"),
                   "has_mark": style.mark_png is not None}):
        raise HTTPException(status_code=503, detail="The style could not be recorded; it was not saved")
    if set_default and not _audit(rec.tenant_id, "video_producer.style_default_changed",
                                  {k: v for k, v in (("style_id", style_id), ("previous_style_id", store.get_default())) if v}):
        raise HTTPException(status_code=503, detail="The style could not be recorded; it was not saved")
    try:
        store.save(style)
        if set_default:
            store.set_default(style_id)
    except sm.StyleQuotaExceeded as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except _style_mod("style_pack").StyleError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return JSONResponse(status_code=201, content={"style": _public_style(style)})


class DefaultStyleRequest(BaseModel):
    style_id: Optional[str] = Field(None, max_length=32)


@router.put("/styles/default")
def set_default_style(req: DefaultStyleRequest, rec=_SessionRec):
    store = _style_store(rec)
    if req.style_id is not None:
        _load_own_style(rec, req.style_id)
    previous = store.get_default()
    if req.style_id != previous:
        # audit-first: the record exists before the default changes
        details = {k: v for k, v in (("style_id", req.style_id), ("previous_style_id", previous)) if v}
        if not _audit(rec.tenant_id, "video_producer.style_default_changed", details):
            raise HTTPException(status_code=503, detail="The change could not be recorded; the default was kept")
    store.set_default(req.style_id)
    return {"default_style_id": req.style_id}


@router.delete("/styles/{style_id}", status_code=204)
def delete_style(style_id: str, rec=_SessionRec):
    sm = _style_mod("style_store")
    store = sm.StyleStore(str(_tenant_base(rec)))
    sp = _style_mod("style_pack")
    if not sp.ID_RE.fullmatch(style_id) or style_id not in store.ids():
        raise HTTPException(status_code=404, detail=_STYLE_NOT_FOUND)
    if not _audit(rec.tenant_id, "video_producer.style_deleted", {"style_id": style_id}):
        raise HTTPException(status_code=503, detail="The deletion could not be recorded; the style was kept")
    try:
        store.delete(style_id)  # also clears the tenant default when it pointed here
    except sm.StyleNotFound:
        raise HTTPException(status_code=404, detail=_STYLE_NOT_FOUND) from None
    return Response(status_code=204)


@router.get("/styles/{style_id}/preview")
async def preview_saved_style(style_id: str, rec=_SessionRec):
    style = await asyncio.to_thread(_load_own_style, rec, style_id)
    return await _previews(style)


# ── Image assets for `still` scenes (ADR-2249 D3, T-0111) ────────────────────
# <tenant>/video_producer/assets/<ast_8hex>/: PNG re-encoded by the plugin, caption and hotspots typed
# and clicked by the user (never derived from the image), uploaded_by = the session's principal (the
# key the L-video-producer erasure layer matches). Every mutation and every read of the image bytes is
# recorded on the tenant chain FIRST; a record that cannot be written stops the action.
_ASSET_NOT_FOUND = "Image not found"
_MAX_ASSET_UPLOAD_BYTES = 8 * 1024 * 1024
_MAX_ASSET_FORM_CHARS = 8 * 1024


def _asset_mod():
    return _style_mod("asset_store")


def _asset_store(rec):
    return _asset_mod().AssetStore(str(_tenant_base(rec)))


def _public_asset(doc: Dict[str, Any], store=None) -> Dict[str, Any]:
    keep = ("id", "caption", "hotspots", "width", "height", "bytes", "created", "source")
    out = {k: doc.get(k) for k in keep}
    if store is not None:
        out["board"] = _board_state(store, doc["id"])
    return out


def _board_state(store, asset_id: str) -> Dict[str, Any]:
    """Whether an image can be a board (ADR-2260): it has a stored design, it is within every board bound and its
    reveal steps are assigned. ``reason`` is the sentence the user sees when it cannot."""
    am = _asset_mod()
    try:
        model = store.design(asset_id)
    except (am.AssetError, am.AssetNotFound):
        return {"has_design": False, "ready": False, "steps": 0, "reason": "The stored design is damaged"}
    if model is None:
        return {"has_design": False, "ready": False, "steps": 0, "reason": None}
    try:
        b = store.board(asset_id)
        return {"has_design": True, "ready": True, "steps": len(b["steps"]), "reason": None}
    except (am.AssetError, am.AssetNotFound) as e:
        return {"has_design": True, "ready": False, "steps": 0, "reason": str(e)[:200]}


def _refusal_code(message: str) -> str:
    m = message.lower()
    for needle, code in (("larger than", "too_large"), ("only png", "not_png"), ("not a readable", "unreadable"),
                         ("pixels per side", "dimensions"), ("animated", "animated"), ("empty", "empty"),
                         ("per workspace", "quota"), ("caption", "caption"), ("hotspot", "hotspots"),
                         ("source", "source")):
        if needle in m:
            return code
    return "invalid"


@router.get("/assets")
def list_assets(rec=_SessionRec):
    am = _asset_mod()
    store = _asset_store(rec)
    return {"assets": [_public_asset(a, store) for a in store.list()],
            "limits": {"max_assets": am.MAX_ASSETS, "max_image_bytes": am.MAX_IMAGE_BYTES,
                       "max_upload_bytes": _MAX_ASSET_UPLOAD_BYTES, "max_caption": am.MAX_CAPTION,
                       "max_hotspots": am.MAX_SPOTS}}


@router.post("/assets", status_code=201)
async def upload_asset(file: UploadFile = File(...), caption: str = Form(""), hotspots: str = Form("[]"),
                       source: str = Form(""), rec=_SessionRec):
    """One PNG plus what the user typed (caption, provenance) and clicked (hotspots). Nothing of the
    upload is kept but its pixels; the record is written to the chain before the asset is visible."""
    import hashlib  # noqa: PLC0415
    import json  # noqa: PLC0415

    am = _asset_mod()
    buf = bytearray()
    too_big = False
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        buf += chunk
        if len(buf) > _MAX_ASSET_UPLOAD_BYTES:
            too_big = True
            break
    data = bytes(buf)
    base = {"upload_bytes": len(data), "sha256_prefix": hashlib.sha256(data).hexdigest()[:12]}

    def refuse(status: int, message: str, code: str):
        if not _audit(rec.tenant_id, "video_producer.asset_uploaded", {**base, "outcome": "refused", "refusal": code}):
            raise HTTPException(status_code=503, detail="The upload could not be recorded")
        raise HTTPException(status_code=status, detail=message)

    if too_big:
        refuse(413, f"The file is larger than {_MAX_ASSET_UPLOAD_BYTES // (1024 * 1024)} MB", "too_large")
    if len(caption) > _MAX_ASSET_FORM_CHARS or len(hotspots) > _MAX_ASSET_FORM_CHARS or len(source) > _MAX_ASSET_FORM_CHARS:
        refuse(413, "The form fields are too long", "invalid")
    try:
        spots = json.loads(hotspots or "[]")
    except ValueError:
        refuse(422, "hotspots must be a JSON list", "hotspots")

    def record(doc: Dict[str, Any]) -> bool:
        return _audit(rec.tenant_id, "video_producer.asset_uploaded", {
            **base, "outcome": "accepted", "asset_id": doc["id"], "bytes": doc["bytes"], "width": doc["width"],
            "height": doc["height"], "hotspot_count": len(doc["hotspots"]), "has_source": bool(doc["source"])})

    try:
        doc = await asyncio.to_thread(_asset_store(rec).add, data, caption=caption, uploaded_by=_job_owner(rec),
                                      source=source or None, hotspots=spots, before_commit=record)
    except am.AssetNotRecorded:
        raise HTTPException(status_code=503, detail="The upload could not be recorded; nothing was stored") from None
    except am.AssetQuotaExceeded as e:
        refuse(409, str(e), "quota")
    except am.AssetError as e:
        refuse(422, str(e), _refusal_code(str(e)))
    return JSONResponse(status_code=201, content={"asset": _public_asset(doc)})


@router.post("/assets/import-penpot", status_code=201)
async def import_penpot_asset(file: UploadFile = File(...), caption: str = Form(""), rec=_SessionRec):
    """A Penpot board (SVG export) as an image for `still` scenes (ADR-2257 strand A). The upload is
    reduced to the plugin's closed shape model and only that model is rendered - by the producer's
    hardened Chromium, JavaScript off, network aborted - so no byte of the upload reaches the browser.
    The image is stored like any other asset, with the same audit-first order."""
    import hashlib  # noqa: PLC0415

    pim, am = _style_mod("penpot_import"), _asset_mod()
    buf = bytearray()
    too_big = False
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        buf += chunk
        if len(buf) > _MAX_ASSET_UPLOAD_BYTES:
            too_big = True
            break
    data = bytes(buf)
    base = {"upload_bytes": len(data), "sha256_prefix": hashlib.sha256(data).hexdigest()[:12],
            "format": "penpot_svg"}

    def refuse(status: int, message: str, code: str):
        if not _audit(rec.tenant_id, "video_producer.asset_uploaded", {**base, "outcome": "refused", "refusal": code}):
            raise HTTPException(status_code=503, detail="The import could not be recorded")
        raise HTTPException(status_code=status, detail=message)

    if too_big:
        refuse(413, f"The file is larger than {_MAX_ASSET_UPLOAD_BYTES // (1024 * 1024)} MB", "too_large")
    if not data:
        refuse(400, "The file is empty", "empty")
    if len(caption) > _MAX_ASSET_FORM_CHARS:
        refuse(413, "The form fields are too long", "invalid")
    if not _looks_like_svg(data):
        refuse(415, "This is not an SVG file. Export a board from Penpot as SVG.", "not_svg")
    global _import_inflight
    with _import_lock:
        busy = _import_inflight >= _IMPORT_MAX_INFLIGHT
        if not busy:
            _import_inflight += 1
    if busy:
        raise HTTPException(status_code=429, detail="Too many imports are running; try again in a moment",
                            headers={"Retry-After": "5"})

    def _parse_bounded():
        global _import_inflight
        try:
            with _import_slots:
                return pim.parse_design(data)
        finally:
            with _import_lock:
                _import_inflight -= 1

    try:
        design = await asyncio.to_thread(_parse_bounded)
    except _style_mod("style_pack").StyleError as e:
        refuse(422, str(e), "unreadable")
    except Exception as e:  # noqa: BLE001 - a hostile file must not become a 500 with internals
        logger.warning("video producer: penpot import failed (%s)", type(e).__name__)
        refuse(422, "The design could not be read", "unreadable")
    if len(await asyncio.to_thread(_asset_store(rec).ids)) >= am.MAX_ASSETS:  # before a browser is spent on it
        refuse(409, f"At most {am.MAX_ASSETS} images per workspace; delete one first", "quota")
    if not _preview_slots.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Rendering is busy right now; try again in a moment",
                            headers={"Retry-After": "5"})
    try:
        png = await pim.render_png(design)
    except _style_mod("web_renderer").WebRenderError as e:
        logger.warning("video producer: penpot render failed (%s)", type(e).__name__)
        refuse(503, "The design could not be rendered on this host (is Chromium installed?)", "render_failed")
    finally:
        _preview_slots.release()
    text = caption.strip() or Path(file.filename or "Penpot board").stem[:60] or "Penpot board"

    def record(doc: Dict[str, Any]) -> bool:
        return _audit(rec.tenant_id, "video_producer.asset_uploaded", {
            **base, "outcome": "accepted", "asset_id": doc["id"], "bytes": doc["bytes"], "width": doc["width"],
            "height": doc["height"], "hotspot_count": 0, "has_source": False})

    try:
        # the validated typed model is stored beside the picture (ADR-2260 decision 2): the board template reveals it
        # step by step; the original upload is still not kept
        doc = await asyncio.to_thread(_asset_store(rec).add, png, caption=text, uploaded_by=_job_owner(rec),
                                      source=None, hotspots=[], before_commit=record, design=design)
    except am.AssetNotRecorded:
        raise HTTPException(status_code=503, detail="The import could not be recorded; nothing was stored") from None
    except am.AssetQuotaExceeded as e:
        refuse(409, str(e), "quota")
    except am.AssetError as e:
        refuse(422, str(e), _refusal_code(str(e)))
    notes = [f"{what} not imported" for what in pim.describe_dropped(design.dropped)]
    return JSONResponse(status_code=201, content={"asset": _public_asset(doc, _asset_store(rec)), "notes": notes})


def _own_asset(rec, asset_id: str) -> Dict[str, Any]:
    """One of THIS tenant's assets; the same 404 for an unknown, malformed or foreign id."""
    am = _asset_mod()
    if not isinstance(asset_id, str) or not am.ID_RE.fullmatch(asset_id):
        raise HTTPException(status_code=404, detail=_ASSET_NOT_FOUND)
    try:
        return _asset_store(rec).public(asset_id)
    except am.AssetNotFound:
        raise HTTPException(status_code=404, detail=_ASSET_NOT_FOUND) from None
    except am.AssetError:
        raise HTTPException(status_code=409, detail="This image is damaged on disk; delete it and upload it again") from None


@router.get("/assets/{asset_id}/image")
def asset_image(asset_id: str, rec=_SessionRec):
    doc = _own_asset(rec, asset_id)
    am = _asset_mod()
    if not _audit(rec.tenant_id, "video_producer.asset_accessed", {"asset_id": doc["id"], "purpose": "preview"}):
        raise HTTPException(status_code=503, detail="The access could not be recorded")
    try:
        png = _asset_store(rec).get(asset_id)["png"]
    except (am.AssetNotFound, am.AssetError):
        raise HTTPException(status_code=404, detail=_ASSET_NOT_FOUND) from None
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "default-src 'none'"})


@router.delete("/assets/{asset_id}", status_code=204)
def delete_asset(asset_id: str, rec=_SessionRec):
    doc = _own_asset(rec, asset_id)
    if not _audit(rec.tenant_id, "video_producer.asset_deleted", {"asset_id": doc["id"], "bytes": doc["bytes"]}):
        raise HTTPException(status_code=503, detail="The deletion could not be recorded; the image was kept")
    try:
        _asset_store(rec).delete(asset_id)
    except _asset_mod().AssetNotFound:
        raise HTTPException(status_code=404, detail=_ASSET_NOT_FOUND) from None
    return Response(status_code=204)


class AssetUpdateRequest(BaseModel):
    caption: Optional[str] = Field(None, max_length=1000)
    hotspots: Optional[List[Dict[str, Any]]] = Field(None, max_length=8)
    # board reveal steps (ADR-2260 decision 2): an ordered partition of the design's shapes; null clears them.
    # Absent = unchanged (pydantic's fields_set tells absent from null).
    steps: Optional[List[Dict[str, Any]]] = Field(None, max_length=12)


@router.patch("/assets/{asset_id}")
async def update_asset(asset_id: str, req: AssetUpdateRequest, rec=_SessionRec):
    """Change a stored image's caption and/or hotspots (placed by clicking the picture); the image itself
    never changes. Session + CSRF (router dependency); audit-first: no record, no change."""
    am = _asset_mod()
    doc = await asyncio.to_thread(_own_asset, rec, asset_id)

    def record(new: Dict[str, Any]) -> bool:
        return _audit(rec.tenant_id, "video_producer.asset_updated", {
            "asset_id": doc["id"], "hotspot_count": len(new.get("hotspots") or []),
            "caption_changed": new.get("caption") != doc.get("caption"),
            "step_count": len(new.get("steps") or [])})

    kw: Dict[str, Any] = {}
    if "steps" in req.model_fields_set:
        kw["steps"] = req.steps  # None clears: the design is unassigned again
    try:
        new = await asyncio.to_thread(_asset_store(rec).update, asset_id, caption=req.caption,
                                      hotspots=req.hotspots, before_commit=record, **kw)
    except am.AssetNotRecorded:
        raise HTTPException(status_code=503, detail="The change could not be recorded; nothing was changed") from None
    except am.AssetNotFound:
        raise HTTPException(status_code=404, detail=_ASSET_NOT_FOUND) from None
    except am.AssetError as e:
        raise HTTPException(status_code=422, detail=str(e)[:200]) from None
    return {"asset": _public_asset(new, _asset_store(rec))}


@router.get("/assets/{asset_id}/design")
def asset_design(asset_id: str, rec=_SessionRec):
    """The stored typed model of an imported design, for the Assets tab to show its steps and let the user assign
    them by clicking shapes (ADR-2260 decisions 2 and 3). Typed fields only - never the upload."""
    doc = _own_asset(rec, asset_id)
    am, pim = _asset_mod(), _style_mod("penpot_import")
    store = _asset_store(rec)
    try:
        model = store.design(asset_id)
    except am.AssetError:
        raise HTTPException(status_code=409, detail="The stored design is damaged; import it again") from None
    if model is None:
        raise HTTPException(status_code=404, detail="This image has no stored design")
    if not _audit(rec.tenant_id, "video_producer.asset_accessed", {"asset_id": doc["id"], "purpose": "design"}):
        raise HTTPException(status_code=503, detail="The access could not be recorded")
    steps = store.get(asset_id, with_png=False).get("steps") or []
    return {"design": pim.design_to_dict(model), "steps": steps,
            "labels": pim.step_labels(model, steps) if steps else [],
            "board": _board_state(store, asset_id),
            "limits": {"max_steps": pim.MAX_STEPS, "max_label": pim.MAX_STEP_LABEL,
                       "max_shapes": pim.BOARD_MAX_SHAPES}}


# ── Website tour (ADR-2336, CONCEPT-0139) ──────────────────────────────────────
# The template `website` makes a job a narrated tour of the page whose address is in the brief. A page address is fetched
# under EXACTLY the rules of a website capture (ADR-2249 D4): the tenant's switch is on, an egress policy is enabled, the
# L35 gate allows the host, and the browser later loads only through the plugin's capture proxy. The host writes
# ``capture_started`` before the job exists and ``capture_finished`` when its record turns terminal; both carry the host
# and a hash prefix of the address, never the address, a path or a query.
_CAPTURE_SIDECAR = "website_capture.json"


def _is_website_template(template_id: str) -> bool:
    if template_id == _STANDARD_TEMPLATE_ID:
        return False
    try:
        return getattr(_vt_mod().get(template_id), "mode", "slides") == "website"
    except Exception:  # noqa: BLE001 - an unreadable template is not a website tour; the resolver already vetted the id
        return False


async def _website_tour_gate(rec, request: Request, brief: str) -> Dict[str, Any]:
    """The checks before a tour of a page address starts; raises HTTPException. Returns what the job needs."""
    import hashlib  # noqa: PLC0415

    wp = _style_mod("website.plan")
    cap = _style_mod("capture")
    raw = wp.extract_url(brief)
    if not raw:
        raise HTTPException(status_code=422, detail="A website tour needs the page address in the brief (https://...)")
    try:
        target = cap.check_url(raw)
    except cap.CaptureRefused:
        raise HTTPException(status_code=422, detail="Enter a plain http:// or https:// address") from None
    tid = rec.tenant_id
    base = {"host": target["host"][:253], "viewport": "desktop",
            "url_sha256_prefix": hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]}
    if not await asyncio.to_thread(_capture_enabled, rec):
        raise HTTPException(status_code=403, detail="Website capture is off for this workspace; turn it on in the Video Producer settings")
    gate = await asyncio.to_thread(_capture_egress_gate, tid)
    if gate is None:
        raise HTTPException(status_code=403, detail="A website tour needs an egress policy for this workspace (spec.egress in tenant.corvin.yaml)")
    try:
        decision = await asyncio.to_thread(gate.validate, target["host"], engine_id="video_producer_capture")
    except Exception:  # noqa: BLE001 - a gate error is a denial
        decision = None
    if decision is None or not decision.allowed:
        raise HTTPException(status_code=403, detail="This workspace's egress policy does not allow this host")
    names = await asyncio.to_thread(_console_names, request)
    # an IP literal, loopback, a private or this host's own name: refused without any DNS query, like a capture (the plugin
    # checks again before it loads anything); one message for every reason
    if await asyncio.to_thread(cap.precheck_host, target["host"], names):
        raise HTTPException(status_code=422, detail="This address cannot be used for a tour")
    if not await asyncio.to_thread(_audit, tid, "video_producer.capture_started", base):
        raise HTTPException(status_code=503, detail="The tour could not be recorded; nothing was fetched")
    return {"url": target["url"], "egress": _capture_egress_rules(gate), "console_names": names,
            "audit": {**base, "started_at": time.time()}}


def _write_capture_sidecar(storage, job_id: str, audit: Dict[str, Any]) -> None:
    """Remember what the terminal ``capture_finished`` record needs (host, hash prefix, start time). Inside the job's own
    folder, so deleting the job deletes it; written 0600, never followed through a symlink."""
    import json  # noqa: PLC0415

    folder = Path(storage.videos_dir) / job_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / _CAPTURE_SIDECAR
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({k: audit[k] for k in ("host", "viewport", "url_sha256_prefix", "started_at")}, fh)


def _finish_capture_record(tenant_id: str, job, storage) -> None:
    """When a tour job ends, write the ``capture_finished`` that closes its ``capture_started`` (best effort, once)."""
    import json  # noqa: PLC0415

    path = Path(storage.videos_dir) / job.id / _CAPTURE_SIDECAR
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024:
            return
        d = json.loads(path.read_text(encoding="utf-8"))
        host, viewport, prefix = str(d["host"])[:253], str(d["viewport"])[:16], str(d["url_sha256_prefix"])[:12]
        elapsed = int((time.time() - float(d["started_at"])) * 1000)
    except (OSError, ValueError, KeyError, TypeError):
        return
    if _claim_terminal(tenant_id, job.id + ":capture", "video_producer.capture_finished"):
        return  # an earlier observer already closed it
    outcome = {"complete": "ok", "cancelled": "cancelled"}.get(getattr(job, "status", ""), "failed")
    _lifecycle_audit(tenant_id, "video_producer.capture_finished",
                     {"host": host, "viewport": viewport, "url_sha256_prefix": prefix, "outcome": outcome, "elapsed_ms": max(0, elapsed)})


@router.get("/videos/{job_id}/bundle")
def download_website_bundle(job_id: str, rec=_SessionRec):
    """The zip of a website tour (the page to put online next to the videos). Only a finished tour of THIS tenant."""
    from fastapi.responses import FileResponse  # noqa: PLC0415

    out = _video_output(rec, job_id)
    if (getattr(out, "metadata", None) or {}).get("mode") != "website":
        raise HTTPException(status_code=404, detail="This video has no website bundle")
    video = _own_file(rec, out.video_path)
    path = _own_file(rec, str(video.parent / "website-bundle.zip")) if video is not None else None
    if path is None:
        raise HTTPException(status_code=404, detail="The website bundle was not found")
    return FileResponse(str(path), media_type="application/zip", filename=f"website_tour_{job_id}.zip")


# ── Website capture as an asset (ADR-2249 D4, T-0113, T-0194) ─────────────────
# A user-initiated panel action, never a model decision. Off per tenant by default (a persisted switch
# the panel's Settings turn on), and off wherever the tenant has no ENABLED egress policy (spec.egress
# in tenant.corvin.yaml). The named host must pass the tenant's real L35 gate (a refusal answers at once
# and says so: the tenant's own policy is no secret). Every other host the page loads must be requested
# by the page itself and pass the same rules (forbidden / allowed / default, handed to the plugin's proxy
# as data) and the address policy (allow-by-global, pinned connect). Every failure that depends on the
# TARGET - refused by the address policy, unreachable, hung, the page navigated to a refused address,
# the browser failed - answers the same 422 at the same instant, ``_capture_fail_floor()`` after the
# request arrived, which is longer than the plugin's whole capture budget. Input, quota and the switch
# are checked before anything is fetched. Audit: host + sha256 prefix of the URL only, never the URL, its
# path or query; ``capture_started`` before any egress and always followed by ``capture_finished``.
# Audit writes never run on the event loop.
_CAPTURE_SWITCH_FILE = "capture_settings.json"
# > capture.CAPTURE_DEADLINE_S (12 s) + the kill grace (0.5 s, measured: a hung worker returns at 12.50 s)
# + the steps before the fetch (gate, two audit writes, name lookups): review 2 measured 13 s as too tight
_CAPTURE_FAIL_FLOOR_S = 14.0
_CAPTURE_NOT_POSSIBLE = "This address cannot be captured"


def _capture_fail_floor(cap) -> float:
    return max(_CAPTURE_FAIL_FLOOR_S, float(getattr(cap, "CAPTURE_DEADLINE_S", 0.0)) + 2.0)


def _capture_switch_path(rec) -> Path:
    return _tenant_base(rec) / _CAPTURE_SWITCH_FILE


def _capture_enabled(rec) -> bool:
    """The tenant's switch; anything but a readable ``{"enabled": true}`` is off (fail-closed)."""
    import json  # noqa: PLC0415

    try:
        p = _capture_switch_path(rec)
        if p.is_symlink() or not p.is_file() or p.stat().st_size > 1024:
            return False
        return json.loads(p.read_text("utf-8")).get("enabled") is True
    except (OSError, ValueError, AttributeError):
        return False


def _write_capture_switch(rec, enabled: bool) -> None:
    import json  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    p = _capture_switch_path(rec)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"enabled": bool(enabled), "changed": _now_iso()}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _capture_egress_gate(tenant_id: str):
    """The tenant's L35 egress gate when a policy is configured AND enabled, else None (= capture off).
    Unlike the engine-spawn gate this is fail-CLOSED: no file, no spec, a disabled spec or an import
    failure all mean "no policy"."""
    try:
        try:
            from corvin_operator.bridges.shared.egress_gate import load_egress_gate_for_tenant  # noqa: PLC0415
        except ImportError:
            from egress_gate import load_egress_gate_for_tenant  # type: ignore[import]  # noqa: PLC0415
        gate = load_egress_gate_for_tenant(tenant_id)
    except Exception:  # noqa: BLE001
        return None
    if gate is None or not getattr(getattr(gate, "policy", None), "enabled", False):
        return None
    return gate


def _capture_egress_rules(gate) -> Dict[str, Any]:
    """The tenant's L35 rules as data for the capture proxy (exact host match, forbidden wins)."""
    pol = gate.policy
    return {"forbidden": sorted(pol.forbidden_hosts), "allowed": sorted(pol.allowed_hosts),
            "default": pol.default_action}


def _console_names(request: Request) -> List[str]:
    import socket  # noqa: PLC0415

    names = {request.url.hostname or "", socket.gethostname(), socket.getfqdn()}
    return sorted(n for n in names if n)


class CaptureRequest(BaseModel):
    url: str = Field(..., max_length=2048)
    viewport: Literal["desktop", "mobile"] = "desktop"
    caption: str = Field("", max_length=1000)
    hotspots: List[Dict[str, Any]] = Field(default_factory=list, max_length=8)


@router.post("/capture", status_code=201)
async def capture_asset(req: CaptureRequest, request: Request, rec=_SessionRec):
    """"Add website screenshot": capture ``req.url`` once and store it as one of this tenant's assets.
    Session + CSRF (router dependency); 403 while the tenant switch is off, no egress policy exists or
    the policy does not allow the host."""
    import hashlib  # noqa: PLC0415
    from urllib.parse import urlsplit  # noqa: PLC0415

    t0 = time.monotonic()
    cap = _style_mod("capture")
    am = _asset_mod()
    tid = rec.tenant_id
    raw = req.url.strip()
    try:
        target = cap.check_url(raw)
    except cap.CaptureRefused:
        target = None
    base = {"host": (target or {}).get("host", "")[:253], "viewport": req.viewport,
            "url_sha256_prefix": hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]}

    async def finish(outcome: str, refusal: Optional[str] = None, **extra) -> bool:
        details = {**base, "outcome": outcome, "refusal": refusal, **extra,
                   "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        return await asyncio.to_thread(_audit, tid, "video_producer.capture_finished", details)

    async def refuse(status: int, message: str, code: str):
        if not await finish("refused", code):
            raise HTTPException(status_code=503, detail="The request could not be recorded")
        raise HTTPException(status_code=status, detail=message)

    async def not_capturable(code: str, **extra):
        # the record is written AT the answer instant: its timestamp is readable (audit/tail), and written
        # earlier it would tell a hang (12.5 s) from a refusal (ms) after all (refutation 2026-10-14)
        await asyncio.sleep(max(0.0, t0 + _capture_fail_floor(cap) - time.monotonic()))
        recorded = await finish("failed", code, **extra)
        if not recorded:
            raise HTTPException(status_code=503, detail="The request could not be recorded")
        raise HTTPException(status_code=422, detail=_CAPTURE_NOT_POSSIBLE)

    if not await asyncio.to_thread(_capture_enabled, rec):
        await refuse(403, "Website capture is off for this workspace; turn it on in the Video Producer settings",
                     "switch_off")
    gate = await asyncio.to_thread(_capture_egress_gate, tid)
    if gate is None:
        await refuse(403, "Website capture needs an egress policy for this workspace (spec.egress in "
                          "tenant.corvin.yaml)", "no_egress_policy")
    if target is None:
        await refuse(422, "Enter a plain http:// or https:// address", "invalid_url")
    store = _asset_store(rec)
    try:
        meta = am.validate_meta(req.caption, req.hotspots)
    except am.AssetError as e:
        await refuse(422, str(e)[:200], _refusal_code(str(e)))
    if not await asyncio.to_thread(store.has_room):
        await refuse(409, f"At most {am.MAX_ASSETS} images per workspace; delete one first", "quota")
    try:
        decision = await asyncio.to_thread(gate.validate, target["host"], engine_id="video_producer_capture")
    except Exception:  # noqa: BLE001 - a gate error is a denial
        decision = None
    if decision is None or not decision.allowed:
        by_rule = decision is not None and not str(getattr(decision, "reason", "")).startswith("malformed") \
            and getattr(decision, "matched_rule", "") in ("forbidden_explicit", "default_deny")
        if by_rule:  # one of the tenant's own rules decided: no secret, say so at once
            await refuse(403, "This workspace's egress policy does not allow this host", "egress_denied")
        await not_capturable("egress_denied")  # e.g. an IP literal the gate cannot even parse
    names = await asyncio.to_thread(_console_names, request)
    if not await asyncio.to_thread(_audit, tid, "video_producer.capture_started", base):
        raise HTTPException(status_code=503, detail="The capture could not be recorded; nothing was fetched")
    try:
        res = await asyncio.to_thread(cap.capture_url, target["url"], viewport=req.viewport, console_names=names,
                                      egress=_capture_egress_rules(gate), tenant=tid,
                                      fail_hold_until=t0 + _capture_fail_floor(cap))
    except asyncio.CancelledError:
        # the client went away: close the record synchronously (one write; awaiting is no longer possible).
        # The worker thread runs on to its own deadline (12 s) and is killed there as a group.
        _audit(tid, "video_producer.capture_finished", {**base, "outcome": "failed", "refusal": "cancelled",
                                                        "elapsed_ms": int((time.monotonic() - t0) * 1000)})
        raise
    except Exception:  # noqa: BLE001 - started is always followed by finished
        await not_capturable("error")
    hosts = res.get("hosts") if isinstance(res.get("hosts"), dict) else {}
    counts = {"hosts_connected": int(hosts.get("connected", 0)),
              "hosts_refused": int(sum(v for k, v in hosts.items() if k != "connected"))}
    if not res["ok"]:
        if res["reason"] == "busy":
            await refuse(429, "A capture of this workspace is already running, or two are running on this host; "
                              "try again in a moment", "busy")
        if res["reason"] in ("no_browser", "unsupported"):
            await refuse(503, "Website capture is not available on this host", res["reason"])
        await not_capturable(res["reason"], **counts)
    final = res.get("final_url") or target["url"]
    final_host = (urlsplit(final).hostname or "")[:253]

    def record(doc: Dict[str, Any]) -> bool:
        return _audit(tid, "video_producer.capture_finished", {
            **base, "outcome": "accepted", "refusal": None, "asset_id": doc["id"], "bytes": doc["bytes"],
            "width": doc["width"], "height": doc["height"], "final_host": final_host, **counts,
            "elapsed_ms": int((time.monotonic() - t0) * 1000)})

    try:
        doc = await asyncio.to_thread(store.add, res["png"], caption=meta["caption"], uploaded_by=_job_owner(rec),
                                      source=final, hotspots=meta["hotspots"], before_commit=record)
    except am.AssetNotRecorded:
        await finish("failed", "not_recorded", **counts)
        raise HTTPException(status_code=503, detail="The capture could not be recorded; nothing was stored") from None
    except am.AssetQuotaExceeded as e:
        await refuse(409, str(e), "quota")
    except am.AssetError as e:
        await refuse(422, str(e)[:200], _refusal_code(str(e)))
    except Exception:  # noqa: BLE001 - a disk error: recorded, never a capture_started without its end
        await finish("failed", "store_error", **counts)
        raise HTTPException(status_code=500, detail="The screenshot could not be stored") from None
    return JSONResponse(status_code=201, content={"asset": _public_asset(doc)})

"""Tagesstart - the console routes of the marketplace plugin ``plugin:buildin-knowledge_management-tagesstart``.

The plugin's behaviour lives in Corvin-Marketplace (``plugins/buildin/knowledge_management/tagesstart/src/tagesstart_core``)
and is loaded from the resolved plugin directory by file path, under a private package name - the same pattern as the
CorvinTV routes (``video_producer_api.py``). This module only supplies what the plugin cannot do itself, the HOST:

* the per-tenant store path (``<tenant_home>/plugins/data/tagesstart/store.json``);
* the knowledge-base mirror: an entry becomes a task in the knowledge base of the project ``tagesstart`` (created from a
  project template, ADR-2318) when it exists, else in the tenant's own knowledge base, else nowhere (the entry is kept and
  says so). A project KB is run by the tenant's BOUND engine (ADR-2316 D8) through ``projects_service._project_kb_run``;
  a delete CANCELS the task (``kb task ... cancelled``) - status only ever changes through ``kb task``;
* the conversation mirror: every entry is recorded as a side turn in the chat "Tagesstart" (``chat_runtime.record_side_turn``,
  which passes the same pre-spawn gate as any turn), so it appears in the Chats list;
* the welcome video: the CorvinTV intro is copied into that chat's workdir and recorded as a video artifact, or - when the
  source is invalid or unreachable - an assistant turn that says so (never an empty player).

Every route needs a console session (CSRF on mutations) AND the plugin installed + enabled for the session's tenant
(404 otherwise, like every absent surface). Mutations are audited FIRST and fail closed (503 when the chain does not
commit); audit details carry kinds and counts, never an entry's text. Handlers are sync ``def``: the knowledge-base calls
are subprocesses and run in the threadpool, never on the event loop.
"""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import logging
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import auth as session_auth
from ..deps import require_session_csrf_on_mutation

logger = logging.getLogger("corvin.tagesstart")

INDEX_ID = "plugin:buildin-knowledge_management-tagesstart"
PLUGIN_ID = "tagesstart"
DEFAULT_PROJECT = "tagesstart"
CHAT_TITLE = "Tagesstart"
_PKG = "_corvin_plugin_tagesstart_core"

_load_lock = threading.Lock()
_loaded: Dict[str, Any] = {"dir": None, "stamp": None, "mods": None}
_kb_cache: Dict[str, Dict[str, str]] = {}
_kb_lock = threading.Lock()


# ── plugin loading ──────────────────────────────────────────────────────────

def plugin_dir() -> Path:
    from . import marketplace_resolve  # noqa: PLC0415
    return marketplace_resolve.resolve_builtin_dir(INDEX_ID)


def _core():
    """The plugin's ``tagesstart_core`` package, (re)loaded when its source changed on disk."""
    try:
        pdir = plugin_dir()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Tagesstart source is not available here: {type(exc).__name__}") from None
    src = pdir / "src" / "tagesstart_core"
    try:
        stamp = max(p.stat().st_mtime_ns for p in src.glob("*.py"))
    except ValueError:
        raise HTTPException(status_code=503, detail="Tagesstart source is incomplete (src/tagesstart_core)") from None
    with _load_lock:
        if _loaded["dir"] != str(pdir) or _loaded["stamp"] != stamp:
            for name in [n for n in sys.modules if n == _PKG or n.startswith(_PKG + ".")]:
                sys.modules.pop(name, None)
            spec = importlib.util.spec_from_file_location(_PKG, src / "__init__.py", submodule_search_locations=[str(src)])
            pkg = importlib.util.module_from_spec(spec)
            sys.modules[_PKG] = pkg
            spec.loader.exec_module(pkg)
            mods = {m: importlib.import_module(f"{_PKG}.{m}") for m in ("service", "textsafe", "video", "parse")}
            _loaded.update(dir=str(pdir), stamp=stamp, mods=mods)
        return _loaded["mods"]


def _enabled_for(tenant_id: str) -> bool:
    from .capabilities import _plugin_is_enabled  # noqa: PLC0415
    return bool(tenant_id) and _plugin_is_enabled(tenant_id, PLUGIN_ID)


def _plugin_settings(tenant_id: str) -> Dict[str, Any]:
    try:
        from .plugins import _load  # noqa: PLC0415
        rec = _load(tenant_id).records.get(PLUGIN_ID)
        s = getattr(rec, "settings", None)
        return dict(s) if isinstance(s, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _require_enabled(rec: session_auth.SessionRecord = Depends(require_session_csrf_on_mutation)):
    if not _enabled_for(rec.tenant_id):
        raise HTTPException(status_code=404, detail="The Tagesstart plugin is not installed and enabled for this tenant")
    return rec


router = APIRouter(prefix="/tagesstart", tags=["tagesstart"],
                   dependencies=[Depends(require_session_csrf_on_mutation), Depends(_require_enabled)])


# ── audit ───────────────────────────────────────────────────────────────────

def _chain(tenant_id: str, event: str, **details: Any) -> None:
    from core.task_tracking import service as _tt  # noqa: PLC0415
    try:
        _tt._chain(tenant_id, event, {k: v for k, v in details.items() if v is not None})
    except _tt.AuditUnavailable:
        raise HTTPException(status_code=503, detail="The audit log is unavailable; nothing was changed") from None


@contextlib.contextmanager
def _audited(tenant_id: str, event: str, **details: Any):
    """Audit-first: ``requested`` before the change (fail-closed), ``applied``/``error`` after."""
    _chain(tenant_id, event, outcome="requested", **details)
    outcome = "error"
    try:
        yield
        outcome = "applied"
    finally:
        try:
            _chain(tenant_id, event, outcome=outcome, **details)
        except HTTPException:
            logger.warning("tagesstart: closing audit record for %s not written", event)


# ── host: knowledge base + chat ─────────────────────────────────────────────

class _Host:
    def __init__(self, tenant_id: str, mods: Dict[str, Any], svc_ref: Dict[str, Any]) -> None:
        self.tenant_id = tenant_id
        self.mods = mods
        self.svc_ref = svc_ref
        self.project = (_plugin_settings(tenant_id).get("kb_project") or DEFAULT_PROJECT)

    # which knowledge base, and how to run its engine there
    def target(self):
        """``(scope, where, run)`` of the knowledge base entries go to. A REGISTERED project whose knowledge base cannot be used
        right now (folder missing, broken config, no engine) is a failure the next sync retries - never a silent switch to the
        tenant's KB, which would scatter one person's entries over two boards."""
        from core.projects import registry as _preg  # noqa: PLC0415
        from .. import kb_projection, projects_service  # noqa: PLC0415
        unavailable = self.mods["service"].HostUnavailable
        try:
            registered = _preg.get(self.tenant_id, self.project) is not None
        except Exception:  # noqa: BLE001
            registered = False
        if registered:
            found = kb_projection.project_kbs(self.tenant_id, only=self.project)
            if not found:
                why = kb_projection.project_kb_problem(self.tenant_id, self.project) or "not usable"
                raise RuntimeError(f"knowledge base of project {self.project!r}: {why}")
            docs = found[0][1]
            try:
                engine = projects_service.bound_engine(self.tenant_id)
            except Exception as exc:  # noqa: BLE001 - no bound KB: the project KB has no engine (ADR-2316 D8)
                raise RuntimeError(f"knowledge base of project {self.project!r} has no engine: {exc}") from None
            if not engine.is_file():
                raise RuntimeError(f"knowledge base of project {self.project!r} has no engine (kb.py missing)")

            def run(*args: str):
                return projects_service._project_kb_run(docs, *args, actor="operator", engine=engine, guard_git=True)
            return f"project:{self.project}", str(docs), run
        repo = kb_projection.kb_repo(self.tenant_id)
        if repo is None or not kb_projection._is_kb(repo):
            raise unavailable("no knowledge base (scripts/kb.py) is set up for this tenant")

        def run_t(*args: str):
            return kb_projection._run(repo, *args, actor="operator")
        return "tenant", str(repo), run_t

    def _kb(self, run, *args: str) -> Dict[str, Any]:
        rc, out = run(*args)
        if rc != 0 or not isinstance(out, dict) or "error" in out:
            raise RuntimeError(f"kb {args[0]} failed: {str((out or {}).get('error') if isinstance(out, dict) else out)[:160]}")
        return out

    @staticmethod
    def _exact(items: Any, title: str) -> Optional[str]:
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and it.get("title") == title and it.get("status") not in ("cancelled", "rejected"):
                    return it.get("id")
        return None

    def _find(self, run, kind: str, title: str) -> Optional[str]:
        rc, out = run("find", title, f"--type={kind}")
        return self._exact(out if rc == 0 else None, title)

    def _epic(self, run, where: str, kind: str, refresh: bool = False) -> str:
        epic_title = self.mods["service"].EPIC_TITLES[kind]
        with _kb_lock:
            cache = _kb_cache.setdefault(where, {})
            if refresh:
                cache.clear()
            if kind in cache:
                return cache[kind]
            ini = cache.get("_initiative") or self._find(run, "initiative", "Tagesstart")
            if ini is None:
                rc, out = run("find", "Tagesstart", "--type=initiative")
                ini = (out[0].get("id") if rc == 0 and isinstance(out, list) and out else None)
            if ini is None:
                ini = self._kb(run, "new", "initiative", "--title=Tagesstart")["id"]
            cache["_initiative"] = ini
            epic = self._find(run, "epic", epic_title)
            if epic is None:
                epic = self._kb(run, "new", "epic", f"--title={epic_title}", f"--initiative={ini}")["id"]
            cache[kind] = epic
            return epic

    def kb_create(self, entry: Dict[str, Any]) -> str:
        _scope, where, run = self.target()
        body = self.mods["service"].kb_body(entry)
        for attempt in (0, 1):
            epic = self._epic(run, where, entry["kind"], refresh=attempt == 1)
            try:
                out = self._kb(run, "new", "task", f"--title={entry['title']}", f"--epic={epic}",
                               "--dod=Done in Tagesstart, or removed there (then cancelled).", f"--body={body}")
                return out["id"]
            except RuntimeError:
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")

    @staticmethod
    def _settled(rc: int, out: Any) -> bool:
        """True when a status change is done or can never be done (a terminal task, a task the KB no longer has)."""
        if rc == 0:
            return True
        msg = str(out.get("error") if isinstance(out, dict) else out)
        return "terminal" in msg or "resolves to 0" in msg

    def kb_cancel(self, ref: str, reason: str) -> None:
        _scope, _where, run = self.target()
        rc, out = run("task", ref, "cancelled", f"--reason={reason}")
        if not self._settled(rc, out):
            raise RuntimeError(f"kb task {ref} cancelled failed: {str(out)[:160]}")

    def kb_done(self, ref: str) -> None:
        _scope, _where, run = self.target()
        rc, out = run("task", ref, "in_progress")
        if not self._settled(rc, out):
            raise RuntimeError(f"kb task {ref} in_progress failed: {str(out)[:160]}")
        rc, out = run("task", ref, "done")
        if not self._settled(rc, out):
            raise RuntimeError(f"kb task {ref} done failed: {str(out)[:160]}")

    # the chat "Tagesstart"
    def _session(self):
        from .. import chat_runtime  # noqa: PLC0415
        svc = self.svc_ref.get("svc")
        sid = svc.talk_sid() if svc else None
        sess = chat_runtime.get_session(self.tenant_id, sid) if sid else None
        if sess is None:
            sess = chat_runtime.create_session(self.tenant_id, CHAT_TITLE)
            if svc:
                svc.set_talk_sid(sess.sid)
        return sess

    def talk(self, user_text: str, reply_text: str, artifacts: Optional[list] = None) -> str:
        from .. import chat_runtime  # noqa: PLC0415
        sess = self._session()
        chat_runtime.record_side_turn(sess, user_text, reply_text, artifacts=artifacts)
        chat_runtime.touch(sess, increment_turn=True)
        return sess.sid


def _store_path(tenant_id: str) -> Path:
    from core.paths.tenant import tenant_home  # noqa: PLC0415
    return tenant_home(tenant_id) / "plugins" / "data" / "tagesstart" / "store.json"


def _service(tenant_id: str):
    mods = _core()
    ref: Dict[str, Any] = {}
    host = _Host(tenant_id, mods, ref)
    svc = mods["service"].Tagesstart(_store_path(tenant_id), host)
    ref["svc"] = svc
    return svc, host, mods


def _tz(name: Optional[str]):
    if not name:
        return datetime.now(timezone.utc).astimezone().tzinfo
    if len(name) > 64 or not all(c.isalnum() or c in "/_-+" for c in name):
        raise HTTPException(status_code=422, detail="tz: an IANA time zone name such as Europe/Berlin")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # Windows without the tzdata package knows NO zone at all: then every browser zone would be refused and no entry
        # could ever be made - use the host's local time instead (the console runs on the person's own machine).
        import zoneinfo  # noqa: PLC0415
        if not zoneinfo.available_timezones():
            return datetime.now(timezone.utc).astimezone().tzinfo
        raise HTTPException(status_code=422, detail=f"tz: unknown time zone {name!r}") from None


def _input_error(mods: Dict[str, Any], exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


def _state(svc, host) -> Dict[str, Any]:
    st = svc.state()
    try:
        scope, _where, _run = host.target()
        st["kb_target"] = scope
    except Exception as exc:  # noqa: BLE001
        st["kb_target"] = None if isinstance(exc, host.mods["service"].HostUnavailable) else f"project:{host.project}"
        st["kb_unavailable"] = str(exc)[:200]
    return st


# ── routes ──────────────────────────────────────────────────────────────────

class CommandBody(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(..., max_length=4000)
    tz: Optional[str] = Field(None, max_length=64)
    request_id: Optional[str] = Field(None, max_length=80)
    source: str = Field("panel", pattern="^(panel|voice|chat|prompt)$")
    lang: str = Field("de", pattern="^(de|en)$")


class EntryBody(BaseModel):
    model_config = {"extra": "forbid"}
    kind: str = Field(..., pattern="^(goal|shopping|reminder|note)$")
    title: str = Field(..., max_length=4000)
    due: Optional[datetime] = None
    request_id: Optional[str] = Field(None, max_length=80)


class DoneBody(BaseModel):
    model_config = {"extra": "forbid"}
    done: bool


class VideoBody(BaseModel):
    model_config = {"extra": "forbid"}
    source: Optional[str] = Field(None, max_length=600)
    force: bool = False


@router.get("/state")
def get_state(rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, _ = _service(rec.tenant_id)
    return _state(svc, host)


@router.get("/overview")
def get_overview(tz: Optional[str] = None, lang: str = "de",
                 rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, _host, _ = _service(rec.tenant_id)
    return {"text": svc.overview(_tz(tz), "en" if lang == "en" else "de"), "lang": "en" if lang == "en" else "de"}


@router.post("/command", status_code=201)
def post_command(body: CommandBody, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, mods = _service(rec.tenant_id)
    tz = _tz(body.tz)
    try:
        mods["textsafe"].clean_command(body.text)          # refuse before the audit record says "requested"
    except mods["textsafe"].InputError as exc:
        raise _input_error(mods, exc) from None
    with _audited(rec.tenant_id, "tagesstart.entry_created", source=body.source, via="command"):
        try:
            res = svc.command(body.text, tz=tz, source=body.source, request_id=body.request_id, lang=body.lang)
        except mods["textsafe"].InputError as exc:
            raise _input_error(mods, exc) from None
    return {"entries": res.entries, "reply": res.reply, "understood": res.understood, "repeated": res.repeated,
            "state": _state(svc, host)}


@router.post("/entries", status_code=201)
def post_entry(body: EntryBody, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, mods = _service(rec.tenant_id)
    due = body.due
    if due is not None and due.tzinfo is None:
        raise HTTPException(status_code=422, detail="due: a time with its UTC offset, e.g. 2026-12-06T09:00:00+01:00")
    try:
        mods["textsafe"].clean_title(body.title)
    except mods["textsafe"].InputError as exc:
        raise _input_error(mods, exc) from None
    with _audited(rec.tenant_id, "tagesstart.entry_created", kind=body.kind, source="panel", via="form"):
        try:
            res = svc.add(body.kind, body.title, due=due, source="panel", request_id=body.request_id)
        except mods["textsafe"].InputError as exc:
            raise _input_error(mods, exc) from None
    return {"entries": res.entries, "reply": res.reply, "repeated": res.repeated, "state": _state(svc, host)}


@router.patch("/entries/{entry_id}")
def patch_entry(entry_id: str, body: DoneBody, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, _ = _service(rec.tenant_id)
    if len(entry_id) > 40:
        raise HTTPException(status_code=404, detail="no such entry")
    with _audited(rec.tenant_id, "tagesstart.entry_changed", to="done" if body.done else "open"):
        try:
            e = svc.set_done(entry_id, body.done)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such entry") from None
    return {"entry": e, "state": _state(svc, host)}


@router.delete("/entries/{entry_id}")
def delete_entry(entry_id: str, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, _ = _service(rec.tenant_id)
    with _audited(rec.tenant_id, "tagesstart.entry_deleted", count=1):
        gone = svc.delete(entry_id)
    return {"deleted": gone, "state": _state(svc, host)}


@router.post("/examples", status_code=201)
def post_examples(rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, mods = _service(rec.tenant_id)
    with _audited(rec.tenant_id, "tagesstart.examples_seeded"):
        try:
            out = svc.seed_examples()
        except mods["textsafe"].InputError as exc:
            raise _input_error(mods, exc) from None
    return {**out, "state": _state(svc, host)}


@router.delete("/examples")
def delete_examples(rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, _ = _service(rec.tenant_id)
    with _audited(rec.tenant_id, "tagesstart.examples_removed"):
        n = svc.delete_examples()
    return {"removed": n, "state": _state(svc, host)}


@router.post("/sync")
def post_sync(rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, _ = _service(rec.tenant_id)
    out = svc.sync()
    return {**out, "state": _state(svc, host)}


@router.post("/welcome-video", status_code=201)
def post_welcome_video(body: VideoBody, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    """Put the CorvinTV welcome video into the chat "Tagesstart". Idempotent: a second call returns the video already
    posted (``force`` posts it again). A bad source posts an assistant turn naming the problem and answers 422/502 -
    the chat never shows an empty player."""
    svc, host, mods = _service(rec.tenant_id)
    video = mods["video"]
    st = svc.state()
    if not body.force and (st.get("video") or {}).get("state") == "posted" and st.get("talk_sid"):
        from .. import chat_runtime  # noqa: PLC0415
        if chat_runtime.get_session(rec.tenant_id, st["talk_sid"]) is not None:
            return {"repeated": True, "sid": st["talk_sid"], "video": st["video"]}
    source = body.source or _plugin_settings(rec.tenant_id).get("welcome_video_source") or "bundled"
    with _audited(rec.tenant_id, "tagesstart.welcome_video", source="bundled" if source == "bundled" else "url"):
        sess = host._session()
        name = video.BUNDLED_NAME
        dest = sess.workdir / "outputs" / name
        try:
            size = video.fetch_to(source, plugin_dir(), dest)
        except video.VideoSourceError as exc:
            msg = str(exc)
            host.talk("Begrüßungsvideo anzeigen", f"Das Begrüßungsvideo kann nicht angezeigt werden: {msg}")
            svc.record_video("failed", error=msg)
            invalid = msg.startswith("Ungültige") or msg.startswith("Keine") or "zu lang" in msg
            raise HTTPException(status_code=422 if invalid else 502, detail={"error": "video_source", "message": msg,
                                                                               "sid": sess.sid}) from None
        art = {"kind": "artifact", "name": name, "path": f"outputs/{name}", "mime": "video/mp4", "size": size,
               "label": "CorvinTV: Willkommen bei Tagesstart"}
        sid = host.talk("Begrüßungsvideo anzeigen",
                        "Willkommen bei Tagesstart! Hier ist ein kurzes CorvinTV-Video, das zeigt, was du hier tun kannst.",
                        artifacts=[art])
        v = svc.record_video("posted", name=name)
    return {"repeated": False, "sid": sid, "video": v, "artifact": art}

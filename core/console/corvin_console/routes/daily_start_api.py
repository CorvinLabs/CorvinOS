"""Daily Start - the console routes of the marketplace plugin ``plugin:buildin-knowledge_management-daily_start``.

The plugin's behaviour lives in Corvin-Marketplace (``plugins/buildin/knowledge_management/daily_start/src/daily_start_core``)
and is loaded from the resolved plugin directory by file path, under a private package name - the same pattern as the
CorvinTV routes (``video_producer_api.py``). This module only supplies what the plugin cannot do itself, the HOST:

* the per-tenant store path (``<tenant_home>/plugins/data/daily_start/store.json``);
* the knowledge-base mirror: an entry becomes a task in the knowledge base of the project ``daily-start`` (created from a
  project template, ADR-2318) when it exists - and NOWHERE else: without the project the entry stays in the plugin
  (``unavailable``, written once the project exists). The tenant's own knowledge base is never used: for the operator it
  is the Corvin-Knowledge repository, which is pushed to GitHub, and personal entries must stay on this machine (review
  round 1, B5). A project KB is run by the tenant's BOUND engine (ADR-2316 D8) through ``projects_service._project_kb_run``;
  a create is idempotent per entry (the key line ``- daily start id: e_...`` in the task body is searched before every
  write and after a failed one - R2-B6); a delete CANCELS the task (``kb task ... cancelled``) - status only ever changes
  through ``kb task``, and only in the knowledge base the task was written to (``kb.where``, even after ``kb_project``
  changed, as long as that project is registered - R2-B3), on the task with the recorded uid (B1). A plugin older than
  1.2.0 gets no knowledge-base writes at all (R2-5);
* the conversation mirror: every entry is recorded as a side turn in the chat "Daily Start" (``chat_runtime.record_side_turn``,
  which passes the same pre-spawn gate as any turn), so it appears in the Chats list; a turn that did not reach the chat's
  log is owed and retried;
* the welcome video: the CorvinTV intro is copied into that chat's workdir and recorded as a video artifact, or - when the
  source is invalid or unreachable - an assistant turn that says so (never an empty player);
* the carry-over from the plugin's earlier name: until 1.0.0 the plugin was "Tagesstart" (plugin id ``tagesstart``,
  store ``plugins/data/tagesstart/store.json``, routes ``/tagesstart``). The first time Daily Start is opened on a tenant
  that has the old store and no new one, the old store is COPIED (never moved, never deleted) into the new path, audited
  as ``daily_start.store_migrated``. The copy keeps the entries and their knowledge-base task ids, and each records the
  knowledge base its task lives in (``kb.where``; also in ``migrated-from-tagesstart.json``): the old project when it is
  registered, else the tenant's KB - a task id is only meaningful in its own KB. Tasks in the tenant's KB are left as they
  are (Daily Start no longer writes there); new entries go to the project ``daily-start``. The chat starts fresh as
  "Daily Start"; the old chat "Tagesstart", the old project and the old plugin registry record are left as they are.

The plugin package is reloaded when its source changes on disk; the locks a store needs are kept here, not in the
reloaded package (B11). That reload is attribution, not a security boundary: the plugin runs in the console process like
every in-process plugin.

Every route needs a console session (CSRF on mutations) AND the plugin installed + enabled for the session's tenant
(404 otherwise, like every absent surface). Mutations are audited FIRST and fail closed (503 when the chain does not
commit); audit details carry kinds and counts, never an entry's text. ``POST /sync`` has no audit record of its own: it
only carries out writes an earlier, audited request asked for (and the knowledge base records each of them in its own
audit log). Handlers are sync ``def``: the knowledge-base calls are subprocesses and run in the threadpool, never on the
event loop; one sync does a bounded amount of work (the plugin's ``SYNC_MAX_KB_OPS``/``SYNC_MAX_SECONDS``).
"""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import auth as session_auth
from ..deps import require_session_csrf_on_mutation

logger = logging.getLogger("corvin.daily_start")

INDEX_ID = "plugin:buildin-knowledge_management-daily_start"
PLUGIN_ID = "daily_start"
DEFAULT_PROJECT = "daily-start"
CHAT_TITLE = "Daily Start"
_PKG = "_corvin_plugin_daily_start_core"
# The plugin's name until 1.0.0 (renamed 2026-12-06): only read, to carry an earlier store over once.
LEGACY_PLUGIN_ID = "tagesstart"
LEGACY_PROJECT = "tagesstart"
_MIGRATION_MARK = "migrated-from-tagesstart.json"
_MAX_LEGACY_STORE = 8 * 1024 * 1024
_migrate_lock = threading.Lock()

_load_lock = threading.Lock()
_loaded: Dict[str, Any] = {"dir": None, "stamp": None, "mods": None}
_kb_cache: Dict[str, Dict[str, str]] = {}


# ── plugin loading ──────────────────────────────────────────────────────────

def plugin_dir() -> Path:
    from . import marketplace_resolve  # noqa: PLC0415
    return marketplace_resolve.resolve_builtin_dir(INDEX_ID)


def _core():
    """The plugin's ``daily_start_core`` package, (re)loaded when its source changed on disk."""
    try:
        pdir = plugin_dir()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Daily Start source is not available here: {type(exc).__name__}") from None
    src = pdir / "src" / "daily_start_core"
    try:
        stamp = max(p.stat().st_mtime_ns for p in src.glob("*.py"))
    except ValueError:
        raise HTTPException(status_code=503, detail="Daily Start source is incomplete (src/daily_start_core)") from None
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


def _plugin_settings(tenant_id: str, plugin_id: str = PLUGIN_ID) -> Dict[str, Any]:
    try:
        from .plugins import _load  # noqa: PLC0415
        rec = _load(tenant_id).records.get(plugin_id)
        s = getattr(rec, "settings", None)
        return dict(s) if isinstance(s, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _require_enabled(rec: session_auth.SessionRecord = Depends(require_session_csrf_on_mutation)):
    if not _enabled_for(rec.tenant_id):
        raise HTTPException(status_code=404, detail="The Daily Start plugin is not installed and enabled for this tenant")
    return rec


router = APIRouter(prefix="/daily-start", tags=["daily-start"],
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
            logger.warning("daily_start: closing audit record for %s not written", event)


# ── host: knowledge base + chat ─────────────────────────────────────────────

#: Locks per store path, held HERE and not in the plugin package: ``_core()`` reloads that package when its source changes,
#: and module-local locks would then differ between requests that started before and after the reload (review round 1, B11).
_store_locks: Dict[str, tuple] = {}
#: One lock per knowledge base (its folder) for finding/creating the initiative and epics - never one for all tenants (B9).
_kb_locks: Dict[str, threading.Lock] = {}
#: One lock per tenant around finding/creating the chat "Daily Start" - two first entries must not make two chats (B10).
_session_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _locks_for(path: Path) -> tuple:
    with _locks_guard:
        return _store_locks.setdefault(str(path), (threading.RLock(), threading.RLock()))


def _named_lock(table: Dict[str, threading.Lock], key: str) -> threading.Lock:
    with _locks_guard:
        return table.setdefault(key, threading.Lock())


class _Host:
    host_api = 2

    def __init__(self, tenant_id: str, mods: Dict[str, Any], svc_ref: Dict[str, Any]) -> None:
        self.tenant_id = tenant_id
        self.mods = mods
        self.svc_ref = svc_ref
        self.project = _kb_project(tenant_id)
        self.legacy_where = _legacy_where(tenant_id)

    # which knowledge base, and how to run its engine there
    def _registered(self, pid: str) -> bool:
        from core.projects import registry as _preg  # noqa: PLC0415
        try:
            return bool(pid) and _preg.get(self.tenant_id, pid) is not None
        except Exception:  # noqa: BLE001
            return False

    def _project_run(self, pid: str):
        """``(scope, where, run)`` of the REGISTERED project ``pid``'s knowledge base. Not registered: ``HostUnavailable``;
        registered but unusable right now (folder missing, broken config, no engine): ``RuntimeError`` - retried."""
        from .. import kb_projection, projects_service  # noqa: PLC0415
        if not self._registered(pid):
            raise self.mods["service"].HostUnavailable(f"no Daily Start project: the project {pid!r} does not exist yet")
        found = kb_projection.project_kbs(self.tenant_id, only=pid)
        if not found:
            why = kb_projection.project_kb_problem(self.tenant_id, pid) or "not usable"
            raise RuntimeError(f"knowledge base of project {pid!r}: {why}")
        docs = found[0][1]
        try:
            engine = projects_service.bound_engine(self.tenant_id)
        except Exception as exc:  # noqa: BLE001 - no bound KB: the project KB has no engine (ADR-2316 D8)
            raise RuntimeError(f"knowledge base of project {pid!r} has no engine: {exc}") from None
        if not engine.is_file():
            raise RuntimeError(f"knowledge base of project {pid!r} has no engine (kb.py missing)")

        def run(*args: str):
            return projects_service._project_kb_run(docs, *args, actor="operator", engine=engine, guard_git=True)
        return f"project:{pid}", str(docs), run

    def target(self):
        """``(scope, where, run)`` of the knowledge base NEW entries go to: the REGISTERED project ``kb_project`` (default
        ``daily-start``) and nothing else. Without it there is no target (``HostUnavailable``: the entries stay in the plugin
        and are written once the project exists) - never the tenant's own knowledge base, which for the operator is the
        published Corvin-Knowledge repository (review round 1, B5)."""
        return self._project_run(self.project)

    def _kb(self, run, *args: str) -> Dict[str, Any]:
        rc, out = run(*args)
        if rc != 0 or not isinstance(out, dict) or "error" in out:
            raise RuntimeError(f"kb {args[0]} failed: {str((out or {}).get('error') if isinstance(out, dict) else out)[:160]}")
        return out

    @staticmethod
    def _exact_all(items: Any, title: str, kind: str) -> list:
        """Ids of the live entities of ``kind`` whose title is EXACTLY ``title`` (``kb find`` is a ranked text search)."""
        out = []
        if isinstance(items, list):
            for it in items:
                if (isinstance(it, dict) and it.get("title") == title and it.get("type") == kind
                        and it.get("status") not in ("cancelled", "rejected") and it.get("id")):
                    out.append(it["id"])
        return out

    def _find_all(self, run, kind: str, title: str) -> list:
        rc, out = run("find", title, f"--type={kind}", "--limit=200")
        return self._exact_all(out if rc == 0 else None, title, kind)

    def _epic(self, run, where: str, kind: str, refresh: bool = False) -> str:
        """The epic for ``kind`` under THE initiative "Daily Start" of this knowledge base: only an exact title match, and an
        epic only when its parent is that initiative - never the first hit of a fuzzy search, never a same-named epic of
        another initiative (review round 1, B4)."""
        epic_title = self.mods["service"].EPIC_TITLES[kind]
        with _named_lock(_kb_locks, where):
            cache = _kb_cache.setdefault(where, {})
            if refresh:
                cache.clear()
            if kind in cache:
                return cache[kind]
            ini = cache.get("_initiative")
            if ini is None:
                found = self._find_all(run, "initiative", "Daily Start")
                ini = sorted(found)[0] if found else self._kb(run, "new", "initiative", "--title=Daily Start")["id"]
                cache["_initiative"] = ini
            epic = None
            for cand in sorted(self._find_all(run, "epic", epic_title)):
                rc, shown = run("show", cand)
                if rc == 0 and isinstance(shown, dict) and shown.get("parent") == ini:
                    epic = cand
                    break
            if epic is None:
                epic = self._kb(run, "new", "epic", f"--title={epic_title}", f"--initiative={ini}")["id"]
            cache[kind] = epic
            return epic

    def _written(self, run, where: str, entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The task already written for this entry, if any: a task whose body carries the entry's key line
        (``- daily start id: e_...``, ``service.kb_body``) - the idempotency key of a create (R2-B6). ``kb find`` narrows the
        candidates (a ranked text search), the task FILE decides: only an exact key line counts, never a title that merely
        mentions the id. A live task wins over a cancelled one; among equals the lowest id."""
        key = f"- daily start id: {entry['id']}"
        rc, hits = run("find", entry["id"], "--type=task", "--limit=50")
        if rc != 0 or not isinstance(hits, list):
            raise RuntimeError(f"kb find failed while looking for the task of {entry['id']}: {str(hits)[:160]}")
        root = Path(where).resolve()
        found = []
        for h in hits:
            if not (isinstance(h, dict) and h.get("type") == "task" and h.get("id") and isinstance(h.get("path"), str)):
                continue
            path = (root / h["path"]).resolve()
            if root not in path.parents or not path.is_file() or path.is_symlink():
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                continue
            if key in (ln.strip() for ln in lines):
                found.append((h.get("status") == "cancelled", h["id"]))
        if not found:
            return None
        ref = sorted(found)[0][1]
        rc, shown = run("show", ref)
        uid = shown.get("uid") if rc == 0 and isinstance(shown, dict) else None
        return {"ref": ref, "uid": uid}

    def _epic_gone(self, run, epic: str) -> bool:
        rc, out = run("show", epic)
        msg = str(out.get("error") if isinstance(out, dict) else out)
        return rc != 0 and "resolves to 0" in msg

    def kb_create(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Write the entry's task - once. Before writing, the knowledge base is searched for a task carrying the entry's key
        (written by an earlier attempt that failed after the write, or before a crash; R2-B6); a failed write is followed by
        the same search, and the write is retried only when the cached epic vanished - never blindly."""
        scope, where, run = self.target()
        have = self._written(run, where, entry)
        if have:
            return {**have, "where": scope}
        body = self.mods["service"].kb_body(entry)
        epic = self._epic(run, where, entry["kind"])

        def write(ep: str) -> Dict[str, Any]:
            out = self._kb(run, "new", "task", f"--title={entry['title']}", f"--epic={ep}",
                           "--dod=Done in Daily Start, or removed there (then cancelled).", f"--body={body}")
            return {"ref": out["id"], "uid": out.get("uid"), "where": scope}
        try:
            return write(epic)
        except RuntimeError:
            have = self._written(run, where, entry)     # the write may have happened before the error (a timeout)
            if have:
                return {**have, "where": scope}
            if not self._epic_gone(run, epic):
                raise                                    # an ordinary failure: the next sync tries again (and searches)
        return write(self._epic(run, where, entry["kind"], refresh=True))

    def _mismatch(self, msg: str, permanent: bool = False):
        cls = getattr(self.mods["service"], "KbMismatch", None)
        return cls(msg, permanent=permanent) if cls else RuntimeError(msg)

    def _status_target(self, entry: Any):
        """``(scope, where, run)`` of the knowledge base the entry's task LIVES in (``kb.where``) - which is not the target
        of new entries when ``kb_project`` changed since (R2-B3). A task is changed only there: when that project is still
        registered, through its own knowledge base; when it is no longer registered the change is impossible for good
        (``KbMismatch(permanent)``, the entry says so); a task in the tenant's own knowledge base is never Daily Start's
        (B5)."""
        if isinstance(entry, str):                      # a 1.1.0 plugin passes only the id: nothing to check it against
            raise self._mismatch("this Daily Start version does not record where its tasks live; update the plugin")
        kb = entry.get("kb") or {}
        where = kb.get("where") or self.legacy_where
        if where == "tenant":
            raise self._mismatch(f"task {kb.get('ref')} lives in the tenant's own knowledge base, which Daily Start no "
                                 "longer writes to; it is left as it is", permanent=True)
        if not where:
            return self.target()                        # an entry written before 1.2.0 recorded where: the current target
        pid = where[len("project:"):] if where.startswith("project:") else ""
        if not pid:
            raise self._mismatch(f"task {kb.get('ref')} lives in {where!r}, which Daily Start does not know", permanent=True)
        if not self._registered(pid):
            raise self._mismatch(f"task {kb.get('ref')} lives in project {pid!r}, which no longer exists here; its status "
                                 "there was not changed", permanent=True)
        return self._project_run(pid)

    def _own_task(self, entry: Dict[str, Any], scope: str, run) -> tuple:
        """``(ref, status)`` of the entry's task - only when that knowledge base still has it as the same task (uid).
        Anything else raises :class:`KbMismatch`: a status change is never made on another task (review round 1, B1).
        ``kb ... resolves to 0`` is a task the KB does not have, never "already done"."""
        kb = entry.get("kb") or {}
        ref, uid = kb.get("ref"), kb.get("uid")
        rc, out = run("show", ref)
        if rc != 0 or not isinstance(out, dict) or out.get("type") != "task":
            msg = str(out.get("error") if isinstance(out, dict) else out)
            if "resolves to 0" in msg or (rc == 0 and isinstance(out, dict)):
                raise self._mismatch(f"task {ref} is no longer in {scope}", permanent=True)
            raise RuntimeError(f"kb show {ref} failed: {msg[:160]}")
        if uid and out.get("uid") != uid:
            raise self._mismatch(f"{ref} in {scope} is another task now (its uid differs)", permanent=True)
        if not uid and out.get("title") != entry.get("title"):
            raise self._mismatch(f"{ref} in {scope} is not this entry's task (its title differs)", permanent=True)
        return ref, out.get("status")

    def kb_cancel(self, entry: Any, reason: str) -> None:
        scope, _where, run = self._status_target(entry)
        ref, status = self._own_task(entry, scope, run)
        if status in ("cancelled", "done"):
            return                                       # already settled; done is terminal and stays done
        rc, out = run("task", ref, "cancelled", f"--reason={reason}")
        if rc != 0:
            raise RuntimeError(f"kb task {ref} cancelled failed: {str(out)[:160]}")

    def kb_done(self, entry: Any) -> None:
        scope, _where, run = self._status_target(entry)
        ref, status = self._own_task(entry, scope, run)
        if status == "done":
            return
        if status == "cancelled":
            raise self._mismatch(f"task {ref} was cancelled in {scope}; it is left as it is", permanent=True)
        if status != "in_progress":
            rc, out = run("task", ref, "in_progress")
            if rc != 0:
                raise RuntimeError(f"kb task {ref} in_progress failed: {str(out)[:160]}")
        rc, out = run("task", ref, "done")
        if rc != 0:
            raise RuntimeError(f"kb task {ref} done failed: {str(out)[:160]}")

    # the chat "Daily Start"
    def _session(self):
        from .. import chat_runtime  # noqa: PLC0415
        with _named_lock(_session_locks, self.tenant_id):
            svc = self.svc_ref.get("svc")
            sid = svc.talk_sid() if svc else None
            sess = chat_runtime.get_session(self.tenant_id, sid) if sid else None
            if sess is None:
                sess = chat_runtime.create_session(self.tenant_id, CHAT_TITLE)
                if svc:
                    svc.set_talk_sid(sess.sid)
            return sess

    def talk(self, user_text: str, reply_text: str, artifacts: Optional[list] = None) -> str:
        """Record one side turn. ``record_side_turn`` never raises, so success is checked on its effect: the chat's turns
        log must have grown - otherwise the turn is owed and the next sync tries again (review round 1, B10)."""
        from .. import chat_runtime  # noqa: PLC0415
        sess = self._session()
        log = chat_runtime._turns_path(self.tenant_id, sess.sid)

        def size() -> int:
            try:
                return log.stat().st_size
            except OSError:
                return -1
        before = size()
        chat_runtime.record_side_turn(sess, user_text, reply_text, artifacts=artifacts)
        if size() <= before:
            raise RuntimeError("the chat turn was not recorded")
        chat_runtime.touch(sess, increment_turn=True)
        return sess.sid


class _OldPluginHost(_Host):
    """The host for a Daily Start plugin older than 1.2.0 (no ``HOST_API``: ``kb_create`` -> id string, ``kb_cancel(id)``,
    ``kb_done(id)``). Such a plugin cannot record WHERE a task lives, and the host cannot tell a task id of one knowledge base
    from the same id in another - so it gets NO knowledge-base writes: its entries stay in the plugin, the state says
    "update the plugin", and once the plugin is 1.2.0 or newer they are written like any kept entry (R2-5). The chat
    mirror works as before."""

    host_api = 1
    WHY = ("this Daily Start plugin is older than 1.2.0 and cannot record where its tasks live, so nothing is written to "
           "the Tasks board - update the plugin")

    def target(self):
        raise self.mods["service"].HostUnavailable(self.WHY)

    def kb_create(self, entry: Any) -> Any:
        raise self.mods["service"].HostUnavailable(self.WHY)

    def kb_cancel(self, entry: Any, reason: str) -> None:
        raise self.mods["service"].HostUnavailable(self.WHY)

    def kb_done(self, entry: Any) -> None:
        raise self.mods["service"].HostUnavailable(self.WHY)


def _store_path(tenant_id: str) -> Path:
    from core.paths.tenant import tenant_home  # noqa: PLC0415
    return tenant_home(tenant_id) / "plugins" / "data" / "daily_start" / "store.json"


def _legacy_store_path(tenant_id: str) -> Path:
    from core.paths.tenant import tenant_home  # noqa: PLC0415
    return tenant_home(tenant_id) / "plugins" / "data" / LEGACY_PLUGIN_ID / "store.json"


def _migration(tenant_id: str) -> Optional[Dict[str, Any]]:
    """The carry-over record written by :func:`_migrate_legacy_store`, or None when nothing was carried over."""
    mark = _store_path(tenant_id).parent / _MIGRATION_MARK
    try:
        if mark.is_symlink():
            return None
        data = json.loads(mark.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _kb_project(tenant_id: str) -> str:
    """The project whose knowledge base receives NEW entries: the operator's setting, else the default project
    ``daily-start``. (A store carried over from Tagesstart keeps its tasks where they are - see :func:`_legacy_where` - but
    its new entries go here like everyone else's.)"""
    chosen = _plugin_settings(tenant_id).get("kb_project")
    if isinstance(chosen, str) and chosen:
        return chosen
    return DEFAULT_PROJECT


def _legacy_where(tenant_id: str) -> Optional[str]:
    """Where the tasks of a store carried over from Tagesstart live, for entries that do not record it themselves (stores
    migrated before 1.2.0): ``project:<id>`` or ``tenant``. Read from the carry-over record whether or not its final ``done``
    mark was written - the task ids are there either way (review round 1, B6)."""
    m = _migration(tenant_id)
    if not m or not isinstance(m.get("kb_project"), str):
        return None
    return f"project:{m['kb_project']}" if m["kb_project"] else "tenant"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".migrate-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _migrate_legacy_store(tenant_id: str) -> None:
    """Copy a store the plugin kept under its earlier name (Tagesstart) into Daily Start's path, once.

    Runs only when Daily Start has no store yet and the old one is a plain, well-formed schema-1 file; the old file is
    opened read-only without following a link and is never changed. Every copied entry that has a task records where that
    task lives (``kb.where``), so it is only ever changed there. Anything unexpected leaves both paths as they are and Daily
    Start starts empty. A carry-over interrupted after the store was written is completed (its record marked done), never
    repeated."""
    new = _store_path(tenant_id)
    with _migrate_lock:
        m = _migration(tenant_id)
        if new.exists() or new.is_symlink():
            if m and not m.get("done") and not new.is_symlink():
                m["done"] = True                    # the store was written, the final mark was not: finish the record
                with contextlib.suppress(OSError):
                    _write_private(new.parent / _MIGRATION_MARK, json.dumps(m))
            return
        if m and m.get("done"):
            return  # carried over once; an operator who removed the new store gets an empty one, not the old one again
        old = _legacy_store_path(tenant_id)
        if old.is_symlink() or not old.is_file():
            return
        try:
            fd = os.open(str(old), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                raw = fh.read(_MAX_LEGACY_STORE + 1)
            if len(raw) > _MAX_LEGACY_STORE:
                raise ValueError("too large")
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("entries"), list) or data.get("schema") != 1:
                raise ValueError("unexpected shape")
        except (OSError, ValueError) as exc:
            logger.warning("daily_start: the earlier Tagesstart store is not carried over: %s", type(exc).__name__)
            return
        entries = [e for e in data["entries"] if isinstance(e, dict)]
        has_refs = any(isinstance(e.get("kb"), dict) and e["kb"].get("ref") for e in entries)
        legacy = _plugin_settings(tenant_id, LEGACY_PLUGIN_ID).get("kb_project")
        legacy = legacy if isinstance(legacy, str) and legacy else LEGACY_PROJECT
        try:
            from core.projects import registry as _preg  # noqa: PLC0415
            legacy_registered = _preg.get(tenant_id, legacy) is not None
        except Exception:  # noqa: BLE001
            legacy_registered = False
        pin = (legacy if legacy_registered else "") if has_refs else None
        if pin is not None:
            for e in entries:
                if isinstance(e.get("kb"), dict) and e["kb"].get("ref") and not e["kb"].get("where"):
                    e["kb"]["where"] = f"project:{pin}" if pin else "tenant"
        data["entries"] = entries
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        meta["talk_sid"] = None  # Daily Start gets its own chat; the chat "Tagesstart" keeps its history
        meta["video"] = {"state": "none", "name": None, "error": None, "at": None}
        data["meta"] = meta
        record: Dict[str, Any] = {"from": LEGACY_PLUGIN_ID, "entries": len(entries),
                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "done": False}
        if pin is not None:
            record["kb_project"] = pin
        with _audited(tenant_id, "daily_start.store_migrated", count=len(entries),
                      kb="none" if pin is None else ("project" if pin else "tenant")):
            mark = new.parent / _MIGRATION_MARK
            _write_private(mark, json.dumps(record))
            _write_private(new, json.dumps(data, ensure_ascii=False, indent=1))
            record["done"] = True
            _write_private(mark, json.dumps(record))


def _service(tenant_id: str):
    _migrate_legacy_store(tenant_id)
    mods = _core()
    ref: Dict[str, Any] = {}
    path = _store_path(tenant_id)
    if getattr(mods["service"], "HOST_API", 1) >= 2:
        host = _Host(tenant_id, mods, ref)
        svc = mods["service"].DailyStart(path, host, locks=_locks_for(path))
    else:  # a plugin before 1.2.0: its own locks, and no knowledge-base writes at all (R2-5)
        host = _OldPluginHost(tenant_id, mods, ref)
        svc = mods["service"].DailyStart(path, host)
    ref["svc"] = svc
    return svc, host, mods


_OFFSET = re.compile(r"^(?:UTC)?([+-])(\d{2}):?(\d{2})$")


def _local_zone():
    """The host's own zone WITH its daylight-saving rules (a fixed offset taken today puts a reminder made in winter for a
    summer date an hour off). ``/etc/localtime`` on Linux/macOS; else (Windows) the current offset - the best there is."""
    with contextlib.suppress(OSError, ValueError, ZoneInfoNotFoundError):
        if Path("/etc/localtime").exists():
            with open("/etc/localtime", "rb") as fh:
                return ZoneInfo.from_file(fh, key="localtime")
    return datetime.now(timezone.utc).astimezone().tzinfo


def _tz(name: Optional[str]):
    """The person's time zone. An IANA name the host does not know is refused (422) - never replaced by another zone,
    which would store "at nine" at the wrong hour. A host without a time-zone database (no tzdata, no /usr/share/zoneinfo)
    knows only "UTC" and fixed offsets ("+01:00") and says so (review round 1, C3)."""
    if not name:
        return _local_zone()
    if len(name) > 64 or not all(c.isalnum() or c in "/_-+:" for c in name):
        raise HTTPException(status_code=422, detail="tz: an IANA time zone name such as Europe/Berlin")
    if name in ("UTC", "Etc/UTC", "Z"):
        return timezone.utc
    m = _OFFSET.match(name)
    if m:
        h, mi = int(m.group(2)), int(m.group(3))
        if h > 14 or mi > 59:
            raise HTTPException(status_code=422, detail=f"tz: {name!r} is not a UTC offset")
        sign = 1 if m.group(1) == "+" else -1
        return timezone(sign * timedelta(hours=h, minutes=mi))
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        import zoneinfo  # noqa: PLC0415
        if not zoneinfo.available_timezones():
            raise HTTPException(status_code=422, detail=(
                f"tz: this machine has no time-zone database, so {name!r} cannot be resolved; install the Python "
                "package tzdata (pip install tzdata) - until then only UTC and offsets such as +01:00 work")) from None
        raise HTTPException(status_code=422, detail=(
            f"tz: unknown time zone {name!r} - the browser did not name a time zone this console knows (Chromium "
            "reports 'Etc/Unknown' on some hosts), so a time such as 'tomorrow at 9' cannot be placed; reload the "
            "panel (Daily Start 1.2.4's panel sends the browser's UTC offset instead) or send an offset such as "
            "+01:00")) from None


def _tz_if_known(name: Optional[str]):
    """``(zone or None, ignored name or None)`` for a request where the zone is only a HINT - ``POST /sync`` and ``POST
    /examples`` fix floating examples in it. A well-formed name this host cannot resolve (``Etc/Unknown``, which
    Chromium reports on some hosts, R5-3) is "no zone": nothing is fixed (the example stays "15:00, your time"), the
    sync still runs - it used to answer 422 and the panel's first load failed. A malformed name stays 422."""
    if not name:
        return None, None
    try:
        return _tz(name), None
    except HTTPException:
        if len(name) > 64 or not all(c.isalnum() or c in "/_-+:" for c in name):
            raise
        return None, name


def _input_error(mods: Dict[str, Any], exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


def _state(svc, host) -> Dict[str, Any]:
    st = svc.state()
    st["kb_project"] = host.project
    try:
        scope, _where, _run = host.target()
        st["kb_target"] = scope
    except Exception as exc:  # noqa: BLE001
        no_project = isinstance(exc, host.mods["service"].HostUnavailable)
        st["kb_target"] = None if no_project else f"project:{host.project}"
        st["kb_unavailable"] = str(exc)[:200]
    return st


#: How long fixing floating examples waits for a running sync (a sync is bounded by the plugin's SYNC_MAX_SECONDS).
_PIN_WAIT_S = 30.0


def _pin_floating(tenant_id: str, svc, tz) -> int:
    """Fix examples seeded without the person's zone (``floating``: a chat build on the server) in the zone the browser
    sent (R3-B5). Only with a zone the PERSON sent - never the host's own, which is exactly the wrong one. A plugin
    before 1.2.2 has no floating entries (and no ``pin_floating``): nothing to do."""
    if tz is None or not hasattr(svc, "pin_floating"):
        return 0
    # Check and fix under the store's mirror lock (the order every sync takes: mirror, then store), so two panel loads at
    # once audit ONE "zone_fixed": the second waits, finds nothing floating and writes nothing (review round 4). Busy for
    # longer than a sync may take: nothing is fixed now and nothing audited - the next load fixes it.
    lock = getattr(svc, "mirror_lock", None)
    if lock is not None and not lock.acquire(timeout=_PIN_WAIT_S):
        return 0
    try:
        if not int(svc.state().get("floating") or 0):
            return 0
        with _audited(tenant_id, "daily_start.entry_changed", to="zone_fixed", via="sync"):
            return int(svc.pin_floating(tz) or 0)
    finally:
        if lock is not None:
            lock.release()


# ── routes ──────────────────────────────────────────────────────────────────

class CommandBody(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(..., max_length=4000)
    tz: Optional[str] = Field(None, max_length=64)
    request_id: Optional[str] = Field(None, max_length=80)
    source: str = Field("panel", pattern="^(panel|voice|chat|prompt)$")
    lang: str = Field("en", pattern="^(de|en)$")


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
def get_overview(tz: Optional[str] = None, lang: str = "en",
                 rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, _host, _ = _service(rec.tenant_id)
    chosen = "de" if lang == "de" else "en"
    return {"text": svc.overview(_tz(tz), chosen), "lang": chosen}


@router.post("/command", status_code=201)
def post_command(body: CommandBody, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, mods = _service(rec.tenant_id)
    tz = _tz(body.tz)
    try:
        mods["textsafe"].clean_command(body.text)          # refuse before the audit record says "requested"
    except mods["textsafe"].InputError as exc:
        raise _input_error(mods, exc) from None
    if body.tz:
        _pin_floating(rec.tenant_id, svc, tz)
    with _audited(rec.tenant_id, "daily_start.entry_created", source=body.source, via="command"):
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
    with _audited(rec.tenant_id, "daily_start.entry_created", kind=body.kind, source="panel", via="form"):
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
    with _audited(rec.tenant_id, "daily_start.entry_changed", to="done" if body.done else "open"):
        try:
            e = svc.set_done(entry_id, body.done)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such entry") from None
    return {"entry": e, "state": _state(svc, host)}


@router.delete("/entries/{entry_id}")
def delete_entry(entry_id: str, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, _ = _service(rec.tenant_id)
    with _audited(rec.tenant_id, "daily_start.entry_deleted", count=1):
        gone = svc.delete(entry_id)
    return {"deleted": gone, "state": _state(svc, host)}


class ExamplesBody(BaseModel):
    model_config = {"extra": "forbid"}
    tz: Optional[str] = Field(None, max_length=64)


def _takes_tz(fn) -> bool:
    import inspect  # noqa: PLC0415
    try:
        return "tz" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


@router.post("/examples", status_code=201)
def post_examples(body: Optional[ExamplesBody] = None,
                  rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    """Seed the starter examples in the person's time zone (``tz``, the browser's; R2-B10) - the example reminder is at
    15:00 there. Without ``tz`` (a chat build runs on the server, which does not know the browser's zone): plugin 1.2.2+
    keeps the example reminder ``floating`` and out of the knowledge base until the panel sends its zone (``POST /sync
    {"tz"}`` on its first load) - R3-B5; an older plugin puts it in the host's own zone, as before."""
    svc, host, mods = _service(rec.tenant_id)
    tz, ignored = _tz_if_known(body.tz if body else None)
    with _audited(rec.tenant_id, "daily_start.examples_seeded"):
        try:
            out = svc.seed_examples(tz=tz) if tz is not None and _takes_tz(svc.seed_examples) else svc.seed_examples()
        except mods["textsafe"].InputError as exc:
            raise _input_error(mods, exc) from None
    _pin_floating(rec.tenant_id, svc, tz)                  # seeded earlier without a zone: fixed now that one is known
    return {**out, **({"zone_unknown": ignored} if ignored else {}), "state": _state(svc, host)}


@router.delete("/examples")
def delete_examples(rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    svc, host, _ = _service(rec.tenant_id)
    with _audited(rec.tenant_id, "daily_start.examples_removed"):
        n = svc.delete_examples()
    return {"removed": n, "state": _state(svc, host)}


class SyncBody(BaseModel):
    model_config = {"extra": "forbid"}
    tz: Optional[str] = Field(None, max_length=64)


@router.post("/sync")
def post_sync(body: Optional[SyncBody] = None,
              rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    """Write what is still owed. With ``tz`` (the panel sends the browser's zone on its first load) the examples a chat
    build seeded without a zone are fixed in it first - and only then written to the knowledge base (R3-B5). A zone this
    host cannot resolve (``Etc/Unknown``) fixes nothing and is named back as ``zone_unknown``; the sync runs (R5-3)."""
    svc, host, _ = _service(rec.tenant_id)
    tz, ignored = _tz_if_known(body.tz if body else None)
    pinned = _pin_floating(rec.tenant_id, svc, tz) if tz is not None else 0
    out = svc.sync()
    return {**out, "pinned": pinned, **({"zone_unknown": ignored} if ignored else {}), "state": _state(svc, host)}


@router.post("/welcome-video", status_code=201)
def post_welcome_video(body: VideoBody, rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Dict[str, Any]:
    """Put the CorvinTV welcome video into the chat "Daily Start". Idempotent: a second call returns the video already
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
    with _audited(rec.tenant_id, "daily_start.welcome_video", source="bundled" if source == "bundled" else "url"):
        sess = host._session()
        name = video.BUNDLED_NAME
        dest = sess.workdir / "outputs" / name
        try:
            size = video.fetch_to(source, plugin_dir(), dest)
        except video.VideoSourceError as exc:
            msg = str(exc)
            host.talk("Show the welcome video", f"The welcome video cannot be shown: {msg}")
            svc.record_video("failed", error=msg)
            # whose fault it is comes from the error's kind, never from its sentence (R3-B7: "The video took too long to
            # download" matched a search for "too long" and was answered 422). A plugin before 1.2.2 has no kind: only
            # its exact refusal sentences count as invalid then.
            kind = getattr(exc, "kind", None)
            if kind is None:
                kind = "invalid" if (msg.startswith(("Invalid video source", "No video source"))
                                     or msg == "The video source is too long.") else "unreachable"
            invalid = kind == "invalid"
            raise HTTPException(status_code=422 if invalid else 502, detail={"error": "video_source", "message": msg,
                                                                               "sid": sess.sid}) from None
        art = {"kind": "artifact", "name": name, "path": f"outputs/{name}", "mime": "video/mp4", "size": size,
               "label": "CorvinTV: Welcome to Daily Start"}
        sid = host.talk("Show the welcome video",
                        "Welcome to Daily Start! Here is a short CorvinTV video that shows what you can do here.",
                        artifacts=[art])
        v = svc.record_video("posted", name=name)
    return {"repeated": False, "sid": sid, "video": v, "artifact": art}

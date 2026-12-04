"""ADR-0190 M4/M5/M6 — consolidated orchestration MCP server over stdio.

Transport: line-delimited JSON-RPC 2.0 on stdin/stdout (same shape as the
forge / skill-forge / corvin_delegate MCP servers — this file mirrors
``core/delegate/corvin_delegate/mcp_server.py``'s protocol skeleton).

Six tools across three previously chat-unreachable subsystems:

  - ``workflow_run`` / ``workflow_resume`` / ``workflow_list_paused``
    (AWP DAG-Workflows, ``core/workflows/corvin_workflows``)
  - ``a2a_send`` / ``a2a_list_endpoints``
    (instance-to-instance, ``corvin_operator/bridges/shared/remote_trigger_sender``)
  - ``acs_delegate``
    (Autonomous Compute Shell, ``corvin_operator/bridges/shared/acs_engine_adapter``)

Each group's external dependency is imported defensively (try/except at
module load) — a missing plugin (e.g. base install without the workflows
package) silently omits that group's tools from ``tools/list`` rather than
crashing the whole server, mirroring ``forge/mcp_server.py``'s established
pattern for the optional compute plugin.

Run via::

    python -m corvin_orchestration.mcp_server
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "corvin-orchestration"
SERVER_VERSION = "0.1.0"

# JSON-RPC error codes (subset — same values as forge/corvin_delegate)
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_WID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

# ---------------------------------------------------------------------------
# forge (tenant resolution + audit chain) — same package the other MCP
# servers already depend on via PYTHONPATH; optional so a caller with a
# broken PYTHONPATH degrades to "_default" tenant + no audit instead of
# crashing the whole server on import.
# ---------------------------------------------------------------------------
try:
    from corvin_operator.forge.forge.paths import tenant_audit_chain as _tenant_audit_chain  # type: ignore[import]
    from forge.security_events import write_event as _write_event  # type: ignore[import]
    from forge.security_events import EVENT_SEVERITY as _EVENT_SEVERITY  # type: ignore[import]
    from corvin_operator.forge.forge.tenants import current_tenant as _current_tenant  # type: ignore[import]
    from corvin_operator.forge.forge.tenants import tenant_home as _tenant_home  # type: ignore[import]
    _FORGE_AVAILABLE = True
except ImportError:
    _FORGE_AVAILABLE = False

    def _current_tenant(tenant_id: str | None = None) -> str:  # type: ignore[misc]
        return tenant_id or "_default"

    def _tenant_home(tenant_id: str | None = None, **_kw: Any) -> Path:  # type: ignore[misc]
        return Path.home() / ".corvin" / "tenants" / (tenant_id or "_default")


#: A terminal run's severity follows its state (refutation RD-8): the registry's INFO is the
#: complete run's; a failed run is an ERROR, a cancelled one a WARNING.
_TERMINAL_STATE_SEVERITY = {"failed": "ERROR", "cancelled": "WARNING"}


def _record_severity(event_type: str, event: dict) -> str:
    """The severity of one runner record: the registry's (``EVENT_SEVERITY``), raised for a
    failed / cancelled terminal state. An unregistered name is a WARNING, never a silent INFO."""
    sev = _EVENT_SEVERITY.get(event_type, "WARNING")
    if event_type.endswith(".run.terminal"):
        sev = _TERMINAL_STATE_SEVERITY.get(str(event.get("state") or ""), sev)
    return sev


def _audit_sink_for(tenant_id: str, prefix: str,
                    run_id: str = "") -> Callable[[dict], None] | None:
    """Best-effort audit sink writing to the forge hash chain. Returns None
    (not a no-op callable) when forge is unavailable so callers that treat
    ``audit_sink=None`` as "skip" don't pay a wasted call.

    Every record carries the run's id at the TOP LEVEL (``run_id=``) — the runner puts it
    in the details of only two records — and its severity from the registry, raised for a
    failed or cancelled run (refutation RD-8: every record used to be a hard-coded INFO
    with ``run_id: ""``). The ``event``/``run_id`` keys are not repeated in ``details``."""
    if not _FORGE_AVAILABLE:
        return None
    # THE tenant chain (CLAUDE.md "ONE audit chain per tenant", ADR-0654) —
    # resolved, never composed by hand. Until 2026-11-05 this wrote
    # ``<home>/tenants/<tid>/audit.jsonl``, a sibling the boot tripwire,
    # ``audit_query`` and every compliance report never read. Records already
    # in that file are NOT merged, moved or deleted: it is the ``tenant_root``
    # entry of ``forge.paths.legacy_audit_chains()``, so the boot tripwire's
    # ``audit_unification`` check links it to this chain with an
    # ``audit.chain_supersedes`` seam (``security_events.chain_seam_links``).
    try:
        audit_path = _tenant_audit_chain(tenant_id)
    except ValueError as exc:  # InvalidTenantID — there is no chain to write to
        print(f"[corvin-orchestration] audit disabled: {exc}", file=sys.stderr)
        return None

    def _sink(event: dict) -> None:
        ev = event.get("event", "event")
        event_type = f"{prefix}.{ev}"
        rid = str(event.get("run_id") or run_id or "")
        details = {k: v for k, v in event.items() if k not in ("event", "run_id")}
        try:
            _write_event(audit_path, event_type, severity=_record_severity(event_type, event),
                         run_id=rid, details=details)
        except Exception as exc:  # noqa: BLE001 — never let audit shaping abort a live run
            # Visible, never silent: stdout is the JSON-RPC channel, stderr
            # is the MCP host's log.
            print(
                f"[corvin-orchestration] audit write failed for {prefix}.{ev}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    return _sink


def _clamp(value: Any, *, lo: int, hi: int, default: int) -> int:
    try:
        n = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _save_received_attachments(recv: list) -> list[dict]:
    """Persist digest-verified peer attachments to ./outputs/a2a_inbox/.

    The sender already validated name/caps/digest; ``decode()`` re-checks the
    digest. Never raises: a bad item is reported with an ``error`` field.
    """
    from a2a_attachments import Attachment as _Att  # type: ignore[import]
    inbox = Path.cwd() / "outputs" / "a2a_inbox"
    out: list[dict] = []
    for item in recv:
        meta: dict = {"name": str(item.get("name", "")), "mime": item.get("mime"), "sha256": item.get("sha256")}
        try:
            raw = _Att.from_dict(item).decode()
            inbox.mkdir(parents=True, exist_ok=True)
            safe = Path(meta["name"]).name  # strip any path component
            dest = inbox / safe
            n = 1
            while dest.exists():  # never overwrite an earlier file
                dest = inbox / f"{dest.stem.rsplit('~', 1)[0]}~{n}{Path(safe).suffix}"
                n += 1
            dest.write_bytes(raw)
            meta.update(bytes=len(raw), saved_to=str(dest))
        except Exception as exc:  # noqa: BLE001
            meta["error"] = f"{type(exc).__name__}: {exc}"
        out.append(meta)
    return out


def _replier_from_channel_id(channel_id: str) -> str:
    """Derive the WF-A3 `replier` identity from a trusted `CORVIN_CHANNEL_ID`
    value ("<bridge>:<chat_key>", set by the bridge adapter at spawn time —
    see corvin_operator/bridges/shared/adapter.py::_build_spawn_env). Strips the
    bridge prefix because a workflow checkpoint's recorded `approver` is
    always a bare chat_id (corvin_workflows/node_types.py::_execute_ask_human
    stores `pause.chat_id` verbatim, never bridge-prefixed) — the same split
    already used by corvin_operator/bridges/shared/phase3_cli.py's debug-channel
    identity check.

    Always returns a string, never None: an empty/missing channel_id yields
    ``""``, which correctly FAILS to match any real approver in
    resume_workflow()'s WF-A3 check rather than being treated as the
    `replier=None` privileged-owner bypass. Passing None here would silently
    re-open the exact vulnerability this function exists to close.
    """
    if not channel_id:
        return ""
    _, _, chat_key = channel_id.partition(":")
    return chat_key or channel_id


# ---------------------------------------------------------------------------
# License gate — workflows_concurrent (ADR-0190 "a new MCP tool must call the
# exact gate already enforced on the equivalent REST path"). The console's
# POST /workflows/{id}/runs enforces license.validator.get_limit(
# "workflows_concurrent") against its run registry; without this gate a chat
# turn could start unlimited parallel runs the console would refuse
# (adversarial-review finding, 2026-07-12). Same import + fail-closed
# FREE_TIER fallback chain as forge/mcp_server.py's datasource gate — the
# resolver's PYTHONPATH does not carry corvin_operator/, so put it on sys.path
# first (the datasource_connect lesson: an unguarded import silently fell
# back to free-tier for every licensed tenant).
# ---------------------------------------------------------------------------
_WF_FREE_TIER_FALLBACK: dict = {"workflows_concurrent": 1}
try:
    _operator_root = Path(__file__).resolve().parents[3] / "corvin_operator"
    if not _operator_root.is_dir() and _FORGE_AVAILABLE:
        # Wheel install: this file lives at site-packages/core/orchestration/
        # corvin_orchestration/, where parents[3]/operator does not exist —
        # but the forge package (already imported via the resolver's
        # PYTHONPATH) sits at <operator-root>/forge/forge/, in BOTH layouts.
        try:
            import forge as _forge_pkg  # type: ignore[import]
            _operator_root = Path(_forge_pkg.__file__).resolve().parents[2]
        except Exception:  # noqa: BLE001
            pass
    if _operator_root.is_dir() and str(_operator_root) not in sys.path:
        sys.path.insert(0, str(_operator_root))
    from license.validator import get_limit as _lic_get_limit  # type: ignore[import]
except ImportError:
    try:
        from license.limits import FREE_TIER as _WF_FREE_TIER  # type: ignore[import]
        _lic_get_limit = _WF_FREE_TIER.get  # type: ignore[assignment]
    except ImportError:
        _lic_get_limit = _WF_FREE_TIER_FALLBACK.get  # type: ignore[assignment]

# Running chat-path (MCP) workflow runs: one SLOT FILE per run under
# ``<tenant_home>/workflows/.mcp_running/<slot>.json`` (``{"pid", "started"}``),
# counted and created under a file lock, like ``license/compute_quota``. The
# console's runs are counted separately via their *.meta.json registry.
#
# Until RS-11/RS-12 (refutation 2026-11-05) this was a module-global integer:
# every ``claude -p`` turn spawns its OWN orchestration MCP server, so each
# turn's server saw 0 and concurrent turns in different chats each passed a
# cap of 1. A slot whose process is gone (a killed turn) is reaped on the next
# count, so a crash never leaks a slot.
_SLOT_DIRNAME = ".mcp_running"
_SLOT_LOCK_TIMEOUT_S = 10.0
_ACTIVE_WORKFLOW_LOCK = threading.Lock()  # in-process serialisation of the file lock


def _slot_dir(tenant_id: str) -> Path:
    return _tenant_home(tenant_id) / "workflows" / _SLOT_DIRNAME



def _charge_compute_direct(tenant_id: str, sid_fp: str, *, audit_action: str = "",
                           channel: str = "mcp-workflows") -> None:
    """Charge one compute_units_per_day unit without the console gate (fail-closed).

    Raises on an exhausted quota AND when the licence package cannot be
    imported — the caller turns any exception into a license_limit answer.
    """
    del sid_fp, audit_action
    try:
        from corvin_operator.license.compute_quota import increment_and_check as cq  # noqa: PLC0415
        from corvin_operator.forge.forge.paths import corvin_home as ch  # noqa: PLC0415
    except ImportError:
        try:
            from license.compute_quota import increment_and_check as cq  # type: ignore  # noqa: PLC0415
            from forge.paths import corvin_home as ch  # type: ignore  # noqa: PLC0415
        except ImportError as exc:
            raise RuntimeError("compute quota unavailable (fail-closed)") from exc
    from pathlib import Path as _P  # noqa: PLC0415
    cq(_P(ch()), channel=channel, chat_key=f"{channel}:{tenant_id}")

class _SlotLock:
    """Exclusive, bounded lock on ``<slot dir>/.lock`` (POSIX flock, Windows
    msvcrt range lock). Raises ``TimeoutError`` at the deadline - the caller
    refuses (fail-closed)."""

    def __init__(self, d: Path) -> None:
        self._d = d

    def __enter__(self) -> "_SlotLock":
        _ACTIVE_WORKFLOW_LOCK.acquire()
        try:
            self._d.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(str(self._d / ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        except BaseException:
            _ACTIVE_WORKFLOW_LOCK.release()
            raise
        deadline = time.monotonic() + _SLOT_LOCK_TIMEOUT_S
        while True:
            try:
                if os.name == "nt":
                    import msvcrt  # noqa: PLC0415
                    msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl  # noqa: PLC0415
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(self._fd)
                    _ACTIVE_WORKFLOW_LOCK.release()
                    raise TimeoutError("workflow slot lock busy")
                time.sleep(0.02)

    def __exit__(self, *_exc: object) -> None:
        try:
            if os.name == "nt":
                import msvcrt  # noqa: PLC0415
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl  # noqa: PLC0415
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            _ACTIVE_WORKFLOW_LOCK.release()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes  # noqa: PLC0415
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # type: ignore[attr-defined]
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _count_mcp_running_locked(d: Path) -> int:
    """Live slots in ``d``; a slot of a dead process is removed. Caller holds the lock.
    An unreadable slot counts as running (fail-closed: it may be a live run)."""
    n = 0
    for f in d.glob("*.json"):
        try:
            pid = int(json.loads(f.read_text(encoding="utf-8")).get("pid", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            n += 1
            continue
        if _pid_alive(pid):
            n += 1
        else:
            f.unlink(missing_ok=True)
    return n


def _active_mcp_runs(tenant_id: str) -> int:
    """Running MCP-started workflow runs of ``tenant_id`` across EVERY process."""
    d = _slot_dir(tenant_id)
    if not d.is_dir():
        return 0
    with _SlotLock(d):
        return _count_mcp_running_locked(d)


def _release_workflow_slot(slot: "Path | None") -> None:
    if slot is not None:
        slot.unlink(missing_ok=True)

# Whether a workflow needs a worker engine at all is decided by
# corvin_workflows.node_requires_engine (one definition for every caller): a graph of
# engine-free nodes runs without the `claude` CLI on PATH (no-Claude install, CI).


class _NullEngine:
    """Placeholder engine for workflows with no engine-requiring node. Its
    spawn() must never be reached; if it is, that is a routing bug and we raise
    loudly rather than silently returning an empty result."""

    name = "null"

    def spawn(self, call):  # noqa: ANN001, ANN201
        raise RuntimeError(
            "internal: engine-free workflow reached engine.spawn — node-type "
            f"classification is wrong for agent={getattr(call, 'agent', '?')!r}"
        )


_NULL_ENGINE = _NullEngine()


class _LazyClaudeEngine:
    """Constructs the real ClaudeCliEngine on the FIRST spawn(). A workflow
    resume whose remaining nodes never reach an agent — or an unknown-run
    lookup that fails before any spawn — then needs no `claude` CLI on PATH.
    Deferring construction here is what keeps `workflow_resume` on a
    no-Claude install (and in CI) from masking a clean 'no paused run found'
    behind an engine_unavailable envelope."""

    name = "claude"
    # ADR-2308: the real engine honours EngineCall.model, so the runner must resolve the node's
    # model (pin, node value, site default) for a resumed run exactly as for a fresh one. Without
    # this marker a resumed node silently ran on the engine alias and wrote no resolution event.
    accepts_node_model = True

    def __init__(self, tenant_id: str | None = None) -> None:
        self._engine: Any = None
        self.tenant_id = tenant_id

    def spawn(self, call):  # noqa: ANN001, ANN201
        if self._engine is None:
            self._engine = _ClaudeCliEngine(tenant_id=self.tenant_id)
        return self._engine.spawn(call)

    def take_node_usage(self, node_id):  # noqa: ANN001, ANN201
        return self._engine.take_node_usage(node_id) if self._engine is not None else {}


#: mirrors corvin_console.routes.workflows._STALE_RUN_S (the console may not be importable here)
_CONSOLE_STALE_RUN_S = 2 * 3600
#: mirrors corvin_console.routes.workflows._RESERVATION_TTL_S
_CONSOLE_RESERVATION_TTL_S = 120


def _count_console_running(tenant_id: str) -> int:
    """Best-effort count of console-started runs currently 'running'
    (mirrors routes/workflows.py::_count_running_workflows). Fail-closed:
    an unreadable runs TREE raises (caller refuses), a single unreadable
    meta file is a bounded under-count."""
    wf_root = _tenant_home(tenant_id) / "workflows"
    if not wf_root.exists():
        return 0
    count = 0
    for wf_dir in wf_root.iterdir():
        runs_dir = wf_dir / "runs"
        if not runs_dir.is_dir():
            continue
        for meta_file in runs_dir.glob("*.meta.json"):
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                if meta.get("status") == "running":
                    # Same rule as the console's gate (B-07): a run with no sign of life for
                    # _CONSOLE_STALE_RUN_S died with its process and holds no slot. Without it a
                    # crashed console run blocked every chat-started run of a cap-1 tenant forever.
                    last = max(float(meta.get("started_at") or 0), float(meta.get("heartbeat_at") or 0))
                    if time.time() - last > _CONSOLE_STALE_RUN_S:
                        continue
                    # A start reservation whose stream never began (console restarted between the
                    # two) stops counting after the console's own reservation TTL.
                    if meta.get("reserved") and time.time() - last > _CONSOLE_RESERVATION_TTL_S:
                        continue
                    count += 1
            except Exception:  # noqa: BLE001
                pass
    return count


def _acquire_workflow_slot(tenant_id: str) -> "tuple[str | None, Path | None]":
    """``(None, slot)`` when a new run may start - the slot is TAKEN (count and
    create under one file lock, so two processes cannot both pass a cap of 1);
    ``(refusal, None)`` otherwise. An unlimited tier takes a slot too, so its
    runs stay visible to a later count. Fail-closed: if the limit or the
    current count cannot be determined, refuse rather than granting unlimited
    concurrency."""
    try:
        limit = _lic_get_limit("workflows_concurrent")
    except Exception:  # noqa: BLE001
        limit = _WF_FREE_TIER_FALLBACK["workflows_concurrent"]
    try:
        d = _slot_dir(tenant_id)
        with _SlotLock(d):
            if limit is not None:
                running = _count_mcp_running_locked(d) + _count_console_running(tenant_id)
                if running >= int(limit):
                    return (f"license limit reached: {running} workflow run(s) already "
                            f"active, workflows_concurrent={limit}. Wait for a run to "
                            "finish or upgrade at https://corvin-labs.com/pricing"), None
            slot = d / f"{secrets.token_hex(8)}.json"
            fd = os.open(str(slot), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": os.getpid(), "started": time.time()}, fh)
            return None, slot
    except Exception:  # noqa: BLE001
        return ("cannot determine current workflow concurrency — refusing "
                "to start a new run (fail-closed)"), None


def _run_with_budget(
    fn: Callable[[], Any],
    *,
    budget_s: int,
    run_id_hint: str | None = None,
    on_timeout: Callable[[], None] | None = None,
    on_finish: Callable[[Any, BaseException | None], None] | None = None,
) -> Any:
    """Run *fn* on a daemon thread, joined with a wall-clock timeout.

    ADR-0029/ADR-0190 watchdog pattern — DAGRunner.run() / resume_workflow()
    / run_acs_workflow() have no built-in wall-clock cutoff and can run
    indefinitely (subprocess spawns). Best-effort, detached: on timeout the
    thread is NOT killed (Python has no safe thread-kill primitive) — it
    keeps running in the background and this call returns a typed timeout
    envelope rather than blocking the MCP server forever.

    ADR-0192 (background-completion contract): a bare timeout envelope with no
    handle at all left a caller unable to ever learn the outcome of a run that
    outlived this call — worse, the calling `claude -p` subprocess (and this
    MCP server, its child) is reliably killed minutes later by the per-turn
    bridge adapter, so "still running in the background" was frequently a
    polite fiction. Two optional hooks close that gap without coupling this
    generic helper to completion_notify directly:

    - ``run_id_hint``: echoed into the timeout envelope's ``run_id`` field —
      a stable identifier the caller can use to correlate a later
      completion-notification or (for AWP workflows) a `workflow_list_paused`
      lookup, even though *fn* has not returned yet.
    - ``on_timeout``: called synchronously, ONCE, from the caller's thread,
      exactly when a timeout is detected (i.e. strictly before *fn* has
      finished) — the natural place to register a completion notification,
      since this is the one moment we know the caller is about to lose its
      only synchronous handle on the result.
    - ``on_finish``: called from the background thread once *fn* actually
      completes (successfully or not), always — including the common case
      where *fn* finished well within budget_s. Deliberately unconditional
      instead of gated on "did we time out": the callback itself is the
      no-op when nothing was registered (mark_done on an unregistered id is
      a safe no-op), which avoids a redundant duplicate notification on top
      of the normal synchronous reply for the (overwhelmingly common) case
      where a run finishes in time.

    Both hooks are best-effort: an exception raised inside either is caught
    and swallowed here so a notification failure can never crash the
    (possibly already-detached) worker thread or mask the real result/error.

    Register/mark_done ordering race (closed below): ``t.is_alive()`` only
    goes False once ``_target`` fully RETURNS from its ``finally`` clause —
    it can still read True while the background thread is midway through
    that ``finally`` (i.e. already inside ``on_finish``, e.g. blocked on the
    file I/O ``completion_notify.mark_done`` does). That means "``on_finish``
    fires before ``on_timeout`` has registered anything" is possible even
    though this function only takes the timeout branch when ``t.is_alive()``
    reads True. When that happens, ``on_finish``'s ``mark_done`` no-ops
    (nothing registered yet), ``on_timeout``'s ``register`` then creates the
    record fresh, and — with no further signal — it would stay ``pending``
    forever even though the run already finished. ``hook_lock`` below makes
    the two sides observe each other deterministically instead of racing:
    whichever of {the background thread's ``finally``, the timeout branch}
    acquires the lock first decides the outcome, and the loser (if it
    already ran) triggers a rescue re-fire of ``on_finish`` — safe because
    ``completion_notify.mark_done`` is idempotent (a second call just
    updates an already-ready record; it never resurrects a delivered one).
    """
    box: dict[str, Any] = {}
    hook_lock = threading.Lock()
    finished = {"done": False}

    def _fire_on_finish() -> None:
        if on_finish is None:
            return
        try:
            on_finish(box.get("value"), box.get("error"))
        except Exception:  # noqa: BLE001 — never let a notification
            # failure crash the (already detached) worker thread, nor the
            # caller thread when this runs as part of the rescue re-fire.
            pass

    def _target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            with hook_lock:
                finished["done"] = True
                _fire_on_finish()

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=budget_s)
    if t.is_alive():
        hooks_registered = on_timeout is not None
        with hook_lock:
            already_finished = finished["done"]
            if on_timeout is not None:
                try:
                    on_timeout()
                except Exception:  # noqa: BLE001
                    pass
            if already_finished:
                # The background thread's `finally` already ran on_finish
                # BEFORE on_timeout's register() just above — the ordering
                # race described in the docstring. Fire it again now that a
                # record exists: mark_done is idempotent, so this either
                # rescues the orphaned record (the common case this closes)
                # or is a harmless repeat no-op (nothing was registered).
                _fire_on_finish()
        # Say only what this process can keep (SRF-8): the run lives on a
        # thread of THIS tool server, a child of the per-turn `claude -p`. It
        # ends with that turn, so the run usually stops unfinished soon after
        # this reply. A result is delivered only if the run finishes first;
        # otherwise the registered record is reaped as "worker stopped".
        delivery_note = (
            " If it finishes while this tool server is still alive, its result"
            f" is sent to the originating chat (run_id={run_id_hint}); if the"
            " server stops first, a 'worker stopped' notice is sent instead."
            if hooks_registered else
            " No automatic delivery is configured for this caller."
        )
        return {
            "status": "timeout",
            "run_id": run_id_hint,
            "error": (
                f"exceeded budget_s={budget_s}s — the run was not killed and "
                "keeps executing inside this tool server, which normally exits "
                "when the current turn ends; the run then stops unfinished and "
                "nodes it already ran may have had partial side effects."
                + delivery_note
            ),
        }
    if "error" in box:
        raise box["error"]
    return box.get("value")


# ---------------------------------------------------------------------------
# Background-completion contract (ADR-0192) — lets a run that outlives
# _run_with_budget's timeout still notify the originating messenger, the same
# way the scheduler / `/task` / console task-worker-pool / L25 compute worker
# already do via corvin_operator/bridges/shared/completion_notify.py. This MCP
# server is spawned as a child of the per-turn `claude -p` subprocess
# (docs/personas-and-routing.md) and does not itself know the originating
# channel/chat_id/sender as tool-call arguments — instead it recovers them
# from the SAME env vars the adapter's spawn already injects into every
# child process (`_build_spawn_env`, corvin_operator/bridges/shared/adapter.py),
# mirroring core/compute/corvin_compute/worker.py's `notify={channel,
# chat_id, sender}` gate but sourced from env instead of an explicit submit
# param (this MCP server has no such param in its tool schemas).
# ---------------------------------------------------------------------------

# Channels the completion-notify outbox knows how to route to (mirrors
# core/compute/corvin_compute/worker.py::_MESSENGER_CHANNELS).
_MESSENGER_CHANNELS = frozenset(
    {"discord", "telegram", "whatsapp", "slack", "signal", "email", "teams"}
)


def _notify_origin_from_env() -> dict[str, str] | None:
    """Best-effort messenger origin for background completion notification.

    ``CORVIN_CHANNEL_ID`` is ``"<bridge>:<chat_key>"`` and ``CORVIN_ORIGIN_
    SENDER`` is the sender uid — both set by the adapter's `_build_spawn_env`
    for every `claude -p` turn that carried messenger context, and inherited
    by this MCP server as its child process's environment. Returns None (not
    a partial dict) when the origin can't be established — e.g. a console/
    REST-originated call, or a channel completion_notify doesn't route to —
    so callers degrade to today's synchronous-only behavior rather than
    registering a notification nobody can ever deliver. A non-empty sender is
    REQUIRED: completion_notify.purge_user (GDPR Art. 17) matches records on
    sender, so an empty sender would leave an un-erasable record.
    """
    raw_channel_id = os.environ.get("CORVIN_CHANNEL_ID") or ""
    channel, _sep, chat_id = raw_channel_id.partition(":")
    sender = (os.environ.get("CORVIN_ORIGIN_SENDER") or "").strip()
    if channel not in _MESSENGER_CHANNELS or not chat_id or not sender:
        return None
    return {"channel": channel, "chat_id": chat_id, "sender": sender}


def _load_completion_notify() -> Any:
    """Best-effort import of the bridge-side completion_notify backbone.

    Reuses the already-resolved ``_operator_root`` (handles both a source
    checkout and a wheel install layout — see the license-gate import
    above), rather than re-deriving the path a second way.
    """
    try:
        shared = _operator_root / "bridges" / "shared"
        if shared.is_dir() and str(shared) not in sys.path:
            sys.path.insert(0, str(shared))
        import completion_notify as _cn  # type: ignore[import]
        return _cn
    except Exception:  # noqa: BLE001
        return None


def _partial_node_ids(result: Any) -> list[str]:
    """Nodes of a finished run that succeeded without finishing their work (a delegation_loop
    that ran out of budget before its manager said COMPLETE). Empty for anything else,
    including a result object that predates ``RunResult.partial_nodes``."""
    try:
        return [str(n) for n in (getattr(result, "partial_nodes", None) or [])]
    except Exception:  # noqa: BLE001 - reporting never decides a run's outcome
        return []


def _notify_result_text(label: str, result: Any) -> tuple[str, bool]:
    """Render a finished AWP ``RunResult`` as plain completion-notify text.

    The messenger delivery path renders plain text (see completion_notify.
    _envelope_for), not the JSON-RPC tool envelope this server otherwise
    returns — so this is a separate, human-readable rendering, not a reuse
    of ``_run_result_envelope``.
    """
    state = getattr(result, "state", None)
    if state == "paused":
        prompt = getattr(result, "paused_prompt", "") or ""
        text = (
            f"{label} paused at node {getattr(result, 'paused_at_node', '?')!r} "
            f"awaiting a reply (run_id={getattr(result, 'run_id', '?')}). {prompt}"
        ).strip()
        return text, True
    if state == "failed":
        return f"{label} failed: {getattr(result, 'error', '') or 'unknown error'}", False
    partial = _partial_node_ids(result) if state == "complete" else []
    if partial:
        # PLS-1: a loop that hit its budget is not a finished one. ok stays True (the run did
        # not fail and its output may be useful), the text says what is missing.
        return (
            f"{label} ended PARTIAL: the delegation budget ran out before the manager "
            f"completed (node(s): {', '.join(partial[:8])}). The result is incomplete.",
            True,
        )
    if state == "complete":
        return f"{label} completed.", True
    # "cancelled" or a state this server does not know: never reported as a success.
    return f"{label} ended with state {state!r}.", False


def _completion_notify_hooks(
    run_id: str, tenant_id: str, label: str,
) -> tuple[Callable[[], None] | None, Callable[[Any, BaseException | None], None] | None]:
    """Build the (on_timeout, on_finish) pair `_run_with_budget` wires up for
    an AWP workflow run/resume, per the background-completion contract above.

    Returns (None, None) when no messenger origin is available — the caller
    then passes no hooks at all and behavior is exactly as before this
    contract existed.

    Registration is deliberately deferred to ``on_timeout`` (i.e. the moment
    a run has ACTUALLY outlived its budget) rather than performed eagerly
    before the run starts: the overwhelming common case is a run finishing
    within budget_s, and eagerly registering would mean every such run also
    gets a redundant completion-notify message on top of the normal
    synchronous tools/call reply the caller already received. Deferring to
    the timeout moment means the notification exists ONLY for the case a
    caller has no other way to learn the outcome.
    """
    cn = _load_completion_notify()
    origin = _notify_origin_from_env()
    if cn is None or origin is None:
        return None, None

    def _on_timeout() -> None:
        try:
            cn.register(
                run_id,
                channel=origin["channel"], chat_id=origin["chat_id"],
                sender=origin["sender"], tenant_id=tenant_id, label=label,
            )
            # Stamp THIS process as the record's producer, exactly as a
            # correct producer does (mirrors bg_task_worker.py's cn.claim()
            # right after it picks up a spec). The background thread that
            # will eventually call on_finish/mark_done lives in this SAME
            # process, so this process's pid is the right producer to
            # record. Without this, the record's producer_pid stays None
            # forever, and completion_notify.deliver_ready's dead-producer
            # reap explicitly SKIPS pid=None records (they look identical to
            # a long-running compute worker that legitimately hasn't claimed
            # yet) — so if this MCP server process is killed (e.g. by the
            # per-turn bridge adapter minutes after the turn ends, per the
            # ADR-0192 docstring above) before the background thread finishes,
            # the record would be invisible to the 30-minute dead-producer
            # reap and stay "pending" for the full 7-day CN_PENDING_MAX_AGE
            # instead of being turned into a "worker stopped" notification.
            cn.claim(run_id)
        except Exception:  # noqa: BLE001 — best-effort; must not block the
            # timeout response this runs synchronously ahead of.
            pass

    def _on_finish(value: Any, error: BaseException | None) -> None:
        # mark_done is a documented no-op (returns False) when no record was
        # ever registered under this id — i.e. this fires on EVERY run
        # (including the common in-budget case) but only actually delivers
        # anything for a run _on_timeout already registered.
        try:
            if error is not None:
                cn.mark_done(
                    run_id,
                    text=f"{label} crashed: {type(error).__name__}: {error}",
                    ok=False,
                )
                return
            text, ok = _notify_result_text(label, value)
            cn.mark_done(run_id, text=text, ok=ok)
        except Exception:  # noqa: BLE001
            pass

    return _on_timeout, _on_finish


# ---------------------------------------------------------------------------
# Group 1 — AWP DAG-Workflows (ADR-0190 M5)
# ---------------------------------------------------------------------------
try:
    from corvin_workflows import (  # type: ignore[import]
        DAGRunner as _DAGRunner,
    )
    from corvin_workflows import (
        WorkflowInvalid as _WorkflowInvalid,
    )
    from corvin_workflows import checkpoint as _awp_checkpoint  # type: ignore[import]
    from corvin_workflows import (
        load_workflow as _load_workflow,
    )
    from corvin_workflows import (
        resume_workflow as _resume_workflow,
    )
    from corvin_workflows import (
        validate as _validate_workflow,
    )
    from corvin_workflows.engines_claude import (  # type: ignore[import]
        ClaudeCliEngine as _ClaudeCliEngine,
    )
    from corvin_workflows.engines_claude import (
        ClaudeEngineError as _ClaudeEngineError,
    )
    from corvin_workflows.runner import (
        UnauthorizedReplier as _UnauthorizedReplier,  # type: ignore[import]
    )
    _AWP_AVAILABLE = True
except ImportError:
    _AWP_AVAILABLE = False

_WORKFLOW_RUN_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "workflow_id": {
            "type": "string",
            "description": (
                "The workflow's id (matches [a-z][a-z0-9_-]{0,63}) — same id "
                "space as the console's Workflows editor. Resolves to "
                "<tenant>/workflows/<workflow_id>.awp.yaml."
            ),
        },
        "inputs": {
            "type": "object",
            "description": "Key-value inputs merged into the workflow's initial state.",
        },
        "tenant_id": {"type": ["string", "null"]},
        "budget_s": {
            "type": "integer",
            "minimum": 10, "maximum": 600,
            "description": "Wall-clock budget in seconds. Clamped [10,600], default 120.",
        },
    },
    "required": ["workflow_id"],
    "additionalProperties": False,
}

_WORKFLOW_RESUME_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "run_id": {"type": "string", "description": "The paused run's id (from workflow_list_paused)."},
        "reply": {"type": "string", "description": "The human reply to inject at the paused ask_human node."},
        "tenant_id": {"type": ["string", "null"]},
        "budget_s": {
            "type": "integer", "minimum": 10, "maximum": 600,
            "description": "Wall-clock budget in seconds. Clamped [10,600], default 120.",
        },
    },
    "required": ["run_id", "reply"],
    "additionalProperties": False,
}

_WORKFLOW_LIST_PAUSED_SCHEMA: dict = {
    "type": "object",
    "properties": {"tenant_id": {"type": ["string", "null"]}},
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Group 2 — A2A instance-to-instance send (ADR-0190 M4)
# ---------------------------------------------------------------------------
try:
    from remote_trigger_sender import (  # type: ignore[import]
        EndpointError as _EndpointError,
    )
    from remote_trigger_sender import (
        RemoteEndpointRegistry as _RemoteEndpointRegistry,
    )
    from remote_trigger_sender import (
        RemoteTriggerSender as _RemoteTriggerSender,
    )
    _A2A_AVAILABLE = True
except ImportError:
    _A2A_AVAILABLE = False

_A2A_SEND_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "endpoint_id": {
            "type": "string",
            "description": (
                "Target endpoint id OR its configured connection name (label), "
                "e.g. 'Papa Laptop' — see a2a_list_endpoints for the configured set."
            ),
        },
        "instruction": {
            "type": "string",
            "description": "The task instruction sent to the remote instance.",
        },
        "ttl_s": {
            "type": ["integer", "null"],
            "description": "Override the endpoint's default_ttl_s. Omit to use the endpoint default.",
        },
        "timeout_s": {
            "type": "integer", "minimum": 5, "maximum": 600,
            "description": ("Round-trip timeout. Omit to wait at least the envelope TTL + 15 s "
                            "(the peer's worker may run that long). Clamped [5,600]."),
        },
        "purpose_id": {
            "type": ["string", "null"],
            "description": "Optional ADR purpose/consent tag threaded into the signed envelope.",
        },
        "attachments": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 16,
            "description": (
                "Optional local file paths sent as signed attachments (max 16 files, "
                "1 MiB total). Files the peer returns are saved under "
                "./outputs/a2a_inbox/ and listed in the result's 'attachments'."
            ),
        },
    },
    "required": ["endpoint_id"],
    "additionalProperties": False,
}

_A2A_LIST_ENDPOINTS_SCHEMA: dict = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Group 3 — ACS delegation_loop (ADR-0190 M6)
# ---------------------------------------------------------------------------
try:
    from acs_engine_adapter import run_acs_workflow as _run_acs_workflow  # type: ignore[import]
    _ACS_AVAILABLE = True
except ImportError:
    _ACS_AVAILABLE = False

_DS_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _datasource_licence_problem(tenant_id: str, names: list[str]) -> str | None:
    """Why the licence refuses binding these DSI connections to an ACS run, else None.

    ``datasource_adapters_allowed``: Free = ``["local_file"]``, Member = unlimited.
    Unresolvable manifests are left to the runtime (it fails closed on them).
    """
    if not names:
        return None
    try:
        allowed = _lic_get_limit("datasource_adapters_allowed")
    except Exception:  # noqa: BLE001 — no verdict means the Free allowance
        allowed = ["local_file"]
    if allowed is None:
        return None
    allowed_l = {str(a).lower() for a in allowed}
    conn_dir = _tenant_home(tenant_id) / "datasource_connections"
    for name in names:
        try:
            adapter = str(json.loads((conn_dir / f"{name}.json").read_text(encoding="utf-8")).get("adapter", ""))
        except Exception:  # noqa: BLE001
            continue
        if adapter.lower() not in allowed_l:
            return (f"datasource '{name}': the '{adapter}' adapter requires a Member licence "
                    "(the Free tier binds local_file connections only)")
    return None

#: The only status of an ACS run that is NOT an error. Measured against the emitters
#: (2026-11-19): the runtime's run-level ``ACSResult.status`` is "success" | "failed" |
#: "budget_exhausted", the quota fallback and the adapter's own refusals report "success" |
#: "failed", the budget watchdog "timeout". ("partial" exists only as a WORKER status inside a
#: run, never as the run's own.) A positive list (PLS-6): the earlier deny list
#: ("timeout", "failed") let "budget_exhausted" - and any status added later - through as a
#: clean result.
_ACS_OK_STATUSES = ("success",)


def _acs_result_is_error(result: Any) -> bool:
    """True unless the ACS run reported a status on the positive list. A result that is not a
    dict, or carries no status, is an error too: nothing vouches for it."""
    return not (isinstance(result, dict) and result.get("status") in _ACS_OK_STATUSES)


_ACS_DELEGATE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "task": {
            "type": "string",
            "description": (
                "Natural-language task for the autonomous delegation_loop "
                "engine (ADR-0104) — a manager sub-agent plans and spawns "
                "worker sub-agents until the task converges or the budget "
                "is exhausted."
            ),
        },
        "tenant_id": {"type": ["string", "null"]},
        "dry_run": {
            "type": "boolean",
            "description": "Validate the spec and return without spending compute quota. Default false.",
        },
        "budget_override": {
            "type": ["object", "null"],
            "description": "Optional override of the delegation_loop budget dict (e.g. max_iterations).",
        },
        "budget_s": {
            "type": "integer", "minimum": 30, "maximum": 600,
            "description": "Wall-clock watchdog in seconds (separate from the compute budget). Clamped [30,600], default 180.",
        },
        "adapt": {
            "type": "boolean",
            "description": (
                "Runtime forging, default true: the manager may forge sandboxed, self-tested "
                "tools (namespace 'dynamic.', published to the user-scope Tool Forge so "
                "compute_run / compute_submit can sweep them afterwards) and SkillForge "
                "skills (lint-gated, 'acs.<name>') when the task needs a capability the "
                "workers lack. false = workers use only what exists."
            ),
        },
        "datasources": {
            "type": "array",
            "items": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{0,63}$"},
            "maxItems": 8,
            "description": (
                "Registered DSI connection names (Data Sources) the run may read. Each is "
                "resolved fail-closed; an unknown name fails the run."
            ),
        },
    },
    "required": ["task"],
    "additionalProperties": False,
}


def _tool_definitions() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    if _AWP_AVAILABLE:
        tools.extend([
            {
                "name": "workflow_run",
                "description": (
                    "Run an AWP DAG-workflow (ADR-0090/ADR-0188) end to end via "
                    "the real engine — code/merge/route/ask_human nodes all "
                    "supported, unlike the console's separate chat-mode "
                    "executor. May pause and return paused_at_node/paused_prompt "
                    "if the workflow hits an ask_human node; resume via "
                    "workflow_resume. Enforces the same workflows_concurrent "
                    "license limit as the console (fail-closed); a wall-clock "
                    "watchdog (budget_s) additionally bounds this call."
                ),
                "inputSchema": _WORKFLOW_RUN_SCHEMA,
            },
            {
                "name": "workflow_resume",
                "description": (
                    "Resume a paused AWP workflow run (from workflow_list_paused) "
                    "by injecting a human reply at its ask_human node."
                ),
                "inputSchema": _WORKFLOW_RESUME_SCHEMA,
            },
            {
                "name": "workflow_list_paused",
                "description": "List paused AWP workflow runs awaiting a human reply for this tenant.",
                "inputSchema": _WORKFLOW_LIST_PAUSED_SCHEMA,
            },
        ])
    if _A2A_AVAILABLE:
        tools.extend([
            {
                "name": "a2a_send",
                "description": (
                    "Send a signed task instruction to a paired CorvinOS "
                    "instance (ADR-0103/ADR-0116/ADR-0038 A2A protocol). "
                    "The target can be addressed by endpoint id or by its "
                    "connection name (label) as shown in a2a_list_endpoints. "
                    "Pairing must already be configured (console-managed); "
                    "this only sends. Never raises on remote/transport "
                    "failure — check the response's ok/status fields."
                ),
                "inputSchema": _A2A_SEND_SCHEMA,
            },
            {
                "name": "a2a_list_endpoints",
                "description": "List configured A2A endpoint ids and labels for this instance.",
                "inputSchema": _A2A_LIST_ENDPOINTS_SCHEMA,
            },
        ])
    if _ACS_AVAILABLE:
        tools.append({
            "name": "acs_delegate",
            "description": (
                "Delegate a task to the Autonomous Compute Shell (ADR-0104 "
                "delegation_loop engine) — an autonomous manager/worker "
                "sub-agent loop, out of this turn's context. Spends compute "
                "quota (charge_quota=true) unless dry_run=true. Distinct "
                "from workflow_run: this is an open-ended autonomous loop, "
                "not a fixed DAG."
            ),
            "inputSchema": _ACS_DELEGATE_SCHEMA,
        })
    return tools


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class OrchestrationServer:
    def __init__(self, *, stdin=None, stdout=None, stderr=None) -> None:
        self._stdin = stdin or sys.stdin
        if stdin is None:
            # MCP stdio is UTF-8. On Windows without Python UTF-8 mode sys.stdin decodes the
            # ANSI code page (cp1252): every non-ASCII tool argument arrived mojibaked.
            try:
                if (sys.stdin.encoding or "").replace("-", "").lower() != "utf8":
                    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001 - a non-TextIOWrapper stdin: leave it
                pass
        self._stdout = stdout or sys.stdout
        self._stderr = stderr or sys.stderr
        self._stdout_lock = threading.Lock()
        self._initialized = False
        self._shutting_down = False
        self.caller_persona = (os.environ.get("CORVIN_CALLER_PERSONA") or "").strip()
        # WF-A3: the identity of the chat this server process is actually
        # running inside, set by the bridge adapter at spawn time — NOT
        # something a `tools/call` argument can carry, because a chat
        # participant could then simply claim to be whoever they like. See
        # `_replier_from_channel_id()` for how this is turned into a
        # `resume_workflow(replier=...)` value.
        self.caller_channel_id = (os.environ.get("CORVIN_CHANNEL_ID") or "").strip()

    # -- transport -----------------------------------------------------

    def _send(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, separators=(",", ":")) + "\n"
        with self._stdout_lock:
            self._stdout.write(line)
            self._stdout.flush()

    def _respond(self, msgid: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": msgid, "result": result})

    def _error(self, msgid: Any, code: int, message: str, data: Any = None) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self._send({"jsonrpc": "2.0", "id": msgid, "error": err})

    def _log(self, *args: Any) -> None:
        print(*args, file=self._stderr, flush=True)

    def _text_result(self, payload: dict, *, is_error: bool = False) -> dict:
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": is_error,
        }

    # -- main loop -------------------------------------------------------

    def serve(self) -> int:
        for raw in self._stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                self._error(None, PARSE_ERROR, "parse error")
                continue
            try:
                self._dispatch(msg)
            except Exception as e:  # noqa: BLE001
                self._log("server: unhandled", repr(e))
                self._log(traceback.format_exc())
                msgid = msg.get("id") if isinstance(msg, dict) else None
                self._error(msgid, INTERNAL_ERROR, f"internal error: {e}")
            if self._shutting_down:
                break
        return 0

    def _dispatch(self, msg: dict[str, Any]) -> None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self._error(msg.get("id") if isinstance(msg, dict) else None,
                        INVALID_REQUEST, "invalid request")
            return
        method = msg.get("method")
        msgid = msg.get("id")
        params = msg.get("params") or {}
        is_notification = "id" not in msg

        if method == "initialize":
            self._handle_initialize(msgid, params)
        elif method == "notifications/initialized":
            self._initialized = True
        elif method == "tools/list":
            self._respond(msgid, {"tools": _tool_definitions()})
        elif method == "tools/call":
            self._handle_tools_call(msgid, params)
        elif method == "shutdown":
            self._respond(msgid, None)
            self._shutting_down = True
        elif method == "ping":
            self._respond(msgid, {})
        elif is_notification:
            return
        else:
            self._error(msgid, METHOD_NOT_FOUND, f"method not found: {method}")

    def _handle_initialize(self, msgid: Any, params: dict) -> None:
        client_info = params.get("clientInfo", {})
        self._log(f"initialize from {client_info.get('name', '?')}")
        self._respond(msgid, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })

    def _handle_tools_call(self, msgid: Any, params: dict) -> None:
        name = params.get("name") or ""
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            self._error(msgid, INVALID_PARAMS, "arguments must be an object")
            return

        handlers: dict[str, Callable[[Any, dict], None]] = {
            "workflow_run": self._call_workflow_run,
            "workflow_resume": self._call_workflow_resume,
            "workflow_list_paused": self._call_workflow_list_paused,
            "a2a_send": self._call_a2a_send,
            "a2a_list_endpoints": self._call_a2a_list_endpoints,
            "acs_delegate": self._call_acs_delegate,
        }
        handler = handlers.get(name)
        if handler is None:
            self._error(msgid, METHOD_NOT_FOUND, f"unknown tool: {name!r}")
            return
        handler(msgid, args)

    # -- Group 1: AWP workflows -----------------------------------------

    def _call_workflow_run(self, msgid: Any, args: dict) -> None:
        if not _AWP_AVAILABLE:
            self._error(msgid, METHOD_NOT_FOUND, "AWP workflow engine not installed (core/workflows/)")
            return
        workflow_id = str(args.get("workflow_id") or "")
        if not _WID_RE.match(workflow_id):
            self._error(msgid, INVALID_PARAMS, "workflow_id must match [a-z][a-z0-9_-]{0,63}")
            return
        tenant_id = _current_tenant(None)
        yaml_path = _tenant_home(tenant_id) / "workflows" / f"{workflow_id}.awp.yaml"
        if not yaml_path.exists():
            self._error(msgid, INVALID_PARAMS, f"workflow {workflow_id!r} not found for tenant {tenant_id!r}")
            return

        try:
            doc = _load_workflow(str(yaml_path))
            _validate_workflow(doc)
        except _WorkflowInvalid as exc:
            self._error(msgid, INVALID_PARAMS, f"[{exc.code}] {exc.message}")
            return
        except Exception as exc:  # noqa: BLE001
            # Deliberately broad, not just (OSError, ValueError): malformed
            # YAML raises yaml.YAMLError (ScannerError/ParserError/...),
            # which is not a subclass of either — a corrupted workflow file
            # must surface as a clean "invalid workflow" INVALID_PARAMS
            # response, not an opaque INTERNAL_ERROR from the top-level
            # unhandled-exception handler.
            self._error(msgid, INVALID_PARAMS, f"invalid workflow: {exc}")
            return

        # Concurrency gate runs BEFORE engine construction: it is a cheap,
        # engine-independent licensing check, and at the limit we must refuse
        # without paying to instantiate an engine. Ordering also keeps the
        # refusal deterministic in environments where the `claude` CLI is
        # absent (CI) — otherwise engine_unavailable would mask the refusal.
        refusal, wf_slot = _acquire_workflow_slot(tenant_id)
        if refusal:
            self._respond(msgid, self._text_result(
                {"status": "refused", "error": refusal}, is_error=True,
            ))
            return
        # The slot is held from here: every return before the run is handed to its
        # thread gives it back; after that the run's thread (or the failed hand-off) does.
        slot = {"handed": False, "started": False, "path": wf_slot}
        try:
            self._call_workflow_run_holding(msgid, args, tenant_id, workflow_id, doc, slot)
        finally:
            if not slot["handed"]:
                _release_workflow_slot(wf_slot)

    def _call_workflow_run_holding(self, msgid: Any, args: dict, tenant_id: str,
                                   workflow_id: str, doc: Any, slot: dict) -> None:
        # ADR-0152 LIC-MCP-WF-RUN-01: the MCP workflow_run spawns a billable
        # engine (agent nodes, fan_out, delegation_loop manager/workers, etc.)
        # but was missing compute_units_per_day + chat_turns_per_day gates —
        # a second EXECUTE path bypassing the meter the console routes enforce.
        # Charge fail-CLOSED here, before engine construction — also when the
        # console gate or the licence module is absent.
        # Derive sid_fingerprint from caller identity (MCP caller_channel_id).
        _sid_fp = (self.caller_channel_id or tenant_id)[:32] or tenant_id
        try:
            from corvin_console.routes._compute_license_gate import (  # type: ignore[import]
                enforce_compute_quota as _mcp_enforce_compute,  # noqa: E501, PLC0415
                enforce_chat_turns as _mcp_enforce_chat,  # noqa: PLC0415
            )
        except ImportError:
            # Fail CLOSED (ADR-0703 §2.2): without the console gate the unit is
            # charged straight from the licence package; if that is missing too
            # the run is refused — never run unmetered (review 2026-11-27 R2-B3).
            _mcp_enforce_compute = _charge_compute_direct  # type: ignore[assignment]
            _mcp_enforce_chat = None  # type: ignore[assignment]

        if _mcp_enforce_compute is not None:
            try:
                _mcp_enforce_compute(
                    tenant_id, _sid_fp,
                    audit_action="workflow.run_started",
                    channel="mcp-workflows",
                )
            except Exception as exc:  # noqa: BLE001
                # HTTPException (402) or any other error → JSON-RPC error.
                detail = getattr(exc, "detail", None)
                msg = str(detail.get("msg", str(exc))) if isinstance(detail, dict) else str(exc)
                self._respond(msgid, self._text_result(
                    {"status": "license_limit", "error": msg}, is_error=True,
                ))
                return

        if _mcp_enforce_chat is not None:
            try:
                _mcp_enforce_chat(
                    tenant_id, _sid_fp,
                    audit_action="workflow.run_started",
                    channel="mcp-workflows",
                )
            except Exception as exc:  # noqa: BLE001
                # HTTPException (402) or any other error → JSON-RPC error.
                detail = getattr(exc, "detail", None)
                msg = str(detail.get("msg", str(exc))) if isinstance(detail, dict) else str(exc)
                self._respond(msgid, self._text_result(
                    {"status": "license_limit", "error": msg}, is_error=True,
                ))
                return

        # Construct the LLM engine ONLY when a node actually needs it. A pure
        # code/compute/merge workflow must run without the `claude` CLI on PATH
        # (no-Claude fresh install, and CI). An engine-requiring
        # workflow with no CLI fails fast here with a clean engine_unavailable
        # envelope instead of an opaque mid-run node failure.
        from corvin_workflows import node_requires_engine as _node_requires_engine

        needs_engine = any(_node_requires_engine(node) for node in doc.graph)
        engine: Any = _NULL_ENGINE
        if needs_engine:
            try:
                engine = _ClaudeCliEngine(tenant_id=tenant_id)
            except _ClaudeEngineError as exc:
                self._respond(msgid, self._text_result(
                    {"status": "engine_unavailable", "error": str(exc)}, is_error=True,
                ))
                return

        budget_s = _clamp(args.get("budget_s"), lo=10, hi=600, default=120)
        # Pre-assign the run's id (rather than letting DAGRunner.run() pick
        # one internally) so a timeout response — returned before run()
        # itself returns — can still hand back a real, later-pollable
        # run_id, and so a background completion notification (registered
        # only if the run actually outlives budget_s, see
        # _completion_notify_hooks) is keyed under the SAME id. The audit sink
        # stamps it on every record (RD-8).
        run_id_hint = secrets.token_hex(8)
        sink = _audit_sink_for(tenant_id, "workflow", run_id=run_id_hint)
        runner = _DAGRunner(doc, engine=engine, audit_sink=sink, tenant_id=tenant_id,
                            workflow_id=workflow_id,
                            trigger_chat_id=_replier_from_channel_id(self.caller_channel_id) or None)
        on_timeout, on_finish = _completion_notify_hooks(
            run_id_hint, tenant_id, f"workflow {workflow_id!r}",
        )

        # The workflows_concurrent slot is held for as long as the RUN lives,
        # not as long as this tool call: a run that outlives budget_s keeps
        # executing on its thread, so releasing the slot when the call
        # returned let budget_s=10 calls start N concurrent runs on a cap-1
        # tier (SRF-8, 2026-11-05). The run's own thread releases it; the
        # caller releases it only if that thread never started.
        def _run_holding_slot() -> Any:
            slot["started"] = True
            try:
                return runner.run(inputs=args.get("inputs") or {}, run_id=run_id_hint)
            finally:
                _release_workflow_slot(slot["path"])

        slot["handed"] = True
        try:
            result = _run_with_budget(
                _run_holding_slot,
                budget_s=budget_s, run_id_hint=run_id_hint,
                on_timeout=on_timeout, on_finish=on_finish,
            )
        except Exception as exc:  # noqa: BLE001
            if not slot["started"]:  # the run's thread never ran: give the slot back
                _release_workflow_slot(slot["path"])
            self._error(msgid, INTERNAL_ERROR, f"workflow run failed: {exc}")
            return
        self._respond(msgid, self._run_result_envelope(result))

    def _call_workflow_resume(self, msgid: Any, args: dict) -> None:
        if not _AWP_AVAILABLE:
            self._error(msgid, METHOD_NOT_FOUND, "AWP workflow engine not installed (core/workflows/)")
            return
        run_id = str(args.get("run_id") or "")
        reply = str(args.get("reply") or "")
        if not run_id or not reply:
            self._error(msgid, INVALID_PARAMS, "run_id and reply are required")
            return
        tenant_id = _current_tenant(None)
        budget_s = _clamp(args.get("budget_s"), lo=10, hi=600, default=120)
        # A run that is not paused costs nothing and takes no slot: look before charging.
        try:
            _paused = _awp_checkpoint.load(run_id, tenant_id=tenant_id)
        except Exception:  # noqa: BLE001 - a malformed id reads as absent
            _paused = None
        if not _paused:
            self._error(msgid, INVALID_PARAMS, f"no paused run found: {run_id!r}")
            return
        # A resumed run executes nodes like a new one: it counts against workflows_concurrent
        # for as long as it runs (it bypassed the cap entirely before).
        refusal, wf_slot = _acquire_workflow_slot(tenant_id)
        if refusal:
            self._respond(msgid, self._text_result({"status": "refused", "error": refusal}, is_error=True))
            return
        slot = {"handed": False, "started": False, "path": wf_slot}
        try:
            self._call_workflow_resume_holding(msgid, run_id, reply, tenant_id, budget_s, slot)
        finally:
            if not slot["handed"]:
                _release_workflow_slot(wf_slot)

    def _call_workflow_resume_holding(self, msgid: Any, run_id: str, reply: str, tenant_id: str,
                                      budget_s: int, slot: dict) -> None:
        sink = _audit_sink_for(tenant_id, "workflow", run_id=run_id)

        # ADR-0152 LIC-MCP-WF-RESUME-01: the MCP workflow_resume continues a
        # paused run, spawning remaining agent nodes without compute_units_per_day
        # + chat_turns_per_day gates — a second RESUME path bypassing the meter
        # the console enforces. Charge fail-CLOSED here, before resumption.
        # Derive sid_fingerprint from caller identity (MCP caller_channel_id).
        _sid_fp = (self.caller_channel_id or tenant_id)[:32] or tenant_id
        try:
            from corvin_console.routes._compute_license_gate import (  # type: ignore[import]
                enforce_compute_quota as _mcp_enforce_compute,  # noqa: E501, PLC0415
                enforce_chat_turns as _mcp_enforce_chat,  # noqa: PLC0415
            )
        except ImportError:
            # Fail CLOSED (ADR-0703 §2.2): without the console gate the unit is
            # charged straight from the licence package; if that is missing too
            # the run is refused — never run unmetered (review 2026-11-27 R2-B3).
            _mcp_enforce_compute = _charge_compute_direct  # type: ignore[assignment]
            _mcp_enforce_chat = None  # type: ignore[assignment]

        if _mcp_enforce_compute is not None:
            try:
                _mcp_enforce_compute(
                    tenant_id, _sid_fp,
                    audit_action="workflow.resume_started",
                    channel="mcp-workflows",
                )
            except Exception as exc:  # noqa: BLE001
                # HTTPException (402) or any other error → JSON-RPC error.
                detail = getattr(exc, "detail", None)
                msg = str(detail.get("msg", str(exc))) if isinstance(detail, dict) else str(exc)
                self._respond(msgid, self._text_result(
                    {"status": "license_limit", "error": msg}, is_error=True,
                ))
                return

        if _mcp_enforce_chat is not None:
            try:
                _mcp_enforce_chat(
                    tenant_id, _sid_fp,
                    audit_action="workflow.resume_started",
                    channel="mcp-workflows",
                )
            except Exception as exc:  # noqa: BLE001
                # HTTPException (402) or any other error → JSON-RPC error.
                detail = getattr(exc, "detail", None)
                msg = str(detail.get("msg", str(exc))) if isinstance(detail, dict) else str(exc)
                self._respond(msgid, self._text_result(
                    {"status": "license_limit", "error": msg}, is_error=True,
                ))
                return

        # Unlike workflow_run, the run_id already exists (it's the caller's
        # own argument) — reuse it as-is for the completion-notify hooks, so
        # a resume that outlives its budget notifies under the same id the
        # caller already has, and any subsequent resume attempt on the same
        # run_id shares one notification lineage.
        on_timeout, on_finish = _completion_notify_hooks(
            run_id, tenant_id, f"workflow resume {run_id!r}",
        )

        def _resume_holding_slot() -> Any:
            slot["started"] = True
            try:
                return _resume_workflow(
                    run_id, reply,
                    # Lazy: an unknown run_id (or a resume whose remaining nodes
                    # never spawn an agent) must not require the `claude` CLI —
                    # construction is deferred to the first real agent spawn.
                    engine=_LazyClaudeEngine(tenant_id=tenant_id),
                    tenant_id=tenant_id,
                    # WF-A3: this tool is chat-reachable by design (ADR-0190 —
                    # any persona participant with this MCP server exposed can
                    # call it), so it must NEVER take the `replier=None`
                    # privileged-owner shortcut reserved for genuinely
                    # privileged callers (e.g. the console). The real caller
                    # identity comes from `CORVIN_CHANNEL_ID`, set by the
                    # bridge adapter at process-spawn time and therefore not
                    # spoofable via the tool call's own arguments.
                    # resume_workflow() rejects a mismatch against the
                    # checkpoint's recorded `approver` with
                    # UnauthorizedReplier, handled below.
                    replier=_replier_from_channel_id(self.caller_channel_id),
                    audit_sink=sink,
                    trigger_chat_id=_replier_from_channel_id(self.caller_channel_id) or None,
                )
            finally:
                _release_workflow_slot(slot["path"])

        slot["handed"] = True
        try:
            result = _run_with_budget(
                _resume_holding_slot,
                budget_s=budget_s, run_id_hint=run_id,
                on_timeout=on_timeout, on_finish=on_finish,
            )
        except _ClaudeEngineError as exc:
            self._respond(msgid, self._text_result(
                {"status": "engine_unavailable", "error": str(exc)}, is_error=True,
            ))
            return
        except KeyError as exc:
            self._error(msgid, INVALID_PARAMS, f"no paused run found: {exc}")
            return
        except _awp_checkpoint.AlreadyClaimedError as exc:
            self._respond(msgid, self._text_result(
                {"status": "already_resuming", "error": str(exc)}, is_error=True,
            ))
            return
        except _UnauthorizedReplier as exc:
            self._error(msgid, INVALID_PARAMS, f"unauthorized reply: {exc}")
            return
        except RuntimeError as exc:
            self._error(msgid, INTERNAL_ERROR, f"resume failed: {exc}")
            return
        finally:
            if not slot["started"]:
                _release_workflow_slot(slot["path"])
        self._respond(msgid, self._run_result_envelope(result))

    def _run_result_envelope(self, result: Any) -> dict:
        if isinstance(result, dict):  # _run_with_budget timeout sentinel
            return self._text_result(result, is_error=True)
        partial = _partial_node_ids(result) if result.state == "complete" else []
        envelope = {
            # "complete" | "partial" | "failed" | "paused" | "cancelled". "partial" = the graph
            # ran to its end but a delegation_loop exhausted its budget first (PLS-1).
            "status": "partial" if partial else result.state,
            "partial_nodes": partial,
            "run_id": result.run_id,
            "error": result.error,
            "paused_at_node": result.paused_at_node,
            "paused_prompt": result.paused_prompt,
            "final_state": result.final_state,
            "node_count": len(result.nodes),
            # ADR-2308: per node, the model the CLI reported and its tokens (summed over spawns)
            "nodes": {
                nid: {"status": n.status, "model_id": (getattr(n, "usage", None) or {}).get("model_id", ""),
                      "tokens": int((getattr(n, "usage", None) or {}).get("tokens", 0) or 0)}
                for nid, n in result.nodes.items()
            },
        }
        return self._text_result(envelope, is_error=(result.state in ("failed", "cancelled")))

    def _call_workflow_list_paused(self, msgid: Any, args: dict) -> None:
        if not _AWP_AVAILABLE:
            self._error(msgid, METHOD_NOT_FOUND, "AWP workflow engine not installed (core/workflows/)")
            return
        tenant_id = _current_tenant(None)
        try:
            paused = _awp_checkpoint.list_paused(tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001
            self._error(msgid, INTERNAL_ERROR, f"list_paused failed: {exc}")
            return
        self._respond(msgid, self._text_result({"paused": paused}))

    # -- Group 2: A2A ------------------------------------------------------

    def _call_a2a_send(self, msgid: Any, args: dict) -> None:
        if not _A2A_AVAILABLE:
            self._error(msgid, METHOD_NOT_FOUND, "A2A sender not installed (corvin_operator/bridges/shared/)")
            return
        endpoint_ref = str(args.get("endpoint_id") or "")
        instruction = str(args.get("instruction") or "")
        att_paths = args.get("attachments") or []
        if not isinstance(att_paths, list) or not all(isinstance(x, str) and x for x in att_paths):
            self._error(msgid, INVALID_PARAMS, "attachments must be a list of file paths")
            return
        if not endpoint_ref or not (instruction.strip() or att_paths):
            self._error(msgid, INVALID_PARAMS, "endpoint_id and instruction (or attachments) are required")
            return
        out_atts: list = []
        if att_paths:
            try:
                from a2a_attachments import Attachment as _Att  # type: ignore[import]
                for ap in att_paths:
                    pth = Path(ap).expanduser()
                    if not pth.is_file():
                        raise ValueError(f"attachment not a file: {ap}")
                    out_atts.append(_Att.from_file(pth).to_dict())
            except Exception as exc:  # noqa: BLE001
                self._error(msgid, INVALID_PARAMS, f"attachment unreadable: {exc}")
                return
        # Accept the connection name (label) as well as the raw endpoint id.
        try:
            endpoint_id = _RemoteEndpointRegistry().resolve(endpoint_ref)
        except Exception as exc:  # ambiguous label → refuse, never guess a peer
            self._error(msgid, INVALID_PARAMS, f"a2a_send target not unique: {exc}")
            return
        ttl_s = args.get("ttl_s")
        purpose_id = args.get("purpose_id")
        # No explicit timeout → the sender's default, which is never shorter
        # than the peer's worker budget (envelope ttl + margin). A fixed 30 s
        # reported "timeout" for every 30–60 s task the peer then completed.
        if args.get("timeout_s") is None:
            timeout_s = None
            try:
                _ttl = int(ttl_s) if ttl_s is not None else int(
                    _RemoteEndpointRegistry().load(endpoint_id).get("default_ttl_s") or 60)
            except Exception:  # noqa: BLE001
                _ttl = 60
            wait_s = max(30, _ttl + 15)
        else:
            timeout_s = _clamp(args.get("timeout_s"), lo=5, hi=600, default=30)
            wait_s = timeout_s

        sender = _RemoteTriggerSender()
        try:
            result = _run_with_budget(
                lambda: sender.send(
                    endpoint_id, instruction,
                    ttl_s=ttl_s, timeout_s=timeout_s, purpose_id=purpose_id,
                    attachments=out_atts or None,
                ),
                budget_s=wait_s + 15,
            )
        except Exception as exc:  # noqa: BLE001
            self._error(msgid, INTERNAL_ERROR, f"a2a_send failed: {exc}")
            return
        if isinstance(result, dict):  # _run_with_budget timeout sentinel
            self._respond(msgid, self._text_result(result, is_error=True))
            return
        envelope = {
            "ok": result.ok,
            "status": result.status,
            "task_id": result.task_id,
            "instance_id": result.instance_id,
            "instance_id_match": result.instance_id_match,
            "data": result.data,
            "duration_ms": result.duration_ms,
        }
        # ADR-0197: Typed error taxonomy
        if hasattr(result, "error_category") and result.error_category is not None:
            envelope["error_category"] = result.error_category
        if hasattr(result, "error_detail") and result.error_detail is not None:
            envelope["error_detail"] = result.error_detail
        recv = getattr(result, "attachments", None) or []
        if recv:
            envelope["attachments"] = _save_received_attachments(recv)
        self._respond(msgid, self._text_result(envelope, is_error=not result.ok))

    def _call_a2a_list_endpoints(self, msgid: Any, args: dict) -> None:
        if not _A2A_AVAILABLE:
            self._error(msgid, METHOD_NOT_FOUND, "A2A sender not installed (corvin_operator/bridges/shared/)")
            return
        registry = _RemoteEndpointRegistry()
        out: list[dict] = []
        for eid in registry.list_ids():
            # A4 (2026-07-20, defense-in-depth): labels go to the agent via
            # peek_label() on BOTH branches — it re-sanitizes stored values,
            # so pre-ingestion-sanitizer records (raw peer-token labels with
            # ANSI/bidi content) cannot reach the agent context.
            try:
                registry.load(eid)  # gates: perms, enabled, required fields
                out.append({
                    "endpoint_id": eid,
                    "label": registry.peek_label(eid),
                    "enabled": True,
                })
            except _EndpointError as exc:
                out.append({
                    "endpoint_id": eid,
                    "label": registry.peek_label(eid),
                    "enabled": False,
                    "error": str(exc),
                })
        self._respond(msgid, self._text_result({"endpoints": out}))

    # -- Group 3: ACS --------------------------------------------------

    def _call_acs_delegate(self, msgid: Any, args: dict) -> None:
        if not _ACS_AVAILABLE:
            self._error(msgid, METHOD_NOT_FOUND, "ACS engine not installed (corvin_operator/bridges/shared/)")
            return
        task = str(args.get("task") or "")
        if not task:
            self._error(msgid, INVALID_PARAMS, "task is required")
            return
        tenant_id = _current_tenant(None)
        dry_run = bool(args.get("dry_run", False))
        budget_override = args.get("budget_override")
        budget_s = _clamp(args.get("budget_s"), lo=30, hi=600, default=180)

        # R31: delegation_loop.budget, if present at all, must carry max_depth
        # — so an absent/empty budget_override must omit the key entirely
        # (letting the engine apply its own defaults) rather than send an
        # empty {} that trips validation. budget_override is passed to
        # run_acs_workflow() as its own kwarg below (which merges it over
        # spec.orchestration.delegation_loop.budget) — NOT embedded into the
        # spec here too, so there is exactly one source of truth for it.
        adapt = args.get("adapt", True)
        if not isinstance(adapt, bool):
            # "false" (a string) used to read as on.
            self._error(msgid, INVALID_PARAMS, "adapt must be a boolean")
            return
        datasources = args.get("datasources") or []
        if not (isinstance(datasources, list)
                and all(isinstance(d, str) and _DS_NAME_RE.fullmatch(d) for d in datasources)
                and len(datasources) <= 8):
            self._error(msgid, INVALID_PARAMS,
                        "datasources must be a list of at most 8 connection names")
            return
        problem = _datasource_licence_problem(tenant_id, datasources)
        if problem:
            # Refused before any compute unit is charged; the ACS runtime enforces
            # the same rule at resolution time.
            self._error(msgid, INVALID_PARAMS, problem)
            return
        delegation_loop: dict = {}
        if datasources:
            delegation_loop["datasources"] = list(datasources)
        spec = {
            "awp": "1.0.0",
            "workflow": {
                "name": f"chat-delegated-{int(time.time())}",
                "description": task,
                "version": "1.0.0",
            },
            "orchestration": {
                "engine": "delegation_loop",
                "delegation_loop": delegation_loop,
            },
            "state": {"initial": {"task": task}},
        }
        # A chat-delegated run used to be built without `dynamic_tools` /
        # `dynamic_skills`, so the ACS runtime forge (acs_forge.RunForge: static
        # check, bwrap self-test, licence gate, audit) was unreachable from chat
        # and a manager facing a capability gap could only fail. On by default
        # (operator directive 2026-11-06: ACS adapts with the native Tool Forge
        # and SkillForge). `publish` registers a self-tested tool in the
        # tenant's user-scope Forge — the only registry the compute worker
        # reads — and never overwrites an existing tool.
        if adapt:
            spec["dynamic_tools"] = {"enabled": True, "publish": True,
                                     "allowed_namespaces": ["dynamic"]}
            # only_prefix: workers get the skills ACS forged (and the persona graded), not
            # the persona's whole graded library.
            spec["dynamic_skills"] = {"enabled": True, "forge": True, "only_prefix": "acs."}
            if self.caller_persona and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", self.caller_persona):
                # The persona that started the run may grade the skills it forges
                # (SkillForge's namespace gate otherwise refuses an `acs.*` skill to
                # every named persona, so it was never graded and never re-injected).
                spec["dynamic_skills"]["persona"] = self.caller_persona

        # F7 (re-audit 2026-07-22): budget_s bounds only THIS watchdog call —
        # on timeout _run_with_budget detaches and returns, but the delegation
        # loop's engine turn keeps running under its OWN budget. With no
        # explicit budget_override the loop applies its default (up to the
        # 86400 s quota-fallback ceiling), so a chat-triggered acs_delegate
        # held an un-metered engine subprocess long after the caller's
        # budget_s expired — the exact F7 hole delegation.py already closed
        # for run_delegate. Cap the inner turn's max_wall_time at budget_s;
        # MIN wins so an explicit smaller override is honoured, and an explicit
        # larger one is clamped down to the caller's stated bound.
        eff_override = dict(budget_override) if isinstance(budget_override, dict) else {}
        _existing_wall = eff_override.get("max_wall_time")
        eff_override["max_wall_time"] = (
            min(int(_existing_wall), budget_s) if isinstance(_existing_wall, (int, float))
            else budget_s
        )
        # R31: a delegation_loop budget, once present, MUST carry max_depth.
        # Setting max_wall_time makes the budget non-empty, so supply the
        # established recursion default (chat_runtime.py) unless the caller
        # pinned one — otherwise validation rejects the run.
        eff_override.setdefault("max_depth", 4)

        try:
            result = _run_with_budget(
                lambda: _run_acs_workflow(
                    spec, tenant_id=tenant_id, dry_run=dry_run,
                    budget_override=eff_override,
                ),
                budget_s=budget_s,
            )
        except Exception as exc:  # noqa: BLE001
            self._error(msgid, INTERNAL_ERROR, f"acs_delegate failed: {exc}")
            return
        self._respond(msgid, self._text_result(result, is_error=_acs_result_is_error(result)))


def main(argv: list[str] | None = None) -> int:  # noqa: ARG001
    server = OrchestrationServer()
    return server.serve()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))

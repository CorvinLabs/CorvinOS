"""Verify a workflow draft: a real trial run, independent reviewers, repairs in a loop.

  POST /workflows/{wid}/verify         start (202); one at a time per tenant
  GET  /workflows/{wid}/verify         progress and the last result
  POST /workflows/{wid}/verify/cancel  stop after the current model call

The loop is ``corvin_workflows.decoder``; this module supplies the gated model calls, keeps the job and stores the
outcome in ``meta["verification"]``. The trial never sends, never calls a connector and never writes to storage.
The job survives a closed page; a console restart ends it. ``routes/workflows.py`` is imported lazily (see
``workflow_readiness``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status

from .. import _spawn_gates
from .. import audit as console_audit
from .. import auth as session_auth
from ..deps import require_csrf, require_session
from . import workflow_dag_run as _dag_run
from .workflow_readiness import ACCEPTANCE_MAX_BYTES, _wf

_log = logging.getLogger(__name__)
router = APIRouter()

_REQUEST_CHARS = 8000
_ASK_TIMEOUT_S = 240
_JOBS: dict[str, dict[str, Any]] = {}  # tenant -> its current or last job
_LOCK = threading.Lock()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request_text(chat: list[dict[str, Any]], yaml_text: str) -> str:
    """The operator's own words (never the designer's); a hand-written workflow is judged by its description."""
    lines = [str(m.get("content") or "") for m in chat if m.get("role") == "user" and not m.get("refused")]
    text = "\n".join(x for x in lines if x.strip())[-_REQUEST_CHARS:]
    if text:
        return text
    from corvin_workflows.storage import _parse_yaml  # noqa: PLC0415

    return str(((_parse_yaml(yaml_text) or {}).get("workflow") or {}).get("description") or "")


def cancel_for(tenant_id: str, wid: str) -> None:
    """The workflow is going away: stop its check."""
    with _LOCK:
        job = _JOBS.get(tenant_id)
    if job and job["wid"] == wid:
        job["cancel"].set()


def _work(job: dict[str, Any], tenant_id: str, sid_fp: str, wid: str, yaml_text: str) -> None:
    status = "failed"
    try:
        status = _run(job, tenant_id, wid, yaml_text)
    except Exception as exc:  # noqa: BLE001 - the job must always end
        if type(exc).__name__ == "DecodeCancelled":
            status, job["error"] = "cancelled", "Stopped. The workflow was not changed."
        else:
            _log.warning("workflow verification failed for %s", wid, exc_info=True)
            job["error"] = f"The check could not finish ({type(exc).__name__}). The workflow was not changed."
    finally:
        try:
            console_audit.action_performed(
                tenant_id=tenant_id, sid_fingerprint=sid_fp, action="workflow.verified",
                target_kind="workflow", target_id=wid, trigger=status)
        finally:
            job["running"] = False


def _run(job: dict[str, Any], tenant_id: str, wid: str, yaml_text: str) -> str:
    from corvin_workflows import decoder, node_resources  # noqa: PLC0415

    w = _wf()
    chat = w._read_chat(tenant_id, wid)

    def ask(prompt: str) -> str:
        if job["cancel"].is_set():
            raise decoder.DecodeCancelled("stopped")
        refusal = _spawn_gates.check_console_spawn_or_refusal(
            prompt, tenant_id=tenant_id, persona="assistant", channel="workflow-verify",
            chat_key=f"workflow-verify:{wid}", engine_id="claude_code")
        return "" if refusal is not None else w._run_claude_for_design(prompt, _ASK_TIMEOUT_S)

    def repair(text: str, findings: list[Any]) -> str | None:
        return w._generate_awp_yaml(chat, "", wid, tenant_id, current_yaml=text,
                                    findings=[f"{f.step or 'workflow'}: {f.problem}" for f in findings])

    result = decoder.decode(
        yaml_text, _request_text(chat, yaml_text), repair=repair, ask=ask,
        engine=_dag_run.ENGINE_FACTORY(tenant_id, [{"id": "any", "type": "agent", "agent": "assistant"}]),
        tenant_id=tenant_id, cancel=job["cancel"], catalogue=node_resources.catalogue(),
        connectors=w._get_connected_connector_ids(tenant_id), datasources=w._datasource_names(tenant_id),
        progress=job["log"].append)
    outcome = {**result.as_dict(), "at": time.time(), "changed": False}
    final = result.yaml_text
    if final != yaml_text:
        w._validate_yaml_str(final)
    # A reply of an `agent` step replays as it is; the other types return something else than what the engine said.
    graph = w._parse_graph(final)
    agents = {n["id"] for n in graph if n["type"] == "agent"}
    replies = {k: v for k, v in result.outputs.items() if k in agents and isinstance(v, dict)}
    for n in graph:
        if n["type"] == "route" and (result.outputs.get(n["id"]) or {}).get("mode") == "classify":
            replies[n["id"]] = {"class": result.outputs[n["id"]].get("case")}
    for n in graph:
        out = result.outputs.get(n["id"])
        if n["type"] == "fetch" and isinstance(out, dict):
            small = {k: (v[:3] if isinstance(v, list) else v[:2000] if isinstance(v, str) else v) for k, v in out.items()}
            if len(json.dumps(small, default=str)) <= 8000:
                replies[n["id"]] = small
    case = json.loads(json.dumps({
        "stub_responses": replies,
        "expect": {"state": "complete", "nodes_reached": sorted(result.outputs)}}, default=str))

    # File and result change together or not at all.
    with w._yaml_lock(tenant_id, wid):
        path, meta_path = w._yaml_path(tenant_id, wid), w._meta_path(tenant_id, wid)
        if job["cancel"].is_set() or not meta_path.exists() or not path.exists():
            raise decoder.DecodeCancelled("stopped or deleted")
        edited = path.read_text(encoding="utf-8") != yaml_text
        if final != yaml_text:
            if edited:
                outcome.update(verified=False, reason="the workflow was edited during the check; the repaired draft "
                                                      "was not applied")
            elif result.verified:
                outcome.update(changed=True, previous_yaml=yaml_text)
            if not outcome["changed"]:
                outcome["proposed_yaml"] = final  # never applied unproven: the operator decides
        outcome["access"] = w._grant_note(graph).strip()  # of the draft the findings are about, also a proposal

        def store(meta: dict[str, Any]) -> None:
            outcome["yaml_sha"] = _sha(path.read_text(encoding="utf-8")) if not edited else _sha(yaml_text)
            meta["verification"] = outcome
            # The trial's real outputs make the free synthetic check meaningful; never replaces the operator's case.
            if (outcome["verified"] and not edited and not meta.get("acceptance")
                    and len(json.dumps(case).encode()) <= ACCEPTANCE_MAX_BYTES):
                meta["acceptance"] = case

        if outcome["changed"]:
            w._write_atomic(path, final)
        try:
            w._mutate_meta(tenant_id, wid, store, locked=True)
        except Exception:
            if outcome["changed"]:
                w._write_atomic(path, yaml_text.rstrip("\n"))
            raise
    if outcome["changed"]:
        w._write_awpkg_sidecar(tenant_id, wid)
    job["result"] = outcome
    return "verified" if outcome["verified"] else "not_verified"


@router.post("/workflows/{wid}/verify", status_code=http_status.HTTP_202_ACCEPTED)
async def start_verify(
    wid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    from ._compute_license_gate import enforce_chat_turns  # noqa: PLC0415

    w = _wf()
    w._validate_wid(wid)
    await anyio.to_thread.run_sync(w._require_workflow, rec.tenant_id, wid)
    path = w._yaml_path(rec.tenant_id, wid)
    yaml_text = path.read_text(encoding="utf-8") if path.exists() else ""
    if not w._parse_graph(yaml_text):
        raise HTTPException(http_status.HTTP_409_CONFLICT, "the workflow has no steps yet")
    job: dict[str, Any] = {"wid": wid, "running": True, "log": [], "cancel": threading.Event(),
                           "started_at": time.time(), "result": None, "error": None}
    with _LOCK:
        current = _JOBS.get(rec.tenant_id)
        if current and current["running"]:
            raise HTTPException(http_status.HTTP_409_CONFLICT, f"workflow {current['wid']!r} is being verified; wait or stop it")
        enforce_chat_turns(rec.tenant_id, rec.sid_fingerprint, audit_action="workflow.verify", channel="workflows")
        _JOBS[rec.tenant_id] = job
    console_audit.action_performed(
        tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint, action="workflow.verify_started",
        target_kind="workflow", target_id=wid)
    threading.Thread(target=_work, args=(job, rec.tenant_id, rec.sid_fingerprint, wid, yaml_text),
                     name="workflow-verify", daemon=True).start()
    return {"running": True}


@router.get("/workflows/{wid}/verify")
def get_verify(
    wid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    w = _wf()
    w._validate_wid(wid)
    meta = w._require_workflow(rec.tenant_id, wid)
    with _LOCK:
        job = _JOBS.get(rec.tenant_id)
    mine = job if job and job["wid"] == wid else None
    result = meta.get("verification") if isinstance(meta.get("verification"), dict) else None
    path = w._yaml_path(rec.tenant_id, wid)
    current = bool(result and path.exists() and result.get("yaml_sha") == _sha(path.read_text(encoding="utf-8")))
    return {
        "running": bool(mine and mine["running"]),
        "busy_with": job["wid"] if job and job["running"] and job["wid"] != wid else None,
        "log": list(mine["log"]) if mine else [],
        "error": mine["error"] if mine else None,
        "result": result,
        "current": current,  # False: the workflow changed since, the result is about an older version
    }


@router.post("/workflows/{wid}/verify/cancel")
def cancel_verify(
    wid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    _wf()._validate_wid(wid)
    with _LOCK:
        job = _JOBS.get(rec.tenant_id)
    if not job or job["wid"] != wid or not job["running"]:
        raise HTTPException(http_status.HTTP_409_CONFLICT, "no check is running for this workflow")
    job["cancel"].set()
    return {"ok": True}

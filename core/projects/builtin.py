"""The built-in "Corvin" project (CONCEPT-0129): Corvin itself is a project on every install.

It stands for the tenant's OWN knowledge base (the operator's bound repository or the tenant's ``<tenant_home>/knowledge``), so the
structure, the change view, the explorer, the board and the graph - everything a project has - work for Corvin's own work too. It has no
``project.yaml`` and no registry entry: it is synthesised on every read, can never be removed, renamed, moved, repaired or have its
protection changed, and its id is reserved so no user project can take it.

Its protection is fixed: class ``internal`` and assistant access ``write`` (ADR-2348 - every user must be able to keep working on Corvin
itself). ``CLASSIFICATION`` / ``ACCESS`` below are the one source every reader takes it from (the list, the detail page, attach, the chat's
spawn parts). Write access lifts the file-tool deny for the knowledge base's CONTENT only: ``KB_CONTROL`` (the engine, the governance and
audit files kb.py alone writes) stays denied, identity and status still go through kb.py, and the L10 path gate still applies.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

ID = "corvin"
TITLE = "Corvin"
FEATURES = {"core": True, "kb": True, "tasks": True, "graph": True}
CLASSIFICATION = "internal"
ACCESS = "write"
#: Paths of the knowledge base (relative to its root) that the assistant's file tools never write, even with write access: the engine the
#: console executes (scripts/), the governance and baseline files (kb/_meta: autonomy, members, sources, baseline), the KB's own audit
#: trail, the derived graph, and the work items (initiatives, epics, tasks): a hand edit of `status: done` + `completed_at` committed with
#: git kept `kb check` green with no audit record and no evidence/autonomy gate (review round 1). kb.py is their only writer.
KB_CONTROL = ("scripts/**", "kb/_meta/**", "kb/audit.jsonl", "kb/graph/**", "kb/initiatives/**", "kb/epics/**", "kb/tasks/**")
#: The actor a chat's kb.py commands run as (``KB_ACTOR`` in the spawn env, ``--actor`` in the commands the prompt names). kb.py treats
#: its default actor ``kb`` as a HUMAN; ``agent:*`` makes autonomy.yaml (A1/A2/A3) and the circuit breakers apply to the chat.
#: Attribution, not authentication: a command that names another actor is not stopped by this (kb.py's own boundary).
CHAT_KB_ACTOR = "agent:console-chat"
#: how long attaching waits for a knowledge base the projector is creating right now (the plugin is enabled, no failure recorded)
ATTACH_WAIT_S = 10.0


def is_builtin(project_id: Optional[str]) -> bool:
    return project_id == ID


def repo(tenant_id: str) -> Optional[Path]:
    """The tenant's own knowledge base, or None while none exists yet (no plugin / not created). Never another tenant's."""
    try:
        from corvin_console import kb_projection  # noqa: PLC0415
        r = kb_projection.kb_repo(tenant_id)
        return Path(r) if r is not None and kb_projection._is_kb(r) else None
    except Exception:  # noqa: BLE001
        return None


def entry(tenant_id: str) -> dict[str, Any]:
    """A registry-shaped entry, so every reader that resolves a project by id works unchanged."""
    r = repo(tenant_id)
    return {"id": ID, "path": str(r) if r else "", "template": "builtin@1", "added_at": None, "builtin": True}


def manifest(tenant_id: str) -> dict[str, Any]:
    return {"schema": 1, "id": ID, "title": TITLE, "tenant": tenant_id, "template": "builtin@1", "docs_mode": "plain",
            "classification": CLASSIFICATION, "assistant_access": ACCESS, "features": dict(FEATURES)}


def protection() -> dict[str, str]:
    """Fixed for Corvin itself; never read from the registry (the id is reserved, a stale record there must not decide)."""
    return {"classification": CLASSIFICATION, "assistant_access": ACCESS}


def pending(tenant_id: str) -> dict[str, Any]:
    """Why the knowledge base does not exist yet and what to do: ``{"reason", "hint"}``. ``hint`` is one of ``set_kb_repo``,
    ``install_plugin``, ``enable_plugin``, ``kb_init_failed``, ``kb_missing`` (created by this process before, gone now: kb_init does
    not run again until a restart), ``other_process``, ``kb_creating`` (the only one that resolves by itself within seconds, so the only
    one attach waits for). Never raises."""
    try:
        import os  # noqa: PLC0415
        import time  # noqa: PLC0415
        from corvin_console import kb_projection as kp  # noqa: PLC0415
        if tenant_id == kp.kb_tenant() and os.environ.get("CORVIN_KB_REPO"):
            return {"hint": "set_kb_repo",
                    "reason": "CORVIN_KB_REPO points at a folder that is not a Corvin knowledge base (no scripts/kb.py or "
                              "kb/_meta/sources.yaml); point it at one, or unset it to use this tenant's own knowledge base"}
        state = kp.kg_plugin_state(tenant_id)
        if state == "absent":
            return {"hint": "install_plugin",
                    "reason": "Corvin's knowledge base has not been created yet: the Knowledge Graph plugin is not installed for this "
                              "tenant. Install and enable it in Marketplace; the knowledge base is created a few seconds later"}
        if state == "installed":
            return {"hint": "enable_plugin",
                    "reason": "Corvin's knowledge base has not been created yet: the Knowledge Graph plugin is installed but not "
                              "enabled. Enable it in Marketplace; the knowledge base is created a few seconds later"}
        failed = kp._kg_failed.get(tenant_id)
        if failed is not None:
            res = failed[1] or {}
            why = str(res.get("error") or res.get("reason") or res.get("status") or "unknown error")[:200]
            wait = max(0, int(failed[0] - time.monotonic()))
            return {"hint": "kb_init_failed",
                    "reason": f"Creating Corvin's knowledge base failed: {why}. It is retried automatically in about {wait} s; "
                              "if it keeps failing, update the Knowledge Graph plugin in Marketplace"}
        if tenant_id in kp._kg_ensured:
            # this process created (or refreshed) it before and will not run kb_init again: it is not "being created", it is gone
            return {"hint": "kb_missing",
                    "reason": f"Corvin's knowledge base at {kp.tenant_kb_path(tenant_id)} was created earlier but is missing or "
                              "incomplete now (moved or deleted?). Restore the folder, or restart Corvin to create a new one"}
        if tenant_id != kp.process_tenant():
            return {"hint": "other_process",
                    "reason": "Corvin's knowledge base of this tenant is created by the tenant's own Corvin host process, which "
                              "has not created it yet; start that process (or wait for it), then try again"}
        return {"hint": "kb_creating",
                "reason": "Corvin's knowledge base is being created (the Knowledge Graph plugin is enabled); try again in a few seconds"}
    except Exception:  # noqa: BLE001 - the explanation must never break a list
        return {"hint": "kb_creating",
                "reason": "Corvin's knowledge base has not been created yet; it appears after the Knowledge Graph plugin is enabled"}


def await_repo(tenant_id: str, timeout_s: float = ATTACH_WAIT_S) -> Optional[Path]:
    """The knowledge base, waiting up to ``timeout_s`` while it is being created right now (``pending`` says ``kb_creating``); a state
    that does not resolve by itself (plugin missing or disabled, a recorded failure) answers at once. Starts the projector of the
    process tenant if no host did (idempotent). Blocking: call it from a worker thread, never from the event loop."""
    import time  # noqa: PLC0415
    r = repo(tenant_id)
    if r is not None:
        return r
    try:
        from corvin_console import kb_projection as kp  # noqa: PLC0415
        kp.ensure_started(tenant_id)
    except Exception:  # noqa: BLE001
        pass
    end = time.monotonic() + max(0.0, timeout_s)
    while pending(tenant_id)["hint"] == "kb_creating" and time.monotonic() < end:
        time.sleep(0.5)
        r = repo(tenant_id)
        if r is not None and r.is_dir():
            return r
    return repo(tenant_id)

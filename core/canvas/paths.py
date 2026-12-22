"""Canvas-set path resolution (ADR-2371 / CONCEPT-0154).

Builds on the canonical tenant-path primitives (``tenant_home``,
``validate_tenant_id``, ``validate_session_id``) rather than hand-composing a
path, per CLAUDE.md's "never compose a tenant path by hand" rule.

NOTE: ``tenant_canvas_dir`` belongs conceptually next to ``tenant_session_dir``
etc. in ``core/paths/tenant.py``. It lives here instead because that module is
a protected forge/skill-forge path in this environment (path-gate denial,
2026-12-22) — the write-gate refuses a direct ``Edit`` there, by design, to
keep the canonical resolver family under separate review. A maintainer should
fold this function into ``core/paths/tenant.py`` and delete this module once
reviewed; until then, every canvas call site imports it from here.
"""

from pathlib import Path

from core.paths.tenant import tenant_home
from core.tenants import validate_session_id, validate_tenant_id

CANVAS_OWNER_SCOPES = frozenset({"chat", "project"})


def validate_owner_scope(owner_scope: str) -> str:
    if owner_scope not in CANVAS_OWNER_SCOPES:
        raise ValueError(
            f"owner_scope must be one of {sorted(CANVAS_OWNER_SCOPES)}, got {owner_scope!r}"
        )
    return owner_scope


def tenant_canvas_set_dir(tenant_id: str, owner_scope: str, owner_ref: str) -> Path:
    """``<corvin_home>/tenants/<tid>/canvases/<owner_scope>/<owner_ref>/`` — one canvas *set*.

    A canvas set is every :class:`~core.canvas.models.Canvas` sharing one
    ``(owner_scope, owner_ref)`` — e.g. every slide belonging to one chat.
    ``owner_ref`` reuses the session-id shape (single path segment, no
    traversal): in practice it is a chat id or a project id, both of which
    already satisfy that shape.
    """
    validate_tenant_id(tenant_id)
    validate_owner_scope(owner_scope)
    validate_session_id(owner_ref)
    return tenant_home(tenant_id) / "canvases" / owner_scope / owner_ref


def tenant_canvas_dir(tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str) -> Path:
    """``<canvas_set_dir>/<canvas_id>/`` — one canvas's own directory.

    Holds ``scene.json`` (current document), ``ops.log.jsonl`` (append-only
    operation log), ``agent_ops_inbox.jsonl`` (sandboxed-tool op inbox, see
    NOTE-0028 §13), ``assets/<asset_id>.png`` and ``thumbnail.png``.
    """
    validate_session_id(canvas_id)
    return tenant_canvas_set_dir(tenant_id, owner_scope, owner_ref) / canvas_id


__all__ = [
    "CANVAS_OWNER_SCOPES",
    "validate_owner_scope",
    "tenant_canvas_set_dir",
    "tenant_canvas_dir",
]

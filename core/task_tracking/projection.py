"""Projection of an external source of truth into the task store (ADR-2205).

The knowledge base (Corvin-Knowledge) owns initiatives, epics and tasks; the task
store holds a PROJECTION of them, keyed by ``external_ref = "kb:<uid>"``. One way
only — nothing here reads a status back into the KB. A board move of a KB item is a
KB transition (``corvin_console.kb_projection.transition``), which then re-projects.

``apply`` is idempotent: an item whose projected fields already match is not
touched (no version bump, no audit record). It is also the self-heal: whatever
changed a projected field — a raw SQL write, a restored backup, a missed tick — the
next ``apply`` writes it back, and reports it as ``drift_healed``.

Fail-closed: a payload whose source check is red (``ok: false``) writes nothing
but one ``task_item.projection_blocked`` record.

Scopes (ADR-2316): a tenant projects its bound KB (scope ``None``) and, later, one KB per
project (``payload["scope"] = <project id>``). Every item of a project carries the label
``prj-<id>``; the bound KB's items carry none. ``kb_items``, ``diff`` and ``apply`` only
ever see the items of their own scope, so the orphan pass of one KB can never archive
another KB's items. A KB cannot plant a ``prj-*`` label on its own items: such labels are dropped.

Stored reference (REVIEW-0066 M3): uids are unique WITHIN a KB, not across KBs - Duplicate and
import-as-a-copy copy a project KB 1:1, and so does a hand-copied folder. The store keys
``UNIQUE (tenant_id, external_ref)``, so the bound KB keeps ``kb:<uid>`` and a project scope stores
``kb:<uid>@<scope>`` (:func:`store_ref`). Payloads, ``diff``/``apply`` and :func:`kb_items` keep
speaking the payload form ``kb:<uid>``; :func:`kb_uid` gives the uid of either form. A project row
written before this change (``kb:<uid>`` plus its ``prj-*`` label) is still found by its scope and
updated in place - it is not re-created.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from . import service, store
from .models import _HANDLE_RE, ItemCreate, ItemPatch

#: KB task status -> task-store status (the store has no cancelled; archived carries the reason).
STATUS_FROM_KB = {"open": "open", "in_progress": "in_progress", "blocked": "blocked",
                  "done": "complete", "cancelled": "archived"}
STATUS_TO_KB = {"open": "open", "in_progress": "in_progress", "blocked": "blocked",
                "complete": "done", "archived": "cancelled"}
PROJECTED = ("kind", "parent_id", "title", "status", "status_reason", "category", "labels", "assignee")
_LABEL_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_LABELS = 12   # models._Fields.labels max_length
SCOPE_PREFIX = "prj-"
#: a project id: lowercase kebab, short enough that ``prj-<id>`` passes _LABEL_OK (32 chars)
_SCOPE_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,27}$")


def scope_of(payload: dict[str, Any]) -> Optional[str]:
    """The payload's project scope, validated (``None`` = the tenant's bound KB)."""
    scope = payload.get("scope")
    if scope in (None, ""):
        return None
    if not isinstance(scope, str) or not _SCOPE_OK.match(scope):
        raise service.TaskTrackingError(f"invalid projection scope {scope!r}")
    return scope


def scope_label(scope: Optional[str]) -> Optional[str]:
    return f"{SCOPE_PREFIX}{scope}" if scope else None


def store_ref(ref: str, scope: Optional[str]) -> str:
    """The ``external_ref`` a payload ref is stored under: ``kb:<uid>`` for the bound KB, ``kb:<uid>@<scope>`` for a project."""
    return f"{ref}@{scope}" if scope else ref


def kb_uid(external_ref: str) -> str:
    """The KB uid of a stored reference (``kb:<uid>`` or ``kb:<uid>@<scope>``)."""
    return external_ref.split(":", 1)[1].split("@", 1)[0]


def scope_of_ref(external_ref: Any) -> Optional[str]:
    """The project a stored KB reference names (``kb:<uid>@<scope>``), or None."""
    ref = str(external_ref or "")
    if not ref.startswith("kb:") or "@" not in ref:
        return None
    return ref.split("@", 1)[1] or None


def project_of_card(item: dict[str, Any]) -> Optional[str]:
    """The project a board card belongs to - :func:`service.project_of_card`, the one rule (REVIEW-0082 N30)."""
    return service.project_of_card(item)


def _payload_ref(external_ref: str) -> str:
    return external_ref.split("@", 1)[0]


def in_scope(labels: Any, scope: Optional[str]) -> bool:
    """True when an item with these labels belongs to *scope* (``None``: carries no ``prj-*``)."""
    labels = labels if isinstance(labels, list) else []
    if scope is None:
        return not any(isinstance(x, str) and x.startswith(SCOPE_PREFIX) for x in labels)
    return scope_label(scope) in labels


def _desired(it: dict[str, Any], ref_to_id: dict[str, str], scope: Optional[str] = None) -> dict[str, Any]:
    status = STATUS_FROM_KB[it["status"]]
    reason = None
    if it["status"] == "blocked" and it.get("blocked_reason"):
        reason = str(it["blocked_reason"])[:500]
    elif it["status"] == "cancelled":
        reason = "cancelled in the knowledge base"
    labels = ["kb"]
    if scope:
        labels.append(scope_label(scope))
    for x in it.get("labels") or []:        # same shape the store keeps (deduped, <= 12) — or it never converges
        if (isinstance(x, str) and _LABEL_OK.match(x) and not x.startswith(SCOPE_PREFIX)
                and x not in labels and len(labels) < MAX_LABELS):
            labels.append(x)
    return dict(kind=it["kind"], parent_id=ref_to_id.get(it["parent_ref"]) if it.get("parent_ref") else None,
                title=it["title"][:200], status=status, status_reason=reason, category="kb",
                labels=labels, **({"assignee": board_assignee(it)} if "assignee" in it else {}))


def board_assignee(it: dict[str, Any]) -> Optional[str]:
    """ADR-2337: the KB is the one writer of a KB card's assignee. The export carries the member id and
    what a reader sees for it (GitHub login, "former member", or the raw id); the board keeps the readable
    form when it is a valid board handle, else the member id (a login may start with a digit, a handle not).
    An export from an engine without members has no ``assignee`` key: then the card's assignee is not projected at all
    (left as it is) - clearing it would wipe a value no engine of that KB can set again."""
    for v in (it.get("assignee"), it.get("assignee_id")):
        if isinstance(v, str) and _HANDLE_RE.match(v.strip()):
            return v.strip()
    return None


def clear_unprojected_assignees(tenant_id: str, *, bound_projected: bool,
                                project_dropped: Optional[Callable[[str], bool]] = None,
                                actor: str = service.KB_ACTOR) -> int:
    """ADR-2337: a KB card's assignee is a GitHub login resolved from its knowledge base's register. Once that knowledge
    base is no longer projected (the tenant's KB unbound; a project moved to the Trash or its kb feature off), nothing
    would ever rewrite it - an erase made there later would leave the login on the card. Such cards lose the value;
    when the board is projected again, the projection sets it again. *project_dropped(scope)*: True only for a project
    that was deliberately taken off the board (None: leave project cards alone) - a transient read error never counts.
    Only a value the knowledge base wrote is cleared; a board value from before the KB owned the field stays.
    Returns the number of cards cleared."""
    if not store.exists(tenant_id):
        return 0
    with store.connect(tenant_id) as conn:
        rows = conn.execute("SELECT * FROM items WHERE tenant_id=? AND external_ref LIKE 'kb:%' AND assignee IS NOT NULL"
                            " AND deleted_at IS NULL", (tenant_id,)).fetchall()
        rows = [service._row(r) for r in rows]
        rows = [r for r in rows if service.kb_wrote_assignee(conn, tenant_id, r["id"])]
    n = 0
    for row in rows:
        scope = project_of_card(row)
        stale = (scope is None and not bound_projected) or \
            (scope is not None and project_dropped is not None and project_dropped(scope))
        if stale:
            service.update(tenant_id, row["id"], ItemPatch(version=row["version"], assignee=None), actor=actor)
            n += 1
    return n


def kb_items(tenant_id: str, namespace: str = "kb", scope: Optional[str] = None) -> dict[str, dict[str, Any]]:
    """Every item of *namespace* in *scope*, deleted ones included, keyed by the PAYLOAD ref ``kb:<uid>`` (the scope suffix of
    the stored ``external_ref`` removed; the row keeps its real ``external_ref``)."""
    if not store.exists(tenant_id):
        return {}
    prefix = f"{namespace}:"
    with store.connect(tenant_id) as conn:
        rows = conn.execute("SELECT * FROM items WHERE tenant_id=? AND external_ref LIKE ?",
                            (tenant_id, prefix.replace("_", "\\_") + "%")).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        row = service._row(r)
        if not in_scope(row.get("labels"), scope):
            continue
        ext = row["external_ref"]
        if "@" in ext and ext.split("@", 1)[1] != scope:
            continue                                 # another scope's reference (a label edited by hand): never this scope's row
        key = _payload_ref(ext)
        if key in out and out[key]["external_ref"] == store_ref(key, scope):
            continue                                 # the current form wins over a pre-REVIEW-0066 row of the same uid
        out[key] = row
    return out


def diff(tenant_id: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """What ``apply`` would change — the projection's loss signal. Empty = in sync."""
    scope = scope_of(payload)
    have = kb_items(tenant_id, payload["namespace"], scope)
    ref_to_id = {ref: row["id"] for ref, row in have.items()}
    out = []
    seen = set()
    for it in payload["items"]:
        seen.add(it["ref"])
        cur = have.get(it["ref"])
        if cur is None or cur["deleted_at"]:
            out.append(dict(ref=it["ref"], id=it["id"], problem="missing" if cur is None else "deleted"))
            continue
        want = _desired(it, ref_to_id, scope)
        for k in PROJECTED:
            if k in want and cur.get(k) != want[k]:
                out.append(dict(ref=it["ref"], id=it["id"], problem="field", field=k,
                                expected=want[k], actual=cur.get(k)))
    for ref, cur in have.items():
        if ref not in seen and not cur["deleted_at"] and cur["status"] != "archived":
            out.append(dict(ref=ref, id=cur["title"], problem="orphan"))
    return out


def apply(tenant_id: str, payload: dict[str, Any], *, actor: str = service.KB_ACTOR,
          drift_healed: int = 0) -> dict[str, Any]:
    """*drift_healed*: the caller found a diff while the source had NOT changed —
    i.e. the store was written behind the KB's back — and this apply repairs it."""
    ns = payload.get("namespace")
    if ns != "kb":
        raise service.TaskTrackingError(f"unknown projection namespace {ns!r}")
    sha = (payload.get("sha") or "")[:12]
    scope = scope_of(payload)
    scoped = {"scope": scope} if scope else {}
    if not payload.get("ok"):
        service._chain(tenant_id, "task_item.projection_blocked",
                       {"namespace": ns, "sha": sha, "blocking": int(payload.get("blocking") or 0),
                        "actor_kind": actor.split(":")[0], **scoped})
        return dict(state="blocked", sha=sha, blocking=payload.get("blocking"), failing=payload.get("failing"),
                    **scoped)

    have = kb_items(tenant_id, ns, scope)
    ref_to_id = {ref: row["id"] for ref, row in have.items()}
    counts = dict(created=0, updated=0, archived=0, restored=0, unchanged=0)
    for it in payload["items"]:            # export order is parent-first
        want = _desired(it, ref_to_id, scope)
        cur = have.get(it["ref"])
        if cur is None:
            body = ItemCreate(kind=want["kind"], title=want["title"], parent_id=want["parent_id"],
                              status=want["status"])
            row = service.create(tenant_id, body, actor=actor, source="kb",
                                 extra={"external_ref": store_ref(it["ref"], scope), "category": "kb", "labels": want["labels"],
                                        "status_reason": want["status_reason"],
                                        **({"assignee": want["assignee"]} if want.get("assignee") else {})})
            ref_to_id[it["ref"]] = row["id"]
            counts["created"] += 1
            continue
        if cur["deleted_at"]:
            cur = service.restore(tenant_id, cur["id"], actor=actor)
            if cur["deleted_at"]:
                raise service.TaskTrackingError(f"could not restore {it['ref']}")
            counts["restored"] += 1
        changed = {k: want[k] for k in PROJECTED if k in want and cur.get(k) != want[k]}
        if not changed:
            counts["unchanged"] += 1
            continue
        service.update(tenant_id, cur["id"], ItemPatch(version=cur["version"], **changed), actor=actor)
        counts["updated"] += 1
    live = {it["ref"] for it in payload["items"]}
    for ref, cur in have.items():
        if ref in live or cur["deleted_at"]:
            continue
        if cur["status"] == "archived":
            # already archived (e.g. cancelled in the KB) and now gone from it: its KB-derived login leaves too - no
            # later erase could reach it (review R7). Status and reason stay as they are.
            if cur.get("assignee"):
                with store.connect(tenant_id) as conn:
                    kb_val = service.kb_wrote_assignee(conn, tenant_id, cur["id"])
                if kb_val:
                    service.update(tenant_id, cur["id"], ItemPatch(version=cur["version"], assignee=None), actor=actor)
                    counts["updated"] += 1
            continue
        # removed from the KB: archived, never deleted — the history stays readable. A KB-derived assignee (a login
        # resolved from the register) leaves with it: no later erase could reach an archived card (ADR-2337, review R6)
        drop = {}
        if cur.get("assignee"):
            with store.connect(tenant_id) as conn:
                if service.kb_wrote_assignee(conn, tenant_id, cur["id"]):
                    drop = {"assignee": None}
        service.update(tenant_id, cur["id"], ItemPatch(version=cur["version"], status="archived",
                       status_reason=f"removed from the knowledge base @ {sha}", **drop), actor=actor)
        counts["archived"] += 1
    written = counts["created"] + counts["updated"] + counts["archived"] + counts["restored"]
    if written:
        service._chain(tenant_id, "task_item.projection_applied",
                       {"namespace": ns, "sha": sha, **counts, "drift_healed": drift_healed,
                        "actor_kind": actor.split(":")[0], **scoped})
    remaining = diff(tenant_id, payload)
    return dict(state="ok" if not remaining else "diverged", sha=sha, **counts,
                drift_healed=drift_healed, remaining=remaining, **scoped)

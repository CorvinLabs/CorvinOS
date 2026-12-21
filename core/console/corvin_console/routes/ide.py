"""IDE control over loopback: the ``corvin-ide`` MCP tool (a subprocess of the chat turn) asks the console, the console asks the IDE.

Only the per-turn token (``X-Corvin-Ide-Token``, minted in ``chat_runtime.stream_turn``) opens these routes - there is no cookie path: the
SPA never steers an IDE. The token names the chat, so a turn can reach only the IDE its own chat is open in. See ``ide_bridge``.
"""
from __future__ import annotations

import contextlib
import re
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from .. import audit as console_audit
from .. import ide_bridge

router = APIRouter()


class ActReq(BaseModel):
    action: str = Field(min_length=1, max_length=ide_bridge.MAX_ACTION_CHARS)
    args: dict[str, Any] = Field(default_factory=dict)


def _who(token: str | None) -> tuple[str, str, str]:
    who = ide_bridge.verify(token or "")
    if who is None:
        raise HTTPException(401, "a valid X-Corvin-Ide-Token is required")
    return who


@router.get("/ide/status")
async def status(x_corvin_ide_token: Annotated[str | None, Header()] = None) -> dict[str, Any]:
    tenant_id, sid, _fp = _who(x_corvin_ide_token)
    return {"connected": ide_bridge.connected(tenant_id, sid), "actions": ide_bridge.actions_of(tenant_id, sid)}


_ID_SHAPED = re.compile(r"[A-Za-z0-9_.-]{1,80}")


def _surface_target(action: str, args: dict[str, Any]) -> str | None:
    """For an element action on a plugin window (ADR-2367): ``<plugin>/<element>`` - ids only, each id-shaped or ``?``. Never a value,
    a drawing or a prompt: those are what the person typed or the agent proposed, and the audit trail records metadata only."""
    if not action.startswith("surface."):
        return None

    def _id(v: Any) -> str:
        return v if isinstance(v, str) and _ID_SHAPED.fullmatch(v) else "?"

    def _target(v: Any) -> str:
        # ADR-2370: a console window is addressed as ``console:<panel-id>`` - recorded as such, its panel id held to the same shape
        if isinstance(v, str) and v.startswith("console:"):
            return f"console:{_id(v[8:])}"
        return _id(v)

    element = args.get("element", args.get("action"))
    return f"{_target(args.get('plugin'))}/{_id(element)}" if element is not None else _target(args.get("plugin"))


@router.post("/ide/act")
async def act(body: ActReq, x_corvin_ide_token: Annotated[str | None, Header()] = None) -> dict[str, Any]:
    tenant_id, sid, fp = _who(x_corvin_ide_token)
    out = await ide_bridge.request(tenant_id, sid, body.action, body.args, origin_socket=ide_bridge.origin_of(x_corvin_ide_token or ""))
    target = _surface_target(body.action, body.args)
    # ADR-2369: how the IDE handled it - asked the person, ran it without a question ("autonomous": not individually
    # confirmed), or refused it under an absolute bound. Closed codes only (ide_bridge.MODES / BOUNDS).
    mode, bound = out.pop("mode", None), out.pop("bound", None)
    with contextlib.suppress(Exception):
        console_audit.action_performed(tenant_id=tenant_id, sid_fingerprint=fp, action="ide.action", target_kind="chat",
                                       target_id=f"{sid}:{body.action}:{'ok' if out.get('ok') else 'fail'}",
                                       **({"trigger": target} if target else {}), mode=mode, bound=bound)
    if bound is not None and mode == "refused":
        with contextlib.suppress(Exception):
            console_audit.ide_autonomy_refused(tenant_id=tenant_id, sid_fingerprint=fp, chat_sid=sid, action=body.action, bound=bound)
    if mode is not None:
        out["mode"] = mode          # the assistant sees whether a person confirmed it
    return out

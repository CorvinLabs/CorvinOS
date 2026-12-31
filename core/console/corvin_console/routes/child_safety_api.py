"""``/v1/console/child-safety`` - API of the Child Safety plugin (Marketplace plugin ``child_safety``).

Two audiences share one console session: the protected person and the parent. So a session (and CSRF) alone
only reads the public status. Every parent operation additionally needs ``X-Parent-Token``, which only the
parent password produces (core.child_safety.service). The tenant always comes from the session.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from core.child_safety import audit, service, state
from core.child_safety.state import StateError

from .. import auth as session_auth
from ..deps import require_csrf, require_session

logger = logging.getLogger(__name__)
router = APIRouter()

PLUGIN_ID = "child_safety"
Read = Annotated[session_auth.SessionRecord, Depends(require_session)]
Write = Annotated[session_auth.SessionRecord, Depends(require_csrf)]
ParentToken = Annotated[str | None, Header(alias="x-parent-token")]


def _plugin_enabled(tenant_id: str) -> bool:
    try:
        from core.slides.host import _plugins_on_path
        _plugins_on_path()
        from corvin_plugins.state import TenantRegistry

        record = TenantRegistry.load(tenant_id=tenant_id).records.get(PLUGIN_ID)
        return bool(record is not None and record.enabled)
    except Exception:  # noqa: BLE001 - an unreadable registry is "no"
        return False


def _gate(rec: session_auth.SessionRecord) -> str:
    if not _plugin_enabled(rec.tenant_id):
        raise HTTPException(404, "the Child Safety plugin is not installed and enabled")
    return rec.tenant_id


async def _call(fn, *args, **kwargs) -> Any:
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except StateError as exc:
        raise HTTPException(400, str(exc)) from None
    except audit.ChildSafetyAuditError:
        raise HTTPException(503, "the change could not be recorded, so it was not made") from None


def _parent(rec: session_auth.SessionRecord, token: str | None) -> str:
    tenant = _gate(rec)
    if not service.verify_token(tenant, token):
        raise HTTPException(401, "parent login required")
    return tenant


class SetupBody(BaseModel):
    password: str = Field(max_length=256)
    profile: str


class LoginBody(BaseModel):
    password: str = Field(max_length=256)


class ConfigBody(BaseModel):
    profile: str | None = None
    schedule: dict | None = None
    timezone: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None


class AccessBody(BaseModel):
    action: str
    minutes: int | None = Field(default=None, ge=1)


class GrantBody(BaseModel):
    minutes: int = Field(ge=1)


def _connected_channels() -> set[str]:
    """The messaging bridges THIS install has connected and enabled (the Bridges page's own definition)."""
    try:
        from corvin_console.routes import bridges as b
        state = b._read_state()
        return {ch for ch in service.st.NOTIFY_CHANNELS if ch in b.CHANNELS
                and b._channel_connected(ch) and b._channel_enabled(ch, state)}
    except Exception:  # noqa: BLE001 - unknown means "not connected"
        return set()


class NotifyBody(BaseModel):
    language: str | None = Field(default=None, max_length=5)
    enabled: bool | None = None
    contact_name: str | None = Field(default=None, max_length=60)
    channel: str | None = Field(default=None, max_length=20)
    address: str | None = Field(default=None, max_length=200)
    detail: str | None = Field(default=None, max_length=20)
    triggers: dict | None = None
    repeat_threshold: int | None = None


class PinBody(BaseModel):
    pin: str = Field(max_length=16)


class ChildBody(BaseModel):
    name: str | None = Field(default=None, max_length=40)
    profile: str | None = Field(default=None, max_length=20)
    pin: str | None = Field(default=None, max_length=16)
    schedule: dict | None = None
    timezone: str | None = Field(default=None, max_length=64)


class PasswordBody(BaseModel):
    old_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class RecoverBody(BaseModel):
    recovery_code: str = Field(max_length=64)
    new_password: str = Field(max_length=256)


@router.get("/child-safety/status")
async def get_status(rec: Read) -> dict:
    return await _call(service.status, _gate(rec))


@router.post("/child-safety/setup")
async def setup(body: SetupBody, rec: Write) -> dict:
    tenant = _gate(rec)
    out = await _call(service.setup, tenant, body.password, body.profile)
    return {"recovery_code": out["recovery_code"], "parent_token": out["token"],
            "status": await _call(service.status, tenant)}


@router.post("/child-safety/login")
async def login(body: LoginBody, rec: Write) -> dict:
    tenant = _gate(rec)
    return {"parent_token": await _call(service.authenticate, tenant, body.password)}


@router.post("/child-safety/logout")
async def logout(rec: Write, x_parent_token: ParentToken = None) -> dict:
    _gate(rec)
    service.end_session(x_parent_token)
    return {"ok": True}


@router.post("/child-safety/recover")
async def recover(body: RecoverBody, rec: Write) -> dict:
    tenant = _gate(rec)
    out = await _call(service.recover, tenant, body.recovery_code, body.new_password)
    return {"recovery_code": out["recovery_code"], "parent_token": out["token"]}


@router.get("/child-safety/session")
async def session_state(rec: Read, x_parent_token: ParentToken = None) -> dict:
    tenant = _gate(rec)
    return {"parent": service.verify_token(tenant, x_parent_token)}


@router.put("/child-safety/config")
async def put_config(body: ConfigBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.set_config, tenant, profile=body.profile, schedule=body.schedule,
                       timezone=body.timezone, enabled=body.enabled)


@router.post("/child-safety/access")
async def post_access(body: AccessBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.set_access, tenant, body.action, body.minutes)


@router.get("/child-safety/requests")
async def get_requests(rec: Read, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.list_requests, tenant)


@router.post("/child-safety/requests/{request_id}/approve")
async def approve(request_id: str, body: GrantBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.approve_request, tenant, request_id, body.minutes)


@router.post("/child-safety/requests/{request_id}/deny")
async def deny(request_id: str, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.deny_request, tenant, request_id)


@router.get("/child-safety/notify")
async def get_notify(rec: Read, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.get_notify, tenant, await asyncio.to_thread(_connected_channels))


@router.get("/child-safety/channels")
async def get_channels(rec: Read, x_parent_token: ParentToken = None) -> dict:
    _parent(rec, x_parent_token)
    ok = await asyncio.to_thread(_connected_channels)
    return {"channels": [{"channel": c, "connected": c in ok} for c in service.st.NOTIFY_CHANNELS if c != "in_app"]}


@router.put("/child-safety/notify")
async def put_notify(body: NotifyBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.set_notify, tenant, body.model_dump(exclude_none=True),
                       await asyncio.to_thread(_connected_channels))


@router.get("/child-safety/incidents")
async def get_incidents(rec: Read, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.list_incidents, tenant)


@router.post("/child-safety/child/enter")
async def child_enter(body: PinBody, rec: Write) -> dict:
    return await _call(service.child_enter, _gate(rec), body.pin)


@router.post("/child-safety/child/leave")
async def child_leave(rec: Write) -> dict:
    return await _call(service.child_leave, _gate(rec))


@router.get("/child-safety/children")
async def get_children(rec: Read, x_parent_token: ParentToken = None) -> dict:
    return await _call(service.list_children, _parent(rec, x_parent_token))


@router.post("/child-safety/children")
async def post_child(body: ChildBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.add_child, tenant, body.name or "", body.profile or "", body.pin)


@router.put("/child-safety/children/{child_id}")
async def put_child(child_id: str, body: ChildBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    return await _call(service.update_child, tenant, child_id, name=body.name, profile=body.profile,
                       schedule=body.schedule, timezone=body.timezone)


@router.delete("/child-safety/children/{child_id}")
async def delete_child(child_id: str, rec: Write, x_parent_token: ParentToken = None) -> dict:
    return await _call(service.remove_child, _parent(rec, x_parent_token), child_id)


@router.post("/child-safety/children/{child_id}/pin/reveal")
async def reveal_pin(child_id: str, rec: Write, x_parent_token: ParentToken = None) -> dict:
    return {"pin": await _call(service.reveal_pin, _parent(rec, x_parent_token), child_id)}


@router.put("/child-safety/children/{child_id}/pin")
async def put_pin(child_id: str, body: ChildBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    return {"pin": await _call(service.set_pin, _parent(rec, x_parent_token), child_id, body.pin)}


@router.delete("/child-safety/grants/{grant_id}")
async def delete_grant(grant_id: str, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    await _call(service.revoke_grant, tenant, grant_id)
    return await _call(service.list_requests, tenant)


@router.post("/child-safety/password")
async def change_password(body: PasswordBody, rec: Write, x_parent_token: ParentToken = None) -> dict:
    tenant = _parent(rec, x_parent_token)
    await _call(service.change_password, tenant, body.old_password, body.new_password)
    return {"ok": True, "relogin": True}

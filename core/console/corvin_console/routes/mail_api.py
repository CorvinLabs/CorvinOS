"""``/v1/console/mail`` - the Mail and Calendar panel's API (Marketplace plugin ``mail``, core/mail).

Sending exists here only: a signed-in person, CSRF and the draft version they looked at.
"""
from __future__ import annotations

import asyncio
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

from core.mail import audit, host
from core.office import service

from .. import auth as session_auth
from ..deps import require_csrf, require_session

router = APIRouter()
Read = Annotated[session_auth.SessionRecord, Depends(require_session)]
Write = Annotated[session_auth.SessionRecord, Depends(require_csrf)]
_MAX_UPLOAD = 25 * 1024 * 1024


async def call(fn, *args, **kwargs) -> Any:
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except host.MailUnavailable as exc:
        raise HTTPException(404, str(exc)) from None
    except (host.MailNotFound, service.ItemNotFound):
        raise HTTPException(404, "not found") from None
    except audit.MailAuditError:
        raise HTTPException(503, "the step could not be recorded, so it was not done") from None
    except ValueError as exc:  # MailRefused, the plugin's MailError, office refusals
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ == "TransportError":
            raise HTTPException(502, str(exc)) from None
        if type(exc).__name__ in ("VaultError", "SecretBindingError"):
            raise HTTPException(503, "the password store refused; remove the account and add it again") from None
        raise


class AccountBody(BaseModel):
    provider: str = "custom"
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=500)
    name: str = Field(default="", max_length=120)
    username: str = Field(default="", max_length=200)
    imap_host: str = ""
    imap_port: int = 993
    imap_security: str = "ssl"
    smtp_host: str = ""
    smtp_port: int | None = None
    smtp_security: str = ""
    signature: str = Field(default="", max_length=2000)


class DraftBody(BaseModel):
    account_id: str | None = None
    to: list[str] | str | None = None
    cc: list[str] | str | None = None
    bcc: list[str] | str | None = None
    subject: str | None = None
    body: str | None = None
    base_version: int | None = None


class ReplyBody(BaseModel):
    folder: str
    uid: int
    validity: int = 0
    mode: str = Field(pattern="^(reply|reply_all|forward)$")


class SendBody(BaseModel):
    version: int
    digest: str = Field(min_length=64, max_length=64)


class AttachBody(BaseModel):
    item_id: str
    inline: bool = False
    format: str = ""


class MoveBody(BaseModel):
    folder: str
    uid: int
    validity: int = 0
    to: str = Field(pattern="^(trash|archive|junk|inbox)$")


class SaveBody(BaseModel):
    folder: str
    uid: int
    validity: int = 0
    number: int


class EventBody(BaseModel):
    title: str | None = None
    start: str | None = None
    end: str | None = None
    all_day: bool | None = None
    location: str | None = None
    notes: str | None = None
    rrule: str | None = None
    attendees: list[str] | None = None
    tz: str | None = None
    rev: int | None = None


class InviteBody(BaseModel):
    account_id: str | None = None


class AnswerBody(BaseModel):
    folder: str
    uid: int
    validity: int = 0
    answer: str = Field(pattern="^(accept|tentative|decline)$")


class SubscribeBody(BaseModel):
    name: str = Field(max_length=120)
    url: str = Field(min_length=8, max_length=2000)


@router.get("/mail/accounts")
async def accounts(rec: Read) -> dict:
    return {"accounts": await call(host.accounts, rec.tenant_id), "presets": await call(host.presets, rec.tenant_id)}


@router.post("/mail/accounts")
async def add_account(body: AccountBody, rec: Write) -> dict:
    data = body.model_dump()
    password = data.pop("password")
    return await call(host.add_account, rec.tenant_id, data, password, "user")


@router.delete("/mail/accounts/{account_id}")
async def remove_account(account_id: str, rec: Write) -> dict:
    await call(host.remove_account, rec.tenant_id, account_id, "user")
    return {"removed": account_id}


@router.get("/mail/accounts/{account_id}/folders")
async def folders(account_id: str, rec: Read) -> dict:
    return {"folders": await call(host.folders, rec.tenant_id, account_id)}


@router.get("/mail/accounts/{account_id}/messages")
async def messages(account_id: str, rec: Read, folder: str = "INBOX", q: str = "", limit: int = 50,
                   unread: bool = False) -> dict:
    return await call(host.messages, rec.tenant_id, account_id, folder, q, limit, unread)


@router.get("/mail/accounts/{account_id}/message")
async def message(account_id: str, rec: Read, folder: str, uid: int, validity: int = 0) -> dict:
    return await call(host.message, rec.tenant_id, account_id, folder, uid, validity=validity)


@router.get("/mail/accounts/{account_id}/attachment")
async def attachment(account_id: str, rec: Read, folder: str, uid: int, number: int, validity: int = 0) -> Response:
    name, _, data = await call(host.attachment, rec.tenant_id, account_id, folder, uid, number, validity)
    return _download(name, data)


def _download(name: str, data: bytes) -> Response:
    safe = "".join(c if c.isascii() and (c.isalnum() or c in " .-_") else "_" for c in name)[:100] or "attachment"
    # Always a download: a stranger's file is never shown inside the console's own origin.
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(name[:150], safe='')}",
                             "X-Content-Type-Options": "nosniff"})


@router.post("/mail/accounts/{account_id}/save-attachment")
async def save_attachment(account_id: str, body: SaveBody, rec: Write) -> dict:
    return await call(host.save_attachment, rec.tenant_id, account_id, body.folder, body.uid, body.number, "user", body.validity)


@router.post("/mail/accounts/{account_id}/move")
async def move(account_id: str, body: MoveBody, rec: Write) -> dict:
    await call(host.move, rec.tenant_id, account_id, body.folder, body.uid, body.to, "user", body.validity)
    return {"moved": body.uid}


@router.post("/mail/accounts/{account_id}/reply")
async def reply(account_id: str, body: ReplyBody, rec: Write) -> dict:
    return await call(host.reply_draft, rec.tenant_id, account_id, body.folder, body.uid, body.mode, "user", body.validity)


@router.post("/mail/accounts/{account_id}/invite-answer")
async def invite_answer(account_id: str, body: AnswerBody, rec: Write) -> dict:
    return await call(host.answer_invite, rec.tenant_id, account_id, body.folder, body.uid, body.answer, "user", body.validity)


@router.get("/mail/drafts")
async def drafts(rec: Read) -> dict:
    return {"drafts": await call(host.drafts, rec.tenant_id)}


@router.post("/mail/drafts")
async def create_draft(body: DraftBody, rec: Write) -> dict:
    return await call(host.save_draft, rec.tenant_id, body.model_dump(exclude={"base_version"}), "user")


@router.get("/mail/drafts/{draft_id}")
async def get_draft(draft_id: str, rec: Read) -> dict:
    return await call(host.get_draft, rec.tenant_id, draft_id)


@router.put("/mail/drafts/{draft_id}")
async def change_draft(draft_id: str, body: DraftBody, rec: Write) -> dict:
    return await call(host.save_draft, rec.tenant_id, body.model_dump(exclude={"base_version"}), "user", draft_id,
                      body.base_version)


@router.delete("/mail/drafts/{draft_id}")
async def delete_draft(draft_id: str, rec: Write) -> dict:
    await call(host.delete_draft, rec.tenant_id, draft_id, "user")
    return {"deleted": draft_id}


@router.post("/mail/drafts/{draft_id}/upload")
async def upload(draft_id: str, rec: Write, file: UploadFile, inline: bool = False) -> dict:
    data = await file.read(_MAX_UPLOAD + 1)
    if len(data) > _MAX_UPLOAD:
        raise HTTPException(413, "the file is larger than 25 MB")
    return await call(host.add_attachment, rec.tenant_id, draft_id, file.filename or "attachment", data, "user",
                      inline=inline)


@router.post("/mail/drafts/{draft_id}/attach")
async def attach(draft_id: str, body: AttachBody, rec: Write) -> dict:
    return await call(host.attach_item, rec.tenant_id, draft_id, body.item_id, "user", inline=body.inline,
                      fmt=body.format)


@router.get("/mail/drafts/{draft_id}/attachments/{attachment_id}")
async def draft_file(draft_id: str, attachment_id: str, rec: Read) -> Response:
    return _download(*await call(host.draft_file, rec.tenant_id, draft_id, attachment_id))


@router.delete("/mail/drafts/{draft_id}/attachments/{attachment_id}")
async def detach(draft_id: str, attachment_id: str, rec: Write) -> dict:
    return await call(host.remove_attachment, rec.tenant_id, draft_id, attachment_id, "user")


@router.get("/mail/drafts/{draft_id}/release")
async def release_card(draft_id: str, rec: Read) -> dict:
    return await call(host.release_card, rec.tenant_id, draft_id)


@router.post("/mail/drafts/{draft_id}/send")
async def send(draft_id: str, body: SendBody, rec: Write) -> dict:
    return await call(host.send, rec.tenant_id, draft_id, body.version, body.digest, "user")


@router.get("/mail/calendar")
async def events(rec: Read, start: str, end: str) -> dict:
    return await call(host.events, rec.tenant_id, start, end)


@router.post("/mail/calendar/events")
async def add_event(body: EventBody, rec: Write) -> dict:
    return await call(host.save_event, rec.tenant_id, body.model_dump(exclude_none=True), "user")


@router.put("/mail/calendar/events/{event_id}")
async def change_event(event_id: str, body: EventBody, rec: Write) -> dict:
    """Saving as the person also accepts a proposal."""
    return await call(host.save_event, rec.tenant_id, body.model_dump(exclude_none=True, exclude={"rev"}), "user",
                      event_id, body.rev)


@router.delete("/mail/calendar/events/{event_id}")
async def delete_event(event_id: str, rec: Write) -> dict:
    await call(host.delete_event, rec.tenant_id, event_id, "user")
    return {"deleted": event_id}


@router.post("/mail/calendar/events/{event_id}/invite")
async def invite(event_id: str, body: InviteBody, rec: Write) -> dict:
    return await call(host.invite_draft, rec.tenant_id, event_id, body.account_id, "user")


@router.post("/mail/calendar/subscriptions")
async def subscribe(body: SubscribeBody, rec: Write) -> dict:
    return await call(host.subscribe, rec.tenant_id, body.name, body.url, "user")


@router.delete("/mail/calendar/subscriptions/{subscription_id}")
async def unsubscribe(subscription_id: str, rec: Write) -> dict:
    await call(host.unsubscribe, rec.tenant_id, subscription_id, "user")
    return {"removed": subscription_id}

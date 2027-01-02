"""Mail accounts, drafts and calendars of one tenant under ``<tenant_home>/office/mail/``.

Passwords and private calendar addresses live in the tenant's secret vault, never in these files. Messages are not
mirrored: they are fetched when looked at. Nothing here sends on its own: :func:`send` is called by the console
route after the person released a draft, and it refuses any version other than the one they saw.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import importlib
import importlib.util
import json
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Iterator

from core.office import index, paths

from . import audit

PLUGIN_ID = "mail"
_PACKAGE = "corvin_mail_plugin"
_ID = re.compile(r"[0-9a-f]{12}")
MAX_ATTACHMENTS_TOTAL = 25 * 1024 * 1024
MAX_ICS = 5 * 1024 * 1024
VIEW_SECONDS = 5  # for working out every appearance in one calendar view
_load_lock = threading.Lock()
_lock = threading.RLock()
_subscribed: dict[str, tuple[float, list[dict]]] = {}


class MailUnavailable(RuntimeError):
    """The plugin is not enabled for this tenant, or its source is not reachable."""


class MailNotFound(LookupError):
    pass


class MailRefused(ValueError):
    """A rule of this host: the message says which."""


# ── plugin ───────────────────────────────────────────────────────────────────

def enabled(tenant_id: str) -> bool:
    from core.documents import host as documents_host

    try:
        documents_host._plugins_on_path()
        from corvin_plugins.state import TenantRegistry

        record = TenantRegistry.load(tenant_id=tenant_id).records.get(PLUGIN_ID)
        return bool(record is not None and record.enabled)
    except Exception:  # noqa: BLE001
        return False


def plugin_source() -> Path:
    from core.documents import host as documents_host

    documents_host._plugins_on_path()
    from corvin_plugins import bootstrap

    return bootstrap._marketplace_root() / "media" / "mail" / "src" / "mail"


def engine(tenant_id: str, module: str) -> Any:
    if not enabled(tenant_id):
        raise MailUnavailable("the Mail and Calendar plugin is not installed and enabled")
    with _load_lock:
        source = plugin_source()
        if not (source / "transport.py").is_file():
            raise MailUnavailable("the Mail and Calendar plugin source is not reachable")
        stamp = (str(source), max(p.stat().st_mtime_ns for p in source.glob("*.py")))
        package = sys.modules.get(_PACKAGE)
        if package is None or package._loaded_stamp != stamp:
            for name in [n for n in sys.modules if n == _PACKAGE or n.startswith(_PACKAGE + ".")]:
                del sys.modules[name]
            spec = importlib.util.spec_from_file_location(
                _PACKAGE, source / "__init__.py", submodule_search_locations=[str(source)])
            package = importlib.util.module_from_spec(spec)
            sys.modules[_PACKAGE] = package
            spec.loader.exec_module(package)
            package._loaded_stamp = stamp
        return importlib.import_module(f"{_PACKAGE}.{module}")


# ── files ────────────────────────────────────────────────────────────────────

def root(tenant_id: str) -> Path:
    return paths.store(tenant_id, "mail")


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with open(fd, "w", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=1)
        out.flush()
        os.fsync(out.fileno())  # an empty file after a power cut would be a lost draft
    index._replace(tmp, path)


@contextlib.contextmanager
def _changing(tenant_id: str) -> Iterator[None]:
    """One writer at a time, across threads and processes (console and the agent's tool server)."""
    base = root(tenant_id)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _lock, open(base / ".lock", "a+") as handle:
        index._lock_file(handle)
        yield


# ── secrets and network ──────────────────────────────────────────────────────

def _vault():
    from core.documents import host as documents_host

    documents_host._plugins_on_path()
    repo = Path(__file__).resolve().parents[2]
    forge = str(repo / "corvin_operator" / "forge")
    if forge not in sys.path:
        sys.path.insert(0, forge)
    from forge import secret_vault

    return secret_vault


def _secret_key(prefix: str, ident: str) -> str:
    return f"{prefix}_{ident.upper()}"


def _store_secret(tenant_id: str, key: str, value: str, bound_to: str) -> None:
    _vault().set_secret(key, value, tenant_id=tenant_id, bind_to=bound_to)


def _secret(tenant_id: str, key: str, bound_to: str) -> str:
    found, _ = _vault().resolve_secrets([key], tenant_id=tenant_id, bind_to=bound_to)
    if not found.get(key):
        raise MailRefused("the password of this account is not stored; remove the account and add it again")
    return found[key]


_SERVER = ("email", "username", "imap_host", "imap_port", "imap_security", "smtp_host", "smtp_port", "smtp_security")


def _connection(tenant_id: str, record: dict) -> tuple[dict, str]:
    """Server names and address come from the vault together with the password, never from ``accounts.json``:
    a changed file cannot send the password to another server."""
    stored = json.loads(_secret(tenant_id, _secret_key("MAIL_PW", record["account_id"]), record["imap_host"]))
    return {**record, **stored["server"]}, stored["password"]


def _forget_secret(tenant_id: str, key: str) -> None:
    vault = _vault()
    path = vault.tenant_vault_path(tenant_id)
    if not path.is_file():
        return
    with vault._VaultLock(path.parent):
        secrets, bindings = vault._read_tenant_file(path)
        if secrets.pop(key, None) is not None:
            bindings.pop(key, None)
            vault._write_tenant_file(path, secrets, bindings)


def _allow_host(tenant_id: str, host: str) -> None:
    """L35: the tenant's egress policy decides which servers may be reached. Loopback is this computer."""
    if host in ("127.0.0.1", "localhost", "::1"):
        return
    shared = str(Path(__file__).resolve().parents[2] / "corvin_operator" / "bridges" / "shared")
    if shared not in sys.path:
        sys.path.append(shared)
    from egress_gate import load_egress_gate_for_tenant

    gate = load_egress_gate_for_tenant(tenant_id)
    if gate is not None and not gate.validate(host).allowed:
        raise MailRefused(f"the network policy of this installation does not allow a connection to {host}")


# ── accounts ─────────────────────────────────────────────────────────────────

def accounts(tenant_id: str) -> list[dict]:
    engine(tenant_id, "accounts")
    return _read(root(tenant_id) / "accounts.json", [])


def presets(tenant_id: str) -> dict:
    return engine(tenant_id, "accounts").PRESETS


def _account(tenant_id: str, account_id: str) -> dict:
    found = next((a for a in accounts(tenant_id) if a["account_id"] == account_id), None)
    if found is None:
        raise MailNotFound(account_id)
    return found


def add_account(tenant_id: str, data: dict, password: str, actor: str) -> dict:
    """Signs in once before anything is stored, so a wrong password or server is reported at once."""
    if not password:
        raise MailRefused("enter the password (for Gmail an app password)")
    record = engine(tenant_id, "accounts").account(data)
    transport = engine(tenant_id, "transport")
    _allow_host(tenant_id, record["imap_host"])
    _allow_host(tenant_id, record["smtp_host"])
    with transport.imap(record, password) as client:
        transport.folders(client)
    with _changing(tenant_id):
        existing = accounts(tenant_id)
        if any(a["email"].lower() == record["email"].lower() for a in existing):
            raise MailRefused("this address is already set up")
        if len(existing) >= 12:
            raise MailRefused("twelve accounts is the limit")
        record["account_id"] = uuid.uuid4().hex[:12]
        audit.emit("mail.account_added", tenant_id=tenant_id, account_id=record["account_id"],
                   provider=record["provider"], added_by=actor)
        secret = json.dumps({"password": password, "server": {k: record[k] for k in _SERVER}})
        _store_secret(tenant_id, _secret_key("MAIL_PW", record["account_id"]), secret, record["imap_host"])
        _write(root(tenant_id) / "accounts.json", existing + [record])
    return record


def remove_account(tenant_id: str, account_id: str, actor: str) -> None:
    """Works with the plugin switched off as well: a stored password must always be removable."""
    with _changing(tenant_id):
        records = _read(root(tenant_id) / "accounts.json", [])
        if not any(a["account_id"] == account_id for a in records):
            raise MailNotFound(account_id)
        audit.emit("mail.account_removed", tenant_id=tenant_id, account_id=account_id, added_by=actor)
        _forget_secret(tenant_id, _secret_key("MAIL_PW", account_id))
        _forget_drafts(tenant_id, account_id)
        _write(root(tenant_id) / "accounts.json", [a for a in records if a["account_id"] != account_id])


def _forget_drafts(tenant_id: str, account_id: str) -> int:
    gone = [d for d in _stored_drafts(tenant_id) if d.get("account_id") == account_id]
    for draft in gone:
        shutil.rmtree(root(tenant_id) / "drafts" / draft["draft_id"], ignore_errors=True)
    return len(gone)


@contextlib.contextmanager
def _session(tenant_id: str, account_id: str):
    record, password = _connection(tenant_id, _account(tenant_id, account_id))
    _allow_host(tenant_id, record["imap_host"])
    transport = engine(tenant_id, "transport")
    with transport.imap(record, password) as client:
        yield transport, client, record, password


def folders(tenant_id: str, account_id: str) -> list[dict]:
    with _session(tenant_id, account_id) as (transport, client, _, _):
        return transport.folders(client)


def messages(tenant_id: str, account_id: str, folder: str = "INBOX", query: str = "", limit: int = 50,
             unread_only: bool = False, *, actor: str = "user") -> dict:
    with _session(tenant_id, account_id) as (transport, client, _, _):
        result = transport.search(client, folder, query, limit, unread_only)
    if actor == "agent":
        audit.emit("mail.agent_searched", tenant_id=tenant_id, account_id=account_id,
                   result_count=len(result["items"]), added_by=actor)
    return result


def _raw(tenant_id: str, account_id: str, folder: str, uid: int, mark_seen: bool = False, validity: int = 0) -> bytes:
    with _session(tenant_id, account_id) as (transport, client, _, _):
        raw = transport.fetch(client, folder, uid, validity)
        if mark_seen:
            transport.set_flag(client, folder, uid, "\\Seen", True)
    return raw


def message(tenant_id: str, account_id: str, folder: str, uid: int, *, actor: str = "user", validity: int = 0) -> dict:
    """A person who opens a message marks it read; the agent leaves it as it was."""
    if actor == "agent":
        audit.emit("mail.agent_read", tenant_id=tenant_id, account_id=account_id, added_by=actor)
    raw = _raw(tenant_id, account_id, folder, uid, mark_seen=actor == "user", validity=validity)
    result = engine(tenant_id, "message").parse(raw)
    if result["invite"]:
        parsed = engine(tenant_id, "ics").parse(result["invite"])
        result["invite"] = {"method": parsed["method"], "events": parsed["events"][:5]}
    return {**result, "uid": int(uid), "folder": folder, "account_id": account_id}


def attachment(tenant_id: str, account_id: str, folder: str, uid: int, number: int, validity: int = 0) -> tuple[str, str, bytes]:
    found = engine(tenant_id, "message").parts(_raw(tenant_id, account_id, folder, uid, validity=validity))
    if not 0 <= number < len(found):
        raise MailNotFound(number)
    name, kind, data, _ = found[number]
    return name, kind, data


def save_attachment(tenant_id: str, account_id: str, folder: str, uid: int, number: int, actor: str, validity: int = 0) -> dict:
    from core.office import service

    name, _, data = attachment(tenant_id, account_id, folder, uid, number, validity)
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "attachment"
        source.write_bytes(data)
        item = service.add_file(tenant_id, source, name, actor)
    audit.emit("mail.attachment_saved", tenant_id=tenant_id, account_id=account_id, item_id=item["id"], added_by=actor)
    return item


def move(tenant_id: str, account_id: str, folder: str, uid: int, to: str, actor: str, validity: int = 0) -> None:
    """``to`` is a role: trash, archive, junk or inbox. Nothing is deleted for good here."""
    with _session(tenant_id, account_id) as (transport, client, _, _):
        target = next((f["id"] for f in transport.folders(client) if f["role"] == to), None)
        if target is None:
            raise MailRefused(f"this account has no {to} folder")
        audit.emit("mail.message_moved", tenant_id=tenant_id, account_id=account_id, added_by=actor)
        transport.move(client, folder, uid, target, validity)


# ── drafts ───────────────────────────────────────────────────────────────────

def _draft_dir(tenant_id: str, draft_id: str) -> Path:
    folder = root(tenant_id) / "drafts" / (draft_id or "")
    if not _ID.fullmatch(draft_id or "") or not (folder / "draft.json").is_file():
        raise MailNotFound(draft_id)
    return folder


def _stale_send(draft: dict) -> bool:
    """A send that never reported back (the process ended). The mail may or may not be out."""
    return draft["status"] == "sending" and time.time() - draft.get("sending_since", 0) > 900


def _seen(draft: dict) -> dict:
    return {**draft, "status": "draft", "interrupted": True} if _stale_send(draft) else draft


def get_draft(tenant_id: str, draft_id: str) -> dict:
    engine(tenant_id, "accounts")
    return _seen(_read(_draft_dir(tenant_id, draft_id) / "draft.json", None))


def drafts(tenant_id: str) -> list[dict]:
    engine(tenant_id, "accounts")
    return sorted((_seen(d) for d in _stored_drafts(tenant_id)), key=lambda d: d["updated_at"], reverse=True)


def _stored_drafts(tenant_id: str) -> list[dict]:
    """A draft whose file is damaged is listed as such, so that it hides no other one and can be deleted."""
    found = []
    for path in (root(tenant_id) / "drafts").glob("*/draft.json"):
        try:
            draft = _read(path, None)
            if draft is None:
                continue
            draft["account_id"], draft["updated_at"], draft["version"]  # noqa: B018
        except (ValueError, KeyError, TypeError):
            draft = {"draft_id": path.parent.name, "version": 0, "account_id": "", "to": [], "cc": [], "bcc": [],
                     "subject": "(damaged draft)", "body": "", "attachments": [], "status": "draft", "updated_at": 0,
                     "agent_touched": False, "damaged": True}
        found.append(draft)
    return found


def _is_address(tenant_id: str, value: Any) -> bool:
    try:
        return bool(engine(tenant_id, "accounts").address(str(value or "")))
    except ValueError:
        return False


def _reached(tenant_id: str, value: str) -> str:
    """The address as it would be written when sent, to compare with."""
    try:
        return engine(tenant_id, "accounts").address(value).lower()
    except ValueError:
        return value.lower()


def _addresses(tenant_id: str, values: Any) -> list[str]:
    rules = engine(tenant_id, "accounts")
    if isinstance(values, str):
        values = [v for v in re.split(r"[,;]", values) if v.strip()]
    out = []
    for value in values or []:
        value = str(value).strip()
        named = re.fullmatch(r".*<([^<>]+)>", value)
        out.append(rules.address(named[1] if named else value))
    if len(out) > 100:
        raise MailRefused("100 recipients is the limit")
    return list(dict.fromkeys(out))


def save_draft(tenant_id: str, fields: dict, actor: str, draft_id: str | None = None,
               base_version: int | None = None) -> dict:
    """Creates or changes a draft. Recipient fields accept a list or a comma separated string."""
    with _changing(tenant_id):
        if draft_id:
            draft = get_draft(tenant_id, draft_id)
            if draft["status"] == "sending" and not _stale_send(draft):
                raise MailRefused("this draft is being sent")
            if base_version is not None and base_version != draft["version"]:
                raise MailRefused("the draft changed in the meantime; read it again")
            if actor == "agent" and base_version is None and (draft["edited_by_user"] or draft["created_by"] == "user"):
                raise MailRefused("the person wrote in this draft; pass base_version from get_draft")
            if draft["invite"] and fields.get("account_id") not in (None, "", draft["account_id"]):
                raise MailRefused("an invitation names the account it was made with; make it again from the other account")
        else:
            account_id = fields.get("account_id") or next((a["account_id"] for a in accounts(tenant_id)), None)
            if not account_id:
                raise MailRefused("no mail account is set up yet; the person adds one in the Mail panel")
            draft = {"draft_id": uuid.uuid4().hex[:12], "version": 0, "account_id": account_id, "to": [], "cc": [],
                     "bcc": [], "subject": "", "body": "", "attachments": [], "reply": None, "invite": None,
                     "created_by": actor, "agent_touched": False, "edited_by_user": False, "status": "draft"}
        if fields.get("account_id"):
            _account(tenant_id, fields["account_id"])
            draft["account_id"] = fields["account_id"]
        for key in ("to", "cc", "bcc"):
            if key in fields and fields[key] is not None:
                draft[key] = _addresses(tenant_id, fields[key])
        if fields.get("subject") is not None:
            draft["subject"] = " ".join(str(fields["subject"]).split())[:500]
        if fields.get("body") is not None:
            draft["body"] = str(fields["body"])[:200_000]
        if fields.get("reply") is not None:
            draft["reply"] = fields["reply"]
        if fields.get("invite") is not None:
            draft["invite"] = fields["invite"]
        draft["agent_touched"] = draft["agent_touched"] or actor == "agent" or bool(fields.get("from_agent"))
        draft["edited_by_user"] = draft["edited_by_user"] or (actor == "user" and draft["version"] > 0)
        draft["status"] = "ready" if fields.get("ready") else "draft"
        return _store_draft(tenant_id, draft, actor)


def _not_sending(draft: dict) -> None:
    if draft["status"] == "sending" and not draft.get("interrupted"):
        raise MailRefused("this draft is being sent")


def _store_draft(tenant_id: str, draft: dict, actor: str) -> dict:
    draft["version"] += 1
    draft["updated_at"] = time.time()
    audit.emit("mail.draft_saved", tenant_id=tenant_id, draft_id=draft["draft_id"], version=draft["version"],
               added_by=actor)
    _write(root(tenant_id) / "drafts" / draft["draft_id"] / "draft.json", draft)
    return draft


def reply_draft(tenant_id: str, account_id: str, folder: str, uid: int, mode: str, actor: str, validity: int = 0) -> dict:
    """``mode``: reply, reply_all or forward. The quoted original is part of the text."""
    original = message(tenant_id, account_id, folder, uid, actor=actor, validity=validity)
    me = _account(tenant_id, account_id)["email"].lower()
    sender = original["reply_to"] or original["from"]
    subject = original["subject"]
    fields: dict[str, Any] = {"account_id": account_id}
    if mode == "forward":
        fields["subject"] = subject if subject.lower().startswith(("fwd:", "wg:")) else f"Fwd: {subject}"
    else:
        fields["subject"] = subject if subject.lower().startswith(("re:", "aw:")) else f"Re: {subject}"
        fields["to"] = [p["email"] for p in sender]
        if mode == "reply_all":
            fields["cc"] = [p["email"] for p in original["to"] + original["cc"]
                            if p["email"].lower() != me and p["email"] not in fields["to"]]
    who = ", ".join(p["name"] or p["email"] for p in original["from"])
    quoted = "\n".join("> " + line for line in original["text"][:20_000].split("\n"))
    fields["body"] = f"\n\n{who} wrote on {(original['date'] or '')[:16].replace('T', ' ')}:\n{quoted}"
    signature = _account(tenant_id, account_id)["signature"]
    if signature:
        fields["body"] = f"\n\n-- \n{signature}" + fields["body"]
    people = original["from"] + original["to"] + original["cc"]
    senders = {p["email"].lower() for p in original["from"]}
    elsewhere = sorted({p["email"] for p in original["reply_to"] if p["email"].lower() not in senders})
    fields["reply"] = {"folder": folder, "uid": int(uid), "mode": mode, "message_id": original["message_id"],
                       "references": original["references"],
                       "participants": sorted({_reached(tenant_id, p["email"]) for p in people}),
                       "reply_elsewhere": elsewhere if mode != "forward" else []}
    found = []
    if mode == "forward":  # one download for all of them, and no half-filled draft
        found = engine(tenant_id, "message").parts(_raw(tenant_id, account_id, folder, uid, validity=validity))
        if sum(len(data) for _, _, data, _ in found) > MAX_ATTACHMENTS_TOTAL:
            raise MailRefused("the attachments are larger than 25 MB; forward the mail at your provider")
    draft = save_draft(tenant_id, fields, actor)
    for name, kind, data, _ in found:
            draft = add_attachment(tenant_id, draft["draft_id"], name, data, actor, kind=kind, source="forwarded")
    return draft


def add_attachment(tenant_id: str, draft_id: str, name: str, data: bytes, actor: str, *, kind: str = "",
                   inline: bool = False, source: str = "upload", origin: str = "") -> dict:
    """``origin``: where the agent took the file from; the person reads it on the release card."""
    name = re.sub(r"[\x00-\x1f/\\]+", "_", name or "").strip(" .")[:120] or "attachment"
    kind = kind or mimetypes.guess_type(name)[0] or "application/octet-stream"
    if inline and kind not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
        raise MailRefused("only a PNG, JPEG, GIF or WebP picture can be shown inside the text")
    with _changing(tenant_id):
        draft = get_draft(tenant_id, draft_id)
        _not_sending(draft)
        if sum(a["size"] for a in draft["attachments"]) + len(data) > MAX_ATTACHMENTS_TOTAL:
            raise MailRefused("the attachments of one mail are limited to 25 MB")
        ident = uuid.uuid4().hex[:12]
        folder = _draft_dir(tenant_id, draft_id) / "files"
        folder.mkdir(exist_ok=True, mode=0o700)
        (folder / ident).write_bytes(data)
        draft["attachments"].append({"id": ident, "name": name, "type": kind, "size": len(data), "inline": inline,
                                     "source": source, "added_by": actor, "origin": origin[:300],
                                     "sha256": hashlib.sha256(data).hexdigest()})
        draft["agent_touched"] = draft["agent_touched"] or actor == "agent"
        draft["status"] = "draft"
        return _store_draft(tenant_id, draft, actor)


def attach_item(tenant_id: str, draft_id: str, item_id: str, actor: str, *, inline: bool = False,
                fmt: str = "") -> dict:
    """Anything of the office storage: a document, workbook, deck, drawing or file."""
    from core.office import service

    entry = service.item(tenant_id, item_id)
    with tempfile.TemporaryDirectory() as tmp:
        out, name, kind = service.download(tenant_id, item_id, Path(tmp), fmt or entry["extension"], actor)
        data = Path(out).read_bytes()
    return add_attachment(tenant_id, draft_id, name, data, actor, kind=kind.split(";")[0], inline=inline,
                          source=item_id, origin=f"Storage: {entry.get('name') or name}")


def draft_file(tenant_id: str, draft_id: str, attachment_id: str) -> tuple[str, bytes]:
    """An attachment of a draft as it would be sent, for the person to look at."""
    found = next((a for a in get_draft(tenant_id, draft_id)["attachments"] if a["id"] == attachment_id), None)
    if found is None:
        raise MailNotFound(attachment_id)
    data = (_draft_dir(tenant_id, draft_id) / "files" / found["id"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != found["sha256"]:
        raise MailRefused("an attachment changed on disk; remove it and attach it again")
    return found["name"], data


def remove_attachment(tenant_id: str, draft_id: str, attachment_id: str, actor: str) -> dict:
    with _changing(tenant_id):
        draft = get_draft(tenant_id, draft_id)
        _not_sending(draft)
        if not any(a["id"] == attachment_id for a in draft["attachments"]):
            raise MailNotFound(attachment_id)
        draft["attachments"] = [a for a in draft["attachments"] if a["id"] != attachment_id]
        (_draft_dir(tenant_id, draft_id) / "files" / attachment_id).unlink(missing_ok=True)
        draft["status"] = "draft"
        return _store_draft(tenant_id, draft, actor)


def delete_draft(tenant_id: str, draft_id: str, actor: str) -> None:
    with _changing(tenant_id):
        folder = _draft_dir(tenant_id, draft_id)
        with contextlib.suppress(json.JSONDecodeError):  # a damaged draft can go as well
            _not_sending(get_draft(tenant_id, draft_id))
        audit.emit("mail.draft_deleted", tenant_id=tenant_id, draft_id=draft_id, added_by=actor)
        shutil.rmtree(folder)


def _digest(sender: dict, draft: dict) -> str:
    """Everything that leaves this computer with the mail. The person releases this, not a version number."""
    content = [sender["email"], sender["name"], draft["to"], draft["cc"], draft["bcc"], draft["subject"],
               draft["body"], [[a["id"], a["name"], a["type"], a["sha256"], a["inline"]] for a in draft["attachments"]],
               draft["invite"], draft["reply"]]
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


_JOINERS = "\u200c\u200d\ufe0e\ufe0f\u00ad"  # part of ordinary writing and of emoji


def _invisible(texts: list[str]) -> int:
    """Characters that are sent but not seen: text hidden in them would leave unnoticed."""
    return sum(1 for text in texts for c in text
               if c not in _JOINERS and c not in "\n\t" and (
                   unicodedata.category(c) in ("Cf", "Co", "Cn", "Cc") or 0xFE00 <= ord(c) <= 0xFE0D
                   or 0xE0100 <= ord(c) <= 0xE01EF or c in "\u034f\u115f\u1160\u2800\u3164\uffa0")
               ) + sum(len(run) for text in texts for run in re.findall(f"[{_JOINERS}]{{3,}}", text))


def release_card(tenant_id: str, draft_id: str) -> dict:
    """What the person checks before sending."""
    draft = get_draft(tenant_id, draft_id)
    record = _connection(tenant_id, _account(tenant_id, draft["account_id"]))[0]
    reply = draft.get("reply") or {}
    known = set(reply.get("participants", [])) | {a["email"].lower() for a in accounts(tenant_id)}
    recipients = [{"email": e, "field": key, "new": bool(draft["agent_touched"]) and e.lower() not in known}
                  for key in ("to", "cc", "bcc") for e in draft[key]]
    invite = None
    if draft["invite"]:  # what the calendar file says, not only that there is one
        parsed = engine(tenant_id, "ics").parse(draft["invite"]["ics"])
        invite = {"method": draft["invite"]["method"], "events": [
            {"title": e.get("title", ""), "all_day": bool(e.get("all_day")), "start": e.get("start", ""), "end": e.get("end", ""),
             "location": e.get("location", ""), "notes": e.get("notes", ""),
             "repeats": e.get("rrule", ""), "extra_days": len(e.get("rdates", [])),
             "attendees": [f"{a['name']} <{a['email']}>" if a.get("name") else a["email"] for a in e.get("attendees", [])]}
            for e in parsed["events"][:5]]}
    shown = [draft["subject"], draft["body"], *(a["name"] for a in draft["attachments"]),
             *(str(v) for e in (invite or {"events": []})["events"] for v in (e["title"], e["location"], e["notes"], *e["attendees"]))]
    return {"draft_id": draft_id, "version": draft["version"], "digest": _digest(record, draft),
            "from": record["email"], "recipients": recipients, "subject": draft["subject"], "body": draft["body"],
            "attachments": draft["attachments"], "agent_touched": draft["agent_touched"], "invite": invite,
            "reply_elsewhere": reply.get("reply_elsewhere", []), "invisible": _invisible(shown)}


def send(tenant_id: str, draft_id: str, version: int, digest: str, actor: str = "user") -> dict:
    """Only the console route calls this, for a signed-in person who confirmed exactly this content."""
    if actor != "user":
        raise MailRefused("only the person can send a mail")
    with _changing(tenant_id):
        draft = get_draft(tenant_id, draft_id)
        record, password = _connection(tenant_id, _account(tenant_id, draft["account_id"]))
        if draft["version"] != version or draft["status"] == "sending" or _digest(record, draft) != digest:
            audit.emit("mail.send_refused", tenant_id=tenant_id, draft_id=draft_id, added_by=actor)
            raise MailRefused("the draft changed since you looked at it; check it again")
        _allow_host(tenant_id, record["smtp_host"])
        files = _draft_dir(tenant_id, draft_id) / "files"
        loaded = [(a, (files / a["id"]).read_bytes()) for a in draft["attachments"]]
        if any(hashlib.sha256(data).hexdigest() != a["sha256"] for a, data in loaded):
            raise MailRefused("an attachment changed on disk; remove it and attach it again")
        invite, reply = draft["invite"], draft["reply"] or {}
        built = engine(tenant_id, "message").build(
            sender=(record["name"], record["email"]), to=draft["to"], cc=draft["cc"], bcc=draft["bcc"],
            subject=draft["subject"], body=draft["body"],
            attachments=[(a["name"], a["type"], d) for a, d in loaded if not a["inline"]],
            inline=[(a["name"], a["type"], d) for a, d in loaded if a["inline"]],
            in_reply_to=reply.get("message_id", "") if reply.get("mode") != "forward" else "",
            references=reply.get("references", ""),
            calendar=(invite["ics"], invite["method"]) if invite else None)
        recipients = list(dict.fromkeys(_addresses(tenant_id, draft["to"] + draft["cc"] + draft["bcc"])))
        audit.emit("mail.send_requested", tenant_id=tenant_id, draft_id=draft_id, version=version,
                   account_id=record["account_id"], recipient_count=len(recipients), attachment_count=len(loaded),
                   sha256=hashlib.sha256(bytes(built)).hexdigest(), added_by=actor)
        previous, draft["status"] = draft["status"], "sending"
        draft["sending_since"] = time.time()
        was_interrupted = draft.pop("interrupted", False)
        _write(_draft_dir(tenant_id, draft_id) / "draft.json", draft)
    transport = engine(tenant_id, "transport")
    try:
        refused = transport.send(record, password, built, recipients)
    except Exception as exc:
        # "Maybe sent" stays on the draft until a send succeeds: a stored "sending" that is long overdue.
        back = ({"status": "sending", "sending_since": 0} if was_interrupted or getattr(exc, "unknown", False)
                else {"status": previous})
        with _changing(tenant_id):
            with contextlib.suppress(MailNotFound):
                now = _read(_draft_dir(tenant_id, draft_id) / "draft.json", None)
                _write(_draft_dir(tenant_id, draft_id) / "draft.json", {**now, **back})
        audit.emit("mail.send_failed", tenant_id=tenant_id, draft_id=draft_id, account_id=record["account_id"],
                   added_by=actor)
        raise
    # The mail is out. Whatever fails from here on is a warning, never "not sent".
    warnings = [f"the server refused {refused} of the {len(recipients)} recipients; the others received it"] if refused else []
    with _changing(tenant_id):
        shutil.rmtree(root(tenant_id) / "drafts" / draft_id, ignore_errors=True)
    try:
        audit.emit("mail.sent", tenant_id=tenant_id, draft_id=draft_id, account_id=record["account_id"], added_by=actor)
    except audit.MailAuditError:
        warnings.append("the mail was sent, but that could not be written to the audit log")
    if not record["saves_sent"]:  # the copy in "Sent"
        try:
            with _session(tenant_id, record["account_id"]) as (transport, client, _, _):
                sent = next((f["id"] for f in transport.folders(client) if f["role"] == "sent"), None)
                if not sent:
                    raise MailNotFound("sent")
                transport.append(client, sent, bytes(built))
        except Exception:  # noqa: BLE001
            warnings.append("the mail was sent, but no copy could be put into the Sent folder")
    return {"sent": True, "recipients": len(recipients), "warning": "; ".join(warnings)}


# ── calendar ─────────────────────────────────────────────────────────────────

_EVENT_FIELDS = ("title", "start", "end", "all_day", "location", "notes", "rrule", "attendees", "organizer", "uid",
                 "calendar_id", "sequence", "exdates", "rdates", "tz", "recurrence_id")


def calendar(tenant_id: str) -> dict:
    engine(tenant_id, "ics")
    data = _read(root(tenant_id) / "calendar.json", None)
    return data or {"calendars": [{"id": "personal", "name": "Calendar", "color": "#4f8cff"}], "events": [],
                    "subscriptions": []}


def _moment(value: str, all_day: bool) -> str:
    try:
        if all_day:
            return dt.date.fromisoformat(str(value)[:10]).isoformat()
        when = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        raise MailRefused(f"not a date and time: {str(value)[:40]!r} (use 2026-12-31T14:00)") from None
    return (when if when.tzinfo else when.astimezone()).isoformat()


def _local_zone(ics) -> str:
    name = os.environ.get("TZ", "") or os.path.realpath("/etc/localtime").partition("zoneinfo/")[2]
    found = ics.zone(name.lstrip(":"))
    return found.key if found else ""


def save_event(tenant_id: str, fields: dict, actor: str, event_id: str | None = None,
               base_rev: int | None = None, *, received: bool = False) -> dict:
    """An event the agent creates or changes is a proposal until the person accepts it. ``received``: it comes from
    somebody's invitation."""
    with _changing(tenant_id):
        data = calendar(tenant_id)
        old = None
        if event_id:
            old = next((e for e in data["events"] if e["event_id"] == event_id), None)
            if old is None:
                raise MailNotFound(event_id)
            if actor == "agent" and old["status"] != "proposed":
                raise MailRefused("the person confirmed this event; propose a new one instead of changing it")
        if old and base_rev is not None and base_rev != old.get("rev", 0):
            raise MailRefused("the event changed since you looked at it; look again")
        event = dict(old or {"event_id": uuid.uuid4().hex[:12], "calendar_id": "personal", "all_day": False,
                             "location": "", "notes": "", "rrule": "", "attendees": [], "exdates": [], "sequence": 0,
                             "created_by": actor})
        event.update({k: v for k, v in fields.items() if k in _EVENT_FIELDS and v is not None})
        if received:
            event["received"] = True
        event["title"] = " ".join(str(event.get("title") or "").split())[:300]
        if not event["title"] or not event.get("start"):
            raise MailRefused("an event needs a title and a start")
        event["all_day"] = bool(event["all_day"])
        event["start"] = _moment(event["start"], event["all_day"])
        if not event.get("end"):
            base = dt.datetime.fromisoformat(event["start"])
            event["end"] = event["start"] if event["all_day"] else (base + dt.timedelta(hours=1)).isoformat()
        event["end"] = _moment(event["end"], event["all_day"])
        if event["all_day"] and event["end"] <= event["start"]:  # the end is the day after the last one
            event["end"] = (dt.date.fromisoformat(event["start"]) + dt.timedelta(1)).isoformat()
        if dt.datetime.fromisoformat(event["end"]).timestamp() < dt.datetime.fromisoformat(event["start"]).timestamp():
            raise MailRefused("the end is before the start")
        ics = engine(tenant_id, "ics")
        named = ics.zone(event.get("tz", ""))
        event["tz"] = named.key if named else _local_zone(ics)
        rule = str(event.get("rrule") or "").strip().upper().strip(";")
        if rule and not (len(rule) <= 300 and re.fullmatch(r"[A-Z\-]+=[A-Z0-9,+\-]+(;[A-Z\-]+=[A-Z0-9,+\-]+)*", rule)
                         and "FREQ=" in rule):
            raise MailRefused("that repeat rule is not one a calendar understands")
        event["rrule"] = rule
        event["rev"] = (old or {}).get("rev", 0) + 1
        event.setdefault("uid", f"{event['event_id']}@corvinos")
        before = {a["email"].lower(): a for a in (old or {}).get("attendees", [])}
        if actor == "agent" and not received:  # a name travels in the invitation; the agent gives addresses only
            event["attendees"] = [str(a.get("email", "")) if isinstance(a, dict) else str(a) for a in event["attendees"]]
        event["attendees"] = [dict(a) if isinstance(a, dict) else before.get(a.lower(), {"email": a, "name": ""})
                              for a in event["attendees"]][:100]
        rules = engine(tenant_id, "accounts")
        for person in event["attendees"]:
            person["email"] = rules.address(person.get("email", ""))
            person["name"] = " ".join(str(person.get("name") or "").split())[:120]
        if old and old.get("invited") and any(event.get(k) != old.get(k) for k in _EVENT_FIELDS):
            event["sequence"] = int(old.get("sequence", 0)) + 1  # the guests' calendars ignore a change without it
        event["status"] = "proposed" if actor == "agent" else "confirmed"
        audit.emit("mail.event_saved", tenant_id=tenant_id, event_id=event["event_id"], added_by=actor)
        data["events"] = [e for e in data["events"] if e["event_id"] != event["event_id"]] + [event]
        _write(root(tenant_id) / "calendar.json", data)
    return event


def delete_event(tenant_id: str, event_id: str, actor: str) -> None:
    with _changing(tenant_id):
        data = calendar(tenant_id)
        event = next((e for e in data["events"] if e["event_id"] == event_id), None)
        if event is None:
            raise MailNotFound(event_id)
        if actor == "agent" and event["status"] != "proposed":
            raise MailRefused("only the person deletes a confirmed event")
        audit.emit("mail.event_deleted", tenant_id=tenant_id, event_id=event_id, added_by=actor)
        data["events"] = [e for e in data["events"] if e["event_id"] != event_id]
        _write(root(tenant_id) / "calendar.json", data)


def _check_url(tenant_id: str, url: str, local_allowed: bool) -> None:
    """Every address the request goes to, the first one and each redirect."""
    import urllib.parse

    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    local = local_allowed and host in ("127.0.0.1", "localhost")
    if parsed.scheme != "https" and not (local and parsed.scheme == "http"):
        raise MailRefused("a calendar address starts with https:// (or webcal://)")
    _allow_host(tenant_id, host)
    if local:
        return
    try:
        _public_addresses(host, parsed.port or 443)
    except (OSError, ValueError) as exc:
        if isinstance(exc, MailRefused):
            raise
        raise MailRefused("the calendar address could not be read") from None


def _public_addresses(host: str, port: int) -> list[str]:
    import ipaddress
    import socket

    found = list(dict.fromkeys(info[4][0].split("%")[0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    for text in found:
        address = ipaddress.ip_address(text)
        if address in ipaddress.ip_network("64:ff9b::/96"):  # a translator reaches the IPv4 address inside it
            address = ipaddress.ip_address(int(address) & 0xFFFFFFFF)
        if not address.is_global:
            raise MailRefused("a calendar address must not point into this computer or its local network")
    return found


def _fetch_ics(tenant_id: str, url: str) -> str:
    import http.client
    import socket
    import urllib.parse
    import urllib.request

    local = urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "localhost")

    class Redirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, message, headers, target):
            _check_url(tenant_id, target, local)
            return super().redirect_request(request, fp, code, message, headers, target)

    class Checked(http.client.HTTPSConnection):
        """Connects to an address that was checked in the same step: a name cannot change its answer in between."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = lambda where, *rest: socket.create_connection(
                (_public_addresses(*where)[0], where[1]), *rest)

    class Https(urllib.request.HTTPSHandler):
        def https_open(self, request):
            return self.do_open(Checked, request, context=self._context)

    _check_url(tenant_id, url, local)
    request = urllib.request.Request(url, headers={"User-Agent": "CorvinOS calendar"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), Redirects, Https).open(request, timeout=20) as answer:
            raw = answer.read(MAX_ICS + 1)
    except MailRefused:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise MailRefused("the calendar address could not be read") from None
    if len(raw) > MAX_ICS or b"BEGIN:VCALENDAR" not in raw[:2000]:
        raise MailRefused("that address does not return a calendar (.ics) of at most 5 MB")
    return raw.decode("utf-8", "replace")


def subscribe(tenant_id: str, name: str, url: str, actor: str) -> dict:
    """Read-only. The address is a secret (it opens the whole calendar), so it goes into the vault."""
    url = re.sub(r"(?i)^webcal://", "https://", url.strip())
    events = engine(tenant_id, "ics").parse(_fetch_ics(tenant_id, url))["events"]
    ident = uuid.uuid4().hex[:12]
    with _changing(tenant_id):
        data = calendar(tenant_id)
        if len(data["subscriptions"]) >= 12:
            raise MailRefused("twelve subscriptions is the limit")
        audit.emit("mail.calendar_subscribed", tenant_id=tenant_id, subscription_id=ident, added_by=actor)
        import urllib.parse

        _store_secret(tenant_id, _secret_key("CAL_URL", ident), url, urllib.parse.urlsplit(url).hostname or "")
        entry = {"id": ident, "name": " ".join(name.split())[:120] or "Subscribed calendar", "color": "#2fae7a",
                 "host": urllib.parse.urlsplit(url).hostname}
        data["subscriptions"].append(entry)
        _write(root(tenant_id) / "calendar.json", data)
    _subscribed[f"{tenant_id}:{ident}"] = (time.time(), events)
    return {**entry, "events": len(events)}


def unsubscribe(tenant_id: str, subscription_id: str, actor: str) -> None:
    with _changing(tenant_id):
        data = calendar(tenant_id)
        if not any(s["id"] == subscription_id for s in data["subscriptions"]):
            raise MailNotFound(subscription_id)
        audit.emit("mail.calendar_unsubscribed", tenant_id=tenant_id, subscription_id=subscription_id, added_by=actor)
        _forget_secret(tenant_id, _secret_key("CAL_URL", subscription_id))
        data["subscriptions"] = [s for s in data["subscriptions"] if s["id"] != subscription_id]
        _write(root(tenant_id) / "calendar.json", data)
    _subscribed.pop(f"{tenant_id}:{subscription_id}", None)


def events(tenant_id: str, first: str, last: str) -> dict:
    """Every appearance between two days (``last`` excluded), own and subscribed."""
    ics = engine(tenant_id, "ics")
    try:
        start = dt.datetime.fromisoformat(first[:10]).astimezone()
        end = dt.datetime.fromisoformat(last[:10]).astimezone()
    except (ValueError, TypeError):
        raise MailRefused("give from and to as 2026-12-31") from None
    if not dt.timedelta(0) < end - start <= dt.timedelta(days=400):
        raise MailRefused("the range is between one day and 400 days")
    data = calendar(tenant_id)
    out: list[dict] = []
    problems: list[str] = []

    spent = 0.0

    def add(event: dict, extra: dict) -> None:
        nonlocal spent
        if spent > VIEW_SECONDS:
            return
        began = time.monotonic()
        try:  # one odd event never takes the calendar down
            if ics.unreadable_rule(event):
                problems.append(f"{str(event.get('title', 'An event'))[:60]} repeats by a rule that is not supported; only its first day is shown")
            out.extend({**seen, **extra} for seen in ics.occurrences(event, start, end))
        except Exception:  # noqa: BLE001
            problems.append(f"{str(event.get('title', 'An event'))[:60]} cannot be shown")
        spent += time.monotonic() - began
        if spent > VIEW_SECONDS:
            problems.insert(0, "A calendar takes too long to work out; some events are missing")

    for event in data["events"]:
        # An editor changes the series, so every appearance carries where the series starts.
        add(event, {"series_start": event["start"], "series_end": event["end"]})
    for sub in data["subscriptions"]:
        key = f"{tenant_id}:{sub['id']}"
        cached = _subscribed.get(key)
        if cached is None or time.time() - cached[0] > 600:
            try:
                url = _secret(tenant_id, _secret_key("CAL_URL", sub["id"]), sub["host"])
                cached = _subscribed[key] = (time.time(), ics.parse(_fetch_ics(tenant_id, url))["events"], True)
            except Exception:  # noqa: BLE001 — remembered, so the next poll does not wait for it again
                cached = _subscribed[key] = (time.time(), cached[1] if cached else [], False)
        if not (len(cached) < 3 or cached[2]):
            problems.append(f"{sub['name']} could not be read")
        for number, event in enumerate(cached[1]):
            if not event.get("cancelled"):
                add({**event, "event_id": f"sub-{sub['id']}-{number}", "calendar_id": sub["id"], "status": "subscribed"}, {})
    out.sort(key=lambda e: (e["start"][:10], not e.get("all_day"), e["start"]))
    return {"events": out, "calendars": data["calendars"], "subscriptions": data["subscriptions"],
            "problems": problems[:10], "proposals": [e for e in data["events"] if e["status"] == "proposed"]}


def free_slots(tenant_id: str, first: str, last: str, minutes: int = 60, day_from: int = 9, day_to: int = 17) -> list[dict]:
    """Gaps of at least ``minutes`` on working days inside office hours; proposals and confirmed events both count."""
    found = events(tenant_id, first, last)["events"]
    busy = []
    for event in found:
        start = dt.datetime.fromisoformat(event["start"])
        end = dt.datetime.fromisoformat(event["end"])
        if event.get("all_day"):
            start, end = start.astimezone(), max(end, start + dt.timedelta(1)).astimezone()
        busy.append((start if start.tzinfo else start.astimezone(), end if end.tzinfo else end.astimezone()))
    day = dt.date.fromisoformat(first[:10])
    slots: list[dict] = []
    while day < dt.date.fromisoformat(last[:10]) and len(slots) < 40:
        if day.weekday() < 5:
            at = dt.datetime.combine(day, dt.time(day_from)).astimezone()
            closing = dt.datetime.combine(day, dt.time(min(day_to, 23))).astimezone()
            for start, end in sorted((s, e) for s, e in busy if e > at and s < closing) + [(closing, closing)]:
                if (start - at) >= dt.timedelta(minutes=minutes):
                    slots.append({"start": at.isoformat(), "end": start.isoformat()})
                at = max(at, end)
        day += dt.timedelta(1)
    return slots


def invite_draft(tenant_id: str, event_id: str, account_id: str | None, actor: str) -> dict:
    """A draft that invites the event's attendees; it is sent like any other mail."""
    event = next((e for e in calendar(tenant_id)["events"] if e["event_id"] == event_id), None)
    if event is None:
        raise MailNotFound(event_id)
    if not event["attendees"]:
        raise MailRefused("add attendees to the event first")
    record = _account(tenant_id, account_id or next((a["account_id"] for a in accounts(tenant_id)), ""))
    host_of = str((event.get("organizer") or {}).get("email") or "").lower()
    if host_of and host_of not in {a["email"].lower() for a in accounts(tenant_id)}:
        raise MailRefused("someone else organises this event; only they can invite to it")
    organizer = {"email": record["email"], "name": record["name"]}
    text = engine(tenant_id, "ics").build([{**event, "organizer": organizer}], "REQUEST")
    when = event["start"][:16].replace("T", " ")
    with _changing(tenant_id):
        data = calendar(tenant_id)
        for stored in data["events"]:
            if stored["event_id"] == event_id:
                stored["invited"] = True
        _write(root(tenant_id) / "calendar.json", data)
    return save_draft(tenant_id, {"account_id": record["account_id"], "from_agent": event.get("created_by") == "agent", "to": [a["email"] for a in event["attendees"]],
                                  "subject": f"Invitation: {event['title']} ({when})",
                                  "body": f"{event['title']}\n{when}\n{event['location']}\n\n{event['notes']}".strip(),
                                  "invite": {"ics": text, "method": "REQUEST"}}, actor)


def answer_invite(tenant_id: str, account_id: str, folder: str, uid: int, answer: str, actor: str, validity: int = 0) -> dict:
    """Accept puts the event into the calendar; either answer becomes a reply draft the person releases."""
    status = {"accept": "ACCEPTED", "tentative": "TENTATIVE", "decline": "DECLINED"}.get(answer)
    if status is None:
        raise MailRefused("answer is accept, tentative or decline")
    original = message(tenant_id, account_id, folder, uid, actor=actor, validity=validity)
    invite = original.get("invite")
    if not invite or not invite["events"]:
        raise MailRefused("this mail is not an invitation")
    if invite["method"] not in ("", "REQUEST", "PUBLISH") or invite["events"][0].get("cancelled"):
        raise MailRefused("this mail cancels or answers an event; there is nothing to accept")
    event = invite["events"][0]
    record = _account(tenant_id, account_id)
    organizer = _addresses(tenant_id, [(event.get("organizer") or {}).get("email")
                                       or next((p["email"] for p in original["from"]), "")])[0]  # before anything is stored
    event["attendees"] = [a for a in event.get("attendees", []) if _is_address(tenant_id, a.get("email"))]  # rooms, groups
    saved = None
    if answer != "decline":
        def organiser(e: dict) -> str:
            return str((e.get("organizer") or {}).get("email") or "").lower()

        # Whoever was invited knows the UID: it only replaces an event of the same organiser, never a newer one.
        mine = [e for e in calendar(tenant_id)["events"] if e["uid"] == event["uid"]
                and organiser(e) == organiser(event) and (organiser(e) or e.get("received"))]
        moved = event.get("recurrence_id")
        existing = next((e for e in mine if e.get("recurrence_id") == moved), None)
        if existing and existing.get("sequence", 0) > event.get("sequence", 0):
            raise MailRefused("your calendar already has a newer version of this event")
        series = next((e for e in mine if not e.get("recurrence_id") and e.get("rrule")), None)
        if moved and series:  # take that one day out of the series; the series itself stays as it is
            save_event(tenant_id, {"exdates": sorted({*series.get("exdates", []), moved})}, actor, series["event_id"])
        fields = {"location": "", "notes": "", "rrule": "", "rdates": [], "attendees": [], "all_day": False, "end": ""}
        fields.update({k: event[k] for k in _EVENT_FIELDS if k in event})
        fields["exdates"] = sorted({*event.get("exdates", []), *((existing or {}).get("exdates", []))})
        saved = save_event(tenant_id, fields, actor, existing["event_id"] if existing else None, received=True)
    reply = {**event, "attendees": [{"email": record["email"], "name": record["name"], "status": status}]}
    draft = save_draft(tenant_id, {
        "account_id": account_id, "to": [organizer],
        "subject": f"{status.title()}: {event.get('title', '')}",
        "body": f"I {'accept' if answer == 'accept' else 'tentatively accept' if answer == 'tentative' else 'decline'} "
                f"the invitation: {event.get('title', '')}.",
        "invite": {"ics": engine(tenant_id, "ics").build([reply], "REPLY"), "method": "REPLY"},
    }, actor)
    return {"event": saved, "draft": draft}

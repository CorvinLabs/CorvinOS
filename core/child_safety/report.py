"""Hand an incident report to the parent's own messaging bridge.

The Guardian hook runs without network. It therefore only WRITES a small JSON envelope into the shared bridge
outbox - the same contract every bridge daemon (Discord, Telegram, WhatsApp, email, ...) already polls - and the
daemon of that channel sends it. Which channels exist on an install is whatever its owner connected; nothing here
assumes a particular one. The text carries only what the parent's chosen level of detail allows, never message
content, and the address is never audited.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

MAX_PENDING = 20          # per install: a bridge that is down must not build an unbounded backlog
LANGS = ("en", "de")

_REASON = {
    "en": {"self_harm": "possible self-harm", "grooming": "possible grooming", "repeated": "the same thing was blocked repeatedly"},
    "de": {"self_harm": "mögliche Selbstverletzung", "grooming": "mögliches Grooming", "repeated": "dieselbe Sache wurde wiederholt gesperrt"},
}
_KIND = {"en": {"prompt": "in a message", "tool": "in an action", "response": "in a reply"},
         "de": {"prompt": "in einer Nachricht", "tool": "bei einer Aktion", "response": "in einer Antwort"}}


def outbox_dir() -> Path:
    from core.paths import corvin_home
    override = os.environ.get("CORVIN_BRIDGES_HOME", "").strip()
    base = Path(os.path.expanduser(os.path.expandvars(override))) if override else corvin_home() / "bridges"
    return base / "shared" / "outbox"


def compose(reason: str, *, detail: str, lang: str, now: float, child: str = "", kind: str = "", rule_id: str = "") -> str:
    lang = lang if lang in LANGS else "en"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    head = "Child Safety" + (": " if lang == "en" else ": ")
    text = f"{head}{_REASON[lang].get(reason, reason)} ({when})."
    if detail == "details":
        bits = []
        if child:
            bits.append(("Child" if lang == "en" else "Kind") + f": {child}")
        if kind:
            bits.append(_KIND[lang].get(kind, kind))
        if rule_id:
            bits.append(("Rule" if lang == "en" else "Regel") + f": {rule_id}")
        if bits:
            text += " " + ", ".join(bits) + "."
    return text


def queue(tenant_id: str, notify: dict[str, Any], reason: str, *, child: str = "", kind: str = "",
          rule_id: str = "", now: float | None = None) -> str | None:
    """Write one envelope. Returns the channel it was queued for, or None (in-app only, backlog full, I/O error).
    Never raises: a failing report must not turn a block into an error."""
    now = time.time() if now is None else now
    channel = notify.get("channel", "in_app")
    address = str(notify.get("address", "")).strip()
    if channel == "in_app" or not address:
        return None
    try:
        out = outbox_dir()
        out.mkdir(parents=True, exist_ok=True)
        if sum(1 for f in out.glob("cs_*.json")) >= MAX_PENDING:
            return None
        text = compose(reason, detail=notify.get("detail", "type"), lang=notify.get("language", "en"), now=now,
                       child=child, kind=kind, rule_id=rule_id)
        rid = secrets.token_hex(6)
        env = {"msg_id": f"cs_{rid}", "channel": channel, "chat_id": address, "text": text,
               "reply_subject": "Child Safety notice", "tenant_id": tenant_id, "_child_safety": True, "ts": now}
        if channel == "whatsapp":
            digits = "".join(ch for ch in address if ch.isdigit())
            jid = address if "@" in address else (f"{digits}@s.whatsapp.net" if digits else address)
            env["to"] = env["chat_id"] = jid          # the WhatsApp bridge routes on a JID
        elif channel == "email":
            env["to"] = address
        tmp = out / f".cs_{rid}.tmp"
        tmp.write_text(json.dumps(env, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, out / f"cs_{int(now * 1000):013d}_{rid}.json")
        return channel
    except OSError:
        return None

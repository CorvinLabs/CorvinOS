"""A small IMAP + SMTP server on 127.0.0.1 for the Mail tests: one mailbox, plain text, no TLS."""
from __future__ import annotations

import base64
import re
import socketserver
import threading

USER, PASSWORD = "me@example.test", "app-password-123"


class Mailbox:
    def __init__(self) -> None:
        self.folders: dict[str, list[dict]] = {"INBOX": [], "Sent": [], "Trash": [], "Archive": []}
        self.sent: list[tuple[list[str], bytes]] = []  # (envelope recipients, message)
        self.refuse: set[str] = set()
        self.next_uid = 1
        self.validity = 7

    def add(self, folder: str, raw: bytes, flags: tuple = ()) -> int:
        uid, self.next_uid = self.next_uid, self.next_uid + 1
        self.folders[folder].append({"uid": uid, "raw": raw, "flags": set(flags)})
        return uid


def _unquote(value: str) -> str:
    return value[1:-1] if value.startswith('"') and value.endswith('"') else value


class _Imap(socketserver.StreamRequestHandler):
    def say(self, line: str) -> None:
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self) -> None:  # noqa: C901
        box: Mailbox = self.server.box
        folder = "INBOX"
        self.say("* OK fake ready")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            literal = re.search(r"\{(\d+)\}$", text)
            payload = b""
            if literal:
                self.say("+ go on")
                payload = self.rfile.read(int(literal[1]))
                self.rfile.readline()
            tag, command, rest = (text.split(" ", 2) + ["", ""])[:3]
            command = command.upper()
            if command == "CAPABILITY":
                self.say("* CAPABILITY IMAP4rev1 MOVE")
            elif command == "LOGIN":
                user, password = (_unquote(p) for p in rest.split(" ", 1))
                if (user, password) != (USER, PASSWORD):
                    self.say(f"{tag} NO wrong password")
                    continue
            elif command == "LIST":
                for name, flag in (("INBOX", ""), ("Sent", "\\Sent"), ("Trash", "\\Trash"), ("Archive", "\\Archive")):
                    self.say(f'* LIST ({flag}) "/" "{name}"')
            elif command in ("SELECT", "EXAMINE"):
                folder = _unquote(rest)
                if folder not in box.folders:
                    self.say(f"{tag} NO no such folder")
                    continue
                self.say(f"* {len(box.folders[folder])} EXISTS")
                self.say(f"* OK [UIDVALIDITY {box.validity}] numbering")
            elif command == "APPEND":
                box.add(_unquote(rest.split(" ", 1)[0]), payload, ("\\Seen",))
            elif command == "UID":
                self.uid(box, folder, rest, payload)
            elif command == "FETCH":  # by position
                ids, _, what = rest.partition(" ")
                low, _, high = ids.partition(":")
                self.fetch(box.folders[folder][int(low) - 1:int(high or low)], what)
            elif command == "LOGOUT":
                self.say("* BYE")
                self.say(f"{tag} OK done")
                return
            self.say(f"{tag} OK done")

    def uid(self, box: Mailbox, folder: str, rest: str, payload: bytes) -> None:
        verb, args = (rest.split(" ", 1) + [""])[:2]
        verb = verb.upper()
        mails = box.folders[folder]
        if verb == "SEARCH":
            found = mails
            if "UNSEEN" in args:
                found = [m for m in found if "\\Seen" not in m["flags"]]
            if "TEXT" in args:
                needle = payload or _unquote(args.split("TEXT ", 1)[1]).encode()
                found = [m for m in found if needle.lower() in m["raw"].lower()]
            self.say("* SEARCH " + " ".join(str(m["uid"]) for m in found))
            return
        ids, _, what = args.partition(" ")
        wanted = [m for m in mails if str(m["uid"]) in ids.split(",")]
        if verb == "FETCH":
            self.fetch(wanted, what)
        elif verb == "STORE":
            for mail in wanted:
                flags = set(re.findall(r"\\\w+", what))
                mail["flags"] = mail["flags"] | flags if what.startswith("+") else mail["flags"] - flags
        elif verb in ("MOVE", "COPY"):
            for mail in wanted:
                box.add(_unquote(what), mail["raw"], tuple(mail["flags"]))
                if verb == "MOVE":
                    mails.remove(mail)

    def fetch(self, wanted: list, what: str) -> None:
        for number, mail in enumerate(wanted, 1):
                body = mail["raw"]
                key = "BODY[]"
                if "HEADER.FIELDS" in what:
                    body = mail["raw"].split(b"\r\n\r\n")[0] + b"\r\n\r\n"
                    key = "BODY[HEADER.FIELDS (FROM)]"
                head = f"* {number} FETCH (UID {mail['uid']} FLAGS ({' '.join(mail['flags'])}) {key} {{{len(body)}}}"
                self.wfile.write(head.encode() + b"\r\n" + body + b")\r\n")


class _Smtp(socketserver.StreamRequestHandler):
    def say(self, line: str) -> None:
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self) -> None:
        box: Mailbox = self.server.box
        recipients: list[str] = []
        self.say("220 fake ready")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").strip()
            upper = text.upper()
            if upper.startswith("EHLO"):
                self.say("250-fake")
                self.say("250-SMTPUTF8")
                self.say("250 AUTH PLAIN")
            elif upper.startswith("AUTH PLAIN"):
                parts = base64.b64decode(text.split(" ", 2)[2]).split(b"\0")
                self.say("235 ok" if parts[1:] == [USER.encode(), PASSWORD.encode()] else "535 no")
            elif upper.startswith("MAIL"):
                recipients = []
                self.say("250 ok")
            elif upper.startswith("RCPT"):
                address = re.search(r"<([^>]*)>", text)[1]
                if address in box.refuse:
                    self.say("550 no such user")
                else:
                    recipients.append(address)
                    self.say("250 ok")
            elif upper == "DATA":
                self.say("354 go on")
                data = b""
                while (chunk := self.rfile.readline()) not in (b".\r\n", b""):
                    data += chunk[1:] if chunk.startswith(b"..") else chunk
                box.sent.append((recipients, data))
                self.say("250 ok")
            elif upper == "QUIT":
                self.say("221 bye")
                return
            else:
                self.say("250 ok")


class FakeMail:
    """``with FakeMail() as server:`` then ``server.account()`` is the body of POST /mail/accounts."""

    def __enter__(self) -> "FakeMail":
        self.box = Mailbox()
        self._servers = []
        for handler in (_Imap, _Smtp):
            server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
            server.daemon_threads = True
            server.box = self.box
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self._servers.append(server)
        self.imap_port, self.smtp_port = (s.server_address[1] for s in self._servers)
        return self

    def __exit__(self, *exc) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()

    def account(self) -> dict:
        return {"provider": "custom", "email": USER, "password": PASSWORD, "name": "Me",
                "imap_host": "127.0.0.1", "imap_port": self.imap_port, "imap_security": "none",
                "smtp_host": "127.0.0.1", "smtp_port": self.smtp_port, "smtp_security": "none"}


if __name__ == "__main__":  # the browser test: one JSON line with the account form, then serve
    import json
    import time
    from email.message import EmailMessage

    with FakeMail() as server:
        for subject, text in (("Offer for Friday", "Hi,\ncould you send me the offer before Friday?\nAda"),
                              ("Lunch next week?", "Are you free on Tuesday at noon?\nAda")):
            mail = EmailMessage()
            mail["From"], mail["To"], mail["Subject"] = "Ada Example <ada@example.test>", USER, subject
            mail["Date"], mail["Message-ID"] = "Mon, 28 Dec 2026 10:00:00 +0100", f"<{server.box.next_uid}@example.test>"
            mail.set_content(text)
            server.box.add("INBOX", bytes(mail).replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        print(json.dumps(server.account()), flush=True)
        time.sleep(3600)

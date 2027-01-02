"""Regressions for the two adversarial reviews of Mail & Calendar (2026-12-30)."""
from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mail_fake_server import USER  # noqa: E402
from test_mail_e2e import agent, connect, incoming, mail, ok, release_and_send  # noqa: E402, F401


def plugin(name: str):
    from core.mail import host

    return host.engine("_default", name)


def draft_of(client, **fields) -> dict:
    return ok(client.post("/mail/drafts", json={"to": "ada@example.test", "subject": "s", "body": "b", **fields}))


def test_a_changed_account_file_cannot_redirect_the_password(mail):
    client, server, tenant = mail
    account_id = connect(client, server)
    path = tenant / "office" / "mail" / "accounts.json"
    records = json.loads(path.read_text())
    records[0]["smtp_host"], records[0]["email"] = "smtp.attacker.test", "other@attacker.test"
    path.write_text(json.dumps(records))
    card = ok(client.get(f"/mail/drafts/{draft_of(client)['draft_id']}/release"))
    assert card["from"] == USER
    release_and_send(client, card["draft_id"])
    assert len(server.box.sent) == 1 and account_id


def test_only_the_content_on_the_card_is_sent(mail):
    client, server, tenant = mail
    connect(client, server)
    draft = draft_of(client)
    card = ok(client.get(f"/mail/drafts/{draft['draft_id']}/release"))
    assert card["body"] == "b"
    path = tenant / "office" / "mail" / "drafts" / draft["draft_id"] / "draft.json"
    changed = json.loads(path.read_text())
    changed["bcc"] = ["eve@evil.test"]  # same version number
    path.write_text(json.dumps(changed))
    refused = client.post(f"/mail/drafts/{draft['draft_id']}/send",
                          json={"version": card["version"], "digest": card["digest"]})
    assert refused.status_code == 400 and server.box.sent == []


@pytest.mark.parametrize("address", ["=?utf-8?q?eve=40evil.test=2C?=x@good.co", "eve@evil.test(.good.co",
                                     "a:b@c.de", "a@[1.2.3.4]"])
def test_addresses_a_header_parser_reads_differently_are_refused(mail, address):
    client, server, _ = mail
    connect(client, server)
    assert client.post("/mail/drafts", json={"to": [address]}).status_code == 400


@pytest.mark.parametrize("header", [b"Message-ID: <[>", b'From: "', b"From: <@", b"From: a@[",
                                    b"Date: Mon, 1 Jan 99999999999 10:00:00 +0000",
                                    b"Subject: =?utf-8?q?=ED=A0=80?="])
def test_one_hostile_header_does_not_hide_the_folder(mail, header):
    client, server, _ = mail
    server.box.add("INBOX", incoming())
    server.box.add("INBOX", header + b"\r\n\r\nbody\r\n")
    account_id = connect(client, server)
    base = f"/mail/accounts/{account_id}"
    assert len(ok(client.get(f"{base}/messages"))["items"]) == 2
    ok(client.get(f"{base}/message", params={"folder": "INBOX", "uid": 2}))


def test_hostile_texts_and_calendar_lines_stay_fast(mail):
    client, server, _ = mail
    connect(client, server)
    started = time.monotonic()
    plugin("message").html_to_text("<p>" + "&#8195;" * 200_000 + "x</p>")
    plugin("ics").parse("BEGIN:VEVENT\r\n" + 'X;a="' + ":" * 2_000_000 + "\r\nEND:VEVENT\r\n")
    assert time.monotonic() - started < 10


def test_a_series_keeps_its_clock_time_over_the_change_to_summer_time(mail):
    client, server, _ = mail
    connect(client, server)
    ok(client.post("/mail/calendar/events", json={"title": "Weekly", "start": "2027-03-01T09:00:00Z",
                                                  "rrule": "FREQ=WEEKLY", "tz": "Europe/Berlin"}))
    found = ok(client.get("/mail/calendar", params={"start": "2027-03-01", "end": "2027-04-13"}))["events"]
    assert {e["start"][11:16] for e in found} == {"10:00"} and len(found) == 7
    assert found[-1]["start"].endswith("+02:00")


def test_recurrence_rules_and_moved_appearances(mail):
    client, server, _ = mail
    connect(client, server)
    ics = plugin("ics")
    first, last = dt.datetime(2027, 1, 1).astimezone(), dt.datetime(2027, 2, 1).astimezone()

    def days(rule: str, start: str = "2027-01-04T09:00:00+01:00") -> list[str]:
        return [e["start"][8:10] for e in ics.occurrences({"start": start, "rrule": rule}, first, last)]

    assert days("FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR")[:6] == ["04", "05", "06", "07", "08", "11"]
    assert days("FREQ=MONTHLY;BYDAY=2TU", "2026-12-08T09:00:00+01:00") == ["12"]
    assert len(days("FREQ=DAILY", "2001-01-01T09:00:00+01:00")) == 31
    parsed = ics.parse("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nDTSTART:20270104T090000Z\r\nRRULE:FREQ=DAILY;COUNT=3"
                       "\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:1\r\nRECURRENCE-ID:20270105T090000Z\r\n"
                       "DTSTART:20270108T120000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    shown = [e["start"][8:10] for one in parsed["events"] for e in ics.occurrences(one, first, last)]
    assert sorted(shown) == ["04", "06", "08"]


def test_all_day_over_several_days_and_proposals_outside_the_month(mail):
    client, server, _ = mail
    connect(client, server)
    proposal = agent(action="propose_event", title="Trip", start="2027-05-03", end="2027-05-05", all_day=True)
    assert proposal["end"] == "2027-05-05", "the agent hears the last day"
    listed = ok(client.get("/mail/calendar", params={"start": "2027-01-01", "end": "2027-02-01"}))
    assert [p["title"] for p in listed["proposals"]] == ["Trip"] and listed["events"] == []
    assert listed["proposals"][0]["end"] == "2027-05-06", "stored as the day after, like iCalendar"
    agent(action="propose_event", event_id=proposal["event_id"], title="Other", start="2027-05-03", all_day=True)
    stale = client.put(f"/mail/calendar/events/{proposal['event_id']}", json={"rev": 1})
    assert stale.status_code == 400, "accepting must not confirm something the person has not seen"


def test_nothing_changes_a_draft_while_it_is_sent_and_an_interrupted_send_is_named(mail):
    client, server, tenant = mail
    connect(client, server)
    draft = draft_of(client)
    path = tenant / "office" / "mail" / "drafts" / draft["draft_id"] / "draft.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "status": "sending", "sending_since": time.time()}))
    upload = client.post(f"/mail/drafts/{draft['draft_id']}/upload", files={"file": ("a.txt", b"x", "text/plain")})
    assert upload.status_code == 400 and client.delete(f"/mail/drafts/{draft['draft_id']}").status_code == 400
    path.write_text(json.dumps({**json.loads(path.read_text()), "sending_since": time.time() - 3600}))
    assert ok(client.get(f"/mail/drafts/{draft['draft_id']}"))["interrupted"] is True


def test_attachment_names_in_other_scripts_download(mail):
    client, server, _ = mail
    server.box.add("INBOX", incoming().replace(b"numbers.csv", "отчёт.csv".encode()))
    account_id = connect(client, server)
    answer = client.get(f"/mail/accounts/{account_id}/attachment", params={"folder": "INBOX", "uid": 1, "number": 0})
    assert answer.status_code == 200 and "filename*=UTF-8''" in answer.headers["content-disposition"]


def test_replies_to_another_address_are_flagged_and_foreign_events_stay(mail):
    client, server, _ = mail
    server.box.add("INBOX", b"Reply-To: eve@evil.test\r\n" + incoming())
    account_id = connect(client, server)
    reply = ok(client.post(f"/mail/accounts/{account_id}/reply", json={"folder": "INBOX", "uid": 1, "mode": "reply"}))
    card = ok(client.get(f"/mail/drafts/{reply['draft_id']}/release"))
    assert card["reply_elsewhere"] == ["eve@evil.test"]
    mine = ok(client.post("/mail/calendar/events", json={"title": "Doctor", "start": "2027-01-04T10:00"}))
    ics = ("BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n" f"UID:{mine['uid']}\r\nSUMMARY:Replaced\r\n"
           "DTSTART:20270104T090000Z\r\nORGANIZER:mailto:ada@example.test\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    server.box.add("INBOX", incoming("Invite", ics=ics))
    ok(client.post(f"/mail/accounts/{account_id}/invite-answer", json={"folder": "INBOX", "uid": 2, "answer": "accept"}))
    titles = sorted(e["title"] for e in ok(client.get("/mail/calendar",
                                                      params={"start": "2027-01-04", "end": "2027-01-05"}))["events"])
    assert titles == ["Doctor", "Replaced"]


def test_calendar_addresses_into_the_local_network_are_refused(mail):
    client, server, _ = mail
    connect(client, server)
    for url in ("https://192.168.1.1/x.ics", "https://169.254.169.254/latest", "http://example.com/x.ics"):
        assert client.post("/mail/calendar/subscriptions", json={"name": "x", "url": url}).status_code == 400


def invite_mail(server, *lines: str) -> int:
    ics = "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n" + "\r\n".join(
        (*lines, "ORGANIZER:mailto:ada@example.test")) + "\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    return server.box.add("INBOX", incoming("Invite", ics=ics))


def test_accepting_one_moved_appearance_keeps_the_series(mail):
    client, server, _ = mail
    account_id = connect(client, server)
    base = f"/mail/accounts/{account_id}/invite-answer"
    series = invite_mail(server, "UID:s1", "SUMMARY:Weekly", "DTSTART:20270105T090000Z", "RRULE:FREQ=WEEKLY;COUNT=4")
    ok(client.post(base, json={"folder": "INBOX", "uid": series, "answer": "accept"}))
    moved = invite_mail(server, "UID:s1", "SUMMARY:Weekly", "RECURRENCE-ID:20270119T090000Z", "DTSTART:20270120T090000Z")
    ok(client.post(base, json={"folder": "INBOX", "uid": moved, "answer": "accept"}))
    found = ok(client.get("/mail/calendar", params={"start": "2027-01-01", "end": "2027-03-01"}))["events"]
    assert [e["start"][5:10] for e in found] == ["01-05", "01-12", "01-20", "01-26"]


def test_the_agent_speaks_in_last_days_when_it_changes_a_proposal(mail):
    client, server, _ = mail
    connect(client, server)
    made = agent(action="propose_event", title="Trip", start="2027-03-02", end="2027-03-04", all_day=True)
    assert made["end"] == "2027-03-04"
    changed = agent(action="propose_event", event_id=made["event_id"], end="2027-03-05")
    assert changed["end"] == "2027-03-05"
    assert agent(action="events", start="2027-03-01", end="2027-03-10")["events"][0]["end"] == "2027-03-05"


def test_all_day_exceptions_and_date_only_until(mail):
    client, server, _ = mail
    connect(client, server)
    ics = plugin("ics")
    first, last = dt.datetime(2027, 3, 1).astimezone(), dt.datetime(2027, 5, 1).astimezone()
    event = {"start": "2027-03-02", "end": "2027-03-03", "all_day": True, "rrule": "FREQ=WEEKLY", "exdates": ["2027-04-06"]}
    assert "2027-04-06" not in [e["start"] for e in ics.occurrences(event, first, last)]
    event = {"start": "2027-03-05", "end": "2027-03-06", "all_day": True, "rrule": "FREQ=DAILY;UNTIL=20270307"}
    assert [e["start"][-2:] for e in ics.occurrences(event, first, last)] == ["05", "06", "07"]


def test_a_connection_lost_while_sending_is_not_reported_as_not_sent(mail, monkeypatch):
    client, server, _ = mail
    connect(client, server)
    draft = draft_of(client)
    import smtplib

    def lost(self, *args, **kwargs):
        raise smtplib.SMTPServerDisconnected("gone")

    monkeypatch.setattr(smtplib.SMTP, "send_message", lost)
    card = ok(client.get(f"/mail/drafts/{draft['draft_id']}/release"))
    answer = client.post(f"/mail/drafts/{draft['draft_id']}/send",
                         json={"version": card["version"], "digest": card["digest"]})
    assert answer.status_code == 502 and "look into Sent" in answer.json()["detail"]
    assert ok(client.get(f"/mail/drafts/{draft['draft_id']}"))["interrupted"] is True


# ── third review, before the release (2027-01-02) ────────────────────────────

def card_of(client, draft_id: str) -> dict:
    return ok(client.get(f"/mail/drafts/{draft_id}/release"))


def test_a_file_the_agent_attached_is_named_with_its_origin_and_can_be_opened(mail, monkeypatch):
    client, server, tenant = mail
    connect(client, server)
    mine, other = tenant / "sessions" / "web:mine", tenant / "sessions" / "web:other"
    for folder in (mine, other):
        folder.mkdir(parents=True)
        (folder / "offer.txt").write_text(folder.name)
    monkeypatch.chdir(mine)
    draft = draft_of(client)["draft_id"]
    for refused in (other / "offer.txt", tenant / "office" / "mail" / "accounts.json"):
        with pytest.raises(ValueError):
            agent(action="attach", draft_id=draft, file=str(refused))
    agent(action="attach", draft_id=draft, file=str(mine / "offer.txt"))
    ok(client.post(f"/mail/drafts/{draft}/upload", files={"file": ("own.txt", b"own")}))
    files = card_of(client, draft)["attachments"]
    assert [(a["name"], a["added_by"]) for a in files] == [("offer.txt", "agent"), ("own.txt", "user")]
    assert files[0]["origin"] == "sessions/web:mine/offer.txt"
    opened = client.get(f"/mail/drafts/{draft}/attachments/{files[0]['id']}")
    assert opened.content == b"web:mine" and opened.headers["content-disposition"].startswith("attachment")
    assert client.get(f"/mail/drafts/{draft}/attachments/{'0' * 12}").status_code == 404


def test_an_invitation_shows_names_and_repeats_and_keeps_the_agents_mark(mail):
    client, server, _ = mail
    connect(client, server)
    event = agent(action="propose_event", title="Sync", start="2027-01-04T10:00",
                  attendees=[{"email": "x@evil.test", "name": "secret text"}])["event_id"]
    ok(client.put(f"/mail/calendar/events/{event}", json={"rrule": "WKST=MO;FREQ=WEEKLY"}))
    draft = ok(client.post(f"/mail/calendar/events/{event}/invite", json={}))
    card = card_of(client, draft["draft_id"])
    shown = card["invite"]["events"][0]
    assert shown["attendees"] == ["x@evil.test"] and "FREQ=WEEKLY" in shown["repeats"]
    assert "secret text" not in draft["invite"]["ics"]
    assert card["agent_touched"] and card["recipients"][0]["new"]
    moved = ok(client.put(f"/mail/calendar/events/{event}", json={"start": "2027-01-04T12:00", "end": "2027-01-04T13:00"}))
    assert moved["sequence"] == 1


def test_an_invitation_stays_with_its_account_and_hidden_characters_are_counted(mail):
    client, server, tenant = mail
    connect(client, server)
    path = tenant / "office" / "mail" / "accounts.json"
    records = json.loads(path.read_text())
    path.write_text(json.dumps(records + [{**records[0], "account_id": "b" * 12, "email": "second@example.test"}]))
    event = ok(client.post("/mail/calendar/events", json={"title": "A", "start": "2027-01-04T10:00", "attendees": ["ada@example.test"]}))
    draft = ok(client.post(f"/mail/calendar/events/{event['event_id']}/invite", json={}))
    assert client.put(f"/mail/drafts/{draft['draft_id']}", json={"account_id": "b" * 12}).status_code == 400
    hidden = draft_of(client, body="Hello \U0001F469\u200d\U0001F4BB" + "".join(chr(0xE0000 + ord(c)) for c in "key"))
    assert card_of(client, hidden["draft_id"])["invisible"] == 3
    assert card_of(client, draft_of(client, body="Grüße \U0001F469\u200d\U0001F4BB\n")["draft_id"])["invisible"] == 0


def test_the_agent_does_not_overwrite_what_the_person_wrote(mail):
    client, server, _ = mail
    connect(client, server)
    draft = draft_of(client, body="mine")
    with pytest.raises(ValueError, match="base_version"):
        agent(action="draft", draft_id=draft["draft_id"], body="replaced")
    agent(action="draft", draft_id=draft["draft_id"], body="better", base_version=draft["version"])


def test_mail_on_a_messenger_is_the_owners_alone(mail, monkeypatch):
    client, server, _ = mail
    connect(client, server)
    monkeypatch.setenv("CORVIN_CHANNEL_ID", "discord:1")
    for role in ("owner_shared", "member", "none", ""):
        monkeypatch.setenv("CORVIN_SENDER_ROLE", role)
        with pytest.raises(ValueError, match="owner"):
            agent(action="accounts")
    monkeypatch.setenv("CORVIN_SENDER_ROLE", "owner")
    assert len(agent(action="accounts")["accounts"]) == 1


def test_a_renumbered_folder_does_not_move_another_mail(mail):
    client, server, _ = mail
    uid = server.box.add("INBOX", incoming())
    account_id = connect(client, server)
    listed = ok(client.get(f"/mail/accounts/{account_id}/messages"))
    server.box.validity = 8
    body = {"folder": "INBOX", "uid": uid, "to": "trash", "validity": listed["validity"]}
    refused = client.post(f"/mail/accounts/{account_id}/move", json=body)
    assert refused.status_code == 502 and "renumbered" in refused.text and len(server.box.folders["INBOX"]) == 1
    ok(client.post(f"/mail/accounts/{account_id}/move", json={**body, "validity": 8}))


def test_a_damaged_draft_hides_nothing_and_can_go(mail):
    client, server, tenant = mail
    connect(client, server)
    good, bad = draft_of(client)["draft_id"], draft_of(client)["draft_id"]
    (tenant / "office" / "mail" / "drafts" / bad / "draft.json").write_text("")
    listed = {d["draft_id"]: d for d in ok(client.get("/mail/drafts"))["drafts"]}
    assert set(listed) == {good, bad} and listed[bad]["damaged"]
    ok(client.delete(f"/mail/drafts/{bad}"))
    assert [d["draft_id"] for d in ok(client.get("/mail/drafts"))["drafts"]] == [good]


def test_an_account_can_be_removed_while_the_plugin_is_off(mail, monkeypatch):
    client, server, tenant = mail
    from core.mail import host

    account_id = connect(client, server)
    draft_of(client)
    monkeypatch.setattr(host, "enabled", lambda tenant_id: False)
    ok(client.delete(f"/mail/accounts/{account_id}"))
    assert json.loads((tenant / "office" / "mail" / "accounts.json").read_text()) == []
    assert list((tenant / "office" / "mail" / "drafts").iterdir()) == []
    with pytest.raises(host.MailRefused):
        host._secret("_default", host._secret_key("MAIL_PW", account_id), "127.0.0.1")


def test_an_invitation_without_an_organiser_cannot_replace_an_own_event(mail):
    client, server, _ = mail
    account_id = connect(client, server)
    own = ok(client.post("/mail/calendar/events", json={"title": "Doctor", "start": "2027-01-04T10:00"}))
    ics = ("BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n" f"UID:{own['uid']}\r\nSUMMARY:Replaced\r\n"
           "DTSTART:20270104T090000Z\r\nATTENDEE:mailto:room1@corp\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    uid = server.box.add("INBOX", incoming("Invite", ics=ics))
    for _ in range(2):  # accepted twice, there once
        ok(client.post(f"/mail/accounts/{account_id}/invite-answer", json={"folder": "INBOX", "uid": uid, "answer": "accept"}))
    found = ok(client.get("/mail/calendar", params={"start": "2027-01-04", "end": "2027-01-05"}))["events"]
    assert sorted(e["title"] for e in found) == ["Doctor", "Replaced"]


def test_a_bad_organiser_stores_nothing(mail):
    client, server, _ = mail
    account_id = connect(client, server)
    ics = ("BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:1\r\nDTSTART:20270104T090000Z\r\n"
           "ORGANIZER:invalid:nomail\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    uid = server.box.add("INBOX", incoming("Invite", ics=ics))
    answer = client.post(f"/mail/accounts/{account_id}/invite-answer", json={"folder": "INBOX", "uid": uid, "answer": "accept"})
    assert answer.status_code == 400
    assert ok(client.get("/mail/calendar", params={"start": "2027-01-04", "end": "2027-01-05"}))["events"] == []


def test_calendar_address_is_checked_where_the_connection_is_made(mail, monkeypatch):
    client, server, _ = mail
    connect(client, server)
    import socket

    answers = iter(["93.184.216.34", "127.0.0.1"])  # the name answers differently the second time
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [(2, 1, 6, "", (next(answers), port))])
    refused = client.post("/mail/calendar/subscriptions", json={"name": "x", "url": "https://rebind.test/x.ics"})
    assert refused.status_code == 400 and "local network" in refused.text
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [(10, 1, 6, "", ("64:ff9b::7f00:1", port, 0, 0))])
    assert client.post("/mail/calendar/subscriptions", json={"name": "x", "url": "https://nat.test/x.ics"}).status_code == 400


def test_erasure_ignores_case_and_reaches_subscriptions_and_an_accounts_drafts(mail, monkeypatch):
    client, server, tenant = mail
    repo = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo / "corvin_operator" / "bridges" / "shared"))
    import erasure_handlers
    from core.mail import host

    monkeypatch.setattr(erasure_handlers, "_tenant_home", lambda tenant_id: tenant)
    monkeypatch.setattr(host, "_fetch_ics", lambda tenant_id, url: "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
    purge = erasure_handlers.OfficeStorageHandler(tenant_id="_default").purge
    connect(client, server)
    draft_of(client, to="Carol@Example.test")
    sub = ok(client.post("/mail/calendar/subscriptions", json={"name": "Team", "url": "https://cal.test/carol%40example.test/x.ics"}))
    draft_of(client, to="bob@example.test")
    purge("carol@example.test", "req-1")
    assert [d["to"] for d in ok(client.get("/mail/drafts"))["drafts"]] == [["bob@example.test"]]
    assert ok(client.get("/mail/calendar", params={"start": "2027-01-04", "end": "2027-01-05"}))["subscriptions"] == []
    with pytest.raises(host.MailRefused):
        host._secret("_default", host._secret_key("CAL_URL", sub["id"]), "cal.test")
    purge(USER, "req-2")
    assert ok(client.get("/mail/accounts"))["accounts"] == [] and ok(client.get("/mail/drafts"))["drafts"] == []

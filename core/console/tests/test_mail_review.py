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

MAIL_SRC = Path("/home/shumway/projects/Corvin-Marketplace/plugins/buildin/media/mail/src")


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

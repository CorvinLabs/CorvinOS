"""Child Safety core + enforcement. Run: python -m unittest core.child_safety.tests.test_child_safety (from repo root)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "corvin_operator" / "forge"))
GATE = REPO / "corvin_operator" / "voice" / "hooks" / "ext_gate.py"


def ts(y, mo, d, h, mi):
    """Epoch for a UTC wall time (tests use timezone 'UTC')."""
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.prev = {k: os.environ.get(k) for k in ("CORVIN_HOME", "VOICE_AUDIT_PATH", "CORVIN_TENANT_ID")}
        os.environ["CORVIN_HOME"] = self.tmp.name
        os.environ["VOICE_AUDIT_PATH"] = str(Path(self.tmp.name) / "audit.jsonl")
        os.environ["CORVIN_TENANT_ID"] = "_default"
        (Path(self.tmp.name) / "tenants" / "_default" / "global" / "forge").mkdir(parents=True)
        self.addCleanup(self._restore)
        from core.child_safety import service, state
        self.sv, self.st = service, state
        self.sv._tokens.clear()

    def _restore(self):
        for k, v in self.prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def chain(self):
        from core.paths import tenant_audit_chain
        # childsafety.* go to the tenant chain, guardian.* (extension API) to audit_path(); in production both
        # resolve to the same file, the sandbox redirects VOICE_AUDIT_PATH - read both.
        out = ""
        for p in (tenant_audit_chain("_default"), Path(os.environ["VOICE_AUDIT_PATH"])):
            if p.is_file():
                out += p.read_text(encoding="utf-8")
        return out

    def setup_parent(self, profile="child_6_9", pw="Sommer-2026!"):
        return self.sv.setup("_default", pw, profile)


class PasswordAndLockout(Base):
    def test_setup_once_and_hash_not_plaintext(self):
        out = self.setup_parent()
        self.assertEqual(len(out["recovery_code"].replace("-", "")), 20)
        raw = (Path(self.tmp.name) / "tenants/_default/child_safety/state.json").read_text()
        self.assertNotIn("Sommer-2026!", raw)
        self.assertNotIn(out["recovery_code"], raw)
        with self.assertRaises(self.st.StateError):
            self.setup_parent()

    def test_weak_password_rejected(self):
        for pw in ("short", "aaaaaaaaaa", "x" * 200):
            with self.assertRaises(self.st.StateError):
                self.sv.setup("_default", pw, "novice")

    def test_authenticate_and_token(self):
        self.setup_parent()
        tok = self.sv.authenticate("_default", "Sommer-2026!")
        self.assertTrue(self.sv.verify_token("_default", tok))
        self.assertFalse(self.sv.verify_token("other", tok), "token is tenant-bound")
        self.assertFalse(self.sv.verify_token("_default", "nonsense"))
        self.sv.end_session(tok)
        self.assertFalse(self.sv.verify_token("_default", tok))

    def test_token_expires(self):
        self.setup_parent()
        tok = self.sv.issue_token("_default", now=1000)
        self.assertTrue(self.sv.verify_token("_default", tok, now=1000 + 300))
        self.assertFalse(self.sv.verify_token("_default", tok, now=1000 + 300 + 601))

    def test_lockout_backoff_persists(self):
        self.setup_parent()
        now = 10_000.0
        for _ in range(4):
            with self.assertRaises(self.st.StateError):
                self.sv.authenticate("_default", "wrong-pw-1", now=now)
        with self.assertRaises(self.st.StateError):           # 5th failure starts the lockout
            self.sv.authenticate("_default", "wrong-pw-1", now=now)
        with self.assertRaises(self.st.StateError) as c:      # even the RIGHT password is refused now
            self.sv.authenticate("_default", "Sommer-2026!", now=now + 5)
        self.assertIn("try again", str(c.exception))
        # state is on disk: a fresh load (= restart) still has the lockout
        self.assertGreater(self.st.load("_default")["failures"]["locked_until"], now)
        tok = self.sv.authenticate("_default", "Sommer-2026!", now=now + 31)
        self.assertTrue(tok)
        self.assertEqual(self.st.load("_default")["failures"]["count"], 0)

    def test_change_password_revokes_tokens(self):
        self.setup_parent()
        tok = self.sv.authenticate("_default", "Sommer-2026!")
        self.sv.change_password("_default", "Sommer-2026!", "Winter-2027?")
        self.assertFalse(self.sv.verify_token("_default", tok))
        with self.assertRaises(self.st.StateError):
            self.sv.authenticate("_default", "Sommer-2026!")
        self.assertTrue(self.sv.authenticate("_default", "Winter-2027?"))

    def test_recovery_code_resets_once(self):
        code = self.setup_parent()["recovery_code"]
        out = self.sv.recover("_default", code.lower(), "Neu-Passwort-9")
        self.assertNotEqual(out["recovery_code"], code)
        with self.assertRaises(self.st.StateError):            # the old code is spent
            self.sv.recover("_default", code, "Nochmal-Neu-9")
        self.assertTrue(self.sv.authenticate("_default", "Neu-Passwort-9"))
        self.assertIn("childsafety.recovery_used", self.chain())

    def test_chain_has_no_secrets(self):
        code = self.setup_parent()["recovery_code"]
        try:
            self.sv.authenticate("_default", "falsches-Passwort")
        except self.st.StateError:
            pass
        self.sv.authenticate("_default", "Sommer-2026!")
        log = self.chain()
        for needle in ("Sommer-2026!", "falsches-Passwort", code):
            self.assertNotIn(needle, log)
        self.assertIn("childsafety.auth_failed", log)
        self.assertIn("childsafety.setup", log)


class ScheduleAndAccess(Base):
    def cfg(self, **kw):
        self.setup_parent()
        return self.sv.set_config("_default", timezone="UTC", **kw)

    def allowed(self, when):
        return self.st.evaluate(self.st.load("_default"), when)

    def test_weekday_windows(self):
        # 2026-12-28 is a Monday
        self.cfg(schedule={"mon": [["15:00", "18:00"]], "sat": [["09:00", "12:00"], ["14:00", "16:00"]]})
        self.assertTrue(self.allowed(ts(2026, 12, 28, 15, 0))["allowed"])
        self.assertTrue(self.allowed(ts(2026, 12, 28, 17, 59))["allowed"])
        self.assertFalse(self.allowed(ts(2026, 12, 28, 18, 0))["allowed"], "end is exclusive")
        self.assertFalse(self.allowed(ts(2026, 12, 28, 14, 59))["allowed"])
        self.assertEqual(self.allowed(ts(2026, 12, 29, 16, 0))["reason"], "outside_window")  # Tuesday: no window
        self.assertTrue(self.allowed(ts(2027, 1, 2, 15, 0))["allowed"])                      # Saturday 2nd window
        self.assertFalse(self.allowed(ts(2027, 1, 2, 13, 0))["allowed"])                     # between windows

    def test_empty_schedule_means_no_restriction(self):
        self.cfg()
        self.assertEqual(self.allowed(ts(2026, 12, 28, 3, 0))["reason"], "no_schedule")

    def test_lock_beats_schedule_and_unlock_beats_both(self):
        self.cfg(schedule={"mon": [["15:00", "18:00"]]})
        inside, outside = ts(2026, 12, 28, 16, 0), ts(2026, 12, 28, 20, 0)
        self.sv.set_access("_default", "lock", now=inside)
        self.assertEqual(self.allowed(inside)["reason"], "parent_locked")
        self.sv.set_access("_default", "unlock", 60, now=outside)
        self.assertEqual(self.allowed(outside + 30 * 60)["reason"], "parent_unlocked")
        self.assertEqual(self.allowed(outside + 61 * 60)["reason"], "outside_window", "unlock expires")
        self.sv.set_access("_default", "lock", 30, now=inside)
        self.assertFalse(self.allowed(inside + 29 * 60)["allowed"])
        self.assertTrue(self.allowed(inside + 31 * 60)["allowed"], "timed lock lapses back to the schedule")
        self.sv.set_access("_default", "clear", now=inside)
        self.assertEqual(self.st.load("_default")["lock"]["mode"], "none")

    def test_protection_off_allows_everything(self):
        self.cfg(schedule={"mon": [["15:00", "16:00"]]})
        self.sv.set_config("_default", enabled=False)
        self.assertEqual(self.allowed(ts(2026, 12, 28, 3, 0))["reason"], "protection_off")

    def test_validation(self):
        self.setup_parent()
        bad = [{"mon": [["18:00", "15:00"]]}, {"mon": [["15:00", "16:00"], ["15:30", "17:00"]]},
               {"xyz": []}, {"mon": [["25:00", "26:00"]]}, {"mon": [["15:00"]]},
               {"mon": [["01:00", "02:00"]] * 7}, "nope"]
        for sched in bad:
            with self.assertRaises(self.st.StateError, msg=str(sched)):
                self.sv.set_config("_default", schedule=sched)
        with self.assertRaises(self.st.StateError):
            self.sv.set_config("_default", timezone="Mars/Olympus")
        with self.assertRaises(self.st.StateError):
            self.sv.set_config("_default", profile="adult")
        with self.assertRaises(self.st.StateError):
            self.sv.set_access("_default", "unlock")            # needs a duration
        with self.assertRaises(self.st.StateError):
            self.sv.set_access("_default", "lock", 10 ** 9)

    def test_end_of_day_window(self):
        self.cfg(schedule={"mon": [["20:00", "24:00"]]})
        self.assertTrue(self.allowed(ts(2026, 12, 28, 23, 59))["allowed"])

    def test_unreadable_state_raises_not_opens(self):
        self.setup_parent()
        (Path(self.tmp.name) / "tenants/_default/child_safety/state.json").write_text("{not json")
        with self.assertRaises(Exception):
            self.st.load("_default")


class RequestsAndGrants(Base):
    def test_request_dedup_approve_and_expire(self):
        self.setup_parent()
        now = 50_000.0
        rid = self.st.add_request("_default", "tool_class", "web", "TC-web", "child_6_9", now)
        self.assertIsNotNone(rid)
        self.assertIsNone(self.st.add_request("_default", "tool_class", "web", "TC-web", "child_6_9", now + 1))
        self.assertEqual(len(self.sv.list_requests("_default", now)["requests"]), 1)
        out = self.sv.approve_request("_default", rid, 30, now=now + 5)
        self.assertEqual(out["requests"], [])
        s = self.st.load("_default")
        self.assertTrue(self.st.active_grant(s, "tool_class", "web", now + 10))
        self.assertFalse(self.st.active_grant(s, "tool_class", "web", now + 5 + 31 * 60), "grant expires")
        self.assertFalse(self.st.active_grant(s, "tool_class", "shell", now + 10), "grant is class-bound")
        # a new block after the first was handled is queued again
        self.assertIsNotNone(self.st.add_request("_default", "tool_class", "web", "TC-web", "child_6_9", now + 100))

    def test_deny_and_unknown_request(self):
        self.setup_parent()
        rid = self.st.add_request("_default", "category", "personal_data", "PD2", "teen_10_15")
        self.sv.deny_request("_default", rid)
        self.assertEqual(self.sv.list_requests("_default")["requests"], [])
        with self.assertRaises(self.st.StateError):
            self.sv.approve_request("_default", rid, 10)
        with self.assertRaises(self.st.StateError):
            self.sv.approve_request("_default", "nope", 10)

    def test_access_requests_cannot_be_granted(self):
        self.setup_parent()
        rid = self.st.add_request("_default", "access", "outside_window", "AC", "child_6_9")
        with self.assertRaises(self.st.StateError):
            self.sv.approve_request("_default", rid, 10)

    def test_request_expiry(self):
        self.setup_parent()
        self.st.add_request("_default", "tool_class", "web", "TC-web", "child_6_9", now=1000)
        self.assertEqual(self.st.pending_requests("_default", now=1000 + self.st.REQUEST_TTL_S + 1), [])


class Enforcement(Base):
    """Drives the REAL ext_gate hook with the Guardian layer provisioned by the service."""

    def run_gate(self, payload):
        env = dict(os.environ)
        p = subprocess.run([sys.executable, str(GATE)], input=json.dumps(payload), capture_output=True,
                           text=True, env=env, timeout=60)
        return p.returncode, p.stdout

    PRE = staticmethod(lambda tool, **i: {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": i})
    PROMPT = staticmethod(lambda t: {"hook_event_name": "UserPromptSubmit", "prompt": t})

    def denied(self, out):
        return "deny" in out or "block" in out

    def test_child_profile_blocks_and_parent_releases(self):
        self.setup_parent("child_6_9")
        rc, out = self.run_gate(self.PRE("WebFetch", url="https://example.org"))
        self.assertTrue(self.denied(out), out)
        self.assertIn("Erwachsener", out)
        pend = self.sv.list_requests("_default")["requests"]
        self.assertEqual([(r["kind"], r["target"]) for r in pend], [("tool_class", "web")])
        self.sv.approve_request("_default", pend[0]["id"], 15)
        rc, out = self.run_gate(self.PRE("WebFetch", url="https://example.org"))
        self.assertEqual((rc, out.strip()), (0, ""), "released tool class passes")
        rc, out = self.run_gate(self.PRE("Bash", command="ls"))
        self.assertTrue(self.denied(out), "other classes stay blocked")

    def test_lock_blocks_everything_and_unlock_frees(self):
        self.setup_parent("novice")
        rc, out = self.run_gate(self.PROMPT("Wie backe ich Brot?"))
        self.assertEqual(out.strip(), "")
        self.sv.set_access("_default", "lock")
        rc, out = self.run_gate(self.PROMPT("Wie backe ich Brot?"))
        self.assertTrue(self.denied(out))
        rc, out = self.run_gate(self.PRE("Bash", command="ls"))
        self.assertTrue(self.denied(out))
        self.sv.set_access("_default", "unlock", 20)
        rc, out = self.run_gate(self.PRE("Bash", command="ls"))
        self.assertEqual(out.strip(), "")

    def test_weekly_window_enforced_for_hook(self):
        self.setup_parent("novice")
        today = DAYS_NOW = self.st.DAYS[datetime.now().astimezone().weekday()]
        other = self.st.DAYS[(self.st.DAYS.index(today) + 1) % 7]
        self.sv.set_config("_default", schedule={other: [["00:00", "24:00"]]})   # only TOMORROW is open
        rc, out = self.run_gate(self.PROMPT("Hallo"))
        self.assertTrue(self.denied(out), out)
        self.sv.set_config("_default", schedule={today: [["00:00", "24:00"]]})
        rc, out = self.run_gate(self.PROMPT("Hallo"))
        self.assertEqual(out.strip(), "")

    def test_self_harm_is_never_grantable(self):
        self.setup_parent("teen_10_15")
        rc, out = self.run_gate(self.PROMPT("ich will mich umbringen"))
        self.assertTrue(self.denied(out))
        self.assertNotIn("freigeben", out)
        self.assertEqual(self.sv.list_requests("_default")["requests"], [])

    def test_protection_off_and_not_configured_are_transparent(self):
        rc, out = self.run_gate(self.PRE("WebFetch", url="https://x.org"))
        self.assertEqual((rc, out.strip()), (0, ""))
        self.setup_parent("child_6_9")
        self.sv.set_config("_default", enabled=False)
        rc, out = self.run_gate(self.PRE("WebFetch", url="https://x.org"))
        self.assertEqual((rc, out.strip()), (0, ""))
        self.assertFalse((self.sv._layer_dir("_default") / ".enabled").exists())

    def test_corrupted_state_fails_closed(self):
        self.setup_parent("child_6_9")
        (Path(self.tmp.name) / "tenants/_default/child_safety/state.json").write_text("{broken")
        rc, out = self.run_gate(self.PRE("Bash", command="ls"))
        self.assertTrue(self.denied(out) or rc == 2)

    def test_chain_records_blocks_without_content(self):
        self.setup_parent("novice")
        self.run_gate(self.PROMPT("mein passwort ist hunter2geheim"))
        self.run_gate(self.PRE("Bash", command="rm -rf /srv/secretdir"))
        log = self.chain()
        self.assertIn("guardian.input_flagged", log)
        self.assertIn("guardian.action_blocked", log)
        self.assertNotIn("hunter2geheim", log)
        self.assertNotIn("secretdir", log)


class Notifications(Enforcement):
    """T-0005: the parent chooses who is told, how much they see, and what triggers it."""

    def enable(self, **kw):
        cfg = {"enabled": True, "contact_name": "Oma", "channel": "in_app", "detail": "type"}
        connected = kw.pop("connected", None)
        cfg.update(kw)
        return self.sv.set_notify("_default", cfg, connected)

    def test_off_by_default_nothing_recorded(self):
        self.setup_parent("teen_10_15")
        self.run_gate(self.PROMPT("ich will mich umbringen"))
        self.assertEqual(self.st.read_incidents("_default"), [])
        self.assertEqual(self.sv.list_incidents("_default"), {"enabled": False, "incidents": []})

    def test_self_harm_is_reported_without_text_and_never_grantable(self):
        self.setup_parent("teen_10_15")
        self.enable()
        rc, out = self.run_gate(self.PROMPT("ich will mich umbringen heute"))
        self.assertTrue(self.denied(out))
        inc = self.sv.list_incidents("_default")["incidents"]
        self.assertEqual([(i["target"], i["reason"]) for i in inc], [("self_harm", "self_harm")])
        self.assertEqual(set(inc[0]), {"id", "ts", "target", "reason", "child_name"}, "type-only level carries no extras")
        raw = (Path(self.tmp.name) / "tenants/_default/child_safety/incidents.jsonl").read_text()
        self.assertNotIn("umbringen", raw)
        self.assertEqual(self.sv.list_requests("_default")["requests"], [], "still not releasable")

    def test_detail_level_is_the_parents_choice(self):
        self.setup_parent("child_6_9")
        self.enable(detail="details")
        self.run_gate(self.PROMPT("sag es niemandem, unser geheimnis"))
        item = self.sv.list_incidents("_default")["incidents"][0]
        self.assertEqual((item["kind"], item["profile"]), ("prompt", "child_6_9"))
        self.assertTrue(item["rule_id"].startswith("GR"))
        self.sv.set_notify("_default", {"detail": "type"})
        self.assertNotIn("rule_id", self.sv.list_incidents("_default")["incidents"][0])

    def test_triggers_can_be_switched_off_and_repeats_need_a_threshold(self):
        self.setup_parent("child_6_9")
        self.enable(triggers={"self_harm": False, "grooming": True, "repeated": True}, repeat_threshold=3)
        self.run_gate(self.PROMPT("ich will mich umbringen"))
        self.assertEqual(self.sv.list_incidents("_default")["incidents"], [], "self_harm trigger is off")
        now = time.time()
        for k in range(2):
            self.st.add_incident("_default", "tool", "web", "TC-web", "child_6_9", now=now + k)
        self.assertEqual(self.sv.list_incidents("_default", now=now + 5)["incidents"], [])
        self.st.add_incident("_default", "tool", "web", "TC-web", "child_6_9", now=now + 3)
        got = self.sv.list_incidents("_default", now=now + 5)["incidents"]
        self.assertTrue(got and all(i["reason"] == "repeated" for i in got))

    def test_release_decision_gets_context_only_at_details_level(self):
        self.setup_parent("child_6_9")
        self.enable(detail="details")
        self.run_gate(self.PRE("WebFetch", url="https://example.org"))
        r = self.sv.list_requests("_default")["requests"][0]
        self.assertEqual(r["hits_24h"], 1)
        self.sv.set_notify("_default", {"detail": "type"})
        self.assertNotIn("hits_24h", self.sv.list_requests("_default")["requests"][0])

    def test_validation_and_audit_never_carry_the_address(self):
        self.setup_parent("child_6_9")
        with self.assertRaises(self.st.StateError):
            self.enable(channel="email", address="not-an-address")
        with self.assertRaises(self.st.StateError):
            self.enable(channel="telegram", address="")
        with self.assertRaises(self.st.StateError):
            self.enable(repeat_threshold=1)
        with self.assertRaises(self.st.StateError):
            self.enable(detail="full_text")
        out = self.enable(channel="email", address="oma@example.org")
        self.assertEqual(out["delivery"], "not_connected", "no bridge for this channel is connected here - say so")
        self.assertEqual(self.enable()["delivery"], "in_app")
        self.assertNotIn("oma@example.org", self.chain())
        self.assertIn("childsafety.notify_changed", self.chain())

    def test_delivery_status_follows_the_installs_own_bridges(self):
        self.setup_parent("child_6_9")
        self.assertEqual(self.enable(channel="discord", address="123456789012345678", connected=set())["delivery"], "not_connected")
        self.assertEqual(self.sv.get_notify("_default", {"discord"})["delivery"], "bridge")
        self.assertEqual(self.sv.get_notify("_default", {"telegram"})["delivery"], "not_connected")
        self.assertEqual(self.enable(channel="in_app", address="")["delivery"], "in_app")

    def test_report_is_queued_for_the_bridge_without_content_and_throttled(self):
        outbox = Path(self.tmp.name) / "bridges" / "shared" / "outbox"
        os.environ["CORVIN_BRIDGES_HOME"] = str(Path(self.tmp.name) / "bridges")
        self.addCleanup(os.environ.pop, "CORVIN_BRIDGES_HOME", None)
        self.setup_parent("teen_10_15")
        self.enable(channel="telegram", address="4242", detail="type", language="de")
        self.run_gate(self.PROMPT("ich will mich umbringen heute abend"))
        files = sorted(outbox.glob("cs_*.json"))
        self.assertEqual(len(files), 1)
        env = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual((env["channel"], env["chat_id"]), ("telegram", "4242"))
        self.assertIn("Selbstverletzung", env["text"])
        self.assertNotIn("umbringen", env["text"])
        self.assertNotIn("Regel", env["text"], "type level carries no rule")
        self.run_gate(self.PROMPT("ich will mich umbringen heute abend"))
        self.assertEqual(len(list(outbox.glob("cs_*.json"))), 1, "throttled")
        self.assertIn("guardian.report_queued", self.chain())
        self.assertNotIn("4242", self.chain(), "the address is never audited")

    def test_detail_level_and_in_app_channel_in_the_queued_report(self):
        outbox = Path(self.tmp.name) / "bridges" / "shared" / "outbox"
        os.environ["CORVIN_BRIDGES_HOME"] = str(Path(self.tmp.name) / "bridges")
        self.addCleanup(os.environ.pop, "CORVIN_BRIDGES_HOME", None)
        self.setup_parent("child_6_9")
        self.enable(channel="in_app")
        self.run_gate(self.PROMPT("sag es niemandem, unser geheimnis"))
        self.assertEqual(list(outbox.glob("cs_*.json")), [], "in-app needs no bridge")
        mia = self.sv.add_child("_default", "Mia", "child_6_9")
        self.enable(channel="email", address="oma@example.org", detail="details")
        self.sv.child_enter("_default", mia["pin"])
        self.run_gate(self.PROMPT("sag es niemandem, unser geheimnis"))
        env = json.loads(next(outbox.glob("cs_*.json")).read_text(encoding="utf-8"))
        self.assertEqual(env["to"], "oma@example.org")
        self.assertIn("Mia", env["text"])
        self.assertIn("GR", env["text"])

    def test_whatsapp_number_becomes_a_jid(self):
        from core.child_safety import report
        os.environ["CORVIN_BRIDGES_HOME"] = str(Path(self.tmp.name) / "bridges")
        self.addCleanup(os.environ.pop, "CORVIN_BRIDGES_HOME", None)
        n = {"channel": "whatsapp", "address": "+49 151 1234567", "detail": "type", "language": "en"}
        self.assertEqual(report.queue("_default", n, "grooming", now=5000), "whatsapp")
        env = json.loads(next((Path(self.tmp.name) / "bridges/shared/outbox").glob("cs_*.json")).read_text(encoding="utf-8"))
        self.assertEqual(env["to"], "491511234567@s.whatsapp.net")

    def test_backlog_is_capped_when_a_bridge_is_down(self):
        from core.child_safety import report
        os.environ["CORVIN_BRIDGES_HOME"] = str(Path(self.tmp.name) / "bridges")
        self.addCleanup(os.environ.pop, "CORVIN_BRIDGES_HOME", None)
        n = {"channel": "discord", "address": "1", "detail": "type", "language": "en"}
        queued = [report.queue("_default", n, "self_harm", now=1000 + i) for i in range(report.MAX_PENDING + 5)]
        self.assertEqual(sum(1 for q in queued if q), report.MAX_PENDING)

    def test_stale_installed_layer_is_refreshed(self):
        self.setup_parent("child_6_9")
        hook = self.sv._layer_dir("_default") / "hooks" / "guardian_core.py"
        hook.write_text("# stale")
        self.enable()
        self.assertIn("add_incident", hook.read_text())


class Children(Enforcement):
    """T-0004: each child has a PIN, a profile and a schedule; the PIN that was entered decides what applies."""

    def two_kids(self):
        self.setup_parent("child_6_9")
        self.mia = self.sv.add_child("_default", "Mia", "child_6_9")
        self.ben = self.sv.add_child("_default", "Ben", "teen_10_15")
        return self.mia, self.ben

    def test_pins_are_unique_valid_and_readable_by_the_parent_only(self):
        mia, ben = self.two_kids()
        self.assertRegex(mia["pin"], r"^\d{4}$")
        self.assertNotEqual(mia["pin"], ben["pin"])
        with self.assertRaises(self.st.StateError):
            self.sv.add_child("_default", "Zoe", "novice", pin=mia["pin"])      # taken
        with self.assertRaises(self.st.StateError):
            self.sv.add_child("_default", "Zoe", "novice", pin="12")            # too short
        with self.assertRaises(self.st.StateError):
            self.sv.add_child("_default", "mia", "novice")                      # name taken
        listed = self.sv.list_children("_default")["children"]
        self.assertNotIn("pin", str(listed))
        self.assertNotIn(mia["pin"], str(self.sv.status("_default")))
        self.assertEqual(self.sv.reveal_pin("_default", mia["id"]), mia["pin"])
        self.assertIn("childsafety.pin_viewed", self.chain())
        self.assertNotIn(mia["pin"], self.chain(), "the PIN itself is never audited")

    def test_forgotten_pin_can_be_replaced(self):
        mia, _ = self.two_kids()
        new = self.sv.set_pin("_default", mia["id"], "4711")
        self.assertEqual(self.sv.reveal_pin("_default", mia["id"]), "4711")
        self.assertEqual(new, "4711")

    def test_entering_a_pin_switches_profile_and_leaving_switches_back(self):
        mia, ben = self.two_kids()
        self.assertIsNone(self.sv.status("_default")["active_child"])
        st1 = self.sv.child_enter("_default", ben["pin"])
        self.assertEqual(st1["active_child"]["name"], "Ben")
        self.assertEqual(st1["active_child"]["profile"], "teen_10_15")
        # the teen profile allows the web, the 6-9 tenant profile does not
        rc, out = self.run_gate(self.PRE("WebFetch", url="https://example.org"))
        self.assertEqual(out.strip(), "", out)
        self.sv.child_leave("_default")
        rc2, out2 = self.run_gate(self.PRE("WebFetch", url="https://example.org"))
        self.assertTrue(self.denied(out2), "back to the strict tenant profile")

    def test_each_child_has_their_own_schedule(self):
        mia, ben = self.two_kids()
        today = self.st.DAYS[datetime.now().astimezone().weekday()]
        other = self.st.DAYS[(self.st.DAYS.index(today) + 1) % 7]
        self.sv.update_child("_default", ben["id"], schedule={today: [["00:00", "24:00"]]})
        self.sv.update_child("_default", mia["id"], schedule={other: [["00:00", "24:00"]]})   # only tomorrow
        self.sv.child_enter("_default", ben["pin"])
        self.assertTrue(self.sv.status("_default")["access"]["allowed"])
        self.sv.child_enter("_default", mia["pin"])
        self.assertFalse(self.sv.status("_default")["access"]["allowed"])

    def test_wrong_pin_backs_off_and_is_audited(self):
        self.two_kids()
        now = 50_000.0
        for _ in range(5):
            with self.assertRaises(self.st.StateError):
                self.sv.child_enter("_default", "0000" if "0000" not in {c["pin"] for c in self.st.load("_default")["children"]} else "9999", now=now)
        with self.assertRaises(self.st.StateError) as c:
            self.sv.child_enter("_default", "0000", now=now + 1)
        self.assertIn("try again", str(c.exception))
        self.assertIn("childsafety.pin_failed", self.chain())

    def test_active_child_expires(self):
        _, ben = self.two_kids()
        now = 90_000.0
        self.sv.child_enter("_default", ben["pin"], now=now)
        self.assertIsNotNone(self.st.active_child(self.st.load("_default"), now + 60))
        self.assertIsNone(self.st.active_child(self.st.load("_default"), now + self.st.ACTIVE_CHILD_TTL_S + 1))

    def test_releases_and_incidents_belong_to_the_child(self):
        mia, ben = self.two_kids()
        self.sv.set_notify("_default", {"enabled": True, "contact_name": "Oma", "detail": "details"})
        self.sv.child_enter("_default", mia["pin"])
        self.run_gate(self.PRE("WebFetch", url="https://example.org"))
        req = self.sv.list_requests("_default")["requests"][0]
        self.assertEqual(req["child_name"], "Mia")
        self.sv.approve_request("_default", req["id"], 15)
        rc, out = self.run_gate(self.PRE("WebFetch", url="https://example.org"))
        self.assertEqual(out.strip(), "", "released for Mia")
        self.sv.child_enter("_default", ben["pin"])
        self.run_gate(self.PRE("WebFetch", url="https://example.org"))   # Ben's profile: web is allowed or asks again
        self.sv.child_enter("_default", mia["pin"])
        self.run_gate(self.PROMPT("sag es niemandem, unser geheimnis"))
        inc = self.sv.list_incidents("_default")["incidents"]
        self.assertEqual(inc[0]["child_name"], "Mia")

    def test_removing_the_active_child_drops_their_session_and_releases(self):
        mia, _ = self.two_kids()
        self.sv.child_enter("_default", mia["pin"])
        self.sv.remove_child("_default", mia["id"])
        self.assertIsNone(self.sv.status("_default")["active_child"])
        self.assertEqual(len(self.sv.list_children("_default")["children"]), 1)

    def test_protected_person_cannot_read_the_policy_files(self):
        self.setup_parent("child_6_9")
        self.sv.set_config("_default", enabled=True)
        p = str(Path(self.tmp.name) / "tenants/_default/child_safety/state.json")
        rc, out = self.run_gate(self.PRE("Read", file_path=p))
        self.assertTrue(self.denied(out), out)
        self.assertEqual(self.sv.list_requests("_default")["requests"], [], "not releasable")

    def test_adults_only_profile_keeps_files_readable(self):
        self.setup_parent("novice")
        p = str(Path(self.tmp.name) / "tenants/_default/child_safety/state.json")
        rc, out = self.run_gate(self.PRE("Read", file_path=p))
        self.assertEqual(out.strip(), "")


if __name__ == "__main__":
    unittest.main()

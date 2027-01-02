"""Tests for scheduler.py — cron parser, materialise, recurring + one-shot.

Run: python3 operator/bridges/shared/test_scheduler.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

# Sandbox the schedule file before importing the module.
_SANDBOX = tempfile.mkdtemp(prefix="sched_test_")
_PREV_XDG_CACHE = os.environ.get("XDG_CACHE_HOME")
os.environ["XDG_CACHE_HOME"] = _SANDBOX

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scheduler  # noqa: E402

# scheduler.SCHEDULE_FILE is bound at import, so the override is only needed for
# the import itself. Left set, it leaked into every later test of the pytest
# process (it is set at COLLECTION time, outside any per-test env snapshot) and
# moved the legacy session root session_state.claude_session_dirs resolves
# (test_session_ledger::TestRound8 legacy-path chat).
if _PREV_XDG_CACHE is None:
    os.environ.pop("XDG_CACHE_HOME", None)
else:
    os.environ["XDG_CACHE_HOME"] = _PREV_XDG_CACHE


class CronParserTests(unittest.TestCase):
    def test_every_minute(self):
        cron = "* * * * *"
        # Any datetime should match.
        self.assertTrue(scheduler._matches_cron(cron, datetime(2026, 5, 6, 8, 0)))

    def test_specific_time(self):
        cron = "30 8 * * *"
        self.assertTrue(scheduler._matches_cron(cron, datetime(2026, 5, 6, 8, 30)))
        self.assertFalse(scheduler._matches_cron(cron, datetime(2026, 5, 6, 8, 31)))
        self.assertFalse(scheduler._matches_cron(cron, datetime(2026, 5, 6, 9, 30)))

    def test_weekday_range(self):
        # Mon-Fri at 09:00.
        cron = "0 9 * * 1-5"
        # 2026-05-04 is a Monday.
        self.assertTrue(scheduler._matches_cron(cron, datetime(2026, 5, 4, 9, 0)))
        # 2026-05-09 is a Saturday → should NOT match.
        self.assertFalse(scheduler._matches_cron(cron, datetime(2026, 5, 9, 9, 0)))

    def test_advance_cron_finds_future(self):
        cron = "0 8 * * *"  # daily 08:00
        base = datetime(2026, 5, 6, 7, 30).timestamp()
        nxt = scheduler._advance_cron(cron, base)
        nxt_dt = datetime.fromtimestamp(nxt)
        self.assertEqual(nxt_dt.hour, 8)
        self.assertEqual(nxt_dt.minute, 0)
        # Same day if before 08:00, otherwise next day.
        self.assertEqual(nxt_dt.date(), datetime(2026, 5, 6).date())


class ParseWhenTests(unittest.TestCase):
    def test_relative(self):
        ts, cron = scheduler.parse_when("in 5m")
        self.assertIsNone(cron)
        self.assertAlmostEqual(ts, time.time() + 300, delta=2)

    def test_iso(self):
        ts, cron = scheduler.parse_when("2030-01-01T12:00")
        self.assertIsNone(cron)
        # Local-time interpretation; just sanity-check it's in the future.
        self.assertGreater(ts, time.time())

    def test_cron_recurring(self):
        ts, cron = scheduler.parse_when("0 8 * * 1-5")
        self.assertEqual(cron, "0 8 * * 1-5")
        self.assertGreater(ts, time.time())

    def test_garbage_returns_none(self):
        ts, cron = scheduler.parse_when("not a real time")
        self.assertIsNone(ts)
        self.assertIsNone(cron)


class TaskLifecycleTests(unittest.TestCase):
    def setUp(self):
        # Fresh schedule file per test.
        if scheduler.SCHEDULE_FILE.exists():
            scheduler.SCHEDULE_FILE.unlink()

    def test_add_list_remove(self):
        item = scheduler.add_task(
            channel="discord", chat_id="ch1", sender="u1",
            text="hello", when="in 60s",
        )
        self.assertEqual(item["channel"], "discord")
        self.assertIsNone(item["cron"])
        listed = scheduler.list_tasks()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], item["id"])
        self.assertTrue(scheduler.remove_task(item["id"]))
        self.assertEqual(len(scheduler.list_tasks()), 0)

    def test_remove_nonexistent(self):
        self.assertFalse(scheduler.remove_task("nope"))

    def test_filter_by_channel(self):
        scheduler.add_task(channel="a", chat_id="x", sender="x", text="t", when="in 1h")
        scheduler.add_task(channel="b", chat_id="y", sender="y", text="t", when="in 1h")
        self.assertEqual(len(scheduler.list_tasks(channel="a")), 1)
        self.assertEqual(len(scheduler.list_tasks(channel="b")), 1)


class MaterialiseTests(unittest.TestCase):
    def setUp(self):
        if scheduler.SCHEDULE_FILE.exists():
            scheduler.SCHEDULE_FILE.unlink()
        self.inbox = Path(tempfile.mkdtemp(prefix="sched_inbox_"))

    def test_one_shot_fires_and_disappears(self):
        # Schedule for 1 second ago → due immediately.
        item = scheduler.add_task(
            channel="telegram", chat_id="42", sender="42",
            text="ping", when="in 0s",
        )
        # Force its next_run into the past so we don't have to sleep.
        items = scheduler.load()
        items[0]["next_run"] = time.time() - 5
        scheduler.save(items)

        fired = scheduler.materialize_due(self.inbox)
        self.assertEqual(len(fired), 1)
        # Task is gone (one-shot).
        self.assertEqual(len(scheduler.list_tasks()), 0)
        # Inbox file exists with the right shape.
        files = list(self.inbox.glob("*.json"))
        self.assertEqual(len(files), 1)
        env = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(env["channel"], "telegram")
        self.assertEqual(env["text"], "ping")
        self.assertTrue(env["_scheduled"])

    def test_recurring_advances(self):
        # Cron with a fired-due slot, expect it to advance.
        item = scheduler.add_task(
            channel="discord", chat_id="ch", sender="u",
            text="standup", when="* * * * *",  # every minute
        )
        # Backdate next_run.
        items = scheduler.load()
        items[0]["next_run"] = time.time() - 5
        scheduler.save(items)

        fired = scheduler.materialize_due(self.inbox)
        self.assertEqual(len(fired), 1)
        # Recurring → still in schedule, with next_run in the future.
        kept = scheduler.list_tasks()
        self.assertEqual(len(kept), 1)
        self.assertGreater(kept[0]["next_run"], time.time())

    def test_dedupe_within_30s(self):
        # Add a one-shot, fire it, then immediately try to fire again.
        scheduler.add_task(channel="a", chat_id="c", sender="s",
                           text="x", when="in 0s")
        items = scheduler.load()
        items[0]["next_run"] = time.time() - 1
        items[0]["last_fire"] = time.time() - 5
        scheduler.save(items)
        # The task is "due" by next_run but too recently fired (last_fire 5s ago)
        # → de-dupe should skip it.
        fired = scheduler.materialize_due(self.inbox)
        self.assertEqual(len(fired), 0)


class BackgroundWorkflowTests(unittest.TestCase):
    """The adapter loop must not wait for a scheduled workflow, and its schedule entry must survive."""

    def test_a_long_workflow_does_not_block_and_keeps_its_cron_entry(self):
        import tempfile
        import threading
        import time
        from unittest import mock

        entry = {"id": "bg1", "channel": "discord", "chat_id": "c", "sender": "s", "text": "x", "kind": "workflow",
                 "workflow_name": "w", "cron": "0 7 * * *", "next_run": 1.0, "last_fire": 0.0}
        store = {"items": [entry]}
        release, done = threading.Event(), threading.Event()

        def slow(item, now, bridges_root=None):
            release.wait(10)
            done.set()
            return True

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(scheduler, "SCHEDULE_FILE", Path(tmp) / "schedule.json"), \
                mock.patch.dict("os.environ", {"ADAPTER_OUTBOX": str(Path(tmp) / "out")}), \
                mock.patch.object(scheduler, "_interrupted_reported", False), \
                mock.patch.object(scheduler, "load", lambda for_write=False: [dict(x) for x in store["items"]]), \
                mock.patch.object(scheduler, "save", lambda items: store.__setitem__("items", items)), \
                mock.patch.object(scheduler, "_run_workflow_to_outbox", slow):
            t0 = time.time()
            fired = scheduler.materialize_due(Path(tmp), background=True)
            self.assertLess(time.time() - t0, 2)
            self.assertEqual([f["id"] for f in fired], ["bg1"])
            self.assertEqual(len(store["items"]), 1)
            self.assertGreater(store["items"][0]["next_run"], time.time())
            # the next tick does not start it again while it runs
            store["items"][0].update(next_run=1.0, last_fire=0.0)
            self.assertEqual(scheduler.materialize_due(Path(tmp), background=True), [])
            self.assertGreater(store["items"][0]["next_run"], time.time(), "skip drops the fire, it does not queue it")
            store["items"][0].update(next_run=1.0, last_fire=0.0, overrun="queue")
            self.assertEqual(scheduler.materialize_due(Path(tmp), background=True), [])
            self.assertEqual(store["items"][0]["next_run"], 1.0, "queue stays due")
            self.assertEqual(len(list((Path(tmp) / "running_workflows").glob("*.json"))), 1)
            # a restart now: the next process names the cut-off run and does not start it again
            scheduler._interrupted_reported = False
            scheduler._report_interrupted_runs()
            notes = [json.loads(p.read_text()) for p in (Path(tmp) / "out").glob("sched_wf_cut_*.json")]
            self.assertEqual([n["chat_id"] for n in notes], ["c"])
            self.assertIn("cut off by a restart", notes[0]["text"])
            release.set()
            self.assertTrue(done.wait(5))


class MaterialiseConcurrencyTests(unittest.TestCase):
    """Two overlapping `materialize_due()` callers racing the same
    schedule.json (e.g. two bridge/adapter processes alive against one
    CORVIN_HOME during a manual double-launch or a restart overlap).

    `materialize_due()` only holds `_SCHEDULE_LOCK` around the initial
    `load()` and the final reload+merge+`save()` — the due-check, the 30s
    `last_fire` de-dupe check, and the actual side effect (writing the
    inbox envelope / running the workflow) all happen *outside* the lock,
    against a stale in-memory snapshot. If two callers both load the
    snapshot before either has saved its post-fire state, both can decide
    the same task is due-and-not-yet-deduped and both fire it.
    """

    def setUp(self):
        if scheduler.SCHEDULE_FILE.exists():
            scheduler.SCHEDULE_FILE.unlink()
        self.inbox = Path(tempfile.mkdtemp(prefix="sched_inbox_concurrent_"))

    def test_two_concurrent_callers_both_fire_same_due_task(self):
        item = scheduler.add_task(
            channel="telegram", chat_id="99", sender="99",
            text="dup?", when="in 0s",
        )
        items = scheduler.load()
        items[0]["next_run"] = time.time() - 5
        scheduler.save(items)

        # Rendezvous point: both threads must reach the inbox envelope write
        # (the side effect, which happens AFTER the unprotected due-check /
        # de-dupe read) before either is allowed to proceed. This forces both
        # threads to make their "is this task due?" decision from the same
        # pre-fire snapshot (last_fire == 0), exactly like two independent
        # processes racing within the same ~30s poll tick.
        barrier = threading.Barrier(2, timeout=5)
        orig_write_text = Path.write_text
        inbox_prefix = str(self.inbox)

        def synced_write_text(self_path, *a, **kw):
            if str(self_path).startswith(inbox_prefix):
                barrier.wait()
            return orig_write_text(self_path, *a, **kw)

        results: list[list[dict] | None] = [None, None]
        errors: list[Exception] = []

        def call_materialize(idx):
            try:
                results[idx] = scheduler.materialize_due(self.inbox)
            except Exception as e:  # pragma: no cover - surfaced via errors list
                errors.append(e)

        with unittest.mock.patch.object(Path, "write_text", synced_write_text):
            t1 = threading.Thread(target=call_materialize, args=(0,))
            t2 = threading.Thread(target=call_materialize, args=(1,))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertFalse(errors, f"materialize_due raised: {errors}")
        self.assertIsNotNone(results[0])
        self.assertIsNotNone(results[1])

        # BUG (documented, not fixed here — see bugsDiscovered): the in-process
        # lock does not cover the due-check/de-dupe/side-effect window, so
        # BOTH callers independently believe they are the one firing this
        # task, i.e. it gets double-materialized (double-sent reminder /
        # double-executed workflow) instead of exactly once.
        self.assertEqual(
            len(results[0]), 1,
            "expected caller #1 to report the task as fired",
        )
        self.assertEqual(
            len(results[1]), 1,
            "expected caller #2 to ALSO report the task as fired (reproduces "
            "the double-fire race); if this now fails with an empty list, "
            "the race has been fixed by a cross-process lock — update this test",
        )
        self.assertEqual(results[0][0]["id"], item["id"])
        self.assertEqual(results[1][0]["id"], item["id"])


class WorkflowOutboxTargetTests(unittest.TestCase):
    """Regression: scheduled workflow reports must land in the SHARED outbox
    the daemons poll, not an orphan per-channel dir."""

    def test_report_lands_in_shared_outbox_not_per_channel(self):
        with tempfile.TemporaryDirectory() as td:
            shared = Path(td) / "shared_outbox"
            per_channel = Path(td) / "discord" / "outbox"
            per_channel.mkdir(parents=True, exist_ok=True)
            os.environ["ADAPTER_OUTBOX"] = str(shared)
            try:
                item = {
                    "id": "wf1", "channel": "discord", "chat_id": "123456",
                    "workflow_name": "nonexistent_wf", "workflow_inputs": {},
                }
                # The workflow subprocess will fail (unknown workflow), but the
                # function still writes the report envelope with an error body.
                ok = scheduler._run_workflow_to_outbox(item, now=1000.0)
                self.assertTrue(ok)
                reports = list(shared.glob("sched_wf_wf1_*.json"))
                self.assertEqual(len(reports), 1,
                                 f"report not in shared outbox: {list(shared.iterdir())}")
                env = json.loads(reports[0].read_text(encoding="utf-8"))
                self.assertEqual(env["channel"], "discord")
                self.assertEqual(env["chat_id"], "123456")
                # EU AI Act Art. 50 §4 — autonomous AI notification must be marked.
                self.assertTrue(env.get("_final"))
                self.assertTrue(env.get("provenance", {}).get("ai_generated"))
                self.assertEqual(env["provenance"]["generator_id"], "corvin_os")
                # Nothing must land in the orphan per-channel dir.
                self.assertEqual(list(per_channel.glob("*.json")), [])
            finally:
                os.environ.pop("ADAPTER_OUTBOX", None)


class ScheduledWorkflowUsesRealEngineTests(unittest.TestCase):
    """WF-01 — a scheduled run goes through a real subprocess and the real engine.

    The `claude` CLI on PATH is a fake that prints a fixed marker. The marker only
    reaches the outbox report if the scheduler's subprocess ran ClaudeCliEngine. The
    stub engine would produce its canned Reuters/Bloomberg data instead.
    """

    MARKER = "ECHT-CLAUDE-ANTWORT-7f3a"

    def setUp(self):
        self._td = Path(tempfile.mkdtemp(prefix="sched_wf01_"))
        self._env_backup = {
            k: os.environ.get(k)
            for k in ("ADAPTER_OUTBOX", "PATH", "CORVIN_HOME", "XDG_CONFIG_HOME",
                      "CORVIN_AUDIT_ANCHOR_KEY")
        }
        os.environ["ADAPTER_OUTBOX"] = str(self._td / "outbox")
        os.environ["CORVIN_HOME"] = str(self._td / "home")
        os.environ["XDG_CONFIG_HOME"] = str(self._td / "xdg")
        os.environ["CORVIN_AUDIT_ANCHOR_KEY"] = str(self._td / "anchor.key")
        bin_dir = self._td / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "claude"
        fake.write_text(
            "#!/bin/sh\n"
            f"printf '%s' '{{\"report_text\": \"{self.MARKER}\"}}'\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        os.environ["PATH"] = str(bin_dir) + os.pathsep + (self._env_backup["PATH"] or "")
        self.wf_path = self._td / "wf01_reporter.awp.yaml"
        self.wf_path.write_text(
            'awp: "1.1.0"\n'
            "workflow:\n"
            "  name: wf01_reporter\n"
            "  description: scheduled single-agent report\n"
            "orchestration:\n"
            "  engine: dag\n"
            "  graph:\n"
            "    - id: reporter\n"
            "      type: agent\n"
            "      agent: reporter\n"
            "      depends_on: []\n",
            encoding="utf-8",
        )

    def tearDown(self):
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        import shutil
        shutil.rmtree(self._td, ignore_errors=True)

    def test_scheduled_run_uses_real_engine_not_stub(self):
        item = {
            "id": "wf01", "channel": "discord", "chat_id": "123456",
            "workflow_name": str(self.wf_path), "workflow_inputs": {},
        }
        ok = scheduler._run_workflow_to_outbox(item, now=1000.0)
        self.assertTrue(ok)
        reports = list((self._td / "outbox").glob("sched_wf_wf01_*.json"))
        self.assertEqual(len(reports), 1)
        env = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(env["exit_code"], 0, env["text"])
        self.assertIn(self.MARKER, env["text"])
        self.assertNotIn("Reuters", env["text"])
        self.assertNotIn("[STUB", env["text"])

    def test_input_name_cannot_inject_a_cli_option(self):
        """A-11: an input called `--engine` with value `stub` must not switch the run to the
        synthetic engine."""
        item = {
            "id": "wf02", "channel": "discord", "chat_id": "123456",
            "workflow_name": str(self.wf_path), "workflow_inputs": {"--engine": "stub"},
        }
        self.assertTrue(scheduler._run_workflow_to_outbox(item, now=1000.0))
        report = next((self._td / "outbox").glob("sched_wf_wf02_*.json"))
        env = json.loads(report.read_text(encoding="utf-8"))
        self.assertNotIn("[STUB", env["text"])
        self.assertIn(self.MARKER, env["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

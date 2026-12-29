"""Regression tests for the CorvinTV adversarial review of 2026-12-29 (host side).

The real console router (TestClient, session cookie + CSRF, the real gates and audit chain) on a temp CORVIN_HOME; only
the production runner is replaced, and no request leaves the host. The plugin side is in the marketplace plugin's
``tests/test_review_2026_12_29.py``."""
from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_video_producer_routes_e2e as _routes  # noqa: E402
from test_video_producer_cancel_e2e import _use_plugin_src_from_env  # noqa: E402
from test_video_producer_project_binding_e2e import _make_project  # noqa: E402
from test_video_producer_routes_e2e import (  # noqa: E402
    _RecordingRunner, _chain_text, _route_module, _sandbox, _write_tenant_yaml,
)

V = "/v1/console/video"
H = lambda csrf: {"X-CSRF-Token": csrf}  # noqa: E731


def _module():
    """The route module; with ``VP_TEST_PLUGIN_SRC=<checkout>/corvintv/src`` it runs on that plugin source."""
    mod = _route_module()
    _use_plugin_src_from_env(mod)
    return mod


class _Runner(_RecordingRunner):
    """A recorder that, like the real runners, can say which jobs it has."""

    def __init__(self, fail=False):
        super().__init__(fail)
        self.running: set = set()

    async def start_job(self, job_id, task, config):
        await super().start_job(job_id, task, config)
        self.running.add(job_id)

    def is_job_running(self, job_id):
        return job_id in self.running

    def cancel_job(self, job_id):
        return False


class _Base(unittest.TestCase):
    _base = _routes.VideoProducerRoutesE2E
    setUp, tearDown, _benign_l44 = _base.setUp, _base.tearDown, _base._benign_l44

    def _post(self, client, csrf, **body):
        self._benign_l44()
        return client.post(f"{V}/jobs", json={"task": "Explain the audit chain.", **body}, headers=H(csrf))


class OrphanJobs(_Base):
    def _orphan(self, mod, home, job_id, status="pending", age=3600.0):
        st = mod._get_storage(str(home / "tenants" / "_default" / "video_producer"))
        st.save_job(mod.VideoJob(id=job_id, task="t", status=status))
        old = time.time() - age
        os.utime(st.jobs_dir / f"{job_id}.json", (old, old))
        return st

    def test_abandoned_jobs_do_not_block_production(self):
        with _sandbox(self._tmp) as (client, csrf, home, _c):
            mod = _module()
            runner = _Runner()
            mod.get_runner = lambda: runner
            with mock.patch.object(mod, "_MAX_ACTIVE_JOBS_PER_TENANT", 2):
                st = self._orphan(mod, home, "job_aaaaaaa1")
                self._orphan(mod, home, "job_aaaaaaa2", status="skills_running")
                r = self._post(client, csrf)
                self.assertEqual(r.status_code, 200, r.text)
            a, b = st.get_job("job_aaaaaaa1"), st.get_job("job_aaaaaaa2")
            self.assertEqual((a.status, a.reason, b.status, b.reason), ("error", "start_failed", "error", "interrupted"))
            failed = [ln for ln in _chain_text(home).splitlines() if "video_producer.job_failed" in ln]
            self.assertEqual(len(failed), 2)

    def test_a_job_that_is_owned_locked_starting_or_fresh_is_not_an_orphan(self):
        with _sandbox(self._tmp) as (client, csrf, home, _c):
            mod = _module()
            runner = _Runner()
            mod.get_runner = lambda: runner
            storage_mod = importlib.import_module(f"{mod._PLUGIN_PKG}.storage")
            st = self._orphan(mod, home, "job_bbbbbbb1")
            check = lambda: mod._is_orphan("_default", st, st.get_job("job_bbbbbbb1"))  # noqa: E731
            self.assertTrue(check(), "positive control")
            runner.running.add("job_bbbbbbb1")
            self.assertFalse(check())
            runner.running.clear()
            with mock.patch.object(mod, "_STARTING", {"job_bbbbbbb1"}):
                self.assertFalse(check())
            if storage_mod.fcntl is not None:
                lock = storage_mod.hold_job_lock(st.jobs_dir, "job_bbbbbbb1")  # another console process runs it
                self.assertFalse(check())
                storage_mod.release_job_lock(lock)
                self.assertTrue(check())
            os.utime(st.jobs_dir / "job_bbbbbbb1.json")
            self.assertFalse(check(), "inside the grace period")
            r = client.post(f"{V}/jobs/job_bbbbbbb1/cancel", headers=H(csrf))
            self.assertEqual(r.status_code, 409, r.text)

    def test_an_abandoned_job_can_be_cancelled_and_deleted(self):
        with _sandbox(self._tmp) as (client, csrf, home, _c):
            mod = _module()
            mod.get_runner = lambda: _Runner()
            st = self._orphan(mod, home, "job_ccccccc1")
            self._orphan(mod, home, "job_ccccccc2")
            r = client.post(f"{V}/jobs/job_ccccccc1/cancel", headers=H(csrf))
            self.assertEqual((r.status_code, r.json().get("status")), (200, "cancelled"), r.text)
            self.assertEqual(st.get_job("job_ccccccc1").status, "cancelled")
            self.assertEqual(_chain_text(home).count("video_producer.job_cancelled"), 1)
            self.assertEqual(client.delete(f"{V}/jobs/job_ccccccc2", headers=H(csrf)).status_code, 200)
            self.assertIsNone(st.get_job("job_ccccccc2"))

    def test_a_request_cut_off_before_the_start_leaves_no_open_job(self):
        with _sandbox(self._tmp) as (client, csrf, home, _c):
            mod = _module()

            class Cut(_Runner):
                async def start_job(self, *a):
                    raise asyncio.CancelledError()

            mod.get_runner = lambda: Cut()
            st = mod._get_storage(str(home / "tenants" / "_default" / "video_producer"))
            try:
                self._post(client, csrf)
            except BaseException as e:  # noqa: BLE001 - how a test client reports a cancelled handler is its own business
                self.assertNotIsInstance(e, AssertionError)
            jobs = st.list_jobs()
            self.assertEqual([j.status for j in jobs], ["error"])
            self.assertEqual(mod._STARTING, set())


class BrowserPrecheck(_Base):
    def test_every_mode_that_draws_in_a_browser_is_refused_before_a_job_exists(self):
        with _sandbox(self._tmp, browser_check=True) as (client, csrf, home, _c):
            mod = _module()
            runner = _Runner()
            mod.get_runner = lambda: runner
            with mock.patch.object(mod, "_web_slides_state", lambda: {"available": False, "reason": "browser_missing"}):
                for body in ({}, {"mode": "cinematic"}, {"task": "Tour https://example.com/", "video_template": "website"}):
                    r = self._post(client, csrf, **body)
                    self.assertEqual(r.status_code, 503, (body, r.text))
                    self.assertIn("playwright install chromium", r.json()["detail"])
                    self.assertIn("Settings", r.json()["detail"])
                # plain slides are the operator's explicit alternative, and only slide videos have them
                with mock.patch.dict(os.environ, {"CORVINTV_ALLOW_PILLOW": "1"}):
                    self.assertEqual(self._post(client, csrf).status_code, 200)
                    self.assertEqual(self._post(client, csrf, mode="cinematic").status_code, 503)
            self.assertEqual(len(runner.calls), 1)
            self.assertNotIn("video_producer.capture_started", _chain_text(home))

    def test_a_browser_that_is_there_but_does_not_start_is_refused_with_its_reason(self):
        with _sandbox(self._tmp, browser_check=True) as (client, csrf, _home, _c):
            mod = _module()
            mod.get_runner = lambda: _Runner()
            env = importlib.import_module(f"{mod._PLUGIN_PKG}.environment")
            answer = {"ok": False, "reason": "libnss3.so: cannot open shared object file"}

            def probe(repair=True):
                self.assertFalse(repair, "the submit route must never download a browser")
                return dict(answer)

            with mock.patch.object(mod, "_web_slides_state", lambda: {"available": True, "reason": None}), \
                 mock.patch.object(env, "ensure_chromium", probe):
                r = self._post(client, csrf)
                self.assertEqual(r.status_code, 503, r.text)
                self.assertIn("libnss3.so", r.json()["detail"])
                answer["timed_out"] = True  # a busy host is not a broken one
                self.assertEqual(self._post(client, csrf).status_code, 200)


class ProjectFiling(_Base):
    def test_two_videos_finishing_with_the_same_name_keep_both(self):
        with _sandbox(self._tmp):
            pid, root = _make_project(self._tmp, "_default", "video_only", ["core", "videos"])
            svc = sys.modules["corvin_console.projects_service"]
            srcs = []
            for i in range(4):
                f = self._tmp / f"v{i}.mp4"
                f.write_bytes(bytes([i]) * 2000)
                srcs.append(f)
            gate, out = threading.Barrier(4), []

            def file(i):
                gate.wait()
                out.append(svc.file_produced_video("_default", pid, "retry-loop", video_src=srcs[i], poster_src=None, lang="en",
                                                   template_id="t", job_id=f"job_0000000{i}", source_ref="x", model_names=[]))

            ts = [threading.Thread(target=file, args=(i,)) for i in range(4)]
            [t.start() for t in ts]
            [t.join(60) for t in ts]
            self.assertEqual(sorted(r["slug"] for r in out), ["retry-loop", "retry-loop-2", "retry-loop-3", "retry-loop-4"])
            self.assertEqual({Path(r["path"]).read_bytes()[0] for r in out}, {0, 1, 2, 3})
            index = (root / "videos" / "INDEX.md").read_text(encoding="utf-8")
            for r in out:
                self.assertIn(f"| {r['slug']} |", index)

    def test_an_existing_folder_is_never_written_into(self):
        with _sandbox(self._tmp):
            pid, root = _make_project(self._tmp, "_default", "video_only", ["core", "videos"])
            svc = sys.modules["corvin_console.projects_service"]
            mine = root / "videos" / "mine"
            mine.mkdir(parents=True)
            (mine / "mine.en.mp4").write_bytes(b"by hand")
            src = self._tmp / "v.mp4"
            src.write_bytes(b"new")
            r = svc.file_produced_video("_default", pid, "mine", video_src=src, poster_src=None, lang="en", template_id="t",
                                        job_id="job_00000001", source_ref="x", model_names=[])
            self.assertEqual(r["slug"], "mine-2")
            self.assertEqual((mine / "mine.en.mp4").read_bytes(), b"by hand")

    def test_a_revision_stays_in_the_project_of_its_base_video(self):
        with _sandbox(self._tmp) as (client, csrf, home, _c):
            pid, root = _make_project(self._tmp, "_default", "video_only", ["core", "videos"])
            mod = _module()
            runner = _Runner()
            mod.get_runner = lambda: runner
            st = mod._get_storage(str(home / "tenants" / "_default" / "video_producer"))
            models = importlib.import_module(f"{mod._PLUGIN_PKG}.models")
            board = models.Storyboard(id="b", task="t", scenes=[
                models.Scene(id="s1", kind="narration", duration_ms=4000, narration_text="The loop retries.")])
            st.save_job(mod.VideoJob(id="job_ddddddd1", task="t", status="complete", completed_at=datetime.now(),
                                     storyboard=board, project_id=pid, video_slug="retry-loop"))
            (root / "videos" / "retry-loop").mkdir(parents=True)  # where the base video was filed
            r = self._post(client, csrf, task="Make it shorter", base_job_id="job_ddddddd1")
            self.assertEqual(r.status_code, 200, r.text)
            job = st.get_job(r.json()["job_id"])
            self.assertEqual((job.project_id, job.video_slug), (pid, "retry-loop-2"))
            self.assertNotIn("video_template", runner.calls[-1][2], "a revision keeps its own recipe rule")
            # the project is gone: the revision is still made, just not filed
            st.save_job(mod.VideoJob(id="job_ddddddd2", task="t", status="complete", completed_at=datetime.now(),
                                     storyboard=board, project_id="gone-0001", video_slug="x"))
            r = self._post(client, csrf, task="Make it shorter", base_job_id="job_ddddddd2")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIsNone(st.get_job(r.json()["job_id"]).project_id)


class YouTubeEgress(_Base):
    LIST = {"channel_id": "c", "intro_id": "i", "playlists": [{"id": "PL1", "title": "T", "videos": []}]}

    def test_the_channel_is_fetched_only_when_the_tenants_policy_allows_the_host(self):
        with _sandbox(self._tmp, tenants=("tenant_a", "tenant_b")) as (_c, _t, home, clients):
            mod = _module()
            built = []
            with mock.patch.object(mod, "_yt_build", lambda: built.append(1) or dict(self.LIST)), \
                 mock.patch.dict(mod._yt_cache, {"at": 0.0, "data": None}):
                _write_tenant_yaml(home, "tenant_a", {"egress": {"enabled": True, "default_action": "deny"}})
                (ca, _), (cb, _) = clients["tenant_a"], clients["tenant_b"]
                # tenant B has no policy: allowed, and it fills the shared cache
                b = cb.get(f"{V}/youtube/channel").json()
                self.assertEqual((len(b["playlists"]), len(built)), (1, 1))
                a = ca.get(f"{V}/youtube/channel").json()
                self.assertEqual((a["error"], a["playlists"], a["intro_pending"]), ("unavailable_by_policy", [], False))
                self.assertEqual(len(built), 1, "a refused tenant caused a fetch")
                self.assertIn("egress.blocked", _chain_text(home))
                _write_tenant_yaml(home, "tenant_a", {"egress": {"enabled": True, "default_action": "deny",
                                                                 "allowed_hosts": ["www.youtube.com"]}})
                self.assertEqual(len(ca.get(f"{V}/youtube/channel").json()["playlists"]), 1)

    def test_a_broken_gate_refuses(self):
        with _sandbox(self._tmp):
            mod = _module()
            gate = SimpleNamespace(validate=mock.Mock(side_effect=RuntimeError("x")))
            targets = [m for n, m in sys.modules.items() if n.endswith("egress_gate") and hasattr(m, "load_egress_gate_for_tenant")]
            self.assertTrue(targets)
            with mock.patch.multiple(targets[0], load_egress_gate_for_tenant=lambda t: gate):
                for m in targets[1:]:
                    m.load_egress_gate_for_tenant, keep = (lambda t: gate), m.load_egress_gate_for_tenant
                    self.addCleanup(setattr, m, "load_egress_gate_for_tenant", keep)
                self.assertTrue(mod._yt_refused("_default"))


class PdfLimits(_Base):
    def test_a_host_without_an_address_space_limit_still_reads_a_pdf(self):
        with _sandbox(self._tmp):
            mod = _module()
            bindir = self._tmp / "bin"
            bindir.mkdir()
            tool = bindir / "pdftotext"
            tool.write_text("#!/bin/sh\necho extracted\n", encoding="utf-8")
            tool.chmod(0o755)
            real_run, scripts = subprocess.run, []

            def run(argv, **kw):
                scripts.append(argv[2])
                # what macOS does: `ulimit -v` is not supported there
                return real_run([argv[0], argv[1], argv[2].replace("ulimit -v", "false -v"), *argv[3:]], **kw)

            with mock.patch.dict(os.environ, {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}), \
                 mock.patch.object(subprocess, "run", run):
                with mock.patch.object(sys, "platform", "darwin"):
                    self.assertEqual(mod._extract_text("a.pdf", b"%PDF").strip(), "extracted")
                with mock.patch.object(sys, "platform", "linux"):  # where it exists it stays mandatory
                    with self.assertRaises(mod.HTTPException):
                        mod._extract_text("a.pdf", b"%PDF")
            self.assertTrue(all("ulimit -v" in s and "ulimit -t" in s for s in scripts))


if __name__ == "__main__":
    unittest.main()

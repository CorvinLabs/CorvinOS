"""HTTP E2E for CorvinTV project-bound jobs (CONCEPT-0147 D2/D3/D4/D5): a job started with a
``project_id`` is refused (409) when the project's ``videos`` feature is off, a project-bound job
without an explicit template defaults to ``code_tour`` (D3), and a completed job files its video
(and poster, if rendered) into the project's own repository - never committed - with a provenance
note in ``sources.md`` and a completed row in ``videos/INDEX.md``.

Driven through the REAL console router (TestClient, session cookie + CSRF, a temp CORVIN_HOME) and
the REAL ``projects_service`` (a synthetic template catalogue, exactly as test_project_bundle.py
uses). Real: the route handlers, the project's own git repository, ``projects_service.file_produced_video``,
the host's completion watcher. Replaced: only the production runner (Lane A, the repo's own test
seam - a real job calls an LLM, a TTS provider and ffmpeg) and the finished video's bytes (a small
fixture file stands in for a real render, since this test proves FILING, not encoding).
"""
from __future__ import annotations

import importlib
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_video_producer_routes_e2e import _sandbox, _route_module, _RecordingRunner  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests" / "e2e"))
from _projects_fixtures import _HomeEnv, small_catalogue, write_template  # noqa: E402


def _make_project(tmp: Path, tenant: str, template: str, features: list) -> tuple:
    """A real project, through the real ``projects_service`` (ADR-2321 Decision 10a: the temp dir
    must be made the process's OWN home - via ``_HomeEnv`` - or the location rule refuses a projects
    root under it as a system folder).

    Storage is ``managed`` (the shipped default, ADR-2321 Decision 3c) on purpose: ``root`` storage
    places the project DIRECTLY in the tenant's projects folder, which is exactly the one case
    ``_default_videos_root`` treats as "the project lies directly in the projects folder" and
    redirects to the sibling ``../Corvin-Videos`` convention instead of ``<project>/videos/`` - the
    layout CONCEPT-0147's reference scenario and this test's own assertions expect."""
    from core.projects import registry
    from corvin_console import projects_service as svc

    src = small_catalogue(tmp / f"cat_{template}")
    if template != "demo":
        write_template(src, template, features)
    proj_root = tmp / f"projects_{template}"
    proj_root.mkdir(parents=True, exist_ok=True)
    with _HomeEnv(tmp):
        registry.set_projects_root(tenant, str(proj_root))
        with mock.patch.object(svc, "template_source", lambda t: src), \
             mock.patch.object(svc, "plugin_state", lambda t, p: "enabled"):
            plan = svc.plan_project(tenant, template=template, title="Demo", storage="managed")
            out = svc.create_project(tenant, plan["plan_id"])
    return out["project"]["id"], Path(plan["location"])


class VideoProducerProjectBindingE2E(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())
        self._orig_l44 = None

    def tearDown(self):
        if self._orig_l44 is not None:
            import house_rules as _hr  # type: ignore[import-not-found]
            _hr._house_rules_classifier = self._orig_l44

    def _benign_l44(self):
        import house_rules as _hr  # type: ignore[import-not-found]
        self._orig_l44 = _hr._house_rules_classifier
        _hr._house_rules_classifier = lambda task, rules, auth, **kw: ("", 0.99, "benign (test stub)")

    def test_project_bound_job_is_refused_without_the_videos_feature(self):
        with _sandbox(self._tmp) as (client, csrf, _home, _clients):
            pid, _root = _make_project(self._tmp, "_default", "no_videos", ["core"])
            self._benign_l44()
            r = client.post("/v1/console/video/jobs", json={"task": "Explain this.", "project_id": pid},
                             headers={"X-CSRF-Token": csrf})
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("videos", r.json()["detail"])

    def test_project_bound_job_against_the_builtin_project_is_refused_with_a_clear_reason(self):
        """Reported from a real VS Code run (2026-12-18): starting a job bound to "Corvin (this chat)" (the
        builtin project, id "corvin") 409'd with `_refuse_builtin`'s generic "it cannot be removed, renamed,
        moved or reconfigured" - a message about structural project changes, not about video filing, and one
        that never names the real cause. Corvin's fixed feature set (core/projects/builtin.py FEATURES) has
        no `videos` entry, so the existing feature-off check is enough on its own; `video_job_target` no
        longer calls `_refuse_builtin` (it only reads the project and, if the feature were on, files content
        into its folder - not a structural change). This proves the clearer message reaches the HTTP caller."""
        from core.projects import builtin

        kb_root = self._tmp / "corvin_kb"
        kb_root.mkdir(parents=True)
        with _sandbox(self._tmp) as (client, csrf, _home, _clients):
            # `_sandbox` purges and reimports every `corvin_console.*` module (test_admin_route._reset_modules),
            # so `kb_projection` must be looked up fresh from `sys.modules` INSIDE the sandbox - an import at
            # module/method scope before `_sandbox` is entered binds the stale, pre-purge module object, and a
            # mock.patch.object on it has no effect on the route (which resolves the live, post-purge one).
            kb_projection = sys.modules["corvin_console.kb_projection"]
            with mock.patch.object(kb_projection, "kb_repo", lambda tenant_id=None: kb_root), \
                 mock.patch.object(kb_projection, "_is_kb", lambda p: True):
                self._benign_l44()
                r = client.post("/v1/console/video/jobs", json={"task": "Explain this.", "project_id": builtin.ID},
                                 headers={"X-CSRF-Token": csrf})
                self.assertEqual(r.status_code, 409, r.text)
                detail = r.json()["detail"]
                self.assertIn("videos", detail)
                self.assertIn("built in", detail)
                self.assertNotIn("reconfigured", detail, "the generic structural-refusal message must not leak here")

    def test_unknown_project_is_refused_not_silently_ignored(self):
        with _sandbox(self._tmp) as (client, csrf, _home, _clients):
            self._benign_l44()
            r = client.post("/v1/console/video/jobs", json={"task": "Explain this.", "project_id": "nope-0001"},
                             headers={"X-CSRF-Token": csrf})
            self.assertIn(r.status_code, (404, 422, 409), r.text)

    def test_a_completed_project_bound_job_files_its_video_into_the_repository(self):
        with _sandbox(self._tmp) as (client, csrf, home, _clients):
            pid, root = _make_project(self._tmp, "_default", "video_only", ["core", "videos"])
            mod = _route_module()
            runner = _RecordingRunner()
            mod.get_runner = lambda: runner
            self._benign_l44()

            r = client.post("/v1/console/video/jobs",
                             json={"task": "How does the retry loop work?", "project_id": pid},
                             headers={"X-CSRF-Token": csrf})
            self.assertEqual(r.status_code, 200, r.text)
            job_id = r.json()["job_id"]

            self.assertEqual(len(runner.calls), 1)
            _jid, _task, config = runner.calls[0]
            self.assertEqual(config.get("video_template"), "code_tour", "D3: a project-bound job defaults to code_tour")

            storage = mod._get_storage(str(home / "tenants" / "_default" / "video_producer"))
            job = storage.get_job(job_id)
            self.assertEqual(job.project_id, pid)
            self.assertTrue(job.video_slug)

            # Lane A: a fixture file stands in for a real render - never ffmpeg, never a TTS/LLM call.
            video_dir = self._tmp / "rendered" / job_id
            (video_dir / "scenes").mkdir(parents=True)
            video_file = video_dir / "out.mp4"
            video_file.write_bytes(b"\x00\x01" * 512)
            (video_dir / "scenes" / "scene_001.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            VideoOutput = importlib.import_module("corvin_video_producer_plugin.models").VideoOutput
            storage.save_video_output(VideoOutput(job_id=job_id, video_path=str(video_file), metadata={"language": "en"}))
            job.status = "complete"
            job.started_at = datetime.now() - timedelta(seconds=5)
            job.completed_at = datetime.now()
            storage.save_job(job)

            target = root / "videos" / job.video_slug / f"{job.video_slug}.en.mp4"
            end = time.monotonic() + 10.0
            while time.monotonic() < end and not target.is_file():
                time.sleep(0.05)
            self.assertTrue(target.is_file(), "the video was not filed into the project's repository in time")
            self.assertEqual(target.read_bytes(), video_file.read_bytes())

            poster = root / "videos" / job.video_slug / f"{job.video_slug}.en.poster.jpg"
            self.assertTrue(poster.is_file(), "the poster was not filed alongside the video")

            sources = (root / "videos" / job.video_slug / "sources.md").read_text(encoding="utf-8")
            self.assertIn("CorvinTV, filed automatically", sources)
            self.assertIn(job_id, sources)
            self.assertIn("code_tour", sources)

            index = (root / "videos" / "INDEX.md").read_text(encoding="utf-8")
            self.assertIn(job.video_slug, index)
            self.assertIn("complete", index)

            # D2: CorvinTV never commits on the person's behalf - the filed files stay untracked.
            status = subprocess.run(["git", "-C", str(root), "status", "--porcelain"],
                                     capture_output=True, text=True, check=True)
            self.assertIn(f"videos/{job.video_slug}", status.stdout, status.stdout)

    def test_a_video_above_the_repository_size_limit_is_not_filed(self):
        with _sandbox(self._tmp) as (client, csrf, home, _clients):
            pid, root = _make_project(self._tmp, "_default", "video_only", ["core", "videos"])
            mod = _route_module()
            mod.get_runner = lambda: _RecordingRunner()
            self._benign_l44()

            r = client.post("/v1/console/video/jobs", json={"task": "Oversized test video", "project_id": pid},
                             headers={"X-CSRF-Token": csrf})
            self.assertEqual(r.status_code, 200, r.text)
            job_id = r.json()["job_id"]

            storage = mod._get_storage(str(home / "tenants" / "_default" / "video_producer"))
            job = storage.get_job(job_id)
            video_dir = self._tmp / "rendered_big" / job_id
            video_dir.mkdir(parents=True)
            video_file = video_dir / "out.mp4"
            with open(video_file, "wb") as f:
                f.seek(96 * 1024 * 1024 - 1)
                f.write(b"\x00")

            VideoOutput = importlib.import_module("corvin_video_producer_plugin.models").VideoOutput
            storage.save_video_output(VideoOutput(job_id=job_id, video_path=str(video_file), metadata={"language": "en"}))
            job.status = "complete"
            job.started_at = datetime.now() - timedelta(seconds=5)
            job.completed_at = datetime.now()
            storage.save_job(job)

            target_dir = root / "videos" / job.video_slug
            end = time.monotonic() + 10.0
            while time.monotonic() < end and not target_dir.exists():
                time.sleep(0.05)
            time.sleep(0.3)  # the negative case has no success marker to poll for; give the watcher thread a moment
            self.assertFalse((target_dir / f"{job.video_slug}.en.mp4").exists(),
                              "a video above the repository size limit must not be filed")


if __name__ == "__main__":
    unittest.main()

"""Regression tests for the provisioning review of 2026-12-29 (standard plugins, Knowledge Graph routes).

A throwaway marketplace with one small plugin, a sandboxed CORVIN_HOME, the real provisioner, lifecycle, registry and
console app. Only ``pip`` and the marketplace download are replaced: no test here uses the network.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _audit_events, _sandbox  # noqa: E402

_ID = "plugin:buildin-media-alpha"
_PROVIDER = '''from corvin_plugins.protocol import HealthStatus


class Alpha:
    plugin_id = "alpha"
    plugin_type = "web_surface"
    version = "1.0.0"
    display_name = "Alpha"

    def on_load(self, ctx):
        pass

    def on_unload(self):
        pass

    def health_check(self):
        return HealthStatus(ok=True, message="loaded")
'''


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="prov-review-"))
        self.root = self.tmp / "market" / "plugins" / "buildin"
        self.dir = self.root / "media" / "alpha"
        self.publish("1.0.0")
        index = self.tmp / "plugins.json"
        entry = {"id": _ID, "name": "Alpha", "tier": "buildin", "category": "media", "version": "1.0.0"}
        index.write_text(json.dumps({"generated_at": "t0", "plugins": [entry], "by_id": {_ID: entry}}), encoding="utf-8")
        env = mock.patch.dict(os.environ, {"CORVIN_MARKETPLACE_ROOT": str(self.root), "CORVIN_PRIVATE_PLUGIN_ROOTS": "",
                                           "CORVIN_MARKETPLACE_INDEX": str(index)})
        env.start()
        self.addCleanup(env.stop)

    def publish(self, version: str, requirements: "str | None" = None, **extra) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        manifest = {"plugin_id": "alpha", "plugin_type": "web_surface", "version": version, "display_name": "Alpha",
                    "description": "test plugin", "origin": "vetted", "boot_layer": "installed", "locality": "local",
                    "network_egress": "none", "pii_risk": "low", "requires_consent": False, "audit_required": True, **extra}
        (self.dir / "plugin.yaml").write_text(json.dumps(manifest), encoding="utf-8")
        (self.dir / "provider.py").write_text(_PROVIDER, encoding="utf-8")
        if requirements is not None:
            (self.dir / "requirements.txt").write_text(requirements, encoding="utf-8")

    @contextlib.contextmanager
    def console(self):
        with _sandbox(self.tmp / "s") as (client, csrf, home, _):
            from corvin_console import default_plugins as dp

            yield client, {"X-CSRF-Token": csrf}, home, dp

    @staticmethod
    def entry(min_version="1.0.0", enable=True):
        return [{"index_id": _ID, "registry_id": "alpha", "name": "Alpha", "min_version": min_version, "enable": enable,
                 "replaces": "", "reason": ""}]

    @staticmethod
    def record():
        from corvin_plugins.state import TenantRegistry

        return TenantRegistry.load(tenant_id="_default").records.get("alpha")

    @staticmethod
    def lifecycle():
        from corvin_console.routes import marketplace_install as mi

        return mi._lifecycle("_default")

    @contextlib.contextmanager
    def pip(self, code=0):
        """Records pip calls; every other subprocess stays real."""
        calls, real = [], subprocess.run

        def run(argv, *a, **kw):
            if "-r" in argv and "install" in argv:
                calls.append(argv)
                return subprocess.CompletedProcess(argv, code, "", "offline" if code else "")
            return real(argv, *a, **kw)

        with mock.patch("subprocess.run", side_effect=run):
            yield calls


class Requirements(_Case):
    ABSENT = "corvin-test-package-that-does-not-exist>=1\n"

    def test_1_requirements_wiped_by_an_update_are_installed_at_the_next_boot(self):
        with self.console() as (_c, _h, home, dp):
            with self.pip() as calls:
                self.assertEqual(dp.provision("_default", entries=self.entry())[0]["status"], "installed")
                self.assertEqual(dp.provision("_default", entries=self.entry())[0]["status"], "already_offered")
                self.assertEqual(calls, [], "nothing missing: no pip, no network")
                self.publish("1.0.0", self.ABSENT)          # the environment no longer has what the plugin needs
                res = dp.provision("_default", entries=self.entry())[0]
            self.assertEqual(res["status"], "already_offered")
            self.assertEqual([Path(c[-1]) for c in calls], [self.dir.resolve() / "requirements.txt"])
            self.assertIn("marketplace.requirements_installed", str(_audit_events(home)))

    def test_1_a_disabled_plugin_gets_no_requirements(self):
        with self.console() as (_c, _h, _home, dp):
            dp.provision("_default", entries=self.entry())
            self.lifecycle().disable("alpha")
            self.publish("1.0.0", self.ABSENT)
            with self.pip() as calls:
                dp.provision("_default", entries=self.entry())
            self.assertEqual(calls, [])

    def test_4_a_failed_install_stays_outstanding_and_is_retried(self):
        self.publish("1.0.0", self.ABSENT)
        with self.console() as (_c, _h, home, dp), mock.patch.object(dp, "load_list", self.entry):
            with self.pip(code=1) as calls:
                self.assertTrue(dp._provision_and_log("_default"), "outstanding")
                self.assertTrue(self.record().enabled, "the plugin itself is there")
                self.assertTrue(dp._provision_and_log("_default"))
            self.assertEqual(len(calls), 2)
            self.assertEqual(str(_audit_events(home)).count("marketplace.requirements_failed"), 1)
            with self.pip() as calls:
                self.assertFalse(dp._provision_and_log("_default"))
            self.assertEqual(len(calls), 1)

    def test_missing_requirements_reads_versions_markers_and_comments(self):
        import importlib.metadata as md

        with self.console() as (_c, _h, _home, dp):
            req = self.tmp / "r.txt"
            have = md.version("PyYAML")
            req.write_text(f"# comment\n\nPyYAML=={have}   # exact\npyyaml>=0.1\nPyYAML>=999\n--no-binary x\n"
                           "nope-not-there-xyz\nnope-other-xyz; python_version < '3'\n", encoding="utf-8")
            self.assertEqual(dp._missing_requirements(req), ["PyYAML>=999", "nope-not-there-xyz"])


class Updates(_Case):
    def test_2_a_raised_min_version_updates_the_record_and_keeps_the_state(self):
        with self.console() as (_c, _h, _home, dp):
            dp.provision("_default", entries=self.entry())
            for old, new, disabled in (("1.0.0", "1.1.0", False), ("1.1.0", "1.2.0", True)):
                if disabled:
                    self.lifecycle().disable("alpha")
                self.publish(new)
                self.assertEqual(dp.provision("_default", entries=self.entry(old))[0]["status"], "already_offered")
                self.assertEqual(self.record().version, old, "only a raised min_version updates")
                res = dp.provision("_default", entries=self.entry(new))[0]
                self.assertEqual((res["status"], res["upgraded_from"]), ("upgraded", old), res)
                self.assertEqual((self.record().version, self.record().enabled), (new, not disabled))
                self.assertEqual(dp._read_ledger("_default")["offered"][_ID]["version"], new)

    def test_2_a_version_that_widens_its_declarations_waits_for_the_operator(self):
        with self.console() as (_c, _h, _home, dp):
            dp.provision("_default", entries=self.entry())
            self.publish("1.1.0", network_egress="external", egress_hosts=["example.com"])
            res = dp.provision("_default", entries=self.entry("1.1.0"))[0]
            self.assertIn("widens", res["upgrade_error"])
            self.assertEqual((self.record().version, self.record().enabled), ("1.0.0", True))
            self.assertNotIn("retry", res)


class OperatorsChoice(_Case):
    def test_5_a_transient_enable_failure_is_retried_until_it_is_enabled(self):
        from corvin_plugins.manifest import PluginError

        with self.console() as (_c, _h, _home, dp), mock.patch.object(dp, "load_list", self.entry):
            from corvin_plugins.state import PluginLifecycle

            with mock.patch.object(PluginLifecycle, "enable", side_effect=PluginError("busy")):
                self.assertTrue(dp._provision_and_log("_default"))
            self.assertFalse(self.record().enabled)
            self.assertNotIn(_ID, dp._read_ledger("_default")["offered"])
            self.assertFalse(dp._provision_and_log("_default"))
            self.assertTrue(self.record().enabled)
            self.assertNotIn(_ID, dp._read_ledger("_default").get("pending", {}))

    def test_5_an_uninstall_while_the_enable_is_outstanding_is_kept(self):
        from corvin_plugins.manifest import PluginError

        with self.console() as (_c, _h, _home, dp):
            from corvin_plugins.state import PluginLifecycle

            with mock.patch.object(PluginLifecycle, "enable", side_effect=PluginError("busy")):
                dp.provision("_default", entries=self.entry())
            self.lifecycle().uninstall("alpha")
            self.assertEqual(dp.provision("_default", entries=self.entry())[0]["status"], "skipped")
            self.assertIsNone(self.record())

    def test_6_a_plugin_the_operator_installed_and_disabled_is_not_enabled(self):
        with self.console() as (client, h, _home, dp):
            base = f"/v1/console/api/v1/marketplace/plugins/{_ID}"
            self.assertEqual(client.post(f"{base}/install", headers=h, json={}).json()["status"], "completed")
            self.assertEqual(client.patch(f"{base}/enable", headers=h, json={}).status_code, 200)
            self.assertEqual(client.patch(f"{base}/disable", headers=h).status_code, 200)
            res = dp.provision("_default", entries=self.entry())[0]      # the list now names it
            self.assertFalse(res["enabled"], res)
            self.assertFalse(self.record().enabled)
            self.assertIn(_ID, dp._read_ledger("_default")["offered"])

    DAMAGED = (b"", b'{"offered": {"' + _ID.encode() + b'": {"regis', b'{"offered": []}', b"\xff\xfe")

    def _damage(self, dp, damaged):
        path = dp._ledger_path("_default")
        for p in path.parent.glob("*.corrupt-*"):
            p.unlink()
        path.write_bytes(damaged)
        dp.provision("_default", entries=self.entry())
        dp.provision("_default", entries=self.entry())
        self.assertEqual([p.read_bytes() for p in path.parent.glob("*.corrupt-*")], [damaged])
        self.assertEqual(dp._load_ledger("_default")[1], "ok")

    def test_6_a_corrupt_ledger_is_kept_and_enables_nothing(self):
        with self.console() as (_c, _h, _home, dp):
            dp.provision("_default", entries=self.entry())
            self.lifecycle().disable("alpha")
            for damaged in self.DAMAGED:
                self._damage(dp, damaged)
                self.assertFalse(self.record().enabled, damaged)

    def test_6_a_corrupt_ledger_brings_back_nothing(self):
        import dataclasses

        with self.console() as (_c, _h, _home, dp):
            dp.provision("_default", entries=self.entry())
            self.lifecycle().disable("alpha")
            other = dataclasses.replace(self.record(), plugin_id="beta")
            self.lifecycle().uninstall("alpha")
            self.lifecycle().install(other, installed_by="console")
            for damaged in self.DAMAGED:
                self._damage(dp, damaged)
                self.assertIsNone(self.record(), damaged)

    def test_6_an_empty_ledger_on_a_fresh_installation_still_installs(self):
        with self.console() as (_c, _h, _home, dp):
            path = dp._ledger_path("_default")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")
            self.assertTrue(dp.provision("_default", entries=self.entry())[0]["enabled"])


class MarketplaceSource(_Case):
    def test_10_the_listing_resolves_off_the_event_loop(self):
        with self.console() as (client, _h, _home, _dp):
            import asyncio

            from corvin_console.routes import marketplace

            seen = []

            def resolve(index_id):
                try:
                    asyncio.get_running_loop()
                    seen.append("event loop")
                except RuntimeError:
                    seen.append(threading.current_thread().name)
                return "alpha", None

            with mock.patch.object(marketplace, "_resolve_index_id", resolve):
                r = client.get("/v1/console/api/v1/marketplace/plugins")
            self.assertEqual((r.status_code, r.json()["count"]), (200, 1), r.text)
            self.assertTrue(seen)
            self.assertNotIn("event loop", seen)

    def test_11_a_plugin_whose_source_arrived_is_installable_after_a_refresh(self):
        hidden = self.dir.with_name("alpha-away")
        self.dir.rename(hidden)
        with self.console() as (client, _h, _home, _dp):
            from corvin_console.routes import marketplace

            def installable():
                return client.get("/v1/console/api/v1/marketplace/plugins").json()["plugins"][0]["installable"]

            self.assertFalse(installable())
            hidden.rename(self.dir)
            self.assertFalse(installable(), "positive control: the answer is cached")
            marketplace.refresh_index()
            self.assertTrue(installable())

    def _managed(self, dp, download):
        """The marketplace source is this process's own downloaded copy under a temp directory."""
        from corvin_console.routes import marketplace_resolve

        boot = marketplace_resolve._bootstrap
        cache = self.tmp / "cache" / "Corvin-Marketplace"
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(boot, "_marketplace_cache_dir", lambda: cache))
        stack.enter_context(mock.patch.object(boot, "_marketplace_sibling_dir", lambda: self.tmp / "none"))
        stack.enter_context(mock.patch.object(boot, "_download_and_extract_marketplace", download))
        stack.enter_context(mock.patch.dict(os.environ))
        os.environ.pop("CORVIN_MARKETPLACE_ROOT")
        return stack, boot, cache

    def test_14_a_retry_does_not_download_the_marketplace_again(self):
        import shutil

        downloads = []

        def download(dest):
            downloads.append(dest)
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(self.tmp / "market", dest)

        with self.console() as (_c, _h, _home, dp):
            stack, _boot, _cache = self._managed(dp, download)
            with stack:
                dp._unmet_after_sync.clear()
                for _ in range(4):
                    self.assertEqual(dp.provision("_default", entries=self.entry("9.0.0"))[0]["status"], "skipped")
                self.assertLessEqual(len(downloads), 2)      # the first copy, and one look for a newer one
                n = len(downloads)
                dp.provision("_default", entries=self.entry("9.0.1"))
                self.assertEqual(len(downloads), n + 1, "a changed list is a new need")

    def test_14_a_failed_download_is_tried_again(self):
        attempts = []

        def download(dest):
            attempts.append(dest)
            raise OSError("offline")

        with self.console() as (_c, _h, _home, dp):
            stack, _boot, cache = self._managed(dp, download)
            (cache / "plugins" / "buildin").mkdir(parents=True)
            with stack:
                dp._unmet_after_sync.clear()
                for _ in range(2):
                    dp.provision("_default", entries=self.entry("9.0.0"))
                forced = len(attempts)
            self.assertGreaterEqual(forced, 2)

    def test_13_boot_with_an_expired_copy_does_not_wait_for_the_network(self):
        import shutil

        def download(_dest):
            raise AssertionError("the boot must not download while it has a copy")

        with self.console() as (_c, _h, home, dp):
            stack, boot, cache = self._managed(dp, download)
            shutil.copytree(self.tmp / "market", cache)
            (cache.parent / ".synced_at").write_text(str(time.time() - 10 * 24 * 3600), encoding="utf-8")
            with stack, mock.patch.object(boot, "_BUILTIN_ROOT", self.tmp / "no-builtins"):
                loaded = boot.bootstrap_builtin(tenant_id="_default", corvin_home=home, tenant_config={})
                self.assertEqual(loaded, ["alpha"])


def _git(cwd: Path, *a: str) -> str:
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always", *a],
                       cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


class KnowledgeGraphRoutes(_Case):
    URL = "/v1/console/plugins/corvin-knowledge"

    @contextlib.contextmanager
    def kg(self, remote="", state="enabled"):
        with self.console() as (client, h, home, _dp):
            from corvin_console import kb_projection
            from corvin_console.routes import plugins_corvin_knowledge_api as api

            repo = home / "tenants" / "_default" / "knowledge"
            (repo / "kb").mkdir(parents=True)
            (repo / "a.md").write_text("one", encoding="utf-8")
            _git(repo, "init", "-q")
            _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "one")
            self.upstream = self.tmp / "upstream"
            _git(self.tmp, "clone", "-q", str(repo), str(self.upstream))
            (self.upstream / "b.md").write_text("two", encoding="utf-8")
            _git(self.upstream, "add", "-A")
            _git(self.upstream, "commit", "-qm", "two")
            conf = {**api.DEFAULT_CONFIG, "repo_path": str(repo), "remote_url": remote or str(self.upstream)}
            with mock.patch.object(api, "effective_config", lambda _t: dict(conf)), \
                    mock.patch.object(api, "CONFIG_FILE", self.tmp / "cfg.json"), \
                    mock.patch.object(kb_projection, "kb_repo", lambda *_a: repo), \
                    mock.patch.object(kb_projection, "kg_plugin_state", lambda _t: state):
                yield client, h, home, repo, api

    @staticmethod
    def outcomes(home, action):
        out = []
        for e in _audit_events(home):
            d = e.get("details", e)
            if d.get("action") == action:
                out.append((e.get("event_type") or e.get("event"), d.get("reason")))
        return out

    def test_7_the_sync_pulls_from_the_configured_remote(self):
        with self.kg() as (client, h, home, repo, _api):          # the checkout has no `origin` at all
            r = client.post(f"{self.URL}/sync", headers=h, json={"sync_type": "pull"})
            self.assertEqual(r.json()["status"], "success", r.text)
            self.assertTrue((repo / "b.md").is_file())
            self.assertEqual(self.outcomes(home, "kb.sync_pull"), [("console.action_performed", None)])

    def test_7_a_failed_fetch_is_an_error_and_nothing_is_merged_or_pushed(self):
        with self.kg() as (client, h, home, repo, api):
            self.assertEqual(client.post(f"{self.URL}/sync", headers=h, json={"sync_type": "pull"}).json()["status"], "success")
            head, seen, real = _git(repo, "rev-parse", "HEAD"), [], api._git
            _git(self.upstream, "branch", "-m", "main", "gone")

            def spy(args, cwd):
                seen.append(args[0])
                return real(args, cwd)

            with mock.patch.object(api, "_git", spy):
                r = client.post(f"{self.URL}/sync", headers=h, json={"sync_type": "both"}).json()
            self.assertEqual(r["status"], "error", r)
            self.assertIn("Fetch failed", r["errors"][0])
            self.assertEqual((seen, _git(repo, "rev-parse", "HEAD")), (["fetch"], head))
            self.assertEqual(self.outcomes(home, "kb.sync_both"), [("console.action_failed", "error")])

    def test_7_a_remote_git_would_run_as_a_command_is_refused(self):
        with self.kg() as (_client, _h, home, _repo, api):
            other = home / "tenants" / "other" / "knowledge"
            other.mkdir(parents=True)
            for bad in ("ext::sh -c id", "--upload-pack=id", "http://example.com/x", "file:///etc", "https://-x/y",
                        "git@-host:x", "relative/path", str(other), str(self.tmp / "absent")):
                with self.assertRaises(api.HTTPException, msg=bad):
                    api._sync_remote("_default", bad)
            for good in ("https://github.com/o/r.git", "ssh://git@host:22/o/r", "git@github.com:o/r.git"):
                self.assertEqual(api._sync_remote("_default", good), good)
            self.assertEqual(api._sync_remote("_default", " "), "origin")
            with self.assertRaises(api.HTTPException):
                api._sync_remote("other", str(self.upstream))
            self.assertNotIn("secret", api._git_message("fatal: https://me:secret@host/x not found"))

    def test_8_the_routes_check_the_plugin_state_and_audit_every_outcome(self):
        with self.kg(state="installed") as (client, h, home, _repo, _api):
            self.assertEqual(client.post(f"{self.URL}/sync", headers=h, json={}).status_code, 409)
            self.assertEqual(client.post(f"{self.URL}/init", headers=h).status_code, 409)
            self.assertEqual(client.post(f"{self.URL}/cleanup", headers=h).status_code, 200)
            denied = ("console.action_denied", "plugin_installed")
            self.assertEqual(self.outcomes(home, "kb.sync_pull"), [denied])
            self.assertEqual(self.outcomes(home, "kb.config_init"), [denied])
            self.assertEqual(self.outcomes(home, "kb.config_cleanup"), [("console.action_performed", None)])

    def test_8_init_is_audited_and_an_enabled_plugin_keeps_its_configuration(self):
        with self.kg() as (client, h, home, _repo, _api):
            self.assertEqual(client.post(f"{self.URL}/init", headers=h).status_code, 200)
            self.assertTrue((self.tmp / "cfg.json").is_file())
            self.assertEqual(client.post(f"{self.URL}/cleanup", headers=h).status_code, 409)
            self.assertTrue((self.tmp / "cfg.json").is_file())
            self.assertEqual(self.outcomes(home, "kb.config_init"), [("console.action_performed", None)])
            self.assertEqual(self.outcomes(home, "kb.config_cleanup"), [("console.action_denied", "plugin_enabled")])

    def test_17_git_gets_what_it_needs_on_windows_and_no_secret(self):
        from corvin_console.routes import plugins_corvin_knowledge_api as api

        seen = {}
        with mock.patch.dict(os.environ, {"SYSTEMROOT": "C:\\Windows", "USERPROFILE": "C:\\Users\\x", "OPENAI_API_KEY": "k"}), \
                mock.patch.object(api, "_run_tree_safe", lambda *_a, **kw: seen.update(kw["env"])):
            api._git(["status"], self.tmp)
        self.assertEqual((seen["SYSTEMROOT"], seen["USERPROFILE"]), ("C:\\Windows", "C:\\Users\\x"))
        self.assertNotIn("OPENAI_API_KEY", seen)


class DocsMatchTheList(unittest.TestCase):
    def test_16_the_documented_minimum_versions_are_the_lists(self):
        import re

        from corvin_console import default_plugins as dp

        doc = Path(__file__).resolve().parents[3] / "docs" / "claude-ref" / "default-plugins.md"
        rows = dict(re.findall(r"^\| \d+ \| [^|]+ \| `(plugin:[^`]+)` \| ([\d.]+) \|", doc.read_text(encoding="utf-8"), re.M))
        self.assertEqual(rows, {e["index_id"]: e["min_version"] for e in dp.load_list()})


if __name__ == "__main__":
    unittest.main()

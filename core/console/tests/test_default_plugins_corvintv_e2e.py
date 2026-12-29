"""E2E: CorvinTV (formerly Video Producer) is installed AND enabled by boot, with no operator step.

Like the Knowledge Graph (ADR-2265) it is a first-party plugin of the marketplace's ``buildin`` tier, so a booting host
installs and enables it. The call path is the one a booting host runs: ``default_plugins.provision`` (what
``default_plugins.start`` calls in its boot thread) -> tenant plugin registry -> the real HTTP surface.

* fresh tenant: one ``provision`` and CorvinTV AND the Knowledge Graph are installed, enabled, vetted, need no consent;
  the plugin source loads through the console route and the settings it answers carry the default narration chain
  (OpenAI first, edge-tts as the fallback);
* migration: a tenant that still carries the pre-1.7 community record ``Video Producer`` (1.6.0, consent) is upgraded to
  the vetted listing and enabled; the registry id did not change, so its data folder stays valid;
* respect: a predecessor the operator uninstalled is not brought back; a second boot is a no-op.

Needs the plugin source (sibling Corvin-Marketplace checkout or CORVIN_MARKETPLACE_ROOT).
"""
from __future__ import annotations

import dataclasses
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _audit_events, _sandbox  # noqa: E402

_NEW = "plugin:buildin-media-corvintv"
_OLD = "plugin:contributor-media-video_producer"
_KG = "plugin:buildin-knowledge_management-corvin_knowledge"


class CorvinTVIsProvisionedAndEnabledByBoot(unittest.TestCase):
    def setUp(self):
        from corvin_console import default_plugins
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir(_NEW)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"CorvinTV plugin source not reachable (buildin tier): {exc}")
        self.dp = default_plugins
        self.tmp = Path(tempfile.mkdtemp(prefix="ctv-boot-"))

    def _entries(self, *ids):
        return [e for e in self.dp.load_list() if e["index_id"] in ids]

    def _plugins(self, client) -> dict:
        r = client.get("/v1/console/plugins")
        self.assertEqual(r.status_code, 200, r.text)
        return {p["plugin_id"]: p for p in r.json()["plugins"]}

    def test_shipped_list_enables_it_names_its_predecessor_and_still_ships_the_knowledge_graph(self):
        by = {e["index_id"]: e for e in self.dp.load_list()}
        self.assertEqual(list(by)[:2], [_NEW, _KG], "both standard plugins, CorvinTV first")
        e = by[_NEW]
        self.assertTrue(e["enable"])
        self.assertEqual((e["replaces"], e["registry_id"], e["min_version"]), (_OLD, "video_producer", "1.13.1"))
        self.assertNotIn(_OLD, by, "the old listing is no longer offered under its own id")
        self.assertTrue(by[_KG]["enable"])

    def test_fresh_tenant_boot_installs_and_enables_both_standard_plugins_without_a_step(self):
        with _sandbox(self.tmp) as (client, csrf, home, _):
            results = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW, _KG))}
            for iid in (_NEW, _KG):
                r = results[iid]
                self.assertEqual((r["status"], r["enabled"], r["requires_consent"]), ("installed", True, False), r)
                self.assertNotIn("enable_error", r)

            plugins = self._plugins(client)
            tv = plugins["video_producer"]
            self.assertTrue(tv["enabled"], tv)
            self.assertEqual((tv["origin"], tv["requires_consent"], tv["display_name"]), ("vetted", False, "CorvinTV"))
            self.assertTrue(plugins["corvin_knowledge"]["enabled"])

            listed = {p["index_id"]: p for p in
                      client.get("/v1/console/api/v1/marketplace/default-plugins").json()["plugins"]}
            for iid in (_NEW, _KG):
                self.assertTrue(listed[iid]["installed"] and listed[iid]["enabled"], listed[iid])

            # functional, not just registered: the console route loads the plugin source and answers, with the
            # default narration chain (an exhausted or missing OpenAI key must not stop a video)
            r = client.get("/v1/console/video/settings")
            self.assertEqual(r.status_code, 200, r.text)
            s = r.json()
            self.assertEqual(s["tts_engine"], "auto")
            self.assertIn("auto", s["tts_engines"])
            self.assertEqual(client.get("/v1/console/video/jobs").status_code, 200)

            blob = "\n".join(str(e) for e in _audit_events(home))
            self.assertIn("marketplace.enable", blob)

            again = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW, _KG))}
            self.assertEqual(again[_NEW]["status"], "already_offered")
            self.assertEqual(again[_KG]["status"], "already_offered")

    def test_a_pre_1_7_community_record_is_upgraded_and_enabled(self):
        from corvin_console.routes import marketplace_install as mi, marketplace_resolve as mr
        from corvin_plugins.manifest import PluginOrigin  # type: ignore[import-not-found]
        from corvin_plugins.state import TenantRegistry  # type: ignore[import-not-found]

        with _sandbox(self.tmp) as (client, csrf, home, _):
            plugin_dir, manifest = mr.load_manifest(_NEW)
            current = mr.record_from_manifest(manifest, plugin_dir=plugin_dir)
            # The real 1.6.0 declarations (Corvin-Marketplace a3a60b4~1): pii_risk low and two
            # egress hosts. 1.7.0 widens both, so the boot upgrade must approve that escalation —
            # a legacy record built from the NEW declarations never exercised this branch.
            legacy = dataclasses.replace(current, version="1.6.0", origin=PluginOrigin.COMMUNITY,
                                         requires_consent=True, display_name="Video Producer",
                                         pii_risk=type(current.pii_risk)("low"),
                                         egress_hosts=("translate.google.com", "api.anthropic.com"))
            self.assertTrue(legacy.consent_required())
            mi._lifecycle("_default").install(legacy, installed_by="test:legacy")
            self.dp._write_ledger(
                "_default", {"offered": {_OLD: {"registry_id": "video_producer", "version": "1.6.0"}}})
            self.assertFalse(TenantRegistry.load(tenant_id="_default").records["video_producer"].enabled)

            res = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW))}[_NEW]
            self.assertEqual(res["status"], "installed", res)
            self.assertEqual(res["upgraded_from"], "1.6.0")
            self.assertTrue(res["enabled"], res)

            after = TenantRegistry.load(tenant_id="_default").records["video_producer"]
            self.assertEqual((str(after.version), after.origin, after.enabled, after.consent_required()),
                             (str(current.version), PluginOrigin.VETTED, True, False))
            self.assertEqual(after.display_name, "CorvinTV")
            self.assertEqual(client.get("/v1/console/video/settings").status_code, 200)

    def test_the_migration_branch_is_taken_by_exception_type_not_by_message_text(self):
        """PLG-13 (review 2026-10-21): ``provision`` matched "already installed" by substring on the
        installer's message. The installer now raises ``PluginAlreadyInstalled`` (``code ==
        "already_installed"``) and the branch is chosen by type: a reworded message still migrates,
        a plain ``PluginError`` that merely mentions the words does not."""
        from corvin_console.routes import marketplace_install as mi, marketplace_resolve as mr
        from corvin_plugins.manifest import PluginAlreadyInstalled, PluginError, PluginOrigin  # type: ignore[import-not-found]
        from corvin_plugins.state import PluginLifecycle, TenantRegistry  # type: ignore[import-not-found]

        self.assertTrue(issubclass(PluginAlreadyInstalled, PluginError))
        self.assertEqual(PluginAlreadyInstalled.code, "already_installed")
        with _sandbox(self.tmp) as (client, csrf, home, _):
            plugin_dir, manifest = mr.load_manifest(_NEW)
            current = mr.record_from_manifest(manifest, plugin_dir=plugin_dir)
            legacy = dataclasses.replace(current, version="1.6.0", origin=PluginOrigin.COMMUNITY,
                                         requires_consent=True, display_name="Video Producer")
            mi._lifecycle("_default").install(legacy, installed_by="test:legacy")
            self.dp._write_ledger("_default", {"offered": {_OLD: {"registry_id": "video_producer", "version": "1.6.0"}}})

            def reworded(self_, record, *, installed_by):
                raise PluginAlreadyInstalled(f"a record for {record.plugin_id} exists; use upgrade")

            with mock.patch.object(PluginLifecycle, "install", reworded):
                res = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW))}[_NEW]
            self.assertEqual((res["status"], res.get("upgraded_from")), ("installed", "1.6.0"), res)
            self.assertEqual(TenantRegistry.load(tenant_id="_default").records["video_producer"].origin,
                             PluginOrigin.VETTED)

            # the words alone, in an untyped error, are not the signal
            self.dp._write_ledger("_default", {"offered": {}})

            def untyped(self_, record, *, installed_by):
                raise PluginError(f"{record.plugin_id} is already installed")

            with mock.patch.object(PluginLifecycle, "install", untyped):
                res = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW))}[_NEW]
            self.assertEqual(res["status"], "failed", res)

        # the real installer raises the typed error on a second install
        with _sandbox(self.tmp / "second") as (client, csrf, home, _):
            plugin_dir, manifest = mr.load_manifest(_NEW)
            record = mr.record_from_manifest(manifest, plugin_dir=plugin_dir)
            mi._lifecycle("_default").install(record, installed_by="test")
            with self.assertRaises(PluginAlreadyInstalled):
                mi._lifecycle("_default").install(record, installed_by="test")

    def test_an_operator_uninstall_of_the_predecessor_is_kept(self):
        from corvin_plugins.state import TenantRegistry  # type: ignore[import-not-found]

        with _sandbox(self.tmp) as (client, csrf, home, _):
            # offered under the old listing, no record any more == the operator uninstalled it
            self.dp._write_ledger("_default", {"offered": {_OLD: {"registry_id": "video_producer", "version": "1.5.0"}}})
            res = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW))}[_NEW]
            self.assertEqual(res["status"], "skipped", res)
            self.assertNotIn("video_producer", TenantRegistry.load(tenant_id="_default").records)

    def test_boot_installs_corvintvs_own_requirements_not_just_the_registry_record(self):
        """Reported from a real Windows run (2026-12-18): a developer checkout's plain `uv sync`
        venv does not carry CorvinOS's own `[browser]` extra, so a fresh tenant's FIRST boot
        enabled CorvinTV with `playwright` missing and no install step ever named the gap - only
        the plugin's own job-time self-check did, after the fact, with a manual fix command.
        Proves `provision()` now installs the plugin's OWN requirements.txt (the single source of
        truth for what it needs - CorvinOS must not assume its own extras happen to cover a
        plugin's needs) at the exact moment it is first provisioned, through the real boot path."""
        from corvin_console.routes import marketplace_resolve as mr

        import subprocess as sp

        calls, absent, real_run = [], ["playwright>=1.40.0"], sp.run

        def fake_run(argv, **kw):
            if "install" not in argv or "-r" not in argv:
                return real_run(argv, **kw)      # not pip: the provisioner is not the only caller of subprocess
            calls.append(argv)
            absent.clear()                       # what a real installation changes
            return sp.CompletedProcess(argv, 0, "", "")

        # The interpreter running this test may well have playwright: say what a bare one would answer.
        with _sandbox(self.tmp) as (client, csrf, home, _), \
             mock.patch.object(self.dp, "_missing_requirements", lambda _req: list(absent)), \
             mock.patch("subprocess.run", side_effect=fake_run):
            # resolved INSIDE the sandbox: provision() resolves the plugin source from this
            # sandbox's own CORVIN_HOME, which load_manifest() called outside it would not match
            plugin_dir, _manifest = mr.load_manifest(_NEW)
            real_req = plugin_dir / "requirements.txt"
            self.assertTrue(real_req.is_file(), "CorvinTV must ship its own requirements.txt")
            self.assertIn("playwright", real_req.read_text(encoding="utf-8"))

            results = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW))}
            self.assertEqual(results[_NEW]["status"], "installed", results[_NEW])

            self.assertEqual(len(calls), 1, "requirements must be installed exactly once per boot, for this plugin")
            argv = calls[0]
            self.assertIn("pip", argv)           # `python -m pip install`, or `uv pip install` where pip is absent
            self.assertEqual(Path(argv[-1]).resolve(), real_req.resolve(),
                              "the real plugin directory's own requirements.txt, not a guessed path")

            # a second boot (same tenant, same ledger) is a no-op for an already-offered entry -
            # no repeated installs on every start
            again = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW))}
            self.assertEqual(again[_NEW]["status"], "already_offered")
            self.assertEqual(len(calls), 1)

    def test_a_pip_failure_is_named_but_never_blocks_provisioning(self):
        """`provision()`'s own rule ("Never blocks boot") must hold for this step too: a plugin
        whose requirements could not be installed (offline host, broken pip) is still installed
        and enabled - its own job-time checks (environment.py) are what names the gap to a person,
        not a failed boot."""
        with _sandbox(self.tmp) as (client, csrf, home, _), \
             mock.patch("subprocess.run", side_effect=OSError("pip not found")):
            res = {r["index_id"]: r for r in self.dp.provision("_default", entries=self._entries(_NEW))}[_NEW]
        self.assertEqual((res["status"], res["enabled"]), ("installed", True), res)

    def test_real_pip_install_of_a_plugins_requirements_into_a_fresh_interpreter(self):
        """Not mocked: a real subprocess, a real throwaway venv, a real PyPI install - proves the
        mechanism itself works, not just that it is CALLED with the right arguments. Uses a tiny,
        fast, pure-Python package instead of CorvinTV's own (playwright is a large download; this
        test is about the install MECHANISM, CorvinTV's own requirements are covered above)."""
        import subprocess
        import sys
        import venv

        venv_dir = self.tmp / "throwaway_venv"
        venv.EnvBuilder(with_pip=True).create(str(venv_dir))
        venv_python = venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python3")
        self.assertTrue(venv_python.is_file(), "venv module did not produce a usable interpreter")

        probe = ["-c", "import asciitree"]
        before = subprocess.run([str(venv_python), *probe], capture_output=True)
        self.assertNotEqual(before.returncode, 0, "the test package must be genuinely absent beforehand")

        plugin_dir = self.tmp / "fake_plugin"
        plugin_dir.mkdir()
        (plugin_dir / "requirements.txt").write_text("asciitree>=0.3.3\n", encoding="utf-8")

        from corvin_console import default_plugins as dp
        with mock.patch.object(sys, "executable", str(venv_python)):
            dp._ensure_plugin_requirements("plugin:test-fake", plugin_dir)

        after = subprocess.run([str(venv_python), *probe], capture_output=True, timeout=30)
        self.assertEqual(after.returncode, 0, "the package named in requirements.txt is now importable "
                                               "in the interpreter _ensure_plugin_requirements was pointed at")


if __name__ == "__main__":
    unittest.main()

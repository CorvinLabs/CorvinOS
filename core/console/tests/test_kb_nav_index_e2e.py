"""T-0598 / ADR-2352 decisions 1, 3, 4, 6: the anchor index builder, its tenant cache and ``kb.nav_index_built``.

Fixture knowledge bases are made with the real ``kb.py new`` + ``kb.py index`` (copied engine, ``_kb_nav_fixture``). The
build is driven through the real console route (``GET .../anchors``) with a real session where the transport matters;
the containment cases call the builder directly. The sandbox chain is read and verified with ``verify_chain``.

``KB_NAV_MEASURE=1 KB_NAV_MEASURE_KB=<a COPY of the operator KB under /tmp>`` prints the build time on that copy
(acceptance 5, <= 2 s). The test never reads the operator's KB itself.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kb_nav_fixture as fx  # noqa: E402
from _kb_nav_fixture import TENANT_A, NavCase  # noqa: E402

_ALLOWED = {"tenant_id", "kb_key", "entities", "anchors", "skipped", "duration_ms", "outcome"}


def _verify(chain: Path):
    from forge import security_events  # noqa: PLC0415

    return security_events.verify_chain(chain)


class AnchorIndexBuilder(NavCase):
    def test_every_anchor_field_is_indexed_and_no_absolute_path_is_served(self):
        with self.sandbox() as (clients, _home):
            r = self.anchors(clients[TENANT_A][0])
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        by_id = {e["id"]: e for e in body["entities"]}
        base, dep, task = (by_id[self.ids[k]["id"]] for k in ("base", "dep", "task"))
        self.assertEqual(base["key"], self.ids["base"]["uid"])
        self.assertEqual(base["paths"], ["core/console/corvin_console/kb_nav_index.py", "core/plugins/", "scripts/*.py",
                                         "repo:Corvin-Marketplace/plugins/buildin/integration/ide_chat/**"])
        self.assertEqual(base["docs"], ["docs/claude-ref/layer-plugins.md"])
        self.assertEqual(base["commits"], ["c836f779b"])
        self.assertEqual(base["former_ids"], ["ADR-0999"])
        self.assertEqual(dep["rels"], {"implements": [self.ids["concept"]["id"]], "depends_on": [self.ids["base"]["id"]],
                                       "supersedes": []})
        self.assertEqual(task["evidence"], {"call_site": "core/console/corvin_console/kb_nav_index.py",
                                            "e2e_test": "core/console/tests/test_kb_nav_anchors_e2e.py",
                                            "commit": "c836f779b0000000000000000000000000000000", "repo": "CorvinOS"})
        self.assertEqual(task["parent"], self.ids["epic"]["id"])
        self.assertEqual(by_id[self.ids["epic"]["id"]]["parent"], self.ids["initiative"]["id"])
        self.assertEqual(body["kb"]["entities"], 6)
        self.assertEqual(body["kb"]["skipped"], 0)
        self.assertEqual(body["kb"]["anchors"], 4 + 1 + 1 + 1 + 1 + 3)   # base 4 paths+1 doc+1 commit, dep 1, concept 1, task 3
        self.assertEqual(body["kb"]["anchor_repo"], "CorvinOS")
        text = r.text
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn(str(Path(self.tmp).resolve()), text)
        for ent in body["entities"]:
            for p in ent["paths"] + ent["docs"]:
                self.assertFalse(p.startswith(("/", "~", "\\")), p)
        # nothing but the anchor fields: no body text, no assignee
        self.assertNotIn("## Context", text)
        self.assertNotIn("assignee", text)

    def test_an_entity_symlinked_out_of_the_kb_is_skipped_and_counted(self):
        kb = fx.Kb(self.tmp / f"bound-link-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()                                  # the copied graph still names the original folder
        outside = self.tmp / "outside.md"
        outside.write_text("---\npaths: [TOP-SECRET-PATH]\n---\nTOP SECRET\n", encoding="utf-8")
        link = kb.repo / "decisions" / "link.md"
        os.symlink(outside, link)
        fx.rewrite_graph_path(kb, self.ids["dep"]["id"], str(link))
        fx.rewrite_graph_path(kb, self.ids["concept"]["id"], "../outside.md")
        with self.sandbox() as (_clients, _home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            payload = kb_nav_index.build(TENANT_A, "corvin")
        self.assertEqual(payload["kb"]["skipped"], 2)
        ids = {e["id"] for e in payload["entities"]}
        self.assertNotIn(self.ids["dep"]["id"], ids)
        self.assertNotIn(self.ids["concept"]["id"], ids)
        self.assertNotIn("TOP-SECRET-PATH", json.dumps(payload))

    def test_one_record_per_build_only_allowed_fields_and_the_chain_verifies(self):
        kb = fx.Kb(self.tmp / f"bound-audit-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            client = clients[TENANT_A][0]
            first = self.anchors(client)
            self.assertEqual(first.status_code, 200, first.text)
            again = self.anchors(client)                       # cached: same ETag, no second build
            self.assertEqual(again.headers["etag"], first.headers["etag"])
            self.assertEqual(len(fx.chain_records(home, TENANT_A, "kb.nav_index_built")), 1)
            time.sleep(0.01)
            kb.set_fields(self.ids["base"]["id"], paths=["core/edited.py"])
            kb.index()
            third = self.anchors(client)
            self.assertNotEqual(third.headers["etag"], first.headers["etag"])
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
            self.assertEqual(len(recs), 2)
            for rec in recs:
                det = rec.get("details") or {}
                self.assertEqual(set(det) - {"chain_dna"}, _ALLOWED, rec)   # chain_dna: added by the chain writer
                self.assertNotIn("_dropped_fields", det)
                self.assertEqual(det["kb_key"], "corvin")
                self.assertEqual(det["outcome"], "ok")
                self.assertEqual(det["entities"], 6)
                self.assertNotIn(str(self.tmp), json.dumps(rec))
                self.assertNotIn("Navigation", json.dumps(rec))
                self.assertEqual(rec.get("severity"), "INFO")
            ok, problems = _verify(fx.chain_path(home, TENANT_A))
            self.assertTrue(ok, problems)

    def test_cache_file_is_0600_and_a_linked_cache_folder_is_refused(self):
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            r = self.anchors(clients[TENANT_A][0])
            self.assertEqual(r.status_code, 200)
            cache = home / "tenants" / TENANT_A / "global" / "ide_nav" / "corvin" / "anchors.json"
            self.assertTrue(cache.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)
            doc = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(doc["etag"], r.headers["etag"])
            # a linked ide_nav folder: nothing is written through it, the build is still served
            nav = cache.parent.parent
            shutil.rmtree(nav)
            elsewhere = Path(tempfile.mkdtemp(dir=self.tmp))
            os.symlink(elsewhere, nav)
            payload = kb_nav_index.build(TENANT_A, "corvin")
            self.assertEqual(payload["kb"]["entities"], 6)
            self.assertEqual(list(elsewhere.iterdir()), [])
            self.assertIsNone(kb_nav_index.cached(TENANT_A, "corvin"))

    @unittest.skipUnless(os.environ.get("KB_NAV_MEASURE") == "1" and os.environ.get("KB_NAV_MEASURE_KB"),
                         "measurement: set KB_NAV_MEASURE=1 and KB_NAV_MEASURE_KB=<a copy of the operator KB under /tmp>")
    def test_measure_build_on_a_copy_of_the_operator_kb(self):
        copy = Path(os.environ["KB_NAV_MEASURE_KB"]).resolve()
        from test_corvin_knowledge_graph_panel_e2e import _projects_root  # noqa: PLC0415

        real = (_projects_root() / "Corvin-Knowledge").resolve()
        self.assertNotEqual(copy, real, "measure on a COPY, never on the operator's knowledge base")
        with self.sandbox() as (clients, _home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(copy)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            t0 = time.perf_counter()
            payload = kb_nav_index.build(TENANT_A, "corvin")
            build_s = time.perf_counter() - t0
            client = clients[TENANT_A][0]
            t0 = time.perf_counter()
            r = self.anchors(client)
            cached_s = time.perf_counter() - t0
            t0 = time.perf_counter()
            r304 = self.anchors(client, **{"If-None-Match": r.headers["etag"]})
            s304 = time.perf_counter() - t0
            t0 = time.perf_counter()
            self.anchors(client)
            cached2_s = time.perf_counter() - t0
            if os.environ.get("KB_NAV_PROFILE") == "1":
                from corvin_console.routes import plugins_corvin_knowledge_api as kg  # noqa: PLC0415
                for name, mod in (("_resolve", kb_nav_index), ("_repo_map_bytes", kb_nav_index), ("etag", kb_nav_index),
                                  ("cached", kb_nav_index), ("_scoped_config", kg)):
                    real_fn = getattr(mod, name)

                    def timed(*a, _f=real_fn, _n=name, **k):
                        t = time.perf_counter()
                        try:
                            return _f(*a, **k)
                        finally:
                            print(f"  phase {_n}: {(time.perf_counter() - t) * 1000:.1f} ms")
                    setattr(mod, name, timed)
                t0 = time.perf_counter()
                kb_nav_index.serve(TENANT_A, "corvin", None)
                print(f"  serve total: {(time.perf_counter() - t0) * 1000:.1f} ms")
        size = len(r.content)
        print(f"\nKB_NAV_MEASURE entities={payload['kb']['entities']} anchors={payload['kb']['anchors']} "
              f"skipped={payload['kb']['skipped']} build_s={build_s:.3f} cached_get_s={cached_s:.3f} "
              f"get_304_s={s304:.4f} second_cached_get_s={cached2_s:.3f} status304={r304.status_code} response_bytes={size} truncated={payload['truncated']}")
        self.assertEqual(r304.status_code, 304)
        self.assertLessEqual(build_s, 2.0)


if __name__ == "__main__":
    unittest.main()

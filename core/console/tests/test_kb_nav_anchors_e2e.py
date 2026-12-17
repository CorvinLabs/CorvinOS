"""T-0599 / ADR-2352 decisions 2 and 3: ``GET /v1/console/plugins/corvin-knowledge/anchors?project=<id>``.

Real console router, real sessions of two tenants, fixture KBs made with the real engine. Pinned here:
tenant isolation (a foreign project is 404, another tenant gets nothing), 422 without ``project``, 304 on
``If-None-Match``, a new ETag after ``kb index``, a project KB indexed under its lock first, 413 above the graph limit,
``truncated`` above the payload limit, the event loop stays free during a build, and every 200 body validates against
the shared contract ``fixtures/kb_nav/anchors.schema.json`` (the IDE plugin's tests can load the same file).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kb_nav_fixture as fx  # noqa: E402
from _kb_nav_fixture import TENANT_A, TENANT_B, URL, NavCase  # noqa: E402

_SCHEMA = json.loads((Path(__file__).resolve().parent / "fixtures" / "kb_nav" / "anchors.schema.json").read_text(encoding="utf-8"))


def assert_contract(testcase: unittest.TestCase, body: dict) -> None:
    """Reusable contract check: the body matches the anchors JSON Schema (draft 2020-12)."""
    import jsonschema  # noqa: PLC0415

    errors = sorted(jsonschema.Draft202012Validator(_SCHEMA).iter_errors(body), key=lambda e: list(e.path))
    testcase.assertEqual([f"{list(e.path)}: {e.message}" for e in errors], [])


class AnchorsRoute(NavCase):
    def test_contract_and_etag_header(self):
        with self.sandbox() as (clients, _home):
            r = self.anchors(clients[TENANT_A][0])
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        assert_contract(self, body)
        self.assertEqual(r.headers["etag"], body["etag"])
        self.assertRegex(body["etag"], r'^"nav[0-9]+-[0-9a-f]{16}"$')
        self.assertEqual(body["kb"]["project"], "corvin")
        self.assertEqual(body["kb"]["graph_state"], "ok")
        self.assertFalse(body["truncated"])
        self.assertIn("no-cache", r.headers["cache-control"])

    def test_contract_schema_has_reach(self):
        """Positive control for the contract: a body with an absolute path or an unknown key FAILS the schema."""
        import jsonschema  # noqa: PLC0415

        with self.sandbox() as (clients, _home):
            body = self.anchors(clients[TENANT_A][0]).json()
        bad = json.loads(json.dumps(body))
        bad["entities"][0]["paths"] = ["/home/someone/secret.py"]
        self.assertFalse(jsonschema.Draft202012Validator(_SCHEMA).is_valid(bad))
        bad = json.loads(json.dumps(body))
        bad["entities"][0]["markdown"] = "body"
        self.assertFalse(jsonschema.Draft202012Validator(_SCHEMA).is_valid(bad))
        bad = json.loads(json.dumps(body))
        bad["repo_path"] = "/x"
        self.assertFalse(jsonschema.Draft202012Validator(_SCHEMA).is_valid(bad))

    def test_tenant_isolation(self):
        with self.sandbox() as (clients, _home):
            a, b = clients[TENANT_A][0], clients[TENANT_B][0]
            a_alpha, a_beta = self.anchors(a, "alpha"), self.anchors(a, "beta")
            b_beta, b_alpha, b_corvin = self.anchors(b, "beta"), self.anchors(b, "alpha"), self.anchors(b, "corvin")
        self.assertEqual(a_alpha.status_code, 200, a_alpha.text)
        self.assertEqual([e["id"] for e in a_alpha.json()["entities"]], [self.alpha_ids["d"]["id"]])
        self.assertEqual(a_alpha.json()["entities"][0]["paths"], ["src/alpha.py"])
        self.assertEqual(b_beta.status_code, 200, b_beta.text)
        self.assertEqual(b_beta.json()["entities"][0]["title"], "Beta tenant secret decision")
        for r in (a_beta, b_alpha):                      # a project of the other tenant does not exist for this one
            self.assertEqual(r.status_code, 404, r.text)
            self.assertEqual(r.json()["detail"], "no such project")
        self.assertNotIn("Beta tenant secret", a_beta.text + a_alpha.text)
        self.assertNotIn("Alpha project", b_alpha.text + b_beta.text)
        # tenant B has no own KB: it gets nothing - never tenant A's operator KB
        self.assertEqual(b_corvin.status_code, 200, b_corvin.text)
        self.assertEqual(b_corvin.json()["entities"], [])
        self.assertEqual(b_corvin.json()["kb"]["graph_state"], "missing")
        self.assertNotIn("Navigation", b_corvin.text)
        for r in (a_alpha, b_beta, b_corvin):
            assert_contract(self, r.json())

    def test_a_project_graph_is_built_by_the_console_before_it_is_read(self):
        """Without a graph, the route indexes alpha itself (tenant A's bound engine, under the graph lock)."""
        shutil.rmtree(self.alpha.repo / "kb" / "graph", ignore_errors=True)
        graph = self.alpha.repo / "kb" / "graph" / "entities.jsonl"
        self.assertFalse(graph.exists())
        with self.sandbox() as (clients, _home):
            r = self.anchors(clients[TENANT_A][0], "alpha")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(graph.is_file())
        self.assertIsNone(r.json()["kb"]["anchor_repo"])

    def test_304_and_a_new_etag_after_kb_index(self):
        kb = fx.Kb(self.tmp / "bound-etag", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        with self.sandbox() as (clients, _home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            client = clients[TENANT_A][0]
            first = self.anchors(client)
            tag = first.headers["etag"]
            again = self.anchors(client, **{"If-None-Match": tag})
            self.assertEqual(again.status_code, 304)
            self.assertEqual(again.content, b"")
            self.assertEqual(again.headers["etag"], tag)
            weak = self.anchors(client, **{"If-None-Match": f'"other", W/{tag}'})
            self.assertEqual(weak.status_code, 304)
            time.sleep(0.01)
            kb.set_fields(self.ids["base"]["id"], paths=["core/edited_by_hand.py"])
            stale = self.anchors(client, **{"If-None-Match": tag})
            self.assertEqual(stale.status_code, 304, "no kb index yet: the ETag is the graph's, never the frontmatter's")
            kb.index()
            fresh = self.anchors(client, **{"If-None-Match": tag})
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertNotEqual(fresh.headers["etag"], tag)
        base = next(e for e in fresh.json()["entities"] if e["id"] == self.ids["base"]["id"])
        self.assertEqual(base["paths"], ["core/edited_by_hand.py"])

    def test_project_is_required_and_validated(self):
        with self.sandbox() as (clients, _home):
            client = clients[TENANT_A][0]
            self.assertEqual(client.get(f"{URL}/anchors").status_code, 422)
            self.assertEqual(self.anchors(client, "../etc").status_code, 422)
            self.assertEqual(self.anchors(client, "A" * 5).status_code, 422)
            self.assertEqual(self.anchors(client, "x" * 29).status_code, 422)
            self.assertEqual(self.anchors(client, "nope").status_code, 404)

    def test_requires_a_session(self):
        with self.sandbox() as (clients, _home):
            client = clients[TENANT_A][0]
            client.cookies.clear()
            r = self.anchors(client)
        self.assertIn(r.status_code, (401, 403))

    def test_a_graph_above_the_limit_is_413_and_recorded_once(self):
        """Five requests on a graph above the limit: five 413s, ONE record - the verdict is remembered for the ETag."""
        with self.sandbox() as (clients, home):
            from corvin_console.routes import plugins_corvin_knowledge_api as kg  # noqa: PLC0415 - the sandbox's module

            with mock.patch.object(kg, "_GRAPH_MAX_BYTES", 100):
                codes = [self.anchors(clients[TENANT_A][0]).status_code for _ in range(5)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual(codes, [413] * 5)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error"])

    def test_crafted_rows_never_fail_the_build(self):
        """An embedded NUL (absolute and relative), a uid that is not text, and a row whose read raises: each is skipped,
        the index is served (never a 500), and repeated requests record nothing more."""
        kb = fx.Kb(self.tmp / f"bound-nul-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        bad = [{"uid": "01EEEEEEEEEEEEEEEEEEEEEE01", "id": "ADR-9201", "path": str(kb.repo) + "/decisions/x\u0000.md"},
               {"uid": "01EEEEEEEEEEEEEEEEEEEEEE02", "id": "ADR-9202", "path": "decisions/x\u0000.md"},
               {"uid": {"not": "text"}, "id": "ADR-9203", "path": "decisions/y.md"},
               {"uid": "01EEEEEEEEEEEEEEEEEEEEEE04", "id": "ADR-9204", "path": "decisions/raises.md"}]
        with (kb.repo / "kb" / "graph" / "entities.jsonl").open("a", encoding="utf-8") as fh:
            for row in bad:
                fh.write(json.dumps({"type": "decision", "title": "bad", "status": "accepted", **row}) + "\n")
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            real = kb_nav_index._read_meta

            def flaky(ctx, row, **k):
                if row.get("id") == "ADR-9204":
                    raise ValueError("a crafted row that makes a path call fail")
                return real(ctx, row, **k)

            with mock.patch.object(kb_nav_index, "_read_meta", side_effect=flaky):
                rs = [self.anchors(clients[TENANT_A][0]) for _ in range(3)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        for r in rs:
            self.assertEqual(r.status_code, 200, r.text[:200])
        body = rs[0].json()
        assert_contract(self, body)
        self.assertEqual(body["kb"]["entities"], 6)
        self.assertEqual(body["kb"]["skipped"], 4)
        self.assertEqual(body["kb"]["skipped_reasons"]["outside_kb"], 2, body["kb"])    # NUL: refused lexically
        self.assertEqual(body["kb"]["skipped_reasons"]["unreadable"], 2, body["kb"])
        self.assertEqual([x["details"]["outcome"] for x in recs], ["ok"])

    def _count_builds(self, kb_nav_index):
        calls = []
        real = kb_nav_index._payload

        def counting(*a, **k):
            calls.append(1)
            return real(*a, **k)

        patcher = mock.patch.object(kb_nav_index, "_payload", side_effect=counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_an_unwritable_cache_folder_means_one_build_and_one_record(self):
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions and a non-root user")
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            nav = home / "tenants" / TENANT_A / "global" / "ide_nav"
            nav.mkdir(parents=True)
            nav.chmod(0o500)                               # read-only: the KB folder cannot be created in it
            self.addCleanup(nav.chmod, 0o700)
            builds = self._count_builds(kb_nav_index)
            rs = [self.anchors(clients[TENANT_A][0]) for _ in range(4)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
            self.assertFalse((nav / "corvin").exists())
        self.assertEqual([r.status_code for r in rs], [200] * 4)
        self.assertEqual({r.content for r in rs}, {rs[0].content})
        self.assertEqual(len(builds), 1)
        self.assertEqual(len(recs), 1)

    def test_a_linked_cache_folder_means_one_build_and_one_record(self):
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            nav = home / "tenants" / TENANT_A / "global" / "ide_nav"
            elsewhere = home / "elsewhere"
            elsewhere.mkdir()
            nav.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(elsewhere, nav)
            builds = self._count_builds(kb_nav_index)
            rs = [self.anchors(clients[TENANT_A][0]) for _ in range(4)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
            self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual([r.status_code for r in rs], [200] * 4)
        self.assertEqual(len(builds), 1)
        self.assertEqual(len(recs), 1)

    _FIELDS = ("paths", "docs", "commits", "renumbered_from", "epic", "initiative", "done_evidence", "links",
               "depends_on", "supersedes", "uid", "id")
    _HOSTILE_YAML = ("[{a: 1}]", "{a: 1}", "0x" + "f" * 4000, "[0x" + "f" * 4000 + "]", "true", "[true, false]",
                     "null", "[[nested, [deeper]]]", "'" + "x" * 20000 + "'", "2020-01-01", "[2020-01-01]",
                     ".nan", "[.inf, -.inf, 123456789012345678901234567890]",
                     "[{rel: [depends_on], to: X}]", "[{rel: depends_on, to: {a: 1}}]",
                     "[{rel: depends_on, to: 0x" + "f" * 4000 + "}]", "[{rel: implements, to: [a, b]}]",
                     "{call_site: [{a: 1}], e2e_test: 0x" + "f" * 4000 + ", commit: true, repo: [[x]]}",
                     '"\\ud800"', '["\\ud83d", ok]', '"a\\udfffb"', '{call_site: "\\ud800", repo: "\\ud83d"}',
                     '[{rel: depends_on, to: "\\ud800"}]')

    @staticmethod
    def _set_raw(path, key, raw_yaml):
        """Replace (or add) one top-level frontmatter key with a RAW YAML value - what an author could type."""
        text = path.read_text(encoding="utf-8")
        head, rest = text[3:].split("\n---", 1)
        out, skip = [], False
        for line in head.strip("\n").split("\n"):
            if line and not line[0].isspace() and ":" in line:
                skip = line.split(":", 1)[0] == key
            if not skip:
                out.append(line)
        out.append(f"{key}: {raw_yaml}")
        path.write_text("---\n" + "\n".join(out) + "\n---" + rest, encoding="utf-8")

    def _hostile_kb(self, name):
        kb = fx.Kb(self.tmp / f"{name}-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        return kb

    def test_hostile_frontmatter_values_never_fail_the_build(self):
        """Every frontmatter field the builder reads x a table of hostile YAML values: the build never raises, the
        payload is schema-valid and every entity is still served (the hostile value is ignored, never converted)."""
        kb = self._hostile_kb("bound-fuzz")
        f = kb.file_of(self.ids["base"]["id"])
        original = f.read_text(encoding="utf-8")
        failures = []
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            n = 0
            for field in self._FIELDS:
                for raw in self._HOSTILE_YAML:
                    f.write_text(original, encoding="utf-8")
                    self._set_raw(f, field, raw)
                    n += 1
                    try:
                        payload = kb_nav_index.build(TENANT_A, "corvin")
                    except Exception as exc:  # noqa: BLE001 - collected, asserted below
                        failures.append((field, raw[:40], type(exc).__name__))
                        continue
                    import jsonschema  # noqa: PLC0415

                    errs = [e.message for e in jsonschema.Draft202012Validator(_SCHEMA).iter_errors(payload)]
                    if errs or payload["kb"]["entities"] != 6:
                        failures.append((field, raw[:40], errs[:1] or payload["kb"]))
        f.write_text(original, encoding="utf-8")
        self.assertEqual(n, len(self._FIELDS) * len(self._HOSTILE_YAML))
        self.assertEqual(failures, [])

    def test_hostile_frontmatter_over_http_is_200_with_one_record(self):
        kb = self._hostile_kb("bound-fuzz-http")
        f = kb.file_of(self.ids["base"]["id"])
        self._set_raw(f, "links", "[{rel: [depends_on], to: X}]")
        self._set_raw(f, "paths", "[0x" + "f" * 4000 + "]")
        self._set_raw(f, "docs", "[{a: 1}, [x], true, null]")
        self._set_raw(f, "commits", "0x" + "f" * 4000)
        self._set_raw(f, "renumbered_from", "[2020-01-01, .nan]")
        self._set_raw(f, "epic", "{a: 1}")
        self._set_raw(f, "done_evidence", "{call_site: [{a: 1}], e2e_test: 0x" + "f" * 4000 + ", commit: true}")
        kb.index()
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            rs = [self.anchors(clients[TENANT_A][0]) for _ in range(3)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual([r.status_code for r in rs], [200] * 3, rs[0].text[:200])
        assert_contract(self, rs[0].json())
        self.assertEqual(rs[0].json()["kb"]["entities"], 6)
        self.assertEqual(len(recs), 1)

    def test_a_too_large_index_with_an_unwritable_cache_builds_once(self):
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions and a non-root user")
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            nav = home / "tenants" / TENANT_A / "global" / "ide_nav"
            nav.mkdir(parents=True)
            nav.chmod(0o500)
            self.addCleanup(nav.chmod, 0o700)
            builds = self._count_builds(kb_nav_index)
            with mock.patch.object(kb_nav_index, "MAX_PAYLOAD_BYTES", 300):
                codes = [self.anchors(clients[TENANT_A][0]).status_code for _ in range(4)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual(codes, [413] * 4)
        self.assertEqual(len(builds), 1)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error"])

    _BAD_REPO_VALUES = ("repo:Evil///attacker.example/share/x.py", "repo:Evil/C:/x", "repo:Evil/c:\\x.py",
                        "repo:Evil/\\\\attacker\\share\\x.py", "repo:Evil/a\\b.py", "repo:Evil/~/x", "repo:Evil/x:y.py",
                        "repo:Evil/a\x00b.py", "repo:\\\\attacker\\share\\x.py", "repo:/etc/passwd")

    def test_repo_qualified_paths_never_carry_an_absolute_or_unc_rest(self):
        """`repo:<Repo>/` followed by `//host/share`, a drive, `~`, a backslash, a colon or a NUL is refused in
        paths, docs and evidence (counted in kb.capped); a plain repo-qualified path is kept."""
        kb = self._hostile_kb("bound-repo-rest")
        f = kb.file_of(self.ids["base"]["id"])
        good = "repo:Corvin-Marketplace/plugins/ok/file.py"
        quoted = [json.dumps(v) for v in self._BAD_REPO_VALUES]
        self._set_raw(f, "paths", "[" + ", ".join(quoted + [json.dumps(good)]) + "]")
        self._set_raw(f, "docs", "[" + ", ".join(quoted) + "]")
        t = kb.file_of(self.ids["task"]["id"])
        self._set_raw(t, "done_evidence", "{call_site: " + quoted[0] + ", e2e_test: " + quoted[3]
                      + ", commit: c836f779b, repo: CorvinOS}")
        kb.index()
        with self.sandbox() as (clients, _home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            r = self.anchors(clients[TENANT_A][0])
        self.assertEqual(r.status_code, 200, r.text[:200])
        body = r.json()
        assert_contract(self, body)
        by_id = {e["id"]: e for e in body["entities"]}
        self.assertEqual(by_id[self.ids["base"]["id"]]["paths"], [good])
        self.assertEqual(by_id[self.ids["base"]["id"]]["docs"], [])
        ev = by_id[self.ids["task"]["id"]]["evidence"]
        self.assertEqual((ev["call_site"], ev["e2e_test"], ev["commit"]), (None, None, "c836f779b"))
        self.assertEqual(body["kb"]["capped"], 2 * len(self._BAD_REPO_VALUES) + 2)
        for bad in ("attacker", "C:/x", "c:\\", "passwd", "a\\b", "x:y", "\x00"):
            self.assertNotIn(bad, json.dumps([e["paths"] + e["docs"] + [str(e["evidence"])] for e in body["entities"]]))

    def test_bad_graph_lines_are_skipped_and_every_reader_survives(self):
        """An invalid UTF-8 byte and a pathologically nested line in entities.jsonl: anchors, /graph and /doc all answer
        200; the anchor index skips the two lines (unreadable) and records one build for three requests."""
        kb = self._hostile_kb("bound-badlines")
        with (kb.repo / "kb" / "graph" / "entities.jsonl").open("ab") as fh:
            fh.write(b'{"id": "ADR-9301", "title": "bad \xff\xfe byte", "path": "decisions/x.md"}\n')
            fh.write(b"[" * 200000 + b"]" * 200000 + b"\n")
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            client = clients[TENANT_A][0]
            rs = [self.anchors(client) for _ in range(3)]
            graph = client.get(f"{URL}/graph", params={"project": "corvin"})
            doc = client.get(f"{URL}/doc/{self.ids['base']['id']}", params={"project": "corvin"})
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual([r.status_code for r in rs], [200] * 3, rs[0].text[:200])
        body = rs[0].json()
        assert_contract(self, body)
        self.assertEqual(body["kb"]["entities"], 6)
        self.assertEqual(body["kb"]["skipped_reasons"]["unreadable"], 2, body["kb"])
        self.assertEqual(len(recs), 1)
        self.assertEqual(graph.status_code, 200, graph.text[:200])
        self.assertEqual(doc.status_code, 200, doc.text[:200])
        self.assertEqual(doc.json()["entity"]["title"], "Navigation base decision")

    def test_an_unreadable_graph_is_an_error_state_recorded_once(self):
        """Backstop: whatever the graph read raises (beyond its size limit) ends as graph_state error /
        graph_unreadable, never cached and without an ETag - three requests, one record."""
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            with mock.patch.object(kb_nav_index, "_read_graph_rows", side_effect=MemoryError("cannot parse")):
                rs = [self.anchors(clients[TENANT_A][0]) for _ in range(3)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual([r.status_code for r in rs], [200] * 3, rs[0].text[:200])
        body = rs[0].json()
        assert_contract(self, body)
        self.assertEqual((body["kb"]["graph_state"], body["kb"]["error_reason"]), ("error", "graph_unreadable"))
        self.assertNotIn("etag", rs[0].headers)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error"])

    def test_an_unreadable_graph_file_is_never_cached_as_an_empty_index(self):
        """entities.jsonl without read permission: graph_unreadable, no ETag, one record for two requests - and once
        the permission is restored (size and mtime unchanged, so the ETag is too) the real index is served, not a
        cached empty one."""
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions and a non-root user")
        kb = self._hostile_kb("bound-eacces")
        g = kb.repo / "kb" / "graph" / "entities.jsonl"
        before = g.stat().st_mtime_ns
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            client = clients[TENANT_A][0]
            g.chmod(0)
            try:
                rs = [self.anchors(client) for _ in range(2)]
            finally:
                g.chmod(0o644)
            self.assertEqual(g.stat().st_mtime_ns, before)
            fixed = self.anchors(client)
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        for r in rs:
            self.assertEqual(r.status_code, 200, r.text[:200])
            body = r.json()
            assert_contract(self, body)
            self.assertEqual((body["kb"]["graph_state"], body["kb"]["error_reason"]), ("error", "graph_unreadable"))
            self.assertNotIn("etag", r.headers)
        self.assertEqual(fixed.json()["kb"]["graph_state"], "ok")
        self.assertEqual(fixed.json()["kb"]["entities"], 6)
        self.assertIn("etag", fixed.headers)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error", "ok"])

    def test_an_entity_file_with_a_utf8_bom_keeps_its_anchors(self):
        """A UTF-8 BOM before the frontmatter (Windows editors) is stripped as the engine does: anchors are served, in
        place and after a move, and /doc shows the same frontmatter."""
        kb = self._hostile_kb("bound-bom")
        f = kb.file_of(self.ids["base"]["id"])
        f.write_bytes(b"\xef\xbb\xbf" + f.read_bytes())
        kb.index()
        g = kb.repo / "kb" / "graph" / "entities.jsonl"
        g.write_bytes(b"\xef\xbb\xbf" + g.read_bytes())        # and a BOM before the graph's first line
        moved = self.tmp / f"bom-moved-{os.getpid()}"
        shutil.copytree(kb.repo, moved, symlinks=True)
        for where in (kb.repo, moved):
            with self.subTest(kb=where.name), self.sandbox() as (clients, _home), \
                    mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(where)}):
                client = clients[TENANT_A][0]
                body = self.anchors(client).json()
                doc = client.get(f"{URL}/doc/{self.ids['base']['id']}", params={"project": "corvin"})
                base = next(e for e in body["entities"] if e["id"] == self.ids["base"]["id"])
                self.assertIn("core/plugins/", base["paths"])
                self.assertEqual(base["former_ids"], ["ADR-0999"])
                self.assertEqual(body["kb"]["skipped"], 0)
                self.assertEqual(body["kb"]["entities"], 6)
                if where == kb.repo:                       # /doc reads the graph's path, which names the original
                    self.assertEqual(doc.status_code, 200, doc.text[:200])
                    self.assertEqual(doc.json()["frontmatter"].get("former_ids", doc.json()["frontmatter"].get(
                        "renumbered_from")), ["ADR-0999"])
                    self.assertNotIn("\ufeff", doc.json()["markdown"])

    def test_lone_surrogates_in_a_hand_written_graph_are_never_served(self):
        """A JSON `\\ud800` escape in a graph row's title/type, or in its uid: the shared graph reader skips such a row
        (it cannot be served) - anchors, /graph and /doc always answer, three anchor requests make one record."""
        kb = self._hostile_kb("bound-surrogate")
        own = kb.repo / "decisions" / "ADR-9401-surrogate.md"
        own.write_text("---\nid: ADR-9401\nuid: 01FFFFFFFFFFFFFFFFFFFFFF01\npaths: [core/s.py]\n---\nx\n", encoding="utf-8")
        with (kb.repo / "kb" / "graph" / "entities.jsonl").open("a", encoding="utf-8") as fh:
            fh.write('{"uid": "01FFFFFFFFFFFFFFFFFFFFFF01", "id": "ADR-9401", "type": "decision\\ud800", '
                     '"title": "bad \\ud800 title \\ud83d", "status": "accepted", '
                     f'"path": {json.dumps(str(own))}}}\n')
            fh.write('{"uid": "01FFFF\\ud800FFFFFFFFFFFFFF02", "id": "ADR-9402", "title": "x", "path": "decisions/y.md"}\n')
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            client = clients[TENANT_A][0]
            rs = [self.anchors(client) for _ in range(3)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
            graph = client.get(f"{URL}/graph", params={"project": "corvin"})
            doc = client.get(f"{URL}/doc/{self.ids['base']['id']}", params={"project": "corvin"})
        self.assertEqual([r.status_code for r in rs], [200] * 3, rs[0].text[:200])
        body = rs[0].json()
        assert_contract(self, body)
        self.assertEqual(body["kb"]["skipped_reasons"]["unreadable"], 2, body["kb"])     # both surrogate rows
        self.assertEqual(body["kb"]["entities"], 6)
        self.assertNotIn("ADR-9401", rs[0].text)
        self.assertEqual(len(recs), 1)
        self.assertEqual((graph.status_code, doc.status_code), (200, 200), graph.text[:200])
        self.assertNotIn("\\ud800", rs[0].text)

    def test_any_unexpected_build_failure_is_a_defined_state_recorded_once(self):
        """The class, not an instance: whatever internal step raises, the answer is 200 with graph_state error /
        build_failed (no ETag, no trace, no path), schema-valid, and three requests make exactly one record."""
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            with mock.patch.object(kb_nav_index, "_served_anchors", side_effect=ZeroDivisionError("unexpected")):
                rs = [self.anchors(clients[TENANT_A][0]) for _ in range(3)]
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
            after = self.anchors(clients[TENANT_A][0])        # the step works again: the real index, not a cached failure
        self.assertEqual([r.status_code for r in rs], [200] * 3, rs[0].text[:200])
        for r in rs:
            body = r.json()
            assert_contract(self, body)
            self.assertEqual((body["kb"]["graph_state"], body["kb"]["error_reason"]), ("error", "build_failed"))
            self.assertEqual(body["entities"], [])
            self.assertNotIn("etag", r.headers)
            self.assertNotIn("Traceback", r.text)
            self.assertNotIn(str(self.tmp), r.text)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error"])
        self.assertEqual(after.json()["kb"]["graph_state"], "ok")

    def _link_nav(self, home):
        nav = home / "tenants" / TENANT_A / "global" / "ide_nav"
        elsewhere = home / "elsewhere"
        elsewhere.mkdir()
        nav.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(elsewhere, nav)

    def test_with_the_lock_held_the_in_memory_answer_stands_in(self):
        """Cache folder unwritable (linked): the answer lives only in memory. A request that finds the build lock taken
        gets that answer (its own ETag) instead of a 503."""
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            self._link_nav(home)
            client = clients[TENANT_A][0]
            first = self.anchors(client)
            lock = kb_nav_index._build_lock(TENANT_A, "corvin")
            self.assertTrue(lock.acquire(blocking=False))
            try:
                busy = self.anchors(client)
            finally:
                lock.release()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(busy.status_code, 200, busy.text[:200])
        self.assertEqual(busy.headers["etag"], first.headers["etag"])
        self.assertEqual(busy.content, first.content)

    def test_with_the_lock_held_an_in_memory_too_large_verdict_is_413(self):
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            self._link_nav(home)
            client = clients[TENANT_A][0]
            with mock.patch.object(kb_nav_index, "MAX_PAYLOAD_BYTES", 300):
                first = self.anchors(client)
                lock = kb_nav_index._build_lock(TENANT_A, "corvin")
                self.assertTrue(lock.acquire(blocking=False))
                try:
                    busy = self.anchors(client)
                finally:
                    lock.release()
        self.assertEqual((first.status_code, busy.status_code), (413, 413), busy.text[:200])

    def test_an_older_builders_cache_is_not_served_while_the_lock_is_held(self):
        """With a build running, only a cache of the CURRENT builder may stand in; an older one is 503, never served."""
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            folder = home / "tenants" / TENANT_A / "global" / "ide_nav" / "corvin"
            folder.mkdir(parents=True)
            old_tag = '"nav1-0123456789abcdef"'
            stale = {"kb": {"project": "corvin", "anchor_repo": None, "graph_state": "ok", "built_at": None,
                            "entities": 0, "anchors": 0, "skipped": 0}, "etag": old_tag, "truncated": False,
                     "entities": []}
            (folder / "anchors.json").write_text(json.dumps({"etag": old_tag, "payload": stale}), encoding="utf-8")
            lock = kb_nav_index._build_lock(TENANT_A, "corvin")
            self.assertTrue(lock.acquire(blocking=False))
            try:
                r = self.anchors(clients[TENANT_A][0])
            finally:
                lock.release()
        self.assertEqual(r.status_code, 503, r.text[:200])
        self.assertEqual(r.headers.get("retry-after"), "5")

    def _big_rels_kb(self, name: str) -> "fx.Kb":
        """A copy of the bound KB whose dependent decision depends on 800 ids: its rels alone are ~10 KB."""
        kb = fx.Kb(self.tmp / f"{name}-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.set_fields(self.ids["dep"]["id"], depends_on=[f"ADR-{9000 + i}" for i in range(800)], supersedes=[],
                      links=[{"rel": "implements", "to": self.ids["concept"]["id"]}])
        kb.index()
        return kb

    def test_a_truncated_payload_fits_the_limit_and_is_cached(self):
        """Truncation drops rels and former_ids too, so the body is within the limit; the truncated index is cached:
        a second request is served from the cache - no second build, no second audit record."""
        kb = self._big_rels_kb("bound-trunc")
        limit = 5000
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            with mock.patch.object(kb_nav_index, "MAX_PAYLOAD_BYTES", limit):
                client = clients[TENANT_A][0]
                r = self.anchors(client)
                again = self.anchors(client)
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual(r.status_code, 200, r.text[:300])
        body = r.json()
        self.assertTrue(body["truncated"])
        self.assertLessEqual(len(r.content), limit)
        self.assertEqual(len(body["entities"]), 6)
        self.assertTrue(all(e["paths"] == [] and e["docs"] == [] and e["commits"] == [] and e["evidence"] is None
                            and e["former_ids"] == [] and e["rels"] == {"implements": [], "depends_on": [], "supersedes": []}
                            for e in body["entities"]))
        self.assertTrue(all(e["id"] and e["title"] for e in body["entities"]))
        assert_contract(self, body)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.content, r.content)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["truncated"])
        # anchors counts what is SERVED - none once the lists are dropped - in the payload and in the audit record
        self.assertEqual(body["kb"]["anchors"], 0)
        self.assertEqual(recs[0]["details"]["anchors"], 0)

    def test_an_index_too_large_even_truncated_is_413_once(self):
        """Still above the limit without its lists: 413, recorded once, and the next request is 413 from the cache."""
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            with mock.patch.object(kb_nav_index, "MAX_PAYLOAD_BYTES", 300):
                client = clients[TENANT_A][0]
                first, second = self.anchors(client), self.anchors(client)
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual((first.status_code, second.status_code), (413, 413), first.text)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error"])

    def test_a_cache_of_an_older_builder_is_never_served(self):
        """The builder version is part of the ETag: a cache written by the previous derivation (no skipped_reasons)
        for the same graph files is rebuilt, never served."""
        with self.sandbox() as (clients, home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            self.assertNotEqual(kb_nav_index.BUILDER_VERSION, "nav1")
            with mock.patch.object(kb_nav_index, "BUILDER_VERSION", "nav1"):
                old_tag = kb_nav_index.etag(self.bound.repo, "corvin", b"")
            stale = {"kb": {"project": "corvin", "anchor_repo": "CorvinOS", "graph_state": "ok",
                            "built_at": "2026-12-16T00:00:00Z", "entities": 0, "anchors": 0, "skipped": 0},
                     "etag": old_tag, "truncated": False, "entities": []}
            folder = home / "tenants" / TENANT_A / "global" / "ide_nav" / "corvin"
            folder.mkdir(parents=True)
            (folder / "anchors.json").write_text(json.dumps({"etag": old_tag, "payload": stale}), encoding="utf-8")
            r = self.anchors(clients[TENANT_A][0])
        self.assertEqual(r.status_code, 200)
        self.assertNotEqual(r.headers["etag"], old_tag)
        self.assertEqual(r.json()["kb"]["entities"], 6)
        assert_contract(self, r.json())

    def _concurrent(self, clients, kb_nav_index, started):
        """(slow build response, second response, seconds the second one took) - the second request arrives while
        the first one's build is running."""
        import httpx  # noqa: PLC0415

        tc = clients[TENANT_A][0]
        app, cookies = tc.app, dict(tc.cookies)

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                         cookies=cookies) as ac:
                slow = asyncio.create_task(ac.get(f"{URL}/anchors", params={"project": "corvin"}))
                deadline = time.monotonic() + 30
                while not started.is_set():
                    if time.monotonic() > deadline or slow.done():
                        raise AssertionError("the build never started")
                    await asyncio.sleep(0.01)
                t0 = time.perf_counter()
                second = await ac.get(f"{URL}/anchors", params={"project": "corvin"})
                took = time.perf_counter() - t0
                return await slow, second, took

        return asyncio.run(run())

    def _slow_payload(self, kb_nav_index, started):
        real = kb_nav_index._payload

        def slow(*a, **k):
            started.set()
            time.sleep(1.5)
            return real(*a, **k)

        patcher = mock.patch.object(kb_nav_index, "_payload", side_effect=slow)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_request_during_a_build_without_a_cache_is_503_at_once(self):
        """A second request does not wait on the build lock (no parked worker thread): 503 + Retry-After at once."""
        started = threading.Event()
        with self.sandbox() as (clients, _home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            self._slow_payload(kb_nav_index, started)
            built, second, took = self._concurrent(clients, kb_nav_index, started)
        self.assertEqual(built.status_code, 200)
        self.assertEqual(second.status_code, 503, second.text)
        self.assertEqual(second.headers.get("retry-after"), "5")
        self.assertLess(took, 0.5)

    def test_a_request_during_a_rebuild_gets_the_earlier_index_at_once(self):
        kb = fx.Kb(self.tmp / f"bound-stale-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        started = threading.Event()
        with self.sandbox() as (clients, _home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            old = self.anchors(clients[TENANT_A][0])
            time.sleep(0.01)
            kb.set_fields(self.ids["base"]["id"], paths=["core/rebuilt.py"])
            kb.index()
            self._slow_payload(kb_nav_index, started)
            built, second, took = self._concurrent(clients, kb_nav_index, started)
        self.assertEqual(second.status_code, 200, second.text[:200])
        self.assertEqual(second.headers["etag"], old.headers["etag"])
        self.assertEqual(second.content, old.content)
        self.assertNotEqual(built.headers["etag"], old.headers["etag"])
        self.assertLess(took, 0.5)

    def test_the_event_loop_stays_free_during_a_build(self):
        """A build that takes 1.5 s runs in a worker thread: /config answers meanwhile within 100 ms."""
        import httpx  # noqa: PLC0415

        started = threading.Event()

        with self.sandbox() as (clients, _home):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            real = kb_nav_index._payload

            def slow(*a, **k):
                started.set()
                time.sleep(1.5)
                return real(*a, **k)

            patcher = mock.patch.object(kb_nav_index, "_payload", side_effect=slow)
            patcher.start()
            self.addCleanup(patcher.stop)
            tc = clients[TENANT_A][0]
            app, cookies = tc.app, dict(tc.cookies)

            async def run():
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver", cookies=cookies) as ac:
                    build = asyncio.create_task(ac.get(f"{URL}/anchors", params={"project": "corvin"}))
                    deadline = time.monotonic() + 30
                    while not started.is_set():
                        if time.monotonic() > deadline or build.done():
                            raise AssertionError("the build never started")
                        await asyncio.sleep(0.01)
                    t0 = time.perf_counter()
                    cfg = await ac.get(f"{URL}/config")
                    cfg_s = time.perf_counter() - t0
                    built = await build
                    return cfg, cfg_s, built

            cfg, cfg_s, built = asyncio.run(run())
        self.assertEqual(cfg.status_code, 200, cfg.text)
        self.assertEqual(built.status_code, 200, built.text)
        print(f"\nconfig during build: {cfg_s * 1000:.1f} ms")
        self.assertLess(cfg_s, 0.1)


if __name__ == "__main__":
    unittest.main()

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
        self.assertEqual(payload["kb"]["skipped_reasons"]["outside_kb"], 2, payload["kb"])   # containment still holds
        ids = {e["id"] for e in payload["entities"]}
        self.assertNotIn(self.ids["dep"]["id"], ids)
        self.assertNotIn(self.ids["concept"]["id"], ids)
        self.assertNotIn("TOP-SECRET-PATH", json.dumps(payload))

    def test_a_copied_or_moved_kb_is_served_without_reindexing(self):
        """entities.jsonl stores the ABSOLUTE paths of the folder `kb index` last ran in. A copy (or a moved checkout)
        must still serve every entity: the stored path is mapped onto the KB root that is served."""
        src = fx.Kb(self.tmp / f"bound-orig-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, src.repo, symlinks=True)
        src.index()                                         # graph rows now name src.repo/...
        moved = self.tmp / f"elsewhere-{os.getpid()}" / "kb-moved"
        moved.parent.mkdir()
        shutil.copytree(src.repo, moved, symlinks=True)    # a copy: the original still exists
        renamed = self.tmp / f"renamed-{os.getpid()}"
        shutil.copytree(src.repo, renamed, symlinks=True)
        shutil.rmtree(src.repo)                             # a move: the indexed folder is gone
        rows = (moved / "kb" / "graph" / "entities.jsonl").read_text(encoding="utf-8")
        self.assertIn(str(src.repo), rows, "precondition: the graph names the folder it was indexed in")
        for where in (moved, renamed):
            with self.subTest(kb=where.name), self.sandbox() as (_clients, _home), \
                    mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(where)}):
                from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

                payload = kb_nav_index.build(TENANT_A, "corvin")
                self.assertEqual(payload["kb"]["skipped"], 0, payload["kb"])
                self.assertEqual(payload["kb"]["entities"], 6)
                self.assertEqual(payload["kb"]["graph_state"], "ok")
                base = next(e for e in payload["entities"] if e["id"] == self.ids["base"]["id"])
                self.assertEqual(base["docs"], ["docs/claude-ref/layer-plugins.md"])

    def test_a_kb_whose_entity_files_are_all_unreachable_says_so(self):
        """Mass skipping is surfaced, never an innocent-looking empty 200: graph_state 'error', counted reasons."""
        kb = fx.Kb(self.tmp / f"bound-gone-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
        for r in rows:
            r["path"] = f"/nowhere-{os.getpid()}/unrelated/{Path(r['path']).name}"
        p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            r = self.anchors(clients[TENANT_A][0])
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["entities"], [])
        self.assertEqual(body["kb"]["graph_state"], "error")
        self.assertEqual(body["kb"]["skipped"], 6)
        # absolute paths outside the served root: decided lexically (never stat'ed), so outside_kb
        self.assertEqual(body["kb"]["skipped_reasons"]["outside_kb"], 6)
        self.assertEqual(recs[-1]["details"]["outcome"], "error")

    def test_a_row_outside_the_kb_is_never_served_with_an_in_kb_file_of_the_same_name(self):
        """A row whose file lies OUTSIDE the KB (another source root, a crafted row) shares a file name with an in-KB
        entity: it is skipped as outside_kb, and the in-KB entity keeps its own anchors."""
        kb = fx.Kb(self.tmp / f"bound-alien-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        own = kb.file_of(self.ids["base"]["id"])
        other = self.tmp / f"Other-{os.getpid()}" / "decisions"
        other.mkdir(parents=True)
        alien = other / own.name
        alien.write_text("---\nid: ADR-9001\nuid: 01BBBBBBBBBBBBBBBBBBBBBBBB\npaths: [other/thing.py]\n---\nx\n", encoding="utf-8")
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"uid": "01BBBBBBBBBBBBBBBBBBBBBBBB", "id": "ADR-9001", "type": "decision",
                                 "title": "external", "status": "accepted", "path": str(alien)}) + "\n")
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            payload = kb_nav_index.build(TENANT_A, "corvin")
        ids = {e["id"]: e for e in payload["entities"]}
        self.assertNotIn("ADR-9001", ids)
        self.assertEqual(payload["kb"]["skipped_reasons"]["outside_kb"], 1, payload["kb"])
        self.assertIn("core/plugins/", ids[self.ids["base"]["id"]]["paths"])
        self.assertNotIn("other/thing.py", json.dumps(payload))

    def test_a_legacy_file_without_id_is_mapped_by_the_id_its_name_gives(self):
        """Legacy decisions carry no id/uid in their frontmatter (the engine derives ADR-0466 from `0466-...md`): after
        a move they are still served; a foreign row with another id and the same file name is still refused."""
        src = self.tmp / f"bound-legacy-{os.getpid()}"
        shutil.copytree(self.bound.repo, src, symlinks=True)
        (src / "decisions" / "0466-legacy-decision.md").write_text(
            "---\ntitle: Legacy decision\nstatus: accepted\npaths: [core/legacy.py]\n---\nold\n", encoding="utf-8")
        fx.Kb(src, self.bound.engine).index()
        rows = (src / "kb" / "graph" / "entities.jsonl").read_text(encoding="utf-8")
        legacy = next(json.loads(x) for x in rows.splitlines() if '"ADR-0466"' in x)
        self.assertFalse(legacy.get("uid"), "precondition: a legacy row without uid")
        moved = self.tmp / f"legacy-moved-{os.getpid()}"
        shutil.copytree(src, moved, symlinks=True)
        shutil.rmtree(src)
        outside = self.tmp / f"Alien-{os.getpid()}" / "decisions"
        outside.mkdir(parents=True)
        (outside / "0466-legacy-decision.md").write_text("---\npaths: [alien.py]\n---\n", encoding="utf-8")
        with (moved / "kb" / "graph" / "entities.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"uid": None, "id": "ADR-0777", "type": "decision", "title": "alien", "status": "accepted",
                                 "path": str(outside / "0466-legacy-decision.md")}) + "\n")
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(moved)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            payload = kb_nav_index.build(TENANT_A, "corvin")
        ids = {e["id"]: e for e in payload["entities"]}
        self.assertEqual(ids["ADR-0466"]["paths"], ["core/legacy.py"])
        self.assertNotIn("ADR-0777", ids)
        self.assertEqual(payload["kb"]["skipped_reasons"]["outside_kb"], 1, payload["kb"])
        self.assertEqual(payload["kb"]["skipped"], 1)

    def test_a_legacy_row_from_another_source_root_is_not_served_by_its_file_name(self):
        """Same id and same legacy file name on both sides (no uid, no frontmatter id): the row whose file lies outside
        the KB is never served with the in-KB file - also when it comes FIRST in the graph."""
        kb = fx.Kb(self.tmp / f"bound-legacy2-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        (kb.repo / "decisions" / "0466-x.md").write_text("---\ntitle: in-KB\npaths: [inkb/only.py]\n---\nb\n",
                                                         encoding="utf-8")
        kb.index()
        other = self.tmp / f"OtherRoot-{os.getpid()}" / "decisions"
        other.mkdir(parents=True)
        (other / "0466-x.md").write_text("---\ntitle: other source\npaths: [other/thing.py]\n---\nb\n", encoding="utf-8")
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        alien = json.dumps({"uid": None, "id": "ADR-0466", "type": "decision", "title": "other source",
                            "status": "accepted", "path": str(other / "0466-x.md")}) + "\n"
        p.write_text(alien + p.read_text(encoding="utf-8"), encoding="utf-8")       # the outside row FIRST
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            payload = kb_nav_index.build(TENANT_A, "corvin")
        legacy = [e for e in payload["entities"] if e["id"] == "ADR-0466"]
        self.assertEqual([(e["title"], e["paths"]) for e in legacy], [("in-KB", ["inkb/only.py"])])
        self.assertEqual(payload["kb"]["skipped_reasons"]["outside_kb"], 1, payload["kb"])
        self.assertNotIn("other source", json.dumps(payload))

    def test_outside_kb_is_decided_without_touching_the_host_filesystem(self):
        """A crafted row naming a host path outside the KB is outside_kb whether or not that path exists - no
        existence oracle - and no filesystem call is made on it (absolute or ../ relative)."""
        kb = fx.Kb(self.tmp / f"bound-oracle-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        secret_dir = self.tmp / f"host-secret-{os.getpid()}"
        secret_dir.mkdir()
        secret = secret_dir / "probe-secret.md"
        secret.write_text("---\nuid: 01CCCCCCCCCCCCCCCCCCCCCCCC\n---\n", encoding="utf-8")
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        base = p.read_text(encoding="utf-8")
        climb = "../" * 12
        results = {}
        touched = []
        real_lexists, real_resolve = os.path.lexists, Path.resolve

        def lexists(x):
            touched.append(str(x))
            return real_lexists(x)

        def resolve(self_, *a, **k):
            touched.append(str(self_))
            return real_resolve(self_, *a, **k)

        for label, path in (("abs_exists", str(secret)), ("abs_absent", str(secret) + ".nope"),
                            ("rel_exists", climb + str(secret).lstrip("/")),
                            ("rel_absent", climb + str(secret).lstrip("/") + ".nope")):
            p.write_text(base + json.dumps({"uid": "01CCCCCCCCCCCCCCCCCCCCCCCC", "id": "ADR-9002", "type": "decision",
                                            "title": "probe", "status": "accepted", "path": path}) + "\n",
                         encoding="utf-8")
            with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
                from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

                with mock.patch("os.path.lexists", side_effect=lexists), \
                        mock.patch.object(Path, "resolve", resolve):
                    payload = kb_nav_index.build(TENANT_A, "corvin")
            results[label] = {k: v for k, v in payload["kb"]["skipped_reasons"].items() if v}
        p.write_text(base, encoding="utf-8")
        self.assertEqual(results, {k: {"outside_kb": 1} for k in results}, results)
        inside = (str(kb.repo), str(kb.repo.resolve()))
        self.assertTrue(any("host-secret" in t for t in touched), "positive control: the probe reached the locator")
        self.assertEqual([t for t in touched if "host-secret" in t and not t.startswith(inside)], [])

    _HOSTILE = ("/x/\\\\evil\\share\\ADR-0001-x.md", "/x/decisions/\\\\evil\\share\\ADR-0001-x.md",
                "/x/decisions/C:evil.md", "/x/a\\..\\..\\decisions\\ADR-0001-x.md", "/x/decisions/D:\\evil\\x.md")

    def test_windows_flavour_locator_never_leaves_the_root(self):
        """On a Windows host `root.joinpath('\\\\evil\\share\\x.md')` IS the UNC path: a stored part carrying `\`, `:`
        or a drive/anchor is refused before any filesystem call; every candidate stays lexically under the root."""
        from pathlib import PureWindowsPath  # noqa: PLC0415

        from corvin_console import kb_nav_index  # noqa: PLC0415

        root = PureWindowsPath(r"C:\kb")
        calls = []

        def lexists(x):
            calls.append(str(x))
            return True                                   # every candidate "exists": the suffix search yields all

        with mock.patch("os.path.lexists", side_effect=lexists):
            for raw in self._HOSTILE + (r"\\evil\share\decisions\ADR-0001-x.md",):
                with self.subTest(raw=raw):
                    loc = kb_nav_index._Locator(root, root)
                    cands = [c for c, _k, _r in loc.candidates(raw)]
                    self.assertTrue(all(c.is_relative_to(root) for c in cands), cands)
                    self.assertEqual(loc.lexical_reason(raw), "outside_kb")
            # positive control: a plain stored path is mapped (and stat'ed) under the root
            loc = kb_nav_index._Locator(root, root)
            self.assertIn(PureWindowsPath(r"C:\kb\decisions\ADR-0001-x.md"),
                          [c for c, _k, _r in loc.candidates("/old/kb/decisions/ADR-0001-x.md")])
        self.assertTrue(calls)
        self.assertEqual([c for c in calls if not c.lower().startswith("c:\\kb\\")], [])
        self.assertEqual([c for c in calls if "evil" in c], [])

    def test_posix_rows_with_backslash_or_colon_parts_are_outside_kb_without_a_filesystem_call(self):
        kb = fx.Kb(self.tmp / f"bound-unc-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        rows = list(self._HOSTILE) + [str(kb.repo) + "/decisions/\\\\evil\\share\\ADR-0001-x.md"]
        with p.open("a", encoding="utf-8") as fh:
            for i, raw in enumerate(rows):
                fh.write(json.dumps({"uid": f"01DDDDDDDDDDDDDDDDDDDDDD{i:02d}", "id": f"ADR-{9100 + i}",
                                     "type": "decision", "title": "x", "status": "accepted", "path": raw}) + "\n")
        touched = []
        real_lexists, real_resolve = os.path.lexists, Path.resolve

        def lexists(x):
            touched.append(str(x))
            return real_lexists(x)

        def resolve(self_, *a, **k):
            touched.append(str(self_))
            return real_resolve(self_, *a, **k)

        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            with mock.patch("os.path.lexists", side_effect=lexists), mock.patch.object(Path, "resolve", resolve):
                payload = kb_nav_index.build(TENANT_A, "corvin")
        self.assertEqual(payload["kb"]["entities"], 6)
        self.assertEqual(payload["kb"]["skipped_reasons"]["outside_kb"], len(rows), payload["kb"])
        self.assertEqual([t for t in touched if "evil" in t], [])

    def test_rows_matching_no_file_cannot_outrun_the_time_budget(self):
        """40 000 crafted rows of deep outside paths match nothing (no file read, no charge): the deadline is checked
        per row and per suffix candidate, so the build stops as budget_exceeded instead of running past it."""
        kb = fx.Kb(self.tmp / f"bound-flood-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        seg = "/".join("abcdefghijklmnopqr")
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        with p.open("a", encoding="utf-8") as fh:
            for i in range(40000):
                fh.write(json.dumps({"uid": f"u{i}", "path": f"/{seg}/f{i}.md"}, separators=(",", ":")) + "\n")
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            with mock.patch.object(kb_nav_index, "BUILD_TIME_BUDGET_S", 0.3):
                t0 = time.perf_counter()
                payload = kb_nav_index.build(TENANT_A, "corvin")
                took = time.perf_counter() - t0
        print(f"\nflood build: {took:.2f} s")
        self.assertEqual(payload["kb"]["error_reason"], "budget_exceeded", payload["kb"])
        self.assertLess(took, 1.5)

    def test_a_time_overrun_is_served_uncached_and_recorded_once(self):
        """A time overrun depends on the host's load: never cached, no ETag to revalidate, one record per ETag; once
        the host recovers the next request builds the real index."""
        kb = fx.Kb(self.tmp / f"bound-time-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            client = clients[TENANT_A][0]
            with mock.patch.object(kb_nav_index, "BUILD_TIME_BUDGET_S", -1.0):
                slow = [self.anchors(client) for _ in range(3)]
            recovered = self.anchors(client)
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        for r in slow:
            self.assertEqual(r.status_code, 200)
            self.assertEqual((r.json()["kb"]["graph_state"], r.json()["kb"]["error_reason"]), ("error", "budget_exceeded"))
            self.assertNotIn("etag", r.headers)
            self.assertIsNone(r.json()["etag"])
        self.assertEqual(recovered.json()["kb"]["graph_state"], "ok")
        self.assertEqual(recovered.json()["kb"]["entities"], 6)
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error", "ok"])

    def test_one_file_named_by_many_rows_is_parsed_once(self):
        """Ten rows naming one ~480 KB file of 44 000 paths: parsed once, served once, the rest counted duplicate."""
        kb = fx.Kb(self.tmp / f"bound-dup-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        f = kb.file_of(self.ids["concept"]["id"])
        text = f.read_text(encoding="utf-8")
        f.write_text(text.replace('paths: ["core/console/tests/**"]\n',
                                  "paths:\n" + "".join(f"  - p{i}\n" for i in range(44000)), 1), encoding="utf-8")
        kb.index()
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
        concept = next(r for r in rows if r["id"] == self.ids["concept"]["id"])
        p.write_text("".join(json.dumps(r) + "\n" for r in rows + [concept] * 9), encoding="utf-8")
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            t0 = time.perf_counter()
            payload = kb_nav_index.build(TENANT_A, "corvin")
            took = time.perf_counter() - t0
        print(f"\n10 rows on one big file: {took:.2f} s")
        self.assertEqual([e["id"] for e in payload["entities"]].count(self.ids["concept"]["id"]), 1)
        self.assertEqual(payload["kb"]["skipped_reasons"]["duplicate"], 9)
        self.assertLess(took, 4.0)

    def test_a_build_over_its_work_budget_ends_in_error_once(self):
        """Above the byte budget the build stops: graph_state error / budget_exceeded, no entities, recorded once and
        cached for its ETag (the next request is not a new build)."""
        kb = fx.Kb(self.tmp / f"bound-budget-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        with self.sandbox() as (clients, home), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            with mock.patch.object(kb_nav_index, "BUILD_BYTES_BUDGET", 400):
                client = clients[TENANT_A][0]
                first, second = self.anchors(client), self.anchors(client)
            recs = fx.chain_records(home, TENANT_A, "kb.nav_index_built")
        for r in (first, second):
            self.assertEqual(r.status_code, 200, r.text[:200])
            body = r.json()
            self.assertEqual((body["kb"]["graph_state"], body["kb"]["error_reason"]), ("error", "budget_exceeded"))
            self.assertEqual(body["entities"], [])
        self.assertEqual(first.headers["etag"], second.headers["etag"])
        self.assertEqual([x["details"]["outcome"] for x in recs], ["error"])

    def test_a_missed_inferred_root_falls_back_to_the_suffix_search(self):
        """Rows indexed under two different folders: once the first row fixes the inferred root, a row under that root
        whose relative part does not exist here is still found by its shorter suffix."""
        kb = fx.Kb(self.tmp / f"bound-tworoots-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        kb.index()
        p = kb.repo / "kb" / "graph" / "entities.jsonl"
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
        for n, r in enumerate(rows):
            rel = Path(r["path"]).relative_to(kb.repo)
            # the first row maps by /gone/kb/<rel>; the others sit under /gone/kb/extra/<rel> (same inferred root)
            r["path"] = str(Path("/gone-root/kb") / rel) if n == 0 else str(Path("/gone-root/kb/extra") / rel)
        p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            payload = kb_nav_index.build(TENANT_A, "corvin")
        self.assertEqual((payload["kb"]["entities"], payload["kb"]["skipped"]), (6, 0), payload["kb"])

    def test_a_huge_frontmatter_list_is_capped_in_linear_time(self):
        """A ~500 KB frontmatter list (44 000 entries) costs linear time and is capped; the drop is counted."""
        kb = fx.Kb(self.tmp / f"bound-huge-{os.getpid()}", self.bound.engine)
        shutil.copytree(self.bound.repo, kb.repo, symlinks=True)
        f = kb.file_of(self.ids["concept"]["id"])
        text = f.read_text(encoding="utf-8")
        huge = "paths:\n" + "".join(f"  - p{i}\n" for i in range(44000))
        f.write_text(text.replace("paths: [\"core/console/tests/**\"]\n", huge, 1), encoding="utf-8")
        self.assertLessEqual(f.stat().st_size, 512 * 1024)
        kb.index()
        with self.sandbox() as (_c, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb.repo)}):
            from corvin_console import kb_nav_index  # noqa: PLC0415 - the sandbox's module

            t0 = time.perf_counter()
            payload = kb_nav_index.build(TENANT_A, "corvin")
            took = time.perf_counter() - t0
        concept = next(e for e in payload["entities"] if e["id"] == self.ids["concept"]["id"])
        self.assertEqual(len(concept["paths"]), kb_nav_index.MAX_LIST_ITEMS)
        self.assertEqual(concept["paths"][:2], ["p0", "p1"])
        self.assertEqual(payload["kb"]["capped"], 44000 - kb_nav_index.MAX_LIST_ITEMS)
        print(f"\nhuge list build: {took:.2f} s")
        self.assertLess(took, 4.0)      # YAML parse ~1 s; the quadratic dedupe alone took ~9 s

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

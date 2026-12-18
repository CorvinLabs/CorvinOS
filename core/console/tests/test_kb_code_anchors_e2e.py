"""ADR-2355: ``GET /v1/console/plugins/corvin-knowledge/code-anchors`` - line-level anchors of one KB.

Real console router, real sessions of two tenants, fixture KBs made with the real engine. The index that is served in the
last class is produced by the REAL ``code_anchors.py build`` over a throwaway git repository (a commit that names an
entity id, a line that mentions it, a later edit that moves the line), so what is asserted is the whole chain
KB + git -> index -> HTTP, not a hand-written row.

Pinned: one question per call (422), tenant isolation (a foreign project is 404, another tenant never sees tenant A's
rows), a missing index is ``state: missing`` with no rows, malformed or path-escaping rows are dropped and counted, a
rebuilt file replaces the cached parse, the line filter keeps file-level rows, the answer is capped and says so.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kb_nav_fixture as fx  # noqa: E402
from _kb_nav_fixture import TENANT_A, TENANT_B, URL, NavCase  # noqa: E402

_SCRIPT = Path(os.environ.get("CORVIN_CODE_ANCHORS_SCRIPT") or (fx._KB_SCRIPTS / "code_anchors.py"))


def _row(**kw) -> dict:
    base = {"e": "ADR-0001", "u": "UID0001", "t": "decision", "r": "CorvinOS", "p": "src/a.py", "s": 10, "n": 5, "k": "blame"}
    base.update(kw)
    return base


def _write_index(kb_repo: Path, rows: list, meta: dict | None = None) -> None:
    d = kb_repo / "kb" / "anchors"
    d.mkdir(parents=True, exist_ok=True)
    (d / "anchors.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (d / "meta.json").write_text(json.dumps(meta or {"heads": {"CorvinOS": "a" * 40}, "entities": 3,
                                                      "kinds": {"blame": 1}, "dangling_total": 0}), encoding="utf-8")


class CodeAnchorsRoute(NavCase):
    def kb_copy(self, name: str) -> Path:
        kb = self.tmp / name
        if kb.exists():
            shutil.rmtree(kb)
        shutil.copytree(self.bound.repo, kb, symlinks=True)
        shutil.rmtree(kb / "kb" / "anchors", ignore_errors=True)
        return kb

    def get(self, client, **params):
        params.setdefault("project", "corvin")
        return client.get(f"{URL}/code-anchors", params=params)

    def test_missing_index_is_an_empty_state_not_an_error(self):
        kb = self.kb_copy("kb-missing")
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            r = self.get(clients[TENANT_A][0], repo="CorvinOS", path="src/a.py")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["kb"]["state"], "missing")
        self.assertEqual(r.json()["rows"], [])

    def test_exactly_one_question_per_call(self):
        kb = self.kb_copy("kb-422")
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            c = clients[TENANT_A][0]
            self.assertEqual(self.get(c).status_code, 422)                                     # nothing asked
            self.assertEqual(self.get(c, path="src/a.py").status_code, 422)                    # a path without its repo
            self.assertEqual(self.get(c, entity="ADR-0001", repo="CorvinOS", path="x").status_code, 422)   # two questions
            self.assertEqual(c.get(f"{URL}/code-anchors", params={"entity": "ADR-0001"}).status_code, 422)  # no project
            self.assertEqual(self.get(c, entity="ADR 0001; rm").status_code, 422)             # a shape no id has

    def test_file_line_and_entity_lookups_in_rank_order(self):
        kb = self.kb_copy("kb-rows")
        _write_index(kb, [
            _row(k="path", s=0, n=0, via="paths"),
            _row(k="blame", s=10, n=5, c="b" * 40, via="frontmatter", sym="mod.func"),
            _row(k="mention", s=12, n=1, via="text"),
            _row(k="blame", s=40, n=3, c="c" * 40, e="ADR-0002", u="UID0002"),
            _row(p="src/other.py", s=1, n=1, k="mention"),
        ])
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            c = clients[TENANT_A][0]
            whole = self.get(c, repo="CorvinOS", path="src/a.py").json()
            at12 = self.get(c, repo="CorvinOS", path="src/a.py", line=12).json()
            at41 = self.get(c, repo="CorvinOS", path="src/a.py", line=41).json()
            by_id = self.get(c, entity="ADR-0002").json()
            by_uid = self.get(c, entity="UID0002").json()
            other_repo = self.get(c, repo="Elsewhere", path="src/a.py").json()
        self.assertEqual(whole["kb"]["state"], "ok")
        self.assertEqual(whole["kb"]["rows"], 5)
        self.assertEqual([r["k"] for r in whole["rows"]], ["mention", "blame", "blame", "path"])   # strongest first
        self.assertEqual([r["k"] for r in at12["rows"]], ["mention", "blame", "path"])             # + the file-level row
        self.assertEqual({r["e"] for r in at41["rows"]}, {"ADR-0002", "ADR-0001"})                  # path row has no lines
        self.assertEqual(by_id["rows"], by_uid["rows"])
        self.assertEqual(by_id["rows"][0]["p"], "src/a.py")
        self.assertEqual(other_repo["rows"], [])

    def test_a_confident_match_sorts_before_a_weak_one_on_the_same_line(self):
        """code_anchors.py's own Index.resolve() deliberately also returns the entity a renumbered
        id USED to belong to (q="former") alongside whoever holds that number now, and lists the
        live one first - a comment naming an old number must still find what it meant. The final
        row order used to re-sort by entity id afterward and threw that ordering away: a line
        naming two renumbered ids resolved to 4 entities, confident and stale mixed together with
        no signal for which a lens/hover should show first. Both rows are still present either
        way - this is about ORDER, not disclosure."""
        kb = self.kb_copy("kb-quality-order")
        _write_index(kb, [
            _row(e="ADR-9999", u="UID9999", k="mention", s=5, n=1, q="ambiguous"),
            _row(e="ADR-0001", u="UID0001", k="mention", s=5, n=1),               # no "q" -> confident
            _row(e="ADR-0002", u="UID0002", k="mention", s=5, n=1, q="former"),
        ])
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            body = self.get(clients[TENANT_A][0], repo="CorvinOS", path="src/a.py", line=5).json()
        self.assertEqual([r["e"] for r in body["rows"]], ["ADR-0001", "ADR-0002", "ADR-9999"])

    def test_hostile_rows_are_dropped_and_counted(self):
        kb = self.kb_copy("kb-hostile")
        _write_index(kb, [
            _row(),
            _row(p="/etc/passwd"), _row(p="../../secret"), _row(p="a/../../b"), _row(p="C:\\x\\y"), _row(p="~/x"),
            _row(k="exec"), _row(r="../Repo"), _row(c="not-a-hash"), _row(s=-1), _row(n="five"), _row(e=""),
        ])
        with open(kb / "kb" / "anchors" / "anchors.jsonl", "a", encoding="utf-8") as fh:
            fh.write("{not json\n[]\n")
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            body = self.get(clients[TENANT_A][0], entity="ADR-0001").json()
        self.assertEqual(len(body["rows"]), 1)
        self.assertEqual(body["kb"]["rows"], 1)
        self.assertEqual(body["kb"]["dropped"], 13)
        self.assertNotIn("passwd", json.dumps(body))

    def test_answer_is_capped_and_says_so(self):
        kb = self.kb_copy("kb-cap")
        _write_index(kb, [_row(s=i + 1, n=1) for i in range(2100)])
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            body = self.get(clients[TENANT_A][0], repo="CorvinOS", path="src/a.py").json()
        self.assertEqual(len(body["rows"]), 2000)
        self.assertTrue(body["truncated"])

    def test_a_rebuilt_index_replaces_the_cached_parse(self):
        kb = self.kb_copy("kb-rebuild")
        _write_index(kb, [_row()])
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            c = clients[TENANT_A][0]
            self.assertEqual(len(self.get(c, entity="ADR-0001").json()["rows"]), 1)
            time.sleep(0.02)
            _write_index(kb, [_row(), _row(s=50, n=2, k="mention")])
            self.assertEqual(len(self.get(c, entity="ADR-0001").json()["rows"]), 2)

    def test_tenant_isolation(self):
        kb = self.kb_copy("kb-iso")
        _write_index(kb, [_row()])
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            a, b = clients[TENANT_A][0], clients[TENANT_B][0]
            own = self.get(a, entity="ADR-0001")
            foreign_project = self.get(b, entity="ADR-0001", project="alpha")     # alpha belongs to tenant A
            b_own_kb = self.get(b, entity="ADR-0001")                             # tenant B has no KB of its own
        self.assertEqual(len(own.json()["rows"]), 1)
        self.assertEqual(foreign_project.status_code, 404)
        self.assertEqual(foreign_project.json()["detail"], "no such project")
        self.assertEqual(b_own_kb.status_code, 200)
        self.assertEqual(b_own_kb.json()["rows"], [])
        self.assertEqual(b_own_kb.json()["kb"]["state"], "missing")

    def test_a_symlinked_index_is_refused(self):
        kb = self.kb_copy("kb-symlink")
        real = self.tmp / "elsewhere.jsonl"
        real.write_text(json.dumps(_row()) + "\n", encoding="utf-8")
        (kb / "kb" / "anchors").mkdir(parents=True)
        os.symlink(real, kb / "kb" / "anchors" / "anchors.jsonl")
        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            body = self.get(clients[TENANT_A][0], entity="ADR-0001").json()
        self.assertEqual(body["kb"]["state"], "refused")
        self.assertEqual(body["rows"], [])


@unittest.skipUnless(_SCRIPT.is_file(), "code_anchors.py not next to the engine (set CORVIN_CODE_ANCHORS_SCRIPT)")
class RealIndexOverHttp(NavCase):
    """The index is built by the real script from real git history, then read through the real route."""

    def git(self, repo: Path, *args: str) -> str:
        return fx.sh("git", *args, cwd=repo)

    def test_commit_bound_and_mention_anchors_follow_a_moved_line(self):
        kb = self.tmp / "kb-real"
        if kb.exists():
            shutil.rmtree(kb)
        shutil.copytree(self.bound.repo, kb, symlinks=True)
        ent = self.ids["base"]["id"]
        code = self.tmp / "code-real"
        if code.exists():
            shutil.rmtree(code)
        code.mkdir()
        fx.sh("git", "init", "-q", "-b", "main", cwd=code)
        (code / "src").mkdir()
        (code / "src" / "mod.py").write_text("import os\n\n\ndef alpha():\n    return 1\n", encoding="utf-8")
        self.git(code, "add", "-A")
        self.git(code, "commit", "-q", "-m", "init")
        (code / "src" / "mod.py").write_text(
            "import os\n\n\ndef alpha():\n    return 1\n\n\ndef beta():\n    # " + ent + " decides this\n    return 2\n", encoding="utf-8")
        self.git(code, "add", "-A")
        self.git(code, "commit", "-q", "-m", f"feat: beta ({ent})")
        bound_sha = self.git(code, "rev-parse", "HEAD").strip()
        (code / "src" / "mod.py").write_text("# header added later\n" + (code / "src" / "mod.py").read_text(encoding="utf-8"),
                                              encoding="utf-8")                          # shifts every line by one
        self.git(code, "add", "-A")
        self.git(code, "commit", "-q", "-m", "docs: header")

        built = subprocess.run([sys.executable, "-I", str(_SCRIPT), "--kb", str(kb), "build", "--repo-map", f"Code={code}"],
                               capture_output=True, text=True, timeout=180)
        self.assertEqual(built.returncode, 0, built.stderr)

        with self.sandbox() as (clients, _h), mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}):
            c = clients[TENANT_A][0]
            by_entity = c.get(f"{URL}/code-anchors", params={"project": "corvin", "entity": ent}).json()
            at_line = c.get(f"{URL}/code-anchors", params={"project": "corvin", "repo": "Code", "path": "src/mod.py",
                                                           "line": 10}).json()
        code_rows = [r for r in by_entity["rows"] if r["r"] == "Code"]
        mention = [r for r in code_rows if r["k"] == "mention"]
        blame = [r for r in code_rows if r["k"] == "blame"]
        # the id sits on line 10 now (line 9 before the header was added) - the mention is exact AT HEAD
        self.assertEqual([(r["s"], r["n"]) for r in mention], [(10, 1)])
        self.assertEqual(mention[0].get("sym"), "beta")
        # the commit that named the entity still owns its three lines, found through blame, shifted with the file
        self.assertEqual(len(blame), 1, code_rows)
        self.assertEqual(blame[0]["c"], bound_sha)
        self.assertEqual((blame[0]["s"], blame[0]["n"]), (7, 5))
        self.assertEqual(blame[0]["via"], "message")
        self.assertIn(bound_sha, [r.get("c") for r in at_line["rows"]])
        self.assertEqual({r["e"] for r in at_line["rows"]}, {ent})


if __name__ == "__main__":
    unittest.main()

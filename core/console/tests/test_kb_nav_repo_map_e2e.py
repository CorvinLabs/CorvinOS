"""T-0600 / ADR-2352 decisions 5 and 6: ``GET``/``PUT /v1/console/plugins/corvin-knowledge/ide-nav/repos``.

Real console router, real sessions, sandboxed home and chain. Pinned here: the seeded default is computed and never
written; the PUT needs the CSRF token; a remote with user information is refused (422) and its token lands in no file,
no response and no log line; a foreign ``kb`` / a bad name / too many entries are 422; the write is AUDIT-FIRST (the
record precedes the file, a refused record answers 503 and leaves the old file byte-identical); the chain verifies.
"""
from __future__ import annotations

import json
import logging
import os
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kb_nav_fixture as fx  # noqa: E402
from _kb_nav_fixture import TENANT_A, TENANT_B, URL, NavCase  # noqa: E402

_SCHEMA = json.loads((Path(__file__).resolve().parent / "fixtures" / "kb_nav" / "repos.schema.json").read_text(encoding="utf-8"))
_TOKEN = "ghp" + "_SuperSecretToken1234567890abcdefABCD"   # assembled at run time: a literal would trip secret scanners
_GOOD = {"repos": [{"name": "CorvinOS", "remotes": ["https://github.com/CorvinLabs/CorvinOS.git",
                                                   "ssh://github.com/CorvinLabs/CorvinOS"], "kb": "corvin"},
                   {"name": "Alpha-App", "remotes": ["GitHub.com/acme/alpha/"], "kb": "alpha"}]}


def _contract(testcase, body):
    import jsonschema  # noqa: PLC0415

    testcase.assertEqual([e.message for e in jsonschema.Draft202012Validator(_SCHEMA).iter_errors(body)], [])


class RepoMapRoutes(NavCase):
    def _file(self, home, tenant=TENANT_A):
        return home / "tenants" / tenant / "global" / "ide_nav" / "repos.json"

    def _put(self, clients, body, tenant=TENANT_A, csrf=True):
        client, token = clients[tenant]
        return client.put(f"{URL}/ide-nav/repos", json=body, headers={"X-CSRF-Token": token} if csrf else {})

    def test_seed_is_computed_and_never_written(self):
        with self.sandbox() as (clients, home):
            a = clients[TENANT_A][0]
            seed = a.get(f"{URL}/ide-nav/repos")
            self.assertEqual(seed.status_code, 200, seed.text)
            self.assertEqual(seed.json(), {"version": 1, "stored": False,
                                           "repos": [{"name": "CorvinOS", "remotes": [], "kb": "corvin"}]})
            self.assertFalse(self._file(home).exists())
            self.assertFalse((home / "tenants" / TENANT_A / "global" / "ide_nav" / "corvin").exists(),
                             "a GET never triggers a build")
            # once an anchor cache exists, its repo: prefixes join the seed (still nothing written)
            self.assertEqual(self.anchors(a).status_code, 200)
            seeded = a.get(f"{URL}/ide-nav/repos").json()
            self.assertEqual([(e["name"], e["kb"]) for e in seeded["repos"]],
                             [("CorvinOS", "corvin"), ("Corvin-Marketplace", "corvin")])
            self.assertFalse(self._file(home).exists())
            _contract(self, seeded)
            # tenant B is not the operator tenant: no CorvinOS seed, and nothing of tenant A's caches
            b = clients[TENANT_B][0].get(f"{URL}/ide-nav/repos").json()
            self.assertEqual(b, {"version": 1, "stored": False, "repos": []})

    def test_put_requires_the_csrf_token(self):
        with self.sandbox() as (clients, home):
            r = self._put(clients, _GOOD, csrf=False)
            self.assertEqual(r.status_code, 403, r.text)
            self.assertFalse(self._file(home).exists())

    def test_userinfo_is_refused_and_the_token_is_nowhere(self):
        logs = []
        handler = logging.Handler(level=logging.DEBUG)
        handler.emit = lambda rec: logs.append(rec.getMessage())
        root = logging.getLogger()
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        try:
            with self.sandbox() as (clients, home):
                for remote in (f"https://user:{_TOKEN}@github.com/a/b.git", f"https://{_TOKEN}@github.com/a/b",
                               "git@github.com:a/b.git", "ssh://git@github.com/a/b"):
                    with self.subTest(remote=remote.replace(_TOKEN, "<token>")):
                        r = self._put(clients, {"repos": [{"name": "B", "remotes": [remote], "kb": "corvin"}]})
                        self.assertEqual(r.status_code, 422, r.text)
                        self.assertNotIn(_TOKEN, r.text)
                self.assertFalse(self._file(home).exists())
                for p in home.rglob("*"):
                    if p.is_file():
                        self.assertNotIn(_TOKEN.encode(), p.read_bytes(), p)
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertFalse([m for m in logs if _TOKEN in m])

    def test_bad_name_foreign_kb_and_too_many_entries_are_422(self):
        with self.sandbox() as (clients, home):
            bad = [
                {"repos": [{"name": "../x", "remotes": [], "kb": "corvin"}]},
                {"repos": [{"name": "Beta", "remotes": [], "kb": "beta"}]},             # tenant B's project
                {"repos": [{"name": "X", "remotes": [], "kb": "no-such"}]},
                {"repos": [{"name": f"R{i}", "remotes": [], "kb": "corvin"} for i in range(65)]},
                {"repos": [{"name": "X", "remotes": [], "kb": "corvin"}, {"name": "X", "remotes": [], "kb": "corvin"}]},
                {"repos": [{"name": "X", "remotes": ["https://github.com/only-owner"], "kb": "corvin"}]},
                {"repos": [{"name": "X", "remotes": ["file:///etc/passwd"], "kb": "corvin"}]},
                {"repos": [{"name": "X", "remotes": [], "kb": "corvin", "path": "/home/me/x"}]},
                {"repos": "nope"},
            ]
            for body in bad:
                with self.subTest(body=json.dumps(body)[:80]):
                    self.assertEqual(self._put(clients, body).status_code, 422)
            self.assertFalse(self._file(home).exists())
            # tenant B may name its own project
            self.assertNotEqual(self._put(clients, {"repos": [{"name": "Beta", "remotes": [], "kb": "beta"}]},
                                          tenant=TENANT_B).status_code, 422)

    def test_a_map_larger_than_the_read_limit_is_refused(self):
        """GET reads at most 64 KiB; a PUT that would store more is 422 - never stored, audited and then ignored."""
        body = {"repos": [{"name": f"R{i}", "kb": "corvin",
                           "remotes": [f"github.com/owner{j:03d}-{'x' * 50}/repo-{i}-{'y' * 40}" for j in range(16)]}
                          for i in range(64)]}
        with self.sandbox() as (clients, home):
            r = self._put(clients, body)
            self.assertEqual(r.status_code, 422, r.text[:200])
            self.assertFalse(self._file(home).exists())
            self.assertEqual(fx.chain_records(home, TENANT_A, "kb.nav_repo_map_changed"), [])

    def test_trailing_newline_or_whitespace_in_a_name_or_remote_is_422(self):
        """`$` matches before a trailing newline: every pattern is anchored with \\Z, and a remote is never silently
        stripped - "CorvinOS\\n" and "github.com/a/b\\n" are refused, nothing is stored."""
        bodies = [{"repos": [{"name": "CorvinOS\n", "remotes": [], "kb": "corvin"}]},
                  {"repos": [{"name": "CorvinOS", "remotes": ["https://github.com/a/b\n"], "kb": "corvin"}]},
                  {"repos": [{"name": "CorvinOS", "remotes": ["github.com/a/b\n"], "kb": "corvin"}]},
                  {"repos": [{"name": "CorvinOS", "remotes": [" github.com/a/b"], "kb": "corvin"}]},
                  {"repos": [{"name": "CorvinOS", "remotes": ["github.com/a\n/b"], "kb": "corvin"}]},
                  {"repos": [{"name": "CorvinOS", "remotes": [], "kb": "corvin\n"}]}]
        with self.sandbox() as (clients, home):
            for body in bodies:
                with self.subTest(body=json.dumps(body)):
                    self.assertEqual(self._put(clients, body).status_code, 422)
            self.assertFalse(self._file(home).exists())
            self.assertEqual(self._put(clients, {"repos": [{"name": "CorvinOS", "remotes": ["github.com/a/b"],
                                                            "kb": "corvin"}]}).status_code, 200)

    def test_a_hand_edited_map_never_serves_a_credential(self):
        """repos.json edited by hand: every stored remote passes the same validation as a PUT; one with user
        information (or otherwise invalid) is not served, a valid one is served normalised."""
        with self.sandbox() as (clients, home):
            f = self._file(home)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"version": 1, "repos": [{"name": "CorvinOS", "kb": "corvin", "remotes": [
                f"https://user:{_TOKEN}@github.com/a/b.git", "git@github.com:a/b.git", "github.com/a/b\n", 42,
                "https://GitHub.com/c/d.git"]}]}), encoding="utf-8")
            r = clients[TENANT_A][0].get(f"{URL}/ide-nav/repos")
        self.assertEqual(r.status_code, 200, r.text)
        _contract(self, r.json())
        self.assertEqual(r.json()["repos"], [{"name": "CorvinOS", "remotes": ["github.com/c/d"], "kb": "corvin"}])
        self.assertNotIn(_TOKEN, r.text)

    def test_valid_put_is_audit_first_normalised_0600_and_the_chain_verifies(self):
        from forge import security_events  # noqa: PLC0415

        with self.sandbox() as (clients, home):
            before = self.anchors(clients[TENANT_A][0]).headers["etag"]
            r = self._put(clients, _GOOD)
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            _contract(self, body)
            self.assertEqual(body["repos"][0]["remotes"], ["github.com/CorvinLabs/CorvinOS"])
            self.assertEqual(body["repos"][1]["remotes"], ["github.com/acme/alpha"])
            f = self._file(home)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
            stored = json.loads(f.read_text(encoding="utf-8"))
            self.assertEqual(stored, {"version": 1, "repos": body["repos"]})
            self.assertNotIn(str(home), f.read_text(encoding="utf-8"))
            recs = fx.chain_records(home, TENANT_A, "kb.nav_repo_map_changed")
            self.assertEqual(len(recs), 1)
            det = recs[0]["details"]
            self.assertEqual(set(det) - {"chain_dna"}, {"tenant_id", "entries", "outcome"})
            self.assertEqual((det["entries"], det["outcome"]), (2, "replaced"))
            # audit-first: the record precedes the moment the file is put in place. That moment is the rename, which
            # sets ctime; mtime is the earlier write of the complete temp file (written first, so a disk error
            # surfaces before anything is recorded).
            self.assertLessEqual(recs[0]["ts"], f.stat().st_ctime, "the record precedes the file's replacement")
            ok, problems = security_events.verify_chain(fx.chain_path(home, TENANT_A))
            self.assertTrue(ok, problems)
            got = clients[TENANT_A][0].get(f"{URL}/ide-nav/repos").json()
            self.assertEqual(got, body)
            # the stored map is part of every ETag: the anchor index is rebuilt with its anchor_repo
            after = self.anchors(clients[TENANT_A][0], **{"If-None-Match": before})
            self.assertEqual(after.status_code, 200)
            self.assertEqual(after.json()["kb"]["anchor_repo"], "CorvinOS")
            alpha = self.anchors(clients[TENANT_A][0], "alpha")
            self.assertEqual(alpha.json()["kb"]["anchor_repo"], "Alpha-App")

    def test_a_refused_record_answers_503_and_leaves_the_file_unchanged(self):
        with self.sandbox() as (clients, home):
            from corvin_console import audit as console_audit  # noqa: PLC0415 - the sandbox's module

            self.assertEqual(self._put(clients, _GOOD).status_code, 200)
            f = self._file(home)
            old_bytes, old_mtime = f.read_bytes(), f.stat().st_mtime_ns
            with mock.patch.object(console_audit._security_events, "write_event", side_effect=OSError("chain refused")):
                r = self._put(clients, {"repos": [{"name": "Other", "remotes": [], "kb": "corvin"}]})
            self.assertEqual(r.status_code, 503, r.text)
            self.assertEqual(f.read_bytes(), old_bytes)
            self.assertEqual(f.stat().st_mtime_ns, old_mtime)
            self.assertEqual([p.name for p in f.parent.iterdir() if p.name.startswith(".repos.json")], [],
                             "no temp file is left behind")
            self.assertEqual(len(fx.chain_records(home, TENANT_A, "kb.nav_repo_map_changed")), 1)

    def test_a_tenant_the_chain_writer_refuses_cannot_change_its_map(self):
        """ADR-2352 decision 6, stated risk: the console process is bound to tenant A, the chain writer refuses tenant
        B's record, so B's PUT is 503 and nothing is written; B's seeded default still works."""
        with self.sandbox() as (clients, home):
            r = self._put(clients, {"repos": [{"name": "Beta", "remotes": [], "kb": "beta"}]}, tenant=TENANT_B)
            self.assertEqual(r.status_code, 503, r.text)
            self.assertFalse(self._file(home, TENANT_B).exists())
            self.assertEqual(clients[TENANT_B][0].get(f"{URL}/ide-nav/repos").status_code, 200)


if __name__ == "__main__":
    unittest.main()

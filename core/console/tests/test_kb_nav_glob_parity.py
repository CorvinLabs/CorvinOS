"""ADR-2352: ``kb_nav_index.glob_match_any`` keeps ``scripts/adr_graph.py`` ``_glob_match_any`` semantics.

The shared cases live in ``fixtures/kb_nav/glob_cases.json`` (the IDE plugin can read the same file). Every case without
an extension must give the same answer from both functions; the extension cases (trailing ``/`` folder rule, the
``repo:<Repo>/`` selector, backslash normalisation) are checked against the console function only. The parity is
computed by RUNNING ``_glob_match_any``, so the two cannot drift silently.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
_CASES = json.loads((_HERE / "fixtures" / "kb_nav" / "glob_cases.json").read_text(encoding="utf-8"))["cases"]


def _adr_graph():
    spec = importlib.util.spec_from_file_location("_adr_graph_under_test", _REPO / "scripts" / "adr_graph.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class GlobParity(unittest.TestCase):
    def test_plain_cases_equal_adr_graph(self):
        from corvin_console import kb_nav_index

        ref = _adr_graph()._glob_match_any
        plain = [c for c in _CASES if not c["extension"]]
        self.assertGreaterEqual(len(plain), 10)
        for c in plain:
            with self.subTest(rel=c["rel"], patterns=c["patterns"]):
                theirs = ref(c["rel"], c["patterns"])
                ours = kb_nav_index.glob_match_any(c["rel"], c["patterns"])
                self.assertEqual(theirs, c["expected"], "the shared case disagrees with scripts/adr_graph.py")
                self.assertEqual(ours, theirs)

    def test_extension_cases(self):
        from corvin_console import kb_nav_index

        ext = [c for c in _CASES if c["extension"]]
        self.assertGreaterEqual(len(ext), 8)
        for c in ext:
            with self.subTest(rel=c["rel"], patterns=c["patterns"]):
                self.assertEqual(kb_nav_index.glob_match_any(c["rel"], c["patterns"], anchor_repo=c.get("anchor_repo")),
                                 c["expected"])

    def test_the_extensions_really_differ_from_plain_fnmatch(self):
        """Positive control: at least one extension case answers differently from _glob_match_any, so the
        extension set is not vacuous."""
        ref = _adr_graph()._glob_match_any
        self.assertTrue(any(ref(c["rel"], c["patterns"]) != c["expected"] for c in _CASES if c["extension"]))


if __name__ == "__main__":
    unittest.main()

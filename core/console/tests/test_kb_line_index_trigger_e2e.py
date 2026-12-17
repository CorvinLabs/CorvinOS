"""ADR-2355 / T-0613: the projector's slow loop keeps the bound knowledge base's line index current.

``kb_projection.periodic`` (the 600-s loop the projector thread runs) starts ``scripts/code_anchors.py build --if-stale`` of the BOUND
knowledge base in the background. Pinned here, with a fixture KB made by the real engine and the real script:
  * the first run builds ``kb/anchors/anchors.jsonl`` and ``meta.json``;
  * a run with nothing moved starts the script, which exits with "current" (no rebuild, the index file is untouched);
  * a KB commit moves its HEAD and the next run rebuilds;
  * a KB without the script, and a saturated host, start nothing and say why;
  * a build still running is not started twice.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kb_nav_fixture as fx  # noqa: E402
from _kb_nav_fixture import TENANT_A, NavCase  # noqa: E402

_KB_SCRIPTS = Path(os.environ.get("CORVIN_KB_SCRIPTS") or fx._KB_SCRIPTS)


@unittest.skipUnless((_KB_SCRIPTS / "code_anchors.py").is_file() and (_KB_SCRIPTS / "kb_anchors_query.py").is_file(),
                     "code_anchors.py / kb_anchors_query.py not next to the engine (set CORVIN_KB_SCRIPTS)")
class LineIndexTrigger(NavCase):
    def kb_with_script(self, name: str) -> Path:
        kb = self.tmp / name
        if kb.exists():
            shutil.rmtree(kb)
        shutil.copytree(self.bound.repo, kb, symlinks=True)
        for f in ("code_anchors.py", "kb_anchors_query.py"):
            shutil.copy(_KB_SCRIPTS / f, kb / "scripts" / f)
        fx.sh("git", "add", "-A", cwd=kb)
        fx.sh("git", "commit", "-qm", "the line index scripts", cwd=kb)
        return kb

    def run_periodic(self, kb: Path, *, busy: bool = False) -> dict:
        from corvin_console import kb_projection  # noqa: PLC0415

        with mock.patch.dict(os.environ, {"CORVIN_KB_REPO": str(kb)}), \
                mock.patch("corvin_console.loop_health.host_saturated", return_value=busy):
            out = kb_projection.periodic(TENANT_A, force=True)
        proc = kb_projection._line_index_procs.get(TENANT_A)
        if proc is not None:
            proc.wait(timeout=180)
        return out

    def test_builds_then_skips_then_rebuilds_after_a_commit(self):
        kb = self.kb_with_script("kb-trigger")
        with self.sandbox():
            first = self.run_periodic(kb)
            self.assertIn("started", first.get("line_index", {}), first)
            index, meta_file = kb / "kb/anchors/anchors.jsonl", kb / "kb/anchors/meta.json"
            self.assertTrue(index.is_file(), (kb / "kb/anchors/build.log").read_text(encoding="utf-8")[-2000:])
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            mtime = index.stat().st_mtime_ns

            self.run_periodic(kb)
            self.assertIn('"skipped": "current"', (kb / "kb/anchors/build.log").read_text(encoding="utf-8"))
            self.assertEqual(index.stat().st_mtime_ns, mtime, "nothing moved: the index is not rewritten")

            time.sleep(0.01)
            (kb / "notes").mkdir(exist_ok=True)
            (kb / "notes" / "moved.md").write_text("a change\n", encoding="utf-8")
            fx.sh("git", "add", "-A", cwd=kb)
            fx.sh("git", "commit", "-qm", "a KB change", cwd=kb)
            self.run_periodic(kb)
            meta2 = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertNotEqual(meta["heads"], meta2["heads"], "the KB's HEAD moved: rebuilt")
            self.assertNotIn("skipped", (kb / "kb/anchors/build.log").read_text(encoding="utf-8"))

    def test_nothing_starts_without_the_script_or_on_a_saturated_host(self):
        plain = self.tmp / "kb-plain"
        if plain.exists():
            shutil.rmtree(plain)
        shutil.copytree(self.bound.repo, plain, symlinks=True)
        (plain / "scripts" / "code_anchors.py").unlink(missing_ok=True)
        kb = self.kb_with_script("kb-busy")
        with self.sandbox():
            self.assertEqual(self.run_periodic(plain)["line_index"], {"skipped": "this knowledge base has no scripts/code_anchors.py"})
            self.assertEqual(self.run_periodic(kb, busy=True)["line_index"], {"skipped": "the host is saturated"})
            self.assertFalse((kb / "kb/anchors/anchors.jsonl").exists())

    def test_a_running_build_is_not_started_twice(self):
        from corvin_console import kb_projection  # noqa: PLC0415

        kb = self.kb_with_script("kb-twice")
        sleeper = __import__("subprocess").Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            kb_projection._line_index_procs[TENANT_A] = sleeper
            res = kb_projection.line_index_kick(TENANT_A, kb)
            self.assertEqual(res, {"running": sleeper.pid})
        finally:
            sleeper.kill()
            sleeper.wait()
            kb_projection._line_index_procs.pop(TENANT_A, None)


if __name__ == "__main__":
    unittest.main()

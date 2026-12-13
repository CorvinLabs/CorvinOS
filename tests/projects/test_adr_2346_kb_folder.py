"""ADR-2346: the knowledge-base folder of a project comes from ``project.yaml`` (``kb.folder``), ``docs`` by default.

Two invariants: (1) every value is validated and, until every reader follows the setting, only the default is accepted; (2) no NEW
``"docs"`` literal appears in the project subsystem - the ones still to be converted are a shrink-only baseline next to this file.
The refusal through the real console route is proven in ``tests/e2e/test_adr_2346_kb_folder_e2e.py``.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO)]

from core.projects import kb_layout, manifest  # noqa: E402

BASELINE = Path(__file__).with_name("kb_folder_literals_baseline.json")
#: the project subsystem: every file that reads or writes a project's knowledge base
SCOPE = sorted({*(REPO / "core" / "projects").glob("*.py")} - {REPO / "core" / "projects" / "kb_layout.py"}) + [
    REPO / "core" / "console" / "corvin_console" / n for n in ("projects_service.py", "project_team.py", "kb_projection.py")]
_LITERAL = re.compile(r"""(?<![\w])(["'])docs(?:/[^"'\n]*)?\1""")


def _count() -> dict[str, int]:
    out = {}
    for f in SCOPE:
        n = sum(len(_LITERAL.findall(ln)) for ln in f.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#"))
        if n:
            out[str(f.relative_to(REPO))] = n
    return out


def test_the_default_folder_is_docs_and_an_existing_project_is_unchanged():
    assert kb_layout.folder_of({}) == "docs"
    assert kb_layout.folder_of({"kb": {"folder": "docs"}}) == "docs"
    assert kb_layout.kb_root(Path("/p/app"), None) == Path("/p/app/docs")
    manifest.validate({"schema": 1, "id": "app", "title": "App"})                    # no kb section: valid as before


@pytest.mark.parametrize("value", ["..", ".", ".git", ".corvin", "a/b", "a\\b", "/abs", "", "x" * 65, "con", "nul.md", 5, None])
def test_an_invalid_folder_is_refused(value):
    with pytest.raises(kb_layout.KbFolderError):
        kb_layout.check(value)
    with pytest.raises(manifest.ManifestError):
        manifest.validate({"schema": 1, "id": "app", "title": "App", "kb": {"folder": value}})


def test_a_well_formed_other_folder_is_refused_until_every_reader_follows_it():
    assert kb_layout.SUPPORTED == {"docs"}, "the value set grows only in the commit that empties the literal baseline (ADR-2346)"
    with pytest.raises(manifest.ManifestError, match="not supported yet"):
        manifest.validate({"schema": 1, "id": "app", "title": "App", "kb": {"folder": ".corvin-kb"}})
    with pytest.raises(manifest.ManifestError):
        manifest.validate({"schema": 1, "id": "app", "title": "App", "kb": {"place": "docs"}})


def test_no_new_docs_literal_in_the_project_subsystem():
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    now = _count()
    grown = {f: (base.get(f, 0), n) for f, n in now.items() if n > base.get(f, 0)}
    assert not grown, (f"new 'docs' literals (before, now): {grown}. Ask core.projects.kb_layout for the knowledge-base folder "
                       "instead (ADR-2346).")
    shrunk = {f: (n, now.get(f, 0)) for f, n in base.items() if now.get(f, 0) < n}
    assert not shrunk, f"literals were converted - lower {BASELINE.name} to {now} (shrink-only): {shrunk}"
    if not now:
        pytest.fail("the baseline is empty: every reader follows kb.folder - widen kb_layout.SUPPORTED in this commit (ADR-2346)")


if __name__ == "__main__" and "--write-baseline" in sys.argv:
    BASELINE.write_text(json.dumps(_count(), indent=1, sort_keys=True) + "\n", encoding="utf-8")

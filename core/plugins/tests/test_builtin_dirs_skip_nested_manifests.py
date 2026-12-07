"""A ``plugin.yaml`` inside another plugin's directory is data, not a plugin.

Field report 2026-12-05 (Windows host): every boot logged
``builtin manifest unreadable ... ConstructorError`` for
``project_templates/src/fragments/plugdev/files/plugin/plugin.yaml`` -- a scaffold
manifest full of ``{{project.id}}`` placeholders that ``_builtin_plugin_dirs``
picked up as a plugin of its own. Discovery now keeps only the outermost manifest.
These tests drive the real boot loader (``bootstrap_builtin``) over a temp root.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO / "core" / "plugins"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from corvin_plugins import bootstrap  # noqa: E402

_SCAFFOLD = "plugin_id: {{project.id}}\nplugin_type: context_retriever\nversion: 0.1.0\n"


def _tree(root: Path) -> tuple[Path, Path, Path]:
    outer = root / "knowledge_management" / "project_templates"
    nested = outer / "src" / "fragments" / "plugdev" / "files" / "plugin"
    sibling = root / "knowledge_management" / "other_plugin"
    for d in (nested, sibling):
        d.mkdir(parents=True)
    (outer / "plugin.yaml").write_text("plugin_id: project-templates\nversion: 0.1.0\n")
    (nested / "plugin.yaml").write_text(_SCAFFOLD)
    (sibling / "plugin.yaml").write_text("plugin_id: other-plugin\nversion: 0.1.0\n")
    return outer, nested, sibling


def test_discovery_keeps_only_the_outermost_manifest(tmp_path):
    outer, nested, sibling = _tree(tmp_path)
    assert bootstrap._builtin_plugin_dirs(tmp_path) == sorted([outer, sibling])


def test_boot_does_not_try_to_load_a_scaffold_manifest(tmp_path, caplog):
    _, nested, _ = _tree(tmp_path / "root")
    home = tmp_path / "home"
    home.mkdir()
    with caplog.at_level(logging.ERROR):
        bootstrap.bootstrap_builtin(
            tenant_id="_default", corvin_home=home,
            tenant_config={"spec": {"plugins": {}}}, root=tmp_path / "root",
        )
    unreadable = [r.getMessage() for r in caplog.records if "unreadable" in r.getMessage()]
    assert not any(str(nested) in m for m in unreadable), unreadable


def test_the_shipped_marketplace_scaffold_is_not_discovered():
    root = bootstrap._marketplace_root()
    if not root.is_dir():
        import pytest
        pytest.skip(f"no Corvin-Marketplace checkout at {root}")
    found = [d.relative_to(root).as_posix() for d in bootstrap._builtin_plugin_dirs(root)]
    assert not [d for d in found if "/fragments/" in d], found

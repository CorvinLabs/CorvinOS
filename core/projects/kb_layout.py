"""Where a project keeps its knowledge base (ADR-2346).

``project.yaml`` may carry ``kb: {folder: <name>}``; absent means ``docs``. This module is the ONLY code that knows the folder: a reader
asks :func:`folder_of` / :func:`kb_root` instead of writing ``"docs"``. ``tests/projects/test_adr_2346_kb_folder.py`` counts the literals
that are still to be converted (a shrink-only baseline) and fails on a new one.

Rollout is fail-closed: until that baseline is empty, :data:`SUPPORTED` holds only the default and :func:`check` refuses every other value,
so no build can run a project whose folder only some readers know.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Optional

DEFAULT_FOLDER = "docs"
#: the folders this build can run end to end; grows only in the commit that converts the last literal reader
SUPPORTED = frozenset({DEFAULT_FOLDER})
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_RESERVED = frozenset({".", "..", ".git", ".corvin"})
_WINDOWS_DEVICES = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))})


class KbFolderError(ValueError):
    """``kb.folder`` is not a folder name this build accepts."""


def check(value: Any) -> str:
    """The folder name in ``kb.folder``, validated. Raises :class:`KbFolderError` with a sentence for the person."""
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise KbFolderError("kb.folder must be one folder name of 1-64 letters, digits, '.', '_' or '-' (no path, no separator)")
    if value.lower() in _RESERVED or value.split(".")[0].lower() in _WINDOWS_DEVICES:
        raise KbFolderError(f"kb.folder cannot be {value!r}")
    if value not in SUPPORTED:
        raise KbFolderError(f"kb.folder {value!r}: this version keeps a project's knowledge base in '{DEFAULT_FOLDER}' only; "
                            "another folder is not supported yet")
    return value


def check_section(section: Any) -> None:
    """Validates the ``kb`` mapping of ``project.yaml`` (absent is fine)."""
    if section is None:
        return
    if not isinstance(section, dict) or set(section) - {"folder"}:
        raise KbFolderError("kb must be a mapping with the key 'folder'")
    if "folder" in section:
        check(section["folder"])


def folder_of(manifest: Optional[Mapping[str, Any]]) -> str:
    """The knowledge-base folder of a project (its name, relative to the project root)."""
    section = (manifest or {}).get("kb") if isinstance(manifest, Mapping) else None
    if isinstance(section, Mapping) and isinstance(section.get("folder"), str):
        return check(section["folder"])
    return DEFAULT_FOLDER


def kb_root(root: Path, manifest: Optional[Mapping[str, Any]] = None) -> Path:
    """The knowledge-base folder of the project at *root*."""
    return Path(root) / folder_of(manifest)


def kb_root_at(root: Path) -> Path:
    """Like :func:`kb_root`, reading ``project.yaml`` itself; a missing or unreadable manifest means the default (the caller that
    needs a valid manifest loads it and gets the error there)."""
    from . import manifest as _manifest  # noqa: PLC0415 - manifest imports this module
    try:
        return kb_root(root, _manifest.load(Path(root)))
    except (_manifest.ManifestError, OSError, KbFolderError):
        return Path(root) / DEFAULT_FOLDER

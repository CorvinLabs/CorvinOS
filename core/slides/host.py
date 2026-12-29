"""Decks of one tenant under ``<tenant_home>/slides/<deck_id>/``, changed only through audited calls.

The plugin's code is loaded on first use and only for a tenant that has the plugin installed and enabled.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import re
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

from core.office import index as office_index
from core.office import paths as office_paths

from . import audit

PLUGIN_ID = "slides"
_PACKAGE = "corvin_slides_plugin"
_DECK_ID = re.compile(r"[0-9a-f]{12}")
_ASSET = re.compile(r"[0-9a-f]{64}\.[a-z0-9]{2,4}")
_lock = threading.Lock()


class SlidesUnavailable(RuntimeError):
    """The plugin is not enabled for this tenant, or its source is not reachable."""


class DeckNotFound(LookupError):
    pass


def _plugins_on_path() -> None:
    root = str(Path(__file__).resolve().parents[1] / "plugins")
    if importlib.util.find_spec("corvin_plugins") is None:
        sys.path.insert(0, root)


def enabled(tenant_id: str) -> bool:
    """Installed and enabled in this tenant's registry. An unreadable registry is "no"."""
    try:
        _plugins_on_path()
        from corvin_plugins.state import TenantRegistry

        record = TenantRegistry.load(tenant_id=tenant_id).records.get(PLUGIN_ID)
        return bool(record is not None and record.enabled)
    except Exception:  # noqa: BLE001
        return False


def plugin_source() -> Path:
    _plugins_on_path()
    from corvin_plugins import bootstrap

    return bootstrap._marketplace_root() / "media" / "slides" / "src" / "slides"


def engine(tenant_id: str, module: str = "deck") -> Any:
    if not enabled(tenant_id):
        raise SlidesUnavailable("the Slides plugin is not installed and enabled")
    with _lock:
        source = plugin_source()
        if not (source / "deck.py").is_file():
            raise SlidesUnavailable("the Slides plugin source is not reachable")
        stamp = (str(source), max(p.stat().st_mtime_ns for p in source.glob("*.py")))
        package = sys.modules.get(_PACKAGE)
        if package is None or package._loaded_stamp != stamp:  # first use, or the plugin was updated
            for name in [n for n in sys.modules if n == _PACKAGE or n.startswith(_PACKAGE + ".")]:
                del sys.modules[name]
            spec = importlib.util.spec_from_file_location(
                _PACKAGE, source / "__init__.py", submodule_search_locations=[str(source)])
            package = importlib.util.module_from_spec(spec)
            sys.modules[_PACKAGE] = package
            spec.loader.exec_module(package)
            package._loaded_stamp = stamp
        return importlib.import_module(f"{_PACKAGE}.{module}")


def decks_root(tenant_id: str) -> Path:
    return office_paths.store(tenant_id, "slides")


def deck_path(tenant_id: str, deck_id: str) -> Path:
    path = decks_root(tenant_id) / deck_id / "deck.json"
    if not _DECK_ID.fullmatch(deck_id or "") or not path.is_file():
        raise DeckNotFound(deck_id)
    return path


def asset_path(tenant_id: str, deck_id: str, name: str) -> Path:
    deck_file = deck_path(tenant_id, deck_id)
    path = engine(tenant_id).assets_dir(deck_file) / name
    if not _ASSET.fullmatch(name) or not path.is_file():
        raise DeckNotFound(name)
    return path


def list_decks(tenant_id: str) -> list[dict]:
    engine(tenant_id)
    out = []
    hidden = office_index.trashed(tenant_id)
    for path in decks_root(tenant_id).glob("*/deck.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if f"deck:{data['deck_id']}" in hidden:
                continue
            out.append({"deck_id": data["deck_id"], "title": data["title"], "version": data["version"],
                        "slide_count": len(data["slides"]), "updated_at": path.stat().st_mtime})
        except (OSError, ValueError, KeyError):
            continue  # one damaged deck must not hide the others
    return sorted(out, key=lambda d: d["updated_at"], reverse=True)


def get(tenant_id: str, deck_id: str) -> dict:
    model = engine(tenant_id)
    deck = model.load(deck_path(tenant_id, deck_id))
    return {**deck, "warnings": model.warnings(deck), "can_undo": any(
        (decks_root(tenant_id) / deck_id / "deck.json.history").glob("*.json"))}


def create(tenant_id: str, title: str, actor: str) -> dict:
    model = engine(tenant_id)
    deck = model.new_deck(title)
    audit.emit("slides.deck_created", tenant_id=tenant_id, deck_id=deck["deck_id"], added_by=actor)
    folder = decks_root(tenant_id) / deck["deck_id"]
    folder.mkdir(parents=True, mode=0o700)
    model.save(folder / "deck.json", deck)
    return get(tenant_id, deck["deck_id"])


def import_file(tenant_id: str, source: Path, title: str, actor: str) -> dict:
    """A new deck from an existing .pptx/.potx; ``report`` lists what could not be taken over."""
    importer = engine(tenant_id, "importer")
    model = engine(tenant_id)
    deck_id = model.new_deck(title[:200])["deck_id"]
    audit.emit("slides.deck_imported", tenant_id=tenant_id, deck_id=deck_id, added_by=actor)
    folder = decks_root(tenant_id) / deck_id
    folder.mkdir(parents=True, mode=0o700)
    try:
        deck, report = importer.import_pptx(source, folder / "deck.json", title)
        deck["deck_id"] = deck_id
        model.save(folder / "deck.json", deck)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        audit.emit("slides.op_refused", tenant_id=tenant_id, deck_id=deck_id, added_by=actor)  # nothing was imported
        raise
    return {**get(tenant_id, deck_id), "report": report}


def delete(tenant_id: str, deck_id: str, actor: str) -> None:
    engine(tenant_id)
    folder = deck_path(tenant_id, deck_id).parent
    audit.emit("slides.deck_deleted", tenant_id=tenant_id, deck_id=deck_id, added_by=actor)
    shutil.rmtree(folder)


def apply(tenant_id: str, deck_id: str, ops: list, actor: str, base_version: int | None = None) -> dict:
    """Ops may name files (``element.file``): the CALLER decides which paths it lets through."""
    model = engine(tenant_id)
    path = deck_path(tenant_id, deck_id)
    who = {"tenant_id": tenant_id, "deck_id": deck_id, "added_by": actor}
    try:
        model.apply(path, ops, actor, base_version,
                    before_commit=lambda d: audit.emit("slides.ops_applied", version=d["version"],
                                                       op_count=len(ops), **who))
    except model.DeckError:
        audit.emit("slides.op_refused", **who)
        raise
    return get(tenant_id, deck_id)


def undo(tenant_id: str, deck_id: str, actor: str) -> dict:
    model = engine(tenant_id)
    model.undo(deck_path(tenant_id, deck_id), before_commit=lambda d: audit.emit(
        "slides.undone", tenant_id=tenant_id, deck_id=deck_id, added_by=actor, version=d["version"]))
    return get(tenant_id, deck_id)


def export(tenant_id: str, deck_id: str, out: Path, actor: str) -> dict:
    """Write the .pptx to ``out``. Raises ImportError when python-pptx is missing."""
    path = deck_path(tenant_id, deck_id)
    exporter = engine(tenant_id, "export")
    result = exporter.export(engine(tenant_id).load(path), path, out)
    audit.emit("slides.exported", tenant_id=tenant_id, deck_id=deck_id, added_by=actor,
               sha256=result["sha256"], bytes=result["bytes"], slide_count=result["slides"])
    return result

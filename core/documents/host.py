"""Documents of one tenant under ``<tenant_home>/documents/<doc_id>/``, changed only through audited calls.

The plugin's code is loaded on first use and only for a tenant that has the plugin installed and enabled.
"""
from __future__ import annotations

import importlib
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from core.office import index as office_index
from core.office import paths as office_paths
from core.paths.tenant import tenant_home

from . import audit

PLUGIN_ID = "documents"
_PACKAGE = "corvin_documents_plugin"
_DOC_ID = re.compile(r"[0-9a-f]{12}")
_ASSET = re.compile(r"[0-9a-f]{64}\.(png|jpg)")
_lock = threading.Lock()


class DocumentsUnavailable(RuntimeError):
    """The plugin is not enabled for this tenant, or its source is not reachable."""


class DocumentNotFound(LookupError):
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

    return bootstrap._marketplace_root() / "media" / "documents" / "src" / "documents"


def engine(tenant_id: str, module: str = "model") -> Any:
    if not enabled(tenant_id):
        raise DocumentsUnavailable("the Documents plugin is not installed and enabled")
    with _lock:
        source = plugin_source()
        if not (source / "model.py").is_file():
            raise DocumentsUnavailable("the Documents plugin source is not reachable")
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


def documents_root(tenant_id: str) -> Path:
    return office_paths.store(tenant_id, "documents")


def document_path(tenant_id: str, doc_id: str) -> Path:
    path = documents_root(tenant_id) / (doc_id or "") / "document.json"
    if not _DOC_ID.fullmatch(doc_id or "") or not path.is_file():
        raise DocumentNotFound(doc_id)
    return path


def asset_path(tenant_id: str, doc_id: str, name: str) -> Path:
    path = document_path(tenant_id, doc_id).with_name("assets") / name
    if not _ASSET.fullmatch(name) or not path.is_file():
        raise DocumentNotFound(name)
    return path


def list_documents(tenant_id: str) -> list[dict]:
    model = engine(tenant_id)
    out = []
    hidden = office_index.trashed(tenant_id)
    for path in documents_root(tenant_id).glob("*/document.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if f"doc:{data['doc_id']}" in hidden:
                continue
            out.append({"doc_id": data["doc_id"], "title": data["title"], "version": data["version"],
                        "words": model.stats(data)["words"], "updated_at": path.stat().st_mtime})
        except (OSError, ValueError, KeyError, TypeError):
            continue  # one damaged document must not hide the others
    return sorted(out, key=lambda d: d["updated_at"], reverse=True)


def templates(tenant_id: str) -> list[dict]:
    return [{"id": key, "label": value["label"]} for key, value in engine(tenant_id, "templates").TEMPLATES.items()]


def get(tenant_id: str, doc_id: str) -> dict:
    model = engine(tenant_id)
    path = document_path(tenant_id, doc_id)
    document = model.load(path)
    return {**document, "warnings": model.warnings(document), **model.stats(document),
            "can_undo": any(path.with_name("history").glob("*.json")),
            "can_redo": any(path.with_name("redo").glob("*.json")),
            "pdf_available": engine(tenant_id, "export").soffice() is not None}


def _store(tenant_id: str, document: dict) -> Path:
    folder = documents_root(tenant_id) / document["doc_id"]
    folder.mkdir(parents=True, mode=0o700)
    return folder / "document.json"


def create(tenant_id: str, title: str, actor: str, template: str = "blank", lang: str = "en") -> dict:
    model = engine(tenant_id)
    ops = engine(tenant_id, "templates").ops(template, lang)  # refuses an unknown template before anything exists
    document = model.new_document(title)
    audit.emit("documents.document_created", tenant_id=tenant_id, doc_id=document["doc_id"], added_by=actor)
    path = _store(tenant_id, document)
    model.save(path, document)
    if ops:
        model.apply(path, ops, actor, 0)
    return get(tenant_id, document["doc_id"])


def import_file(tenant_id: str, source: Path, title: str, actor: str) -> dict:
    """A new document from an existing .docx/.dotx; ``report`` lists what could not be taken over."""
    importer = engine(tenant_id, "importer")
    model = engine(tenant_id)
    doc_id = model.new_document(title[:200])["doc_id"]
    audit.emit("documents.document_imported", tenant_id=tenant_id, doc_id=doc_id, added_by=actor)
    path = _store(tenant_id, {"doc_id": doc_id})
    try:
        document, report = importer.import_docx(source, path, title)
        document["doc_id"] = doc_id
        model.save(path, document)
    except BaseException:
        shutil.rmtree(path.parent, ignore_errors=True)
        audit.emit("documents.op_refused", tenant_id=tenant_id, doc_id=doc_id, added_by=actor)  # nothing was imported
        raise
    return {**get(tenant_id, doc_id), "report": report}


def delete(tenant_id: str, doc_id: str, actor: str) -> None:
    engine(tenant_id)
    folder = document_path(tenant_id, doc_id).parent
    audit.emit("documents.document_deleted", tenant_id=tenant_id, doc_id=doc_id, added_by=actor)
    shutil.rmtree(folder)
    # The Paint canvases its drawings were made on belong to the document.
    for canvases in (tenant_home(tenant_id) / "canvases" / "project").glob(f"documents-{doc_id}*"):
        shutil.rmtree(canvases, ignore_errors=True)


def apply(tenant_id: str, doc_id: str, ops: list, actor: str, base_version: int | None = None) -> dict:
    """Ops may name files (``block.file``): the CALLER decides which paths it lets through."""
    model = engine(tenant_id)
    path = document_path(tenant_id, doc_id)
    who = {"tenant_id": tenant_id, "doc_id": doc_id, "added_by": actor}
    try:
        model.apply(path, ops, actor, base_version,
                    before_commit=lambda d: audit.emit("documents.ops_applied", version=d["version"],
                                                       op_count=len(ops), **who))
    except model.DocumentError:
        audit.emit("documents.op_refused", **who)
        raise
    return get(tenant_id, doc_id)


def undo(tenant_id: str, doc_id: str, actor: str, *, redo: bool = False) -> dict:
    model = engine(tenant_id)
    step, event = (model.redo, "documents.redone") if redo else (model.undo, "documents.undone")
    step(document_path(tenant_id, doc_id), before_commit=lambda d: audit.emit(
        event, tenant_id=tenant_id, doc_id=doc_id, added_by=actor, version=d["version"]))
    return get(tenant_id, doc_id)


def export(tenant_id: str, doc_id: str, out_dir: Path, fmt: str, actor: str) -> tuple[Path, dict]:
    """Write ``document.<fmt>`` into ``out_dir``. Raises ImportError when python-docx is missing."""
    path = document_path(tenant_id, doc_id)
    model = engine(tenant_id)
    document = model.load(path)
    if fmt == "md":
        out = out_dir / "document.md"
        data = model.to_markdown(document).encode("utf-8")
        out.write_bytes(data)
        digest, size = hashlib.sha256(data).hexdigest(), len(data)
    elif fmt in ("docx", "pdf"):
        exporter = engine(tenant_id, "export")
        result = exporter.export(document, path, out_dir / "document.docx")
        out, digest, size = out_dir / "document.docx", result["sha256"], result["bytes"]
        if fmt == "pdf":
            try:
                out = exporter.to_pdf(out, out_dir)
            except (subprocess.SubprocessError, OSError) as exc:
                raise RuntimeError(f"LibreOffice could not make the PDF ({type(exc).__name__})") from None
            data = out.read_bytes()
            digest, size = hashlib.sha256(data).hexdigest(), len(data)
    else:
        raise ValueError("format must be docx, pdf or md")
    audit.emit("documents.exported", tenant_id=tenant_id, doc_id=doc_id, added_by=actor, format=fmt,
               sha256=digest, bytes=size, block_count=len(document["blocks"]))
    return out, document

"""GDPR Art. 17: documents that name the subject are removed, others stay."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "corvin_operator" / "bridges" / "shared"))


def test_documents_naming_the_subject_are_erased(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    from erasure_handlers import DocumentsHandler

    root = tmp_path / "tenants" / "_default" / "documents"
    for name, text in (("aaaaaaaaaaaa", "Letter to anna.meyer"), ("bbbbbbbbbbbb", "Unrelated")):
        (root / name / "history").mkdir(parents=True)
        (root / name / "history" / "00000000.json").write_text(f'{{"text": "{text}"}}')
        (root / name / "document.json").write_text('{"blocks": []}')
    canvases = root.parent / "canvases" / "project"
    for name in ("documents-aaaaaaaaaaaa-0a0a0a0a", "documents-bbbbbbbbbbbb"):
        (canvases / name).mkdir(parents=True)
    result = DocumentsHandler().purge("anna.meyer", "er-docs")
    assert [p.name for p in canvases.iterdir()] == ["documents-bbbbbbbbbbbb"]
    assert result.count == 1 and not (root / "aaaaaaaaaaaa").exists() and (root / "bbbbbbbbbbbb").exists()
    assert DocumentsHandler().purge("anna.meyer", "er-docs-2").status.value == "skipped"

"""Art. 17: a deck that names the subject (also only in its undo history) is removed, others stay."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "corvin_operator" / "bridges" / "shared"))


def test_a_deck_naming_the_subject_is_erased_with_its_media(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    from erasure_handlers import SlidesDeckHandler

    root = tmp_path / "tenants" / "_default" / "slides"
    for deck, text in (("aaaaaaaaaaaa", "Call anna.meyer today"), ("bbbbbbbbbbbb", "anna.meyerson is someone else")):
        (root / deck / "deck.json.history").mkdir(parents=True)
        (root / deck / "deck.json").write_text('{"title": "x"}', encoding="utf-8")
        (root / deck / "deck.json.history" / "00000001.json").write_text(f'{{"notes": "{text}"}}', encoding="utf-8")

    result = SlidesDeckHandler().purge("anna.meyer", "er-slides")

    assert result.status.value == "applied" and result.count == 1, result
    assert [p.name for p in root.iterdir()] == ["bbbbbbbbbbbb"]
    assert SlidesDeckHandler().purge("anna.meyer", "er-slides-2").status.value == "skipped"

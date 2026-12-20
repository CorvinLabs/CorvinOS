"""A broken-off whisper model download must never reach whisper.cpp.

pywhispercpp "loads" such a file without an error and the first transcription ends
the whole process with an access violation, so the file has to be moved away first.
"""
from __future__ import annotations

import os
import sys
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "corvin_operator" / "voice" / "scripts"))
from stt import local_whisper as lw  # noqa: E402
from stt.base import STTProviderUnavailable  # noqa: E402

SIZE = "tiny-q5_1"
FULL = 25 * 1024 * 1024


def _sparse(path: Path, size: int) -> None:
    with path.open("wb") as fh:
        fh.truncate(size)


@pytest.fixture()
def models(tmp_path, monkeypatch):
    seen: list[int] = []

    class Model:
        """Like the real one: downloads when the file is absent, accepts whatever lies there."""

        fail_after: "int | None" = None

        def __init__(self, size, models_dir, **_kw):
            f = Path(models_dir) / f"ggml-{size}.bin"
            if not f.exists():
                if Model.fail_after is not None:
                    _sparse(f, Model.fail_after)
                    raise ConnectionError("connection dropped")
                _sparse(f, FULL)
            seen.append(f.stat().st_size)

    pkg, mod = types.ModuleType("pywhispercpp"), types.ModuleType("pywhispercpp.model")
    mod.Model = Model
    monkeypatch.setitem(sys.modules, "pywhispercpp", pkg)
    monkeypatch.setitem(sys.modules, "pywhispercpp.model", mod)
    monkeypatch.setattr(lw, "_models_dir", lambda: tmp_path)
    monkeypatch.setattr(lw, "_loaded_model", None)
    monkeypatch.setattr(lw, "_heal_attempts", {})
    monkeypatch.setattr(lw, "_prefer_faster_whisper", lambda: False)
    monkeypatch.setenv("CORVIN_STT_LOCAL_MODEL", SIZE)
    return types.SimpleNamespace(dir=tmp_path, file=tmp_path / f"ggml-{SIZE}.bin", seen=seen, Model=Model)


def _load():
    return lw.LocalWhisperProvider()._load_model(20)


def test_a_truncated_file_is_fetched_again_and_never_loaded(models):
    _sparse(models.file, 9 * 1024 * 1024)
    _load()
    assert models.seen == [FULL]


def test_a_download_that_broke_off_near_the_end_is_recognised(models, monkeypatch):
    models.Model.fail_after = FULL - 1
    with pytest.raises(STTProviderUnavailable):
        _load()
    assert models.seen == []
    models.Model.fail_after = None
    _load()
    assert models.seen == [FULL]
    assert not list(models.dir.glob("*.downloading"))


def test_a_file_another_process_is_still_writing_is_left_alone(models):
    _sparse(models.file, FULL - 1)
    mark = models.file.with_name(models.file.name + ".downloading")
    mark.write_text(str(os.getpid() + 1), encoding="utf-8")
    with pytest.raises(STTProviderUnavailable, match="still being downloaded"):
        _load()
    assert models.seen == [] and models.file.exists()
    old = time.time() - 600
    os.utime(models.file, (old, old))
    _load()
    assert models.seen == [FULL]


def test_a_complete_model_is_loaded_as_it_is(models):
    _sparse(models.file, FULL)
    _load()
    assert models.seen == [FULL] and [p.name for p in models.dir.iterdir()] == [models.file.name]

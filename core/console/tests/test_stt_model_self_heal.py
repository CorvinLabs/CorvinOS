"""Speech input whose model is missing is fetched by the status check: atomically, once, and audited."""
from __future__ import annotations

import io
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (ROOT / "core" / "console", ROOT / "corvin_operator" / "voice" / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from corvin_console import voice_provision as vp  # noqa: E402
from stt import local_whisper as lw  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    models = tmp_path / "whisper-models"
    monkeypatch.setattr(lw, "_models_dir", lambda: models)
    monkeypatch.setattr(lw, "_default_local_model", lambda: "small-q5_1")
    monkeypatch.setattr(lw, "_usable_present_model", lambda: None)
    monkeypatch.setattr(vp, "_egress_denied", lambda _t: None)
    monkeypatch.setattr(vp, "_stt_job", {"thread": None, "last": None})
    monkeypatch.setattr(vp, "_STT_MIN_BYTES", 10)
    audit: list = []
    monkeypatch.setattr(vp.console_audit, "action_performed", lambda **k: audit.append(("ok", k["target_id"])))
    monkeypatch.setattr(vp.console_audit, "action_failed", lambda **k: audit.append(("failed", k["target_id"])))
    return models, audit


def _downloader(monkeypatch, content: bytes, declared: "int | None" = None):
    calls: list = []

    class _Resp(io.BytesIO):
        headers = {"content-length": str(len(content) if declared is None else declared)}

    def urlopen(url, timeout=None):
        calls.append(url.rsplit("/", 1)[-1])
        return _Resp(content)

    monkeypatch.setitem(sys.modules, "pywhispercpp", types.ModuleType("pywhispercpp"))
    monkeypatch.setitem(sys.modules, "pywhispercpp.utils",
                        types.SimpleNamespace(_get_model_url=lambda m: f"https://example.invalid/ggml-{m}.bin"))
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return calls


def test_a_missing_model_is_downloaded_once(env, monkeypatch):
    models, audit = env
    calls = _downloader(monkeypatch, b"x" * 100)
    assert vp.self_heal_stt(tenant_id="_default") == "downloading"
    vp._stt_job["thread"].join(10)
    assert (models / "ggml-small-q5_1.bin").read_bytes() == b"x" * 100
    assert audit == [("ok", "whisper-small-q5_1")]
    assert vp.self_heal_stt(tenant_id="_default") == ""          # backoff: no second download
    assert calls == ["ggml-small-q5_1.bin"]


def test_an_incomplete_download_never_becomes_a_model(env, monkeypatch):
    models, audit = env
    _downloader(monkeypatch, b"403")
    vp.self_heal_stt(tenant_id="_default")
    vp._stt_job["thread"].join(10)
    assert list(models.iterdir()) == []
    assert audit == [("failed", "whisper-small-q5_1")]


def test_a_short_body_never_becomes_a_model(env, monkeypatch):
    models, audit = env
    _downloader(monkeypatch, b"x" * 100, declared=500)
    vp.self_heal_stt(tenant_id="_default")
    vp._stt_job["thread"].join(10)
    assert list(models.iterdir()) == []
    assert audit == [("failed", "whisper-small-q5_1")]


def _status(monkeypatch, models, files: dict):
    import stt
    models.mkdir(exist_ok=True)
    for name, size in files.items():
        with open(models / name, "wb") as fh:
            fh.truncate(size)
    monkeypatch.setattr(lw, "_models_dir", lambda: models)
    monkeypatch.setattr(lw, "_default_local_model", lambda: "medium-q5_0")
    monkeypatch.setitem(sys.modules, "pywhispercpp", types.ModuleType("pywhispercpp"))
    monkeypatch.setitem(sys.modules, "pywhispercpp.model", types.ModuleType("pywhispercpp.model"))
    monkeypatch.delenv("CORVIN_STT_LOCAL_MODEL", raising=False)
    return stt.provider_status()["local"]


def test_another_complete_model_counts_as_ready(tmp_path, monkeypatch):
    local = _status(monkeypatch, tmp_path / "m", {"ggml-small-q5_1.bin": 190 * 1024 * 1024})
    assert local["ready"] is True and "small-q5_1" in local["detail"]


def test_a_broken_off_file_is_not_ready(tmp_path, monkeypatch):
    local = _status(monkeypatch, tmp_path / "m", {"ggml-medium-q5_0.bin": 5 * 1024 * 1024})
    assert local["ready"] is False and local["model_present"] is False

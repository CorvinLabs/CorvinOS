"""A graphic written as x.svg + x.png reaches a messenger as the PNG only (CONCEPT-0151, T-0653).

Drives the real bridge entry point ``adapter.process_one`` with a sandboxed home and a fake worker
that writes into the chat's ``outputs/``; the envelopes the daemon would send are read from the
outbox.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

SHARED = Path(__file__).resolve().parents[1]
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    base = tmp_path
    for d in ("inbox", "outbox", "processed", "bridges", "home"):
        (base / d).mkdir()
    for k, v in {
        "CORVIN_HOME": base / "corvin", "XDG_CONFIG_HOME": base / "xdg", "HOME": base / "home",
        "CORVIN_TENANT_ID": "_default", "CORVIN_AUDIT_ANCHOR_KEY": base / "anchor.key",
        "ADAPTER_INBOX": base / "inbox", "ADAPTER_OUTBOX": base / "outbox",
        "ADAPTER_PROCESSED": base / "processed", "ADAPTER_BRIDGES_DIR": base / "bridges",
        "ADAPTER_FAKE_CLAUDE": "1", "ADAPTER_FAKE_DELAY": "0", "ADAPTER_DISABLE_VOICE": "1",
        "ADAPTER_ROUTING_MODE": "off", "CLAUDE_CONFIG_DIR": base / "claude-cfg",
    }.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.delenv("FORGE_ROOT", raising=False)
    sys.modules.pop("adapter", None)
    import adapter  # type: ignore
    adapter._house_rules_classifier = lambda task, rules, auth, **_kw: ("", 1.0, "test-benign")
    return adapter, base


def _run(adapter, base, monkeypatch, chat: str, files: dict[str, bytes]) -> list[str]:
    def _worker(prompt, **_kw):
        out = adapter._session_dir("discord", chat) / "outputs"
        out.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (out / name).write_bytes(data)
        return "here is the picture"
    monkeypatch.setattr(adapter, "call_claude_streaming", _worker)
    f = base / "inbox" / f"{chat}.json"
    f.write_text(json.dumps({"id": chat, "channel": "discord", "from": "424242",
                             "chat_id": chat, "chat_type": "private",
                             "text": "explain it with a picture", "ts": time.time()}), encoding="utf-8")
    adapter.process_one(f, settings={"whitelist": ["424242"]})
    envelopes = [json.loads(p.read_text(encoding="utf-8")) for p in (base / "outbox").glob("*.json")]
    return [str(e.get(k)) for e in envelopes
            for k in ("document_path", "image_path", "video_path") if e.get(k)]


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"></svg>'
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def test_svg_with_same_named_png_is_sent_as_png_only(sandbox, monkeypatch):
    adapter, base = sandbox
    paths = _run(adapter, base, monkeypatch, "pair-1", {"flow.svg": SVG, "flow.png": PNG, "notes.txt": b"x"})
    assert any(p.endswith("outputs/flow.png") for p in paths), paths      # the picture goes out
    assert any(p.endswith("outputs/notes.txt") for p in paths), paths     # positive control: others untouched
    assert not any(p.endswith("outputs/flow.svg") for p in paths), paths


def test_lone_svg_is_still_attached(sandbox, monkeypatch):
    adapter, base = sandbox
    paths = _run(adapter, base, monkeypatch, "pair-2", {"only.svg": SVG})
    assert any(p.endswith("outputs/only.svg") for p in paths), paths

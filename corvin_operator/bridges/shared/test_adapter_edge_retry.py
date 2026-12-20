"""The messenger bridges' own edge-tts call: a connection that dropped is tried again, anything else is not.

Same cause as tests/test_say_edge_retry.py (Microsoft's host resets a share of the TLS handshakes). The real
``_try_edge_tts`` runs; the speech library and the ffmpeg run are doubles.
"""
from __future__ import annotations

import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adapter  # type: ignore  # noqa: E402


@pytest.mark.parametrize("errors, attempts, spoken", [
    ([ConnectionResetError(), ConnectionResetError()], 3, True),
    ([ConnectionResetError()] * 9, 4, False),
    ([socket.gaierror("unknown host")], 1, False),
    ([RuntimeError("HTTP 403")], 1, False),
])
def test_only_a_dropped_connection_is_tried_again(monkeypatch, tmp_path, errors, attempts, spoken):
    calls = []

    class Communicate:
        def __init__(self, text, voice):
            pass

        async def save(self, path):
            calls.append(path)
            if len(calls) <= len(errors):
                raise errors[len(calls) - 1]
            Path(path).write_bytes(b"ID3")

    monkeypatch.delenv("CORVIN_TTS_LOCAL_ONLY", raising=False)
    monkeypatch.setitem(sys.modules, "edge_tts", types.SimpleNamespace(Communicate=Communicate))
    monkeypatch.setattr(adapter, "OUTBOX", tmp_path)
    monkeypatch.setattr(adapter, "_resolve_ffmpeg_bin", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stderr=b""))
    assert (adapter._try_edge_tts("Hallo", "de") is not None) is spoken
    assert len(calls) == attempts

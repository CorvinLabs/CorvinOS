"""edge-tts: a dropped connection is tried again inside the tier's own budget.

Measured 2026-12-19 (Windows): Microsoft's speech host reset 4 of 15 TLS handshakes within 0.1 s while the
next connect worked. say.py made one attempt, so a spoken summary fell to another voice and a CorvinTV job
without an offline voice failed. The real ``_try_edge`` runs here; only the network library is a double.
"""
from __future__ import annotations

import asyncio
import ssl
import sys
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "corvin_operator" / "voice" / "scripts"))
aiohttp = pytest.importorskip("aiohttp")
import say  # noqa: E402


def _reset() -> Exception:
    return aiohttp.ClientConnectorError(types.SimpleNamespace(host="h", port=443, ssl=True, is_ssl=True),
                                        ConnectionResetError(22, "gone"))


@pytest.fixture
def edge(monkeypatch):
    """``edge(errors)``: each call of save() raises the next error, then writes audio."""
    def make(errors, hang=0.0):
        calls = []

        class Communicate:
            def __init__(self, text, voice):
                self.used = False

            async def save(self, path):
                assert not self.used, "a Communicate object streams only once"
                self.used = True
                calls.append(time.monotonic())
                if hang:
                    await asyncio.sleep(hang)
                if len(calls) <= len(errors):
                    raise errors[len(calls) - 1]
                Path(path).write_bytes(b"ID3audio")

        monkeypatch.setitem(sys.modules, "edge_tts", types.SimpleNamespace(Communicate=Communicate))
        return calls
    return make


def test_dropped_connections_are_tried_again_and_the_voice_speaks(edge, tmp_path):
    calls = edge([_reset(), ConnectionResetError(), aiohttp.ServerDisconnectedError()])
    out = tmp_path / "a.mp3"
    assert say._try_edge(out, "Hallo", "de", 10) is True
    assert len(calls) == 4 and out.read_bytes() == b"ID3audio"


def test_it_gives_up_after_a_fixed_number_of_attempts(edge, tmp_path, capsys):
    calls = edge([_reset() for _ in range(50)])
    assert say._try_edge(tmp_path / "a.mp3", "Hallo", "de", 10) is False
    assert len(calls) == say._EDGE_CONNECT_ATTEMPTS
    assert "edge-tts failed: ClientConnectorError" in capsys.readouterr().err


@pytest.mark.parametrize("error", [ssl.SSLCertVerificationError("bad"), ValueError("bad voice")])
def test_an_error_that_would_repeat_is_not_tried_again(edge, tmp_path, error):
    calls = edge([error] * 5)
    assert say._try_edge(tmp_path / "a.mp3", "Hallo", "de", 10) is False
    assert len(calls) == 1


def test_the_retries_stay_inside_the_tiers_budget(edge, tmp_path):
    calls = edge([_reset() for _ in range(50)], hang=0.5)
    start = time.monotonic()
    assert say._try_edge(tmp_path / "a.mp3", "Hallo", "de", 2.0) is False
    assert time.monotonic() - start < 2.5 and len(calls) < say._EDGE_CONNECT_ATTEMPTS

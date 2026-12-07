"""Review R5-5: GET /v1/console/plugins read the installed distributions' entry points once PER LISTED PLUGIN, inside
the async handler (the event loop). It now reads them once per request, in a worker thread."""
from __future__ import annotations

import importlib.metadata as md
import sys
import threading
from pathlib import Path

_THIS = Path(__file__).resolve()
sys.path.insert(0, str(_THIS.parent))

from test_admin_route import _sandbox  # noqa: E402


def test_entry_points_are_read_once_per_request_off_the_loop(tmp_path, monkeypatch):
    calls: list[str] = []
    real = md.entry_points

    def counting(*a, **k):
        calls.append(threading.current_thread().name)
        return real(*a, **k)

    with _sandbox(tmp_path) as (client, _csrf, _home, _):
        from corvin_console.routes import plugins as routes_plugins  # noqa: PLC0415

        class _Rec:
            def __init__(self, pid):
                self.plugin_id = pid
                self.class_path = None

        recs = [_Rec(f"card_{i}") for i in range(6)]

        class _Reg:
            records = {r.plugin_id: r for r in recs}

        seen: list[str] = []
        loop_threads: set[str] = set()

        def fake_to_out(record, ep_names=routes_plugins._EP_UNSET):
            # runs in the handler, i.e. on the event loop; the real decision with the names the handler passed in
            loop_threads.add(threading.current_thread().name)
            seen.append(record.plugin_id)
            routes_plugins._has_no_code(record, ep_names)
            return None

        monkeypatch.setattr(routes_plugins, "_load", lambda tenant_id: _Reg())
        monkeypatch.setattr(routes_plugins, "_to_out", fake_to_out)
        monkeypatch.setattr(routes_plugins, "_running_builtins", lambda ids: [])
        monkeypatch.setattr(routes_plugins, "_running_unlisted", lambda ids: [])
        monkeypatch.setattr(md, "entry_points", counting)
        client.get("/v1/console/plugins")   # the stub records fail the response model (500): the count is the point
        assert seen == sorted(r.plugin_id for r in recs), seen
        assert len(calls) == 1, calls                       # was one per listed plugin
        assert calls[0] not in loop_threads, (calls, loop_threads)


def test_has_no_code_with_and_without_names():
    from corvin_console.routes import plugins as routes_plugins  # noqa: PLC0415

    class R:
        plugin_id = "x"
        class_path = None

    assert routes_plugins._has_no_code(R(), frozenset({"y"})) is True
    assert routes_plugins._has_no_code(R(), frozenset({"x"})) is False
    assert routes_plugins._has_no_code(R(), None) is False

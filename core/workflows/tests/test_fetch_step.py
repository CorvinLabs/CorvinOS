"""The ``fetch`` step: deny by default, public addresses only, every redirect judged. The network is scripted; the
last test reads the real S&P 500 (CORVIN_E2E_NETWORK=1)."""
from __future__ import annotations

import json
import os
import threading

import pytest

from corvin_workflows import fetch as f
from corvin_workflows.engines import StubEngine
from corvin_workflows.runner import DAGRunner
from corvin_workflows.storage import WorkflowDoc
from corvin_workflows.validator import WorkflowInvalid, validate

HOST = "data.example.org"


def _doc(*nodes):
    return WorkflowDoc.from_dict({"awp": "1.0.0", "workflow": {"name": "f", "description": "d"},
                                  "orchestration": {"engine": "dag", "graph": list(nodes)}})


def _fetch(nid="get", url=f"https://{HOST}/a", deps=(), **extra):
    return {"id": nid, "type": "fetch", "depends_on": list(deps), "url": url, **extra}


@pytest.fixture
def net(tmp_path, monkeypatch):
    """A scripted internet: ``pages[url] = (status, headers, body)``; DNS answers a public address."""
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    pages: dict = {}
    seen: list = []
    dns = {HOST: "93.184.216.34", "other.example.org": "93.184.216.34", "inside.example.org": "10.0.0.5",
           "meta.example.org": "169.254.169.254"}

    def once(url, address):
        seen.append((url, address))
        return pages.get(url, (404, {}, b""))

    monkeypatch.setattr(f, "_get_once", once)
    monkeypatch.setattr(f.socket, "getaddrinfo", lambda host, *a, **k: [(2, 1, 6, "", (dns[host], 443))])
    f.save_allowed_hosts("_default", [HOST, "inside.example.org", "meta.example.org"])
    return pages, seen


def _run(*nodes, inputs=None):
    return DAGRunner(_doc(*nodes), engine=StubEngine(default=lambda c: {}), tenant_id="_default").run(inputs or {})


def _ok(body):
    return 200, {}, json.dumps(body).encode() if not isinstance(body, bytes) else body


def test_batch_with_select_feeds_a_code_step_without_any_model(net):
    pages, seen = net
    for t in ("A", "B%2FC"):
        pages[f"https://{HOST}/q/{t}"] = _ok({"r": [{"close": [1, 2, 3]}], "noise": "x" * 100})
    code = {"id": "sum", "type": "code", "language": "python3", "depends_on": ["get"], "inputs": {"rows": "get.rows"},
            "outputs": ["total"], "source": "def main(rows):\n    return {'total': sum(sum(r['close']) for r in rows)}"}
    names = {"id": "names", "type": "code", "language": "python3", "depends_on": [], "outputs": ["t"],
             "source": "def main():\n    return {'t': ['A', 'B/C']}"}
    r = _run(names, _fetch(url=f"https://{HOST}/q/{{item}}", deps=["names"], items_from="names.t",
                           select={"close": "r.0.close"}), code)
    assert r.state == "complete", r.error
    assert r.final_state["get"]["rows"][1] == {"item": "B/C", "close": [1, 2, 3]}  # the slash stayed inside one segment
    assert r.final_state["sum"]["total"] == 12


@pytest.mark.parametrize("url, words", [
    ("http://data.example.org/a", "https"),
    ("https://user@data.example.org/a", "https"),
    ("https://data.example.org:8765/a", "https"),
    ("https://{item}/a", "written out"),
    ("https://127.0.0.1/a", "public host name"),
    ("https://localhost/a", "public host name"),
    ("https://printer.local/a", "public host name"),
    (f"https://{HOST}/{{secret}}", "placeholders"),
])
def test_addresses_that_are_refused_when_the_workflow_is_saved(url, words):
    with pytest.raises(WorkflowInvalid, match=words):
        validate(_doc(_fetch(url=url, items_from="x.y")))


def test_a_host_nobody_allowed_is_never_contacted(net):
    pages, seen = net
    r = _run(_fetch(url="https://other.example.org/a"))
    assert r.state == "failed" and "not allowed" in r.error and not seen


@pytest.mark.parametrize("host", ["inside.example.org", "meta.example.org"])
def test_an_allowed_name_that_points_inside_is_refused(net, host):
    pages, seen = net
    r = _run(_fetch(url=f"https://{host}/a"))
    assert r.state == "failed" and "public address" in r.error and not seen


def test_every_redirect_is_judged_again(net):
    pages, seen = net
    pages[f"https://{HOST}/a"] = (302, {"location": "https://other.example.org/steal"}, b"")
    r = _run(_fetch())
    assert r.state == "failed" and "not allowed" in r.error and [u for u, _ in seen] == [f"https://{HOST}/a"]
    assert seen[0][1] == "93.184.216.34"  # connected to the checked address


def test_forbidden_by_the_network_policy_wins_over_the_allowlist(net, monkeypatch):
    monkeypatch.setattr(f, "_egress_allows", lambda host, tenant: False)
    r = _run(_fetch())
    assert r.state == "failed" and "network policy" in r.error and not net[1]


def test_some_failed_items_are_named_too_many_fail_the_step(net):
    pages, _ = net
    for i in range(9):
        pages[f"https://{HOST}/{i}"] = _ok({"v": i})
    ids = {"id": "n", "type": "code", "language": "python3", "depends_on": [], "outputs": ["l"],
           "source": "def main():\n    return {'l': list(range(10))}"}
    r = _run(ids, _fetch(url=f"https://{HOST}/{{item}}", deps=["n"], items_from="n.l"))
    assert r.state == "complete" and r.final_state["get"]["count"] == 9 and r.final_state["get"]["failed"] == [9]
    for i in range(5):
        pages.pop(f"https://{HOST}/{i}")
    r = _run(ids, _fetch(url=f"https://{HOST}/{{item}}", deps=["n"], items_from="n.l"))
    assert r.state == "failed" and "requests to" in r.error


def test_dot_segments_from_data_cannot_change_the_path(net):
    r = _run(_fetch(url=f"https://{HOST}/v/{{input.x}}"), inputs={"x": ".."})
    assert r.state == "failed" and not net[1]


def test_fetch_may_not_follow_private_data():
    private = {"id": "p", "type": "agent", "agent": "a", "depends_on": [], "resources": ["knowledge"]}
    with pytest.raises(WorkflowInvalid, match="private data"):
        validate(_doc(private, _fetch(deps=["p"])))


def test_the_allowlist_takes_names_only(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    assert f.allowed_hosts("_default") == []
    assert f.save_allowed_hosts("_default", ["Example.ORG.", "example.org"]) == ["example.org"]
    for bad in ("10.0.0.1", "localhost", "a b.com", "x.internal", "https://example.org"):
        with pytest.raises(ValueError):
            f.save_allowed_hosts("_default", [bad])
    assert f.allowed_hosts("_default") == ["example.org"]


def test_a_model_prompt_gets_an_excerpt_never_the_bulk():
    from corvin_workflows.engines import EngineCall
    from corvin_workflows.engines_claude import _build_prompt

    state = {f"f{i}": {"fetched": True, "text": "x" * 400_000} for i in range(6)}
    assert len(_build_prompt(EngineCall(agent="a", instructions="go", state=state)).encode()) < 80_000
    # umlauts and CJK, a lost marker, a nested result: measured in the bytes that are sent
    nasty = {"a": {"fetched": True, "text": "\u00e4\u6f22" * 300_000}, "b": {"rows": ["\U0001f600" * 200_000]},
             "c": {"merged": {"x": {"fetched": True, "text": '"\\' * 300_000}}}}
    assert len(_build_prompt(EngineCall(agent="a", instructions="go", state=nasty)).encode()) < 100_000


def test_addresses_that_only_look_public():
    for inside in ("64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "fec0::1", "::ffff:127.0.0.1", "2002:7f00:1::", "100.64.0.1"):
        assert not f.is_public(inside), inside
    assert f.is_public("93.184.216.34") and f.is_public("64:ff9b::5db8:d822")


def test_a_trickling_host_is_cut_off(monkeypatch):
    import socket
    import time

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def trickle():
        conn, _ = server.accept()
        try:
            for _ in range(200):
                conn.send(b"H")
                time.sleep(0.05)
        except OSError:
            pass

    threading.Thread(target=trickle, daemon=True).start()
    port = server.getsockname()[1]

    def plain_connect(self):  # the scripted server speaks no TLS
        self.sock = socket.create_connection(("127.0.0.1", port), 5)

    monkeypatch.setattr(f._Pinned, "connect", plain_connect)
    monkeypatch.setattr(f, "_REQUEST_DEADLINE_S", 0.5)
    t0 = time.time()
    with pytest.raises(Exception):
        f._get_once("https://data.example.org/a", "93.184.216.34")
    assert time.time() - t0 < 3

"""Review round 2 (2026-12-06), console side: through the REAL chat WebSocket turn and the REAL Daily Start routes.

* R2-10 / R2-11: the panel gate is proven on a real turn (``/v1/console/chat/sessions/{sid}/stream`` with the fake
  ``claude`` CLI): a ``corvin-panel.html`` in the session workdir is installed only when the operator's message asked
  for a panel, and a discarded one is SAID in the turn (and kept in the stored answer). Round 1 proved the call only by
  grepping the source.
* R2-11: ``panel_requested`` - "solar panel" / "kein Panel" are no request, "Widget in der Seitenleiste" /
  "eine Ansicht in der Konsole" are. R3-4: a console word alone, a question, a negated verb and pasted or quoted text
  are no request either; the verb must govern the noun (table both ways, and one real turn with a pasted document).
* R2-3: the console marks its worker as the owner's turn (``CORVIN_SENDER_ROLE=owner``) and drops an inherited
  ``CORVIN_CHANNEL_ID`` - read from the environment the spawned CLI actually received.
* R2-4: Daily Start's example sentence creates an entry with the same title as the user's own reminder; the
  script's ``tryout_ids`` names only the new entry, and deleting it through the real route leaves the user's entry.

Substituted, none of it under test: the house-rules classifier and the license gate (as in
``test_followup_grading_ws_e2e.py``), the model (a fake CLI replaying a fixture).
"""
from __future__ import annotations

import importlib.util
import json
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_THIS = Path(__file__).resolve()
_REPO = _THIS.parents[3]
for _p in (_REPO, _REPO / "core" / "console", _REPO / "corvin_operator" / "bridges" / "shared",
           _REPO / "corvin_operator" / "bridges" / "shared" / "tests",
           _REPO / "corvin_operator" / "forge", _REPO / "corvin_operator" / "skill-forge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bgscope_testkit as kit  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX launcher for the fake claude CLI")
PANEL_HTML = "<html><head><title>Round Two Panel</title></head><body>hi</body></html>"


def _launcher(tmp: Path) -> Path:
    """The fake CLI behind a launcher that first records the environment the console handed it."""
    bin_dir = tmp / "fake-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher = bin_dir / "claude"
    envlog = tmp / "spawn-env.jsonl"
    launcher.write_text(
        "#!/bin/sh\n"
        f"{sys.executable!r} -c 'import json,os,sys; open(sys.argv[1],\"a\").write(json.dumps({{k: os.environ.get(k) "
        f"for k in (\"CORVIN_SENDER_ROLE\", \"CORVIN_CHANNEL_ID\")}})+chr(10))' {str(envlog)!r}\n"
        f"exec {sys.executable!r} {str(kit.FAKE)!r} \"$@\"\n", encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return launcher


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "corvin"
    home.mkdir()
    proj = tmp_path / "shared_repo"
    proj.mkdir()
    (proj / ".corvin_repo").write_text("", encoding="utf-8")
    monkeypatch.setenv("CORVIN_HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("FORGE_ROOT", raising=False)
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    for _mod in [m for n, m in list(sys.modules.items())
                 if n.endswith("security_events") and hasattr(m, "_ANCHOR_KEY_LOADED")]:
        monkeypatch.setattr(_mod, "_ANCHOR_KEY", None)
        monkeypatch.setattr(_mod, "_ANCHOR_KEY_LOADED", False)
        monkeypatch.setattr(_mod, "_ANCHOR_KEY_REFUSED", None)
    monkeypatch.setenv("CORVIN_TENANT_ID", "_default")
    monkeypatch.setenv("CORVIN_PROJECT_ROOT", str(proj))
    monkeypatch.setenv("CORVIN_OS_ENGINE", "claude_code")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-dummy-not-a-credential")
    monkeypatch.delenv("VOICE_AUDIT_PATH", raising=False)
    monkeypatch.setenv("CORVIN_CLAUDE_BIN", str(_launcher(tmp_path)))
    monkeypatch.setenv("FAKE_CLAUDE_SPEEDUP", "4.0")
    monkeypatch.setenv("FAKE_CLAUDE_SILENT_S", "0.0")
    monkeypatch.setenv("FAKE_CLAUDE_PIDFILE", str(tmp_path / "fake.pid"))
    lines = [{"type": "system", "subtype": "init", "session_id": "r2-ws"},
             {"type": "assistant", "message": {"role": "assistant", "content": [
                 {"type": "text", "text": "Done - I built a panel for you."}]}, "session_id": "r2-ws"},
             {"type": "result", "subtype": "success", "is_error": False, "result": "Done - I built a panel for you.",
              "session_id": "r2-ws"}]
    monkeypatch.setenv("FAKE_CLAUDE_FIXTURE", str(kit.write_fixture(tmp_path / "fixture", "r2-ws", lines)))
    # a bridge variable in the CONSOLE's own environment must not reach its worker (R2-3)
    monkeypatch.setenv("CORVIN_CHANNEL_ID", "discord:999")
    monkeypatch.setenv("CORVIN_SENDER_ROLE", "none")
    import house_rules as _hr  # type: ignore  # noqa: PLC0415
    monkeypatch.setattr(_hr, "_house_rules_classifier", lambda task, rules, auth, **kw: ("", 1.0, "test-benign"))
    from corvin_console import chat_runtime as cr  # noqa: PLC0415
    # the panel store's capability gate (forge.create) is the license gate - granted here, not under test
    monkeypatch.setattr("corvin_console.routes.license_gates._gate", lambda *a, **k: None)
    return MagicMock(cr=cr, tmp=tmp_path, home=home)


def _rec(tenant: str = "_default"):
    rec = MagicMock()
    rec.tenant_id = tenant
    rec.sid_fingerprint = f"fp-r2-{tenant}"
    rec.tier = "owner"
    rec.token_fingerprint = ""
    return rec


def _turn(env, text: str, sess=None) -> tuple[list[dict], object]:
    from fastapi import FastAPI  # noqa: PLC0415
    from fastapi.testclient import TestClient  # noqa: PLC0415
    from corvin_console.routes import chat as chat_routes  # noqa: PLC0415

    sess = sess or env.cr.create_session("_default")
    (Path(sess.workdir) / "corvin-panel.html").write_text(PANEL_HTML, encoding="utf-8")
    app = FastAPI()
    app.include_router(chat_routes.router, prefix="/v1/console")
    wire: list[dict] = []
    with (patch.object(chat_routes.session_auth, "load_session", return_value=_rec()),
          patch("corvin_console.routes._compute_license_gate.enforce_chat_turns", lambda *a, **k: None)):
        client = TestClient(app)
        client.cookies.set("corvin_console_sid", "valid-sid")
        with client.websocket_connect(f"/v1/console/chat/sessions/{sess.sid}/stream") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "user", "text": text})
            while True:
                ev = ws.receive_json()
                wire.append(ev)
                if ev.get("type") == "done":
                    break
    return wire, sess


def _panels(env) -> list[str]:
    root = env.home / "tenants" / "_default"
    return sorted(p.name for p in root.rglob("*.html") if "panel" in str(p.parent).lower())


def _text(wire) -> str:
    return "".join(str(e.get("text") or "") for e in wire if e.get("type") == "delta")


def test_a_turn_that_asked_for_no_panel_installs_none_and_says_so(env):
    wire, sess = _turn(env, "Summarise the solar panel report for me")
    assert any(e.get("type") == "done" for e in wire), wire
    assert "was NOT installed" in _text(wire), _text(wire)
    assert not (Path(sess.workdir) / "corvin-panel.html").exists()  # consumed, not retried next turn
    assert _panels(env) == [], _panels(env)
    # kept in the stored answer: a reload still says it
    stored = json.dumps(env.cr.read_turns("_default", sess.sid))
    assert "was NOT installed" in stored, stored[-600:]


def test_a_turn_that_asked_for_a_panel_installs_it(env):
    wire, _sess = _turn(env, "Build me a panel in the console that shows my sessions")
    assert "was NOT installed" not in _text(wire)
    assert "I built a panel" in _text(wire), _text(wire)
    assert _panels(env), "the requested panel was not stored"


def test_the_console_worker_is_marked_as_the_owners_turn(env):
    _turn(env, "hello")
    rows = [json.loads(x) for x in (env.tmp / "spawn-env.jsonl").read_text().splitlines()]
    assert rows and rows[-1] == {"CORVIN_SENDER_ROLE": "owner", "CORVIN_CHANNEL_ID": None}, rows


@pytest.mark.parametrize("prompt, want", [
    ("Build me a dashboard of my sessions", True),
    ("Erstelle mir ein Panel für die Läufe", True),
    ("Bau mir ein Widget in der Seitenleiste", True),
    ("Erstelle eine Ansicht in der Konsole für meine Aufgaben", True),
    ("add a page to the sidebar with my reminders", True),
    ("Summarise the solar panel report", False),
    ("kein Panel bitte, nur eine Zusammenfassung", False),
    ("Don't build a dashboard, just answer", False),
    ("Summarise this PDF for me", False),
    ("Auf Seite 3 steht der Fehler", False),
    ("Show me the view from the Alps", False),
])
def test_panel_requested(env, prompt, want):
    assert env.cr.panel_requested(prompt) is want


# ------------------------------------------------------------------------------------ R3-4 a verb that governs the noun
_PASTED_DOC = ("Please summarise this meeting note for me.\n\nMeeting notes 2026-12-01\n- roadmap reviewed\n"
               "- Action: create a panel in the console for the KPIs\n- budget unchanged\n- next meeting Friday\n"
               "Thanks!")
R3_PANEL_TABLE = [
    # measured as false requests in review round 3
    ("the dashboard shows wrong numbers, can you check the logs", False),
    ("Can you explain the Corvin console panels?", False),
    ("write a widget test for the console", False),
    ("don't build anything, but is the panel loading slowly?", False),
    (_PASTED_DOC, False),
    ("Summarise this:\n```\nbuild me a dashboard in the console\n```", False),
    ("> create a panel in the console\nwhat does this line in the docs mean?", False),
    ('What happens when I say "build me a dashboard"?', False),
    ("Build the tests first. The dashboard is fine.", False),
    ("make the tests pass and also check whether the dashboard is up", False),
    # real requests
    ("Build me a panel in the console that shows my sessions", True),
    ("can you build me a dashboard of my costs?", True),
    ("I'd like a dashboard of my open tasks", True),
    ("Kannst du mir ein Panel für die Läufe bauen?", True),
    ("Leg mir ein Widget in der Seitenleiste an", True),
    ("create a live view of the build queue", True),
    ("Please add a page to the console sidebar listing my reminders", True),
    ("Hi!\nCould you create a dashboard for my sessions?\nThanks", True),
]


@pytest.mark.parametrize("prompt, want", R3_PANEL_TABLE)
def test_panel_requested_round3(env, prompt, want):
    assert env.cr.panel_requested(prompt) is want


def test_a_pasted_document_asking_for_a_panel_installs_none(env):
    """The real turn: a document pasted into the chat says "create a panel in the console" - nothing is installed."""
    wire, sess = _turn(env, _PASTED_DOC)
    assert "was NOT installed" in _text(wire), _text(wire)
    assert _panels(env) == [], _panels(env)


# ------------------------------------------------------------------------------------ R2-4 Daily Start try-out
_INDEX_ID = "plugin:buildin-knowledge_management-daily_start"


def _script():
    path = _REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts" / "build_plugin.py"
    spec = importlib.util.spec_from_file_location("build_plugin_r2_console", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_tryout_removes_only_its_own_entry_never_the_users():
    sys.path.insert(0, str(_THIS.parent))
    from test_admin_route import _sandbox  # noqa: PLC0415
    from corvin_console.routes import marketplace_resolve  # noqa: PLC0415
    try:
        marketplace_resolve.resolve_builtin_dir(_INDEX_ID)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Daily Start plugin source not reachable (buildin tier): {exc}")
    mod = _script()
    sentence = mod.READY["daily-start"]["sentence"]["en"]
    with _sandbox(Path(tempfile.mkdtemp(prefix="r2-daily-start-"))) as (client, csrf, _home, _):
        from corvin_console.routes import marketplace_install as mi, marketplace_resolve as mr  # noqa: PLC0415
        plugin_dir, manifest = mr.load_manifest(_INDEX_ID)
        mi._lifecycle("_default").install(mr.record_from_manifest(manifest, plugin_dir=plugin_dir),
                                          installed_by="test:r2")
        h = {"X-CSRF-Token": csrf}
        assert client.post("/v1/console/plugins/daily_start/enable", json={}, headers=h).status_code in (200, 204)
        # the user's own reminder - the same sentence, so the same title
        r = client.post("/v1/console/daily-start/command", json={"text": sentence, "source": "panel", "lang": "en",
                                                                 "request_id": "user-own-1"}, headers=h)
        assert r.status_code == 201, r.text
        mine = {e["id"] for e in r.json()["entries"]}
        # the skill's example sentence (step 5 of ready-build)
        r = client.post("/v1/console/daily-start/command", json={"text": sentence, "source": "prompt", "lang": "en",
                                                                 "request_id": "corvin-skill-example-en"}, headers=h)
        assert r.status_code == 201, r.text
        res = r.json()
        titles = {e["title"] for e in res["entries"]}
        state = client.get("/v1/console/daily-start/state").json()
        same_title = [e for e in state["entries"] if e.get("title") in titles]
        assert len(same_title) >= 2, same_title          # the old rule (by title) would delete both
        ids = mod.tryout_ids(res)
        assert ids and not (set(ids) & mine), (ids, mine)
        for i in ids:
            assert client.delete(f"/v1/console/daily-start/entries/{i}", headers=h).status_code == 200
        left = {e["id"] for e in client.get("/v1/console/daily-start/state").json()["entries"]}
        assert mine <= left, "the user's own reminder was deleted"
        # a repeated example sentence (an earlier run's answer) removes nothing
        r = client.post("/v1/console/daily-start/command", json={"text": sentence, "source": "prompt", "lang": "en",
                                                                 "request_id": "corvin-skill-example-en"}, headers=h)
        assert r.json().get("repeated") is True and mod.tryout_ids(r.json()) == []


# ------------------------------------------------------------------- R4-7 the verb must introduce a NEW panel
R4_PANEL_TABLE = [
    # measured as false requests in review round 4
    ("I want to know why the panel is broken", False),
    ("I need the dashboard numbers explained", False),
    ("I'd like to understand the dashboard", False),
    ("make the dashboard faster please", False),
    ("add a test for the widget", False),
    ("please add logging to the dashboard code", False),
    ("I need to fix the widget in the console", False),
    ("build the dashboard tests and run them", False),
    ("Ich möchte wissen, warum das Panel leer ist", False),
    ("mach das Dashboard schneller", False),
    # real requests, including the article forms
    ("I want a dashboard of my costs", True),
    ("I need a new widget in the sidebar for my reminders", True),
    ("build a new dashboard for the nightly runs", True),
    ("make me a small widget that shows the queue", True),
    ("create an overview dashboard of my sessions", True),
    ("Ich möchte ein Panel für meine Läufe", True),
    ("Kannst du mir noch ein Widget bauen?", True),
]


@pytest.mark.parametrize("prompt, want", R4_PANEL_TABLE)
def test_panel_requested_round4(env, prompt, want):
    assert env.cr.panel_requested(prompt) is want


# ------------------------------------------------------------------- R5-4 filler words around the recipient
R5_PANEL_TABLE = [
    ("Erstelle bitte ein Dashboard für die Kosten", True),
    ("Bau mir bitte ein Dashboard", True),
    ("Mach mir mal ein Panel", True),
    ("Bau uns doch mal ein Dashboard", True),
    ("build me please a panel", True),
    ("could you just quickly build me a dashboard of my runs?", True),
    ("Kannst du mir bitte ein Panel für die Läufe bauen?", True),
    ("Bau uns doch bitte mal ein kleines Dashboard", True),
    # still no request
    ("Mach bitte das Dashboard schneller", False),
    ("please just check the dashboard", False),
    ("Bau bitte keinen Dashboard-Kram, erklär es nur", False),
    ("make please the dashboard faster", False),
    ("Erstelle bitte eine Zusammenfassung, kein Panel", False),
]


@pytest.mark.parametrize("prompt, want", R5_PANEL_TABLE)
def test_panel_requested_round5(env, prompt, want):
    assert env.cr.panel_requested(prompt) is want

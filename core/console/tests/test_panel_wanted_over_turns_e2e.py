"""A panel built over several chat turns lands in the sidebar without the user having to say "panel" again (2026-12-10).

Through the REAL chat WebSocket turn and, for what the sidebar lists, the REAL ``GET /v1/console/panels`` route. The
harness (sandbox, fake ``claude`` CLI, a ``corvin-panel.html`` in the session workdir) is the one of
``test_review_round2_console_e2e.py``. Measured before the change: "weiter" after "Build me a panel ..." discarded the
finished panel and told the user to ask for it again.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from test_review_round2_console_e2e import _panels, _rec, _text, _turn, env  # noqa: F401 - env is a fixture

ASK = "Build me a panel in the console that shows my sessions"


def _sidebar(env) -> list[str]:
    """What the sidebar's own request answers."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from corvin_console.deps import require_session
    from corvin_console.routes import panels
    app = FastAPI()
    app.include_router(panels.router, prefix="/v1/console")
    app.dependency_overrides[require_session] = lambda: _rec()
    return [p["title"] for p in TestClient(app).get("/v1/console/panels").json()["panels"]]


def _attach(env, sess, template: str) -> Path:
    from core.projects import attachment, manifest, registry
    root = env.tmp / "my-project"
    root.mkdir()
    (root / "project.yaml").write_text(
        f"schema: {manifest.SCHEMA}\nid: my-project\ntitle: My project\ntenant: _default\ntemplate: software@1\n", encoding="utf-8")
    registry.register("_default", "my-project", root, template)
    attachment.attach("_default", sess.sid, "my-project", str(registry.get("_default", "my-project")["path"]))
    assert env.cr._project_attachment_parts(sess), "positive control: the chat is attached"
    return root


@pytest.mark.parametrize("follow_up", ["weiter", "make it blue", "Ja mach das so", "mach das Panel schneller"])
def test_a_follow_up_turn_installs_the_panel_asked_for_earlier(env, follow_up):  # noqa: F811
    sess = env.cr.create_session("_default")
    _turn(env, "hello", sess)
    assert _sidebar(env) == []                                  # nothing asked for yet: discarded
    wire, _ = _turn(env, ASK, sess)
    assert "already in the sidebar" in _text(wire)
    for p in (env.home / "tenants" / "_default" / "global" / "console_panels").glob("*/*"):
        p.unlink()
    assert _sidebar(env) == []
    wire, _ = _turn(env, follow_up, sess)
    assert "was NOT installed" not in _text(wire), _text(wire)
    assert _sidebar(env) == ["Round Two Panel"]


def test_the_notice_comes_before_done_so_the_sidebar_refetch_sees_the_panel(env):  # noqa: F811
    wire, _ = _turn(env, ASK)
    kinds = [("panel" if "already in the sidebar" in str(e.get("text")) else e.get("type")) for e in wire]
    assert kinds.index("panel") < kinds.index("done")


def test_a_panel_turned_down_later_is_not_installed_and_stays_turned_down(env):  # noqa: F811
    sess = env.cr.create_session("_default")
    _turn(env, ASK, sess)
    before = _panels(env)
    (next(iter((env.home / "tenants" / "_default" / "global" / "console_panels").glob("*/index.html")))).write_text("OLD")
    for text in ("Kein Panel mehr, nur eine Zusammenfassung bitte", "weiter"):
        wire, _ = _turn(env, text, sess)
        assert "was NOT installed" in _text(wire), (text, _text(wire))
    assert _panels(env) == before
    assert next(iter((env.home / "tenants" / "_default" / "global" / "console_panels").glob("*/index.html"))).read_text() == "OLD"


def test_another_chat_does_not_inherit_the_request(env):  # noqa: F811
    _turn(env, ASK)
    wire, _ = _turn(env, "weiter")
    assert "was NOT installed" in _text(wire)


def test_a_refused_message_is_no_request(env):  # noqa: F811
    sess = env.cr.create_session("_default")
    env.cr._append_turn(sess, "user", [{"kind": "text", "text": ASK}])
    env.cr._append_turn(sess, "assistant", [{"kind": "text", "text": "refused"}], gate_refused="house_rules")
    assert env.cr.panel_wanted(sess, "weiter") is False
    env.cr._append_turn(sess, "user", [{"kind": "text", "text": ASK}])                 # positive control
    env.cr._append_turn(sess, "assistant", [{"kind": "text", "text": "ok"}])
    assert env.cr.panel_wanted(sess, "weiter") is True


@pytest.mark.parametrize("template, text, want", [
    ("plugin-and-panel@1", "weiter", True),                       # the project is the request
    ("plugin-and-panel@1", "Kein Panel, nur den Text", False),
    ("software@1", "aktiviere das plugin und starte die panels", True),   # the operator's screenshot, 2026-12-10
    ("software@1", "weiter", False),
    ("", "start the panels", True),
])
def test_a_chat_attached_to_a_project(env, template, text, want):  # noqa: F811
    sess = env.cr.create_session("_default")
    _attach(env, sess, template)
    wire, _ = _turn(env, text, sess)
    assert ("was NOT installed" not in _text(wire)) is want, _text(wire)
    assert bool(_sidebar(env)) is want


def test_the_template_comes_from_the_registry_not_from_the_editable_project_file(env):  # noqa: F811
    sess = env.cr.create_session("_default")
    root = _attach(env, sess, "software@1")
    f = root / "project.yaml"
    f.write_text(f.read_text().replace("software@1", "plugin-and-panel@1"), encoding="utf-8")
    assert env.cr.panel_wanted(sess, "weiter") is False


def test_an_unreadable_history_fails_closed(env):  # noqa: F811
    sess = env.cr.create_session("_default")
    with patch.object(env.cr, "read_turns", side_effect=OSError("x")):
        assert env.cr.panel_wanted(sess, "weiter") is False


@pytest.mark.parametrize("prompt, want", [
    ("Bau ohne Rückfragen ein Panel für die Läufe", True),
    ("Erstelle mir ohne weitere Nachfragen ein Dashboard", True),
    ("Build me a panel without asking me", True),
    ("Don't ask me, create a dashboard of my costs", True),
    ("Build it without a dashboard", False),
    ("kein Panel bitte", False),
])
def test_do_not_ask_me_is_no_refusal(env, prompt, want):  # noqa: F811
    assert env.cr.panel_requested(prompt) is want


@pytest.mark.parametrize("text, declined", [
    ("kein Panel bitte", True), ("no more dashboards", True), ("Don't build the panel yet", True),
    ("bau das Panel nicht", True), ("ohne Dashboard bitte", True), ("stop building panels", True),
    ("weiter, ohne Rückfragen das Panel", False), ("the panel does not load", False),
    ("das Panel zeigt keine Daten", False), ("mach das Panel blau, nicht rot", False),
    ("no, the panel should be blue", False), ("warum ist das Panel nicht da?", False),
])
def test_decline(env, text, declined):  # noqa: F811
    assert bool(env.cr._PANEL_DECLINE_RE.search(env.cr._panel_own_text(text))) is declined


def test_the_prompt_teaches_the_bridge_that_works_and_asks_for_nothing(env):  # noqa: F811
    import re
    p = env.cr._WEB_CHAT_SYSTEM_PROMPT
    assert "corvin:panel:fetch" in p and "corvin-panel-data" in p     # positive control
    assert "credentials" not in p and "Your panels" not in p          # fetch() from an opaque origin never worked
    assert "do NOT ask the operator to confirm" in p
    ts = (Path(env.cr.__file__).parent / "web-next" / "src" / "panels" / "protocol.ts").read_text(encoding="utf-8")
    block = ts[ts.index("PANEL_READABLE_PATHS: readonly"):]
    allowed = set(re.findall(r'"(/[a-z0-9/-]+)"', block[:block.index("];")]))
    listed = p[p.index("Readable paths"):p.index("Any other data")]
    assert allowed and set(re.findall(r"(?<![a-z\]}])(/[a-z0-9-]+(?:/[a-z0-9-]+)*)", listed)) == allowed


def test_an_attached_project_block_keeps_panels_in_the_chat_folder(env):  # noqa: F811
    sess = env.cr.create_session("_default")
    _attach(env, sess, "software@1")
    block = env.cr._attached_project_block(sess)
    assert "corvin-panel*.html" in block and "own working directory" in block

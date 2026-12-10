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

from test_review_round2_console_e2e import _PASTED_DOC, _panels, _rec, _text, _turn, env  # noqa: F401 - env is a fixture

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


@pytest.mark.parametrize("complaint", [
    "ich sehe kein Panel in der Seitenleiste", "mach das Panel nicht so breit", "Don't make the panel so wide",
    "Das Panel hat noch keine Widgets, ergänze sie", "No panel showed up", "kein neues Panel, ändere das bestehende",
    "Don't change the panel title, only the colours"])
def test_a_complaint_about_the_panel_never_throws_it_away(env, complaint):  # noqa: F811
    """Review round 1 (2026-12-10): a "turned down" rule read all of these as a refusal, for good."""
    sess = env.cr.create_session("_default")
    env.cr._append_turn(sess, "user", [{"kind": "text", "text": ASK}])
    env.cr._append_turn(sess, "assistant", [{"kind": "text", "text": "ok"}])
    for text in (complaint, "bitte nochmal"):
        wire, _ = _turn(env, text, sess)
        assert "already in the sidebar" in _text(wire), (text, _text(wire))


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


@pytest.mark.parametrize("prompt", [
    "Bau ohne Rückfragen ein Panel für die Läufe", "Don't ask for confirmation, build me a panel",
    "Frag nicht nach, bau einfach ein Panel", "Nicht nachfragen, bau mir ein Panel", "No questions, build me a panel",
    "Stell keine Fragen, bau ein Panel", "Bau ohne mich zu fragen ein Panel", "Build me a panel without asking me"])
def test_do_not_ask_me_is_no_refusal(env, prompt):  # noqa: F811
    assert env.cr.panel_named(prompt) is True


@pytest.mark.parametrize("prompt, want", [
    ("build me two panels", True), ("Baue mir drei Panels für Kosten, Sitzungen und Läufe", True),
    ("Bau mir Panels für Kosten und Läufe", True), ("create a plugin with a panel that shows my costs", True),
    ("Erstelle ein Plugin mit Panel", True), ("Erstelle mir ein Plugin und Panel für meine Läufe", True),
    ("Erzeuge mir bitte ein kleines Plugin mit einem eigenen Panel", True),
    ("build several dashboards for the team", True), ("Kannst du mir zwei Panels bauen?", True),
    # measured as thrown away before the rule was "named": no create verb, or one no list had
    ("Zeig mir meine Kosten als Panel", True), ("Füge der Seitenleiste ein Panel hinzu", True),
    ("Setz mir ein Panel auf", True), ("panel für kosten bitte", True), ("Show my costs in a panel", True),
    ("Put my costs on a dashboard", True), ("Integriere ein Panel in die Konsole", True),
    ("Füge eine Seite in der Konsole hinzu mit meinen Erinnerungen", True),
    ("Erstelle ein Kostenpanel", True), ("Bau mir ein Kosten-Dashboard", True),
    ("Erstelle ein Plugin, das ein Panel hat", True),
    ("x " * 10 + "```" + "a" * 2600 + "```\n" + "note " * 500 + "\nBuild me a panel that shows them.", True),
    ("no more dashboards", False), ("Bau das ohne ein Panel", False),
    # the operator never brought a panel up
    ("Summarise this PDF for me", False), ("Summarise the solar panel report", False), ("weiter", False),
    ("kein Panel bitte, nur eine Zusammenfassung", False), ("Build it without a dashboard", False),
    (_PASTED_DOC, False), ("Summarise this:\n```\nbuild me a dashboard in the console\n```", False),
    ('What does "build me a dashboard" do?', False), ("> create a panel\nwhat does this mean?", False),
])
def test_naming_a_panel_is_enough(env, prompt, want):  # noqa: F811
    assert env.cr.panel_named(prompt) is want


def test_a_wall_of_text_is_scanned_fast(env):  # noqa: F811
    import time
    t = time.monotonic()
    env.cr.panel_requested("mach panel x " * 8000)
    assert time.monotonic() - t < 1.0      # 8 s for a third of it before the cap


def test_a_mid_turn_note_counts_only_when_it_passed_the_gates(env):  # noqa: F811
    for gated in (False, True):
        sess = env.cr.create_session("_default")
        env.cr._append_turn(sess, "user", [{"kind": "text", "text": "hello"}])
        env.cr._append_turn(sess, "user", [{"kind": "text", "text": ASK}], btw=True,
                            btw_status="injected" if gated else "refused", btw_gated=gated)
        env.cr._append_turn(sess, "assistant", [{"kind": "text", "text": "ok"}])
        assert env.cr.panel_wanted(sess, "weiter") is gated


def _install(env, html: str) -> None:
    wd = env.tmp / "wd"
    wd.mkdir(exist_ok=True)
    (wd / "corvin-panel.html").write_text(html, encoding="utf-8")
    assert env.cr._install_generated_panels("_default", wd)


def test_a_renamed_panel_replaces_the_old_entry(env):  # noqa: F811
    new = '<meta name="corvin-panel-replaces" content="{}"><title>Runs &amp; costs, blue</title>'
    _install(env, "<title>Runs &amp; costs</title>")
    _install(env, "<title>Blue</title>")                                        # no declaration: a second entry
    assert sorted(_sidebar(env)) == ["Blue", "Runs &amp; costs"]
    _install(env, new.format("Runs &amp; costs"))
    assert sorted(_sidebar(env)) == ["Blue", "Runs &amp; costs, blue"]
    _install(env, "<title>Third</title>" + new.format("No such panel").split("<title>")[0])
    assert len(_sidebar(env)) == 3                                              # an unknown old title: a new entry


def test_a_renamed_panel_stays_one_entry_and_a_new_one_never_overwrites_it(env):  # noqa: F811
    _install(env, "<title>Costs</title>v1")
    _install(env, '<meta name="corvin-panel-replaces" content="Costs"><title>Spending</title>v2')
    _install(env, "<title>Spending</title>v3")                       # "make it blue": the same title, no declaration
    assert _sidebar(env) == ["Spending"]
    _install(env, "<title>Costs</title>new")
    assert sorted(_sidebar(env)) == ["Costs", "Spending"]
    store = env.home / "tenants" / "_default" / "global" / "console_panels"
    assert sorted(p.read_text()[-3:] for p in store.glob("*/index.html")) == [">v3", "new"]
    _install(env, "<title>" + "Long " * 12 + "</title>")
    _install(env, "<title>" + "Long " * 11 + "other</title>")          # same 48-character slug, other title
    assert len(_sidebar(env)) == 4


def test_a_chat_panel_never_takes_over_a_panel_installed_by_the_operator(env):  # noqa: F811
    from corvin_console.routes.panels import store_panel
    store_panel("_default", "mine", "Mine", "<p>ORIGINAL</p>", created_by="operator")
    _install(env, '<meta name="corvin-panel-replaces" content="Mine"><title>Other</title>')
    assert sorted(_sidebar(env)) == ["Mine", "Other"]


def test_the_worker_is_told_which_console_it_belongs_to(env, monkeypatch):  # noqa: F811
    """Without CORVIN_URL the plugin script builds in whatever Corvin listens on :8765 (measured 2026-12-10)."""
    monkeypatch.delenv("CORVIN_URL", raising=False)
    monkeypatch.setenv("CORVIN_CONSOLE_PORT", "8799")
    launcher = Path(env.cr._claude_binary())
    out = env.tmp / "url.txt"
    launcher.write_text(launcher.read_text().replace("#!/bin/sh\n", f'#!/bin/sh\necho "$CORVIN_URL" >> {out}\n', 1))
    _turn(env, "hello")
    monkeypatch.setenv("CORVIN_URL", "http://127.0.0.1:9000")      # an operator's own value stays
    _turn(env, "hello again")
    assert out.read_text().split() == ["http://127.0.0.1:8799", "http://127.0.0.1:9000"]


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
    assert "made to build a Console panel" not in block


def test_a_panel_project_tells_the_worker_that_the_project_is_the_request(env):  # noqa: F811
    sess = env.cr.create_session("_default")
    _attach(env, sess, "plugin-and-panel@1")
    assert "made to build a Console panel" in env.cr._attached_project_block(sess)

"""A panel built over several chat turns lands in the sidebar without the user having to say "panel" again (2026-12-10).

Through the REAL chat WebSocket turn and, for what the sidebar lists, the REAL ``GET /v1/console/panels`` route. The
harness (sandbox, fake ``claude`` CLI, a ``corvin-panel.html`` in the session workdir) is the one of
``test_review_round2_console_e2e.py``. Measured before the change: "weiter" after "Build me a panel ..." discarded the
finished panel and told the user to ask for it again.
"""
from __future__ import annotations

import json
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


def test_yes_please_to_the_assistants_own_offer_installs_the_panel(env):  # noqa: F811
    """Review round 4, with the real model: a wish -> "Soll ich dir so ein Panel anlegen?" -> "Ja, bitte" -> discarded."""
    sess = env.cr.create_session("_default")
    env.cr._append_turn(sess, "user", [{"kind": "text", "text": "Ich hätte gern im Blick, was ich pro Tag ausgebe"}])
    env.cr._append_turn(sess, "assistant", [{"kind": "text", "text": "Das geht. Soll ich dir so ein Panel anlegen?"}])
    wire, _ = _turn(env, "Ja, bitte", sess)
    assert "already in the sidebar" in _text(wire), _text(wire)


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


FILES = "[Files in the session workdir — read them with the Read or Bash tool]\n- attachments/{} (1.2 KB, text/csv)\n\n"


@pytest.mark.parametrize("prompt, want", [
    ("build me two panels", True), ("Baue mir drei Panels für Kosten, Sitzungen und Läufe", True),
    ("create a plugin with a panel that shows my costs", True), ("Erstelle ein Plugin, das ein Panel hat", True),
    ("Zeig mir meine Kosten als Panel", True), ("Füge der Seitenleiste ein Panel hinzu", True),
    ("Setz mir ein Panel auf", True), ("Show my costs in a panel", True), ("Integriere ein Panel in die Konsole", True),
    # a negation, a complaint or "do not ask" next to the word
    ("No questions, build me a panel", True), ("Bau ohne Rückfragen ein Panel für die Läufe", True),
    ("Ich habe noch kein Dashboard für meine Kosten. Kannst du mir eins bauen?", True),
    ("There is no panel for my sessions yet. Please make one.", True),
    # compounds, spelling, quoted names
    ("Erstelle ein Kostenpanel", True), ("Bau mir eine Dashboardseite", True), ("Bau mir ein Dashbord", True),
    ("build me a pannel", True), ('Bau mir bitte ein "Kosten-Dashboard"', True),
    # general words with a place in the Console
    ("Bau mir eine Übersicht meiner Kosten in der Seitenleiste", True),
    ("Show me a view of my sessions in the sidebar", True), ("Zeig mir eine Ansicht meiner Kosten in der Konsole", True),
    ("Create an overview of my costs for the console", True), ("Put my costs in the sidebar", True),
    ("Erstelle mir eine Übersichtsseite für meine Kosten in CorvinOS", True), ("Zeig meine Kosten in der Seitenleiste", True),
    ("Erstelle mir eine Übersichtsseite für meine Kosten", True), ("Mach mir eine Kachel in der Konsole", True),
    ("Bau mir einen Kosten-Tracker in der Seitenleiste", True), ("Bau in der Konsole eine Statusanzeige", True),
    # long or structured messages, attachments
    ("Hi,\nI use Corvin every day.\nI lose track of my costs.\nPlease build me a dashboard for them.\n- bars per day\n"
     "- total at the top\n- dark colours", True),
    (FILES.format("kosten.csv") + "Bau mir ein Panel aus diesen Zahlen.\nBalken pro Monat.\nOben die Summe.\nDunkel.", True),
    ("```" + "a" * 2600 + "```\n" + "note " * 500 + "\nBuild me a panel that shows them.", True),
    ("so " * 900 + "bau mir daraus ein Panel " + "und so " * 900, True),
    # the operator never brought a panel up
    (FILES.format("dashboard.pdf") + "Fasse das zusammen", False), (FILES.format("panel.html").strip(), False),
    ("Summarise this PDF for me", False), ("Summarise the solar panel report", False), ("weiter", False),
    ("Fasse Seite 3 zusammen", False), ("Give me an overview of the project", False), (_PASTED_DOC, False),
    ("Summarise this:\n```\nbuild me a dashboard in the console\n```", False),
    ("> create a panel\nwhat does this mean?", False),
])
def test_naming_a_panel_is_enough(env, prompt, want):  # noqa: F811
    assert env.cr.panel_named(prompt) is want


def test_the_attachment_header_is_the_one_the_chat_page_writes():
    """_ATTACHED_FILES_RE strips a block another file writes; the two texts must stay the same."""
    from corvin_console import chat_runtime as cr
    ts = (Path(cr.__file__).parent / "web-next" / "src" / "pages" / "chat.tsx").read_text(encoding="utf-8")
    header = ts.split('const header = [\n')[1].split('"')[1]
    assert cr._ATTACHED_FILES_RE.sub("", header + "\n- a/dashboard.pdf (1.0 KB, x/y)\n\nHello") == "Hello"


def test_a_wall_of_text_is_scanned_fast(env):  # noqa: F811
    import time
    t = time.monotonic()
    env.cr.panel_named("mach pane x " * 80000 + "pv " * 50000 + "a" * 200000)
    assert time.monotonic() - t < 2.0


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
    assert sorted(_sidebar(env)) == ["Blue", "Runs & costs"]
    _install(env, new.format("Runs &amp; costs"))
    assert sorted(_sidebar(env)) == ["Blue", "Runs & costs, blue"]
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


def test_a_leftover_rename_tag_never_overwrites_the_new_owner_of_the_old_title(env):  # noqa: F811
    tag = '<meta name="corvin-panel-replaces" content="Costs">'
    _install(env, "<title>Costs</title>")
    _install(env, tag + "<title>Spending</title>")
    _install(env, "<title>Costs</title>new")
    _install(env, tag + "<title>Spending</title>edited")               # the tag is still in the file
    assert sorted(_sidebar(env)) == ["Costs", "Spending"]
    # rename and new panel of the old title in ONE turn, whatever the file order
    for p in (env.home / "tenants" / "_default" / "global" / "console_panels").glob("*/*"):
        p.unlink()
    _install(env, "<title>Costs</title>")
    (env.tmp / "wd" / "corvin-panel-2.html").write_text("<title>Costs</title>new", encoding="utf-8")
    _install(env, tag + "<title>Spending</title>")
    assert sorted(_sidebar(env)) == ["Costs", "Spending"]


@pytest.mark.parametrize("old", ["Runs &amp; costs &amp; sessions of the whole engineering department per calendar week and month",
                                 "Costs > 5 USD", "Meine „Läufe“ &lt;neu&gt;"])
def test_a_title_with_special_characters_can_be_renamed(env, old):  # noqa: F811
    _install(env, f"<title>{old}</title>")
    _install(env, f'<meta name="corvin-panel-replaces" content="{old}"><title>Short</title>')
    assert _sidebar(env) == ["Short"]


def test_the_newest_panels_are_listed_and_a_deleted_one_is_not(env):  # noqa: F811
    from corvin_console.routes import panels
    sess = env.cr.create_session("_default")
    env.cr._append_turn(sess, "user", [{"kind": "text", "text": ASK}])
    for i in range(25):
        panels.store_panel("_default", f"p{i:02d}", f"Panel {i}", "x", created_by="ai-chat")
    titles = panels.chat_panel_titles("_default")
    assert len(titles) == 20 and titles[0] == "Panel 24" and "Panel 0" not in titles
    for p in (env.home / "tenants" / "_default" / "global" / "console_panels").glob("*/*"):
        p.unlink()
    facts = env.cr._turn_facts(sess, "ist das Panel noch da?", resume=True)
    assert "replaces every earlier list): []" in facts            # "Ja, sichtbar" after a deletion, with the real model


def test_a_title_the_data_flow_gate_refuses_is_not_sent(env, monkeypatch):  # noqa: F811
    from corvin_console.routes import panels
    sess = env.cr.create_session("_default")
    for t in ("Open", "Secret plan"):
        panels.store_panel("_default", panels.slugify(t), t, "x", created_by="ai-chat")
    monkeypatch.setattr(env.cr, "project_rules_allowed", lambda _tid, text: "Secret" not in text)
    facts = env.cr._turn_facts(sess, ASK, resume=False)
    assert '["Open"]' in facts and "Secret" not in facts


def test_a_long_or_wrapped_title_is_found_again(env):  # noqa: F811
    long = "Kosten " * 15
    _install(env, f"<title>{long}</title>")
    _install(env, f'<meta name="corvin-panel-replaces" content="{long}"><title>Kurz</title>')
    _install(env, "<title>Zwei\n  Zeilen</title>")
    _install(env, "<title>Zwei Zeilen</title>")
    assert len(_sidebar(env)) == 2


def test_a_chat_panel_never_takes_over_a_panel_installed_by_the_operator(env):  # noqa: F811
    from corvin_console.routes.panels import store_panel
    store_panel("_default", "mine", "Mine", "<p>ORIGINAL</p>", created_by="operator")
    _install(env, '<meta name="corvin-panel-replaces" content="Mine"><title>Other</title>')
    _install(env, "<title>Mine</title>from the chat")
    assert sorted(_sidebar(env)) == ["Mine", "Mine", "Other"]
    store = env.home / "tenants" / "_default" / "global" / "console_panels"
    assert (store / "mine" / "index.html").read_text() == "<p>ORIGINAL</p>"


def test_the_worker_is_told_which_console_it_belongs_to(env, monkeypatch):  # noqa: F811
    """Without CORVIN_URL the plugin script builds in whatever Corvin listens on :8765 (measured 2026-12-10)."""
    monkeypatch.delenv("CORVIN_URL", raising=False)
    monkeypatch.setenv("CORVIN_CONSOLE_PORT", "8799")
    launcher = Path(env.cr._claude_binary())
    out = env.tmp / "url.txt"
    launcher.write_text(launcher.read_text().replace("#!/bin/sh\n", f'#!/bin/sh\necho "$CORVIN_URL" >> {out}\n', 1))
    _turn(env, "hello")
    monkeypatch.setenv("CORVIN_URL", "http://127.0.0.1:9000")      # inherited from another console's worker: own address wins
    _turn(env, "hello again")
    monkeypatch.delenv("CORVIN_CONSOLE_PORT")                       # this console does not know its port: the operator's value
    monkeypatch.delenv("CORVIN_CONSOLE_BASE_URL", raising=False)
    _turn(env, "hello again")
    assert out.read_text().split() == ["http://127.0.0.1:8799", "http://127.0.0.1:8799", "http://127.0.0.1:9000"]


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


@pytest.mark.parametrize("template, project", [("plugin-and-panel@1", True), ("software@1", False)])
def test_a_panel_project_replaces_the_only_on_request_rule(env, template, project):  # noqa: F811
    """Told both rules, the real model followed the stricter one: "which I'd only build on an explicit request"."""
    sess = env.cr.create_session("_default")
    _attach(env, sess, template)
    prompt = env.cr._turn_system_prompt(sess, "hi")
    assert (env.cr._PANEL_IN_PANEL_PROJECT in prompt) is project
    assert (env.cr._PANEL_ON_REQUEST in prompt) is not project


def test_console_facts_travel_in_the_message_not_in_the_system_prompt(env):  # noqa: F811
    """`claude --continue` ignores a changed system prompt (measured 2026-12-10), so what changes between turns - an
    installed panel, a project attached later - must reach the CLI on stdin. Read from what the CLI received."""
    from corvin_console.routes.panels import store_panel
    launcher = Path(env.cr._claude_binary())
    got = env.tmp / "stdin.jsonl"
    launcher.write_text(launcher.read_text().replace('exec ', f'tee -a {got} | ', 1))
    sess = env.cr.create_session("_default")
    store_panel("_default", "theirs", "Theirs", "<p>x</p>", created_by="operator")
    _turn(env, ASK, sess)
    _attach(env, sess, "plugin-and-panel@1")                     # attached in the middle of the chat
    _turn(env, "weiter", sess)
    first, second = (json.loads(x)["message"]["content"] for x in got.read_text().splitlines() if '"user"' in x)
    assert "Console facts" not in first                          # nothing to say yet
    assert '["Round Two Panel"]' in second and "Theirs" not in second
    assert "Attached project" in second and env.cr._PANEL_IN_PANEL_PROJECT.strip() in second
    assert second.endswith("[End of facts]\n\nweiter")           # the ledger finds a turn by its message's last lines
    _turn(env, "hello")                                          # another chat, not about panels: no word of them
    last = [json.loads(x)["message"]["content"] for x in got.read_text().splitlines() if '"user"' in x][-1]
    assert "Console facts" not in last and last.endswith("hello")
    stored = [p["text"] for t in env.cr.read_turns("_default", sess.sid) if t["role"] == "user" for p in t["parts"]]
    assert stored == [ASK, "weiter"]                             # the facts are never recorded as the user's words


def test_a_panel_built_on_the_sensitive_data_route_is_installed_too(env, monkeypatch):  # noqa: F811
    """Review round 5: a rerouted turn (ADR-2268) runs in `<workdir>/.route-<provider>/`; its panel file was never found."""
    import engine_models
    import spawn_gates
    route = spawn_gates.L34Route(None, "claude_code", provider="prov", model_id="m", rerouted=True)
    monkeypatch.setattr(env.cr._spawn_gates, "resolve_console_spawn", lambda *_a, **_k: route)
    monkeypatch.setattr(engine_models, "resolve_provider_env_strict", lambda *_a, base_env, **_k: (dict(base_env), "host"))
    monkeypatch.setattr(spawn_gates, "_provider_current_host", lambda *_a: "host")
    launcher = Path(env.cr._claude_binary())
    launcher.write_text(launcher.read_text().replace(
        "#!/bin/sh\n", "#!/bin/sh\necho '<title>Routed</title>' > corvin-panel.html\n", 1))
    wire, sess = _turn(env, ASK)
    assert [p.name for p in Path(sess.workdir).glob(".route-*/.cli_session")], "positive control: the turn was rerouted"
    assert sorted(_sidebar(env)) == ["Round Two Panel", "Routed"], _text(wire)
    assert not list(Path(sess.workdir).glob(".route-*/corvin-panel*.html"))

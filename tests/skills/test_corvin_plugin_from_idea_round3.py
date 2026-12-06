"""Review round 3 (2026-12-06) of the ``corvin-plugin-from-idea`` skill, skill side: one test per finding, red on
``integrate/review-round2`` (c41050d41), green on ``fix/review-round3-skill``.

R3-B3  a project id longer than the console's 28 characters: cut at a word end in the preview, never a 422 after "yes"
R3-B2  a second ready-build: the example sentence's ``repeated`` answer is "already tried", not a missing entry
R3-B5  the marked examples are sent without a time zone (the host keeps them floating; the sentence keeps its zone)
R3-B8  a fitting helper is used also when its input must be gathered first - only for a user who HAS helpers
R3-5   ``plugin.config_changed`` is described as counts and a changed flag - no names, no digest

Boundaries: the script as a SUBPROCESS for the preview; the console's REAL project route for the 28-character limit;
the REAL Daily Start routes (sandbox console) for ready-build, with the script's own ``Console`` speaking to them.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from tests.skills.test_corvin_plugin_from_idea_review_fixes import (  # noqa: E402
    GOOD, _bp, _mod, _run, sb,  # noqa: F401 - sb is a fixture
)

LONG_TITLE = "Legacy Module Refactoring Plan"


# ============================================================================================ R3-B3 project id
def test_a_long_title_gets_a_project_id_the_console_accepts(sb, capsys):
    """The preview against the sandbox console (the script's own Console over the real routes)."""
    mod = _bp(sb)
    path = sb.home.parent / "spec.json"
    path.write_text(json.dumps({**GOOD, "title": LONG_TITLE}), encoding="utf-8")
    rc = mod.main(["preview", str(path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    line = next(ln for ln in out.splitlines() if "project:" in ln)
    prj = line.split("project:", 1)[1].split("|", 1)[0].strip()
    assert prj == "legacy-module-refactoring", line
    assert len(prj) <= 28


def test_the_check_tolerates_a_host_without_floating(monkeypatch, capsys):
    """An older host reports no ``floating``: the task-board line is then the plain kb.ok == entries check."""
    mod = _mod()
    monkeypatch.setattr(mod, "_ensure_project", lambda c, pid, title: None)
    for state, want in (({"kb_target": "project:daily-start", "kb": {"ok": 2}, "entries": [{}, {}]}, "OK"),
                        ({"kb_target": "project:daily-start", "kb": {"ok": 1}, "entries": [{}, {}]}, "MISSING"),
                        ({"kb_target": "project:daily-start", "kb": {"ok": 1, "pending": 1}, "floating": 1,
                          "entries": [{}, {"floating": True}]}, "OK")):
        class Stub:
            base = "http://stub"

            def call(self, method, path, body=None, timeout=60, _st=state):
                if path.endswith("/examples"):
                    return 201, {"created": 2, "state": {}}
                if path.endswith("/welcome-video"):
                    return 201, {"sid": "s"}
                if path.endswith("/command"):
                    return 201, {"reply": "ok", "entries": [{"id": "e1", "title": "T"}]}
                if path.endswith("/sync"):
                    return 200, {"state": _st}
                return 200, {}
        mod.cmd_ready_build(Stub(), "daily-start", "en")
        line = next(ln for ln in capsys.readouterr().out.splitlines() if "task board:" in ln)
        assert line.startswith(want), (state, line)


@pytest.mark.parametrize("pid, want", [
    ("legacy_module_refactoring_plan", "legacy-module-refactoring"),
    ("week_card", "week-card"),
    ("a" * 40, "a" * 28),
    ("abc_" + "d" * 35, "abc"),
    ("x" * 28, "x" * 28),
])
def test_project_id_for(pid, want):
    got = _mod().project_id_for(pid)
    assert got == want and 3 <= len(got) <= 28, got


def test_an_explicit_project_id_over_28_characters_is_refused_in_the_preview(tmp_path):
    code, out = _run(tmp_path, "preview", "spec.json", spec={**GOOD, "project_id": "p" + "x" * 28})
    assert code == 2 and "3 to 28 characters" in out, out
    code, out = _run(tmp_path, "preview", "spec.json", spec={**GOOD, "project_id": "p" + "x" * 27})
    assert code != 2, out  # positive control: 28 characters pass


def test_the_console_route_takes_the_derived_id_and_refuses_the_old_one(sb):
    """The real ``POST /projects/plan``: the old derivation (30 characters) is a 422 - the failure after the "yes" -
    the new one passes validation (whatever the sandbox's template stack answers next)."""
    mod = _mod()
    old = "legacy-module-refactoring-plan"
    new = mod.project_id_for("legacy_module_refactoring_plan")
    body = {"template": "plugin-and-panel", "title": LONG_TITLE}
    r_old = sb.client.post("/v1/console/projects/plan", json={**body, "project_id": old}, headers=sb.csrf_headers)
    r_new = sb.client.post("/v1/console/projects/plan", json={**body, "project_id": new}, headers=sb.csrf_headers)
    assert r_old.status_code == 422, r_old.text
    assert r_new.status_code != 422, r_new.text


# ============================================================================================ R3-B2 / R3-B5 ready-build
_INDEX_ID = "plugin:buildin-knowledge_management-daily_start"


def _ready_build_twice(capsys):
    sys.path.insert(0, str(REPO / "core" / "console" / "tests"))
    sys.path.insert(0, str(REPO / "core" / "console"))
    from test_admin_route import _sandbox  # noqa: PLC0415
    from corvin_console.routes import marketplace_resolve  # noqa: PLC0415
    try:
        marketplace_resolve.resolve_builtin_dir(_INDEX_ID)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Daily Start plugin source not reachable (buildin tier): {exc}")
    mod = _mod()
    calls: list[tuple[str, str, object]] = []
    outs: list[tuple[int, str]] = []
    syncs: list[dict] = []
    with _sandbox(Path(tempfile.mkdtemp(prefix="r3-ready-build-"))) as (client, csrf, _home, _):
        from corvin_console.routes import marketplace_install as mi, marketplace_resolve as mr  # noqa: PLC0415
        plugin_dir, manifest = mr.load_manifest(_INDEX_ID)
        mi._lifecycle("_default").install(mr.record_from_manifest(manifest, plugin_dir=plugin_dir),
                                          installed_by="test:r3")
        assert client.post("/v1/console/plugins/daily_start/enable", json={},
                           headers={"X-CSRF-Token": csrf}).status_code in (200, 204)

        class TestConsole(mod.Console):
            """The real Daily Start routes; the project step and the video are not under test (no template stack
            and no CorvinTV in this sandbox) - they answer as on a healthy install."""
            def __init__(self) -> None:  # noqa: D401
                self.base, self.csrf = "http://testserver", csrf

            def call(self, method, path, body=None, timeout=60):
                calls.append((method, path, body))
                if path.startswith("/projects"):
                    return 200, {"project_id": path.rsplit("/", 1)[-1]}
                if path.endswith("/welcome-video"):
                    return 201, {"sid": "video-sid", "repeated": False}
                r = client.request(method, "/v1/console" + path, json=body, headers={"x-csrf-token": self.csrf})
                try:
                    data = r.json()
                except ValueError:
                    return r.status_code, r.text
                if path.endswith("/sync") and isinstance(data, dict):
                    syncs.append(data.get("state") or {})
                return r.status_code, data

        for _ in range(2):
            rc = mod.cmd_ready_build(TestConsole(), "daily-start", "en")
            outs.append((rc, capsys.readouterr().out))
    return calls, outs, syncs


def test_a_second_ready_build_does_not_report_the_removed_tryout_as_missing(capsys):
    calls, outs, _syncs = _ready_build_twice(capsys)
    first, second = outs[0][1], outs[1][1]
    assert "OK      panel: the entry from the example sentence is there" in first, first
    assert "Try-out removed again: 1 of 1" in first, first
    assert "(already there)" in second, second  # the host answered `repeated`
    assert "MISSING panel: the entry from the example sentence" not in second, second
    assert "OK      panel: the example sentence was already tried in an earlier build" in second, second


def test_nothing_carries_the_hosts_zone_and_floating_examples_are_not_missing(capsys, monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    calls, outs, syncs = _ready_build_twice(capsys)
    examples = [b for m, p, b in calls if m == "POST" and p.endswith("/examples")]
    sentences = [b for m, p, b in calls if m == "POST" and p.endswith("/command")]
    assert examples and all(b is None for b in examples), examples
    assert sentences and all(isinstance(b, dict) and "tz" not in b for b in sentences), sentences
    for (rc, out), st in zip(outs, syncs):
        line = next(ln for ln in out.splitlines() if "task board:" in ln)
        # Daily Start 1.2.2 keeps the example reminder floating (out of the KB) until the browser sends its zone:
        # counted as expected and said - the line is OK exactly when every other entry is in the KB
        if st.get("floating"):
            assert ("1 example waits for the panel's time zone and is written to the task board when the panel is "
                    "first opened") in line, line
        ok_kb = (st.get("kb") or {}).get("ok", 0) + int(st.get("floating") or 0) == len(st.get("entries") or [])
        assert line.startswith("OK") is (st.get("kb_target") is not None and ok_kb), (line, st.get("kb"))


# ============================================================================================ R3-B8 helper input
def test_the_helper_rule_names_gathered_input_only_for_users_with_helpers(sb, monkeypatch):
    lib = REPO / "corvin_operator" / "cowork" / "lib"
    monkeypatch.syspath_prepend(str(lib))
    for m in ("capability_map", "capability_registry"):
        sys.modules.pop(m, None)
    import capability_map  # noqa: PLC0415
    assert "staged diff" not in capability_map.render_capability_map(tenant_id=sb.tenant_id, owner_turn=True), \
        "no new trigger for a user without helpers"
    monkeypatch.setattr(capability_map, "own_helpers",
                        lambda tenant_id: [("Commit & PR Helper", "Draft commit messages and PR descriptions.")])
    text = capability_map.render_capability_map(tenant_id=sb.tenant_id, owner_turn=True)
    assert "Commit & PR Helper" in text, text  # positive control: the helper is listed
    assert "staged diff" in text and "do not do that helper's job yourself" in text, text
    skill = (REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "SKILL.md").read_text(encoding="utf-8")
    assert "a commit message for my staged changes" in skill
    assert "fitting helper's job yourself" in skill and "staged diff" in skill


# ============================================================================================ R3-5 wording
def test_config_changed_is_described_as_it_is_recorded():
    sys.path.insert(0, str(REPO / "corvin_operator" / "bridges" / "shared"))
    import erasure_handlers  # noqa: PLC0415
    text = erasure_handlers.UNATTRIBUTABLE_DIRS["plugins/registry.yaml"]
    assert "no digest" in text and "a digest only" not in text, text
    sec = (REPO / "corvin_operator" / "forge" / "forge" / "security_events.py").read_text(encoding="utf-8")
    line = next(ln for ln in sec.splitlines() if ln.strip().startswith('"plugin.config_changed": "INFO"'))
    assert "no digest" in line and "key digest" not in line, line
    from corvin_operator.forge.forge import security_events  # noqa: PLC0415
    assert not any("digest" in k for k in security_events._EVENT_ALLOWLIST["plugin.config_changed"])
    doc = (REPO / "docs" / "claude-ref" / "layer-plugins.md").read_text(encoding="utf-8")
    assert "carries key counts and a key digest" not in doc

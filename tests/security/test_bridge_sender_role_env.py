"""Review A18 (2026-12-06): a bridge worker learns the sender's L18 role, and the plugin script honours it.

Measured before the fix: a Discord/Telegram turn of ANY sender that may trigger a turn (owner, member, a guest in
an ``audience: all`` chat) runs with Bash on the console's host, and the corvin-plugin-from-idea script logs into
the console with local-login - the operator's session - and installs/enables plugins with consent "console". The
worker env carried no statement of who the sender is relative to the operator.

Now ``adapter._build_spawn_env`` sets ``CORVIN_SENDER_ROLE`` (``owner`` only for a whitelisted sender; ``none`` when
unknown - a stale parent value never survives), and build_plugin.py refuses a bridge turn that is not the owner's
(exit 7) before it contacts the console. The boundary of this guard is stated in docs/claude-ref/layer-plugins.md:
it binds the skill's own script, not a worker that writes its own HTTP client.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SHARED = REPO / "corvin_operator" / "bridges" / "shared"
SCRIPT = REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts" / "build_plugin.py"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))


def _env_for(monkeypatch, tmp_path, sender, whitelist, private=True):
    import adapter  # noqa: PLC0415
    import roles  # noqa: PLC0415

    settings = tmp_path / "discord-settings.json"
    settings.write_text(json.dumps({"whitelist": whitelist}), encoding="utf-8")
    monkeypatch.setattr(roles, "_channel_settings_path", lambda channel: settings)
    # review R4-9: "owner" only on process_one's _owner_private_turn verdict, carried in the profile
    return adapter._build_spawn_env(bridge="discord", chat_key="42", sender=sender,
                                    profile={adapter.OWNER_PRIVATE_KEY: private},
                                    base={"PATH": "/usr/bin", "CORVIN_SENDER_ROLE": "owner"})


def test_the_owner_is_named_owner(monkeypatch, tmp_path):
    env = _env_for(monkeypatch, tmp_path, "111", ["111"])
    assert env["CORVIN_SENDER_ROLE"] == "owner" and env["CORVIN_CHANNEL_ID"] == "discord:42"


def test_the_owner_in_a_group_or_observed_chat_is_not_the_owners_authority(monkeypatch, tmp_path):
    """Review R4-9: an observer's words reach the worker there - the script must treat it like a non-owner."""
    env = _env_for(monkeypatch, tmp_path, "111", ["111"], private=False)
    assert env["CORVIN_SENDER_ROLE"] == "owner_shared", env.get("CORVIN_SENDER_ROLE")


def test_anyone_else_is_never_owner_and_a_stale_value_does_not_survive(monkeypatch, tmp_path):
    env = _env_for(monkeypatch, tmp_path, "222", ["111"])
    assert env["CORVIN_SENDER_ROLE"] == "none", env.get("CORVIN_SENDER_ROLE")
    env = _env_for(monkeypatch, tmp_path, None, ["111"])
    assert env["CORVIN_SENDER_ROLE"] == "none"


def test_the_script_refuses_the_non_owner_worker_env(monkeypatch, tmp_path):
    """The env the adapter builds for a non-owner, handed to the real script as a subprocess: exit 7."""
    for env in (_env_for(monkeypatch, tmp_path, "222", ["111"]),
                _env_for(monkeypatch, tmp_path, "111", ["111"], private=False)):
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("CORVIN_")}, **env,
               "CORVIN_URL": "http://127.0.0.1:9", "CORVIN_PLUGIN_SOURCE": str(tmp_path / "plugins")}
        p = subprocess.run([sys.executable, str(SCRIPT), "helpers"], env=env, capture_output=True, text=True,
                           timeout=60)
        assert p.returncode == 7 and "not the owner" in p.stdout, p.stdout
    owner = _env_for(monkeypatch, tmp_path, "111", ["111"])
    env.update(CORVIN_SENDER_ROLE=owner["CORVIN_SENDER_ROLE"])
    p = subprocess.run([sys.executable, str(SCRIPT), "helpers"], env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and "HELPERS none" in p.stdout, p.stdout  # positive control

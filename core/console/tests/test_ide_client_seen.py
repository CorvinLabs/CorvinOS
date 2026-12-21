"""ADR-0212 extension: VS Code / JetBrains last-seen tracking feeding feature_snapshot.py."""
from __future__ import annotations

import time

from corvin_core.aco.ide_client_seen import record_ide_client_seen, recent_ide_clients
from corvin_core.aco.feature_snapshot import collect_feature_snapshot, _KNOWN_FEATURES


def test_unknown_kind_is_ignored(tmp_path):
    record_ide_client_seen(tmp_path, "atom")
    assert recent_ide_clients(tmp_path) == {}


def test_recorded_kind_is_recent(tmp_path):
    record_ide_client_seen(tmp_path, "vscode")
    assert recent_ide_clients(tmp_path) == {"vscode": True}
    assert recent_ide_clients(tmp_path, within_days=0) == {}


def test_two_kinds_tracked_independently(tmp_path):
    record_ide_client_seen(tmp_path, "vscode")
    record_ide_client_seen(tmp_path, "jetbrains")
    seen = recent_ide_clients(tmp_path)
    assert seen == {"vscode": True, "jetbrains": True}


def test_stale_entry_falls_out_of_window(tmp_path):
    path = tmp_path / "telemetry" / "ide_clients_seen.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"vscode": %f}' % (time.time() - 20 * 86400))
    assert recent_ide_clients(tmp_path) == {}


def test_feature_snapshot_reports_connected_ide(tmp_path):
    record_ide_client_seen(tmp_path, "vscode")
    snapshot = collect_feature_snapshot(tmp_path)
    assert snapshot is not None
    assert snapshot.get("ide_vscode_connected") is True
    assert "ide_jetbrains_connected" not in snapshot


def test_feature_snapshot_allowlist_has_both_keys():
    assert "ide_vscode_connected" in _KNOWN_FEATURES
    assert "ide_jetbrains_connected" in _KNOWN_FEATURES

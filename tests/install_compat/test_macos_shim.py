"""Run the install-path scripts under the pretend-macOS environment.

Opt-in (CORVIN_MACOS_SHIM=1): needs a real bash 3.2.57. What this proves and what
it cannot prove: docs/claude-ref/install-platforms-macos.md.
"""
from __future__ import annotations

import pytest

from .conftest import (BASH32, REPO, SH32, make_fake_curl, make_node_fixtures, needs_shim,
                       run_mac)

pytestmark = needs_shim


# --------------------------------------------------------------------------- ensure-node.sh
def _node(tmp_path, *, version="24.18.0", arch="arm64", macos="14.5", rosetta=False, tamper=False,
          space_home=False, platforms=("darwin-arm64", "darwin-x64"), extra_versions=("22.23.1",)):
    fixtures = tmp_path / "fixtures"
    make_node_fixtures(fixtures, version, platforms=platforms, tamper=tamper)
    for v in extra_versions:
        make_node_fixtures(fixtures / "x", v, platforms=platforms)
        for f in (fixtures / "x").glob("*.tar.gz"):
            f.rename(fixtures / f.name)
        # SHASUMS of both versions in one file (as nodejs.org has one per version;
        # the fake serves one name, so merge)
        merged = (fixtures / "SHASUMS256.txt").read_text() + (fixtures / "x" / "SHASUMS256.txt").read_text()
        (fixtures / "SHASUMS256.txt").write_text(merged)
    fake = make_fake_curl(tmp_path / "fakebin", fixtures)
    work = tmp_path / ("mac work" if space_home else "mac")
    corvin_home = work / "home" / "My Corvin" / ".corvin" if space_home else work / "home" / ".corvin"
    res = run_mac([str(BASH32), str(REPO / "scripts" / "ensure-node.sh")], work, arch=arch, macos=macos,
                  rosetta=rosetta, extra_path=fake, env={"CORVIN_HOME": str(corvin_home)})
    return res, corvin_home


@pytest.mark.parametrize("arch,want", [("arm64", "darwin-arm64"), ("x86_64", "darwin-x64")])
def test_ensure_node_picks_the_archive_for_the_mac(tmp_path, arch, want):
    res, home = _node(tmp_path, arch=arch)
    assert res.rc == 0, res.out
    urls = [c for c in res.calls if c.startswith("curl ") and ".tar." in c]
    assert urls == [f"curl https://nodejs.org/dist/v24.18.0/node-v24.18.0-{want}.tar.gz"], res.calls
    assert (home / "node" / "bin" / "node").is_file()
    assert "sha256sum" not in res.out  # verified with shasum -a 256: sha256sum does not exist on macOS


def test_ensure_node_rosetta_shell_gets_the_native_arm64_build(tmp_path):
    res, _ = _node(tmp_path, arch="arm64", rosetta=True)  # uname -m says x86_64, hw.optional.arm64 = 1
    assert res.rc == 0, res.out
    assert any("node-v24.18.0-darwin-arm64.tar.gz" in c for c in res.calls), res.calls


def test_ensure_node_intel_mac_is_not_mistaken_for_arm(tmp_path):
    res, _ = _node(tmp_path, arch="x86_64")
    assert any("darwin-x64" in c for c in res.calls) and not any("darwin-arm64" in c for c in res.calls)


@pytest.mark.parametrize("macos,want", [("12.7.6", "22.23.1"), ("13.4", "22.23.1"), ("13.5", "24.18.0"), ("14.5", "24.18.0")])
def test_ensure_node_uses_node22_where_node24_cannot_run(tmp_path, macos, want):
    res, _ = _node(tmp_path, macos=macos)
    assert res.rc == 0, res.out
    assert any(f"/dist/v{want}/" in c for c in res.calls if ".tar." in c), res.calls


def test_ensure_node_clears_quarantine_and_tolerates_a_spaced_home(tmp_path):
    res, home = _node(tmp_path, space_home=True)
    assert res.rc == 0, res.out
    assert " " in str(home) and (home / "node" / "bin" / "node").is_file()
    assert res.called("xattr -dr com.apple.quarantine")


def test_ensure_node_refuses_a_tampered_archive(tmp_path):
    res, home = _node(tmp_path, tamper=True)
    assert res.rc != 0 and "checksum" in res.out.lower()
    assert not (home / "node" / "bin" / "node").exists()

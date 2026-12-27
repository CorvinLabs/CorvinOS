"""A console build older than its sources is rebuilt by the installers (a kept dist/ hid new plugin pages)."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")


def _web(tmp_path: Path, *, source_age: int) -> Path:
    web = tmp_path / "web-next"
    (web / "src").mkdir(parents=True)
    (web / "dist" / "assets").mkdir(parents=True)
    (web / "package.json").write_text("{}")
    (web / "src" / "page.tsx").write_text("x")
    (web / "dist" / "assets" / "index-a.js").write_text("x")
    index = web / "dist" / "index.html"
    index.write_text('<script src="/console/assets/index-a.js"></script>')
    built = 1_700_000_000
    os.utime(index, (built, built))
    os.utime(web / "package.json", (built - 10, built - 10))
    os.utime(web / "src" / "page.tsx", (built + source_age, built + source_age))
    return web


def _check(web: Path) -> str:
    script = (
        '_ck() { echo "$1 $2"; }; NEED_SPA=0; NEED_RESTART=0; CK_SPA="$2"; '
        'eval "$(sed -n \'/^ck_spa() {/,/^}/p\' "$1")"; ck_spa; echo "NEED_SPA=$NEED_SPA"'
    )
    return subprocess.run(["sh", "-c", script, "_", str(ROOT / "scripts" / "install_check.sh"), str(web)],
                          capture_output=True, text=True, check=True).stdout


def test_sources_newer_than_the_build_ask_for_a_rebuild(tmp_path: Path) -> None:
    out = _check(_web(tmp_path, source_age=60))
    assert "FAIL spa.dist" in out and "NEED_SPA=1" in out


def test_a_current_build_is_kept(tmp_path: Path) -> None:
    out = _check(_web(tmp_path, source_age=-60))
    assert "PASS spa.dist" in out and "NEED_SPA=0" in out


def test_the_windows_installer_asks_the_same_question() -> None:
    text = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
    assert "function Test-SpaStale" in text
    assert "-and -not (Test-SpaStale -WebDir $WebNextDir)" in text

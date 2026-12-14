"""Banned GNU-only / bash-4+ constructs in the scripts macOS runs during install.

macOS has bash 3.2.57 as /bin/bash (and as /bin/sh in POSIX mode) and BSD
userland. These checks are static, instant and always on; the executing
counterpart is test_macos_shim.py. A construct that is legitimate in one place
(e.g. sha256sum behind `command -v sha256sum`) is allowed only when guarded.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = ["install.sh", "update.sh", "uninstall.sh", "corvin-uninstall", "scripts/ensure-node.sh",
           "scripts/ensure-npm.sh", "scripts/setup.sh", "scripts/install_repair.sh", "scripts/uninstall.sh"]
# run by `sh` (macOS: bash 3.2 in POSIX mode, echo -e prints "-e")
SH_SCRIPTS = {"install.sh", "update.sh", "corvin-uninstall", "scripts/uninstall.sh"}

# (name, regex). Applied to non-comment lines.
BANNED = [
    ("sed -i without a backup-suffix argument", r"\bsed\s+(-[a-zA-Z]*\s+)*-i(?![.\w'\"])(?!\s+(''|\"\"))"),
    ("sed -r (use -E)", r"\bsed\s+(-[a-zA-Z]+\s+)*-r\b"),
    ("readlink -f/-e/-m", r"\breadlink\s+-[a-zA-Z]*[fem]"),
    ("realpath", r"(?<![\w-])realpath\s"),
    ("date -d / --date / -I", r"\bdate\s+(-[a-zA-Z]*d\b|--date|-I|--iso)"),
    ("date %N", r"\bdate\b[^|;]*%N"),
    ("stat -c / --format", r"\bstat\s+(-L\s+)?(-c|--format|--printf)"),
    ("xargs -r / -d / --no-run-if-empty", r"\bxargs\s+(-[a-zA-Z0-9]*\s+)*(-r\b|-d\b|--no-run)"),
    ("grep -P / -oP", r"\bgrep\s+(-[a-zA-Z]*\s+)*-[a-zA-Z]*P"),
    ("bare mktemp / mktemp -d without a template", r"\bmktemp(\s+-d)?\s*(\)|`|;|$|\|)"),
    ("sort -V / -h", r"\bsort\s+(-[a-zA-Z]*\s+)*-[a-zA-Z]*[Vh]\b"),
    ("cp --parents / --reflink / -u", r"\bcp\s+(-[a-zA-Z]+\s+)*(--parents|--reflink|-u\b)"),
    ("find -printf / -regextype / -xtype / -executable", r"\bfind\b[^|;]*\s-(printf|regextype|xtype|executable|readable|writable)\b"),
    ("tar --xattrs / --transform / --wildcards", r"\btar\b[^|;]*--(xattrs|transform|wildcards|acls|selinux)"),
    ("head/tail -n -N", r"\b(head|tail)\s+-n\s*-[0-9]"),
    ("base64 -w", r"\bbase64\s+(-[a-zA-Z]+\s+)*-w"),
    ("install -D", r"\binstall\s+(-[a-zA-Z]+\s+)*-[a-zA-Z]*D"),
    ("ls --color/--time-style", r"\bls\s+(-[a-zA-Z]+\s+)*--(color|time-style|group)"),
    ("getopt GNU long options", r"\bgetopt\s+(-[a-zA-Z]+\s+)*(--long|-l\s|-o\s|--options)"),
    ("sed \\+ \\? \\| in a basic regex", r"\bsed\s+(?!-[a-zA-Z]*E)[^|]*['\"][^'\"]*\\[+?|]"),
    ("${var,,} / ${var^^}", r"\$\{[A-Za-z_][A-Za-z_0-9]*(,,|\^\^|,|\^)\}"),
    ("mapfile / readarray", r"\b(mapfile|readarray)\b"),
    ("declare -A / local -A / typeset -A", r"\b(declare|local|typeset)\s+-[a-zA-Z]*A\b"),
    ("local -n / declare -n (namerefs)", r"\b(declare|local|typeset)\s+-[a-zA-Z]*n\b"),
    ("&>> redirection", r"&>>"),
    ("[[ -v var ]]", r"\[\[\s+-v\s"),
    ("|& pipe", r"\|&"),
    ("coproc", r"\bcoproc\b"),
    ("negative array index", r"\$\{[A-Za-z_]+\[-[0-9]+\]\}"),
    ("/proc", r"(^|[\s\"'=(])/proc/"),
    ("sleep infinity / 1m", r"\bsleep\s+(infinity|[0-9.]+[smhd]\b)"),
    ("flock / setsid / timeout / nproc / free / ip addr / xdg-open (not on macOS)", r"(^|[|;&(`]\s*|\$\(\s*)(flock|setsid|timeout|nproc|ip\s+addr|xdg-open)\s"),
    ("md5sum", r"\bmd5sum\b"),
]
# only allowed behind a `command -v <tool>` on the same or the previous line
GUARDED = {"sha256sum": r"\bsha256sum\b", "ss": r"(^|[\s|;(])ss\s+-", "systemctl": r"\bsystemctl\b",
           "xdg-open": r"\bxdg-open\b", "wslview": r"\bwslview\b", "pgrep": r"NEVER"}


def _code_lines(rel: str):
    text = (REPO / rel).read_text(encoding="utf-8")
    in_heredoc = None
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if in_heredoc:
            if line == in_heredoc:
                in_heredoc = None
            continue
        m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?\s*$", raw)
        if m and "cat" in raw:
            in_heredoc = m.group(1)
        if not line or line.startswith("#"):
            continue
        yield n, raw


@pytest.mark.parametrize("rel", SCRIPTS)
def test_no_banned_constructs(rel):
    if not (REPO / rel).is_file():
        pytest.skip(f"{rel} not in this tree")
    lines = list(_code_lines(rel))
    bad = []
    for n, raw in lines:
        code = re.sub(r"\s#\s.*$", "", raw)   # trailing comment
        for name, rx in BANNED:
            if re.search(rx, code):
                bad.append(f"{rel}:{n}: {name}: {raw.strip()[:110]}")
        if rel in SH_SCRIPTS and re.search(r"\becho\s+-[en]+\s", code):
            bad.append(f"{rel}:{n}: echo -e/-n under sh (macOS sh prints the flag): {raw.strip()[:100]}")
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("rel", SCRIPTS)
def test_gnu_only_tools_are_guarded(rel):
    if not (REPO / rel).is_file():
        pytest.skip(f"{rel} not in this tree")
    src = list(_code_lines(rel))
    allsrc = (REPO / rel).read_text(encoding="utf-8").splitlines()
    bad = []
    for n, raw in src:
        if re.match(r"\s*(echo|printf|die|_fail|warn|info|ok|_log|_ok)\b", raw) or '"no ' in raw:
            continue
        for tool, rx in GUARDED.items():
            if re.search(rx, raw) and tool != "pgrep":
                window = "\n".join(allsrc[max(0, n - 4):n])
                if not re.search(rf"command -v {tool}|elif command -v|\[ \"\$OS\" = Linux \]|\[ \"\$\(uname", window) \
                        and "systemd" not in rel.lower():
                    if not re.search(r"(PLATFORM|OS)\"? = \"?(linux|Linux)", window) and "SYSTEMD" not in raw \
                            and "systemctl" not in window.split("\n")[-1] + "x":
                        bad.append(f"{rel}:{n}: {tool} without a command -v guard: {raw.strip()[:100]}")
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("rel", SCRIPTS)
def test_syntax_clean_with_the_available_bash(rel):
    if not (REPO / rel).is_file():
        pytest.skip(f"{rel} not in this tree")
    r = subprocess.run(["bash", "-n", str(REPO / rel)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_bash32_syntax_when_available():
    import os
    b = Path(os.environ.get("MAC_BASH32", "/tmp/ci-cache-macos/bash-3.2"))
    if not b.is_file():
        pytest.skip("no bash 3.2 (tests/install_compat/macos_shim/README.md)")
    for rel in SCRIPTS:
        if (REPO / rel).is_file():
            r = subprocess.run([str(b), "-n", str(REPO / rel)], capture_output=True, text=True)
            assert r.returncode == 0, f"{rel}: {r.stderr}"


@pytest.mark.parametrize("line,name", [
    ("sed -i 's/a/b/' f", "sed -i"), ("sed -r 's/a+/b/' f", "sed -r"), ("p=$(readlink -f x)", "readlink"),
    ("date -d yesterday", "date -d"), ("stat -c %s f", "stat -c"), ("ls | xargs -r rm", "xargs -r"),
    ("grep -oP 'a\\K' f", "grep -P"), ("t=$(mktemp -d)", "bare mktemp"), ("t=$(mktemp)", "bare mktemp"),
    ("head -n -1 f", "head -n -N"), ("x=${v,,}", "case mod"), ("mapfile -t a < f", "mapfile"),
    ("declare -A m", "declare -A"), ("cmd &>> log", "&>>"), ("[[ -v X ]]", "-v"), ("echo a |& tee", "|&"),
    ("sed 's/a\\+/b/' f", "sed \\+"), ("flock -n 9", "flock"), ("timeout 5 cmd", "timeout"), ("sha1=$(md5sum f)", "md5sum"),
    ("x=$(find . -printf '%p')", "find -printf"), ("base64 -w0 f", "base64 -w"), ("[ -r /proc/self/x ]", "/proc"),
])
def test_the_banned_patterns_have_teeth(line, name):
    assert any(re.search(rx, line) for _n, rx in BANNED), f"nothing flags: {line}"


@pytest.mark.parametrize("line", [
    "sed -i '' 's/a/b/' f", "sed -i.bak 's/a/b/' f", "t=$(mktemp -d \"${TMPDIR:-/tmp}/x.XXXXXX\")",
    "sed -n 's/^\\(a\\)b$/\\1/p' f", "sed -E 's/a+/b/' f", "date +%s", "stat -f %m f",
])
def test_legitimate_portable_forms_are_not_flagged(line):
    assert not any(re.search(rx, line) for _n, rx in BANNED), line

"""Windows PowerShell 5.1 compatibility, enforced statically on Linux CI.

The Windows install path (install.ps1, update.ps1, scripts/install_repair.ps1,
scripts/update-and-deploy.ps1) must run on Windows PowerShell 5.1 AND on
PowerShell 7. CI never executes these scripts, so a PowerShell-7-only construct
(``??``, ``?.``, a ternary, ``&&``/``||``, ``-AsHashtable``, ...) would first
fail on a user's machine, before line 1 of the installer has done anything.

This is a token-level scan: comments and string contents are blanked first, so
prose and messages that merely MENTION an operator do not trip it. The opt-in
test at the bottom runs PSScriptAnalyzer's PSUseCompatibleSyntax (5.1 + 7.0)
when a portable pwsh and the module are available (``PWSH`` and
``PSSA_MODULE_PATH``); it is skipped otherwise.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
INSTALL_PATH = [
    "install.ps1",
    "update.ps1",
    "scripts/install_repair.ps1",
    "scripts/update-and-deploy.ps1",
]


def strip_comments_and_strings(src: str) -> str:
    """Blank out comments and string contents, keep everything else and every newline.

    Handles <# #> block comments, # line comments, here-strings (@' '@, @" "@),
    single-quoted and double-quoted strings (backtick escapes in double quotes,
    doubled quotes in both). A ``$( ... )`` sub-expression inside a double-quoted
    string is kept as code, because it is code.
    """
    out: list[str] = []
    i, n = 0, len(src)

    def blank(text: str) -> str:
        return "".join(c if c in "\r\n" else " " for c in text)

    while i < n:
        c = src[i]
        two = src[i:i + 2]
        if two == "<#":
            j = src.find("#>", i + 2)
            j = n if j < 0 else j + 2
            out.append(blank(src[i:j])); i = j
        elif c == "#":
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(blank(src[i:j])); i = j
        elif two in ("@'", '@"') and re.match(r"[ \t]*\r?\n", src[i + 2:i + 40] or ""):
            close = re.compile(r"\r?\n" + re.escape(two[1]) + "@")
            m = close.search(src, i + 2)
            j = n if not m else m.end()
            out.append(blank(src[i:j])); i = j
        elif c == "'":
            j = i + 1
            while j < n:
                if src[j] == "'":
                    if src[j + 1:j + 2] == "'":
                        j += 2; continue
                    break
                j += 1
            out.append(blank(src[i:j + 1])); i = j + 1
        elif c == '"':
            j = i + 1
            buf = ['"']
            while j < n:
                ch = src[j]
                if ch == "`":
                    buf.append("  "); j += 2; continue
                if ch == '"':
                    if src[j + 1:j + 2] == '"':
                        buf.append("  "); j += 2; continue
                    break
                if ch == "$" and src[j + 1:j + 2] == "(":
                    depth, k = 1, j + 2
                    while k < n and depth:
                        if src[k] == "(":
                            depth += 1
                        elif src[k] == ")":
                            depth -= 1
                        k += 1
                    buf.append("$(" + strip_comments_and_strings(src[j + 2:k - 1]) + ")")
                    j = k; continue
                buf.append("\n" if ch == "\n" else " ")
                j += 1
            buf.append('"')
            out.append("".join(buf)); i = j + 1
        else:
            out.append(c); i += 1
    return "".join(out)


# (rule name, regex run on the stripped code, why 5.1 rejects it)
FORBIDDEN = [
    ("null-coalescing ??", r"\?\?", "PS 7.0+ only"),
    ("null-conditional ?. / ?[]", r"\?\.|\?\[", "PS 7.1+ only"),
    ("pipeline chain && / ||", r"&&|\|\|", "PS 7.0+ only (a parse error on 5.1)"),
    ("ternary ?:", r"[\)\]\w\"']\s+\?\s+[^\s|]+\s*:\s", "PS 7.0+ only"),
    ("-AsHashtable", r"(?i)-AsHashtable\b", "ConvertFrom-Json -AsHashtable is PS 6+"),
    ("Join-String", r"(?i)\bJoin-String\b", "PS 6.2+"),
    ("$IsWindows/$IsLinux/$IsMacOS", r"(?i)\$Is(Windows|Linux|MacOS)\b", "undefined on 5.1 (strict mode throws)"),
    ("Get-Error", r"(?i)\bGet-Error\b", "PS 7+"),
    ("ForEach-Object -Parallel", r"(?i)-Parallel\b", "PS 7+"),
    ("-ThrottleLimit", r"(?i)-ThrottleLimit\b", "PS 7+ (ForEach-Object)"),
    ("-SkipHttpErrorCheck", r"(?i)-SkipHttpErrorCheck\b", "PS 7+"),
    ("-AsByteStream", r"(?i)-AsByteStream\b", "PS 6+ (5.1: -Encoding Byte)"),
    ("-Encoding utf8NoBOM/utf8BOM", r"(?i)-Encoding\s+['\"]?utf8(NoBOM|BOM)", "PS 6+ only values"),
    ("ConvertFrom-Json -Depth", r"(?i)ConvertFrom-Json\b[^|\r\n]*-Depth\b", "PS 6.2+ only"),
    ("Test-Json", r"(?i)\bTest-Json\b", "PS 6.1+"),
    ("$PSStyle", r"\$PSStyle\b", "PS 7.2+"),
    ("[System.IO.Path]::GetRelativePath", r"(?i)::GetRelativePath\(", "not in .NET Framework 4.x"),
    ("[Environment]::ProcessId", r"(?i)\[(System\.)?Environment\]::ProcessId\b", "not in .NET Framework"),
    ("Select-String -NoEmphasis", r"(?i)-NoEmphasis\b", "PS 7+"),
    ("Start-Process -Wait with -Verb RunAs and redirect", r"(?i)-Verb\s+RunAs[^\r\n]*-Redirect", "Start-Process rejects the combination on 5.1"),
]


def _stripped(rel: str) -> str:
    return strip_comments_and_strings((_REPO / rel).read_text(encoding="utf-8-sig"))


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


@pytest.mark.parametrize("rel", INSTALL_PATH)
def test_no_powershell7_only_construct(rel: str) -> None:
    code = _stripped(rel)
    hits = []
    for name, rx, why in FORBIDDEN:
        for m in re.finditer(rx, code):
            hits.append(f"{rel}:{_line_of(code, m.start())}: {name} ({why})")
    assert not hits, "PowerShell-7-only constructs on the Windows install path:\n  " + "\n  ".join(hits)


@pytest.mark.parametrize("rel", INSTALL_PATH)
def test_every_invoke_webrequest_uses_basic_parsing(rel: str) -> None:
    """On 5.1 without -UseBasicParsing the IE engine is used: it throws on a box
    where IE was never launched ("first-launch configuration"), which is exactly
    a fresh machine."""
    code = _stripped(rel)
    # join continuation lines (backtick-newline) so a parameter on the next line counts
    code = re.sub(r"`[ \t]*\r?\n", " ", code)
    bad = []
    for m in re.finditer(r"(?im)^(?!\s*#).*\b(Invoke-WebRequest|iwr|Invoke-RestMethod|irm)\b.*$", code):
        line = m.group(0)
        if re.search(r"(?i)\b(Invoke-RestMethod|irm)\b", line) and not re.search(r"(?i)\b(Invoke-WebRequest|iwr)\b", line):
            continue  # Invoke-RestMethod never uses the IE engine
        if "UseBasicParsing" not in line:
            bad.append(f"{rel}:{_line_of(code, m.start())}: {line.strip()[:100]}")
    assert not bad, "Invoke-WebRequest without -UseBasicParsing:\n  " + "\n  ".join(bad)


@pytest.mark.parametrize("rel", ["install.ps1", "update.ps1"])
def test_tls12_is_enabled_before_the_first_download(rel: str) -> None:
    """5.1 on Windows 10 defaults to SSL3/TLS1.0; github.com and nodejs.org need TLS 1.2."""
    text = (_REPO / rel).read_text(encoding="utf-8-sig")
    tls = text.find("SecurityProtocolType]::Tls12")
    assert tls >= 0, f"{rel} never enables TLS 1.2"
    first_dl = min((i for i in (text.find("Invoke-WebRequest -"), text.find("Invoke-DownloadWithRetry -Uri")) if i >= 0), default=len(text))
    assert tls < first_dl, f"{rel} enables TLS 1.2 only after its first download"


def test_set_content_utf8_is_only_used_for_files_a_ps_script_reads_back() -> None:
    """``-Encoding UTF8`` writes a BOM on 5.1 and none on 7. Fine for a log or a
    marker only PowerShell reads; wrong for anything Python/Node/wscript parse."""
    allowed = {"update.ps1"}
    offenders = []
    for rel in INSTALL_PATH:
        if rel in allowed:
            continue
        code = _stripped(rel)
        for m in re.finditer(r"(?i)(Set-Content|Add-Content|Out-File)\b[^\r\n]*-Encoding\s+UTF8\b", code):
            offenders.append(f"{rel}:{_line_of(code, m.start())}")
    assert not offenders, f"-Encoding UTF8 (BOM on 5.1, none on 7) in {offenders}: use ASCII, Unicode, or a .NET writer with UTF8Encoding($false)"


def test_the_scanner_itself_sees_what_it_should() -> None:
    """Positive control: a clean scan of a file proves nothing unless the scanner flags a bad one."""
    bad = '$a = $x ?? 1\nif ($a) { $b = 1 } && $c\n$d = $e?.Name\n"msg ?? && ok"\n# a ?? comment\n'
    code = strip_comments_and_strings(bad)
    assert re.search(FORBIDDEN[0][1], code)
    assert re.search(FORBIDDEN[2][1], code)
    assert re.search(FORBIDDEN[1][1], code)
    # prose inside a string and a comment is blanked
    assert code.count("??") == 1
    assert "&&" in code and code.count("&&") == 1


@pytest.mark.skipif(
    not (os.environ.get("PSSA_MODULE_PATH") and (os.environ.get("PWSH") or shutil.which("pwsh") or Path("/tmp/install-audit/pwsh/pwsh").is_file())),
    reason="opt-in: set PSSA_MODULE_PATH (Save-Module PSScriptAnalyzer -Path ...) and PWSH",
)
def test_psscriptanalyzer_compatible_syntax_5_1_and_7() -> None:
    pwsh = os.environ.get("PWSH") or shutil.which("pwsh") or "/tmp/install-audit/pwsh/pwsh"
    driver = r'''
param($Root, $Mods, [string[]]$Files)
$env:PSModulePath = $Mods + [IO.Path]::PathSeparator + $env:PSModulePath
Import-Module PSScriptAnalyzer
$s = @{ IncludeRules = @('PSUseCompatibleSyntax'); Rules = @{ PSUseCompatibleSyntax = @{ Enable = $true; TargetVersions = @('5.1','7.0') } } }
$n = 0
foreach ($f in $Files) { foreach ($r in Invoke-ScriptAnalyzer -Path (Join-Path $Root $f) -Settings $s) { "{0}:{1} {2}" -f $f, $r.Line, $r.Message; $n++ } }
exit ([int]($n -gt 0))
'''
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "pssa-driver.ps1"
    tmp.write_text(driver, encoding="utf-8")
    r = subprocess.run(
        [pwsh, "-NoProfile", "-File", str(tmp), str(_REPO), os.environ["PSSA_MODULE_PATH"], *INSTALL_PATH],
        capture_output=True, text=True, timeout=600,
    )
    assert r.returncode == 0, r.stdout + r.stderr

"""Shared helpers for the macOS install-compatibility tests.

The fast static tests (test_macos_static.py) always run. The tests that execute
the install scripts under the pretend-macOS PATH need a real bash 3.2.57
(macOS /bin/bash) - see macos_shim/README.md for how it is built - and are
opt-in: CORVIN_MACOS_SHIM=1 (and MAC_BASH32 / MAC_SH32 if not in the default
cache directory).
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import tarfile
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SHIM = Path(__file__).resolve().parent / "macos_shim"
BASH32 = Path(os.environ.get("MAC_BASH32", "/tmp/ci-cache-macos/bash-3.2"))
SH32 = Path(os.environ.get("MAC_SH32", "/tmp/ci-cache-macos/sh-3.2"))


def shim_available() -> bool:
    return os.environ.get("CORVIN_MACOS_SHIM") == "1" and BASH32.is_file() and SH32.is_file()


needs_shim = pytest.mark.skipif(
    not shim_available(),
    reason="opt-in: set CORVIN_MACOS_SHIM=1 with a bash 3.2.57 at $MAC_BASH32 / $MAC_SH32 "
           "(tests/install_compat/macos_shim/README.md)",
)


class MacResult:
    def __init__(self, cp: subprocess.CompletedProcess, work: Path):
        self.rc = cp.returncode
        self.out = (cp.stdout or "") + (cp.stderr or "")
        self.work = work
        log = work / "calls.log"
        self.calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def called(self, prefix: str) -> list[str]:
        return [c for c in self.calls if c.startswith(prefix)]


def run_mac(argv: list[str], work: Path, *, arch: str = "arm64", macos: str = "14.5",
            rosetta: bool = False, no_gui: bool = False, no_clt: bool = False,
            extra_path: Path | None = None, env: dict[str, str] | None = None,
            cwd: Path | None = None, timeout: int = 180) -> MacResult:
    """Run ARGV as if on a Mac (see macos_shim/run_as_mac.sh). HOME/TMPDIR are
    throw-away directories below WORK - never the real home."""
    work.mkdir(parents=True, exist_ok=True)
    cmd = [str(SHIM / "run_as_mac.sh"), "--arch", arch, "--macos", macos]
    if rosetta:
        cmd.append("--rosetta")
    if no_gui:
        cmd.append("--no-gui")
    if no_clt:
        cmd.append("--no-clt")
    if extra_path:
        cmd += ["--extra-path", str(extra_path)]
    cmd += ["--"] + argv
    e = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME")}
    e.update({"MAC_WORK": str(work), "MAC_BASH32": str(BASH32), "MAC_SH32": str(SH32),
              "MAC_FARM": str(work / "farm"), "PERL_BADLANG": "0"})
    e.update(env or {})
    cp = subprocess.run(cmd, cwd=str(cwd or REPO), env=e, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=timeout)
    return MacResult(cp, work)


def make_fake_curl(directory: Path, fixtures: Path) -> Path:
    """A `curl` that serves nodejs.org/dist/... from FIXTURES and logs every URL."""
    directory.mkdir(parents=True, exist_ok=True)
    curl = directory / "curl"
    curl.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        url=""; out=""; all="$*"
        while [ $# -gt 0 ]; do
            case "$1" in
                -o) out="$2"; shift ;;
                http*) url="$1" ;;
            esac
            shift
        done
        [ -n "${{MAC_SHIM_LOG:-}}" ] && echo "curl $url" >>"$MAC_SHIM_LOG"
        case " $all " in *" -w "*) w=1 ;; *) w=0 ;; esac
        case "$url" in
            http://localhost:8765/console/|http://127.0.0.1:8765/console/)
                if [ $w = 0 ]; then
                    [ -e "$MAC_SHIM_STATE/console_up" ] && echo '<script src="/console/assets/index-abc.js"></script>'
                    exit 0
                fi ;;
        esac
        case "$url" in
            http://localhost:8765/*|http://127.0.0.1:8765/*)   # the console the install is waiting for
                code=000; [ -e "$MAC_SHIM_STATE/console_up" ] && code=200
                [ -n "$out" ] && [ "$out" != /dev/null ] && : >"$out"
                printf '%s' "$code"; [ "$code" = 200 ] && exit 0 || exit 7 ;;
        esac
        f="{fixtures}/${{url##*/}}"
        [ -f "$f" ] || exit 22
        cp "$f" "$out"
        """), encoding="utf-8")
    curl.chmod(0o755)
    return directory


def make_node_fixtures(fixtures: Path, version: str, *, platforms=("darwin-arm64", "darwin-x64"),
                       tamper: bool = False) -> None:
    """Tiny stand-in node archives (+ SHASUMS256.txt) for the given version."""
    fixtures.mkdir(parents=True, exist_ok=True)
    sums = []
    for plat in platforms:
        name = f"node-v{version}-{plat}"
        root = fixtures / "_build" / name
        (root / "bin").mkdir(parents=True, exist_ok=True)
        for tool in ("node", "npm"):
            f = root / "bin" / tool
            f.write_text(f"#!/bin/sh\necho v{version}\n", encoding="utf-8")
            f.chmod(0o755)
        # `npm run build -- --outDir dist.next` as install.sh runs it: a minimal build whose index.html names an asset that exists
        # (the real build is far too slow for a shell-flow test; what matters is that the installer swaps a proven build in)
        (root / "bin" / "npm").write_text(
            f"#!/bin/sh\n"
            f'case "$1" in run) mkdir -p dist.next/assets; echo \'<script src="/console/assets/index-abc.js"></script>\' > dist.next/index.html; '
            f': > dist.next/assets/index-abc.js; exit 0 ;; esac\n'
            f"echo v{version}\n", encoding="utf-8")
        archive = fixtures / f"{name}.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(root, arcname=name)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        sums.append(f"{'0' * 64 if tamper else digest}  {archive.name}")
    (fixtures / "SHASUMS256.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")


def make_install_stubs(directory: Path, home: Path) -> Path:
    """uv / corvin-install / corvinos-serve / a fake tool-venv python, so install.sh
    and update.sh can run their WHOLE shell flow without the network and without
    building the product. They record their calls like the fakes do."""
    directory.mkdir(parents=True, exist_ok=True)
    tools = home / ".local" / "share" / "uv" / "tools"
    bindir = home / ".local" / "bin"
    spa = home / "spa" / "web-next"
    (spa / "dist").mkdir(parents=True, exist_ok=True)
    (spa / "package.json").write_text("{}", encoding="utf-8")
    (spa / "dist" / "index.html").write_text('<script src="/console/assets/index-abc.js"></script>', encoding="utf-8")

    def put(name: str, body: str, where: Path = directory) -> None:
        where.mkdir(parents=True, exist_ok=True)
        f = where / name
        f.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        f.chmod(0o755)

    put("uv", textwrap.dedent(f"""\
        echo "uv $*" >>"$MAC_SHIM_LOG"
        case "$1" in
            --version) echo "uv 0.12.9" ;;
            tool)
                case "$2" in
                    dir) if [ "$3" = --bin ]; then echo "{bindir}"; else echo "{tools}"; fi ;;
                    install)
                        mkdir -p "{bindir}" "{tools}/corvinos/bin"
                        printf '#!/bin/bash\\necho "corvinos-serve $*" >>"$MAC_SHIM_LOG"; : >"$MAC_SHIM_STATE/console_up"\\n' >"{bindir}/corvinos-serve"
                        printf '#!/bin/bash\\necho "corvin-install $*" >>"$MAC_SHIM_LOG"\\n' >"{bindir}/corvin-install"
                        printf '#!/bin/bash\\ncase "$1" in -c) echo "{spa}" ;; esac\\nexit 0\\n' >"{tools}/corvinos/bin/python"
                        chmod +x "{bindir}/corvinos-serve" "{bindir}/corvin-install" "{tools}/corvinos/bin/python"
                        printf 'editable = "x"\\n' >"{tools}/corvinos/uv-receipt.toml" ;;
                    *) ;;
                esac ;;
            *) ;;
        esac
        exit 0
        """))
    return directory

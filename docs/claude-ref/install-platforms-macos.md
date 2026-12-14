# Install on macOS (Intel and Apple Silicon, macOS 12+)

Maintainer notes for the installer path on Darwin. There is no Mac in CI, so
compatibility is proven by emulation - and this page says exactly where that stops.

## macOS

### What was tested, and how

| Layer | Method | Where |
|---|---|---|
| bash 3.2.57 (macOS `/bin/bash`) | Real bash 3.2.57 built from source; every install-path script is syntax-checked (`bash -n`) and executed under it. `sh` = the same bash in POSIX mode with `xpg_echo` (how macOS `/bin/sh` behaves: `echo -e` prints `-e`). | `tests/install_compat/macos_shim/README.md` |
| BSD userland | A PATH of wrappers that reject GNU-only usage with the BSD error text (`sed -i` without suffix, `readlink -f`, `date -d`, `stat -c`, `xargs -r`, `grep -P`, `mktemp` without template, `find` without path, `head -n -1`, `base64 -w`, `\+ \? \|` in basic regex ...) and the absence of `sha256sum md5sum timeout flock setsid ss ip realpath wget systemctl`. | `tests/install_compat/macos_shim/` |
| Darwin-only commands | Recording fakes (`uname` Darwin/arm64/x86_64/Rosetta, `sw_vers`, `sysctl`, `launchctl`, `xattr`, `open`, `plutil`, `xcode-select`); the scripts' calls are asserted. | same |
| Static review | Banned-construct grep over the install-path scripts (fast, always runs); shellcheck. | `tests/install_compat/test_macos_static.py` |

Run the opt-in tests: `CORVIN_MACOS_SHIM=1 python -m pytest tests/install_compat -q`.

### Findings fixed

(see the table below; filled in per commit)

| Where | Problem on macOS | Fix |
|---|---|---|
| `scripts/ensure-node.sh` | `mktemp -d` without a template is a usage error on BSD mktemp: the Node bootstrap died before downloading anything, so no console build | template `"${TMPDIR:-/tmp}/corvin-node.XXXXXX"` |
| `scripts/ensure-node.sh` | A shell started under Rosetta reports `uname -m` = x86_64 on an Apple-Silicon Mac: the x64 Node ran translated | `sysctl -n hw.optional.arm64` = 1 selects the arm64 archive |
| `scripts/ensure-node.sh` | Node 24 binaries need macOS >= 13.5 (nodejs `BUILDING.md`); on macOS 12 they die in dyld | macOS < 13.5 takes Node 22 LTS (>= 11) |
| `scripts/ensure-node.sh` | quarantine flag on a browser/mail-delivered archive blocks the binaries | `xattr -dr com.apple.quarantine` (no-op for curl downloads) |

### What could NOT be tested without a Mac

(see the end of this page)

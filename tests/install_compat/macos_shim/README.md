# macOS shim - run the install scripts the way a Mac would

There is no Mac in CI. This directory makes a Linux box (or container) behave
like macOS 12+ for the install path, so BSD/bash-3.2 portability bugs fail HERE.
What it proves and what it cannot: `docs/claude-ref/install-platforms-macos.md`.

| Piece | What it does |
|---|---|
| `bsd_dispatch.sh` + `bin/*` | One script behind a symlink per GNU tool (`sed grep date stat readlink xargs mktemp sort cp mv find tar head tail base64 install ls du getopt wc awk ...`). It REJECTS GNU-only usage with the BSD error text and exit 1 (`sed -i` without suffix, `readlink -f`, `date -d`, `stat -c`, `xargs -r`, `grep -P`, `mktemp` without template, `find` without path, `head -n -1`, `base64 -w`, `\+ \? \|` in a basic regex, ...), otherwise hands over to the real tool. `wc -l` pads to 8 columns like BSD. |
| `fake_dispatch.sh` + `fakes/*` | Recording fakes for Darwin-only commands: `uname` (Darwin, arm64/x86_64, Rosetta), `sw_vers`, `sysctl` (`hw.optional.arm64`, `sysctl.proc_translated`), `launchctl` (stateful: `bootstrap/bootout/kickstart/print/list/enable/disable` and legacy `load/unload`, refuses like launchd: error 5 on a second bootstrap, 3 on bootout of an unloaded job, 113 on kickstart of an unknown job, 125 for `gui/` without a login session, validates the plist), `xattr`, `open`, `osascript`, `security`, `xcode-select`, `plutil`, `brew`. Every call is appended to `$MAC_SHIM_LOG`. `fakes-noclt/` = `python3`/`git` as the Command-Line-Tools stubs that pop a GUI installer dialog. |
| `make_path.sh DEST` | Builds a PATH directory holding ONLY what a stock Mac has (no `sha256sum md5sum timeout flock setsid ss ip realpath nproc wget systemctl journalctl xdg-open`), with `bash` -> bash 3.2.57 and `sh` -> bash 3.2.57 in POSIX mode with `xpg_echo` (`echo -e` prints `-e`, like macOS `/bin/sh`). |
| `run_as_mac.sh [--arch --rosetta --macos --no-gui --no-clt --extra-path] -- CMD` | Runs CMD under that PATH with a throw-away HOME/TMPDIR. |

## bash 3.2.57

macOS ships `/bin/bash` 3.2.57. Build it once (any Linux, ~1 min):

```sh
mkdir -p /tmp/ci-cache-macos/src /tmp/ci-cache-macos/out && cd /tmp/ci-cache-macos
curl -LO --output-dir src https://ftp.gnu.org/gnu/bash/bash-3.2.57.tar.gz
docker run --rm --name ci-macos-bashbuild -v $PWD/src:/src:ro -v $PWD/out:/out ubuntu:24.04 bash -c '
  apt-get update -qq && apt-get install -y -qq build-essential bison >/dev/null
  cd /tmp && tar xzf /src/bash-3.2.57.tar.gz && cd bash-3.2.57
  CFLAGS="-std=gnu89 -O1 -fcommon -Wno-implicit-function-declaration -Wno-int-conversion -Wno-incompatible-pointer-types -static" \
    ./configure --without-bash-malloc --disable-nls --enable-static-link >/dev/null && make -j4 >/dev/null 2>&1
  cp bash /out/bash-3.2
  make clean >/dev/null; CFLAGS="-std=gnu89 -O1 -fcommon -DDEFAULT_ECHO_TO_XPG -Wno-implicit-function-declaration -Wno-int-conversion -Wno-incompatible-pointer-types -static" \
    ./configure --without-bash-malloc --disable-nls --enable-static-link --enable-strict-posix-default >/dev/null && make -j4 >/dev/null 2>&1
  cp bash /out/sh-3.2'
cp out/bash-3.2 out/sh-3.2 .
```

(`MAC_BASH32` / `MAC_SH32` override the default `/tmp/ci-cache-macos/{bash,sh}-3.2`.)

## Running

```sh
CORVIN_MACOS_SHIM=1 python -m pytest tests/install_compat -q          # opt-in tests
tests/install_compat/macos_shim/run_as_mac.sh --arch x86_64 -- /tmp/ci-cache-macos/bash-3.2 scripts/ensure-node.sh
```

`tests/install_compat/test_macos_static.py` needs none of this and always runs.

## Adding a rule

A GNU-only construct that slips through: add a `case` arm for the tool in
`bsd_dispatch.sh`, a case in `test_macos_shim.py::test_shim_rejects_*`, and a
line in the "what the shim covers" table of the docs. The shim is deliberately
STRICTER than macOS where macOS behaviour differs between releases (`readlink
-f` exists from 12.3, `sort -V`/`-h` and `realpath` from 13).

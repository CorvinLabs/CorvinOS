# Install on macOS (Intel and Apple Silicon, macOS 12+)

Maintainer notes for the installer path on Darwin. There is no Mac in CI, so
compatibility is proven by emulation - and this page says exactly where that stops.

## macOS

### What was tested, and how

| Layer | Method | Where |
|---|---|---|
| bash 3.2.57 (macOS `/bin/bash`) | Real bash 3.2.57 built from source; every install-path script is syntax-checked (`bash -n`) and executed under it. `sh` = the same bash in POSIX mode with `xpg_echo` (how macOS `/bin/sh` behaves: `echo -e` prints `-e`). | `tests/install_compat/macos_shim/README.md` |
| BSD userland | A PATH of wrappers that reject GNU-only usage with the BSD error text (`sed -i` without suffix, `readlink -f`, `date -d`, `stat -c`, `xargs -r`, `grep -P`, `mktemp` without template, `find` without path, `head -n -1`, `base64 -w`, `\+ \? \|` in basic regex, gawk-only awk, ...), `wc -l` padded like BSD, and the ABSENCE of `sha256sum md5sum timeout flock setsid ss ip realpath wget systemctl xdg-open`. | `tests/install_compat/macos_shim/` |
| Darwin-only commands | Recording fakes: `uname` (Darwin, arm64 / x86_64 / Rosetta), `sw_vers`, `sysctl hw.optional.arm64`, `xattr`, `open`, `plutil`, `xcode-select`, and a stateful `launchctl` that refuses like launchd (error 5 on a second bootstrap, 3 on bootout of an unloaded job, 113 on kickstart of an unknown job, 125 for `gui/` without a login session). | same |
| Whole flows | `sh install.sh`, `sh update.sh --rebuild-only`, `uninstall.sh --yes` (with backup) and `install_repair.sh` / `setup.sh` / `ensure-node.sh` run under that environment with uv/corvin-install/the console stubbed. A checkout path and a HOME **with a space** are used on purpose. | `tests/install_compat/test_macos_shim.py` |
| launchd plists | The plist the installer writes is parsed with `plistlib`, its keys asserted (absolute `ProgramArguments`, `RunAtLoad`, `KeepAlive`, log dirs exist, `PATH` with `/opt/homebrew/bin` and `/usr/local/bin`), and registered through the fake `launchctl` (bootstrap/bootout idempotency, ssh-only fallback to `user/<uid>`). | `tests/test_service_manager_launchd.py` |
| Real artefacts | The real `SHASUMS256.txt` of nodejs.org lists the darwin-arm64/x64 `.tar.gz` of the pinned versions; the real darwin-arm64 archive was downloaded, its SHA-256 matches `SHASUMS256.txt` (`shasum -a 256`), and it unpacks to `node-v24.18.0-darwin-arm64/bin/node`. `scripts/verify_install.py` runs under a real Python 3.9 (the macOS system Python). | manual, 2026-12-14 |
| Static review | shellcheck `--severity=warning` on every script (no portability finding; accepted ones below) and a banned-construct pytest that always runs. | `tests/install_compat/test_macos_static.py` |

Run: `python -m pytest tests/install_compat/test_macos_static.py` (always), and
`CORVIN_MACOS_SHIM=1 python -m pytest tests/install_compat tests/test_service_manager_launchd.py` (opt-in, needs bash 3.2).

### Findings fixed

| Where | Problem on macOS | Fix |
|---|---|---|
| `scripts/ensure-node.sh` | `mktemp -d` without a template is a usage error on BSD mktemp: the Node bootstrap died before downloading anything, so the console was never built | template `"${TMPDIR:-/tmp}/corvin-node.XXXXXX"` |
| `scripts/ensure-node.sh` | a shell started under Rosetta reports `uname -m` = x86_64 on an Apple-Silicon Mac: the x64 Node ran translated | `sysctl -n hw.optional.arm64` = 1 selects the arm64 archive |
| `scripts/ensure-node.sh` | Node 24 binaries need macOS >= 13.5 (nodejs `BUILDING.md`, "compiled with 13.5 as a target"); on macOS 12 they die in dyld | macOS < 13.5 takes Node 22 LTS (>= 11); `CORVIN_NODE_LEGACY_MACOS_VERSION` overrides |
| `scripts/ensure-node.sh` | quarantine flag on a browser/mail-delivered archive blocks the binaries | `xattr -dr com.apple.quarantine` (no-op for curl downloads) |
| `install.sh`, `update.sh`, `uninstall.sh` | `launchctl kickstart` answers 113 for an agent that is not loaded; the fallback was only the deprecated `unload`/`load` | `_launchd_start`: kickstart, else `enable` + `bootstrap gui/<uid>` -> `user/<uid>` -> `load`; stop hint is `launchctl bootout` |
| `install.sh`, `update.sh`, `scripts/install_repair.sh` | on a Mac without the Command Line Tools `/usr/bin/python3` is a stub that pops a GUI "install developer tools" dialog (the repair step ran `python3 --version` on every fresh Mac) | treated as absent when `xcode-select -p` fails (`CORVIN_MACOS_STUB_PYTHON` names the stub path for tests) |
| `scripts/install_repair.sh` | BSD `wc -l` pads its count with spaces ("Found      645 files") | `\| tr -d ' '` |
| `uninstall.sh` | path lists were space separated: HOME `/Users/John Doe` became `rm -rf /Users/John` and `Doe/.corvin`, and the leftovers scan could never pass | newline-separated lists, backup file list via `tar -T`; framework `Python` process matched |
| `corvinOS/installer/service_manager.py` | launchd job got `PATH=/usr/bin:/bin:/usr/sbin:/sbin`: no node (local runtime), no uv tools, no `claude`, no Homebrew | `EnvironmentVariables.PATH` = CORVIN_HOME node, `~/.local/bin`, installer PATH, `/opt/homebrew/{bin,sbin}`, `/usr/local/{bin,sbin}`, system dirs |
| same | `Program` without `ProgramArguments` when the command had no arguments; a bare `npm`/`node` can never start under launchd | `ProgramArguments` always; a relative program is resolved on the job PATH or the registration is refused with a clear error |
| same | `launchctl load` on a loaded agent fails, `load`/`unload` deprecated; bootstrap right after bootout of a running KeepAlive job fails with 5; no `gui/` domain over ssh | `bootout` (waits until gone) + `bootstrap gui/<uid>` with retry, fallback `user/<uid>`, last resort `load -w` |
| same | `status`/`is_active` matched `com.corvin.web` inside `com.corvin.webui` | exact `launchctl list <label>` |
| `system_service_manager.py` (LaunchDaemon) | not XML-escaped, no PATH, `load` | escaped, PATH, `bootstrap system` |

Accepted, not changed: `test -O` in `install.sh`/`update.sh` (shellcheck SC3067: supported by macOS `/bin/sh`), `local x=$(...)` (SC2155) and unused variables in `install_repair.sh`.

Found, belongs to the Linux self-healing work, NOT changed here: `install_repair.sh --diagnose` fails
with "Not a git repository" for a checkout without `.git` (a downloaded ZIP), which makes `install.sh`
die in the repair step on every platform; and on a Mac without the Command Line Tools its `git rev-parse`
runs the git stub.

### Autostart (ADR-2349)

The console is always registered as the LaunchAgent `~/Library/LaunchAgents/com.corvin.webui.plist`
(`RunAtLoad` + `KeepAlive`); `corvin-install` writes it, `update.sh` re-registers it when it is gone.
`install.sh --check` reports `svc.launchd_plist` (RunAtLoad and KeepAlive present, the program exists,
`CORVIN_HOME` is this checkout's), `svc.launchd_enabled` (the label is not on `launchctl print-disabled gui/<uid>`)
and `svc.launchd_loaded`. The install repairs a disabled agent with `launchctl enable`, an unloaded one with
`bootstrap` (`_launchd_start`), a missing or incomplete plist by re-running `corvin-install --yes` (the old plist
is copied to `$XDG_STATE_HOME/corvinos/backups/` first); what is still wrong afterwards ends the run with exit 3
"AUTOSTART NOT REGISTERED". Starting is at LOGIN, not at boot (see below).
Evidence: `tests/install_compat/test_macos_shim.py` (plist without RunAtLoad / KeepAlive, program missing, wrong
`CORVIN_HOME`, plist missing, label disabled, not loaded, unrepairable) and `tests/test_install_autostart.py` (the plist
`DarwinServiceManager._generate_plist` writes passes the shell check). The shim's `launchctl` gained `print-disabled`.
NOT verified: that the real launchd honours `RunAtLoad` of this plist at the next login, the exact text of
`launchctl print-disabled` on every macOS (the check accepts `=> disabled` and the older `=> true`), macOS 13+
"Background items added" approval (a user can switch the item off in System Settings, which `print-disabled` may not show).

### Behaviour worth knowing

* A LaunchAgent runs only while its user is logged in (`gui/<uid>`); over ssh-only boxes
  the `user/<uid>` domain is used. Survives-reboot-without-login needs `sudo corvin-service install` (LaunchDaemon).
* macOS 12 gets Node 22.x; macOS 13.5+ gets the pinned Node 24 (`.nvmrc`).
* `launchctl` log lines: `<CORVIN_HOME>/logs/launchd/<name>.{out,err}`.

### What could NOT be tested without a Mac

* Real launchd: that `bootstrap gui/<uid>` accepts our plist, that `kickstart -k` restarts the real process,
  the exact error codes and timing of bootout/bootstrap races (the fake encodes documented behaviour, not
  measured behaviour), TCC/"Background items added" prompts of macOS 13+, a LaunchAgent created over ssh.
* Gatekeeper / quarantine prompts for downloaded binaries (uv, Node, Python from uv, piper); notarisation.
* Rosetta itself: the `sysctl` answers are faked; whether an x86_64 `uv`/Python under Rosetta behaves is untested.
* Homebrew: presence, `/opt/homebrew` vs `/usr/local` behaviour of `brew install node@20` (`dependencies.py`), keg-only linking.
* Apple-Silicon wheels: `uv tool install --editable .[browser]` resolves wheels for `macosx_*_arm64` / `x86_64`
  (onnxruntime, numpy, playwright, piper, ...). Only the Linux resolution was exercised. The same for the astral
  `uv-installer.sh` (pinned and checksummed, but never run on Darwin here).
* The macOS BSD tools themselves: the shim is a rule list written from documentation, stricter in places and blind in
  others (it cannot know every BSD difference: e.g. BSD `sed` `a\`/`i\` newline rules, `grep` regex dialect, `date` formats,
  `ps` column widths, locale/collation, case-insensitive APFS - no path pair differing only by case was found, but
  that is a grep, not a run on APFS).
* `bsdtar` behaviour for the uninstall backup (`--exclude`, `-T`) - GNU tar was used; the archive is plain relative paths.
* The macOS `/bin/sh` is bash 3.2 compiled by Apple; our build reproduces `xpg_echo`+POSIX mode but not every Apple patch.
* GUI-only paths: `open`, browser launch, Keychain, `osascript`.

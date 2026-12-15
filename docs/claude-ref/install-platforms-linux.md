# Installing CorvinOS on Linux distributions and in constrained environments

Scope: `install.sh`, `scripts/install_preflight.sh`, `scripts/install_netenv.sh`,
`scripts/ensure-node.sh`, `scripts/install_repair.sh`, and the provisioning step
`corvin-install --yes` (`corvinOS/installer/`). The self-healing core (`--check` / `--repair`),
macOS and Windows are documented elsewhere.

Evidence: `tests/e2e/fresh_system/distros/run_cell.sh` (opt-in, Docker, `CORVIN_DISTRO_E2E=1`),
logs in `/tmp/ci-distro-logs/`. Fast offline tests: `tests/test_install_preflight.py`,
`tests/test_installer_distro_robustness.py`. A cell = bare image + git/curl/CA certificates,
`./install.sh` as an ordinary user without sudo (unless stated), `scripts/verify_install.py`, then a
second `./install.sh` (idempotence). No systemd in these containers: the console is started by
`install.sh` itself.

## Autostart (ADR-2349)

The console is always registered to start by itself; there is no switch to turn that off.

| Situation | What `install.sh` registers | Starts at | Detected by `--check` |
|---|---|---|---|
| systemd user session (desktop, server, WSL2 with systemd) | `~/.config/systemd/user/corvin-webui.service` with `[Install] WantedBy=default.target`, `systemctl --user enable`, and `loginctl enable-linger` (best effort in `corvin-install`, `LinuxServiceManager._enable_linger`) | boot, before any login | `svc.webui_enabled` (a `static` unit has no `[Install]` and is a FAIL), `svc.linger` |
| no systemd user session (container, WSL1, runit/OpenRC desktop) | `~/.config/autostart/corvin-webui.desktop` (XDG, `Exec=env "CORVIN_HOME=..." "<corvinos-serve>" --no-browser`) | login of a desktop session that honours XDG autostart | `svc.autostart` |
| headless, no systemd, no desktop session (plain container, WSL1 without a login manager) | the entry is written but nothing reads it | never by itself | not detectable: `svc.autostart` reports PASS for the entry, not for a session that runs it. Start `corvinos-serve` from your init system or use a systemd-enabled image. |

Repairs (`./install.sh`, `./install.sh --repair`): when the systemd user manager is not running at all (su, cron, ssh without a PAM session; `XDG_RUNTIME_DIR` is set) the install enables linger first, which starts the manager, and waits up to 15 s for it; `loginctl enable-linger <user>` (if polkit refuses, the command with `sudo` is printed and the run ends with exit 3 "AUTOSTART NOT REGISTERED"), `systemctl --user enable corvin-webui.service`, rewrite of the XDG entry; a unit without `[Install]` or a missing unit is re-registered by `corvin-install --yes`. Every file about to be replaced is copied to `$XDG_STATE_HOME/corvinos/backups/<ts>-<pid>/` first. Bridge/adapter units (`corvin-voice-bridge-*`) are reported (`svc.bridge_enabled`, WARN) and never forced, because `bridge stop` disables them on purpose; foreign units are never touched.

`update.sh` keeps it: it re-registers a missing unit, and turns linger on when it is off. `uninstall.sh` removes the unit, `default.target.wants` links and the XDG entry (only the file carrying `X-Corvin-Managed=install.sh`).

Evidence: `tests/test_install_autostart.py` runs the real `install.sh` against a stateful systemd/loginctl stub (unit present but disabled, `static` unit, linger off, missing unit, XDG entry missing/stale, foreign and bridge units untouched, a healthy install untouched, `corvin diagnose install` reaching the same lines). Container scenarios `linger_off`, `webui_unit_without_install_section`, `webui_disabled`, `unit_deleted` in `tests/e2e/fresh_system/chaos/` (real systemd). NOT verified: a real reboot (that systemd starts the unit at boot without a login), XDG autostart in a real desktop session.

## What the installer needs (hard limits)

| Requirement | Why | If it is missing |
|---|---|---|
| glibc >= 2.28 (not musl) | `onnxruntime` (via `piper-tts`) ships only `manylinux_2_28` wheels | `install_preflight.sh` stops before any download and names the cause |
| x86_64 or aarch64 | Python wheels and the Node.js build | preflight stops |
| `tar`, `gzip` | uv installer, Node.js archive | preflight names the distro install command |
| `curl` or `wget` | downloads | on apt systems root / `sudo -n` installs curl; otherwise a message with the command for apt, dnf, apk, pacman, zypper |
| a writable `$HOME` (or `XDG_STATE_HOME`) | uv in `~/.local/bin`, lock and log in `~/.local/state/corvinos` | preflight stops |
| `bash` | `ensure-node.sh`, `install_repair.sh`, `setup.sh` | skipped with a note (Node then comes from the system) |

The installer never runs a package manager on its own except the pre-existing apt path for a missing
curl (root or passwordless sudo). Optional system tools (`jq`, `espeak-ng`, ...) are installed by
`corvin-install` only with root or `sudo -n`; otherwise the command is printed.

## Matrix

Result codes: pass = run 1 + verify + (where stated) run 2 green; partial = what was reached is stated;
not run = reason given.

| Cell | Result | Evidence / cause / fix |
|---|---|---|
| ubuntu:24.04, plain container, user without sudo | pass (run 1, verify, run 2) | Chromium step fails on missing `libatomic.so.1` (Playwright driver); now prints `sudo apt-get install libatomic1` (`browser.py::_driver_lib_remedy`). Agent browsing stays off until installed. |
| ubuntu:22.04, started as `sh install.sh` (dash) | pass (run 1 + verify); run 2 not completed (disk guard) | dash works for the whole script |
| debian:12-slim | partial: run 1 exit 0; verify/run 2 not confirmed (session interrupted) | no python3 on the image: the proof uses the uv Python |
| fedora:41, as root | pass (run 1 + verify); run 2 interrupted by the disk limit | Playwright needs `libatomic` (hint prints `sudo dnf install libatomic`); no systemd user bus (expected in a container) |
| rockylinux:9 (glibc 2.34, Python 3.9 system), user without sudo | partial: all phases up to "Starting CorvinOS console server" passed (uv, Node, repair check, `uv tool install`, `corvin-install`, SPA build); run 1 killed by the 12 GB disk guard before the console proof, no verify, no run 2 | first attempt exposed a real defect: without `git` (or from a ZIP) the repair check aborted the install - fixed in `install_repair.sh`. The runner's dnf prerequisites need `--allowerasing` (curl-minimal conflict). |
| alpine:3.20 | fails by design, in 1 s with a clear message | musl: `onnxruntime` has no musllinux wheel at all (`uv`: "no wheels with a matching platform tag musllinux_1_2_x86_64"). Nothing on our side can fix it. `./install.sh` on Alpine prints a bare "No such file" because the shebang is `#!/bin/bash` and Alpine has no bash: use `sh install.sh` (then the preflight message appears). |
| archlinux, opensuse, almalinux:9, debian:13, ubuntu 24.04 + sudo, fedora:42 | not run | disk (shared host fell to 11-15 GB free several times; runs were killed by the 12 GB guard) |
| aarch64 (`--platform linux/arm64`) | not run | no qemu-user binfmt emulator registered on the host (`tonistiigi/binfmt` lists only amd64/386); not faked |

### Environment variants (ubuntu:24.04)

| Variant | Result | Evidence |
|---|---|---|
| no curl, no wget, no sudo | pass | `Error: curl or wget is still not available` + commands for apt/dnf/apk/pacman/zypper (before: silent exit under `set -e` when `sudo`/apt failed) |
| wget only | pass up to the Node download | uv installer and Node download run through wget |
| no `tar` | pass | preflight: `required tool not found: tar - sudo apt-get install tar` |
| read-only / unwritable HOME | pass | preflight: `HOME is not writable` |
| noexec `/tmp` (tmpfs) | pass up to `uv tool install` and the start of provisioning | uv installer is run as `sh file`, builds work |
| ZIP download without `.git` | pass up to provisioning | repair check no longer aborts (`install_repair.sh`) |
| CRLF scripts after a bad autocrlf checkout | fails, cannot be fixed inside the script | `./install.sh` -> "No such file or directory" (the kernel cannot find `/bin/bash\r`). `.gitattributes` pins LF for every text file; repair with `git config core.autocrlf false && git rm --cached -r . && git reset --hard`, or `sed -i 's/\r$//' install.sh scripts/*.sh`. |
| proxy / corporate CA | fast tests only | `install_netenv.sh` maps SSL_CERT_FILE / REQUESTS_CA_BUNDLE to CURL_CA_BUNDLE, GIT_SSL_CAINFO, NODE_EXTRA_CA_CERTS and mirrors upper/lower-case proxy variables, adds localhost to NO_PROXY; no live TLS-inspecting proxy was run |
| symlinked `install.sh` | fixed, logic reviewed; no container proof | `install.sh` resolves the link with `readlink` before looking for the checkout |
| IPv6-only / broken AAAA, non-UTF-8 locale, umask 077/002, path with spaces or non-ASCII, TMPDIR on a small tmpfs, shallow clone, detached HEAD, read-only checkout, upgrade from an older install, leftover of the operator rename | not run | disk; the code paths were reviewed: all downloads now use `--connect-timeout 20`, paths are quoted |

## Known not to work

- Alpine and every other musl distribution (Void-musl, Chimera): no `onnxruntime` wheel.
- glibc older than 2.28 (CentOS 7, Ubuntu 18.04, Debian 9): no wheel; the preflight says so.
- 32-bit and non x86_64/aarch64 CPUs (armv7, riscv64, ppc64le, s390x).
- `./install.sh` on a system without `/bin/bash`: the kernel reports "No such file or directory" before
  the script can explain; run `sh install.sh`.
- Agent browsing (Playwright Chromium) needs system libraries a minimal image lacks (libatomic, libglib,
  libnss3 ...); the install succeeds without it and prints the command.

## Notes for maintainers

- Keep `install.sh` additions small: the preflight is one call, the network environment one `.`.
  Logic lives in `scripts/install_preflight.sh` and `scripts/install_netenv.sh` (POSIX sh, tested under
  dash, busybox ash and bash).
- `UV_NATIVE_TLS` is deprecated in uv 0.12 (`UV_SYSTEM_CERTS` replaces it); every run prints a warning.
  Not changed here because older uv binaries on a user's PATH only know the old name.

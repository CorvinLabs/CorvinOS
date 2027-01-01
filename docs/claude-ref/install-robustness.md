# Install robustness: `--check`, convergence, `--repair`

Scope: the contract below holds on every system. `install.sh` serves Linux (systemd user units) and macOS (launchd); Windows has its own installer `install.ps1` with `-Check` / `-Repair` and the same vocabulary. Decision record: ADR-2347 (Corvin-Knowledge, `corvin_decisions/decisions/ADR-2347-installer-self-healing-contract-read-only-check-convergent.md`, uid `01M9VFN9N2YW7AEXFG2P9PGJ6S`; should the number change when branches merge, `kb show` resolves the uid and the former id).

## Contract

| Command | Behaviour |
|---|---|
| `./install.sh --check` | READ-ONLY. One line per check: `[PASS\|FAIL\|WARN\|SKIP] <id>: <finding>`; a FAIL line ends `-> repair: <action>`. Last line `check: P passed, F failed, W warnings -> exit N`. Takes no lock, creates no directory, downloads nothing. Works with no venv and no system Python (POSIX sh; HTTP checks use curl/wget, `verify_install.py` only when a Python exists). |
| `./install.sh` | Convergent. Takes the lock, runs the same checks quietly, skips healthy phases, repairs failed ones, prints `Repaired: ...` or `Nothing needed repair; nothing was changed.`, ends with the `verify_install.py` proof. Safe to run any number of times, after any interruption. |
| `./install.sh --repair` | As above, plus: rebuilds from scratch what is unhealthy (frontend build caches dropped, `corvin-install --yes` re-run whenever a check failed), `sudo -n chown` for foreign-owned runtime files when sudo needs no password. Backups first. |

Exit codes of `--check`: `0` healthy (WARN allowed), `1` at least one FAIL, `2` cannot decide (HOME unset, not a checkout).
`corvin diagnose` runs `install.sh --check` (Windows: `install.ps1 -Check`); there is no second doctor.

## Checks (`scripts/install_check.sh`, sourced by install.sh)

`env.user` (root on a user-owned checkout is refused unless `CORVIN_ALLOW_ROOT=1`), `env.writable`, `env.state_dir`, `env.lock` (stale = WARN, live = WARN), `env.disk`, `uv.binary`, `tool.env`, `tool.python` (dangling interpreter), `tool.editable` (receipt and import path point at THIS checkout), `tool.entrypoints`, `node.runtime` (runs, pinned version, npm), `spa.dist` (index.html AND the entry bundle on disk), `home.owner`, `home.writable`, `home.tenant_yaml` (mode 600), `audit.chain` (report only), `svc.webui_unit` (ExecStart exists, CORVIN_HOME matches), `svc.webui_enabled` (enabled AND `WantedBy=default.target`; a `static` unit is a FAIL), `svc.linger`, `svc.autostart` (no systemd user session: the XDG login entry), `svc.launchd_plist` / `svc.launchd_enabled` / `svc.launchd_loaded` (macOS), `svc.bridge_enabled` (report only), `svc.webui_active` (a tripwire refusal is reported, never "repaired"), `svc.watchdog_*`, `svc.duplicates`, `port.8765` (foreign listener = FAIL, never killed), `http.console/bundle/healthz`, `shell.rc_dupes` (report only), `verify.proof`, `provision.complete` (marker `<CORVIN_HOME>/.install-complete`, adopted silently for installs made by older installers once everything else passes).

## Repair safety

* Tool environment: moved aside (`corvinos.aside-*`), rebuilt in place, aside deleted only on success; failure (network, full disk, kill) restores it. Leftover asides are recovered by the next run.
* Console frontend: built into `dist.next`, swapped in; a failed build keeps the old `dist/`.
* Node.js: staged beside the final location, proven to run, then two renames.
* Console frontend also rebuilt when its sources are newer than `dist/` (`ck_spa`, `install.ps1` `Test-SpaStale`): a kept older build lacks new pages, so a plugin is registered but its page opens nothing.
* A running update is recognised from outside: the systemd unit on Linux, the setup lock's pid on macOS and Windows (`update_manager._isolated_run_active`). The updater restarts the console mid-run; without this the new process reported the run as failed.
* No network while something must be downloaded: refused up front, nothing changed.
* Backups of unit files, `tenant.corvin.yaml`, `<CORVIN_HOME>/config`, `~/.config/corvin-voice/*.json|*.env` under `$XDG_STATE_HOME/corvinos/backups/<ts>-<pid>/` (mode 700, newest 5 kept) before `corvin-install` rewrites them.

* A console started by hand or from the IDE (`corvin_console.standalone` on port 8765) is stopped before `install.sh` or `update.sh` restarts the service: it would keep the port, and the old code would go on answering.

## Never touched

Audit chain (`tenants/*/global/forge/audit.jsonl*`), session ledgers, tenants and all user data. A truncated chain or a tripwire-refused boot is REPORTED (`NEED_MANUAL`); no flag, no env var changes that. Permission repair touches modes/owner only, never content. Foreign processes (port 8765) are never killed.

## Autostart: always on (ADR-2350)

CorvinOS must come back by itself on every system; the installer has no switch to turn that off (`--autostart` is accepted and does nothing). `--check` / `-Check` detects a broken registration, the convergent run and `--repair` / `-Repair` fix it, and `install.sh` ends with a proof (the same checks again; "AUTOSTART NOT REGISTERED (<ids>)" and exit 3 when something is still wrong).

| System | Mechanism | Starts at | Checks | Repair |
|---|---|---|---|---|
| Linux with a systemd user session | user unit `corvin-webui.service`, `WantedBy=default.target`, enabled; `loginctl enable-linger` | boot, before any login | `svc.webui_unit`, `svc.webui_enabled`, `svc.linger` | `systemctl --user enable`, `loginctl enable-linger` (needs no re-provisioning); a unit without `[Install]` or missing is rewritten by `corvin-install --yes` (old file backed up) |
| Linux without one (container, WSL1, other init) | `~/.config/autostart/corvin-webui.desktop` (XDG; marker `X-Corvin-Managed=install.sh`) | login of a desktop session | `svc.autostart` (exists, equals what this install would write, binary exists) | written/rewritten by `install.sh` (old file backed up) |
| macOS | LaunchAgent `com.corvin.webui` with `RunAtLoad` + `KeepAlive` | login | `svc.launchd_plist`, `svc.launchd_enabled` (not on `launchctl print-disabled`), `svc.launchd_loaded` | `launchctl enable`, `bootstrap`; a missing or incomplete plist is rewritten by `corvin-install --yes` (old file backed up) |
| Windows | Scheduled Task `\CorvinOS\CorvinOS-AutoRestart` at logon, hidden launcher; fallback: `...\Startup\CorvinOS-Autostart.vbs` | logon | `svc.autostart` (task present, not Disabled, has an enabled trigger, launcher current; missing task = FAIL) | `install.ps1` / `-Repair` re-register (launcher backed up); Startup-folder launcher when policy blocks the task, removed again once the task works |

Not repaired on purpose: bridge and adapter units (`corvin-voice-bridge-*`) are the operator's (`bridge stop` disables them); `svc.bridge_enabled` only reports. Units and entries not named `corvin-*` are never touched. An operator who disables the console unit by hand gets it enabled again by the next install run; to remove CorvinOS use `uninstall.sh` / `uninstall.ps1`, which remove the entries too.

## Chaos harness

`tests/e2e/fresh_system/chaos/` (opt-in, `CORVIN_CHAOS_E2E=1`, README there): breaks a real install in a systemd container, asserts detect, repair, recovery, data byte-identity and idempotency (fingerprint, rc lines, units, console pid). Offline tests: `tests/test_install_check_contract.py`.

## IDE plugins

After the console proof both installers run `scripts/install_ide_plugins.{sh,ps1}`: the CorvinOS chat plugin goes into every VS Code family editor (`code`, `code-insiders`, `codium`, `cursor`, `windsurf`) and into PyCharm, from their stores. Present plugins are left alone, a missing or broken IDE never fails the install, each install call is time-limited. Opt out: `--no-ide-plugins` / `-NoIdePlugins` / `CORVIN_NO_IDE_PLUGINS=1`. Skipped under `sudo` on Linux and macOS. `--check` never runs it. Tests: `tests/test_install_ide_plugins.py` (the PowerShell script is not executed by any test).

## Known limits

`--check` verifies the audit chain only structurally (last record); the full hash walk is the boot tripwire's. A failed `corvin-install` provisioning step (e.g. Chromium download) is a warning, not a repair trigger, once the marker exists.

## One vocabulary on every system

A check line is `[PASS|FAIL|WARN|SKIP] <group.id>: <finding> [-> repair: <action>]` and the summary line is `check: P passed, F failed, W warnings -> exit N` on Linux, macOS and Windows alike. The ids share their groups; a few exist on one system only because the thing they look at does:

| Group | Linux / macOS (`scripts/install_check.sh`) | Windows (`install.ps1 -Check`) |
|---|---|---|
| `env.*` | `env.user`, `env.writable`, `env.state_dir`, `env.lock`, `env.disk` | `env.lock`, `env.execution_policy`, `env.long_paths` |
| `home.*` | `home.owner`, `home.perms`, `home.tenant_yaml`, `home.writable` | `home.dir` |
| `uv.*` | `uv.binary` | `uv.binary` |
| `tool.*` | `tool.env`, `tool.python`, `tool.editable`, `tool.entrypoints` | `tool.env`, `tool.editable`, `tool.entrypoints` |
| `node.*` | `node.runtime` | `node.runtime` |
| `spa.*` | `spa.dist` | `spa.dist` |
| `svc.*` | systemd units, `svc.linger`, XDG `svc.autostart`, `svc.launchd_*` | `svc.autostart` (scheduled task, its launcher, the Startup-folder fallback) |
| `http.*`, `port.*` | `http.healthz`, `http.console`, `http.bundle`, `port.*` | `http.healthz` |
| `shell.*` | `shell.rc_dupes` | `shell.path` |
| `audit.*`, `provision.*`, `verify.*` | chain (structural), provisioning marker, the HTTP proof | (not on Windows) |

Per-system pages: [Linux distributions](install-platforms-linux.md), [macOS](install-platforms-macos.md), [Windows](install-platforms-windows.md): what was tested how, and what could only be checked by reading.

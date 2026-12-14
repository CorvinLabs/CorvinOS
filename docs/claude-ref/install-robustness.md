# Install robustness: `--check`, convergence, `--repair`

Scope: the contract below holds on every system. `install.sh` serves Linux (systemd user units) and macOS (launchd); Windows has its own installer `install.ps1` with `-Check` / `-Repair` and the same vocabulary. Decision record: ADR-2344 (Corvin-Knowledge, `corvin_decisions/decisions/ADR-2344-installer-self-healing-contract-read-only-check-convergent.md`, uid `01M9V8WXYQFA1VKKM6C8XBQMCZ`; should the number change when branches merge, `kb show` resolves the uid and the former id).

## Contract

| Command | Behaviour |
|---|---|
| `./install.sh --check` | READ-ONLY. One line per check: `[PASS\|FAIL\|WARN\|SKIP] <id>: <finding>`; a FAIL line ends `-> repair: <action>`. Last line `check: P passed, F failed, W warnings -> exit N`. Takes no lock, creates no directory, downloads nothing. Works with no venv and no system Python (POSIX sh; HTTP checks use curl/wget, `verify_install.py` only when a Python exists). |
| `./install.sh` | Convergent. Takes the lock, runs the same checks quietly, skips healthy phases, repairs failed ones, prints `Repaired: ...` or `Nothing needed repair; nothing was changed.`, ends with the `verify_install.py` proof. Safe to run any number of times, after any interruption. |
| `./install.sh --repair` | As above, plus: rebuilds from scratch what is unhealthy (frontend build caches dropped, `corvin-install --yes` re-run whenever a check failed), `sudo -n chown` for foreign-owned runtime files when sudo needs no password. Backups first. |

Exit codes of `--check`: `0` healthy (WARN allowed), `1` at least one FAIL, `2` cannot decide (HOME unset, not a checkout).
`corvin diagnose` runs `install.sh --check` (Windows: `install.ps1 -Check`); there is no second doctor.

## Checks (`scripts/install_check.sh`, sourced by install.sh)

`env.user` (root on a user-owned checkout is refused unless `CORVIN_ALLOW_ROOT=1`), `env.writable`, `env.state_dir`, `env.lock` (stale = WARN, live = WARN), `env.disk`, `uv.binary`, `tool.env`, `tool.python` (dangling interpreter), `tool.editable` (receipt and import path point at THIS checkout), `tool.entrypoints`, `node.runtime` (runs, pinned version, npm), `spa.dist` (index.html AND the entry bundle on disk), `home.owner`, `home.writable`, `home.tenant_yaml` (mode 600), `audit.chain` (report only), `svc.webui_unit` (ExecStart exists, CORVIN_HOME matches), `svc.webui_enabled`, `svc.webui_active` (a tripwire refusal is reported, never "repaired"), `svc.watchdog_*`, `svc.duplicates`, `port.8765` (foreign listener = FAIL, never killed), `http.console/bundle/healthz`, `shell.rc_dupes` (report only), `verify.proof`, `provision.complete` (marker `<CORVIN_HOME>/.install-complete`, adopted silently for installs made by older installers once everything else passes).

## Repair safety

* Tool environment: moved aside (`corvinos.aside-*`), rebuilt in place, aside deleted only on success; failure (network, full disk, kill) restores it. Leftover asides are recovered by the next run.
* Console frontend: built into `dist.next`, swapped in; a failed build keeps the old `dist/`.
* Node.js: staged beside the final location, proven to run, then two renames.
* No network while something must be downloaded: refused up front, nothing changed.
* Backups of unit files, `tenant.corvin.yaml`, `<CORVIN_HOME>/config`, `~/.config/corvin-voice/*.json|*.env` under `$XDG_STATE_HOME/corvinos/backups/<ts>-<pid>/` (mode 700, newest 5 kept) before `corvin-install` rewrites them.

## Never touched

Audit chain (`tenants/*/global/forge/audit.jsonl*`), session ledgers, tenants and all user data. A truncated chain or a tripwire-refused boot is REPORTED (`NEED_MANUAL`); no flag, no env var changes that. Permission repair touches modes/owner only, never content. Foreign processes (port 8765) are never killed.

## Chaos harness

`tests/e2e/fresh_system/chaos/` (opt-in, `CORVIN_CHAOS_E2E=1`, README there): breaks a real install in a systemd container, asserts detect, repair, recovery, data byte-identity and idempotency (fingerprint, rc lines, units, console pid). Offline tests: `tests/test_install_check_contract.py`.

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
| `svc.*` | systemd units / launchd | `svc.autostart` (scheduled task and its launcher) |
| `http.*`, `port.*` | `http.healthz`, `http.console`, `http.bundle`, `port.*` | `http.healthz` |
| `shell.*` | `shell.rc_dupes` | `shell.path` |
| `audit.*`, `provision.*`, `verify.*` | chain (structural), provisioning marker, the HTTP proof | (not on Windows) |

Per-system pages: [Linux distributions](install-platforms-linux.md), [macOS](install-platforms-macos.md), [Windows](install-platforms-windows.md): what was tested how, and what could only be checked by reading.

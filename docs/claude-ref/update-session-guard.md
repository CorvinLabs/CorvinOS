# Auto-update session guard

An AUTOMATIC console update waits until every session has ended. It never stashes local work
and never runs from a sandbox console. A manual update is unchanged.

Code: `core/console/corvin_console/update_manager.py` (`auto_update_on_start`, `auto_update_blocker`).
Tests: `core/console/tests/test_update_session_guard.py`.

## Why it exists (incident 2026-12-29)

A Playwright test console was started with an empty `CORVIN_HOME` and a redirected `HOME`, but with
the live checkout on `PYTHONPATH`. It could not see the operator's `auto_update: false`
(`~/.config/corvin-launcher/config.json`), so 60 s after its start it auto-updated the shared checkout:

* the updater (`update.ps1`) stopped 13 console processes, which closed the IDE windows,
* it stashed the session's uncommitted edits (`corvin-update autostash`) and could not re-apply them
  against the new commits, so the working tree looked reverted,
* chats stayed on disk, but the open windows and the work in progress looked lost.

## What the guard checks

`auto_update_blocker(src)` returns the first reason that applies, or `None` when the update may run.

| Verdict | Condition | Effect |
|---|---|---|
| `isolated-home` | `CORVIN_HOME` is the system temp directory or below it (test or fresh-install sandbox) | returns at once, not even a `git fetch` on the shared checkout |
| `local-changes` | `git status --porcelain --untracked-files=no` is not empty, or git failed | waits; the automatic path never stashes |
| `session-active` | a session file was written within `AUTO_UPDATE_IDLE_S` (30 min) | waits |

Session files that count (newest `mtime`, stat only, at most `_ACTIVITY_MAX_FILES` = 5000 per check):

* `tenants/*/global/web_chat/sessions/*` and `tenants/*/session_ledger/*/*/*` under `CORVIN_HOME`,
  `~/.corvin` and `<checkout>/.corvin`,
* `~/.claude/projects/*/*.jsonl` (every Claude Code turn appends there, interactive sessions too).

## Behaviour while it waits

* It re-checks every `AUTO_UPDATE_POLL_S` (5 min) and runs the blocker in `asyncio.to_thread`,
  so the event loop stays free.
* The first deferral per reason is audited as `settings.update_deferred` (`target_id` = the reason).
  A repeat of the same reason is not audited again.
* Switching auto-update off while it waits ends the wait; `auto_update_on_start` returns `disabled`.
* The same remote commit is still attempted only once (`last_auto_target`).
* Return values: `disabled | no-updater | up-to-date | already-tried | check-failed | busy | isolated-home | started`.

## Switching auto-update on or off

The flag is `auto_update` in `~/.config/corvin-launcher/config.json`. The Console setting
(Settings, General, auto-update) and the VS Code setting `corvinos.console.autoUpdate` write the same file.

```json
{ "auto_update": false }
```

It was switched off on 2026-12-29 on this machine until the guard was merged into `main`.
Switch it back on after the merge.

## Limits

* A session that is open but idle for more than 30 minutes does not block the update.
* The guard covers the update the console starts by itself. Another process that runs `update.ps1`
  or `update.sh` directly is not covered; the updater's own stash handling still applies there.
* If a stash remains after an update: `git stash list`, then `git stash apply <sha>`
  (the updater prints the sha). The change was not lost.
* Files that Git does not track (new files) are not stashed and stay in place.

## Test it

```bash
PYTHONPATH="core/console;." python -m pytest core/console/tests/test_update_session_guard.py -q
```

The seven tests use real git repositories (origin + checkout): idle machine updates, an active session
defers until it ends, local changes are never stashed, a sandbox home never updates, the operator home is not
treated as a sandbox, the scan is bounded, and the lifespan hook passes the live setting to the guard.

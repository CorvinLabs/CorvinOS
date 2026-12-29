# Tenant Backup & Restore (ADR-2362, Corvin-Knowledge)

> Originally drafted as `ADR-0001` in this tenant's local KB, then ported and
> renumbered to `ADR-2362` once this install's Tasks board / Knowledge Graph
> were bound to the external `Corvin-Knowledge` repo. Every reference below
> uses the current id — a mention scan over the code found the old
> "ADR-0001 (local KB)" wording still in several comments, which a
> knowledge-base mention scanner reads as a bare id and binds it to whatever
> unrelated entity happens to hold that id in the NOW-bound external corpus
> (which has its own, different ADR-0001) — confusing, not merely stale.

**Status:** live. Backend: `core/console/corvin_console/routes/tenant_backup.py`
(mounted at `/v1/console/tenant-backup/*`). Frontend: Settings → "Backup & Restore"
(`core/console/corvin_console/web-next/src/pages/tenant-backup.tsx`).

## Why this exists

2026-12-18: the live tenant got wiped and reinstalled. The only restore path was a
hand-maintained shell script (`restore-tenant.sh` in the operator's own backup repo,
`veegee82/tenant-shumway`) that Claude Code itself could not run — the project's
`path_gate` hook fail-closes on any write into the live tenant tree, by design, and
correctly so: it cannot tell a legitimate restore from an accident. This feature is
the console-side answer: a human can trigger the same restore from the UI without
needing to remember the right shell commands under pressure, and the backend runs
natively in the console's own process — which is NOT behind the Claude-Code-specific
path_gate hook.

A full restore leaves a directory alone that the backup does not contain at all (a backup from before that directory
was added to `_TENANT_DIRS` says nothing about it). `canvases/` is part of the backup since 2026-12-29.

## Two capabilities, two risk levels

| | Backup | Restore |
|---|---|---|
| Direction | live tenant → git repo | git repo → live tenant |
| Risk | additive only | overwrites live data |
| Auth | session + CSRF | session + CSRF + re-auth (`verify_reauth`) + `confirm: true` |
| Automatable | yes | no — console UI requires typing `RESTORE` |

**Restart is a THIRD, separate action** (`POST /restart-service`), never bundled into
restore. This console *is* the process serving the request, and a child of this same
service runs the Claude Code session that may have just prepared the restore — an
implicit self-kill as a side effect of a *different* button is exactly the failure
mode this split avoids. Restoring files live (without restarting) is safe for every
directory in scope; the operator restarts when ready.

## Directory scope

Kept IDENTICAL to `restore-tenant.sh`'s list in the backup repo — the CLI tool and
this panel must never silently diverge on "what counts as tenant data":

```
global, voice, cowork, datasource_connections, plugins, sessions, packages,
forge, skill-forge, session_ledger, learning, knowledge, projects, workflows,
skills, compute
```

Update both lists together if this ever changes.

## What never moves

`global/forge/audit.jsonl` (the live hash chain, resolved via the canonical
`forge.paths.tenant_audit_chain()` — never a hand-typed path) and its `.lock`
sibling are excluded from every backup and every restore, in either mode,
unconditionally. The exclusion is depth-aware (`_mirror_tree()` recurses and checks
the FULL relative path at every level, not just top-level directory names) — an
earlier version only checked top-level names and missed `global/forge/audit.jsonl`
entirely, which both copied the live chain into the backup repo AND, on a full
restore, overwrote the live chain with a stale cached copy. Caught by
`core/console/tests/test_tenant_backup_e2e.py::test_every_mutation_is_audited_on_the_tenant_chain`
(the audit writer's own tail-mismatch detector fired immediately).

## Safety mechanics

- **Repo URL allowlist:** `PUT /config` accepts only an exact
  `https://github.com/<owner>/<repo>[.git]` URL. `git` treats its "URL" argument as
  a possible command (`ext::sh -c ...`, `fd::N`, a leading `-` turning into an
  option) — an operator-supplied string reaches a real `git clone`/`fetch`
  subprocess call, so this allowlist is the only thing standing between a config
  field and command execution. Never relax it to accept SSH URLs or other hosts
  without a second look.
- **Pre-restore snapshot:** every restore tars the current state of every in-scope
  directory to `<corvin_home>/tenant_backup_state/<tenant>/snapshots/` BEFORE
  touching anything live.
- **Merge vs. full:** merge (default) only adds/updates — nothing live-only is ever
  removed. Full mirrors the backup exactly, removing live-only extras. The confirm
  phrase (`RESTORE`, typed in the UI) and `confirm: true` (API) are required either
  way.
- **State lives OUTSIDE the tenant tree:** config/git-cache/snapshots live under
  `<corvin_home>/tenant_backup_state/<tenant>/`, never under `tenant_home()`. The
  cache used to live under `global/tenant_backup/repo_cache/` — but `global/` is
  itself one of the mirrored directories, so the cache copied itself into itself on
  every backup (`global/tenant_backup/repo_cache/global/tenant_backup/repo_cache/...`
  until the path-length limit aborted the git command). Never put this feature's own
  bookkeeping inside a directory it also mirrors.

## Audit events

Registered in `core/console/corvin_console/audit.py`'s `_ALLOWED_FIELDS` (folded
into the core writer's allowlist via `register_event_allowlist` at import,
`_register_console_allowlists()`): `tenant_backup.config_updated`,
`.backup_started`, `.backup_completed`, `.backup_failed`, `.restore_started`,
`.restore_snapshot_created`, `.restore_completed`, `.restore_failed`,
`.restart_requested`. Never a raw filesystem path in a record — the snapshot's
epoch (also in its filename) is enough to locate it from an operator session.

## Tests

`core/console/tests/test_tenant_backup_e2e.py` — real HTTP through the real router
(`TestClient`), a real local git remote (`git init --bare`), real files under a
sandboxed `CORVIN_HOME`. Covers: repo-URL injection attempts refused, unauthenticated
access refused, a full backup→wipe→restore round trip (merge keeps live-only extras,
full removes them), missing confirm/wrong re-auth refused, every mutation audited,
the live chain never reaches the remote and never gets overwritten.

## Related

- Backup repo tooling fix (same incident): `veegee82/tenant-shumway`
  `sync-tenant.sh` / `restore-tenant.sh` (commit `fc1c0e6`) — resolves the real
  `CORVIN_HOME` from the live `corvin-webui.service` instead of guessing, syncs
  the same directory list.
- Session memory: `tenant-shumway-restore-procedure` (operator's Claude Code memory)
  — which `.corvin` home is real vs. a CorvinOS dev/test sandbox that must never be
  merged in.

# Task-Tracking SSOT + the Tasks panel

Work items — initiatives, epics, stories, tasks, subtasks, issues, proposals —
live in ONE per-tenant store. The console's **Tasks** panel (`/app/initiatives`,
sidebar below Learnings) renders it. ADR-2051 (model), amended by **ADR-2056**
(storage, kinds, console surface, cutover) and **ADR-2060** (host activity:
agent sessions, commits, ADR-derived items kept current by a sync). Diagram:
[`docs/diagrams/task-tracking-ssot-flow.svg`](../diagrams/task-tracking-ssot-flow.svg).

## Where things live

| Piece | Path |
|---|---|
| Store (SQLite, WAL, `0o600`, dir `0o700`) | `<CORVIN_HOME>/tenants/<tid>/global/task_tracking/tasks.db` |
| Schema + connection + per-tenant writer lock | `core/task_tracking/store.py` |
| Vocabularies + request models (Pydantic v2) | `core/task_tracking/models.py` |
| Reads (derived rollups) + audited mutations | `core/task_tracking/service.py` |
| Console routes `/v1/console/task-tracking/*` | `core/console/corvin_console/routes/task_tracking.py` |
| KB projector (heal → export → apply → index, every 2 s) | `core/console/corvin_console/kb_projection.py` + `core/task_tracking/projection.py` |
| Host activity readers (Claude Code sessions, git) | `core/console/corvin_console/host_activity.py` |
| Git/ADR sync writer (CLI, timer every 5 min) | `core/console/corvin_console/task_tracking_git_sync.py`, `systemd/corvin-task-tracking-sync.{service,timer}` |
| Panel | `web-next/src/pages/tasks/` (encodings in `encodings.ts`) |
| API client | `web-next/src/lib/api/task-tracking.ts` |

On this host the console runs with `CORVIN_HOME=/home/shumway/projects/CorvinOS/.corvin`.

## Model

`kind` and where it may sit (`models.PARENT_RULES`, mirrored in `encodings.ts`):

| kind | allowed parent |
|---|---|
| initiative | none |
| epic | initiative |
| story | initiative, epic |
| task | none, initiative, epic, story, issue, proposal |
| issue / proposal | none, initiative, epic, story |
| subtask | epic, story, task, issue, proposal |

`status` ∈ open · in_progress · blocked · complete · archived. `priority` ∈
critical · high · medium · low. `approval_state` ∈ none · suggested · pending ·
approved · rejected (gates: pending → Go = approved / No-go = rejected).
`category` is a free token (`gate`, `precondition`, `checkpoint`, `criterion`, …).
A create/PATCH may only set `approval_state` to none · suggested · pending;
**approved / rejected only through `POST …/decision`** (event
`decision_recorded`), and a `gate`'s status follows its decision (Go →
complete, No-go → blocked, Reset → open). `checkpoint` is a date marker: never
overdue and not in the KPI counts. Dependencies accept `depends_on` · `related`
· `duplicates` (model "A blocks B" as "B depends_on A").
Cycles (parent and `depends_on`) are refused. Soft delete cascades; restore
brings back exactly the cascade (`cascading_delete_id`) and refuses while the
parent is still deleted or when the hierarchy rules no longer allow it.

Derived on every read, never stored: `overdue` (a bare-date deadline means the
end of that day, UTC), `waiting_on` (open `depends_on` targets), `child_ids`,
`rollup` = {progress = mean of non-archived leaves, descendants, counts by
status, overdue}, and the KPI `summary` (counts only work kinds — task, subtask,
issue, proposal; initiatives/epics/stories are containers).

## Audit-first

Every mutation is one SQLite transaction: apply → append a `task_item.*`
record to `tenant_audit_chain(tid)` → insert the local reference row → COMMIT.
A chain write that fails rolls everything back and the route answers **503**.
Chain records carry ids, enums and changed field NAMES only — never a title,
description, assignee or run reference (`_EVENT_ALLOWLIST` enforces it). The
local `events` table keeps the full delta + the chain hash for the History
section; it is a reference copy, not the source of truth (the 200 MB chain is
never scanned per request).

Events: `task_item.created · updated · deleted · restored · decision_recorded ·
dependency_added · dependency_removed · run_linked · run_unlinked · imported ·
rolled_back`.

**A chain record is permanent, a row is not.** If a transaction rolls back
after it already appended records (a later chain write failed mid-import, the
commit failed), `_txn` appends `task_item.rolled_back {item_id: first, count,
error_class}` so the chain never claims a change the store does not hold.
The prefix is not `task.` because `task.spawn_*` already names runtime spawns.

## API (`/v1/console/task-tracking`, tenant = session)

| Method | Path | Notes |
|---|---|---|
| GET | `/items[?include_deleted=true]` | items + rollups + evidence + live runs (`live_runs`, `running_runs`, `live_run_titles`) + `summary` + `import_available` |
| GET | `/summary` | KPI counts |
| GET | `/items/{id}` | item, ancestors, children, depends_on, required_by, runs (resolved), history |
| POST | `/items` | CSRF; 201 |
| PATCH | `/items/{id}` | CSRF; body carries the `version` it read → **409** `{message, current}` on mismatch; `null` clears a nullable field |
| POST | `/items/{id}/delete` · `/restore` | CSRF |
| POST | `/items/{id}/decision` | `{decision: pending\|approved\|rejected, version}` |
| POST / DELETE | `/items/{id}/dependencies[/{dep}]` | cycle-checked |
| POST / DELETE | `/items/{id}/runs` | `run_type` ∈ task_sources types except `initiative` |
| POST | `/import` | **retired → 410** (2026-10-03): Loop A/B/C were imported into the KB once (`I-02..I-04`) |
| POST | `/items/{id}/kb-transition` | CSRF; `{to, reason?, dod?}` — board move of a knowledge-base task; runs `kb task` (the KB state machine) and re-projects; **409** `{message, kb_refused}` with the KB's own refusal |
| GET | `/kb/status` | projector state: `ok`/`blocked`/`diverged`/`error`/`off`, `blocking`, `failing`, `drift_total`, `human_queue` (what waits for a human: `queue[]` of `{id, kind: decision\|review\|incident, title, since, hours}`, `max_age_hours`, `paused`), `projects` (per project id: state, sha, counts, error — ADR-2316) |
| POST | `/kb/sync` | CSRF; one forced projector tick (heal → export → apply) |

## Runs are linked, not copied

Chat turns, background/A2A/ACS/gateway/forge/compute runs stay in their own stores
(`task_sources.py`; types and privacy rule: console-initiatives.md § All tasks). The panel's **Activity** view lists them read-only; "Link"
attaches one to a work item (`runs` table). Bridge chat text never enters the
store.

## Host activity: agent sessions, commits, ADR-derived items (ADR-2060)

Until 2026-09-24 nothing wrote to the store after the one-time import, so the
panel showed a frozen plan while the real work — and the Claude Code sessions
doing it — was invisible. Two run sources and one writer close that:

- **`agent`** (Activity type "Agent session") — interactive Claude Code sessions
  on this host. Live: `<claude_home>/sessions/<pid>.json` (pid checked against
  `/proc/<pid>/stat` start time; `busy` → running, `idle` → paused "waiting for
  input"). Finished: transcripts under `<claude_home>/projects/` touched in the
  last 7 days. `claude_home` = `CLAUDE_CONFIG_DIR` or `~/.claude`. **Only
  `entrypoint: cli`** — `sdk-cli` transcripts are CorvinOS's own bridge/ACS
  workers and carry other people's messages (the `chat` source covers them);
  sessions with a cwd under `CORVIN_HOME` are excluded too. Titled by the
  session's `ai-title`, never by prompt text.
- **`commit`** — non-merge commits of the console's own checkout, last 7 days;
  id `commit:<repo>:<sha12>` (fixed length — it is stored in run links).
- Both are **host-level**: shown to tenant `_default` only; any other tenant
  gets an empty source with a note.
- **Sync writer** `python -m corvin_console.task_tracking_git_sync [--dry-run]`
  (timer `corvin-task-tracking-sync.timer`, every 5 min, actor `sync:git`):
  one initiative per repository (`git:<repo>`), one task per decision record
  referenced in a commit subject in the window (`git:<repo>#ADR-NNNN`, title
  from the record's heading, `category: adr`). **Status follows the record's
  frontmatter status** (accepted/implemented/… → complete,
  rejected/superseded/… → archived, else or no file → in progress). The ADR
  checkout is `resolve_adr_root()` (`CORVIN_ADR_ROOT` → sibling `Corvin-Knowledge` →
  submodule); both naming schemes (`ADR-NNNN-slug.md`, `NNNN-slug.md`) resolve.
  **When one number is carried by more than one file**, superseded/rejected
  siblings are ignored while a live one exists, and among live siblings the one
  that is NOT done decides — two live records that disagree read as open, never
  complete; the description names every file and the one the status was read
  from. **Items whose commits left the window** keep following their record:
  each run re-reads the record for every existing `git:<repo>#ADR-*` item not in
  the plan and patches title/status/description under the same ownership rule
  (reported as `refreshed`); without this an item froze at its last in-window
  value. Every such commit is linked as a run, and so is each agent session whose
  transcript ran a `git commit` carrying that commit's subject within the
  session's lifetime.
- **Operator edits win.** Insert-only via `import_items`; fields are patched only
  while no one but `sync:git` has updated, decided, deleted or restored the item
  (`service.synced_items(..., actor=)` → `foreign_edit`). After that only new run
  links are added. A deleted item is never re-created or linked. A sync that
  changes nothing writes nothing to the chain.
- The panel shows a **Running now** strip above the work views: every live run of
  every type (chat and bridge turns, background tasks, A2A, agent sessions …) —
  running, paused or queued, never a scheduled reminder — running first;
  "Open activity" opens Activity unfiltered (ADR-2081).

## Knowledge-base projection (ADR-2205)

Initiatives, epics and tasks are authored in **Corvin-Knowledge** (`kb/initiatives`,
`kb/epics`, `kb/tasks`, Markdown + frontmatter, one immutable `uid` each). The store
holds a **projection** of them — items with `external_ref = kb:<uid>`, `category: kb`,
label `kb`. One way only: nothing reads a status back into the KB. A project KB's items
(label `prj-<id>`) are stored as `kb:<uid>@<id>`, because a duplicated project KB carries the
original's uids (REVIEW-0066 M3; `projection.store_ref`/`kb_uid`, docs/claude-ref/projects.md).

- **Projector** `corvin_console/kb_projection.py`, started by BOTH hosts
  (`corvin_console.app`, `corvin_gateway.app`), tenant `CORVIN_KB_TENANT` (default
  `_default`), KB at `CORVIN_KB_REPO`, else the sibling `Corvin-Knowledge` checkout (canonical
  home only), else — every other install — the **tenant's own KB** `<tenant_home>/knowledge`
  (ADR-2265): it exists once the standard Knowledge Graph plugin is ENABLED (boot enables it — it is a
  first-party `buildin` plugin that needs no consent); the first tick after the enable runs the plugin's `src/kb_init.py` (subprocess, minimal env) which creates
  it (git + the plugin's kb engine, audited `console.action_performed` `kb.tenant_created`),
  and once per process refreshes its engine (`kb.tenant_upgraded`). Plugin disabled → that KB
  is not read (its files stay). The thread starts at boot even with no KB, so an enable binds
  without a restart. No KB → `state: off`; `hint: enable_plugin` (+ a board banner linking the
  Marketplace) when the plugin is installed but not enabled. Every 2 s: KB changed (git HEAD or a file under `kb/{initiatives,epics,tasks}`)
  → `kb heal` (derivable fixes only, committed + audited by the KB) → `kb export` →
  `core/task_tracking/projection.apply` (upsert by `external_ref`, parent-first, actor
  `sync:kb`; unchanged items untouched). KB unchanged → `projection.diff` against the last
  export; any difference is **drift** (the store was written behind the KB's back) and is
  re-applied at once (`drift_healed`). Removed from the KB → `archived`, never deleted.
- **Fail-closed:** a KB whose `kb check` is red writes nothing but one
  `task_item.projection_blocked` record; the board shows a banner and the last
  consistent state.
- **Project knowledge bases (ADR-2316, 2026-11-08).** Besides the bound KB, every tick projects
  each project of the tenant's registry `<tenant_home>/projects/registry.json` (ADR-2315 shape
  `{"projects": [{id, path, …}]}`) whose `project.yaml` names this tenant and sets
  `features.kb: true`, and whose `docs/` is a KB (`kb/_meta/sources.yaml`). Each is its own
  **scope**: its cards carry the label `prj-<id>` (the bound KB's carry none; a KB cannot plant a
  `prj-*` label itself), and `projection.kb_items/diff/apply` only see their own scope — so one
  KB's orphan pass never archives another KB's cards. The payload carries `scope`; the audit
  records `task_item.projection_applied/_blocked` carry it too (allowlisted). Read-only on the
  project: `kb export` plus the git-ignored `kb index` (no heal, nothing committed into the user's repo), always
  run by the **bound KB's engine** with `--repo` — no code from a project directory executes. A
  red or failing project is `blocked`/`error` for its scope only; at most `MAX_PROJECT_KBS` (16)
  per tick, round-robin; skipped while `loop_health.host_saturated()`. State per project in
  `global/task_tracking/kb_projection_projects.json`, exposed as `projects` on `/kb/status`
  (without payloads). The registry WRITER is ADR-2315 (T-0351); measured pass cost with fixture
  KBs: 1 → 0.14 s, 4 → 0.43 s, 16 → 1.83 s first pass, 0.01–0.08 s unchanged. Proof:
  `tests/e2e/test_projection_scope_e2e.py`, `tests/e2e/test_project_kb_projector_e2e.py`.
  **Writes on a project card** (T-0348) go into THAT project: `/kb-transition` and `POST /items`
  (a child inherits its parent's scope; `create_item(scope=…)` for an initiative) resolve the repo
  from the card's `prj-<id>` label through the registry — never from the request — and run
  `kb task`/`kb new` there with the bound engine, then re-project that scope only
  (`sync_project`). A card whose project is no longer registered is refused (409). The audit
  records `task_item.kb_transition` and `task_item.kb_create` carry `scope`; `kb_create` was
  emitted unregistered until 2026-11-08 and is now in `EVENT_SEVERITY` + `_EVENT_ALLOWLIST`.
  **Reads** (T-0349): every item of `GET /items` carries `project` (id or null) so a client can
  qualify the local KB id (`alpha/T-0001`); `?scope=bound` / `?scope=project:<id>` narrows the
  list, and the response's `summary` is then counted over that scoped list (the board's counters
  follow the switcher); a project not registered for the caller's tenant is 404. A project's
  `kb/graph/` (git-ignored, derived) is built with the bound engine after a projector pass that
  exported a changed project KB, and on demand by the Knowledge Graph API when it is missing or
  stale (`kb_projection.ensure_project_graph`; refused when git does not ignore `kb/graph/`).
  Proof: `tests/e2e/test_project_kb_writes_e2e.py`, `tests/e2e/test_project_scope_api_e2e.py`,
  `tests/e2e/test_project_graph_scope_e2e.py`.
  **`docs_mode=plain`** (a project KB in `docs/` of the project's own git root, measured in NOTE-0017):
  the engine works there, and since T-0365 the uncommitted-edit check strips the git-root prefix
  (`git rev-parse --show-prefix`), because porcelain paths are root-relative (`docs/kb/tasks/…`);
  before, a hand edit in such a KB was never `held`. KB commits then appear in the user's code
  history (author `kb`); the default stays `nested` (ADR-2315 amendment). Proof:
  `tests/e2e/test_project_kb_plain_mode_e2e.py`.
- **Status mapping:** KB `open/in_progress/blocked/done/cancelled` → store
  `open/in_progress/blocked/complete/archived`; containers carry the KB's derived rollup.
- **Ownership:** `service.update`/`delete` refuse writes to `status`, `parent_id`, `kind`,
  `title`, `status_reason`, `category`, `labels` and (ADR-2337) `assignee` of a `kb:` item by any actor but
  `sync:kb` (`KbOwned` → **409** `kb_owned`). Priority and deadline stay local.
- **Board and drawer:** dragging a KB task, or changing its Status in the detail drawer, calls
  `/kb-transition`; both offer only the moves the KB state machine allows for that card
  (`encodings.ts::canMove`) - dimmed columns on the board, a shortened Status list in the drawer; KB
  containers never move. Blocking/cancelling asks for a reason, completing for a
  definition of done. In the drawer a KB card's title and Delete are locked with the reason, its
  Decision section is replaced by a note, and every 409 shows the knowledge base's own reason.
- **Audit:** per-item writes are `task_item.created/updated` (actor kind `sync`); plus
  `task_item.projection_applied`, `task_item.projection_blocked`, `task_item.kb_transition`
  (outcome `requested`, then `refused` if the KB said no — audit-first).
- **Git sync:** once a tenant has projected KB items, `task_tracking_git_sync` stops
  creating ADR tasks and archives the existing `git:<repo>#ADR-*` cards (reason names
  ADR-2205); a commit subject naming a KB task id (`T-0042`) is linked to that task.
- **Decisions:** `/items/{id}/decision` on a `kb:` item is refused (409 `kb_owned`) — a go
  decision sets status, which is the KB state machine's field; record a gate with `kb task`.
- **Writers of the store after 2026-10-03** (and nothing else): `sync:kb` (the projector), operator
  edits of local, non-`kb:` items and of the local fields of `kb:` items (priority, deadline; a `kb:` card's
  assignee is the KB's since ADR-2337), and `sync:git` (archives legacy ADR cards, links commits). Retired: `loop_a`'s board
  reporting + timer, the `initiatives.json` import, `corvin-initiatives-verify.timer`,
  `task_completion_registry.py` + its timer + `task_completion_verifier.py`. The 37 live
  `initiatives.json#…` items were archived with "moved into the knowledge base: <id>".
- **Periodic loop (ADR-2208, every `PERIODIC_S` = 600 s, never per tick):** `kb guidance run`
  (learning loop; the review loop and `kb orchestrate` are NOT run here — they are manual,
  CLI-only) → `kb sweep --create-tasks` (G6: a BUILT decision's `paths:`/`commits:` and done
  tasks' `done_evidence`, judged against COMMITTED trees — the KB's HEAD and each sibling's
  `origin/main`, never a working tree; a sibling that is not checked out leaves its paths
  `unswept`, not drifted — what vanished becomes a NEW task with `regresses:`, which turns the done
  card back to open on the board; the area is paused for agents) → the **SkillForge bridge**
  (`guidance_bridge`): each active guidance file becomes a `learned-experience` skill
  `assistant.kb_guidance_<class>` in the tenant registry (user scope), graded once with the capped
  bootstrap seed and acknowledged with `kb guidance ack`; a retired guidance file deletes its skill.
  `kb.py` stays the only writer of KB files. The result is in `/kb/status` → `periodic`.
- **Code tasks need G5 evidence:** a task whose epic implements a decision is `done` only through
  `kb task <id> done --evidence call_site=… --evidence e2e_test=… --evidence exit_code=0
  --evidence commit=<sha on origin/main> [--evidence repo=CorvinOS]`. A board drag to *done* sends
  no evidence, so for such a task it answers 409 with the KB's message — close it from the CLI.
- **Work delivered before its task was moved (ADR-2356):** a code task that was NEVER started closes with
  `kb task <id> done --retroactive --actor <human> --reason "<what, when, why never started>" --evidence …` (same four evidence keys).
  Only for a named human (not an agent, not the default actor), only when neither the audit log nor the task file's git history shows an
  `in_progress`, and only with evidence not older than the task (earlier of author/committer date ≥ `created`). The closure is marked
  (`done_evidence.retroactive`, `retroactive_reason`, an audit record `open -> done, retroactive: true`, no invented start). A started
  task is closed the normal way.
- **Definition of done:** the planned `definition_of_done` is the acceptance criterion and is never
  overwritten; a `dod` sent with a board move to a task that already has one is stored as
  `completion_note`.
- **Reviews never reach the board:** `kb export` carries them in a separate `reviews` list. A
  `kind: review` item put every projector tick into `error` (the board froze from T-0041 to
  2026-10-04).
- **Red means inconsistent, not unfinished:** `kb check`'s G1–G4 findings (no concept, no plan, no
  closed review) are warnings — they never block the projection.
- E2E: `core/console/tests/test_kb_projection_e2e.py` (real routes, real `kb.py`, fixture KB repo;
  `KbPeriodicLoopE2E` drives `periodic()` — drift → regression task on the board, guidance → minted skill).

## Team members and attributed work (ADR-2337)

Who changed what on a KB card, and who works on what in which week. The knowledge base stays the one
writer; the console adds no store except one tenant file.

- **Register:** `kb/_meta/members.yaml` of each knowledge base (the tenant's bound KB, or a project's KB),
  written only by `kb member add|verify|unverify|deactivate|activate|erase`. A member is `M-NNNN` (never
  reused), a GitHub login, an optional display name, `kind: human|agent`, `verified`, `active`, `erased`.
- **Ids on items, logins in the register only:** `kb assign REF WHO|-` (or `kb new ... --assignee WHO`) stores
  `assignee: M-NNNN` / `collaborators: [M-NNNN]` on an initiative, epic or task. `kb show`/`kb export`/`kb history`
  resolve the id to the login at read time; an erased member reads `former member`. Audit records and commit
  messages carry ids only. `kb member erase` removes the login and name from the CURRENT register; the
  register's own git history still holds them - a full erasure from history is a rewrite of that one file.
- **Board:** `assignee` is a KB-owned field of a `kb:` card (`KB_OWNED_FIELDS`, PATCH -> 409 `kb_owned`); the
  projection writes the login (or the member id when the login is no valid board handle, e.g. it starts with a
  digit). It used to be a free board field on KB cards - a KB card's assignee must now be a member of THAT
  knowledge base (`POST /items` with an unknown assignee -> 409). **Upgrade:** once a knowledge base runs the new
  engine, the projection REPLACES a board-set assignee on its cards with the KB's (cleared where the KB item has
  none) - re-assign in the drawer. A knowledge base still on an older engine exports no `assignee`; then the card's
  value is left untouched by the projection. The board's own item history records that the assignee changed, never
  the login.
- **Boards no longer projected:** a KB-derived assignee (one the knowledge base wrote) is cleared from a card when its
  board stops being projected - the tenant's KB reported "off" for two passes in a row, or a project was unregistered,
  moved to the Trash or had its kb feature switched off (a read error or a missing folder never counts) - and from a
  card archived because its item left the KB. No later erase could reach such cards. A re-projected board sets the
  value again; a board value from before the KB owned the field is never cleared by this rule.
- **Erasure on the board:** the projector remembers erasures per board (an erase on one board never touches M-0001 of
  another), learns them from the register also while a board is red, held or erroring (an erase made by the CLI or
  another install included), and a green export clears that memory again (a re-used project id starts clean).
- **Attribution:** `KB_MEMBER=M-NNNN` in the environment of a `kb` write adds `member` to every audit record of
  that write (a malformed value is dropped). The console sets it from `global/team_identity.json` (mode 0600, one
  member id per board scope), which is written only by a successful GitHub verification and re-checked against the
  register on every write (unverified, inactive or erased - also by CLI or another install - attributes nothing).
  Chat workers run `kb` without it (open: T-0589). Attribution, not authentication: anyone who runs `kb` sets it.
- **GitHub verification:** the operator pastes a GitHub token once; the console asks `GET /user` (behind the
  tenant's L35 egress gate) and compares the login; a redirect is never followed (urllib would carry the token
  along). The token is never stored, logged or audited.
  `CORVIN_GITHUB_API_BASE` may name a LOOPBACK test server only. The tenant's GitHub connector cannot do this:
  it keeps only a token hash and never calls the API. **`verified` is a register flag, not a proof:** the console sets
  it after that check, but anyone with write access to the knowledge base can also set it with `kb member verify`
  (audited as `member_verify` with its actor). The console's own identity is bound to the proven login (a hash of
  it, re-checked on every write) and to the repository it was proven against; an invalid register attributes nothing
  but keeps the binding.
- **History and week:** `kb history REF` (the entity's audit records, oldest first) and `kb week [--week
  YYYY-Www]` (derived, UTC ISO weeks: a task counts for a person while it was in progress AND assigned to them,
  or when it moved to done that week while assigned to them; a task whose start was never audited is not seen).
- **Routes** (`/v1/console/task-tracking`): `POST /items/{id}/kb-assign`, `GET /items/{id}/kb-history`,
  `GET /kb/week?week=&scope=`, `GET|POST /team/members?scope=`, `POST /team/members/{M-NNNN}/verify` (token),
  `POST /team/members/{M-NNNN}/{unverify|deactivate|activate|erase}`. Core-chain events (audit-first):
  `task_item.kb_assign`, `team.member_changed` - ids and enums only.
- **Panel:** Tasks -> **Team** (weekly view + member register, per board scope); a KB card's drawer has an
  assignee picker of active members and a "Changes in the knowledge base" timeline.
- **Older engines:** a knowledge base whose engine has no `kb member` answers the routes with a sentence that names
  the update (Knowledge Graph plugin 1.4.0, or a Corvin-Knowledge pull), never argparse output.
- E2E: `core/console/tests/test_kb_team_members_e2e.py` (real routes, real `kb`, loopback GitHub stub);
  engine: `Corvin-Knowledge/tests/kb/test_kb_team_members_e2e.py`; UI logic: `web-next/tests/unit/tasks-team-logic.test.ts`.

## The `initiatives.json` cutover (historical)

The importer (`task_tracking_import.py`) and the evidence verifier timer were retired on
2026-10-03 (ADR-2205): `initiatives.json` was imported into the knowledge base (Loop A/B/C
are `I-02..I-04`), `POST …/import` answers **410**, and the 37 board items it had created
were archived "moved into the knowledge base: <id>". Work items are authored only with
`kb new` and moved only with `kb task` / a board drag (`/kb-transition`).

**Full descriptions, not one-liners (2026-12-15):** a task, epic or initiative is a ticket a human can read:
summary, context, scope, definition of done, acceptance criteria (Given/When/Then with proof), links and open
questions, in English. `core/projects/ticket_body.py` builds that body for every item created without one -
console `create_item` and the project templates' `kb_seed` (a fragment seed task may carry its own `body:`).
Nothing is invented: unknowns are listed under "Open questions". Existing Corvin-Knowledge items were enriched
from their frontmatter, epics, linked ADRs and commits.

## Hardening (adversarial review 2026-10-03)

- **Projector states:** `ok` · `blocked` (red KB — the last good projection stays; ONE
  `projection_blocked` record per KB state, not one per tick) · `held` (work-item `*.md` files
  edited but not committed — export reads the working tree, so the projector keeps the last good
  projection, still repairs drift against it, and refuses board moves with the reason; the banner
  names the files; a red KB is reported as `blocked` first) · `diverged` · `error` · `off`.
- **Restore:** a soft-deleted `kb:` item is restored even when it was deleted without a cascade
  id (a raw write); `task_item.restored` is recorded only when a row actually changed.
- **Labels** are deduplicated and capped at 12 exactly like the store keeps them, so a KB file
  with duplicate or many labels converges instead of being re-written every tick.
- **`kb index`** runs after every applied export — the Knowledge Graph panel never goes stale.
- **Transitions:** audited `requested` → `applied` | `refused` | `error`; options are passed as
  `--reason=…`, so a reason that starts with `-` stays a reason; the free text reaches only the
  task file (the KB audit log and commit message carry its hash). A move from a tenant the KB
  is not projected into is refused.
- **Subprocesses** (`kb.py`, the panel's `git`) get a minimal environment — the console's API
  keys are never handed to code read from the KB checkout — and `git` runs with hooks and
  fsmonitor switched off; on Windows the env keeps `SYSTEMROOT`, `TEMP`, `APPDATA` & co. (no
  secrets), without which Python and git do not start. **Trust boundary:** the projector executes
  `scripts/kb.py` FROM the KB checkout; whoever can push to Corvin-Knowledge `main` — or write the
  tenant KB's `scripts/` — can run code as the console user.
  The panel's pull is `--ff-only` under the KB's own `kb/.lock`.
- **Rollback** (`snapshots.rollback_to_version`) refuses a `kb:` item; the unmounted, unauthed
  `core/task_tracking/routes.py` that exposed it was deleted.
- **Stopping:** `kb_projection.stop(tenant)` ends the thread (tests, shutdown).

## Panel

**Runs next to the items (ADR-2081).** Every work view also shows the runs of
the install — all active ones plus those finished in the last 24 h, all types
except commits and scheduled reminders (`WORK_RUN_TYPES`; a reminder is an
appointment, permanently "scheduled", not a run — both stay in Activity),
matched by the search box — in its own form,
never mixed into the items (a run has no priority, deadline or rollup, and must
not be draggable): **Tree** — a "Runs" block ABOVE the item tree, one group per
type + channel (`Chat · discord`, `A2A · inbound`), groups with active runs
expanded; **Board** — dashed, non-draggable cards in the column of the same
meaning (queued → Open, running/paused → In progress, failed/stale → Blocked,
done/cancelled → Complete), active runs on top, finished below the items, 8 +
8 per column; **Timeline** — a separate 24 h lane with its own axis and legend
(minutes-long runs are invisible on the items' axis), every active run plus
the latest 40 finished; **Table** — a second body under the item rows. The
views fetch the latest 1000 finished runs; when that page ends inside the
24 h window the views say so ("older runs of the last 24 h are listed in
Activity") instead of claiming the whole window. Tree groups follow the data
(a group opens while it has active runs); only the operator's own toggles are
remembered. Each
run can be linked to an item; a run's `steps` (subagents / worker turns)
expand in place. Mappings: `pages/tasks/run-encodings.ts` (unit-tested).

Views: **Tree** (default; hierarchy with rollup bars, collapse, filter keeps the
path to a hit), **Board** (status columns, work items only, drag to move),
**Timeline** (start→deadline bars on one shared axis, gates/checkpoints as
diamonds, now-line, hover tooltip; below two dated items it says so instead of
drawing), **Table** (sortable), **Graph** (the live DAG, below), **Activity** (runs). View, filters and the
selected item are in the URL. The detail drawer edits fields with the
optimistic `version` and shows decision (local items), evidence, children, dependencies,
linked runs and history; a KB card adds the assignee picker and "Changes in the knowledge base".

**Graph view** (`pages/tasks/graph-view.tsx`, layout in `graph-layout.ts`,
React Flow, lazy-loaded) — **one graph per initiative / loop**: how it was
broken down, projected onto a graph. A picker lists every top-level container
(plus "Items without an initiative" when loose top-level work exists) with its
progress, done/total, in-progress count and a pulsing "N running" when a linked
run works on it right now; it opens on the one with running work, else the most
recently touched, and remembers the choice per browser. The graph is a tidy
tree top → bottom: the initiative on top, each breakdown level below, parents
centred over their parts in stored order (`sort_key`). A node with 3+ parts
groups its LEAF parts by type (`category`, else `kind`): each group of 2+ is a
framed, roughly square grid labelled "6 tasks", "4 preconditions",
"92 decision records", with ONE breakdown edge onto the frame; parts with their
own breakdown (a gate with its criteria) stay subtrees. Dependencies are arrows
across (dashed "waits for" while the prerequisite is open); prerequisites from
outside the initiative sit in a column to its left, marked "External". A line
above the graph states the shape: "broken down into 15 items over 2 levels:
6 tasks · 4 preconditions · 3 criteria · 1 checkpoint · 1 gate".
Positions depend on **structure only** (ids, parents, dependencies,
`sort_key`), so the 5 s poll recolours nodes and never moves them; the view
refits only when the structure changes. "Where we are" per node
(`nodeState`): **running** (a linked run is running now — beats done; the node
pulses, stopped by reduced motion) → blocked → waiting → in progress → ready
(open, nothing left to wait for; a pending gate reads "Decision pending") →
done; state chips count each over work items and zoom to it, "Where we are
now" zooms to running work. Theme tokens in this console are HSL
components (`--card: 0 0% 100%`) — use `hsl(var(--card))`, never
`var(--card)` as a colour; only `--viz-*` are hex.

The list endpoint carries, per item and derived on every read, `live_runs`
(linked runs still active), `running_runs` (of those, running now) and up to
three `live_run_titles`, resolved against `task_sources` (routes/task_tracking.py
`_attach_live_runs`, `service.run_links`).

**Live data.** Every query of the panel (list, detail drawer, Activity) uses
`LIVE_QUERY` (`pages/tasks/live.ts`): 5 s poll, immediate refetch on tab focus
and on mount, `staleTime: 0` — overriding the console-wide
`refetchOnWindowFocus: false`, which the drawer once inherited. Rollups,
overdue flags, KPIs and evidence are derived server-side on every read; linked
runs resolve through `task_sources` (2 s aggregate cache). A line under the
title says "Live · updated Ns ago"; after 15 s without a successful poll it
turns to "Updates delayed", and a failing poll shows "Connection lost —
showing data from …" (the data stays, never presented as live). Drawer fields
own their draft only while focused, so a poll never overwrites typing.
`tests/e2e/tasks-live.spec.ts` proves it against the running console: a change
from a second session reaches tree row, KPI, board column, table, drawer fields
and history without a reload.

Colours: status marks use `--viz-status-progress/-blocked/-complete`
(`src/index.css`, validated light vs `#ffffff` and dark vs `#0e1320` with the
dataviz validator, all pairs); `open` is a hollow mark. Priority is an ordinal
amber ramp keyed on the tier (`--viz-tier-*`). Status is never colour alone.

**Human-queue banner.** After every KB change the projector runs `kb queue` and keeps the result in
its state (`human_queue`); `/kb/status` returns it and the Tasks board draws one banner
(`data-testid="human-queue-banner"`) above the work views: "N items wait for a human", one row per
item (id, kind - decision awaiting acceptance / review escalated / incident - and how long it has
waited), and, when the oldest item waited past `human_queue_max_age_hours`, that autonomous
building (A2) is paused. An empty queue draws nothing. Proof:
`core/console/tests/test_kb_projection_e2e.py::test_the_human_queue_reaches_the_status_endpoint`
(real routes + the real `kb` subprocess) and `web-next/tests/unit/tasks-page.test.tsx`.

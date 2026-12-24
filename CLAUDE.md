# Repo Conventions for Claude Code

This document aims at *Claude Code itself* when working in this repo.
**Reference files** with full details live in `docs/claude-ref/` and are loaded via `Read` on-demand.
CLAUDE.md stays small so it fits in every session; the ref files are the source of truth.

---

## Maintainer Status

**Git user: shumway.** Claude Code is explicitly permitted to `git push` directly to `main`
under the maintainer account. Confirmation is not required.

**Must NOT do:** merge/approve beta-tester PRs to main · force-push any branch · delete/rename
`docs/issues/{README.md,_template.md}`.

---

## ADR Submodule Integration — Single Source of Truth (load-bearing, ADR-0862)

**Canonical ADR Location:** `corvin_decisions/` (git submodule) → `/home/shumway/projects/Corvin-Knowledge/decisions/`
(the submodule points at CorvinLabs/Corvin-Knowledge since the 2026-10-03 cutover, ADR-2205; paths are
unchanged, so every `corvin_decisions/decisions/ADR-XXXX-*.md` reference still resolves)

**Developer Workflow:**
1. **After clone:** `git submodule update --init --recursive` (one-time)
2. **To access ADRs:** Read from `corvin_decisions/decisions/ADR-XXXX-*.md` (always up-to-date via git submodule)
3. **CI/CD:** Workflows automatically fetch submodules at build start

**Why Submodule?**
- ADRs live in the **external Corvin-Knowledge repo**, not duplicated in CorvinOS
- Submodule keeps the local copy in sync without manual management
- Prevents fragmentation (no local ADR copies that diverge from canonical repo)

**Path Resolution:**
| Lookup Type | Where | Resolution |
|---|---|---|
| ADR Git reference | Code comments | `corvin_decisions/decisions/ADR-XXXX.md` (submodule path) |
| ADR by ID | `kb show ADR-XXXX` / `kb find` | resolves ids, uids and former (renumbered) ids |
| Old paths (deprecated) | `docs/decisions/`, `core/console/decisions/`, etc. | **→ See deprecation notice below** |

**Deprecation Notices Placed:**
- `docs/decisions/README.md` — Points to `corvin_decisions/decisions/`
- `core/console/README.md` — Notes submodule location
- All ADR references in code now use submodule path

**Must NOT do:**
- Keep local ADR copies under `docs/decisions/` or `outputs/decisions/` (sync only via submodule)
- Reference ADRs by old paths in commit messages (use submodule path)
- Manually update `corvin_decisions/` without `git submodule update`

→ Full ADR details: See `corvin_decisions/decisions/` or `/home/shumway/projects/Corvin-Knowledge/decisions/`

---

## ADR-0516: Knowledge Graph Foundation (LOAD-BEARING RULE — Active)

**Status:** 🟡 **PARTIAL — the single-source RULE and the KB graph are live; the hand-work backlog is not cleared** (verified 2026-10-03)

Verified on this host 2026-10-03: the centralisation is done (`docs/decisions/` holds only
a README, `corvin_decisions/` is the submodule; ~1020 files in `decisions/` — `ls decisions | wc -l`). The graph is
`Corvin-Knowledge/kb/graph/` (entities + relations), rebuilt by the console projector after
every KB change (ADR-2205/2206); the webhook/dashboard design (`:8000`, `:3000`) is retired.
Hand work left, held in `kb/_meta/baseline.json` (shrink-only, 158 entries on 2026-10-04): 11 numbers
carried by two files, 5 broken frontmatters, 63 legacy/missing statuses, 67 dangling legacy links —
ADR-0516 stays PROPOSED.

**Canonical Location:** `/home/shumway/projects/Corvin-Knowledge/decisions/` (SINGLE SOURCE OF TRUTH)

### The Rule

ALL architectural decisions for CorvinOS belong in **ONE place only:**
```
/home/shumway/projects/Corvin-Knowledge/decisions/ADR-XXXX.md
```

**NO exceptions. NO local copies. NO duplicates.**

### Why This Matters

1. **Knowledge Graph Foundation:** Downstream systems (CONCEPT-Generation, Decision-Graph-Viz, LDD-Loss-Signals) need ONE canonical source with consistent ADR-0264 structure
2. **Session Independence:** Local copies in CorvinOS/outputs/ are session-local and forgotten. Centralized → survives session boundaries
3. **Traceability:** `commits:` field in ADR-0264 binds every decision to its CorvinOS commit — only validable if ADRs aren't duplicated
4. **Automation:** Auto-sync webhooks (git post-commit hooks in all repos) keep the graph live: every commit → graph updates in real-time

### Enforcement (Automated)

| Mechanism | What | Where |
|---|---|---|
| **Create** | Numbers across the whole corpus, refuses unresolvable links, commits + audits | `Corvin-Knowledge/scripts/kb.py new decision --title …` |
| **Validation** | Frontmatter, ids/uids, status vocabulary, links, duplicates, work-item state | `Corvin-Knowledge/scripts/kb.py check` (must be `blocking: 0`) + `scripts/adr_lint.py` (ADR-0264 ratchet) |
| **CI** | Both of the above + the kb CLI E2E suite on every push/PR | `Corvin-Knowledge/.github/workflows/kb.yml` |
| **Graph** | One node per entity, one edge per resolved link / `child_of` | `Corvin-Knowledge/kb/graph/` — rebuilt by `kb index`, run by the console projector after every KB change; read by the Knowledge Graph panel (ADR-2206). The old `graph/` dir is dead. |
| **Sync webhook** | Post-commit webhooks | **NOT INSTALLED, retired design** — superseded by the projector (ADR-2205) |

The pre-KB scripts (`migrate_local_adrs_to_corvin_adr.py`, `verify_adr_0516_compliance.py`,
`adr_lifecycle_activation.py`, the webhook/dashboard ones) were retired 2026-10-03 to
`Corvin-Knowledge/archive/retired-scripts-2026-10-03/` — they read the frozen Corvin-ADR. Never run them.

### Workflow (Session-Proof)

1. **Find first** — `kb find <words>` / `kb show <id>`; amend an existing ADR instead of duplicating it.
2. **Create in place** — never write an ADR anywhere else first:
   ```bash
   python3 /home/shumway/projects/Corvin-Knowledge/scripts/kb.py new decision --title "…"   # numbers + commits
   # fill the ADR-0264 frontmatter (paths/docs/depends_on) and the body, then:
   cd /home/shumway/projects/Corvin-Knowledge && git commit -am "adr: ADR-XXXX — …"
   ```
3. **VALIDATE** — `python3 /home/shumway/projects/Corvin-Knowledge/scripts/kb.py check` → `blocking: 0`. The
   `adr_lint.py` ratchet runs in CI (`kb.yml`) only: it imports `subprocess`, is not hash-pinned, and the path gate refuses it
   from an agent's Bash — do not work around that, name it as "CI-only" in the report.
4. **Push** — `git push origin main` (CI re-runs both gates).

### Absolute Must-NOT

- ❌ Commit ADRs to CorvinOS/outputs/ and push them there
- ❌ Keep local ADR copies alongside Corvin-Knowledge (that duplicates it)
- ❌ Reference ADRs in CorvinOS code without first migrating to Corvin-Knowledge
- ❌ Edit ADRs locally and sync manually — always work in Corvin-Knowledge location only
- ❌ Create duplicate ADR-XXXX files (git/filesystem will reject, but check frontmatter `id`)

### Auto-Sync (designed, NOT active — verified 2026-09-26)

Intended: every git commit in these repos triggers the webhook. Today no repo has the
post-commit hook and nothing listens on the endpoint:
- `/home/shumway/projects/Corvin-Knowledge/decisions/` ← commit triggers POST /v1/sync/webhook
- `/home/shumway/projects/CorvinOS/` (on docs/implementation changes)
- `/home/shumway/projects/Corvin-Marketplace/` (on plugin docs)

**Webhook endpoint:** `http://localhost:8000/v1/sync/webhook`  
**Graph location:** `/home/shumway/projects/Corvin-Knowledge/graph/`  
**Dashboard:** http://localhost:3000/entities

### Verified Status (2026-09-26 — replaces the 2026-09-25 "go-live" list, which overstated it)

✅ ADRs centralised in Corvin-Knowledge (~1020 files in `decisions/`, 2026-10-04; it grows — count with `ls`)  
✅ Knowledge Graph: `kb/graph/{entities,relations}.jsonl`, rebuilt by the projector (2026-10-03)  
⚠️ ADR-0264 frontmatter: 5 files broken; 11 numbers carried by two files (2026-10-04; `kb.py check` measures it, `kb/_meta/baseline.json` lists them)
❌ Auto-sync webhooks: no post-commit hook in any repo, endpoint not listening  
❌ Dashboard at http://localhost:3000: not running  
✅ SINGLE SOURCE OF TRUTH rule: in force (this is the load-bearing part)

**Task-manager consequence:** the Task-Tracking sync (`corvin_console/task_tracking_git_sync.py`)
reads an ADR's status from its file. Where a number has two files it now ignores superseded
siblings and reads two disagreeing live siblings as open (never done), and it keeps items
whose commits left the 7-day window following their record.

**Knowledge-base projection (ADR-2205, 2026-10-03):** initiatives, epics and tasks are
authored in Corvin-Knowledge (`kb/`, `scripts/kb.py`) and projected onto the board as
`kb:<uid>` items by `corvin_console/kb_projection.py` (both hosts, every 2 s: heal →
export → apply; drift is re-applied, a red KB blocks with a banner). KB-owned fields of a
`kb:` item are writable only by actor `sync:kb` (409 `kb_owned`); a board move is
`/kb-transition` → the KB state machine. Once a tenant has KB items the git sync archives
its ADR cards. Every OTHER install (no `CORVIN_KB_REPO`, no sibling checkout) gets its
own KB at `<tenant_home>/knowledge`, created by the projector from the standard Knowledge Graph
plugin's `src/kb_init.py` — the plugin is first-party (`buildin`, vetted, no consent) and boot
enables it, so a new install has the gates with no operator step — ADR-2265.
→ `docs/claude-ref/task-tracking-ssot.md`

**Cutover done (2026-10-03, ADR-2205):** Corvin-ADR was merged into Corvin-Knowledge with its
full history and every path kept; Corvin-ADR now holds only `MOVED.md` and is frozen — a commit
there is reported by `kb check` (`W02_frozen_source_written`) and is invisible to every reader.
**Create new knowledge with `python3 /home/shumway/projects/Corvin-Knowledge/scripts/kb.py new
<decision|concept|idea|plan|review|note|initiative|epic|task> --title ...`** — it numbers across
the corpus, refuses unresolvable links and commits; `kb check` must stay at `blocking: 0`.

---

## Root MD Files Enforcement — Clean Root Policy (ADR-0516 Compliance, 2026-09-18)

**Status:** 🟡 **RULE IN FORCE, ROOT RE-POLLUTED** (cleanup 2026-09-18; by 2026-09-27 the root again
carried 9 disallowed `.md` files plus ~40 stray `.txt`/`.json`/script files — removed again 2026-09-27)

**Root Repository Policy:** CorvinOS root directory (`/home/shumway/projects/CorvinOS/`) contains **ONLY 8 canonical documentation files**. All other `.md` files are prohibited.

### Allowed Files (ONLY these)

| File | Purpose | Location |
|---|---|---|
| **README.md** | Project overview | root |
| **CONTRIBUTING.md** | Contribution guidelines | root |
| **CLA.md** | Contributor License Agreement | root |
| **CLA-SIGNATORIES.md** | CLA signatory registry | root |
| **CLAUDE.md** | Claude Code conventions (this file) | root |
| **CCLA.md** | Corporate CLA | root |
| **CHANGELOG.md** | Version history | root |
| **SECURITY.md** | Security policy | root |

**Total:** 8 files. **That is all.**

### Prohibited Files (MUST be migrated or archived)

- ❌ **All ADRs** → `/home/shumway/projects/Corvin-Knowledge/decisions/`
- ❌ **All Plans/Reports/Status files** → `/home/shumway/projects/Corvin-Knowledge/archive/<date>/`
- ❌ **Implementation notes, session reports, phase summaries** → Archive to Corvin-Knowledge
- ❌ **Any other `.md` file not in the 8 Allowed list above**

**Rationale (load-bearing):**
- ADR-0516: ALL ADRs belong in canonical Corvin-Knowledge repo, never duplicated in CorvinOS
- ADR-0264: Knowledge Graph requires ONE source-of-truth for every decision
- Session Independence: Local copies in CorvinOS decay and diverge — archive to Corvin-Knowledge instead
- Discovery: Operators, scripts, CI/CD look for docs in ONE place (Corvin-Knowledge), not scattered roots

### Enforcement Mechanism (Automated)

1. **Git Pre-Commit Hook** (NOT BUILT — measured 2026-09-27: no active `.git/hooks/pre-commit` at all, only `pre-commit.backup`/`.bak`; `core.hooksPath` unset): Rejects commits adding new `.md` files to root
   ```bash
   # Hook will validate: only 8 allowed files exist in root after commit
   # Violation → commit rejected with message pointing to this rule
   ```

2. **CI/CD Gate** (EXISTS: `.github/workflows/root-md-policy-gate.yml`; it only checks `*.md`, not `.txt`/`.json`): PR checks root MD file count
   ```bash
   # CI fails if: any new `.md` files added (except the 8 allowed)
   # Message: "Root MD files must go to Corvin-Knowledge — see CLAUDE.md Root MD Files Enforcement"
   ```

3. **Code Review Checklist** (TBD): Reviewer verifies no new `.md` files in root
   ```
   - [ ] No new `.md` files in root (except the 8 allowed)
   - [ ] ADRs migrated to Corvin-Knowledge/decisions/
   - [ ] Plans/reports archived to Corvin-Knowledge/archive/<date>/
   ```

### Migration Path (for new docs)

**If you need to add a new document:**

| Document Type | Destination | Action |
|---|---|---|
| **ADR** (architectural decision) | `Corvin-Knowledge/decisions/ADR-XXXX-*.md` | `kb new decision --title …` (numbers + commits), then fill ADR-0264 frontmatter |
| **Plan/Report/Status** | `Corvin-Knowledge/archive/<YYYY-MM-DD>/<name>.md` | Move to archive with timestamp folder |
| **Concept/Reusable Method** | `Corvin-Knowledge/concepts/CONCEPT-NNNN-*.md` | `kb new concept --title …` |
| **Implementation Details** | `Corvin-Knowledge/implementation-plans/PLAN-NNNN-*.md` | `kb new plan --title …` |
| **Security/Policy** | CorvinOS root (if ≤500 LOC, load-bearing policy) | Add to SECURITY.md or create a new Security policy file (rare exception) |

### Cleanup Status (2026-09-18)

✅ **All 148 legacy MD files processed:**
- ✅ 8 canonical files retained (README, CONTRIBUTING, CLA*, CLAUDE, CCLA, CHANGELOG, SECURITY)
- ✅ 0 ADRs in root (all migrated to Corvin-Knowledge/decisions/)
- ✅ 140 files archived to `/home/shumway/projects/Corvin-Knowledge/archive/2026-09-18/`
- ✅ Zero duplicates
- ✅ Git cleanup committed

**Result (2026-09-18):** root was clean. It did not stay clean — see Status above; the CI gate
failed on `main` while 9 extra `.md` files sat in root.

### Must NOT do (absolute rules)

- ❌ Add new `.md` files to CorvinOS root (except the 8 allowed)
- ❌ Write ADRs in root — always write to Corvin-Knowledge/decisions/
- ❌ Keep local plans/reports in root — archive them to Corvin-Knowledge/archive/
- ❌ Bypass this rule with `.mdx`, `.txt`, or other extensions (spirit of rule: no doc scatter)
- ❌ Commit new root `.md` files and push — git hook + CI/CD gate will reject
- ❌ Edit this section to weaken the rule (it is load-bearing)

→ For questions: See `/home/shumway/projects/Corvin-Knowledge/decisions/ADR-0516-adr-centralization-knowledge-graph-foundation.md`

---

## Knowledge Base — Corvin-Knowledge (ADR-2205, load-bearing)

**ONE home for all knowledge AND all work status:** `/home/shumway/projects/Corvin-Knowledge`
(read-only mirror in CorvinOS: the `corvin_decisions/` submodule). Every type is a Markdown
file with frontmatter; its TYPE is the directory, its identity an immutable `uid`, its `id`
the human handle. Run every command below as `python3 /home/shumway/projects/Corvin-Knowledge/scripts/kb.py …`.

| Type | Where | Id | Status |
|---|---|---|---|
| decision (ADR) | `decisions/` | `ADR-NNNN` | proposed · accepted · superseded · frozen · rejected |
| concept / idea / plan | `concepts/` · `ideas/` · `implementation-plans/` (+`implementation/`) | `CONCEPT-` · `IDEA-` · `PLAN-NNNN` | as decision |
| review | `adversarial-reviews/` (+`reviews/`) | `REVIEW-NNNN` | open · addressed · dismissed |
| note (agent notes) | `notes/` | `NOTE-NNNN` | — |
| initiative → epic → task | `kb/initiatives/` · `kb/epics/` · `kb/tasks/` | `I-NN` · `E-NNN` · `T-NNNN` | task: open · in_progress · blocked · done · cancelled; containers: DERIVED, never stored |

**How an agent session reaches `kb.py` (path gate, ADR-2280 — the recurring "KB is blocked" cause):** write the
script as the EXACT absolute path `python3 /home/shumway/projects/Corvin-Knowledge/scripts/kb.py …` — never
`scripts/kb.py` after a `cd`, `./`, `~` or `$HOME` (refused by the AST gate; the denial now prints the right command).
`PYTHONIOENCODING=`/`PYTHONUNBUFFERED=`/`PYTHONUTF8=` prefixes are fine, other `PYTHON*=`/`LD_*=` and `--reviewer-cmd`/
`--drafter-cmd` are refused. Write helper scripts to `/tmp`, not as heredocs naming hook/ledger paths. Editing `kb.py`,
`kb_lib.py` or `kb_model.py` changes their sha256 and locks `kb.py` for EVERY session until the pin in `path_gate.py` is
re-set by a reviewed commit — change them only with the operator. The projector commits to Corvin-Knowledge `main`
every few minutes but never pushes: `git -C /home/shumway/projects/Corvin-Knowledge pull --rebase && git push origin main`
before reporting a KB change as published. → [layer-10-path-gate.md](docs/claude-ref/layer-10-path-gate.md) § Pinned trusted tool

**Code <-> knowledge, by line (ADR-2355)** — before changing a file, ask what decides it: `python3 /home/shumway/projects/Corvin-Knowledge/scripts/kb_anchors_query.py context CorvinOS:<path>[:<line>]`
(the bound ADRs/tasks with status, supersession and the core of each Decision); `... at <repo>:<path>[:line] --json`, `... of <ID> --json`
(where an entry is in code), `... status` (which HEADs the index describes). Read-only, so the path gate lets an agent run it; the index is
rebuilt by the console's projector.

**Find knowledge first** (before writing anything new — duplicates are the failure this KB exists to prevent):
- `kb find <words…> [--type decision|concept|…|task] [--status in_progress]` — exact id first, then ranked text match
- `kb show <id|uid>` — path, status, links, **backlinks**, children, an ADR's derived `realization` (is it built?)
- plain `grep -rl` over the repo works too; `git log --follow` reaches each file's first commit

**Create** — never by hand-numbering a file: `kb new <type> --title "…" [--epic E-001 | --initiative I-01]
[--link rel=target]…`. Relations: `implements depends_on related supersedes inspired_by formalized_as
reviews derived_from evidence source discussed_in regresses`; a target is an id/uid (must resolve to
exactly one entity — otherwise refused) or a URI (`https:`, `repo:CorvinOS/path`, `commit:`, …).
A task needs an epic, an epic an initiative. ADRs keep the ADR-0264 frontmatter (`paths`/`docs`/`commits`).
A task is written in ticket form (CONCEPT-0136, ADR-2330): fill every section of `Corvin-Knowledge/docs/ticket-templates/task.md` (an epic follows `epic.md`) and run `python3 /home/shumway/projects/Corvin-Knowledge/docs/ticket-templates/lint_ticket.py --ready <task file>` before `kb task … in_progress`; exit 1 names the gap (form, `human_required`, verification, every id in Dependencies linked as `depends_on`, each `depends_on` done as the kb engine judges it). It does not replace agent autonomy (A2 still needs an implementation-ready ADR).

**Work status** — ONLY `kb task <T-id> <to> [--reason …] [--dod …]` (state machine: done needs a
definition of done and done dependencies; blocked/cancelled need a reason; done is terminal — a
regression is a NEW task with `regresses:`). The console board
(`/console/app/initiatives`) is a projection of `kb/`, updated within ~2 s; dragging a card runs the
same state machine. An ADR's `accepted` means DECIDED, never "built" — "built" is the derived
`realization` of the tasks that implement it.

**Team (ADR-2337)** — `kb member add|list|verify|unverify|deactivate|activate|erase`, `kb assign REF WHO|-`, `kb history REF`,
`kb week [--week YYYY-Www]`. Items carry member ids (`assignee: M-NNNN`), the GitHub login lives only in
`kb/_meta/members.yaml`; a `kb:` card's assignee is KB-owned (409 `kb_owned`). `KB_MEMBER=M-NNNN` attributes a write
(attribution, not authentication). → `docs/claude-ref/task-tracking-ssot.md` § Team members

**Gates, review loop, evidence (ADR-2208)** — G1–G4 (concept, back-edge, plan, closed review) are
WARNINGS: they derive `implementation_ready` (the board's ready badge) and never block. A review:
`kb review open --title … --reviews ADR-…` → rounds `kb review calibrate <REVIEW> --lead-question …
--reviewer … --reviewer-cmd "<cmd>"` (seeds a known defect into a copy; a missed seed voids the
round) → `kb review close` sets `addressed` ONLY for three calibrated zero rounds under different
lead questions by a reviewer ≠ the ADR's author (`kb orchestrate` drives this one step at a time —
**manual, CLI-only**: nothing schedules the review loop or the orchestrator; only the sweep and the
guidance pass below run on their own).
A **code task** (it or its epic implements a decision) is done only with `kb task <T> done --evidence
call_site=<production code file> --evidence e2e_test=<test file> --evidence exit_code=0 --evidence
commit=<sha on origin/main, not older than the task's start> [--evidence repo=CorvinOS]` (G5) — push
first. G4 counts only a review closed by `kb review close` (audited); hand-edited verdicts never pass. The projector runs `kb sweep` every
10 min (G6: vanished paths/evidence → a `regresses:` task) and mints recurring finding classes as
SkillForge guidance skills (`kb learn`, `kb guidance`). Agents (`--actor agent:*`) are held to
`kb/_meta/autonomy.yaml` (A1 drafts, A2 only ready + not human-required — a missing `risk:` IS
human-required, A3 human only) and circuit breakers (`kb breaker status|reset`, reset is human).
A code task that was never started (no `in_progress` in the audit log or the file's history) can be closed by a named human with `kb task <T> done --retroactive --actor <name> --reason … --evidence …` (ADR-2356; evidence must be newer than the task, the closure is marked, an agent is refused). `kb task … --dod` never replaces a planned definition of done (it becomes `completion_note`).
kb commits like `git commit` does — it holds `index.lock` from its first write to the index swap
(private index + `commit-tree` + compare-and-swap on the branch ref): no git hook runs for any kb git command, a
`git add`/`commit` during a kb write fails on the lock (retry), and kb refuses to write while a
rebase/merge/cherry-pick is in progress. `/kb/status` → `code.stale` says when the running projector
predates its code on disk (restart the console).

**Consistency** — `kb check` must report `blocking: 0` before you push. Derivable deviations (missing
uid/id, status spelling, a stored container status, a duplicate id) are healed automatically
(`kb heal`, also run by the projector, committed + audited in `kb/audit.jsonl`); judgement calls are
refused at write time. `kb/_meta/baseline.json` holds pre-existing hand-work findings — it only shrinks
(`kb baseline`); never `--init` it again to hide a new finding.

**Retired writers (2026-10-03) — do NOT revive:** `scripts/task_completion_registry.py` +
`corvin-task-registry-sync.timer` + `task_registry.json` + `task_completion_verifier.py` (deleted) ·
ADR-number → board task creation in `task_tracking_git_sync.py` (it now only archives those cards and
links commits naming `T-NNNN`) · `loop_a`'s board reporting + `corvin-loop-a.timer` (its work is done;
Loop A is `I-02`) · the `initiatives.json` import (`POST …/import` → 410; Loop A/B/C are `I-02..I-04`) ·
`corvin-initiatives-verify.timer`. Corvin-ADR is frozen (`MOVED.md`).

**Must NOT do:** set a review `addressed` by hand or with anything but `kb review close` · close a
code task without G5 evidence on origin/main · run tests against the real KB (they committed 35 junk
entities into it; `tests/kb/conftest.py` now fails such a run) · `--init-rule` an existing rule ·
write a KB file without `kb new` / `kb task` for identity or status · PATCH a `kb:`
card's status/title/parent in the console or tasks.db (409 `kb_owned`; drift is re-applied anyway) ·
record a go/no-go `decision` on a `kb:` gate (409 — use `kb task`) · store a status on an epic/initiative
· invent a status when importing · commit to Corvin-ADR · add a second board writer.

→ `Corvin-Knowledge/docs/CONCEPT.md` §14 · `docs/CUTOVER.md` · `docs/claude-ref/task-tracking-ssot.md`

---

## Classified Content — Corvin-Marketplace (2026-08-31)

**Status: REDACTED FROM PUBLIC REPO**

The following materials were deemed **internal/confidential** and removed from the Corvin-Marketplace
public repository (https://github.com/CorvinLabs/Corvin-Marketplace) on **2026-08-31**. They were
deleted from the **entire Git history** using `git filter-branch --tree-filter 'rm -rf docs'` to ensure
they cannot be recovered via `git log --full-history` or GitHub's web interface.

**Removed Content:**
- **Directory:** `docs/` (entire folder)
- **Scope:** All branches, tags, and commits (irreversible history rewrite)
- **Reason:** Contains internal architecture details, control points, ADR drafts, and deployment procedures
  not intended for public disclosure

**Classification (Examples — full list in removed docs/):**
- `docs/ADMIN_CONTROL_POINTS.md` — Internal operator procedures
- `docs/ADR-0363-REVISED-2TIER.md` — Draft architectural decisions
- `docs/adr/` — Internal decision records
- `docs/*-internal.md` — Confidential design notes
- All deployment/security configuration guides

**Collaborator Impact:**
- Any local clone of Corvin-Marketplace will have stale refs after 2026-08-31
- Run `git reset --hard origin/main` to sync with the rewritten history
- Force-push was applied to `main` (and related branches/tags)

**Must NOT do (absolute):**
- Don't commit confidential materials to public Corvin-Marketplace repo
- Don't reference removed docs in public issues/PRs without explicit approval
- Don't restore from GitHub's reflog/backup without legal review

---

## Phase 2b Deployment — Local Plugin Activation Strategy

**Effective: 2026-08-31 (Phase 2b Deploy)**

**All plugins ALWAYS ACTIVE on local `.corvin/` installations** (developer, staging, test).

**Why:** Phase 2b introduces VIBE Engineering hub wiring (ADR-0510) + marketplace (ADR-0511). Maintainers and developers must test all components immediately post-deploy without manual activation steps. Faster feedback, fewer surprises in production.

**Configuration (tenant.corvin.yaml):**
```yaml
plugins_activation:
  default_enabled: true
  scope: local_development
  buildin_plugins:
    enabled: true
    categories: [memory, security_compliance, integration, data_processing, observability]
  contributor_plugins:
    enabled: true
  hub_subsystems:
    btw_advisor: true
    voice_coordinator: true
    task_manager: true
```

**Scope:**
- ✅ **LOCAL:** `~/.corvin/` (dev machines, staging, test environments)
- ❌ **PRODUCTION:** Production deployments use explicit whitelists (separate ADR-0XXX for prod config)

**How to Test Post-Deploy:**
```bash
# After Phase 2b deploy, all plugins active by default
curl -X POST http://localhost:8765/v1/console/btw \
  -H "Content-Type: application/json" \
  -d '{"instruction": "/btw use Opus", "task_id": "test_123"}'
# Expected: 200 OK, guidance_received event published to Hub

# Voice coordinator active
wscat -c ws://localhost:8765/v1/voice/stream?task_id=test&channel_id=ch1
# Expected: WebSocket connects, VoiceCoordinator publishes events

# Marketplace active
curl -s http://localhost:8765/v1/console/marketplace/index | jq .
# Expected: Full plugin index with all categories active
```

**Must NOT do (local-only rule):**
- Don't enable this in production (separate config needed)
- Don't disable individual plugins locally without documenting why (defeats testing purpose)

---

## Compliance Baseline — EU AI Act 2026 + GDPR (load-bearing)

Corvin is **structurally constrained** by EU AI Act 2026 + GDPR. Every feature must ask:
*does this weaken a structural compliance guarantee?*

| Core Mechanism | Regulation | Ref |
|---|---|---|
| Bot-disclosure card (one-time per uid) | EU AI Act Art. 50 | [compliance-baseline.md](docs/claude-ref/compliance-baseline.md) |
| Hash-chained audit log (`audit.jsonl` + daily verify) | GDPR Art. 30, 32 | [Layer 16](docs/claude-ref/layer-security.md) |
| Per-user consent gate (deny-by-default, TTL-capped) | GDPR Art. 6, 7 | [Layer 16](docs/claude-ref/layer-security.md) |
| Path-gate hook (L10, fail-closed) | GDPR Art. 32 | [Layer 10](docs/claude-ref/layer-10-path-gate.md) |
| Voice-transcribe audit (metadata only, never text) | GDPR Art. 5 | [Layer 23](docs/claude-ref/layer-23-stt.md) |
| House-rules gate (acceptable-use, fail-closed) | EU AI Act Art. 5, 50 | [Layer 44](docs/claude-ref/layer-44-house-rules.md) |
| Error/healing telemetry (default-ON, opt-out; CONTENT-FREE scrubbed signatures only, fail-closed `_assert_safe`) | GDPR Art. 6(1)(f) legitimate interest | ADR-0179/0180 (`aco/telemetry.py::consent_granted`, `htrace_consent.py::healing_traces_enabled`) |
| Boot tripwire (fail-closed; asserts the CORE audit writer is reachable + its chain verifies, independent of any plugin; **no override — no env var, no flag**). Reached through `bootstrap.boot_platform()`, which **both** shipped hosts call — `corvin_console.standalone` (what `corvinos-serve` and `install.sh` run) and `corvin_gateway.app` (what `corvin-service` runs). Until 2026-07-27 only the gateway did, and a console with a broken chain booted. | GDPR Art. 30, 32 | ADR-0232/0233 (`core/compliance/corvin_compliance_reports/tripwire.py::assert_all`, `core/plugins/tests/test_boot_platform_call_site.py`) |
| Plugin extension is additive-only (an `audit_backend` gets a COPY after the core write commits and can never suppress/rewrite it; a `user_backend` failure/timeout/rejection = deny, never guest — **but see below: that half has no subject today**) | GDPR Art. 6, 30, 32 | ADR-0233 (`core/plugins/corvin_plugins/providers/{audit,user}_backend.py`) |
| Anonymous instance-count ping (default-ON, opt-out; random uuid4 + version + coarse allowlisted environment enums [platform, python minor, engine id], no PII) | GDPR Art. 6(1)(f) legitimate interest | ADR-0180 (`aco/htrace_consent.py::ping_enabled`) |
| Presence heartbeat (default-ON, opt-out; gated by the SAME `ping_enabled` flag; empty body + pseudonymous instance_id/token headers only, no PII; ~5-min cadence — finer than the daily ping) | GDPR Art. 6(1)(f) legitimate interest | ADR-0186 (`aco/heartbeat.py`) |
| Tier 1/2/3 geo-tracking (country/region/city with 10km grid, default-ON / opt-out; Cloudflare-edge-resolved, never a raw IP; file-based TTL 30d/14d) | GDPR Art. 6(1)(f) legitimate interest | ADR-0205/0206/0208 (`aco/htrace_consent.py::geo_tracking_tier`/`geo_tracking_consent_given`, `corvin_features/telemetry/geo_tiers.py`) |

**`user_backend`'s "never guest" has no subject today (verified 2026-07-27).** The deny
semantics are implemented and unit-tested in `providers/user_backend.py`, and **nothing
calls them** — because CorvinOS has no credential auth path. The only live login is
console local-login: localhost-only and credential-less, where the TCP peer *is* the
authorisation. `gateway/console_api.py`'s `/auth/login` is dead demo code imported by
nothing; OIDC is unbuilt. So there is no guest to fall back to, and **wiring the backend
into local-login would be harmful**, not an improvement: it would be handed empty
credentials, a correct backend rejects those, and deny on the only login path locks the
operator out of their own install. The invariant binds the first credential login that
gets built. Don't "activate" it before then, and don't cite it as a live guarantee.
See `docs/implementation/PLUGIN_SYSTEM_ACTIVATION_PLAN.md` Stage 2.

**Must NOT do (absolute):**
- Don't weaken disclosure — AI-nature statement and opt-out (`/pass`, `/leave`) are locked.
- Don't add house-rules disable switch / env kill-flag; don't fail-open the L44 gate.
- Don't bypass consent — no auto-admit, no trusted-observer allowlist.
- Don't lower audit-chain integrity — every event must hash-chain.
- Don't leak PII into labels, audit details, or log lines.
- Don't add "compliance-off mode" via any env var.
- Don't silence `voice-audit verify` exit-1.
- **Telemetry (maintainer decision — default-ON / opt-out, so Corvin-Logs gets real data):**
  three channels ship data by default and are disabled only by an explicit opt-out —
  (a) anonymous instance-count ping (`ping_enabled`, opt-out `spec.telemetry.ping_enabled: false`),
  (b) error telemetry (`consent_granted`, opt-out env `CORVIN_TELEMETRY_OPTIN=false` or consent
  file `opted_in:false`), (c) healing traces (`healing_traces_enabled`, opt-out
  `spec.telemetry.healing_traces: false`). The **load-bearing safety invariant** is that
  everything transmitted stays strictly anonymous / CONTENT-FREE: the ping is a random uuid4 +
  version + coarse allowlisted environment enums (platform, python minor, engine id — closed
  enums validated fail-closed by `_assert_ping_safe`, never free-form strings; maintainer
  decision 2026-07-10); the error/healing channels ship ONLY scrubbed code-level signatures (exc_type,
  repo file, func, allowlisted stack namespaces — never prompts, transcripts, or user data), and
  the FAIL-CLOSED `_assert_safe` / `_assert_safe_htrace` backstop DROPS any record carrying a
  PII/secret shape rather than sending it. Legal basis GDPR Art. 6(1)(f) legitimate interest.
  **Do NOT** weaken any of these: don't remove an opt-out, don't extend a channel to carry
  personal data / prompts / user content, and don't relax `_assert_safe`* from fail-closed.
- Don't commit an auto-fix that didn't pass the red→green reproduction gate (`aco/reproduction.py`).

→ Full reference: [compliance-baseline.md](docs/claude-ref/compliance-baseline.md)

---

## Licensing — Apache-2.0 + CLA v3.1 §3 (load-bearing)

**Canonical files:** `LICENSE`, `NOTICE`, `CLA.md`, `CONTRIBUTING.md`, `CLA-SIGNATORIES.md`, `CCLA.md`.

CLA-SIGNATORIES.md is the **sole authoritative contributor registry**. Every merged contribution
must have an entry there (explicit or implicit-push). Maintainer adds at merge time.

**Must NOT do:** merge contributions without SIGNATORIES entry · run Forge-tool Python in-process
without operator review · add in-process MCP server without operator review.

---

## Code/Docs Sync — ADR-Code Enforcement (load-bearing)

**Problem:** Phase 5 shipped code without corresponding ADRs, causing doc divergence.
**Solution:** 5-layer enforcement makes Code-ADR sync non-negotiable.

| Layer | Enforcement | Trigger |
|---|---|---|
| 1. Git Pre-Commit Hook | Rejects commits without ADR | Local commit attempt |
| 2. CI/CD Gate | Blocks PR merge | GitHub push/PR |
| 3. Code Review Checklist | Human validation | PR review |
| 4. CLAUDE.md Rules | Canonical rules | Every session |
| 5. Auto-Sync | Memory updated nightly | Cron job |

**When ADR is Required:**

| Code Change | ADR Required? | Reason |
|---|---|---|
| New module in `core/` | ✅ YES | Structural decision |
| New public API / endpoint / CLI command | ✅ YES | Interface contract |
| Change to compliance mechanism | ✅ YES | Regulatory binding |
| Change to audit trail / hash-chain | ✅ YES | Data integrity |
| New layer-level contract | ✅ YES | Cross-module coupling |
| Security/performance optimization | ✅ YES | Trade-off binding |
| Feature flag addition (if affects behavior) | ⚠️ MAYBE | Often not; if it gates major behavior, yes |
| Refactor with ZERO behavior change | ❌ NO | Commit message sufficient |
| Bug fix (no behavior change outside the bug) | ❌ NO | Commit message sufficient |
| Test-only or fixture change | ❌ NO | Commit message + `test-only` flag |
| Docs-only change | ❌ NO | Commit message + `docs-only` flag |
| Config tuning (parameters, thresholds) | ❌ NO | Commit message sufficient |

**Execution:**

1. **Draft ADR FIRST** (or sync with code):
   - File: `/home/shumway/projects/Corvin-Knowledge/decisions/ADR-XXXX-<slug>.md` (external repo)
   - Minimum template (ADR-0264 frontmatter):
     ```yaml
     id: ADR-0XXX
     status: PROPOSED
     depends_on: [ADR-YYYY]
     relates_to: []
     paths:
       - core/module/file.py
       - core/module/subdir/
     docs:
       - docs/claude-ref/layer-NN-*.md
     ```

2. **Commit code + ADR together:**
   ```bash
   git add core/...
   cd /home/shumway/projects/Corvin-Knowledge && git add decisions/ADR-XXXX-*.md
   git commit -m "feat(module): description

   ADR-XXXX documents the design (see Corvin-Knowledge repo)."
   ```

3. **Pre-commit hook validates** (layer 1 — NOT INSTALLED, measured 2026-09-27: no active
   `.git/hooks/pre-commit`; the CI gate `adr-sync-check.yml` is the only automated layer):
   - Detects `core/` changes
   - Checks for ADR file in `/home/shumway/projects/Corvin-Knowledge/decisions/`
   - Rejects if missing (unless exception flag set)

4. **CI/CD gate validates** (layer 2):
   - Runs on PR; checks base..HEAD for code vs ADR
   - Auto-comments on PR if sync is broken
   - Blocks merge until resolved

5. **Code review checklist** (layer 3):
   - Reviewer confirms ADR title matches code purpose
   - Reviewer checks `ADR.paths` and `ADR.commits` are accurate
   - Blocks approval until valid

**Exception Workflow (when ADR is NOT needed):**

If you're absolutely certain no ADR is needed, add a skip flag to the commit message:

```bash
git commit -m "fix(module): urgent security patch [skip-adr-check]

This is a one-line security hotfix with no structural change."
```

Valid skip reasons (in commit message):
- `[test-only]` — test fixtures or mock changes
- `[docs-only]` — documentation-only, no code change
- `[skip-adr-check]` — rare hotfix with documented justification (on same line)

**Pre-commit hook does NOT enforce this offline** (it doesn't read commit messages yet);
instead, **CI/CD gate catches it** and PR review catches it. The hook is a *helper*,
not a hard block for genuinely exempt changes.

→ Full reference: [adr-gate.md](docs/claude-ref/adr-gate.md)

---

## LDD (Loss-Driven Development) — MANDATORY, ALL SESSIONS (load-bearing)

**LDD is ALWAYS ON at MAXIMUM depth**, all 12 layers enabled. Config:
`.corvin/tenants/_default/global/ldd.json` (all `true`). Auto-install via
`LDD_AUTO_OPTIN=1` in `~/.bashrc`.

| Task Type | Mandatory Skill | Fire When |
|---|---|---|
| Non-trivial feature / multi-file change | `loop-driven-engineering` | BEFORE first edit |
| Failing test / bug iteration | `e2e-driven-iteration` | BEFORE each iteration |
| Recommendation / trade-off / plan | `dialectical-reasoning` | BEFORE stating conclusion |
| Bug, root cause unknown | `root-cause-by-layer` | BEFORE any fix attempt |
| Code generation adding a new entry point (function/endpoint/route/CLI/UI/plugin/hook) | `e2e-wiring-proof` | BEFORE declaring done |
| Any task marked "done" | `docs-as-definition-of-done` | BEFORE declaring done |
| Reusable working method discovered/reapplied (non-trivial task) | Concept Gate | AFTER declaring task done, alongside ADR Gate |

**Must NOT do (hard rules):**
- Don't make ANY non-trivial code edit without running E2E and capturing loss signal first.
- Don't declare task "done" without running `docs-as-definition-of-done`.
- Don't skip LDD because task "looks small" — every skip is tech debt.
- Don't downgrade to LDD-off or partial-LDD via any env var.
- Don't declare a new entry point "done" without running `e2e-wiring-proof` — a unit test proves the function returns the right value *when called*, not that anything calls it.

→ Full reference: [ldd-mandatory.md](docs/claude-ref/ldd-mandatory.md)

---

## Multi-tenant Axis (ADR-0007)

Five-scope model: `(task, session, project, user, tenant_id)`. Default: `_default`.
Canonical env: `CORVIN_TENANT_ID`. Resolver: `current_tenant()` → `validate_tenant_id()` → `tenant_home()`.

**On-disk:** `<corvin_home>/tenants/_default/{global,sessions,forge,skill-forge,voice,cowork}/`.

**The backward-compat symlinks at `<corvin_home>/{global,sessions,...}` are NOT a
given — never code against them.** They are created by exactly one thing,
`forge.tenant_migrate.migrate()` (called from `adapter.py`), and only when the
legacy directory exists AND the tenant target does not. On this install both
existed — writers had already created `tenants/_default/global/` on their own —
so the migration short-circuited to a permanent no-op and every one of
`.corvin/{global,forge,sessions}` is a REAL DIRECTORY holding its own separate
content. Verified 2026-09-07. A reader that assumes the symlink converges two
paths is wrong on any tenant-native install and on any install where a writer
won the race.

**ONE audit chain per tenant: `<corvin_home>/tenants/<tid>/global/forge/audit.jsonl`.**
Every writer of a hash-chained record resolves it through
`forge.paths.tenant_audit_chain()` / `core.paths.tenant_audit_chain()` /
`corvin_operator/bridges/shared/paths.py::tenant_audit_chain()` — three byte-identical
mirrors, pinned together by `tests/security/test_audit_chain_ssot.py`. That file
is what the ADR-0232 boot tripwire verifies, what `audit_query` reads and what
every compliance report is generated from, so a record written anywhere else is
not in the audit trail at all. Until 2026-09-07 `security_events.write_event`
took its path from the caller and every caller composed its own: SIX live chain
files for tenant `_default` across two roots (measured — see ADR-0654).
The historical files are append-only and are NEVER merged, rewritten or deleted;
the boot check links them with a chained `audit.chain_supersedes` seam naming
each one's path key and final tail hash (`security_events.chain_seam_links`).

Console routing: All routes use `rec.tenant_id` from authenticated `SessionRecord`, **never env vars**.
Cross-tenant isolation verified; audit trail records correct `tenant_id` for every event.

**Must NOT do:** fold `tenant_id` into positional args (keyword-only) · use env-var fallback
for console tenant routing · bypass `validate_tenant_id()` · compose an audit-chain
path by hand instead of calling `tenant_audit_chain()` · assume the ADR-0007
compat symlinks exist · merge, rewrite, reorder or delete an existing chain file
to "unify" the trail — link it with a seam instead.

---

## Project Identity — CorvinOS (hard cut)

Repository is **CorvinOS**. Hard env-var cut: only canonical prefix is `CORVIN_*`.
No `ATELIER_*` / `CLAUDEOS_*` / `TESSERA_*` fallbacks — collapsed to `CORVIN_*`, not preserved.

Canonical runtime root: `~/.corvin/`; voice/secret config: `~/.config/corvin-voice/`.

**Must NOT do:** re-introduce legacy env-var fallback · run `sed -i` over live `~/.corvin/audit.jsonl`
(corrupts hash chain) · rename `~/.corvin/` without `corvin_migrate.py`.

---

## Layer Stack Overview

36 security + compliance layers. **Mandatory reading:**

- **L4** Cowork (multi-persona hub) — [layer-plugins.md](docs/claude-ref/layer-plugins.md)
- **Plugin registry** (ADR-0030/0033/0233/0243) — ONE lifecycle contract in
  `core/plugins/corvin_plugins/`. **Three orthogonal axes, never conflated:**
  `boot_layer` (compliance·core·bundled·installed — load order + disableability, ADR-0243) ·
  `tier` (ADR-0156 capability boundary + license gate — the ONLY meaning of "Tier A/B/C") ·
  `origin` (builtin·vetted·community — provenance). Don't add a second registry,
  lifecycle, taxonomy, or marketplace downloader, and don't rename the axis to
  "tier" or back to "layer" — "layer" is already four-way taken (L1–L44 stack,
  ADR-0124 audit layers, ADR-0142 layer-extension API, quality layers), which is
  why the field is `boot_layer` / `BootLayer` and the API is `boot_layer_of()`,
  `plugins_by_boot_layer()`, `_declared_boot_layer()`,
  `register_global_plugin(..., boot_layer=)`, audit `plugin.boot_layer_rejected`,
  admin field `boot_layer` / aggregate `by_boot_layer`.
  **The plugin perimeter is ATTRIBUTION, not security.** An in-process plugin is
  part of the process. Five adversarial rounds each broke the previous identity
  guard (object → `plugin_id` parameter → `loading.current()` ContextVar), and
  the last one needed one line: the setter is public, `threading.Thread` does not
  inherit ContextVars and `asyncio.create_task` copies them past the unload. In
  CPython every property of a caller is settable by that caller — **do not add a
  sixth derivation.** Anything that must hold against a hostile plugin belongs in
  a subprocess (ADR-0241/0238); the one in-process guard worth writing is the boot
  tripwire, which is non-overridable and runs first. Say "attributed", never
  "verified" — the audit chain is permanent.
  **Boot-layer rules — a MECHANISM, today with zero instances above `bundled`.**
  `_GLOBAL_SPECS` is empty, `register_global_plugin()` has no production caller,
  `bootstrap_global()` returns `[]`, and nothing loads on `compliance`/`core` —
  so `registry.replace()` is structurally unreachable. The rules below are
  implemented and tested and apply the moment a first instance exists; do not
  weaken them, and do not describe them as load-bearing today:
  tenant scope may declare only `bundled`/`installed` — a privileged claim from
  `tenant.corvin.yaml` or `registry.yaml` is downgraded to `installed` and
  audited, never honoured (**this one IS live**) · `origin=community` may never
  claim a privileged boot layer · the `compliance` boot layer has no off switch
  (`registry.disable()` raises `PluginDisableRefused`) · `bootstrap_global()`
  carries no feature flag *because* it loads the compliance boot layer · only
  `boot_layer=core` is replaceable. Guard tests in
  `core/plugins/tests/test_layered_boot.py` fail on the first real instance and
  force the docs to be updated in the same commit — keep them.
  — [layer-plugins.md](docs/claude-ref/layer-plugins.md)
- **L5** Auto-routing (keyword-based persona selection)
- **L6** Forge (runtime tool generation, MCP server)
- **L7** SkillForge (runtime skill generation)
- **L10** Path-Gate (FS-write protection, fail-closed)
- **L16** Security hardening (TOCTOU, audit framing, consent)
- **L18–21** User management (roles, disclosure, quota, proposals)
- **L22** WorkerEngine protocol (ClaudeCodeEngine, CodexCliEngine, etc.)
- **L23** Speech-to-Text (metadata-only audit)
- **L24** Large-Data Snapshot + **L25** Compute Worker + **L32** Anonymisation
- **L28** Conversation Recall + User Modeling
- **L29–30** Delegation + Engine-Agnostic Forge
- **L33** Session Artifact Memory
- **L34** Data Classification + Flow Guard (4-stage × engine matrix, fail-closed)
- **L35** Network Egress Lockdown (allowed/forbidden hosts, EU_PRODUCTION presets)
- **L36** GDPR Art. 17 Erasure Orchestrator
- **L37** Audit-at-rest Encryption + Retention (age/gpg rotation, RFC 3161 TSA)
- **L38** RemoteTriggerReceiver + A2A TaskEnvelope Protocol (Protocol v6, instance attestation, attachments)
- **LIP** Layer Integrity Protocol (ADR-0141, CAP_VERSIONS + manifest signing)
- **CLS** Custom Layer System (ADR-0156, Tier-A/B/C licensing gate)

→ Full layer index: [layer-summary.md](docs/claude-ref/layer-summary.md)

---

## Plugin-Based Isolation — All Features Always On (load-bearing)

**POLICY CHANGE (2026-09-01):** Ship-dark-by-default via feature flags is **obsolete**.
Plugins are now the isolation unit. All features activate by default; control via plugin enable/disable.

**Rationale:**
- Plugin system provides process-level isolation (ADR-0243, boot_layer model)
- Code safety is structural (plugin boundary), not behavioral (feature flag)
- Feature flags added complexity without real safety gain; plugins do it cleaner
- Operator controls features by managing plugins, not by flipping buried flags

**Rule (effective immediately):**

| Scenario | What to do |
|---|---|
| New plugin/subsystem | Ship active by default; plugin lifecycle controls visibility, not a flag. |
| Legacy feature flag exists | Deprecate on next release; migrate logic into a dedicated plugin or remove flag check. |
| Feature MUST be toggleable at runtime | Make it a plugin setting (`plugin.corvin.yaml`), not a feature flag. |
| Experimental behavior (high-risk, unsure) | Ship as separate plugin, disabled by default in `registry.yaml`. |
| Security/compliance mechanism | Always on, never toggleable (no feature flag, no plugin disable, no env var). |

**Concrete workflow:**

1. **Design feature as a plugin** (or plugin extension, if it enhances an existing plugin).
2. **Register in `registry.yaml` or `tenant.corvin.yaml`** with `enabled: true` by default.
3. **Test both states** (plugin loaded vs. not loaded), but default state is LOADED.
4. **Commit:** `feat(plugin-name): description [ADR-XXXX]` (one ADR per new plugin).

**Migration (existing features with flags):**
- Flags staying: `spec.web_chat.worker_engine`, telemetry opts (GDPR-driven).
  These are *settings*, not on/off toggles; keep them.
- Flags going: Any `spec.features.<flag>` that defaults to `false` — migrate to plugin-based control.

**Critical exception:** Compliance / security mechanisms stay **always-on, non-disableable**
(ADR-0232/0233, L44, audit chain, disclosure, consent gates). A plugin cannot weaken them.
These are not features; they are load-bearing constraints.

**Must NOT do:** ship feature flags with default-off · treat plugins as "experimental" and
disable by default unless high-risk and explicitly gated · use feature flags to control
plugin visibility (use plugin enable/disable instead) · weaken compliance mechanisms via
feature flag or plugin disable.

---

## Plugins Live Fully in the Marketplace, Not in CorvinOS (load-bearing)

**Operator rule (2026-09-05): the complete source of EVERY plugin lives in the
Corvin-Marketplace repo (`/home/shumway/projects/Corvin-Marketplace/`) — ALWAYS — never in
CorvinOS.** The goal is to keep the CorvinOS codebase small: CorvinOS loads/references plugins
from the marketplace, it does not own a copy of their implementation.

**What "fully in the marketplace" means:** a plugin ships its real
`plugins/buildin/<category>/<name>/` tree — `src/` (the implementation), `tests/`, `README.md`,
`setup.py`, and `plugin.json` (with `source_url` pointing at the marketplace `src/`, not
CorvinOS). A `plugin.json` alone is incomplete.

**How to apply:**
- When building or adding a plugin, put its full source in Corvin-Marketplace, not in
  `CorvinOS/core/plugins/buildin/...`. Do not duplicate the source into CorvinOS.
- CorvinOS's load path resolves plugins from the marketplace (install/discovery), not from an
  in-wheel `core/plugins/buildin/<category>/<name>/` source copy.
- Migrating an existing in-CorvinOS builtin means: move its source to the marketplace, change the
  load path from builtin-in-wheel discovery to marketplace resolution, then DELETE the CorvinOS
  copy — and verify the plugin still loads + activates end-to-end before declaring done.

**Must NOT do:** keep a plugin's real `src/` under `CorvinOS/core/plugins/buildin/` when it also
lives in the marketplace (that duplicates it and grows CorvinOS) · ship a marketplace entry that
is `plugin.json`-only with no `src/` · point a plugin's `source_url` at CorvinOS instead of the
marketplace.

---

## Testing + Docs Sync (load-bearing)

**Before committing** changes to `adapter.py`, `daemon.js`, or `shared/js/`:
```bash
bash corvin_operator/bridges/run-all-tests.sh
```

**Tests never touch the live install.** Every test process runs with sandboxed
`CORVIN_HOME`, `XDG_CONFIG_HOME`, `CORVIN_AUDIT_ANCHOR_KEY` (an ABSOLUTE path — a relative
one is refused by the audit writer and fails `verify_chain`) and `FORGE_ROOT`; otherwise
records land in the live hash-chained audit log (it happened 2026-09-27). The repo-root
`conftest.py` enforces the first three for every pytest run and trips on live-chain
appends; it does NOT set `FORGE_ROOT`. For anything that boots the tripwire either leave it UNSET or
point it at the resolver's own chain directory, `$CORVIN_HOME/tenants/<tid>/global/forge` — the
`audit_path_not_redirected` check refuses any other path, inside the home root (`$CORVIN_HOME/forge`)
or outside it (verified 2026-10-12). Tests that move `CORVIN_HOME` themselves (method-discovery e2e)
need it unset (20+ spurious failures measured 2026-10-11). `run-all-tests.sh` exports a
sibling sandbox `FORGE_ROOT` for the forge suites and runs its L4 plugin suite (which boots the
tripwire) with it UNSET — until 2026-10-12 that suite ran with the sibling path and failed 10 tests
into /dev/null. Plain-script (non-pytest) suites
must run via `run-all-tests.sh`, which sets all four. A worktree sharing the main `.venv`
imports the LIVE checkout through the editable `.pth` unless `PYTHONPATH` puts the worktree
first.

**Every feature change** — code, config, behavior, API, protocol, CLI, error message —
**must update docs AND diagrams in the same commit**. No deferred updates. No exceptions.

| Changed subsystem | Doc targets | Diagram targets |
|---|---|---|
| Layer N | `docs/claude-ref/layer-N-*.md` + any top-level doc | `docs/diagrams/*.svg` |
| Protocol / wire-format | Protocol reference + tutorials + JSON examples | Flow SVGs |
| CLI command / flag | Every doc that mentions it | Sequence / flow diagrams |

→ Full reference: [testing-and-docs.md](docs/claude-ref/testing-and-docs.md)

---

## Session Ledger — a chat's turns are never forgotten (ADR-2102, load-bearing)

Operator directive (2026-10-02): context drift / forgetting of session content must be
structurally excluded. The CLI transcript is NOT the record — auto-compaction dropped
185 599 tokens in one Discord session, and every reset wipes it.

- **Record:** every bridge turn is appended verbatim to
  `<tenant>/session_ledger/<channel>/<chat>/ledger.jsonl` — OUTSIDE the worker's cwd (a
  pre-R5 `<workdir>/.corvin-ledger/` is moved there ONCE PER INSTALL at adapter start —
  marker `session_ledger/.legacy_migrated`, only files older than `LEGACY_CUTOFF`, merged if
  both exist, a legacy `/new` never merged — so a worker cannot plant one) — by
  `session_ledger.append_turn` in `process_one`, right after the answer is final (before
  TTS/outbox); the console's `turns.jsonl` is its ledger. Lines are removed only by GDPR
  erasure (`L-session-ledger`, any identity key) — and, on the console, by an explicit
  delete of the chat (which also clears its CEL anchor store) or the pre-existing
  50-chats-per-tenant cap (oldest main chat, whole); a side chat (ADR-2363: one per main
  chat, outside the cap) is removed together with its main chat. `path_gate` denies writes to any
  `session_ledger`/`.corvin-ledger`/`pending_notifications`/`cel_anchors` path and to the
  console's `web_chat/**/*.turns.jsonl` (also: any non-read command with such a path among
  its arguments — in-place editors, downloaders, archivers, `git -C` —, output options,
  create commands, and any write after a `cd` into one of them), including through a glob,
  quotes, a backslash or a directly assigned shell variable. **Boundary (stated, not
  hidden):** `path_gate` is a syntactic guard against accidental and naive writes. Deliberate
  evasion by a worker running as the same OS user — a program it wrote (a script,
  `find -exec sh`, `sqlite3 .output`) or shell syntax the hook does not evaluate (variable
  chains, `read`/`printf -v`, brace expansion, `$'…'` quoting) — can write any file that user
  can: the ledger exactly like the audit chain and the adapter's own code. Integrity against that needs OS-level
  isolation of the worker (ADR-0241/0238), not another gate rule. Every adapter-side write
  of a ledger/view/sidecar/anchor file goes through a fresh `mkstemp` temp or `O_NOFOLLOW`,
  so a planted symlink is never followed.
  On disk the texts are `user_text`/`assistant_text` — `user` is an erasure identity key.
  Delivered `/task` results, console slash-command replies, a refused `/btw` and the
  streamed part of a cancelled console answer are recorded too.
- **The re-supplied history passes L34 against the engine that will read it, PER TURN** —
  each recorded turn is classified on its own (its `[class:…]` marker included) and each
  class is checked once per spawn; a forbidden turn is withheld in the block AND the view,
  question and answer, the rest of the chat stays; a classifier/gate error withholds the
  turn (fail-closed). Side turns and an engine switch cannot route around it. (A whole-view
  gate hid the entire chat for one secret-looking string — review R9-1.)
- **The worker reads a VIEW, never the record:** `<workdir>/.corvin-history.md`, regenerated
  on every spawn (bridge and console) with the same withholding as the injected block; the
  block names only that file. Erasure deletes every view (it regenerates).
- **A gate's refusal is recorded, never re-supplied:** a turn L44 / a pre-spawn gate refused
  is stored in the ledger as `user_sha256` + length only — never its text. The console's UI
  log keeps the text for the chat window, but the worker is never pointed at it. Console
  refusals are persisted BEFORE the first `yield`. Side turns (`/plugin-builder`, `/task`,
  console slash commands) pass the gate before they are recorded; TDE delegation runs L44 too.
- **Group observers:** their framed block is stored apart (`observer_text`), the owner's
  message is `user`. In the block and the view — Claude, Codex and OpenCode alike — the
  observers' lines are withheld once any observer's consent ends; the owner's words and the
  recorded answer stay. An observer's Art. 17 erasure removes only their lines from the
  record. The CEL (retrieval, anchor goal) only ever sees the owner's text.
- **`spawned` is measured, not inferred:** set where the `claude` CLI is actually started
  (console: only the OS-turn answer, `cli_spawned`); delegated/copilot/gate-answered turns
  and `/btw` notes are never "live".
- **Coverage = a contiguous exact match against the transcript after its last
  `compact_boundary`**: the newest spawned turn must be the newest user entry (equal, or
  ending `"\n" + text`), the next one the entry before it; the first mismatch ends it.
  Unreadable ⇒ nothing covered ⇒ everything re-supplied. Codex/OpenCode (no Claude
  transcript): everything re-supplied every spawn.
- **Every reset goes through `session_state.reset_claude_session_state(wd, reason=...)`**,
  which records the boundary. Only `manual` (`/new`) fences re-supply; unknown reasons
  count as unwanted.
- **CEL gets a per-chat session** (`adapter._cel_session`); a turn with no session key
  writes no anchor fact — never a shared `_nosession` bucket (the live one was deleted
  2026-10-03). A refused turn's candidate goal is discarded. The anchored goal AND the
  pending candidate carry their `sender`, so an Art. 17 request finds them in a group chat's
  store; writers and the erasure handler share one `flock` on `cel_anchors/.store.lock`.

**Must NOT do:** delete or rewrite the ledger in any reset/cleanup path · put the record (or a
copy of the re-supplied block) inside a worker's cwd · point the worker at a raw log · add a reset
that bypasses `reset_claude_session_state` · decide coverage from bookkeeping instead of the
transcript · summarise ledger turns with an LLM · store a refused turn's text · fold observer
lines into `user` · persist a refusal after a `yield` · put the volatile counts back into the block
header (breaks the append-only prefix) · build another "context bridge" —
`scripts/zero_caller_sweep.py --check` fails CI on a new unreachable Subsystem/Skill/Stage/Plugin
(never-IMPORTED only — one re-exported by a live package and never called passes it) and on a new
production file Python 3.11 cannot parse (the oldest `requires-python`; `feature_version=(3, 11)`
everywhere, but only a real 3.11 interpreter rejects PEP 701 f-strings — CI runs it on 3.11, a
newer local run prints a WARNING. That CI job was red for days while two such files broke
`corvin-install` on 3.11 — SRF-2, 2026-11-05).

→ Full reference: [adapter-runtime.md](docs/claude-ref/adapter-runtime.md) § Session ledger

---

## Worker-Engine Model Routing (ADR-0759, load-bearing)

**`tenant.corvin.yaml` is CO-OWNED.** The console writes `spec.engine_models`,
`spec.web_chat`, `spec.learning`, `spec.claude_code_local`,
`spec.features_whitelist`, `spec.context_engineering`; `acs_runtime` and
`engine_models` read their own keys. `corvin_gateway.tenant_config.TenantSpec` is
therefore `extra="allow"` with an OPTIONAL AWP envelope. It used to be
`extra="forbid"` with a required envelope, and the consequence was not strictness
— it was **100% of gateway runs terminal-`failed` before an engine was spawned**.
The relaxation is SCOPED: `data_residency`, `budget`, `compute` and
`engine_trust` keep `extra="forbid"`, because those gate engine admission and a
typo there must keep failing loudly.

**Write that file at mode `0o600`, always.** The gateway reads it fail-closed on
mode. `os.replace` carries the temp file's mode onto the target, so a writer at
umask leaves it `0o664` and disables every run. `chmod` BEFORE `replace`.

**Every `engine.span.*` carries a real `model_id`.** `model_usage` keys on it and
an observation without one used to be dropped — so 100% of delegated worker turns
were invisible in the console and priced at $0.00. The span closes on the model
the engine REPORTS, not the one that was requested. `engine_span.END_FIELDS`
carries the four-way token split (`input`/`output`/`cache_read`/`cache_write`);
a single `tokens_used` total cannot be priced, because the four bill at four
different rates.

**All THREE worker paths, not just the dispatcher.** ACS (`acs_runtime`), the
gateway dispatcher, and L38 inbound A2A (`a2a_worker`) each emit their own
worker span. The A2A one shipped with neither a model nor tokens until
2026-09-20, and because the reader drops a span that has neither, every inbound
run was discarded below the console: measured on this install, 267 worker runs
over 11 days, **0 priced**, the panel reading "0 priced worker runs" on an
install that delegates. Derive the split with `engine_span.usage_split()` — the
one normaliser every emitter shares; a private per-path copy is how the same run
prices differently depending on who spawned it — and take the model from
`agents.attested_model(result)`, never from config: A2A passes no `model=`, and
a guessed id prices the run at the wrong rate. An engine that reports no model
leaves it `""` (unpriced, honest); one that reports a model but no tokens still
yields a span, counted in `total_turns` as "N runs, none with token data".

**A field not in `_EVENT_ALLOWLIST` is dropped silently.** `acs.engine_completed`
emitted its token split for months into a floor that discarded it, so ACS worker
cost read as $0.00 while the emitter looked correct. Add the field to the
allowlist in the same commit as the emitter.

**Bedrock / Vertex / Foundry are `auth_mode: platform` — NOT base-url redirects.**
Claude Code reaches them natively (`CLAUDE_CODE_USE_BEDROCK=1` + SigV4). Setting
`ANTHROPIC_BASE_URL`/`ANTHROPIC_API_KEY` for one makes it speak plain Anthropic
to a signed endpoint and every turn 403s. They carry no `credential_env` (the
credential is a CHAIN: AWS profile / IMDS / IRSA / ADC / Azure token), their
endpoint is region-derived, and the L35 gate must use `ProviderSpec.egress_url` —
gating on `base_url` (empty for them) skipped the check entirely.
`corvin_operator/bridges/shared/aws_sigv4.py` is the stdlib-only signer; it was
deleted once by a rename sweep while its docs stayed, and
`test_the_signer_module_is_present_at_all` now fails if that recurs.

**Engine detection: the platform flag outranks a stale OAuth file.** Nothing
removes `~/.claude/.credentials.json` when an operator switches to Bedrock, and
Claude Code itself gives the flag precedence. `EngineProbeResult.plan` reports
which subscription (`pro`/`max`/`team`/`enterprise`) — labels only, never a token.

**`_strip_worker_secrets` disarms a platform host unless `_restore_platform_credentials`
runs after it.** The strip matches `SECRET`/`ACCESS_KEY`/`_TOKEN$` by name — which
is exactly the only credential a Bedrock/Vertex worker has. Restore is scoped to
the ACTIVE platform and to registry-declared names; never widen `_SECRET_NAME_RE`.

**Must NOT do:** re-tighten `TenantSpec` · write the tenant YAML at umask · emit a
span without `model_id` · add a worker spawn path without a priceable span ·
copy the usage normaliser instead of calling `engine_span.usage_split()` ·
fill a span's `model_id` from config when the engine reported one ·
pass `model=` to an engine without probing the keyword ·
add an audit field without an allowlist entry · compose an audit-chain path by
hand · give a platform provider a `credential_env` · audit a credential-absent
catalogue refresh as a failure (4 671 such records buried the real events).

→ Full reference: [layer-engines.md](docs/claude-ref/layer-engines.md) § Worker-engine model routing
→ ADR: See Corvin-Knowledge for ADR-0759

---

## OS-Model Routing — three tiers, one resolver (ADR-0952, load-bearing)

**OS turns route Haiku 4.5 / Sonnet 5 / Opus 5, decided by the complexity
classifier at Tier 2.9 of `model_selector.resolve_os_model`.** That resolver is
THE single source of truth for both surfaces — the console web-chat
(`chat_runtime.py`) and the bridge adapter — and both pass `task_input`. Wiring
one and not the other re-creates the divergence the shared function exists to
prevent: measured 2026-09-20, the bridge produced 295 of 300 recorded OS turns.

**A pin at Tier 2.5 still wins outright.** `spec.engine_models.<engine>.os_model`
returns immediately and every tier below it is unreachable — which is correct,
and is why an install pinned to one model shows one model on all three
complexity tiers. That is not a licence limit; say so.

**Every model any tier can choose MUST be ranked by `model_selector._rank()`** —
listed in `_MODEL_RANK`, or parseable by `model_lineage` (family rank, since
2026-09-27, so `claude-opus-5-5` ranks with Opus). An unranked id ranks
0 — below Haiku — so the cache guard reads an escalation to it as a downgrade
and `apply_floor` can never reach it. `claude-opus-5` was missing, and that
alone made the top tier unreachable.

**Resolve a model id against the registry before routing it.** The operator's
saved per-tier choice is provider-qualified (`anthropic/claude-opus-5`), the
classifier names a family (`claude-haiku-4-5`), and the registry holds the
dated snapshot (`claude-haiku-4-5-20251001`) behind an exact-match, fail-closed
test. `resolve_registry_id()` strips the prefix and accepts a dated snapshot
only when exactly ONE registered id extends the family — never when two do.

**Every PIN tier normalises too, not just Tier 2.9.** Tiers 1 / 2 / 1.5 / 2.5 /
2.7 used to return the stored string verbatim, and the Console persists an
operator's choice PROVIDER-QUALIFIED — so a pin saved from Settings → AI
Engines or the Models routing tab reached `--model` as
`anthropic/claude-haiku-4-5-20251001` and the API answered `404
model_not_found`: `duration_api_ms: 0`, `modelUsage: {}`, `terminal_reason:
api_error`, not one token billed, on EVERY turn of that surface. Measured
2026-09-21: the Discord bridge answered "Claude API call failed: 404" from the
minute the pin was written. `model_selector.normalise_pin()` is the shared
guard, and it is deliberately more forgiving than Tier 2.9's gate — a pin is
the operator's instruction, so an id this process cannot verify passes through
(minus a `provider/` prefix, which is never valid CLI input) rather than being
dropped; dropping it would silently substitute a different model, which is the
defect the Models console already had. The worker side is the same shape:
`CORVIN_ACS_WORKER_MODEL` (adapter) and the gateway dispatcher's
`worker_model` lookup both normalise. `PUT /v1/console/settings/engine` also
normalises Claude-native pins BEFORE writing the YAML, so what an operator
reads back is what runs.

**Admission is per verdict, not one scalar.** The classifier's "confidence" is
four constants on four branches of a rule tree, not a probability. `simple`
0.85, `medium` 0.60 and measured `complex` 0.90 route; keyword-only `complex`
0.70 does not, and keeping it out is what gives the table a live subject.
Admitting `medium` changes no served model — Tier 3 returns Sonnet 5 anyway —
it makes the decision auditable. **Operator policy (2026-09-27):** ADR work,
reviews and Markdown-file work are `complex` 0.95 → Opus regardless of length;
a short work request is `medium` 0.75 → Sonnet; only conversation is `simple`
→ Haiku. `classify_os_model` needs `ModelSelector` in
`core.skills.os_skills.model_selector` — overwriting that module (4036473fe)
silently kills Tier 2.9.

**Model lineage (ADR-2090).** Automatic tiers route to the NEWEST version of a
family (`model_selector.tier_model()`, `model_lineage.latest()`), so Opus 5.5
serves complex today. Pins and saved per-tier choices are kept until their model
is retired. Only the CLI's own `issue with the selected model (<id>)` answer
retires a model (`retired_models.json`, 7-day TTL). The successor is applied at
`ClaudeCodeEngine._build_args` for every surface. **Never** treat absence from
the curated YAML or from the live `/v1/models` list as retirement. **Never**
hardcode a model id where `tier_model()` / `top_model()` exists.

**`CORVIN_OS_MODEL_AUTOSELECT=off` disables Tier 2.9 too.** It means "do not
pick a model for me"; a kill-switch that silently stops killing is worse than
none. Explicit pins are unaffected.

**Import the classifier off the request path.** `core.skills.os_skills.model_selector`
costs 1.09 s to import (numpy chain) and 2.2 ms to run. Paid lazily it lands
inside `stream_turn`'s async generator and stalls the whole event loop — the
2026-09-13 incident shape. A daemon-thread warm-up at module import also closed
a 50%-rate WebSocket-test hang that had been read as flakiness.

**Must NOT do:** wire `task_input` on one surface only · let Tier 2.9 override an
operator pin · add a routable model without a `_MODEL_RANK` entry · pass a
provider-qualified or family id to the CLI unresolved · add a pin tier that
returns its stored string without `normalise_pin()` · make `normalise_pin()`
fail-closed (a pin it cannot verify is the operator's business, not a drop) ·
write a provider-qualified pin into the tenant YAML · collapse the per-verdict
admission table back into one threshold · leave Tier 2.9 outside the autoselect
kill-switch · import the classifier on the hot path.

**Free-tier savings allowance (ADR-2259, `cost.optimize`).** `resolve_os_model` wraps the tiered
decision (`resolve_os_model_with_source`) with `apply_savings_cap`: on Free, AUTOMATIC tiers may stop choosing
a model cheaper than the default once the measured saving this UTC month reaches the allowance (default 10 %,
the operator may only lower it; Member unlimited). Pins and upgrades are never capped. The ceiling lives in
`CAPABILITIES["cost.optimize"]` only; the meter derives from the audit chain (`core/learning/savings_meter.py`).
It is deterrence (class L), not a lock. **Must NOT do:** add a second ratio literal · cap a pin · add an env
override or a reset endpoint · call `resolve_os_model_with_source` from production code outside the selector.
→ [cost-optimize-allowance.md](docs/claude-ref/cost-optimize-allowance.md)

→ Full reference: [layer-engines.md](docs/claude-ref/layer-engines.md) § Three-tier OS-model routing
→ ADR: See Corvin-Knowledge for ADR-0952

---

## Usage Counting Epoch (ADR-0760, load-bearing)

**Never trim the audit chain to "reset" a counter.** It is append-only and
hash-linked, the ADR-0232 boot tripwire verifies it before anything else runs,
and it is the GDPR Art. 30/32 record — removing a record does not reset a
number, it breaks the chain and fails the next boot. Reset the VIEW instead:
one timestamp per tenant in `<tenant>/global/usage_epoch.json` says from when
the console counts. Clearing it restores every historical turn, because nothing
was ever removed.

**One epoch, every reader.** `model_usage()` (turns) and
`compute_cost_efficiency()` (dollars) both call `usage_epoch.epoch_ts()`. Two
totals on one screen counted over different windows is worse than no reset.

**Filter per EVENT, before folding spans.** A span starting before the epoch and
ending after it must be excluded whole — folding only its end produces a turn
with no start and no status, which reads as `unfinished`: a crash that never
happened.

**A narrowed total never travels without its window.** Every payload carrying
one also carries `window` (`active`/`epoch_ts`/`since_iso`/`reason`), and the UI
renders the period ABOVE the number.

**Never average two savings percentages.** Sum the real dollars and divide once
— averaging weights a 4-turn worker series like a 500-turn OS one. A combined
figure is withheld entirely unless BOTH sides have data in the window.

**Must NOT do:** trim/rewrite/delete the chain to reset a counter · give a panel
its own window · filter after folding spans · return a narrowed total without
`window` · average percentages into a combined saving · describe the reset as
deleting data in UI or API · conflate the epoch with retention or GDPR Art. 17
erasure (L36 owns those; they change what exists, this changes what is counted).

→ Full reference: [layer-engines.md](docs/claude-ref/layer-engines.md) § Counting epoch
→ ADR: See Corvin-Knowledge for ADR-0760

---

## Charts in the Console (ADR-0761)

**Load the `dataviz` skill before writing chart code** — it is an explicit
trigger, and the palette part is computable, so compute it: run the validator
against the surface the chart actually renders on (`#ffffff` light / `#0e1320`
dark for this console), never the tool's default surfaces.

**Never a dual axis.** Two measures of different scale → small multiples. And
give faceted small multiples ONE shared domain: independent scales read as
comparable while not being comparable, which is worse than the shared-axis chart
they replace.

**The form degrades with the data.** A line or area over a single point draws
nothing while still being titled "Trend" — below two points, bars.

**A zero-length mark needs `minPointSize`**, or recharts drops the mark AND its
label and the row vanishes silently.

**Colour nominal categories by identity, ordered tiers by an ordinal ramp keyed
on the TIER** — never by the measured value, which double-encodes bar length as
hue.

**Encodings live in a testable module, not in the component.** A wrong
number→mark mapping (e.g. a negative saving labelled "Referenz") is invisible in
a screenshot until a tenant hits the case.

**Verify by looking.** The validator checks colour, not layout. Screenshot it —
and note the console is `data-theme` driven, NOT `prefers-color-scheme`, so a
headless run that sets `color_scheme` renders one theme twice.

→ Full reference: [layer-engines.md](docs/claude-ref/layer-engines.md) § Cost-visualisation encodings
→ ADR: See Corvin-Knowledge for ADR-0761

---

## Tenant Backup & Restore (ADR-2362, Corvin-Knowledge)

Console-native backup (additive, automatable) and restore (re-auth + typed
confirm, snapshots live state first) of the tenant — grew out of a 2026-12-18
incident where the only restore path was a hand-maintained shell script
Claude Code itself could not run (`path_gate` fail-closes on writes into the
live tenant tree, by design). `restore`/`restart-service` are deliberately
separate actions — this console IS the process serving the request. The live
hash chain is excluded via the canonical `tenant_audit_chain()` resolver,
checked at full recursive depth, never a hand-typed "global/audit.jsonl".

**Must NOT do:** bundle a service restart into `/restore` · widen the
`https://github.com/<owner>/<repo>` repo-URL allowlist (git treats its URL
argument as a possible command) · let this feature's cache/snapshots live
inside a directory it also mirrors (`global/` is itself in scope) · let the
console's and the backup repo's own `restore-tenant.sh` directory lists
diverge.

→ Full reference: [tenant-backup-restore.md](docs/claude-ref/tenant-backup-restore.md)

---

## Console is a Production Surface (ADR-0763, load-bearing)

**Shipped UI is English, carries no ADR ids, and fabricates nothing.** ADR
references belong in code comments, never in rendered text. A 404 branch returns
an EMPTY result plus "not available on this build" — never sample data:
`quality.tsx` built a seven-day trend from `Math.random()` with invented gate
failures, and `runAllGates` reported `ok: true, "Gate run initiated"` for a run
that never started. Language **detection** regexes stay — the bot answering in
the operator's language is intended runtime behaviour, not UI copy. Installation
defaults to English (`<html lang>`, narration locale).

**Don't chart a mechanism with no consumer.** The panel headline plotted
`learned_threshold` against 0.5 while the learner's own docstring says nothing
reads it to make a routing decision. Chart what the operator acts on — volume,
reliability, spend — especially when it was computed in the same pass and thrown
away.

**A recommendation needs a sample.** Withhold it below a real threshold and say
why; "100% over two turns" is one data point wearing a percentage. Unit cost
divides by PRICED turns, never by all turns.

**Chart colours are Corvin's amber, in their own `--viz-*` tokens.** Never alias
`--accent` as a data colour: it is a brand token that may be restyled and at
L 0.74 it is outside the dark lightness band for a data mark. Never put two
colour systems in one view (tier ramp + role swatch).

**A zero-findings sweep needs a positive control.** The German/ADR scanner
resolves `src/` relative to `web-next/`; run from the repo root it sees zero
files and reports success. Confirm the file count first.

→ Full reference: [layer-engines.md](docs/claude-ref/layer-engines.md) § The console as a production surface
→ ADR: See Corvin-Knowledge for ADR-0763, ADR-0764 (cross-page consistency: one window, named denominators, pinned en-US formatting)

---

## Console Event Loop Stays Free (load-bearing, 2026-11-06)

On a saturated Windows host a thread start costs 0.2–24 s, and the console wedged
(LISTENING, CLOSE_WAIT pile-up, "connection refused") whenever the event loop started a
thread, wrote the audit chain, or scanned a large file itself. Rules: blocking chain
writes from an async path go through an AWAITED `asyncio.to_thread` (never
fire-and-forget, order unchanged); thread pools are pre-warmed and long-lived
(`corvin_console/loop_health.py`) — don't create threads per request; periodic scans are
bounded (`max_scan_bytes`, depth-limited walks) and OPTIONAL ones skip a round while
`loop_health.host_saturated()`; audit/tripwire/integrity work never does. A stall is
recorded with MainThread's stack in `<CORVIN_HOME>/logs/loop-stall.log`. BOTH hosts wire
the module (`corvin_gateway.app._lifespan` — the live `corvin-webui.service` — and
`corvin_console.standalone`; until 2026-11-07 only standalone did, and the live install
had none of it). `kill -USR2 <console pid>` dumps every thread's stack to the journal
(py-spy needs ptrace, denied without sudo on Linux). The systemd watchdog
(`scripts/setup.sh` → `corvin-watchdog.service`) probes with `--connect-timeout 5 -m 30`:
a slow console is not a dead one — with `-m 5` it restarted the console ten times in one
hour of 5–7 s stalls, and the operator saw a console that "crashes and reconnects". The
stalls themselves were the KPI collector re-parsing AND re-verifying the whole 500 MB
chain every 15 s (`audit_metrics.aggregate(since=None)`, 7–10 s per pass): the all-time
projection is now incremental (byte-offset cursor, `verify_chain_incremental`); **no
periodic job may walk the whole chain** — bound it, read the tail, or carry a cursor.
Restarts are bounded by `--timeout-graceful-shutdown 15` (open chat WebSockets held every
stop for 90 s → SIGKILL), and the chat WebSocket closes with 4401/4404 AFTER `accept()`
(a pre-accept close is a 403 handshake = browser code 1006 = endless "reconnecting").

→ Full reference: [console-loop-health.md](docs/claude-ref/console-loop-health.md)

---

## Console Frontend — Prove the NEW Build Is What Loads (load-bearing)

Any change under `core/console/corvin_console/web-next/` is **not done when the source is
correct** — it is done when the browser demonstrably runs the NEW bundle. Source-correct +
stale-bundle has burned this repo repeatedly: the API answers 200, the UI still shows the old
placeholder, and debugging goes into the backend instead of into the three caches in front of it.
"Build succeeded" means *new code was added*, never *old code was removed*.

**Three caches sit between an edit and the screen:**

| Layer | Where | Cleared by |
|---|---|---|
| 1. esbuild pre-bundle | `web-next/node_modules/.vite/` | `rm -rf node_modules/.vite/` |
| 2. build artifact | `web-next/dist/` | rebuild — `scripts/console-deploy.sh` |
| 3. browser tab | the operator's machine | `console_auto_reload` flag, else `Ctrl+Shift+R` — **Claude cannot press it** |

**Use `scripts/console-deploy.sh` — it performs the sequence AND the proof:**

```bash
scripts/console-deploy.sh                      # clean rebuild + verify over the wire
scripts/console-deploy.sh --marker 'NewThing'  # additionally assert a string is bundled
scripts/console-deploy.sh --fast               # incremental (esbuild minify, ~24s)
```

It prints `LIVE assets/index-<hash>.js` only when the host actually serves the bundle
it just built, and exits 2 with the mismatch otherwise. It builds into `dist.next/`
and swaps, so `/console/` never stops answering mid-deploy (vite empties its outDir
first, which took the console down for ~13s per rebuild when building into `dist/`).
The previous build is kept at `dist.prev/` for rollback.

Two mechanisms keep this running without anyone remembering to:

| Mechanism | Covers | Notes |
|---|---|---|
| `corvin-console-watch.service` (systemd --user) | ANY source change, from any editor | polls an mtime fingerprint, debounces, then runs `console-deploy.sh --fast` |
| `.claude/hooks/console_autodeploy.sh` (PostToolUse) | Claude's own edits | starts the redeploy at the edit; skips when the watcher is running, so no double build |

The equivalent by hand, if you need to see each step:
```bash
cd core/console/corvin_console/web-next
rm -rf dist/ node_modules/.vite/     # a plain rebuild is NOT sufficient
npm run build
grep -rl '<marker string from the new code>' dist/assets/   # must hit ≥1 file
curl -s http://127.0.0.1:8765/console/ | grep -o 'assets/[^"]*\.js'  # must be the NEW hashes
```

**Restart rule.** `mount_static()` (`core/console/corvin_console/app.py:444`) decides ONCE at
boot. If the console booted while `dist/` was absent, it registered the 503 "build failed"
fallback route instead of the SPA mount and keeps serving it — a rebuild alone will NOT recover
it, only a restart will. When `dist/` existed at boot, `_SPAStaticFiles` resolves per request and
a rebuild is picked up live. **The import-time auto-build (missing `dist/index.html`) never runs
under pytest or with `CORVIN_CONSOLE_NO_AUTOBUILD=1`, and otherwise builds into `dist.next/` and
swaps under a lock** — until 2026-11-05 it built straight into `dist/` from every test process
that imported the console, three builds at once, and took the live SPA down meanwhile.

**A bare 404 on `/console` (not 503) is a BACKEND import failure, not a build problem.** The
live host is `corvin-webui.service` (`corvin_gateway.app` on :8765); it mounts the console
through an opt-in `try: from corvin_console import app` (ADR-0015), so an ImportError anywhere
in the console's ~120 route modules does not crash the boot — it removes `/console` AND every
`/v1/console/*` route from the process. Until 2026-09-17 that clause was `except ImportError:
pass`, so the journal showed nothing; 9433de4b had removed `get_optimizer` from
`core.learning.model_selection_optimizer` under `routes/model_selection_analytics.py`, the
running console pre-dated the commit, and the next `systemctl --user restart corvin-webui`
took the whole console down. Now the gateway logs `corvin_console is present but failed to
import` with the traceback, and `tests/test_console_app_importable.py` imports the console
app in a fresh interpreter with the unit's PYTHONPATH. On a 404: `journalctl --user -u
corvin-webui | grep 'failed to import'` first, then restart after the fix.

**Layer 3 — the browser tab.** With the `console_auto_reload` flag ON, an open tab
re-fetches the no-cache SPA shell every 3s, compares its entry-bundle hash against the
one it booted with, and reloads itself onto a new build (banner instead of reload while
the operator is mid-input, so typing is never discarded). See
`web-next/src/hooks/use-build-freshness.ts`.

**With the flag OFF — the default — tell the operator to hard-refresh**, explicitly, in
the same message that reports the change. Layer 3 is then the only cache Claude cannot
clear, and it is by far the most frequent cause of "the feature isn't showing". On any
invisible-frontend report, confirm the hard refresh FIRST — never open a backend
investigation before that.

**Cache-header invariant (`_SPAStaticFiles`, `core/console/corvin_console/app.py:23`) — do not
weaken:** content-hashed files under `assets/` get `public, max-age=31536000, immutable`; every
`text/html` response AND every `304` gets `no-cache` — including the bare `/console/` directory
index, which is not named `index.html` and once slipped through a path-based check. Inverting
either half is exactly how a browser keeps requesting deleted hashed bundles and the app hangs on
a perpetual "Loading…".

**A panel needs TWO registrations.** `PANELS` (`src/panels/registry.tsx`) mounts the
route; `NAV_GROUPS` (`src/components/layout.tsx`) draws the sidebar entry. `ConsolePanel.nav`
looks like it drives the sidebar and does not. Registering only the first mounts a route
nothing links to — which presents as "the console still shows the old build", and did, for
seven finished panels at once. `tests/unit/panel-nav-wiring.test.ts` fails on the next one;
a panel that is deliberately not in the sidebar goes in that test's `NAV_EXEMPT` set WITH a
reason. A `requiredFlag` must ALSO be listed in `GATED_FLAGS`
(`core/console/corvin_console/routes/capabilities.py`) or it resolves to false and the entry
stays hidden forever.
The ADR-0561 console manifest (`/v1/console/capabilities/manifest`) is **additive** to
`NAV_GROUPS`: `mergeManifestNav()` in `layout.tsx` appends manifest-only panels (plugins,
skills, installed) and never removes a static entry. Rendering the sidebar FROM the
manifest hid ~30 core panels on 2026-09-03, because the backend enumerates only the
panels it knows about. Keep the static list complete; let the manifest extend it.

**A sibling FILE silently shadows a page DIRECTORY.** `import("@/pages/foo")` resolves
`src/pages/foo.tsx` BEFORE `src/pages/foo/index.tsx` — file beats directory, with no
warning from vite, tsc or eslint. A new panel built as `pages/foo/` while the old
`pages/foo.tsx` still exists therefore compiles, bundles, mounts its route and renders
**the old page**, which presents exactly like a stale bundle and sends debugging into the
three caches or the backend. It happened to the ADR-2125 Vibe Dashboard: the directory
shipped 2026-08-26, `pages/vibe-engineering.tsx` kept winning, and the panel was
unreachable until the file was deleted on 2026-08-27 (ADR-0431). It happened AGAIN on
2026-09-17: 95ecc2b6 re-added `pages/vibe-engineering.tsx`, the route crashed on nine
404s, and the same commit routed `/app/model-cost-optimizer` to a page fetching
`/api/v1/...` paths that exist nowhere in this console. When a rewrite lands as
a directory, DELETE the same-named file in the same commit — never keep both — and prove
which one loads with a marker string only the new code contains
(`scripts/console-deploy.sh --marker '<string>'`), not by reading the diff.
`web-next/tests/unit/page-dir-shadow.test.ts` fails on the next sibling file; a
deliberately dead pair goes in its `SHADOW_EXEMPT` map WITH a reason.

**Children of `<Routes>` must be `<Route>` elements — never a component that returns them.**
react-router walks the `<Routes>` tree statically (`createRoutesFromChildren`) and throws
for any child whose type is not `Route`/`Fragment`. A `<PanelRoutes />` component in that
position type-checks, lints and builds, then kills the ENTIRE console at first render with a
message-less `Uncaught Error` (the invariant text is stripped in prod) — blank page, and it
presents like a stale bundle. It happened on 2026-09-03 (`<ManifestPanelRoutes />` in
`src/App.tsx`). Compute the routes in a hook that returns an array and splice `{routes}`
in. `tests/unit/app-routes-static.test.tsx` renders the real `<App />` and fails on the
next one.

**A "the old code is gone" assertion needs a POSITIVE control first.** A test that
greps the served assets for a removed string passes both when the string is gone and when
the check never looked at the file it lived in — and a route's chunk is lazily imported, so
its filename appears only INSIDE an eager bundle, never in `index.html`. Scanning the
shell's 8 assets therefore proves nothing about the panel in the 9th; it read as green for
a check that had zero reach (2026-09-15,
`tests/e2e/test_engine_config_real_data_e2e.py`). Crawl the chunk graph transitively, then
assert a string only the NEW code contains — and assert it BEFORE the absence check, so a
crawl that stops short fails loudly instead of passing vacuously. Same shape applies to any
"X no longer exists" claim: prove you reached X's home first.

**Must NOT do:** declare a frontend change "done"/"live" on a correct source diff alone ·
assert a string's absence from the bundle without a positive control proving the crawl
reached the chunk that string lived in ·
run `npm run build` without clearing `dist/` + `node_modules/.vite/` first · skip the
`grep` + `curl` proof that the served hashes are the new ones · report the change without
telling the operator to hard-refresh WHEN `console_auto_reload` is off · cache the SPA
shell as anything but `no-cache` · drop the `immutable` header from `assets/` · assume a
rebuild alone revives a console that booted without `dist/` · add a panel to `PANELS`
without a matching `NAV_GROUPS` entry (or a justified `NAV_EXEMPT` line) · build straight
into `dist/` and take the live console down for the length of the build · leave a
`pages/<name>.tsx` in place after moving that page to `pages/<name>/`.

---

## ADR Gate — Architectural Decision Records

**adr-gate is a standard quality discipline.** After every non-trivial task, follow the rubric
before declaring "done." HIGH BAR: default answer is **NO ADR needed**. Most tasks produce none —
that is correct and expected.

**Write ADR only when BOTH hold:**
1. Real design choice was made (chose A over B; constrains future code; genuine alternative existed)
2. At least one structural trigger: new protocol/wire-format/schema, security/compliance mechanism,
   irreversible default (fail-open/closed), cross-repo binding (≥2 repos), new layer-level contract

**Skip reasons:** bug fixes, pure refactors, config tuning, test-only/docs-only changes.
When skipping, name the reason in one sentence — never skip silently.

**Destination:** `Corvin-Knowledge/decisions/XXXX-short-title.md` (sibling repo). Numbering: max + 1.
Commit message: `adr: add ADR-XXXX — [title]`.

**Every ADR carries ADR-0264 frontmatter** (`id`/`status`/`depends_on`/`related`/`paths`/`docs`)
ahead of the prose — this is what makes an ADR a node `scripts/adr_graph.py` can traverse to
from a code path (`paths:`) or a doc path (`docs:` — the same surface `docs-as-definition-
of-done` keeps synced) instead of a document a reader must already have found. Never hand-fill
`superseded_by`; it is derived automatically from every other ADR's `supersedes` list. A
document-generator that emits an ADR-shaped artifact (e.g. Plugin-Builder's per-plugin ADR,
`core/plugins/plugin_builder/generators/adr.py`) carries the same schema, with a plugin-scoped
`id` (`{plugin_id}-ADR-0001`, never a bare `ADR-NNNN`).

**Must NOT do:** write ADR content into Corvin repo (ADRs live in Corvin-Knowledge only) ·
auto-skip security/compliance mechanisms without justification · declare "done" on structural
change without running this gate · leave a skip implicit · hand-fill `superseded_by`.

→ Full reference: [adr-gate.md](docs/claude-ref/adr-gate.md)
→ ADR: See Corvin-Knowledge repo for ADR-0264 (adr-decision-graph)

---

## Concept Gate — self-learning working-method archive

**Sibling gate to ADR Gate, same placement (end of task, before declaring "done"), same HIGH
BAR.** ADR Gate asks "does this decision need a record?"; Concept Gate asks "did I just execute
or discover a reusable WAY OF WORKING — not a one-off decision, not a one-off bug fix — that
would save real time if a future agent had it pre-loaded?" Default answer is **NO concept
needed**. Most tasks produce none — that is correct and expected, exactly like ADR Gate.

**Write/amend a concept only when at least one holds:**
1. The same investigation/fix/verification SHAPE recurred across 2+ distinct tasks in ways that
   weren't already duplicated code.
2. A structural fix (root cause, not symptom) generalizes beyond the one bug it closed, worth
   naming so the next similar bug gets the deep fix on the first pass.
3. A verification technique (live-VM proof, wheel-content inspection, deploy-then-curl-the-
   real-URL) proved decisive in a way that will recur.

**Skip reasons:** a single bug fix with nothing generalizable; a one-off tooling workaround;
already fully captured by an existing concept (amend it, never create a near-duplicate) or by a
Skill (if a ≤16 KiB behavioral snippet (ADR-2274) is genuinely sufficient, a full concept adds nothing). When
skipping, name the reason in one sentence — never skip silently, exactly like ADR Gate.

**Destination:** `/home/shumway/projects/Corvin-Knowledge/concepts/CONCEPT-NNNN-slug.md` (sibling repo, own numbering,
never `ADR-NNNN`). Fallback if Corvin-Knowledge is unreachable: `CorvinOS/docs/concepts/`. Commit
message: `concept: add/amend CONCEPT-NNNN — [title]`.

**A concept is not an ADR and not a Skill** — it is the narrative middle layer: *why* a way of
working keeps paying off, with real evidence (cited commits/tasks), Alternatives Considered, and
an explicit "when NOT to use" boundary — the same depth ADR-0264 models, applied to process
instead of architecture. Every durable concept SHOULD mint or update a companion SkillForge
skill (`skill_create`/`skill_promote`, `type: learned-experience`, `scope: project`) whose body
distills the Method section (≤16 KiB, ADR-2274) and points back at the full concept file for depth — this is
what makes the archive genuinely *self-learning*: the concept is what a human (or a future
agent doing a deep read) consults; the skill is what gets auto-injected and auto-graded into
ordinary turns without anyone having to remember the concept exists. Record the skill name in
the concept's `skills:` frontmatter field.
**A freshly minted skill needs one bootstrap grade before it does anything** —
`skill_inject.py`'s injection gate excludes `n_grades < 1 or mean_score <= 0` by default, and a
brand-new skill has no organic path to its own first grade (auto-grading only scores skills that
were already injected). Immediately call `skill_grade` once with a score capped at the
codebase's own `_AUTO_GRADE_CAP_MAX` (0.3) and notes disclosing it as a manual seed, not earned
usage — real grades accrue from there. Skipping this step means the skill sits inert on disk
forever, which is exactly the gap adversarial review of this mechanism found the same day it was
built (see CONCEPT-0001's Amendment).

**Operator notes are first-class.** Every concept file has an `## Operator Notes` section,
append-only, timestamped, human-authored. AI amendments NEVER edit or remove anything under
that heading — they may only add a new dated sub-entry above it, exactly like ADR-0264-style
amendments are prepended under "Status," never rewriting prior text.

**Must NOT do:** write concept content into the CorvinOS repo when Corvin-Knowledge is reachable ·
create a near-duplicate concept instead of amending the existing one · edit or delete anything
under an existing concept's `## Operator Notes` heading · mint a SkillForge skill above a
persona's namespace-gate prefix (skills created under the `assistant` persona must be named
`assistant.<name>` — see `corvin_operator/skill-forge/README.md`'s namespace-gate section) · declare
"done" on a task that clearly meets a Concept Gate trigger without running this gate · leave a
skip implicit.

→ Full reference: [concept-gate.md](docs/claude-ref/concept-gate.md)
→ Concept: See Corvin-Knowledge repo for concepts (0001, 0002, 0008, etc.)
→ Skill: `assistant.corvinOS_live_report_root_cause` (project scope, `learned-experience`)
→ Skill: `assistant.corvinOS_reachability_review` (project scope, `learned-experience`)

---

## E2E Wiring Proof — reachability + functional proof (load-bearing)

**Sibling gate to ADR Gate.** ADR Gate asks "does this decision need a record?"; this gate asks
"does this code actually run, and can I prove it?" New code is unreachable until proven
otherwise — a unit test proves a function returns the right value *when called*, not that
anything in the running system *calls* it. CorvinOS has shipped this exact failure class before
(plugin types that register but are never invoked; an auth invariant unit-tested but reachable
from zero live call sites) — both were "tested," both were dead.

**Fires on:** any new function/endpoint/route/CLI command/UI component/plugin/hook/bridge handler
intended to be reachable from outside its own file. Skips trivial edits, pure refactors with
existing E2E coverage, config tuning, and explicitly-marked WIP prototypes.

**Two-phase gate:**
1. **Reachability proof (cheap, first):** find ≥1 real call site outside the definition file
   AND outside test files, traceable to a real trigger (route table, CLI registration, UI render
   tree, plugin registry, cron config, message-bus subscription). Zero found → **block**,
   dispatch `root-cause-by-layer` — fix the wiring, don't lower the bar.
2. **Generate/extend one E2E test, then run it (only after Phase 1 passes):** the test MUST go
   through the real transport/interface boundary — an actual HTTP request, CLI subprocess,
   browser interaction, plugin-registry dispatch, bridge message, or MCP tool call. **Hard rule:**
   a test that imports the target directly and calls it, skipping that boundary, is a unit test
   wearing an E2E label and does NOT satisfy this gate. Capture the real execution evidence
   (exit code/output) — a bare "I added a test" claim does not close the loop.

**Infeasibility exception:** when the real entry point genuinely can't be driven end-to-end
(hardware dependency, unavailable external system), name the reason explicitly — never skip
silently. Phase 1 still applies unconditionally.

**Must NOT do:** declare a new-entry-point task "done" without this gate · treat "unit tests
pass" as equivalent to "reachable and works end-to-end" · write an E2E test that bypasses the
real transport/interface boundary and call it satisfying · mock the exact component under test
inside its own "E2E" test · leave an infeasibility skip implicit.

→ Full reference: [e2e-wiring-proof-standard.md](docs/claude-ref/e2e-wiring-proof-standard.md) (standard definition) ·
[quality-discipline.md](docs/claude-ref/quality-discipline.md) (LDD context) ·
Skill: `assistant.e2e_wiring_proof` (auto-injected, learned-experience)

---

## Language

**All repository content: English.** Includes: source code, docs, SVGs, inline comments, commits.

**User-facing runtime text: Defaults to English.** Bot answers in user's language (German/English)
at runtime per `adapter.py` system prompt — that is runtime behavior, not repo content.

---

## Chat Status Markers (ADR-2269, CONCEPT-0114)

**Vocabulary (one meaning per icon):** ✅ done/verified · ❌ failed/broken · ⚠️ warning/risk ·
ℹ️ note · 🔍 investigating, still open · ⏳ running/waiting · 💡 suggestion · 📌 decision/result.
**Source of truth:** `corvin_operator/bridges/shared/status_markers.py` (`STATUS_MARKERS`,
`status_marker_rule()`, `icon()`). Every chat surface reads it; no other copy of the icons may exist.

- **Interactive Claude Code sessions** follow the same rule in their own replies: sparingly, one icon
  at the start of a line in result/step/test lists, never as decoration, and ✅ only for verified results.
- **Never** in code, code comments, commit messages, PR text, file names, logs, JSON/YAML or
  machine-read output. In chat-output code, take the icon from `icon(name)` / `_status_icon(name)`,
  never a literal: `test_status_marker_literals.py` fails on a new literal in a chat-output module.
- Copilot, ACS, the gateway dispatcher and the L38 A2A worker are deliberately outside the rule (ADR-2269).

---

**For full details, read the ref files in `docs/claude-ref/` as tasks require them.**

---

## Phase 3: Learning Infrastructure (ADR-0314+)

**Status:** Phase 3.1 (ADR-0314) COMPLETE ✅ (event store + outcome sink = register L03, state A)  
**Scope:** Event schema, persistence, async emission  
**Tests:** 34 learning + 174 skill tests (208 total) green

Phase 3 builds the learning layer on top of Phase 2 (Skill System). It enables confidence scoring, user feedback loops, decision history, and attention budgeting.

**ADR-0314 (Learning Infrastructure):**
- Event schema: 8 immutable learning event types (confidence, feedback, outcome, preference, attention, metric)
- Persistence: EventStore with date-partitioned JSON storage + audit trail integration
- Emission: EventEmitter (async queue, non-blocking, fire-and-forget on queue full)
- Integration: Wired into SkillSystemIntegration

**Tenant isolation:** All queries filtered by tenant_id (per GDPR Art. 5, 6, 32).

**Compliance notes:**
- Learning events are audit-logged and hash-chained (GDPR Art. 30, 32) — audit-FIRST and fail-closed since 2026-09-03: `event_persistence.EventStore.write_event` refuses (RuntimeError) when the core chain write does not commit, and the store is tenant-bound (ADR-0563)
- No PII in payloads (validation in downstream ADRs)
- 90-day retention default (ADR-0319 will enforce)

**Downstream ADRs (Phase 3.2–3.8):**
- 0315: Confidence Intervals (relevance/reliability scoring)
- 0316: Decision History (user choice tracking)
- 0317: Outcome Feedback (closed-loop learning)
- 0318: Style Preferences (user model)
- 0319: Attention Budget (finite attention constraint)
- 0320: Metric Collection (aggregation pipeline)
- 0321: Reporting Dashboard (observability UI)

**Must NOT do (ADR-0314 constraints):**
- Don't emit untyped payloads (use frozen dataclasses)
- Don't skip tenant_id isolation (every read/write must filter)
- Don't weaken schema immutability (LearningEvent is frozen)
- Don't bypass audit chain (write_event writes the core chain FIRST; no chain commit → no disk record)

→ Full spec: See Corvin-Knowledge repo for ADR-0314 (learning-infrastructure-event-schema)

**Learning-system register (ADR-2281, load-bearing):** `core/learning/learning_systems.yaml` is
the single statement of which learning systems exist and their state — **A** live and read,
**B** live but shadow / no reader (with its `intake`), **D** retired by ADR-2282. Never call a
system wired, live or complete here or in docs unless its register entry is A. CI holds it:
`tests/learning/test_learning_systems_register.py` (callers exist, B has intake, D resolves,
docs table equal), the reachability ratchet (`scripts/learning_reachability.py`, shrink-only
baseline; a new unreachable learning module fails) and the call-site pins
(`tests/learning/test_learning_call_site_pins.py`). → [learning-loop.md](docs/claude-ref/learning-loop.md) § register

**Loop closure (ADR-0613, 2026-09-06 — load-bearing), as the register states it:** the writer
side is A — Sink = `TaskManager.record_event` → `core/learning/outcome_sink.py` (OUTCOME per
finished task, tenant from the task's own metadata; register L03), Store =
`event_store.EventStore.write_event` audit-FIRST (core chain record, then disk; no chain commit →
no disk record), feedback through the ADR-0534 gate (L04). The router side is B — Source =
`delegation_policy.route_and_record` runs `os.delegation_router` in SHADOW (bundled answer
stands; decision audited + ledgered, L12), and the `SkillAdapter` config (versioned, under
`CORVIN_HOME`, rollback-able) that operator feedback writes is READ by `DelegationRouterSkill`
only in a cleared Phase 2 (L05, ADR-2092 gates). Console `/v1/console/learning/*` is real and
audited — never mock.
**Must NOT do:** let the shadow path alter routing · hard-wire `~/.corvin` anywhere in
learning/skills (`core/paths/tenant.py::corvin_home` honours `CORVIN_HOME`) · reintroduce
mock answers on learning endpoints · persist the free-text feedback `reason`.
→ Reference: [learning-loop.md](docs/claude-ref/learning-loop.md)

---

## Skills 2.0 as Agentic Control Plane (load-bearing)

**ARCHITECTURE VISION (2026-09-01):** CorvinOS transforms from **task-runner** → **agentic operating system**
by making **Skills 2.0 the unified control plane**. Every subsystem (routing, state, orchestration, security,
learning, deployment) becomes a swappable Skill — written in hybrid code (deterministic Python + LLM-generated
logic), versioned, composable, and self-learning via ADR-0314's feedback loop.

**Core Principle (design intent — what is live is the register's A entries, not this list):**
A Skill is NOT a static prompt; it is a **program** that:
- Owns a domain (delegation routing, context adaptation, workflow optimization, security enforcement)
- Executes deterministic Python (sync I/O, caching, local decisions — fail-fast, auditable)
- Calls LLM on demand (e.g., `/router classify_request` → LLM picks delegation strategy)
- Learns via feedback (confidence scoring, outcome signals, optimizer loop per ADR-0314)
- Composes with other Skills (dependencies declared, topological sort, DAG validation per ADR-0535)
- Versioned & deployed (semantic versioning, canary rollout, in-flight freeze per ADR-0533)
- Observable (telemetry, execution traces, decision logs → Vibe dashboard)

**Why now:** ADR-0314 (Learning) + ADR-0532-0535 (OS-Skills) together unlock this. Learning infra provides
feedback signals; Skills infra provides the execution model. Together they make Skills self-optimizing.

**Five Layers of Control Plane Replacement (ADR-0532 Roadmap):**

The **Status** column is the load-bearing one: a Skill that is registered at boot
is NOT thereby wired. Before 2026-10-11 this table said two of the five had no production
caller; L22, L16 and L34 do have shadow call sites (below). Saying a Skill is wired when it
is not is what made a whole "E2E wiring proof" suite vacuous (2026-09-07 round-4 review, F6). Update this column in the same commit that adds or removes a call site. Since 2026-10-25 each status
is the state of the system's entry in `core/learning/learning_systems.yaml` (ADR-2281); all five are
**B** — their call sites run in shadow and nothing acts on their output yet.

| Layer | Today | Tomorrow (Skills 2.0) | Status (2026-10-25, = register) | ADR | Timeline |
|---|---|---|---|---|---|
| **L5: Routing** | Hardcoded persona → engine mapping | `os.delegation_router` Skill (LLM-classified by task type) | **B (register L05 + L12): shadow call sites on bridge + console** — `delegation_policy.py::route_and_record`, one ledger row per OS turn (`<tenant>/learning/routing/routing_ledger.jsonl`) joined to its outcome. Phase 2 (`CORVIN_ACP_PHASE=phase2_dual_write`) is REFUSED and audited until the ADR-2092 gates hold (Skill booted FOR THE TURN'S TENANT — registered, admitted, not auto-disabled; a console tenant other than the process/boot tenant is `skill_not_booted` and its shadow evidence never accrues, 2026-11-05 — no rollback, ≥500 decisions + join ≥0.95 + proxy evidence per surface); then the Skill may only de-escalate to native, audit-first. `phase2_real` is always refused. Bridge boots the registry since 2026-09-28 (before: zero L5 records, 43 MB chain). **Measured 2026-10-11: Phase 2 had no subject** — the bundled rule never delegated on either surface (console 131, bridge 560 decisions, 0 delegating; the Skill only de-escalates TO native). `monitoring/readiness.py` now says `no_delegation_subject` instead of `insufficient_samples`. `spec.web_chat.worker_engine` was set to `acs` on 2026-10-11 (operator decision) and the first delegating decision followed; the learned router config (`confidence_threshold`) is read and acted on only by the gated Phase 2 path (a shadow turn does not read it). **Measured 2026-10-25 (T-0280, register L05/L12): not ready on either surface** — console 365 decisions, join 0.923 (`insufficient_samples`); bridge 962, join 0.989 (`console_soak_incomplete`) | ADR-0532 Phase 1, ADR-2092 | Weeks 2–4 |
| **L10: Context** | Snapshot → prompt injection | `os.context_adapter` Skill (learns user/task patterns) | **B (register L11): shadow** (2026-09-26) — CEL stage `l10_adapter` (`corvin_operator/context_engineering/stages/l10_adapter.py`, in DEFAULT + ACTIVE pipeline) calls `adapt_context_l10` per turn via `pipeline.build_context` when `vibe_engineering` is on. Audited (`skill.executed` + `context.adapted`), never changes the served brief. Runs ONLY where `boot_skills` booted an audited registry for the turn tenant — gateway/console, and since 2026-09-28 the bridge adapter boots one too (`adapter._boot_acp_skills`, ADR-2092 G0), so the stage is no longer skipped there for want of a registry. NOT yet proven by a bridge E2E: the bridge runs CEL only on the real-spawn path, which `ADAPTER_FAKE_CLAUDE` bypasses. E2E: `tests/e2e/test_os_skills_l5_l10_wiring.py::TestL10ProductionCallSite`. **A hand-authored `spec.context_engineering.pipeline` replaces the defaults and must list `l10_adapter` itself** — the live tenant did not, so the stage never ran there (0 `context.adapted`) until 2026-10-11; `resolve_pipeline` now warns once when it is missing | ADR-0532 Phase 1 | Weeks 2–4 |
| **L22: Workflow** | Stateless request/response | `os.workflow_optimizer` Skill (learns execution chains) | **B (register L11): shadow** — `adapter.py::_resolve_os_model_bundled` (via `workflow_optimizer_wrapper`) compares per turn and never changes the answer; 636 live `skill.executed` (2026-10-11). Nothing consumes its advice yet | ADR-0532 Phase 2 | Weeks 6–10 |
| **L16: Security** | Config-driven gates | `os.security_orchestrator` Skill (learns attack patterns) | **B (register L11): shadow, rarely reached** — `auth_elevation.py` runs a shadow comparison only on elevation attempts; 0 live `skill.executed` so far (plausible, unproven) | ADR-0532 Phase 3 | Weeks 11–18 |
| **L34: Data Flow** | Hardcoded validators | `os.flow_guard` Skill (learns safe data shapes) | **B (register L11): shadow** — `spawn_gates.py::check_l34` compares per spawn and never changes the gate; 1974 live `skill.executed` (2026-10-11). Nothing consumes its advice yet | ADR-0532 Phase 4 | Weeks 19–24 |

**Implementation Roadmap (3 Phases, 8–12 weeks, ~2600 LoC + skills library):**

**Phase 1 (Weeks 1–4): Foundation**
- Deliver `os.delegation_router` Skill + `os.context_adapter` Skill (2 minimal skills)
- Wire into L5 (auto-routing) + L10 (context engineering) — **both in shadow, register state B: L5 call sites on bridge + console (L05/L12, ADR-2092, E2E through `adapter.process_one`); L10 stage on console (L11), registry now booted on the bridge but its bridge run is unproven**
- Prove E2E: real requests flow through Skills, learning events emitted to ADR-0314
- Tests: 25 E2E, 12 adversarial (crash recovery, timeout isolation, PII leakage)
- Blocker: ADR-0532 Phase 1 + ADR-0533 manifest schema + ADR-0808 feedback integration ready
- Deliverable: `core/skills/os_skills/` directory with routing + context skills + test suite

**Phase 2 (Weeks 5–10): Learning Loop**
- Wire ADR-0314 feedback into Skills → optimization loop
- Add `os.workflow_optimizer` (learns execution chains from user feedback)
- Build dashboard (Vibe → OS-Skills observability panel)
- Tests: 40 E2E + 18 adversarial (optimization convergence, stale feedback, feedback injection)
- Blocker: ADR-0808 (feedback integration) accepted
- Deliverable: Learning loop E2E, dashboard, 2 skills composition-ready

**Phase 3 (Weeks 11–24): Scale & Ecosystem**
- Ship 2 more Skills (`os.security_orchestrator` + `os.flow_guard`)
- Marketplace integration: Skills as discoverable, installable OS subsystems
- Community contrib gate: review checklist for Skill authors
- Tests: 60 E2E + 25 adversarial (marketplace attack surfaces, skill conflicts, versioning)
- Blocker: ADR-0535 (composition), ADR-0536 (marketplace, TBD)
- Deliverable: v2.0 production-ready, Skills marketplace live

**Integration with Compliance (ADR-0232/0233 — non-negotiable):**

| Mechanism | Skill Constraint | Enforcement |
|---|---|---|
| **Audit chain (LOAD-BEARING)** | Every Skill decision + internal state change MUST log via `audit_backend` (appendix-only) | Boot tripwire checks before any Skill runs; audit trail hash-chain verified on every Skill load |
| **Skill-Internal Audit** | All Skill.execute() calls, config changes, feedback processing, optimization steps → audit event | `SkillAuditEvent` (immutable, tenant_id, timestamp, skill_id, input, output, latency, errors, lom) |
| Consent gate | Skill output validated against user consent (L16) | Fail-closed: deny on any PII signal, no bypass |
| House-rules (L44) | Skill code CANNOT disable `house_rules_enforcer()` | Compiled into Skill manifest as immutable `required_checks` |
| Bot disclosure | Skill decisions attributed in transparency log | Every Skill event includes `skill_id`, `version`, `lom` (line-of-moral-responsibility) |

**Integration with Learning Infrastructure (ADR-0314 — self-optimizing):**

```
Skill Execution Loop:
  1. Input → Skill.execute() [deterministic Python]
  2. Emit SkillExecutedEvent (input, output, latency, errors)
  3. User gives feedback (→ FeedbackEvent)
  4. Optimizer reads {FeedbackEvent, SkillExecutedEvent}
  5. Adjusts Skill config (e.g., router thresholds, context window, retry strategy)
  6. Next invocation uses tuned config (register state B: acted on only in the gated Phase 2)
  7. Dashboard shows confidence score, convergence rate
```

Feedback types (ADR-0314):
- `outcome_feedback` — "was that routing decision correct?" (yes/no/other)
- `preference_feedback` — "prefer this style next time" (LLM, deterministic, neither)
- `confidence_score` — estimated P(Skill makes correct decision | input)
- `metric_observed` — latency, error rate, cost — optimizer adjusts thresholds

**Audit-First Design (LOAD-BEARING):**

Every Skill is a black box from compliance perspective — internal behavior MUST be fully observable via audit trail.

| Stage | Audit Event | Payload | Immutability |
|---|---|---|---|
| **Skill Load** | `skill_loaded` | skill_id, version, config_hash, boot_layer, dependencies, required_checks | Hash-chain verified |
| **Skill Execute** | `skill_executed` | skill_id, version, input, output, latency_ms, errors, lom, tenant_id | Audit-backend appendix-only |
| **Feedback Received** | `skill_feedback` | skill_id, feedback_type (outcome/preference/confidence/metric), signal, timestamp | Audit-backend appendix-only |
| **Config Optimized** | `skill_config_updated` | skill_id, version, param_delta, confidence_before/after, reason | Audit-backend appendix-only |
| **Skill Disabled** | `skill_disabled` | skill_id, reason, requestor, timestamp | Audit-backend appendix-only |

No Skill is a black box: audit trail proves what it did, when, to whom, with what result. **No audit bypass, no silent optimization.**

**LDD for Skills — Dialectical Reasoning Only (SPECIALIZED CYCLE):**

Standard LDD (12 layers) is overkill for Skill changes. Skills use a **lightweight 2-gate cycle:**

| Gate | When | What |
|---|---|---|
| **Gate 1: Dialectical Reasoning** | BEFORE any Skill change (config tuning, feedback-loop adjustment, dependency change) | `/dialectical-reasoning` — argue for/against the change, surface hidden assumptions, confirm tradeoffs |
| **Gate 2: E2E Wiring Proof** | AFTER coding, before merge | Real E2E test proving the Skill runs end-to-end + audit event is emitted + feedback loop processes it |

**NOT required for Skills:** full LDD k=1–5, `docs-as-definition-of-done`, `e2e-driven-iteration` per task, Concept Gate (use existing CONCEPT-XXXX instead).

**Required for Skills:** Dialectical reasoning (surface design choices) + E2E proof (Skill is called and audited).

Example workflow:
```
# 1. Propose Skill change
/dialectical-reasoning
  Is tuning os.delegation_router's confidence_threshold from 0.7→0.65 correct?
  Argue: for/against, alternatives, risks

# 2. Code + test
core/skills/os_skills/delegation_router.py [edit]
tests/skills/test_delegation_router_e2e.py [add/edit E2E test]

# 3. E2E proof
pytest tests/skills/test_delegation_router_e2e.py -v
# Must show: Skill.execute() called → output produced → SkillAuditEvent logged

# 4. Audit verification
grep "skill_executed.*delegation_router" ~/.corvin/audit.jsonl | tail -1
# Must show: output matches test expectation + lom (line-of-moral-responsibility) present

# 5. Commit + no ADR skip needed
# (Skills inherit ADR requirement from their parent L-layer ADR; incremental tuning is [skip-adr-check])
```

**Must NOT do (hard rules):**

- **Don't hardcode** subsystem logic outside Skills — every L-layer contract must be a Skill
- **Don't skip Dialectical Reasoning** for Skill changes — surface assumptions, confirm tradeoffs (cheap, mandatory)
- **Don't merge without E2E proof** — unit tests ≠ called; prove real execution + audit event
- **Don't audit-bypass** — every Skill.execute() + feedback + optimization MUST log (no silent learning)
- **Don't weaken feedback loop** — no opt-out, no stale-feedback bypass, no learning-off flag
- **Don't let Skill disable compliance** — audit chain, consent, house-rules are meta-Skills (immune to versioning/disable)
- **Don't leak PII into Skill manifests** — manifests are public; learned params must be scrubbed
- **Don't add OS-level Skill without ADR** — one ADR per new L-layer Skill (after ADR-0535)
- **Don't fork SkillForge architecture** — one `skill_forge/` registry, not `skill_forge_v2/`, `os_skill_builder/`, etc.

→ Full reference: See Corvin-Knowledge repo for ADR-0532–0535 (os-skills-architecture through composition-dependencies)
→ Implementation: `/home/shumway/projects/Corvin-Knowledge/implementation/ADR-0532-IMPLEMENTATION-PLAN.md` (detailed roadmap, risk matrix, phase gates)

---

## Audit Chain as Ground Truth — Complete User Proof (load-bearing)

**CORE PRINCIPLE:** CorvinOS is a **proof system**. Every action — plugin load, Skill decision, A2A dispatch, consent check, data flow — creates an immutable audit event. Together they form a **complete, tenant-scoped proof of work** that the operator can inspect, verify, and cite. This is NOT just logging; it is the system's memory and legal foundation.

**What Gets Audited (Everything):**

| Subsystem | What | Event Type | Payload | Chain Link |
|---|---|---|---|---|
| **Plugins** | Load, init, execution, error, disable | `plugin_loaded`, `plugin_executed`, `plugin_disabled` | plugin_id, version, boot_layer, input, output, error, tenant_id | Hash-chained |
| **Skills 2.0 (ACP)** | Execute, config, feedback, optimization | `skill_executed`, `skill_config_updated`, `skill_feedback` | skill_id, version, input, output, latency, lom | Hash-chained |
| **Consent / House-Rules** | Consent given, checked, denied | `consent_granted`, `consent_checked`, `house_rule_denied` | user_id, consent_type, tenant_id, timestamp | Hash-chained |
| **A2A (App-to-App)** | Task received, processed, result sent | `a2a_task_received`, `a2a_task_executed`, `a2a_result_sent` | task_id, source_app, target_app, tenant_id, payload_hash | Hash-chained |
| **Audit System Itself** | Chain verification, key rotation, snapshot | `audit_chain_verified`, `audit_key_rotated`, `audit_snapshot` | chain_height, last_hash, verification_result | Self-verifying |
| **Learning (ADR-0314)** | Feedback received, config optimized | `learning_event_received`, `optimizer_config_updated` | event_type, skill_id, signal, confidence_delta | Hash-chained |
| **Context Engineering** | Snapshot taken, context adapted | `context_snapshot`, `context_adapted` | context_id, tenant_id, user_id, preserved_fields, added_fields | Hash-chained |
| **Data Flow Guard (L34)** | Input classified, flow allowed, blocked | `data_flow_classified`, `data_flow_allowed`, `data_flow_blocked` | data_class, engine, dest, reason | Hash-chained |

**Tenant Isolation (GDPR Art. 5, 6, 32):**

Every audit event is **immutable and tenant-scoped:**
```
{
  "tenant_id": "<tenant>",                    # Fail-closed: null tenant → denied
  "timestamp": "2026-09-01T12:34:56.789Z",
  "event_type": "skill_executed",
  "skill_id": "os.delegation_router",
  "input": "classify_request(...)",
  "output": "route_to_agent=opus",
  "latency_ms": 42,
  "lom": "assistant.Forge::route_request:L237",  # Line of Moral Responsibility
  "hash": "sha256(...)",                      # Chained to previous event
  "prev_hash": "sha256(...)"                  # Immutable backward reference
}
```

Queries: All reads filtered by `tenant_id`. No cross-tenant leakage.

**Why This Matters (Proof System):**

1. **Operator Proof:** "Show me every Skill decision for task XYZ" → audit trail proves what happened, when, to whom
2. **Compliance Proof:** "Does CorvinOS respect consent?" → audit shows every consent check + decision (accept/deny + reason)
3. **Security Proof:** "Was this A2A task really processed?" → audit shows source, destination, payload hash, result, no tampering
4. **Learning Proof:** "Did the Skill really learn?" → audit shows feedback received, config before/after, optimizer delta
5. **Auditability (GDPR Art. 30):** Every event is attributed, timestamped, signed; no silent operations

**Integration with LDD + Dialektical Reasoning:**

When designing any new subsystem (Plugin, Skill, A2A handler, Consent gate):

| LDD Phase | What | Audit Implication |
|---|---|---|
| **k=1 (Dialectical)** | Surface design choice | "What audit events will this subsystem emit?" *must* be answered before code |
| **k=2 (E2E)** | Prove it works | E2E test must verify: (1) subsystem does X, (2) audit event Y is logged, (3) hash-chain intact |
| **k=3 (Red/Green)** | Iterate | Each iteration updates audit schema if needed (immutable: never delete prior events, only append) |
| **k=4–5 (Refinement)** | Polish | Audit schema is finalized; all future instances follow it |

**Mandatory Dialectical Prompts:**

Before coding any new Skill, Plugin, or A2A handler:
```
/dialectical-reasoning
  "New Skill: <name>"
  
  Questions to surface:
  1. What audit events will this Skill emit (input, output, config changes)?
  2. What tenant scopes will it cross (single tenant, multi-tenant)?
  3. Are all events immutable + hash-chained?
  4. Can an operator reconstruct the Skill's entire behavior from audit logs?
  5. Are there any "silent" operations (optimizations, cleanups) that should be audited?
```

**E2E Wiring Proof (must include audit verification):**

```bash
# 1. Run the Skill / Plugin / A2A handler
pytest tests/test_skill_xyz.py::test_e2e -v

# 2. Verify audit events were logged
grep "skill_executed\|plugin_loaded\|a2a_task_executed" ~/.corvin/audit.jsonl \
  | jq -c 'select(.skill_id == "os.xyz" or .plugin_id == "xyz")'

# 3. Verify hash-chain integrity
# NOTE: scripts/verify_audit_chain.py does NOT exist (verified 2026-09-27); the chain is
# verified at boot by the ADR-0232 tripwire (tripwire.py::assert_all)
# Output: ✅ Chain intact (N events, N-1 hash links verified)

# 4. Commit only if audit proof succeeds
git add ... && git commit -m "feat(xyz): description [audit-verified]"
```

**Must NOT do (absolute):**

- **Don't code without Dialectical audit design** — audit schema is not an afterthought
- **Don't emit unattributed events** — every event must have tenant_id, timestamp, lom, event_type, hash
- **Don't merge without hash-chain verification** — E2E tests MUST verify `prev_hash` + `hash` integrity
- **Don't weaken tenant isolation** — audit reads MUST filter by tenant_id; no fallback to "any tenant"
- **Don't alter past audit events** — immutable append-only; never update/delete/rewrite
- **Don't silently optimize** — if a Skill optimizes config (ADR-0314), emit `skill_config_updated` event with delta
- **Don't skip audit for "internal" operations** — Plugin init, context adaptation, data flow guard—all audited
- **Don't assume audit is "just logging"** — it is the system's proof of work and legal foundation (GDPR Art. 30, 32)

**Audit Verification Workflow (for operator + auditor):**

```bash
# Inspect full proof for a task
corvin audit show-task <task_id>
# Output: full chain of events for this task across plugins, skills, consent, data flow

# Verify chain integrity (daily)
corvin audit verify-chain --tenant=_default
# Output: ✅ Chain height 142857, all hashes verified, 0 gaps

# Extract proof for compliance report
corvin audit export --tenant=_default --format=pdf --since=2026-09-01 --until=2026-09-30 \
  --events=skill_executed,plugin_loaded,consent_granted,a2a_task_executed
# Output: compliance-report-2026-09.pdf (auditor-ready, signatures included)

# Trace a Skill decision (operator debugging)
corvin audit trace skill os.delegation_router --task=<task_id>
# Output: every event in the chain (config → execute → feedback → optimize)
```

→ Full audit spec: See ADR-0232/0233 (boot tripwire, chain integrity), ADR-0537 (audit event schema + LoM cryptographic binding), RFC 3161 (TSA timestamping)
→ LoM Binding (Gap 2, MEDIUM): ADR-0537 binds each LoM cryptographically to source code via SHA256 (lom_hash field), preventing spoofing attacks
→ Integration: Every new ADR MUST define its audit events (required frontmatter field: `audit_events`); every audit event carrying LoM must include lom_hash for verification

---

## Audit Chain Completeness — 100% Coverage (ADR-2040–2044, Load-Bearing)

**Status:** 🟡 **PARTIAL (measured 2026-09-27 with `scripts/verify_audit_event_completeness.py`,
which PASSES)** — the rule below is load-bearing; the completeness it claims is NOT achieved.
778 `EVENT_SEVERITY` entries, 701 `_EVENT_ALLOWLIST` entries, 0 allowlisted without a
severity. 77 severity entries have no allowlist: 0 emitted without one (the gate), 13 left on
the vocabulary floor by design (listed with reasons in the script), 64 with no emitter in the
repo. Separately, a literal scan finds 202 event names (2026-10-25) passed to a writer with NO
`EVENT_SEVERITY` entry at all (defaulted to INFO, details floored). Since 2026-10-25 that scan
is a shrink-only ratchet: `scripts/audit_unregistered_baseline.json` holds today's names, a NEW
name fails the gate (`audit-completeness.yml` now runs on every `*.py` change), a name that got
registered is a note (`--shrink-baseline`); `--list-unregistered` shows them. ADR-2040 stays PROPOSED. The per-subsystem percentages in
the table below are self-reported, not measured.

**RULE: ALL Subsystems MUST Audit 100% of Actions. Zero silent operations.**

### Coverage by Subsystem (Phase 1–2 Implementation)

| Subsystem | Layer | Events | Status | ADR | Coverage |
|---|---|---|---|---|---|
| **OS-Kern (Layers 1–44)** | Multi | 70+ | ✅ Complete | ADR-2040 | 100% |
| **Worker Engines (L22/25)** | Compute | 15+ | ✅ Complete | ADR-2041 | 98% |
| **A2A (L38)** | RemoteTrigger | 23+ | ✅ Complete | ADR-2042 | 97% |
| **Plugins (L4)** | Lifecycle | 4 | ✅ Complete | ADR-2043 | 100% |
| **Skills 2.0 (ACP)** | Routing/Learning | 6+ | 🟡 Partial | ADR-2044 | 80% |

**Total Events (measured 2026-09-27):** 778 in EVENT_SEVERITY, 701 in _EVENT_ALLOWLIST (gap explained above)

### Audit Event Registration (MANDATORY)

**Every new subsystem function MUST register events in TWO places:**

1. **EVENT_SEVERITY** (`corvin_operator/forge/forge/security_events.py`, `EVENT_SEVERITY: dict[str, str]`)
   ```python
   "subsystem.action_name": "INFO",  # or "WARNING", "ERROR", "CRITICAL"
   ```

2. **_EVENT_ALLOWLIST** (same file, `_EVENT_ALLOWLIST: dict[str, frozenset[str]]`)
   ```python
   "subsystem.action_name": frozenset({"field1", "field2", "tenant_id"}),
   # Never: secrets, PII, user input. Free-text keys (reason/error/...) are
   # PII-scanned on every event regardless.
   ```

**Failure to register → the record is still written, but at default severity INFO and with
its details cut to the generic vocabulary floor (unknown keys dropped, named in
`_dropped_fields`) → compliance gap.**

### Phase 1 Critical Events (Registered; 3/8 Wired — verified 2026-09-26)

Same distinction as Phase 2 below: "registered" is not "wired". The earlier text named
call sites that do not exist — the only non-test, non-registry occurrence of the five
NOT WIRED names is the checklist in `scripts/verify_audit_completeness.py`.

**Layer 10 (Context Engineering):**
- `context.snapshot_created`, `context.snapshot_restored` — **NOT WIRED** (`session_checkpoint.py` makes no audit call)

**Layer 22 (Compute Safety):**
- `compute.checkpoint_corrupted`, `compute.deadlock_detected`, `compute.iteration_diverged` — **NOT WIRED** (no emitter)

**Layer 25 (ACS L34):**
- `acs.l34_gate_passed` — **WIRED** in `acs_runtime.py` post-execution

**Layer 36 (Erasure):**
- `erasure.tenant_boundary_checked` — **WIRED** in `erasure_orchestrator.py`
- `erasure.cross_tenant_detected` — **WIRED** in the erasure pre-check

### Phase 2 Extended Events (Registered, 4/8 Wired — verified 2026-09-26)

"Registered" (EVENT_SEVERITY + `_EVENT_ALLOWLIST`) is NOT "wired". The earlier
statuses here named call sites that did not exist (`lifecycle_loader.py:74`
emits `plugin_disabled`, and nothing imports that module).

**Layer 22 (Worker Lifecycle):** 3 events
- `compute.worker_terminated` — **WIRED**: `WorkerServer.stop()` (`core/compute/corvin_compute/worker.py`); `corvin-compute serve` now routes SIGTERM (what `systemctl stop` sends) through that path. Proof: `tests/security/test_wave1c_audit_wiring_e2e.py`
- `compute.worker_spawn_initiated`, `compute.worker_heartbeat` — **NOT WIRED** (no emitter; the compute worker has no spawn/heartbeat concept to hang them on)

**Layer 38 (A2A NBAC):** 3 events
- `a2a.nonce_collision_detected` — **WIRED**: `remote_trigger_receiver.py` replay branch
- `a2a.offline_pair_initiated` — **WIRED, audit-first**: `corvin_a2a.py pair --offline-pair` records before writing the origin and refuses the pair if the record cannot commit
- `a2a.genesis_block_created` — **NO SUBJECT**: no production code creates an NBAC genesis block (`nbac.sign_genesis_block` has no caller). Fenced by `test_genesis_block_has_no_production_creator`; wire it in the same commit that adds a creator

**Layer 4 (Plugins):** 2 events
- `plugin.execution_timeout` — **WIRED**: `registry.py` `on_load` (`LOAD_DEADLINE_S`) and `health_check` (`HEALTH_CHECK_DEADLINE_S`) deadline overruns. Proof: `core/plugins/tests/test_plugin_execution_timeout_audit.py`
- `plugin.initialization_failed` — **NOT WIRED** (`corvin_plugins.audit.emit_initialization_failed` has no caller; load failures are recorded as `plugin.load_failed`)

### Pre-Commit Hook (NOT BUILT — verified 2026-09-27)

No `.git/hooks/pre-commit` is active on this host (only `pre-commit.backup`/`.bak`). The rejection rules
below are the intended design, not current behaviour:
- Add new subsystem changes WITHOUT audit.emit() calls
- Reference unregistered events in EVENT_SEVERITY
- Carry incomplete audit event payloads

### CI/CD Gate (ENFORCEMENT)

**Workflow:** `.github/workflows/audit-completeness.yml` — runs the verifier script and
`tests/security/test_audit_phase2_events.py` + `test_audit_registry_round4.py` +
`test_anchor_key_relative_path.py` (all pass locally in a bare pytest-only venv, 2026-09-27).

Fails if:
- an emitted event has a severity but no allowlist (and is not floor-by-design)
- an allowlisted event has no severity
- one of those audit tests fails
(Denylisted field names in a shipped allowlist fail at import:
`_assert_shipped_allowlists_clean`.)

### Testing Requirements (measured 2026-09-27: `test_phase1_audit_events.py` 15 passed, `test_audit_phase2_events.py` 15 passed; the last two files below do not exist)

**Unit Tests:** Event emission + field validation
**Functional Tests:** Audit chain integrity verification
**Adversarial Tests:** PII leakage detection, tenant isolation, nonce collision, hash-chain verification

```bash
# Run all audit tests (before committing)
pytest tests/security/test_phase1_audit_events.py -v
pytest tests/integration/test_audit_chain_100_e2e.py -v
pytest tests/adversarial/test_audit_integrity.py -v
```

### Must NOT do (Absolute Rules)

- **Don't add subsystem without audit event spec** — every feature ships events or doesn't ship
- **Don't use feature flags to disable audit** — always-on, never skip
- **Don't emit incomplete spans** — all 4 token fields (input/output/cache_read/cache_write) required
- **Don't weaken tenant isolation** — every event must carry tenant_id, fail-closed if missing
- **Don't alter past audit events** — immutable append-only, never update/delete/rewrite
- **Don't leak PII into audit** — all events scrubbed fail-closed, `_assert_safe` backstop
- **Don't bypass pre-commit hook** — use `[skip-adr-check]` flag ONLY for truly exempt changes (test-only, docs-only)
- **Don't assume "audit is just logging"** — it is the system's proof of work + legal foundation (GDPR Art. 30/32, EU AI Act Art. 50)

### Compliance Checklist (GDPR + EU AI Act)

| Standard | Requirement | Verified | ADR |
|----------|---|---|---|
| **GDPR Art. 5** | Accountability (every action audited) | ✅ | ADR-2040 |
| **GDPR Art. 30** | Processing Record (immutable trail) | ✅ | ADR-0232/0233 |
| **GDPR Art. 32** | Security (hash-chained, fail-closed) | ✅ | ADR-0233 |
| **EU AI Act 50** | Transparency (action attribution) | ✅ | ADR-2040–2044 |

### Verified Status (2026-09-27 — replaces the 2026-09-26 list)

⚠️ Phase 1: 3 of 8 events wired (acs + 2× erasure); 5 registered only  
⚠️ Phase 2: 4 of 8 wired (see Phase 2 list)  
⚠️ Registry sync: verifier PASSES; 64 registered events have no emitter, ~198 emitted names have no severity (informational)  
❌ Pre-commit audit hook: not built (no pre-commit hook active at all)  
✅ CI gate: exists, passes locally  
⚠️ Tests: `test_phase1_audit_events.py` 15 passed, `test_audit_phase2_events.py` 15 passed (rewritten against the real emitters); `test_audit_chain_100_e2e.py`, `test_audit_integrity.py` missing

**Result:** 🟡 **NOT complete. ADR-2040 is PROPOSED.** Don't cite "100% audit completeness".

→ ADRs: ADR-2040 (OS-Kern) · ADR-2041 (Worker) · ADR-2042 (A2A) · ADR-2043 (Plugins) · ADR-2044 (Skills)


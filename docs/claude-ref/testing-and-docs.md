# Testing + Docs Sync (load-bearing)

## Test Suites (Before Commit)

**Run all suites before committing** changes to `adapter.py`, `daemon.js`, or `shared/js/`:

```bash
bash corvin_operator/bridges/run-all-tests.sh
```

This runs:
- **Console tests** (`core/console/tests/`) — Web UI routing, audit, permissions
- **Bridge tests** (`corvin_operator/bridges/*/test_*.py`) — Message parsing, session lifecycle, engine spawning
- **Adapter tests** (`corvin_operator/bridges/shared/test_*.py`) — Compliance gates, audit chain, data flow
- **E2E tests** (`corvin_operator/bridges/e2e/test_*.py`) — Full message → response cycles
- **Playwright tests** (`core/console/web-next/e2e/`) — Frontend browser tests

**Exclusion:** WhatsApp daemon excluded from boot test — verify manually via `bridge.sh restart`.

→ Full test reference: [tests.md](tests.md)

**Sibling checkouts are required in CI (REVIEW-0068 #2).** The projects and knowledge-base E2E suites need
`Corvin-Knowledge` (the kb engine, `scripts/kb.py`; `CORVIN_KB_SCRIPTS` overrides) and `Corvin-Marketplace`
(the `project_templates` and `corvin_knowledge` plugins) checked out NEXT TO CorvinOS (`<git common dir>/../../<name>`).
Locally a missing sibling is a skip. `.github/workflows/test.yml` checks both out (Corvin-Knowledge is private: the
`CORVIN_KNOWLEDGE_TOKEN` secret needs read access to it), moves them next to the workspace and sets
`CORVIN_REQUIRE_SIBLINGS=1`, under which the repo-root `conftest.py` (`_require_siblings`) turns a skip in a projects
suite (`tests/projects/`, `tests/e2e/test_project*.py`, the settings stream, the projects erasure layer) whose reason
names `Corvin-Knowledge` or `Marketplace` into a failure - before, every such suite skipped, pytest exited 0 and the
runner printed OK. A new sibling guard must name one of the two in its reason. Run with the flag locally to prove a
run is not vacuous: `CORVIN_REQUIRE_SIBLINGS=1 bash corvin_operator/bridges/run-all-tests.sh`.
`.github/workflows/publish.yml` has the Marketplace only, so there the projects suites skip.

`CORVIN_SUITE_ONLY="<regex>"` runs only the suites whose name matches, for working on a red one.

### The plugin lifecycle E2E

```bash
uv run pytest core/plugins/tests/test_lifecycle_e2e.py -q     # ~1.2 s, 3 tests
uv run pytest core/plugins/tests/ -q                          # the whole plugin suite
```

`test_lifecycle_e2e.py` is the only test that runs the plugin spine end to end
with no doubles at the seams: the real `corvin` CLI scaffolds a plugin, the
author's TODO is implemented, it is declared in a real `tenant.corvin.yaml`,
`bootstrap_all()` boots it as the gateway does, a real audited action is written
by the real writer, and the core chain, the plugin's copy and `verify_audit()`
are all checked.

**Read this before adding to it.** Every other plugin suite tests a segment —
the CLI writes files, a declared class loads, a registered backend receives a
copy from a double. Segments passing does not mean they connect, and that gap is
the defect this ADR series has hit three times. Two rules follow:

- **A stage is not done without its row here.** `_STAGE_ROWS_OWED` records the
  four still owed (Stages 3–6) and a test asserts it, so closing a stage without
  extending this file turns the suite red.
- **Mutate before you believe it.** This harness passed on the first run and was
  wrong twice: one scenario was vacuous (removing the injected raise left it
  green) and one wait predicate was weaker than its assertion (it waited for a
  file that boot creates, not for the event under test). Both were found by
  deleting the thing under test and checking the suite goes red. Do the same for
  any row you add.

It skips rather than fails when no `corvin` console script sits next to the
running interpreter — a stripped install cannot exercise the CLI step, and
pretending otherwise would be a false green.

## Test Isolation (load-bearing)

**Tests must never touch live operator state.** This class of bug has struck three
times (bridge settings.json contamination, console env pollution, and the
2026-07-08 wipe: `tests/test_uninstall_windows_autostart.py` ran
`uninstall(purge=True)` with only `corvin_home`/`voice_config` isolated, so the
module-global `_REPO_ROOT / ".corvin"` step deleted the RUNNING bridge's session
state, budgets, and hash-chained audit log — plus the user's
`~/.config/systemd/user/corvin-*.service` units and the Claude Code plugin
cache — on every green test run).

Two structural guards exist; keep both intact:

1. **Injectable destructive roots.** `CorvinInstaller` exposes every root its
   uninstall path deletes from as instance state: `repo_root` (constructor
   param), `corvin_home`, `voice_config`, `systemd_user_dir`,
   `claude_plugins_dir`. Any test that executes installer/uninstaller code MUST
   point ALL of them into a sandbox tmpdir. Never rely on mocking a single
   path helper — audit every `rmtree`/`unlink` the code path can reach.

2. **Repo-root tripwire** (`conftest.py` at repo root). An autouse fixture
   snapshots the protected live roots before each test and FAILS the test if
   any of them disappeared. Detection-only — it never redirects paths, so it
   cannot break legitimate tests. Do not remove or weaken it; extend its
   protected-paths list when new live state locations appear.

3. **Process-global stdlib attributes**
   (`core/console/tests/conftest.py::_isolate_stdlib_spawners`). Eight console
   test modules fake out `self.cr.asyncio.create_subprocess_exec` so a chat turn
   never really spawns `claude`. `self.cr.asyncio` **is** the stdlib `asyncio`
   module object, so that rebinds the spawner process-wide for the whole run.
   On 2026-09-07 one module forgot to restore it and the console suite stopped
   completing: Playwright launches its node driver via
   `asyncio.create_subprocess_exec`, so `test_browser_automation.py` got a
   MagicMock instead of a driver and awaited a pipe forever — green in
   isolation, wedged at ~15% of a full run, and not interruptible by the usual
   `--timeout` styles. The autouse fixture snapshots and restores
   `asyncio.create_subprocess_exec` / `create_subprocess_shell` and
   `subprocess.Popen` / `run` around every test;
   `core/console/tests/test_stdlib_spawn_isolation.py` pins the contract.
   Individual tests should still restore what they patch
   (`self.addCleanup(setattr, ...)`) — the fixture is the backstop, not the
   licence to leak.

**Corollary — no test may `await` without a deadline.** The hang above stayed
invisible for as long as it did because the E2E awaited `s.click(...)` with no
`asyncio.wait_for`. A test that can block forever hides the bug it was written
to catch and takes CI with it; give every E2E step an explicit timeout so a
regression fails loudly and names the step.

## Adversarial DAG E2E (planning, delegation, model per node — 2026-10-29)

Plan and reasoning: `claude-playground/dag-e2e-adversarial-plan-2026-10-29/PLAN.md`. The suite attacks the
whole chain task text → LLM planner (design chat) → DAG → validation → per-node model → manager/worker →
audit, through the real entry points (WebSocket, HTTP, SSE stream, CLI subprocess), in a sandboxed
`CORVIN_HOME`. It never touches the live install.

| Tier | Files | LLM | In CI |
|---|---|---|---|
| F0 | `core/workflows/tests/test_dag_adversarial_f0.py` | none | yes |
| F1 | `core/console/tests/test_dag_adversarial_f1_e2e.py`, `…f1b…`, `…f1c…` (+ `dag_adv_shim.py`, `dag_adv_console.py`) | only the ANSWER is given, by a recording `claude` shim | yes |
| L2/L3 | `core/console/tests/test_dag_adversarial_live_e2e.py` | real `claude` | no — opt-in, costs money |

**The shim (oracle O1).** `dag_adv_shim.py` writes a script named `claude` first on `PATH`. The product spawns it
exactly as it spawns the real CLI; nothing inside the product is replaced. It records the ORIGINAL argv, the prompt
and the answer envelope of every call (kinds `gate`, `planner`, `legacy_node`, `dag_node`) and either answers from a
rules file (`canned`, with `sequence` entries for "first call this, second call that") or forwards to the real CLI
(`passthrough`, with `--max-budget-usd` added AFTER the original argv was recorded, never touching `--model`). A
model test passes only when three sources agree: O1 the argv, O2 the product's own span and resolution events, O3
the model the CLI says answered.

**Live tier.** `CLAUDE_LIVE_E2E=1 CORVIN_LIVE_BUDGET_USD=<n> [CORVIN_LIVE_REPORT_DIR=<dir>]
.venv/bin/python -m pytest -q -o addopts="" -p no:cacheprovider core/console/tests/test_dag_adversarial_live_e2e.py -s`.
The suite skips once 80 % of the budget is spent; every call is capped at 2 USD. The pre-spawn gates' classifier calls
are answered locally (each would be a paid call and they are not the subject). Planner turns run with
`ANTHROPIC_MODEL=haiku`. `claude` has no seed or temperature flag, so reproducibility comes from the recorded
envelopes (`calls.jsonl`) and from repeating a case, not from fixing a seed. **Measured 2026-10-29** (one node call
carries about 90 000 context tokens): Haiku 0.017, Sonnet 0.33, Opus 0.66 USD per call. The text-mode planner call
returns no envelope, so its cost is not measured.

**Shared console.** Importing the console app costs about 4 s, and CI bounds `core/console/tests/` to 20 minutes, so
an F1 module shares ONE console (`dag_adv_console.module_console`) and each test starts from a wiped workflow
directory and a reset Free-tier counter (`global/license`, 10 compute units a day). A test that counts chain events
takes a before/after delta; a test that switches tenant or session uses `fresh_sandbox`.

**Findings are executable.** A finding that needs an operator decision is kept as a `strict` xfail with its reason; a
fix flips it to XPASS, which fails the suite on purpose: delete the marker in the same commit as the fix. Every finding
of the first run is fixed now, each first as a red test: H-PL-1 (the design-chat planner runs with
`--disallowedTools "*"`; the live run had shown it reading a host file and printing the content), H-DL-1 (a
delegation-loop manager sees what its workers returned), H-GW-1 (the operator pin outranks the gateway router,
ADR-2309), H-GW-2 (the router routes to the newest model of a family instead of fixed 4.x ids) and H-FO-1a/1b (`fan_out`
reads workflow inputs and fails on a source that does not exist). A second live test then found the sibling of H-PL-1:
the console's own node executor ran `claude -p` with its tools and read a host file on request (H-NODE-1, fixed: it
denies the host-access tools now). See `layer-engines.md` § Adversarial suite findings.

**Known order dependence (not from this suite).** `core/console/tests/test_web_delegation_workflows_e2e.py` passes alone
(12) and fails 9 with an "audit hash chain broken: mac_tampered" when any sandbox-based module runs before it in the
same process; reproduced with the existing `test_node_model_console_e2e.py` and `test_workflow_resume_hardening.py` as
well as with the modules of this suite. `coverage.yml` already calls the console directory order-dependent.

**Must NOT do:** point a `deliver`/`ask_human`/`answer` node at the real outbox in a test (set `ADAPTER_OUTBOX`; without
it `node_types._write_outbox` writes the live repo outbox) · replace `ENGINE_FACTORY` in a test of model selection (the
timeout test only shortens `timeout_s` of the real engine class) · trust the product's own audit as the only oracle ·
turn a hard invariant into a band to make a test green · remove an xfail marker without the fix · run the live tier
without a budget.

## Docs + Diagram Sync (load-bearing)

**Every feature change** — code, config, behavior, API, protocol, CLI, error message —
**must update docs AND diagrams in the same commit.** This is not advisory; it is a hard constraint.

### What Triggers an Update

- ✅ Code change (bug fix, feature, refactor with behavior change)
- ✅ Config change (new setting, default value change)
- ✅ Protocol change (wire format, JSON schema, API endpoint)
- ✅ CLI change (new command, flag rename, help text)
- ✅ Default value change
- ✅ Error message change

### What to Update

| Changed Subsystem | Doc Targets | Diagram Targets |
|---|---|---|
| Layer N implementation | `docs/claude-ref/layer-N-*.md` + top-level doc (`docs/*.md`) that describes it | `docs/diagrams/*.svg` that reference that layer |
| Protocol / wire-format | The protocol reference doc + tutorials + JSON examples | Flow/sequence diagrams (e.g., `a2a-flow.svg`) |
| CLI command or flag | Every doc and diagram that mentions the command | Sequence / flow diagrams that show the CLI step |
| Compliance mechanism | The mechanism's layer doc + `docs/audit-and-compliance.md` + CLAUDE.md compliance table | Compliance pillar SVG |
| New module or file | `docs/claude-ref/` section covering the owning layer | Architecture / module-map SVG |

### Hard Rules (Must NOT do)

1. **Don't defer a doc or diagram update** to a follow-up commit, ticket, or "cleanup later."
   - Update must be in the SAME commit as the code change
   - No exceptions; deferred updates become tech debt

2. **Don't commit a protocol version bump** without updating the JSON examples in docs.
   - Old example + new code = docs debt
   - Test examples against code (e.g., via JSON schema validation in tests)

3. **Don't add or rename a CLI flag** without updating every doc that shows the old form.
   - Search: `grep -r "old-flag" docs/`
   - Update all matches

4. **Don't modify an SVG description text** without also updating the corresponding Markdown.
   - SVGs and docs should describe the same thing
   - If they diverge, future readers get confused

5. **Don't skip the diagram update** because "it's a minor change" — diagrams drift silently.
   - Visual architecture changes need visual updates
   - A stale diagram is worse than no diagram (it misleads)

### How to Find What Needs Updating

```bash
# Find all docs/diagrams that mention a keyword
grep -r "your-keyword" docs/ --include="*.md" --include="*.svg" -l

# Check diagrams directory for relevant files
ls docs/diagrams/

# Check top-level docs
ls docs/*.md
```

### Creating New Diagrams

If no diagram exists yet for a new feature that introduces a visual architecture change:
1. Create a **minimal placeholder SVG** with a text description
2. This signals that the architecture needs illustration
3. Can be refined later (don't let "perfect diagram" delay the commit)

## Docs Structure

| Path | Purpose |
|---|---|
| `docs/` | Top-level docs (architecture, getting started, FAQ) |
| `docs/claude-ref/` | Reference docs per layer + subsystem |
| `docs/diagrams/` | SVG architecture diagrams |
| `docs/issues/` | Beta-tester issue templates (one Markdown per issue) |
| `docs/audit-and-compliance.md` | Compliance architecture + audit events |

## Windows-like mode and Windows ratchets (PLAN-0969 WP-5)

`tests/platform/` runs on every Linux pytest run (`testpaths = tests`) and catches the two Windows
defect classes before they reach a Windows install:

- **`windows_like` fixture** (`tests/platform/conftest.py`): installs the real `corvin_core._wincompat`
  stand-ins for `fcntl` / `resource`, removes POSIX-only attributes from `os` (open flags,
  `getuid`, `killpg`, `fork`, ...) and `signal` (`SIGKILL`, `SIGALRM`, ...), re-imports the modules
  under test fresh and sets `memory_bridge._is_windows`. `test_windows_like_mode.py` drives the
  platform probes, session memory, the recall store, the skill-feedback history and the prompt
  version catalog through it. It cannot change `os.name` (pathlib refuses), NTFS rules beyond `:`,
  file locking or ACLs: a probe report from a real Windows host is the proof for those.
- **Ratchets** (`tests/platform/test_windows_ratchets.py`, AST-based, docstrings never count):
  no session directory named `<a>:<b>` (use `forge.paths.safe_session_subdir`), and no POSIX-only
  `os` function, `signal` constant or `preexec_fn=` without a platform guard within 8 lines. Each
  has an allowlist with a reason per entry that may only shrink (a stale entry fails), and a
  planted-offender positive control. The bare open-flag classes live in
  `tests/skills/test_windows_o_nofollow.py`.

## Pre-push term scan (T-0428)

`scripts/git-hooks/pre-push` (a thin wrapper; the logic is `scripts/git-hooks/term_scan.py`) refuses to publish forbidden terms to a public remote. For a push to a
remote whose URL matches a line of the remotes file, it scans every commit about to be pushed
(`remote_sha..local_sha`; a new branch: commits on no remote-tracking ref): added diff lines, the
names of added/copied/renamed files and the commit message. A hit prints
`refused: <file or "commit message"> matches term #<n>` (`<n>` = line number in the terms file;
the matched text and the term are never printed) and exits 1. A listed remote with a missing,
empty or invalid terms file is refused (fail closed); an unlisted remote is not scanned; deleting
a remote ref is allowed.

`scripts/git-hooks/scan-tree` checks the CURRENT tracked tree (`git ls-files`): file names and
contents (binaries skipped, at most 2 MB per file), prints `<path>: term #<n>` per hit and a count;
exit 1 on a hit, 0 when clean, 2 when the terms file is missing. It makes content that was tracked
before the hook existed visible; removing it or rewriting history is the operator's decision.

The two input files are LOCAL and never part of the repository:

| File | Default path (env override) | Format |
|---|---|---|
| Public remotes | `~/.config/corvin/public-remotes.txt` (`CORVIN_PUBLIC_REMOTES_FILE`) | one URL substring or Python regex per line, `#` comments |
| Forbidden terms | `~/.config/corvin/public-forbidden-terms.txt` (`CORVIN_FORBIDDEN_TERMS_FILE`) | one case-insensitive Python regex per line, `#` comments |

Install per clone (opt-in): `git config core.hooksPath scripts/git-hooks` (or
`scripts/git-hooks/install.sh`, which also activates the other tracked hooks). Tests:
`tests/scripts/test_pre_push_terms.py` (real `git push` to a local bare repository).

## Related

- [layer-summary.md](layer-summary.md) — Layer reference index
- [tests.md](tests.md) — Full test suite reference
- [CLAUDE.md](../../CLAUDE.md) — Main conventions document

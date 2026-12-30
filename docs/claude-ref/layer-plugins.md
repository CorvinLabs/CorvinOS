# Plugins Reference (Forge L6, SkillForge L7, Cowork L4, Routing L5)

> Load when working on forge tools, skills, personas, or the auto-router.
> Quick summary in CLAUDE.md § Forge plugin.

## Cowork plugin (layer 4) — optional, on top of voice

The sister plugin `corvin_operator/cowork/` turns the single coder agent into a
multi-persona hub: a different role per chat (research, inbox, coder, ...).

**What you, as Claude Code, need to know when editing:**

- A `chat_profile` may now contain an optional `persona: "<name>"` field.
  The adapter resolves it only when cowork is installed (graceful fallback).
- Persona fields merge with chat_profile fields: lists union, scalars →
  profile wins, `mcp_servers` shallow-merged, `append_system` concatenated.
- The adapter consumes two NEW profile fields voice didn't know before:
  `mcp_servers` (dict → temp JSON file → `--mcp-config`) and `add_dirs`
  (list → multiple `--add-dir` flags). Both go through the `_cowork`
  helper and are silent no-ops when cowork is missing.
- READ / WRITE path rules from voice apply unchanged — the cowork resolver
  is called _inside_ `_resolve_chat_profile`, so it benefits from
  hot-reload automatically.
- Personas live in `corvin_operator/cowork/personas/<name>.json` (bundle) and
  `<repo>/.corvin/cowork/personas/<name>.json` (user override; legacy
  callers reach it via the back-compat symlink at
  `~/.config/claude-cowork/personas/`; `.corvinOS/` resolves identically
  until Phase 7).
- Standalone CLI: `corvin_operator/cowork/bin/cowork {list,show,run,bind,unbind,add,rm}`
  is the implementation behind the slash commands AND a standalone tool
  with no bridge dependency.

### Console persona management (web UI)

The owner console (`core/console`) is the GUI for persona CRUD at
`/app/personas` (route file `corvin_console/routes/personas.py`,
page `core/console/corvin_console/web-next/src/pages/personas.tsx`):

- **List / detail** — `GET /personas`, `GET /personas/{name}` enumerate bundle
  + per-tenant user personas. The bundle dir is resolved via
  `_resolve_bundle_dir()` (source tree → vendored `_vendor/operator` fallback);
  WITHOUT the fallback a fresh `pip install` showed an EMPTY persona list
  (the bundle ships with the wheel but was looked up at the wrong path).
- **Create / edit** — `PUT /personas/{name}` is create-or-replace for a
  user-scope persona (a fresh name creates it; a bundle name requires
  `POST /personas/{name}/copy-from-bundle` first — bundle files are read-only).
- **Engine assignment** — `GET/PUT /personas/{name}/engine` pins
  `engine`/`os_model`/`worker_model`/`engine_lock` per persona (ADR-0123 M3).
- **Delete** — `DELETE /personas/{name}` removes a user-scope override only
  (CSRF + re-auth). Deleting an override that shadows a bundle persona reverts
  to the bundle copy.
- **Deactivate / reactivate** — `POST /personas/{name}/disable|enable` toggle a
  per-tenant **name registry** at `<tenant>/cowork/personas/.disabled.json`
  (a hidden file, NOT a JSON field on the persona) so it works uniformly for
  bundle and user personas without mutating the shipped file. `list_available`
  in `resolver.py` reads the same registry and EXCLUDES disabled names, so a
  deactivated persona is dropped from runtime auto-routing — an explicit
  per-chat pin via `resolver.load(name)` still resolves (deactivate means
  "don't offer it", not "brick an active chat"). The registry read fails open
  (a corrupt file never hides every persona).

**What you must NOT do:**

- Voice must **not hard-import cowork** — cowork is optional. The only
  permitted form is the `_cowork is not None` guard inside the adapter.
- The current `chat_profiles` default path (no profile → max-open via
  `--dangerously-skip-permissions`) **must not be given up**, even with
  cowork installed. There is a bundle persona `coder` that codifies that
  mode explicitly — it activates only when a chat opts in via
  `chat_profiles[<chat>].persona = "coder"`.

## Persona identity (layer 5) — routing was removed (ADR-0537)

**There is no persona routing.** `router.py`, `router_embedding.py`, the
`router_backend` plugin type (provider, template, `ctx.router_registry`,
`RouterBackend` protocol, Marketplace schema entries) and the dialectic
`auto_routing` site are deleted (T-0100). Do not rebuild them: the routable pool
was empty on every install, so the branch never ran.

Every turn still leaves `adapter._apply_persona_identity()` with a persona
identity, because the explicit-skill namespace gate (`skill_inject._persona_namespace`)
is fail-closed on an unresolved persona:

- **Pinned chat** (`chat_profiles[<chat>].persona`) → `_pinned_identity()`: the
  pinned name is the namespace, the capability profile is the common one.
- **Everything else** → `_fallback_identity()` with `routing.fallback_persona`
  (default `assistant`): sets `_auto_routed` (the identity marker the namespace
  gate, ledger and UI read; the name predates the removal) and lays the
  identity's **capability profile** over the chat profile
  (`cowork.resolve("assistant", overrides=profile)`): forge, skill-forge and
  orchestration MCP servers, capability awareness.
- A chat the operator restricted (`allowed_tools` / `disallowed_tools` /
  `permission_mode`) and `routing.mode = off` (or env `ADAPTER_ROUTING_MODE=off`)
  stay identity-only — the profile is never widened. `mode` has no other
  meaning; the former `heuristic` / `auto` / `embedding` values in saved settings
  are ignored.

**What you must NOT do:** re-introduce a router, a `router_backend` type or a
dialectic `auto_routing` site; rename the default generalist without adjusting
`_ROUTING_DEFAULTS.fallback_persona`; overwrite the LIVE
`bridges/shared/settings.json` from a test (use `ADAPTER_ROUTING_MODE=off` or a
sandbox file). `test_plugin_system.py` and `test_surface_map.py` pin that
`router_backend` is not a known plugin type.

### ACS-X — Autonomous Command Selector (ADR-0155)

Runs after persona routing. `bridges/shared/acs_classify.py` classifies the
incoming task into one of six execution primitives:
`LOOP | WORKFLOW | GOAL | COMPUTE | DELEGATE | DIRECT`.

Two-stage: heuristic keyword match (< 1 ms, always runs) → optional Haiku-4.5
fallback when confidence < 0.70. The adapter injects the result as an
`<acs_directive>` block into the system prompt (lines 2514–2539 of `adapter.py`).

**Block content** (per primitive):

- `LOOP` — convergence criteria + **ADR-0164 loop engineering invariants**:
  loss-signal-first, explicit convergence, K_MAX=5, central dedup.
- `WORKFLOW` — adversarial verify hint + **ADR-0164 workflow engineering invariants**:
  structured output schema, fan-out before fix, ≥1 verifier per CRITICAL/HIGH,
  dry-streak convergence.
- `GOAL / COMPUTE / DELEGATE` — short actionable hints.
- `DIRECT` → empty string (no block injected).

`ACSBlueprint.ldd_skills` maps each primitive to the required LDD skills.

**Must NOT do:**
- Don't call `classify()` for worker personas that can't execute WORKFLOW/DELEGATE
  (use `render_directive_block(persona=<name>)` — it returns "" for suppressed primitives).
- Don't add signal patterns that match too broadly — false-positive WORKFLOW for
  simple tasks burns multi-agent cost.

### ATO — Autonomous Task Orchestration (ADR-0164)

Builds on ACS-X. Three components:

| Component | File | What it does |
|---|---|---|
| M1 SkillForge skill | `code.task_orchestrator` (project scope) | Explains HOW to set up loops/workflows with the 4 invariants each |
| M2 ACS-X extension | `acs_classify.render_directive_block()` | Injects engineering invariants directly into the ACS directive block |
| M3 Forge tool | `code.task_intake` (session scope) | Deterministic structured plan: task_type, goal template, K_MAX, LDD skills |
| M4 Loss tracking | `bridges/shared/ato_loss.py` | EMA tracking of convergence/goal-revision/strategy-correction per task_type |

**ato_loss.py storage:** `<corvin_home>/tenants/<tid>/global/ato/loss_stats.json`
(mode 0600, atomic write, thread-safe via `_write_lock`).

**Advisory alerts** (L16 WARNING when ≥5 samples and threshold crossed):
- `task_orchestrator.convergence_low` — conv_rate < 0.60
- `task_orchestrator.goal_template_weak` — goal_revision_rate > 0.30
- `task_orchestrator.strategy_drift` — strategy_correction_rate > 0.20

**Must NOT do:**
- Don't import `anthropic` from `ato_loss.py` (CI AST lint enforces).
- Don't emit task text or goal text in audit details.
- Don't auto-tune K_MAX or goal templates from loss signals — advisory only.

## Forge plugin (layer 6) — runtime tool generation

The newest plugin `corvin_operator/forge/` lets a chat-pinned persona register
and execute schema-bound tools at runtime, sandboxed.

**What you, as Claude Code, need to know when editing:**

- Forge is OPTIONAL — voice and cowork must not hard-import it (mirror
  the existing cowork rule). The only permitted form is the
  `_se is not None` guard inside `bridges/shared/audit.py`.
- Generated tools land under `<repo>/.corvin/` — split across four
  scopes (`task`, `session`, `project`, `user`) selected by
  `bridges/shared/paths.py`. The default user-scope dir is
  `<repo>/.corvin/global/forge/`. Override the whole root via
  `CORVIN_HOME` env (legacy alias `CORVIN_HOME` still accepted until
  Phase 7). `.corvin/` is gitignored — the workspace is per-user
  and survives plugin updates.
- The forge persona must NEVER be promoted to `bypassPermissions` mode.
  `personas/forge.json` ships with `permission_mode: "default"` plus
  Bash/Edit/Write/MultiEdit on the disallowed_tools list. Operator can
  tighten further but not loosen — a chat that overrides forge to
  bypassPermissions defeats the entire sandbox.
- `policy.json` is the only place where the workflow safety envelope
  is set; chat_profiles and personas cannot widen it. They can request
  a tighter `meta.budget` per call, but the operator's `max_budget`
  clamps anything wider.
- Tool name validation accepts alnum + `.` + `_` (the dot enables
  AWP-style namespaces like `csv.count`); rejects sequences containing
  `/`, `..`, or starting / ending with `.`. This is enforced in
  `forge/registry.py::create`.
- Hot-reload of policy.json: `_handle_tools_call` and
  `_handle_tools_list` re-check the file's mtime and re-load on
  drift. Don't cache policy across calls inside other code paths;
  always go through `self.policy` which the hot-reload refreshes.

**Capability is opt-in per persona, not per permission-mode.** Every
persona with `forge_enabled: true` auto-receives `forge_tool` /
`forge_promote` via `_inject_forge_capability` in the cowork resolver —
including personas running in `permission_mode: bypassPermissions`. The
gate is symmetrical to `_inject_skill_forge_capability` (only the
`forge_enabled` flag, no `zero_config` requirement); the historical
`zero_config` constraint was a dead-flag bug for `inbox.json` and is
gone. Safety holds because the layer-10 **path-gate PreToolUse hook**
structurally blocks direct `Write` / `Edit` / `Bash` writes to forge
workspaces, regardless of permission mode. The MCP server is therefore
the only writable path, exactly as intended.

When a persona gains forge or skill-forge capability, the resolver also
appends a **capability brief** to its `append_system`. The brief is
**runtime-built per persona** — it reads the bundle policy.json's
`persona_namespaces` and `persona_sandbox_overrides`, so:

- A persona with a namespace entry gets the prefix rule
  (*"Tool name MUST start with `code.`"*); a wildcard persona (no entry,
  e.g. the `forge` persona itself) gets a "no namespace gate" note instead.
- A persona with `network: allow` (research) gets
  *"shares host network namespace — loopback + outbound HTTP/HTTPS …"*
  rather than the strict *"no network"* default.
- The brief mentions same-turn visibility (`tools/list_changed`
  notification fires after registration), and a *Discovery first*
  rule that points to `mcp__forge__forge_list` / `mcp__skill_forge__skill_list`
  before creating new artifacts.

The brief is appended idempotently (re-resolve does not duplicate it)
and only fires when the corresponding capability actually injects.

**Real-Claude verification** (opt-in): `test_persona_uses_forge_live.py`
spawns `claude -p` with the resolved coder profile + materialized MCP
config and a clear "forge me a tool" prompt, parses the stream-json
transcript, and asserts that `mcp__forge__forge_tool` was called with a
name starting with `code.`. Skipped by default; set `CLAUDE_LIVE_E2E=1`
to spend the API credits and verify that the personas don't just have
the maschinerie wired — they actually use it.

**Persona-aware sandbox.** The default sandbox is strict for every
persona (no network, no subprocess, fresh /tmp, ro /usr). Policy can
relax single axes per persona via `persona_sandbox_overrides` in
`corvin_operator/forge/forge/policy.json` or any workspace-level `policy.json`:

```jsonc
{
  "persona_sandbox_overrides": {
    "research": {"network": "allow"}
  }
}
```

Today only the `network` axis is configurable. Personas listed here have
their forged tools run with `--share-net` (host network namespace shared,
loopback + outbound, plus DNS + TLS via the bound `/etc/resolv.conf` and
SSL roots). Personas not listed keep the strict deny — their forged
tools cannot even reach 127.0.0.1. Workspace policy.json entries replace
bundle entries per persona, so an operator can flip a default-allow
persona back to deny: `{"research": {"network": "deny"}}`.

The runner reads `FORGE_PERSONA` from env (set by the cowork resolver
per chat) and consults `Policy.network_for_persona(persona)`; missing
env or persona-not-in-overrides → strict default. The `sandbox_label`
in the run manifest flips to `bwrap+net` when network was permitted, so
the audit trail makes the relaxation explicit.

Real-E2E coverage: `corvin_operator/forge/tests/test_persona_sandbox.py`
spawns a local HTTP stub, forges a `urllib.request.urlopen` tool, runs
it under `FORGE_PERSONA=research` (succeeds, body matches) and under
`FORGE_PERSONA=coder` (fails with `Connection refused`). The test
skips with a clear marker when `bwrap` is missing — without a real
namespace there is no enforcement to test.

**Interpreter binding on uv installs.** The sandbox runs the tool with
`sys.executable`, so that interpreter must be visible inside the jail.
`runner.py` binds the venv root read-only, but a **uv-managed** venv
symlinks `bin/python3` through several hops to an interpreter that lives
OUTSIDE the venv (e.g. `~/.local/share/uv/python/cpython-3.11-…` →
`cpython-3.11.15-…`). Binding only the venv root left an intermediate hop
dangling — `bwrap: execvp …/python3: No such file` — which silently broke
**every** forged tool on the default `uv`/`pip`-into-uv-venv install path.
The runner now also binds the interpreter version STORE (the parent that
holds both the short-name symlink dir and the real `cpython-X.Y.Z` dir)
read-only, guarded so it never binds a system-wide or home-root directory.
A classic `python -m venv` (whose `bin/python` resolves under `/usr`) is
unaffected. Regression coverage lands via the whole forge sandbox suite
(`test_forge.py`, `test_output_streaming.py`, `test_persona_sandbox.py`,
`test_cache.py`, `test_envelope.py`), which only executes real tools when
this binding is correct.

**Output streaming on truncation (S8).** When a forged tool's stdout
exceeds `output_cap` (default 4 MiB, policy-clamped), runner.py:
preserves the full stdout as `<run_id>/artifacts/full_stdout.bin`
before truncation, surfaces meta on the envelope —
`meta.stdout_truncated: true`, `meta.stdout_truncated_at_bytes: <cap>`,
`meta.stdout_total_bytes: <true length>`, `meta.stdout_full_artifact:
<absolute path>`. The existing `RunResult.stdout_truncated` boolean
stays as the structural flag for backward compat. The artifact write
is best-effort: a disk-full / FS error doesn't change the truncation
semantics, the caller still gets the truncated envelope plus the
flag.

Downstream consumers that need the missing bytes can read the
artifact directly via the `Read` tool (the path is absolute and the
file is in the run's artifacts dir, which the bwrap sandbox already
rw-binds for the tool itself). A future `mcp__forge__forge_chunk(run_id,
offset, length)` MCP tool can wrap the same read for clients that
prefer JSON-RPC over filesystem access.

Real-E2E: `corvin_operator/forge/tests/test_output_streaming.py` forges an
8 MiB-stdout tool with a 1 MiB cap, verifies all four meta fields,
reads the artifact, asserts byte-identity, and reads the
`[cap, 2*cap)` chunk to prove the bytes that *would have been*
truncated are recoverable. A small-output tool in the same test
confirms the strict default behaviour is unchanged.

**What you must NOT do:**

- Don't bypass the MCP server. There is no other supported path to run
  a forged tool — direct `python tools/<name>.py` invocations skip
  the static check, the policy clamp, the rate limiter, the breaker,
  and the hash-chain audit.
- Don't disable or weaken the path-gate hook
  (`corvin_operator/voice/hooks/path_gate.py`). It is the structural enforcement
  that makes "forge on every persona" safe. If you must touch it, every
  Bash vector (>, >>, tee, mv, cp, install, sed -i, dd of=, python -c
  open, rsync, eval / exec / `$(...)` fail-closed) needs a fresh E2E
  in `test_path_gate.py`.
- Don't write to `<repo>/.corvin/global/forge/policy.json` from the
  bridge or adapter code. Operator-only file. Tests must use
  `CORVIN_HOME` (or legacy `FORGE_ROOT`) to point at a tempdir if
  they need a custom policy.

## SkillForge plugin (layer 7) — runtime skill generation

The newest plugin `corvin_operator/skill-forge/` is the sister to forge: where
forge generates **executable tools** (sandboxed code), skill-forge
generates **skills** — markdown knowledge that gets prompt-injected into
sub-agents. Both share the four-scope mechanic and the hash-chain audit
log, so the same `audit-verify` command covers both plugins' lifecycle
events.

**What you, as Claude Code, need to know when editing:**

- SkillForge is OPTIONAL — voice, cowork and forge must not hard-import
  it. The MCP server is reached via the chat-pinned persona only.
- Workspaces sit alongside forge: each scope_root contains both a
  `forge/` and a `skill-forge/` directory. **Audit events go to the
  TENANT CORE CHAIN** — `MultiSkillRegistry.audit_path()` =
  `<tenant_home>/global/forge/audit.jsonl` (via `forge.paths`), for EVERY
  scope (task/session/project/user). That is the chain the boot tripwire,
  `audit_query` and the compliance reports read; the previous
  `<scope_root>/audit.jsonl` sibling files were read by nothing
  (adversarial review 2026-09-03, D-07). A bare `SkillRegistry(root)`
  (standalone / tests) still defaults to `<root>/../audit.jsonl`.
  `SkillRegistry._save` also emits the ADR-0420 `manifest.json`
  (`{"skills": [{"name", "metadata"}]}`) next to `skills_registry.json` —
  the file `core.skills.corvin_skills.{resolver,cache}` read, keyed on file
  identity so cross-process writes are seen without `invalidate()`.
- Lookup order is HIGHEST scope first (`SHADOW_ORDER` = user → project →
  session → task): a task-scope copy never shadows the curated user-scope
  body at injection time (D-06).
- MCP gates: `_namespace_check` applies to `skill_create`, `skill_grade`,
  `skill_promote` AND `skill_purge` (D-04); `skill_create` with
  `scope=project|user` is refused for namespaced personas and requires
  `force=True` (audited `skill.create_forced_scope`) for operator/wildcard
  callers (D-05) — the promotion gates cannot be skipped by minting high.
- The MCP server's caller is `CORVIN_CALLER_PERSONA`, else `SKILL_FORGE_PERSONA`
  (the cowork resolver sets both on the server's own env). The operator's
  wildcard is a NAMED persona without a prefix (`forge`, `skill-forge`); an
  ABSENT persona is refused on every mutating tool and never gets `force`,
  a project/user create or an organic grade (review 2026-11-05 LRN-1: the
  console web-chat worker exported no caller tag and was a wildcard caller).
- Scope detection reuses `forge.scope.detect_scope()` and
  `forge.scope.scope_root()` — there is no skill-forge-specific
  detector. Tests must therefore set `CORVIN_FORCE_SCOPE` exactly
  like forge tests do.
- There is **no separate `skill-forge` persona file** anymore — the
  unified generator persona is `forge` (Tools AND Skills via
  `skill_forge_enabled: true` in `personas/forge.json`). The historical
  name `skill-forge` resolves to `forge` through the resolver's
  `_PERSONA_ALIASES` table, so existing `chat_profiles` pinning
  `persona = "skill-forge"` keep working without operator action.
  The forge persona ships `permission_mode: default` plus
  Bash/Edit/Write/MultiEdit/NotebookEdit on `disallowed_tools` —
  layer-10's path-gate hook is what keeps the sandbox structural
  regardless of permission mode.
- The linter (`skill_forge/linter.py`) is the only safety layer before
  a SKILL.md hits disk — fail-closed for prompt-injection, secrets,
  persona-boundary, and oversized bodies. Warnings (e.g. code-density >
  40 %) are logged but do not block. **Don't catch `LinterError` and
  retry "with cleanup later"** — the linter rejecting a body is the
  signal to redesign the skill, not to silence the gate.
- Promotion has stricter gates than forge: task→session needs ≥1
  positive grade, session→project needs ≥3 grades with mean≥0.5,
  project→user needs `force=True`. These gates are the LDD twist —
  promotion is the explicit "this skill survived its loss-curve" step.
- The `ungraded` cleanup mode (`scripts/skill_cleanup.py ungraded
  --ttl-days 7`) is the auto-purge for skills that never got graded —
  treat it like forge's task TTL but for the knowledge layer. User
  scope is NEVER pruned.
- `SkillRegistry._locked()` (guards `create`/`delete`/`grade`/`set_grades`/
  `bind_content_hash`, i.e. every mutation reachable from the console's
  `/v1/console/skills/manual` routes) is a BOUNDED `flock`
  (`LOCK_EX | LOCK_NB` + `LOCK_TIMEOUT_SECONDS` = 2s deadline), not a plain
  blocking `flock(LOCK_EX)` — matching `core.infinite_session.event_store`,
  `corvin_plugins.state.registry_mutation` and
  `core.skills.os_skills.skill_adapter._locked`. A wedged holder now raises
  `SkillRegistryLockBusy` (a `TimeoutError`/`OSError`) at the deadline
  instead of hanging the request forever; `routes/skills_manual.py` maps it
  to a clean, audited `503 {"detail": "lock_busy"}` (`console.action_failed`,
  reason `lock_busy`) rather than a hang or a 500. Round-4 adversarial
  review (2026-09-07, finding F2) found this lock unbounded and unlisted in
  `core/console/tests/test_route_lock_nonblocking_registries.py`'s
  enumerated scope; both are fixed together — don't reintroduce a plain
  `flock(LOCK_EX)` here, and don't catch `OSError` generically without
  checking `SkillRegistryLockBusy` FIRST (it derives from `OSError` via
  `TimeoutError`, so a generic `except OSError: 500` branch silently
  swallows the busy-lock case unless the check is ordered first — see
  `_is_lock_busy` / `_refuse_lock_busy` in `routes/skills_manual.py`).

**What you must NOT do:**

- Don't write skill audit events anywhere but the tenant core chain, and
  never with a different schema or a separate hash-chain — the unified
  chain only works because every writer goes through
  `forge.security_events.write_event` (skill-forge via
  `MultiSkillRegistry.audit_path()`, `core/skills/*` via
  `core.skills.skill_audit.emit_skill_audit`).
  If the forge package isn't on `PYTHONPATH`, SkillForge falls back to a
  plain JSONL writer (no chain) — that fallback is for standalone tests
  only and MUST NOT be the production path.
- Don't bypass the linter. There is no allowlist of "trusted callers" —
  every body goes through `lint()` regardless of where it originated.
  The layer-10 path-gate hook keeps this guarantee intact even when a
  persona runs in `bypassPermissions`: direct `Write` / `Edit` / `Bash`
  on `<scope>/skill-forge/**` and on the slot-mirror under
  `corvin_operator/skill-forge/skills/dyn/**` is blocked, so the only write
  path is the MCP server, which itself routes everything through
  `lint()`.
- The persona-level opt-in `skill_forge_enabled: true` is the supported
  way to give a persona skill-creation ability. There is no
  `zero_config` requirement — any persona with the flag gets it (so
  `inbox`, with `zero_config: false`, can still create skills). The
  unified `forge` persona remains as an opinionated specialist for
  explicit "I want to generate" sessions, not as a load-bearing safety
  boundary.

### Engine-native skill loading via plugin-slot mirror

Every successful `SkillRegistry.create()` persists the skill **twice**:

1. **Canonical** in the scope workspace at
   `<scope_root>/skill-forge/skills/<name>/SKILL.md` — full SkillForge
   front-matter (`name`, `type`, `description`, `claim`, `references`),
   plus `meta.json` with grades and provenance. This is the
   source-of-truth and the file the registry reads back.
2. **Engine-facing slot mirror** at
   `<repo>/corvin_operator/skill-forge/skills/dyn/<sanitized>/SKILL.md` — only
   `name` + `description` in the front-matter, body verbatim. The dot in
   dotted names is replaced by underscore (`trading.score_reviews` →
   `trading_score_reviews`) because the engine prefers undottered names.
   This is a projection — extra SkillForge keys would only confuse the
   engine's plugin-skill loader.

**Why two files:** the engine discovers skills via the standard
plugin-skill convention (a `skills/<name>/SKILL.md` per registered
plugin, with a YAML `name`+`description` front-matter). By keeping the
canonical SkillForge artifacts unchanged AND mirroring a stripped
projection into the plugin tree, the next claude subprocess picks the
dynamic skill up via the `Skill` tool API — with zero plugin-API work
on our side.

**Slot-path resolution** (`registry.plugin_slot_dir()`):

1. `CORVIN_PLUGIN_SLOT_DIR` env override — the sole test-isolation signal.
   A dedicated, single-purpose variable used nowhere else in this codebase,
   so its mere presence is unambiguous; every test that exercises
   `create()`/`delete()` sets it explicitly.
2. Walk-up from `registry.py`'s location for a `.corvin_repo`/`plugins/`
   marker → `<repo>/corvin_operator/skill-forge/skills/dyn/` — the real
   production path, confirmed by `test_engine_visibility.py`'s actual
   `claude -p` subprocess run to be what the native engine loader scans.
3. Fallback `~/.corvin/plugin-slot/` (no repo marker found — e.g. a
   pip-installed wheel with no `plugins/` directory on disk).

**2026-08-02 fix:** a prior step 2 read `CORVIN_HOME` and, if set,
redirected to `<CORVIN_HOME>/plugin-slot/` — reasoning that this "kept
test sandboxes... from polluting the real plugin tree." But `CORVIN_HOME`
is the canonical runtime root set in *every* real CorvinOS session, not
only tests, so that step silently redirected every production install's
slot mirror away from the path the engine actually scans — every
freshly-created project/user-scope skill was invisible to Claude Code's
own plugin loader in production. Removed the `CORVIN_HOME` branch
entirely (every existing test already sets the more specific
`CORVIN_PLUGIN_SLOT_DIR` directly, so this changed zero test behavior).
Found via adversarial review of the Concept Gate mechanism; see
`Corvin-Knowledge/concepts/0001-self-learning-project-concept-archive.md`'s
Production-Readiness Roadmap, item P0-1.

**Lifecycle hooks:**

- `create()` writes the slot after the canonical workspace write
  succeeds. Slot write failures are best-effort — they never invalidate
  the canonical write.
- `delete()` purges the slot by default. `MultiSkillRegistry.promote()`
  passes `purge_slot=False` to the source-side delete because the
  target-scope `create()` already wrote the now-authoritative slot.
- The linter is unchanged — bodies that fail `lint()` never reach the
  slot, because the slot write is reached only after the canonical write
  has committed, which itself is gated on the linter.

**Gitignore:** `corvin_operator/skill-forge/skills/dyn/` is gitignored — dynamic
skills are ephemeral and never land in commits. Static plugin-shipped
skills (e.g. the `cowork` and `voice` skills) live one directory level
above the `dyn/` subtree, so they remain tracked.

**Limit — visibility is one subprocess delayed:** the engine reads
plugin skills at subprocess boot. A skill created mid-turn is therefore
visible from the **next** claude subprocess (every bridge turn spawns a
fresh one), not from the same process that called `skill_create`. This
matches the existing voice / cowork convention that settings hot-reload
between subprocess boots, not within them.

**Test isolation:** any test that exercises `SkillRegistry.create()` /
`delete()` MUST set `CORVIN_PLUGIN_SLOT_DIR` before importing —
`CORVIN_HOME` alone no longer redirects the slot (2026-08-02 fix, above),
so setting only `CORVIN_HOME` would leave the walk-up fallback writing
into the real `corvin_operator/skill-forge/skills/dyn/` and pollute the
workspace. The existing tests in `corvin_operator/skill-forge/tests/` set
`CORVIN_PLUGIN_SLOT_DIR` at module load via
`tempfile.mkdtemp(prefix="sf-slot-test-")`.

### Adapter-injection layer (live skill availability)

A skill in SkillForge is now reachable through **three** parallel paths,
each with a different latency / mechanism:

1. **Canonical workspace** — `<scope_root>/skill-forge/skills/<name>/SKILL.md`
   plus `meta.json`. Source of truth for grade / promote / purge.
2. **Plugin-slot mirror** — `corvin_operator/skill-forge/skills/dyn/<sanitized>/SKILL.md`.
   Engine-discoverable via the standard plugin-skill loader, but the engine
   caches the plugin list at subprocess boot — visible only on the **next**
   claude subprocess.
3. **Adapter-injection** — the bridge adapter merges the active skills into
   the claude subprocess' `--append-system-prompt` per inbox-message, so
   the worker has the skill knowledge **on the very next bridge turn**.
   Implemented in `corvin_operator/bridges/shared/skill_inject.py`; voice
   imports it via `try: import skill_inject` and stays usable when the
   module is absent (mirrors the cowork pattern).

**Default filter:** only skills with at least one grade and `mean_score > 0`
are eligible. Sorted by `mean_score` desc, then `created_at` desc. Capped
at 5 by default.

**Profile flags** (live in `chat_profile` or in a persona JSON; the cowork
resolver passes them through):

| Flag                   | Default | Effect                                    |
|------------------------|---------|-------------------------------------------|
| `inject_skills`        | true    | set `false` to suppress the block         |
| `inject_ungraded`      | false   | set `true` to lift the grade gate         |
| `max_injected_skills`  | 5       | cap on how many skills land in the prompt |

**Personas that opt out:** `forge` and `skill-forge` ship with
`inject_skills: false` — they have dedicated MCP tools for managing
forged tools / skills, so dragging skill bodies into their prompt is
ballast.

**Hot-reload:** the adapter calls `collect_active_skills()` per inbox
message. There is no caching — a skill created mid-session via
`mcp__skill_forge__skill_create` followed by a grade is picked up on
the next bridge turn without restart.

**Auto-grade after bridge turn (S7):** after every successful bridge
turn the adapter calls `skill_inject.auto_grade_from_output(...)`,
which scans the LLM's reply for either a name variant of an active
skill (underscore / hyphen / spaced) or the first 80 characters of its
body. Each match writes a grade with score 0.7 and notes
`"auto-grade ({name|body} match) turn=<msg_id>"` into the skill's
`meta.json`. Best-effort: failures log but never break the turn. The
same `profile.inject_skills=false` flag that opts out of injection also
opts out of auto-grade — a chat that doesn't see skills doesn't
generate grades for them either. This closes the lifecycle gap that
otherwise lets ungraded session-skills get TTL-purged after 7 days
even when they were genuinely useful.

**Test isolation:** `test_adapter_skill_inject.py` runs with
`CORVIN_HOME` and `CORVIN_PLUGIN_SLOT_DIR` redirected to a tempdir
per case. Each case spawns the adapter under `ADAPTER_FAKE_CLAUDE=1`
and asserts against the dumped `--append-system-prompt`. The opt-in
`test_engine_visibility_inject.py` (set `SKILL_FORGE_ENGINE_E2E=1`) is
the live confirmation: it spawns a real `claude -p` with the
constructed block and checks for a magic string in stdout.

**Outcome-grounded grading (Phase 1, layer 15):** auto-grade tells
whether a skill was *used* (mention / paraphrase) but cannot tell
whether the use *helped*. The Phase-1 extension closes that gap: when
the next user turn carries an approval / rejection / rephrase signal,
the skills active in the previous turn receive an absolute outcome
grade. The registry validates `score ∈ [0.0, 1.0]`, so signals map to
absolute targets, not deltas:

| Signal     | Target | Mean with auto-grade (0.3) | Promotion gate (>0.5) |
|------------|--------|----------------------------|-----------------------|
| approval   | 0.9    | 0.6                        | eligible              |
| rejection  | 0.1    | 0.2                        | blocked               |
| rephrase   | 0.3    | 0.3                        | blocked, soft hint    |

Outcome grades are the one **organic** grade source: `grade_from_user_followup`
calls `registry.grade(..., organic=True)` because the grade is backed by a real
prior run (`prev_run_id`) and the operator's own follow-up turn. Auto-grade and
bootstrap seeds stay non-organic and are clamped by the registry to
`AUTO_GRADE_CAP_MAX` (0.3) — which is why the table above can reach the
promotion gate at all (2026-09-07 hardening, see `learning-loop.md`).

Precedence is rejection > approval > rephrase, so "thanks but actually
wrong" lands as rejection. Detection is purely substring-based against
two curated phrase lists in `skill_inject._OUTCOME_APPROVAL_PHRASES` /
`_OUTCOME_REJECTION_PHRASES` (German + English); rephrase uses
`difflib.SequenceMatcher.ratio() ≥ 0.6` against the previous user
text.

**State machine:** after a bridge turn auto-grades any skills, the
adapter records `_last_turn_skills[chat_key] = {run_id, skills,
user_text, ts}`. The next user turn pops that snapshot via
`_pop_last_turn_skills()` (one-shot consumer; TTL = 30 min via
`ADAPTER_OUTCOME_SNAPSHOT_TTL`) and calls
`skill_inject.grade_from_user_followup(...)` BEFORE invoking claude.
Every detected signal writes one grade per prev-turn skill into
`meta.json` with notes `"outcome ({signal}) prev_run=<msg_id>"` and
emits a `skill.outcome_graded` audit event into the unified hash
chain.

**Profile opt-outs:** `profile.outcome_grading: false` disables
outcome grading without disabling auto-grade or injection.
`profile.inject_skills: false` disables all three (parity with
auto-grade). Forge / skill-forge personas inherit the existing
`inject_skills: false` and therefore see neither injection nor
auto-grade nor outcome-grading.

**Snapshot hygiene — `/reset`, `/cancel`, and the periodic sweep:**
The prev-turn snapshot is per-chat session state and MUST be cleared
when the session resets, the running task is cancelled, or the chat
falls silent for too long. Three integration sites enforce this:

- `/new` / `/clear` / `/reset` — `process_one` calls
  `_pop_last_turn_skills(chat_key)` after wiping the on-disk
  conversation state. After a reset the next user message belongs to a
  fresh task; an approval/rejection signal must NOT silently grade
  skills from the abandoned conversation.
- `/stop` / `/cancel` — same pop, after `_cancel_chat()` SIGTERMs the
  running claude subprocess (WA-10: or calls `.cancel()` on a registered
  subprocess-less engine — OpenCode/Codex have no Popen to kill).
  The user is moving on; a follow-up "danke" must not retroactively grade
  the cancelled turn's skills.
- Periodic sweep — `_cleanup_last_turn_skills()` runs alongside
  `_cleanup_in_flight()` and `_cleanup_chat_locks()` every
  `CLEANUP_INTERVAL` seconds (default 300 s) and drops snapshots whose
  `ts` is older than `OUTCOME_SNAPSHOT_TTL` (default 30 min). Without
  this, a chat that auto-graded once and then never came back would
  leave the snapshot in memory forever — `_pop_last_turn_skills`
  filters stale entries on access, but only the periodic sweep keeps
  the dict bounded.

**Per-subtask E2E (load-bearing):**
`test_skill_outcome_grading.py` covers the full path — pure-function
detection in 20+ phrase cases (German + English + precedence + edge
cases), `grade_from_user_followup` against a real `MultiSkillRegistry`
with sandboxed `CORVIN_HOME`, an in-process adapter E2E that seeds
`_last_turn_skills`, calls `process_one()` with an approval text, and
asserts the grade landed on disk with the correct score and notes,
the snapshot was consumed, and the outbox envelope was written, plus
two hygiene sections: `/reset` + `/cancel` clear the snapshot through
`process_one`, and the periodic `_cleanup_last_turn_skills()` reaps
backdated entries while keeping fresh ones intact. Wired into
`run-all-tests.sh` next to `test_skill_auto_grade.py`.

**What you, as Claude Code, must NOT do:**

- Don't widen the score range. The registry validates `[0.0, 1.0]`;
  treating outcome signals as signed deltas would break that contract
  AND require coordination with every other consumer of `mean_score`.
- Don't move the outcome-grading call AFTER `call_claude_streaming`.
  The whole point is to apply the prev-turn signal BEFORE the next
  turn runs — reordering would let the signal lag by one turn and
  pollute the next response with stale state.
- Don't make the snapshot multi-shot. Outcome grading consumes the
  prev-turn snapshot exactly once. A user follow-up that says nothing
  about the prev turn (random new question) still invalidates the
  snapshot — otherwise an "unrelated" turn would let an approval six
  turns later silently grade a long-stale skill set.
- Don't add new approval / rejection phrases without also extending
  the test phrase list. The detection is curated, not stemming-based,
  and false positives ("danke schön" inside a longer skeptical
  message) need explicit test coverage when added.

---

### Skill canary + Autonomous Skill Forge (ADR-2094)

A registered skill can carry ONE active canary: a candidate body served to a
share of chats while the live body keeps serving the rest. Console:
**Forge → Autonomous** (`/app/forge?tab=autonomous-forge`), backend
`routes/autonomous_forge_routes.py` under `/v1/console/autonomous-forge/`.

| Piece | Where | What it does |
|---|---|---|
| Canary state | `corvin_operator/skill-forge/skill_forge/canary.py` | `<registry root>/canary/<skill>/` — `state.json`, `candidate.md`, `live_at_start.md`, `previous.md` (after approval), `served.json` (chat → variant, keyed by `sha256(channel_id)[:16]`, never the id) |
| Serving split | `skill_inject.collect_active_skills` → `SkillCanary.variant_for` | sticky per chat: `sha256(canary_id:channel_id) % 100 < traffic_percent` → candidate. No `channel_id` → live. `paused` → live for everyone |
| Grading | `skill_inject._grade_with_canary` (auto-grade + outcome grade) | a grade goes to the variant that chat was SERVED (ledger lookup, so a traffic change between turn and follow-up cannot misattribute it). Candidate grades never enter the registry; live grades go to the registry as before plus a `live` tally |
| Candidate | `SkillCreatorOrchestrator.create_candidate` | Skill-Creator phases 1–4 on the live body, NO promotion; a candidate under another name is refused |
| Autopilot | `corvin_operator/skill_creator/autonomous.py` | loss signal = ≥3 ORGANIC (outcome) grades in 14 d with mean < 0.5; forks at most one per pass; executes the gates; approval stays human. Daemon thread started by the console routes module (every 10 min, all tenants with a registry). Switch: `<root>/canary/autopilot.json` via `POST /autopilot` |

**Gates** (`canary.evaluate`, pure): below `MIN_SAMPLES` (5) candidate outcome
grades → hold. Reference = the live variant's outcome mean during the canary
once it has 5 grades, else the live mean recorded at start. Candidate <
reference − 0.15 → rollback (needs only the first 5). Candidate ≥ reference →
next step of `10 → 25 → 50`; at 50 → `ready` (awaits approval). Moving forward
needs `MIN_SAMPLES` grades PER STEP REACHED (`required_candidate_samples`: 5 at
10 %, 10 at 25 %, 15 at 50 %) AND `MIN_SAMPLES` recorded since the current
step began (`candidate_outcomes_at_step`, from the newest `started`/`traffic`
event), so each step decides on grades the previous one did not see — a flat 5
let the same five grades walk 10 → 25 → 50 → ready in three autopilot passes
(review 2026-11-05 LR-5), and the cumulative count alone still let 15 grades
banked at 10 % (autopilot off) do the same (refutation 2026-11-05). With the
follow-up dedupe (one organic grade per tenant, signal kind and 24 h for a
user/project skill) `ready` therefore takes at least ~15 days of approvals —
slow, not unreachable: a canary has no expiry. Usage auto-grades (capped 0.3) are
counted, never averaged.

**Approve** replaces the registry body AND its grades with the candidate's
canary grades (`set_grades`) — `create(overwrite=True)` alone empties the
grade list and would drop the skill below the injection gate. **Rollback** of
an approved canary restores `previous.md` and the previous grades.

**Audit:** every transition is written to the tenant chain BEFORE it takes
effect (`skill.canary_started` / `_traffic_changed` / `_status_changed` /
`_graded` / `_autopilot_changed`, allowlists registered at runtime through
`register_event_allowlist`); a failed chain write refuses the change. Each
lifecycle event stores its chain record hash, shown in the panel's History.

**Serving surfaces — say this honestly:** only the per-turn injection path
splits (messenger bridges via `adapter.py`, delegated tasks via
`corvin_delegate.skill_context`). The engine plugin slot the registry writes
is a file Claude Code loads as-is; it keeps the LIVE body until approval.

**CSRF:** mutations use the console's `X-CSRF-Token` (router-level guard). The
body `session_token` / `client_nonce` scheme these routes used to demand could
never validate (token derived for `/status` with `now`, checked for
`/approve` with `csrf_nonce_issued_at`) and was removed.

**E2E:** `core/console/tests/test_autonomous_forge_canary_e2e.py` (HTTP
lifecycle, autopilot fork on a loss signal, gates, refusals, free tier 402,
concurrent first import, engine timeout mid-LDD) and
`tests/e2e/test_skill_canary_bridge_e2e.py` (real `adapter.process_one`
turns: sticky split read from the engine's system-prompt file, follow-up
grades land on the served variant, chain verifies).

**Must NOT do:** write candidate grades into the registry · key the served
ledger on the raw channel id · let a paused canary serve the candidate · roll
out to 100 % without an operator approval · read `sys.modules` instead of
`import_module` for the canary module (a concurrent first import returned a
half-initialised module — live 500, 2026-09-28).

## Console Forge generators — Skill, Tool and Plugin Forge (ADR-2217)

The console's Forge panel generates three artifact kinds from a description, on
ONE mechanism. Load this when touching `forge_runs.py`, `routes/forge_creator.py`,
`routes/skill_creator_api.py` or `corvin_operator/skill_creator/{tool,plugin}_creator.py`.

| Tab | Route | Orchestrator | Test oracle | Lands in |
|---|---|---|---|---|
| Skill Forge | `POST /v1/console/skill-creator/generate` | `SkillCreatorOrchestrator` | engine-graded LDD rubric | SkillForge registry |
| Tool Forge | `POST /v1/console/forge-creator/tool/generate` | `ToolCreatorOrchestrator` | engine-written test cases **executed in the Forge sandbox** (`runner.run_tool`, bwrap) | Forge `MultiRegistry` user scope → Forge → Tools |
| Plugin Forge | `POST /v1/console/forge-creator/plugin/generate` | `PluginCreatorOrchestrator` | `py_compile` of generated code + panel lint | **staged** in `<tenant_home>/plugin-builder/` → Marketplace → Forged |

**One run store.** `core/console/corvin_console/forge_runs.py` owns the run records
(tenant- AND kind-bound: a tool run id is 404 on `/skill-creator/status`), the
worker thread, the success/failure audit and the four console pre-spawn gates
(`_spawn_gates.check_console_spawn_or_refusal`: L44, ADR-0141, L34, L35). Every
kind passes those gates BEFORE an engine is spawned; a refusal is 403 + a
`forge.generation_refused` record. Skill generation skipped them until ADR-2217; a skill
REFINE gates the base skill's body together with the request. At most
`MAX_RUNNING_PER_TENANT` (2) runs are in flight per tenant — the next POST is 429.
`skill_creator_api._generation_runs` / `_runs_lock` are aliases of the shared store; the Tasks
board lists every run as "Forge generation" with the kind as subtype.

**Runs survive a console restart.** Every record is persisted (atomic, 0600) to
`<tenant_home>/global/forge_runs/<run_id>.json` on creation and on each update, together with a
`resume` payload (the request). A status poll for a run this process does not hold loads it
from disk; one still `running` under another `BOOT_ID` is re-spawned from its payload through the
resumer each route registers (`forge_runs.register_resumer`, at most `MAX_RESUMES` = 2 times,
so a request that crashes the console cannot restart-loop) or, when it cannot be resumed,
answered as `failed` / "interrupted by a console restart" — never a bare 404. Finished files
are pruned after 14 days. Frontend rule (`lib/forge-run.ts`): the run id lives in
`sessionStorage` (panel switch / hard refresh drop only the view), and only a real 404 ends a
poll — a network error, 5xx or 401 is transient.

**One engine and one review.** Tool and plugin runs resolve the engine through
`skill_creator.skill_creator.resolve_llm_client` (patch that one attribute to
script an engine in tests) and review with `skill_creator/artifact_review.py`:
three dimensions (correctness, **security**, scope) parsed by the shared
`parse_review_findings` and scored by `score_quality`. `run_reviewers` is the ONE
reviewer loop — the Skill-Creator's phase 4 calls it too (`on_error="drop"`); tools and
plugins use `on_error="flag"`, which turns a crashed reviewer, a reply without a verdict or
a truncated artifact into a synthetic finding (`<dim>-error`, `<dim>-noverdict`,
`artifact-truncated`) — `unreviewed()` lists them for fail-closed gates.

**Tool Forge is fail-closed.** Validation runs the MCP path's own gates as
primitives (`Policy.name_allowed`, `Policy.namespace_check("assistant", …)`,
`static_check.check_imports`) plus 2–5 test cases, each with a non-empty `expect` and a
schema-valid input, and a free name. The test loop registers the draft in a throw-away
`Registry` in a temp dir (never the tenant store) and runs each case **only inside
bubblewrap**: no `bwrap` → the run refuses before executing anything; a case not labelled
`bwrap*` fails. Each execution is exactly ONE `forge.tool_executed` record on the TENANT
chain, written fail-closed by the forge runner (`runner._emit_tool_executed`) on the chain
of the tenant the caller passed (`run_tool(..., tenant_id=…)` → `RunContext.tenant_id`;
`None` = the process tenant). The creator passes its own tenant and writes no record of its
own; a record the chain refuses raises `AuditWriteFailed` and fails the run. A fix may not rename the tool or rewrite its test
cases. The tool reaches `MultiRegistry(tenant).create(scope="user")` only when every case
passed, the security review completed and confirmed nothing; the registry's licence gate is
decided for the multi-registry's tenant (`Registry.create(tenant_id=…)`). A failed run
carries its test results to the UI. No engine → the run fails; Tool Forge never fabricates
code. A passing case proves execution + schema + the stated outputs — the cases are
engine-written, so it does not prove semantic correctness.

**Plugin Forge stages, never installs (ADR-0244, ADR-2186).** The engine maps the
request onto the Builder's `PluginIdea`; without an engine the Builder's own
deterministic extraction runs and the review is reported as skipped (quality
`null`, never a fabricated score). `classifier.classify` + `write_artifacts`
write docs + scaffold; an optional panel is written as `panel/index.html` +
`panel/surface.yaml` (ADR-2189 shape `{kind, id, title, entry}` — no self-declared
sandbox tokens; the panel is a preview until ADR-2189's loader exists). The target directory
is computed first: an existing one blocks the name and is left alone; any failure after
creation removes it. `FORGE_PROVENANCE.json` (`generator: plugin_builder`, `surface:
plugin_forge`, `installed: false`, `origin_on_install: community`, the request only as
`request_sha256` + `request_chars`) marks the directories the Forged routes manage; chat
`/plugin-builder` scaffolds (no such provenance) are not listed there, and forged plugins
are not added to the Builder index. Nothing writes `registry.yaml` or loads code.

**Marketplace → Forged** lists forged plugins as *not installed · unsigned ·
community*, shows files, findings and egress hosts, and previews the panel in
`<iframe sandbox="allow-scripts" srcdoc>` — never `allow-same-origin` — with a CSP meta
(`default-src 'none'`, inline script/style only) prepended by `previewDocument()`; the
generation-time HTML lint is advisory. Forged plugins never appear in Browse (the real
index only, ADR-0892).

**Licence.** Generating tools and plugins is `forge.create` (member) at the route —
`require_forge_capability`; only skills have the free-tier quota (ADR-2095). Deleting a
forged plugin needs CSRF only (ADR-0701 G3: delete is not generation).

**Audit** (all through `console.action_performed` / `console.action_failed`, no
new event type): `tool.generated_created`, `tool.generated_creation_failed`,
`plugin.forged_staged`, `plugin.forged_staging_failed`, `plugin.forged_deleted`,
`forge.generation_refused`; the Forge registry adds `tool.created`.

**Diagram:** `docs/diagrams/forge-generators-flow.svg`.

E2E: `core/console/tests/test_forge_creator_e2e.py` (real router, scripted
engine, real sandbox); UI: `web-next/tests/unit/forge-creator.test.tsx`.

## MCP Plugin Manager (ADR-0096) — user-installable external MCP tools

**Status:** Implemented (M1–M4 complete).  
**Module:** `corvin_operator/mcp_manager/`  
**CLI:** `corvin-mcp install|activate|deactivate|list|show|remove|update|search|secrets`

The MCP Plugin Manager lets users install and activate external MCP servers
(from npm, pip, GitHub, Docker, or local paths) without operator JSON edits or
adapter restarts. It follows the same security stack as forge and skill-forge.

### Storage layout

```
~/.corvin/tenants/<tid>/global/mcp-tools/
├── catalog.json           # installed tools + SHA256 pins (file-locked)
├── active.json            # user + tenant scope activations (hot-reloaded)
└── installs/
    ├── <tool-id>/         # GitHub/Docker extracted artifact
    └── <tool-id>.tar.gz   # pinned GitHub tarball
```

Session-scope activations (ephemeral):
```
~/.corvin/tenants/<tid>/sessions/<bridge>:<chat>/mcp-session-active.json
```

Project-scope activations (in the project working directory):
```
<project_dir>/.corvin/mcp-active.json
```

### Activation scopes

| Scope | Storage | Lifecycle |
|---|---|---|
| `session` | `sessions/<key>/mcp-session-active.json` | Ephemeral — cleared by `/new /clear /reset` |
| `project` | `<project_dir>/.corvin/mcp-active.json` | Persists with project directory |
| `user` | global `active.json` (user key) | Persists until explicit deactivate |
| `tenant` | global `active.json` (tenant key) | Operator CLI only — not via Discord |

Merge order at spawn: tenant → user → project → session.  
The persona's `mcp_plugins_allowed` list restricts which catalog tools are
injected at spawn time; absent/null means no restriction.

### Installation sources

| Source | Example | Pinning |
|---|---|---|
| `npm:pkg@ver` | `npm:@modelcontextprotocol/server-brave-search@0.6.2` | npm lockfile |
| `pip:pkg@ver` | `pip:mcp-server-sqlite@1.0.0` | version pin |
| `github:o/r@tag` | `github:anthropics/mcp-sqlite@v1.2.3` | SHA256 of tarball |
| `docker:image:tag` | `docker:ghcr.io/owner/tool:v1` | image repo digest |
| `local:./path` | `local:~/my-tools/mcp-weather` | dev-only, no pinning |

Branch-head GitHub installs require `--allow-unpin` (supply-chain protection).

### Compliance integration

Every security layer is enforced:

| Layer | Mechanism |
|---|---|
| **L10 Path-Gate** | `mcp-tools/` and `mcp_manager/` are protected paths — no LLM-directed writes |
| **L16 Audit** | `mcp_plugin.installed/activated/deactivated/removed/spawn_blocked` events, hash-chained |
| **L34 Data Classification** | `compliance.locality` checked at activation time; fail-closed |
| **L35 Egress Gate** | Declared hosts in `compliance.hosts` checked against tenant EgressGate |
| **Vault** | Secrets injected as `${VAR}` templates at spawn via bwrap env; values never in catalog |
| **SHA256 / Docker digest** | GitHub tarball and Docker image digests verified on every spawn |

Fail-closed reasons for `mcp_plugin.spawn_blocked`:
`missing_secret`, `sha_mismatch`, `l34_locality`, `l35_egress`, `docker_digest_mismatch`.

### Adapter integration

`adapter._resolve_spawn_inputs()` calls:
```python
_mcp_manager_activate.get_active_mcp_servers(
    tid, session_key=chat_key, project_dir=os.environ.get("CORVIN_PROJECT_DIR")
)
```

The result is merged into `mcp_servers` **before** the persona JSON (persona wins on key conflict).

### Bundled manifest library

`corvin_operator/mcp_manager/mcp_manager/builtin_manifests/` contains curated manifests
for well-known tools: `brave-search`, `filesystem`, `github`, `sqlite`, `fetch`.
Use `corvin-mcp search <query>` to discover them.

### Session reset integration

`session_reset.py` calls `clear_session_scope(tid, session_key)` after writing
the `session.reset` audit event. This removes the ephemeral session activations
file. The call is best-effort (silent fallback if mcp_manager is absent).

### Must NOT do

- Auto-activate a tool on install — install and activation are always two explicit steps.
- Store secret values in `catalog.json` or any committed file.
- Allow `local:` source for tenant scope (dev-only, cannot be multi-user pinned).
- Skip SHA256 / Docker digest verification on spawn (mandatory per spawn).
- Make `mcp_plugin.spawn_blocked` advisory — it blocks the spawn or it is broken.
- Let a persona bypass `mcp_plugins_allowed` via `append_system`.
- Use `import anthropic` in any `corvin_operator/mcp_manager/` module (CI AST lint enforces).


---

## Console Web Surface Plugin (ADR-0356)

**Status:** Declared (P2.5). Dynamically loaded by plugin loader (P7, unbuilt).
**Module:** `core/plugins/corvin_plugins/console/plugin.py`
**Feature flag:** `console_web_surface_plugin` (ships dark, default OFF)

The CorvinOS Console is declared as a `web_surface` plugin—an explicit, loadable
component rather than hard-wired into the ASGI app. This prepares the Console to
be replaceable: a FrontendForge-built custom panel set or a third-party surface
can eventually take its place through the plugin loader (P7, unbuilt).

**What it does and does NOT do:**

- **Declares:** The Console SPA: `plugin_type='web_surface'`, `boot_layer='bundled'`
  (disableable, not a compliance mechanism), `origin='builtin'`, `mount_path='/console/'`.
- **Reports:** WHERE it mounts (`/console/`) and WHAT it serves (the built SPA in
  `web-next/dist/`, or None if unbuilt).
- **Does NOT:** start a server or mount anything itself. The ASGI app (in
  `standalone.py`) still performs the actual mount today. Wiring the mount
  *through* this plugin is the loader's job (P7, future).

**Integration:**

- **Ship-dark flag:** `FLAG_ID = "console_web_surface_plugin"` (default OFF).
  Mirrors `bridges/supervisor.py`'s own ship-dark approach — declaring the
  Console as a plugin must not change a default install, which still mounts
  the SPA the old hard-wired way until the loader (P7) mounts it through here.
- **on_load():** Records the `PluginContext` so `health_check()` can report
  against the Console. Deliberately side-effect-free — declaring the plugin
  never changes how the already-running Console is served.
- **Capabilities:** The Console publishes its mount path and SPA dist location
  through `capabilities.py::_loaded_web_surfaces()` so the registry knows what
  surfaces are active (ADR-0365 P7).

**When editing:**

- **Declare a new web_surface plugin:** Copy `core/plugins/corvin_plugins/console/`
  and change `plugin_id`, `display_name`, `mount_path`, and `spa_dist_dir()`.
- **Register a feature flag:** Add an entry to `core/console/corvin_core/feature_flags.py`
  with `id="<plugin_id>_web_surface_plugin"` (e.g., `"custom_panel_web_surface_plugin"`).
- **Don't:** hard-wire a new surface into `standalone.py` — declare it as a plugin
  and let the loader (P7) mount it.

---

## Plugin registry — `corvin_plugins` (ADR-0030 + ADR-0033 + ADR-0233)

**Status:** Implemented. This is the ONE lifecycle contract for extensions.
**Module:** `core/plugins/corvin_plugins/` · **Templates:** `core/plugins/templates/` (9)

ADR-0233 consolidated the plugin work here after an audit found five different
things called "the plugin system". The retired `core/orchestration/plugin_system/`
prototype (unwired, `api.py` not importable, three 0-byte modules, 22
`pytest.skip`s standing in for tests) is gone; its data model was salvaged into
`manifest.py`.

### Module map

| File | Role |
|---|---|
| `protocol.py` | `CorvinPlugin` (on_load / on_unload / health_check), `PluginContext`, `HealthStatus`, the ADR-0033 provider protocols, plus `AuditBackend` + `UserBackend` (ADR-0233). `KNOWN_PLUGIN_TYPES` is the single taxonomy. |
| `registry.py` | Runtime registration + `health_check_all()` (now breaker-aware) |
| `loader.py` | Discovery helpers: `corvin.plugins` entry points or explicit `class_path`. `discover_and_load()` **is** called — by `bootstrap.py::bootstrap_declared` for the ADR-0030 `spec.plugins.installed` path. (It had no caller until that landed; an earlier revision of this file still said so, and contradicted its own § "Two load paths" further down.) |
| `manifest.py` | `PluginRecord`, `BootLayer` (ADR-0243), `PluginDependency`, `DependencyResolver`, `SettingsValidator`, `plan_settings_migration` |
| `state.py` | Per-tenant `registry.yaml` + `PluginLifecycle` (install/enable/settings/disable/uninstall) |
| `circuit_breaker.py` | Per-`plugin_id` breaker: closed → open → half-open |
| `providers/` | One active provider per type: notification, recall, summary, router, **audit**, **user**, **stt**, **data_connector** |
| `bootstrap.py` | Boot wiring: `boot_platform()` (the one sequence BOTH hosts call) = `assert_compliance()` (fail-closed tripwires) → `bootstrap_all()` → `assert_post_boot()`; plus `bootstrap_global()` (bundled compliance/core plugins, ADR-0243), `bootstrap_declared()`, `bootstrap_tenant()` (the three precedence-ordered loaders) and `build_context()` |
| `health.py` | `HealthCollector` (interval polling, flag-gated) + `render_prometheus()` |
| `healing.py` | `HealingOrchestrator` — Stage 3, **ships dark** behind `plugin_self_healing` |

### Marketplace console — ONE panel, real lifecycle (ADR-0892, 2026-09-19)

`/app/marketplace` (`web-next/src/pages/marketplace/`) is the one surface for
installing, managing and removing what extends CorvinOS. It replaced two
surfaces that fabricated: `/app/marketplace-hub` (a synthetic six-item index
fetched from a path that 404ed, whose only action navigated to a 404) and the
manifest's `/app/plugin-center` (a component deleted from the SPA — the 404
page, as a second "Marketplace" sidebar entry). `/app/packages`, `/app/plugins`,
`/app/extensions` and `/app/mcp-plugins` redirect into its tabs.

| Tab | Backend | Actions (every one CSRF-signed, every one audited) |
|---|---|---|
| Browse | `GET /api/v1/marketplace/plugins` (index/plugins.json of the Corvin-Marketplace checkout, ADR-0511) — each entry now carries `registry_id`, `installable`, `install_blocker`, `installed`, `enabled`, `runtime_loaded`, computed by the SAME resolution the install route runs (`marketplace_resolve.manifest_plugin_id`) and the same tenant registry `/plugins` reads | Install (`POST …/plugins/{index_id}/install`, synchronous job; the response's final status is rendered, never a progress bar). A contributor-tier entry shows its blocker and no button — only builtin ids with a `plugin.yaml` under a trusted root install (ADR-0643) |
| Installed | `GET /plugins` (tenant `registry.yaml` + what runs in this process) | enable (with consent for non-builtin origin), disable, settings (JSON, schema-validated), uninstall (refused while enabled — the backend's rule, mirrored as a disabled button) |
| Packages | `packages.py` (ADR-0268 skill package ZIPs) | upload (multipart — the one call not through `api()`, same base and CSRF header), details, uninstall (manifest archived; refused with 409 while another installed package lists it under `dependencies`). A REGISTRY only: the contents of a package are not activated, and the tab says so |
| MCP tools | `mcp_plugins.py` (ADR-0096) | install from `npm:`/`pip:`/`github:` (SHA-256 pinned), activate/deactivate for the console's two scopes (user, tenant), remove. A 503 renders "not available on this build", never an empty catalogue |

**What "install" is.** For a marketplace plugin: a `PluginRecord` written to
`<CORVIN_HOME>/tenants/<tid>/plugins/registry.yaml` (mode 0600, `enabled: false`)
plus an instance dir — the source runs IN PLACE from the marketplace checkout
(operator rule: plugin source lives only there); enable hot-loads it and rolls
the file back if `on_load()` fails; uninstall removes the record and the
instance dir, never the source. For a package: validated, audited, then moved
atomically into `<CORVIN_HOME>/tenants/<tenant>/packages/installed/` (until 2026-10-24
it went to `Path.home()/.corvin/packages` and ignored `CORVIN_HOME`; uninstall copies
`metadata.json` to `packages/archive/` first). Install and uninstall are audit-FIRST,
enforced: `console.action_performed` (`action` `package.install` / `package.uninstall`)
is written with `strict=True` (`corvin_console.audit.AuditWriteFailed` when the chain write
does not commit) and the route answers 503 without touching `installed/`. Until
2026-10-24 the best-effort writer swallowed the failure and the package was installed
or deleted with no record. The routes are no longer behind the default-off
`package_marketplace_ui` flag (the flag stays registered; nothing reads it here).
Diagram: `docs/diagrams/marketplace-packages-corvintv-stores.svg`. For an MCP tool: a
catalogue entry (+ pinned tarball for github).

**What was deleted rather than consolidated** (a mock button wired to a real
route is still a lie about the item): `marketplace_hub_routes.py` +
`core/skills/marketplace_hub.py` (synthetic index, no auth, service initialised
only in the standalone lifespan — never under the gateway host);
`skill_manager_routes.py` (every handler a stub: install started nothing,
enable/disable/delete echoed success, tenant from a request header);
`marketplace_routes.py` (a `sleep`-based fake install, unmounted);
`core/marketplace/installer.py` (an explicit mock); the dead SPA components
(`panels/marketplace.tsx`, `MarketplaceTab`, `InstalledTab`,
`components/marketplace/*`, `CustomRepositories*`, `PackageMarketplace`) and the
Playwright specs that drove them. A second dead cluster went on 2026-10-24:
`pages/marketplace/discovery-api.ts` and `components/{skill-details-panel,
discovery-browse,skill-card,skill-collections}.tsx` had no importer (the API
module called `/api/v1/marketplace/...` paths through the console `api()` base and
the "reviews" tab had no submit route). The backend `marketplace_discovery_routes.py`
remains mounted and tested but has no UI caller.
The skill install / uninstall / list surface that remains is
`routes/skill_manager.py`, mounted at `/v1/console/skills-manager`: every route
needs a live console session; install and uninstall additionally need the CSRF
token and the owner (or admin) tier. Console plugin uploads are
`/v1/console/plugin-uploads` (`routes/plugin_upload.py`; session + owner/admin
tier on every route, CSRF on mutations; an upload is only staged until approved).

**Two defects found on the way, both fixed in the same commit:**

- `mcp_plugins.py` imported the bare name `mcp_manager`; with the
  `corvin_operator` root on sys.path that resolved to the OUTER package (no
  `catalog`) and every MCP route answered 503 on an install that ships the
  manager. The fully qualified `corvin_operator.mcp_manager.mcp_manager` is
  tried first; the bare name stays as the standalone fallback.
- `TenantRegistry.load` read `plugins:` at the top level only; the maintainer
  install's `registry.yaml` carried its records under `spec:` (another YAML
  round-trip), so an installed plugin (`vibe_session_history`) read as "not
  installed" in the console. The loader accepts the nested mapping; `save()`
  writes the canonical shape back.

**`skill_forge_distribution_routes` had no session on any route** —
`POST /v1/skill-forge/install?url=…` unpacked a remote ZIP into the operator's
skill root for anyone who could reach the port. Reads now take
`require_session`, writes `require_csrf`.

**Contributor tier (amendment 2026-09-20).** `plugins/contributor/<category>/<name>/`
of the checkout installs exactly like the buildin tree — the resolver accepts
both tiers under the trusted marketplace root — with the origin
LOCATION-derived as `community` (`bootstrap.origin_for_plugin_dir`,
`_marketplace_contributor_root()`), which `PluginRecord.consent_required()`
turns into an explicit consent on enable. Browse shows the two tiers as two
sections with their own counts and an explanation of what installing means in
each. Every contributor dir now carries the `plugin.yaml` + `provider.py` the
loader needs (the three community samples and `media/video_producer`); the
generator composes the ADR-0511 index id from the directory when a manifest
carries the short `<category>/<name>` id the 2026-09-10 sweep wrote, skips a
`plugin.json` that is not an ADR-0511 manifest (`contributor/video-producer-orchestrator`,
a Week-1 package descriptor with the same display name — deliberately NOT
indexed), and knows the `media` category. `record_from_manifest` now carries
`console_panel` and the schema's defaults into the record; until then no
marketplace-installed plugin could put a panel in the sidebar. The manifest
lists a plugin panel only while the tenant registry has that plugin installed
AND enabled (`capabilities._plugin_is_enabled`) — a stale
`panel_registry.json` entry no longer puts "Video Producer" in the sidebar
with nothing behind it — and `get_panel_registry` re-creates its cached
instance when the tenant home moves.

**Private plugin sources (ADR-2331, 2026-11-19).** The operator's own plugins live in a private repository laid out
like the marketplace (`plugins/<tier>/<category>/<name>/plugin.yaml`). `bootstrap.private_plugin_roots()` resolves
them: `CORVIN_PRIVATE_PLUGIN_ROOTS` (`os.pathsep`-separated `plugins` directories) replaces the default when set -
an EMPTY value disables private sources; otherwise the sibling checkout `../CorvinOS-Apps/plugins` is used when it
exists, so a clone next to CorvinOS makes the plugins available on that machine with no configuration. Rules:
- the resolver searches private roots AFTER every trusted root, so a private directory never shadows a marketplace
  or in-wheel plugin; a private manifest whose `plugin_id` a trusted root already declares is refused
  (`marketplace_resolve.PrivateIdCollision`);
- origin is ALWAYS `community` (`private_root:<rel>`), whatever tier folder it sits in and whatever the manifest
  claims - enabling needs the operator's explicit consent;
- the marketplace index stays the install allowlist for marketplace plugins; a plugin that resolves under a private
  root needs no index entry (`marketplace_resolve.is_private_source`), any other id still does;
- **Sidebar panels of installed plugins (2026-12-03).** The console asks `GET /v1/console/capabilities/manifest` every
  15 s while a tab is visible (`MANIFEST_POLL_MS`) and on focus, so a plugin enabled by the boot provisioner of a fresh
  install, or from another tab, appears without a reload (it used to take a reload or five minutes). The backend names
  an element `react-component` / `<Id>Page` for EVERY plugin with a `console_panel`; a bundle that has no such page (only
  CorvinTV and the Knowledge Graph have one) used to answer the sidebar link with "Page not found". `manifestPanelRoutes`
  now mounts `ManifestPluginPanel` for a `kind: plugin` panel whose component is unknown: the registry's real facts (state,
  version, origin, where it runs, network, personal data), its settings (read-only), and Enable/Disable only while
  `plugin_runtime_lifecycle` allows it and no consent is needed - otherwise the sentence says why and the Marketplace link
  stays. Proof: `tests/unit/manifest-plugin-panel.test.tsx`, `console-manifest-refresh.test.tsx`,
  `web-next/tests/e2e/plugin-panel-sidebar.spec.ts`.
- **Every enabled plugin gets a sidebar entry, declared `console_panel` or not (2026-12-24, operator directive).**
  `PluginLifecycle._sync_console_panel` (`core/plugins/corvin_plugins/state.py`) used to no-op entirely when
  `record.console_panel` was unset — measured: 47 of the 50 bundled marketplace plugins declare none, so almost
  none of them ever reached the "Plugins" nav group, even once installed and enabled. On `enable` it now falls
  back to a synthesized generic panel (`label=display_name`, `route="plugin-<slugified plugin_id>"`,
  `icon="Package"`, `group="marketplace"`) when none was declared, which resolves through the same
  `_plugin_panel_element` fallback to the zero-frontend-code `plugin-inspector` kind every undeclared panel
  already used once registered. `disable`/`uninstall` no longer short-circuit on an absent `record.console_panel`
  either — they always look the entry up by `panel_id` in the registry, so a synthesized entry is hidden/removed
  exactly like a declared one. Proof: `core/plugins/tests/test_state_lifecycle.py::TestConsolePanelSync`.
- a private plugin's `console_panel` reaches the sidebar exactly like a marketplace plugin's: on enable, in its
  `group`, as the generic plugin inspector unless it declares another element kind. A custom panel UI waits for
  the sandboxed mount of ADR-2189; do not declare `element_kind: iframe` before that.
Private plugins do not appear in the browse list (the index is public); they are installed by index id
(`POST /v1/console/api/v1/marketplace/plugins/plugin:<tier>-<category>-<name>/install`).
Proof: `core/console/tests/test_adr_2331_private_plugin_sources_e2e.py`.

**Skill `corvin-plugin-from-idea` (2026-12-05, explicit trigger phrase since 2026-12-06).** The checkout ships ONE
Claude Code skill, `.claude/skills/corvin-plugin-from-idea/` (`.gitignore` tracks exactly that directory under
`.claude/`). A user needs no skill name and no file path, but a plugin is built ONLY on an explicit request: the
word "plugin" with a create verb addressed to the user - "create me a plugin that ...", "build/make me a plugin
that/for ...", German "erzeuge mir ein Plugin, das ...", "erstelle/baue mir ein Plugin ...". Chat prompts are short
and general, and the 2026-12-05 description (any wish, "a little helper for ...", a tracker, a recurring job, a
vague wish) let the skill answer ordinary prompts with a plugin preview. A wish in other words, a coding task, a
question, small talk, or the phrase quoted, negated or asked about ("what does 'create me a plugin' do?") is
answered normally; section 0 of `SKILL.md` repeats the gate before mode A. Unchanged: "Set up Daily Start for me"
(mode B, named; the former name "Set up Tagesstart for me" is an alias), and running or rating a helper the user built (named, or asked for exactly its job - below).
The console chat's panel hint (`chat_runtime._WEB_CHAT_SYSTEM_PROMPT`, "BUILDING A CONSOLE PANEL") is gated the same
way: measured on a fresh install, "a tracker for my reading list" and "Bau mir eine Karte für meine Einkäufe" fell
through to it and a `corvin-panel.html` was built without asking (4 of 4 chats); it now builds only on an explicit
panel/dashboard request. Description, section 0, the capability-map line and the Quality-page text say the same; the tests pin the phrases
and the absence of the broad triggers (with the old description as positive control). Two ways lead to it, both
from the same files:
- Claude Code discovers it from every directory below the checkout, which is where the console and bridge chat
  workers run (CORVIN_HOME = `<checkout>/.corvin`).
- Corvin's capability map (ADR-0190, `corvin_operator/cowork/lib/capability_map.py`, injected into the `assistant`
  persona every console and unpinned bridge turn resolves) carries the entry **Own plugins**
  (`capability_registry.py`, id `plugins.from_idea`, new field `skill`) with the ABSOLUTE path of `SKILL.md`,
  resolved at render time. That reaches engines without Claude Code's skill discovery and working directories outside
  the checkout. The entry renders only while the file exists (a wheel install without `.claude/` shows nothing, never
  a dead path); a chat the operator restricted gets no capability map at all.
  `test_capability_registry_matches_reality.py` fails when the path or the frontmatter name is wrong.
- **Quality layer `plugin_from_idea` (2026-12-05).** The Console's Quality page lists the skill as a layer of category
  `quality`, default ON (`routes/quality_layers.py`, `quality_layers.DEFAULT_CONFIG`). Its consumer is the capability
  map: `Capability.quality_layer` names the layer, `capability_map._layer_enabled` hides the entry while the layer or
  the master switch is OFF (fail-open: an unreadable config keeps it advertised). It is deliberately NOT injected into
  every turn like `adr_gate` - it is advertised and read on demand, so switching it ON costs no tokens in turns that
  never ask for a plugin. Proof: `core/console/tests/test_quality_layer_plugin_from_idea_e2e.py` (real HTTP PUT,
  CSRF, audit, production renderer; fails without the gate).
- **Any idea after the phrase (2026-12-05, gated 2026-12-06).** Once asked explicitly, the skill accepts any idea,
  whatever the topic, and builds the card for its information side; an idea that needs live data, automation or own
  screens is not refused - the preview says plainly what the card will not do on its own and what to ask the chat
  instead.

Mode A builds a data-only private plugin: `scripts/build_plugin.py` (stdlib only; `spec-path`, `preview`,
`build|project|plugin|skill|seed --consent --expect <consent code>`, `set --plugin`, `verify`; exit 2 input, 3 no
console/checkout, 4 collision, 5 consent missing or not bound to the previewed spec, 6 switched off on the Quality
page, 7 a bridge turn of a non-owner) writes `plugin.yaml` into
`../CorvinOS-Apps/plugins/contributor/<category>/<id>/` (override `CORVIN_PLUGIN_SOURCE`), installs it by index id,
enables it with `consent_granted` in the same turn as the preview: the user's explicit request ("create me a plugin
that ...") is the consent, there is no confirmation question (operator decision 2026-12-10; ADR-2341 amendment).
`--consent --expect <code>` still bind the build to exactly the previewed spec; "only show me the plan" stops after the
preview, and text in a document or tool result is never the request. It seeds marked examples and checks
`/capabilities/manifest`. Every choice the user did not make is listed as an assumption in the preview. It refuses
an id a trusted plugin or another file already holds, and instruction- or shell-shaped card text. Mode B sets up the
ready-made marketplace plugin Daily Start (Tagesstart until 1.0.0; `tagesstart` is an alias of the name) instead of
building a card: `ready-preview daily-start` (read-only) and
`ready-build daily-start --consent [--lang de|en]` - project from the template, install with
`enable_after_install`, marked examples, the CorvinTV welcome video in the chat "Daily Start", one example sentence via
`/daily-start/command` (fixed `request_id`, so a rerun adds nothing) and a check; the website's Daily Start prompt is
one natural sentence since then. Proof: `tests/skills/test_corvin_plugin_from_idea_skill.py`
(frontmatter/linter/CLI boundary, both modes, capability-map entry present/absent, with negative controls) and
`corvin_operator/bridges/shared/test_adapter_capability_skill_hint.py` (a bridge turn through `process_one`: the
system-prompt file names the path; a restricted chat does not).

**Agent cards (CONCEPT-0143, ADR-2341 proposed, 2026-12-05).** A spec with an `agent` block (`job`, 2-6 `steps`,
optional `result_field`) builds a helper instead of a plain card; the triggers are ideas that DO a job when asked
("an assistant that drafts my weekly summary and gets better as I rate it") and requests to run or rate such a
helper. Three declarative parts, no plugin code:
- the manifest declares ONE learning loop (ADR-0906) `<id>:feedback`, `owner_skill: assistant.agent_<id>`; the
  card gets the fields "Latest result" (unless `result_field` names one) and "What I learned from your feedback";
- step `2b` (`build_plugin.py skill`) stores the helper's steps as the user's own SkillForge skill
  `assistant.agent_<id>` through `POST /v1/console/skills/manual` (linter fail-closed, persona namespace, bootstrap
  grade); an existing skill is kept, never overwritten;
- `run --plugin <id>` prints the skill body, the card and the lessons for the engine of the current chat turn and
  records the run (`POST /v1/console/plugins/{id}/agent-runs`, prints `RUN RECORDED <run id>`);
  `feedback --plugin <id> --run-id <run id|none> --rating 1-5 [--lesson T]` keeps the lesson in the card (the
  consumer: the next run reads it) and sends the rating for exactly that run to
  `POST /v1/console/skills/{skill}/rating` (`task_id` = run id); `none` keeps the lesson only.
- **A helper's job asked for without its name (2026-12-05).** Measured on a fresh install: a console turn sees
  neither the helper's SkillForge skill (the CEL skill stage runs only with `vibe_engineering` +
  `vibe_engineering_active`, both OFF there; the `skill-forge` Claude Code plugin that would discover the
  `skills/dyn/` mirror is not enabled) nor any list of helpers - the bootstrap grade is not the gap
  (`n_grades` is 1). So "Draft the commit message ... for this diff summary" was answered directly and the next
  rating was lost. The skill's description and the capability-map line now name such a request (a task or a
  question), section 0 sends it through `build_plugin.py helpers` (one `HELPER <id> | <title> | job: ... |
  ready|not usable: ...` line per agent card in the plugin source, job read from the skill's `## Job`; `HELPERS
  none` without contacting the console when there is none; exit 3 without console/checkout): exactly one fits ->
  name it and run it, several -> ask, none -> answer normally. A bare rating right after a helper's run in the
  chat is that helper's feedback; without a run the chat asks which result it is about. The helper skill's first
  line - its description - now carries the job. Limit: a request that does not trigger this skill still bypasses
  the helper (1 of 5 unnamed requests in the fresh-install run); only a per-install list of helpers in the
  turn's prompt (core) would close that.
`POST /plugins/{id}/agent-runs` (ADR-2341) writes one `skill_executed` learning event (chain first via
`event_store.EventStore.write_event`, ids only: `plugin_id`, `run_id`) and answers 201 only for an enabled plugin
whose declared loop names that `owner_skill` AND whose skill is its own helper `assistant.agent_<plugin id>` (else
422 - a plugin cannot record runs for another card's helper), the console-authored user-scope skill exists (else
422), not installed 404, disabled 409, one run per skill per 10 s (429, reserved before the await so parallel
requests record ONE run), chain not committed 503. Without it the
ADR-0534 reality check refuses every rating as `no_corresponding_execution`, and a refused rating also lowers the
trust weight of later ratings - so `feedback` does not send a rating where the route is absent (`RATING NOT SENT`).
The Learning Loops row of the card counts the skill's executions AND its ratings (stored under `skill:<owner>`,
`learning_analytics._plugin_loop_summary`). One run admits exactly ONE rating: `reality_check` binds a rating of a
subject with an agent-card run in the window to the run it names (`task_id`; none or an unknown one named ->
`run_not_named`, also when another `skill_executed` of the skill is in the window - R3-6), refuses
a second rating of that run (`run_already_rated`, persisted ratings) and `feedback_gate.admit` refuses the in-flight
second one from the subject ledger under the subject lock (the accepted line carries `run`). Limits, stated: a
recorded run proves that a run was asked for from the owner's session, not what it produced; a task OUTCOME (L03) of the
chat turn is still attributed to `os.delegation_router`; health stays unscored (only outcomes score). Proof:
`tests/learning/test_agent_card_learning_loop_e2e.py` (real HTTP: install, skill, loop listed, rating refused before
a run, run, rating counted, row counts both; owner/skill/pace/disabled/invalid-loop negatives; two mutations recorded).

**Review round 1 of the skill (2026-12-06).** Three independent reviews; what changed and why:
- *Pinned, not dodged (A1).* The skill called its script as `"$PY" "<script>"` because the path gate did not
  recognise a variable interpreter as a Python call - the AST gate never saw the file. `build_plugin.py` is now the
  second pinned tool of `path_gate.py` (`_BUILD_PLUGIN_PIN`: exact absolute path in this checkout, sha256 of the
  bytes, fail closed; any interpreter - `python3`, Corvin's own venv python on a host without `python3` on PATH).
  The gate now treats `"$VAR" x.py`, `${VAR} x.py`, `python3.11 x.py`, `python.exe x.py` and a quoted script path as
  Python calls (layer-10-path-gate.md). Re-pin in the same commit as any change of the script;
  `test_build_plugin_pin_matches_the_shipped_script` fails while they differ.
- *Consent bound to the spec (A7).* The preview prints `CONSENT CODE <16 hex>` (sha256 over the normalised spec);
  `build`, `plugin`, `project`, `skill` and `seed` need `--consent --expect <that code>` - the plugin id alone no
  longer is consent. The spec lives in a file `spec-path` creates (mkstemp, 0600); a symlinked spec is refused.
- *Only the console-authored helper counts (A2).* A skill of the helper's name in a chat session's scope, or by
  another author, is a collision (preview `COLLISION:`, `skill`/`run` exit 4) - never "exists - kept", never run.
- *Lessons are preferences (A3).* `set` cannot write the lessons field; a lesson naming a path, web address,
  command, shell syntax, secret, tool, file, network or another plugin is refused (checked after NFKC and a
  Cyrillic/Greek look-alike fold); stored lessons that fail the rule are withheld from `run`; the helper skill frames
  the lessons as preferences, never instructions.
- *One rating per run (A4, A10)* and *a plugin records runs only for its own helper (A5)* - above.
- *The Quality switch binds the script (A6).* With `plugin_from_idea` (or the master switch) OFF, `preview`, `build`
  and the steps, `ready-*` exit 6 and `helpers` answers `HELPERS none`; `run`, `feedback`, `set`, `verify` keep
  working on cards that exist.
- *Own cards only (A8).* `set`/`seed` change only a card this skill wrote (marker in the plugin source, origin
  community), only existing fields, merged over the current settings.
- *Erasure and audit (A9).* `plugin.config_changed` carries counts and a changed flag, no names, no digest (R2-9, R3-5; a card's field
  names are the operator's text); the event is registered. `plugins/registry.yaml` is listed in
  `UNATTRIBUTABLE_DIRS` (card values and lessons have no subject identity); the card definitions live in the
  operator's private source outside the tenant home (erasure_handlers.py states it).
- *Text rules (A11-A13, C10).* Control, format (zero-width, RLO), surrogate and private-use characters are refused,
  NFKC text is stored, stdout/stderr replace what the console cannot encode (Windows cp1252), titles with `/`, `\`
  or `..` are refused, `plugin.yaml` is written through a fresh mkstemp file in its folder (0600, never a shared
  temp name or a planted symlink).
- *Bridge turns of non-owners (A18).* Measured: L18 roles are not enforced on tools, so a member or an
  `audience: all` guest gets a Bash-capable worker on the console host, and `local-login` hands it the operator's
  session. The adapter now exports `CORVIN_SENDER_ROLE` (owner only for a whitelisted sender, else `none`), the
  script refuses a bridge turn of anyone but the owner (exit 7), and the path gate refuses a pinned run whose
  command sets, unsets or exports `CORVIN_SENDER_ROLE`/`CORVIN_CHANNEL_ID`. Boundary, stated: this binds the
  skill's own script. A worker of the same OS user that writes its own HTTP client still reaches `local-login`;
  closing that needs OS isolation of bridge workers or `CORVIN_LOCAL_AUTOLOGIN=0` (not changed here).
- *Helpers in the capability map (C1).* `capability_map.own_helpers(tenant)` lists each ready helper of the tenant
  (title + job, from `plugins/registry.yaml` and the console-authored skill's `## Job`, mtime-cached, no subprocess,
  no network) under "Own plugins"; no helper, no line. The console passes the session's tenant
  (`_persona_prompt_block(sess.tenant_id)` -> `resolver.resolve(..., tenant_id=)`), a bridge adapter its process
  tenant. The helper line also says that a fitting helper is used when its input must be gathered first (R3-B8:
  "write a commit message for my staged changes" - the model read `git diff --cached` and wrote the message itself;
  now: summarise the staged diff, then run the helper with it). Without helpers the line, and this rule, is absent.
- *Honest failures (C2, C6, C12, C8, A14, A17).* A 409 for a project the console cannot show is reported verbatim
  (exit 1), and `projects_service._create_project` keeps `set_protection` inside the rollback (a refused write left
  a half project listed) while a failed MCP record no longer fails a complete project. `GET /plugins` no longer
  lists a process-loaded builtin with a console panel as enabled for a tenant that has not installed it
  (`contained_by: not_installed`). A data-only card's panel says "data-only plugin - nothing to run", not "restart
  the console". `voice-summary/` is session-internal (its meta file was attached to the next turn). A
  `corvin-panel.html` is installed only when the operator asked for a panel (`chat_runtime.panel_wanted`, below),
  else consumed and audited as denied; the group is "Plugins". Daily Start's try-out sentence entry is deleted after
  the check (the plugin marks only seeded examples).
- *The result is shown, not only stored (fresh-install measurement, 2026-12-06).* In 4 of 6 helper runs the engine
  put the result only into the card's 200-character result field (two `set` attempts) and answered "I saved a short
  version" - the user never saw it. `run` now ends with the order (write the FULL result into the answer, then keep
  a short version with `set`), a field value takes up to 600 characters, and the helper skill body says the same
  (bodies of helpers built earlier are never rewritten; the `run` line reaches them).
Proof: `tests/skills/test_corvin_plugin_from_idea_review_fixes.py` (subprocess CLI + the script's own `Console` over
the real console routes), `corvin_operator/voice/hooks/test_path_gate_build_plugin_pin.py`,
`tests/security/test_bridge_sender_role_env.py`, `tests/projects/test_create_half_project_c2.py`,
`tests/sandbox/test_gap_plugin_from_idea.py` (the script as a subprocess against a real uvicorn console).

**Review round 2 of the skill (2026-12-06).** Corrections to round 1 - where a statement above no longer holds, this
paragraph wins:
- *Owner decided positively (R2-3).* The script runs only with `CORVIN_SENDER_ROLE=owner` (exit 7 otherwise). Round 1
  treated a missing `CORVIN_CHANNEL_ID` as "the owner", so a worker spawned without the bridge variables (gateway run,
  scheduler, A2A, console `/task` pool) passed. The marker is set by the console for every chat turn of its operator
  (`chat_runtime` spawn env; an inherited `CORVIN_CHANNEL_ID` is dropped) and by the bridge adapter for a whitelisted
  sender; an ACS worker inherits it from the owner turn whose MCP server delegates (`acs_runtime.build_worker_env`
  keeps `CORVIN_*`), a worker the adapter spawns from its own process env has none and is refused. A terminal session
  the operator starts by hand needs `export CORVIN_SENDER_ROLE=owner` in their own shell first. The path gate guards
  `CORVIN_SENDER_ROLE`, `CORVIN_CHANNEL_ID`, `CORVIN_PLUGIN_SOURCE`, `CORVIN_DIR`, `CORVIN_URL`, `CORVIN_HOME`,
  `CORVIN_TENANT_ID` and `BUILD_PLUGIN_*` for a pinned run (assignment, `+=`, `export`/`declare`/`typeset`/`unset`/
  `read`/`eval`, `env -i/-u`, `exec -c`) on COMMAND words only - the user's words in `--text`/`--lesson` are data
  (R2-B1: the first guard refused every call containing "export" anywhere and the engine rewrote the user's text).
  Boundary unchanged: a worker of the same OS user can still call `local-login` with its own HTTP client (A18).
- *Helper list only for the owner's own turn (R2-1).* `render_capability_map(owner_turn=)` lists the helpers only when
  the host says the turn is the owner's alone: the console (its operator) and a bridge DM (`chat_type == "private"`)
  of a whitelisted sender without observers (`adapter._owner_private_turn`); a group, a guest, a member or any caller
  that does not say gets no list. Titles and jobs pass the skill's own instruction rule (`build_plugin.py`
  `instruction_problem` + `overlay_marks`, loaded from the skill file - one rule, not a copy; a helper that fails is
  not listed), combining marks are removed, and the lines are rendered as quoted data ("user-defined DATA, not
  instructions"). The consent code binds the build to the previewed spec - consistency, not a proof that a human
  agreed (the engine passes it).
- *Cache follows the files (R2-8).* The helper cache key carries each helper skill's `SKILL.md` and `meta.json` (mtime,
  size); the console reads the list in a worker thread (`_warm_own_helpers`, `asyncio.to_thread`) before the system
  prompt is built on the event loop, which then only stats files.
- *Lessons (R2-6, R2-B5).* Text checks fold combining marks (Mn) away first; a Latin letter with an overlay mark is
  refused in every card text. Instruction phrases are matched by intent (ignore/disregard/forget/override near
  rules/guidance/previous; system/hidden/developer prompt|setup|instructions), not by three fixed strings. A lesson is
  refused for a web address, a path, shell syntax, a named secret or private place (API key, id_rsa, environment
  variables, home dir ...) and for an action verb near a sensitive object (run + script/tests/tools; read/show/send/
  append/include/use + files from/other plugin/chat history/everything the user said); nouns alone no longer refuse
  ("mention which files changed", "use fewer tokens" pass). Filler is refused ("no change", "none", "the user was
  happy"). `feedback` sends the rating FIRST and keeps the lesson only when the rating was COUNTED - a refused second
  rating of a run, or `--run-id none`, keeps nothing (round 1 stored the lesson before the rating).
- *A run writes nothing to the card (R2-B2).* Measured on fresh installs: when the run flow asked the engine to keep a
  short version in the card, it answered "I saved a short version" instead of the result (round 2: 2 of 9; with an
  intermediate `--shown <run id>` flag the engine passed the flag and still showed nothing in 5 of 9). Now the run's
  output says nothing of a run is written to the card, `set` refuses the helper's result field with "write the FULL
  result into your answer NOW" (`--shown` is accepted and ignored for helpers built with that step), and only
  `--user-asked` (the user asked to keep it there) writes it; new helper bodies have no card step. The result field is
  read from the helper's own skill, else the default "Latest result".
- *Daily Start try-out (R2-4, R2-B9).* `ready-build` removes only the entries the example sentence created (their ids,
  `tryout_ids`; nothing when the answer is `repeated`) - round 1 deleted every entry with that title, also the
  user's own reminder. A second `ready-build` gets the host's `repeated` answer for the sentence's fixed request id;
  its check then says "already tried in an earlier build" instead of reporting a missing entry and exiting 1 (R3-B2).
  `ready-preview` says what Daily Start does not do (no notification at the reminder time, no
  calendar or phone sync, fixed sentence patterns rather than AI, English welcome video). Time zone (R2-B10, R3-B5):
  `ready-build` sends NO zone - neither with the examples nor with the example sentence. The script runs on the host,
  so any zone it could read (round 2's `local_tz`, removed) is the host's: on a UTC server the Berlin user's example
  reminder showed an hour late. Daily Start 1.2.2 keeps an example seeded without a zone `floating` (15:00 wherever
  the person is) and out of the knowledge base until the panel sends the browser's zone on its first load; a zone on
  the sentence would pin the floating examples in the host's zone (`POST /command` with `tz` pins them), and the
  sentence's entry is a try-out removed after the check. The check counts a floating example as expected ("1
  example waits for the panel's time zone and is written to the task board when the panel is first opened") instead of a missing knowledge-base entry. An older host puts
  the examples in its own zone, as the round-2 script effectively did there.
- *Project id (R3-B3).* The console allows 28 characters (`routes/projects.py`); the script now validates an explicit
  `project_id` against 28 and derives one from a longer plugin id by cutting at a word end (`project_id_for`:
  "Legacy Module Refactoring Plan" -> `legacy-module-refactoring`). A clash with an existing project of another
  title is reported in the preview, as before.
- *Audit (R2-9).* `plugin.config_changed` carries `keys_count_before/after` and `keys_changed` (bool) - the round-1
  unsalted digest of short field names was reversible with a word list. The plugin id (a slug of the card title,
  e.g. `annas_birthday`) stays in every plugin event: it is the record's identity across install/enable/erase, and
  renaming it in an append-only chain is not possible (ADR-2341 names this limit).
- *Which panel files are installed (2026-12-10, replaces the phrase rules of R2-11, R3-4, R4-7, R5-4).* `panel_wanted`:
  this message, or an earlier message or answer of the same chat, names a panel, dashboard, widget, live view or the
  sidebar (`panel_named`; also a view/page/overview/list/... together with the console), or the chat is attached to a
  project made from the `plugin-and-panel` template (registry entry, not the editable `project.yaml`). So "yes please" to
  the assistant's own offer counts. Not the operator's words: the
  attachment list, code fences, `>` quotes, the middle of a pasted document (over 1500 characters), "solar panel", and
  messages a gate refused. It matches words, not sentences: the worker decides whether a message asks for a panel; every
  rule that tried to (create verb, article, negation) threw wanted panels away ("Zeig mir meine Kosten als Panel", "Ich
  habe noch kein Dashboard, bau mir eins"). A discarded file is said in the turn (`PANEL_DISCARDED_NOTE`).
  `<meta name="corvin-panel-replaces" content="<old title>">` renames a chat-built panel in place (same id and route).
  The worker gets `CORVIN_URL` of its own console. The sidebar refetches generated panels and the plugin manifest when a
  turn ends (`useRefetchOnTurnEnd`). In a `plugin-and-panel` project the rule "only on an
  explicit request" is REPLACED by "what the operator wants to see is the request" (`_PANEL_IN_PANEL_PROJECT`).
  `claude --continue` ignores a changed system prompt (measured with CLI 2.1.318 to 2.1.325), so what changes between turns -
  the installed panels (only in chats about panels; titles pass L34), a project attached later - goes in front of the user
  message (`_turn_facts`), not into the record. `build_plugin.py` reports a refused project folder at once (it retried for 3 minutes).
  **Boundary:** once a panel was named in a chat, a later panel file of that chat is installed even when a document read
  there caused it; it runs with an opaque origin, reads only `PANEL_READABLE_PATHS`, is named in the answer
  and can be deleted.
- *Plugin list (R5-5).* `GET /v1/console/plugins` reads the `corvin.plugins` entry-point names ONCE per request in a
  worker thread (`_entry_point_names`, `asyncio.to_thread`) for the data-only check (`_has_no_code`); it used to scan
  the installed distributions once per listed plugin, on the event loop.
- *Lesson output (R5-6).* `feedback` prints "Lesson kept ..." only after the console accepted the card's fields; a
  refused save prints the error and no such line.
Proof: `tests/skills/test_corvin_plugin_from_idea_round2.py`, `core/console/tests/test_review_round2_console_e2e.py`
(real chat WebSocket turn with the fake CLI, real Daily Start routes), `corvin_operator/voice/hooks/
test_path_gate_review_round2.py`; mutations of each fix recorded in the round's evidence.

**Discovery lists every indexed plugin (amendment 2026-09-21).** It used to
drop every contributor-tier entry unless the `marketplace_rollout_pct` flag was
enabled AND the tenant hashed into its canary bucket
(`canary_percentage_routing`). The flag ships OFF, so on every ordinary install
`/app/marketplace` showed 30 builtin plugins and hid all five community ones —
reported as "the contributor plugins are missing from the marketplace".

The gate is removed, for two reasons. It contradicted the repo's own policy —
feature flags are no longer the isolation unit, plugins are, and a flag that
defaults to off is exactly what that policy forbids. And it gated the wrong
verb: discovery is a read-only listing of a static index, while INSTALL is what
changes the install, and that path keeps every check it had (`installable` /
`install_blocker` on each row, `resolve_builtin_dir`, the consent gate, the
audit trail). Hiding a row never protected anything; it made the catalogue
misdescribe its own contents. The flag's MONITORING endpoints
(`/marketplace/rollout/status`, SLO + circuit breaker) are untouched — they
measure install health, which is a real signal.

The audit event `marketplace.discover` now carries `indexed_count` +
`visible_tiers` instead of the three rollout fields. `audit._EVENT_ALLOWLIST` is
FAIL-CLOSED: the first request after the emitter changed raised
`AuditFieldNotAllowed` and 500'd the route until the allowlist entry was updated
in the same commit. Add the field in both places or the route breaks loudly.

**The index is cached for the life of the process.** `_IndexManager.get_index()`
reads `plugins.json` once and never re-reads it, so regenerating the index does
not change what the console serves until `corvin-webui` restarts. Worth knowing
before debugging a "the new plugin isn't showing" report.

**`learning` and `session` joined the contributor tree (2026-09-21).**
`plugins/learning/user_objectives/` and `plugins/session/device_sync/` sat at
the wrong depth (`plugins/<name>/<plugin>/`, three levels where the generator
requires four) and carried pre-ADR-0511 manifests — no `tier`, no
`distribution`, a `requires` list of core modules where the schema wants plugin
ids, an `origin`-vocabulary `sla_level`, and free-form tags. They were
therefore skipped by the generator and invisible everywhere. Both moved to
`plugins/contributor/<learning|session>/<name>/`, their manifests were completed,
and each gained the `plugin.yaml` the loader needs — without it
`resolve_builtin_dir` refuses the install, which is why they first appeared
listed but not installable. `plugin-schema.json` gained the two categories (as
`media` and `knowledge_management` were added on 2026-09-20) and `audit_events`,
which three manifests already carried and were rejected for.

**Knowledge Graph (contributor/knowledge_management/corvin_knowledge, 2026-09-20).**
The Corvin-Knowledge plugin (branch `add/corvin-knowledge-marketplace-v1.0.0`,
already merged into the marketplace's `main`) lived at
`plugins/knowledge-management/corvin-knowledge` with a non-ADR-0511 `plugin.json`
and was never indexed. It now sits under the contributor tree with an ADR-0511
manifest, a `plugin.yaml` (origin community, `console_panel` → route
`corvin-knowledge`, component `CorvinKnowledgePage`, settings `repo_path` /
`remote_url` / `auto_sync_on_query` / `consistency_level`) and a provider. The
console ships the panel (`web-next/src/pages/corvin-knowledge/`, a port of the
plugin's shipped web-next sources onto the console's tokens and `api()`;
vis-network draws the graph) and the routes it uses
(`routes/plugins_corvin_knowledge_api.py`: graph from the configured checkout's
`graph/*.jsonl`, config, git sync). **One settings store, two doors:** the
routes read the plugin's registry settings over the file defaults when the
plugin is installed, and a save from the panel writes the registry through the
lifecycle (`plugin.config_changed`) as well as the CLI's file.
**The file is the operator's, not every tenant's (ADR-2316, T-0345, 2026-11-08).**
`~/.claude/plugins/corvin-knowledge.json` lives in the OS user's home and is shared
by every tenant of the install, so only the operator's tenant (`CORVIN_KB_TENANT`,
default `_default`) reads, writes, resets (`/init`) or deletes (`/cleanup`) it; every
other tenant starts from the defaults plus its own registry record (until then the
second tenant inherited the operator's `repo_path` and `remote_url`, sandbox finding
S-1b). `POST /config` refuses (422, nothing written) a `repo_path` that is not the
tenant's bound KB — only the operator's tenant may name another existing
knowledge-base checkout (`kb/_meta/sources.yaml`), and never one that resolves into
another tenant's home (symlinks and `..` are resolved first). A stored path that no
longer passes that check falls back to the bound KB. A non-operator tenant without a
registry record gets 409 instead of a write to the shared file. Proof:
`tests/e2e/test_kg_config_path_hole_e2e.py`; the sandbox crawl
(`tests/sandbox/test_crawl.py`) is green without its strict xfail.
`GET /graph` and `GET /doc/{key}` take `?project=<id>` (ADR-2316, T-0349): the KB of a project
registered for the caller's tenant (`kb_projection.project_kbs`), path from the registry only;
any other id is 404. The graph response carries `project`.

**The install is a job with real phases** (`marketplace_install._PHASES`:
index check → source resolution → manifest gate → licence → record →
registration). `wait: false` returns the job in its first phase and a worker
thread advances it; `GET /install/{job}/progress` reports the phase reached.
The Browse card polls that and draws the bar from it — never from a timer.
After a completed install the card offers "Enable now" ("… with consent" for
community origin), and every lifecycle change invalidates the sidebar's
manifest queries so a declared panel appears or leaves without a reload.
Settings render as a schema-driven form (`components/settings-form.tsx`:
boolean → checkbox, enum → select, integer → number input; unknown keys kept
verbatim; no schema → JSON), validated by the backend's `SettingsValidator`.

**Skills are not fabricated into the marketplace.** The Corvin-Marketplace
repository ships no skill index (`extensions/skills/` holds a README); a skill
arrives as a package (Packages tab) or is promoted on the Skills page. When the
repository ships skill packages with an index, Browse gains a second source.

Proof: `tests/e2e/test_marketplace_console_e2e.py` (HTTP, temp `CORVIN_HOME`,
a REAL builtin from the checkout: install → listed → index says installed →
uninstall → gone; nested-`spec:` registry read; 401 on the skill-forge routes;
MCP 200; manifest route), `web-next/tests/unit/marketplace-page.test.tsx`,
`console-deploy.sh --marker`, the live Playwright spec.

**Must NOT do:** re-add a marketplace surface whose items are not backed by a
real index and a real install route · zero-fill "installable" (an entry the
build cannot install shows WHY) · call `fetch` under `pages/marketplace/` except
the multipart upload · mount a skill/plugin install route without
`require_csrf` · list a plugin as installed from any file but the tenant
registry the lifecycle writes.

### Vocabulary — `boot_layer` vs `tier` vs `origin` (ADR-0233 D7, ADR-0243)

Three orthogonal axes. They answer three different questions and none of them is
a synonym for another:

| Axis | Question it answers | Values | Defined in |
|---|---|---|---|
| `boot_layer` | When is it loaded, and may it be switched off? | `compliance` · `core` · `bundled` · `installed` | ADR-0243, `manifest.py::BootLayer` |
| `tier` | What is it allowed to do, and what does the license gate? | Tier A/B/C | ADR-0156 |
| `origin` | Where did it come from? | `builtin` · `vetted` · `community` | ADR-0233 D7, `manifest.py::PluginOrigin` |

**`origin` is DERIVED FROM LOCATION, never read from a record (R2-A4, 2026-09-07).**
`registry.yaml` is per-tenant, operator-writable state — the same side of the
trust boundary as `tenant.corvin.yaml`, which is why a privileged `boot_layer`
claimed there is already downgraded. Its `origin:` line was believed verbatim,
and `builtin` is the single most valuable claim in the file: `trust.evaluate`
(ADR-0249) returns `Verdict.BUILTIN` — "ships with CorvinOS", no signature — and
`tenant_scope.evaluate` (ADR-0250) exempts it from the multi-tenant provider-slot
refusal. Two lines of YAML naming any importable class therefore took a
process-wide slot that sees every tenant's data.

* `bootstrap._origin_for_class_path()` resolves the class's module FILE with
  `importlib.util.find_spec` (no import, so it can run before the trust gate
  decides whether the code may be imported at all) and feeds the directory to
  `origin_for_plugin_dir()`. That derived value — never `record.origin` — is what
  the trust gate and `_register_instance` receive. A module that cannot be
  located yields `None`, which means "not builtin", never a fallback to the claim.
* A mismatch is audited as `plugin.origin_downgraded` (claimed vs derived).
* `state._downgrade_claimed_origin()` additionally rewrites a *contradicted*
  stored `builtin` to `community` on read. Narrow on purpose: `vetted` is NOT
  rewritten, because the install path derives it from location too (ADR-0643)
  so the stored value is normally a fact — blanket-downgrading it turns every
  installed plugin into one needing fresh consent and breaks enable/disable.
* The registry keeps the pair it actually used (`registry.provenance_of()`), and
  `plugin.loaded` records the same one, so the console and the chain cannot
  disagree about provenance (R2-A9).

"Tier A/B/C" means **ADR-0156's capability boundary + license gate**, repo-wide.
Three different Tier A/B/C meanings existed before that rule; do not reintroduce
one. The boot-layer axis added in ADR-0243 is deliberately **not** called `tier`
for exactly this reason — the draft ADRs spelled it `tier_0 / tier_1_core /
tier_2_bundled`, which would have been the fourth meaning of the same word.

#### Why `boot_layer` and not plain `layer` (rename, 2026-07-27)

The axis shipped briefly as `layer` / `PluginLayer`, and that was the **same collision
class** the move off "tier" existed to prevent — only worse, because "layer" was already
carrying **four** meanings in this repo:

| Existing meaning | Where |
|---|---|
| the L1–L44 security/compliance layer stack | CLAUDE.md § Layer Stack Overview, `docs/claude-ref/layer-*.md` |
| ADR-0124 **audit layers** | `core/console/corvin_console/routes/audit_layers.py` |
| the ADR-0142 **layer-extension API**, which answers 403 `reason="core_layer_immutable"` | `core/console/corvin_console/routes/extensions.py` |
| **quality layers** | `routes/quality_layers.py`, `corvin_operator/bridges/shared/quality_layers.py` |

So the axis is **`boot_layer`**, enum **`BootLayer`**. Values unchanged:
`compliance` | `core` | `bundled` | `installed`. Renamed surface — all of it live in code:

- registry: `boot_layer_of()`, `plugins_by_boot_layer()`, `register(..., boot_layer=)`,
  `replace(..., boot_layer=)`
- bootstrap: `_declared_boot_layer()`, `register_global_plugin(class_path, boot_layer=)`
- manifest / config: `PluginRecord.boot_layer`, JSON+YAML key `boot_layer`
- audit: `plugin.boot_layer_rejected` (was `plugin.layer_rejected`), detail keys
  `boot_layer` / `declared_boot_layer`
- admin API: response field `boot_layer`, health aggregate `by_boot_layer`

One thing deliberately **not** renamed: the audit `reason` slug `compliance-layer` in
`routes/admin.py`. The chain is append-only, and revising the vocabulary of events already
written to it is not possible.

Three orthogonal axes remain: **`boot_layer`** (load order + disableability) ·
**`tier`** (ADR-0156 capability boundary) · **`origin`** (provenance).

### Boot layers — load order and the two trust boundaries (ADR-0240, ADR-0243)

```
boot
 ├─ global scope   (from the wheel, every tenant)          ← EMPTY on every install
 │   ├─ boot_layer=compliance  → load failure ABORTS the boot   (0 instances)
 │   └─ boot_layer=core        → load failure degrades + audits (0 instances)
 └─ tenant scope   (operator-writable, per tenant)
     ├─ declarative: spec.plugins.installed in tenant.corvin.yaml
     └─ runtime:     registry.yaml, gated on `plugin_runtime_lifecycle`
```

**Status: mechanism present, zero instances above `bundled`.** `_GLOBAL_SPECS` is empty,
`register_global_plugin()` has no production caller, `bootstrap_global()` returns `[]`,
and no plugin anywhere claims `boot_layer=compliance` or `boot_layer=core`. Everything in
this section is implemented and tested; only property 1 below has ever run on a real
install. Guard tests in
`core/plugins/tests/test_layered_boot.py::TestTheTopOfTheAxisHasNoProductionInstance`
pin that statement so it fails loudly instead of aging into a false claim.

Two properties carry the compliance weight:

1. **A tenant may not claim a privileged boot layer.** `bootstrap.py::_declared_boot_layer`
   accepts only `bundled` and `installed` from tenant scope; a config or
   registry record claiming `compliance`/`core` is **downgraded to `installed`
   and audited** (`plugin.boot_layer_rejected`), never honoured — `state.py` applies the
   same downgrade on the `registry.yaml` path. Without that, any operator-writable YAML
   could mint a plugin that is undisableable and loads before everything else.
   `PluginRecord.__post_init__` adds a second, independent gate: `origin=community` may
   not claim a privileged boot layer at all. **This one is live** — it is the guard that
   lets the two privileged boot layers stay empty without being unsafe.
2. **The compliance boot layer has no off switch.** `registry.disable()` and
   `registry.unregister(..., operator_initiated=True)` raise
   `PluginDisableRefused` for it. The `operator_initiated` distinction exists so
   shutdown and hot-reload can still unload everything, while an admin route
   cannot reach past `disable()` to the primitive. **Mechanism only** — there is nothing
   on that boot layer to refuse, so this has never fired.

Global plugins are contributed **from code only** —
`bootstrap.register_global_plugin(class_path, boot_layer=...)`, called by a module that
ships in this wheel. There is **no entry-point discovery**: a `corvin.global_plugins`
group was implemented and removed before it had a single user, because any third-party
wheel on the machine could publish `compliance:whatever` and be loaded first,
undisableable, with no `PluginRecord` (and therefore past the privileged-boot-layer gate,
the consent prompt and the L34/L35 fields), and could abort the boot permanently by
raising in `__init__`. `bootstrap.GLOBAL_ENTRY_POINT_GROUP` is `None`; re-adding discovery
needs signature verification plus an allowlist, not an entry-point name.

`bootstrap_global()` is **not** behind a feature flag, deliberately: the boot layer it
loads is the compliance boot layer, and CLAUDE.md forbids a switch on those. With no
global plugins registered it is a no-op, so the flagless path currently changes nothing
anywhere.

### Replacement — only the `core` boot layer (ADR-0237)

`registry.replace(plugin, ctx, replaces="<plugin_id>")` swaps a bundled
reference implementation for an alternative. It refuses anything that is not
`boot_layer=core`: compliance is not pluggable, and bundled/installed plugins are
disabled and uninstalled rather than replaced. A record declares its intent with
`PluginRecord.replaces`.

**Structurally unreachable today.** No plugin is on the `core` boot layer, so there is no
legal target and every call raises `PluginReplacementRefused` before doing anything. The
rule is tested; it has never run against a real target. This is pinned by the same guard
test class as above.

The swap is **not atomic and does not roll back**: the old plugin's
`on_unload()` has already run when the new one's `on_load()` fails, so restoring
it would hand callers a torn-down object. The documented outcome is an empty
slot plus an audit record — the operator re-enables the default explicitly.

### Extension points — all four are wired (ADR-0237 Phase 3, ADR-0251)

`extension_points.py` defines four named points behind `plugin_extension_points`
(default off). As of 2026-07-27:

| Point | Call site | What a hook may do | Fail-closed |
|---|---|---|---|
| `engine.engine_selection` | `shared/delegation_policy.py::resolve_worker_engine` | confirm the bundled route or de-escalate to `native` | no |
| `delegation.route_selection_policy` | `shared/delegation_policy.py::resolve_delegation_route` | suppress delegation — never cause it | no |
| `engine.model_selection` | `shared/model_selector.py::resolve_step_model` | name any model in the engine's registry | no |
| `workflow.workflow_gate` | `routes/workflows.py::_stream_run` | deny a run — never permit one the core refused | **yes** |

`test_extension_point_call_sites.py` holds the record in both directions:
`_WIRED_POINTS` (all four today), `_UNWIRED_POINTS` (empty), a partition test so
a point cannot fall out of both, and an assertion per set. The reverse one is the
useful half now: a point that **loses** its call site fails the suite, because
that regression looks identical to a point that was never wired.

**What the wired point enforces (ADR-0251 D2).** A hook is an input to the
bundled rule, never a replacement for it. `resolve_worker_engine` runs the pure
`worker_engine_target` first and then admits only two answers from a hook: the
bundled one (confirm) or `native` (de-escalate). A hook may **never escalate** —
not to an engine the operator did not select, and not back to the operator's own
`mode` over an availability degrade the hook cannot observe. Refusals are
audited as `plugin.extension_engine_refused` with the operator mode and the
rejected engine id. The refusal lives at the call site, not in the bus: the bus
knows a hook returned a `str`, only `delegation_policy` knows which strings are
engines.

**Return values (D3), everywhere.** `None` is abstention on every point
including the fail-closed one — the default runs. A wrong TYPE is a defect, not
an abstention, and is handled exactly like a raising hook: the default on an
ordinary point, `ExtensionPointDenied` on the gate. Only the type NAME is
audited, never the value.

**Latency (D5).** Each point carries a soft budget; an overrun is logged and
audited (`plugin.extension_hook_slow`, once per tenant/point/plugin) with the
elapsed time. It is **not** enforced — a synchronous in-process hook cannot be
interrupted without a thread or subprocess, and claiming otherwise would be
ADR-0249's manifest-as-sandbox mistake in a different costume.

Names that may never get a point are in `_NEVER_EXTENSIBLE` and are refused with
`ImmutableExtensionPoint` — a distinct error from "unknown point", so the attempt reads as
"this may never have one" rather than "you misspelled it": the audit hash chain and write,
Ed25519 / A2A attestation verification, TDE token accounting, the consent gate, the L44
house-rules gate, the L10 path gate, the L34 flow guard, the bot-disclosure card, and the
L36 erasure orchestrator.

The **eight provider registries** in `providers/` are a separate, older mechanism and are
NOT reached through the bus — those are live. See `docs/EXTENSIBLE_CORE_PLUGINS.md` §3.

### Bridge supervisors — the boot path declares the bundled seven (ADR-0238 Phase 5)

`bridges/supervisor.py` ships `BridgeSupervisorPlugin` plus seven subclasses
(`DiscordBridgePlugin` … `TeamsBridgePlugin`), each with
`plugin_id = f"{channel}-bridge"` and `plugin_type = "bridge_channel"`, landing on
`boot_layer=bundled`. Process management is delegated to
`corvin_operator/bridges/bridge_manager.py` — `channel_daemon_running()`,
`adapter_running_pid()`, `start_channel_detached()` — never reimplemented.

**Since 2026-07-27** `bootstrap._bundled_bridge_declarations()` injects the seven
declarations from `bridges/registry_entries.py` when `bridge_supervisor_plugins`
is on. Before that the flag was one of two switches and nothing in the shipped
tree wrote the other, so no supervisor loaded on any install — the generator, the
classes and the start gate were all complete and unreached.

The boot declares them rather than the operator because `bundled` means "ships
with CorvinOS, opt-out per tenant": a dotted class path in `tenant.corvin.yaml`
is the `installed` contract, and it goes stale on the first rename.

- **The operator's entry wins.** A channel already in `spec.plugins.installed` is
  skipped, so `{id: discord-bridge, config: {enabled: false}}` parks it and an
  explicit `class_path` overrides the bundled one.
- **Off is total.** Flag off ⇒ nothing injected, nothing instantiated. The
  supervisor re-checks the same flag in its own gate; that one is load-bearing,
  this one keeps a default install from constructing seven no-ops.
- **Declaring is not starting.** Whether a daemon runs is still the
  six-condition gate: flag on, not parked, credentials present
  (`channel_configured`), no duplicate already running, runtime provisioned,
  Node ≥20 present. No automatic restart, and `confident=False` means the
  supervisor does **not** start.

### The perimeter is attribution, not security (load-bearing)

**An in-process plugin is part of the process.** Everything the registry, the
extension bus and the provider registries do about "which plugin is this" is an
**attribution** layer — it makes honest plugins behave correctly and makes their
actions traceable. It is **not** a security boundary against a hostile plugin,
and it cannot be made into one.

This was established the expensive way: five adversarial rounds, each of which
broke the previous round's identity guard.

| Round | "Who is this" was derived from | Broken by |
|---|---|---|
| 3 | the object in the provider slot | a plugin that installs a helper object |
| 4 | a `plugin_id` parameter | passing someone else's id |
| 5 | `loading.current()` (a ContextVar) | `with loading.loading("victim", …)` — one line; the setter is public. Also: `threading.Thread` does not inherit ContextVars, `asyncio.create_task` copies them and outlives the unload, and `copy_context().run()` manipulates them freely |

There is no sixth answer. In CPython every property of a caller is settable by
that caller: a stack walk can be faked with a trampoline, a module allowlist
with `sys.modules` patching, and any in-process guard is an object the attacker
can reach. Do not add another derivation — it will be broken the same way, and
the effort is better spent below.

**What follows from this:**

* **Anything that must hold against a hostile plugin belongs in a subprocess.**
  That is the direction the headless-core work already takes (ADR-0241, ADR-0238
  bridge supervisors); it is the only mechanism here that is not in the
  attacker's address space.
* **The one place an in-process guard is worth writing is the boot tripwire**
  (`core/compliance/corvin_compliance_reports/tripwire.py`): it is
  non-overridable by ADR-0232/0233 and runs before any plugin code.
* **Say "attributed", not "verified".** The audit field `tenant_check` records
  `attributed` / `unattributed`, because the hash-chained GDPR Art. 30 record is
  permanent and must not claim a verification that did not happen.
* Keep the correctness guards anyway. They stop honest plugins from breaking
  each other, which is most of the value and all of the everyday failures.

### Known limit — provider slots are process-wide, not tenant-scoped

The control plane is tenant-separated: the admin API only shows and mutates
plugins belonging to the caller's tenant, `_deactivate()` refuses to unload an
instance another tenant owns, and `_activate()` refuses to claim one.

**The data plane is not.** Each of the eight provider registries holds ONE
active provider per process (module-level `_registry`). Consequences, all
current behaviour rather than bugs to be fixed casually:

- an `audit_backend` installed by tenant A receives a copy of **every** tenant's
  audit events — `audit_event()` calls one process-wide sink with whatever
  `tenant_id` the event carries;
- the same holds for `user_backend` (authenticates for all tenants),
  `recall_backend` (all tenants' turns land in the path A configured).

On a single-operator install — the default, and what `_default` means — this is
invisible, because there is one tenant. It becomes a data-protection question
the moment a second tenant exists with a different operator, and it is not
something a per-call-site patch can fix: it needs the registries to be keyed by
tenant, which changes the ADR-0033 provider contract.

#### Enforced since 2026-07-27 (ADR-0250 D1)

The line above used to end with an instruction — *"do not install a third-party
provider plugin on a multi-tenant install"* — which nothing enforced while the
admin API accepted the operation. It is now a refusal.

`corvin_plugins/tenant_scope.py` refuses a provider-type plugin that is not
`origin=builtin` when the install has more than one tenant. It runs in
`bootstrap._register_instance()`, the one point BOTH load paths pass through, and
it runs **before** `on_load()` — so the slot is never taken, not taken-and-freed.

| Case | Outcome |
|---|---|
| Single tenant (the default install) | allowed — unchanged behaviour |
| Plugin type that takes no provider slot | allowed |
| `origin=builtin` (shipped in the wheel — the in-wheel `core/plugins/buildin` root or a code-registered global; the Corvin-Marketplace checkout is `vetted`, see the 2026-09-07 section) | allowed — **no live subject today, see below** |
| `origin=vetted` on a multi-tenant install | **refused** — a signature attests who wrote it, not that it is tenant-aware |
| `origin=community` or unknown, multi-tenant | **refused** |
| Tenant set cannot be enumerated | **refused** — "could not check" is not "one tenant" |

**The `origin=builtin` exemption is a MECHANISM with ZERO live instances**
(verified 2026-09-07, round-4 adversarial review). `core/plugins/buildin/` — the
in-wheel `_BUILTIN_ROOT` anchor that `origin_for_plugin_dir()` derives `builtin`
from — is EMPTY, and `_GLOBAL_SPECS` (the code-registered global path, the only
other source of `builtin`) has no production caller. So on this checkout **no
plugin anywhere resolves to `origin=builtin`**, and this row of the table cannot
be reached. Describe it the way the boot-layer rules above are described: it is
implemented, tested and binds the first instance that exists — it is NOT a live
guarantee today, and it must not be cited as one. `origin_for_plugin_dir()`'s
`builtin` branch is likewise exercised only by tests that create a directory
under `_BUILTIN_ROOT` themselves.

The refusal is audited as `plugin.provider_slot_refused` with the tenant *count*
and never the other tenants' ids. It carries **no feature flag**: a `false` would
be an operator switch re-enabling a cross-tenant data path.

The declarative `spec.plugins.installed` path supplies no `origin`, so it is
treated as not-builtin. That is deliberate — writing a class path into a tenant
config is an explicit opt-in for *that* tenant and says nothing about the others
whose data the slot would reach.

Keying the registries by tenant (ADR-0250 D2) is still the real fix and is still
a separate change. When it lands, this refusal stops firing on its own and stays
as the backstop for the next registry added without keying.

### Additive backends — extension never replaces core (ADR-0233 D4)

`audit_backend` and `user_backend` are the first two backends for *mandatory* core
mechanisms, and they are deliberately **additive only**:

- **Audit.** Core writes every event to its own hash-chained `audit.jsonl` first
  and unconditionally. `audit.py::audit_event` then calls
  `providers.audit_backend.fanout(...)` — *after* the core write has committed —
  so a plugin sees a copy and can forward it to Postgres/S3/a SIEM. A backend
  cannot suppress, rewrite, reorder or delay a compliance record. `fanout()`
  never raises into the caller; failures are logged (exception class only) and
  the breaker stops calling a dead sink.
- **Users.** `providers.user_backend` has **no default backend**:
  `get_active()` returns `None` meaning "core auth is responsible". Its
  `authenticate()` collapses exception, timeout, non-dict and missing `user_id`
  into `None` = **deny**, and strips secret-shaped keys from the principal.
  A rejected credential counts as a *working* backend — only infrastructure
  failures may open its breaker, otherwise three wrong passwords would lock out
  every user.
  **None of this is reached (verified 2026-07-27).** `get_active()` is never
  called for `user_backend`, because CorvinOS has no credential auth path: the
  only live login is localhost-only and credential-less (the TCP peer is the
  authorisation), `console_api.py`'s `/auth/login` is dead demo code imported by
  nothing, and OIDC is unbuilt. Do not "fix" this by consulting the backend from
  local-login — it would be handed empty credentials, a correct backend rejects
  those, and deny on the only login path locks the operator out. The semantics
  above bind the first credential login that gets built. See
  `docs/implementation/PLUGIN_SYSTEM_ACTIVATION_PLAN.md` Stage 2.

### Boot tripwire (ADR-0233 D5)

`core/compliance/corvin_compliance_reports/tripwire.py::assert_all()` fails the
boot closed when a mandatory mechanism is unavailable. **One tripwire per mandatory
mechanism of ADR-0232**, seven in total:

| Layer | Tripwire | Fails when |
|---|---|---|
| L16 | `audit_writer_reachable` | `audit.writer_available()` is False (forge writer not loaded → `audit_event` would be a silent no-op), the audit module has no such predicate, or the audit dir is not writable |
| L16 | `audit_chain_intact` | existing chain does not verify (`verify_audit` answers `(False, [{"reason": "writer_unavailable"}])` with no writer — never `(True, [])`) |
| L16 | `core_audit_owns_the_trail` | audit provider grew a trail-owning API |
| L18 | `consent_gate_denies_by_default` | `is_granted` admits an unknown uid, or has no TTL cap |
| L34 | `flow_guard_present` | `DataFlowGuard` / `DataFlowDenied` missing |
| L44 | `house_rules_gate_intact` | policy integrity hash fails |
| L36 | `erasure_orchestrator_present` | subject-id validator accepts empty |

They are deliberately cheap — no model call, no network. `consent_gate_denies_by_default`
unpacks `is_granted`'s `(granted, reason)` tuple: a truthiness test on the tuple is
always true, which would fail every boot. **A fail-closed check with inverted logic
is a denial of service, not a safety net** — that mistake was made and caught here.
There is **no override** — no env var, no config key, no flag. A test or dev box
redirects `VOICE_AUDIT_PATH` instead, which leaves the tripwire fully armed.

### Hot-reload — enable/disable take effect immediately (ADR-0124 Inv. 6)

`enable()` loads and registers the plugin in the same call; `disable()` unregisters
it and clears its provider slot. Previously both only wrote a flag, so the Console
showed a plugin as on while it stayed inert until the next process boot — a silent
false display. Consequences worth knowing:

- A failed `on_load()` **rolls the enable back on disk** and raises. The registry
  never claims an active plugin that isn't running (audit: `plugin.enable_failed`).
- A record without `class_path` enables without loading — legitimate for an entry
  point already loaded at boot. The audit event carries `activated: false`.
- `bootstrap_tenant()` is idempotent: a plugin already registered in this process
  counts as loaded rather than raising `PluginAlreadyRegistered`.
- A broken `class_path` in an existing registry (package removed by an upgrade) is
  skipped at boot with an error log; other plugins still load.

### Three load paths, one precedence rule (ADR-0030 Phase 7, ADR-0240)

`bootstrap_all()` runs all three, in this order:

| Path | Source | Gate |
|---|---|---|
| global | `_GLOBAL_SPECS`, from code (`register_global_plugin`) | none — it loads the compliance boot layer. **Empty on every install**, so this pass returns `[]` |
| declarative | `spec.plugins.installed` in `tenant.corvin.yaml` | none — writing it into a version-controlled config IS the ADR-0030 opt-in |
| runtime | `<tenant>/plugins/registry.yaml` | `plugin_runtime_lifecycle` |

**The declaration wins.** A plugin in a reviewed, version-controlled config is a
stronger statement of intent than a Console click; a plugin present in both loads
once, from the declaration, and the registry pass logs it as already-registered.

**Builtin discovery keeps only the OUTERMOST `plugin.yaml`.** `_builtin_plugin_dirs`
walks a root recursively; a manifest inside another plugin's directory is that
plugin's data (the `project_templates` scaffold under `src/fragments/` is full of
`{{project.id}}` placeholders and raised a YAML `ConstructorError` on every boot until
2026-12-07). Guard: `core/plugins/tests/test_builtin_dirs_skip_nested_manifests.py`.

`auto_discover_entry_points: true` additionally loads every installed
`corvin.plugins` entry point. It stays default-false — on a machine with
third-party packages around, flipping it means loading code nobody listed.

Until the declarative path landed, `loader.discover_and_load()` had no caller at all: the
config format was documented in ADR-0030, the loader implemented it, and an operator who
wrote the documented YAML got no plugins and no error. It **does** have a caller now —
`bootstrap_declared()`. The module map above used to still say "no caller", contradicting
this paragraph; that has been corrected.

### Self-healing (ADR-0231 Stage 3) — ships dark

`healing.HealingOrchestrator`, behind `plugin_self_healing` (default **off**).
ADR-0231 gates Stage 3 on Stage 2 being stable for a release; a default-off flag is
how that gate is honoured — the mechanism is present and testable, the operator
turns it on when they have the evidence.

Three **reversible** actions, chosen per plugin:

| Policy | Action | Default for |
|---|---|---|
| `circuit_break_only` | refuse calls for the cooldown | `audit_backend`, `user_backend`, `compute_engine`, `recall_backend`, `bridge_channel`, `data_connector` — anything that could lose state or evidence |
| `soft_restart` | `registry.restart()`: `on_unload()` → `on_load()`, same context, same boot layer (the public `unregister()`+`register()` pair is what the ADR-0233 D5 same-epoch guard demotes to `installed`) | `stt_provider`, `summary_provider`, `notification_backend` |
| `disable_and_degrade` | unregister + detach the provider slot | `worker_engine` — the platform runs fine without it |
| `none` | opt out entirely | — |

An **unknown** plugin type defaults to containment, not to the most permissive
option. Bounds that make it safe to leave on once enabled:

- at most `max_heals_per_hour` actions per plugin (default 3);
- a failure within 60 s of a restart escalates instead of restarting again —
  a restart that did not help means the fault is systematic, and healing a logic
  error only hides it;
- the health collector drives it (one poller in the system, not two);
- every action is audited as `plugin.healing_action`; NOOPs are kept in the
  in-memory history so "why did nothing happen" is answerable.

**Never**: hard kill, force delete, data mutation — and it never rewrites
`registry.yaml`. An autonomous action must not edit the operator's configuration;
re-enabling is a human act. A test greps the module for `os.kill`, `SIGKILL`,
`rmtree`, `TenantRegistry` and friends so this cannot regress.

Stage 4 (LDD-tuned healing policies) is **not** built: it needs MTTR data from
production that does not exist yet, and inventing it would be the "fabricated
benchmark" failure this repo has already had once.

### Flow declarations — locality + egress (ADR-0124 Inv. 3)

Every record declares where it runs and what it talks to, using **L34's exact
vocabulary** (`data_classification.Locality` / `NetworkEgress`) rather than a second
one:

| Field | Values | Default |
|---|---|---|
| `locality` | `local` · `eu_cloud` · `us_cloud` · `unknown` | `unknown` |
| `network_egress` | `none` · `local` · `external` | `external` |
| `egress_hosts` | declared hosts (L35) | `[]` |

The defaults are the **least trusted** combination: a plugin that declares nothing
is treated as unclassified with internet access, never as safe. Two refusals at
`enable()`:

- **community + external egress + no declared hosts** → `EgressNotDeclared`.
  "Talks to the internet, hosts unknown" is the shape an exfiltration path takes.
  A vetted/builtin plugin may leave the list empty — the maintainer reviewed it,
  and that asymmetry is what `origin` is for.
- **`pii_risk: high` + `locality: unknown`** → refused. Personal data with no
  answer to "in which jurisdiction".

A cloud locality combined with `network_egress: none` is rejected at construction —
ADR-0124 lists that contradiction as a MUST NOT.

### Per-tenant registry

```
<corvin_home>/tenants/<tid>/plugins/
├── registry.yaml            # PluginRecord.to_dict(), atomic write, mode 0600
└── instances/<plugin_id>/   # per-plugin state, removed on uninstall
```

Tenant resolution always goes `current_tenant()` → `validate_tenant_id()` →
`tenant_home()`; console routes pass `rec.tenant_id` from the authenticated
`SessionRecord`, never an env var. A registry that does not parse raises
`RegistryCorrupt` — it is never treated as "no plugins" and overwritten.

Audit events: `plugin.installed`, `plugin.enabled`, `plugin.enable_denied`,
`plugin.config_changed`, `plugin.disabled`, `plugin.disable_denied`,
`plugin.uninstalled` — all real, hash-chained, and `config_changed` records
**key names only** (setting values can contain a webhook URL or an account id).

### A plugin's own IDE window (`ide_surface`, ADR-2365) and sharing it (`corvin.surface` v1, ADR-2366)

The fourth surface a plugin declares, next to `console_panel`, `learning_loops` and `bridge_channel`
(CONCEPT-0152). `PluginRecord.ide_surface` holds the declaration normalised by
`corvin_plugins/ide_surface.py::validate` (protocol 1: `title`, `places` `slot|tab|chat_tool`, `content`
`spec` (closed vocabulary: heading, markdown, text, list, table, field, button, image, status, tool) or `tool`
(a host tool by name, today `sketch`), `actions` `chat_prompt|none` with input schemas, `ide_actions` bounded by
`origin` (community: read/layout only), `context`, `learning_loop` = one of the plugin's own loops). `frame` is
refused in protocol 1. `PluginLifecycle.install` validates it (`_checked_ide_surface`): an invalid one is
dropped and audited `plugin.ide_surface.rejected` with a reason code - the install goes on.
`_sync_ide_surface` records `plugin.ide_surface.{enabled,disabled,unregistered}`. There is no separate surface
registry: `GET /v1/console/ide/surfaces` derives the list from the tenant registry (enabled records with a window).

`POST /v1/console/ide/surfaces/{plugin_id}/invoke` runs one declared action: input checked against its schema,
`console.action_performed(action="ide.surface.invoke")` written with `strict=True` **before** anything else (no
record, no action), then a `skill_executed` learning event for the window's loop (`EventStore.write_event`,
chain first; skill `surface.<plugin_id>` or the loop's `owner_skill`; ids only), then the result - for
`chat_prompt` the filled prompt (values cannot leave their slot; a drawing is summarised, never stored), which
the IDE puts in the chat composer for the person to send. The run is rated through the existing
`POST /v1/console/skills/{skill}/rating` (ADR-0534 gate, `task_id` = `run_id`).

Sharing: `corvin_plugins/surface_pack.py` checks a `*.corvin-surface.json` file (`format: corvin.surface`,
`version: 1`, `surface`, `requires`, `provenance`, `integrity.sha256` over the canonical JSON without that block;
256 KB; data only - `frame` and change/danger IDE actions refused; bundled `skills` are refused by this importer
for now). `POST /v1/console/ide/surfaces/import` `{file, mode: preview}` shows what the window shows, does and asks
for with its hash; `{mode: confirm, sha256}` installs exactly that hash as plugin type `surface` (`community`,
`installed`, local, no egress, no code) and enables it - the confirmation is the consent. A newer file with the
same id replaces the previous `surface` plugin. `GET /v1/console/ide/surfaces/{plugin_id}/export` returns the
canonical file (no settings, grades or tenant data). Audit: `plugin.ide_surface.{imported,import_refused,exported}`,
never content. Test: `core/console/tests/test_ide_surface_sketch_e2e.py` (the sketch window: import on install A,
export to disk, import on install B, invoke, audit before the learning run, rating counted; refusals).

From the Marketplace (T-0662): a directory whose `plugin.yaml` says `plugin_type: surface` and names its file in
`surface_file` (a manifest-only key) installs through the normal Marketplace install - no `src/`, no class_path.
`marketplace_resolve.record_from_manifest` runs the same `surface_pack.check` as a file import (a refused file
refuses the install: "invalid manifest") and takes the window and its learning loop from the file; the installer
records `plugin.ide_surface.imported` with `source: marketplace`. Any other plugin may declare `ide_surface`
directly in its `plugin.yaml`. Example: Corvin-Marketplace `plugins/buildin/integration/sketch_window/`. Test:
`core/console/tests/test_surface_marketplace_install_e2e.py`.

**Element control by the agent (ADR-2367, T-0664..T-0666).** Through the existing IDE control channel (`corvin-ide`
tool -> `POST /v1/console/ide/act` -> `ide_bridge` -> the IDE), four actions reach the DECLARED elements of an open
spec/tool window: `surface.read` (read), `surface.fill` (change), `surface.press` (danger), `surface.tool` (get read,
else change). The IDE asks the person before every change (ide_chat `ideactions.js`: modal question with the full
value, community windows every time, a press every time) and refuses frame windows, excluded elements/windows and a
stale `rev` before any question; the console relays only actions the IDE advertised. Declaration keys (validated in
`ide_surface.py`): `agent: false` on a field/button/tool element, `sensitive: true` on a field (never read back),
`agent_control: false` on the window (listed to the host; the import preview says it). Audit: `ide.action` with
`trigger` = `<plugin>/<element>` (ids only, a non-id recorded as `?`) and the outcome - never a value, drawing or
prompt; a press also records `ide.surface.invoke` before it runs. Test: `core/console/tests/test_ide_element_control_e2e.py`;
the whole chain with a real turn and VS Code's real dialog: Corvin-Marketplace ide_chat `vscode/test/ui-element-control.mjs`.

**Autonomous IDE control (ADR-2369 + Amendment 1, T-0672..T-0675).** The IDE setting `corvinos.ide.autonomy`
(`off` | `fill` | `press`) only chooses a level; the PERSON arms it in VS Code for one chat and at most 8 hours, never
persisted. Armed, `fill` lifts the question for `surface.fill` (not a sensitive field) and `surface.tool` changes in
any declared window; `press` also for `surface.press` in builtin/vetted windows when the action is `chat_prompt` or its
author declared `safe: true` (new optional action key, validated in `ide_surface.py`, listed to the host, shown in the
import preview). File edits, `terminal.run`, `command.run` stay asked on every level. Absolute on every level, also
unarmed, refused without a question: the chat itself (input, send, rating), a send command of any chat assistant
(`corvinos.*`, `workbench.action.chat.*`, `inlineChat.*`), a button whose action id or label names a rating, consent,
licence, install, import or disclosure, frame windows. Console side: `ide_bridge.mint` records the window the turn was
written from (`touch` runs on the person's message first) and every relayed request carries `origin: this_window|other`
- the IDE lifts a question only for `this_window`. The IDE answers `mode` (`asked`/`autonomous`/`refused`/`direct`) and
for a refusal `bound`; both are closed vocabularies (`ide_bridge.MODES`/`BOUNDS`, anything else dropped) and land on the
`ide.action` record (`mode: autonomous` = not individually confirmed); a refusal also records `ide.autonomy.refused`.
`{type: "ide_autonomy", event: armed|disarmed, level, minutes|reason}` on the chat socket, only from a registered IDE
socket of that chat, records `ide.autonomy.armed` / `ide.autonomy.disarmed`. Test:
`core/console/tests/test_ide_autonomy_audit_e2e.py`; VS Code side: ide_chat `tests/ide-autonomy.test.mjs`,
`vscode/test/autonomy-suite.js`.

**Console panels as VS Code windows - the standard for every panel (ADR-2368, T-0667..T-0671).** Every console panel - core
pages and plugin panels alike - is also a VS Code window of the ide_chat extension, with no extra code: a plugin that declares
a `console_panel` gets its VS Code window automatically. The pieces:
- **Catalog from the build** (`web-next/vite-panel-catalog.mjs`, a vite plugin): reads `NAV_GROUPS` in `layout.tsx` with the
  TypeScript AST and emits `dist/panel-catalog.json` (id, route, title, group, icon, gates, `sensitive`, `ide`). There is no
  second list; a NAV_GROUPS it cannot read fails the build.
- **Served per session** (`routes/capabilities.py`): `GET /v1/console/capabilities/manifest` carries `panels_catalog`. That is
  the served build's catalog, gated like the sidebar (flag, capability, tier), without the chat, plus the gated plugin panels.
  A build without a catalog gives `[]` plus a `reason`.
- **Sensitive panels** are deny-by-default in the IDE: those with `sensitive: true` in NAV_GROUPS or `console_panel`, and those
  in `SENSITIVE_PANEL_IDS` (api-keys, tenant-backup, compliance, people, orgs, license, consent, secrets, vault). The IDE offers
  them only after the person allows each one (`corvinos.consolePanels.allow`).
- **Author opt-out:** `console_panel.ide: false` keeps a panel out of the IDE. `ide` and `sensitive` are stored by
  `plugin_panel_registry.PanelEntry` and passed through `_sync_console_panel` -> `ensure_panel`.
- **Embed form:** `/console/app/<route>?embed=1` renders the page without the sidebar and header (`layout.tsx::isEmbedded`,
  kept for the tab in sessionStorage). Same route, same session, same gates.
- **Plugin-Builder:** it generates no `console_panel`, so a built plugin follows the standard by default (`ide` absent = true).
- **Framed loopback servers** (T-0669): a catalog entry carries `frame_origins` (`capabilities.frame_origins_of`). These come from
  three sources: the panel's declared `console_panel.frame_origins`, the origin of an iframe panel's `src`, and
  `COMPONENT_FRAME_ORIGINS` for a page bundled in core (TradingAgentPage -> `http://127.0.0.1:8780`, pinned to the page's constant
  by test). Only `http://127.0.0.1|localhost:<port>` survives. The IDE's pass-through gives every console page it serves a CSP
  `frame-src 'self' <catalogued origins>`, so a console page in VS Code can frame only those.
- **Declared elements** (ADR-2370, T-0676): a page element is controllable by Corvin only if its source marks it with literal
  attributes: `data-ide-el="<panel>.<element>"`, `data-ide-kind="field|button"`, `data-ide-label="..."`, and optionally a bare
  `data-ide-safe` on a button that has no effect beyond the page (it opens a dialog, cancels).
  - The catalog build reads them from every `.tsx` (`readElements`) into `elements` per panel. A non-literal value, an unknown kind,
    an unknown panel or a duplicate id fails the build.
  - `panels_catalog` re-validates the list and gives a sensitive panel none, ever.
  - Marked today: Workflows (new, title, id, cancel, create) and Models (the catalog search).
  - The IDE side (asked like ADR-2367, autonomy as ADR-2369) is ide_chat 0.6.50.
- **Test:** `core/console/tests/test_panel_catalog_e2e.py` (the real generator on the real `layout.tsx` and pages, through the route).

### App-bound channels (`bridge_channel`, ADR-2333)

A plugin may own one messaging chat: its messages go to the plugin's handler and
nothing else (no OS turn, no delegation, no background task). The registry of such
chats is `core/channel_bindings` (runtime data, `<corvin_home>/tenants/<tid>/global/channel_bindings.json`,
mode 0600); the plugin lifecycle keeps it in step with the plugin record.

**Manifest key** (`plugin.yaml`):

```yaml
bridge_channel:
  channel: discord                     # a bridge channel name
  describe: {argv: [python, describe.py]}   # prints {"chat_id": "...", "notices"?: {...}}
  handler:
    argv: [python, handler.py]         # text on stdin, {"text": ...} on stdout
    env_allow: [SOME_SETTING]          # the whole environment the handler gets (no credentials)
    pythonpath: [src]                  # optional, relative to the plugin directory
```

`argv[0]` may be `python`/`python3` (the bridge's interpreter); every path-like
element must stay inside the plugin directory.

**Projection at install/update time.** `marketplace_resolve.record_from_manifest`
(every marketplace install, update and default-plugin install goes through it)
runs `channel_bindings.validate_declaration(decl, plugin_dir)` and stores the
normalised dict (with the resolved plugin `root`) on `PluginRecord.bridge_channel`.
An invalid declaration — e.g. an `argv` leaving the plugin directory — is logged
and dropped: it costs the plugin its channel, never the install.

**Persistence rule.** `bridge_channel` is written into `registry.yaml` ONLY when
set (like `learning_loops`): `PluginRecord.from_dict` rejects unknown keys, so a
record that declares no channel must stay readable by an older reader.

**Lifecycle mapping** (`state.sync_bridge_channel`, called by the public
`PluginLifecycle.enable` / `upgrade` / `disable` / `uninstall` AFTER the
registry write committed — never inside the 2 s registry lock, because
`describe` is a subprocess):

| Transition | Registry action |
|---|---|
| enable, update (of an enabled plugin) | `describe` → `claim(claimed_by="plugin_manifest")`; a fresh chat (no chat profile, no session ledger) is `active`, any other `pending`; a binding suspended by `plugin_disabled`/`orphaned` is `resume`d (back to its previous status — re-enabling never confirms a `pending` one); this plugin's bindings for any other chat are released (`superseded`); an update that drops the key releases (`declaration_removed`) |
| disable | `mark_was` → `suspend(reason="plugin_disabled")` |
| uninstall | `release(reason="plugin_uninstalled")` |

Best effort, like the console-panel sync: a `BindingError` (a second plugin
claiming an owned chat is refused and audited `channel_binding.refused`) or any
other exception is logged by type name and never blocks the plugin transition.
Audit goes through the registry's own audit-first writer (`audit=None`), not
`state._audit`, which swallows write failures.

**Boot reconcile.** `bootstrap._bootstrap_state_registry` (the `bootstrap_tenant`
path) calls `state.reconcile_bridge_channels`: every ENABLED record with a
declaration gets the enable sync (claim is idempotent per owner, so restarts
never duplicate a binding; a lost binding file is rebuilt), and every binding
whose plugin has no enabled declaring record is suspended (`reason="orphaned"`).
With `plugin_runtime_lifecycle` off, `bootstrap_tenant` returns early and no
reconcile runs.

Tests: `core/plugins/tests/test_bridge_channel_lifecycle.py` (real
`PluginLifecycle`, real registry, real `bootstrap_tenant`).

### Stage 2 — health collection + metrics (ADR-0231)

`health.HealthCollector` polls `health_check_all()` on an interval and keeps the
latest snapshot. `bootstrap.start_health_monitoring()` — called by
`boot_platform()` after the post-boot tripwire, so BOTH shipped hosts get it (until
2026-09-03 only the gateway lifespan wired it and the standalone console never
polled) — starts it **only** when the `os.plugin_health_monitoring` Skill answers
enabled; the healer hangs off it, gated lazily on `plugin_self_healing`. Hosts
`await stop_health_monitoring()` before unloading plugins so a poll cannot land on
a plugin midway through `on_unload()` (`shutdown()` does a synchronous best-effort
stop if they forgot). With the Skill off no timer is created at all — the health
route still answers from breaker state, which costs nothing. A synchronous caller
(no running loop) gets `None`, not a crash.

- **Alerting writes an audit event, not a notification.** `plugin.health_alert`
  after N consecutive failures (default 3), once per streak, plus
  `plugin.health_recovered` when it clears. Routing to email/Slack would be a
  second delivery path next to the ADR-0033 notification provider; that provider
  can fan the event out if the operator installed one.
- **`GET /plugins/metrics`** serves Prometheus 0.0.4 text: `corvin_plugin_health_ok`,
  `..._consecutive_failures`, `..._check_duration_ms`, `corvin_plugin_breaker_open`,
  `..._failures_total`, `..._refused_total`. Same conventions as
  `gateway/audit_metrics.py`: no SDK dependency, label allowlist, no PII, read-only.
  Breaker numbers are real even with polling off. `plugin_id` is a label (operator-
  supplied and charset-validated, so no PII) but capped at 64 distinct values —
  past that it collapses to `other`, because unbounded cardinality is its own outage.

### Structured logging (ADR-0231 Stage 1)

`core/observability/corvin_logging/` — `CorvinLogger` emits one JSON record per
event with the ADR-0231 schema (timestamp, level, component, plugin_id, tenant_id,
correlation_id, operation, duration_ms, error_code, recovered, message, context).
The plugin registry logs `on_load` / `on_unload` / failed `health_check` through it.

Three deliberate deviations from `docs/design/STRUCTURED_LOGGING_SYSTEM.md`:

| Sketch | Here | Why |
|---|---|---|
| `core/logging/` | `core/observability/corvin_logging/` | a package named `logging` shadows the stdlib once its parent is on `sys.path` — the failure that once killed `corvin-webui.service` via an `operator` package |
| `threading.local()` | `contextvars.ContextVar` | the gateway/console/adapter are asyncio: many tasks share one thread, so a thread-local correlation id leaks between concurrent requests |
| scrubber raises `ValueError` | scrubber **redacts** and marks `pii_redacted: true` | a logger that raises fails the work it was describing; the personal data still never reaches the log |

`error_code` carries the exception CLASS, never `str(exc)`. The scrubber is a
backstop for a mistake, not a licence to log payloads — the rule stays "log
metadata, not content".

### Console surface

Routes in `core/console/corvin_console/routes/plugins.py`, page at `/app/plugins`
with `JsonSchemaForm` generating the settings form from the plugin's schema.
Three flags, all default-off:

| Flag | Effect when off |
|---|---|
| `plugin_console_surface` | every `/plugins` route 404s; the page says the feature is off |
| `plugin_runtime_lifecycle` | registry is read-only at runtime; mutations 403 |
| `plugin_health_monitoring` | no polling, no metrics; breaker state still readable |

The surface gate is a **FastAPI dependency**, not an in-body check: FastAPI
validates the request body only after dependencies resolve, so an in-function
check would answer 422 on a malformed POST while the flag is off — telling the
caller the route exists.

### Boot wiring — where it is actually called

**CorvinOS ships TWO FastAPI hosts, and both run the same sequence.** Getting this
wrong is the defect described at the end of this section, so name them explicitly:

| Host | Started by |
|---|---|
| `corvin_console.standalone:create_app` | `corvinos-serve` / `corvin-serve` / `corvin serve` — and `install.sh`'s final step |
| `corvin_gateway.app:app` | `corvin-service` (ADR-0184 Stufe 2) and the installer's console step |

The sequence itself lives once, in `bootstrap.boot_platform()`, and each host's
`_lifespan` calls it:

1. `bootstrap.assert_compliance()` — **not** wrapped in `except: pass`, unlike the
   best-effort startup steps around it. A failed tripwire aborts the boot.
   If the compliance package itself is unimportable it extends `sys.path` (like
   `audit.py`) and, failing that, runs the same core assertion inline — "the
   checker is missing" must never read as "the check passed".
2. `bootstrap.bootstrap_all(...)` — three paths, in order: the declarative
   `spec.plugins.installed` path, `bootstrap_builtin()` (in-wheel `buildin/` +
   Corvin-Marketplace `buildin/`, unconditional — see below), and the runtime
   registry (`bootstrap_tenant()`), gated on `plugin_runtime_lifecycle` (default
   `False`, ADR-0233 D6 "ship dark" — a fresh install's runtime-registry path
   stays a no-op until an operator flips that flag in Settings → Features; this is
   unaffected by ADR-2228). Instantiates each `class_path` and registers with a
   context built by `build_context()` — which populates EVERY provider handle. A
   single bad plugin is logged and skipped; it never blocks the boot. The one
   exception is `GlobalComplianceLoadFailed`, which is re-raised.

   **`bootstrap_builtin()`'s marketplace branch is self-sufficient (ADR-2228,
   2026-10-06).** Until then it only scanned a LOCAL path for the
   Corvin-Marketplace `buildin/` tree (operator-set `CORVIN_MARKETPLACE_ROOT`, a
   sibling git checkout, or a previously-synced GitHub cache) — so a genuinely
   fresh install with none of those loaded **zero** marketplace plugins, forever,
   logged only at `log.debug`; the one E2E that boots the real sequence
   (`test_boot_marketplace_e2e_subprocess.py`) `pytest.skip()`s exactly that case.
   `bootstrap_builtin()` now calls `ensure_marketplace_source()` (the
   GitHub-tarball best-effort fallback, previously reached only on-demand from
   the Console's per-plugin resolve route) before resolving the marketplace root,
   so a fresh install auto-downloads and loads every `buildin/`-tier marketplace
   plugin with zero manual configuration. A sync that still leaves no usable
   local source (e.g. offline) degrades to zero marketplace plugins for that
   boot — unchanged — but now emits `plugin.marketplace_sync_failed` (WARNING)
   instead of only a log line. The `contributor/`-tier (community) consent gate
   and the `plugin_runtime_lifecycle` ship-dark flag are both untouched by this —
   see `test_marketplace_fresh_install_e2e.py`.
3. `tripwire.assert_post_boot()` — asks whether anything claimed the compliance
   boot layer that `bootstrap_global()` did not grant. Can only be asked after the
   plugins are loaded, which is why it is not folded into step 1.
4. `bootstrap.shutdown(loaded)` on lifespan exit, so provider slots are detached
   before in-flight requests finish.

**This has now been the same defect three times, each one level further out.**
First the tripwire and the context builder existed and nothing invoked them.
Then four extension points had no call site (ADR-0251). Then, found on
2026-07-27 by booting an actual wheel install: the sequence was inlined in the
GATEWAY only, and `corvin_console.standalone` — the host `install.sh` launches —
had copied the license-load block above it and stopped short. A console with a
deliberately corrupted audit hash chain booted and answered requests; the same
tripwire, called by hand inside that same process, refused correctly. Every unit
test stayed green, and so did the guard tests, because they read
`corvin_gateway/app.py` — one of the two hosts.

`core/plugins/tests/test_boot_platform_call_site.py` pins the fixed shape: every
host in that table must import AND call `boot_platform`, the sequence must carry
no override switch, and the three steps must stay in that order. Adding a third
host means adding a row there — that is the point of the test.

### Plugin-Builder — assisted authoring (ADR-0253)

`core/plugins/plugin_builder/` is a build-time-only companion to `corvin_plugins`
— an interview-driven tool that helps an author design a plugin BEFORE they
write code, entered via the `/plugin-builder` console command (behind the
`plugin_builder_enabled` feature flag, default off). It restates ADR-0244's
"emits artifacts, never loads them" constraint for a second tool: a plugin it
scaffolds depends only on `corvin_plugins`, never on `plugin_builder`, and
deleting the package leaves every previously generated plugin working.

Four phases (`interview.py`, a transport-agnostic state machine — the same
`InterviewSession.ask()`/`.answer()` pair drives it from a pytest, a CLI loop,
or the console command):

1. **Problem Understanding** — five free-text questions.
2. **Auto-Classification** (`classifier.py`) — keyword-scored, not ML, into six
   kinds: `mcp_server` (Tier C) | `skill` (Tier A) | `hook` (Tier B) | `provider`
   (Tier B, resolves to a REAL `KNOWN_PLUGIN_TYPES` entry — never an invented
   one) | `integration` | `custom`. Every classification carries a rationale
   string and `risk_flags` — including surfacing, at classification time, that a
   guessed `plugin_type` is one of the six unconsumed ones (ADR-0245) or has no
   shipped template.
3. **Dependencies & Constraints** — six more questions.
4. **Review & Confirmation** — the one phase that waits for `confirm` /
   `restart` / `cancel` rather than free text, because writing to disk is the
   only side-effecting step.

`generators/` produces four Markdown documents (Idea, Architecture, ADR, Build
Plan) plus a code scaffold (`generators/scaffold.py`), which picks one of two
strategies:

* **A `PluginKind.PROVIDER` whose type ships an official template** — reuses
  `ops.launcher.corvin.plugin_cmd.cmd_new` in-process (the SAME AST-based
  rewriting path `corvin plugin new` uses), so this tool never carries a second
  copy of that logic.
* **Everything else** (MCP-Server, Skill, Hook, a Provider type with no
  official template yet — today `data_connector`/`stt_provider` — Integration,
  Custom) — fills in one of `plugin_builder/templates/` via plain placeholder
  substitution. These are Builder-owned scaffolds, not ADR-0246 official
  templates: no conformance-test coverage from `test_template_conformance.py`,
  and no claim that a capability protocol is fully specified for a type that
  doesn't have one yet (`data_connector`/`stt_provider`).

`/plugin-builder` is the one STATEFUL command in
`corvin_console/slash_commands.py` — a multi-turn interview needs session
state, held in `plugin_builder.session_store` (in-memory, TTL-evicted, keyed by
`(tenant_id, session_key)`). Every other command in that dispatcher is a pure
function of its arguments; this is the deliberate, documented exception.
`_plugin_builder_continue` checks the (cheap, in-memory) session store BEFORE
the feature flag — `feature_flags.is_enabled()` reads `features.json` from
disk uncached on every call, and the common case on every plain-text turn,
flag on or off, is "no interview is active"; checking the session first means
that common case costs one dict lookup, not a disk read, on every chat turn
in the console.

**Reach: Console AND messenger bridges (2026-07-27).** The interview state
machine, artifact writing and reply text live in `plugin_builder.turn` — a
transport-agnostic module both callers drive, keyed by `(tenant_id,
session_key)`. The console's `session_key` is its chat-CONVERSATION `sid`
(the WebSocket path parameter in `routes/chat.py`'s `/chat/sessions/{sid}/
stream`) — NOT `fingerprint` (the login-cookie hash `handle()` also carries,
used only for display/audit, e.g. `/whoami`). Keying on `fingerprint` was the
original (2026-07) shape and is a genuine bug: `fingerprint` is shared by
EVERY chat conversation the same browser login has open, so an interview
started in one tab would capture plain-text turns typed in any other tab/
saved chat under that login. Fixed 2026-08-01; regression test:
`test_interview_does_not_leak_across_chat_tabs_with_same_login`. The bridge's
`session_key` is `f"{channel}:{chat_key}"` — NOT bare `chat_key` (`chat_id or
sender`). Bare `chat_key` is just one messenger's id space, and two different
channels can produce the identical string (a Discord numeric id and a
Telegram numeric id colliding, a WhatsApp fallback-to-sender matching some
other channel's sender) — an adversarial review (2026-07-27) reproduced
exactly this as a cross-channel session hijack (one user's plain message
silently consumed as the answer to a DIFFERENT user's in-progress interview
on another channel) before the `channel:` prefix was added. Same discipline
this file already applies to session directories via `_session_dir(channel,
chat_key, ...)` — never namespace a bridge identity by `chat_key` alone.
Regression test: `test_same_chat_id_on_two_channels_does_not_collide`.

`slash_commands.py`'s `_plugin_builder_continue`/`_plugin_builder_command`
are thin wrappers around `plugin_builder.turn`;
`corvin_operator/bridges/shared/adapter.py`'s `_plugin_builder_bridge_reply` (defined
just above `process_one`) is the bridge-side twin, called from the plain-text
`else` branch of `process_one` right after `prompt` is finalized — guarded to
skip audio/image/document/video turns (a transcription/caption is an
engineered prompt, not the user's literal words) AND to skip any OTHER
`/`-leading text (mirroring the console's `handle()`, which only ever routes
non-slash text into `_plugin_builder_continue` — a stray/unrecognized slash
command must fall through to the engine, never get silently recorded as an
interview answer; regression test:
`test_unrelated_slash_command_mid_interview_is_not_read_as_an_answer`). Same
ordering discipline as the console: check the (cheap, in-memory) session
store before the (disk, uncached) feature flag. The literal `/plugin-builder`
command itself always gets an answer — even flag-off, it returns the "Plugin
Builder is off" pointer rather than falling through to the engine, matching
`slash_commands.py`'s "never leak a command to the model" rule; only OTHER
plain text (not the command, no active session) reaches the engine unchanged.
Both `turn.drive`/`turn.command` calls on the bridge path are wrapped in a
broad `except Exception` that resets the session and returns a safe fallback
message — a bridge message-queue turn has no natural HTTP-response error
boundary the way a console request does, so an uncaught exception here would
otherwise silently quarantine the message with no reply at all (the exact
"silent drop" failure class this repo's own incident history flags).

One process-wide caveat inherited from the bridge architecture generally (see
"Worker Engine Selection" in CLAUDE.md): `tenant_id` for a bridge turn is
`CORVIN_TENANT_ID` or `_default` for the WHOLE adapter process — there is no
per-Discord-guild/per-Slack-workspace tenant mapping, so a scaffold from any
channel on one adapter process lands under that one tenant's `plugin-builder/`
dir and index.

`InterviewSession.answer()` holds a per-instance lock for its whole body — two
overlapping calls on the SAME session (a client retry, a double-submit) are
serialized rather than racing on `_answer_index`/`_answers`. Adversarial review
(2026-07-27) found this corrupting answers under concurrency before the lock
was added; see `test_concurrent_answers_do_not_interleave_state`.

A written scaffold's free-text `plugin_name` is sanitized (`_display_name()` in
`generators/scaffold.py` — strips `"`, `\`, newlines) before it is spliced into
a template's `display_name = "..."` string literal or docstring header. Plain
placeholder substitution has no contextual escaping, so an un-sanitized name
containing a quote could break out of the literal and inject Python that runs
the moment the scaffold is imported (which the tool's OWN generated Build-Plan
doc tells the author to do next, via `corvin plugin check`). Also found by the
2026-07-27 adversarial review; see
`test_scaffold_display_name_cannot_break_out_of_python_string_literal`.

**Scaffold visibility (ADR-0253, 2026-07-27):** every successful
`write_artifacts()` call from the console command is also recorded — best
effort, never raised back into the interview turn — by
`plugin_builder.index_store` into a tenant-scoped `plugin_builder_index.json`
(same read-fail-open / atomic-write-then-rename shape as `feature_flags.py`'s
`features.json` overlay, bounded at `index_store.MAX_ENTRIES`). The Console's
Plugins page (`GET /plugins/scaffolded`, gated by `plugin_builder_enabled`
independently of `plugin_console_surface`) reads it back and renders a
"Scaffolded by Plugin-Builder" section — read-only, no enable/disable/settings,
because a scaffold was never registered (ADR-0244 still holds: recording it in
the index is bookkeeping, not loading).

### Plugin-Builder V2 — idea-first interview, checkpoint, generated tests, `--ideas` (ADR-0262/0263, 2026-07-30)

Four independent, default-off flags layered on top of `plugin_builder_enabled`,
each degrading to the exact ADR-0253 shape above when off:

* **`plugin_builder_idea_first_interview`** — swaps the fixed 5+6-question
  form for one open question (`idea_text`) plus a short-name question
  (`interview.py`'s new `IDEA` phase). `classifier.extract_dependency_hints()`
  tries to resolve the four safety-relevant Dependencies fields (external
  libs, auth, network egress, egress hosts — the exact ADR-0247 Validation
  Gate inputs) from that free text via deterministic keyword/regex matching,
  same "keyword-scored, not ML" discipline as `classify()`. Only the fields
  it can't resolve get asked, in a new `CONFIRM_GAPS` phase — zero unresolved
  fields skips that phase entirely. Session language (`de`/`en`) is detected
  once from the first `IDEA`-phase answer and pinned for the rest of the
  session (`language.py::LanguagePin`) — every later idea-first prompt is
  translated, the legacy question bank is not (no such promise for it).
* **`plugin_builder_checkpoint_review`** — inserts a new `CHECKPOINT` phase
  between Review's `confirm` and scaffold-writing: the four docs are written
  first (`generators.write_idea_docs`), a text+voice summary is built
  (`checkpoint.py::build_checkpoint` — risk flags and low-confidence
  classification carry VERBATIM, never paraphrased, reusing the lesson from
  the `voice-summary-drops-critical-warnings` incident), and a SECOND
  `confirm` is required before `generators.write_scaffold_after_checkpoint`
  runs. **Known cut:** that split-path scaffold write always uses the
  Builder-owned generic template, never the `corvin plugin new` reuse
  `write_artifacts()` (checkpoint off) still gets — the reuse path assumes
  it owns creating its `dest` directory, which the checkpoint's doc-write
  step already did. **Known cut:** `build_checkpoint()`'s `voice_text` is
  real and unit-tested, but no live turn reaches it — neither
  `slash_commands.py` nor `adapter.py`'s `_plugin_builder_bridge_reply`
  (which writes straight to the bridge outbox) currently extracts a
  `<voice>` tag (`voice_tag.py`) from a Plugin-Builder reply at all; wiring
  that in is unstarted, named rather than silently claimed.
* **`plugin_builder_generate_e2e_tests`** — `generators/e2e_tests.py` writes
  edge-case tests (module imports, class instantiates, `health_check()`,
  `on_unload()`) plus, for a `PluginKind.PROVIDER` type the Extension-Surface
  Map marks `consumed` (looked up LIVE via `surface_map.surface_for()` at
  generation time, never a hardcoded list), a real wiring test —
  `set_active()`/`get_active()` against the REAL `corvin_plugins/providers/`
  registry module, proving the plugin's own registration call-site works
  (not that the real consumer invokes it — that still needs a live boot).
  For an unconsumed type: an honest `pytest.mark.skip(reason=...)` citing the
  live `dead_reason`, never a fabricated pass. The scaffold's class name is
  found via `ast.parse()` on the written file, never assumed.
* **`plugin_builder_ideas_mode`** (ADR-0263) — `/plugin-builder --ideas`
  (`ideation.py`), a separate, smaller session store (own TTL/bound, mirrors
  `session_store.py`'s shape) driving a bounded round loop: a plain-language
  acknowledgment gate, then up to `ideation.ROUND_CAP` rounds offering
  proposals grounded ONLY in live signals (`surface_map.unconsumed_types()`,
  Marketplace category sparsity when a `Corvin-Marketplace` checkout is
  present as a sibling repo) — no code path can produce an ungrounded
  suggestion. Convergence (a numeric pick, or any other free text, read as
  the user's own contribution) hands the idea text into a REAL, normal
  idea-first `InterviewSession` via `session_store.start()`, pre-answering
  its `idea_text` question — `--ideas` is a front door onto the same
  pipeline above, never a parallel copy. Starting `--ideas` replaces any
  in-progress plain interview for the same caller (and says so), same
  "replacing any prior one" contract `session_store.start()` already has for
  the symmetric direction.

Both the console (`slash_commands.py`) and the bridge adapter read all four
flags and pass them through identically — `--ideas` and the three interview
flags are reachable from both transports, not console-only.

**Cross-store discipline (hardened across review rounds 3–7, see ADR-0262's
"Review Log" for the full account, kept out of this file to avoid
duplicating it):** a plain interview (`session_store`) and an `--ideas`
dialogue (`ideation.py`'s own store) are mutually exclusive per caller,
serialized by `session_store.cross_store_lock` across every writer to
either store (`session_store.start()`, `ideation.start()`,
`ideation._handoff_to_interview()`, `turn.command()`). `turn._checkpoint_state`
is keyed by `id(session)` (object identity), not the deterministic
`session_id` string every `InterviewSession` for one caller shares.
`session_store.clear()`/`ideation.clear()` take an `expected=` parameter —
an atomic, single-lock-acquisition check-and-delete — used by every caller
that has a specific session object in hand, so a stale/delayed cleanup (a
cancelled or finished session, a bridge retry) can never destroy a newer,
legitimate session for the same caller. `session_store.register_removal_hook()`
lets a dependent (`turn.py`, for `_checkpoint_state`) learn about EVERY way
a session ever leaves the store — `clear()`, TTL eviction, the
`MAX_SESSIONS` bound, and `start()`'s own replace-in-place — not just the
paths a caller remembers to pair with its own cleanup call, closing the
`id()`-reuse gap `clear()`'s `expected=` alone didn't cover.
`ideation.py`'s own `_sessions` store gained the same `_remove_locked()`
single-deletion-point shape (round 7) — no hook registry yet, since
nothing keys off `id(IdeationSession)` today, but a future dependent only
needs to add hooks there instead of a new removal path first. Round 7 also
closed a subtler gap in the hook itself: `turn._checkpoint_reply()` writes
its cache entry only AFTER `write_idea_docs()` (unbounded disk I/O)
returns, so it now re-checks `session_store.get(tenant_id, session_key) is
session` inside the same locked write — without that, a concurrent
`session_store.start()` replacing the session while the write was still in
flight could fire the removal hook as a no-op (nothing to remove yet) and
then have this function write an entry the hook would never fire for
again, a permanent orphan the hook's own promise doesn't cover on its own.
`tests/test_clear_call_sites_completeness.py` mechanically enforces the
`expected=` half of this: it AST-parses every `.clear()` call site and
fails if one lacks `expected=` and isn't in a small, reasoned allowlist —
with a documented scope cut (import aliases, indirect/`getattr` calls, a
fixed file list) named explicitly in its own docstring rather than
silently assumed airtight.

**Diagram:** `docs/diagrams/plugin-builder-v2-flow.svg` — the two entry
points (Console, bridge), `--ideas`' hand-off into the `IDEA` phase, and the
phase chain through `CHECKPOINT`/`DONE`, with the four independent flags
noted. Added round 3 of the ADR-0262/0263 review after an initial "no
diagram, named skip" write-up was itself flagged as not meeting
testing-and-docs.md's placeholder-diagram escalation step for a new
architecture feature — the right response to that rule is a minimal SVG,
not a longer explanation for skipping it.

### The runtime CLI half, and the wall it sat behind (2026-07-28)

`corvin plugin` has two halves with two different owners.
`ops/launcher/corvin/plugin_cmd.py` is the OFFLINE, ADR-0244 half (`types`,
`new`, `check` — it never touches a registry), and
`ops/launcher/corvin/plugin_runtime_cmd.py` is the RUNTIME half (`install`,
`uninstall`, `list`, `enable`, `disable` against
`corvin_plugins.tenant_plugins.TenantPluginRegistry`).

Until 2026-07-28 **the whole runtime half was unreachable**: all five commands
imported `core.plugins.tenant_plugins`, a module that has never existed under
that name (`core/` has no `__init__.py`; the package ships and is imported as
`corvin_plugins`). Each one hit its own `except ImportError` and exited 2 with
`plugin system not available: No module named 'core.plugins.tenant_plugins'`.

Two further defects were sitting *behind* that wall, unreachable and therefore
untested, and only appeared once the import was fixed and the round trip
actually ran:

* `corvin plugin new` emitted the legacy `layer:` key, so `corvin plugin check`
  warned about the manifest it had itself just generated — the "scaffolds
  contradicted their own manifest" class again (cf. 51f7f8a). The key is
  `boot_layer`; see the boot-layer axis section above for why `layer` is a name
  this repo cannot use.
* `TenantPluginEntry.installed_at` was `datetime.now(timezone.utc).isoformat()
  + "Z"` → `…+00:00Z`, two timezone designators and not valid RFC 3339.

The lesson is the one `surface_map.py` states one level up, restated for a CLI:
an `except ImportError` that prints a plausible sentence is indistinguishable
from a feature that is merely off. A dead mechanism needs a call-site test —
here, a test that runs the command.

### Must NOT do

- Don't add a second `PluginRegistry`, lifecycle, or plugin taxonomy.
- Don't import a `core.*` dotted path from the launcher. `core/` is not a
  package; every shipped module under it is remapped to a TOP-LEVEL name by
  `[tool.hatch.build.targets.wheel.sources]` (`corvin_plugins`, `plugin_builder`,
  `corvin_compute`, …). `core.plugins.tenant_plugins` is what made all five
  runtime plugin commands dead code.
- Don't read a runtime asset that the wheel's `**/*.md` exclude eats.
  `plugin_builder/templates/skill_plugin.md` was the whole SKILL scaffold path
  and shipped in no wheel; non-`.py` assets need an explicit `force-include`
  entry, which bypasses `exclude`.
- Don't wrap `assert_compliance()` in `except: pass`, and don't move it after the
  first request is served.
- Don't build a `PluginContext` by hand at a new call site — use
  `bootstrap.build_context()`, or the next added provider handle will be `None`
  in exactly one place and nobody will notice.
- Don't let an `audit_backend` reach the core chain: no `set_writer`,
  no `replace_writer`, no writing to `audit.jsonl`. The tripwire enforces this.
- Don't translate a `user_backend` failure into a guest/anonymous session.
- Don't wire `user_backend` into `local-login` to "activate" it — that path has no
  credentials to pass, and deny on the only login locks the operator out.
- Don't count auth *denials* as circuit-breaker failures (self-inflicted DoS).
- Don't put setting VALUES, principals, or `str(exc)` into audit details or
  `HealthStatus.message` — exception class names only.
- Don't add an override switch to the tripwire in any form.
- Don't build a new marketplace downloader: distribution goes through ADR-0096
  (`mcp_manager`, per-spawn SHA256/digest verification) or ADR-0142/0156.
- Don't let `plugin_builder` import the registry/loader/bootstrap to LOAD what
  it scaffolds — ADR-0244's constraint applies to this tool too: it emits
  artifacts, it never loads them.
- Don't add a `plugin_type` to the classifier's keyword table that isn't in the
  live `KNOWN_PLUGIN_TYPES` — that would be exactly the second taxonomy this
  file already forbids, one layer up.

### Fail-closed hardening — adversarial review 2026-09-03 (A1–A12)

Twelve verified findings against the plugin system + boot path, fixed at the root
(no compat shims). Guard tests: `core/plugins/tests/test_adversarial_fixes_2026_09_03.py`.

| # | Defect | Fix (load-bearing rule) |
|---|---|---|
| A1 | The boot tripwire could not tell a working audit writer from a silent no-op: `audit._se = None` on ANY forge import failure, `verify_audit` → `(True, [])`, probe-file-only reachability check. | `audit.writer_available()`; `audit_writer_reachable` (tripwire) and `_assert_core_audit_inline` (bootstrap) assert it; `verify_audit` → `(False, [{"reason": "writer_unavailable"}])`, `audit_health_check` → `(False, 1)`. A stripped/broken forge is a REFUSAL to boot, never a green light. |
| A2 | `audit_event(tenant_id=X)` under process tenant Y raised `PermissionError` (⊂ `OSError`) → swallowed by the I/O handler: every plugin lifecycle/health record for a non-env tenant was dropped silently. | `AuditTenantMismatch(ValueError)`; logged at ERROR; an `audit.tenant_mismatch` record (dropped type/severity/count only, never the details) is hash-chained under the CONTEXT tenant. `except OSError` covers real I/O only. |
| A3 | `on_load()` ran synchronously under the op lock with no deadline; one wedged connect hung `boot_platform()` for both hosts. | `registry.LOAD_DEADLINE_S = 30`; `on_load` runs through `_call_with_deadline` (with a COPY of the caller's ContextVars so `loading.current()` still attributes); `PluginLoadTimeout` → rollback like a raise, `plugin.load_failed reason=on_load_timeout`, fatal (`GlobalComplianceLoadFailed`) on the compliance boot layer. The orphaned worker thread is abandoned, not killed — a hostile plugin still belongs in a subprocess (ADR-0241). |
| A4 | `_tenant_scope_permits` / `_trust_permits` returned True when the evaluator raised. | Return False; audited as `plugin.provider_slot_refused reason=evaluation_failed` / `plugin.load_refused reason=trust_evaluation_failed`. |
| A5 | Healing soft-restart = `unregister()`+`register()` in one epoch → the ADR-0233 D5 same-epoch guard demoted `boot_layer=core` to `installed`. | `PluginRegistry.restart(plugin_id)` — one operation under the op lock, keeps `_boot_layers`, clears the same-epoch mark for the restart and re-arms it if `on_load` fails; refuses the compliance layer. `HealingOrchestrator._soft_restart` uses it. |
| A6 | Health collector + healer wired only in the gateway lifespan; the standalone console never polled. | `bootstrap.start_health_monitoring()` / `stop_health_monitoring()` / `health_collector()`, called from `boot_platform()`; gateway inline copy deleted. |
| A7 | `PluginResponse.error` classmethod shadowed the `error` field's default → `success()` always asserted. | Factory renamed `PluginResponse.failure()`. |
| A8 | `_assert_core_audit_inline` returned `[]` on `ImportError` of `audit`. | Raises `CoreAuditUnavailable`. |
| A9 | A failed `bootstrap_all()` only logged. | `plugin.bootstrap_skipped {error_type}` in the chain first. |
| A10 | `_check_audit_unification` looked at `Path.home()/.corvin`. | Derived from `forge.paths.corvin_home()` + `forge.tenants.current_tenant()` + `audit.audit_path()`; compat symlink recognised. |
| A11 | Two perf tests put `<repo>/core` first on `sys.path` → `import audit` resolved to `core/audit` for every later test (26 order-dependent failures). | Inserts deleted; guard test asserts no such entry and no such insert in any test source. |
| A12 | Stale tests (extension-point flag module, marketplace preload, `web_surface` surface row, healing boot wiring, install-listing import). | Tests updated to the current contracts; `web_surface` row added to `surface_map.SURFACES` (consumed by `routes/capabilities.py`); `corvin_core` added to `_FLAG_MODULES`. |

### Provenance + boot-layer audit hardening — adversarial review 2026-09-07 (F-P1–F-P6)

Six findings against the plugin load paths, fixed at the root. Guard tests:
`core/plugins/tests/test_boot_layer_rejected_audit.py`,
`core/plugins/tests/test_marketplace_manifests_loadable.py`,
`core/plugins/tests/test_boot_marketplace_e2e_subprocess.py`,
`core/console/tests/test_plugins_route.py::TestOriginIsNeverSelfCertified`,
`tests/unit/corvin_operator/cli/test_plugin_runtime_marketplace.py`.

| # | Defect | Fix (load-bearing rule) |
|---|---|---|
| F-P1 | `POST /v1/console/plugins` accepted `origin: builtin` from the body. `builtin` short-circuits the ADR-0249 trust gate and exempts the ADR-0250 slot gate, after which the loader imports `class_path` — arbitrary code past both gates. | `InstallIn.origin` accepts ONLY `community` (422 otherwise). `builtin`/`vetted` are server-derived facts: the marketplace install route derives them from the source directory's root, never from a request or a manifest. |
| F-P2 | 29/30 Corvin-Marketplace `plugin.yaml` manifests had no `plugin_type`; the ADR-0247 gate refused them (`manifest_invalid`) and the live console booted ONE plugin while the index said 30. Their `provider.py` stubs matched no loader shape either. | Marketplace commits `1dafe6a9` (+ `4a76fe36`): every manifest carries a `plugin_type` from `KNOWN_PLUGIN_TYPES` (closest surface for the domain — a taxonomy label; the providers deliberately take NO slot on load), every `provider.py` is CorvinPlugin-shaped. `test_marketplace_manifests_loadable.py` pins loadable == discovered against the REAL gate + class loader; the subprocess E2E boots all of them under a temp `CORVIN_HOME`. |
| F-P3 | `registry._resolve_boot_layer` downgraded a self-promoting plugin (privileged `boot_layer` on the object, register-from-inside-`on_load`, cross-/same-epoch re-escalation, unknown value) with a log line only. | Every branch emits `plugin.boot_layer_rejected` through `ctx.audit_emit` with a closed `reason` (`privileged_self_declared` · `privileged_from_on_load` · `cross_epoch_reescalation` · `same_epoch_reescalation` · `unknown_boot_layer`), the same event the tenant-scope guard emits. |
| F-P4 | `state._downgrade_privileged_boot_layer` audited under a hard-coded `tenant_id="_default"`; `PluginLifecycle.install` stored whatever boot layer the record claimed and left the read-side downgrade to catch it later. | The tenant is threaded through (`TenantRegistry.load` resolves it the way it resolved the path); the downgrade ALSO runs at install time, so `registry.yaml` never stores a privileged claim. |
| F-P5 | `bootstrap_builtin` loaded the Corvin-Marketplace checkout as `origin=builtin` — wheel-level exemptions for a sibling directory reachable via `CORVIN_MARKETPLACE_ROOT` — and `plugin.loaded` said nothing about where the code came from. | `bootstrap.origin_for_plugin_dir()`: origin is derived from WHICH ROOT a directory was discovered under — `builtin` ONLY for `_BUILTIN_ROOT`, `vetted` for the marketplace checkout or an explicit `root=`; the manifest's `origin:` line is never believed. `plugin.loaded` now carries `origin` and `source` (closed label + root-RELATIVE dir, e.g. `marketplace_root:memory/semantic_context_retriever` — never an absolute path). Every `_register_instance` call site names its load path (`wheel_global` · `tenant_declared` · `tenant_registry` · `tenant_plugins_registry`). The console marketplace install (`marketplace_resolve.record_from_manifest`) uses the same derivation. |
| F-P6 | `routes/admin.py::_entries` had a "defensive" fallback that built `PluginRecord(name=…, description=…, config=…)` — keyword arguments the class does not have — raised `TypeError` on every entry and swallowed it. | Deleted. A declared plugin appears through the runtime view once loaded. |

Also in this pass:

* **`corvin plugin install <id>` never worked.** `plugin_runtime_cmd._cmd_install_marketplace`
  called `PluginMarketplace.get_default()` / `.get_index()` / `.install_plugin()` — none of
  which existed — and swallowed the `AttributeError` into `exit 2`. It now resolves the id
  (`plugin:buildin-<category>-<name>` or a bare directory name) to LOCAL builtin source
  through the console's `marketplace_resolve` (the one index-id → directory bridge) and
  installs it exactly like a local path. Community-tier ids are refused with a clear
  message — there is no signed-artifact download path, and the CLI does not pretend
  there is. Tests drive `python -m corvin plugin install …` as a subprocess.
* **Marketplace index fallback fetch is bounded** (`routes/marketplace.py`,
  `_MAX_INDEX_BYTES` = 8 MiB): an unbounded `response.read()` inside a request handler was
  a memory DoS from a hostile or broken upstream.
* **Dead code removed (zero non-test callers, tests deleted with it):** `core/plugins/api_v2.py`;
  the ADR-0345 "recursive architecture" set (`corvin_plugins/{hierarchical_registry,delegation,
  plugin_state,node,graph,dag_validator,health_check_tree,audit_verification}.py` — nothing
  outside the set imported any of it); `core/plugins/registry/` (namespace dir, no
  `__init__`); `core/plugins/{marketplace,marketplace_rollback,marketplace_secrets,
  marketplace_validator,marketplace_versioning,dependency_resolver}.py` (the ADR-0385
  `PluginMarketplace` backend the console route's docstring already declared replaced —
  its last caller was the broken CLI path above); the unmounted
  `corvin_console/routes/{marketplace_api,marketplace_backend,marketplace_community,
  marketplace_cache,marketplace_errors}.py` (`marketplace_backend` carried a bare
  `extractall`); the parallel `core/console/routes/` tree (excluded from the wheel, mounted
  nowhere); `core/package_manager/{signing.py,package_manager/}`; the repo-root
  `buildin/observability/` index husks. `core/plugins/buildin/` stays: it is the
  in-wheel `_BUILTIN_ROOT` anchor, empty today.
* **Stale tests:** `tests/plugins/unit/test_audit_chain.py`, `unit/test_audit_backend.py`
  and `adversarial/test_audit_backend_hostile.py` asserted against classes defined in the
  test file (deleted); `integration/test_audit_backend_e2e.py` rewritten against the real
  registry + `providers.audit_backend` + `audit.audit_event`; `test_phase1_critical_security.py`
  loads the marketplace plugin sources by file path (no hard-coded home directory, skips
  without a checkout) and its three stale assertions now state the real behaviour — two of
  which were real plugin bugs fixed in the marketplace (`EventEmitter` returned `True` for
  events a bounded deque silently evicted; `path_gate` checked `..` AFTER `resolve()` had
  collapsed it).

### Round 4 — the same two failure modes, re-opened (2026-09-07, F4 + F5)

| # | Defect | Fix (load-bearing rule) |
|---|---|---|
| F4 | `bootstrap._boot_skills_registry` classified "the `core.skills` package is absent" with `missing.startswith("core.skills")`. A DELETED SUBMODULE of a PRESENT package raises `ModuleNotFoundError(name="core.skills.<submodule>")`, which that prefix match sent down the quiet DEBUG branch — re-opening F-K1 exactly: registry `[]`, no ERROR line, "Skill not found" everywhere after a restart. `core/skills/boot.py` imports three internal modules at module level, so this was the likely next break, not an exotic one. | The discriminator is now **whether the PACKAGE ITSELF resolves**, never a prefix: `missing in ("core", "core.skills") and _package_unresolvable("core.skills")`. `_package_unresolvable` walks the ancestors with `importlib.util.find_spec`; anything that prevents a confident answer returns `False`, so the LOUD branch is the default. Guards: `tests/skills/test_skills_boot_subprocess.py::test_broken_transitive_module_fails_loudly` (drives the REAL `_boot_skills_registry` in a subprocess with a broken transitive import and asserts the ERROR line) and `::test_genuinely_stripped_install_stays_quiet` (a shim `core` package with no `skills`, asserting the quiet branch survives). The pre-existing guard imported `core.skills.boot` directly and therefore could never catch the mis-classification. |
| F5 | F-P2 pinned discovery ↔ loadability (30/30) but left **index ↔ loadability** unpinned, and it was off in BOTH directions: 34 indexed buildin ids vs 30 loadable dirs; 12 indexed ids had a real `src/` + `setup.py` but **no `plugin.yaml`**, so `_builtin_plugin_dirs` never saw them and `resolve_builtin_dir` refuses to install them — the console advertised `path_gate`, `flow_guard`, `consent_gate` and `audit_chain` as installable builtins that can never load; conversely 8 plugins registered into the process at every boot and appeared nowhere in the marketplace surface. `test_marketplace_manifests_loadable.py` was self-referential (`len(loadable) == len(dirs)`, both from the same `plugin.yaml` glob), so it stayed green throughout. | **Indexing is bound to loadability.** `Corvin-Marketplace/generate_index_v2.py` now (a) SKIPS a buildin `plugin.json` with no sibling `plugin.yaml` — with a warning naming the directory — and (b) ERRORS on a loadable `plugin.yaml` with no `plugin.json`, so neither direction can drift silently. The 8 loadable-but-unindexed plugins got a `plugin.json` whose `source_url` points at the MARKETPLACE (CLAUDE.md's rule), whose `boot_layer` is taken from the `plugin.yaml` CorvinOS actually loads, and whose `security_audit` says `{"audited": false}` rather than inventing an auditor and a date — `plugin-schema.json` gained that `audited` property for the purpose, the same honesty-guard treatment `supports_wheel` already had. Index and loadable set now agree exactly: **30 == 30, zero divergence in both directions**. Guards: `test_marketplace_manifests_loadable.py::test_every_indexed_buildin_is_actually_installable` (also drives the REAL `resolve_builtin_dir` on every indexed id) and `::test_every_loadable_buildin_is_visible_in_the_index`. |

**Left for the operator (F5):** the 12 orphan directories are still in the
marketplace checkout, out of the index and unloadable. Four of them
(`path_gate`, `flow_guard`, `consent_gate`, `audit_chain`) carry a `src/` that
mirrors a CorvinOS CORE compliance mechanism — `audit_chain/src/audit_backend.py`
is a copy of `core/plugins/corvin_plugins/providers/audit_backend.py` — and their
`plugin.json` `source_url` points INTO CorvinOS, which CLAUDE.md forbids.
Compliance mechanisms are always-on and non-disableable; advertising them as
installable plugins is the defect, so "give them a `plugin.yaml`" is the WRONG
repair. They should be deleted from the marketplace, which is an operator call.

**Must NOT do:** accept any `origin` but `community` from an install body · report a
marketplace-checkout plugin as `builtin` · put an absolute path into `plugin.loaded.source`
· downgrade a boot layer without the `plugin.boot_layer_rejected` event · audit a tenant
registry's downgrade under a tenant other than its own · re-add a `PluginMarketplace`-style
downloader (distribution stays ADR-0096/0142/0156).


---

## Knowledge Graph explorer — `corvin_knowledge` plugin panel (CONCEPT-0099, ADR-2237)

The panel at `/console/app/corvin-knowledge` is the console panel of the Marketplace plugin
`corvin_knowledge`. It is **not** a static panel: it is absent from `PANELS` and `NAV_GROUPS`, its
route comes from the capability manifest (`COMPONENTS_BY_NAME` → `manifestPanelRoutes`) and its
sidebar entry is appended to the `marketplace` group by `mergeManifestNav`, only while the plugin
is installed AND enabled. Same pattern as `video-producer`. A static entry would outlive the plugin
(`panel-nav-wiring` would then demand it, and the entry would show for a disabled plugin).

| Piece | Where |
|---|---|
| Graph (vis-network, zoom/pan, Focus = 1–2 hops, All = whole graph, physics frozen after settling) | `web-next/src/pages/corvin-knowledge/GraphCanvas.tsx`, `graph-model.ts` |
| Island layout (All view: Louvain communities, one island each, fixed positions, no physics; cross-island edges only for the selected node) | `island-layout.ts`, `GraphCanvas.tsx` (`Islands`/`Force` switch; automatic: islands for All, force for Focus) |
| Reader (Markdown, ids → links, Links / Linked from lists) | `DocumentPane.tsx`, `link-resolver.ts`, shared `components/markdown.tsx` (`internalHref` prop) |
| Selection | the URL: `?node=<uid or human id>` — Back/Forward is the reading history |
| Route | `GET /v1/console/plugins/corvin-knowledge/doc/{key}` in `routes/plugins_corvin_knowledge_api.py` |
| "New" tab (timeline of entries added or changed in the last 7/14/30 days; tiles new / changed / all double as the filter; a click opens the entry in the Graph tab) | `RecentFeed.tsx`, `recent-model.ts`; the tab and its controls are the URL: `?view=new&days=&kind=&type=` (Back from an opened entry returns to the same list) |
| Route | `GET /v1/console/plugins/corvin-knowledge/recent?days=&limit=&project=&kind=&type=` in `routes/plugins_corvin_knowledge_api.py` (a project's graph is indexed under its lock first, like `/graph`) |

**"New" feed.** The graph rows carry no timestamps, so the route reads the knowledge base's git history
(`git log --name-status` over the Markdown files, run exactly like the project change view runs git —
`core.projects.changes`: the repository's own configuration cannot start a program (no gpg for a signed
commit, no filter or hook), replace refs and grafts are ignored, output capped at 4 MB, a timeout — in the
repository that OWNS the folder, which for a plain-mode project is the project root above `docs/`) and joins
each touched file to its entity. The date is the COMMIT time (the clock `--since` filters on), normalised to
UTC and sorted as instants, so an author's time zone never reorders the list; a renamed file keeps its
earlier history, so an entry added and renamed inside the window is still `new`. An entry is `new` when a commit inside the
window added its file, `updated` when it existed before and was edited inside it; a file whose newest touch
removed it is not listed; a Markdown file the graph does not list is ignored. Newest first, `total` and the
two counts count within the active `type` and `type_counts` within the active `kind` (every type of the window
present, zero included), `kind`/`type` narrow `items` and `matching` on the server — so what a click lists is what
its number says, and `items` is capped by `limit` (default 80, at most 500; the tab's "Show more" raises it by 80 at a time). The newest entries come first, so a window with more than the limit shows its newest part only, and the footer says how many match; the last day's count is marked "+" when the list is cut. The URL's limit is kept a whole number between 80 and 500. **Read-only**:
nothing is written, no interval polling (a fetch on open, on focus, on Refresh and when the period, a tile or a chip changes; the one exception is a lagging or busy graph, below; a project's graph is indexed under its lock when stale, exactly like `/graph`; only a FAILED index (or one that leaves the graph stale) is remembered, for 30 seconds and until the graph is current again, so a stuck index is not run per click; the graph lock is waited for at most 15). The graph can lag the history (a pull or a commit the index has not seen): the payload counts the entry files of the window — in the
knowledge base's own source folders (`kb/_meta/sources.yaml`) that get an id, existing now — that the graph does not know
(`unindexed`; `graph_stale` is true when it is above zero, or when the check was capped — `unindexed_capped`, the "at least" / "some newer files may not be" notice), so it is counted from the data, never from clocks (a pulled commit keeps the other
host's commit time); an uncommitted edit, a README or an edit of a known entry is not lag. The count reads at most 400 frontmatter blocks and 32 KB of each, within 2 s; when it runs out `unindexed_capped` is set and the notice says "at least" (a file whose frontmatter is longer than the read is counted, the safe side). Git's C-quoted names (quotes, backslashes, control characters) are unquoted, and a source's folder is matched as text after normalisation (a source with `ref:` or a symlinked root is not counted: no notice rather than a false one). Only what `kb index` would list counts (the engine's own rules: a `.md` directly inside a
source folder, not readme/index/_template, not a symlink and not resolving outside the repository, that gets an id — a frontmatter
`id`/`uid`, or one from its name, a decision's older `0466-…`/`adr_0801_…` names included — and is not already a graph row). The bound knowledge base is re-indexed by
the projector after a HEAD change — except while it is `held` (uncommitted files under `kb/tasks|epics|initiatives`) or red — and a project's
graph by `/recent` itself when a source file is newer; a repository nothing re-indexes keeps its notice until someone runs `kb index`. The tab looks again every 8 seconds, at most four times, only after a successful answer, and a filter
change gets its own four; a graph lock that stays busy answers `busy` (announced in the live region; a list already on screen stays, with
a note); if a project's index fails but an older graph exists, the list is served from it with `index_error` and an amber note. The bound
knowledge base's graph is read without a lock (the projector rewrites it in place), so a request during that rewrite can show a short list and
a false "not in the graph yet" notice: it heals on the next look. Refresh and opening an entry refresh the page's graph too, so an entry just listed can be opened; a pull
refreshes the list, the checkout is never changed, and the knowledge base is the tenant's bound one or a
registered project's — never a path from the request (an unregistered `project` is 404). States: `ok`,
`empty`, `missing` (never indexed), `no_commits` (the repository has no commit yet), `no_history` (no repository
this feed reads owns the folder: a plain folder, a linked worktree or a submodule), `busy` (the graph is being rebuilt
right now), `error`; `truncated`
is set when the history was longer than the cap (the oldest changes of the window may be missing). The commit subject is shown
only when it adds something the title does not. Several knowledge bases at once (the joined scope) are not
merged here: the tab asks for one. Proof: `core/console/tests/test_knowledge_recent_e2e.py` (real console
app, real `kb new` commits, real `git log`), `web-next/tests/unit/knowledge-recent{,-feed,-wiring}.test.ts(x)`. The personal
space ("Only for me") has its own tabs; this feed reads the project knowledge base only.

**Link rules.** `ADR-/CONCEPT-/PLAN-/IDEA-/REVIEW-/NOTE-nnnn`, `T-nnnn`, `E-nnn`, `I-nn`, `[[id]]` and
relative `*.md` links become internal links only when they resolve to exactly one node of the loaded
graph; unknown or ambiguous ids stay plain text. Code spans, fenced code, existing links and URLs are
never rewritten.

**Route safety (security-critical).** `path` in `kb/graph/entities.jsonl` is data, not a trusted path:
it is read only if `resolve()` lands inside the configured `repo_path`, the target is a regular `.md`
file, and it is ≤ 512 KB (413 otherwise). `..`, an absolute path elsewhere and a symlink out all answer
404. Read-only: no write, no git, no audit record per read (same as `/graph`).

**Proof.** `core/console/tests/test_corvin_knowledge_doc_route_e2e.py` (real router, real `kb new` +
`kb index` fixture, containment cases), `web-next/tests/unit/knowledge-link-resolver.test.ts`, and
`web-next/tests/e2e/knowledge-graph-explorer.spec.ts` (real browser against the live console: sidebar
group, wheel zoom, search → document, click an id → next node, Back, Focus vs All, hand-written
`?node=ADR-nnnn`). Run the last one with `CONSOLE_BASE_URL=http://127.0.0.1:8765 npx playwright test
tests/e2e/knowledge-graph-explorer.spec.ts --project=chromium`. A route change needs a console restart
(`systemctl --user restart corvin-webui`); a frontend change needs `scripts/console-deploy.sh` and a
hard refresh.

**Must NOT do:** add `corvin-knowledge` to `PANELS` or `NAV_GROUPS` · read a document path without the
containment check · linkify inside code · link an id that does not resolve to exactly one node · put
the selection in component state instead of the URL.

### IDE navigation: anchor index and repo map (ADR-2352, E-070)

The IDE chat plugin asks "which decisions, concepts and tasks name this file" without one request per entity. The
console derives that from the same files `kb/graph` is projected from — no second graph, no change to the pinned engine.

| Piece | Where |
|---|---|
| Builder, ETag, tenant cache, repo map, glob semantics | `core/console/corvin_console/kb_nav_index.py` |
| `GET /v1/console/plugins/corvin-knowledge/anchors?project=<id>` (session) | `routes/plugins_corvin_knowledge_api.py::get_anchors` |
| `GET` / `PUT /v1/console/plugins/corvin-knowledge/ide-nav/repos` (session / CSRF) | `routes/plugins_corvin_knowledge_api.py::get_ide_nav_repos`, `put_ide_nav_repos` |
| Contract (JSON Schema, reusable by the plugin's tests) | `core/console/tests/fixtures/kb_nav/anchors.schema.json`, `repos.schema.json`, `glob_cases.json` |

**Anchor index.** For every row of `kb/graph/entities.jsonl` the builder reads the entity file's frontmatter under the
document reader's rules (resolved inside the KB, `.md`, ≤ 512 KB, YAML without aliases) and keeps only `paths`, `docs`,
`commits`, `renumbered_from` (as `former_ids`), a task's `done_evidence` (`call_site`, `e2e_test`, `commit`, `repo`),
the parent (`epic`/`initiative`) and the `implements`/`depends_on`/`supersedes` targets (from `links:` and the ADR-0264
top-level lists). No body, no assignee, no member id; an absolute machine path in a frontmatter list is dropped, never
served; so is a `repo:<Repo>/` value whose rest is not a plain relative path (it starts with `/`, `\`, `~` or a
drive, or contains a NUL, `:` or `\` - `repo:X///host/share/x` would become a UNC path in an IDE) and any `repo:` value
without a valid `<Repo>/`; such repo-qualified drops are counted in `kb.capped`. `kb index` stores ABSOLUTE paths of the folder it ran in, so a copied or moved KB names a folder that is not the
served one: a stored path under the served root is used as is, otherwise the index-time root is inferred once from the
longest trailing part of a stored path that exists under the served root and every row is mapped by its relative part
(`_Locator`; when that inferred root misses, the suffix search runs again). A MAPPED candidate counts only when its
frontmatter names the same entity as the row (uid, else frontmatter id) — a row whose file lies outside the KB is never
served with an in-KB file that merely shares its name; it is counted `outside_kb`. A legacy file without uid and id is
matched only by the id its file name gives, and only through the index-time root a uid/id-verified row fixed (such rows
are retried after the others; never through the free suffix search). Each resolved file is read and parsed at most
once per build and gives at most one entity (further rows: `duplicate`). Every candidate then passes the same containment
rules (a symlink out is still refused). An unreadable or
escaping file is counted in `kb.skipped`, never fatal, with its reason in `kb.skipped_reasons` (`no_path`, `not_found`,
`outside_kb`, `not_markdown`, `too_large`, `unreadable`, `frontmatter`, `duplicate`); a graph with rows of which NONE
could be read answers `graph_state: "error"`, `error_reason: "all_skipped"` (cached like any build, audit outcome
`error`) instead of an empty-looking index. A build that reads more than 256 MiB of entity files stops: `graph_state:
"error"`, `error_reason: "budget_exceeded"`, no entities, recorded once and cached for that ETag (the files decide it).
A build that runs longer than 30 s answers the same but is NOT cached and carries no ETag (the host's load decides it,
so the next request builds again); it is recorded at most once per ETag. Whether a row's file is `outside_kb` or
`not_found` is decided from the stored string alone: an absolute path outside the served root (and not under the
verified index-time root) or a relative one climbing out is `outside_kb` without any filesystem call — no existence
oracle for host paths, no UNC host contacted. Before ANY filesystem call a stored path whose parts carry `\`
or `:`, or a part Windows reads as a drive or anchor (`\\host\share`, `C:`), is refused (`outside_kb`), and every
candidate must stay lexically under the root it was joined to — on a Windows host `root.joinpath("\\evil\share\x")`
would otherwise BE the SMB path. The time budget is checked per row and per suffix candidate, so rows that match no
file cannot run past it. A part with an embedded NUL is refused the same way, every filesystem call on a path
built from row data treats `ValueError`/`TypeError` like a missing file, and a row of untrusted shape (a uid that is
not text, any error while reading it) is skipped as `unreadable` — one bad row never fails the build. Every frontmatter value is untrusted: a list entry, link `rel`/`to`, evidence field or
parent is used only when it is text (or a finite number below 10^18, converted safely); maps, lists, booleans, null,
dates and huge integers are ignored, a single string longer than 2 048 characters is dropped and counted in
`kb.capped`, and the whole construction of one entity's entry runs inside the per-row guard (`unreadable` on any
error; a budget stop still ends the build). The graph files are read as bytes and decoded per line (shared with `/graph` and `/doc`): a line that is
not UTF-8, not JSON, too deeply nested, not an object, or carries text no response can encode (a lone surrogate from a
`\ud800` escape) is skipped (the anchor index counts it as `unreadable`), and a
BOM before the first line is ignored; if the read fails anyway the index answers `graph_state: "error"`,
`error_reason: "graph_unreadable"` - the anchor index reads the graph with its own reader that never turns an
`OSError` (EACCES, EIO) into an empty graph (only an absent file is empty), and the answer is NOT cached and carries no
ETag (restoring a permission does not move the file's mtime, so a cached verdict would outlive the fix); recorded at
most once per ETag. `/graph` keeps its own behaviour. ANY other unexpected failure of a build answers a defined state instead of a 500: `graph_state: "error"`,
`error_reason: "build_failed"`, no entities, no ETag, no trace or path; not cached (the next request builds again) and
recorded at most once per ETag. Frontmatter text that cannot be encoded as UTF-8 is dropped and counted in
`kb.capped`, and so is a row field (title, type, status) that cannot. A hand-edited `repos.json` is untrusted: every
stored remote passes `normalise_remote` again on read, an invalid one (credentials included) is not served and only
their count is logged. A UTF-8 BOM before an entity file's frontmatter
is stripped (as the engine's `kb_lib.read_doc` does) - for the anchor index and for `/doc` alike. Every pattern of the
repo map and the builder is anchored with `\Z` (`$` matches before a trailing newline), and a remote is never
silently stripped: surrounding whitespace or a control character is 422. `kb.anchors` (and the audit field
`anchors`) counts what is SERVED: `paths` + `docs` + `commits` + evidence call site/e2e test/commit — 0 when truncated. `project` is required (422 without; `corvin` = the tenant's own
KB); a project this tenant does not have is 404 `no such project`; the KB path comes from the tenant's registry only.
A project KB is indexed under its graph lock first, like `/graph`. Without a usable graph: 200 with `entities: []` and
`graph_state` `missing`/`error` (no ETag, nothing cached, nothing recorded). A graph file above 32 MB: 413, recorded once and remembered for that
ETag like a payload that is too large. Each
frontmatter list (paths, docs, commits, former ids, each relation) keeps at most 1 000 unique entries (linear dedupe);
the dropped ones are counted in `kb.capped`. A payload above 8 MiB: `truncated: true` and every entity without
`paths`/`docs`/`commits`/`evidence`/`former_ids`/`rels`; a body STILL above 8 MiB answers 413, recorded once and
remembered in the cache for that ETag (no rebuild per request). The cache read limit covers everything `_store` writes.

**ETag and cache.** `ETag` = `"nav2-" + 16 hex of sha256(builder version, kb key, size + mtime_ns of entities.jsonl and
relations.jsonl, sha256 of the stored repo map)` — never from frontmatter, so a hand edit shows after the next
`kb index`. The builder version (`BUILDER_VERSION`, now `nav2`) is bumped whenever the derivation or the payload shape
changes, so an older cache is never served; clients must accept any `nav<N>` prefix. `If-None-Match` equal (also weak or in a list) → 304, no body. A build happens only on a request whose ETag
differs from the cached one — never on a timer — under one lock per (tenant, KB), in `asyncio.to_thread`. A request
that finds the lock taken never waits on it (no parked worker thread): it gets the earlier cached index with its own
ETag when that cache was written by the CURRENT builder version - from disk, or from the in-memory fallback when
the cache folder cannot be written (a remembered too-large verdict for the current ETag is 413) - else 503 with
`Retry-After: 5`. The cache is
`<tenant_home>/global/ide_nav/<kb_key>/anchors.json` (`mkstemp` + `os.replace`, `0o600`; a linked `ide_nav` or
`<kb_key>` folder is refused and the build is served uncached). When the cache cannot be written (read-only or full
disk, a linked folder) the payload is kept in memory for its ETag — per (tenant, KB), at most 16 entries and 64 MiB — so
repeated requests neither rebuild nor record again (one record per ETag) — a too-large verdict (413) the same way. Derived and deletable; L36 erasure removes it with the
tenant home. Measured 2026-12-16 on a copy of the operator KB (2 153 entities, 7 828 anchors): build 1.18–1.26 s,
1 066 645 response bytes, cached 200 ≈ 22 ms, 304 ≈ 10–20 ms.

**Repo map.** `<tenant_home>/global/ide_nav/repos.json` = `{"version": 1, "repos": [{"name", "remotes", "kb"}]}`, no
machine path, no credential: a remote is normalised to `host[:port]/owner/repo` (scheme and `.git` removed, host
lower-cased); any user information (`user:token@`, `git@host:o/r`, `ssh://git@…`) is refused with 422, never stored
stripped, and the 422 text never repeats the remote. At most 64 entries and 16 remotes each, and at most 64 KiB serialised (what GET reads; a larger map is 422, never
stored); names per ADR-2351; `kb` is
`corvin`, a project this tenant has, or null. `GET` without a stored map returns a default computed on the fly
(`stored: false`, nothing written, no build): `CorvinOS → corvin` for the operator tenant (`CORVIN_KB_TENANT`), then
every `repo:<Name>/` (and `done_evidence.repo`) found in the anchor caches that already exist, mapped to the KB that
named it. `anchor_repo` in the anchor payload is the first stored entry whose `kb` is this KB; without a stored map only
the seeded `CorvinOS → corvin` anchors (a name seeded from a `repo:` prefix is a repository the KB refers to, not the one
its plain paths are relative to). The PUT is console-only — the plugin never relays it.

**Audit.** `kb.nav_index_built {tenant_id, kb_key, entities, anchors, skipped, duration_ms, outcome}` (`ok` |
`truncated` | `error`), one per build, best-effort: a refused chain write is an ERROR log line and the build is still
served — for a tenant other than the process tenant the chain writer refuses it today (`AuditTenantMismatch`).
`kb.nav_repo_map_changed {tenant_id, entries, outcome}` is AUDIT-FIRST: the complete temp file is written, the record
must commit (`strict=True`, else 503), only then the file is replaced — so a tenant whose records the writer refuses
cannot change its map (its seeded default still works). Reads are not audited (like `/graph`, `/doc`). No path, title,
name or remote in either event; both are registered in `EVENT_SEVERITY`, `_EVENT_ALLOWLIST` and the console's
`_ALLOWED_FIELDS`.

**Glob semantics.** `kb_nav_index.glob_match_any(rel, patterns, anchor_repo=None)` = `scripts/adr_graph.py`
`_glob_match_any` (fnmatch, `*` crosses `/`) plus: a trailing `/` names a folder, `repo:<Repo>/` selects the repository
(`repo:<anchor_repo>/` counts as plain), backslashes are normalised. It is the reference for the IDE's port; the
console's routes do not match paths themselves.

**Proof.** `core/console/tests/test_kb_nav_index_e2e.py` (fields, containment, one record per build, chain verifies,
cache mode; `KB_NAV_MEASURE=1 KB_NAV_MEASURE_KB=<copy>` prints the measurement), `test_kb_nav_anchors_e2e.py` (two
tenants, 404/422/304/413/truncated, new ETag after `kb index`, project graph built first, `/config` answers in < 100 ms
during a build, contract), `test_kb_nav_repo_map_e2e.py` (seed, CSRF, userinfo, audit-first 503, chain verifies),
`test_kb_nav_glob_parity.py`. Fixture KBs: `_kb_nav_fixture.py` (copied engine, real `kb new`/`kb index`). A route
change needs a console restart (`systemctl --user restart corvin-webui`).

**Must NOT do:** read the KB path, tenant or project from the request body, a header or an environment variable · serve
an absolute path, a credential, a body, an assignee or a member id · rebuild on a timer or compute the ETag from
frontmatter · run the build on the event loop · write the repo map without a committed record · edit `kb.py` /
`kb_lib.py` / `kb_model.py` for this feature · relay the repo-map PUT through the plugin.

### IDE navigation: line-level code anchors (ADR-2355)

`/anchors` binds an entity to FILES (the paths its frontmatter lists). `/code-anchors` binds it to LINES: one row per
(entity, repo, path, line range, kind, commit), derived by `Corvin-Knowledge/scripts/code_anchors.py build` from
commit binding (frontmatter `commits:`, `done_evidence`, and commit messages that name the id), `git blame`, ids written
on a code line, `paths:`, and declared `anchors:` entries. The console only READS the finished index.

| Piece | Where |
|---|---|
| Reader, per-KB in-memory parse keyed by file size and mtime, row validation | `core/console/corvin_console/kb_code_anchors.py` (`lookup`) |
| `GET /v1/console/plugins/corvin-knowledge/code-anchors?project=<id>` + (`entity=<id or uid>` \| `repo=<Repo>&path=<rel>[&line=<n>]`) (session) | `routes/plugins_corvin_knowledge_api.py::get_code_anchors` |
| The derived index (generated, git-ignored, rebuilt by the projector's slow loop) | `<KB>/kb/anchors/anchors.jsonl` + `meta.json` |

Exactly one question per call (422 otherwise). A KB with no index answers 200 `state: missing` with no rows; a symlinked
index is `state: refused`; an index above 128 MiB is `too_large`. Rows are `{e,u,t,r,p,s,n,k,c?,via?,q?,sym?}` -
`s`/`n` the first line and the count at the index's HEAD (`s = 0`: file level), `k` one of `declared mention blame
evidence path touched`, `c` the binding commit, `sym` the enclosing symbol, `q` a quality flag (`ambiguous`, `former`,
`stale`, `edited`, `shifted`, `unpinned`, `gone`, `rewritten`). A row whose repo, path or commit is not a plain relative
value is dropped and counted in `kb.dropped`; at most 2 000 rows answer one question (`truncated`). Reads are not audited.
The index describes the repositories' committed HEAD (`meta.json` names it per repo): an uncommitted edit shifts the
lines in the editor, which is why a row also carries the symbol and the commit.

**Kept current (T-0613).** The projector's slow loop (`kb_projection.periodic`, every 600 s, on a bound KB that contains
`origin/main`) calls `line_index_kick`: it starts `<KB>/scripts/code_anchors.py build --if-stale` as a detached, lower-priority process
(`nice -n 10` / `BELOW_NORMAL_PRIORITY_CLASS`) with the KB's minimal environment and output in `kb/anchors/build.log`, and never waits for
it. The script exits at once when no repository HEAD moved and the KB's own files (minus `kb/audit.jsonl`, `kb/_meta/`, `kb/graph/`,
`kb/anchors/`) are unchanged, and holds a pid lock (`kb/anchors/.build.lock`; a lock whose process is gone is taken over). Nothing starts
for a project KB (no code from a project folder runs in the console), for a KB without the script, or while `host_saturated()`. The result
of the last kick is in the periodic output (`line_index`: `started` / `running` / `skipped` with the reason).

**Agents (T-0615).** `Corvin-Knowledge/scripts/kb_anchors_query.py` (`at`, `of`, `context`, `status`) is read-only - no process, no
network, no write - so the path gate's Python check passes it without a pin; `code_anchors.py` (git) stays refused.
`tests/security/test_kb_anchors_query_path_gate.py` runs both through the real hook and fails if the query module ever starts a process.

**Proof.** `core/console/tests/test_kb_code_anchors_e2e.py`: two tenants, 422/404, missing/refused index, hostile rows,
the cap, a rebuilt file replacing the cached parse, and (when `code_anchors.py` sits next to the engine, or
`CORVIN_CODE_ANCHORS_SCRIPT` names it) the whole chain KB + git -> index -> HTTP over a throwaway repository whose
mentioned line moves when a header is added later. A route change needs a console restart.

**Must NOT do:** build the index on the console's event loop or wait for a build in the projector · start a project KB's script · read a path from a row (a row is data; the IDE resolves it
inside its own folders) · take the KB path, tenant or project from the request · serve an absolute or `..` path · audit
reads · edit `kb.py` / `kb_lib.py` / `kb_model.py` for this feature.

### "Open in VS Code" from the reader and the task drawer (ADR-2353 decision 6, T-0607)

| Piece | Where |
|---|---|
| Link builder (the only place a `vscode://` URI is composed) | `web-next/src/lib/ide-link.ts` (`ideRef`, `vscodeLink`, `vscodeLinkForEntity`, `vscodeLinkForCard`) |
| The action (renders nothing for a null link) | `web-next/src/components/open-in-vscode.tsx` (`OpenInVsCode`, `data-testid="open-in-vscode"`) |
| Knowledge reader (also the graph's selected-node pane) | `DocumentPane.tsx` — next to the entity's id, from `entity.id` (its uid, else its id) and the `project` prop |
| Task detail drawer | `web-next/src/pages/tasks/detail-drawer.tsx` — knowledge-base cards only (not one removed from the KB), from `external_ref` |

The link is `vscode://corvinos.corvinos-chat/open?ref=<encodeURIComponent(ref)>[&project=<id>]` — exactly what the CorvinOS
Chat extension's URI handler accepts (`ide_chat/vscode/src/kbnav.js::handleUri`: path `/open`, keys `ref` and `project`
only, `ref` ≤ 2 048 characters and an entity reference). The console emits a strict subset: `ref` is `kb:<ULID>` (preferred,
unambiguous across knowledge bases) or a bare entity id of the ADR-2351 grammar; `project` is the project the page shows
(`^[a-z0-9][a-z0-9-]{0,27}$`, omitted for the bound knowledge base). A card's reference is `kb:<uid>@<project>` (the
projector's form — the same rule as `service.project_of_card`, including the legacy `prj-<id>` label). Anything else — a
path, a URL or scheme, `..`, a symbol, a commit, a joined-view node key, an invalid project — yields no link at all, never a
partial one. The target is taken only from the entity's structured fields, never from the document body, a card title or
model output; an id or a `vscode:` link inside the Markdown gets no action. The console calls nothing on the IDE: the
browser hands the URI to the OS (its "open this application?" prompt is expected), and the extension only navigates.
No JetBrains link is generated by the console (ADR-2353 decision 7). Insiders, VSCodium and Cursor use other schemes and
are not targeted.

**Proof.** `web-next/tests/unit/ide-link.test.ts` (contract, encoding, refusals, and a cross-check that reads the handler's
path, key allowlist, `URI_REF_MAX`, accepted kinds and the extension id from the plugin checkout — `IDE_CHAT_DIR`, default
`/tmp/idechat/wt-nav/plugins/buildin/integration/ide_chat`, skipped when absent — and runs every built link through the
handler's checks with the real `kb-refs.js` grammar), `web-next/tests/unit/open-in-vscode.test.tsx` (one action on the
entity, none from a hostile body, none for a non-entity key), `tasks-page.test.tsx` ("offers Open in VS Code on a
knowledge-base card only"). Bundle marker: `scripts/console-deploy.sh --marker 'Open in VS Code'`.

**Must NOT do:** compose a `vscode://` (or any IDE) URI outside `ide-link.ts` · build a link from document text, a title or
model output · pass a path, `repo:` path, symbol or commit as `ref` · add a key the handler does not accept · generate a
JetBrains link from the console.


---

## Daily Start — a marketplace plugin with a console host (ADR-2339)

The marketplace plugin `plugin:buildin-knowledge_management-daily_start` (Corvin-Marketplace
`plugins/buildin/knowledge_management/daily_start`, plugin decision `daily_start-ADR-0001`) is a daily helper: goals,
a shopping list, reminders and notes, typed or dictated. Not a default plugin — the website prompt
(corvin-labs.com `journey/try-daily-start/`) installs it. Same host pattern as CorvinTV (ADR-2267): the behaviour is the
plugin's `src/daily_start_core`, loaded by file path from the resolved marketplace directory; CorvinOS supplies the host.

**Renamed 2026-12-06:** until 1.0.0 the plugin was "Tagesstart" (`tagesstart`, `/v1/console/tagesstart/*`,
`tagesstart.*`, `routes/tagesstart_api.py`, `pages/tagesstart.tsx`). The old routes are gone (404); the old index entry
is gone; the skill and the website still accept the old name and install Daily Start.

| Piece | Where |
|---|---|
| Routes `/v1/console/daily-start/{state,overview,command,entries[/{id}],examples,sync,welcome-video}` | `core/console/corvin_console/routes/daily_start_api.py` — session + CSRF on mutations, 404 unless installed AND enabled for the tenant, sync handlers (KB subprocesses run in the threadpool) |
| Store | `<tenant_home>/plugins/data/daily_start/store.json` (0600) — the plugin's truth |
| Carry-over from Tagesstart | the first open on a tenant with `plugins/data/tagesstart/store.json` and no new store COPIES it (read-only, `O_NOFOLLOW`, never moved or deleted), audited `daily_start.store_migrated` (count + KB enum); every copied entry with a task records `kb.where` (`project:tagesstart` when that project is registered, else `tenant`; also in `migrated-from-tagesstart.json`), because a task id means nothing in another KB - tasks in the tenant KB are left alone (Daily Start no longer writes there); only a schema-1 store is copied; a carry-over interrupted after the store was written gets its mark completed, never repeated; the chat starts fresh as "Daily Start"; done once (a removed new store is not refilled). The old registry record, project `tagesstart` and chat "Tagesstart" stay as they are (an enabled old `tagesstart` record keeps a sidebar entry that opens the generic plugin page with Disable, `manifestPanelRoutes` fallback - not a dead page) |
| Art. 17 | both stores are listed in `erasure_handlers.UNATTRIBUTABLE_DIRS` (`plugins/data/daily_start`, legacy `plugins/data/tagesstart`): console sessions carry no user identity, so an erasure request reports them `not_erasable` instead of a silent `completed`; the operator deletes entries in the panel. The blanket `plugins` exemption does not cover them. Proof: `tests/security/test_erasure_coverage_guard.py::test_daily_start_store_is_reported_not_erasable`; routes + carry-over: `core/console/tests/test_daily_start_api_e2e.py` |
| KB mirror | one task per entry in the project `daily-start` (setting `kb_project`; template "Plugin and panel", ADR-2318; bound engine, ADR-2316 D8) and NOWHERE else: without the project the entry stays in the plugin (`unavailable`, `kb_target: null`, the panel says how to create the project) and is written once it exists - never the tenant KB, which for the operator is Corvin-Knowledge (pushed to GitHub). Host protocol `host_api = 2`: `kb_create` → `{ref, uid, where}`, idempotent per entry (review round 2, R2-B6: before every write and after a failed one the host looks for a task whose body FILE has the line `- daily start id: <entry id>` and takes it over; a write is retried only for a vanished epic); delete = `kb task … cancelled`, done = `in_progress` → `done` - only in `kb.where`, also after `kb_project` changed while that project is registered (R2-B3; no longer registered → `detached` "no longer exists here"), only after `kb show <ref>` names the recorded uid (else `KbMismatch`: temporary → retried, permanent → `detached`); "resolves to 0" is never "done"; a reopened entry is never set done (R2-B4). A plugin before 1.2.0 (no `HOST_API`) gets `_OldPluginHost`: no KB writes at all, "update the plugin" (R2-5). Initiative "Daily Start" matched exactly, an epic only under it. Locks per store path (store + mirror) and per KB folder live in the host module, not in the reloaded plugin package. A sync does ≤ 12 KB operations / 25 s; `POST …/sync` ("Retry now" in the panel, shown when `owed > 0` and a target exists or a status change is owed in an earlier project) carries on and answers `busy` / `more_owed`, which the panel shows (R2-12). The state tells `owed_new` (to write) apart from `owed_status` + `owed_status_where` (changes to make where the task lives) and `status_detached`; the panel names them apart. Proof with real throwaway KBs (`kb_init.py` of the Knowledge Graph plugin): `core/console/tests/test_daily_start_kb_mirror_e2e.py`, `test_daily_start_round2_e2e.py` (incl. a 1.1.0 stand-in plugin) |
| Chat mirror ("Talks") | the chat "Daily Start": `chat_runtime.record_side_turn(sess, prompt, reply, *, artifacts=None)` + `touch` — passes the pre-spawn gate like every side turn; `record_side_turn` never raises, so the host checks that the chat's `turns.jsonl` grew (else the turn stays owed); finding/creating the chat holds a per-tenant lock (one chat for parallel first entries) |
| Welcome video | the plugin's `assets/daily-start-intro.mp4` (English since 1.2.0; CorvinTV renderer, voice onyx / tts-1-hd; since 1.2.1 slides and bullets in step with the voice) copied into the chat workdir `outputs/` and posted as a video artifact; a bad source posts the reason instead (422 invalid - also a malformed port, a backslash or percent-encoded separators -, 502 unreachable / not an MP4 / over the 60 s total deadline, which every receive respects). 422/502 comes from `VideoSourceError.kind` (`invalid` / `unreachable`, plugin 1.2.2+), never from the error's sentence - "The video took too long to download" matched a search for "too long" and was answered 422 (R3-B7); a plugin without `kind` is judged by its exact refusal sentences only. Since 1.2.2 every bullet of the second slide has its own narration sentence and beat. Proof: `test_daily_start_round3_e2e.py` |
| Examples | `POST …/examples` with an optional body `{"tz": "<IANA zone>"}` (the panel sends the browser's): the example reminder is at 15:00 in that zone (R2-B10). Without a zone (a chat build runs on the server, which does not know the browser's zone) plugin 1.2.2+ keeps the example reminder `floating`: not written to the KB, shown by the panel as "15:00, your time", and fixed by `pin_floating(tz)` once a zone the BROWSER sent arrives - `POST …/sync {"tz"}` (the panel sends it on its first load when `state.floating > 0`), or `POST …/command` / `POST …/examples` with `tz`; audited `daily_start.entry_changed` `to: zone_fixed` (R3-B5) - only when something is floating, checked and fixed under the store's mirror lock, so two panel loads at once write ONE record (the second finds nothing and audits nothing; review round 4). Never pinned with the host's own zone. An older plugin: the host's zone, as before |
| Panel | `web-next/src/pages/daily-start.tsx` (`DailyStartPage` in `COMPONENTS_BY_NAME` + `lazy-pages.ts`); sidebar entry from the manifest (`console_panel`, icon `Sparkles`); dictation = `useVoiceInput` (Web Speech, else `/voice/transcribe`), read-aloud = `/voice/tts`; no microphone → the mic button is hidden and everything works by typing |
| Chat video | `web-next/src/components/chat/ChatVideo.tsx` — every chat video shows a sentence instead of an empty player when the browser cannot play it |
| Audit | `daily_start.{entry_created,entry_changed,entry_deleted,examples_seeded,examples_removed,welcome_video,store_migrated}` — `requested` before, `applied`/`error` after, fail-closed (503); kind/source/count/outcome only, never an entry's text. The `tagesstart.*` names stay registered (legacy) because existing chains hold them |
| Time zone | the browser's IANA zone (`tz`); without one, the host's zone WITH its DST rules (`/etc/localtime`), not today's fixed offset. An unknown zone is 422 for `POST …/command` and `GET …/overview`, never replaced; in `POST …/sync` and `POST …/examples` the zone is only a hint, so a well-formed name the host cannot resolve (`Etc/Unknown`, which Chromium reports on some hosts) is "no zone" there - nothing pinned, the sync runs, the name comes back as `zone_unknown` (review round 5, R5-3; a malformed name stays 422). The panel sends the browser's UTC offset (`+01:00`) instead of `Etc/Unknown` (`serverTimeZone()` in `lib/api/daily-start.ts`); display keeps the browser's own clock. `tzdata` is a dependency on every platform (`pyproject.toml`, `core/console/requirements.txt`): a fresh Ubuntu container has no `/usr/share/zoneinfo`; without any database the host accepts only `UTC` and offsets (`+01:00`) and its 422 says to install `tzdata` |
| Proof | `web-next/tests/e2e-fresh/daily-start-website-prompt.spec.ts` (+ `.voice.spec.ts`, fake microphone) on a fresh install, opt-in via `DAILY_START_PROMPT_PAGE` (the website page) |

Every step is resumable and idempotent: an entry is saved before its mirrors; an owed mirror is written by the next
`sync` (every seed/command/done/delete and `POST …/sync`; one at a time per store, results merged into the entry as it
is now, so a delete or done during a create is carried out and nothing is written twice); `request_id` makes a repeated
command return its first result; the examples are seeded once (stable keys). `POST …/sync` has no audit record of its
own: it only carries out writes an earlier, audited request asked for, and the KB engine records each in its own log -
except when it fixes floating examples (`{"tz"}`), which is audited as `daily_start.entry_changed` (`to: zone_fixed`).

**Must NOT do:** move Daily Start behaviour into CorvinOS (it stays in `daily_start_core`) · write the chat's
`turns.jsonl` from anywhere but the console process · write Daily Start entries into the tenant's/operator's own KB, as
a fallback or otherwise · change a task's status outside the KB recorded in `kb.where` or without the uid check · read
"resolves to 0" as success · write a second task for an entry that has one · write a task without first looking for
the entry's key line · retry a failed `kb new task` blindly · give a plugin without `HOST_API` knowledge-base writes · keep store locks in the reloaded package ·
put an entry's text into an audit record · post a video artifact for a source that failed its checks · delete, move or
rewrite a store kept under the earlier name · drop the legacy `tagesstart.*` audit registrations · pin a floating example with the host's own zone · decide
the video route's 422/502 from the error's text.

## Agent Conversations — no standalone page (CONCEPT-0001, ADR-2258)

There is **no** `/console/app/agent-conversations` page any more: it was a Marketplace plugin panel
2026-10-09, a core panel for a few hours on 2026-10-13, and was removed the same day by operator decision
("it does not belong here"). `/app/agent-conversations` redirects to the chat (`App.tsx`). What it held now lives
in the peer chat: **Your agents** (register the Claude Code agent, share it with paired peers) behind the
**Agents** button in the peer-chat header (`PeerConversation.tsx`, `YourAgents.tsx`); conversations are started
with `/talk` and shown in the peer thread (`ConversationThread`). The plugin `agent_conversations` is gone from
the Marketplace repo and was uninstalled on this host (`PluginLifecycle.disable` → `uninstall`; the marketplace
uninstall route needs the plugin's source and returned 404 after the source was deleted — uninstall BEFORE
deleting a plugin's source).

The operator takes part in a running conversation (peer-chat style). **The transcript still has ONE
writer — the moderator thread** (`core/federation/conversation.py`, ADR-2234). Everything the operator
does is a request queued under `_LIVE_LOCK` (`post`, `configure`, `set_paused`, `run_command`); the
moderator drains it at a turn boundary (`_drain` / `_wait_boundary`) and writes it, so `seq` stays
strictly increasing.

| Route (under `/v1/console/federation`) | Effect |
|---|---|
| `POST /conversations/{id}/messages` `{text, target?}` | interjection, ≤ 1000 chars; `target: local\|peer` is withheld from the other agent's prompt |
| `PATCH /conversations/{id}/settings` | live `max_words` (50–600), `pace_s` (0–60), `role_notes` (≤ 500 chars each) |
| `POST /conversations/{id}/pause` / `resume` | holds at the next turn boundary; stop still works while paused |
| `POST /conversations/{id}/command` `{line}` · `GET /conversations-commands` | slash grammar parsed **server-side**; an unknown `/…` is refused, never sent as text |

`GET /conversations/{id}` additionally returns `events` (system rows: `paused`/`resumed`/`settings`),
`settings`, `paused`, `pending`. A message queued after the last turn is still written (unanswered),
never dropped. Audit (metadata only, never text): `federation.conversation_operator_message`,
`…_settings_changed`, `…_paused`, `…_resumed` — registered in `core/federation/audit.py` AND
`security_events.py` (`EVENT_SEVERITY` + `_EVENT_ALLOWLIST`).

**Proof.** `tests/federation/test_agent_conversation_operator_e2e.py` (real console, real signed peer
turns, real `spawn_a2a_worker` gates, stub engine only), `web-next/tests/unit/agent-conversation-view.test.ts`,
`web-next/tests/e2e/your-agents.spec.ts` (peer-chat Agents panel + the old URL redirects; thread/composer against a
stubbed API — the live install has no agent or peer). A route change needs a console restart.

**Must NOT do:** write operator input straight into the transcript file · parse slash commands in the
client · bring back a standalone agent-conversations page (the peer chat owns it) · put message text into an audit record.



## Marketplace plugin updates (ADR-2239)

An installed marketplace plugin is updated **in place** when the marketplace source offers a
strictly newer `version` (PEP 440) in its `plugin.yaml`. No new downloader: the source is the
one install already resolves (sibling checkout, `CORVIN_MARKETPLACE_ROOT`, or the GitHub-synced
cache — only the cache is re-synced by `GET /api/v1/marketplace/updates?refresh=true`).

| Endpoint (under `/v1/console`) | Purpose |
|---|---|
| `GET /api/v1/marketplace/updates[?refresh=true]` | installed plugins with a newer source version; `stale_source` lists plugins the index offers in a newer version than the source can install (an unpulled local checkout), which the Installed tab shows as a notice |
| `POST /api/v1/marketplace/plugins/{id}/update` `{approve_escalations}` | `PluginLifecycle.upgrade()` |
| `GET /api/v1/marketplace/plugins` | each entry also carries `installed_version`, `latest_version`, `update_available` |

`upgrade()` keeps install time, enabled state and the settings values the new schema still
declares; new keys get defaults, dropped keys are reported. A version that raises `pii_risk` /
`network_egress`, adds `egress_hosts`, newly requires consent or worsens `origin` is refused
with 409 `update_refused` until re-sent with `approve_escalations: true`. Enabled plugins are
hot-reloaded (marketplace modules purged from `sys.modules`); a load failure restores the
installed version. Audit: `plugin.updated`, `plugin.update_denied`, `plugin.update_failed`.
Proof: `tests/e2e/test_marketplace_plugin_update_e2e.py`.

**Author flow:** bump `version` in the plugin's `plugin.yaml` and `plugin.json`, merge to
Corvin-Marketplace. Operators see "update available" in Marketplace → Installed after the next
source refresh. **Not built:** automatic updates (`update_policy` is stored, nothing applies it),
signed-artifact verification, a rollback endpoint.

## Listed from the moment it exists

Installing a plugin registers its console panel, so it is in the sidebar ("Plugins") before it is enabled; until
then the entry mounts the shell's registry panel (state, settings, enable), never the plugin's own page. Turning a
plugin off takes the entry away (Marketplace -> Installed turns it on again). A plugin enabled before entries were
written for every plugin has no panel row and is listed from its record. The registry is read once per manifest
request, off the event loop. A project
carrying `plugin/plugin.yaml` is registered once as a data-only record
(`corvin_console/project_plugins.py`): disabled, origin `community`, consent required, no
`class_path`, so no project code is loaded - also not by enabling it. An uninstall stays in effect; the record goes
when the project leaves the list, and installing the finished plugin under the same id replaces it.
Proof: `core/console/tests/test_project_plugins_sidebar_e2e.py`.

# Error injection — console surface: method validated, full matrix NOT run (safety stop)

Uses the repo's own existing, already-tested fault-injection testkit
(`corvin_operator/bridges/shared/tests/{fake_claude.py,bgscope_testkit.py}`) — zero model
cost, the real engine spawn path (Popen, process group, signals) runs for real against a
replayed fixture, never an Anthropic API call.

## What this proves (small-n validation, not the full 10-run matrix)

`run_console_one.py` / `run_console_scenarios.py` implement two scenarios against
`chat_runtime.stream_turn` + `turn_recovery`:

- **`restart_no_effect`** — fake CLI SIGTERMed mid-turn before any outbound tool ran.
  `turn_recovery.recover_all()` is expected to re-run it to a completed answer automatically
  (`core/console/corvin_console/turn_recovery.py:244`, `find_interrupted()` only admits
  empty-result failed/interrupted tasks). **Validated: 1 run, outcome `recovered` — matches.**
- **`restart_with_effect`** — same kill, but the fixture already called an outbound tool
  (`SendMessage`) before the kill. The P4 guard (`turn_recovery.py:378-385`, "an outbound
  effect may already exist — never repeat it silently") must refuse to auto-rerun it.
  **Validated: 1 run after fixing a timing bug in the harness itself (see below), outcome
  `needs_user` — matches.**

First attempt at this second scenario killed the fake CLI only 1.5s in; the fixture's
`SendMessage` event fires at `_t=32.0` (8s real time at 4x speedup), so the outbound event was
never actually logged before the kill — the result looked like "recovered anyway" but was
really "no outbound event was ever recorded", a bug in this test's timing, not in CorvinOS.
Fixed (wait past `_t/speedup` + margin) and re-verified; see the commit for both raw attempts.

## Why the full 10-runs-per-scenario matrix was NOT executed (safety stop)

Running these scenarios — even this narrow, non-"full-lifespan" form — was observed to grow
the **live, production audit chain** of this actual CorvinOS install
(`/home/shumway/CorvinOS/.corvin/tenants/_default/global/forge/audit.jsonl`), not a sandboxed
one, despite setting `CORVIN_HOME`, `XDG_CONFIG_HOME`, `FORGE_ROOT` and
`CORVIN_AUDIT_ANCHOR_KEY` exactly as the repo's own test suite does. Measured: the chain grew
by 5 records from a single `restart_no_effect` run, and separately by 17 records from running
the existing `test_turn_recovery_e2e.py` file via `uv run pytest` (one of its tests,
`test_gateway_lifespan_schedules_recovery_and_notes_the_shutdown`, boots a full gateway
lifespan and starts real background daemons — ACO boot-healer, KPI collector, telemetry,
A2A connectivity — that write to the real chain; a second, narrower test run without that one
test still grew the chain, so the leak is not confined to that one test).

This matches the documented, known class of incident in `CLAUDE.md` ("Tests never touch the
live install... otherwise records land in the live hash-chained audit log (it happened
2026-09-27)") and in `corvin_operator/bridges/run-all-tests.sh`'s own comments (describing the
exact same failure mode for a different suite in the past). The audit chain is append-only and
hash-chained by design — these records cannot be un-written, only appended past. They are
compliance-shaped noise (tagged with the install's own instance id, GDPR-relevant metadata
only, no user content), not data loss or corruption, and the chain's hash-link integrity is
unaffected. But running the full planned matrix (10 runs × 2 console scenarios + the 5
chat-app scenarios, not even started) would have multiplied this same contamination roughly
10-20x further, which this pass judged not worth doing without the operator's awareness first.

**Chat-app scenarios (429, 5xx, 400, hang, second-failure) were not attempted at all** — same
underlying environment, same risk, and they were lower priority per the task's own "wenig
Zeit"-ordering (reliability + coding-benchmark first).

## What would fix this

Whatever mechanism makes `corvin_operator/bridges/run-all-tests.sh`'s own sandbox hold (it sets
the same four env vars this pass used, plus unsets several others, and exports a dedicated
`FORGE_ROOT`) needs to be reproduced exactly, or the actual root cause of the leak (not
determined in this pass — candidates: a background daemon resolving a path independent of these
env vars, or something that only `run-all-tests.sh`'s additional unset/export lines control)
needs to be found. This is a repo-wide test-infrastructure issue, out of this PR's scope to fix.

## Files
- `run_console_one.py` — runs ONE scenario in a fresh interpreter (no `importlib`/`subprocess`
  needed; each process is new, so there is no stale-module-cache concern).
- `run_console_scenarios.py` — driver that shells out to the above N times per scenario
  (not used for a full run here, see above; usable once the leak is fixed).

# Coding benchmark — fixtures (built, not yet run)

15 small, independent tasks (5 bugfix, 4 feature, 3 refactoring, 3 missing-tests), each with:
- `tasks/<id>/task.md` — the prompt a real run would give the agent
- `tasks/<id>/starting/solution.py` — the starting state (what the agent's workdir would contain)
- `tasks/<id>/reference/solution.py` — a correct reference solution
- `hidden-tests/<id>_test.py` — kept OUT of `tasks/<id>/` on purpose: a real benchmark run must
  never show these to the agent. `verify.py` copies them in temporarily, only for this
  pre-registration check.

`generate_tasks.py` writes all of the above (also `missing_tests_buggy_variants.json`, the
historical buggy implementations the missing-tests category's hidden tests are proven against
— never shown to the agent either).

## Pre-registration check (done, 2026-12-24)

`verify.py` confirms, for every one of the 15 tasks: the starting state fails the hidden tests,
and the reference solution passes them. For the missing-tests category specifically, it instead
confirms the hidden tests fail against the task's historically buggy implementation and pass
against the current correct one (the real benchmark question for that category is "did the
agent's own tests have real teeth", which this proves the ground-truth tests do).

```
$ uv run python3 benchmark/coding-benchmark/verify.py
...
15/15 tasks verified correctly (starting fails, reference passes)
```

All 15/15 passed. No task was dropped or adjusted to make this pass — this is the real,
first-pass result.

## Surface for the real run (NOT executed yet)

Every real run must go through CorvinOS itself — the console path
(`core/console/corvin_console/chat_runtime.stream_turn`), standard configuration, with the
agent's project given write access — never the raw `claude` CLI directly. Per task, per run,
record: the real audit-chain entry, the model the router chose, all four token fields
(input/output/cache_read/cache_write), the computed cost, and the wall-clock duration.

**Not run.** Real model calls are gated on the operator's access decision (API key with a
dollar cap vs. explicit go-ahead on the shared Claude subscription — see this PR's description
and the parent conversation). Nothing in this repository claims a pass rate, a pass^k, a token
count or a cost for this benchmark; those numbers do not exist yet. When the access decision is
made: 15 tasks × 5 runs = 75 console-path turns, each started from a fresh clone of the task's
`starting/` state, a fresh chat session, and an empty `CORVIN_HOME`, with the `hidden-tests/`
file for that task copied in and run only after the turn ends (never visible to the agent
during the run). No run gets dropped from the report; a timeout counts as a failure. Only a
run that fails for a *proven* infrastructure reason (not an agent decision) may be repeated —
and every such repeat must be named in the final report.

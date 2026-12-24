# Coding-benchmark + error-injection: blocked before any real-model spend

Two findings surfaced during setup, before a single real model call. Reporting
now rather than guessing past them.

## 1. This account is a Claude Max subscription, not an API key

`corvin_operator/bridges/shared/engine_detection.py::probe_claude_code()`:
`credential_source: 'subscription'`, `plan: 'max'` (read from `~/.claude/.credentials.json`'s
`subscriptionType` field — `EngineProbeResult.plan`, never a credential value itself).

Consequence: there is no dollar-metered API billing to cap against. Every real
`claude` subprocess this benchmark spawns draws on the SAME account's Max-plan
usage window as the parent session that is live right now. There is no API
exposed to this sandbox that reports "how much of the window is left" in real
time, so a hard $-based stop rule cannot be enforced the way it could for an
API key. I did not run the pilot's real-model turns given this — the
instruction was to stop early rather than risk the parent session's own
availability, and I have no reliable way to judge "early enough" from in here.

## 2. The documented retry/backoff behaviour lives in a DIFFERENT code path than the one named as "Standardkonfiguration"

The task's target surface is "coding agent in VS Code" / web console with an
attached, write-access project — that's `corvin_console.chat_runtime.stream_turn`
(confirmed: `routes/chat.py:1277` has IDE-specific logic gated on
`corvinos.ide.control`, i.e. the VS Code extension's chat goes through this same
console API).

`chat_runtime.py` has **no** 429/5xx retry, no backoff, no session-wipe-and-retry,
no hang-timeout-and-restart. Verified by reading the process-exit handling directly:
when the subprocess exits non-zero, `chat_runtime.py:9897-9900` does exactly this
and nothing else:
```python
if rc != 0 and not saw_any_event:
    stderr_bytes = await (proc.stderr.read() if proc.stderr else asyncio.sleep(0, b""))
    msg = (stderr_bytes or b"").decode("utf-8", errors="replace")[-400:]
    yield {"type": "error", "message": f"claude exited {rc}: {msg.strip() or 'no stderr'}"}
```
One `error` event, turn over. No retry counter, no `time.sleep`, no re-spawn.
Grepped the whole file for `retry`/`rate_limit`/`backoff`: the only "rate_limit_event"
handling there (`chat_runtime.py:9556-9558`) is the CLI's quota-window telemetry
(`rate_limit_windows.record`), unrelated to retrying a failed call.

The actual retry/backoff/session-reset logic matching `docs/reliability.html`'s
table — `is_transient_http_error`, `parse_retry_after_seconds`, the 8s default,
the one-retry cap, the session-corruption-vs-transient-HTTP distinction — is all
in `corvin_operator/bridges/shared/adapter.py:7660-7774`, which backs the chat
BRIDGES (Discord/Telegram/WhatsApp/Slack/email), not the console/VS Code path.

This means, as far as I verified: `reliability.html`'s failure table describes
real, real behaviour — but only for the bridge surface, not for the
"coding agent in VS Code" surface this whole docs effort is about. Either:
- the table needs a caveat naming which surface it describes, or
- the console path is missing retry logic the product intends it to have (a
  real gap, not a docs bug), or
- I'm wrong about which surface is "the" standard one and should drive the
  benchmark through the bridge adapter instead of the console API.

I did not pick one of these unilaterally — it changes both which code path
error-injection must target and whether `coding-agent-pages`' reliability
claims hold for the surface they're attached to.

## What IS ready, zero model spend so far

- The real, standard-configuration API to drive one turn, confirmed by reading
  the code (not guessed): `projects_service.adopt_project(tenant_id, path)` →
  `projects_service.set_settings(tenant_id, project_id, assistant_access="write",
  confirm=True)` (raises a freshly adopted project from its `DEFAULT_ACCESS =
  "read"` to `"write"` — `core/projects/manifest.py:29,31`) →
  `chat_runtime.create_session(tenant_id)` → `projects_service.attach_chat(tenant_id,
  project_id, sess.sid)` → `[ev async for ev in chat_runtime.stream_turn(sess, task_text)]`.
- A cost-free error-injection mechanism already exists in the repo and is reusable
  as-is: `corvin_operator/bridges/shared/tests/bgscope_testkit.py::fake_env()` +
  `fake_claude.py` substitute `CORVIN_CLAUDE_BIN` with a real subprocess that replays
  a scripted stream-json fixture — this is how CorvinOS's OWN test suite already
  exercises hang (`FAKE_CLAUDE_SILENT_S`), a surviving child process
  (`FAKE_CLAUDE_CHILD_PIDFILE`), and SIGTERM/SIGKILL handling, with the real spawn
  path (Popen, pipes) exercised and zero tokens spent. 429/5xx can very likely be
  simulated the same way once the right surface's actual error-detection trigger is
  confirmed (point 2 above has to resolve first, since the bridge and console read
  failure differently) — did not build further scenario fixtures on top of an
  unresolved question of which engine code they must exercise.

Nothing committed beyond this note and the empty benchmark/ directory skeleton
(no fabricated data, no placeholder numbers, per the brief).

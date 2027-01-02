# Workflow runtime — discovery and execution on every surface

One workflow document (`<tenant_home>/workflows/<wid>.awp.yaml`) is run by ONE engine,
`corvin_workflows.DAGRunner`, from four entry points. This page states what each surface
guarantees, so a large workflow (tens to hundreds of nodes) behaves the same everywhere.

## Discovery

| Surface | How it finds a workflow | Lists |
|---|---|---|
| Console (`/v1/console/workflows`) | `<wid>.meta.json` + `<wid>.awp.yaml`; a YAML without a meta file is listed too (`meta_missing: true`) and gets a meta on first access | tenant workflows |
| CLI (`python -m corvin_workflows`) | literal path → `<tenant_home>/workflows/<name>.awp.yaml` (tenant = `CORVIN_TENANT_ID`, else `_default`) → bundled examples | `list` prints the tenant's workflows first (by id = file stem), then the bundled examples |
| MCP (`workflow_run`) | `<tenant_home>/workflows/<workflow_id>.awp.yaml` | — |
| Scheduler | runs `corvin_workflows run <wid>` with `CORVIN_TENANT_ID` = the schedule's `tenant_id` | — |

An invalid tenant id on the CLI is an error, never a silent fall back to the bundled examples;
"not found" names every directory searched.

## Chat binding (`chat_id: auto`)

`ask_human`, `answer` and `deliver` with `chat_id: auto` resolve to the run's trigger chat
(`state.__trigger_chat_id__`). It is set from `CORVIN_CHANNEL_ID` (`<bridge>:<chat>`) by the MCP
server (the chat that called the tool), by the CLI, and by the scheduler (the schedule's chat);
`DAGRunner(trigger_chat_id=...)` / `resume_workflow(trigger_chat_id=...)` carry it, and a
checkpoint keeps it across a pause. The console needs none: an unresolved `ask_human` pauses for
the console operator. Until 2026-12-04 nothing set it, so `auto` failed on every non-console path.

## What a step may use (`resources`)

A step has no shell, no host files and no tool it does not declare. `agent` and `fan_out` steps declare
`resources: [...]` (table: `corvin_workflows/node_resources.py::RESOURCES`, which also feeds the designer prompt):

| Resource | Tools | Private data |
|---|---|---|
| `web` | WebSearch, WebFetch | no |
| `data` | `datasource_query` (read-only, registered sources) | yes |
| `knowledge` | `rag_query` | yes |
| `artifacts` | artifact list / search / get | yes |
| `storage` | `assistant.files`, `assistant.sheet` | yes |
| `forge` | `forge_tool`, `forge_exec` (sandbox: no network, files only under `/tmp`); runs only tools the step created itself or was granted by name, never replaces one | no |
| `skills` | `skill_list`, `skill_get`, `skill_create` (persona `assistant`: task/session scope) | yes |

`tools:` (connectors, console runs only), `forge_tools:` and `skills:` (bodies in the prompt) work the same way.

- The tools come from the forge / skill-forge MCP servers, so licence, classification, tenant and audit gates
  apply. `mcp_filter.py` lists and forwards only the granted tools, whatever the operator's CLI settings allow.
- Validator rule **R12**: unknown names and other node types are refused, and a `web` step may not read private
  data itself or through any upstream step (it could leave the machine in a URL).
- The CLI gets a closed list of built-in tools (`--tools`) and `--permission-mode dontAsk`. A deny-list is not enough:
  an operator's `defaultMode: bypassPermissions` approved every tool it did not name (RemoteTrigger, CronCreate, …).
- R12 counts connectors, `forge_tools:`, `skills:` and `peer_agent` as private too. Workflow inputs and a human's reply
  are not covered: the operator typed them into this run.
- A step that carries the key `resources` (also `[]`) runs on the DAG engine (default model `sonnet`, 300 s). A missing server or
  connector fails the step; it never runs with less than it asked for.
- An `agent` / `fan_out` step that answers `{"status": "blocked", "reason": …}` is `node_failed`. This is the
  model's own report, not a proof that a `complete` step did its job.
- The design chat appends the server's list of the access a generated draft asks for.

## What a step promises (`returns`)

`returns: [field, ...]` on `agent` and `fan_out` is the step's output contract: a reply without a promised field (missing,
null or empty text) fails the step. Rule **R13** refuses a selector into a field the step does not promise. YAML without
`returns` keeps working: `<step>.output` reads the reply's only field or the whole object, and an older `fan_out` splits text by line.

`deliver` sends the upstream step's text (`output`, `text`, `report`, `message`, `summary`, its only text field, or the
object as JSON; a delegation loop's result, never its protocol). Nothing to send, or no chat to send to, fails the step. Only a run started
in the console completes with `delivered: false` and shows the text, because the operator is its reader.

## The `fetch` step (`fetch.py`)

Reads public web data without a model: `url` (https, host written out, placeholders `{item}` / `{input.name}`),
optional `items_from` (one request per entry, up to 600, six at a time), `format: json|text`, `select` (dotted paths
kept from a JSON answer). A single fetch returns the selected fields or `data` / `text`; a batch returns `rows`,
`count`, `failed`. More than 20 % failed requests fail the step. No model, no cookies, no credentials.

- **Deny by default.** Only hosts on the tenant's allowlist (`global/workflows/fetch_hosts.json`, changed only by
  `PUT /v1/console/workflow-fetch-hosts` - in the editor: Ready → Web access - each change audited). The L35 egress
  policy is asked too, so `forbidden_hosts` always wins.
- Every resolved address must be public (NAT64 is judged by the address inside); the connection is pinned to it; each
  redirect is judged like a new request. 60 s per request, 10 minutes per step, 3 MB per answer, 40 MB per step.
- **R12:** like `web`, it may not follow private data. Workflow inputs and a human's reply are not covered; in a run
  started from a chat they may carry that person's data to an allowed host.
- A model prompt gets an excerpt of fetched data (`_fit_state`); code steps read all of it.
- A trial run (Verify) really reads, ten entries of a list. A host that is not allowed ends the verification with that
  reason. The synthetic check requests nothing.

## Verify: trial run, reviewers, repairs (`decoder.py`)

`POST /v1/console/workflows/{wid}/verify` (also `GET` for progress and `POST …/verify/cancel`; the Ready tab) runs up to
four rounds (at most five). Each round stops at the first stage that finds something:

1. **static** - the validator, a channel the user never named, a connector or data source that is not there, a code step
   without a sandbox, an agent step without `returns`.
2. **trial** - a REAL run through `DAGRunner`: `fan_out` takes three items, sending and human answers are simulated, created
   tools live in a throwaway registry. Steps with connectors, `storage`, `skills`, `forge_tools` or `peer_agent`, and
   everything behind them, are not executed and are reported as `unproven`, like a branch that was not taken.
3. **review** - four separate model calls (feasibility, truth, intent, effects). A finding counts only with the id of a step and a
   quote that really occurs. Before its approval counts, each reviewer must find a defect planted in a copy.

Only blocking findings go back to the designer, which changes the draft or answers `GAP: …` when an ability is missing. A
proven repair is applied (the version before is kept); an unproven one is only proposed. The file is never
touched when it was edited meanwhile. The result is bound to the YAML's hash. A proven trial also stores its replies as the
acceptance case, unless the operator has one, so the free synthetic check replays real outputs.

Limits: it costs several model calls; reviewers are the same model family as the builder; web facts are checked for
consistency, not for truth; `verified` with `unproven` steps says nothing about those steps. Real-CLI tests:
`CORVIN_E2E_REAL_CLAUDE=1 pytest core/workflows/tests/test_decoder.py core/workflows/tests/test_node_resources.py --timeout=900`.

## Scheduled runs

The bridge runs a scheduled workflow in its own thread (at most two at once, 30 minutes each), so messages are answered
meanwhile. `overrun`: `skip` drops a fire while the previous run is going, `queue` starts it afterwards, `parallel` at once.
A run cut off by a restart is named in its chat and not started again, because it may have sent something already.

## Execution invariants

- Every node reaches exactly ONE terminal event per run (`node_completed` / `node_failed` /
  `node_skipped`). A resume does not report nodes again that were skipped, completed or failed
  before the pause; the resumed `RunResult.nodes` still covers the whole run, so a budget-exhausted
  loop before the pause still makes the run `partial`.
- An engine-calling node sees only the state of its ancestors (transitive `depends_on`) plus the
  internal `__*__` keys, so a prompt grows with the node's own inputs, not with the graph size.
- Stop is honoured between nodes and inside `fan_out` items and `delegation_loop` iterations, on
  both console executors.
- A node depending on mutually exclusive branches of a route must be a `merge`; the validator
  refuses any other type (it could never run).

## Console HTTP behaviour

- `POST /workflows/{wid}/runs`: the run's `running` record is written together with the
  concurrency count under one per-tenant lock (`_claim_run_slot`, record `reserved: true` until
  the stream starts; a reservation older than 120 s stops counting). A start refused by a later
  gate removes its record again.
- Both executors send `: keep-alive` SSE comments every 15 s while a node runs and write
  `heartbeat_at`, so proxies keep long streams and a long run keeps its slot.
- `POST /runs/{rid}/cancel` stops a run before its next node on both executors (the running node
  finishes); it answers 409 when no executor in this process owns the run.
- `POST /runs/{rid}/resume` waits at most 5 s: it answers the final/paused status when the resumed
  part is that short, else `{"status": "running"}` — the run's SSE stream (open across the pause)
  and `GET /runs/{rid}` deliver the rest. Refusals (404/409/410/403) stay synchronous.
- A YAML that is not a mapping, or whose `orchestration` is not a mapping, is refused with 400.
- An imported workflow's collision id (`<base>_<n>`) is truncated to the 64-character id rule.
- Meta writes go through `_mutate_meta` under the YAML lock (no lost updates of acceptance cases
  or ready overrides).

## Concurrency and metering (`workflows_concurrent`, `compute_units_per_day`)

- Console, MCP run and MCP resume count against one cap; a console run with no sign of life for
  2 h (`started_at`/`heartbeat_at`) holds no slot on either side.
- MCP `workflow_resume` takes a slot for the life of the resumed run, and checks that the run is
  paused BEFORE charging a compute unit; the CLI `resume` does the same check first.
- CLI and scheduled runs write their records to the tenant audit chain (`workflow.*`), like the
  console and MCP runs.

## Known limits

- An MCP run lives on a thread of the per-turn tool server: a run longer than the turn stops
  unfinished (the timeout envelope says so). Long workflows belong in the console or the scheduler.
- The scheduler runs a workflow synchronously in the adapter loop with a 120 s timeout.

## Tests

`core/console/tests/test_workflow_large_graph_e2e.py` (fixture `large_workflow_fixture.py`): a
28-node workflow (fan-out, six parallel agents, code reduction, merges, both route modes with
two-deep dead branches, a contained `fail_branch`, `ask_human` pause + resume, `answer`, `deliver`)
through the console (HTTP + SSE), the CLI (subprocess) and the MCP server (stdio JSON-RPC), a
122-node engine-free graph through the console, and a scheduled run for a non-default tenant.
Agent nodes spawn a real `claude` subprocess; the recording shim `dag_adv_shim` answers.

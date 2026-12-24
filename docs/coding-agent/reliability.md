# Reliability and recovery

CorvinOS runs on your computer, so there is no hosted service with an uptime figure. This page describes how it handles errors, how you can reproduce a build and how consistent the results are.

## When a request fails

What happens depends on where you use CorvinOS.

### VS Code, PyCharm and the web console

The chat runs on Claude Code, and Claude Code handles provider errors itself. CorvinOS adds recovery after a restart.

| Failure | What happens | Handled by |
|---|---|---|
| Temporary rate limit (429), overload or server error | Retried with growing pauses, up to 10 times by default | Claude Code |
| Connection drops before the answer starts | The request is sent again | Claude Code |
| Connection drops after text or a tool call has completed | The partial result is kept. The request is not repeated, so no command runs twice | Claude Code |
| Conversation too long | Claude Code shortens the output limit or compacts the conversation | Claude Code |
| CorvinOS restarts during a turn | The request runs again after the start, at most twice | CorvinOS |
| Restart after the agent has already sent something, such as a message or a push | It is not repeated automatically. You decide | CorvinOS |
| Claude Code ends with an error and no answer | You see the error. CorvinOS does not try again by itself | CorvinOS |

The number of retries is set with `CLAUDE_CODE_MAX_RETRIES`. See the [Claude Code error reference](https://code.claude.com/docs/en/errors). CorvinOS does not set or read this variable itself; it is Claude Code's own behavior.

### Chat apps

For Discord, Slack, Microsoft Teams, Telegram, WhatsApp, Signal and email, CorvinOS adds its own layer:

| Failure | What CorvinOS does |
|---|---|
| Rate limit (429) | Waits as long as the provider asks, between 5 and 120 seconds (8 by default), then retries once and keeps the session |
| Provider error (5xx) or lost connection | Retries once and keeps the session |
| Broken session (400) | Starts a fresh session and retries once |
| No output for 300 seconds | Stops the process, resets the session and retries once |
| Context too long | Retries once with a larger model |
| Second failure | Shows you the error |

**Known limit:** in chat apps, a retry runs the whole request again. A command that finished before the connection was lost can therefore run twice.

## When a result is not good enough

In delegated work, the manager agent scores each round. If the score misses the target, it plans another round with the previous results. The run stops at its limits instead of continuing forever. See the [default limits](coding-agent.md#large-tasks).

## Updates and rollback

`update.sh` and `update.ps1` rebuild CorvinOS and check that the new version is really being served. If the check fails, they restore the previous version.

| Exit code | Meaning |
|---|---|
| 0 | Updated and verified |
| 1 | Failed, previous version restored |
| 2 | Failed, and the rollback failed too |
| 3 | Another installation or update is running |

To return to an earlier version:

```bash
git checkout <tag-or-commit>
sh update.sh --rebuild-only
```

## Health check and repair

```bash
./install.sh --check    # read-only: 0 healthy, 1 problems, 2 undecided
./install.sh --repair   # rebuilds what is unhealthy, keeps your data
```

## Reproducible builds

The same commit produces the same files. On 24 December 2026 we built CorvinOS twice from commit `892a4b1`, in two separate clones at different paths:

| Result | Files | First and second build |
|---|---|---|
| Web console | 137 | Byte-identical |
| Python wheel | 1 | Byte-identical |

SHA-256 of `corvinos-2.0.0-py3-none-any.whl`: `443c0b7204a859cf379cb5bf07ef34d14f0f88c0a189ac6d6818c6d1f817de8a`

Environment: Linux x86_64, Python 3.13.18, Node.js 22.24.0, uv 0.11.32. We have not tested other platforms or tool versions, where the hash may differ. Check it yourself:

```bash
git clone https://github.com/CorvinLabs/CorvinOS.git
cd CorvinOS
scripts/repro/verify_reproducible_build.sh
```

**Pinned dependencies.** On Linux, macOS and Windows, the installer and the updater take the Python versions from `uv.lock`. If the lock file cannot be read, they say so and install the newest matching versions. A real Windows install on a clean GitHub Actions runner checks that every installed package pinned in `uv.lock` has the pinned version (`tests/e2e/verify_windows_uv_lock.ps1`, run by the `Tier-3/4 Real Windows Install` CI job on every push to `main`). [See the current runs](https://github.com/CorvinLabs/CorvinOS/actions).

## Consistent results

**Model routing is deterministic for a fixed configuration.** We ran 15 fixed prompts in 50 fresh processes, each with a different hash seed. All 750 decisions matched between runs, and the router used three different models. Your settings, pinned models and the length of the chat also influence the choice.

```bash
uv sync --frozen --no-install-project
.venv/bin/python scripts/repro/verify_routing_determinism.py --runs 50
```

**Answers from the language model vary.** We therefore report pass^k: the share of tasks in which every one of k repetitions met the goal. One bad run fails the whole task.

| Condition | Tasks | Runs that met the goal | pass^4 |
|---|---|---|---|
| Full context | 20 | 78 of 80 | 19 of 20 |
| Context without the needed fact | 20 | 78 of 80 | 18 of 20 |
| No context | 20 | 79 of 80 | 19 of 20 |

The goal: answer correctly if the full context contains the fact, and otherwise do not invent an answer. Saying "I don't know" meets the goal when the fact is missing. The runs used Claude Haiku 4.5 without tools on 5 September 2026. They measure answers to questions, not coding tasks.

```bash
python3 scripts/repro/consistency_report.py
```

[Method and limits](https://github.com/CorvinLabs/CorvinOS/blob/main/benchmark/savings-vs-hallucination/FINDINGS.md) · [Raw data](https://github.com/CorvinLabs/CorvinOS/tree/main/benchmark/savings-vs-hallucination/results) · [Build and routing results](https://github.com/CorvinLabs/CorvinOS/tree/main/benchmark/reproducibility)

## Tests

The repository contains more than 2,700 Python test files. GitHub Actions runs tests on pushes and pull requests to `main`, and end-to-end tests every night. A weekly run repeats the build and routing checks from this page. [See the current runs](https://github.com/CorvinLabs/CorvinOS/actions).

## Model costs

On the maintainer's installation, routed turns cost 24 to 34 % less than the same tokens on Opus 5.5. This is one installation, and delegated workers are not included. [Method and limits](https://github.com/CorvinLabs/CorvinOS/blob/main/docs/overview/token-savings.md)

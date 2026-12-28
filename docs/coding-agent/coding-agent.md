# Coding agent guide

CorvinOS is an open-source, self-hosted AI coding agent. It runs Claude Code on your computer and adds project memory, model routing, guardrails and an audit log. You use it in VS Code, in PyCharm or in the browser console.

## Get started in VS Code

1. Install [CorvinOS from the Visual Studio Marketplace](https://marketplace.visualstudio.com/items?itemName=corvinos.corvinos-chat). You need VS Code 1.106 or newer, git and a Claude account.
2. Wait for the setup. The extension installs and starts CorvinOS on your computer and shows each step.
3. Open a folder and choose **Set up project**. This adds a knowledge base, tasks and rules for the agent. Your existing files stay as they are.
4. Give the agent write access to the project if it should change files. Without it, the project is read-only for the agent.

## What the agent can do

| Capability | How it works |
|---|---|
| Read code | Uses your active file, selection, open editors and project knowledge |
| Edit files | Changes files in projects with write access and shows each edit as a diff |
| Run commands and tests | Runs shell commands through Claude Code |
| Commit | Commits its finished changes in an attached project with write access. It is instructed never to push |
| Use tools | Calls MCP servers and tools that it creates during a task |
| Delegate | Splits a large task between parallel workers |
| Steer the editor | Runs editor actions in VS Code. The extension asks you before changes and commands |

## Example requests

- "Find out why this test fails only sometimes, then fix the cause."
- "Add pagination to the orders endpoint and write tests for the edge cases."
- "Rename this module across the project and run the test suite."
- "Which decision explains this line? Does it still hold?"
- "Draft a pull request description from the current diff."

## How a coding turn runs

1. **Check.** The request passes the acceptable-use rules, the data-class check and the network check.
2. **Prepare.** CorvinOS adds the project context and the relevant history.
3. **Route.** It picks a model: Haiku for simple turns, Sonnet for everyday work, Opus for hard problems. A model you pin always wins.
4. **Work.** Claude Code reads, edits and runs commands. A guard checks each write and shell command for protected paths.
5. **Record.** The answer, the model and the token counts go into the history and the audit log.

## Large tasks

For delegated work, a manager agent plans subtasks, starts workers, scores their results and decides whether another round is needed. The run ends when the result passes, or when a limit is reached.

| Limit | Default |
|---|---|
| Rounds | 100 |
| Workers in total | 64 |
| Workers per round | 6 |
| Delegation depth | 4 |
| Run time | 24 hours |
| Tokens | No limit unless you set one |

Set a token limit before you start a long run.

## Memory

Every chat turn is saved outside the model's context window. After a reset or a compaction, the agent starts again from that history. Decisions, plans and tasks live in the project's knowledge base, and you can open them from the code they affect.

## Questions and answers

**Is CorvinOS a replacement for Claude Code?** No. Claude Code does the coding work. CorvinOS runs it and adds memory, model routing, guardrails and an audit log. You use your existing Claude Code sign-in.

**Does my code leave my computer?** CorvinOS runs on your computer. The parts of your code that a request needs go to the model provider you choose, as with any agent that uses a hosted model.

**Can the agent change files without asking?** A project is read-only for the agent until you give it write access. After that it edits without asking each time, and you review the diffs. See [Permissions and safety](permissions-and-safety.md).

**What does it cost?** The Community edition is free and open source under Apache-2.0. You pay your model provider separately.

## Next

- [Permissions and safety](permissions-and-safety.md)
- [Reliability and recovery](reliability.md)
- [Integrations and model providers](integrations.md)

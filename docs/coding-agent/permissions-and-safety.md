# Permissions and safety

This page explains what the coding agent may do by default, what stops it, and what you should set up yourself.

## Default permissions

| Area | Default | How to change it |
|---|---|---|
| Attached project | Read-only | Give the assistant write access in the project settings |
| The chat's own working folder | Read and write | Not applicable |
| Tool approval in the web console and in chat apps | No prompt for each action | Set a stricter permission mode |
| Editor actions in VS Code | The extension asks before changes and commands | `corvinos.ide.control` |
| Network access for tools the agent creates | Blocked, except for the browser and research personas | Set it per persona in the policy |

**Important:** once the agent has write access, it edits files and runs commands without asking each time. It runs as your operating system user, so it can reach what you can reach. For untrusted code, run CorvinOS in a container or virtual machine, or under a separate user account.

## Stricter permission modes

For the web console, set `spec.web_chat.permission_mode` in the tenant configuration. For chat apps, set `permission_mode` in the chat profile.

| Mode | Effect |
|---|---|
| `plan` | The agent plans and does not make changes |
| `default` | Actions that need approval are not approved automatically |
| `acceptEdits` | File edits are allowed, other actions still need approval |
| `bypassPermissions` | No approval prompts. This is the default behavior |

The web console has no approval dialog. In `default`, `plan` and `acceptEdits`, an action that needs approval can therefore wait without an answer. Allow the tools you need in advance.

## What is checked

- **Acceptable use.** Every request is checked before the engine starts. If the check fails with an error, the request is refused.
- **Data class.** The class of the data decides which engines may see it.
- **Network.** Connections made by CorvinOS to model providers are checked against an allowlist.
- **Protected files.** A guard blocks writes to the audit log, the secret vault, policies and the guard itself. It inspects file edits and shell commands. It is a safeguard against accidental writes, not a sandbox.
- **Runtime tools.** Tools the agent creates have a fixed input schema and run in a sandbox with Bubblewrap or Docker. If neither is installed, they run without file system isolation and CorvinOS logs a warning. Set `forge.require_sandbox=true` to have the self-test report this as critical.

## Audit log

Each tenant has one hash-chained log. Every entry contains the hash of the one before it, so later changes are detectable. CorvinOS checks the chain at startup and does not start if the check fails.

Check it yourself:

```bash
corvinos audit verify
```

The log shows that recorded entries were not altered. Some internal events are not recorded yet.

## Undo changes

- **Code:** changes in a project are ordinary git changes. Review the diff, then use `git restore` or `git revert`.
- **CorvinOS updates:** a failed update is rolled back automatically. See [Reliability and recovery](reliability.md).
- **Commands:** effects outside the project, such as a database change, cannot be undone by CorvinOS.

## Report a vulnerability

Write to security@corvinlabs.com. Please do not open a public issue.

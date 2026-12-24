# Integrations and model providers

CorvinOS supports two open agent standards: **MCP** for tools and **A2A-style signed messages** between CorvinOS instances. It also ships with 38 built-in connections, listed below.

## Coding engines (4)

| Engine | Main chat | Delegated work |
|---|---|---|
| Claude Code | Yes, default | Yes |
| OpenCode | Yes | Yes |
| Codex CLI | No | Yes |
| GitHub Copilot CLI | No | Yes |

The chat in VS Code runs on Claude Code.

## Model providers (7)

Use your own account or key. Keys stay in your local configuration.

| Provider | Sign-in | Claude Code | OpenCode | Codex CLI |
|---|---|---|---|---|
| Anthropic | Claude sign-in or `ANTHROPIC_API_KEY` | Yes | Yes | No |
| OpenAI | `OPENAI_API_KEY` | No | Yes | Yes |
| OpenRouter | `OPENROUTER_API_KEY` | Yes, through a local proxy | Yes | No |
| Ollama Cloud | `OLLAMA_API_KEY` | Yes, through a local proxy | Yes | No |
| Amazon Bedrock | AWS credentials | Yes | No | No |
| Google Vertex AI | Google credentials | Yes | No | No |
| Microsoft Foundry | Azure credentials | Yes | No | No |

## Editors (2)

- [VS Code](https://marketplace.visualstudio.com/items?itemName=corvinos.corvinos-chat)
- [PyCharm](https://plugins.jetbrains.com/plugin/37325-corvinos)

## Chat apps (7)

Discord, Slack, Microsoft Teams, Telegram, WhatsApp, Signal and email.

## Data sources (12)

PostgreSQL, MySQL, Snowflake, BigQuery, Redshift, Delta Lake, S3 (CSV), S3 (Parquet), Google Cloud Storage (Parquet), Azure Blob Storage, Kafka (batch) and HTTP REST APIs. Local files are supported too.

## MCP servers (6)

GitHub, Brave Search, Fetch, Filesystem, SQLite and Corvin Batch are ready to install in the console. You can add any other MCP server there.

## Tools created during a task

If a tool is missing, the agent can create one. It becomes available as an MCP tool in the same turn. See [Permissions and safety](permissions-and-safety.md) for the sandbox.

## Agent-to-agent

Two CorvinOS instances can pair and exchange tasks as signed messages (HMAC-SHA256) with replay protection. A2A requires a member license. Running work for another instance is off by default.

## Plugins

Browse the [Corvin Marketplace repository](https://github.com/CorvinLabs/Corvin-Marketplace) for plugins, or create your own:

```bash
corvin plugin types
corvin plugin new summary_provider com.example.my-summary
corvin plugin check ./com.example.my-summary
```

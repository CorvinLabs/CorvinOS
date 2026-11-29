# Messengers — talk to CorvinOS from Discord, WhatsApp, Telegram, Teams and more

CorvinOS reaches you where you already chat. Every messenger is a **bridge**: a small
daemon that receives your message, hands it to the same CorvinOS core (the adapter,
which runs Claude Code with all gates, memory and audit), and sends the answer back —
as text and, where the messenger supports it, as a voice note.

All bridges share **one command set** (below), one whitelist model and one audit trail.
What differs per messenger is only how you connect it.

> Set-up walkthrough for every bridge: [Bridge setup guide](../bridge-setup.md)
> (Console UI → *Channels*, or `bridge_manager` on the command line).

---

## Supported messengers

| Messenger | Connects via | Credentials in `settings.json` | Native slash menu |
|---|---|---|---|
| **Discord** | Bot account (discord.js) | `discord_token` | Yes — commands are registered with Discord and appear in the `/` picker |
| **WhatsApp** | Your own account as a *linked device* (Baileys); first start prints a QR code to scan | none (QR pairing) | No — type the command as a message |
| **Telegram** | Bot from @BotFather | `telegram_token` | Commands typed as messages |
| **Signal** | A `signal-cli` REST API you run | `signal_number`, `signal_api_url` | Commands typed as messages |
| **Slack** | Slack app in Socket Mode | `slack_bot_token`, `slack_app_token` | Commands typed as messages |
| **Microsoft Teams** | Azure Bot (Bot Framework) posting to the bridge's `/api/messages` endpoint | `microsoft_app_id`, `microsoft_app_password`, `microsoft_app_tenant` | Commands typed as messages; answers use Adaptive Cards |
| **E-mail** | IMAP inbox + SMTP replies | `imap_*`, `smtp_*`, `from_address` | Commands in the message body |
| **Web chat** | The Corvin Console (`/console/app/chat`) | none (local login) | Console slash commands |

Every bridge also has these common settings:

- `whitelist` — who may talk to the bot (unknown senders are ignored).
- `read_only` — answer, but never act.
- `rate_limit_per_hour` — per-sender message cap.
- `pin` — optional PIN for owner-only actions.

Each bridge ships a `settings.json.example` in `corvin_operator/bridges/<name>/`;
copy it to `settings.json` (never commit the real one).

### Discord

1. Create a bot in the Discord Developer Portal, enable the *Message Content* intent,
   and invite it to your server.
2. Put the token into `discord_token` and add your user id to `whitelist`.
3. Start the bridge (Console → Channels, or `bridge_manager`). On start the bot
   registers its slash commands, so typing `/` in Discord shows them with
   descriptions — e.g. `/btw`, `/stop`, `/new`, `/status`, `/voice-on`.

### WhatsApp

1. Start the bridge once in a terminal; it prints a **QR code**.
2. On your phone: WhatsApp → *Linked devices* → scan the code.
3. Messages you send to yourself / allowed chats (`enabled_chats`) reach CorvinOS.
   Voice notes are transcribed; answers can come back as voice notes
   (`always_voice`, `voice_threshold_chars`).

### Telegram

Create a bot with @BotFather, put its token into `telegram_token`, add your user id to
`whitelist`, start the bridge, and write to the bot.

### Signal

Run a `signal-cli` REST API (e.g. the `bbernhard/signal-cli-rest-api` container) with a
registered number, then set `signal_number` and `signal_api_url`.

### Slack

Create a Slack app with **Socket Mode** enabled, give it a bot token (`xoxb-…`,
`slack_bot_token`) and an app-level token (`xapp-…`, `slack_app_token`), install it to
your workspace, and invite the bot to a channel or DM it.

### Microsoft Teams

How it works: Teams talks to CorvinOS through an **Azure Bot** (Bot Framework).
Microsoft delivers each message as an HTTPS POST to the bridge's endpoint
`/api/messages` (HTTP port `TEAMS_HTTP_PORT`, default **3978**); the bridge answers in the
same conversation and renders structured replies as **Adaptive Cards**.

1. In Azure, create an *Azure Bot* resource and note the **App ID**, a **client secret**
   and your **tenant id** → `microsoft_app_id`, `microsoft_app_password`,
   `microsoft_app_tenant`.
2. Set the bot's *messaging endpoint* to a public HTTPS URL that forwards to
   `http://<host>:3978/api/messages` (reverse proxy or tunnel).
3. Enable the **Microsoft Teams** channel on the Azure Bot and add the bot to Teams
   (personal chat, group chat or a team channel).
4. Add the Teams user ids that may use it to `whitelist`.

In a team channel, mention the bot (`@Corvin …`) so Teams forwards the message; in a
personal chat you just type. Commands are typed as messages (e.g. `/status`).

### E-mail

Point `imap_*` at the inbox CorvinOS should read and `smtp_*` at the server it replies
through. Only senders on the `whitelist` (with passing authentication results) are
answered.

---

## Commands (all messengers)

Type a command as a message (Discord also offers them in its `/` menu). Most have a
German alias.

### Everyday

| Command | What it does |
|---|---|
| `/help` (`/hilfe`, `/?`) | Show the help text |
| `/welcome` (`/start`, `/hi`) | Welcome and first steps |
| `/new` (`/clear`, `/reset`) | Start a fresh conversation (your history stays recorded) |
| `/status` | What CorvinOS is doing right now |
| `/btw <note>` | Add a note to the task that is already running, without starting a new one |
| `/stop` (`/cancel`, `/abbruch`, `/halt`) | Stop the running task |
| `/task <instruction>` | Run an instruction as a background task |
| `/skills` (`/was`) | What CorvinOS can do |
| `/whoami` (`/wer`) | Your role and persona |
| `/personas` (`/rollen`), `/persona <name>` | List / switch personas |
| `/lang <de\|en>` | Answer language |
| `/settings` (`/einstellungen`), `/profile` | Your settings and profile |

### Voice

| Command | What it does |
|---|---|
| `/voice-on`, `/voice-off`, `/voice-auto` | Answer with a voice note always / never / when long |
| `/voice-full`, `/voice-summary` | Speak the whole answer or a summary |
| `/voice-status`, `/voice-lang` | Show voice mode / set the spoken language |
| `/voice-user-show`, `/voice-user-set`, `/voice-user-clear`, `/voice-user-preview` | Your personal voice settings |

### Memory, workflows, engines

| Command | What it does |
|---|---|
| `/memory`, `/vault` | Your saved memory / secrets vault (owner) |
| `/workflow`, `/workflows`, `/schedule` | Run and schedule workflows |
| `/engine` | Which AI engine answers |
| `/goal`, `/objective`, `/objectives` | Set and review goals |
| `/a2a <peer> <instruction>`, `/a2a-label` | Send a task to a paired CorvinOS instance (member licence) |
| `/plugin-builder` | Build a plugin step by step |

### Groups and people (owner)

| Command | What it does |
|---|---|
| `/on` (`/open`), `/off` (`/close`) | Open / close the bot in a group chat |
| `/invite`, `/uninvite`, `/kick`, `/who` | Manage who may talk to the bot |
| `/join`, `/pass`, `/leave` | Join a session, opt out, leave (AI disclosure and opt-out — always available) |
| `/role`, `/roles`, `/grant`, `/revoke`, `/quota` | Roles and quotas |
| `/consent`, `/privacy` (`/datenschutz`) | Consent and privacy information |
| `/audit`, `/proposals`, `/decision` | Audit trail and decisions |

### Advanced (owner)

`/debug`, `/all`, `/auth-up`, `/auth-down`, `/auth-status`, `/dialectic-*`, `/ldd-*`,
`/ps`, `/kill`, `/nice`, `/signal`, `/pipe(s)`, `/services`, `/budget`, `/tools`,
`/agents`, `/proactive`.

Who may run what is enforced in the bridge, not by the messenger: guests can reach only
help, disclosure, opt-out and their own information; everything else checks the owner
or the caller's role.

---

## Privacy and compliance

Every bridge shows the AI disclosure once per user, honours `/pass` and `/leave` at any
time, and writes metadata-only audit records (never the content of voice notes) — see
[Compliance baseline](../claude-ref/compliance-baseline.md).

# Standard plugins — what a fresh installation gets

**The list:** [`core/console/corvin_console/default_plugins.yaml`](../../core/console/corvin_console/default_plugins.yaml).
It is the only place that decides which plugins a new CorvinOS installation installs. To bundle a
plugin, add an entry there; to stop bundling one, remove it (already-installed copies stay).

**Required entries (`required: true`)** are part of CorvinOS itself: Paint, Slides, Documents, Sheets, Mail & Calendar
and Child Safety. A boot installs one again whenever it has no registry record, also after an uninstall. Child Safety
is in `corvin_plugins.state.MANDATORY_PLUGINS`: it is also enabled again, and disabling or uninstalling it is refused
(403, audit `plugin.disable_denied` / `plugin.uninstall_denied`). Consent is still never implied (Mail).
Proof: `core/console/tests/test_default_plugins_required_e2e.py`.

| # | Plugin | Index id | Min. version | Enabled by boot? |
|---|---|---|---|---|
| 1 | CorvinTV (formerly Video Producer) | `plugin:buildin-media-corvintv` | 1.13.1 | **Yes** — first-party (`buildin` tier: origin `vetted`, `requires_consent: false`, `pii_risk: medium`), so boot installs AND enables it; the registry id stays `video_producer` |
| 2 | Knowledge Graph | `plugin:buildin-knowledge_management-corvin_knowledge` | 1.4.7 | **Yes** — first-party (`buildin` tier: origin `vetted`, `requires_consent: false`, `pii_risk: low`), so boot installs AND enables it; the tenant knowledge base is created on the next projector tick (ADR-2265) |
| 3 | Project templates | `plugin:buildin-knowledge_management-project_templates` | 1.2.1 | **Yes** — first-party (`buildin` tier, `requires_consent: false`, `network_egress: none`, `pii_risk: low`, data only), so boot installs and enables it; the Projects panel can create a project with no operator step (ADR-2318). Listed after the Knowledge Graph because the project features `kb`, `tasks` and `graph` need it. Proof: `web-next/tests/e2e-fresh/project-templates-default.spec.ts`. |
| 4 | Paint | `plugin:buildin-media-paint` | 1.1.1 | **Yes** — first-party (`buildin` tier, `requires_consent: false`, `network_egress: none`, `pii_risk: medium`), so boot installs and enables it. The page ships in the console bundle, the agent's tools are built into the forge MCP server (`canvas_tools.py`, ADR-2371). Proof: `core/console/tests/test_default_plugins_paint_e2e.py`, `corvin_operator/forge/tests/test_canvas_tools_mcp.py`. |
| 5 | Slides | `plugin:buildin-media-slides` | 1.4.1 | **Yes** — first-party (`requires_consent: false`, `pii_risk: medium`; the only egress is narration on the "Speak" button, L34/L35 gated). Storage, enablement and audit in `core/slides`, routes `routes/slides_api.py`, page `pages/slides.tsx`, agent tool `assistant.slides_deck` (`slides_tools.py`); deck model and `.pptx` export are the plugin's, `python-pptx` comes from its `requirements.txt`. Proof: `core/console/tests/test_slides_e2e.py`, `web-next/tests/e2e-fresh/slides-default.spec.ts`, `corvin_operator/forge/tests/test_slides_tool_mcp.py`. |
| 6 | Documents | `plugin:buildin-media-documents` | 1.2.0 | **Yes** — first-party (`requires_consent: false`, `pii_risk: medium`, no network egress). Storage, enablement and audit in `core/documents`, routes `routes/documents_api.py`, page `pages/documents.tsx`, agent tool `assistant.document` (`documents_tools.py`); document model, `.docx` export/import and the Paint-layer renderer are the plugin's, `python-docx` and `Pillow` come from its `requirements.txt`; PDF needs LibreOffice on the host. Proof: `core/console/tests/test_documents_e2e.py`, `web-next/tests/e2e-fresh/documents-default.spec.ts`. From 1.1.0 files live in the shared office storage. |
| 7 | Sheets | `plugin:buildin-media-sheets` | 1.1.0 | **Yes** — first-party (`requires_consent: false`, `pii_risk: medium`, no network egress). Host `core/sheets`, routes `routes/sheets_api.py`, page `pages/sheets.tsx`, agent tool `assistant.sheet`. Shared storage of the office apps: `docs/claude-ref/office-suite.md`. Proof: `core/console/tests/test_office_e2e.py`, `web-next/tests/e2e-fresh/office-suite.spec.ts`. |
| 8 | Mail & Calendar | `plugin:buildin-media-mail` | 1.0.0 | **No** - installed and left disabled: it holds personal data (`pii_risk: high`, `requires_consent: true`); the operator enables it once. See [office-suite.md](office-suite.md). |
| 9 | Child Safety | `plugin:buildin-security_compliance-child_safety` | 1.0.0 | **Yes** - first-party (`requires_consent: false`, `network_egress: none`, `pii_risk: low`). Enabling it only adds the page and routes; protection starts when a parent sets a password and profile (installs the fail-closed Guardian layer, hooks `voice/hooks/ext_gate.py`). Children (T-0004): each child has a name, profile, schedule and a PIN (4-8 digits, unique). A child types the PIN on the page; that child's profile and schedule then apply (`active_child`, 4 h or until they leave) - without a PIN the tenant-wide profile applies. One child at a time per install. Releases and incidents belong to the child they were made for. The parent can show a forgotten PIN (audited as `childsafety.pin_viewed`, the PIN itself is never audited) or issue a new one; PINs are stored readable, so while a child profile is active the Guardian blocks tool calls that name `child_safety` or the Guardian layer (`PF1`, not releasable). Incident reports (T-0005, off by default): the parent chooses whether serious incidents (self-harm, grooming, repeated blocks) are recorded, who is named as the contact, the channel and the level of detail (`type` = kind and time only, `details` = also where, rule id and a 24 h block count on release requests); the hooks write metadata only to `child_safety/incidents.jsonl`, never text, and the address is never audited. Delivery (T-0009): the Guardian hook (no network) writes a small envelope into the shared bridge outbox `<corvin_home>/bridges/shared/outbox` (`core/child_safety/report.py`, `cs_*.json`, max 20 pending, throttled per kind of incident) and the channel's own bridge daemon sends it; which channels are offered is whatever THIS install has connected (`routes/bridges.py::_channel_connected`, shown live in the page, `delivery: bridge|not_connected|in_app`). Text carries only the chosen detail level, never message content; the address is never audited (`guardian.report_queued` records channel + reason). Logic `core/child_safety`, routes `routes/child_safety_api.py`, page `pages/child-safety.tsx`. The page is English by default with a German toggle (`lang-toggle`, localStorage `corvin.child-safety.lang`, falls back to `<html lang>`; texts in `src/lib/child-safety-text.ts`). Password-manager rule: as soon as a child profile is registered the password fields carry no-autofill attributes, the show-password toggle is removed and the parent sees a notice that a saved password lets the child release things; with the adult-only `novice` profile the toggle and saving are allowed. The rule follows the CURRENT profile, and Settings warns when switching to a child profile. Proof: `core/child_safety/tests/test_child_safety.py`, `core/console/tests/test_child_safety_e2e.py`. |

## Entry format

```yaml
schema: 1
plugins:
  - index_id: plugin:contributor-media-video_producer   # marketplace index id (required)
    registry_id: video_producer                          # id in the tenant registry (display + state lookup)
    name: Video Producer
    min_version: "1.2.0"     # the marketplace listing must be at least this, else the entry is skipped
    enable: false            # true = enable after install, but ONLY if the plugin needs no consent
    required: false          # true = part of CorvinOS, installed again whenever missing
    reason: why it is bundled
```

Entries install top to bottom (a dependency must be listed before its dependent). A malformed
file is refused as a whole (`DefaultPluginsError`) — it never installs a subset.

## How it runs

1. Both hosts call `default_plugins.start()` at boot (`corvin_console.standalone` — what `corvinos-serve`
   and `install.sh` run — and `corvin_gateway.app`; also `corvin_console.app`'s lifespan). It runs in a
   daemon thread, once per process and tenant, and never blocks or aborts boot.
2. `provision()` syncs the Corvin-Marketplace source (local checkout, else GitHub) and installs each
   entry through the same gates as the marketplace UI: index allowlist, ADR-0247 manifest gate,
   location-derived origin, `PluginLifecycle.install`, audit (`marketplace.install`, actor `boot:default_plugins`).
3. **Once per tenant per entry.** `<tenant>/plugins/default_plugins.json` (mode 0600) records every
   entry that was offered. A plugin the operator uninstalls is not brought back by the next boot, and one the
   operator disabled (also before it joined this list) is not enabled again. A damaged ledger is copied to
   `default_plugins.json.corrupt-<time>` and rebuilt from the plugin registry: nothing is enabled or brought back; a
   plugin without a registry record is then taken for uninstalled unless the registry is empty.
4. **Failures are retried.** A failed or skipped entry (offline first boot, marketplace too old) is not
   written to the ledger; the running host tries again (60 s, doubling to 10 min), and so does the next boot. An
   entry whose enable failed is `pending` in the ledger, not offered, until it is enabled. A retry does not
   download the marketplace again for the same unmet need within an hour of a complete download.
   **Requirements:** every boot checks the `requirements.txt` of each *enabled* standard plugin against the running
   interpreter (`_missing_requirements`: installed metadata only) and installs what is missing or too old, because a
   CorvinOS update (`uv tool install --force`) replaces the environment. Nothing missing: no subprocess, no network.
   A failure is audited (`marketplace.requirements_failed`) and retried.
   **Updates:** an installed record older than its `min_version` is updated through `PluginLifecycle.upgrade`
   (`marketplace.upgrade`), enabled or disabled as it was. A version that widens what the plugin may do (pii, egress,
   consent) is not approved here; the operator does that in the marketplace panel (`upgrade_error` in the log).
   **Start-up** waits for the marketplace download only when there is no local copy at all; an expired copy (6 h) is
   loaded as it is and refreshed by this thread after start-up, in effect for plugin code from the next start.
5. **New entries need no restart.** The running host checks the list file every 5 s; an entry added by an
   update is installed (the marketplace index is re-read) and the sidebar, which polls every 5 s, shows it.
   A plugin that brings new CorvinOS code (routes, a page) still needs the restart that loads that code.
   Every first-party plugin with a sidebar page must be on the list
   (`core/console/tests/test_default_plugins_live_e2e.py`).
5. **Consent is never granted on the operator's behalf** (no auto-admit). A consent-gated plugin is
   installed and left disabled.

## CorvinTV: a fresh install can make a video at once

CorvinTV (until 1.6.0 "Video Producer") is the first entry. Boot installs **and enables** it, so the
**CorvinTV** panel is in the sidebar and `/v1/console/video/settings` answers on the first start, with no
operator step. It reached that state the way the Knowledge Graph did: it moved from `plugins/contributor/`
(community origin, consent on enable) to `plugins/buildin/media/corvintv/` (first-party, reviewed, `vetted`;
maintainer decision 2026-10-19). `PluginRecord.consent_required()` is not narrowed — the plugin is simply no longer in
the class that needs consent.

**Its own `requirements.txt` is installed at provisioning, not just at job time (ADR-2360, 2026-12-18).**
`provision()` runs `pip install -r requirements.txt` for every default plugin entry (CorvinTV's includes
`playwright`) the moment it is first provisioned — before this, a `uv sync` developer checkout (no optional
extras) enabled CorvinTV with no working Chromium renderer and nothing in the provisioning path ever named
the gap; the person only found out from a failed job. `environment.py`'s job-time self-check/repair is
unchanged and remains the backstop (it still never pip-installs the package itself, only the browser binary).

**CorvinTV in the project cycle (CONCEPT-0147, ADR-2357/2358/2359, 2026-12-18).** A video job may carry a
`project_id`; it is then filed into that project's own repository on completion instead of staying only
in the tenant's own copy, defaults to the `code_tour` template, and is refused when the project's
`videos` feature is off. The IDE plugin's fifth "CorvinTV" tab (ADR-2358) is built and shipped (ide_chat
0.6.15+); see [video.md](../overview/video.md) for the full implementation status table.

**What it does, stated so nobody has to guess.** Nothing is contacted at boot or in the background. A video is made
only when an operator asks for one; the narration text (derived from the task, never the task's files) then goes to
the narration host: **OpenAI TTS first** (needs the operator's key) and **edge-tts** (Microsoft voices, no key) when
OpenAI declines — an exhausted, invalid or missing key falls back instead of stopping the job; **gTTS** (Google Translate
voice, no key) is the last resort and is skipped when the L35 gate does not admit `translate.google.com`; if all decline
the job fails with a named error, never a silent video. Piper is not part of the chain. Every host is gated per job by the
console's L34/L35 checks (`egress_gate.DEFAULT_ENGINE_HOSTS`: `api.openai.com`, `speech.platform.bing.com`, `translate.google.com`; the
optional storyboard backend adds `api.anthropic.com`), and declared in the manifest (`egress_hosts`, `pii_risk: medium`).
The default engine is `auto` (that chain); `openai` means OpenAI only and refuses instead of falling back.
**Where the settings live (2026-10-24).** The panel's narration engine and maximum length are the plugin's own
settings (`tts_engine`, `max_video_length_minutes` in `plugin.yaml`'s `settings_schema`), stored in the tenant's
plugin registry record and written through `PluginLifecycle.set_settings` — one store, so they survive a restart
and cannot disagree with the Installed tab. `PUT /video/settings` records `video_producer.settings_changed`
(new and previous value) before it writes, `PUT /video/styles/default` records
`video_producer.style_default_changed` (also when a saved style is made the default); both refuse with 503
when the record cannot be written, and a value the plugin schema rejects is a 422 with no record. Diagram:
`docs/diagrams/marketplace-packages-corvintv-stores.svg`. The
operator can disable or uninstall the plugin at any time; an uninstall sticks (the ledger remembers it was offered).

**The rename (`replaces:` in `default_plugins.yaml`).** The index id changed (`plugin:contributor-media-video_producer`
→ `plugin:buildin-media-corvintv`); the **registry id `video_producer`, the console API (`/v1/console/video/...`), the
tenant data folder and every audit event name did not**, so existing installs, videos and automations keep working.
A tenant that still carries the pre-1.7 community record is **upgraded** to the vetted listing at the next boot and
enabled; a tenant whose operator uninstalled it keeps it uninstalled. The console loader still finds the old
marketplace path (`plugins/contributor/media/video_producer`) as a fallback for a checkout that has not been updated.
The "already installed" case that opens the upgrade branch is the installer's typed `PluginAlreadyInstalled`
(`corvin_plugins.manifest`, `code == "already_installed"`, raised by `PluginLifecycle.install`), checked by type —
until 2026-10-21 `provision` matched the words "already installed" in the message (review PLG-13), so a rewording
would have failed every boot upgrade.

## Knowledge Graph: the tenant knowledge base (ADR-2265)

A new operator does nothing. Boot installs **and enables** the Knowledge Graph plugin; on the next
tick (≤ 2 s, no restart) the board projector (`corvin_console/kb_projection.py`) runs the plugin's
`src/kb_init.py`. It creates `<CORVIN_HOME>/tenants/<tenant>/knowledge` — a git repository
with the plugin's copy of the kb engine (`scripts/kb.py`, the same engine Corvin-Knowledge
uses) — and projects it onto the task board. The concept, ADR and implementation-plan gates
(G1–G3) and the review gate (G4) then work exactly as in Corvin-Knowledge: `python3
scripts/kb.py new …` / `check` in that directory, and the **ready** badge on an epic once G1–G4
hold. An explicitly configured KB (`CORVIN_KB_REPO`, or the sibling `Corvin-Knowledge` on the
canonical home) always wins.

**Why no consent step (maintainer decision 2026-10-17, ADR-2265 amendment).** Consent is never
granted on an operator's behalf, and `PluginRecord.consent_required()` is not narrowed. The plugin
simply is not in the class that needs it: it moved from `plugins/contributor/` (community origin)
to `plugins/buildin/` (first-party, reviewed, `vetted`). What it does, stated so nobody has to
guess: it writes one directory inside the tenant home, runs `git` and its vendored engine as local
subprocesses with a minimal environment, sends nothing anywhere and has no telemetry. Its only
network use is the panel's sync button, which the operator presses. It talks to the `remote_url`
the operator sets (https, ssh or `user@host:path`; empty by default, then the checkout's own `origin`), runs only
while the plugin is enabled, and is audited (`kb.sync_pull` / `kb.sync_push` / `kb.sync_both`, with its outcome). The enable is audited (`marketplace.enable`, actor
`boot:default_plugins`; `kb.tenant_created` for the KB). The operator can disable or uninstall it
at any time; an uninstall sticks (the ledger remembers it was offered).

**Reclassification (`replaces:` in `default_plugins.yaml`).** The index id changed
(`plugin:contributor-…` → `plugin:buildin-…`). A tenant that still carries the pre-1.2 community
record is **upgraded** to the vetted listing at the next boot (`PluginLifecycle.upgrade` with
`approve_escalations=True`: a first-party listing may declare MORE than its community predecessor —
CorvinTV 1.7.0 widened `pii_risk` and egress over Video Producer 1.6.0, and without the approval the
upgrade was refused on every boot and the plugin stayed community/disabled; the approved escalations
are named in the boot result and the log) and enabled; a tenant whose operator
uninstalled the old listing keeps it uninstalled (`status: skipped`).

## Observe it

`GET /v1/console/api/v1/marketplace/default-plugins` (session required) returns the list with the tenant's
live state per entry: `offered`, `installed`, `enabled`, `installed_version`.

## Tests

* `core/console/tests/test_default_plugins.py` — list shape and refusal rules.
* `core/console/tests/test_provisioning_review_2026_12_29.py` — requirements after an update, `min_version` updates,
  retries, the operator's disable/uninstall, a damaged ledger, the marketplace listing, the Knowledge Graph routes;
  and that the table above names the list's versions.
* `core/console/tests/test_default_plugins_corvintv_e2e.py` — fresh tenant: both standard plugins installed and enabled by one `provision`, the real route answers with the default chain; the pre-1.7 record is upgraded; an operator's uninstall is kept.
* `core/console/corvin_console/web-next/tests/e2e-fresh/default-plugins.spec.ts` — fresh instance, no
  local marketplace: boot alone installs AND enables CorvinTV and the Knowledge Graph (no consent step), the
  sidebar entry is CorvinTV, the panel API answers with the default chain, uninstall sticks. Run together with
  `video-producer-lifecycle.spec.ts`:
  `cd core/console/corvin_console/web-next && npx playwright test -c playwright.fresh-install.config.ts`
  (needs network and a built SPA — `scripts/console-deploy.sh`). The harness
  (`web-next/scripts/start-fresh-install-backend.sh`) gives the backend a throwaway `CORVIN_HOME`
  (`$ROOT/home`) AND a throwaway user `HOME` (`$ROOT/user`, with `XDG_DATA/STATE/CACHE_HOME` below it), so
  managed project workspaces never land in the operator's real `~/.local/share/corvin/projects`. A spec that
  needs a projects folder picks a non-hidden, uniquely named directory under `$ROOT/user`
  (`projects-fresh.spec.ts`): `/tmp` itself is a system prefix to the location rule (ADR-2321 D10), the own
  home's subtree is not, even when that home lies below `/tmp`.
* `core/console/corvin_console/web-next/tests/e2e-fresh/knowledge-graph-default.spec.ts` — fresh instance:
  boot alone installs AND enables the Knowledge Graph (vetted, no consent), creates and binds
  `<tenant>/knowledge` without a restart or a click, no "enable the plugin" banner, work created with its
  `scripts/kb.py` reaches the board, gate findings go from G2+G3 to G4 only, the graph panel reads the same KB.
  Before a marketplace change is pushed: `CORVIN_FRESH_MARKETPLACE_REF=<commit>` takes the plugin source from a
  `git archive` of the sibling Corvin-Marketplace instead of GitHub (pre-push only; the release gate runs without it).
* `core/console/tests/test_default_plugins_knowledge_graph_e2e.py` — the boot call path in-process
  (`default_plugins.provision` → registry → HTTP list → `/kb/sync` → KB → board): fresh tenant, migration of a
  pre-1.2 community record, a predecessor uninstall kept, a second boot a no-op.
* `core/console/tests/test_tenant_kb_binding_e2e.py` — the binding after an operator disable/enable, through the HTTP routes.
* Restart persistence on the `corvinos-serve` host was verified by hand (boot → install, uninstall,
  restart → `already_offered`, stays uninstalled).

## Release hygiene for a bundled plugin

The installer reads **`plugin.yaml`**, not `plugin.json`. Bump `version` in `plugin.yaml` (and `provider.py`)
together with `plugin.json`, `setup.py` and the four index blocks — CorvinTV (then Video Producer) 1.2.0 shipped with
`plugin.yaml` still at 1.0.0 and a fresh install recorded 1.0.0. `min_version` here is checked against `plugin.yaml`.

An installation over an earlier one keeps that one's downloaded Marketplace copy. When it cannot serve a pending standard
plugin (missing, or below `min_version`), boot downloads it again instead of waiting out the six-hour cache; an
operator's own checkout is never replaced.

<p align="center">
  <a href="../../README.md"><img src="../../assets/logo.svg" width="56" alt="CorvinOS"/></a>
</p>
<p align="center">
  <a href="../../README.md">Home</a> &middot;
  <a href="token-savings.md">Token savings</a> &middot;
  <a href="self-learning.md">Self-learning</a> &middot;
  <a href="skills-acp.md">Skills 2.0 &amp; ACP</a> &middot;
  <a href="operating-system.md">CorvinOS as an OS</a> &middot;
  <a href="organizations.md">Organizations</a> &middot;
  <a href="a2a.md">A2A</a> &middot;
  <strong>Video</strong> &middot;
  <a href="marketplace.md">Marketplace &amp; plugins</a> &middot;
  <a href="extensibility.md">Extensibility</a>
</p>

# Video producer

> **CorvinTV was called "Video Producer" until plugin version 1.6.0.** Same plugin, new name: it is a first-party plugin that a fresh installation installs and enables, narrates with OpenAI TTS first and edge-tts second, and keeps its registry id (`video_producer`), console API and data folder, so nothing built on it breaks. See [default-plugins.md](../claude-ref/default-plugins.md).

> **Type one sentence, get back a narrated explainer video — produced on your own machine, behind the same gates as every other CorvinOS run.**

<p align="center"><img src="img/video-hero.svg" alt="Pipeline: a text task passes the L44, L34 and L35 gates; an LLM writes a storyboard of up to eight scenes (Claude Sonnet through the host's Claude Code login or an Anthropic API key, when the L35 and L34 gates admit Anthropic; no local fallback — a job that cannot reach Claude is refused or ends with a clear message); OpenAI TTS narrates each scene; scenes with a template become animated web slides (Pillow stills as the fallback); ffmpeg encodes and joins; output is an MP4 without subtitles, plus poster, slides and quality metrics." width="100%"/></p>

## What you get

- **A finished artefact, not a prompt.** One task text produces `output.mp4` — with no subtitles —, a poster image and one slide per scene.
- **Corvin explainers are grounded in the knowledge base and the code.** When the task is about Corvin (or names a decision id), the console builds a fact pack from Corvin-Knowledge decisions and the git-tracked code — for the knowledge base's own tenant only — runs it through L44, L34 (declared INTERNAL) and L35, audits what leaves the host, and the storyboard may only state numbers, identifiers and paths that are in that pack. Real console screenshots with measured hotspots and a "you are here" layer strip come with it (ADR-2240).
- **Claude writes the storyboard, behind the gates.** On a host where the console already runs Claude Code, the storyboard is written by Claude Sonnet through that login (or an Anthropic API key) — only if L35 admits `api.anthropic.com` and L34 admits the task for the `claude_code` engine. Forbid that host, or be offline with no Claude Code, and the job is refused: CorvinTV no longer has a local Ollama model.
- **Gated like any other run.** The task passes the acceptable-use gate (L44), data classification (L34) and the egress gate (L35) before anything is generated.
- **Measurable output.** Each job reports per-step progress and ffprobe quality metrics; feedback on a single scene is recorded in the audit chain before it is stored.
- **A plugin you can take out.** It ships through the Corvin Marketplace; uninstall it and the sidebar entry is gone.

## Cinematic films (plugin 1.8.0)

Besides the slide video the plugin makes a **cinematic film**: a few long animated shots with a moving camera, narrated beat by beat, where every visual event happens on the word that causes it (the look of the *From Spark to Foundation* series). In the Video panel switch **Cinematic film** on and pick the length (2 to 10 minutes); through the API send `mode: "cinematic"` with `cinematic_minutes`, optionally `cinematic_langs` (at most two; each language gets its own MP4, identical in picture and length) and `designs`: Penpot SVG exports the film may show (`{name, svg}`, at most 12). A film runs through the same gates as a slide video (L44, L34, L35, TTS egress) and the same storyboard route (Claude only), is a new video and cannot be revised in place, and its `video_producer.job_started` audit record carries `mode`. How it works, what makes the result look good, the safety of designs and the limits: the plugin's `docs/CINEMATIC.md`.

## Video templates

The composer's **Template** chip chooses the *kind* of slide video: Standard (the previous behaviour), Marketing, Code debugging, Research, Understanding + didactic, Tutorial, Release notes, Executive brief, Case study / postmortem, Questions and answers and Short (9:16). A template carries the length, audience, tone, scene plan and checks; the storyboard writer is asked for that recipe and the finished storyboard is checked (an error such as "too long" or "a Short does not open with a question" gets one repair call, then fails the job; warnings are recorded and never block). The choice is remembered per tenant (`GET /v1/console/video/templates`, `PUT /v1/console/video/templates/default`, audit `video_producer.template_default_changed`); a job request may carry `video_template`, and `video_producer.job_started` records it. A film and a revision take none. **Short** is listed but disabled: it needs a vertical 1080x1920 renderer that does not exist yet (the request is refused with 409). Schema, files and limits: the plugin's `docs/VIDEO-TEMPLATES.md`.

## How it works

1. **Task.** You submit a text task in the Video panel or with `POST /v1/console/video/jobs`. The job runs in the background; the request returns a `job_id` immediately.
2. **Gates.** The same pre-spawn function every console spawn site calls checks L44 acceptable use, capabilities, L34 classification and L35 egress — under the `video_producer` engine profile, because the narration text is sent to a cloud TTS service on every job.
3. **Storyboard.** An LLM turns the task into scenes, each with narration, a slide template and its data. Backend, decided by the route: the Anthropic API when `ANTHROPIC_API_KEY` is set, else the host's `claude` CLI (`CORVIN_CLAUDE_BIN` or PATH; called with no tools, no MCP servers, no settings and no saved session, prompt over stdin) — both with the newest Sonnet and both only when L35 admits `api.anthropic.com` and L34 admits the task under `claude_code`; otherwise local Ollama (`qwen3:1.7b`). Up to eight scenes from Claude, six from the local model. A failed Claude call falls back to Ollama; the job's metadata (`storyboard_llm`) names the backend that actually answered. Measured on the real prompt: the local model took ~65 s and repeated or broke templates, Sonnet took ~14 s (~$0.03 list price) with every scene on a valid, varied template — Opus was no better here and slower.
4. **Narration.** (`edge-tts>=7.3.1` and `gTTS>=2.5.0` are installed by `bootstrap.sh`/`install.sh`; the console never installs a package at request time — a missing or outdated one is named in the job refusal with its install command.) OpenAI TTS (`tts-1-hd`, voice `onyx`) synthesises one audio track per scene — the default engine, chosen in the panel's Settings (`openai` · `auto` = OpenAI, then edge-tts, then gTTS as the last resort · `gtts` = gTTS only). **This calls the TTS provider's endpoint** (`api.openai.com` by default) — the narration text leaves your machine. Without an OpenAI key in the console's environment the default engine refuses the job with a message instead of switching the voice.
5. **Slides.** Scenes with a template become animated web slides in the corvin-labs.com design — 14 templates, among them animated data visuals: line charts that draw themselves, donuts that sweep in, branching flow graphs with travelling data pulses, timelines, feedback loops and layer stacks — rendered frame by frame in headless Chromium (needs Playwright in the console environment — Settings says when it is missing); any other scene, or any scene when Chromium is unavailable, gets a classic Pillow slide. Output is 1920×1080. Nothing the narrator says is drawn on a slide.
6. **Encode.** ffmpeg turns each slide plus its audio into a clip and joins them. No caption file and no subtitle stream are produced.

<p align="center"><img src="img/video-status.svg" width="100%" alt="Live host routes under /v1/console/video: jobs, progress, download, quality metrics, overview, poster and slides, scene feedback, settings. Not built or removed: YouTube upload (501), Blender, Three.js and Manim render tiers, screenshot capture and asset analysis."/></p>

### Where it fits

| Use | Why it works here |
|---|---|
| Onboarding and how-to clips for a team | A paragraph of process text becomes a one-minute narrated walkthrough |
| Internal release notes | The changelog paragraph is the task; the narration reads it out |
| Drafts for a human editor | Slides, poster and per-scene audio are separate artefacts you can rework |
| Privacy-sensitive drafts | Not a fit while narration uses a cloud TTS — the text reaches OpenAI (default), Microsoft (`auto` fallback) or Google (`gtts`) |

### What each job leaves behind

- `output.mp4` — the joined clip, one slide per scene with its narration.
- `scenes/scene_NNN.{mp4,mp3,png}` — each scene's clip, voice track and slide, plus `metadata.json` and the storyboard.
- A poster image and one slide image per scene (`GET /videos/{id}/poster`, `GET /videos/{id}/scenes/{index}/slide`).
- Quality metrics measured from those files (`GET /jobs/{id}/quality-metrics`): ffprobe stream facts, caption coverage, planned vs rendered duration per scene, and a checklist whose score names its denominator — a check whose input is missing is `skip`, never a pass.
- The job record (status, current step, timings, error) in the tenant's video store. The output folder is fixed per tenant and cannot be redirected through settings.

The plugin's code lives entirely in the Marketplace (`plugins/buildin/media/corvintv`, about 1,000 lines). CorvinOS only hosts the HTTP routes and the panel slot; every route is tenant-scoped through the session record and writes need the session's CSRF token.

## What runs today

| Capability | Status | Where |
|---|---|---|
| Job API: create, list, status, per-step progress | **LIVE** | `core/console/corvin_console/routes/video_producer_api.py` |
| Storyboard via Claude Sonnet (CLI login or API key, ≤ 8 scenes) | **GATED** — CLI or key present + L35 and L34 admit | `_storyboard_backend()` in the routes, `_call_claude_cli()` in the plugin |
| Storyboard via local Ollama (≤ 6 scenes) | **LIVE** — fallback | Marketplace `video_producer/src/skill.py` |
| Grounding pack (KB decisions + code excerpts) for Corvin topics, claims check + one repair, `console_still` screenshots, `map` overlay (≤ 10 scenes) | **GATED** — KB tenant only, remote storyboard backend, pack admitted by L44/L34(INTERNAL)/L35; audited as `video_producer.grounding_released` / `_refused` | `_grounding_for_job()` in the routes; plugin `src/grounding.py`, `src/grounded_storyboard.py` |
| OpenAI TTS narration (default), web slides with Pillow fallback, ffmpeg encode + join — no subtitles | **LIVE** | Marketplace `video_producer/src/` |
| Pre-spawn gates L44 / L34 / L35 (engine profile follows the narration engine: `video_producer_openai` · `video_producer_edge` · `video_producer`) | **LIVE** | `core/console/corvin_console/_spawn_gates.py` |
| Download, poster, per-scene slide | **LIVE** | `video_producer_api.py` |
| Quality metrics measured from the artefacts (ffprobe), overview | **LIVE** | `core/console/corvin_console/video_quality.py` |
| Scene feedback, audit-first | **LIVE** | `POST /jobs/{id}/scenes/{scene_id}/feedback` |
| Settings (TTS engine, max duration; output folder fixed per tenant) | **LIVE** | `GET/PUT /settings` |
| Sidebar entry | **LIVE** when the plugin is installed and enabled | console manifest |
| Video Quality panel | **GATED** — flag `video_producer_enabled` | console |
| Project-bound jobs: `project_id` on the job, default template `code_tour` for a project, refused (409) when the project's `videos` feature is off (CONCEPT-0147 D2/D3, ADR-2357/2359) | **LIVE** | `video_producer_api.py` (`project_id` on `POST /jobs`), `projects_service.video_job_target` |
| On completion, a project-bound job is filed into `<videos.root>/<slug>/` of the project's own repository (video, poster, `sources.md` provenance, `videos/INDEX.md` row); size-guarded (warn 25 MB, refuse 95 MB); never committed automatically (CONCEPT-0147 D2/D5, ADR-2357) | **LIVE** | `projects_service.file_produced_video`, `video_producer_api._file_job_into_project` |
| `code_tour` video template (20–120 s, code-scene default for a project with a code feature) (CONCEPT-0147 D3, ADR-2359) | **LIVE** | Marketplace `corvintv/src/video_templates/code_tour.json` |
| A fifth tab "CorvinTV" in the IDE plugin (VS Code / PyCharm), and a host-owned navigation slot next to Knowledge in the console (CONCEPT-0147 D1, ADR-2358) | **LIVE** in VS Code (ide_chat 0.6.15+; since 0.6.24 with attachments, voice input, templates, stop, change, save, delete and quality); the PyCharm plugin shows the tab without the host-side parts | Marketplace `ide_chat/shared/webview/corvintv.js` |
| The CorvinTV YouTube channel by playlist on the CorvinTV page (read from YouTube's public pages, kept for an hour) | **LIVE** | `GET /youtube/channel`, `POST /youtube/intro-seen` |
| YouTube upload | **NOT BUILT** — answers 501 | `POST /jobs/{id}/youtube` |
| Blender / Three.js / Manim tiers, screenshot capture, asset analysis | **NOT BUILT** — removed from the plugin by its plugin-local ADR-0953 (Marketplace `video_producer/docs/`) | — |

## Try it

1. Install the system tools: `ffmpeg` (or the `imageio-ffmpeg` wheel — its bundled binary is exposed as `<corvin_home>/bin/ffmpeg` and put on the **job's** PATH; the console's own PATH is never changed), plus Python packages `openai` and `Pillow` (plus `playwright` for web slides; the plugin's `requirements.txt` lists them) and an OpenAI TTS key: stored in the console (Setup / BYOK) or exported as `CORVIN_TTS_OPENAI_KEY` / `OPENAI_API_KEY`. A stored key is resolved per job and handed to the job process only — it is never written into the console's environment, so OS workers and their MCP servers never see it (an operator's own export is left as it is). For the storyboard, the console's Claude Code login is used when present; as the local fallback, run [Ollama](https://ollama.com) and pull `qwen3:1.7b`.
   Since ADR-2360, a fresh tenant's first boot installs CorvinTV's own `requirements.txt`
   (including `playwright`) automatically as part of provisioning the default plugin — a plain
   `uv sync` checkout no longer needs CorvinOS's own `[browser]` packaging extra for this to work.
   The Chromium browser binary itself is still fetched on request (see below), never silently.
   Animated web slides also need Playwright's Chromium build. The panel reports it (`web_slides: {available, reason}` — `package_missing`, `browser_missing` or `install_running`); **nothing is downloaded by a GET**. Install it on request — the **Install browser** button in the panel's Settings (shown for `browser_missing`; it reports the outcome, e.g. "The download host is not reachable; install when online") calls `POST /v1/console/video/web-slides/install` (session + CSRF; audited as `video_producer.web_slides_install_requested` / `_finished`; refused with 503 when Playwright's download host is not reachable, 409 without the `playwright` package; 202 while it runs, 200 `already_available`). Until it lands every slide is the classic still.
2. In the console, open **Marketplace**, install **video_producer** and enable it. A **Video** entry appears in the sidebar.
3. Enter a task, for example *"Explain in one minute how our onboarding works"*, and watch the step progress. Download the MP4 when it finishes.

From a script on the same machine, with a console session cookie and its CSRF token:

```bash
curl -s -X POST http://127.0.0.1:8765/v1/console/video/jobs \
  -H 'Content-Type: application/json' -H "X-CSRF-Token: $CSRF" -b "$COOKIE" \
  -d '{"task": "Explain in one minute how our onboarding works"}'
# → {"job_id": "job_1a2b3c4d", "status": "pending", "created_at": "…"}
curl -s -b "$COOKIE" http://127.0.0.1:8765/v1/console/video/jobs/job_1a2b3c4d/progress
curl -s -b "$COOKIE" -o video.mp4 http://127.0.0.1:8765/v1/console/video/videos/job_1a2b3c4d/download
```

## Honest limits

- **The task goes to Anthropic, the narration to the TTS provider.** On a host with a Claude login the storyboard call sends the task text to `api.anthropic.com` (forbid that host in L35 to keep it local). OpenAI TTS (default) calls `api.openai.com` on every job (`auto` may also reach Microsoft's edge-tts endpoint and, as the last tier, Google's gTTS endpoint, which it skips when the L35 gate does not admit `translate.google.com`; `gtts` calls Google); the gate checks the host of the engine you chose. Do not put confidential text into a task unless that egress is acceptable; the L34/L35 gates exist precisely to refuse it where it is not.
- **Grounding sends Corvin's own knowledge out.** A grounded job sends excerpts of Corvin-Knowledge decisions and of the tracked code (scrubbed of secret shapes, emails, IPs and home paths) with the storyboard prompt to Anthropic; the narration built from them goes to the TTS provider. It is declared INTERNAL: a tenant whose L34 matrix keeps INTERNAL data in the EU gets an ungrounded video instead. Only the tenant the knowledge base belongs to (`CORVIN_KB_TENANT`, default `_default`) is ever grounded. The ranking is a heuristic — name decision ids in the task to force sources — and numbers written as words are not checked.
- **Slides, not footage.** The plugin's output is narrated slides — animated web slides, or classic stills as the fallback. Its 3D and animation tiers (Blender, Three.js, Manim), screenshot capture and asset analysis were removed by the plugin-local ADR-0953 in the Marketplace repo — they had no working path there.
- **No publishing.** YouTube upload answers 501.
- **Short storyboards.** At most eight scenes (six on the local fallback model, which is chosen for CPU-only hosts, not for quality).
- **Console-only API.** The routes sit behind the single-operator console session; there is no separate public video API.

## Under the hood

- Host routes: `core/console/corvin_console/routes/video_producer_api.py`; spawn gates `core/console/corvin_console/_spawn_gates.py`.
- Plugin source: `Corvin-Marketplace/plugins/buildin/media/corvintv/` (`src/skill.py` storyboard + pipeline, `src/async_runner.py`, `src/storage.py`, `panel/`).
- The older scripted Maestro/Blender pipeline that used to sit in CorvinOS was removed from the core (2026-11); the plugin is the only video producer.
- ADRs: plugin-local ADR-0953 in `Corvin-Marketplace/plugins/buildin/media/corvintv/docs/` (removal of the dead render tiers — not Corvin-Knowledge ADR-0953, which is an unrelated console decision); Corvin-Knowledge ADR-2219 (diagram phase), ADR-2221 (image research).
- Related: [Marketplace &amp; plugins](marketplace.md) · [CorvinOS as an OS](operating-system.md) · [Extensibility](extensibility.md)

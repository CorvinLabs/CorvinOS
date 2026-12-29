# Language Priority — one decision per turn (ADR-0650)

**Module:** `core/language/` · **Console wiring:** `core/console/corvin_console/language_resolution.py`
· **Call site:** `core/console/corvin_console/chat_runtime.py::stream_turn`

## The rule

A turn's language is resolved ONCE, at the top of the turn, in this order:

| # | Source | `LanguageSource` | Confidence | When it wins |
|---|---|---|---|---|
| 1 | `display_language` from the user's profile | `profile` | 1.00 | Whenever it is set — **canonical** |
| 2 | Detected from the user's own text | `input` | 0.95 | No profile set |
| 3 | Detected from the model's reply | `response` | 0.85 | No profile, user text too ambiguous |
| 4 | `system_default` (`"en"`) | `system` | 0.50 | Nothing else decided |

An empty or whitespace-only profile value is treated as **unset** and falls through to
detection (`LanguageResolver.__init__`), so a blank Settings field never pins the user to
English. `"zh"` normalises to `"zh-Hans"`; codes are lower-cased.

The profile is canonical *by design*: a user who configured Deutsch keeps Deutsch even on an
English prompt. `resolve(..., force_input_detection=True)` is the only bypass and has no
production caller — it exists for tests.

### Installer seed vs operator pin (2026-10-21)

`display_language` has two writers with two meanings, and the profile records which one
wrote it (`profile.py`: `_meta.display_language_source`):

| Writer | Provenance | `display_language_pin()` | `display_language_default()` | Reply-language rule |
|---|---|---|---|---|
| installer (`corvinOS/installer/steps/piper.py::_seed_profile_display_language` → `profile.seed_display_language`) | `installer` | `""` | the seed | auto-detect per message; the seed only decides language-less input |
| operator (`/lang set`, `PUT /v1/console/profile`, `profile.set_value`) | `operator` | the pin | the pin | `ALWAYS reply in <pin>` — overrides the message language |
| a profile written before the marker existed | `operator` | the value | the value | as a pin (unchanged behaviour) |

Row 1 of the table above therefore means the **operator's pin**: the console
(`chat_runtime._language_rule`, `_language_closing_block`, `language_resolution.load_profile_language`),
the bridge adapter (`_pinned_display_language`, `_resolve_voice_output_language`) and the voice
routes (`_resolve_voice_output_language`) all read `display_language_pin()`; the seed enters only
as `system_default` (`language_resolution.load_default_language`) and as the TTS fallback. The
seed never overwrites a value and an operator write always un-seeds (`set_value`,
`mark_display_language_operator`). Measured before the split, on a fresh `en_US` container: a
German question got *"Die Operatorvorgabe lautet, dass ich immer auf Englisch antworte"* —
`language_context.source` was `profile`, `profile_set: true`, for a value nobody had chosen.
Guard: `corvin_operator/bridges/shared/test_profile_language_pin.py`,
`tests/e2e/fresh_system/test_fresh_chat_live.py::test_the_bot_answers_in_the_users_language`.

### Every reader of the provenance (round 2, 2026-10-21)

The split above is only complete when every surface that *speaks* or *greets* reads the same
provenance. Three readers still took the value for a pin and were fixed in round 2:

| Reader | Before | Now |
|---|---|---|
| console chat page (`web-next/src/pages/chat.tsx`, `lib/tts-language.ts`) | any `identity.display_language` pinned the SPOKEN language — a German answer on a seeded `en` install was spoken with the English voice, and the on-demand session recap was made in English | `GET /v1/console/profile` → `profile.display_language_source` (`operator` / `installer` / `""`); only `operator` pins, the seed is the fallback for a language-less reply. A backend without the field keeps pin behaviour |
| Settings → Voice preview (`pages/voice.tsx`) | the client-side mirror of `for_system_prompt()` printed *"(default; still match the user's actual writing language)"* for every value — the opposite of a pin | mirrors the real rule (pin → `ALWAYS answer in …`, seed → auto-detect + install default) and shows *"Detected from the system locale at install"* under the selector while the seed is untouched |
| `/lang` on a bridge (`lang_cli.py show`) | `set: true` for the seed → *"Language set to English"* | `set` is the operator's pin only; a seed answers *"No language preference set. Defaulting to English (en)."* with `source: installer` |
| bot-disclosure card (`in_chat_commands.js::disclosureCardText`, Discord/WhatsApp daemons) | `settings.lang \|\| 'en'` — a settings key nothing writes, so every card was English | a daemon without a language of its own leaves `lang` unset and the card takes the profile's language (seed or pin — both are the right default for a greeting), else English |
| `POST /v1/console/voice/summarize` | `lang` defaulted to `de`: an English text summarised in German | omitted → the text's own language through `_resolve_voice_output_language` (pin → detection → seed → locale), `de`/`en` explicit wins |

Verified on a fresh container (round 2): seed `en` → *"42?"* answered in English (`source: system`),
German in → German out, English in → English out; `PUT /profile {display_language: de}` →
*"Snow is white."* asked in English answered *in German*; clearing it restores auto-detect; the installer
seed run again (update / reinstall) re-seeds an empty value and never demotes a pin; a hand-written
profile without `_meta`, or with a non-dict `_meta`, is a pin (old-install behaviour, documented above).
Guards: `core/console/tests/test_profile_routes.py::ProfileLanguageProvenanceTests`,
`web-next/tests/unit/lib/tts-language.test.ts`, `corvin_operator/voice/scripts/test_lang_cli.py`,
`corvin_operator/bridges/shared/js/test_disclosure_dispatcher.js` (card language from the profile),
`core/console/tests/test_voice_summary_language.py::SummarizeRouteLanguageTests`.

## Detection (`detect_language` / `detect_language_detail`, rewritten 2026-12-16)

`detect_language_detail(text)` returns `Detection(lang, basis, confidence)` or **None**;
`detect_language(text, fallback)` is `detail.lang` or the caller's `fallback`.

1. **Code does not count.** `strip_code` removes fenced and inline code, URLs and
   ASCII identifier-shaped tokens (`snake_case`, `camelCase`, `dotted.names`, `call()`, paths).
   A CJK sentence is one whitespace token and is never removed as an "identifier".
2. **Dominance (the mixed-language rule).** Every script is measured in word units: a Latin word
   is 1, a Han/kana character 0.6, a Hangul character 0.5, other alphabetic scripts 0.2–0.3 per
   character. The script with the most units wins. A German question quoting `"你好世界"` stays
   German; one Han character no longer flips a message to Chinese. Han + kana is Japanese once
   kana are ≥ 10 % of the CJK characters, else `zh-Hans`.
3. **Latin languages** (de/en/fr/es/it/pt/nl): function words + weighted diacritics (`äöüß`
   1.5 → de, `ñ¿¡` → es, `œêîûëï` → fr, `ãõ` → pt, shared accents split). The winner needs ≥ 1.5
   points and a strict lead; a 3+-word text with one function word and no competing evidence
   decides at confidence 0.6 (*"And in English?"*). Below 10 Latin characters only diacritics count.
4. Nothing decidable (empty, *"OK"*, numbers, code only, a tie) → **None**. There is no default
   inside the detector; the caller's chain decides.

## Voice summary language and voice (2026-12-16)

**Module:** `core/console/corvin_console/voice_language.py` · **Table:**
`corvin_operator/voice/scripts/tts_voice_table.py` · **Call sites:** `routes/voice.py`
`_voice_tts_sync` (`POST /voice/tts`), `_voice_session_summary_text` (`POST /voice/session-summary`),
`chat_language_decision` (automatic task/session recaps, owed-task marker), `_voice_plan`
(`GET /voice/status` → `voice_plan`).

The language a summary is MADE in (`summarize.py --output-language`, always passed; `--lang` is
only the de/en template pivot: `de` for German, else `en`) and SPOKEN in is one decision, made on
the server from the user's own words. The request's `lang` is only a hint: the chat page guesses
it from the answer with a de/en regex, the IDE chat sends its UI language.

| # | `source` | Step |
|---|---|---|
| 1 | `operator_pin` | the operator's `display_language` pin (row 1 above) |
| 2 | `user_message` | the user turn the answer replies to (else the newest user turn); for a task recap the task's own message |
| 3 | `recent_user_turns` | up to 6 earlier user turns, newest first |
| 4 | `answer_text` | the answer text |
| 5 | `caller_hint` | the request's `lang`, only when the caller sent one explicitly |
| 6 | `configured_default` | the configured language (installer seed or pin) |
| 7 | `last_resort` | **`en`** — the documented last resort, logged as a WARNING with every step's reason |

System-generated text (the welcome greeting) is pre-localised: its own language decides
(steps 4 → 5 → 6 → 7), never a pin. **The voice follows the spoken text:** when the text actually
spoken is decidably in another language than decided (no summary → the raw answer; the
summarizer's degraded near-verbatim fallback), that language picks the voice (`spoken_text`).

**Observable, not audited.** `/voice/tts` answers `X-Corvin-Lang`, `X-Corvin-Lang-Source`,
`X-Corvin-TTS-Provider`, `X-Corvin-TTS-Voice`, `X-Corvin-TTS-Model` (OpenAI) and
`X-Corvin-TTS-Last-Resort` (only when it applied); recap metadata stores `lang`, `lang_source`,
`voice` (listed by `GET /voice/task-summaries` / `/voice/summaries`). No existing audit event has
a field for the language, so no audit record changed (a new one would need an ADR).

### The language → voice table (`tts_voice_table.py`)

One table for say.py (every surface) and the console's in-process OpenAI tier. Every edge voice
was synthesised against the live service on 2026-12-16 (`pl-PL-AgnieszkaNeural` no longer exists →
`pl-PL-ZofiaNeural`).

| Language | OpenAI (voice · model order · accent hint) | edge-tts | Piper (offline) |
|---|---|---|---|
| de | nova · gpt-4o-mini-tts → tts-1 · "German … Germany" | de-DE-KatjaNeural | config.json / `de_DE-kerstin-low` |
| en | shimmer · same · "English … the United States" | en-US-AriaNeural | `en_US-lessac-medium` |
| zh-Hans | shimmer · same · "Mandarin Chinese … mainland China (Putonghua)" | zh-CN-XiaoxiaoNeural | `zh_CN-huayan-x_low` |
| zh-Hant | shimmer · same · "Mandarin Chinese … Taiwan" | zh-TW-HsiaoChenNeural | — |
| es / fr / ja | shimmer · same · per language | es-ES-ElviraNeural / fr-FR-DeniseNeural / ja-JP-NanamiNeural | `es_ES-sharvard-medium` / `fr_FR-siwis-medium` / — |
| 24 more (ko ar ru hi it pt nl pl sv tr he cs da fi nb el ro hu th vi id ms uk) | shimmer · per language | the locale's neural voice | where `voice_models.PIPER_VOICES` has one |
| any other | shimmer · "read it in the language it is written in" | **none — edge is skipped** | — |

Model order on OpenAI's public endpoint with no operator model: `gpt-4o-mini-tts` (takes
`instructions`) then `tts-1` when the key answers 400/404 for the newer model (same voice, same
language; no reachability verdict). An operator-chosen base URL / Azure: `tts-1`;
`CORVIN_TTS_OPENAI_MODEL`: that model alone (no `instructions` unless it is a `gpt-4o*` model).

**Fallback order — the language never changes on the way down, and OpenAI is always first.** It is the same on every
surface: console and VS Code (`/voice/tts`, recaps, file summaries, voice call), the bridges, CorvinTV and Slides.
A key that may only use `tts-1` still speaks through OpenAI (2026-12-29). openai → edge → piper (or the
operator's pinned provider first), each asked for the SAME language: edge without a voice for it
is skipped (it used to read any unlisted language with `en-US-AriaNeural`); Piper without a model
of exactly that language is skipped in the chain (and the model is requested in the background).
**Documented last resort** (`tts_voice_table.LAST_RESORT = "piper-other-language"`): only when no
provider could speak the language, any installed Piper model reads it; say.py prints
`say.py: last_resort=piper-other-language` and the console answers `X-Corvin-TTS-Last-Resort`.
Without any Piper model the reply stays text-only (`204`, `X-Corvin-Voice-Reason`).

**Operator overrides keep their precedence:** `tts_voice_<lang>` / `tts_voice` (OpenAI voice),
`CORVIN_EDGE_VOICE_<LANG>`, `CORVIN_PIPER_MODEL_<LANG>` / `config.json`, `CORVIN_TTS_PROVIDER` /
the profile's `tts_provider`, `CORVIN_TTS_OPENAI_MODEL`, `CORVIN_TTS_LOCAL_ONLY` (unchanged).

**First install.** No setup step: without a key the chain starts at edge-tts, which has a native
neural voice for all 30 table languages; offline, Piper speaks the install language and fetches
a missing language's model in the background. Settings → Voice shows **Voice for <language>**
(`voice_plan`: provider order, voice, model, accent hint, which provider speaks, the last resort).

Proof: `core/console/tests/test_voice_summary_native_language_e2e.py` (real `/voice/tts`,
`/voice/session-summary`, `/voice/status`, recap pipelines; say.py's real chain in-process, only
provider I/O and the summarizer LLM stood in; 46 tests, all failing on the tree before),
`web-next/tests/unit/lib/voice-plan.test.ts`.

## Where the decision goes

`stream_turn` resolves the language immediately after the empty-prompt guard, before any
engine work, and then:

* stashes it on `WebChatSession.language_context` — transient per-turn state, deliberately
  **not** persisted in the session meta (`_session_from_meta` rebuilds every field
  explicitly), so a stale decision can never leak into the next turn;
* emits it on the chat WebSocket as `{"type": "language", "resolved_lang", "source",
  "confidence", "profile_set"}`, the first event of the turn — the client and the Voice
  Summary read the same value the backend chose;
* `_append_turn` attaches it to **every** persisted turn record as `language_context`,
  including the early-exit paths (gate refusals, engine errors, quota notices) — a refusal
  spoken in the wrong language is exactly what the resolver exists to prevent.

Resolution is best-effort: a resolver failure is logged at debug and the turn continues
without a `language` event. Language is advisory, never turn-fatal.

## What is NOT wired

`core/language/output_translator.py` (`OutputTranslator`, `LanguageOutputBoundary`) has no
production call site, and `LanguageOutputBoundary.__init__` hard-codes
`llm_translate_fn=None`. There is no translation happening today — only the input-side
decision above. Treat the "skills always emit English, the boundary translates" invariant as
a design intent, not a live guarantee.

## Tests

| File | Boundary |
|---|---|
| `core/language/tests/test_language_resolver.py` | unit — detection + priority |
| `core/console/tests/test_language_resolution.py` | unit — console wrapper |
| `core/console/tests/test_language_resolution_ws_e2e.py` | **real chat WebSocket route** → real `stream_turn` → real resolver |
| `core/language/tests/test_language_live_e2e.py` | real `claude -p` turn (`@pytest.mark.live`, `CLAUDE_LIVE_E2E=1`) |
| `core/console/tests/test_voice_summary_native_language_e2e.py` | **real `/voice/tts`, `/voice/session-summary`, `/voice/status`** + recap pipelines → voice-language chain → say.py chain (in-process) |

## Must NOT do

* Let detection override a set profile (that is the bug ADR-0650 exists to fix).
* Treat an empty/whitespace profile value as a real setting.
* Persist `language_context` into the session meta file — it is per-turn.
* Make a resolver failure fatal to the turn.
* Default a voice language silently — an undecidable step passes to the next one; only `last_resort` may pick `en`, and it logs.
* Speak a summary in the de/en template pivot instead of its `--output-language`.
* Give a provider a voice of another language before the last resort (no `en-US-AriaNeural` catch-all).

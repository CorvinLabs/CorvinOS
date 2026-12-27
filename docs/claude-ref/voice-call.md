# Voice call (chat and side chat)

A phone button starts a spoken conversation. Speech runs locally and free: whisper.cpp and Piper.

## Parts
| Part | File |
|---|---|
| Engine (endpointing, intents, STT, TTS) | `core/console/corvin_console/voice_call.py` |
| Socket `WS /v1/console/chat/sessions/{sid}/voice-call`, `GET /v1/console/voice/call/status` | `core/console/corvin_console/routes/voice_call.py` |
| Console client | `web-next/src/lib/useVoiceCall.ts`, `components/chat/VoiceCallControls.tsx`, `public/voice-capture-worklet.js` |
| VS Code client | Corvin-Marketplace `ide_chat/vscode/src/voiceCall.js` |

## Protocol
Client to server: binary PCM16 mono 16 kHz; `{"type":"playing","on":bool}`; `{"type":"announce","text":...}`.
Server to client: `ready`, `listening`, `transcript`, `delegate`, `audio` (base64 WAV), `hangup`, `error`.
Close codes: 4401 not logged in, 4403 foreign origin, 4404 no such chat, 4503 speech models missing.

## Rules
- The call never executes anything: `delegate` text goes through the chat's normal send path and its gates.
- Speech recognition is forced to the local provider.
- Audit records carry the intent only, never text.

## Tests
`core/console/tests/test_voice_call_e2e.py` (engine, socket with real models, plugin client against a sandbox console),
`web-next/tests/integration/chat/chat-page-voice-call.test.tsx`, `web-next/scripts/check-voice-capture.mjs <wav>`.

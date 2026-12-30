# core/child_safety - Child Safety (Marketplace plugin `child_safety`)

Parent-controlled protection for children and beginners.

| Part | Where |
|---|---|
| Policy store, schedule, lock, grants, requests | `state.py` (`<tenant>/child_safety/state.json`, `requests.jsonl`) |
| Parent password (scrypt), back-off, recovery code, parent token | `service.py` |
| Audit (`childsafety.*`, metadata only) | `audit.py` |
| Enforcement (the Guardian layer, fail-closed) | `layer/` - installed into `<tenant>/extensions/corvinlabs.guardian` by `service.setup` |
| HTTP API | `core/console/corvin_console/routes/child_safety_api.py` |
| Page | `web-next/src/pages/child-safety.tsx` |
| Marketplace entry | `Corvin-Marketplace/plugins/buildin/security_compliance/child_safety` |
| Hook that runs layers | `corvin_operator/voice/hooks/ext_gate.py` (PreToolUse + UserPromptSubmit) |

## Decision order (`state.evaluate`, then the layer's rules)
protection off > parent unlock (timed) > parent lock > weekly schedule > content / tool rules per profile.
A parent grant (time-limited, per tool class or category) lifts a content/tool block; it never lifts self-harm or
grooming protections, and a schedule block is released with "unlock", not with a grant.

## Security model and limits
* Parent operations need the console session, CSRF **and** a parent token (only the parent password produces it).
  The protected person usually shares the session, so the session alone proves nothing.
* Five wrong passwords start an exponential back-off (30 s doubling, max 1 h), persisted. The recovery code is shown once.
* The layer is `fail_mode: closed`: unreadable policy, a crashing hook or a broken install DENIES.
* `path_gate` stops the agent writing `child_safety/` and `extensions/` (a teen could otherwise ask it to edit the policy).
* **Not protected against:** a person with operating-system access to the machine/account (they can edit files or
  stop the console). Detection is pattern based, not a guarantee. The first person to set up becomes the parent -
  do it before handing the device over. Uninstalling the *plugin* removes the page, not the layer: protection stays on.
* Only an engine with native hooks (Claude Code) can carry the layer (`engines.py`). Enabling is refused with a
  visible reason while the tenant's OS engine is Codex/OpenCode/Copilot or unknown, and while protection is on the
  bridge refuses any turn whose engine has no native hooks (checked at the engine dispatch in `adapter.py`).
  Delegated console turns (ACS) spawn `claude -p` workers; the TDE delegation path is not covered.
* `PreResponse` (reply filter, `response.py`) runs on the console chat (`chat_runtime`) and on the bridge
  (`adapter.process_one`: final answer and interim messages, before ledger, TTS and outbox). A replaced
  answer is never spoken.

## Tests
`python -m unittest core.child_safety.tests.test_child_safety` (core + real hook), `core/console/tests/test_child_safety_e2e.py`
(HTTP, needs `CORVIN_MARKETPLACE_ROOT`/`CORVIN_MARKETPLACE_INDEX`), `web-next/tests/unit/child-safety-page.test.tsx`,
`corvin_operator/voice/hooks/test_path_gate_child_safety.py`, `corvin_operator/bridges/shared/test_extension_failclosed.py`,
`core/child_safety/tests/test_engines.py` (each hookless engine: setup refused + bridge turn refused),
`corvin_operator/bridges/shared/test_child_safety_bridge_reply_e2e.py` (reply filter on the bridge).

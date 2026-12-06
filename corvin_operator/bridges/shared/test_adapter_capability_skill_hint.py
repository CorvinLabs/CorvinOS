"""E2E: a bridge turn carries the shipped skill corvin-plugin-from-idea in its system prompt.

The capability map (ADR-0190) names the absolute path of the skill's SKILL.md (capability
``plugins.from_idea``). That is what makes "create me a plugin that ..." work for a worker that does
not discover ``<checkout>/.claude/skills`` on its own (another engine, a working directory outside
the checkout). This test drives a real bridge message through ``adapter.process_one`` (sandboxed
inbox/outbox/audit, fake CLI with the args dump, which builds the REAL argv and system-prompt file)
and asserts:

  * the system-prompt file handed to the CLI (``--append-system-prompt-file``) names the absolute
    SKILL.md path, and that path exists;
  * a chat the operator restricted (``allowed_tools``) gets no capability map at all - the hint is
    never widened into a read-only chat (positive control for the check above: same harness,
    different profile, the line disappears).

Run as: python3 corvin_operator/bridges/shared/test_adapter_capability_skill_hint.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_adapter_fallback_persona as harness  # noqa: E402  (same sandbox + fake-CLI harness)

REPO_ROOT = harness.REPO_ROOT
SKILL_MD = REPO_ROOT / ".claude" / "skills" / "corvin-plugin-from-idea" / "SKILL.md"
PASS = 0
FAIL = 0


def t(label: str, ok: bool, *, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{(' - ' + detail) if detail else ''}")
    if ok:
        PASS += 1
    else:
        FAIL += 1


def _system_prompt(argv: list[str]) -> str:
    if "--append-system-prompt-file" in argv:
        f = Path(argv[argv.index("--append-system-prompt-file") + 1])
        return f.read_text(encoding="utf-8") if f.is_file() else ""
    if "--append-system-prompt" in argv:
        return argv[argv.index("--append-system-prompt") + 1]
    return ""


def test_unpinned_turn_names_the_skill_file():
    print("\n[unpinned bridge turn -> capability map names the skill file]")
    _events, _diag, dumps = harness._run_turn("Create me a plugin that keeps my reading list", "on", with_args=True)
    t("fake CLI argv was dumped", bool(dumps), detail=str(len(dumps)))
    if not dumps:
        return
    text = _system_prompt(dumps[-1]["args"])
    t("system prompt carries the capability map", "What CorvinOS can do" in text, detail=f"{len(text)} chars")
    t("capability map names the absolute SKILL.md path", f"`{SKILL_MD}`" in text)
    t("that path exists on this install", SKILL_MD.is_file(), detail=str(SKILL_MD))
    t("the entry says when to use it (own plugin from an idea, Daily Start)",
      "Own plugins" in text and "Daily Start" in text)
    t("the entry names the explicit trigger phrase, not the broad wish triggers",
      "create me a plugin that" in text and "a little helper" not in text and "a tracker for" not in text)


def test_restricted_chat_gets_no_hint():
    print("\n[restricted chat -> no capability map, no skill hint]")
    _events, _diag, dumps = harness._run_turn("Create me a plugin that keeps my reading list", "on", with_args=True,
                                              chat_profile={"allowed_tools": ["Read"]})
    if not dumps:
        t("fake CLI argv was dumped", False)
        return
    text = _system_prompt(dumps[-1]["args"])
    t("restricted chat: no skill path in the system prompt", str(SKILL_MD) not in text)


if __name__ == "__main__":
    test_unpinned_turn_names_the_skill_file()
    test_restricted_chat_gets_no_hint()
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)

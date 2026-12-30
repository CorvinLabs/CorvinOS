"""Chat-spoken model pin (model_pin.py) — "nutze opus 5.6" / "/model ...".

Covers the module in isolation (directive parsing, the set/clear/once
lifecycle) and the real wiring point: ``adapter._resolve_chat_profile``
reads the pin file back into ``profile["model"]`` (Tier 2 of
``model_selector.resolve_os_model_with_source``), through the actual
production function — not a re-implementation of its logic — so a future
change to that function that drops the injection fails this suite, not just
a unit test of ``model_pin`` alone.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

THIS = Path(__file__).resolve()
SHARED = THIS.parent
sys.path.insert(0, str(SHARED))

import adapter  # type: ignore  # noqa: E402
import model_pin  # type: ignore  # noqa: E402


class DirectiveParsingTests(unittest.TestCase):
    """parse_directive must fire ONLY on a clearly directive-shaped message."""

    def test_plain_chat_is_not_a_directive(self) -> None:
        self.assertIsNone(model_pin.parse_directive(
            "ich nutze Opus in meinem Businessplan"))

    def test_empty_text_is_not_a_directive(self) -> None:
        self.assertIsNone(model_pin.parse_directive(""))
        self.assertIsNone(model_pin.parse_directive("   "))

    def test_longer_sentence_with_a_family_word_is_not_a_directive(self) -> None:
        self.assertIsNone(model_pin.parse_directive(
            "Can you please use haiku poetry style in your answer today"))

    def test_german_set_session_scope(self) -> None:
        action, data = model_pin.parse_directive("nutze opus 5.6")
        self.assertEqual(action, "set")
        self.assertEqual(data["family"], "opus")
        self.assertEqual(data["version"], "5.6")
        self.assertEqual(data["scope"], "session")

    def test_german_set_once_scope(self) -> None:
        action, data = model_pin.parse_directive("nutze opus einmal")
        self.assertEqual(action, "set")
        self.assertEqual(data["scope"], "once")

    def test_english_set(self) -> None:
        action, data = model_pin.parse_directive("use haiku")
        self.assertEqual(action, "set")
        self.assertEqual(data["family"], "haiku")
        self.assertIsNone(data["version"])

    def test_clear_phrasings(self) -> None:
        for text in ("automatisch", "auto", "automatic", "unpin", "/model auto"):
            self.assertEqual(model_pin.parse_directive(text), ("clear", {}),
                              msg=f"text={text!r}")

    def test_slash_bare_family_resolves_like_natural_language(self) -> None:
        action, data = model_pin.parse_directive("/model opus-5-6")
        self.assertEqual(action, "set")
        self.assertEqual(data["family"], "opus")
        self.assertEqual(data["version"], "5-6")

    def test_slash_full_id_is_literal(self) -> None:
        action, data = model_pin.parse_directive("/model claude-opus-4-7")
        self.assertEqual(action, "set")
        self.assertEqual(data["literal"], "claude-opus-4-7")

    def test_slash_once_scope(self) -> None:
        _action, data = model_pin.parse_directive("/model opus-5-6 once")
        self.assertEqual(data["scope"], "once")


class PinLifecycleTests(unittest.TestCase):
    """handle_directive + read_pin against a throwaway session_dir."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="model-pin-test-")
        self.sdir = Path(self._tmp)

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_set_then_read_session_scope(self) -> None:
        reply = model_pin.handle_directive("nutze opus 5.6", session_dir=self.sdir)
        self.assertIsNotNone(reply)
        self.assertIn("opus", reply)
        pinned = model_pin.read_pin(self.sdir)
        self.assertIsNotNone(pinned)
        self.assertIn("opus", pinned)

    def test_session_pin_survives_multiple_reads(self) -> None:
        model_pin.handle_directive("nutze sonnet", session_dir=self.sdir)
        first = model_pin.read_pin(self.sdir)
        second = model_pin.read_pin(self.sdir)
        self.assertEqual(first, second)
        self.assertIsNotNone(first)

    def test_once_pin_survives_reads_until_consumed(self) -> None:
        model_pin.handle_directive("/model opus once", session_dir=self.sdir)
        self.assertIsNotNone(model_pin.read_pin(self.sdir))
        self.assertIsNotNone(model_pin.read_pin(self.sdir))
        model_pin.consume_once(self.sdir)
        self.assertIsNone(model_pin.read_pin(self.sdir))

    def test_natural_phrasings(self) -> None:
        for text, scope in (("Bitte nutze Opus.", "session"), ("nimm opus 5.5", "session"),
                            ("nutze claude opus 5,5", "session"),
                            ("nutze opus für diese Session", "session"),
                            ("ab jetzt nutze bitte opus", "session"),
                            ("nutze für diese Aufgabe opus", "once"),
                            ("nutze opus für diesen Task", "once"),
                            ("use sonnet for this task", "once")):
            parsed = model_pin.parse_directive(text)
            self.assertIsNotNone(parsed, text)
            self.assertEqual(parsed[1]["scope"], scope, text)

    def test_sentences_about_models_are_ordinary_turns(self) -> None:
        for text in ("ich nutze opus in meinem Plan", "nutze opus um das zu prüfen",
                     "nutze opusculum", "mach das mit opus"):
            self.assertIsNone(model_pin.parse_directive(text), text)

    def test_directive_with_task_pins_once_and_runs_the_turn(self) -> None:
        reply = model_pin.handle_directive("nutze opus: prüfe das ADR", session_dir=self.sdir)
        self.assertIsNone(reply)
        self.assertIn("opus", model_pin.read_pin(self.sdir))
        model_pin.consume_once(self.sdir)
        self.assertIsNone(model_pin.read_pin(self.sdir))

    def test_literal_must_look_like_a_model_id(self) -> None:
        """The literal reaches the CLI and the immutable audit record, so no free text may pass."""
        seen: list = []
        real, model_pin._audit = model_pin._audit, lambda *a: seen.append(a)
        try:
            for text in ("/model claude-Max Mustermann wohnt in Berlin", "/model claude-x@example.org",
                         "/model claude-" + "a" * 90, "/model gpt-5"):
                self.assertIn("do not know", model_pin.handle_directive(text, session_dir=self.sdir))
            self.assertIsNone(model_pin.read_pin(self.sdir))
            self.assertEqual(seen, [])
            newest = model_pin._ms.tier_model("opus")
            self.assertIn("newest", model_pin.handle_directive("/model claude-opus-9-9", session_dir=self.sdir))
            self.assertEqual(model_pin.read_pin(self.sdir), newest)
            model_pin.handle_directive(f"/model {newest}", session_dir=self.sdir)
            self.assertEqual([a[2] for a in seen], [newest, newest])
        finally:
            model_pin._audit = real

    def test_long_messages_are_parsed_in_constant_time(self) -> None:
        import time
        t0 = time.monotonic()
        for text in ("nutze " + "bitte " * 50_000, "nutze" + " " * 300_000 + "x",
                     "nutze opus " + "bitte " * 50_000 + "x"):
            self.assertIsNone(model_pin.parse_directive(text))
        self.assertLess(time.monotonic() - t0, 1.0)
        action, data = model_pin.parse_directive("nutze opus: " + "prüfe das " * 5_000)
        self.assertEqual((action, data["family"], data["scope"]), ("set", "opus", "once"))

    def test_one_task_pin_restores_the_chats_own_pin(self) -> None:
        model_pin.handle_directive("nutze sonnet", session_dir=self.sdir)
        own = model_pin.read_pin(self.sdir)
        model_pin.handle_directive("nutze haiku einmal", session_dir=self.sdir)
        reply = model_pin.handle_directive("nutze opus einmal", session_dir=self.sdir)
        self.assertIn(own, reply)
        self.assertIn("opus", model_pin.read_pin(self.sdir))
        model_pin.consume_once(self.sdir)
        model_pin.consume_once(self.sdir)
        self.assertEqual(model_pin.read_pin(self.sdir), own)

    def test_reply_speaks_the_language_of_the_directive(self) -> None:
        self.assertIn("pinned to", model_pin.handle_directive("use opus", session_dir=self.sdir))
        self.assertIn("gepinnt", model_pin.handle_directive("nutze opus", session_dir=self.sdir))
        self.assertIn("removed", model_pin.handle_directive("/model auto", session_dir=self.sdir))

    def test_unknown_version_pins_newest_and_says_so(self) -> None:
        reply = model_pin.handle_directive("nutze opus 9.9", session_dir=self.sdir)
        self.assertIn("kenne", reply)
        self.assertNotIn("9-9", model_pin.read_pin(self.sdir))

    def test_bare_word_without_pin_is_an_ordinary_turn(self) -> None:
        self.assertIsNone(model_pin.handle_directive("auto", session_dir=self.sdir))

    def test_new_ends_the_pin_but_a_crash_reset_keeps_it(self) -> None:
        import session_state  # type: ignore
        model_pin.handle_directive("nutze opus", session_dir=self.sdir)
        session_state.reset_claude_session_state(self.sdir, reason="session_corrupted")
        self.assertIsNotNone(model_pin.read_pin(self.sdir))
        session_state.reset_claude_session_state(self.sdir, reason="manual")
        self.assertIsNone(model_pin.read_pin(self.sdir))

    def test_clear_removes_an_existing_pin(self) -> None:
        model_pin.handle_directive("nutze opus", session_dir=self.sdir)
        self.assertIsNotNone(model_pin.read_pin(self.sdir))
        model_pin.handle_directive("automatisch", session_dir=self.sdir)
        self.assertIsNone(model_pin.read_pin(self.sdir))

    def test_unknown_family_word_falls_through_as_a_normal_turn(self) -> None:
        # "klingonese" is not one of opus/sonnet/haiku, so the trigger-verb +
        # family shape never matches at all — this must reach the engine as
        # an ordinary message, not be silently swallowed as a failed pin.
        reply = model_pin.handle_directive("pin klingonese", session_dir=self.sdir)
        self.assertIsNone(reply)
        self.assertIsNone(model_pin.read_pin(self.sdir))

    def test_no_directive_returns_none_and_writes_nothing(self) -> None:
        reply = model_pin.handle_directive("hallo wie gehts dir", session_dir=self.sdir)
        self.assertIsNone(reply)
        self.assertIsNone(model_pin.read_pin(self.sdir))
        self.assertFalse((self.sdir / "model_pin.json").exists())


class ResolveChatProfileWiringTests(unittest.TestCase):
    """The real entry point: adapter._resolve_chat_profile must inject the
    pin into profile["model"] — proof that the directive actually reaches
    the routing cascade, not just that model_pin.py works in isolation."""

    def setUp(self) -> None:
        self._tmp_home = tempfile.mkdtemp(prefix="model-pin-wiring-home-")
        self._saved_home = os.environ.get("CORVIN_HOME")
        self._saved_tid = os.environ.get("CORVIN_TENANT_ID")
        os.environ["CORVIN_HOME"] = self._tmp_home
        os.environ["CORVIN_TENANT_ID"] = "_default"

    def tearDown(self) -> None:
        import shutil
        if self._saved_home is None:
            os.environ.pop("CORVIN_HOME", None)
        else:
            os.environ["CORVIN_HOME"] = self._saved_home
        if self._saved_tid is None:
            os.environ.pop("CORVIN_TENANT_ID", None)
        else:
            os.environ["CORVIN_TENANT_ID"] = self._saved_tid
        shutil.rmtree(self._tmp_home, ignore_errors=True)

    def test_no_pin_leaves_profile_model_unset(self) -> None:
        profile = adapter._resolve_chat_profile("discord", "test-chat-no-pin")
        self.assertNotIn("model", profile)

    def test_pin_set_via_handle_directive_reaches_profile_model(self) -> None:
        chat_key = "test-chat-with-pin"
        sdir = adapter._session_dir("discord", chat_key, "_default")
        reply = model_pin.handle_directive("nutze opus 5.6", session_dir=sdir)
        self.assertIsNotNone(reply)

        profile = adapter._resolve_chat_profile("discord", chat_key)
        self.assertIn("model", profile)
        self.assertIn("opus", profile["model"])

    def test_pin_never_reaches_a_codex_or_opencode_turn(self) -> None:
        """The engine is only known after the profile is resolved; a Claude id would fail every such turn."""
        chat_key = "test-chat-other-engine"
        sdir = adapter._session_dir("discord", chat_key, "_default")
        model_pin.handle_directive("nutze opus", session_dir=sdir)
        profile = adapter._resolve_chat_profile("discord", chat_key)
        self.assertIn("opus", profile["model"])
        self.assertIsNone(adapter._non_claude_profile_model(profile))
        self.assertEqual(adapter._non_claude_profile_model({"model": "gpt-5"}), "gpt-5")

    def test_clearing_the_pin_removes_profile_model_again(self) -> None:
        chat_key = "test-chat-clear-pin"
        sdir = adapter._session_dir("discord", chat_key, "_default")
        model_pin.handle_directive("nutze opus 5.6", session_dir=sdir)
        self.assertIn("model", adapter._resolve_chat_profile("discord", chat_key))

        model_pin.handle_directive("automatisch", session_dir=sdir)
        self.assertNotIn("model", adapter._resolve_chat_profile("discord", chat_key))


if __name__ == "__main__":
    unittest.main()

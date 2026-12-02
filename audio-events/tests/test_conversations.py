import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from commands import CommandDetector
from conversations import Conversation, clear_conversations, parse_reply
from events import EventBus
from listening_status import ListeningStatus, icon_frame
from llm_fallback import answer_unmatched, validate_llm_settings


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Path(self.directory.name) / "config.json"

    def test_timed_sessions_expire_after_idle_and_until_cleared_survives(self):
        for provider in ("gemini", "claude_cli"):
            store = Conversation(self.config, provider)
            settings = {"session_mode": "timed", "session_seconds": 10}
            with patch("conversations.time.time", return_value=100):
                generation, _, _ = store.begin(settings)
                self.assertTrue(store.remember(generation, "test-session", [{"role": "user"}]))
            with patch("conversations.time.time", return_value=109):
                self.assertEqual(store.begin(settings)[1], "test-session")
                store.remember(generation, "test-session")
            with patch("conversations.time.time", return_value=118):
                self.assertEqual(store.begin(settings)[1], "test-session")
            with patch("conversations.time.time", return_value=120):
                newer, session, history = store.begin(settings)
                self.assertNotEqual(generation, newer)
                self.assertIsNone(session)
                self.assertEqual(history, [])
                store.remember(newer, "unlimited")
            with patch("conversations.time.time", return_value=99999999):
                self.assertEqual(store.begin({"session_mode": "until_cleared"})[1], "unlimited")
        clear_conversations(self.config)
        self.assertIsNone(Conversation(self.config, "gemini").snapshot()[1])
        self.assertIsNone(Conversation(self.config, "claude_cli").snapshot()[1])

    def test_explicit_boolean_required_for_follow_up_and_malformed_json_is_not_spoken(self):
        settings = {"follow_up_enabled": True, "max_words": 40}
        result = parse_reply('{"response":"Which city?","needs_follow_up":true}', settings)
        self.assertTrue(result["needs_follow_up"])
        self.assertEqual(result["response"], "Which city?")
        self.assertFalse(parse_reply('{"response":"Which city?","needs_follow_up":"true"}', settings)["needs_follow_up"])
        self.assertFalse(parse_reply("Which city?", settings)["needs_follow_up"])
        self.assertEqual(parse_reply('{"response":', settings)["response"], "")
        self.assertFalse(parse_reply("Which city?", {})["needs_follow_up"])

    def test_greeting_question_keeps_listening_when_model_flag_is_wrong(self):
        settings = {"follow_up_enabled": True, "max_words": 40}
        result = parse_reply('{"response":"Hello! How can I help you today?","needs_follow_up":false}', settings)
        self.assertTrue(result["needs_follow_up"])
        self.assertEqual(result["response"], "Hello! How can I help you today?")
        final = parse_reply('{"response":"Hello! It is nice to hear from you.","needs_follow_up":false}', settings)
        self.assertFalse(final["needs_follow_up"])

    @patch.dict("os.environ", {"GEMINI_API_KEY": "fake-test-key"})
    @patch("llm_fallback.build_opener")
    def test_gemini_retains_turns_and_clear_discards_them(self, build):
        response = build.return_value.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps({"candidates": [{"content": {"parts": [
            {"text": '{"response":"Which city?","needs_follow_up":true}'}]}}]}).encode()
        settings = {"enabled": True, "follow_up_enabled": True, "session_mode": "until_cleared"}
        first = answer_unmatched("suggest a place", settings, self.config.parent, self.config)
        self.assertTrue(first["needs_follow_up"])
        self.assertEqual(first["status"], "ok")
        second = answer_unmatched("Paris", dict(settings, _continuation_generation=first["conversation_generation"]), self.config.parent, self.config)
        self.assertEqual(second["status"], "ok")
        payload = json.loads(build.return_value.open.call_args.args[0].data)
        self.assertEqual([item["role"] for item in payload["contents"]], ["user", "model", "user"])
        self.assertEqual(payload["contents"][-1]["parts"][0]["text"], "Paris")
        self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
        clear_conversations(self.config)
        build.return_value.open.reset_mock()
        stale = answer_unmatched("Paris", dict(settings, _continuation_generation=first["conversation_generation"]), self.config.parent, self.config)
        self.assertEqual(stale["status"], "cancelled")
        build.return_value.open.assert_not_called()
        answer_unmatched("new topic", settings, self.config.parent, self.config)
        payload = json.loads(build.return_value.open.call_args.args[0].data)
        self.assertEqual(len(payload["contents"]), 1)

    def test_invalid_duration_and_follow_up_options_rejected(self):
        for settings in ({"session_mode": "forever?"}, {"session_seconds": 0}, {"follow_up_timeout_seconds": 200}, {"follow_up_enabled": "yes"}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                validate_llm_settings(settings)

    def test_status_has_no_transcript_and_animation_distinguishes_turns(self):
        status = ListeningStatus(self.config)
        with patch("listening_status.time.time", return_value=100):
            status.write("follow_up", 10)
        data = status.read()
        self.assertEqual(set(data), {"phase", "deadline", "updated"})
        frame = icon_frame(data, True, 105)
        self.assertEqual(frame["glyph"], "2")
        self.assertIn("5s", frame["label"])
        self.assertLess(frame["extent"], 359)
        self.assertEqual(icon_frame(data, True, 111)["glyph"], "B")
        self.assertEqual(icon_frame({"phase": "first"}, True, 100)["glyph"], "1")
        self.assertEqual(icon_frame(data, False, 100)["label"], "Listener off")


class FollowUpCaptureTests(unittest.TestCase):
    def setUp(self):
        self.calls, self.states, self.events = [], [], []
        bus = EventBus()
        bus.subscribe(self.events.append)
        self.trigger = {"id": "bobo", "phrase": "hey bobo", "event": "voice.command", "cooldown_seconds": 2,
                        "min_confidence": 0.8, "capture_arguments": True,
                        "llm_fallback": {"enabled": True, "provider": "claude_cli", "model": "haiku"},
                        "actions": [{"kind": "callback", "target": "current_time", "sentences": ["what is time"]}]}
        self.detector = CommandDetector([self.trigger], bus, on_action=lambda *args: self.calls.append(args),
                                        on_state=lambda phase, timeout=None: self.states.append((phase, timeout)))

    def test_follow_up_needs_no_wake_and_routes_to_same_llm_even_if_it_matches_action(self):
        self.detector.begin_follow_up(self.trigger, 0, 10, "test-generation")
        transcript = [{"word": word, "start": 1 + i * .2, "end": 1.1 + i * .2, "conf": 1} for i, word in enumerate("what is time".split())]
        self.detector.observe({}, transcript, 3)
        self.assertEqual(len(self.calls), 1)
        rule, event, _ = self.calls[0]
        self.assertEqual(rule["kind"], "llm")
        self.assertEqual(rule["settings"]["_continuation_generation"], "test-generation")
        self.assertTrue(event["follow_up"])
        self.assertIn(("follow_up", 10), self.states)

    def test_follow_up_uses_configured_threshold_and_never_sends_empty_input(self):
        self.detector.begin_follow_up(self.trigger, 0, 10, "generation")
        self.detector.observe({}, [], 6)
        self.assertIsNotNone(self.detector.active)
        self.detector.observe({}, [], 10)
        self.assertIsNone(self.detector.active)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.events[0]["reason"], "follow_up_timeout")
        self.assertEqual(self.states[-1][0], "wake")

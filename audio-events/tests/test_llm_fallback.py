import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from commands import CommandDetector
from events import EventBus
from llm_fallback import answer_unmatched, concise_reply, read_api_key, save_api_key, validate_llm_settings
from vocabulary import uses_focused_vocabulary


SETTINGS = {"enabled": True, "model": "gemini-3.5-flash-lite", "max_words": 12}


class GeminiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    @patch.dict(os.environ, {"GEMINI_API_KEY": "fake-test-key"})
    @patch("llm_fallback.build_opener")
    def test_only_command_text_is_sent_and_reply_is_bounded(self, build):
        response = build.return_value.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": "private thought", "thought": True},
            {"text": " ".join(["word"] * 30)},
        ]}}]}).encode()
        result = answer_unmatched("explain gravity", SETTINGS, self.root)
        self.assertEqual(result["status"], "ok")
        self.assertLessEqual(len(result["response"].split()), 12)
        self.assertNotIn("private thought", result["response"])
        request = build.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header("X-goog-api-key"), "fake-test-key")
        self.assertTrue(request.full_url.startswith("https://generativelanguage.googleapis.com/"))
        self.assertNotIn("fake-test-key", request.full_url)
        payload = json.loads(request.data)
        self.assertEqual(payload["contents"], [{"role": "user", "parts": [{"text": "explain gravity"}]}])
        self.assertNotIn("tools", payload)
        self.assertIn("12 words", payload["systemInstruction"]["parts"][0]["text"])

    @patch("llm_fallback.build_opener")
    def test_disabled_or_missing_key_never_opens_the_network(self, build):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), tempfile.TemporaryDirectory() as folder:
            result = answer_unmatched("hello", {"enabled": False}, Path(folder))
            self.assertEqual(result["status"], "disabled")
            result = answer_unmatched("hello", SETTINGS, Path(folder))
            self.assertEqual(result["status"], "error")
            self.assertIn("API key", result["response"])
        build.assert_not_called()

    @patch.dict(os.environ, {"GEMINI_API_KEY": "fake-test-key"})
    @patch("llm_fallback.build_opener")
    def test_quota_network_and_filtered_results_return_spoken_errors(self, build):
        open_request = build.return_value.open
        for error in (HTTPError("https://example.invalid", 429, "quota", {}, io.BytesIO(b"secret")), URLError("unreachable")):
            open_request.side_effect = error
            result = answer_unmatched("hello", SETTINGS, self.root)
            self.assertEqual(result["status"], "error")
            self.assertNotIn("secret", result["response"])
        open_request.side_effect = None
        response = open_request.return_value.__enter__.return_value
        response.read.return_value = b'{"candidates":[{"finishReason":"SAFETY"}]}'
        self.assertEqual(answer_unmatched("hello", SETTINGS, self.root)["status"], "error")

    def test_key_storage_is_separate_and_environment_takes_priority(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            folder = Path(folder)
            save_api_key(folder, "local-test-key")
            self.assertEqual(read_api_key(folder), "local-test-key")
            with patch.dict(os.environ, {"GEMINI_API_KEY": "environment-test-key"}):
                self.assertEqual(read_api_key(folder), "environment-test-key")
            self.assertEqual(len(list(folder.iterdir())), 1)

    def test_settings_reject_unsafe_models_and_unbounded_replies(self):
        for settings in ({"model": "https://example.com"}, {"enabled": "yes"}, {"max_words": 1000}, {"max_words": True}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                validate_llm_settings(settings)
        self.assertLessEqual(len(concise_reply("a" * 800, 40)), 500)


class FallbackRoutingTests(unittest.TestCase):
    def recognize(self, text, fallback=True, source="microphone", confidence=1, provider="gemini"):
        calls, events = [], []
        trigger = {"id": "bobo", "phrase": "hey bobo", "event": "voice_command.received", "min_confidence": 0.8,
                   "cooldown_seconds": 2, "capture_arguments": True, "llm_fallback": dict(SETTINGS, enabled=fallback),
                   "actions": [{"kind": "callback", "target": "current_time", "sentences": ["what is time"]}]}
        if provider == "claude_cli":
            trigger["llm_fallback"].update(provider=provider, model="haiku")
        bus = EventBus()
        bus.subscribe(events.append)
        detector = CommandDetector([trigger], bus, source=source, on_action=lambda *args: calls.append(args))
        wake = {"result": [{"word": "hey", "end": 0.3, "conf": 1}, {"word": "bobo", "end": 0.7, "conf": 1}]}
        transcript = [{"word": word, "start": 1 + index / 10, "end": 1.1 + index / 10, "conf": confidence}
                      for index, word in enumerate(text.split())]
        detector.observe(wake, transcript, 4)
        if detector.active:
            detector.observe({}, transcript, 6)
        return calls, events

    def test_local_actions_take_priority_and_unmatched_text_uses_llm(self):
        calls, _ = self.recognize("what is time")
        self.assertEqual(calls[0][0]["kind"], "callback")
        calls, _ = self.recognize("explain gravity")
        self.assertEqual(calls[0][0]["kind"], "llm")
        self.assertEqual(calls[0][1]["input"], "explain gravity")
        self.assertFalse(uses_focused_vocabulary({"vocabulary": {"enabled": True}, "llm_fallback": SETTINGS}))

    def test_disabled_wav_empty_and_rejected_local_matches_never_use_llm(self):
        for args in (("hello", False, "microphone", 1), ("hello", True, "wav", 1),
                     ("", True, "microphone", 1), ("what is time", True, "microphone", 0.4)):
            with self.subTest(args=args):
                calls, _ = self.recognize(*args)
                self.assertEqual(calls, [])

    def test_claude_fallback_preserves_local_priority_and_provider_identity(self):
        calls, _ = self.recognize("what is time", provider="claude_cli")
        self.assertEqual(calls[0][0]["kind"], "callback")
        calls, _ = self.recognize("what did i ask before", provider="claude_cli")
        self.assertEqual(calls[0][0]["provider"], "claude_cli")
        self.assertEqual(calls[0][0]["target"], "haiku")

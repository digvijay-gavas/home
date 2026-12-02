import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from claude_fallback import ClaudeConversation, answer_claude, clear_claude_conversation, cli_command
from llm_fallback import answer_unmatched, validate_llm_settings


SETTINGS = {"enabled": True, "provider": "claude_cli", "model": "haiku", "max_words": 12}


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Path(self.directory.name) / "bobo.json"

    @patch("claude_fallback.cli_command", return_value=["claude.exe"])
    @patch("claude_fallback.subprocess.run")
    def test_queries_resume_only_bobos_session_across_instances_and_clear(self, run, resolve):
        run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({"result": "Acknowledged."}))
        first = answer_claude("remember violet", SETTINGS, self.config)
        self.assertEqual(first["status"], "ok")
        command = run.call_args.args[0]
        first_id = command[command.index("--session-id") + 1]
        self.assertNotIn("--continue", command)
        self.assertIn("--safe-mode", command)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", command)
        self.assertEqual(run.call_args.kwargs["input"], "remember violet")
        self.assertNotIn("remember violet", command)
        self.assertNotIn("GEMINI_API_KEY", run.call_args.kwargs["env"])
        self.assertEqual(run.call_args.kwargs["cwd"], self.config.resolve().with_suffix(".claude.work"))
        self.assertEqual(ClaudeConversation(self.config).snapshot()[1], first_id)

        answer_claude("what color", SETTINGS, self.config)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--resume") + 1], first_id)
        clear_claude_conversation(self.config)
        answer_claude("start again", SETTINGS, self.config)
        command = run.call_args.args[0]
        self.assertNotEqual(command[command.index("--session-id") + 1], first_id)
        self.assertNotIn("--resume", command)

    @patch("claude_fallback.cli_command", return_value=["claude.exe"])
    @patch("claude_fallback.subprocess.run")
    def test_clear_during_a_request_prevents_restoring_context_or_speaking_old_answer(self, run, resolve):
        def complete(*args, **kwargs):
            clear_claude_conversation(self.config)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"result": "Old answer."}))
        run.side_effect = complete
        result = answer_claude("question", SETTINGS, self.config)
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("Old answer", result["response"])
        self.assertIsNone(ClaudeConversation(self.config).snapshot()[1])

    @patch("claude_fallback.cli_command", return_value=["claude.exe"])
    @patch("claude_fallback.subprocess.run")
    def test_errors_are_short_do_not_leak_output_and_do_not_save_a_session(self, run, resolve):
        for output in (SimpleNamespace(returncode=1, stdout="secret CLI details"),
                       SimpleNamespace(returncode=0, stdout='{"is_error":true,"result":"secret"}'),
                       SimpleNamespace(returncode=0, stdout="not json")):
            with self.subTest(output=output):
                run.return_value = output
                result = answer_claude("hello", SETTINGS, self.config)
                self.assertEqual(result["status"], "error")
                self.assertNotIn("secret", result["response"])
                self.assertIsNone(ClaudeConversation(self.config).snapshot()[1])
        run.side_effect = subprocess.TimeoutExpired("claude", 60)
        self.assertIn("too long", answer_claude("hello", SETTINGS, self.config)["response"])

    @patch("claude_fallback.cli_command", return_value=["claude.exe"])
    @patch("claude_fallback.subprocess.run")
    def test_reply_is_bounded_and_sessions_are_separate_per_config(self, run, resolve):
        run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({"result": " ".join(["word"] * 100)}))
        reply = answer_claude("hello", SETTINGS, self.config)
        self.assertLessEqual(len(reply["response"].split()), SETTINGS["max_words"])
        other = self.config.with_name("other.json")
        self.assertIsNone(ClaudeConversation(other).snapshot()[1])

    @patch("llm_fallback.build_opener")
    @patch("llm_fallback.read_api_key")
    @patch("claude_fallback.answer_claude", return_value={"status": "ok", "response": "Hello."})
    def test_provider_dispatch_never_uses_gemini_key_or_network(self, claude, key, network):
        answer_unmatched("hello", SETTINGS, self.config.parent, self.config)
        claude.assert_called_once_with("hello", SETTINGS, self.config)
        key.assert_not_called()
        network.assert_not_called()
        validate_llm_settings(SETTINGS)
        with self.assertRaises(ValueError):
            validate_llm_settings(dict(SETTINGS, provider="unknown"))
        with self.assertRaises(ValueError):
            validate_llm_settings(dict(SETTINGS, model="--arbitrary-flag"))

    @patch("claude_fallback.shutil.which", return_value=None)
    def test_missing_cli_returns_setup_guidance(self, which):
        result = answer_claude("hello", SETTINGS, self.config)
        self.assertIn("Install Claude CLI", result["response"])

    @patch("claude_fallback.shutil.which")
    def test_npm_shim_resolves_native_binary_without_shell(self, which):
        shim = Path(self.directory.name) / "claude.cmd"
        native = shim.parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        native.parent.mkdir(parents=True)
        native.touch()
        which.return_value = str(shim)
        self.assertEqual(cli_command(), [str(native)])

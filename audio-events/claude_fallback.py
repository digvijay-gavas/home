"""A dedicated, resumable Claude CLI conversation for spoken questions."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import uuid

from conversations import Conversation, parse_reply, reply_instruction


DEFAULT_CLAUDE_MODEL = "haiku"


def cli_command():
    """Resolve native installs and npm shims without executing a shell."""
    executable = shutil.which("claude")
    if not executable:
        raise FileNotFoundError("Claude CLI is not on PATH")
    path = Path(executable)
    if path.suffix.lower() in (".cmd", ".bat", ".ps1"):
        package = path.parent / "node_modules/@anthropic-ai/claude-code"
        native = package / "bin/claude.exe"
        if native.is_file():
            return [str(native)]
        script = package / "cli.js"
        node = shutil.which("node")
        if node and script.is_file():
            return [node, str(script)]
        raise FileNotFoundError("Install a native or npm Claude CLI")
    return [str(path)]


class ClaudeConversation(Conversation):
    pass


def clear_claude_conversation(config_path):
    ClaudeConversation(config_path).clear()


def answer_claude(text, settings, config_path):
    try:
        command = list(cli_command())
        store = ClaudeConversation(config_path)
        generation, previous, _ = store.begin(settings)
        if settings.get("_continuation_generation", generation) != generation:
            return {"status": "cancelled", "response": "The conversation ended. Please use the wake phrase to start again."}
        session = previous or str(uuid.uuid4())
        # No repository context, plugins, hooks, MCP, or executable tools.
        work = store.path.with_suffix(".work")
        work.mkdir(exist_ok=True)
        command += ["--print", "--output-format", "json", "--safe-mode",
                    "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                    "--disable-slash-commands", "--permission-mode", "dontAsk",
                    "--model", settings.get("model", DEFAULT_CLAUDE_MODEL),
                    "--system-prompt", reply_instruction(settings),
                    "--system-prompt-snapshot", "off",
                    "--resume" if previous else "--session-id", session]
        env = os.environ.copy()
        # Never forward the separate Gemini credential to the Claude process.
        env.pop("GEMINI_API_KEY", None)
        completed = subprocess.run(command, input=text.strip(), text=True, encoding="utf-8",
                                   capture_output=True, timeout=60, cwd=work, env=env,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if completed.returncode or len(completed.stdout) > 1_000_000:
            return {"status": "error", "response": "Claude CLI could not answer. Check its login and usage limits, or clear the Claude conversation."}
        body = json.loads(completed.stdout)
        if body.get("is_error"):
            return {"status": "error", "response": "Claude could not answer. Check its login and usage limits, or clear the Claude conversation."}
        reply = parse_reply(body.get("result", ""), settings)
        if not reply["response"]:
            return {"status": "error", "response": "Claude returned no spoken reply. Please try again."}
        if not store.remember(generation, session):
            return {"status": "cancelled", "response": "The Claude conversation was cleared. Please ask again."}
        return {"status": "ok", **reply, "conversation_generation": generation}
    except FileNotFoundError:
        return {"status": "error", "response": "Install Claude CLI and sign in, then restart Bobo."}
    except subprocess.TimeoutExpired:
        return {"status": "error", "response": "Claude took too long to answer. Please try again."}
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        return {"status": "error", "response": "Could not use the Claude conversation. Check Claude CLI or clear the conversation."}

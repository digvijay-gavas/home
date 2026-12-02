"""A dedicated, resumable Claude CLI conversation for spoken questions."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import uuid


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


class ClaudeConversation:
    def __init__(self, config_path):
        self.path = Path(config_path).resolve().with_suffix(".claude.sqlite3")

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.execute("CREATE TABLE IF NOT EXISTS conversation (id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT NOT NULL, session TEXT)")
        connection.execute("INSERT OR IGNORE INTO conversation VALUES (1, ?, NULL)", (str(uuid.uuid4()),))
        connection.commit()
        return connection

    def snapshot(self):
        connection = self.connect()
        try:
            return connection.execute("SELECT generation, session FROM conversation WHERE id=1").fetchone()
        finally:
            connection.close()

    def remember(self, generation, session):
        connection = self.connect()
        try:
            with connection:
                updated = connection.execute("UPDATE conversation SET session=? WHERE id=1 AND generation=?", (session, generation))
            return updated.rowcount == 1
        finally:
            connection.close()

    def clear(self):
        connection = self.connect()
        try:
            with connection:
                connection.execute("UPDATE conversation SET generation=?, session=NULL WHERE id=1", (str(uuid.uuid4()),))
        finally:
            connection.close()


def clear_claude_conversation(config_path):
    ClaudeConversation(config_path).clear()


def answer_claude(text, settings, config_path):
    from llm_fallback import concise_reply, DEFAULT_WORDS

    try:
        command = list(cli_command())
        store = ClaudeConversation(config_path)
        generation, previous = store.snapshot()
        session = previous or str(uuid.uuid4())
        # No repository context, plugins, hooks, MCP, or executable tools.
        work = store.path.with_suffix(".work")
        work.mkdir(exist_ok=True)
        limit = settings.get("max_words", DEFAULT_WORDS)
        command += ["--print", "--output-format", "json", "--safe-mode",
                    "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                    "--disable-slash-commands", "--permission-mode", "dontAsk",
                    "--model", settings.get("model", DEFAULT_CLAUDE_MODEL),
                    "--system-prompt", f"You are Bobo, a spoken assistant. Answer in at most {limit} words, in one or two plain-text sentences. Admit uncertainty. You cannot access files or run commands.",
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
        reply = concise_reply(body.get("result", ""), limit)
        if not reply:
            return {"status": "error", "response": "Claude returned no spoken reply. Please try again."}
        if not store.remember(generation, session):
            return {"status": "cancelled", "response": "The Claude conversation was cleared. Please ask again."}
        return {"status": "ok", "response": reply}
    except FileNotFoundError:
        return {"status": "error", "response": "Install Claude CLI and sign in, then restart Bobo."}
    except subprocess.TimeoutExpired:
        return {"status": "error", "response": "Claude took too long to answer. Please try again."}
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        return {"status": "error", "response": "Could not use the Claude conversation. Check Claude CLI or clear the conversation."}

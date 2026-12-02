"""Local LLM session lifetime and explicit follow-up protocol."""

import json
from pathlib import Path
import sqlite3
import time
import uuid


def session_mode(settings):
    return settings.get("session_mode", "until_cleared" if settings.get("provider") == "claude_cli" else "timed")


def reply_instruction(settings):
    instruction = (f"You are Bobo, a spoken assistant. Answer in at most {settings.get('max_words', 40)} words, "
                   "using one or two concise plain-text sentences. Admit uncertainty. You cannot access files or run commands. ")
    if settings.get("follow_up_enabled", False):
        instruction += ('Return ONLY a JSON object with "response" (the words to speak) and "needs_follow_up" (a boolean). '
                        'Set needs_follow_up=true whenever you ask the user a question or invite their next reply, '
                        'including greetings such as "How can I help you?". When essential information is missing, '
                        'ask one short question and set needs_follow_up=true. '
                        'Use needs_follow_up=false only when your reply is complete and no answer is expected. '
                        'Do not end a final answer with an unnecessary question or invitation.')
    return instruction


def parse_reply(text, settings):
    from llm_fallback import concise_reply
    follow_up = False
    if settings.get("follow_up_enabled", False):
        raw = text.strip()
        if raw.startswith("```") and raw.endswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
        try:
            structured = json.loads(raw)
        except ValueError:
            structured = None
        if isinstance(structured, dict) and isinstance(structured.get("response"), str):
            text = structured["response"]
            follow_up = structured.get("needs_follow_up") is True
            # A valid but contradictory false flag must not close the mic
            # immediately after a spoken question (e.g. "How can I help?").
            if structured.get("needs_follow_up") is False and text.rstrip().endswith("?"):
                follow_up = True
        elif raw.startswith(("{", "[")):
            # Do not speak partial JSON or open the mic on malformed control data.
            text = ""
    return {"response": concise_reply(text, settings.get("max_words", 40)), "needs_follow_up": follow_up}


class Conversation:
    def __init__(self, config_path, provider="claude_cli"):
        self.provider = provider
        self.path = Path(config_path).resolve().with_suffix(".claude.sqlite3" if provider == "claude_cli" else ".gemini.sqlite3")

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE IF NOT EXISTS conversation (id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT NOT NULL, session TEXT)")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation)")}
            for name, declaration in (("last_used", "REAL NOT NULL DEFAULT 0"), ("messages", "TEXT NOT NULL DEFAULT '[]'")):
                if name not in columns:
                    connection.execute(f"ALTER TABLE conversation ADD COLUMN {name} {declaration}")
            connection.execute("INSERT OR IGNORE INTO conversation (id,generation,session) VALUES (1,?,NULL)", (str(uuid.uuid4()),))
            connection.commit()
            return connection
        except Exception:
            connection.close()
            raise

    def begin(self, settings):
        connection = self.connect()
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                generation, session, last_used, messages = connection.execute("SELECT generation,session,last_used,messages FROM conversation WHERE id=1").fetchone()
                if session_mode(settings) == "timed" and time.time() - last_used >= settings.get("session_seconds", 300):
                    generation, session, messages = str(uuid.uuid4()), None, "[]"
                    connection.execute("UPDATE conversation SET generation=?,session=NULL,messages='[]',last_used=0 WHERE id=1", (generation,))
            return generation, session, json.loads(messages)
        finally:
            connection.close()

    def snapshot(self):
        generation, session, _ = self.begin({"session_mode": "until_cleared"})
        return generation, session

    def remember(self, generation, session, messages=None):
        connection = self.connect()
        try:
            with connection:
                updated = connection.execute("UPDATE conversation SET session=?,last_used=?,messages=? WHERE id=1 AND generation=?",
                                             (session, time.time(), json.dumps((messages or [])[-40:]), generation))
            return updated.rowcount == 1
        finally:
            connection.close()

    def clear(self):
        connection = self.connect()
        try:
            with connection:
                connection.execute("UPDATE conversation SET generation=?,session=NULL,messages='[]',last_used=0 WHERE id=1", (str(uuid.uuid4()),))
        finally:
            connection.close()

    def current(self, generation):
        return self.snapshot()[0] == generation


def clear_conversations(config_path):
    for provider in ("claude_cli", "gemini"):
        Conversation(config_path, provider).clear()

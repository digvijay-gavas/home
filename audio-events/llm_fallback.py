"""Opt-in text-only LLM replies for unmatched voice commands."""

import json
import os
from pathlib import Path
import re
import tempfile
import sqlite3
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, Request
from conversations import Conversation, parse_reply, reply_instruction

DEFAULT_MODEL = "gemini-3.5-flash-lite"
KEY_FILENAME = "gemini-api-key.txt"
DEFAULT_WORDS = 40


def fallback_model(settings):
    return settings.get("model", "haiku" if settings.get("provider") == "claude_cli" else DEFAULT_MODEL)


def validate_llm_settings(settings):
    if not isinstance(settings, dict):
        raise ValueError("LLM fallback must be an object")
    if type(settings.get("enabled", False)) is not bool:
        raise ValueError("Enable LLM fallback must be true or false")
    provider = settings.get("provider", "gemini")
    if provider not in ("gemini", "claude_cli"):
        raise ValueError("Choose Gemini or Claude CLI")
    model = fallback_model(settings)
    pattern = r"gemini-[a-z0-9._-]{1,100}" if provider == "gemini" else r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}"
    if not isinstance(model, str) or not re.fullmatch(pattern, model):
        raise ValueError("Enter a valid model ID for the selected provider")
    count = settings.get("max_words", DEFAULT_WORDS)
    if type(count) is not int or not 5 <= count <= 80:
        raise ValueError("Reply length must be between 5 and 80 words")
    if settings.get("session_mode", "timed") not in ("timed", "until_cleared"):
        raise ValueError("Choose a timed session or until cleared")
    for field, default, low, high in (("session_seconds", 300, 5, 86400), ("follow_up_timeout_seconds", 10, 3, 120)):
        value = settings.get(field, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{field} must be between {low} and {high} seconds")
    if type(settings.get("follow_up_enabled", False)) is not bool:
        raise ValueError("Follow-up listening must be true or false")


def read_api_key(config_dir):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        try:
            with (Path(config_dir) / KEY_FILENAME).open(encoding="utf-8-sig") as source:
                key = source.read(4097).strip()
        except FileNotFoundError:
            return ""
    if len(key) > 4096 or any(character.isspace() for character in key):
        raise ValueError("Check the saved Gemini API key")
    return key


def save_api_key(config_dir, key):
    key = key.strip()
    if not key or len(key) > 4096 or any(character.isspace() for character in key):
        raise ValueError("Enter a valid Gemini API key")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=config_dir, delete=False) as output:
            temporary = Path(output.name)
            output.write(key)
        os.replace(temporary, Path(config_dir) / KEY_FILENAME)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def concise_reply(text, max_words):
    normalized = " ".join(text.split())
    tokens = normalized.split()
    if len(tokens) > max_words:
        normalized = " ".join(tokens[:max_words]).rstrip(".,;:") + "…"
    if len(normalized) > 500:
        normalized = normalized[:497].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    return normalized


def answer_unmatched(text, settings, config_dir, config_path=None):
    """Send command text and active conversation context. Never execute replies."""
    try:
        validate_llm_settings(settings)
        if not settings.get("enabled", False):
            return {"status": "disabled", "response": "LLM fallback is off."}
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            return {"status": "error", "response": "Please ask a shorter question."}
        if settings.get("provider") == "claude_cli":
            from claude_fallback import answer_claude
            return answer_claude(text, settings, config_path or Path(config_dir) / "config.json")
        key = read_api_key(config_dir)
        if not key:
            return {"status": "error", "response": "Add a Gemini API key in settings to use the fallback."}
        model = settings.get("model", DEFAULT_MODEL)
        store = Conversation(config_path or Path(config_dir) / "config.json", "gemini")
        generation, _, history = store.begin(settings)
        if settings.get("_continuation_generation", generation) != generation:
            return {"status": "cancelled", "response": "The conversation ended. Please use the wake phrase to start again."}
        contents = history + [{"role": "user", "parts": [{"text": text.strip()}]}]
        payload = {
            "systemInstruction": {"parts": [{"text": reply_instruction(settings)}]},
            "contents": contents,
            "generationConfig": {"maxOutputTokens": 512, "candidateCount": 1},
        }
        if settings.get("follow_up_enabled", False):
            payload["generationConfig"].update(responseMimeType="application/json", responseSchema={
                "type": "OBJECT", "properties": {"response": {"type": "STRING"}, "needs_follow_up": {"type": "BOOLEAN"}},
                "required": ["response", "needs_follow_up"],
            })
        request = Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
            method="POST",
        )
        with build_opener(NoRedirects()).open(request, timeout=15) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("Oversize response")
        body = json.loads(raw)
        candidates = body.get("candidates", [])
        candidate = candidates[0] if candidates else {}
        if candidate.get("finishReason") not in (None, "STOP", "MAX_TOKENS"):
            return {"status": "error", "response": "Gemini could not provide a reply to that question."}
        parts = candidate.get("content", {}).get("parts", [])
        raw_reply = " ".join(part.get("text", "") for part in parts if not part.get("thought"))
        reply = parse_reply(raw_reply, settings)
        if not reply["response"]:
            return {"status": "error", "response": "Gemini returned no spoken reply. Please try again."}
        if not store.remember(generation, "gemini", contents + [{"role": "model", "parts": [{"text": reply["response"]}]}]):
            return {"status": "cancelled", "response": "The conversation was cleared. Please ask again."}
        return {"status": "ok", **reply, "conversation_generation": generation}
    except HTTPError as error:
        if error.code == 429:
            message = "Gemini's request quota is busy or exhausted. Try again later."
        elif error.code in (401, 403):
            message = "Gemini rejected the API key or project access. Check the key in settings."
        elif error.code in (400, 404):
            message = "Gemini rejected the request or model. Check the model in settings."
        else:
            message = "Gemini is unavailable right now. Please try again later."
        error.close()
        return {"status": "error", "response": message}
    except (URLError, TimeoutError, OSError, sqlite3.Error):
        return {"status": "error", "response": "Could not reach Gemini. Check your internet connection."}
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        return {"status": "error", "response": "Check the Gemini settings or try your question again."}

"""Opt-in text-only LLM replies for unmatched voice commands."""

import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, Request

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
    """Send only the command text and a fixed instruction. Never execute replies."""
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
        max_words = settings.get("max_words", DEFAULT_WORDS)
        payload = {
            "systemInstruction": {"parts": [{"text": (
                f"You are Bobo, a spoken question-answer assistant. Reply in at most {max_words} words "
                "using one or two concise sentences of plain text. Admit uncertainty. "
                "Never claim you ran a command or accessed the user's computer."
            )}]},
            "contents": [{"role": "user", "parts": [{"text": text.strip()}]}],
            "generationConfig": {"maxOutputTokens": 512, "candidateCount": 1},
        }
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
        reply = concise_reply(" ".join(part.get("text", "") for part in parts if not part.get("thought")), max_words)
        if not reply:
            return {"status": "error", "response": "Gemini returned no spoken reply. Please try again."}
        return {"status": "ok", "response": reply}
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
    except (URLError, TimeoutError, OSError):
        return {"status": "error", "response": "Could not reach Gemini. Check your internet connection."}
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        return {"status": "error", "response": "Check the Gemini settings or try your question again."}

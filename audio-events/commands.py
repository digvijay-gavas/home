"""Audio-time command sessions. No microphone, GUI, or network dependencies."""

from datetime import datetime, timezone
import math
import uuid

from events import matching_phrases
from vocabulary import apply_aliases, uses_focused_vocabulary
from llm_fallback import fallback_model
from actions import match_action


class CommandDetector:
    def __init__(self, triggers, bus, feedback=lambda update: None, source="microphone", on_action=None, on_state=lambda phase, timeout=None: None):
        self.triggers = triggers
        self.bus = bus
        self.feedback = feedback
        self.source = source
        self.on_action = on_action
        self.active = None
        self.cooldowns = {}
        self.on_state = on_state

    def begin_follow_up(self, trigger, audio_time, timeout, generation):
        import copy
        trigger = copy.deepcopy(trigger)
        trigger["llm_fallback"]["_continuation_generation"] = generation
        trigger["argument_timeout_seconds"] = timeout
        trigger["max_argument_seconds"] = timeout
        self.active = {"id": str(uuid.uuid4()), "trigger": trigger, "confidence": 1,
                       "wake_end": audio_time, "input": "", "last_word_end": None,
                       "follow_up": True, "follow_up_deadline": audio_time + timeout,
                       "wake_cue_sent": True}
        self.on_state("follow_up", timeout)
        self._feedback("listening")

    def wake_match(self, wake_result, audio_time):
        if self.active is None:
            for match in matching_phrases(wake_result, self.triggers):
                if audio_time >= self.cooldowns.get(match[0]["id"], -math.inf):
                    return match
        return None

    def observe(self, wake_result, transcript, audio_time, speech_pending=False):
        match = self.wake_match(wake_result, audio_time)
        if match:
            trigger, matched, confidence = match
            self.active = {
                "id": str(uuid.uuid4()), "trigger": trigger, "confidence": confidence,
                "wake_end": matched[-1]["end"], "input": "", "last_word_end": None,
            }
            self._feedback("listening")
            self.on_state("first")
            if not trigger.get("capture_arguments", False):
                return self.finish(audio_time, "trigger_only")
        if self.active is None:
            return False
        session = self.active
        # Use word times, rather than searching the full transcript for the name:
        # the unrestricted decoder may spell Bobo differently.
        after_wake = [word for word in transcript if word["start"] >= session["wake_end"] - 0.08]
        # The focused decoder starts at the wake cut. A tiny leading unknown
        # there can be the tail of the wake word, not part of the command.
        if (after_wake and after_wake[0]["word"] == "[unk]" and
                after_wake[0]["end"] <= session["wake_end"] + 0.12):
            after_wake = after_wake[1:]
        argument_words = [word for word in after_wake if word["word"] != "[unk]"]
        text = " ".join(word["word"] for word in argument_words)
        vocabulary = session["trigger"].get("vocabulary", {})
        session["action_input_valid"] = bool(argument_words) and all(
            word["word"] != "[unk]" and word.get("conf", 0) >= session["trigger"]["min_confidence"]
            for word in after_wake
        )
        if vocabulary.get("enabled") or vocabulary.get("aliases"):
            session["raw_input"] = text
            text = apply_aliases(" ".join(word["word"] for word in after_wake), vocabulary)
        if text != session["input"]:
            session["input"] = text
            self._feedback("listening")
        if argument_words:
            session["last_word_end"] = argument_words[-1]["end"]
        trigger = session["trigger"]
        if session.get("follow_up") and audio_time >= session["follow_up_deadline"]:
            return self.finish(audio_time, "follow_up_timeout")
        capture_elapsed = audio_time - session.get("input_wait_start", session["wake_end"])
        if capture_elapsed >= trigger.get("max_argument_seconds", 15.0):
            return self.finish(audio_time, "max_duration")
        if session["last_word_end"] is not None:
            if not speech_pending and audio_time - session["last_word_end"] >= trigger.get("silence_seconds", 1.2):
                return self.finish(audio_time, "silence")
        elif capture_elapsed >= trigger.get("argument_timeout_seconds", 5.0):
            # Do not abandon speech already being decoded merely because the
            # first stable word has not arrived yet.
            if not speech_pending:
                return self.finish(audio_time, "no_input")
        return False

    def _feedback_payload(self, phase, reason=None):
        session = self.active
        trigger = session["trigger"]
        if trigger.get("show_feedback", False):
            return {"phase": phase, "session_id": session["id"], "phrase": trigger["phrase"],
                    "input": session["input"], "event": trigger["event"],
                    "cooldown_seconds": trigger["cooldown_seconds"], "reason": reason, "follow_up": session.get("follow_up", False)}
        return None

    def _feedback(self, phase, reason=None):
        payload = self._feedback_payload(phase, reason)
        if payload:
            self.feedback(payload)

    def finish(self, audio_time, reason):
        if self.active is None:
            return False
        session = self.active
        trigger = session["trigger"]
        event = {
            "id": session["id"], "type": trigger["event"],
            "timestamp": datetime.now(timezone.utc).isoformat(), "source": self.source,
            "trigger_id": trigger["id"], "phrase": trigger["phrase"],
            "confidence": round(session["confidence"], 4), "input": session["input"], "reason": reason,
        }
        if session.get("follow_up"):
            event["follow_up"] = True
        vocabulary = trigger.get("vocabulary", {})
        if vocabulary.get("enabled") or vocabulary.get("aliases"):
            event["raw_input"] = session.get("raw_input", "")
            event["recognition_mode"] = "event_vocabulary" if uses_focused_vocabulary(trigger) else "open_dictation"
        self.cooldowns[trigger["id"]] = audio_time + trigger["cooldown_seconds"]
        rule = None
        if self.on_action and self.source == "microphone" and reason == "silence":
            local_rule = None if session.get("follow_up") else match_action(trigger, event["input"])
            if local_rule and session.get("action_input_valid"):
                rule = local_rule
            fallback = trigger.get("llm_fallback", {})
            if local_rule is None and event["input"].strip() and fallback.get("enabled"):
                rule = {"kind": "llm", "target": fallback_model(fallback), "provider": fallback.get("provider", "gemini"), "settings": dict(fallback)}
        payload = self._feedback_payload("complete", reason)
        self.active = None
        if rule:
            self.on_state("thinking")
            self.on_action(rule, event, payload)
        else:
            self.on_state("wake")
            if payload:
                self.feedback(payload)
            self.bus.publish(event)
        return True

    def cancel(self, reason="audio_gap"):
        if self.active:
            self._feedback("cancelled", reason)
            self.active = None
            self.on_state("wake")

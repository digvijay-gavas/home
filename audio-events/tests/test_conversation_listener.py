"""Exercise asynchronous playback, capture arming, clear, and wall-clock expiry."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from conversations import Conversation, clear_conversations
import listener


class ListenerConversationTests(unittest.TestCase):
    def run_dialogue(self, outcome):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "model").mkdir()
            config = root / "config.json"
            llm = {"enabled": True, "provider": "gemini", "follow_up_enabled": True, "follow_up_timeout_seconds": 3}
            trigger = {"id": "bobo", "phrase": "hey bobo", "event": "voice.command", "cooldown_seconds": 1,
                       "min_confidence": .8, "capture_arguments": True, "llm_fallback": llm,
                       "audio_feedback": {"speak_response": True, "voice": "female"}}
            config.write_text(json.dumps({"model_path": "model", "sample_rate": 16000, "triggers": [trigger]}))
            stopped, armed, spoken = threading.Event(), threading.Event(), threading.Event()
            engines, calls, failures = [], [], []

            class Engine:
                def __init__(self, model, rate, detector, *args):
                    self.detector, self.audio_time = detector, 0
                    engines.append(self)

                def feed(self, data):
                    follow = data == b"answer"
                    self.audio_time += 2.5 if follow else 4
                    start = self.audio_time - (1.5 if follow else 3)
                    transcript = [{"word": "Paris" if follow else "travel", "start": start, "end": start + .2, "conf": 1}]
                    wake = {} if follow else {"result": [{"word": "hey", "start": 0, "end": .3, "conf": 1}, {"word": "bobo", "start": .3, "end": .7, "conf": 1}]}
                    self.detector.observe(wake, transcript, self.audio_time)

                def cancel(self):
                    self.detector.cancel()

                def begin_follow_up(self, trigger, timeout, generation):
                    if not spoken.is_set():
                        failures.append("Armed capture before the question was spoken")
                    self.detector.begin_follow_up(trigger, self.audio_time, timeout, generation)
                    armed.set()

            class Stream:
                def __init__(self, **kwargs):
                    self.callback = kwargs["callback"]

                def __enter__(self):
                    def feed():
                        self.callback(b"first", 0, None, None)
                        if not armed.wait(4):
                            failures.append("Follow-up was not armed")
                            stopped.set()
                            return
                        # begin_follow_up has returned before callback data is consumed.
                        if outcome == "reply":
                            self.callback(b"answer", 0, None, None)
                        else:
                            if outcome == "clear":
                                clear_conversations(config)
                            deadline = time.monotonic() + 4
                            while engines[0].detector.active is not None and time.monotonic() < deadline:
                                time.sleep(.05)
                            if engines[0].detector.active is not None:
                                failures.append("Follow-up capture did not stop")
                            stopped.set()
                    self.thread = threading.Thread(target=feed)
                    self.thread.start()
                    return self

                def __exit__(self, *args):
                    self.thread.join(5)

            def answer(text, settings, config_dir, config_path):
                calls.append((text, settings))
                store = Conversation(config_path, "gemini")
                generation, _, _ = store.begin(settings)
                store.remember(generation, "gemini")
                return {"status": "ok", "response": "Which city?" if len(calls) == 1 else "Enjoy Paris.",
                        "needs_follow_up": len(calls) == 1, "conversation_generation": generation}

            def speak(text, voice):
                self.assertEqual(voice, "female")
                spoken.set()
                if len(calls) == 2:
                    stopped.set()

            args = SimpleNamespace(config=config, wav=None, events=None, debug=False, check=False,
                                   validate_config=False, list_devices=False, device=None, duration=8)
            with patch("listener.RecognitionEngine", Engine), patch("listener.validate_vocabulary"), patch("vosk.Model"), \
                    patch("sounddevice.RawInputStream", Stream), patch("listener.answer_unmatched", side_effect=answer), \
                    patch("listener.speak_text", side_effect=speak), redirect_stdout(io.StringIO()):
                listener.main(stop_event=stopped, args=args)
            self.assertEqual(failures, [])
            self.assertEqual(len(calls), 2 if outcome == "reply" else 1)
            if outcome == "reply":
                self.assertEqual(calls[1][0], "Paris")
                self.assertIn("_continuation_generation", calls[1][1])

    def test_follow_up_is_armed_after_playback_and_answer_needs_no_wake(self):
        self.run_dialogue("reply")

    def test_silent_follow_up_expires_even_when_no_microphone_frames_arrive(self):
        self.run_dialogue("timeout")

    def test_menu_clear_ends_open_follow_up_capture(self):
        self.run_dialogue("clear")

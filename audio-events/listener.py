"""Local microphone -> wake phrase + arguments -> events and optional LLM replies."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import queue
import sys
import threading
import time
import wave

from commands import CommandDetector
from actions import run_action
from audio_feedback import play_clip, play_wake_cue, select_response, select_wake_audio, speak_text
from configuration import read_config
from events import EventBus, words
from event_log import EventLog, log_path
from recognition import RecognitionEngine
from vocabulary import grammar_phrases, trigger_vocabulary, uses_focused_vocabulary
from llm_fallback import answer_unmatched
from conversations import Conversation, session_mode
from listening_status import ListeningStatus

ROOT = Path(__file__).resolve().parent


def validate_vocabulary(model, config):
    for trigger in config["triggers"]:
        for word in words(trigger["phrase"]):
            if model.vosk_model_find_word(word) < 0:
                raise ValueError(f"Model does not know {word!r}; choose another model or phrase")
        if uses_focused_vocabulary(trigger):
            for phrase in grammar_phrases(trigger_vocabulary(trigger)):
                for word in words(phrase):
                    if model.vosk_model_find_word(word) < 0:
                        raise ValueError(f"Vocabulary for {trigger['id']!r}: model does not know {word!r}. "
                                         "Add a spoken alias made from known words, or choose another model.")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--device", help="Input device index or name (overrides config)")
    parser.add_argument("--check", action="store_true", help="Validate model/config without recording")
    parser.add_argument("--validate-config", action="store_true", help="Validate config/model without microphone access")
    parser.add_argument("--debug", action="store_true", help="Print final transcripts to stderr")
    parser.add_argument("--events", type=Path, help="Also append emitted events to a JSONL file")
    parser.add_argument("--wav", type=Path, help="Process a mono 16-bit PCM WAV instead of microphone")
    parser.add_argument("--duration", type=float, help="Stop microphone capture after this many seconds")
    args = parser.parse_args()
    if args.duration is not None and not 0 < args.duration < float("inf"):
        parser.error("--duration must be a finite positive number")
    return args


def main(feedback=lambda update: None, stop_event=None, args=None):
    args = args or parse_args()
    stop_event = stop_event or threading.Event()

    import sounddevice as sd
    from vosk import Model, SetLogLevel

    if args.list_devices:
        print(sd.query_devices())
        return
    config = read_config(args.config)
    model_path = args.config.resolve().parent / config["model_path"]
    if not model_path.is_dir():
        raise ValueError(f"Model missing: {model_path}. Run setup.ps1 first.")
    SetLogLevel(-1)
    model = Model(str(model_path))
    validate_vocabulary(model, config)
    if args.validate_config:
        print("Config and phrase vocabulary OK.", file=sys.stderr)
        return
    rate = config["sample_rate"]
    device = args.device if args.device is not None else config.get("device")
    if isinstance(device, str) and device.isdecimal():
        device = int(device)
    if args.check:
        sd.check_input_settings(device=device, channels=1, dtype="int16", samplerate=rate)
        print("Config, phrase vocabulary, model, and microphone settings OK.", file=sys.stderr)
        return
    bus = EventBus()
    history = EventLog(log_path(args.config))
    output_lock = threading.Lock()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bobo-action")
    action_slot = threading.BoundedSemaphore()
    audio_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bobo-playback")
    playing = threading.Event()
    playback_idle = threading.Event()
    playback_idle.set()
    disrupted = threading.Event()
    wake_output = threading.Event()
    audio = queue.Queue(maxsize=50)
    audio_lock = threading.Lock()
    audio_slots = threading.BoundedSemaphore(8)
    pending_playback = 0
    config_dir = args.config.resolve().parent
    status = ListeningStatus(args.config)
    continuations = queue.Queue()

    def state(phase, timeout=None):
        if not args.wav:
            status.write(phase, timeout)

    def discard_queued_audio():
        while True:
            try:
                audio.get_nowait()
            except queue.Empty:
                return

    def emit(event):
        line = json.dumps(event)
        print(line, flush=True)
        if not args.wav:
            try:
                history.append(event)
            except Exception as error:
                # A full disk or busy history must not disable wake detection.
                print(f"Could not save local event history: {error}", file=sys.stderr)
        if args.events:
            with args.events.open("a", encoding="utf-8") as output:
                output.write(line + "\n")

    def publish(event):
        with output_lock:
            emit(event)
            if args.wav or stop_event.is_set():
                return
            trigger = next((t for t in config["triggers"] if t["id"] == event["trigger_id"]), {})
            settings = trigger.get("audio_feedback", {})
            clip, spoken = select_wake_audio(settings) if event["reason"] == "trigger_only" else (None, None)
            spoken = spoken or select_response(settings, event)
            if clip or spoken:
                schedule_audio(clip=clip, spoken=spoken, voice=settings.get("voice", "default"))

    def schedule_audio(clip=None, spoken=None, cue=False, wake=False, voice="default"):
        nonlocal pending_playback
        if args.wav or stop_event.is_set() or not audio_slots.acquire(blocking=False):
            return None
        with audio_lock:
            if wake:
                if wake_output.is_set():
                    audio_slots.release()
                    return None
                wake_output.set()
            else:
                pending_playback += 1
                playing.set()
                playback_idle.clear()
                state("speaking")
            try:
                return audio_executor.submit(play_feedback, clip, spoken, cue, wake, voice)
            except RuntimeError:
                finish_playback(wake)
                return None

    def finish_playback(wake):
        nonlocal pending_playback
        # Caller holds audio_lock.
        if wake:
            wake_output.clear()
        else:
            pending_playback -= 1
            if pending_playback == 0:
                disrupted.set()
                playing.clear()
                playback_idle.set()
                state("off" if stop_event.is_set() else "wake")
        audio_slots.release()

    def play_feedback(clip, spoken, cue, wake, voice):
        try:
            if cue and not stop_event.is_set():
                try:
                    play_wake_cue()
                except OSError as error:
                    print(f"Could not play wake cue: {error}", file=sys.stderr)
            if clip and not stop_event.is_set():
                try:
                    play_clip(config_dir / clip)
                except Exception as error:
                    print(f"Could not play feedback clip: {error}", file=sys.stderr)
            if spoken and not stop_event.is_set():
                try:
                    speak_text(spoken, voice)
                except Exception as error:
                    print(f"Could not speak feedback: {error}", file=sys.stderr)
        finally:
            if not wake:
                # Allow speaker echo to fade before accepting new microphone input.
                stop_event.wait(0.25)
            with audio_lock:
                finish_playback(wake)

    def play_wake_feedback(trigger):
        settings = trigger["audio_feedback"]
        clip, spoken = select_wake_audio(settings)
        if clip or spoken:
            schedule_audio(clip=clip, spoken=spoken, wake=True, voice=settings.get("voice", "default"))
        elif not settings.get("clips") and not settings.get("spoken_text", "").strip():
            schedule_audio(cue=True, wake=True)

    bus.subscribe(publish)

    def on_action(rule, event, popup):
        trigger = next((t for t in config["triggers"] if t["id"] == event["trigger_id"]), {})
        settings = trigger.get("audio_feedback", {})
        speak_progress = settings.get("speak_response", False)
        last_queued = None
        spoken_updates = 0

        def progress(text):
            nonlocal last_queued, spoken_updates
            if popup:
                feedback(dict(popup, phase="running", action_result=True, response=text))
            if speak_progress and spoken_updates < 6:
                playback = schedule_audio(spoken=text, voice=settings.get("voice", "default"))
                if playback is not None:
                    last_queued = text
                    spoken_updates += 1
                    return playback
            return None

        def complete(result):
            event["action"] = {"kind": rule["kind"], "target": rule["target"], **result}
            if rule["kind"] == "llm":
                event["action"]["provider"] = rule.get("provider", "gemini")
            event["response"] = result["response"]
            if last_queued and last_queued == event["response"]:
                event["response_already_spoken"] = True
            if popup:
                feedback(dict(popup, action_result=True, response=result["response"]))
            bus.publish(event)
            if not playing.is_set():
                state("wake")

        if not action_slot.acquire(blocking=False):
            complete({"status": "busy", "response": "Another action is running. Try again when it finishes."})
            return

        def execute():
            try:
                try:
                    if rule.get("start_message", "").strip():
                        playback = progress(rule["start_message"].strip())
                        if playback is not None:
                            playback.result()
                    if stop_event.is_set():
                        result = {"status": "cancelled", "response": "Listener stopped before the action started."}
                    else:
                        if rule["kind"] == "llm":
                            result = answer_unmatched(event["input"], rule["settings"], config_dir, args.config)
                        else:
                            result = run_action(rule, event, config_dir, on_output=progress)
                except Exception as error:
                    result = {"status": "error", "response": str(error)[:2000]}
                complete(result)
                if (rule["kind"] == "llm" and result.get("status") == "ok" and
                        result.get("needs_follow_up") is True and rule["settings"].get("follow_up_enabled") and
                        settings.get("speak_response") and not stop_event.is_set()):
                    continuations.put((trigger["id"], dict(rule["settings"]), result.get("conversation_generation")))
            finally:
                action_slot.release()

        if popup:
            feedback(dict(popup, phase="running"))
        executor.submit(execute)
    debug = (lambda result: print(json.dumps(result), file=sys.stderr)) if args.debug else (lambda result: None)

    def make_engine(current, sample_rate):
        detector = CommandDetector(current["triggers"], bus, feedback, "wav" if args.wav else "microphone", on_action, state)
        cue = play_wake_feedback if not args.wav and any(
            t.get("audio_feedback", {}).get("wake_cue") for t in current["triggers"]
        ) else None
        return RecognitionEngine(model, sample_rate, detector, debug, cue, wake_output.is_set)

    if args.wav:
        with wave.open(str(args.wav), "rb") as recording:
            if recording.getnchannels() != 1 or recording.getsampwidth() != 2 or recording.getcomptype() != "NONE":
                raise ValueError("WAV must be uncompressed mono 16-bit PCM")
            engine = make_engine(config, recording.getframerate())
            while data := recording.readframes(1600):
                engine.feed(data)
            engine.end()
        executor.shutdown()
        audio_executor.shutdown()
        return

    engine = make_engine(config, rate)
    state("wake")

    def capture(data, frames, timing, status):
        if playing.is_set():
            return
        if status:
            disrupted.set()
            return
        try:
            audio.put_nowait(bytes(data))
        except queue.Full:
            disrupted.set()

    def signature():
        stat = args.config.stat()
        return stat.st_mtime_ns, stat.st_size

    previous = signature()
    next_check = time.monotonic() + 1
    with sd.RawInputStream(samplerate=rate, blocksize=int(rate / 10), device=device,
                           channels=1, dtype="int16", callback=capture):
        print("Listening for " + ", ".join(t["phrase"] for t in config["triggers"]) + ". Ctrl+C to stop.", file=sys.stderr)
        deadline = time.monotonic() + args.duration if args.duration else float("inf")
        try:
            while not stop_event.is_set() and time.monotonic() < deadline:
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + 1
                    try:
                        current_signature = signature()
                        if current_signature != previous:
                            previous = current_signature
                            updated = read_config(args.config)
                            if any(updated.get(key) != config.get(key) for key in ("device", "sample_rate", "model_path")):
                                raise ValueError("Microphone/model changes require restarting the listener")
                            validate_vocabulary(model, updated)
                            replacement = make_engine(updated, rate)
                            engine.detector.cancel("settings_changed")
                            engine = replacement
                            config = updated
                            disrupted.set()
                            print("Trigger settings reloaded locally.", file=sys.stderr)
                    except Exception as error:
                        print(f"Settings reload skipped: {error}", file=sys.stderr)
                if playing.is_set():
                    playback_idle.wait(0.05)
                    continue
                if disrupted.is_set():
                    disrupted.clear()
                    discard_queued_audio()
                    engine.cancel()
                    print("Audio reset: discarded backlog and unfinished input.", file=sys.stderr)
                # Arm follow-up capture only after speech playback and echo cleanup.
                while not continuations.empty():
                    trigger_id, llm_settings, generation = continuations.get_nowait()
                    trigger = next((t for t in config["triggers"] if t["id"] == trigger_id), None)
                    clean_settings = {k: v for k, v in llm_settings.items() if not k.startswith("_")}
                    if (trigger and trigger.get("llm_fallback") == clean_settings and generation and
                            Conversation(args.config, llm_settings.get("provider", "gemini")).current(generation)):
                        timeout = llm_settings.get("follow_up_timeout_seconds", 10)
                        if session_mode(llm_settings) == "timed":
                            timeout = min(timeout, llm_settings.get("session_seconds", 300))
                        discard_queued_audio()
                        engine.cancel()
                        engine.begin_follow_up(trigger, timeout, generation)
                        engine.detector.active["wall_deadline"] = time.monotonic() + timeout
                        engine.detector.active["next_generation_check"] = 0
                active = engine.detector.active
                if active and active.get("follow_up"):
                    if time.monotonic() >= active["wall_deadline"]:
                        engine.detector.finish(engine.audio_time, "follow_up_timeout")
                        engine.cancel()
                    elif time.monotonic() >= active["next_generation_check"]:
                        active["next_generation_check"] = time.monotonic() + 0.25
                        llm_settings = active["trigger"]["llm_fallback"]
                        if not Conversation(args.config, llm_settings.get("provider", "gemini")).current(llm_settings["_continuation_generation"]):
                            engine.detector.cancel("conversation_cleared")
                            engine.cancel()
                try:
                    data = audio.get(timeout=0.1)
                except queue.Empty:
                    continue
                if not playing.is_set() and not disrupted.is_set():
                    engine.feed(data)
        finally:
            stop_event.set()
            engine.detector.cancel("listener_stopped")
            state("off")
            executor.shutdown(wait=False)
            audio_executor.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nListener stopped.", file=sys.stderr)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)

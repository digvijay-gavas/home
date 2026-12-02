"""Settings editor only. Listening and transient feedback run separately."""

import argparse
import copy
from datetime import datetime
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import uuid

from configuration import read_config, save_config, validate_config
from actions import CALLBACKS, validate_actions
from audio_feedback import validate_audio_feedback
from feedback import FeedbackPopup
from event_log import EventLog, log_path
from runtime import AlreadyRunning, LocalSignal, claim_listener, listener_running, send_signal
from vocabulary import validate_vocabulary_settings
from llm_fallback import DEFAULT_MODEL, DEFAULT_WORDS, fallback_model, read_api_key, save_api_key, validate_llm_settings
from conversations import session_mode

ROOT = Path(__file__).resolve().parent
DEFAULTS = {"id": "", "phrase": "", "event": "voice_command.received", "min_confidence": 0.8,
            "cooldown_seconds": 2.0, "argument_timeout_seconds": 5.0, "silence_seconds": 1.2,
            "max_argument_seconds": 15.0, "capture_arguments": True, "show_feedback": True}
BOOL_FIELDS = ("capture_arguments", "show_feedback")
NUMBER_FIELDS = ("min_confidence", "cooldown_seconds", "argument_timeout_seconds", "silence_seconds", "max_argument_seconds")


class AudioEventsApp:
    def __init__(self, root, config_path):
        self.root = root
        self.config_path = Path(config_path).resolve()
        self.config = read_config(self.config_path)
        self.selected_id = None
        self.dirty = False
        self.vocabulary = {}
        self.actions = []
        self.audio_feedback = {}
        self.llm_fallback = {}
        self.saving = False
        self.closed = False
        self.mailbox = queue.Queue()
        self.history = EventLog(log_path(self.config_path))
        self.history_events = {}
        self.history_ids = []
        self.navigation_signals = {}
        self.next_history_check = 0
        self.history_note = tk.StringVar()
        self.service_status = tk.StringVar(value="Checking desktop listener…")
        self.fields = {key: tk.BooleanVar() if key in BOOL_FIELDS else tk.StringVar() for key in DEFAULTS}
        self.notice = tk.StringVar(value="Changes are saved locally. A running listener reloads trigger changes automatically.")
        self.popup = FeedbackPopup(root)
        self._build()
        self._refresh()
        self._select(self.config["triggers"][0]["id"])
        for variable in self.fields.values():
            variable.trace_add("write", self._mark_dirty)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(100, self._poll)

    def _build(self):
        root = self.root
        root.title("Bobo · Settings & event log")
        root.geometry("1060x820")
        root.minsize(990, 780)
        root.configure(bg="#f2f5f7")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f2f5f7")
        style.configure("TLabel", background="#f2f5f7", foreground="#203343", font=("Segoe UI", 10))
        style.configure("TCheckbutton", background="#f2f5f7", font=("Segoe UI", 10))
        style.configure("TButton", padding=(12, 7), font=("Segoe UI", 10))
        style.configure("Accent.TButton", background="#087f78", foreground="white")
        style.map("Accent.TButton", background=[("active", "#096b66"), ("disabled", "#809995")])
        style.configure("Treeview", font=("Segoe UI", 10), rowheight=32)
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), padding=7)
        style.map("Treeview", background=[("selected", "#d5eeeb")], foreground=[("selected", "#153d39")])
        header = tk.Frame(root, bg="#172d3b", padx=24, pady=18)
        header.pack(fill="x")
        tk.Label(header, text="BOBO / SETTINGS", bg="#172d3b", fg="#7edacf", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        tk.Label(header, text="Make it listen your way.", bg="#172d3b", fg="white", font=("Segoe UI", 22, "bold")).pack(anchor="w", pady=4)
        tk.Label(header, text="Settings and local event history. Optional LLM fallback sends unmatched command text to your chosen provider.",
                 bg="#172d3b", fg="#c5d8e3", font=("Segoe UI", 10)).pack(anchor="w")
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True)
        body = ttk.Frame(self.tabs, padding=22)
        self.tabs.add(body, text="Trigger settings")
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        left = ttk.Frame(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 22))
        ttk.Label(left, text="Your triggers", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(0, 10))
        self.triggers = ttk.Treeview(left, columns=("phrase", "event"), show="headings", height=6, selectmode="browse")
        for key, label in (("phrase", "Say this"), ("event", "Emit this event")):
            self.triggers.heading(key, text=label)
            self.triggers.column(key, width=180, minwidth=120)
        self.triggers.pack(fill="both", expand=True)
        self.triggers.bind("<<TreeviewSelect>>", self._on_select)
        controls = ttk.Frame(left)
        controls.pack(fill="x", pady=12)
        self.buttons = []
        for text, command in (("+ New", self.new), ("Delete", self.delete), ("Reload", self.reload)):
            button = ttk.Button(controls, text=text, command=command)
            button.pack(side="left", padx=(0, 6))
            self.buttons.append(button)
        ttk.Label(left, text="Start listening with start.bat.\nClosing settings does not stop the listener.\n\nFeedback appears only for triggers with\n“Show feedback popup” enabled.",
                  justify="left").pack(anchor="w", pady=(5, 0))

        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(1, weight=1)
        self.entries = []
        for index, (key, label) in enumerate([
            ("phrase", "Wake phrase"), ("event", "Event name"), ("id", "Trigger ID"),
            ("min_confidence", "Confidence (0–1)"), ("cooldown_seconds", "Cooldown / popup hold (s)"),
            ("argument_timeout_seconds", "Wait for input (s)"), ("silence_seconds", "End after silence (s)"),
            ("max_argument_seconds", "Maximum capture (s)")]):
            ttk.Label(right, text=label).grid(row=index, column=0, sticky="w", padx=(0, 10), pady=6)
            entry = ttk.Entry(right, textvariable=self.fields[key], font=("Segoe UI", 10))
            entry.grid(row=index, column=1, sticky="ew", pady=6)
            self.entries.append(entry)
        for index, (key, label) in enumerate((("capture_arguments", "Capture speech after this phrase"),
                                               ("show_feedback", "Show feedback popup")), start=8):
            check = ttk.Checkbutton(right, text=label, variable=self.fields[key])
            check.grid(row=index, column=0, columnspan=2, sticky="w", pady=7)
            self.entries.append(check)
        save = ttk.Button(right, text="Save trigger", style="Accent.TButton", command=self.save)
        save.grid(row=10, column=0, columnspan=2, sticky="ew", pady=(12, 7))
        preview = ttk.Button(right, text="Preview feedback", command=self.preview)
        preview.grid(row=11, column=0, columnspan=2, sticky="ew")
        self.vocabulary_button = ttk.Button(right, text="Edit speech vocabulary…", command=self.edit_vocabulary)
        self.vocabulary_button.grid(row=12, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        self.buttons.extend((save, preview, self.vocabulary_button))
        llm_button = ttk.Button(right, text="LLM fallback…", command=self.edit_llm_fallback)
        llm_button.grid(row=13, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        self.buttons.append(llm_button)
        editors = ttk.Frame(left)
        editors.pack(fill="x", pady=(10, 0))
        for label, command in (("Edit command actions…", self.edit_actions), ("Audio feedback…", self.edit_audio_feedback)):
            button = ttk.Button(editors, text=label, command=command)
            button.pack(side="left", padx=(0, 6))
            self.buttons.append(button)
        ttk.Label(body, textvariable=self.notice, wraplength=990).grid(row=1, column=0, columnspan=2, sticky="w", pady=(16, 0))
        self._build_history()

    def _build_history(self):
        tab = ttk.Frame(self.tabs, padding=22)
        self.tabs.add(tab, text="Event log")
        top = ttk.Frame(tab)
        top.pack(fill="x", pady=(0, 12))
        ttk.Label(top, textvariable=self.service_status, font=("Segoe UI", 11, "bold")).pack(side="left")
        ttk.Button(top, text="Clear history", command=self.clear_history).pack(side="right")
        ttk.Button(top, text="Refresh", command=lambda: self._refresh_history(force=True)).pack(side="right", padx=8)
        ttk.Label(tab, text="Completed microphone events · latest 200 shown · 1,000 retained locally").pack(anchor="w", pady=(0, 8))
        table = ttk.Frame(tab)
        table.pack(fill="both", expand=True)
        self.event_table = ttk.Treeview(table, columns=("time", "event", "phrase", "input"), show="headings", selectmode="browse", height=8)
        for key, title, width in (("time", "Time", 150), ("event", "Event", 230),
                                  ("phrase", "Wake phrase", 160), ("input", "Captured input", 390)):
            self.event_table.heading(key, text=title)
            self.event_table.column(key, width=width, minwidth=90)
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.event_table.yview)
        self.event_table.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.event_table.pack(side="left", fill="both", expand=True)
        self.event_table.bind("<<TreeviewSelect>>", self._show_event)
        ttk.Label(tab, text="Selected event", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(12, 4))
        self.event_details = tk.Text(tab, height=7, wrap="word", font=("Consolas", 10),
                                     bg="#e7edf1", fg="#203343", relief="flat", state="disabled")
        self.event_details.pack(fill="x")
        ttk.Label(tab, textvariable=self.history_note, wraplength=990).pack(anchor="w", pady=(10, 0))
        self._refresh_history(force=True)

    def _show_event(self, _=None):
        selection = self.event_table.selection()
        event = self.history_events.get(selection[0]) if selection else None
        self.event_details.configure(state="normal")
        self.event_details.delete("1.0", "end")
        if event:
            self.event_details.insert("1.0", json.dumps(event, indent=2, ensure_ascii=False))
        self.event_details.configure(state="disabled")

    def _refresh_history(self, force=False):
        self.next_history_check = time.monotonic() + 1
        try:
            running = listener_running(self.config_path)
            self.service_status.set("Desktop listener running" if running else
                                    "Desktop listener off · open start.bat to listen" if running is False else
                                    "Desktop listener status unavailable")
            events = self.history.latest()
            ids = [event["id"] for event in events]
            if force or ids != self.history_ids:
                selected = self.event_table.selection()
                self.history_events = {event["id"]: event for event in events}
                self.history_ids = ids
                self.event_table.delete(*self.event_table.get_children())
                for event in events:
                    try:
                        timestamp = datetime.fromisoformat(event["timestamp"]).astimezone().strftime("%d %b %H:%M:%S")
                    except (ValueError, KeyError):
                        timestamp = event.get("timestamp", "")
                    self.event_table.insert("", "end", iid=event["id"], values=(timestamp, event.get("type", ""),
                                            event.get("phrase", ""), event.get("input", "")))
                if ids:
                    self.event_table.selection_set(selected[0] if selected and selected[0] in ids else ids[0])
                self._show_event()
            prefix = f"{len(events)} events shown." if events else "No events yet. Start the listener, then say a wake phrase."
            self.history_note.set(prefix + " Stored only on this computer: " + str(self.history.path))
        except Exception as error:
            self.history_note.set("Could not refresh event history: " + str(error))

    def clear_history(self):
        if messagebox.askyesno("Clear local history", "Delete the locally saved event history, including captured input?", parent=self.root):
            try:
                self.history.clear()
                self._refresh_history(force=True)
            except Exception as error:
                messagebox.showerror("Cannot clear history", str(error), parent=self.root)

    def _mark_dirty(self, *_):
        self.dirty = True

    def _refresh(self):
        self.triggers.delete(*self.triggers.get_children())
        for trigger in self.config["triggers"]:
            self.triggers.insert("", "end", iid=trigger["id"], values=(trigger["phrase"], trigger["event"]))

    def _select(self, trigger_id):
        self.triggers.selection_set(trigger_id)
        self.triggers.see(trigger_id)
        self._load(trigger_id)

    def _load(self, trigger_id):
        trigger = next(t for t in self.config["triggers"] if t["id"] == trigger_id)
        self.selected_id = trigger_id
        self.vocabulary = copy.deepcopy(trigger.get("vocabulary", {}))
        self.actions = copy.deepcopy(trigger.get("actions", []))
        self.audio_feedback = copy.deepcopy(trigger.get("audio_feedback", {}))
        self.llm_fallback = copy.deepcopy(trigger.get("llm_fallback", {}))
        self._show_vocabulary_mode()
        for key, variable in self.fields.items():
            # Existing phrase-only triggers stay phrase-only until explicitly enabled.
            value = trigger.get(key, False if key in BOOL_FIELDS else DEFAULTS[key])
            variable.set(value if key in BOOL_FIELDS else str(value))
        self.dirty = False

    def _discard_edits(self):
        return not self.dirty or messagebox.askyesno("Unsaved edits", "Discard unsaved trigger edits?", parent=self.root)

    def _on_select(self, _):
        selection = self.triggers.selection()
        if self.saving or not selection or selection[0] == self.selected_id:
            return
        if self._discard_edits():
            self._load(selection[0])
        elif self.selected_id:
            self.triggers.selection_set(self.selected_id)
        else:
            self.triggers.selection_remove(*selection)

    def new(self):
        if self.saving or not self._discard_edits():
            return
        self.selected_id = None
        self.vocabulary = {}
        self.actions = []
        self.audio_feedback = {}
        self.llm_fallback = {}
        self._show_vocabulary_mode()
        self.triggers.selection_remove(*self.triggers.selection())
        for key, value in DEFAULTS.items():
            self.fields[key].set(value if key in BOOL_FIELDS else str(value))
        self.dirty = False
        self.entries[0].focus_set()

    def _form(self):
        trigger = next((copy.deepcopy(t) for t in self.config["triggers"] if t["id"] == self.selected_id), {})
        for key, variable in self.fields.items():
            trigger[key] = variable.get() if key in BOOL_FIELDS else variable.get().strip()
        for key in NUMBER_FIELDS:
            trigger[key] = float(trigger[key])
        if self.vocabulary:
            trigger["vocabulary"] = copy.deepcopy(self.vocabulary)
        if self.actions or "actions" in trigger:
            trigger["actions"] = copy.deepcopy(self.actions)
        if self.audio_feedback or "audio_feedback" in trigger:
            trigger["audio_feedback"] = copy.deepcopy(self.audio_feedback)
        if self.llm_fallback or "llm_fallback" in trigger:
            trigger["llm_fallback"] = copy.deepcopy(self.llm_fallback)
        return trigger

    def edit_llm_fallback(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("LLM fallback")
        dialog.transient(self.root)
        footer = ttk.Frame(dialog, padding=10)
        footer.pack(side="bottom", fill="x")
        viewport = tk.Canvas(dialog, highlightthickness=0, width=660, height=min(760, dialog.winfo_screenheight() - 160))
        scrollbar = ttk.Scrollbar(dialog, orient="vertical", command=viewport.yview)
        scrollbar.pack(side="right", fill="y")
        viewport.pack(side="left", fill="both", expand=True)
        viewport.configure(yscrollcommand=scrollbar.set)
        body = ttk.Frame(viewport, padding=18)
        window = viewport.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda _: viewport.configure(scrollregion=viewport.bbox("all")))
        viewport.bind("<Configure>", lambda event: viewport.itemconfigure(window, width=event.width))
        dialog.bind("<MouseWheel>", lambda event: viewport.yview_scroll(-int(event.delta / 120), "units"))
        enabled = tk.BooleanVar(dialog, value=self.llm_fallback.get("enabled", False))
        ttk.Checkbutton(body, text="Send unmatched commands to an LLM", variable=enabled).pack(anchor="w")
        providers = {"Gemini": "gemini", "Claude CLI": "claude_cli"}
        provider = tk.StringVar(dialog, value="Claude CLI" if self.llm_fallback.get("provider") == "claude_cli" else "Gemini")
        ttk.Label(body, text="Provider").pack(anchor="w", pady=(8, 2))
        choice = ttk.Combobox(body, textvariable=provider, values=tuple(providers), state="readonly")
        choice.pack(fill="x")
        ttk.Label(body, text="Gemini sends command text to Google; free-tier text may improve its products.\n"
                  "Claude CLI uses your CLI login and plan, and remembers follow-up questions.\n"
                  "Clear context from the Bobo icon menu: Clear LLM conversations.\n"
                  "Both require internet. Local actions still take priority.\n"
                  "Enabling fallback uses open dictation for general questions.", justify="left").pack(anchor="w", pady=10)
        model = tk.StringVar(dialog, value=fallback_model(self.llm_fallback))
        max_words = tk.StringVar(dialog, value=str(self.llm_fallback.get("max_words", DEFAULT_WORDS)))
        for label, variable in (("Model", model), ("Maximum reply words (5–80)", max_words)):
            ttk.Label(body, text=label).pack(anchor="w", pady=(6, 2))
            ttk.Entry(body, textvariable=variable, width=64).pack(fill="x")
        lifetime = tk.StringVar(dialog, value="Until cleared" if session_mode(self.llm_fallback) == "until_cleared" else "Timed (idle)")
        ttk.Label(body, text="Continue the same conversation").pack(anchor="w", pady=(8, 2))
        ttk.Combobox(body, textvariable=lifetime, values=("Timed (idle)", "Until cleared"), state="readonly").pack(fill="x")
        session_seconds = tk.StringVar(dialog, value=str(self.llm_fallback.get("session_seconds", 300)))
        ttk.Label(body, text="Session idle timeout in seconds (5–86400; timed mode)").pack(anchor="w", pady=(6, 2))
        session_entry = ttk.Entry(body, textvariable=session_seconds)
        session_entry.pack(fill="x")
        lifetime.trace_add("write", lambda *_: session_entry.configure(state="normal" if lifetime.get() == "Timed (idle)" else "disabled"))
        session_entry.configure(state="normal" if lifetime.get() == "Timed (idle)" else "disabled")
        follow_up = tk.BooleanVar(dialog, value=self.llm_fallback.get("follow_up_enabled", False))
        ttk.Checkbutton(body, text="Listen without the wake phrase when the LLM asks for more information", variable=follow_up).pack(anchor="w", pady=(10, 2))
        follow_up_seconds = tk.StringVar(dialog, value=str(self.llm_fallback.get("follow_up_timeout_seconds", 10)))
        ttk.Label(body, text="Follow-up listening limit in seconds (3–120)").pack(anchor="w", pady=(6, 2))
        ttk.Entry(body, textvariable=follow_up_seconds).pack(fill="x")
        ttk.Label(body, text="API key (saved locally, leave blank to keep the existing key)").pack(anchor="w", pady=(10, 2))
        key = tk.StringVar(dialog)
        key_entry = ttk.Entry(body, textvariable=key, show="•", width=64)
        key_entry.pack(fill="x")
        try:
            present = bool(read_api_key(self.config_path.parent))
        except (OSError, ValueError):
            present = False
        status = ttk.Label(body)
        status.pack(anchor="w", pady=6)

        def provider_changed(*_):
            claude = provider.get() == "Claude CLI"
            if claude and model.get().startswith("gemini-"):
                model.set("haiku")
            elif not claude and not model.get().startswith("gemini-"):
                model.set(DEFAULT_MODEL)
            key_entry.configure(state="disabled" if claude else "normal")
            status.configure(text="Claude CLI must be installed and signed in. No Gemini key is needed." if claude else
                             "Gemini API key available." if present else "Add a Gemini key from aistudio.google.com/api-keys.")

        provider.trace_add("write", provider_changed)
        provider_changed()

        def apply():
            try:
                settings = {"enabled": enabled.get(), "provider": providers[provider.get()], "model": model.get().strip(), "max_words": int(max_words.get())}
                settings.update(session_mode="until_cleared" if lifetime.get() == "Until cleared" else "timed",
                                session_seconds=int(session_seconds.get()), follow_up_enabled=follow_up.get(),
                                follow_up_timeout_seconds=int(follow_up_seconds.get()))
                validate_llm_settings(settings)
                if settings["enabled"] and not self.fields["capture_arguments"].get():
                    raise ValueError("Enable speech capture for this trigger first")
                supplied_key = key.get().strip()
                if settings["enabled"] and settings["provider"] == "gemini" and not supplied_key and not read_api_key(self.config_path.parent):
                    raise ValueError("Add a Gemini API key to enable the fallback")
                if supplied_key and settings["provider"] == "gemini":
                    save_api_key(self.config_path.parent, supplied_key)
                self.llm_fallback = settings
                if settings["enabled"]:
                    self.vocabulary["enabled"] = False
                    self.audio_feedback["speak_response"] = True
                    self._show_vocabulary_mode()
                self.dirty = True
                self.notice.set("LLM settings edited. Choose Save trigger to apply them.")
                dialog.destroy()
            except (ValueError, OSError) as error:
                messagebox.showerror("Check LLM settings", str(error), parent=dialog)

        ttk.Button(footer, text="Apply to trigger", command=apply).pack(side="right")
        ttk.Button(footer, text="Cancel", command=dialog.destroy).pack(side="right", padx=8)
        dialog.wait_visibility()
        dialog.grab_set()

    def edit_audio_feedback(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Audio feedback")
        dialog.transient(self.root)
        body = ttk.Frame(dialog, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Bobo can play one random WAV and speak a phrase when you pause after the wake word.\n"
                  "Choose WAV clips up to 15 seconds. You can talk while wake feedback plays.", justify="left").pack(anchor="w", pady=(0, 8))
        clips = tk.Listbox(body, width=68, height=6, selectmode="extended")
        clips.pack(fill="both", expand=True)
        for path in self.audio_feedback.get("clips", []):
            clips.insert("end", path)

        def add_clips():
            paths = filedialog.askopenfilenames(parent=dialog, filetypes=[("WAV audio", "*.wav")])
            existing = set(clips.get(0, "end"))
            for path in paths:
                if path not in existing:
                    clips.insert("end", path)
                    existing.add(path)

        def remove_clips():
            for index in reversed(clips.curselection()):
                clips.delete(index)

        controls = ttk.Frame(body)
        controls.pack(fill="x", pady=8)
        ttk.Button(controls, text="Add WAV files…", command=add_clips).pack(side="left")
        ttk.Button(controls, text="Remove selected", command=remove_clips).pack(side="left", padx=8)
        chance = tk.StringVar(dialog, value=str(self.audio_feedback.get("clip_chance_percent", 100)))
        ttk.Label(controls, text="Play chance (%)").pack(side="left", padx=(12, 5))
        ttk.Entry(controls, textvariable=chance, width=7).pack(side="left")
        speak = tk.BooleanVar(dialog, value=self.audio_feedback.get("speak_response", False))
        wake_cue = tk.BooleanVar(dialog, value=self.audio_feedback.get("wake_cue", False))
        ttk.Checkbutton(body, text="Play wake feedback when I pause after the wake phrase", variable=wake_cue).pack(anchor="w")
        ttk.Label(body, text="Wake reply text (optional)").pack(anchor="w", pady=(8, 3))
        spoken_text = tk.Text(body, width=68, height=3, wrap="word", undo=True)
        spoken_text.pack(fill="x")
        spoken_text.insert("1.0", self.audio_feedback.get("spoken_text", ""))
        ttk.Checkbutton(body, text="Speak the action’s text response", variable=speak).pack(anchor="w", pady=8)
        voice_row = ttk.Frame(body)
        voice_row.pack(fill="x", pady=(0, 8))
        voice_names = {"default": "Windows default", "female": "Female"}
        voice = tk.StringVar(dialog, value=voice_names[self.audio_feedback.get("voice", "default")])
        ttk.Label(voice_row, text="Spoken voice").pack(side="left", padx=(0, 8))
        ttk.Combobox(voice_row, textvariable=voice, values=tuple(voice_names.values()), state="readonly").pack(side="left")

        def apply():
            try:
                settings = {"clips": list(clips.get(0, "end")), "clip_chance_percent": float(chance.get()),
                            "speak_response": speak.get(), "wake_cue": wake_cue.get(),
                            "voice": next(key for key, label in voice_names.items() if label == voice.get()),
                            "spoken_text": spoken_text.get("1.0", "end-1c").strip()}
                validate_audio_feedback(settings)
            except ValueError as error:
                messagebox.showerror("Check audio feedback", str(error), parent=dialog)
                return
            self.audio_feedback = settings
            self.dirty = True
            self.notice.set("Audio feedback edited. Choose Save trigger to apply it.")
            dialog.destroy()

        ttk.Button(body, text="Apply to trigger", command=apply).pack(side="right")
        ttk.Button(body, text="Cancel", command=dialog.destroy).pack(side="right", padx=8)
        dialog.wait_visibility()
        dialog.grab_set()

    def edit_actions(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Command actions")
        dialog.transient(self.root)
        body = ttk.Frame(dialog, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Each group runs one action when any of its sentences matches.\n"
                  "Use the full command after the wake phrase, one sentence per line.").pack(anchor="w", pady=(0, 8))
        rules = copy.deepcopy(self.actions)
        groups = tk.Listbox(body, width=64, height=5, exportselection=False)
        groups.pack(fill="both", expand=True)
        kind = tk.StringVar(dialog, value="callback")
        target = tk.StringVar(dialog, value="current_time")
        target_row = ttk.Frame(body)
        target_row.pack(fill="x", pady=8)
        kinds = ttk.Combobox(target_row, textvariable=kind, values=("callback", "script"), state="readonly", width=12)
        kinds.pack(side="left", padx=(0, 8))
        targets = ttk.Combobox(target_row, textvariable=target)
        targets.pack(side="left", fill="x", expand=True)

        def browse():
            path = filedialog.askopenfilename(parent=dialog, filetypes=[("Command scripts", "*.bat *.cmd *.sh *.py *.js")])
            if path:
                target.set(path)

        browse_button = ttk.Button(target_row, text="Browse…", command=browse)
        browse_button.pack(side="left", padx=(8, 0))
        sentences = tk.Text(body, width=64, height=6, wrap="word", undo=True)
        sentences.pack(fill="both", expand=True)
        script_options = ttk.Frame(body)
        script_options.pack(fill="x", pady=8)
        script_options.columnconfigure(1, weight=1)
        start_message, success_message = tk.StringVar(dialog), tk.StringVar(dialog)
        messages = []
        for row, (label, value) in enumerate((("Extra pre-launch message", start_message), ("Fallback success message", success_message))):
            ttk.Label(script_options, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8))
            entry = ttk.Entry(script_options, textvariable=value)
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            messages.append(entry)
        selected = None

        def update_kind():
            callback = kind.get() == "callback"
            targets.configure(state="readonly" if callback else "normal", values=tuple(CALLBACKS) if callback else ())
            browse_button.configure(state="disabled" if callback else "normal")
            for widget in messages:
                widget.configure(state="disabled" if callback else "normal")

        def change_kind(_):
            target.set("current_time" if kind.get() == "callback" else "")
            update_kind()

        kinds.bind("<<ComboboxSelected>>", change_kind)

        def refresh_groups():
            groups.delete(0, "end")
            for rule in rules:
                groups.insert("end", f"{rule['kind']} · {rule['target']} · {len(rule['sentences'])} sentence(s)")

        def load(index):
            nonlocal selected
            selected = index
            groups.selection_clear(0, "end")
            rule = rules[index] if index is not None else {"kind": "callback", "target": "current_time", "sentences": []}
            if index is not None:
                groups.selection_set(index)
            kind.set(rule["kind"])
            target.set(rule["target"])
            start_message.set(rule.get("start_message", ""))
            success_message.set(rule.get("success_message", ""))
            sentences.delete("1.0", "end")
            sentences.insert("1.0", "\n".join(rule["sentences"]))
            update_kind()

        def form():
            rule = {"kind": kind.get(), "target": target.get().strip(),
                    "sentences": [line.strip() for line in sentences.get("1.0", "end-1c").splitlines() if line.strip()]}
            if kind.get() == "script":
                for key, value in (("start_message", start_message.get().strip()),
                                   ("success_message", success_message.get().strip())):
                    if value:
                        rule[key] = value
            return rule

        def update_group():
            candidate = list(rules)
            index = selected if selected is not None else len(rules)
            candidate[index:index + 1] = [form()]
            try:
                validate_actions(candidate)
            except ValueError as error:
                messagebox.showerror("Check command action", str(error), parent=dialog)
                return False
            rules[:] = candidate
            refresh_groups()
            load(index)
            return True

        def delete_group():
            if selected is not None:
                del rules[selected]
                refresh_groups()
                load(None)

        def apply():
            draft = form()
            if ((selected is not None and draft != rules[selected]) or
                    (selected is None and draft["sentences"])) and not update_group():
                return
            self.actions = rules
            self.dirty = True
            self.notice.set("Actions edited. Choose Save trigger to apply them.")
            dialog.destroy()

        groups.bind("<<ListboxSelect>>", lambda _: load(groups.curselection()[0]) if groups.curselection() else None)
        row = ttk.Frame(body)
        row.pack(fill="x", pady=8)
        for label, command in (("New group", lambda: load(None)), ("Save group", update_group), ("Remove group", delete_group)):
            ttk.Button(row, text=label, command=command).pack(side="left", padx=(0, 6))
        ttk.Button(body, text="Apply to trigger", command=apply).pack(side="right")
        ttk.Button(body, text="Cancel", command=dialog.destroy).pack(side="right", padx=8)
        refresh_groups()
        load(0 if rules else None)
        dialog.wait_visibility()
        dialog.grab_set()

    def _show_vocabulary_mode(self):
        if self.vocabulary.get("enabled") and not self.llm_fallback.get("enabled"):
            mode = "Focused vocabulary"
        elif self.vocabulary.get("aliases"):
            mode = "Open dictation + aliases"
        else:
            mode = "Open dictation"
        self.vocabulary_button.configure(text=f"Edit speech vocabulary… ({mode})")

    def edit_vocabulary(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Speech vocabulary")
        dialog.transient(self.root)
        body = ttk.Frame(dialog, padding=18)
        body.pack(fill="both", expand=True)
        enabled = tk.BooleanVar(dialog, value=self.vocabulary.get("enabled", False))
        ttk.Checkbutton(body, text="Focus recognition on these words and sentences", variable=enabled).pack(anchor="w")
        ttk.Label(body, text="Spelling aliases also work in open dictation. Enter the words Vosk hears,\n"
                  "then the spelling you want. For focused mode, add full examples\n"
                  "that include the surrounding words you plan to say.",
                  justify="left").pack(anchor="w", pady=8)
        fields = {}
        for key, title in (("words", "Words or short terms (one per line)"),
                           ("sentences", "Example sentences (one per line)"),
                           ("aliases", "Spoken = written (for example, team center = Teamcenter)")):
            ttk.Label(body, text=title).pack(anchor="w", pady=(6, 3))
            entry = tk.Text(body, height=4, width=62, wrap="word", undo=True)
            entry.pack(fill="both", expand=True)
            values = self.vocabulary.get(key, {} if key == "aliases" else [])
            entry.insert("1.0", "\n".join(f"{spoken} = {written}" for spoken, written in values.items())
                         if key == "aliases" else "\n".join(values))
            fields[key] = entry

        def apply():
            values = {key: [line.strip() for line in entry.get("1.0", "end-1c").splitlines() if line.strip()]
                      for key, entry in fields.items()}
            aliases = {}
            try:
                for line in values["aliases"]:
                    spoken, separator, written = line.partition("=")
                    if not separator or spoken.strip() in aliases:
                        raise ValueError("Enter each alias as a unique spoken phrase = written spelling")
                    aliases[spoken.strip()] = written.strip()
                values.update(aliases=aliases, enabled=enabled.get())
                validate_vocabulary_settings(values)
            except ValueError as error:
                messagebox.showerror("Check vocabulary", str(error), parent=dialog)
                return
            self.vocabulary = values
            self._show_vocabulary_mode()
            self.dirty = True
            self.notice.set("Vocabulary edited. Choose Save trigger to apply it.")
            dialog.destroy()

        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(12, 0))
        ttk.Button(actions, text="Apply to trigger", command=apply).pack(side="right")
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side="right", padx=8)
        dialog.wait_visibility()
        dialog.grab_set()
        fields["words"].focus_set()

    def save(self):
        if self.saving:
            return
        try:
            trigger = self._form()
            candidate = copy.deepcopy(self.config)
            if self.selected_id is None:
                candidate["triggers"].append(trigger)
            else:
                index = next(i for i, t in enumerate(candidate["triggers"]) if t["id"] == self.selected_id)
                candidate["triggers"][index] = trigger
            validate_config(candidate)
        except (ValueError, TypeError) as error:
            messagebox.showerror("Cannot save trigger", str(error), parent=self.root)
            return
        self._validate_and_save(candidate, trigger["id"])

    def delete(self):
        if self.saving or self.selected_id is None or not self._discard_edits():
            return
        if len(self.config["triggers"]) == 1:
            messagebox.showinfo("Keep one trigger", "Add another trigger before deleting this one.", parent=self.root)
            return
        if messagebox.askyesno("Delete trigger", "Delete the selected trigger?", parent=self.root):
            candidate = copy.deepcopy(self.config)
            candidate["triggers"] = [t for t in candidate["triggers"] if t["id"] != self.selected_id]
            self._validate_and_save(candidate, candidate["triggers"][0]["id"])

    def reload(self):
        if self.saving or not self._discard_edits():
            return
        try:
            self.config = read_config(self.config_path)
            self._refresh()
            self._select(self.config["triggers"][0]["id"])
        except Exception as error:
            messagebox.showerror("Cannot reload settings", str(error), parent=self.root)

    def preview(self):
        try:
            trigger = self._form()
            candidate = dict(self.config, triggers=[trigger])
            validate_config(candidate)
            self.popup.update({"phase": "complete", "session_id": str(uuid.uuid4()), "phrase": trigger["phrase"],
                               "event": trigger["event"], "input": "what is the time now", "cooldown_seconds": trigger["cooldown_seconds"]})
        except (ValueError, TypeError) as error:
            messagebox.showerror("Cannot preview", str(error), parent=self.root)

    def _busy(self, busy):
        self.saving = busy
        for widget in self.buttons + self.entries:
            widget.configure(state="disabled" if busy else "normal")

    def _validate_and_save(self, candidate, selection):
        self._busy(True)
        self.notice.set("Checking phrases against the installed offline model…")

        def validate():
            try:
                with tempfile.TemporaryDirectory(prefix="bobo-config-") as temporary:
                    path = Path(temporary) / "config.json"
                    check = copy.deepcopy(candidate)
                    check["model_path"] = str(self.config_path.parent / candidate["model_path"])
                    path.write_text(json.dumps(check), encoding="utf-8")
                    result = subprocess.run([sys.executable, str(ROOT / "listener.py"), "--config", str(path), "--validate-config"],
                                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
                    if result.returncode:
                        raise ValueError(result.stderr.strip() or "Model validation failed")
                self.mailbox.put((candidate, selection, None))
            except Exception as error:
                self.mailbox.put((None, None, str(error)))

        threading.Thread(target=validate, daemon=True).start()

    def _poll(self):
        for name, signal in self.navigation_signals.items():
            if signal.received():
                self.tabs.select(1 if name == "event_log" else 0)
                self.root.deiconify()
                self.root.lift()
                self.root.focus_force()
        if time.monotonic() >= self.next_history_check:
            self._refresh_history()
        try:
            candidate, selection, error = self.mailbox.get_nowait()
        except queue.Empty:
            pass
        else:
            try:
                if error:
                    raise ValueError(error)
                save_config(self.config_path, candidate)
                self.config = candidate
                self.selected_id = selection
                self.dirty = False
                self._refresh()
                self._select(selection)
                self.notice.set("Saved locally. A running listener reloads these triggers within a second.")
            except Exception as error:
                self.notice.set("Nothing was changed. Correct the trigger and try again.")
                messagebox.showerror("Cannot save settings", str(error), parent=self.root)
            finally:
                self._busy(False)
        if not self.closed:
            self.root.after(100, self._poll)

    def close(self):
        if self._discard_edits():
            self.closed = True
            self.popup.hide()
            self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--tab", choices=("settings", "event_log"), default="settings")
    args = parser.parse_args()
    claim = None
    if sys.platform == "win32":
        try:
            claim = claim_listener(args.config, "settings")
        except AlreadyRunning:
            # Reuse the existing settings window, including its unsaved form.
            import time
            for _ in range(20):
                if send_signal(args.config, args.tab):
                    return 0
                time.sleep(0.1)
            return 1
    root = tk.Tk()
    app = None
    try:
        app = AudioEventsApp(root, args.config)
        app.tabs.select(1 if args.tab == "event_log" else 0)
        if sys.platform == "win32":
            app.navigation_signals = {name: LocalSignal(args.config, name) for name in ("settings", "event_log")}
    except Exception as error:
        root.withdraw()
        messagebox.showerror("Cannot open settings", str(error), parent=root)
        root.destroy()
        if claim:
            claim[0].CloseHandle(claim[1])
        return 1
    try:
        root.mainloop()
    finally:
        for signal in app.navigation_signals.values():
            signal.close()
        if claim:
            claim[0].CloseHandle(claim[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Speech-free local status shared by the listener and floating control."""

import json
import math
from pathlib import Path
import os
import tempfile
import time


class ListeningStatus:
    def __init__(self, config):
        self.path = Path(config).with_suffix(".listener-status.json")

    def write(self, phase, timeout=None):
        state = {"phase": phase, "updated": time.time(), "deadline": time.time() + timeout if timeout else None}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, encoding="utf-8", delete=False) as output:
                temporary = Path(output.name)
                json.dump(state, output)
            for attempt in range(3):
                try:
                    os.replace(temporary, self.path)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.005)
        except OSError:
            pass
        finally:
            if temporary:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def read(self):
        try:
            result = json.loads(self.path.read_text(encoding="utf-8"))
            return result if isinstance(result, dict) else {}
        except (OSError, ValueError):
            return {}


def icon_frame(state, running, now=None):
    now = time.time() if now is None else now
    phase = state.get("phase", "wake") if running else "off"
    deadline = state.get("deadline")
    if phase == "follow_up" and (not isinstance(deadline, (float, int)) or deadline <= now):
        phase = "wake"
    styles = {
        "off": ("B", "#e2a756", "Listener off"),
        "wake": ("B", "#63dfaa", "Listening for wake phrase"),
        "first": ("1", "#7edaff", "Listening for first question"),
        "follow_up": ("2", "#ce9aff", "Listening for follow-up"),
        "thinking": ("…", "#ffc66d", "Thinking"),
        "speaking": ("♪", "#7edacf", "Speaking"),
    }
    glyph, color, label = styles.get(phase, styles["wake"])
    extent, start = 359, 90
    if phase == "thinking":
        extent, start = 95, (now * 180) % 360
    elif phase == "follow_up":
        duration = max(0.01, deadline - state.get("updated", now))
        extent = max(1, 359 * min(1, (deadline - now) / duration))
        label += f" ({max(0, math.ceil(deadline - now))}s)"
    width = 2 + (1 + math.sin(now * 6)) if phase in ("first", "follow_up", "speaking") else 2
    return {"glyph": glyph, "color": color, "label": label, "extent": extent, "start": start, "width": width}

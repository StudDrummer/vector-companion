"""User preferences shared by the app, the brain and the notification hooks.

Stored in ~/.vector-companion/settings.json. Brain/LLM settings that are needed
at process start live in the project's .env (see config.py); helpers here read
and update both.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, time as dtime
from pathlib import Path

from .config import ROOT

DATA_DIR = Path(os.path.expanduser(os.environ.get("VECTOR_DATA_DIR", "~/.vector-companion")))
SETTINGS_FILE = DATA_DIR / "settings.json"
LOG_DIR = ROOT / "logs"
ENV_FILE = ROOT / ".env"

# built-in behaviors that drive him off the charger (blocked while the dock lock is on)
DOCK_BLOCKED = {"dance", "explore", "come_here", "fetch_cube", "roll_cube", "pop_a_wheelie", "look_at_me"}

DEFAULTS: dict = {
    "notify": {
        "claude_done": True,
        "claude_input": True,
        "claude_min_seconds": 20,
        "terminal": True,
        "terminal_min_seconds": 30,
        "terminal_failures_only": False,
        "eye_flash": True,
    },
    "quiet_hours": {"enabled": True, "start": "21:00", "end": "09:00"},
    "night_state": {"muted": False, "day_volume": 2},
    "mode": "",  # "jarvis" or "vector" (set from the app; empty = follow persona.style)
    # the home keeper (keeper.py on an always-on computer at home): holds him to these settings while
    # this Mac is away. url like http://jetson.local:47811; set by install_keeper.sh
    "keeper": {"url": "", "token": ""},
    "persona": {"style": "vector"},
    "safety": {"dock_lock": True, "keep_still": True, "desk_fence": True},
    "companion": {"pet_hearts": True, "greetings": True, "morning_briefing": True,
                  "face_icons": True, "focus_minutes": 25, "focus_checkins": True,
                  "cube_button": True, "stretch_reminders": True, "stretch_minutes": 50,
                  "bedtime_nudge": True, "due_heads_up": True, "due_heads_up_at": "19:30", "dock_head_angle": 25},
    # how he sounds: his own robot voice, or a Mac voice played through his speaker
    "voice": {"engine": "auto", "mac_voice": "Daniel", "rate": 190, "volume": 80, "piper_voice": "en_GB-alan-medium",
              "speed": 1.0, "fx": True, "output": "mac", "mac_volume": 1.0},
    # "Hey Jarvis" through the Mac's microphone (Vector Ears)
    "ears": {"enabled": True, "mode": "vector", "wake_word": "jarvis", "sensitivity": 0.5, "follow_up": True, "chime": True,
             "claude": True},  # "Claude, ..." types a draft into the Claude app (never sends it)
    "guard": {"notify": True, "save_photos": True},
    # Stanford OpenJarvis agent server (jarvis serve) for research / email / calendar / multi-step requests
    "openjarvis": {"enabled": True, "url": "http://127.0.0.1:8000", "model": "qwen3.5:4b"},
    "weather": {"enabled": True, "place": "Bellevue, WA", "units": "fahrenheit"},
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


_last_good: dict | None = None


def load() -> dict:
    """Settings. If the file can't be read for a moment, the last good copy is used, never the defaults:
    reading the defaults mid-write once flipped Jarvis mode to Vector mode for a second, which was enough
    to hand his body back (and let him wander off)."""
    global _last_good
    try:
        data = _merge(DEFAULTS, json.loads(SETTINGS_FILE.read_text()))
        _last_good = data
        return json.loads(json.dumps(data))
    except FileNotFoundError:
        return json.loads(json.dumps(DEFAULTS))
    except Exception:  # noqa: BLE001
        if _last_good is not None:
            return json.loads(json.dumps(_last_good))
        import time as _t
        for _ in range(5):  # another process is writing it right now
            _t.sleep(0.05)
            try:
                data = _merge(DEFAULTS, json.loads(SETTINGS_FILE.read_text()))
                _last_good = data
                return json.loads(json.dumps(data))
            except Exception:  # noqa: BLE001
                continue
        return json.loads(json.dumps(DEFAULTS))


def save(new: dict) -> dict:
    merged = _merge(load(), new)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    import threading as _th
    tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + f".{os.getpid()}.{_th.get_ident()}.tmp")
    tmp.write_text(json.dumps(merged, indent=2))
    tmp.replace(SETTINGS_FILE)  # atomic: readers see the old file or the new one, never half of it
    return merged


def in_quiet_hours(s: dict | None = None, now: datetime | None = None) -> bool:
    q = (s or load())["quiet_hours"]
    if not q.get("enabled"):
        return False
    try:
        start = dtime.fromisoformat(q["start"])
        end = dtime.fromisoformat(q["end"])
    except (ValueError, KeyError):
        return False
    t = (now or datetime.now()).time()
    return start <= t < end if start < end else (t >= start or t < end)


def log(name: str, msg: str) -> None:
    """Append one line to logs/<name>.log (kept small)."""
    try:
        LOG_DIR.mkdir(exist_ok=True)
        p = LOG_DIR / f"{name}.log"
        if p.exists() and p.stat().st_size > 200_000:
            p.write_text("\n".join(p.read_text().splitlines()[-500:]) + "\n")
        with p.open("a") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def tail(name: str, n: int = 40) -> list[str]:
    p = LOG_DIR / f"{name}.log"
    if not p.exists():
        return []
    return p.read_text(errors="replace").splitlines()[-n:]


# ---------------------------------------------------------------- .env helpers
def read_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def write_env(updates: dict[str, str]) -> None:
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    done = set()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*([A-Z0-9_]+)\s*=", line)
        if m and m.group(1) in updates:
            lines[i] = f"{m.group(1)}={updates[m.group(1)]}"
            done.add(m.group(1))
    for k, v in updates.items():
        if k not in done:
            lines.append(f"{k}={v}")
    ENV_FILE.write_text("\n".join(lines) + "\n")


MODES = {
    # Jarvis: Vector's own personality is off. Held still, Jarvis display instead of eyes, Jarvis voice and manner.
    "jarvis": {"mode": "jarvis", "persona": {"style": "jarvis"}, "voice": {"engine": "auto"},
               "companion": {"pet_hearts": False, "greetings": True}},
    # Vector: his playful self (idle behaviors, his own voice, reactions), with Jarvis's skills still available.
    "vector": {"mode": "vector", "persona": {"style": "vector"}, "voice": {"engine": "auto"},
               "companion": {"pet_hearts": True, "greetings": True}},
}


def set_mode(mode: str) -> dict:
    if mode not in MODES:
        raise ValueError("mode must be jarvis or vector")
    return save(MODES[mode])

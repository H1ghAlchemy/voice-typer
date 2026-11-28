"""
High Alchemy Voice v2 - a small Windows tray app.
Hold Right Alt, speak, let go: your words are typed wherever the cursor is.

- Lives by the clock. Left-click the logo = Settings. Right-click = menu.
- While you talk, a live "heartbeat" line shows your voice on screen.
- Speech engine: Groq Whisper (online). Optional offline engine (faster-whisper).

SAFETY RULE: this app NEVER blocks (suppresses) any key. It only listens,
so even if it crashes or freezes, your keyboard keeps working.
"""

import base64
import collections
import io
import json
import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
import wave
import winsound
from logging.handlers import RotatingFileHandler
from tkinter import ttk

import keyboard
import numpy as np
import pyperclip
import pystray
import requests
import sounddevice as sd
from PIL import Image, ImageDraw
from pystray import Menu, MenuItem as Item

from logo_data import LOGO_B64

APP_NAME = "High Alchemy Voice"
VERSION = "2.0"
SAMPLE_RATE = 16000
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", "."), "HighAlchemyVoice")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LOG_PATH = os.path.join(CONFIG_DIR, "log.txt")
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

HOTKEYS = {                       # label shown in Settings -> value saved
    "Right Alt": "right alt",
    "Ctrl + Space": "ctrl+space",
    "Ctrl + Alt + Space": "ctrl+alt+space",
    "F9": "f9",
    "Caps Lock": "caps lock",
}
CUES = {"Heartbeat line": "wave", "Glow bar at bottom": "glow", "Logo dot only": "tray"}
COLOURS = {"Gold": "#f5d90a", "Green": "#36d14a", "Red": "#ff4d5e", "Blue": "#3ca0f0", "White": "#ffffff"}
LANGS = {"English": "en", "Auto-detect": ""}

DEFAULT_CONFIG = {
    "groq_api_key": "",
    "hotkey": "right alt",
    "mic_device": "",             # "" = Windows default microphone
    "sensitivity": 1.5,           # mic boost: 0.5 (quiet) .. 4.0 (loud)
    "silence_cutoff": 0.01,       # ignore clips quieter than this (0 = never ignore)
    "cue": "wave",
    "wave_colour": "#f5d90a",
    "cue_position": "bottom",     # "bottom" or "top"
    "sounds": True,
    "add_space": True,
    "language": "en",
    "engine": "cloud",
    "offline_model": "base.en",
    "paused": False,
}

REC_COLOUR = (230, 60, 70)
BUSY_COLOUR = (60, 160, 240)
KEY_BG = "#ff00fe"                # this colour is made see-through on screen


# ---------------------------------------------------------------- logging
os.makedirs(CONFIG_DIR, exist_ok=True)
log = logging.getLogger("hav")
log.setLevel(logging.INFO)
_h = RotatingFileHandler(LOG_PATH, maxBytes=200_000, backupCount=1, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)


# ---------------------------------------------------------------- settings
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            log.exception("config unreadable, using defaults")
    if cfg.get("cue") == "pill":          # old v1 value
        cfg["cue"] = "wave"
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ---------------------------------------------------------------- logo
def load_logo(size=64):
    img = Image.open(io.BytesIO(base64.b64decode(LOGO_B64))).convert("RGBA")
    return img.resize((size, size), Image.LANCZOS)


def make_logo(dot=None, size=64, faded=False):
    img = load_logo(size)
    if faded:
        img.putalpha(img.getchannel("A").point(lambda a: a // 3))
    if dot:
        d = ImageDraw.Draw(img)
        r = int(size * 0.40)
        d.ellipse((1, 1, r, r), fill=dot, outline=(0, 0, 0, 255), width=max(1, size // 24))
    return img


ICONS = {"idle": make_logo(), "rec": make_logo(REC_COLOUR), "busy": make_logo(BUSY_COLOUR),
         "paused": make_logo(faded=True)}


# ---------------------------------------------------------------- audio
def list_mics():
    names = []
    try:
        for d in sd.query_devices():
            if d["max_input_channels"] > 0 and d["name"] not in names:
                names.append(d["name"])
    except Exception:
        log.exception("could not list microphones")
    return names


def find_mic(name):
    if not name:
        return None
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and d["name"] == name:
            return i
    return None


class Recorder:
    def __init__(self):
        self.frames, self.stream = [], None
        self.levels = collections.deque([0.0] * 90, maxlen=90)   # for the live line

    def start(self, device_name, gain):
        self.frames = []
        self.gain = gain

        def cb(indata, frames, t, status):
            self.frames.append(indata.copy())
            x = indata[:, 0].astype(np.float32) / 32768.0
            # 3 points per block keeps the line lively
            for part in np.array_split(x, 3):
                if len(part):
                    self.levels.append(float(np.sqrt(np.mean(part ** 2))) * self.gain)

        self.stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                     device=find_mic(device_name), blocksize=480, callback=cb)
        self.stream.start()

    def stop(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        if not self.frames:
            return None
        audio = np.concatenate(self.frames).flatten().astype(np.float32) / 32768.0
        return audio * self.gain


def to_wav(audio):
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def transcribe_cloud(audio, cfg):
    data = {"model": "whisper-large-v3-turbo", "response_format": "json", "temperature": "0"}
    if cfg["language"]:
        data["language"] = cfg["language"]
    r = requests.post(GROQ_URL, timeout=30, data=data,
                      headers={"Authorization": f"Bearer {cfg['groq_api_key']}"},
                      files={"file": ("speech.wav", to_wav(audio), "audio/wav")})
    if r.status_code == 401:
        raise RuntimeError("Your Groq key is missing or wrong. Open Settings to fix it.")
    if r.status_code == 429:
        raise RuntimeError("Groq's free limit is used up for now. Try again a bit later.")
    r.raise_for_status()
    return r.json().get("text", "").strip()


_offline_model = None


def transcribe_offline(audio, cfg):
    global _offline_model
    if _offline_model is None:
        from faster_whisper import WhisperModel   # optional extra
        _offline_model = WhisperModel(cfg["offline_model"], device="cpu", compute_type="int8",
                                      download_root=os.path.join(CONFIG_DIR, "models"))
    segs, _ = _offline_model.transcribe(audio, language=cfg["language"] or None,
                                        beam_size=1, vad_filter=True)
    return " ".join(s.text.strip() for s in segs).strip()


def test_groq_key(key):
    try:
        r = requests.get(GROQ_MODELS_URL, timeout=10, headers={"Authorization": f"Bearer {key}"})
        if r.status_code == 200:
            return True, "Key works!"
        if r.status_code == 401:
            return False, "Groq says this key is wrong."
        return False, f"Groq answered with code {r.status_code}."
    except Exception as e:
        return False, f"Could not reach Groq: {e}"[:120]


def paste_text(text):
    try:
        old = pyperclip.paste()
    except Exception:
        old = None
    pyperclip.copy(text)
    time.sleep(0.05)
    keyboard.send("ctrl+v")
    time.sleep(0.3)
    if old is not None:
        pyperclip.copy(old)


def mask_alt_menu():
    """Tap an unused key (VK 0xE8) while Alt is held, so Windows won't open
    an app's menu bar when Alt is released. Same trick AutoHotkey uses."""
    import ctypes
    ctypes.windll.user32.keybd_event(0xE8, 0, 0, 0)
    ctypes.windll.user32.keybd_event(0xE8, 0, 2, 0)


# ---------------------------------------------------------------- start with Windows
def get_autostart():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            cmd = (f'"{sys.executable}"' if getattr(sys, "frozen", False)
                   else f'"{sys.executable}" "{os.path.abspath(__file__)}"')
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except OSError:
                pass


# ---------------------------------------------------------------- on-screen cue
class Overlay:
    """Small floating panel with a live heartbeat line. Runs on the Tk thread."""
    W, H = 300, 64

    def __init__(self, root, app):
        self.root, self.app = root, app
        self.win = None
        self.state = None
        self.tick = 0

    def show(self, state):
        cfg = self.app.cfg
        self.state = state
        if cfg["cue"] == "tray":
            self.hide()
            return
        if self.win is None:
            self._build(cfg)
        self._animate()

    def _build(self, cfg):
        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=KEY_BG)
        w.attributes("-transparentcolor", KEY_BG)
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        if cfg["cue"] == "glow":
            w.geometry(f"{sw}x6+0+{0 if cfg['cue_position'] == 'top' else sh - 6}")
            self.canvas = tk.Canvas(w, width=sw, height=6, bg=cfg["wave_colour"], highlightthickness=0)
        else:
            y = 40 if cfg["cue_position"] == "top" else sh - self.H - 90
            w.geometry(f"{self.W}x{self.H}+{(sw - self.W) // 2}+{y}")
            self.canvas = tk.Canvas(w, width=self.W, height=self.H, bg=KEY_BG, highlightthickness=0)
        self.canvas.pack()
        self.win = w

    def _animate(self):
        if self.win is None or self.state is None:
            return
        cfg = self.app.cfg
        c = self.canvas
        c.delete("all")
        self.tick += 1
        if cfg["cue"] == "glow":
            if self.state == "rec":
                lvl = min(1.0, max(self.app.rec.levels) * 6) if self.app.rec.levels else 0
                c.configure(bg=cfg["wave_colour"] if lvl > 0.15 or self.tick % 10 < 6 else "#555555")
            else:
                c.configure(bg="#3ca0f0")
        else:
            W, H = self.W, self.H
            r = H // 2
            # rounded dark capsule
            c.create_oval(0, 0, H, H, fill="#1d1d24", outline="")
            c.create_oval(W - H, 0, W, H, fill="#1d1d24", outline="")
            c.create_rectangle(r, 0, W - r, H, fill="#1d1d24", outline="")
            # logo-ish status dot
            blink = self.tick % 16 < 10
            dot = "#ff4d5e" if self.state == "rec" else "#3ca0f0"
            if self.state == "rec" and not blink:
                dot = "#7a2a33"
            c.create_oval(18, r - 7, 32, r + 7, fill=dot, outline="")
            x0, x1, mid = 44, W - 22, r
            if self.state == "rec":
                levels = list(self.app.rec.levels)[-70:]
                n = len(levels)
                pts = []
                for i, lv in enumerate(levels):
                    x = x0 + (x1 - x0) * i / max(1, n - 1)
                    amp = min(1.0, lv * 7) * (H / 2 - 8)
                    sign = 1 if i % 2 else -1
                    pts += [x, mid + sign * amp]
                if len(pts) >= 4:
                    c.create_line(*pts, fill=cfg["wave_colour"], width=2, smooth=False)
            else:
                # "writing" - a gentle travelling pulse
                pts = []
                for i in range(60):
                    x = x0 + (x1 - x0) * i / 59
                    d = abs(i - (self.tick * 2) % 60)
                    amp = max(0, 14 - d * 3)
                    pts += [x, mid + (amp if i % 2 else -amp)]
                c.create_line(*pts, fill="#3ca0f0", width=2)
        self.root.after(33, self._animate)

    def hide(self):
        self.state = None
        if self.win is not None:
            self.win.destroy()
            self.win = None


# ---------------------------------------------------------------- settings window
class SettingsWindow:
    def __init__(self, app):
        self.app = app
        cfg = app.cfg
        root = app.root
        if getattr(app, "settings_win", None) is not None and app.settings_win.winfo_exists():
            app.settings_win.lift()
            app.settings_win.focus_force()
            return
        w = tk.Toplevel(root)
        app.settings_win = w
        w.title(f"{APP_NAME} - Settings")
        w.resizable(False, False)
        w.attributes("-topmost", True)
        try:
            from PIL import ImageTk
            self._icon = ImageTk.PhotoImage(load_logo(32))
            w.iconphoto(False, self._icon)
        except Exception:
            pass
        f = ttk.Frame(w, padding=16)
        f.pack(fill="both", expand=True)
        row = 0

        def section(text):
            nonlocal row
            ttk.Label(f, text=text, font=("Segoe UI", 10, "bold")).grid(row=row, column=0, columnspan=3,
                                                                        sticky="w", pady=(10, 2))
            row += 1

        def label(text):
            ttk.Label(f, text=text).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)

        def rev(d, v, default):
            return next((k for k, val in d.items() if val == v), default)

        # --- talking
        section("Talking")
        label("Hold this key to talk")
        self.hotkey = tk.StringVar(value=rev(HOTKEYS, cfg["hotkey"], "Right Alt"))
        ttk.Combobox(f, textvariable=self.hotkey, values=list(HOTKEYS), state="readonly", width=24) \
            .grid(row=row, column=1, sticky="w")
        row += 1
        label("Microphone")
        mics = ["Windows default"] + list_mics()
        self.mic = tk.StringVar(value=cfg["mic_device"] or "Windows default")
        ttk.Combobox(f, textvariable=self.mic, values=mics, state="readonly", width=40) \
            .grid(row=row, column=1, columnspan=2, sticky="w")
        row += 1
        label("Mic sensitivity (boost)")
        self.sens = tk.DoubleVar(value=cfg["sensitivity"])
        self.sens_lbl = ttk.Label(f, width=6)
        ttk.Scale(f, from_=0.5, to=4.0, variable=self.sens, length=220,
                  command=lambda *_: self.sens_lbl.config(text=f"{self.sens.get():.1f}x")) \
            .grid(row=row, column=1, sticky="w")
        self.sens_lbl.grid(row=row, column=2, sticky="w")
        self.sens_lbl.config(text=f"{self.sens.get():.1f}x")
        row += 1
        label("Ignore very quiet clips")
        self.cut = tk.DoubleVar(value=cfg["silence_cutoff"] * 100)
        self.cut_lbl = ttk.Label(f, width=6)
        ttk.Scale(f, from_=0, to=5, variable=self.cut, length=220,
                  command=lambda *_: self.cut_lbl.config(text=self._cut_text())) \
            .grid(row=row, column=1, sticky="w")
        self.cut_lbl.grid(row=row, column=2, sticky="w")
        self.cut_lbl.config(text=self._cut_text())
        row += 1
        label("Mic check")
        self.meter = ttk.Progressbar(f, length=220, maximum=100)
        self.meter.grid(row=row, column=1, sticky="w")
        ttk.Button(f, text="Test mic (3 s)", command=self.mic_test).grid(row=row, column=2, sticky="w")
        row += 1
        label("Language")
        self.lang = tk.StringVar(value=rev(LANGS, cfg["language"], "English"))
        ttk.Combobox(f, textvariable=self.lang, values=list(LANGS), state="readonly", width=24) \
            .grid(row=row, column=1, sticky="w")
        row += 1

        # --- look and sound
        section("Look and sound")
        label("While listening, show")
        self.cue = tk.StringVar(value=rev(CUES, cfg["cue"], "Heartbeat line"))
        ttk.Combobox(f, textvariable=self.cue, values=list(CUES), state="readonly", width=24) \
            .grid(row=row, column=1, sticky="w")
        row += 1
        label("Line colour")
        self.colour = tk.StringVar(value=rev(COLOURS, cfg["wave_colour"], "Gold"))
        ttk.Combobox(f, textvariable=self.colour, values=list(COLOURS), state="readonly", width=24) \
            .grid(row=row, column=1, sticky="w")
        row += 1
        label("Position on screen")
        self.pos = tk.StringVar(value="Top" if cfg["cue_position"] == "top" else "Bottom")
        ttk.Combobox(f, textvariable=self.pos, values=["Bottom", "Top"], state="readonly", width=24) \
            .grid(row=row, column=1, sticky="w")
        row += 1
        self.sounds = tk.BooleanVar(value=cfg["sounds"])
        ttk.Checkbutton(f, text="Beep when it starts and stops listening", variable=self.sounds) \
            .grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1
        self.space = tk.BooleanVar(value=cfg["add_space"])
        ttk.Checkbutton(f, text="Add a space after each sentence", variable=self.space) \
            .grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1

        # --- account
        section("Groq key and startup")
        label("Groq API key")
        self.key = tk.StringVar(value=cfg["groq_api_key"])
        ttk.Entry(f, textvariable=self.key, show="•", width=34).grid(row=row, column=1, sticky="w")
        ttk.Button(f, text="Test key", command=self.key_test).grid(row=row, column=2, sticky="w")
        row += 1
        self.key_msg = ttk.Label(f, text="")
        self.key_msg.grid(row=row, column=1, columnspan=2, sticky="w")
        row += 1
        self.auto = tk.BooleanVar(value=get_autostart())
        ttk.Checkbutton(f, text="Start with Windows", variable=self.auto) \
            .grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1
        self.offline = tk.BooleanVar(value=cfg["engine"] == "offline")
        ttk.Checkbutton(f, text="Work offline (slower, needs the offline add-on)", variable=self.offline) \
            .grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1

        b = ttk.Frame(f)
        b.grid(row=row, column=0, columnspan=3, sticky="e", pady=(14, 0))
        ttk.Button(b, text="Open log", command=lambda: os.startfile(LOG_PATH)).pack(side="left", padx=4)
        ttk.Button(b, text="Cancel", command=w.destroy).pack(side="left", padx=4)
        ttk.Button(b, text="Save", command=self.save).pack(side="left", padx=4)
        ttk.Label(f, text=f"v{VERSION}", foreground="#888").grid(row=row, column=0, sticky="w", pady=(14, 0))

        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry(f"+{(sw - w.winfo_width()) // 2}+{(sh - w.winfo_height()) // 3}")
        w.focus_force()
        self.w = w

    def _cut_text(self):
        v = self.cut.get()
        return "off" if v < 0.05 else f"{v:.1f}"

    def mic_test(self):
        mic = "" if self.mic.get() == "Windows default" else self.mic.get()
        gain = self.sens.get()
        peak = {"v": 0.0}

        def cb(indata, *_):
            x = indata[:, 0].astype(np.float32) / 32768.0
            peak["v"] = float(np.sqrt(np.mean(x ** 2))) * gain

        try:
            stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                    device=find_mic(mic), blocksize=800, callback=cb)
            stream.start()
        except Exception as e:
            self.key_msg.config(text=f"Mic problem: {e}"[:80])
            return
        end = time.time() + 3

        def poll():
            if time.time() < end and self.w.winfo_exists():
                self.meter["value"] = min(100, peak["v"] * 700)
                self.w.after(40, poll)
            else:
                stream.stop()
                stream.close()
                if self.w.winfo_exists():
                    self.meter["value"] = 0
        poll()

    def key_test(self):
        self.key_msg.config(text="Checking...")
        key = self.key.get().strip()

        def run():
            ok, msg = test_groq_key(key)
            self.app.ui.put(lambda: self.key_msg.config(text=("✓ " if ok else "✗ ") + msg))
        threading.Thread(target=run, daemon=True).start()

    def save(self):
        cfg = self.app.cfg
        cfg["hotkey"] = HOTKEYS[self.hotkey.get()]
        cfg["mic_device"] = "" if self.mic.get() == "Windows default" else self.mic.get()
        cfg["sensitivity"] = round(self.sens.get(), 2)
        cfg["silence_cutoff"] = round(self.cut.get() / 100, 4)
        cfg["language"] = LANGS[self.lang.get()]
        cfg["cue"] = CUES[self.cue.get()]
        cfg["wave_colour"] = COLOURS[self.colour.get()]
        cfg["cue_position"] = "top" if self.pos.get() == "Top" else "bottom"
        cfg["sounds"] = self.sounds.get()
        cfg["add_space"] = self.space.get()
        cfg["groq_api_key"] = self.key.get().strip()
        cfg["engine"] = "offline" if self.offline.get() else "cloud"
        save_config(cfg)
        try:
            set_autostart(self.auto.get())
        except Exception:
            log.exception("autostart change failed")
        self.app.bind_hotkey()
        self.app.icon.update_menu()
        log.info("settings saved (hotkey=%s, cue=%s, sens=%s)", cfg["hotkey"], cfg["cue"], cfg["sensitivity"])
        self.w.destroy()
        self.app.icon.notify(f"Saved. Hold {self.hotkey.get()} and speak.", APP_NAME)


# ---------------------------------------------------------------- the app
class App:
    def __init__(self):
        self.cfg = load_config()
        save_config(self.cfg)
        self.rec = Recorder()
        self.recording = False
        self.ui = queue.Queue()                 # jobs for the Tk thread
        self.root = tk.Tk()
        self.root.withdraw()
        self.overlay = Overlay(self.root, self)
        self.settings_win = None
        self.icon = pystray.Icon("HighAlchemyVoice", ICONS["paused" if self.cfg["paused"] else "idle"],
                                 APP_NAME, menu=self.build_menu())

    def build_menu(self):
        return Menu(
            Item("Settings...", lambda *_: self.ui.put(lambda: SettingsWindow(self)), default=True),
            Item(lambda _: f"Hold {self.hotkey_label()} to talk", None, enabled=False),
            Menu.SEPARATOR,
            Item("Pause", lambda *_: self.toggle_pause(), checked=lambda _: self.cfg["paused"]),
            Item("Open log", lambda *_: os.startfile(LOG_PATH)),
            Menu.SEPARATOR,
            Item("Quit High Alchemy Voice", self.quit),
        )

    def hotkey_label(self):
        return next((k for k, v in HOTKEYS.items() if v == self.cfg["hotkey"]), self.cfg["hotkey"].title())

    def toggle_pause(self):
        self.cfg["paused"] = not self.cfg["paused"]
        save_config(self.cfg)
        self.icon.icon = ICONS["paused" if self.cfg["paused"] else "idle"]
        self.icon.update_menu()

    # feedback
    def set_state(self, s):
        self.icon.icon = ICONS["paused" if (s == "idle" and self.cfg["paused"]) else s]
        if s == "idle":
            self.ui.put(self.overlay.hide)
        else:
            self.ui.put(lambda: self.overlay.show(s))

    def beep(self, f):
        if self.cfg["sounds"]:
            threading.Thread(target=winsound.Beep, args=(f, 60), daemon=True).start()

    # hotkey (listen only - never suppress)
    def bind_hotkey(self):
        keyboard.unhook_all()
        keys = self.cfg["hotkey"].split("+")
        trigger, mods = keys[-1], keys[:-1]
        log.info("hotkey bound: %s", self.cfg["hotkey"])
        if not mods and trigger in ("right alt", "alt gr"):
            names = ("right alt", "alt gr")

            seen = {"n": 0}

            def on_event(e):
                if seen["n"] < 40 and e.name and "alt" in e.name:   # helps diagnose key names
                    seen["n"] += 1
                    log.info("alt event: name=%r scan=%s type=%s", e.name, e.scan_code, e.event_type)
                if e.name in names:
                    if e.event_type == keyboard.KEY_DOWN:
                        if not self.recording:
                            mask_alt_menu()
                        self.on_down()
                    else:
                        self.on_up()
            keyboard.hook(on_event)
            return

        def down(e):
            if e.event_type == keyboard.KEY_DOWN and e.name == trigger \
                    and all(keyboard.is_pressed(m) for m in mods):
                self.on_down()
            elif e.event_type == keyboard.KEY_UP and (e.name == trigger or e.name in mods):
                self.on_up()
        keyboard.hook(down)

    def on_down(self):
        if self.recording or self.cfg["paused"]:
            return
        if self.cfg["engine"] == "cloud" and not self.cfg["groq_api_key"]:
            self.icon.notify("Add your Groq key first: click the logo > Settings.", APP_NAME)
            return
        try:
            self.rec.start(self.cfg["mic_device"], self.cfg["sensitivity"])
        except Exception as e:
            log.exception("mic start failed")
            self.icon.notify(f"Could not open the microphone: {e}"[:200], APP_NAME)
            return
        self.recording = True
        log.info("listening")
        self.beep(880)
        self.set_state("rec")

    def on_up(self):
        if not self.recording:
            return
        self.recording = False
        audio = self.rec.stop()
        self.beep(600)
        if audio is None or len(audio) < SAMPLE_RATE * 0.3:
            log.info("too short, ignored")
            self.set_state("idle")
            return
        loud = float(np.sqrt(np.mean(audio ** 2)))
        if loud < self.cfg["silence_cutoff"]:
            log.info("too quiet (%.4f < %.4f), ignored", loud, self.cfg["silence_cutoff"])
            self.icon.notify("I didn't hear anything. Try speaking louder, or raise Mic sensitivity in Settings.",
                             APP_NAME)
            self.set_state("idle")
            return
        self.set_state("busy")
        threading.Thread(target=self.finish, args=(audio,), daemon=True).start()

    def finish(self, audio):
        try:
            t = time.time()
            fn = transcribe_cloud if self.cfg["engine"] == "cloud" else transcribe_offline
            text = fn(audio, self.cfg)
            log.info("transcribed %.1fs audio in %.1fs, %d chars", len(audio) / SAMPLE_RATE,
                     time.time() - t, len(text))
            if text:
                paste_text(text + (" " if self.cfg["add_space"] else ""))
        except Exception as e:
            log.exception("transcription failed")
            self.icon.notify(str(e)[:250], APP_NAME)
        finally:
            self.set_state("idle")

    # lifecycle
    def pump(self):
        try:
            while True:
                self.ui.get_nowait()()
        except queue.Empty:
            pass
        except Exception:
            log.exception("ui job failed")
        self.root.after(30, self.pump)

    def quit(self, *_):
        log.info("quit")
        keyboard.unhook_all()
        try:
            self.icon.stop()
        except Exception:
            log.exception("tray stop failed")
        self.ui.put(self.root.destroy)

    def run(self):
        log.info("start v%s, hotkey=%s, key set=%s", VERSION, self.cfg["hotkey"], bool(self.cfg["groq_api_key"]))
        self.bind_hotkey()
        self.icon.run_detached()
        if self.cfg["engine"] == "cloud" and not self.cfg["groq_api_key"]:
            self.root.after(1500, lambda: SettingsWindow(self))
        else:
            self.root.after(1500, lambda: self.icon.notify(
                f"Ready. Hold {self.hotkey_label()} and speak.", APP_NAME))
        self.pump()
        self.root.mainloop()
        os._exit(0)   # Quit means quit: don't let a leftover thread keep the app alive


def already_running():
    """True if another copy of the app is open (only one tray icon at a time)."""
    import ctypes
    global _instance_mutex
    _instance_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\HighAlchemyVoice")
    if ctypes.windll.kernel32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(
            None, "High Alchemy Voice is already running.\n\nLook for its logo by the clock "
                  "(click the ^ arrow if you can't see it). Right-click it for Settings or Quit.",
            APP_NAME, 0x40)
        return True
    return False


if __name__ == "__main__":
    if already_running():
        sys.exit(0)
    try:
        App().run()
    except Exception:
        log.exception("crashed")
        keyboard.unhook_all()
        raise

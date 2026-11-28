"""
High Alchemy Voice - a tiny tray app for Windows.
Hold the hotkey, speak, let go: your words are typed wherever the cursor is.

Lives in the system tray (by the clock). Right-click the logo for settings.
Speech engine: Groq Whisper (online). Optional offline engine (faster-whisper).
"""

import base64
import io
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
import wave
import winsound
from tkinter import simpledialog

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
SAMPLE_RATE = 16000
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", "."), "HighAlchemyVoice")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

DEFAULT_CONFIG = {
    "groq_api_key": "",
    "hotkey": "right alt",
    "cue": "pill",            # "pill" (floating bubble), "glow" (screen-edge bar), "tray" (icon only)
    "sounds": True,
    "engine": "cloud",        # "cloud" or "offline"
    "offline_model": "base.en",
    "language": "en",
}

GOLD = (212, 175, 55)
STATE_COLORS = {"idle": GOLD, "rec": (230, 60, 70), "busy": (60, 160, 240)}


# ---------- settings ----------
def load_config():
    os.makedirs(CONFIG_DIR, exist_ok=True)
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ---------- logo: Kyle's gold nuggets + flask, with a status dot ----------
def load_logo(size=64):
    img = Image.open(io.BytesIO(base64.b64decode(LOGO_B64))).convert("RGBA")
    return img.resize((size, size), Image.LANCZOS)


def make_logo(dot_color, size=64):
    img = load_logo(size)
    if dot_color:                       # status dot in the empty top-left corner
        d = ImageDraw.Draw(img)
        r = int(size * 0.40)
        d.ellipse((1, 1, r, r), fill=dot_color, outline=(0, 0, 0, 255), width=max(1, size // 24))
    return img


ICONS = {"idle": make_logo(None), "rec": make_logo(STATE_COLORS["rec"]), "busy": make_logo(STATE_COLORS["busy"])}


# ---------- audio ----------
class Recorder:
    def __init__(self):
        self.frames, self.stream = [], None

    def start(self):
        self.frames = []
        self.stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                     callback=lambda i, *_: self.frames.append(i.copy()))
        self.stream.start()

    def stop(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        if not self.frames:
            return None
        audio = np.concatenate(self.frames).flatten()
        if len(audio) < SAMPLE_RATE * 0.3:      # ignore accidental taps
            return None
        return audio


def to_wav(pcm):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def transcribe_cloud(pcm, cfg):
    r = requests.post(GROQ_URL, timeout=30,
                      headers={"Authorization": f"Bearer {cfg['groq_api_key']}"},
                      files={"file": ("speech.wav", to_wav(pcm), "audio/wav")},
                      data={"model": "whisper-large-v3-turbo", "language": cfg["language"],
                            "response_format": "json", "temperature": "0"})
    if r.status_code == 401:
        raise RuntimeError("Your Groq key is missing or wrong. Right-click the logo > Set Groq key.")
    if r.status_code == 429:
        raise RuntimeError("Groq's free limit is used up for now. Try again a bit later.")
    r.raise_for_status()
    return r.json().get("text", "").strip()


_offline_model = None


def transcribe_offline(pcm, cfg):
    global _offline_model
    if _offline_model is None:
        from faster_whisper import WhisperModel   # optional extra
        _offline_model = WhisperModel(cfg["offline_model"], device="cpu", compute_type="int8",
                                      download_root=os.path.join(CONFIG_DIR, "models"))
    segs, _ = _offline_model.transcribe(pcm.astype(np.float32) / 32768.0, language=cfg["language"],
                                        beam_size=1, vad_filter=True)
    return " ".join(s.text.strip() for s in segs).strip()


def paste_text(text):
    try:
        old = pyperclip.paste()
    except Exception:
        old = None
    pyperclip.copy(text + " ")
    time.sleep(0.05)
    keyboard.send("ctrl+v")
    time.sleep(0.3)
    if old is not None:
        pyperclip.copy(old)


def mask_alt_menu():
    """Tap an unused key (VK 0xE8) while Alt is held. Windows then won't open
    the app's menu bar when Alt is released. Same trick AutoHotkey uses."""
    import ctypes
    ctypes.windll.user32.keybd_event(0xE8, 0, 0, 0)
    ctypes.windll.user32.keybd_event(0xE8, 0, 2, 0)   # 2 = KEYEVENTF_KEYUP


# ---------- start with Windows ----------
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
            if getattr(sys, "frozen", False):
                cmd = f'"{sys.executable}"'
            else:
                cmd = f'"{sys.executable}" "{os.path.abspath(__file__)}"'
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except OSError:
                pass


# ---------- on-screen cue (runs on the Tk main thread) ----------
class Cue:
    def __init__(self, root):
        self.root = root
        self.win = None

    def show(self, kind, state):
        self.hide()
        if kind == "tray":
            return
        color = "#%02x%02x%02x" % STATE_COLORS[state]
        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.attributes("-alpha", 0.92)
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        if kind == "glow":
            w.configure(bg=color)
            w.geometry(f"{sw}x5+0+{sh - 5}")
        else:  # pill
            label = "Listening..." if state == "rec" else "Writing..."
            w.configure(bg="#26262e")
            tk.Label(w, text=f"●  {label}", fg=color, bg="#26262e",
                     font=("Segoe UI", 11, "bold"), padx=16, pady=6).pack()
            w.update_idletasks()
            pw = w.winfo_reqwidth()
            w.geometry(f"+{(sw - pw) // 2}+{sh - 120}")
        self.win = w

    def hide(self):
        if self.win is not None:
            self.win.destroy()
            self.win = None


# ---------- the app ----------
class App:
    def __init__(self):
        self.cfg = load_config()
        save_config(self.cfg)
        self.rec = Recorder()
        self.recording = False
        self.ui = queue.Queue()                 # jobs for the Tk thread
        self.root = tk.Tk()
        self.root.withdraw()
        self.cue = Cue(self.root)
        self.icon = pystray.Icon("HighAlchemyVoice", ICONS["idle"], APP_NAME, menu=self.build_menu())

    # menu
    def build_menu(self):
        def cue_item(label, value):
            return Item(label, lambda *_: self.set("cue", value),
                        checked=lambda _: self.cfg["cue"] == value, radio=True)
        return Menu(
            Item(lambda _: f"Hold {self.cfg['hotkey'].title()} to talk", None, enabled=False),
            Menu.SEPARATOR,
            Item("Visual cue", Menu(
                cue_item("Floating bubble", "pill"),
                cue_item("Glow bar at bottom of screen", "glow"),
                cue_item("Logo colour only", "tray"),
            )),
            Item("Sounds", lambda *_: self.set("sounds", not self.cfg["sounds"]),
                 checked=lambda _: self.cfg["sounds"]),
            Item("Change hotkey...", lambda *_: self.ui.put(self.ask_hotkey)),
            Item("Set Groq key...", lambda *_: self.ui.put(self.ask_key)),
            Item("Work offline (slower)", lambda *_: self.set("engine", "offline" if self.cfg["engine"] == "cloud" else "cloud"),
                 checked=lambda _: self.cfg["engine"] == "offline"),
            Item("Start with Windows", lambda *_: set_autostart(not get_autostart()),
                 checked=lambda _: get_autostart()),
            Menu.SEPARATOR,
            Item("Quit", self.quit),
        )

    def set(self, key, value):
        self.cfg[key] = value
        save_config(self.cfg)
        self.icon.update_menu()

    def ask_key(self):
        key = simpledialog.askstring(APP_NAME, "Paste your Groq API key (starts with gsk_):",
                                     show="*", parent=self.root)
        if key:
            self.set("groq_api_key", key.strip())
            self.icon.notify("Key saved. Hold the hotkey and speak!", APP_NAME)

    def ask_hotkey(self):
        hk = simpledialog.askstring(APP_NAME, "Type the key to hold, e.g. right alt, ctrl+space, f9:",
                                    initialvalue=self.cfg["hotkey"], parent=self.root)
        if hk:
            self.set("hotkey", hk.strip().lower())
            self.bind_hotkey()

    # feedback
    def state(self, s):
        self.icon.icon = ICONS[s]
        if s == "idle":
            self.ui.put(self.cue.hide)
        else:
            self.ui.put(lambda: self.cue.show(self.cfg["cue"], s))

    def beep(self, f):
        if self.cfg["sounds"]:
            threading.Thread(target=winsound.Beep, args=(f, 60), daemon=True).start()

    # hotkey
    def bind_hotkey(self):
        keyboard.unhook_all()
        keys = self.cfg["hotkey"].split("+")
        trigger, mods = keys[-1], keys[:-1]
        # SAFETY: this app NEVER blocks (suppresses) any key. It only listens.
        # So even if it crashes or freezes, your keyboard keeps working.
        if not mods and trigger in ("right alt", "alt gr"):
            # Right Alt alone: match by the key's name so Left Alt is ignored.
            names = ("right alt", "alt gr")

            def on_event(e):
                if e.name in names:
                    if e.event_type == keyboard.KEY_DOWN:
                        if not self.recording:
                            mask_alt_menu()    # stop Alt from opening app menus
                        self.on_down()
                    else:
                        self.on_up()
            keyboard.hook(on_event)            # listen only, never suppress
            return
        keyboard.on_press_key(trigger, lambda e: all(keyboard.is_pressed(m) for m in mods) and self.on_down())
        keyboard.on_release_key(trigger, lambda e: self.on_up())
        for m in mods:
            keyboard.on_release_key(m, lambda e: self.on_up())

    def on_down(self):
        if self.recording:
            return
        if self.cfg["engine"] == "cloud" and not self.cfg["groq_api_key"]:
            self.icon.notify("First, right-click the logo > Set Groq key.", APP_NAME)
            return
        self.recording = True
        self.beep(880)
        self.state("rec")
        self.rec.start()

    def on_up(self):
        if not self.recording:
            return
        self.recording = False
        pcm = self.rec.stop()
        self.beep(600)
        if pcm is None:
            self.state("idle")
            return
        self.state("busy")
        threading.Thread(target=self.finish, args=(pcm,), daemon=True).start()

    def finish(self, pcm):
        try:
            fn = transcribe_cloud if self.cfg["engine"] == "cloud" else transcribe_offline
            text = fn(pcm, self.cfg)
            if text:
                paste_text(text)
        except Exception as e:
            self.icon.notify(str(e)[:250], APP_NAME)
        finally:
            self.state("idle")

    # lifecycle
    def pump(self):
        try:
            while True:
                self.ui.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(50, self.pump)

    def quit(self, *_):
        keyboard.unhook_all()
        self.icon.stop()
        self.ui.put(self.root.destroy)

    def run(self):
        self.bind_hotkey()
        self.icon.run_detached()
        msg = (f"Ready. Hold {self.cfg['hotkey'].title()} and speak." if self.cfg["groq_api_key"]
               or self.cfg["engine"] == "offline" else "Welcome! Right-click the logo > Set Groq key.")
        self.root.after(1500, lambda: self.icon.notify(msg, APP_NAME))
        if not self.cfg["groq_api_key"] and self.cfg["engine"] == "cloud":
            self.root.after(2000, self.ask_key)
        self.pump()
        self.root.mainloop()


if __name__ == "__main__":
    App().run()

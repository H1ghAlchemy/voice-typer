# High Alchemy Voice

A tiny Windows tray app: **hold a hotkey, speak, let go**, and your words are typed wherever your cursor is.

## Use
1. Run `HighAlchemyVoice.exe`. Your High Alchemy logo (gold nuggets + flask) appears by the clock (click the ^ arrow if hidden).
2. The first time, it asks for your Groq API key. Paste it in (get one free at console.groq.com > API Keys).
3. Hold the **Right Alt** key (right of the spacebar), speak, let go.

Status dot on the logo: none = ready, red = listening, blue = writing.

## Right-click menu
- Visual cue: floating bubble / glow bar at bottom of screen / logo colour only
- Sounds on/off
- Change hotkey
- Set Groq key
- Work offline (slower; needs `pip install faster-whisper`)
- Start with Windows
- Quit

Settings live in `%APPDATA%\HighAlchemyVoice\config.json` (never commit this file; it holds your key).

## Build
```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt pyinstaller
.venv\Scripts\python make_logo.py
.venv\Scripts\pyinstaller --onefile --noconsole --name HighAlchemyVoice --icon assets\logo.ico high_alchemy_voice.py
```

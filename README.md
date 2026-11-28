# High Alchemy Voice

A tiny Windows tray app: **hold a hotkey, speak, let go**, and your words are typed wherever your cursor is.

## Use
1. Run `HighAlchemyVoice.exe`. Your High Alchemy logo (gold nuggets + flask) appears by the clock (click the ^ arrow if hidden).
2. The first time, the Settings window opens. Paste your Groq API key, click **Test key**, then **Save**.
3. Hold the **Right Alt** key (right of the spacebar), speak, let go.

While you talk, a live heartbeat line shows your voice on screen. Status dot on the logo: none = ready, red = listening, blue = writing, faded = paused.

## Settings (left-click the logo)
- Talk key: Right Alt, Ctrl+Space, Ctrl+Alt+Space, F9, Caps Lock
- Microphone choice, mic sensitivity (boost), ignore very quiet clips, 3-second mic test
- Language: English or auto-detect
- While listening show: heartbeat line / glow bar / logo dot only; line colour; top or bottom of screen
- Beeps on/off, add a space after each sentence
- Groq key with Test button, Start with Windows, work offline
- Open log (`%APPDATA%\HighAlchemyVoice\log.txt`) to see what happened

Right-click the logo for: Settings, Pause, Open log, Quit.

Safety: the app only listens to the keyboard and never blocks any key.

Settings live in `%APPDATA%\HighAlchemyVoice\config.json` (never commit this file; it holds your key).

## Build
```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt pyinstaller
.venv\Scripts\python make_logo.py
.venv\Scripts\pyinstaller --onefile --noconsole --name HighAlchemyVoice --icon assets\logo.ico high_alchemy_voice.py
```

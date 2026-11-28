"""Saves assets/logo.ico (the .exe and shortcut icon) from Kyle's High Alchemy logo."""
import base64
import io
import os

from PIL import Image

from logo_data import LOGO_B64

if __name__ == "__main__":
    os.makedirs("assets", exist_ok=True)
    img = Image.open(io.BytesIO(base64.b64decode(LOGO_B64))).convert("RGBA")
    img.save("assets/logo.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128)])
    print("saved assets/logo.ico")

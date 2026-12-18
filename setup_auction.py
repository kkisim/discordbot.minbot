"""Pair the local bot with its own unpacked Chrome extension."""
from pathlib import Path
import secrets


if __name__ == "__main__":
    folder = Path(__file__).resolve().parent / "auction-extension"
    pair = folder / "pair.js"
    if not pair.exists():
        with pair.open("x", encoding="ascii") as output:
            output.write(f'const PAIR_KEY = "{secrets.token_hex(32)}";\n')
    print(folder)

"""Runs once during the Vercel build (see vercel.json's buildCommand).
Flask's own static_folder isn't served on Vercel -- static assets must live
under public/** instead (see custom.css comment). Mirrors app/static/ there
so app/static/ stays the single source of truth for local dev and
production alike; nothing here needs to be committed to git."""
import shutil
from pathlib import Path

SOURCE = Path(__file__).parent / "app" / "static"
DEST = Path(__file__).parent / "public" / "static"


def main():
    if DEST.exists():
        shutil.rmtree(DEST)
    shutil.copytree(SOURCE, DEST)
    print(f"Copied {SOURCE} -> {DEST}")


if __name__ == "__main__":
    main()

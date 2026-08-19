"""Vercel's Python runtime auto-detects a top-level `app` variable in a
root-level entrypoint file named app.py/index.py/server.py/main.py/wsgi.py/
asgi.py -- this is that file. Local dev keeps using run.py's dev server
instead; this one is only ever imported by Vercel."""
from app import create_app

app = create_app()

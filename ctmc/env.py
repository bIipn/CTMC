"""The `.env` loader shared by every entry point (the meme runner, the check-in and the perps desk).

Kept apart from ctmc/__main__.py so `python -m ctmc perps ...` can load the owner's settings without
importing the meme stack. ctmc/__main__.py re-exports `_load_dotenv`, so older imports keep working.
"""
from __future__ import annotations

import os

__all__ = ["_load_dotenv"]


def _load_dotenv(path: str = ".env") -> None:
    """KEY=value lines from `path` into os.environ; a variable already set wins, a missing file is fine."""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                k, sep, v = line.strip().partition("=")
                if sep and not k.startswith("#") and v:
                    os.environ.setdefault(k.strip(), v.strip())
    except FileNotFoundError:
        pass

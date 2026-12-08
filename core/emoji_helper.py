"""Custom emoji lookup with safe fallback (use with parse_mode=HTML)."""
from __future__ import annotations

import json
from pathlib import Path

from core.config import EMOJI_FILE

DEFAULT = "🔹"


def load_emojis(path: Path = EMOJI_FILE) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_EMOJIS = load_emojis()


def emoji(name: str, emojis: dict | None = None) -> str:
    """Return <tg-emoji> markup if an ID is configured, else plain fallback."""
    data = (emojis if emojis is not None else _EMOJIS).get(name)
    if not isinstance(data, dict):
        return DEFAULT
    fallback = data.get("fallback") or DEFAULT
    emoji_id = str(data.get("id") or "").strip()
    if emoji_id.isdigit():
        return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'
    return fallback

"""Pure, UI-agnostic file name and size-limit helpers (zero aiogram/Telegram imports)."""
from __future__ import annotations

import re
from pathlib import Path

from core.config import settings

DOWNLOAD_LIMIT = 20 * 1024 * 1024  # Bot API getFile limit
UPLOAD_LIMIT = 49 * 1024 * 1024  # Bot API upload limit (~50MB)
PHOTO_LIMIT = 10 * 1024 * 1024  # Bot API photo upload limit (~10MB)

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class FileTooBig(RuntimeError):
    pass


def get_max_bypass_bytes() -> int:
    return max(50, min(1024, getattr(settings, "limit_bypass_max_file_mb", 500))) * 1024 * 1024


def safe_name(name: str, default: str = "file", max_len: int = 140) -> str:
    """Strip Windows-forbidden characters, guard reserved names, and cap length."""
    name = Path(name.replace("\\", "/")).name
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    if not name:
        return default
    p = Path(name)
    stem, suffix = p.stem, p.suffix
    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    if len(stem) + len(suffix) > max_len:
        keep = max(1, max_len - len(suffix))
        stem = stem[:keep].rstrip(" .") or default
    return f"{stem}{suffix}" or default

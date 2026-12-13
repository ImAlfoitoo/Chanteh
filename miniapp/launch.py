"""Validate Telegram's public HTTPS launch URL without exposing configuration to users."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from utils.http import is_public_http_url


def miniapp_url(value: str) -> str | None:
    raw = (value or "").strip()
    if len(raw) > 2048 or re.search(r"[\s\x00-\x20\x7f\\<>\"']", raw):
        return None
    try:
        parsed = urlsplit(raw)
        port = parsed.port  # Reject malformed/out-of-range ports, too.
        host = (parsed.hostname or "").encode("idna").decode("ascii")
        if parsed.scheme != "https" or not is_public_http_url(raw, require_tld=True):
            return None
        if any(not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part) for part in host.split(".")):
            return None
        if port is not None and port < 1:
            return None
    except (ValueError, UnicodeError):
        return None
    # A tunnel origin is a convenient valid configuration; launch its actual app route.
    if not parsed.path or parsed.path == "/":
        return parsed._replace(path="/miniapp").geturl()
    return raw

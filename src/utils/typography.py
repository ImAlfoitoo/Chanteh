"""Clean Persian/English typography for every outgoing message: emoji spacing + anti-emoji-spam.

Rules enforced on text/caption (HTML tags and attributes are never touched):
  1. Exactly one space between an emoji and an adjacent Persian/English/digit word.
  2. A run of consecutive emoji (decorative spam) collapses to the first emoji.
Applied globally through `TidyOutgoingMiddleware` (aiogram request middleware), so no module
has to remember the rule.
"""
from __future__ import annotations

import re
from typing import Any

from aiogram.client.session.middlewares.base import BaseRequestMiddleware

_WORD = r"A-Za-z0-9\u0600-\u06FF"
_BASE = r"[\U0001F000-\U0001F1E5\U0001F200-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF]"
_EMOJI = (
    r"(?:[\U0001F1E6-\U0001F1FF]{2}"  # flags
    rf"|{_BASE}[\U0001F3FB-\U0001F3FF]?[\uFE0F\uFE0E]?(?:\u200D{_BASE}[\uFE0F]?)*)"
)
_TAG_SPLIT = re.compile(r"(<[^>]+>)")
_RUN_RE = re.compile(rf"({_EMOJI})(?:[ \t]*{_EMOJI})+")
_AFTER_RE = re.compile(rf"({_EMOJI})(?=\u2066?[{_WORD}])")
_BEFORE_RE = re.compile(rf"(?<=[{_WORD}])(\u2069?)({_EMOJI})")
_STARTS_WORD = re.compile(rf"^\u2066?[{_WORD}]")


def _tidy_segment(seg: str) -> str:
    seg = _RUN_RE.sub(lambda m: m.group(1), seg)
    seg = _AFTER_RE.sub(r"\1 ", seg)
    seg = _BEFORE_RE.sub(r"\1 \2", seg)
    return seg


def tidy_text(text: str) -> str:
    """Return `text` with clean emoji spacing and without emoji spam (idempotent)."""
    if not text:
        return text
    parts = _TAG_SPLIT.split(text)
    prev_tag = ""
    for i, part in enumerate(parts):
        if i % 2:  # an HTML tag
            prev_tag = part.lower()
            continue
        if not part:
            continue
        tidy = _tidy_segment(part)
        if prev_tag.startswith("</tg-emoji") and _STARTS_WORD.match(tidy):
            tidy = " " + tidy
        parts[i] = tidy
    return "".join(parts)


class TidyOutgoingMiddleware(BaseRequestMiddleware):
    """Tidy `text` / `caption` of every outgoing Bot API request."""

    async def __call__(self, make_request, bot, method) -> Any:
        for attr in ("text", "caption"):
            value = getattr(method, attr, None)
            if isinstance(value, str) and value:
                try:
                    setattr(method, attr, tidy_text(value))
                except Exception:  # typography must never break delivery
                    pass
        return await make_request(bot, method)

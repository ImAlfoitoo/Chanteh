"""Link Maker service: pure UI-agnostic SQLite WAL deep-link storage, SSRF-safe external URL validation, and signed text composition."""
from __future__ import annotations

import html
import os
import re
import secrets
from collections import Counter
from urllib.parse import urlparse

from core.config import settings
from database import db
from utils.http import normalize_public_url

NAME = "link_maker"
BOT_USERNAME = (os.environ.get("BOT_USERNAME") or getattr(settings, "bot_username", "") or "ChantehTools_bot").lstrip("@")
TOKEN_PREFIX = "lm_"
MAX_BUNDLE_ITEMS = 20
MAX_LINKS_PER_USER = 50
MAX_TEXT_LEN = 3800
MAX_BUTTON_TEXT_LEN = 64
MAX_SIGNATURE_LEN = 160
MAX_URL_LEN = 2048

SUPPORTED_POST_TYPES = {"text", "photo", "video", "document", "audio", "voice", "animation"}

_TYPE_LABELS: dict[str, str] = {
    "text": "متن",
    "photo": "عکس",
    "video": "ویدیو",
    "audio": "فایل صوتی",
    "voice": "ویس",
    "document": "فایل",
    "animation": "گیف",
    "video_note": "ویدیومسیج",
    "sticker": "استیکر",
}
_TOKEN_RE = re.compile(r"^lm_[A-Za-z0-9_-]{6,32}$")


def new_token() -> str:
    """Generate a compact, unguessable Telegram deep-link token (`lm_...`)."""
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(8)}"


def is_valid_token(token: str) -> bool:
    return bool(_TOKEN_RE.match((token or "").strip()))


def build_deep_link(token: str, bot_username: str = BOT_USERNAME) -> str:
    uname = (bot_username or BOT_USERNAME).lstrip("@")
    return f"https://t.me/{uname}?start={token}"


def normalize_external_url(raw: str) -> str | None:
    """Validate and normalize a public HTTP/HTTPS URL suitable for Telegram inline URL buttons."""
    return normalize_public_url(raw, max_len=MAX_URL_LEN)


def link_target_url(link: dict, bot_username: str = BOT_USERNAME) -> str:
    """Return the direct public URL for an external link or the Chanteh deep link for an internal link."""
    ext = (link.get("external_url") or "").strip()
    if ext:
        return ext
    return build_deep_link(link["token"], bot_username=bot_username)


def describe_items_breakdown(items: list[dict]) -> str:
    """Return a clean Persian breakdown of item types, e.g. '۲ عکس و ۱ فایل'."""
    if not items:
        return "بدون محتوا"
    counts = Counter(it["item_type"] for it in items)
    parts = [f"{n} {_TYPE_LABELS.get(k, k)}" for k, n in counts.most_common()]
    if len(parts) == 1:
        return parts[0]
    return "، ".join(parts[:-1]) + " و " + parts[-1]


def summarize_items(items: list[dict]) -> str:
    """Create a concise, human-readable Persian title for a single item or bundle."""
    if not items:
        return "محتوای خالی"
    if len(items) == 1:
        it = items[0]
        if it.get("file_name"):
            return str(it["file_name"])[:60]
        if it.get("text_content"):
            first = it["text_content"].splitlines()[0].strip()
            return (first[:42] + "…") if len(first) > 42 else first
        return _TYPE_LABELS.get(it["item_type"], "محتوا")
    counts = Counter(it["item_type"] for it in items)
    parts = [f"{n} {_TYPE_LABELS.get(k, k)}" for k, n in counts.most_common(3)]
    return "بسته (" + " و ".join(parts) + ")"


async def create_link(
    creator_id: int,
    items: list[dict],
    title: str | None = None,
    *,
    description: str = "",
) -> tuple[str, str]:
    """Persist Chanteh deep-link items in SQLite WAL and return `(token, deep_link_url)`."""
    if not items:
        raise ValueError("empty_items")
    if len(items) > MAX_BUNDLE_ITEMS:
        raise ValueError("too_many_items")
    existing_count = await db.link_count_by_creator(creator_id)
    if existing_count >= MAX_LINKS_PER_USER:
        raise ValueError("link_limit_reached")
    token = new_token()
    label = (title or summarize_items(items)).strip()[:120]
    await db.link_create(token, creator_id, label, items, description=(description or "").strip())
    return token, build_deep_link(token)


async def create_external_link(
    creator_id: int,
    raw_url: str,
    title: str | None = None,
    *,
    description: str = "",
) -> tuple[str, str]:
    """Validate and persist a general/external public URL in SQLite WAL; returns `(token, normalized_url)`."""
    url = normalize_external_url(raw_url)
    if not url:
        raise ValueError("invalid_url")
    existing_count = await db.link_count_by_creator(creator_id)
    if existing_count >= MAX_LINKS_PER_USER:
        raise ValueError("link_limit_reached")
    token = new_token()
    parsed = urlparse(url)
    default_title = (parsed.hostname or url).removeprefix("www.")
    label = (title or default_title).strip()[:120]
    await db.link_create(
        token,
        creator_id,
        label,
        [],
        description=(description or "").strip(),
        external_url=url,
    )
    return token, url


async def resolve_link_for_delivery(token: str) -> tuple[str, dict | None]:
    """Pure SQLite link resolver returning `('ok' | 'not_found' | 'disabled', link_dict)` and incrementing views on `'ok'`."""
    if not is_valid_token(token):
        return "not_found", None
    link = await db.link_get(token)
    if not link or (not link["items"] and not link.get("external_url")):
        return "not_found", None
    if not link["is_active"]:
        return "disabled", link
    await db.link_increment_views(token)
    updated = dict(link)
    updated["views"] = int(link.get("views") or 0) + 1
    return "ok", updated


def compose_signed_text(body: str, signature: str = "", *, max_len: int = 4096) -> str:
    """Compose HTML-safe message text/caption with the signature placed cleanly INSIDE the message body."""
    raw_body = (body or "").strip()
    raw_sig = (signature or "").strip()[:MAX_SIGNATURE_LEN]

    if not raw_body and not raw_sig:
        return ""
    if not raw_sig:
        return _truncate_html_escaped(raw_body, max_len)
    if not raw_body:
        return _truncate_html_escaped(raw_sig, max_len)

    esc_sig = html.escape(raw_sig)
    sep = "\n\n"
    budget = max_len - len(sep) - len(esc_sig)
    if budget <= 0:
        return _truncate_html_escaped(raw_sig, max_len)
    esc_body = _truncate_html_escaped(raw_body, budget)
    return f"{esc_body}{sep}{esc_sig}"


def _truncate_html_escaped(raw: str, max_len: int) -> str:
    """Escape `raw` to HTML while guaranteeing the resulting string never exceeds `max_len` or breaks entities."""
    escaped = html.escape(raw)
    if len(escaped) <= max_len:
        return escaped
    if max_len <= 1:
        return escaped[:max_len]
    lo, hi = 0, len(raw)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(html.escape(raw[:mid])) + 1 <= max_len:
            lo = mid
        else:
            hi = mid - 1
    trimmed = raw[:lo].rstrip()
    return html.escape(trimmed) + "…"

"""Reusable Telegram UI, BiDi-safe glass cards, job lifecycle, Pre-Action Cancel, Contextual Suggestions, and error helpers."""
from __future__ import annotations

import html
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from aiogram.types import CallbackQuery, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Message

from utils.cache import UserTokenStore
from utils.errors import friendly_error
from utils.http import extract_og_images
from utils.tg_files import cleanup, new_workdir

# ---------- 0. BiDi-Safe Typography & Modern Glassmorphic Card Helpers ----------

_LRI = "\u2066"  # Left-to-Right Isolate
_PDI = "\u2069"  # Pop Directional Isolate
_COPY_TEXT_MAX_LEN = 256  # Official Telegram Bot API CopyTextButton.text ceiling (1-256 chars)
_PROTECTED_SEG_RE = re.compile(r"(<[^>]+>|\u2066[^\u2069]*\u2069|&(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z0-9]+);)")
_INNER_BQ_RE = re.compile(r"</?blockquote(?:\s+expandable)?\s*>", re.I)
# W3C Inline BiDi: isolate URLs, @handles, .extensions, digit/plus-leading tech tokens (1080p, 48kHz, 4G/3G, 7-Zip, +98...),
# 2-char acronyms (AI, QR, MB), and multi-word Latin runs embedded inside Persian RTL prose.
_LATIN_RUN_RE = re.compile(
    r"(?<![\w/=@\u2066])("
    r"https?://[^\s<>\"\u2066\u2069،؛؟]+"
    r"|@[A-Za-z0-9_]{2,32}"
    r"|\.[A-Za-z0-9]{2,8}\b"
    r"|\+\d[\d\s\-]{5,18}\d"
    r"|[0-9]+[A-Za-z][A-Za-z0-9_+.#/\-]*(?:[ \t]+[A-Za-z0-9][A-Za-z0-9_+.#/\-]*){0,4}"
    r"|[A-Za-z][A-Za-z0-9_+.#/\-]*(?:[ \t]+[A-Za-z0-9][A-Za-z0-9_+.#/\-]*){0,5}"
    r")(?![\w\u2069])"
)
_END_PUNCT = (".", "؟", "!", ":", "…", "؛")


def ltr(text: str) -> str:
    """Isolate an English/Latin token safely inside RTL Persian prose so BiDi never scrambles it."""
    s = (text or "").strip()
    if not s:
        return ""
    if s.startswith(_LRI) and s.endswith(_PDI):
        return s
    return f"{_LRI}{s}{_PDI}"


def _wrap_ltr_match(m: re.Match[str]) -> str:
    tok = m.group(1)
    # Trim trailing whitespace/punctuation so directional isolate hugs the LTR run tightly (W3C BiDi rule)
    stripped = tok.rstrip(" .,:;!?/")
    tail = tok[len(stripped) :]
    if not stripped:
        return tok
    return f"{_LRI}{stripped}{_PDI}{tail}"


def bidi_safe(text: str) -> str:
    """Wrap bare Latin/English/URL/tech runs outside HTML tags & entities in Unicode LRI/PDI isolates (idempotent)."""
    if not text or not re.search(r"[A-Za-z]", text) or not re.search(r"[\u0600-\u06FF]", text):
        return text
    parts = _PROTECTED_SEG_RE.split(text)
    for i in range(0, len(parts), 2):
        seg = parts[i]
        if seg and re.search(r"[A-Za-z]", seg):
            parts[i] = _LATIN_RUN_RE.sub(_wrap_ltr_match, seg)
    return "".join(parts)


def safe_copy_btn(label: str, text: str, *, allow_truncate: bool = True) -> InlineKeyboardButton | None:
    """Build a neutral CopyTextButton respecting Telegram Bot API's strict 1-256 char limit."""
    clean = (text or "").strip()
    if not clean:
        return None
    if len(clean) > _COPY_TEXT_MAX_LEN:
        if not allow_truncate or clean.startswith(("http://", "https://")):
            return None
        clean = clean[:_COPY_TEXT_MAX_LEN]
    return InlineKeyboardButton(text=label, copy_text=CopyTextButton(text=clean))


def ensure_period(text: str) -> str:
    """Ensure a clean Persian declarative sentence ends with a period when appropriate."""
    s = (text or "").strip()
    if not s:
        return s
    plain = re.sub(r"<[^>]+>", "", s).rstrip()
    if not plain or plain.endswith(_END_PUNCT):
        return s
    return s + "."


def glass_box(lines: list[str], *, expandable: bool = False) -> str:
    """Wrap spaced lines in Telegram's native translucent glass callout (`<blockquote>`), preventing nested blockquotes."""
    from utils.typography import tidy_text

    cleaned = [tidy_text(bidi_safe(_INNER_BQ_RE.sub("", ln))) for ln in lines if ln is not None]
    body = "\n".join(cleaned)
    tag = "blockquote expandable" if expandable else "blockquote"
    return f"<{tag}>{body}</{tag}>"


def tool_card(
    icon: str,
    title: str,
    purpose: str,
    features: list[str],
    limits: str,
    prompt: str,
) -> str:
    """Modern frosted-glass intro card with airy spacing, clean punctuation, and BiDi isolation."""
    from utils.typography import tidy_text

    body_lines: list[str] = [f"◈ <b>کاربرد:</b> {ensure_period(purpose)}"]
    if features:
        body_lines.append("")
        body_lines.append("◉ <b>امکانات:</b>")
        for feat in features:
            body_lines.append(f"  ▸ {ensure_period(feat)}")
    if limits:
        body_lines.append("")
        body_lines.append(f"○ <b>محدودیت:</b> {ensure_period(limits)}")

    parts = [
        f"{icon}  <b>{bidi_safe(title)}</b>",
        "",
        glass_box(body_lines),
    ]
    if prompt:
        parts.extend(["", f"▸ {bidi_safe(prompt)}"])
    return tidy_text("\n".join(parts))


def step_card(icon: str, title: str, lines: list[str], prompt: str = "") -> str:
    """Compact frosted-glass card with generous spacing for sub-steps and confirmations."""
    from utils.typography import tidy_text

    parts = [f"{icon}  <b>{bidi_safe(title)}</b>"]
    if lines:
        parts.extend(["", glass_box(lines)])
    if prompt:
        parts.extend(["", f"▸ {bidi_safe(prompt)}"])
    return tidy_text("\n".join(parts))


# ---------- 1. Pre-Action Quick Summary & Instant Cancel registry ----------

_PENDING_TTL = 900  # 15 minutes
_PENDING_JOBS: UserTokenStore[dict] = UserTokenStore(ttl_seconds=_PENDING_TTL, max_size=250, token_nbytes=6)


def register_pending_job(user_id: int, payload: dict) -> str:
    """Register a heavy operation awaiting 1-tap start or instant cancel."""
    return _PENDING_JOBS.register(user_id, dict(payload))


def pop_pending_job(token: str, user_id: int) -> dict | None:
    return _PENDING_JOBS.pop(token, user_id)


def pre_action_kb(token: str, prefix: str = "pj") -> InlineKeyboardMarkup:
    """Clean neutral confirmation buttons (strict color rule: no color outside Back/Home)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="▶️ شروع پردازش", callback_data=f"{prefix}:go:{token}"),
                InlineKeyboardButton(text="❌ لغو", callback_data=f"{prefix}:no:{token}"),
            ]
        ]
    )


# ---------- 2. Contextual Related Tool Suggestions registry ----------

_CTX_PAYLOADS: UserTokenStore[dict] = UserTokenStore(ttl_seconds=1800, max_size=250, token_nbytes=6)


def register_ctx_payload(user_id: int, payload: dict) -> str:
    """Store lightweight metadata (file_id/item_type/text) for 1-tap contextual follow-up buttons."""
    return _CTX_PAYLOADS.register(user_id, dict(payload))


def get_ctx_payload(token: str, user_id: int) -> dict | None:
    return _CTX_PAYLOADS.get(token, user_id)


def related_actions_kb(buttons: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Build a compact 1-row neutral inline keyboard of at most 2 contextual follow-up actions."""
    row = [
        InlineKeyboardButton(text=label, callback_data=cb)
        for label, cb in buttons[:2]
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row] if row else [])


# ---------- Safe message lifecycle helpers ----------


async def safe_delete(msg) -> None:
    """Delete a Telegram message without raising if already deleted or unmodifiable."""
    if msg is None:
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def safe_edit_text(msg, text: str, **kwargs) -> None:
    """Edit a Telegram message safely, ignoring 'message is not modified' / API errors."""
    if msg is None or not hasattr(msg, "edit_text"):
        return
    try:
        await msg.edit_text(text, **kwargs)
    except Exception:
        pass


async def safe_clear_markup(call: CallbackQuery) -> None:
    """Remove inline keyboard from a callback message safely."""
    msg = getattr(call, "message", None)
    if msg is None or not hasattr(msg, "edit_reply_markup"):
        return
    try:
        await msg.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@asynccontextmanager
async def job_workdir(
    message: Message,
    wait_text: str,
    user_id: int | str | None = None,
) -> AsyncIterator[tuple[Path, object]]:
    """Create a per-job temp workdir + status message; always clean both on exit."""
    uid = user_id if user_id is not None else (message.from_user.id if message.from_user else 0)
    status = await message.answer(wait_text, parse_mode="HTML")
    workdir = new_workdir(uid)
    try:
        yield workdir, status
    finally:
        cleanup(workdir)
        await safe_delete(status)


def ui_preview_notice_html() -> str:
    """Clean glassmorphic notice shown when UI_PREVIEW_MODE=1 intercepts any processing or download step."""
    return step_card(
        "👁",
        "حالت پیش‌نمایش رابط کاربری (UI Preview)",
        [
            "◈ این بخش در حالت <b>پیش‌نمایش رابط کاربری</b> قرار دارد و پردازش‌های سنگین (هوش مصنوعی، FFmpeg و دانلود فایل) روی سیستم محلی غیرفعال نگه داشته شده‌اند.",
            "",
            "◉ رابط کاربری، دکمه‌ها و ساختار کامل آماده انتقال و اجرای کامل روی سرور اصلی هستند.",
        ],
        "برای بررسی بخش‌های دیگر از «بازگشت» یا «منوی اصلی» استفاده کنید:",
    )


def format_error_reply(prefix_emoji: str, fallback_title: str, exc: Exception, context: str = "") -> str:
    """Build a BiDi-safe glassmorphic Persian error message using friendly_error with concise technical fallback."""
    if "ui_preview_mode_active" in str(exc).lower():
        return ui_preview_notice_html()
    hint = friendly_error(exc, context=context)
    if hint:
        return f"{prefix_emoji}  <b>{bidi_safe(fallback_title)}</b>\n\n{glass_box([f'◈ {hint}'])}"
    detail = html.escape(str(exc)[-220:])
    if detail:
        return f"{prefix_emoji}  <b>{bidi_safe(fallback_title)}</b>\n\n{glass_box([f'<code>{detail}</code>'])}"
    return f"{prefix_emoji}  <b>{bidi_safe(fallback_title)}</b>"

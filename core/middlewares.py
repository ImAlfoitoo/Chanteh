"""User tracking, access/anti-flood throttling, official channel gate, and global error handling middlewares."""
from __future__ import annotations

from collections import deque
import asyncio
import html
import logging
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject, Update

from core import admin_auth
from core.config import settings
from core.keyboards import MENU_TEXTS
from database import db

log = logging.getLogger("chanteh.middleware")

ERROR_TEXT = "⚠️ مشکلی پیش آمد. لطفاً یک‌بار دیگر تلاش کنید."
THROTTLE_TEXT = "⏳ پیام‌ها خیلی پشت‌سرهم ارسال شدند؛ لطفاً ۲ ثانیه صبر کنید و دوباره بفرستید."
QUEUE_FULL_TEXT = (
    "⏳  <b>صف درخواست‌های هم‌زمان شما پر است</b>\n\n"
    "<blockquote>"
    "◈ هم‌اکنون چند فایل از طرف شما در حال پردازش یا در نوبت است.\n"
    "◉ لطفاً چند لحظه صبر کنید تا کارهای قبلی تمام شود، سپس فایل بعدی را بفرستید."
    "</blockquote>"
)
MAINTENANCE_TEXT = (
    "🔧  <b>حالت تعمیر و بروزرسانی فعال است</b>\n\n"
    "<blockquote>◈ ربات چنته هم‌اکنون در حال بروزرسانی سرویس‌ها است و تا دقایقی دیگر با امکانات کامل در دسترس خواهد بود.\n"
    "◉ لطفاً کمی بعد دوباره تلاش کنید.</blockquote>"
)

_MAINT_CACHE: list[float | bool] = [0.0, False]  # [expires_monotonic, enabled]
_CHAN_CFG_CACHE: list[object] = [0.0, {"channel": "", "url": "", "force_join": False}]
_CHAN_MEMBER_CACHE: dict[tuple[int, str], tuple[float, bool]] = {}
_ALLOWED_MEMBER_STATUSES = frozenset({"creator", "administrator", "member"})


def clear_maintenance_cache() -> None:
    _MAINT_CACHE[0] = 0.0


def clear_channel_cache(user_id: int | None = None) -> None:
    """Invalidate cached official-channel config and/or a specific user's membership status."""
    _CHAN_CFG_CACHE[0] = 0.0
    if user_id is None:
        _CHAN_MEMBER_CACHE.clear()
    else:
        for k in [key for key in _CHAN_MEMBER_CACHE if key[0] == int(user_id)]:
            _CHAN_MEMBER_CACHE.pop(k, None)


def build_channel_join_prompt(channel_cfg: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Build a beginner-friendly official channel join card + neutral inline buttons (`style=None`)."""
    ch = str(channel_cfg.get("channel") or "").strip()
    url = str(channel_cfg.get("url") or "").strip()
    if not url and ch.startswith("@"):
        url = f"https://t.me/{ch.lstrip('@')}"
    disp = html.escape(ch if ch.startswith("@") else (url or "کانال رسمی چنته"))
    text = (
        "📢  <b>عضویت در کانال رسمی چنته</b>\n\n"
        "<blockquote>"
        f"◈ برای استفاده رایگان از همه امکانات ربات، ابتدا در کانال رسمی ما ({disp}) عضو شوید.\n"
        "◉ ۱) روی دکمه <b>«📢 ورود و عضویت در کانال»</b> بزنید و دکمه Join را لمس کنید.\n"
        "◉ ۲) سپس به ربات برگردید و روی <b>«✅ عضو شدم / بررسی مجدد»</b> بزنید."
        "</blockquote>"
    )
    rows: list[list[InlineKeyboardButton]] = []
    if url:
        rows.append([InlineKeyboardButton(text="📢 ورود و عضویت در کانال رسمی چنته", url=url)])
    rows.append([InlineKeyboardButton(text="✅ عضو شدم / بررسی مجدد", callback_data="core:chkjoin")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def check_user_joined_official_channel(bot: Any, user_id: int, channel_cfg: dict, *, bypass_cache: bool = False, strict: bool = False) -> bool:
    """Verify via Telegram Bot API whether `user_id` is a member of `channel_cfg['channel']`.

    Mandatory targets require a successful response. Legacy optional checks may fail open.
    """
    target = str(channel_cfg.get("channel") or "").strip()
    if not target or bot is None or not hasattr(bot, "get_chat_member"):
        return not strict

    cache_key = (int(user_id), target.lower())
    now = time.monotonic()
    if not bypass_cache:
        cached = _CHAN_MEMBER_CACHE.get(cache_key)
        if cached is not None and now < cached[0]:
            return cached[1]

    chat_ref: int | str = int(target) if target.lstrip("-").isdigit() else target
    try:
        async with asyncio.timeout(6):
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=int(user_id))
        status = str(getattr(member, "status", "") or "").lower()
        # Handle enum values like ChatMemberStatus.MEMBER
        if "." in status:
            status = status.rsplit(".", 1)[-1]
        if status == "restricted":
            is_member = bool(getattr(member, "is_member", False))
        else:
            is_member = status in _ALLOWED_MEMBER_STATUSES
    except Exception as exc:
        log.warning("Membership check unavailable for %s: %s", target, type(exc).__name__)
        return not strict

    if len(_CHAN_MEMBER_CACHE) > 5000:
        _CHAN_MEMBER_CACHE.clear()
    _CHAN_MEMBER_CACHE[cache_key] = (now + (60.0 if is_member else 8.0), is_member)
    return is_member


async def membership_prompt(bot, uid: int, *, live: bool = False):
    from utils.bot_ui import step_card

    targets = await db.mandatory_chats(active_only=True)
    if not targets or await admin_auth.is_admin(uid):
        return None
    joined = await asyncio.gather(*(check_user_joined_official_channel(
        bot, uid, {'channel': t['chat_id']}, bypass_cache=live, strict=True
    ) for t in targets))
    rows = [[InlineKeyboardButton(text='📢 ' + t['title'][:55], url=t['invite_url'])]
            for t, ok in zip(targets, joined) if not ok]
    if not rows:
        return None
    rows.append([InlineKeyboardButton(text='✅ عضو شدم / بررسی مجدد', callback_data='core:chkjoin')])
    return step_card('📢', 'عضویت اجباری', [
        'برای استفاده از ربات، ابتدا در کانال(های) زیر عضو شوید و سپس بررسی عضویت را بزنید.',
        'اگر قبلاً عضو شده‌اید و تأیید انجام نشد، کمی بعد دوباره امتحان کنید.',
    ]), InlineKeyboardMarkup(inline_keyboard=rows)


def _is_media_message(event: TelegramObject) -> bool:
    """Return True for media/file/album messages that must never be throttled."""
    if not isinstance(event, Message):
        return False
    return bool(
        event.media_group_id
        or event.document
        or event.photo
        or event.video
        or event.audio
        or event.voice
        or event.animation
        or event.video_note
        or event.sticker
    )


class AccessAndThrottleMiddleware(BaseMiddleware):
    """Enforces `is_banned`, Maintenance Mode, Official Channel Force-Join, and album-safe anti-spam guard."""

    def __init__(
        self,
        cooldown: float = 0.75,
        max_tracked: int = 5000,
        burst_limit: int = 12,
        burst_window: float = 6.0,
    ) -> None:
        self.cooldown = cooldown
        self.max_tracked = max_tracked
        self.burst_limit = burst_limit
        self.burst_window = burst_window
        self._last_text: dict[int, float] = {}
        self._last_warn: dict[int, float] = {}
        self._burst_events: dict[int, deque[float]] = {}

    async def _check_maintenance(self) -> bool:
        now = time.monotonic()
        if now < float(_MAINT_CACHE[0]):
            return bool(_MAINT_CACHE[1])
        try:
            enabled = await db.is_maintenance_mode()
        except Exception:
            enabled = False
        _MAINT_CACHE[0] = now + 3.0
        _MAINT_CACHE[1] = enabled
        return enabled

    async def _get_channel_cfg(self) -> dict:
        now = time.monotonic()
        if now < float(_CHAN_CFG_CACHE[0]):  # type: ignore[arg-type]
            return dict(_CHAN_CFG_CACHE[1])  # type: ignore[arg-type]
        try:
            cfg = await db.get_official_channel()
        except Exception:
            cfg = {"channel": "", "url": "", "force_join": False}
        _CHAN_CFG_CACHE[0] = now + 5.0
        _CHAN_CFG_CACHE[1] = cfg
        return cfg

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user") or getattr(event, "from_user", None)
        if not user or getattr(user, "is_bot", False):
            return await handler(event, data)
        uid = user.id
        if admin_auth.is_owner(uid):
            return await handler(event, data)
        # Enforce DB ban flag if set (with a clear notice instead of a silent drop)
        try:
            if await db.is_user_banned(uid):
                try:
                    if isinstance(event, CallbackQuery):
                        await event.answer("حساب شما توسط مدیریت مسدود شده است.", show_alert=True)
                    elif isinstance(event, Message):
                        await event.answer("🚫 حساب شما توسط مدیریت مسدود شده است. برای پیگیری با پشتیبانی در تماس باشید.")
                except Exception:
                    pass
                return None
        except Exception:
            pass
        # Enforce Maintenance Mode for non-admin users
        if await self._check_maintenance() and not await admin_auth.is_admin(uid):
            answer = getattr(event, "answer", None)
            if answer:
                try:
                    if isinstance(event, Message):
                        await event.answer(MAINTENANCE_TEXT, parse_mode="HTML")
                    else:
                        await answer("🔧 ربات در حال بروزرسانی است؛ کمی بعد تلاش کنید.", show_alert=True)
                except Exception:
                    pass
            return None

        # Sliding-window burst anti-spam guard across non-media messages & rapid button spam
        now = time.monotonic()
        if not _is_media_message(event):
            dq = self._burst_events.get(uid)
            if dq is None:
                if len(self._burst_events) >= self.max_tracked:
                    self._burst_events.clear()
                dq = deque()
                self._burst_events[uid] = dq
            while dq and (now - dq[0]) > self.burst_window:
                dq.popleft()
            if len(dq) >= self.burst_limit:
                if now - self._last_warn.get(uid, 0.0) >= 4.0:
                    self._last_warn[uid] = now
                    try:
                        if isinstance(event, CallbackQuery):
                            await event.answer(THROTTLE_TEXT, show_alert=False)
                        elif isinstance(event, Message):
                            await event.answer(THROTTLE_TEXT)
                    except Exception:
                        pass
                return None
            dq.append(now)

        # Protect private deep links and callbacks as well as ordinary messages.
        cb_data = (getattr(event, "data", None) or "").strip() if isinstance(event, CallbackQuery) else ""
        msg = event.message if isinstance(event, CallbackQuery) else event
        private = getattr(getattr(msg, 'chat', None), 'type', None) == 'private'
        if private and cb_data != 'core:chkjoin':
            prompt = await membership_prompt(data.get('bot') or getattr(event, 'bot', None), uid)
            if prompt:
                if isinstance(event, CallbackQuery):
                    await event.answer()
                await msg.answer(prompt[0], reply_markup=prompt[1], parse_mode='HTML')
                return None
            chan_cfg = await self._get_channel_cfg()
            if chan_cfg.get("enabled", True) and chan_cfg.get("force_join") and chan_cfg.get("channel") and not await admin_auth.is_admin(uid):
                bot = data.get("bot") or getattr(event, "bot", None)
                # Strict gate: an API error must never fail open into the bot.
                joined = await check_user_joined_official_channel(bot, uid, chan_cfg, strict=True)
                if not joined:
                    prompt_html, join_kb = build_channel_join_prompt(chan_cfg)
                    try:
                        if isinstance(event, CallbackQuery):
                            await event.answer("ابتدا در کانال رسمی چنته عضو شوید 📢", show_alert=False)
                            if event.message:
                                await event.message.answer(prompt_html, reply_markup=join_kb, parse_mode="HTML")
                        elif isinstance(event, Message):
                            await event.answer(prompt_html, reply_markup=join_kb, parse_mode="HTML")
                    except Exception:
                        pass
                    return None

        # Never apply 0.75s text cooldown to media/documents/albums, callbacks, or reply-keyboard navigation buttons
        if _is_media_message(event) or not isinstance(event, Message) or not event.text or event.text in MENU_TEXTS:
            return await handler(event, data)
        prev = self._last_text.get(uid, 0.0)
        if now - prev < self.cooldown:
            if now - self._last_warn.get(uid, 0.0) >= 5.0:
                self._last_warn[uid] = now
                try:
                    await event.answer(THROTTLE_TEXT)
                except Exception:
                    pass
            return None
        if len(self._last_text) >= self.max_tracked:
            self._last_text.clear()
            self._last_warn.clear()
        self._last_text[uid] = now
        return await handler(event, data)


class UserTrackingMiddleware(BaseMiddleware):
    """Upserts the sending user on every message/callback."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user and not user.is_bot:
            try:
                await db.upsert_user(user.id, user.username, user.full_name)
            except Exception:  # tracking must never break the bot
                log.exception("user tracking failed")
        return await handler(event, data)


class ErrorMiddleware(BaseMiddleware):
    """Catches handler exceptions (UI_PREVIEW_MODE & per-user queue caps), logs cleanly, and informs the user."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        from utils.bot_ui import ui_preview_notice_html
        from utils.queue_manager import PreviewModeIdle, UserQueueFullError

        try:
            return await handler(event, data)
        except PreviewModeIdle:
            notice = ui_preview_notice_html()
            if isinstance(event, Update):
                if event.message:
                    try:
                        await event.message.answer(notice, parse_mode="HTML")
                    except Exception:
                        pass
                elif event.callback_query:
                    try:
                        await event.callback_query.answer("حالت پیش‌نمایش UI فعال است 👁")
                        if event.callback_query.message:
                            await event.callback_query.message.answer(notice, parse_mode="HTML")
                    except Exception:
                        pass
            else:
                answer = getattr(event, "answer", None)
                if answer:
                    try:
                        await answer(notice, parse_mode="HTML")
                    except Exception:
                        pass
            return None
        except UserQueueFullError:
            if isinstance(event, Update):
                if event.message:
                    try:
                        await event.message.answer(QUEUE_FULL_TEXT, parse_mode="HTML")
                    except Exception:
                        pass
                elif event.callback_query:
                    try:
                        await event.callback_query.answer("صف درخواست هم‌زمان شما پر است؛ چند لحظه صبر کنید ⏳", show_alert=True)
                    except Exception:
                        pass
            else:
                answer = getattr(event, "answer", None)
                if answer:
                    try:
                        await answer(QUEUE_FULL_TEXT, parse_mode="HTML")
                    except Exception:
                        pass
            return None
        except Exception:
            log.exception("unhandled error")
            if isinstance(event, Update):
                if event.message:
                    try:
                        await event.message.answer(ERROR_TEXT)
                    except Exception:
                        log.exception("failed to notify user")
                elif event.callback_query:
                    try:
                        await event.callback_query.answer(ERROR_TEXT, show_alert=True)
                    except Exception:
                        log.exception("failed to answer callback error")
            else:
                answer = getattr(event, "answer", None)
                if answer:
                    try:
                        await answer(ERROR_TEXT)
                    except Exception:
                        log.exception("failed to notify user")
            return None

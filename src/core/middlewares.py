"""User tracking, access/anti-flood throttling, official channel gate, and global error handling middlewares."""
from __future__ import annotations

from collections import deque
import asyncio
import logging
import re
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject, Update

from core import admin_auth
from core.config import settings
from core.keyboards import MENU_TEXTS
from database import db
from utils.cache import TTLCache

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
_CHAN_CFG_CACHE: tuple[int, list[dict]] | None = None
_CHAN_MEMBER_CACHE: dict[tuple[int, int], tuple[float, asyncio.Future[list[bool]]]] = {}
_PENDING: TTLCache[tuple[int, int, int], tuple[int | None, Callable[[], Awaitable[Any]]]] = TTLCache(600, 1000)
_USED_PROMPTS = TTLCache(600, 2000)
_LATEST = TTLCache(660, 5000)
_ALLOWED_MEMBER_STATUSES = frozenset({"creator", "administrator", "member"})


def clear_maintenance_cache() -> None:
    _MAINT_CACHE[0] = 0.0


def clear_channel_cache(user_id: int | None = None) -> None:
    """Detach pending checks without cancelling other callers' requests."""
    global _CHAN_CFG_CACHE
    _CHAN_CFG_CACHE = None
    if user_id is None:
        _CHAN_MEMBER_CACHE.clear()
    else:
        for key in tuple(_CHAN_MEMBER_CACHE):
            if key[0] == user_id:
                _CHAN_MEMBER_CACHE.pop(key)


def _pending_key(bot, uid, message):
    return getattr(bot, 'id', 0), uid, getattr(message.chat, 'id', uid)


def begin_action(bot, uid, message):
    key = _pending_key(bot, uid, message)
    token = object()
    _LATEST.set(key, token)
    previous = _PENDING.pop(key)
    if previous:
        _USED_PROMPTS.set((*key, previous[0]), True)
    return token


async def defer_action(bot, uid, message, prompt, resume, token=None):
    key = _pending_key(bot, uid, message)
    if token is None:
        token = begin_action(bot, uid, message)
    if _LATEST.get(key) is not token:
        return
    sent = await message.answer(prompt[0], reply_markup=prompt[1], parse_mode='HTML')
    mid = getattr(sent, 'message_id', None)
    if _LATEST.get(key) is not token:
        _USED_PROMPTS.set((*key, mid), True)
        return

    async def resume_current():
        # Another action may arrive while Telegram acknowledges the verification.
        if _LATEST.get(key) is token:
            return await resume()

    _PENDING.set(key, (mid, resume_current))


def take_action(bot, uid, message):
    """Match the latest prompt and consume exactly once, without yielding between get/pop."""
    key = _pending_key(bot, uid, message)
    prompt_key = (*key, message.message_id)
    entry = _PENDING.get(key)
    if entry and entry[0] not in (None, message.message_id):
        return False
    if not entry and _USED_PROMPTS.get(prompt_key):
        return False
    _USED_PROMPTS.set(prompt_key, True)
    if entry:
        _PENDING.pop(key)
        return entry[1]
    return None


async def check_user_joined_official_channel(bot: Any, user_id: int, channel_cfg: dict, *, bypass_cache: bool = False, strict: bool = True) -> bool:
    """Verify via Telegram Bot API whether `user_id` is a member of `channel_cfg['channel']`.

    Mandatory targets require a successful response. Legacy optional checks may fail open.
    """
    target = str(channel_cfg.get("channel") or "").strip()
    if not target or bot is None or not hasattr(bot, "get_chat_member"):
        return not strict

    chat_ref: int | str = int(target) if target.lstrip("-").isdigit() else target
    try:
        async with asyncio.timeout(6):
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=int(user_id))
        status = str(getattr(member, "status", "") or "").lower()
        # Handle enum values like ChatMemberStatus.MEMBER
        if "." in status:
            status = status.rsplit(".", 1)[-1]
        return status in _ALLOWED_MEMBER_STATUSES or (status == 'restricted' and getattr(member, 'is_member', None) is True)
    except Exception as exc:
        log.warning("Membership check unavailable for %s: %s", target, type(exc).__name__)
        return not strict


async def _check_targets(bot, uid: int, version: int, targets: list[dict], *, live: bool) -> list[bool]:
    """Coalesce simultaneous checks for one user and channel generation only."""
    key = (uid, version)
    cached = _CHAN_MEMBER_CACHE.get(key)
    if not live and cached and time.monotonic() < cached[0] and not cached[1].done():
        return await asyncio.shield(cached[1])

    checks = asyncio.gather(*(check_user_joined_official_channel(
        bot, uid, {'channel': t['chat_id']}, strict=True
    ) for t in targets))
    if live:
        _CHAN_MEMBER_CACHE.pop(key, None)
        return await checks

    def forget(done):
        current = _CHAN_MEMBER_CACHE.get(key)
        if current and current[1] is done:
            _CHAN_MEMBER_CACHE.pop(key)

    _CHAN_MEMBER_CACHE[key] = (time.monotonic() + 6.0, checks)
    checks.add_done_callback(forget)
    return await asyncio.shield(checks)


async def membership_prompt(bot, uid: int, *, live: bool = False):
    global _CHAN_CFG_CACHE
    from utils.bot_ui import step_card

    verify = InlineKeyboardButton(text='✅ عضو شدم / بررسی مجدد', callback_data='core:chkjoin')
    try:
        if await admin_auth.is_admin(uid):
            return None
        for _ in range(2):
            snapshot = _CHAN_CFG_CACHE
            if live or snapshot is None or snapshot[0] != await db.channels_version():
                snapshot = await db.membership_snapshot()
                _CHAN_CFG_CACHE = snapshot
            version, targets = snapshot
            joined = await _check_targets(bot, uid, version, targets, live=live) if targets else []
            # Admin edits may have landed during the Telegram round trip.
            if version == await db.channels_version():
                break
            live = True
        else:
            raise RuntimeError('membership configuration changed repeatedly')
    except Exception as exc:
        log.warning('Membership configuration unavailable: %s', type(exc).__name__)
        return step_card('📢', 'بررسی عضویت', [
            'فعلاً بررسی عضویت ممکن نیست. کمی بعد «بررسی مجدد» را بزنید.',
        ]), InlineKeyboardMarkup(inline_keyboard=[[verify]])
    rows = [[InlineKeyboardButton(text='📢 ' + t['title'][:55], url=t['invite_url'])]
            for t, ok in zip(targets, joined) if not ok]
    if not rows:
        return None
    rows.append([verify])
    return step_card('📢', 'عضویت اجباری', [
        'برای ادامه، هر کانال یا گروه زیر را باز کنید و «عضویت» را بزنید.',
        'سپس برگردید و «عضو شدم / بررسی مجدد» را بزنید تا درخواستتان ادامه پیدا کند.',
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
        cb_data = event.data if isinstance(event, CallbackQuery) else None
        msg = event.message if isinstance(event, CallbackQuery) else event
        private = getattr(getattr(msg, 'chat', None), 'type', None) == 'private'
        protected = private and cb_data != 'core:chkjoin'
        bot = data.get('bot') or getattr(event, 'bot', None)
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
                if isinstance(event, CallbackQuery):
                    # Every throttled callback must be acknowledged so Telegram
                    # stops its spinner; keep the acknowledgement silent.
                    try:
                        await event.answer()
                    except Exception:
                        pass
                elif now - self._last_warn.get(uid, 0.0) >= 4.0:
                    self._last_warn[uid] = now
                    try:
                        if isinstance(event, Message):
                            await event.answer(THROTTLE_TEXT)
                    except Exception:
                        pass
                return None
            dq.append(now)

        # Protect private deep links and callbacks as well as ordinary messages.
        if protected:
            token = begin_action(bot, uid, msg)
            text = (getattr(msg, 'text', None) or getattr(msg, 'caption', None) or '') if event is msg else ''
            if re.match(r'/start(?:@\w+)?(?:\s|$)', text):
                data['action_token'] = token
                if len(text.split(maxsplit=1)) == 1:
                    return await handler(event, data)
                from core.handlers import send_welcome
                await send_welcome(msg)
                data['welcome_sent'] = True
            prompt = await membership_prompt(bot, uid)
            data['membership_checked'] = True
            if prompt:
                if isinstance(event, CallbackQuery):
                    await event.answer()

                async def resume():
                    # Continue through aiogram's original router and filters with the original FSM context.
                    state = data.get('state')
                    if state and 'raw_state' in data and await state.get_state() != data['raw_state']:
                        await msg.answer('مرحله تغییر کرده است. درخواستتان را دوباره بفرستید.')
                        return
                    original = event
                    if isinstance(event, CallbackQuery):
                        # Telegram has already acknowledged this query. Preserve handler feedback.
                        async def answered(text=None, **kwargs):
                            if text:
                                await msg.answer(text, parse_mode=None)
                        original = event.model_copy(update={'answer': answered})
                    return await handler(original, data)

                await defer_action(bot, uid, msg, prompt, resume, token)
                return None
            data['action_token'] = token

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
                data['user_tracked'] = True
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

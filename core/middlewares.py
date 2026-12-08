"""User tracking, access/anti-flood throttling, and global error handling middlewares."""
from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import Message, TelegramObject, Update

from core.config import settings
from core.keyboards import MENU_TEXTS
from database import db

log = logging.getLogger("chanteh.middleware")

ERROR_TEXT = "⚠️ مشکلی پیش آمد. لطفاً دوباره تلاش کنید."
THROTTLE_TEXT = "⏳ کمی صبر کنید و دوباره پیام بفرستید."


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
    """Enforces `is_banned` access control and album-safe anti-flood throttling."""

    def __init__(self, cooldown: float = 0.75, max_tracked: int = 5000) -> None:
        self.cooldown = cooldown
        self.max_tracked = max_tracked
        self._last_text: dict[int, float] = {}
        self._last_warn: dict[int, float] = {}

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
        # Never block configured admin
        if settings.admin_id and uid == settings.admin_id:
            return await handler(event, data)
        # Enforce DB ban flag if set
        try:
            if await db.is_user_banned(uid):
                return None
        except Exception:
            pass
        # Never throttle media/documents/albums or reply-keyboard navigation buttons
        if _is_media_message(event) or not isinstance(event, Message) or not event.text or event.text in MENU_TEXTS:
            return await handler(event, data)
        now = time.monotonic()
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
    """Catches handler exceptions (and UI_PREVIEW_MODE intercepts), logs errors cleanly, and informs the user."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        from utils.bot_ui import ui_preview_notice_html
        from utils.queue_manager import PreviewModeIdle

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

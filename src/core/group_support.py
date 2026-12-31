"""Quiet group routing and ownership, with chat/topic/user-isolated FSM contexts."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import re

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup, ReplyParameters

from core.keyboards import BTN_BACK, BTN_PREV, inline_nav_row
from utils.cache import TTLCache, UserTokenStore


@dataclass(frozen=True)
class GroupActor:
    chat_id: int
    user_id: int
    message_id: int
    thread_id: int | None


ACTOR: ContextVar[GroupActor | None] = ContextVar("group_actor", default=None)
OWNERS: TTLCache[tuple[int, int], int] = TTLCache(ttl_seconds=7 * 86400, max_size=10000)
GROUP_TEXT_ACTIONS: UserTokenStore[str] = UserTokenStore(ttl_seconds=30 * 60, max_size=2000, token_nbytes=6)

_QUICK_INVOCATION_RE = re.compile(r"(?i)^ch(?:\s+(.*))?$")
_ROOT_SECTION_CALLBACKS = frozenset({
    "gc:open:movies",
    "gc:open:crypto",
    "gc:tools",
    "gc:open:support",
})


def quick_query(text: str | None) -> str | None:
    """Return the optional plain ``ch`` query, or ``None`` for other text."""
    if not isinstance(text, str):
        return None
    match = _QUICK_INVOCATION_RE.fullmatch(text)
    return (match.group(1) or "").strip() if match else None


def is_group(message) -> bool:
    return getattr(getattr(message, "chat", None), "type", None) in ("group", "supergroup")


def owner_of(message) -> int | None:
    if not message:
        return None
    owner = OWNERS.get((message.chat.id, message.message_id))
    if owner:
        return owner
    reply = getattr(message, "reply_to_message", None)
    user = getattr(reply, "from_user", None)
    if user and not user.is_bot:
        return user.id
    # Ownership survives restart through the bot's explicit reply to the initiating user.
    return None


class GroupInteractionMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        callback = hasattr(event, "data") and hasattr(event, "message")
        message = event.message if callback else event
        if not is_group(message):
            return await handler(event, data)
        user = event.from_user
        if not user or user.is_bot or (not callback and message.sender_chat):
            return None
        if callback:
            if owner_of(message) != user.id:
                await event.answer("این دکمه برای درخواست شخص دیگری است؛ /menu را بفرستید.", show_alert=True)
                return None
            # Existing handlers use call.message.from_user for per-user lists and file delivery.
            event = event.model_copy(update={"message": message.model_copy(update={"from_user": user}).as_(data["bot"])}).as_(data["bot"])
        else:
            raw = message.text or message.caption or ""
            command = raw.split(maxsplit=1)[0] if raw.startswith("/") else ""
            if command:
                if "@" in command:
                    bot_name = (await data["bot"].me()).username or ""
                    if command.split("@", 1)[1].lower() != bot_name.lower():
                        return None
            else:
                if quick_query(getattr(message, "text", None)) is None:
                    reply = message.reply_to_message
                    if not reply or not reply.from_user or reply.from_user.id != data["bot"].id:
                        return None
                    if owner_of(reply) != user.id:
                        return None
                    state = data.get("state")
                    if state is None or await state.get_state() is None:
                        return None
        token = ACTOR.set(GroupActor(message.chat.id, user.id, message.message_id, message.message_thread_id))
        try:
            return await handler(event, data)
        finally:
            ACTOR.reset(token)


class GroupOutgoingMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        actor = ACTOR.get()
        if actor and getattr(method, "chat_id", None) == actor.chat_id:
            markup = getattr(method, "reply_markup", None)
            if isinstance(markup, ReplyKeyboardMarkup):
                # Translate legacy reply-keyboard menus into per-user inline callbacks.
                # This keeps every existing module usable in a group without exposing
                # a keyboard that would look like a group-wide command bar.
                method.reply_markup = group_reply_markup(markup, actor.user_id)
            elif isinstance(markup, InlineKeyboardMarkup):
                method.reply_markup = group_navigation_markup(markup)
            if hasattr(method, "reply_parameters") and method.reply_parameters is None:
                method.reply_parameters = ReplyParameters(message_id=actor.message_id, allow_sending_without_reply=True)
            if hasattr(method, "message_thread_id") and actor.thread_id is not None:
                method.message_thread_id = actor.thread_id
        result = await make_request(bot, method)
        if actor:
            for message in result if isinstance(result, list) else [result]:
                if isinstance(message, Message) and message.chat.id == actor.chat_id:
                    OWNERS.set((actor.chat_id, message.message_id), actor.user_id)
                elif getattr(message, "message_id", None) and getattr(method, "chat_id", None) == actor.chat_id:
                    OWNERS.set((actor.chat_id, message.message_id), actor.user_id)
        return result


def payload_message(message: Message, text: str = "", *, use_reply: bool = False) -> Message:
    """Keep the command sender/chat while reusing the replied file or text."""
    fields = {"text": text, "caption": None, "entities": None, "caption_entities": None}
    if use_reply and message.reply_to_message:
        reply = message.reply_to_message
        for key in ("document", "photo", "video", "audio", "voice", "animation", "video_note", "sticker", "forward_origin"):
            fields[key] = getattr(reply, key, None)
        fields["text"] = text or reply.text
        fields["caption"] = reply.caption
    return message.model_copy(update=fields).as_(message.bot)


def section_buttons() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 فیلم و سریال", callback_data="gc:open:movies"),
         InlineKeyboardButton(text="💎 ارز دیجیتال", callback_data="gc:open:crypto")],
        [InlineKeyboardButton(text="🧰 ابزارها", callback_data="gc:tools"),
         InlineKeyboardButton(text="💬 پشتیبانی", callback_data="gc:open:support")],
    ])


def _is_root_section_markup(markup: InlineKeyboardMarkup) -> bool:
    callbacks = {
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    }
    return callbacks == _ROOT_SECTION_CALLBACKS


def group_navigation_markup(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Append one consistent inline navigation row to every group sub-page.

    The four-section root is intentionally left clean: it is already the home page.
    Every tool/card below it gets callbacks handled by the core router, so module
    keyboards do not need to know whether they are being rendered in a group.
    """
    if _is_root_section_markup(markup):
        return markup
    callbacks = {
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    }
    if {"gc:back", "gc:home"}.issubset(callbacks):
        return markup
    rows = [list(row) for row in markup.inline_keyboard]
    rows.append([
        *inline_nav_row(),
    ])
    return markup.model_copy(update={"inline_keyboard": rows})


def group_reply_markup(markup: ReplyKeyboardMarkup, user_id: int) -> InlineKeyboardMarkup:
    """Convert a module's legacy reply keyboard to user-owned inline actions."""
    rows: list[list[InlineKeyboardButton]] = []
    for row in markup.keyboard:
        converted: list[InlineKeyboardButton] = []
        for button in row:
            text = button.text
            if text == BTN_PREV:
                converted.append(inline_nav_row()[0])
            elif text == BTN_BACK:
                converted.append(inline_nav_row()[1])
            else:
                token = GROUP_TEXT_ACTIONS.register(user_id, text)
                converted.append(InlineKeyboardButton(text=text, callback_data=f"gc:text:{token}"))
        if converted:
            rows.append(converted)
    return group_navigation_markup(InlineKeyboardMarkup(inline_keyboard=rows))

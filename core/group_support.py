"""Quiet group routing and ownership, with chat/topic/user-isolated FSM contexts."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup, ReplyParameters

from utils.cache import TTLCache


@dataclass(frozen=True)
class GroupActor:
    chat_id: int
    user_id: int
    message_id: int
    thread_id: int | None


ACTOR: ContextVar[GroupActor | None] = ContextVar("group_actor", default=None)
OWNERS: TTLCache[tuple[int, int], int] = TTLCache(ttl_seconds=7 * 86400, max_size=10000)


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
                # Contextual choices remain inline; group-wide reply keyboards would confuse other users.
                method.reply_markup = None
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
         InlineKeyboardButton(text="🔔 رصدگر", callback_data="gc:open:tracker")],
    ])

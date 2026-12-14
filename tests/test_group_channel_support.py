"""Real dispatcher routing with captured Bot API requests and isolated SQLite/FSM."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetMe, SendMessage, AnswerCallbackQuery
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup, Update, User
import pytest

import main
from core import group_support, handlers
from core.middlewares import clear_channel_cache, clear_maintenance_cache
from database import db
from modules.converter.handler import ConvertSG

NOW = datetime.now(timezone.utc)
BOT_USER = User(id=123456, is_bot=True, first_name="Chanteh", username="ChantehTools_bot")


class CapturedSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.seq = 100
        self.middleware(group_support.GroupOutgoingMiddleware())

    async def close(self): pass
    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetMe):
            return BOT_USER
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, SendMessage):
            self.seq += 1
            return Message(message_id=self.seq, date=NOW, chat=Chat(id=method.chat_id, type="supergroup" if method.chat_id < 0 else "private"),
                           from_user=BOT_USER, text=method.text,
                           reply_markup=None if isinstance(method.reply_markup, ReplyKeyboardMarkup) else method.reply_markup).as_(bot)
        return True


@pytest.fixture
async def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "isolated.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    group_support.OWNERS.clear()
    clear_channel_cache(); clear_maintenance_cache()
    yield


def message(bot, uid=11, chat=-100555, text="/menu", mid=1, reply=None, **extra):
    return Message(message_id=mid, date=NOW, from_user=User(id=uid, is_bot=False, first_name="User"),
                   chat=Chat(id=chat, type="supergroup" if chat < 0 else "private"), text=text, reply_to_message=reply, **extra).as_(bot)


@pytest.mark.asyncio
async def test_group_command_keeps_private_fsm_and_other_user_isolated(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    private = dispatcher.fsm.get_context(bot=bot, chat_id=11, user_id=11)
    await private.set_state("private:pending")
    await private.update_data(marker="untouched")
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(bot, text="/convert png")))
    group = dispatcher.fsm.get_context(bot=bot, chat_id=-100555, user_id=11)
    assert await group.get_state() == ConvertSG.file.state
    assert await private.get_state() == "private:pending" and (await private.get_data())["marker"] == "untouched"
    other = dispatcher.fsm.get_context(bot=bot, chat_id=-100555, user_id=22)
    assert await other.get_state() is None
    sends = [call for call in session.calls if isinstance(call, SendMessage)]
    assert sends and all(call.reply_parameters.message_id == 1 for call in sends)
    assert any(isinstance(call.reply_markup, InlineKeyboardMarkup) for call in sends)
    nav = [b for call in sends for row in (call.reply_markup.inline_keyboard if call.reply_markup else []) for b in row]
    assert {b.callback_data for b in nav if b.callback_data} >= {"gc:back", "gc:home"}
    await dispatcher.storage.close(); await bot.session.close()


@pytest.mark.asyncio
async def test_group_ignores_chatter_and_commands_for_other_bot(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    for idx, text in enumerate(("گپ دوستانه", "/menu@AnotherBot")):
        await dispatcher.feed_update(bot, Update(update_id=idx, message=message(bot, text=text)))
    assert not any(isinstance(call, SendMessage) for call in session.calls)


@pytest.mark.asyncio
async def test_ch_and_slash_ch_open_four_section_quick_menu(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(bot, text="Ch")))
    await dispatcher.feed_update(bot, Update(update_id=2, message=message(bot, uid=12, text="/ch", mid=2)))
    sends = [call for call in session.calls if isinstance(call, SendMessage)]
    assert len(sends) == 2
    for sent in sends:
        assert sent.reply_markup and len(sent.reply_markup.inline_keyboard) == 2
        assert sum(len(row) for row in sent.reply_markup.inline_keyboard) == 4
        assert "منوی سریع" in sent.text
    assert sends[0].reply_markup.__class__.__name__ == "InlineKeyboardMarkup"
    assert sends[1].reply_markup.__class__.__name__ == "InlineKeyboardMarkup"
    assert sends[0].reply_parameters.message_id == 1
    assert sends[1].reply_parameters.message_id == 2


@pytest.mark.asyncio
async def test_ch_query_routes_to_existing_feature_command(isolated, monkeypatch):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    consume = AsyncMock()
    monkeypatch.setattr(handlers, "cmd_feature", consume)
    dispatcher = main.build_dispatcher()
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(bot, text="ch movie Interstellar")))
    consume.assert_awaited_once()
    command = consume.await_args.args[2]
    assert command.command == "movies" and command.args == "Interstellar"
    assert not any(isinstance(call, SendMessage) for call in session.calls)


@pytest.mark.asyncio
async def test_ch_multiword_tool_alias_keeps_query_args(isolated, monkeypatch):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    consume = AsyncMock()
    monkeypatch.setattr(handlers, "cmd_feature", consume)
    dispatcher = main.build_dispatcher()
    await dispatcher.feed_update(
        bot,
        Update(update_id=1, message=message(bot, text="ch دریافت فایل از لینک https://example.test/a")),
    )
    consume.assert_awaited_once()
    command = consume.await_args.args[2]
    assert command.command == "file" and command.args == "https://example.test/a"


@pytest.mark.asyncio
async def test_private_ch_and_ch_crypto_query_use_main_menu_and_feature(isolated, monkeypatch):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    consume = AsyncMock()
    monkeypatch.setattr(handlers, "cmd_feature", consume)
    dispatcher = main.build_dispatcher()
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(bot, chat=11, text="ch")))
    menu_send = next(call for call in session.calls if isinstance(call, SendMessage))
    assert menu_send.reply_markup and menu_send.reply_markup.__class__.__name__ == "InlineKeyboardMarkup"
    assert sum(len(row) for row in menu_send.reply_markup.inline_keyboard) == 4

    await dispatcher.feed_update(bot, Update(update_id=2, message=message(bot, uid=12, chat=12, text="ch crypto BTC", mid=2)))
    consume.assert_awaited_once()
    command = consume.await_args.args[2]
    assert command.command == "crypto" and command.args == "BTC"


@pytest.mark.asyncio
async def test_non_ch_group_text_is_not_hijacked(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    for idx, text in enumerate(("chatter", "echo ch", "این یک پیام عادی است"), start=1):
        await dispatcher.feed_update(bot, Update(update_id=idx, message=message(bot, text=text, mid=idx)))
    assert not any(isinstance(call, SendMessage) for call in session.calls)


@pytest.mark.asyncio
async def test_unknown_ch_query_offers_inline_action_picker(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(bot, text="ch something unclear")))
    sent = next(call for call in session.calls if isinstance(call, SendMessage))
    assert "میانبر سریع" in sent.text
    callbacks = [button.callback_data for row in sent.reply_markup.inline_keyboard for button in row]
    assert all(callback and callback.startswith("ch:act:") for callback in callbacks if callback.startswith("ch:"))
    assert {"gc:back", "gc:home"}.issubset(set(callbacks))


@pytest.mark.asyncio
async def test_callback_ownership_blocks_other_group_member(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    group_support.OWNERS.set((-100555, 77), 11)
    sent = message(bot, uid=123456, text="format picker", mid=77).model_copy(update={"from_user": BOT_USER})
    click = CallbackQuery(id="bad", from_user=User(id=22, is_bot=False, first_name="Other"), chat_instance="g", message=sent, data="cv:target:pdf")
    await dispatcher.feed_update(bot, Update(update_id=1, callback_query=click))
    assert any(isinstance(call, AnswerCallbackQuery) and call.show_alert for call in session.calls)
    assert await dispatcher.fsm.get_context(bot=bot, chat_id=-100555, user_id=22).get_state() is None
    assert not any(isinstance(call, SendMessage) for call in session.calls)


@pytest.mark.asyncio
async def test_reply_command_uses_reply_file_and_command_sender(isolated, monkeypatch):
    from modules.converter import handler as converter
    bot = Bot("123456:" + "a" * 35, session=CapturedSession())
    reply = message(bot, uid=22, text=None, document={"file_id":"f","file_unique_id":"u","file_name":"a.png","file_size":10})
    cmd = message(bot, text="/convert webp", reply=reply)
    consume = AsyncMock()
    monkeypatch.setattr(converter, "handle_file", consume)
    dispatcher = main.build_dispatcher()
    await dispatcher.feed_update(bot, Update(update_id=1, message=cmd))
    payload = consume.await_args.args[0]
    assert payload.document.file_id == "f" and payload.from_user.id == 11 and payload.message_id == cmd.message_id


@pytest.mark.asyncio
async def test_group_reply_must_belong_to_sender_and_current_bot(isolated):
    bot = Bot("123456:" + "a" * 35, session=CapturedSession())
    handler = AsyncMock()
    state = SimpleNamespace(get_state=AsyncMock(return_value="state"))
    prompt = message(bot, mid=20).model_copy(update={"from_user": BOT_USER})
    group_support.OWNERS.set((-100555, 20), 11)
    reply = message(bot, uid=22, text="another user's upload", reply=prompt)
    await group_support.GroupInteractionMiddleware()(handler, reply, {"bot":bot,"state":state})
    handler.assert_not_awaited()
    reply = message(bot, uid=11, text="my upload", reply=prompt)
    await group_support.GroupInteractionMiddleware()(handler, reply, {"bot":bot,"state":state})
    handler.assert_awaited_once()


def test_group_add_link_and_styles():
    button = handlers.add_group_kb().inline_keyboard[0][0]
    assert button.url == "https://t.me/ChantehTools_bot?startgroup=true" and button.style is None
    assert all(button.style is None for row in handlers.tools_inline_kb().inline_keyboard for button in row)


@pytest.mark.asyncio
async def test_forum_topics_keep_separate_contexts(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    await dispatcher.feed_update(bot, Update(update_id=1, message=message(bot,text="/convert png",message_thread_id=80,is_topic_message=True)))
    active = dispatcher.fsm.get_context(bot=bot,chat_id=-100555,user_id=11,thread_id=80)
    untouched = dispatcher.fsm.get_context(bot=bot,chat_id=-100555,user_id=11,thread_id=90)
    assert await active.get_state() == ConvertSG.file.state and await untouched.get_state() is None
    assert all(call.message_thread_id == 80 for call in session.calls if isinstance(call,SendMessage))


@pytest.mark.asyncio
async def test_owned_callback_uses_human_requester_for_existing_module(isolated):
    bot = Bot("123456:" + "a"*35,session=CapturedSession())
    dispatcher = main.build_dispatcher()
    group_support.OWNERS.set((-100555,77),11)
    sent = message(bot,mid=77).model_copy(update={"from_user":BOT_USER})
    click=CallbackQuery(id="mine",from_user=User(id=11,is_bot=False,first_name="Me"),chat_instance="g",message=sent,data="gc:open:converter")
    await dispatcher.feed_update(bot,Update(update_id=1,callback_query=click))
    assert await dispatcher.fsm.get_context(bot=bot,chat_id=-100555,user_id=11).get_state() == ConvertSG.target.state
    assert group_support.OWNERS.get((-100555,bot.session.seq)) == 11

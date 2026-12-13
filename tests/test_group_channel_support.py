"""Real dispatcher routing with captured Bot API requests and isolated SQLite/FSM."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetMe, SendMessage, AnswerCallbackQuery
from aiogram.types import CallbackQuery, Chat, Message, Update, User
import pytest

import main
from core import group_support, handlers
from core.middlewares import clear_channel_cache, clear_maintenance_cache
from database import db
from modules.converter.handler import ConvertSG
from modules.tracker import channels, handler as tracker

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
                           from_user=BOT_USER, text=method.text, reply_markup=method.reply_markup).as_(bot)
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
    assert sends and all(call.reply_parameters.message_id == 1 and call.reply_markup is None for call in sends)
    await dispatcher.storage.close(); await bot.session.close()


@pytest.mark.asyncio
async def test_group_ignores_chatter_and_commands_for_other_bot(isolated):
    session = CapturedSession(); bot = Bot("123456:" + "a" * 35, session=session)
    dispatcher = main.build_dispatcher()
    for idx, text in enumerate(("گپ دوستانه", "/menu@AnotherBot")):
        await dispatcher.feed_update(bot, Update(update_id=idx, message=message(bot, text=text)))
    assert not any(isinstance(call, SendMessage) for call in session.calls)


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
async def test_link_private_channel_checks_both_admins_then_ingests_and_removes_access(isolated):
    bot = SimpleNamespace(id=123456, get_chat=AsyncMock(return_value=SimpleNamespace(id=-100999, type="channel", title="کانال من", username=None)),
                          get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator")))
    source, created = await channels.link_channel(bot, 11, -100999)
    assert created and source["source_type"] == "telegram_bot"
    assert not any(s["id"] == source["id"] for s in await db.tracker_list_due_sources())
    post = Message(message_id=5, date=NOW, chat=Chat(id=-100999, type="channel", title="کانال"), text="خبر تازه")
    assert await channels.ingest_post(post, bot) == 1
    assert await channels.ingest_post(post, bot) == 0
    items = await db.tracker_recent_items(11)
    assert items[0]["body"] == "خبر تازه" and "t.me/c/999/5" in items[0]["post_url"]
    assert await db.tracker_recent_items(22) == []
    bot.get_chat_member.return_value = SimpleNamespace(status="member")
    assert await channels.ingest_post(post.model_copy(update={"message_id":6}), bot) == 0
    assert await db.tracker_get_source(11, source["id"]) is None


@pytest.mark.asyncio
async def test_channel_link_rejects_non_admin_and_removed_bot(isolated):
    from modules.tracker.service import SourceError
    bot = SimpleNamespace(id=123456, get_chat=AsyncMock(return_value=SimpleNamespace(id=-100999,type="channel",title="C",username="chan")),
                          get_chat_member=AsyncMock(side_effect=[SimpleNamespace(status="member"),SimpleNamespace(status="administrator")]))
    with pytest.raises(SourceError):
        await channels.link_channel(bot, 11, "@chan")
    assert await db.tracker_list_sources(11) == []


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
async def test_channel_edit_updates_search_and_preserves_media_reference(isolated):
    bot = SimpleNamespace(id=123456,get_chat=AsyncMock(return_value=SimpleNamespace(id=-100999,type="channel",title="Mine",username="mine")),
                          get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator")))
    source,_ = await channels.link_channel(bot,11,"@mine")
    post = Message(message_id=5,date=NOW,chat=Chat(id=-100999,type="channel",username="mine"),caption="خبر اول",
                   photo=[{"file_id":"f","file_unique_id":"u","width":20,"height":20}])
    await channels.ingest_post(post,bot)
    row, = await db.tracker_recent_items(11)
    assert row["media"] == [{"type":"telegram_post","telegram_chat_id":-100999,"telegram_message_id":5}]
    assert row["norm_body"] == "خبر اول"
    await channels.ingest_post(post.model_copy(update={"caption":"خبر ویرایش شده","edit_date":NOW}),bot)
    updated, = await db.tracker_recent_items(11)
    assert updated["id"] == row["id"] and updated["body"] == "خبر ویرایش شده"
    assert (await db.tracker_search_fts(11,'"ویرایش"'))[0]["id"] == row["id"]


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

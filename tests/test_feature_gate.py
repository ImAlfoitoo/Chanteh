"""Private feature gate with real aiogram routing, in-memory FSM and offline I/O."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher, F
from aiogram.filters import CommandStart, StateFilter
from aiogram.types import CallbackQuery, Chat, Document, Message, Update, User

from core import handlers, middlewares as mw
from database import db


USER = User(id=812, is_bot=False, first_name='Visitor')
TARGET = dict(chat_id=-123, title='News', invite_url='https://t.me/news_demo')


def message(mid=1, **fields):
    return Message(message_id=mid, date=1, chat=Chat(id=USER.id, type='private'), from_user=USER, **fields)


def callback(data='core:chkjoin', mid=77):
    return CallbackQuery(id=str(mid), from_user=USER, message=message(mid), chat_instance='c', data=data)


@pytest.fixture
def env(monkeypatch):
    mw.clear_channel_cache()
    mw._PENDING.clear()
    mw._USED_PROMPTS.clear()
    mw._LATEST.clear()
    bot = SimpleNamespace(id=321, get_chat_member=AsyncMock(return_value=SimpleNamespace(status='left')))
    monkeypatch.setattr(mw.admin_auth, 'is_owner', lambda uid: False)
    monkeypatch.setattr(mw.admin_auth, 'is_admin', AsyncMock(return_value=False))
    for name in ('is_user_banned', 'is_maintenance_mode', 'upsert_user', 'register_referral'):
        monkeypatch.setattr(db, name, AsyncMock(return_value=False))
    monkeypatch.setattr(db, 'get_official_channel', AsyncMock(return_value={}))
    monkeypatch.setattr(db, 'membership_snapshot', AsyncMock(return_value=(1, [TARGET])), raising=False)
    monkeypatch.setattr(db, 'channels_version', AsyncMock(return_value=1), raising=False)
    monkeypatch.setattr(Message, 'answer', AsyncMock(return_value=message(77)))
    monkeypatch.setattr(Message, 'edit_text', AsyncMock())
    monkeypatch.setattr(CallbackQuery, 'answer', AsyncMock())
    dp = Dispatcher()
    gate = mw.AccessAndThrottleMiddleware()
    dp.message.outer_middleware(gate)
    dp.callback_query.outer_middleware(gate)
    dp.message.register(handlers.cmd_start, CommandStart())
    dp.callback_query.register(handlers.cb_verify_channel_join, F.data == 'core:chkjoin')

    async def feed(event):
        kind = 'message' if isinstance(event, Message) else 'callback_query'
        await dp.feed_update(bot, Update(update_id=1, **{kind: event}))

    state = dp.fsm.get_context(bot=bot, chat_id=USER.id, user_id=USER.id)
    yield SimpleNamespace(dp=dp, bot=bot, feed=feed, state=state)
    mw.clear_channel_cache()
    mw._PENDING.clear()
    mw._USED_PROMPTS.clear()
    mw._LATEST.clear()


async def test_free_start_then_protected_referral(env):
    await env.feed(message(text='/start'))
    db.membership_snapshot.assert_not_awaited()
    assert 'خوش آمدید' in Message.answer.await_args_list[0].args[0]
    await env.feed(message(text='/start ref_100'))
    assert 'خوش آمدید' in Message.answer.await_args_list[2].args[0]
    db.register_referral.assert_not_awaited()
    env.bot.get_chat_member.return_value.status = 'member'
    await env.feed(callback())
    await env.feed(callback())
    db.register_referral.assert_awaited_once_with(100, USER.id)


@pytest.mark.parametrize('payload', ['lm_abc', 'qr_xyz', 'ref_100'])
async def test_direct_start_blocks_before_reset(env, payload):
    await env.state.set_state('active')
    await handlers.cmd_start(message(text='/start@ExampleBot ' + payload).as_(env.bot), env.state)
    assert await env.state.get_state() == 'active'
    db.register_referral.assert_not_awaited()
    assert Message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].url == TARGET['invite_url']


@pytest.mark.parametrize('kind', ['text', 'file', 'callback'])
async def test_replay_original_event_with_fsm_once(env, kind):
    await env.state.set_state('Tool:waiting')
    await env.state.update_data(option='keep')
    received = []

    async def handle(event, state):
        if isinstance(event, CallbackQuery):
            await event.answer()
            received.append((event.message.message_id, event.data))
        else:
            received.append((event.message_id, event.document.file_id if event.document else event.text))
        assert await state.get_data() == {'option': 'keep'}
        await state.set_state('Tool:done')

    env.dp.message.register(handle, StateFilter('Tool:waiting'))
    env.dp.callback_query.register(handle, StateFilter('Tool:waiting'))
    events = {
        'text': message(text='exact text'),
        'file': message(document=Document(file_id='abc', file_unique_id='unique')),
        'callback': callback('tool:go:42', mid=1),
    }
    await env.feed(events[kind])
    await env.feed(callback())
    assert not received
    env.bot.get_chat_member.return_value.status = 'administrator'
    await env.feed(callback(mid=99))
    assert not received
    await env.feed(callback())
    await env.feed(callback())
    assert received == [(1, {'text': 'exact text', 'file': 'abc', 'callback': 'tool:go:42'}[kind])]
    assert await env.state.get_state() == 'Tool:done'


async def test_unchanged_prompt_and_stale_fsm(env):
    await env.state.set_state('Tool:waiting')
    async def handler(event):
        pytest.fail('stale action replayed')
    env.dp.message.register(handler)
    await env.feed(message(text='abc'))
    Message.edit_text.side_effect = RuntimeError('Bad Request: message is not modified')
    await env.feed(callback())
    assert Message.answer.await_count == 1
    await env.state.set_state('Other:waiting')
    env.bot.get_chat_member.return_value.status = 'member'
    await env.feed(callback())
    assert await env.state.get_state() == 'Other:waiting'


async def test_version_refresh_and_live_membership(env):
    env.bot.get_chat_member.return_value.status = 'creator'
    assert await mw.membership_prompt(env.bot, USER.id) is None
    env.bot.get_chat_member.side_effect = TimeoutError()
    assert await mw.membership_prompt(env.bot, USER.id)
    db.membership_snapshot.assert_awaited_once()
    db.channels_version.return_value = 2
    db.membership_snapshot.return_value = (2, [])
    assert await mw.membership_prompt(env.bot, USER.id) is None
    db.channels_version.return_value = 3
    db.membership_snapshot.return_value = (3, [dict(TARGET, chat_id='@official')])
    assert await mw.membership_prompt(env.bot, USER.id)
    env.bot.get_chat_member.assert_awaited_with(chat_id='@official', user_id=USER.id)
    db.channels_version.side_effect = RuntimeError()
    assert await mw.membership_prompt(env.bot, USER.id)


@pytest.mark.parametrize('invalidate', ['verify', 'user', 'all', 'version'])
async def test_overlapping_checks_only_share_current_generation(env, invalidate):
    started, release = asyncio.Event(), asyncio.Event()

    async def check(**kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
            return SimpleNamespace(status='member')
        return SimpleNamespace(status='left')

    env.bot.get_chat_member.side_effect = check
    first = asyncio.create_task(mw.membership_prompt(env.bot, USER.id))
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(mw.membership_prompt(env.bot, USER.id))
    await asyncio.sleep(0)
    try:
        if invalidate == 'version':
            db.channels_version.return_value = 2
            db.membership_snapshot.return_value = (2, [TARGET])
        elif invalidate != 'verify':
            mw.clear_channel_cache(USER.id if invalidate == 'user' else None)
        fresh = mw.membership_prompt(env.bot, USER.id, live=invalidate == 'verify')
        assert await asyncio.wait_for(fresh, timeout=1)
        assert env.bot.get_chat_member.await_count == 2
    finally:
        release.set()
        results = await asyncio.gather(first, second)
    # When the configuration changes mid-flight, both callers must check the new list.
    assert all(bool(result) == (invalidate == 'version') for result in results)
    assert not mw._CHAN_MEMBER_CACHE


async def test_out_of_order_prompt_completion_keeps_only_newest_request(env):
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0
    old_resume, new_resume = AsyncMock(), AsyncMock()

    async def answer(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        return message(100 + calls)

    Message.answer.side_effect = answer
    old = asyncio.create_task(mw.defer_action(
        env.bot, USER.id, message(1), ('old', None), old_resume,
    ))
    await asyncio.wait_for(started.wait(), timeout=1)
    await mw.defer_action(env.bot, USER.id, message(2), ('new', None), new_resume)
    release.set()
    await old

    key = (env.bot.id, USER.id, USER.id)
    assert mw._PENDING.get(key)[0] == 102
    assert mw.take_action(env.bot, USER.id, message(101)) is False
    resume = mw.take_action(env.bot, USER.id, message(102))
    assert resume is not False
    await resume()
    old_resume.assert_not_awaited()
    new_resume.assert_awaited_once()


async def test_throttled_callback_is_acknowledged_silently(env):
    gate = mw.AccessAndThrottleMiddleware(burst_limit=1, burst_window=60)
    handler = AsyncMock()
    data = {'event_from_user': USER, 'bot': env.bot}

    await gate(handler, callback(mid=1), data)
    await gate(handler, callback(mid=2), data)
    await gate(handler, callback(mid=3), data)

    assert handler.await_count == 1
    assert CallbackQuery.answer.await_count == 2
    assert all(not call.args and not call.kwargs for call in CallbackQuery.answer.await_args_list)


async def test_private_quick_menu_uses_callback_user_not_bot_sender(env):
    bot_sender = User(id=env.bot.id, is_bot=True, first_name='Chanteh')
    event = callback('gc:home', mid=909).model_copy(update={
        'message': message(909).model_copy(update={'from_user': bot_sender}),
    })
    handler = AsyncMock()

    await mw.AccessAndThrottleMiddleware()(handler, event, {
        'event_from_user': USER,
        'bot': env.bot,
    })

    handler.assert_not_awaited()
    assert env.bot.get_chat_member.await_args.kwargs['user_id'] == USER.id

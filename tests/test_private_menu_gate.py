"""Exercise production router ordering using a returning user and a rotating sponsor."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import CallbackQuery, Message, Update

from core import keyboards, middlewares as mw
from database import db
from main import build_dispatcher
from tests.test_feature_gate import USER, callback, message


async def test_returning_user_all_private_buttons_and_actual_tools_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_path', tmp_path / 'private.db')
    monkeypatch.setattr(db, '_force_local', True)
    monkeypatch.setattr(mw.admin_auth, 'is_owner', lambda uid: False)
    monkeypatch.setattr(mw.admin_auth, 'is_admin', AsyncMock(return_value=False))
    monkeypatch.setattr(mw, '_MAINT_CACHE', [0.0, False])
    await db.init_db()
    await db.upsert_user(USER.id, 'old', 'Old')
    await db.save_mandatory_chat(-101, 'First', 'https://t.me/first')
    bot = SimpleNamespace(id=219, get_chat_member=AsyncMock(return_value=SimpleNamespace(status='left')))
    monkeypatch.setattr(Message, 'answer', AsyncMock(return_value=message(903)))
    monkeypatch.setattr(Message, 'edit_text', AsyncMock())
    monkeypatch.setattr(CallbackQuery, 'answer', AsyncMock())
    dp = build_dispatcher()
    # This test covers all labels in a burst, independently of the anti-flood clock.
    for middleware in dp.message.outer_middleware:
        if isinstance(middleware, mw.AccessAndThrottleMiddleware):
            middleware.burst_limit = 100
    async def feed(event):
        kind = 'message' if isinstance(event, Message) else 'callback_query'
        await dp.feed_update(bot, Update(update_id=event.message_id if kind == 'message' else 999, **{kind: event}))

    await feed(message(text='/start'))
    bot.get_chat_member.assert_not_awaited()
    assert any(c.kwargs.get('reply_markup') == keyboards.main_menu() for c in Message.answer.await_args_list)
    for mid, label in enumerate(sorted(keyboards.MENU_TEXTS) + ['/tools', keyboards.BTN_TOOLS], 2):
        Message.answer.reset_mock()
        await feed(message(mid, text=label))
        assert Message.answer.await_count == 1, label
        rows = Message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        assert rows[0][0].url == 'https://t.me/first' and rows[-1][0].callback_data == 'core:chkjoin'
    row, = await db.mandatory_chats()
    await db.replace_mandatory_chat(row['id'], -202, 'Next', 'https://t.me/next', expected_chat_id=-101)
    await feed(callback(mid=903))
    assert Message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].url == 'https://t.me/next'
    bot.get_chat_member.return_value.status = 'member'
    await feed(callback(mid=903))
    await feed(callback(mid=903))
    bot.get_chat_member.assert_awaited_with(chat_id=-202, user_id=USER.id)
    assert sum(c.kwargs.get('reply_markup') == keyboards.tools_menu() for c in Message.answer.await_args_list) == 1
    mw.clear_channel_cache()

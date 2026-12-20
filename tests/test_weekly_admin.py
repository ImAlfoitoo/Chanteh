from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from core import admin_panel as panel
from tests.test_admin_panel import FakeCall, FakeMsg, FakeState


@pytest.fixture
def join(monkeypatch):
    monkeypatch.setattr(panel.admin_auth, 'is_owner', lambda uid: uid == 101)
    monkeypatch.setattr(panel, 'clear_channel_cache', Mock())
    db = NS(mandatory_chats=AsyncMock(return_value=[]), save_mandatory_chat=AsyncMock(),
            update_mandatory_chat=AsyncMock(), replace_mandatory_chat=AsyncMock(return_value=True))
    monkeypatch.setattr(panel, 'db', db)
    chat = NS(id=-123, type='channel', title='News', username='news_demo')
    bot = NS(id=42, get_chat=AsyncMock(return_value=chat), edit_message_text=AsyncMock(),
             get_chat_member=AsyncMock(return_value=NS(status='administrator')))
    return NS(db=db, bot=bot, chat=chat, state=FakeState(),
              row=dict(id=7, chat_id=-77, title='A & B', is_active=False))


@pytest.mark.parametrize('text', ['@news_demo', 'https://t.me/news_demo/', 't.me/news_demo', '-123'])
async def test_public_add(join, text):
    await panel.msg_join(FakeMsg(101, text, bot=join.bot), join.state)
    join.bot.get_chat.assert_awaited_once_with(-123 if text == '-123' else '@news_demo')
    join.db.save_mandatory_chat.assert_awaited_once_with(-123, 'News', 'https://t.me/news_demo')
    panel.clear_channel_cache.assert_called_once()


@pytest.mark.parametrize('field', ['chat', 'sender_chat'])
async def test_origin_ignores_post_links(join, field):
    join.chat.username = None
    origin = NS(**{field: NS(id=-123, type='supergroup')})
    join.chat.invite_link = 'https://t.me/+RealLink'
    msg = FakeMsg(101, 'https://t.me/+Other', bot=join.bot, forward_origin=origin)
    await panel.msg_join(msg, join.state)
    join.bot.get_chat.assert_awaited_once_with(-123)
    join.db.save_mandatory_chat.assert_awaited_once_with(-123, 'News', join.chat.invite_link)


@pytest.mark.parametrize('text,origin', [
    ('t.me/+Invite', None), ('-123 https://t.me.evil/+Fake', None), ('https://t.me/news_demo/2', None),
    ('@news_demo', NS(type='hidden_user')), ('123', None), ('@news_demo extra', None),
])
async def test_invalid_destination_retries_in_panel(join, text, origin):
    await panel.cb_join(FakeCall(101, 'adm:join:add', bot=join.bot), join.state)
    await panel.msg_join(FakeMsg(101, text, bot=join.bot, forward_origin=origin), join.state)
    join.bot.get_chat.assert_not_awaited()
    join.db.save_mandatory_chat.assert_not_awaited()
    assert await join.state.get_state() == panel.AdminSG.add_chat.state
    assert join.bot.edit_message_text.await_args.kwargs['message_id'] == 10


@pytest.mark.parametrize('saved', [True, False])
async def test_swap_at_capacity_uses_original_identity(join, saved):
    join.db.mandatory_chats.return_value = [dict(join.row, id=i, chat_id=-70-i) for i in range(20)]
    join.db.replace_mandatory_chat.return_value = saved
    join.chat.username = None
    call = FakeCall(101, 'adm:join:swap:7:-77', bot=join.bot)
    await panel.cb_join(call, join.state)
    await panel.msg_join(FakeMsg(101, '-123 t.me/+Invite', bot=join.bot), join.state)
    join.db.replace_mandatory_chat.assert_awaited_once_with(7, -123, 'News', 'https://t.me/+Invite',
                                                         expected_chat_id=-77)
    join.db.update_mandatory_chat.assert_not_awaited()
    join.db.save_mandatory_chat.assert_not_awaited()
    assert panel.clear_channel_cache.called == saved
    assert (await join.state.get_state() is None) == saved
    assert join.bot.edit_message_text.await_args.kwargs['message_id'] == call.message.message_id


@pytest.mark.parametrize('stale', [True, False])
async def test_invite_edit_checks_original_row(join, stale):
    join.db.mandatory_chats.return_value = [join.row]
    join.chat.id = -77
    join.chat.username = None
    await panel.cb_join(FakeCall(101, 'adm:join:swap:7:-77', bot=join.bot), join.state)
    if stale:
        join.row['chat_id'] = -99
    await panel.msg_join(FakeMsg(101, '-77 https://t.me/+Updated', bot=join.bot), join.state)
    if stale:
        join.db.save_mandatory_chat.assert_not_awaited()
        join.db.replace_mandatory_chat.assert_not_awaited()
    else:
        join.db.replace_mandatory_chat.assert_awaited_once_with(7, -77, 'News', 'https://t.me/+Updated',
                                                                expected_chat_id=-77)


async def test_live_badges_and_stale_delete(join):
    join.db.mandatory_chats.return_value = [join.row, dict(join.row, id=8, chat_id=-88, is_active=True)]
    join.bot.get_chat_member.side_effect = [NS(status='creator'), TimeoutError()]
    msg = FakeMsg(101, bot=join.bot)
    await panel._join_panel(msg)
    text, options = msg.edits[-1]
    assert '&amp;' in text and '✅ ربات ادمین است' in text and 'تأیید نشد' in text
    buttons = options['reply_markup'].inline_keyboard[0]
    assert all(len(b.callback_data.encode()) <= 64 and b.style is None for b in buttons)
    assert buttons[-1].callback_data == 'adm:join:remove:7:-77'
    join.row['chat_id'] = -99
    join.bot.get_chat_member.side_effect = None
    call = FakeCall(101, buttons[-1].callback_data, msg=msg)
    await panel.cb_join(call, join.state)
    assert call.alerts[-1][1]
    join.db.update_mandatory_chat.assert_not_awaited()


async def test_no_access_prevents_activation_and_swap(join):
    join.db.mandatory_chats.return_value = [join.row]
    join.bot.get_chat_member.side_effect = TimeoutError()
    for action in ('on', 'swap'):
        await panel.cb_join(FakeCall(101, f'adm:join:{action}:7:-77', bot=join.bot), join.state)
    await panel.msg_join(FakeMsg(101, '@news_demo', bot=join.bot), join.state)
    join.db.update_mandatory_chat.assert_not_awaited()
    join.db.replace_mandatory_chat.assert_not_awaited()
    panel.clear_channel_cache.assert_not_called()

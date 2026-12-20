"""Exercise the panel router with real aiogram FSM storage and temporary SQLite."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Chat, Message, User

from core import admin_auth, admin_diagnostics, admin_panel as panel
from database import db
from tests.test_admin_panel import FakeBot, FakeCall, FakeMsg, _set_admins
from utils import db_backup


@pytest.fixture
async def flow(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_path', tmp_path / 'workflows.db')
    await db.init_db()
    _set_admins(monkeypatch)
    monkeypatch.setattr(panel, 'BROADCAST_DELAY_SECONDS', 0)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=101, user_id=101))
    bot = FakeBot()
    msg = FakeMsg(101, bot=bot, message_id=42)
    msg.chat.type = 'private'

    async def tap(data, *, uid=101, target=msg):
        call = FakeCall(uid, data, msg=target, bot=bot)
        await panel.router.callback_query.trigger(call, state=state)
        assert len(call.alerts) == 1, data
        return call.alerts[0]

    async def send(text, mid=51):
        message = Message.model_construct(message_id=mid, text=text, chat=Chat(id=101, type='private'),
            from_user=User(id=101, is_bot=False, first_name='مالک')).as_(bot)
        await panel.router.message.trigger(message, state=state, raw_state=await state.get_state())
        assert bot.edits[-1][1]['message_id'] == 42
        assert bot.edits[-1][1]['chat_id'] == 101

    return SimpleNamespace(tap=tap, send=send, state=state, bot=bot, msg=msg)


def actions(edit):
    return [b.callback_data for row in edit[1]['reply_markup'].inline_keyboard for b in row if b.callback_data]


async def test_user_lookup_actions_and_protection(flow):
    await db.upsert_user(707, 'alice', '<Alice>')
    await flow.tap('adm:usearch')
    await flow.send('@alice')
    result = flow.bot.edits[-1]
    assert '&lt;Alice&gt;' in result[0].replace('\u2066', '').replace('\u2069', '') and 'adm:u:707' in actions(result)
    assert await flow.state.get_state() is None
    await flow.tap('adm:u:707')
    profile = flow.msg.edits[-1]
    assert {'adm:dm:707', 'adm:role:707', 'adm:ban:707'} <= set(actions(profile))
    flow.msg.reply_markup = profile[1]['reply_markup']
    await flow.tap('adm:role:707')
    await flow.tap('adm:role:707')
    assert await admin_auth.is_admin(707)
    assert (await flow.tap('adm:ban:707'))[1] and not await db.is_user_banned(707)
    flow.msg.reply_markup = flow.msg.edits[-1][1]['reply_markup']
    await flow.tap('adm:role:707')
    await flow.tap('adm:ban:707')
    await flow.tap('adm:list:banned:0')
    assert 'adm:u:707' in actions(flow.msg.edits[-1])
    await flow.tap('adm:unban:707')
    assert not await db.is_user_banned(707)
    for data in ('adm:ban:888', 'adm:role:0', 'adm:u:' + '9' * 50):
        assert (await flow.tap(data))[1]
    assert not await db.admin_search_users('888')


async def test_in_place_retry_back_and_cancel(flow):
    await flow.tap('adm:admins:add')
    await flow.send('101')
    assert {'adm:admins', 'adm:cancel'} <= set(actions(flow.bot.edits[-1]))
    await flow.send('۹۹۹')
    assert await admin_auth.is_admin(999)
    await flow.tap('adm:chan:set')
    await flow.send('@news_demo')
    assert (await db.get_official_channel())['channel'] == '@news_demo'
    await flow.tap('adm:dm')
    await flow.send('invalid')
    assert await flow.state.get_state() == panel.AdminSG.direct_id.state
    assert (await flow.tap('adm:cancel', target=FakeMsg(101, message_id=33)))[1]
    assert await flow.state.get_state() == panel.AdminSG.direct_id.state
    await flow.tap('adm:cancel')
    assert await flow.state.get_data() == {'panel_id': 42} and await flow.state.get_state() is None
    assert not flow.msg.answers


async def test_preview_replacement_stale_cancel_and_double_send(flow, monkeypatch):
    for uid in range(601, 605):
        await db.upsert_user(uid, 'client', 'Client')
    await flow.tap('adm:bc:all')
    await flow.send('first')
    old = actions(flow.bot.edits[-1])
    await flow.send('second <&>', 52)
    assert 'second' in flow.bot.edits[-1][0] and '&lt;&amp;&gt;' in flow.bot.edits[-1][0]
    for data in [*old, 'adm:bc:cancel', 'adm:bc:send']:
        assert (await flow.tap(data))[1]
    assert await flow.state.get_state() == panel.AdminSG.broadcast_compose.state
    monkeypatch.setattr(panel, 'time', SimpleNamespace(monotonic=iter(range(0, 100, 4)).__next__))
    send = flow.bot.preview_action()
    await asyncio.gather(flow.tap(send), flow.tap(send))
    assert sorted(uid for uid, _, _ in flow.bot.copied_messages if uid != 101) == [601, 602, 603, 604]
    assert any('بررسی شد' in text for text, _ in flow.msg.edits)
    assert 'گزارش ارسال همگانی' in flow.msg.edits[-1][0]
    await flow.tap('adm:usearch')
    assert (await flow.tap(old[1]))[1]
    assert await flow.state.get_state() == panel.AdminSG.search_user.state


async def test_direct_rechecks_target_before_sending(flow):
    await db.upsert_user(704, 'test', 'Test')
    await flow.tap('adm:dm:704')
    await flow.send('hello')
    await db.set_banned(704)
    await flow.tap(flow.bot.preview_action())
    assert all(target == 101 for target, _, _ in flow.bot.copied_messages)
    assert 'ارسال نشد' in flow.msg.edits[-1][0]


async def test_direct_external_id_needs_confirmation(flow):
    await flow.tap('adm:dm')
    await flow.send('12345678')
    await flow.send('test message', 52)
    assert all(uid != 12345678 for uid, *_ in flow.bot.copied_messages)
    await flow.tap(flow.bot.preview_action())
    assert sum(uid == 12345678 for uid, *_ in flow.bot.copied_messages) == 1
    assert 'adm:cancel' not in actions(flow.msg.edits[-1])


async def test_delivery_report_preserves_reopened_dashboard(flow, monkeypatch):
    await db.upsert_user(704, 'test', 'Test')
    await flow.tap('adm:bc:all')
    await flow.send('hello')

    async def reopen(*args, **kwargs):
        command = FakeMsg(101, '/admin')
        command.answer = AsyncMock(return_value=SimpleNamespace(message_id=63))
        await panel.open_admin_dashboard(command, flow.state)
        return 'ok'

    monkeypatch.setattr(panel, '_deliver_one_broadcast', reopen)
    await flow.tap(flow.bot.preview_action())
    assert 'گزارش ارسال همگانی' in flow.msg.edits[-1][0]
    assert (await flow.state.get_data())['panel_id'] == 63


async def test_backup_confirmation_and_real_snapshot(flow, monkeypatch, tmp_path):
    monkeypatch.setattr(db_backup, 'settings', panel.settings)
    monkeypatch.setattr(db_backup, 'new_workdir', lambda _: tmp_path / 'snapshot')
    deliveries = []

    async def document(chat_id, document, **kwargs):
        with ZipFile(document.path) as zf:
            assert zf.read('chanteh.db').startswith(b'SQLite format 3')
        deliveries.append(chat_id)

    flow.bot.send_document = document
    await flow.tap('adm:backup')
    old, cancel = actions(flow.msg.edits[-1])
    await flow.tap(cancel)
    await flow.tap('adm:backup')
    confirm = actions(flow.msg.edits[-1])[0]
    assert (await flow.tap(old))[1] and not deliveries
    await flow.tap(confirm)
    assert (await flow.tap(confirm))[1]
    assert deliveries == [101] and await db.setting_get('last_db_backup_at')
    assert not list(tmp_path.rglob('*.zip'))


async def test_diagnostics_refresh_and_private_owner_guards(flow, monkeypatch):
    report = AsyncMock(return_value='<b>وضعیت ربات</b>')
    refresh = AsyncMock(return_value='تنظیمات تازه شد')
    monkeypatch.setattr(admin_diagnostics, 'diagnostic_report', report)
    monkeypatch.setattr(admin_diagnostics, 'refresh_settings', refresh)
    for data in ('adm:refresh', 'adm:backup', 'adm:clean', 'adm:bc:send:old', 'adm:dm:707'):
        assert await flow.tap(data, uid=202) == (panel.OWNER_ONLY, True)
        flow.msg.chat.type = 'group'
        assert (await flow.tap(data))[1]
        flow.msg.chat.type = 'private'
    report.assert_not_awaited()
    refresh.assert_not_awaited()
    assert (await flow.tap('adm:diag', uid=303))[1]
    await flow.tap('adm:home', uid=202)
    assert 'adm:diag' in actions(flow.msg.edits[-1]) and 'adm:refresh' not in actions(flow.msg.edits[-1])
    await flow.tap('adm:diag', uid=202)
    report.assert_awaited_once_with(flow.bot)
    assert flow.msg.edits[-1][0] == report.return_value
    await flow.tap('adm:refresh')
    refresh.assert_awaited_once_with()
    assert refresh.return_value in flow.msg.edits[-1][0]
    assert {'adm:diag', 'adm:refresh'} <= set(actions(flow.msg.edits[-1]))


async def test_opening_new_panel_rejects_old_callbacks_and_preserves_other_tools(flow):
    command = FakeMsg(101, '/admin')
    command.answer = AsyncMock(return_value=SimpleNamespace(message_id=42))
    await panel.open_admin_dashboard(command, flow.state)
    old = FakeMsg(101, message_id=30)
    for data in ('adm:home', 'adm:admins:add', 'adm:maint:1:home'):
        assert (await flow.tap(data, target=old))[1]
    assert not await db.is_maintenance_mode()
    await flow.tap('adm:usearch')
    await flow.send('missing')
    assert (await flow.tap('adm:dm', target=old))[1]
    await flow.state.clear()
    await flow.state.set_state('OtherTool:input')
    await flow.state.update_data(draft='keep')
    for data in ('adm:cancel', 'adm:bc:cancel', 'adm:home'):
        assert (await flow.tap(data))[1]
    assert await flow.state.get_state() == 'OtherTool:input'
    assert await flow.state.get_data() == {'draft': 'keep'}


async def test_join_cancel_during_permission_check_cannot_turn_swap_into_add(flow, monkeypatch):
    await db.save_mandatory_chat(-77, 'Original', 'https://t.me/original')
    target = (await db.mandatory_chats())[0]
    await flow.tap(f"adm:join:swap:{target['id']}:{target['chat_id']}")

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_verify(bot, chat_id):
        entered.set()
        await release.wait()
        return True

    monkeypatch.setattr(panel, '_can_verify', slow_verify)
    flow.bot.get_chat = AsyncMock(return_value=SimpleNamespace(
        id=-123, type='channel', title='Replacement', username='replacement_demo',
    ))
    incoming = Message.model_construct(
        message_id=52,
        text='@replacement_demo',
        chat=Chat(id=101, type='private'),
        from_user=User(id=101, is_bot=False, first_name='مالک'),
    ).as_(flow.bot)
    task = asyncio.create_task(panel.router.message.trigger(
        incoming, state=flow.state, raw_state=await flow.state.get_state(),
    ))
    await entered.wait()
    await flow.tap('adm:cancel')
    release.set()
    await task

    rows = await db.mandatory_chats()
    assert [(row['chat_id'], row['title']) for row in rows] == [(-77, 'Original')]
    assert await flow.state.get_state() is None
    assert (await flow.state.get_data())['panel_id'] == 42


async def test_join_success_reuses_panel_and_revalidates_row_identity(flow, monkeypatch):
    flow.bot.id = 55
    flow.bot.get_chat = AsyncMock(return_value=SimpleNamespace(
        id=-123, type='channel', title='News', username='news_demo',
    ))
    flow.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status='administrator'))
    await flow.tap('adm:join:add')
    await flow.send('@news_demo')

    rows = await db.mandatory_chats()
    assert len(rows) == 1 and rows[0]['chat_id'] == -123
    assert await flow.state.get_state() is None
    assert (await flow.state.get_data())['panel_id'] == 42


async def test_single_tap_disable_enable_delete_from_list(flow, monkeypatch):
    await db.save_mandatory_chat(-77, 'Sponsor', 'https://t.me/sponsor')
    monkeypatch.setattr(panel, '_can_verify', AsyncMock(return_value=True))
    await flow.tap('adm:join')
    for operation, enabled in [('off', False), ('on', True), ('remove', False)]:
        button = next(k for k in actions(flow.msg.edits[-1]) if k.startswith(f'adm:join:{operation}:'))
        await flow.tap(button)
        assert bool(await db.mandatory_chats(active_only=True)) == enabled
    assert not await db.mandatory_chats()
    assert await db.channels_version() == 4


async def test_stale_join_callback_does_not_clear_active_input(flow):
    await flow.tap('adm:join:add')
    data_before = await flow.state.get_data()
    assert await flow.tap('adm:join:remove:999:-77')
    assert await flow.state.get_state() == panel.AdminSG.add_chat.state
    data_after = await flow.state.get_data()
    assert data_after['join_session'] == data_before['join_session']


async def test_old_join_keyboard_cannot_delete_during_new_swap(flow):
    await db.save_mandatory_chat(-77, 'Original', 'https://t.me/original')
    target = (await db.mandatory_chats())[0]
    await flow.tap(f"adm:join:swap:{target['id']}:{target['chat_id']}")

    assert await flow.tap(f"adm:join:remove:{target['id']}:{target['chat_id']}")
    assert await flow.state.get_state() == panel.AdminSG.add_chat.state
    assert len(await db.mandatory_chats()) == 1

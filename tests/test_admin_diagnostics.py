from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import admin_diagnostics as diag, middlewares as mw
from database import db


@pytest.fixture
async def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_path', tmp_path / 'gate.db')
    monkeypatch.setattr(db, '_force_local', True)
    monkeypatch.setattr(diag.config, 'TEMP_DIR', tmp_path / 'work')
    monkeypatch.setattr(mw.admin_auth, 'is_admin', AsyncMock(return_value=False))
    await db.init_db()
    mw.clear_channel_cache()
    yield
    mw.clear_channel_cache()


async def test_weekly_rotation_and_refresh_on_existing_account(isolated):
    await db.upsert_user(813, 'existing', 'Existing')
    bot = SimpleNamespace(get_chat_member=AsyncMock(side_effect=lambda chat_id, user_id:
                          SimpleNamespace(status='member' if chat_id == -101 else 'left')))
    assert await db.membership_snapshot() == (0, [])
    await db.save_mandatory_chat(-101, 'A', 'https://t.me/first')
    assert await mw.membership_prompt(bot, 813) is None
    row, = await db.mandatory_chats()
    assert await db.replace_mandatory_chat(row['id'], -202, 'B', 'https://t.me/second', expected_chat_id=-101)
    assert not await db.replace_mandatory_chat(row['id'], -303, 'C', 'https://t.me/third', expected_chat_id=-101)
    for action in (False, None):
        assert not await db.update_mandatory_chat(row['id'], active=action, expected_chat_id=-101)
    assert await db.channels_version() == 2
    _, keyboard = await mw.membership_prompt(bot, 813)
    assert keyboard.inline_keyboard[0][0].url.endswith('/second')
    await db.update_mandatory_chat(row['id'], active=False)
    assert await db.membership_snapshot() == (3, [])
    await db.update_mandatory_chat(row['id'], active=True)
    await db.set_official_channel('@required', force_join=True)
    version, chats = await db.membership_snapshot()
    assert version == 5 and {t['chat_id'] for t in chats} == {-202, '@required'}
    await db.update_mandatory_chat(row['id'], active=None)
    await db.setting_set('official_channel_force', '0')
    assert await mw.membership_prompt(bot, 813) is None
    await db.cache_put('fresh', 'ok')
    await db.cache_put('expired', 'stale')
    async with db._connect() as conn:
        await conn.execute("UPDATE file_cache SET created_at='2000-01-01' WHERE cache_key='expired'")
        await conn.commit()
    assert '✅' in await diag.refresh_settings()
    assert await db.membership_snapshot() == (8, [])
    assert mw._CHAN_CFG_CACHE is None and not mw._CHAN_MEMBER_CACHE
    assert await db.count_cache() == 1 and await db.cache_get('fresh') == 'ok'


async def test_invite_renewal_preserves_disabled_status_and_rejects_duplicates(isolated):
    await db.save_mandatory_chat(-101, 'A', 'https://t.me/first')
    row, = await db.mandatory_chats()
    await db.update_mandatory_chat(row['id'], active=False, expected_chat_id=-101)
    await db.save_mandatory_chat(-202, 'B', 'https://t.me/second')
    assert not await db.replace_mandatory_chat(row['id'], -202, 'B', 'https://t.me/second', expected_chat_id=-101)
    assert await db.replace_mandatory_chat(row['id'], -101, 'A2', 'https://t.me/updated', expected_chat_id=-101)
    version, active = await db.membership_snapshot()
    assert version == 4 and [t['chat_id'] for t in active] == [-202]
    assert next(t for t in await db.mandatory_chats() if t['id'] == row['id'])['title'] == 'A2'


async def test_report_isolates_outages_and_rolls_back_database_write(isolated, monkeypatch):
    await db.save_mandatory_chat(-1001, '<News>', 'https://t.me/news_demo')
    bot = SimpleNamespace(id=55, get_me=AsyncMock(), get_chat_member=AsyncMock(return_value=SimpleNamespace(status='member')))
    async def endpoint(session, url, validate):
        if 'jikan' in url:
            raise TimeoutError
        return 'HTTP 200'
    monkeypatch.setattr(diag, '_endpoint', endpoint)
    monkeypatch.setattr(diag, '_engine', AsyncMock(return_value='آماده'))
    report = await diag.diagnostic_report(bot)
    bot.get_chat_member.assert_awaited_once_with(chat_id=-1001, user_id=55)
    assert 'خواندن و نوشتن' in report and 'HTTP 200' in report and 'پایان مهلت' in report
    assert '&lt;News&gt;' in report.replace('\u2066', '').replace('\u2069', '') and report.count('❌') == 2
    assert not await db.setting_get('diagnostic_probe')
    assert diag._engine.await_count == 3

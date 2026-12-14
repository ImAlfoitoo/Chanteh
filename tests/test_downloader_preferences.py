from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from yt_dlp import YoutubeDL

from core import config
from database import db
from modules.downloader import handler as ui, resolver, service
from utils.cache import UserTokenStore


@pytest.fixture(autouse=True)
async def isolated_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_force_local', True)
    monkeypatch.setattr(db, '_path', tmp_path / 'preferences.db')
    monkeypatch.setattr(resolver, '_LINKS', UserTokenStore())
    await db.init_db()


def callback(data, uid=12):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), answer=AsyncMock(),
                           message=SimpleNamespace(edit_text=AsyncMock(), photo=None))


async def test_save_change_clear_and_ownership():
    info = resolver.LinkInfo('https://youtu.be/example', 'youtube', 'video')
    token = resolver.register_link(12, info)
    prefix = f'dl:pref:{token}:'
    for code in ('720', '360'):
        call = callback(prefix + code)
        await ui.cb_preference(call)
        assert await db.pref_get(12, ui.QUALITY_PREF) == code
        kb = call.message.edit_text.await_args.kwargs['reply_markup']
        assert kb.inline_keyboard[0][0].callback_data == f'dl:g:{token}:{code}'

    menu = callback(prefix + 'menu')
    await ui.cb_preference(menu)
    edit = menu.message.edit_text.await_args
    assert '<blockquote' in edit.args[0] and '360p' in edit.args[0]
    buttons = [b for row in edit.kwargs['reply_markup'].inline_keyboard for b in row]
    assert all(b.style is None and len(b.callback_data.encode()) <= 64 for b in buttons)
    assert [b.callback_data for b in buttons if '✅' in b.text] == [prefix + '360']
    await ui.cb_preference(callback(prefix + '999'))
    await ui.cb_preference(callback(prefix + '480', uid=13))
    assert await db.pref_get(13, ui.QUALITY_PREF) is None
    assert await db.pref_get(12, ui.QUALITY_PREF) == '360'
    clear = callback(prefix + 'clear')
    await ui.cb_preference(clear)
    assert await db.pref_get(12, ui.QUALITY_PREF) is None
    kb = clear.message.edit_text.await_args.kwargs['reply_markup']
    assert not any(b.callback_data.startswith('dl:g:') for row in kb.inline_keyboard for b in row)


@pytest.mark.parametrize('code', ['1080', '720', '480', '360'])
async def test_next_link_shortcut_reaches_worker_and_selects_format(monkeypatch, tmp_path, code):
    await db.pref_set(12, ui.QUALITY_PREF, code)
    info = resolver.LinkInfo('https://youtu.be/next', 'youtube', 'video')
    monkeypatch.setattr(resolver, 'analyze', AsyncMock(return_value=info))
    monkeypatch.setattr(ui, 'safe_delete', AsyncMock())
    monkeypatch.setattr(ui, 'safe_clear_markup', AsyncMock())
    monkeypatch.setattr(ui, 'cleanup_state_workdir', AsyncMock())
    monkeypatch.setattr(ui, '_suggest', AsyncMock())
    monkeypatch.setattr(ui, 'send_path', AsyncMock(return_value=('', 'video')))
    download = AsyncMock(return_value=[tmp_path / 'next.mp4'])
    monkeypatch.setattr(service, 'download_with_ytdlp', download)

    async def run(message, uid, title, worker, *args, **kwargs):
        assert kwargs['cache_key'] == service.cache_key('youtube', code, info.url)
        job = SimpleNamespace(message=message, user_id=uid, workdir=tmp_path,
                              advance=AsyncMock(), download_progress=None)
        await worker(job, *args)

    monkeypatch.setattr(ui, '_run_download', run)
    message = SimpleNamespace(from_user=SimpleNamespace(id=12), text=info.url, answer=AsyncMock())
    state = AsyncMock()
    await ui.handle_link(message, state)
    shortcut = message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
    assert shortcut.text.startswith('⭐') and code + 'p' in shortcut.text
    await ui.cb_go(callback(shortcut.callback_data), state)
    download.assert_awaited_once()
    selected = download.await_args.args[2]
    assert selected == code
    formats = [dict(height=h, format_id=str(h), ext='mp4', acodec='aac', vcodec='avc1')
               for h in (240, 360, 480, 720, 1080, 2160)]
    with YoutubeDL({'quiet': True, 'cachedir': False}, auto_init=False) as ydl:
        for big in (False, True):
            selector = ydl.build_format_selector(service.format_selector(selected, big))
            context = {'formats': formats, 'incomplete_formats': False, 'has_merged_format': True}
            assert [f['height'] for f in selector(context)] == [int(code)]
            assert not list(selector(dict(context, formats=formats[-1:])))


async def test_invalid_shortcuts_do_not_start_jobs(monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(ui, '_execute', execute)
    video = resolver.register_link(12, resolver.LinkInfo('https://youtu.be/x', 'youtube', 'video'))
    image = resolver.register_link(12, resolver.LinkInfo('https://pin.it/x', 'pinterest', 'image'))
    for call in (callback(f'dl:g:{video}:999'), callback(f'dl:g:{video}:720', 13),
                 callback(f'dl:g:{image}:720'), callback('dl:g:expired:720')):
        await ui.cb_go(call, AsyncMock())
        assert call.answer.await_args.kwargs['show_alert']
    execute.assert_not_awaited()


async def test_ttl_read_and_cleanup_share_cutoff(monkeypatch):
    monkeypatch.setattr(config, 'settings', SimpleNamespace(file_cache_ttl_days=7, file_cache_max_rows=500))
    await db.pref_set(12, ui.QUALITY_PREF, '720')
    async with db._connect() as conn:
        for key, age in [('fresh', '-6 days'), ('boundary', '-7 days'), ('old', '-8 days'), ('bad', 'invalid')]:
            await conn.execute("INSERT INTO file_cache(cache_key,file_id,created_at) VALUES (?, ?, datetime('now', ?))",
                               (key, 'id|video', age))
        await conn.commit()
    for key in ('boundary', 'old', 'bad'):
        assert await db.cache_get(key) is None
        assert await db.get_cached_file(key) is None
    assert await db.prune_file_cache() == 3
    assert await db.prune_file_cache() == 0
    assert await db.get_cached_file('fresh') == ('id', 'video')
    assert await db.cache_get('fresh') == 'id|video'
    assert await db.prune_file_cache(max_age_days=5) == 1
    assert await db.pref_get(12, ui.QUALITY_PREF) == '720'

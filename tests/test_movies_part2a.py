import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.movies import handler, providers, service, trailers


show = service.TitleItem('tvm_82', 'Game of Thrones', 'بازی تاج‌وتخت', kind='سریال', seasons=(1, 0, 3))
release = service.MediaSource('https://cdn.example.org/file.mp4', season=3, episode=2)


def test_sparse_season_numbers_and_episode_trailer():
    assert service.parse_tvmaze_show_episodes([{'season': 1, 'number': 1}, {'season': 3, 'number': 3}]) == show.seasons
    assert not service.valid_selection(show, 2, 1)
    for label in ('S03E02', 'Season 3 Episode 2', '3x02'):
        name = f'Game of Thrones | {label} | Preview (HBO)'
        assert trailers.matches_trailer(show, name, 3, 2)
        for args in [(), (3,), (3, 1), (1, 2)]:
            assert not trailers.matches_trailer(show, name, *args)


@pytest.mark.asyncio
async def test_slot_isolation_and_studio_attribution(monkeypatch):
    assert set(providers.SLOTS) == set(service.PROVIDER_SLOT_KEYS)
    assert {'zardfilm', 'zarrinfilm', 'aniplus', 'filimo', 'filmnet', 'soren', 'tehran_dubshow'} <= set(providers.SLOTS)
    for slot in providers.SLOTS.values():
        monkeypatch.setattr(slot.adapter, 'resolve', None)
    monkeypatch.setattr(providers.filimo, 'resolve', AsyncMock(side_effect=TimeoutError))
    monkeypatch.setattr(providers.soren, 'resolve', AsyncMock(return_value=[release]))
    monkeypatch.setattr(providers.tehran_dubshow, 'resolve', AsyncMock(return_value=[replace(release, audio_tag=service.AUDIO_DUB)]))
    async def slow(*args):
        await asyncio.sleep(.17)
        return [release]
    monkeypatch.setattr(providers.zardfilm, 'resolve', slow)
    available = await providers.overview(show, 3, 2)
    assert set(available) == {'tehran_dubshow', 'zardfilm'}
    rows = handler._slot_rows(show, 'uncensored', available, 3, 2)
    buttons = [b for row in rows for b in row]
    assert {b.text for b in buttons} == {'📥 دریافت از بهترین منبع', '🎬 تریلر قسمت', '🎙 دیدن با دوبله تهران دابشو'}
    assert all(len(b.callback_data.encode()) <= 64 and b.style is None for b in buttons)
    assert not await providers.overview(show, 3, 1)


@pytest.mark.asyncio
async def test_expiry_refetches_same_episode_and_compares_real_sizes(monkeypatch):
    new = replace(release, url=release.url + '?v=2', size_bytes=9)
    small = replace(release, url=release.url + '?v=3', size_bytes=4)
    wrong = replace(small, episode=1, size_bytes=1)
    resolve = AsyncMock(side_effect=[[release], [wrong, new, small]])
    monkeypatch.setattr(providers.filmnet, 'resolve', resolve)
    async def probe(row, **kwargs):
        return row if row.size_bytes else None
    monkeypatch.setattr(service, 'verify_media_source', probe)
    result = await providers.verified('filmnet', show, 3, 2)
    assert [r.url for r in result] == [small.url, new.url]
    assert all(c.args == (show, 3, 2) for c in resolve.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize('mime,head', [('application/json', b'0000ftyp'), ('video/mp4', b'<html>'),
                                      ('application/octet-stream', b'0000ftyp')])
async def test_invalid_media_never_reaches_sender(tmp_path, monkeypatch, mime, head):
    response = MagicMock(status=200, headers={'Content-Type': mime})
    response.content.readexactly = AsyncMock(return_value=head.ljust(32, b'0'))
    response.content.iter_chunked.return_value.__aiter__.return_value = [b'fake']
    session = MagicMock()
    session.head.return_value.__aenter__.return_value = response
    session.get.return_value.__aenter__.return_value = response
    @asynccontextmanager
    async def pool(*args, **kwargs):
        yield session, None
    monkeypatch.setattr(service, 'http_session', pool)
    path, _, status = await service.probe_and_download_media(release.url, tmp_path, max_bytes=1000)
    assert path is None and status != 'ok' and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_absolute_trailer_deadline(monkeypatch, tmp_path):
    monkeypatch.setattr(trailers, 'TOTAL_SECONDS', .03)
    async def hang(*args):
        await asyncio.sleep(2)
    monkeypatch.setattr(trailers, '_youtube_search', hang)
    with pytest.raises(trailers.TrailerUnavailable, match='deadline'):
        await trailers.fetch_trailer(show, tmp_path, season=3, episode=2)


@pytest.mark.asyncio
async def test_preview_and_delivery_choices(monkeypatch):
    monkeypatch.setattr(handler, '_load_title', AsyncMock(return_value=show))
    monkeypatch.setattr(providers.filimo, 'resolve', None)
    edit = AsyncMock()
    monkeypatch.setattr(handler, '_edit_card_or_send', edit)
    call = MagicMock(data='mv:api:tvm_82:3:2:filimo', answer=AsyncMock())
    await handler.router.callback_query.trigger(call)
    assert 'تنظیم نشده' in edit.await_args.args[1] and '<blockquote>' in edit.await_args.args[1]
    monkeypatch.setattr(providers.filimo, 'resolve', AsyncMock(return_value=[release]))
    await handler.router.callback_query.trigger(call)
    kb = edit.await_args.kwargs['reply_markup']
    assert [r[0].text for r in kb.inline_keyboard[:2]] == ['📥 دانلود مستقیم', '📦 ارسال کم‌حجم‌ترین فایل']

"""Exercise production routers, SQLite, queue lifetimes and callback ownership with captured transport."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Update

import main
from core import keyboards, middlewares
from database import db
from modules.crypto import handler as crypto
from modules.file_fetcher import handler as fetcher
from modules.movies import handler as movies, providers, ranking, service, trailers
from modules.translator import handler as translator
from utils import job_queue, limit_bypass, queue_manager
from tests.test_group_channel_support import BOT_USER, CapturedSession, message


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_path', tmp_path / 'journey.db')
    monkeypatch.setattr(db, '_force_local', True)
    middlewares.clear_channel_cache()
    middlewares.clear_maintenance_cache()
    await db.init_db()
    bot = Bot('123456:' + 'a' * 35, session=CapturedSession())
    dp = main.build_dispatcher()
    # Isolate repeated legitimate navigation from the burst-rate tests.
    for mw in dp.message.outer_middleware:
        if isinstance(mw, middlewares.AccessAndThrottleMiddleware):
            mw.burst_limit = 100
    uid = 871
    actor = message(bot, uid=uid, chat=uid).from_user
    card = message(bot, uid=uid, chat=uid, mid=123).model_copy(update={'from_user': BOT_USER})
    state = dp.fsm.get_context(bot=bot, user_id=uid, chat_id=uid)

    async def feed(text, *, button=False):
        calls = bot.session.calls
        start = len(calls)
        if button:
            event = CallbackQuery(id=str(start), from_user=actor, chat_instance='private', data=text, message=card)
            update = Update(update_id=start, callback_query=event)
        else:
            update = Update(update_id=start, message=message(bot, uid=uid, chat=uid, mid=start + 1, text=text))
        await dp.feed_update(bot, update)
        actions = calls[start:]
        if button:
            assert sum(isinstance(c, AnswerCallbackQuery) for c in actions) == 1, text
        assert not any(getattr(c, 'text', None) == middlewares.ERROR_TEXT for c in actions), text
        return actions

    yield SimpleNamespace(uid=uid, state=state, feed=feed)
    await dp.storage.close()
    await bot.session.close()
    middlewares.clear_channel_cache()


def controls(actions):
    edit = next(c for c in reversed(actions) if isinstance(c, EditMessageText) and c.message_id == 123)
    assert '<blockquote>' in edit.text
    buttons = [b for row in edit.reply_markup.inline_keyboard for b in row]
    assert all(b.style is None and len((b.callback_data or '').encode()) <= 64 for b in buttons)
    return {b.callback_data: b.text for b in buttons if b.callback_data}


async def test_repeated_root_and_subtool_journeys(app):
    for _ in range(2):
        start = await app.feed('/start')
        assert any(getattr(c, 'reply_markup', None) == keyboards.main_menu() for c in start)
        for label in (keyboards.BTN_TOOLS, keyboards.BTN_CRYPTO, keyboards.BTN_SUPPORT, keyboards.BTN_MOVIES,
                      *keyboards.TOOL_LABELS.values()):
            messages = await app.feed(label)
            assert any(isinstance(c, SendMessage) and '<blockquote>' in c.text for c in messages), label
        for tool in ('image_quality', 'audio_quality', 'video_quality', 'noise_cancelling'):
            await app.feed('ql:open:' + tool, button=True)
            assert (await app.state.get_state()).split(':')[1].startswith('waiting_')
            await app.feed(keyboards.BTN_PREV)
            assert await app.state.get_state() == 'QualitySG:hub'
        for tool in ('website_host', 'web_optimizer', 'sticker_maker'):
            await app.feed('gc:open:' + tool, button=True)
            assert await app.state.get_state()
        await app.feed(keyboards.BTN_BACK)
        assert await app.state.get_state() is None


@pytest.mark.parametrize('kind', ['سریال', 'انیمه'])
async def test_title_season_switch_episode_source_delivery_and_vote(app, monkeypatch, kind):
    show = service.TitleItem('series', 'Example', 'نمونه', kind=kind, seasons=(2, 14))
    await db.movie_cache_upsert(show.to_cache_dict())
    await db.pref_set(app.uid, 'movie_version', 'uncensored')
    monkeypatch.setattr(movies.runtime, 'start_enrichment', lambda *args: None)
    release = service.MediaSource('https://cdn.example.org/file.mp4', quality='480p', season=2, episode=13,
                                  size_bytes=4, censorship='censored', audio_tag=service.AUDIO_DUB)
    for slot in providers.SLOTS.values():
        monkeypatch.setattr(slot.adapter, 'resolve', None)
    monkeypatch.setattr(providers.soren, 'resolve', AsyncMock(return_value=[release]))
    monkeypatch.setattr(providers.tehran_dubshow, 'resolve', AsyncMock(return_value=[replace(release, episode=12)]))
    monkeypatch.setattr(providers.filmnet, 'resolve', AsyncMock(return_value=[release]))
    monkeypatch.setattr(providers.filimo, 'resolve', AsyncMock(return_value=[replace(release, censorship='uncensored')]))
    monkeypatch.setattr(ranking, 'PUBLIC_PORTALS', {})
    monkeypatch.setattr(service, 'verify_media_source', AsyncMock(side_effect=lambda row, **kwargs: row))

    async def tap(data):
        return controls(await app.feed(data, button=True))

    title = await tap('mv:t:series')
    assert {'mv:tr:series:0', 'mv:s:series:1:1', 'mv:s:series:2:1'} <= title.keys()
    assert not any(t.startswith(('mv:tv:', 'mv:auto:', 'mv:link:', 'mv:e:')) for t in title)
    assert not any(s.adapter.resolve and s.adapter.resolve.called for s in providers.SLOTS.values())
    first = await tap('mv:s:series:2:1')
    assert first['mv:tr:series:2'] == '🎬 تریلر فصل' and 'mv:s:series:2:2' in first
    assert not any(t.startswith(('mv:auto:', 'mv:link:')) for t in first)
    second = await tap('mv:s:series:2:2')
    assert second['mv:sv:series:2:2:u'].startswith('✓')
    switched = await tap('mv:sv:series:2:2:c')
    assert switched['mv:sv:series:2:2:c'].startswith('✓') and 'mv:e:series:2:13:c' in switched
    assert 'mv:auto:series:2:13:c' not in await tap('mv:e:series:2:13:u')
    assert await movies._version_mode(app.uid) == 'censored'
    await tap('mv:ms:series:2:2')
    assert await db.movie_watched_set(app.uid, show.slug) == {(2, n) for n in range(1, 15)}
    assert 'mv:e:series:2:13:c' in await tap('mv:ms:series:2:2')
    assert not await db.movie_watched_set(app.uid, show.slug)
    episode = await tap('mv:e:series:2:13:c')
    assert list(episode)[:3] == ['mv:tr:series:2:13', 'mv:auto:series:2:13:c', 'mv:link:series:2:13:soren:c']
    assert 'mv:s:series:2:2' in episode and not any('tehran' in key for key in episode)
    providers.filmnet.resolve.assert_not_awaited()
    for invalid in ('mv:auto:series:0:0:c', 'mv:auto:series:2:0:c', 'mv:auto:series:2:13:u', 'mv:sv:series:0:1:u'):
        actions = await app.feed(invalid, button=True)
        assert any(isinstance(c, AnswerCallbackQuery) and c.show_alert for c in actions)
    providers.filmnet.resolve.assert_not_awaited()
    methods = await tap('mv:auto:series:2:13:c')
    assert 'mv:small:series:2:13:filmnet:c' in methods
    assert not any(k.startswith(('mv:rt:', 'mv:alt:')) for k in methods)

    async def download(url, directory, **kwargs):
        path = directory / 'clip.mp4'
        path.write_bytes(b'clip')
        return path, 4, 'ok'

    monkeypatch.setattr(service, 'probe_and_download_media', download)
    send = AsyncMock(return_value=('delivered', 'document'))
    monkeypatch.setattr(movies, 'send_path', send)
    delivered = await app.feed('mv:small:series:2:13:filmnet:c', button=True)
    send.assert_awaited_once()
    assert not send.await_args.args[1].exists()
    assert await db.movie_watched_set(app.uid, show.slug) == {(2, 13)}
    feedback = next(c.reply_markup for c in delivered if isinstance(c, SendMessage) and 'کیفیت این نسخه' in c.text)
    await app.feed(feedback.inline_keyboard[0][0].callback_data, button=True)
    assert (await db.provider_rating_stats())['filmnet'] == (1, 0)
    providers.filmnet.resolve.reset_mock()
    await app.feed(feedback.inline_keyboard[1][0].callback_data, button=True)
    providers.filmnet.resolve.assert_not_awaited()


async def test_standalone_and_trailer_retry_return_to_correct_level(app, monkeypatch):
    monkeypatch.setattr(movies.runtime, 'start_enrichment', lambda *args: None)
    movie = service.TitleItem('film', 'Movie', 'فیلم')
    show = replace(movie, slug='show', kind='سریال', seasons=(2, 3))
    for item in (movie, show):
        await db.movie_cache_upsert(item.to_cache_dict())
    title = controls(await app.feed('mv:t:film', button=True))
    assert {'mv:tv:film:c', 'mv:tv:film:u', 'mv:auto:film:0:0:a'} <= title.keys()
    assert not any(k.startswith('mv:s:') for k in title)
    title = controls(await app.feed('mv:tv:film:u', button=True))
    assert 'mv:auto:film:0:0:u' in title
    search = AsyncMock(side_effect=trailers.TrailerUnavailable('missing'))
    monkeypatch.setattr(trailers, 'fetch_trailer', search)
    for data, expected, season, ep in [('mv:tr:film:0','mv:t:film',0,0), ('mv:tr:show:2','mv:s:show:2:1',2,0),
                                       ('mv:tr:show:2:3','mv:e:show:2:3',2,3)]:
        actions = await app.feed(data, button=True)
        reply = next(c for c in actions if isinstance(c, SendMessage) and 'تریلر دریافت نشد' in c.text)
        assert reply.reply_markup.inline_keyboard[-1][0].callback_data == expected
        assert search.await_args.kwargs['season'] == season and search.await_args.kwargs['episode'] == ep


async def test_cancelled_queue_and_fast_delivery_clean_once():
    events = []
    class Card:
        async def edit_text(self, text, **kwargs):
            events.append(text)
        async def delete(self):
            events.append('deleted')
    async def answer(text, **kwargs):
        events.append(text)
        return Card()
    msg = SimpleNamespace(answer=answer, chat=SimpleNamespace(id=77), message_thread_id=9)
    async with job_queue.progress(msg, 12, 'تبدیل') as card:
        await queue_manager.run_limited(asyncio.sleep, 0, user_id=12)
        await card.advance(3)
        events.append('sent')
    assert [s in text for s, text in zip(('۱/۳', '۲/۳', '۳/۳'), events)] == [True] * 3
    assert events[3:] == ['sent', 'deleted']
    events.clear()
    ready = asyncio.Event()
    async def pending():
        async with job_queue.progress(msg, 12, 'پردازش'):
            ready.set()
            await asyncio.Event().wait()
    task = asyncio.create_task(pending())
    async with asyncio.timeout(3):
        await ready.wait()
        assert job_queue.get_queue().cancel_active(12, 77, 8) == 0
        assert job_queue.get_queue().cancel_active(12, 77, 9) == 1
        await task
    assert events.count('deleted') == 1 and not any('۳/۳' in text for text in events)


async def test_old_context_buttons_and_currency_preference(app, monkeypatch):
    state = app.state
    await state.update_data(last_source_text='second', plan=[{'url': 'https://example.org/new'}], plan_message_id=55)
    first = translator._result_inline_kb(app.uid, 'ترجمه', 'fa', original='first')
    action = next(b.callback_data for row in first.inline_keyboard for b in row if (b.callback_data or '').startswith('tr:re:'))
    send = AsyncMock()
    monkeypatch.setattr(translator, '_deliver_text_translation', send)
    await app.feed(action, button=True)
    assert send.await_args.args[2] == 'first'
    for action in ('ff:no', 'ff:go'):
        await app.feed(action, button=True)
        assert (await state.get_data())['plan'][0]['url'].endswith('new')
    await app.feed('cr:unit:IRR:0', button=True)
    quote = crypto.service.CoinQuote('BTC', 'بیت‌کوین', 10, toman_per_usd=100)
    monkeypatch.setattr(crypto.service, 'get_quote', AsyncMock(return_value=quote))
    output = await app.feed('cr:quote:BTC', button=True)
    card = next(c for c in output if isinstance(c, SendMessage) and 'معادل دلاری' in c.text)
    assert card.text.index('تومان') < card.text.index('معادل دلاری')


async def test_multi_link_probes_bounded_ordered_and_partial(monkeypatch):
    active = peak = 0
    async def probe(url, os_key):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            if url == '2':
                raise TimeoutError
            return [] if url == '5' else [{'name': url}]
        finally:
            active -= 1
    monkeypatch.setattr(fetcher.service, 'plan_from_url', probe)
    items, failed = await fetcher._probe_links(list('0123456789'), 'windows')
    assert peak == 4 and failed == 2 and ''.join(i['name'] for i in items) == '01346789'


async def test_stale_album_and_quality_callbacks_do_not_touch_next_file(app, tmp_path):
    from modules.image_quality.handler import ImageQualitySG
    folder = tmp_path / 'latest'
    folder.mkdir()
    src = folder / 'latest.png'
    src.write_bytes(b'protected')
    await app.state.set_state(ImageQualitySG.choose_quality)
    await app.state.update_data(src_path=str(src), workdir=str(folder), media_input_id=150)
    before = await app.state.get_data()
    for action in ('dl:pick:cancel', 'iq:q:low', 'vq:q:note'):
        actions = await app.feed(action, button=True)
        assert any(isinstance(c, AnswerCallbackQuery) and c.text for c in actions)
        assert await app.state.get_data() == before
        assert src.read_bytes() == b'protected'


async def test_cancellation_during_multipart_wait_removes_part_and_notice():
    ready = asyncio.Event()
    part = SimpleNamespace(delete=AsyncMock())
    notice = SimpleNamespace(delete=AsyncMock())
    async def notify(*args, **kwargs):
        ready.set()
        return notice
    msg = SimpleNamespace(answer=notify)
    task = asyncio.create_task(limit_bypass.deliver_sequential_with_autodelete(
        msg, [AsyncMock(return_value=part)], user_id=18, ttl_seconds=60,
    ))
    async with asyncio.timeout(3):
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    part.delete.assert_awaited_once()
    notice.delete.assert_awaited_once()
    assert not limit_bypass._ACTIVE_SESSIONS


async def test_public_portal_verifies_exact_release_and_preserves_links_on_vote(app, monkeypatch):
    monkeypatch.delenv('MOVIES_PERSIAN_MIRRORS', raising=False)
    show = service.TitleItem('example', 'Example', 'نمونه', kind='سریال', seasons=(3,))
    source = service.MediaSource('https://cdn.example.org/file.mp4', season=1, episode=2,
                                 censorship='censored', quality='720p', size_bytes=640)
    await db.movie_cache_upsert(show.to_cache_dict())
    await db.pref_set(app.uid, 'movie_version', 'censored')
    monkeypatch.setattr(ranking, 'PUBLIC_PORTALS', {'uptvs': 'https://www.uptvs.com'})
    for slot in providers.SLOTS.values():
        monkeypatch.setattr(slot.adapter, 'resolve', None)
    monkeypatch.setattr(service, '_fetch_html', AsyncMock(return_value='page'))
    monkeypatch.setattr(service, '_parse_html', AsyncMock(return_value=[{
        'title_en': 'Example', 'kind': 'سریال', 'url': 'https://www.uptvs.com/series/example',
    }]))
    monkeypatch.setattr(service, '_fetch_and_parse_mirror_page', AsyncMock(return_value={'sources': [
        source, replace(source, episode=1, url='https://cdn.example.org/a.mp4'),
        replace(source, censorship='uncensored', url='https://cdn.example.org/b.mp4'),
    ]}))
    verify = AsyncMock(return_value=source)
    monkeypatch.setattr(service, 'verify_media_source', verify)
    actions = await app.feed('mv:auto:example:1:2:c', button=True)
    verified = next(c for c in actions if isinstance(c, EditMessageText) and c.message_id == 123)
    verify.assert_awaited_once_with(source, timeout_s=4)
    kb = verified.reply_markup
    assert [b.url for row in kb.inline_keyboard for b in row if b.url] == [source.url]
    msg = SimpleNamespace(reply_markup=kb, edit_reply_markup=AsyncMock())
    vote = next(b.callback_data for row in kb.inline_keyboard for b in row if (b.callback_data or '').startswith('mv:rt:'))
    await movies.cb_provider_rate(SimpleNamespace(message=msg, from_user=SimpleNamespace(id=app.uid), data=vote, answer=AsyncMock()))
    edited = msg.edit_reply_markup.await_args.kwargs['reply_markup']
    assert edited.inline_keyboard[0][0].url == source.url
    assert edited.inline_keyboard[-1][0].callback_data == 'mv:e:example:1:2'

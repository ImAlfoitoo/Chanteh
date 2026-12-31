"""Movie discovery callbacks with in-memory FSM and isolated service boundaries."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from modules.movies import catalog, handler as movies, service


def buttons(markup):
    result = {}
    for row in markup.inline_keyboard:
        for button in row:
            assert button.style is None and len(button.callback_data.encode()) <= 64
            result[button.callback_data] = button.text
    return result


@pytest.fixture
def ui(monkeypatch):
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=2, user_id=2))
    edit = AsyncMock()
    monkeypatch.setattr(movies, "_edit_card_or_send", edit)
    monkeypatch.setattr(movies.db, "movie_search_save", AsyncMock())

    async def press(action):
        call = SimpleNamespace(data="mv:flt:" + action, from_user=SimpleNamespace(id=2),
                               message=object(), answer=AsyncMock())
        await movies.cb_filter(call, state)
        return edit.await_args.args[1], buttons(edit.await_args.kwargs["reply_markup"])

    return state, press


@pytest.mark.asyncio
async def test_filter_panels_and_individual_resets(ui, monkeypatch):
    state, press = ui
    fetch = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(service, "fetch_trending_page", fetch)
    _, main = await press("menu")
    assert {"mv:flt:runtime", "mv:flt:status", "mv:flt:years", "mv:flt:title"} <= main.keys()
    for panel, codes in (("runtime", ["short", "medium", "long"]), ("status", ["ongoing", "finished"])):
        _, choices = await press(panel)
        for code in codes:
            assert f"mv:flt:{panel}:{code}" in choices
            await press(f"{panel}:{code}")
            assert (await state.get_data())["movie_filters"][panel] == code
        await press(f"{panel}:all")
    _, years = await press("years")
    for spec in ("1888-2009", "2010-2020", f"2021-{datetime.now(timezone.utc).year}", "e2025", "d2010"):
        assert f"mv:flt:y:{spec}" in years
        await press(f"y:{spec}")
        assert (await state.get_data())["movie_filters"]["year_spec"] == spec
    await press("y:all")
    await press("apply")
    fetch.assert_awaited_once_with(page=1, per_page=240)


@pytest.mark.asyncio
async def test_named_and_unnamed_filters_share_criteria(ui, monkeypatch):
    state, press = ui
    search = AsyncMock(return_value=[])
    filter_titles = Mock(return_value=[])
    fetch = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(service, "search_titles", search)
    monkeypatch.setattr(service, "filter_titles", filter_titles)
    monkeypatch.setattr(service, "fetch_trending_page", fetch)
    for action in ("type:s", "g:action", "y:2010-2020", "runtime:medium", "status:finished", "r:7", "title"):
        await press(action)
    message = SimpleNamespace(from_user=SimpleNamespace(id=2), text="Blue & Red", answer=AsyncMock())
    await movies.receive_filter_title(message, state)
    criteria = dict(kind="سریال", genre="action", year_spec="2010-2020", runtime="medium", status="finished", min_rating=7)
    text, _ = await press("apply")
    assert "&amp;" in text and "۳۱ تا ۶۰ دقیقه" in text and "پایان‌یافته" in text
    search.assert_awaited_once_with("Blue & Red", limit=60)
    filter_titles.assert_called_once_with([], **criteria, include_unknown_versions=True)
    fetch.assert_not_awaited()
    await press("untitle")
    await press("apply")
    fetch.assert_awaited_once_with(**criteria, page=1, per_page=240)


@pytest.mark.asyncio
async def test_first_trend_page_mixes_kinds_and_years(ui, monkeypatch):
    _, press = ui
    pool = [service.TitleItem(slug=f"{k}_{year}_{i}", title_en="Example", title_fa="نمونه", kind=kind, year=year)
            for k, kind in enumerate(("فیلم", "سریال", "انیمه")) for year in ("2025", "1999") for i in range(9)]
    monkeypatch.setattr(service, "fetch_trending_page", AsyncMock(return_value=(catalog.balanced_titles(pool), len(pool))))
    monkeypatch.setattr(movies.db, "movie_cache_upsert", AsyncMock())
    monkeypatch.setattr(movies.db, "movie_cache_get", AsyncMock(return_value=None))
    monkeypatch.setattr(movies.db, "movie_watched_set", AsyncMock(return_value=set()))
    _, results = await press("apply")
    assert {"mv:flt:k:m", "mv:flt:k:s", "mv:flt:k:a", "mv:tr:2"} <= results.keys()
    assert {f"mv:t:{k}_{year}_0" for k in range(3) for year in ("2025", "1999")} <= results.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_hit", [False, True])
async def test_six_suggestions_and_curated_lookup(ui, monkeypatch, has_hit):
    items = catalog.balanced_titles(catalog.curated_titles())
    picks = [(item.title_fa, f"slug:{item.slug}") for item in items[:6]]
    suggest = Mock(return_value=picks)
    monkeypatch.setattr(service, "suggest_search_queries", suggest)
    monkeypatch.setattr(service, "search_titles", AsyncMock(return_value=items[6:7] if has_hit else []))
    monkeypatch.setattr(service, "_SEARCH_MEMORY", {})
    monkeypatch.setattr(service, "_TRENDING_SWR_POOL", {"items": []})
    monkeypatch.setattr(movies.db, "movie_cache_get", AsyncMock(return_value=None))
    monkeypatch.setattr(movies.db, "movie_cache_upsert", AsyncMock())
    monkeypatch.setattr(movies.db, "movie_watched_set", AsyncMock(return_value=set()))
    await movies._perform_search(object(), 2, "Example")
    suggest.assert_called_once_with("Example", limit=6)
    rows = buttons(movies._edit_card_or_send.await_args.kwargs["reply_markup"])
    expected_picks = [f"mv:t:{item.slug}" for item in items[:6]]
    if has_hit:
        assert list(rows)[:7] == [f"mv:t:{items[6].slug}"] + expected_picks
    else:
        assert list(rows)[:6] == expected_picks
    assert await movies._load_title(items[5].slug) == items[5]
    movies.db.movie_cache_upsert.assert_awaited_with(items[5].to_cache_dict())

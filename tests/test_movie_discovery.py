import time
from dataclasses import replace
from datetime import datetime

import pytest

from modules.movies import service as movies


@pytest.mark.parametrize('kind', ['فیلم', 'سریال', 'انیمه'])
async def test_genre_discovery_without_title(monkeypatch, kind):
    monkeypatch.setitem(movies._TRENDING_SWR_POOL, 'items', [])
    monkeypatch.setattr(movies, '_ttl_cache_get', lambda _: None)
    async def offline(**kwargs):
        return []
    monkeypatch.setattr(movies, '_build_fresh_trending_pool', offline)
    monkeypatch.setattr(movies, '_trigger_background_trending_refresh', lambda: None)
    hits, count = await movies.fetch_trending_page(kind=kind, genre='drama')
    assert count and hits and all(x.kind == kind and 'درام' in x.genres for x in hits)
    assert movies.parse_pro_search_query(f'{kind} درام').is_pure_filter


def test_premiere_range_combined_with_title_and_genre():
    plan = movies.parse_pro_search_query('سریال درام Dark ۲۰۱۰ تا ۲۰۲۰')
    assert (plan.kind, plan.genre, plan.title_query, plan.year_spec) == ('سریال', 'drama', 'dark', '2010-2020')
    assert movies.parse_pro_search_query('انیمه‌های قدیمی').year_spec == '1888-2009'
    assert movies.parse_pro_search_query('فیلم اکشن جدید').year_spec == f'2021-{datetime.now().year}'
    assert movies.matches_year_spec('۲۰۰۹–۲۰۲۵', year_spec='1888-2009')
    assert not movies.matches_year_spec('2009–2025', year_spec='2021-2026')
    assert movies.matches_year_spec('2020', year_spec=plan.year_spec)
    assert not movies.matches_year_spec('2021', year_spec=plan.year_spec)


def test_live_metadata_runtime_status_and_snapshot():
    anime, = movies.parse_jikan_anime({'data': [{'title': 'Example', 'episodes': 12,
        'duration': '24 min per ep', 'status': 'Finished Airing', 'score': 8.2}]})
    series, = movies.parse_tvmaze_popular([{'id': 40, 'name': 'Series', 'averageRuntime': 45, 'status': 'Running'}])
    restored = movies.TitleItem.from_cache_dict(anime.to_cache_dict())
    unknown = replace(anime, runtime_minutes=0, status='')
    candidates = [restored, series, unknown]
    assert movies.filter_titles(candidates, runtime='short', status='finished', min_rating=8) == [restored]
    assert movies.filter_titles(candidates, runtime='medium', status='ongoing') == [series]
    assert movies.filter_titles(candidates, runtime='short', status='ongoing') == []


def test_title_filter_can_use_missing_metadata_without_duplicate():
    partial = movies.TitleItem('tt_0903747', 'Breaking Bad', '', kind='سریال', imdb_id='tt0903747', year='2008')
    hits = movies.supplement_title_hits([partial], 'Breaking Bad')
    result = movies.filter_titles(hits, genre='crime', status='finished', year_spec='1888-2009')
    assert [it.imdb_id for it in result] == ['tt0903747']


async def test_mixed_feed_balances_first_page_and_suggestions(monkeypatch):
    live = movies.TitleItem('fresh', 'Fresh', 'تازه', year='2025')
    monkeypatch.setattr(movies, '_TRENDING_SWR_POOL', {'items': [live], 'updated_at': time.monotonic()})
    items, _ = await movies.fetch_trending_page(per_page=6)
    assert live in items
    assert {(it.kind, int(it.year[:4]) < 2010) for it in items} == {
        (kind, classic) for kind in ('فیلم', 'سریال', 'انیمه') for classic in (True, False)}
    assert all(int(it.year[:4]) < 2010 or int(it.year[:4]) >= 2021 for it in items)
    assert [target for _, target in movies.suggest_search_queries()] == [f'slug:{it.slug}' for it in items]

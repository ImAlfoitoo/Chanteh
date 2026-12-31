"""Official Trailers Hub: sparse seasons, multi-source keyless trailers, direct stream validation & deadline."""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.movies import handler, service, trailers


show = service.TitleItem("tvm_82", "Game of Thrones", "بازی تاج‌وتخت", kind="سریال", imdb_id="tt0944947", seasons=(1, 0, 3))
movie = service.TitleItem("tt_1375666", "Inception", "تلقین", kind="فیلم", year="2010", imdb_id="tt1375666")


def test_sparse_season_numbers_and_episode_trailer():
    assert service.parse_tvmaze_show_episodes([{"season": 1, "number": 1}, {"season": 3, "number": 3}]) == show.seasons
    assert not service.valid_selection(show, 2, 1)
    for label in ("S03E02", "Season 3 Episode 2", "3x02"):
        name = f"Game of Thrones | {label} | Preview (HBO)"
        assert trailers.matches_trailer(show, name, 3, 2)
        for args in [(), (3,), (3, 1), (1, 2)]:
            assert not trailers.matches_trailer(show, name, *args)


@pytest.mark.asyncio
async def test_multi_source_trailer_candidates_cinemeta_imdb_itunes(monkeypatch):
    async def fake_json(url, params=None, **_kw):
        if "itunes.apple.com" in url:
            return {
                "results": [{
                    "trackName": "Inception",
                    "releaseDate": "2010-07-16T07:00:00Z",
                    "previewUrl": "https://video-ssl.itunes.apple.com/inception-trailer.m4v",
                }]
            }
        if "cinemeta" in url:
            return {"meta": {"trailers": [{"source": "YoHD9XEInc0", "type": "Trailer"}]}}
        return None

    async def fake_html(url, **_kw):
        if "imdb.com/title/tt1375666" in url:
            return '<script type="application/ld+json">{"trailer":{"embedUrl":"https://www.imdb.com/video/imdb/vi2959588889/imdb/embed","name":"Official Trailer"}}</script>'
        return ""

    monkeypatch.setattr(service, "_fetch_json", fake_json)
    monkeypatch.setattr(service, "_fetch_html", fake_html)
    cands = await trailers.resolve_trailer_links(movie)
    providers_seen = {c.provider for c in cands}
    assert {"Apple iTunes Official", "Cinemeta / IMDb", "IMDb Official"} <= providers_seen
    itunes = next(c for c in cands if c.provider == "Apple iTunes Official")
    assert itunes.direct_url is True and itunes.url.endswith(".m4v")


@pytest.mark.asyncio
async def test_direct_trailer_rejects_html_payload(tmp_path, monkeypatch):
    response = MagicMock(status=200, headers={"Content-Type": "text/html"})
    response.content.iter_chunked.return_value.__aiter__.return_value = [b"<html>blocked</html>"]
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response

    @asynccontextmanager
    async def pool(*_args, **_kwargs):
        yield session, None

    monkeypatch.setattr(trailers, "http_session", pool)
    cand = trailers.TrailerCandidate("https://video-ssl.itunes.apple.com/t.m4v", "Inception", "Apple iTunes Official", direct_url=True)
    with pytest.raises(trailers.TrailerUnavailable):
        await trailers._download_direct(cand, tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_absolute_trailer_deadline(monkeypatch, tmp_path):
    monkeypatch.setattr(trailers, "TOTAL_SECONDS", 0.03)

    async def hang(*_args):
        await asyncio.sleep(2)

    monkeypatch.setattr(trailers, "_youtube_search", hang)
    monkeypatch.setattr(trailers, "resolve_trailer_links", AsyncMock(return_value=[]))
    with pytest.raises(trailers.TrailerUnavailable, match="deadline"):
        await trailers.fetch_trailer(show, tmp_path, season=3, episode=2)


def test_episode_card_keyboard_only_has_trailer_watched_and_back():
    kb = handler._episode_card_kb(show, 3, 2, watched=False)
    btns = [b for row in kb.inline_keyboard for b in row]
    assert [b.text for b in btns] == ["🎬 پیش‌نمایش / تریلر قسمت", "✅ دیدم", "🔙 بازگشت به فصل"]
    assert all(b.style is None and len(b.callback_data.encode()) <= 64 for b in btns)

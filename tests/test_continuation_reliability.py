"""Provider outages and large movie delivery: real HTTP contracts, isolated state."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlparse

from aiohttp import web
import pytest

from database import db
from modules.crypto import service as crypto
from modules.movies import handler, service as movies
from utils.cache import TTLCache


@pytest.fixture(autouse=True)
def clean_movie_state(monkeypatch):
    monkeypatch.setattr(movies, "_HTTP_TTL_CACHE", {})
    monkeypatch.setattr(movies, "_HOST_COOLDOWN_UNTIL", {})
    monkeypatch.setattr(movies, "_PROVIDER_FAILURES", {})
    monkeypatch.setattr(movies, "_FA_EN_TITLE_CACHE", TTLCache(21600, 500))


@pytest.mark.asyncio
async def test_crypto_recovers_via_kraken_when_spot_exchanges_and_coingecko_fail(monkeypatch):
    from modules.crypto import market
    crypto.clear_cache()
    async def request(url, params=None):
        return {"result": {"PAIR": {"c": ["10"]}}} if "kraken" in url else None
    monkeypatch.setattr(market, "request_json", request)
    try:
        assert (await crypto.get_quote("BTC", force=True)).source == "Kraken"
    finally:
        crypto.clear_cache()


@pytest.mark.asyncio
async def test_crypto_quotes_and_history_never_contact_binance(monkeypatch):
    import time
    from modules.crypto import market
    crypto.clear_cache()
    seen = []
    now = int(time.time() * 1000)
    async def request(url, params=None):
        assert "binance" not in url
        seen.append(url)
        if "tickers" in url:
            return {"data": [{"instId": "BTC-USDT", "last": "100"}, {"instId": "USDT-USD", "last": "1"}]}
        return {"data": [[str(now - n * 3600000), "1", "2", "3", str(n + 1)] for n in range(8)]} if "history-candles" in url else None
    monkeypatch.setattr(market, "request_json", request)
    await crypto.get_quote("BTC", force=True)
    history = await crypto.fetch_coin_history("BTC", force=True)
    assert history[1] == "OKX" and len(history[0]) == 8
    assert any("okx" in url for url in seen)
    crypto.clear_cache()


def test_broken_portals_excluded_from_default_rotation(monkeypatch):
    monkeypatch.delenv("MOVIES_PERSIAN_MIRRORS", raising=False)
    active = movies.get_persian_mirrors()
    assert all(urlparse(url).hostname not in movies.DISABLED_DEFAULT_PORTALS for url in active)
    # Both gated uncensored portals are excluded from the default rotation (paywall audit).
    assert "https://zarfilm.com" not in active
    assert "https://www.zarinfilm.com" not in active
    assert movies.get_persian_mirrors(censorship="censored") == movies.CENSORED_MIRRORS


@pytest.mark.asyncio
async def test_kitsu_search_requests_its_required_json_api_media_type(monkeypatch):
    fetch = AsyncMock(return_value={"data": [{"id": "11", "attributes": {"canonicalTitle": "Naruto"}}]})
    monkeypatch.setattr(movies, "_fetch_json", fetch)
    results = await movies.fetch_kitsu_anime("Naruto")
    assert results and results[0].title_en == "Naruto"
    assert fetch.await_args.kwargs["headers"]["Accept"] == "application/vnd.api+json"


def test_anime_portal_does_not_claim_unrelated_search_results():
    unrelated = {"title": "One Piece", "url": "https://aniplus.my/anime/one-piece", "mirror": "aniplus.my"}
    assert not movies._mirror_hit_matches_query(unrelated, "Naruto", prefer_anime=True)
    assert movies._mirror_hit_matches_query({**unrelated, "title": "Naruto"}, "Naruto", prefer_anime=True)
    assert movies.build_mirror_search_url("https://aniplus.my", "Naruto") == "https://aniplus.my/search?s=Naruto"


@pytest.mark.asyncio
async def test_cold_portal_timeout_does_not_disable_later_requests(monkeypatch):
    requests = []
    @asynccontextmanager
    async def timeout(url, *args, **kwargs):
        requests.append(url)
        raise asyncio.TimeoutError("cold connection")
        yield
    monkeypatch.setattr(movies, "http_session", timeout)
    assert await movies._fetch_html("https://portal.example.org") == ""
    assert await movies._fetch_html("https://portal.example.org/movie") == ""
    assert len(requests) == 2 and not movies.is_host_on_cooldown("https://portal.example.org")


@pytest.mark.asyncio
async def test_json_timeout_cannot_suppress_another_endpoint_on_the_same_host(monkeypatch):
    requests = []
    @asynccontextmanager
    async def timeout(url, *args, **kwargs):
        requests.append(url)
        raise asyncio.TimeoutError("slow trending endpoint")
        yield
    monkeypatch.setattr(movies, "http_session", timeout)
    assert await movies._fetch_json("https://api.example.org/trending") is None
    assert await movies._fetch_json("https://api.example.org/search") is None
    assert len(requests) == 2 and not movies.is_host_on_cooldown("https://api.example.org")


@pytest.mark.asyncio
async def test_empty_fast_search_does_not_poison_enrichment_cache(monkeypatch):
    monkeypatch.setattr(movies, "get_persian_mirrors", lambda **kwargs: ("https://portal.example.org",))
    fetch = AsyncMock(side_effect=["", "real page"])
    monkeypatch.setattr(movies, "_fetch_html", fetch)
    monkeypatch.setattr(movies, "parse_persian_search_results_html", lambda page, base: [
        {"title": "Interstellar", "url": base + "/Interstellar", "mirror": base},
    ])
    assert await movies.search_persian_mirrors("Interstellar", race_deadline_s=.1) == []
    results = await movies.search_persian_mirrors("Interstellar", race_deadline_s=3)
    assert results and fetch.await_count == 2


@pytest.mark.asyncio
async def test_excluded_gated_portal_cannot_cancel_the_remaining_fallbacks(monkeypatch):
    monkeypatch.setattr(movies, "get_persian_mirrors", lambda **kwargs: ("https://gate.example.org", "https://good.example.org"))
    async def fetch(url, **kwargs):
        assert "gate." not in url, "An excluded portal must not enter the race"
        await asyncio.sleep(.2)
        return "page"
    monkeypatch.setattr(movies, "_fetch_html", fetch)
    monkeypatch.setattr(movies, "parse_persian_search_results_html", lambda page, base: [
        {"title": "Interstellar", "url": base + "/Interstellar", "mirror": base},
    ])
    hits = await movies.search_persian_mirrors("Interstellar", exclude_hosts={"gate.example.org"}, race_deadline_s=.5)
    assert [row["mirror"] for row in hits] == ["https://good.example.org"]


@pytest.mark.asyncio
async def test_newly_discovered_gated_page_triggers_another_portal(monkeypatch):
    gated = movies.MediaSource("", page_url="https://gate.example.org/movie", censorship="uncensored")
    good = replace(gated, url="https://media.example.org/movie.mp4", page_url="https://good.example.org/movie")
    search = AsyncMock(side_effect=[{"title_en": "Interstellar", "sources": [gated]},
                                   {"title_en": "Interstellar", "sources": [good]}])
    monkeypatch.setattr(movies, "_search_and_parse_best_mirror", search)
    item = movies.TitleItem("fresh", "Interstellar", "میان‌ستاره‌ای", plot_fa="داستان فیلم")
    enriched = await movies.enrich_title(item, censorship="uncensored")
    assert any(source.url == good.url for source in enriched.sources)
    assert search.await_count == 2
    assert search.await_args.kwargs["exclude_hosts"] == {"gate.example.org"}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, {"error": {"code": "ratelimited"}}, {
    "query": {"pages": {"1": {"title": "میان‌ستاره‌ای (فیلم)", "extract": "داستان فیلم علمی تخیلی",
                               "langlinks": [{"lang": "en", "*": "Interstellar"}]}}}
}])
async def test_wikipedia_successes_and_misses_are_cached(monkeypatch, payload):
    fetch = AsyncMock(return_value=payload)
    monkeypatch.setattr(movies, "_fetch_json", fetch)
    first = await movies.fetch_wikipedia_fa("Interstellar")
    assert await movies.fetch_wikipedia_fa("Interstellar") == first
    assert fetch.await_count == 1
    assert bool(first[0]) == bool(payload and "query" in payload)


@pytest.mark.asyncio
async def test_wikipedia_timeout_preserves_real_existing_metadata(monkeypatch):
    cancelled = []
    async def slow(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    monkeypatch.setattr(movies, "_fetch_json", slow)
    monkeypatch.setattr(movies, "_translate_to_fa", AsyncMock(return_value="داستان ترجمه‌شده"))
    source = movies.MediaSource(url="https://media.example.org/movie.mp4", censorship="uncensored")
    item = movies.TitleItem("metadata", "Original title", "Original title", year="2024", plot_en="Real plot", sources=(source,))
    result = await asyncio.wait_for(movies.enrich_title(item, censorship="uncensored"), 1.9)
    assert result.title_en == "Original title" and result.year == "2024"
    assert result.sources == (replace(source, title_key=movies._title_cache_key(result)),)
    assert result.plot_fa == "داستان ترجمه‌شده" and cancelled == [True]
    assert "deadline" in movies.provider_failures()["fa.wikipedia.org"]["reason"]


@pytest.mark.asyncio
async def test_cancelled_wikipedia_langlink_cancels_both_requests(monkeypatch):
    cancelled = []
    async def slow(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    monkeypatch.setattr(movies, "_fetch_json", slow)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(movies.fetch_wikipedia_fa_langlink("نام یک فیلم"), .05)
    assert len(cancelled) == 2


@pytest.mark.asyncio
async def test_failed_wikipedia_langlink_does_not_invent_a_title(monkeypatch):
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(movies, "_fetch_json", fetch)
    assert await movies.fetch_wikipedia_fa_langlink("نامی پیدا نشده") == ("", "")
    assert await movies.fetch_wikipedia_fa_langlink("نامی پیدا نشده") == ("", "")
    assert fetch.await_count == 2  # one API request plus one REST request, no repeat on the cache hit


@pytest.fixture
async def movie_server(monkeypatch):
    head = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 500
    requests = []

    async def binary(request):
        requests.append(request.path)
        assert request.headers.get("Range") == "bytes=0-511"
        size = 1_234_567_891 if request.path == "/large" else 123_456_789
        headers = {"Content-Range": f"bytes 0-511/{size}"}
        if request.path == "/unknown":
            headers = {}
        return web.Response(body=head[:512], status=206, headers=headers, content_type="application/octet-stream")

    async def html_trap(request):
        return web.Response(body=b"<html>Bot Verification</html>" * 10, content_type="application/octet-stream")

    async def redirect(request):
        raise web.HTTPFound("http://192.168.1.1/private")

    app = web.Application()
    for path in ("/large", "/small", "/unknown"):
        app.router.add_get(path, binary)
    app.router.add_get("/trap", html_trap)
    app.router.add_get("/redirect", redirect)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    # Local test publisher only; private redirect destinations remain rejected.
    monkeypatch.setattr(movies, "is_public_http_url", lambda url, **kwargs: urlparse(url).hostname == "127.0.0.1")
    try:
        yield f"http://127.0.0.1:{port}", requests
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_movie_binary_probe_replaces_estimates_with_exact_content_range(movie_server):
    url, requests = movie_server
    source = movies.MediaSource(url + "/large", quality="1080p", size_bytes=42, size_label="wrong estimate")
    verified = await movies.verify_media_source(source)
    assert verified.size_bytes == 1_234_567_891 and verified.quality == "1080p"
    assert "wrong estimate" not in verified.label and verified.size_label in verified.label
    assert (await movies.verify_media_source(source)).size_bytes == verified.size_bytes
    assert requests == ["/large"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/trap", "/unknown", "/redirect"])
async def test_unverified_movie_files_never_get_a_verified_fallback_link(movie_server, path):
    url, _ = movie_server
    assert await movies.verify_media_source(movies.MediaSource(url + path)) is None
    assert movies.provider_failures()


@pytest.mark.asyncio
async def test_smaller_movie_preserves_episode_version_and_audio(monkeypatch):
    selected = movies.MediaSource("https://media.example.org/big", "1080p", movies.AUDIO_DUB,
                                  season=1, episode=2, censorship="uncensored", size_bytes=900_000_000)
    small = replace(selected, url="https://media.example.org/small", quality="480p", size_bytes=400_000_000)
    forbidden = [replace(small, url=small.url + suffix, **changes) for suffix, changes in (
        ("censored", {"censorship": "censored"}), ("sub", {"audio_tag": movies.AUDIO_SUB}),
        ("episode", {"episode": 3}), ("season", {"season": 2}),
    )]
    verifier = AsyncMock(side_effect=lambda s, **kwargs: s)
    monkeypatch.setattr(movies, "verify_media_source", verifier)
    item = movies.TitleItem("series", "Series", "سریال", kind="سریال", seasons=(4,), sources=(selected, *forbidden, small))
    result, status = await movies.resolve_delivery_fallback(item, selected, max_bytes=500_000_000)
    assert (result, status) == (small, "smaller")
    assert {call.args[0].url for call in verifier.await_args_list} == {selected.url, small.url}


@pytest.mark.asyncio
async def test_oversized_movie_fallback_card_has_exact_bytes_and_verified_direct_url(tmp_path, monkeypatch, movie_server):
    url, _ = movie_server
    original_path, original_force = db._path, db._force_local
    db.set_path(tmp_path / "movie-fallback.db")
    await db.init_db()
    try:
        source = movies.MediaSource(url + "/large", quality="1080p", censorship="uncensored", size_bytes=900_000_000)
        item = movies.TitleItem("large", "Large", "فیلم بزرگ", sources=(source,))
        message = SimpleNamespace(answer=AsyncMock())
        call = SimpleNamespace(message=message)
        await handler._offer_delivery_fallback(call, item, source, 0, 0, max_bytes=500_000_000)
        text = message.answer.await_args.args[0]
        buttons = [b for row in message.answer.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        assert "1,234,567,891" in text and "1080p" in text
        assert [b.url for b in buttons if b.url] == [source.url]
        assert all(b.style is None for b in buttons)
        assert await db.movie_watched_set(123, item.slug) == set()
    finally:
        db._path, db._force_local = original_path, original_force

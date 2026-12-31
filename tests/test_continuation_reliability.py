"""Provider outages and metadata resilience: keyless API contracts, isolated state."""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from modules.crypto import service as crypto
from modules.movies import service as movies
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


@pytest.mark.asyncio
async def test_kitsu_search_requests_its_required_json_api_media_type(monkeypatch):
    fetch = AsyncMock(return_value={"data": [{"id": "11", "attributes": {"canonicalTitle": "Naruto"}}]})
    monkeypatch.setattr(movies, "_fetch_json", fetch)
    results = await movies.fetch_kitsu_anime("Naruto")
    assert results and results[0].title_en == "Naruto"
    assert fetch.await_args.kwargs["headers"]["Accept"] == "application/vnd.api+json"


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
@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"error": {"code": "ratelimited"}},
        {
            "query": {
                "pages": {
                    "1": {
                        "title": "میان‌ستاره‌ای (فیلم)",
                        "extract": "داستان فیلم علمی تخیلی",
                        "langlinks": [{"lang": "en", "*": "Interstellar"}],
                    }
                }
            }
        },
    ],
)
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
    item = movies.TitleItem("metadata", "Original title", "Original title", year="2024", plot_en="Real plot")
    result = await asyncio.wait_for(movies.enrich_title(item), 1.9)
    assert result.title_en == "Original title" and result.year == "2024"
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
        await asyncio.wait_for(movies.fetch_wikipedia_fa_langlink("نام یک فیلم"), 0.05)
    assert len(cancelled) == 2


@pytest.mark.asyncio
async def test_failed_wikipedia_langlink_does_not_invent_a_title(monkeypatch):
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(movies, "_fetch_json", fetch)
    assert await movies.fetch_wikipedia_fa_langlink("نامی پیدا نشده") == ("", "")
    assert await movies.fetch_wikipedia_fa_langlink("نامی پیدا نشده") == ("", "")
    assert fetch.await_count == 2

import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.crypto import market, service, trader

pytestmark = pytest.mark.asyncio


def ticker(pair, **fields):
    return {"pair": pair, "market_type": "SPOT", "timestamp": str(int(time.time())),
            "last": "100", "percent_change_24": "-1.25", **fields}


async def test_bitstamp_fallback_preserves_direct_usd_and_source(monkeypatch):
    btc = ticker("BTC/USD")
    data = [btc, ticker("USDT/USD", last="0.98"), ticker("ETH/USDT"),
            ticker("SOL/USD", market_type="PERPETUAL"), ticker("ADA/USD", market="ADA/EUR")]

    async def request(url, params=None):
        return data if url == "https://www.bitstamp.net/api/v2/ticker/" else None

    monkeypatch.setattr(market, "request_json", request)
    rows = await market.MarketFeed().crypto()
    assert [(r["code"], r["price"]) for r in rows] == [("BTC", 100), ("USDT", 0.98)]
    assert rows[0]["source_timestamp"] == btc["timestamp"]
    assert rows[0]["updated_at"] == market.timestamp(btc["timestamp"])
    assert rows[0]["change_24h"] == -1.25
    assert all(r["source"] == "Bitstamp" and r["native_currency"] == "USD" for r in rows)


@pytest.mark.parametrize("bad", [{"last": "NaN"}, {"last": True}, {"last": 0}, {"timestamp": None},
                                 {"timestamp": "bad"}, {"timestamp": "1000000000"}, {"timestamp": "9999999999"}])
async def test_bitstamp_requires_valid_bridge(bad):
    request = AsyncMock(return_value=[ticker("BTC/USD"), ticker("USDT/USD", **bad)])
    assert await trader.quotes(request, service.COINS, "Bitstamp") == []


async def test_bitstamp_history_matches_quote_currency_and_range():
    now = int(time.time())
    data = {"pair": "BTC/USD", "ohlc": [
        {"timestamp": str(now - 3600), "close": "43210.5"},
        {"timestamp": str(now), "close": "NaN"},
        {"timestamp": str(now - 8 * 86400), "close": "25"},
    ]}
    request = AsyncMock(return_value={"data": data})
    assert await trader.history(request, "BTC", "bitcoin", 7, "Bitstamp") == [[(now - 3600) * 1000, 43210.5]]
    request.assert_awaited_once_with("https://www.bitstamp.net/api/v2/ohlc/btcusd/", {"step": "3600", "limit": "168"})
    data["pair"] = "BTC/EUR"
    assert await trader.history(request, "BTC", "bitcoin", 7, "Bitstamp") == []


async def test_gold_api_preserves_utc_and_rejects_bad_responses(monkeypatch):
    response = MagicMock(status=200)
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response

    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield session, None

    monkeypatch.setattr(service, "http_session", transport)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    valid = {"currency": "USD", "symbol": "XAU", "price": 3100, "updatedAt": stamp}
    response.json = AsyncMock(return_value=valid)
    assert await service._fetch_gold_api_spot("XAU") == (3100, stamp)
    for bad in ({"currency": "EUR"}, {"symbol": "XAG"}, {"price": "inf"}, {"price": False},
                {"updatedAt": None}, {"updatedAt": stamp[:-1]}, {"updatedAt": "2020-01-01T00:00:00Z"},
                {"updatedAt": "2099-01-01T00:00:00Z"}):
        response.json.return_value = valid | bad
        assert await service._fetch_gold_api_spot("XAU") is None
    response.json.side_effect = TimeoutError
    assert await service._fetch_gold_api_spot("XAU") is None
    response.status = 429
    response.json.reset_mock()
    assert await service._fetch_gold_api_spot("XAU") is None
    response.json.assert_not_awaited()

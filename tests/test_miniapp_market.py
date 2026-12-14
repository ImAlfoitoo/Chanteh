"""Market units, real publisher times, outage semantics and shared HTTP cache."""
import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

import main
from core import handlers
from miniapp.launch import miniapp_url
from modules.crypto import handler, market


@pytest.fixture(autouse=True)
def isolated_shared_feed(monkeypatch):
    monkeypatch.setattr(market, "_SHARED_FEED", market.MarketFeed())


@pytest.mark.parametrize("value", ["", "http://example.com/miniapp", "https://localhost/miniapp", "https://127.0.0.1/miniapp",
    "https://user:pass@example.com", "https://example.com:bad", "https://example.com:99999", "https://bad_host.com",
    "https://example.com\n/miniapp", "https://example.com\\@evil.com", "https://.com", "javascript:alert(1)"])
def test_reject_invalid_telegram_launch_urls(value):
    assert miniapp_url(value) is None


def test_https_url_is_normalized():
    url = "https://actual-tunnel.trycloudflare.com"
    assert miniapp_url(url) == url + "/miniapp"


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["private", "group", "supergroup"])
async def test_start_sites(monkeypatch, chat_type):
    monkeypatch.setattr(handlers.db, "get_official_channel", AsyncMock(return_value={}))
    message = SimpleNamespace(chat=SimpleNamespace(type=chat_type), text="/start", answer=AsyncMock())
    await handlers.cmd_start(message, AsyncMock())
    urls = ["https://chanteh.pages.dev/", "https://chanteh-prices.pages.dev/"]
    markup = message.answer.await_args.kwargs["reply_markup"]
    if chat_type == "private":
        assert [len(row) for row in message.answer.await_args_list[0].kwargs["reply_markup"].keyboard] == [2, 2]
        assert [button.web_app.url for button in markup.inline_keyboard[1]] == urls
    else:
        assert [len(row) for row in markup.inline_keyboard] == [2, 2]
        assert all(button.web_app is None for row in markup.inline_keyboard for button in row)
        assert all(f'href="{url}"' in message.answer.await_args.args[0] for url in urls)
    assert all(button.style is None for row in markup.inline_keyboard for button in row)


@pytest.mark.asyncio
async def test_legacy_help_keeps_real_chat_actions():
    message = SimpleNamespace(answer=AsyncMock())
    call = SimpleNamespace(answer=AsyncMock(), message=message)
    await handler.cb_miniapp_help(call)
    text = message.answer.await_args.args[0]
    assert "100 دلار به تومان" in text and "هنوز فعال نیست" not in text
    assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][1].url == "https://chanteh-prices.pages.dev/"
    assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "cr:prices"


@pytest.mark.asyncio
async def test_iran_mirror_fallback_converts_rials_and_preserves_publication(monkeypatch):
    provider = AsyncMock(side_effect=[None, {"current": {
        "price_dollar_rl": {"p": "1,234,500", "ts": "2026-12-10 12:34:56", "dp": "1.2", "dt": "low"},
        "geram18": {"p": "111,000,000", "ts": "2026-12-09 00:00:00"},
        "sekee": {"p": "1,111,000,000"},
    }}])
    monkeypatch.setattr(market, "request_json", provider)
    rows = {q["code"]: q for q in await market.MarketFeed().iran()}
    assert rows["USD"]["price"] == 123450
    assert rows["GOLD18"]["price"] == 11100000
    assert rows["EMAMI"]["price"] == 111100000
    assert rows["USD"]["updated_at"] == "2026-12-10T12:34:56+03:30"
    assert rows["USD"]["change_24h"] == -1.2
    assert rows["EMAMI"]["updated_at"] is None
    assert "call2.tgju.org" in provider.await_args.args[0]


@pytest.mark.asyncio
async def test_tether_nobitex_timestamp_and_wallex_unit(monkeypatch):
    provider = AsyncMock(return_value={"lastTradePrice": "1234500", "lastUpdate": 1796996124717})
    monkeypatch.setattr(market, "request_json", provider)
    q = await market.MarketFeed().tether()
    assert q["price"] == 123450 and q["updated_at"].startswith("2026-12-11T")
    provider.side_effect = [None, {"result": {"symbols": {"USDTTMN": {"stats": {"lastPrice": "123456"}, "createdAt": "2020-01-01T00:00:00Z"}}}}]
    q = await market.MarketFeed().tether()
    assert q["price"] == 123456 and q["source"] == "Wallex" and q["updated_at"] is None


@pytest.mark.asyncio
async def test_crypto_usdt_pairs_use_fetched_peg_and_rolling_open(monkeypatch):
    async def provider(url, params=None):
        if "coingecko" in url:
            return None
        if "okx" in url:
            return {"data": [{"instId": "USDT-USD", "last": "0.98", "open24h": "0.97", "ts": "1796996124717"},
                             {"instId": "BTC-USDT", "last": "100", "open24h": "90", "ts": "1796996124717"}]}
        return None
    monkeypatch.setattr(market, "request_json", provider)
    coins = {q["code"]: q for q in await market.MarketFeed().crypto()}
    assert coins["BTC"]["price"] == 98
    assert coins["BTC"]["change_24h"] == pytest.approx((98 / (90 * .97) - 1) * 100)
    assert coins["USDT"]["price"] == .98


@pytest.mark.asyncio
async def test_kraken_does_not_mislabel_todays_open_as_24h_change(monkeypatch):
    async def provider(url, params=None):
        return {"result": {"PAIR": {"c": ["100"], "o": "50"}}} if "kraken" in url else None
    monkeypatch.setattr(market, "request_json", provider)
    coins = await market.MarketFeed().crypto()
    assert coins and all(q["change_24h"] is None for q in coins)


async def prepare_snapshot(monkeypatch, feed):
    iran = [market.quote(code, label, price, "TGJU", updated="2026-12-10 00:00:00", tehran=True)
            for code, label, price in (("USD", "دلار", 120000), ("GOLD18", "طلا", 10000000), ("EMAMI", "سکه", 110000000))]
    tether = market.quote("USDT", "تتر", 130000, "Nobitex", updated=1796996124717)
    coins = [market.quote("BTC", "بیت‌کوین", 200, "fixture", change=-5, sparkline=[]),
             market.quote("USDT", "تتر", .98, "fixture", change=-.01, sparkline=[])]
    for name, result in (("iran", iran), ("tether", tether), ("crypto", coins), ("sentiment", {"value": None})):
        async def load(value=result):
            return copy.deepcopy(value)
        monkeypatch.setattr(feed, name, AsyncMock(side_effect=load))
    return iran, tether, coins


@pytest.mark.asyncio
async def test_snapshot_units_cache_coalescing_and_cancelled_waiter(monkeypatch):
    feed = market.MarketFeed()
    await prepare_snapshot(monkeypatch, feed)
    gate = asyncio.Event()
    original = feed.crypto.side_effect
    async def delayed():
        await gate.wait()
        return await original()
    feed.crypto.side_effect = delayed
    cancelled = asyncio.create_task(feed.snapshot())
    other = asyncio.create_task(feed.snapshot())
    await asyncio.sleep(0)
    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    gate.set()
    first = await other
    assert feed.crypto.await_count == 1
    btc = next(q for q in first["coins"] if q["code"] == "BTC")
    assert btc["price_toman"] == 200 / .98 * 130000
    assert btc["price_irr"] == btc["price_toman"] * 10
    assert first["market"] == {"direction": "down", "advancing": 0, "declining": 1, "sample_size": 1}
    cached = await feed.snapshot()
    assert cached["fetched_at"] == first["fetched_at"] and feed.crypto.await_count == 1
    first["coins"].clear()
    assert (await feed.snapshot())["coins"]  # caller mutations cannot corrupt the cache


@pytest.mark.asyncio
async def test_outage_stale_quotes_keep_original_time_and_expire(monkeypatch):
    feed = market.MarketFeed()
    await prepare_snapshot(monkeypatch, feed)
    first = await feed.snapshot()
    for name, result in (("iran", []), ("tether", None), ("crypto", []), ("sentiment", {"value": None})):
        monkeypatch.setattr(feed, name, AsyncMock(return_value=result))
    saved = feed.cache["snapshot"][1]
    feed.cache["snapshot"] = (time.monotonic() - 60, saved)
    outage = await feed.snapshot()
    assert outage["status"] == "partial" and all(q["stale"] for q in outage["everyday"] + outage["coins"])
    assert outage["everyday"][0]["updated_at"] == first["everyday"][0]["updated_at"]
    assert outage["everyday"][0]["fetched_at"] == first["everyday"][0]["fetched_at"]
    saved = feed.cache["snapshot"][1]
    for q in saved["everyday"] + saved["coins"]:
        q["fetched_at"] = "2020-01-01T00:00:00+00:00"
    feed.cache["snapshot"] = (time.monotonic() - 60, saved)
    expired = await feed.snapshot()
    assert expired["status"] == "unavailable" and expired["everyday"] == expired["coins"] == []


@pytest.mark.asyncio
async def test_history_uses_same_timestamp_peg_candles_and_stays_on_price_source(monkeypatch):
    now = int(time.time() * 1000)
    async def provider(url, params=None):
        if "okx" in url:
            if "tickers" in url:
                return {"data": [{"instId": "USDT-USD", "last": ".98"}, {"instId": "BTC-USDT", "last": "100"}]}
            if params["instId"] == "USDT-USD":
                return {"data": [[str(now), "0", "0", "0", ".98"], [str(now - 3600000), "0", "0", "0", ".97"]]}
            return {"data": [[str(now), "0", "0", "0", "90"], [str(now - 3600000), "0", "0", "0", "100"],
                             [str(now - 86400000 * 40), "0", "0", "0", "1"], [str(now - 5000), "0", "0", "0", "NaN"]]}
        return None
    monkeypatch.setattr(market, "request_json", provider)
    result = await market.MarketFeed().history("BTC", 7)
    assert result["source"] == "OKX" and result["currency"] == "USD"
    assert result["points"] == [[now - 3600000, 97], [now, 88.2]]


@pytest.mark.asyncio
async def test_malformed_history_provider_does_not_prevent_valid_fallback(monkeypatch):
    now = int(time.time() * 1000)
    async def provider(url, params=None):
        if "kraken" in url:
            raise ValueError("malformed publisher payload")
        if "coins/markets" in url:
            return [{"id": "bitcoin", "current_price": 90}]
        return {"prices": [[now - 3600000, 100], [now, 90]]} if "market_chart" in url else None
    monkeypatch.setattr(market, "request_json", provider)
    result = await market.MarketFeed().history("BTC", 1)
    assert result["source"] == "CoinGecko" and result["points"] == [[now - 3600000, 100], [now, 90]]


@pytest.mark.asyncio
async def test_malformed_history_payloads_return_unavailable(monkeypatch):
    monkeypatch.setattr(market, "request_json", AsyncMock(return_value={"data": None, "result": [], "prices": None}))
    result = await market.MarketFeed().history("BTC", 1)
    assert result["status"] == "unavailable" and result["points"] == []


@pytest.mark.asyncio
async def test_http_shell_assets_outage_json_and_history_validation(monkeypatch):
    monkeypatch.setattr(market, "request_json", AsyncMock(return_value=None))
    runner, port = await main.start_health_server(0, "127.0.0.1")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/miniapp") as response:
                assert response.status == 200 and response.content_type == "text/html"
                assert 'lang="fa" dir="rtl"' in await response.text()
                assert "script-src 'self' https://telegram.org" in response.headers["Content-Security-Policy"]
                policy = response.headers["Content-Security-Policy"]
                assert "'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU='" in policy
                assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
            async with session.get(f"http://127.0.0.1:{port}/miniapp/assets/market/index.js") as response:
                assert response.status == 200
            async with session.get(f"http://127.0.0.1:{port}/api/market") as response:
                data = await response.json()
                assert response.status == 200 and data["status"] == "unavailable"
                assert not data["coins"] and not data["everyday"]
            async with session.get(f"http://127.0.0.1:{port}/api/market/history?symbol=EVIL&days=365") as response:
                assert response.status == 400 and "error" in await response.json()
            async with session.get(f"http://127.0.0.1:{port}/api/market/history?symbol=BTC&days=1") as response:
                data = await response.json()
                assert response.status == 200 and data["status"] == "unavailable" and data["points"] == []
    finally:
        await runner.cleanup()


def test_nonfinite_prices_are_rejected():
    for value in ("NaN", "Infinity", "-Infinity", "0", "-1", None):
        assert market.number(value, positive=True) is None


@pytest.mark.asyncio
async def test_partial_primary_never_mixes_other_exchange_prices_or_charts(monkeypatch):
    now = int(time.time() * 1000)
    seen = []
    async def provider(url, params=None):
        seen.append(url)
        if "tickers" in url:
            return {"data": [{"instId": "USDT-USD", "last": ".98"}, {"instId": "BTC-USDT", "last": "100"}]}
        return None
    monkeypatch.setattr(market, "request_json", provider)
    feed = market.MarketFeed()
    coins = await feed.crypto()
    assert {row["source"] for row in coins} == {"OKX"}
    assert {row["code"] for row in coins} == {"BTC", "USDT"}
    result = await feed.history("BTC", 7)
    assert result["status"] == "unavailable" and result["source"] == "OKX"
    assert all("okx" in url for url in seen)
    changed = await feed.history("BTC", 7, source="Kraken")
    assert changed["status"] == "source_changed" and changed["points"] == []


@pytest.mark.asyncio
async def test_source_change_does_not_fill_missing_coins_from_saved_previous_exchange(monkeypatch):
    feed = market.MarketFeed()
    await prepare_snapshot(monkeypatch, feed)
    await feed.snapshot()
    saved = feed.cache["snapshot"][1]
    feed.cache["snapshot"] = (time.monotonic() - 60, saved)
    coin = market.quote("BTC", "بیت‌کوین", 90, "OKX", currency="USD", sparkline=[])
    monkeypatch.setattr(feed, "crypto", AsyncMock(return_value=[coin]))
    snapshot = await feed.snapshot()
    assert [row["code"] for row in snapshot["coins"]] == ["BTC"]
    assert snapshot["trader_source"] == "OKX"


def test_instant_converter_cash_gold_and_coin_pairs_share_one_snapshot():
    local = [market.quote(code, code, price, "TGJU", updated="2026-12-10T12:34:56+03:30", currency="TOMAN")
             for code, price in (("USD", 120000), ("GOLD18", 12000000), ("USDT", 125000))]
    coins = [market.quote(code, code, price, "OKX", currency="USD") for code, price in (("BTC", 98000), ("ETH", 4900), ("USDT", .98))]
    data = {"everyday": local, "coins": coins}
    assert market.convert_snapshot(data, 100, "USD", "TOMAN")["result"] == 12000000
    assert market.convert_snapshot(data, 1, "GOLD18", "USDT")["result"] == 96
    assert market.convert_snapshot(data, 96, "USDT", "GOLD18")["result"] == 1
    assert market.convert_snapshot(data, 2, "BTC", "ETH")["result"] == 40
    assert market.convert_snapshot({"everyday": [], "coins": coins}, 2, "BTC", "ETH")["result"] == 40
    assert market.convert_snapshot({"everyday": [], "coins": coins}, 100, "USD", "TOMAN") is None
    assert market.convert_snapshot(data, float("inf"), "BTC", "ETH") is None
    coins[0]["stale"] = True
    assert market.convert_snapshot(data, 2, "BTC", "ETH") is None

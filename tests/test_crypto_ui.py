"""Crypto routing and publisher timestamps; all HTTP/UI transports are isolated."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.crypto import handler, service, market


@pytest.fixture(autouse=True)
def clean_crypto_cache():
    service.clear_cache()
    yield
    service.clear_cache()


@pytest.mark.asyncio
async def test_spot_and_history_share_primary_okx_without_racing_other_exchanges(monkeypatch):
    import time
    seen = []
    now = int(time.time() * 1000)
    async def request(url, params=None):
        assert "binance" not in url.lower()
        seen.append(url)
        if "tickers" in url:
            return {"data": [{"instId": "BTC-USDT", "last": "100", "open24h": "90"}, {"instId": "USDT-USD", "last": ".98", "open24h": ".97"}]}
        if "history-candles" in url:
            return {"data": [[str(now - i * 3600000), "0", "0", "0", ".98" if params["instId"] == "USDT-USD" else str(100 + i)] for i in range(8)]}
        return None
    monkeypatch.setattr(market, "request_json", request)
    quote = await service.get_quote("BTC", force=True)
    history = await service.fetch_coin_history("BTC", force=True)
    assert quote.price_usd == 98 and quote.source == history[1] == "OKX"
    assert any("okx.com" in url for url in seen)
    assert not any("kucoin" in url or "kraken" in url or "coingecko" in url for url in seen)


@pytest.mark.asyncio
async def test_spot_recovers_through_kraken_when_first_routes_are_unavailable(monkeypatch):
    async def request(url, params=None):
        return {"result": {"PAIR": {"c": ["100"]}}} if "kraken" in url else None
    monkeypatch.setattr(market, "request_json", request)
    assert (await service.get_quote("BTC", force=True)).source == "Kraken"


@pytest.mark.asyncio
async def test_tgju_preserves_full_publisher_times_in_metals_overview_and_conversion(monkeypatch):
    gold_time = "2026-12-08 15:21:09+03:30"
    fx_time = "2026-12-10 09:17:02+03:30"
    monkeypatch.setattr(service, "_fetch_tgju_live", AsyncMock(return_value={
        "geram18": {"p": "110000000", "ts": gold_time},
        "price_dollar_rl": {"p": "1120000", "ts": fx_time},
        "sekee": {"p": "1180000000"},
    }))
    monkeypatch.setattr(service, "_fetch_gold_api_spot", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_fetch_yahoo_commodity", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "fetch_usdt_toman", AsyncMock(return_value=None))
    snap = await service.get_metals_and_gold(force=True)
    assert snap.items["GOLD18"].timestamp == gold_time
    assert snap.items["USD_IRT"].timestamp == fx_time
    for text in (service.format_metals(snap), service.format_overview([], snap=snap, dollar_toman=snap.dollar_toman)):
        assert gold_time in text and fx_time in text
        assert "زمان توسط منبع اعلام نشده" in text
    monkeypatch.setattr(service, "get_metals_and_gold", AsyncMock(return_value=snap))
    feed = market.shared_feed()
    monkeypatch.setattr(feed, "snapshot", AsyncMock(return_value={"fetched_at": snap.fetched_at, "coins": [], "everyday": [
        market.quote("GOLD18", "گرم طلا", snap.items["GOLD18"].price, "TGJU", updated=gold_time, tehran=True, currency="TOMAN")]}))
    converted = await service.convert_from_units(1, "GOLD18", "گرم طلا", "TOMAN", "تومان")
    assert gold_time.replace(" ", "T") in service.format_conversion(converted)


@pytest.mark.asyncio
async def test_metals_handler_displays_actual_update_date_not_fetch_time(monkeypatch):
    stamp = "2026-12-08 00:00:00"
    snap = service.MetalsSnapshot(
        {"GOLD18": service.MetalQuote("GOLD18", "طلا", 100, "TOMAN", source="TGJU", timestamp=stamp)},
        None, None, "2026-12-11T13:00:00+00:00",
    )
    monkeypatch.setattr(service, "get_metals_and_gold", AsyncMock(return_value=snap))
    message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    await handler.show_metals(message)
    text = message.answer.await_args.args[0].translate({ord(c): None for c in "\u2066\u2067\u2068\u2069"})
    assert stamp in text and snap.fetched_at in text
    assert "آخرین به‌روزرسانی TGJU" in text
    markup = message.answer.await_args.kwargs["reply_markup"]
    assert all(button.style is None for row in markup.inline_keyboard for button in row)


@pytest.mark.asyncio
async def test_instant_calculator_callback_has_examples_and_neutral_controls():
    message = SimpleNamespace(answer=AsyncMock())
    await handler.cb_calculator(SimpleNamespace(answer=AsyncMock(), message=message))
    assert "حسابگر فوری" in message.answer.await_args.args[0]
    markup = message.answer.await_args.kwargs["reply_markup"]
    assert {button.callback_data for row in markup.inline_keyboard for button in row} == {"cr:calc:usd", "cr:calc:gold", "cr:calc:coins"}
    assert all(button.style is None for row in markup.inline_keyboard for button in row)


@pytest.mark.asyncio
async def test_chat_and_web_calculator_use_identical_coin_ratio(monkeypatch):
    import time
    snapshot = {"fetched_at": market.iso_now(), "everyday": [], "coins": [
        market.quote("BTC", "بیت‌کوین", 98000, "OKX", currency="USD"),
        market.quote("ETH", "اتریوم", 4900, "OKX", currency="USD")]}
    monkeypatch.setattr(market.shared_feed(), "snapshot", AsyncMock(return_value=snapshot))
    result = await service.convert_value("2 BTC به ETH")
    assert result.result == market.convert_snapshot(snapshot, 2, "BTC", "ETH")["result"] == 40
    assert "OKX" in result.sources

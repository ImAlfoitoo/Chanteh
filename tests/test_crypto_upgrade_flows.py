"""Focused coverage for the unified market race and the compact crypto entry card."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.crypto import handler, market


class State:
    def __init__(self):
        self.data = {}

    async def clear(self):
        self.data.clear()

    async def set_state(self, value):
        self.data["state"] = value

    async def update_data(self, **values):
        self.data.update(values)

    async def get_data(self):
        return dict(self.data)


@pytest.mark.asyncio
async def test_crypto_race_chooses_first_complete_valid_provider(monkeypatch):
    feed = market.MarketFeed()
    monkeypatch.setattr(market.trader, "SOURCES", ("OKX", "CoinGecko"))

    async def quotes(_request, _coins, source):
        if source == "OKX":
            await asyncio.sleep(0.15)
            return [market.quote("BTC", "بیت‌کوین", 100, "OKX")]
        return [
            market.quote("BTC", "بیت‌کوین", 101, "CoinGecko"),
            market.quote("USDT", "تتر", 1, "CoinGecko"),
        ]

    monkeypatch.setattr(market.trader, "quotes", quotes)
    rows = await feed.crypto(force=True)
    assert {row["code"] for row in rows} == {"BTC", "USDT"}
    assert {row["source"] for row in rows} == {"CoinGecko"}


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["private", "group", "supergroup"])
async def test_crypto_entry_keeps_three_actions_and_site(chat_type):
    message = SimpleNamespace(
        chat=SimpleNamespace(type=chat_type),
        from_user=SimpleNamespace(id=7),
        answer=AsyncMock(),
    )
    state = State()
    await handler.open_tool(message, state)
    if chat_type == "private":
        assert message.answer.await_count == 2
        card_call = message.answer.await_args_list[0]
        nav_call = message.answer.await_args_list[1]
        assert nav_call.kwargs["reply_markup"].keyboard
    else:
        assert message.answer.await_count == 1
        card_call = message.answer.await_args_list[0]
    markup = card_call.kwargs["reply_markup"]
    site = markup.inline_keyboard[0][0]
    if chat_type == "private":
        assert site.web_app.url == "https://chanteh-prices.pages.dev/"
    else:
        assert site.url == "https://chanteh-prices.pages.dev/" and site.web_app is None
    texts = [button.text for row in markup.inline_keyboard[1:] for button in row]
    assert texts == [handler.BTN_STATUS, handler.BTN_PRICES, handler.BTN_CALCULATOR]
    assert all(button.style is None for row in markup.inline_keyboard for button in row)
    assert "ارز دیجیتال" in card_call.args[0]


def test_quote_card_exposes_optional_chart_action():
    callbacks = [
        button.callback_data
        for row in handler.quote_inline_kb("BTC").inline_keyboard
        for button in row
    ]
    assert "cr:chart:BTC" in callbacks

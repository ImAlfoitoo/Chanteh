"""One exchange per snapshot and chart; public OKX first, whole-source fallbacks.

USDT pairs use a fetched USDT/USD rate. Historical conversion uses the peg candle
at the same timestamp, never today's peg applied to yesterday's prices.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

Request = Callable[..., Awaitable[object]]
SOURCES = ("OKX", "Kraken", "CoinGecko")


def number(value, *, positive=False):
    import math
    try:
        value = float(value)
        return value if math.isfinite(value) and (not positive or value > 0) else None
    except (TypeError, ValueError):
        return None


async def quotes(request: Request, coins: dict, source: str) -> list[dict]:
    """A partial exchange listing is left partial; missing coins are never mixed in."""
    from modules.crypto.market import quote
    if source == "OKX":
        data = await request("https://www.okx.com/api/v5/market/tickers", {"instType": "SPOT"})
        rows = {row.get("instId"): row for row in (data.get("data") or []) if isinstance(row, dict)} if isinstance(data, dict) else {}
        peg = rows.get("USDT-USD", {})
        factor, previous_peg = number(peg.get("last"), positive=True), number(peg.get("open24h"), positive=True)
        if not factor:
            return []
        result = []
        for symbol, (name, *_) in coins.items():
            row = peg if symbol == "USDT" else rows.get(f"{symbol}-USDT", {})
            last, opening = number(row.get("last"), positive=True), number(row.get("open24h"), positive=True)
            if not last:
                continue
            price = last if symbol == "USDT" else last * factor
            previous = opening if symbol == "USDT" else opening * previous_peg if opening and previous_peg else None
            result.append(quote(symbol, name, price, source, updated=row.get("ts"),
                change=(price / previous - 1) * 100 if previous else None,
                currency="USD", native_price=last, native_currency="USD" if symbol == "USDT" else "USDT",
                usdt_usd=factor, peg_updated_at=peg.get("ts"), sparkline=[], sparkline_currency="USD"))
        return result if any(row["code"] != "USDT" for row in result) else []
    if source == "Kraken":
        pairs = {symbol: {"BTC": "XBTUSD", "USDT": "USDTZUSD"}.get(symbol, f"{symbol}USD") for symbol in coins if symbol != "BNB"}
        semaphore = asyncio.Semaphore(4)
        async def one(symbol, pair):
            async with semaphore:
                data = await request("https://api.kraken.com/0/public/Ticker", {"pair": pair})
            rows = data.get("result") if isinstance(data, dict) else None
            row = next(iter(rows.values()), {}) if isinstance(rows, dict) else {}
            price = number((row.get("c") or [None])[0], positive=True)
            # Kraken's `o` is today's open, not a rolling 24-hour observation.
            return quote(symbol, coins[symbol][0], price, source, currency="USD", sparkline=[], sparkline_currency="USD") if price else None
        return [row for row in await asyncio.gather(*(one(s, p) for s, p in pairs.items())) if row]
    ids = {meta[1]: symbol for symbol, meta in coins.items()}
    data = await request("https://api.coingecko.com/api/v3/coins/markets", {
        "vs_currency": "usd", "ids": ",".join(ids), "sparkline": "true", "per_page": "50"})
    result = []
    for row in data if isinstance(data, list) else []:
        symbol = ids.get(row.get("id")) if isinstance(row, dict) else None
        price = number(row.get("current_price"), positive=True) if symbol else None
        if price:
            result.append(quote(symbol, coins[symbol][0], price, source, updated=row.get("last_updated"),
                change=row.get("price_change_percentage_24h"), currency="USD",
                sparkline=[p for v in (row.get("sparkline_in_7d") or {}).get("price", []) if (p := number(v, positive=True))], sparkline_currency="USD"))
    return result


async def history(request: Request, symbol: str, coin_id: str, days: int, source: str) -> list:
    """Return USD observations from exactly the requested exchange, or no chart."""
    now = int(time.time())
    if source == "OKX":
        bar = {1: "15m", 7: "1H", 30: "1D", 365: "1W"}[days]
        async def candles(pair):
            data = await request("https://www.okx.com/api/v5/market/history-candles", {"instId": pair, "bar": bar, "limit": "200"})
            rows = data.get("data") if isinstance(data, dict) else None
            return {int(stamp): price for row in rows if isinstance(row, list) and len(row) > 4
                    and (stamp := number(row[0], positive=True)) and (price := number(row[4], positive=True))} if isinstance(rows, list) else {}
        if symbol == "USDT":
            return list((await candles("USDT-USD")).items())
        native, peg = await asyncio.gather(candles(f"{symbol}-USDT"), candles("USDT-USD"))
        return [[stamp, price * peg[stamp]] for stamp, price in native.items() if stamp in peg]
    if source == "Kraken":
        pair = {"BTC": "XBTUSD", "USDT": "USDTZUSD"}.get(symbol, f"{symbol}USD")
        data = await request("https://api.kraken.com/0/public/OHLC", {
            "pair": pair, "interval": str({1: 15, 7: 60, 30: 1440, 365: 10080}[days]), "since": str(now - days * 86400)})
        result = data.get("result") if isinstance(data, dict) else None
        rows = next((r for key, r in result.items() if key != "last"), []) if isinstance(result, dict) else []
        return [[stamp * 1000, row[4]] for row in rows if isinstance(row, list) and len(row) > 4
                and (stamp := number(row[0], positive=True))] if isinstance(rows, list) else []
    if source == "CoinGecko":
        data = await request(f"https://api.coingecko.com/api/v3/coins/{coin_id}/market_chart", {"vs_currency": "usd", "days": str(days)})
        return (data.get("prices") or []) if isinstance(data, dict) else []
    return []

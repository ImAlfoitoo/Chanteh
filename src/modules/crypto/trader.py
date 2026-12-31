"""One exchange per snapshot and chart; public OKX first, whole-source fallbacks.

USDT pairs use a fetched USDT/USD rate. Historical conversion uses the peg candle
at the same timestamp, never today's peg applied to yesterday's prices.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

Request = Callable[..., Awaitable[object]]
SOURCES = ("OKX", "Kraken", "Bitstamp", "CoinGecko", "KuCoin", "Bybit")


def number(value, *, positive=False):
    import math
    try:
        value = float(value)
        return value if math.isfinite(value) and (not positive or value > 0) else None
    except (TypeError, ValueError, OverflowError):
        return None


async def quotes(request: Request, coins: dict, source: str) -> list[dict]:
    """Return one internally consistent USD snapshot from one public provider."""
    from modules.crypto.market import quote
    if source == "Bitstamp":
        data = await request("https://www.bitstamp.net/api/v2/ticker/")
        if not isinstance(data, list):
            return []
        # The bulk feed also contains derivatives and non-USD markets.
        rows = {r["pair"]: r for r in data if isinstance(r, dict) and r.get("market_type") == "SPOT"
                and isinstance(r.get("pair"), str) and r.get("market", r["pair"]) == r["pair"]}
        now = time.time()
        result = []
        for symbol, (name, *_) in coins.items():
            row = rows.get(f"{symbol}/USD", {})
            stamp = str(row.get("timestamp"))
            if len(stamp) != 10 or not stamp.isascii() or not stamp.isdigit():
                continue
            if not -60 <= now - int(stamp) <= 300:
                continue
            price = number(row.get("last"), positive=True)
            if not price or isinstance(row.get("last"), bool):
                continue
            result.append(quote(symbol, name, price, source, updated=stamp,
                change=row.get("percent_change_24"), currency="USD", native_price=price,
                native_currency="USD", sparkline=[], sparkline_currency="USD"))
        # Require a real USDT/USD observation for the Toman bridge.
        return result if len(result) > 1 and any(r["code"] == "USDT" for r in result) else []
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
    if source == "KuCoin":
        data = await request("https://api.kucoin.com/api/v1/market/allTickers")
        payload = (data.get("data") or {}) if isinstance(data, dict) else {}
        rows = {row.get("symbol"): row for row in payload.get("ticker", []) if isinstance(row, dict)}
        bridge = rows.get("USDT-USDC")
        factor = number(bridge.get("last"), positive=True) if bridge else None
        if not factor:
            return []
        result = []
        for symbol, (name, *_) in coins.items():
            row = rows.get(f"{symbol}-USDC")
            native_currency = "USDC"
            if row is None:
                row = rows.get(f"{symbol}-USDT")
                native_currency = "USDT"
            if symbol == "USDT":
                row = bridge
                native_currency = "USDC"
            last = number(row.get("last"), positive=True) if row else None
            if not last:
                continue
            price = last if native_currency == "USDC" else last * factor
            rate = number(row.get("changeRate")) if row else None
            result.append(quote(symbol, name, price, source, updated=payload.get("time"),
                change=rate * 100 if rate is not None else None, currency="USD",
                native_price=last, native_currency=native_currency, usdt_usd=factor,
                sparkline=[], sparkline_currency="USD"))
        return result if any(row["code"] != "USDT" for row in result) else []
    if source == "Bybit":
        data = await request("https://api.bybit.com/v5/market/tickers", {"category": "spot"})
        rows = {row.get("symbol"): row for row in ((data.get("result") or {}).get("list") or []) if isinstance(row, dict)} if isinstance(data, dict) else {}
        bridge = rows.get("USDTUSDC")
        factor = number(bridge.get("lastPrice"), positive=True) if bridge else None
        if not factor:
            return []
        result = []
        for symbol, (name, *_) in coins.items():
            row = rows.get(f"{symbol}USDC")
            native_currency = "USDC"
            if row is None:
                row = rows.get(f"{symbol}USDT")
                native_currency = "USDT"
            if symbol == "USDT":
                row = bridge
                native_currency = "USDC"
            last = number(row.get("lastPrice"), positive=True) if row else None
            if not last:
                continue
            price = last if native_currency == "USDC" else last * factor
            change = number(row.get("price24hPcnt")) if row else None
            result.append(quote(symbol, name, price, source, updated=data.get("time"),
                change=change * 100 if change is not None else None, currency="USD",
                native_price=last, native_currency=native_currency, usdt_usd=factor,
                sparkline=[], sparkline_currency="USD"))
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
    if source == "Bitstamp":
        step = {1: 900, 7: 3600, 30: 14400, 365: 86400}.get(days)
        if not step or not symbol.isascii() or not symbol.isalnum():
            return []
        payload = await request(f"https://www.bitstamp.net/api/v2/ohlc/{symbol.lower()}usd/", {
            "step": str(step), "limit": str(days * 86400 // step)})
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or data.get("pair") != f"{symbol}/USD" or not isinstance(data.get("ohlc"), list):
            return []
        return [[stamp * 1000, close] for row in data["ohlc"] if isinstance(row, dict)
                and (stamp := number(row.get("timestamp"), positive=True)) and now - days * 86400 <= stamp <= now
                and (close := number(row.get("close"), positive=True)) and not isinstance(row["close"], bool)]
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
    if source == "KuCoin":
        ktype = {1: "15min", 7: "1hour", 30: "1day", 365: "1week"}.get(days)
        if not ktype or not symbol.isascii() or not symbol.isalnum():
            return []
        start_at = now - days * 86400
        pair = "USDT-USDC" if symbol == "USDT" else f"{symbol}-USDC"
        payload = await request("https://api.kucoin.com/api/v1/market/candles", {
            "type": ktype, "symbol": pair, "startAt": str(start_at), "endAt": str(now),
        })
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            if symbol != "USDT":
                native_p = await request("https://api.kucoin.com/api/v1/market/candles", {
                    "type": ktype, "symbol": f"{symbol}-USDT", "startAt": str(start_at), "endAt": str(now),
                })
                peg_p = await request("https://api.kucoin.com/api/v1/market/candles", {
                    "type": ktype, "symbol": "USDT-USDC", "startAt": str(start_at), "endAt": str(now),
                })
                n_rows = native_p.get("data") if isinstance(native_p, dict) else None
                p_rows = peg_p.get("data") if isinstance(peg_p, dict) else None
                if isinstance(n_rows, list) and isinstance(p_rows, list):
                    peg_map = {int(st): cl for r in p_rows if isinstance(r, list) and len(r) > 2
                               and (st := number(r[0], positive=True)) and (cl := number(r[2], positive=True))}
                    pts = [[int(st) * 1000, cl * peg_map[int(st)]] for r in n_rows if isinstance(r, list) and len(r) > 2
                           and (st := number(r[0], positive=True)) and (cl := number(r[2], positive=True)) and int(st) in peg_map]
                    pts.sort(key=lambda x: x[0])
                    return pts
            return []
        pts = [[int(st) * 1000, cl] for r in rows if isinstance(r, list) and len(r) > 2
               and (st := number(r[0], positive=True)) and (cl := number(r[2], positive=True))]
        pts.sort(key=lambda x: x[0])
        return pts
    if source == "Bybit":
        interval = {1: "15", 7: "60", 30: "D", 365: "W"}.get(days)
        if not interval or not symbol.isascii() or not symbol.isalnum():
            return []
        start_ms = (now - days * 86400) * 1000
        end_ms = now * 1000
        pair = "USDTUSDC" if symbol == "USDT" else f"{symbol}USDC"
        payload = await request("https://api.bybit.com/v5/market/kline", {
            "category": "spot", "symbol": pair, "interval": interval,
            "start": str(start_ms), "end": str(end_ms), "limit": "200",
        })
        rows = ((payload.get("result") or {}).get("list") or []) if isinstance(payload, dict) else []
        if not rows and symbol != "USDT":
            n_p, p_p = await asyncio.gather(
                request("https://api.bybit.com/v5/market/kline", {
                    "category": "spot", "symbol": f"{symbol}USDT", "interval": interval,
                    "start": str(start_ms), "end": str(end_ms), "limit": "200",
                }),
                request("https://api.bybit.com/v5/market/kline", {
                    "category": "spot", "symbol": "USDTUSDC", "interval": interval,
                    "start": str(start_ms), "end": str(end_ms), "limit": "200",
                }),
            )
            n_rows = ((n_p.get("result") or {}).get("list") or []) if isinstance(n_p, dict) else []
            p_rows = ((p_p.get("result") or {}).get("list") or []) if isinstance(p_p, dict) else []
            peg_map = {int(st): cl for r in p_rows if isinstance(r, list) and len(r) > 4
                       and (st := number(r[0], positive=True)) and (cl := number(r[4], positive=True))}
            pts = [[int(st), cl * peg_map[int(st)]] for r in n_rows if isinstance(r, list) and len(r) > 4
                   and (st := number(r[0], positive=True)) and (cl := number(r[4], positive=True)) and int(st) in peg_map]
            pts.sort(key=lambda x: x[0])
            return pts
        pts = [[int(st), cl] for r in rows if isinstance(r, list) and len(r) > 4
               and (st := number(r[0], positive=True)) and (cl := number(r[4], positive=True))]
        pts.sort(key=lambda x: x[0])
        return pts
    return []

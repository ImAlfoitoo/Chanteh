"""Mini App market feeds: keyless providers, bounded caches and honest timestamps.

USD cash and USDT are distinct instruments. USDT pairs are converted using a real
USDT/USD quote; historical USDT candles retain their actual quote currency.
No database access, credentials, synthetic chart points or assumed dollar pegs.
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import aiohttp
from aiohttp import web

from core.config import settings
from modules.crypto.service import COINS
from modules.crypto import trader
from utils.http import http_session

TOP_COINS = tuple(list(COINS)[:10])
IRAN_ITEMS = {"USD": ("price_dollar_rl", "دلار آزاد"), "GOLD18": ("geram18", "هر گرم طلای ۱۸ عیار"), "EMAMI": ("sekee", "سکه امامی")}
TTL = 45
STALE_TTL = 900
HEADERS = {"User-Agent": "Chanteh/1.0 (public market viewer)", "Accept": "application/json"}


class MarketSnapshot(dict):
    """One immutable-by-convention market payload shared by chat and Mini App.

    It intentionally remains dict-compatible for the existing JSON/API and
    converter callers while giving new code an explicit snapshot type.
    """

    @property
    def fetched_at(self) -> str:
        return str(self.get("fetched_at") or "")

    @property
    def status(self) -> str:
        return str(self.get("status") or "unavailable")


def number(value: Any, *, positive: bool = False) -> float | None:
    try:
        result = float(str(value).replace(",", ""))
        return result if math.isfinite(result) and (not positive or result > 0) else None
    except (TypeError, ValueError):
        return None


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp(value: Any, *, tehran: bool = False) -> str | None:
    if value is None or value == "":
        return None
    try:
        raw = str(value)
        if raw.replace(".", "", 1).isdigit():
            seconds = float(raw)
            return datetime.fromtimestamp(seconds / 1000 if seconds > 1e11 else seconds, timezone.utc).isoformat(timespec="seconds")
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            # TGJU publishes local Iranian dates without an offset.
            from datetime import timedelta
            dt = dt.replace(tzinfo=timezone(timedelta(hours=3, minutes=30)) if tehran else timezone.utc)
        return dt.isoformat(timespec="seconds")
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def quote(code: str, label: str, price: float, source: str, *, updated: Any = None,
          change: Any = None, tehran: bool = False, **extra: Any) -> dict:
    return {"code": code, "name": label, "price": price, "source": source,
            "updated_at": timestamp(updated, tehran=tehran), "source_timestamp": str(updated) if updated else None,
            "fetched_at": iso_now(), "change_24h": number(change), "stale": False, **extra}


async def request_json(url: str, params: dict | None = None) -> Any:
    """Try the configured transport, then direct access when that proxy is blocked."""
    transports = list(dict.fromkeys([settings.proxy_url, ""]))
    for proxy in transports:
        try:
            async with http_session(url, proxy, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=4, connect=2)) as (session, request_proxy):
                async with session.get(url, params=params, proxy=request_proxy) as response:
                    if response.status == 200:
                        return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass
    return None


async def _fetch_tgju_live() -> dict[str, dict]:
    """Race TGJU mirrors and prefer the first complete current-market payload."""
    hosts = ("call1.tgju.org", "call2.tgju.org")

    async def one(host: str) -> dict[str, dict]:
        data = await request_json(f"https://{host}/ajax.json")
        rows = data.get("current") if isinstance(data, dict) else None
        return rows if isinstance(rows, dict) else {}

    tasks = [asyncio.create_task(one(host)) for host in hosts]
    pending = set(tasks)
    best: dict[str, dict] = {}
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    rows = task.result()
                except Exception:
                    rows = {}
                if len(rows) > len(best):
                    best = rows
                if all(key in rows for key, _ in IRAN_ITEMS.values()):
                    return rows
        return best
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


class MarketFeed:
    """Per-server state: one shared refresh, short negative caching, limited stale data."""

    def __init__(self) -> None:
        self.cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self.inflight: dict[str, asyncio.Task] = {}
        self.cache_max = 256

    def _cache_put(self, key: str, value: dict) -> None:
        self.cache[key] = (time.monotonic(), value)
        self.cache.move_to_end(key)
        while len(self.cache) > self.cache_max:
            self.cache.popitem(last=False)

    async def cached(self, key: str, load: Callable[[], Awaitable[dict]], ttl: int) -> dict:
        cached = self.cache.get(key)
        if cached:
            age = time.monotonic() - cached[0]
            eff_ttl = min(ttl, 6) if self._is_negative(cached[1]) else ttl
            if age < eff_ttl:
                return self.decorate(cached[1], age)
        task = self.inflight.get(key)
        if task is None:
            async def refresh() -> dict:
                try:
                    result = await load()
                    self._cache_put(key, result)
                    return result
                finally:
                    self.inflight.pop(key, None)
            task = asyncio.create_task(refresh())
            self.inflight[key] = task
        # A disconnected browser must not cancel the shared refresh for everyone else.
        return self.decorate(await asyncio.shield(task), 0)

    @staticmethod
    def _is_negative(payload: dict) -> bool:
        if not isinstance(payload, dict):
            return True
        if "coins" in payload and not payload.get("coins"):
            return True
        if "points" in payload and not payload.get("points"):
            return True
        if "quote" in payload and payload.get("quote") is None:
            return True
        if "value" in payload and payload.get("value") is None:
            return True
        return False

    @staticmethod
    def decorate(payload: dict, age: float) -> dict:
        result = copy.deepcopy(payload)
        result["cache_age_seconds"] = round(age, 1)
        result["served_at"] = iso_now()
        return result

    async def close(self, _app: web.Application) -> None:
        tasks = list(self.inflight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def iran(self) -> list[dict]:
        rows = await _fetch_tgju_live()
        pending = dict(IRAN_ITEMS)
        items = []
        for code, (key, label) in list(pending.items()):
            row = rows.get(key)
            if not isinstance(row, dict) or (price := number(row.get("p"), positive=True)) is None:
                continue
            change = number(row.get("dp"))
            if change is not None and row.get("dt") == "low":
                change = -abs(change)
            items.append(quote(code, label, price / 10, "TGJU", updated=row.get("ts"), change=change, tehran=True, currency="TOMAN"))
            pending.pop(code)
        return items

    async def tether(self) -> dict | None:
        async def nobitex():
            data = await request_json("https://apiv2.nobitex.ir/v3/orderbook/USDTIRT")
            if isinstance(data, dict) and (price := number(data.get("lastTradePrice"), positive=True)):
                return quote("USDT", "تتر", price / 10, "Nobitex", updated=data.get("lastUpdate"), currency="TOMAN")
            return None

        async def wallex():
            data = await request_json("https://api.wallex.ir/v1/markets")
            if isinstance(data, dict):
                row = (data.get("result") or {}).get("symbols", {}).get("USDTTMN", {})
                stats = row.get("stats") or {}
                if price := number(stats.get("lastPrice"), positive=True):
                    # createdAt is the listing date, NOT a quote update timestamp.
                    return quote("USDT", "تتر", price, "Wallex", change=stats.get("24h_ch"), currency="TOMAN")
            return None

        tasks = [asyncio.create_task(nobitex()), asyncio.create_task(wallex())]
        pending = set(tasks)
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    try:
                        result = task.result()
                    except Exception:
                        result = None
                    if result is not None:
                        return result
            return None
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def crypto(self, *, force: bool = False) -> list[dict]:
        def valid(rows: list[dict], source: str) -> bool:
            codes = {row.get("code") for row in rows if isinstance(row, dict)}
            if source == "CoinGecko":
                return bool(codes)
            return len(codes) >= 2 and "USDT" in codes and bool(codes - {"USDT"})

        async def one(source: str):
            try:
                async with asyncio.timeout(12):
                    rows = await trader.quotes(request_json, COINS, source)
                return source, rows if valid(rows, source) else []
            except (ValueError, TypeError, KeyError, aiohttp.ClientError, asyncio.TimeoutError):
                return source, []

        async def load():
            # Let the preferred source win immediately when it is already warm;
            # otherwise fan out to the full public-provider race after 50ms.
            primary = trader.SOURCES[0]
            primary_task = asyncio.create_task(one(primary))
            done, _ = await asyncio.wait({primary_task}, timeout=0.05)
            if done:
                try:
                    name, rows = primary_task.result()
                except Exception:
                    name, rows = primary, []
                if rows:
                    return {"coins": rows, "source": name}
            tasks = {primary: primary_task}
            tasks.update({source: asyncio.create_task(one(source)) for source in trader.SOURCES[1:]})
            pending = set(tasks.values())
            try:
                while pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    # Stable source order resolves same-tick provider races.
                    for source in trader.SOURCES:
                        task = tasks[source]
                        if task in done:
                            try:
                                name, rows = task.result()
                            except Exception:
                                continue
                            if rows:
                                return {"coins": rows, "source": name}
                return {"coins": [], "source": ""}
            finally:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        if force:
            self.cache.pop("crypto", None)
            self.cache.pop("snapshot", None)
        return (await self.cached("crypto", load, TTL))["coins"]

    async def custom_quote(self, symbol: str) -> dict | None:
        rows = await self.crypto()
        source = rows[0]["source"] if rows else ""
        async def load():
            if not source:
                return {"quote": None}
            coin_id = ""
            if source == "CoinGecko":
                try:
                    sr = await request_json("https://api.coingecko.com/api/v3/search", {"query": symbol})
                    for c in (sr.get("coins") or []) if isinstance(sr, dict) else []:
                        if str(c.get("symbol") or "").upper() == symbol.upper() and c.get("id"):
                            coin_id = str(c["id"])
                            break
                except Exception:
                    coin_id = ""
                if not coin_id:
                    return {"quote": None}
            values = await trader.quotes(request_json, {symbol: (symbol, coin_id, ""), "USDT": ("تتر", "tether", "")}, source)
            return {"quote": next((row for row in values if row["code"] == symbol), None)}
        return (await self.cached(f"custom:{source}:{symbol}", load, TTL))["quote"]

    async def sentiment(self) -> dict:
        async def load() -> dict:
            data = await request_json("https://api.alternative.me/fng/", {"limit": "1"})
            rows = data.get("data") if isinstance(data, dict) else None
            row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
            value = number(row.get("value"))
            return {"value": value if value is not None and 0 <= value <= 100 else None,
                    "updated_at": timestamp(row.get("timestamp")), "source": "Alternative.me"}
        return await self.cached("sentiment", load, 300)

    async def snapshot(self) -> dict:
        async def load() -> dict:
            parts = await asyncio.gather(self.iran(), self.tether(), self.crypto(), self.sentiment(), return_exceptions=True)
            iran, tether, coins, sentiment = parts
            everyday = copy.deepcopy(iran) if isinstance(iran, list) else []
            if isinstance(tether, dict):
                everyday.append(tether)
            coins = copy.deepcopy(coins) if isinstance(coins, list) else []
            previous = self.cache.get("snapshot")
            # Merge only genuinely fetched previous quotes and keep their original times.
            if previous:
                for key, current in (("everyday", everyday), ("coins", coins)):
                    if key == "coins" and current:
                        continue  # Never fill a new exchange snapshot with another source's quotes.
                    seen = {q["code"] for q in current}
                    for old in previous[1].get(key, []):
                        fetched = datetime.fromisoformat(old["fetched_at"]).timestamp()
                        if old["code"] not in seen and time.time() - fetched <= STALE_TTL:
                            current.append({**old, "stale": True})
            rates = {q["code"]: q for q in everyday}
            peg = next((q for q in coins if q["code"] == "USDT"), None)
            for coin in coins:
                coin["price_usd"] = coin["price"]
                rate = rates.get("USDT")
                toman = coin["price"] / peg["price"] * rate["price"] if peg and rate else None
                coin["price_toman"] = toman
                coin["price_irr"] = toman * 10 if toman is not None else None
                coin["irr_rate"] = {"source": rate["source"], "updated_at": rate["updated_at"], "fetched_at": rate["fetched_at"],
                                    "stale": rate["stale"] or peg["stale"], "usdt_usd_source": peg["source"],
                                    "usdt_usd_updated_at": peg["updated_at"]} if rate and peg else None
            changes = [q["change_24h"] for q in coins if q["code"] != "USDT" and q["change_24h"] is not None and not q["stale"]]
            up, down = sum(c > 0 for c in changes), sum(c < 0 for c in changes)
            trader_source = coins[0]["source"] if coins else None
            return MarketSnapshot({"version": 2, "section": "market", "fetched_at": iso_now(), "refresh_after_seconds": TTL,
                    "primary_source": trader_source, "trader_source": trader_source,
                    "status": "ok" if len(everyday) == 4 and all(any(q["code"] == s for q in coins) for s in TOP_COINS) and not any(q["stale"] for q in everyday + coins) else "partial" if everyday or coins else "unavailable",
                    "everyday": sorted(everyday, key=lambda q: ("USD", "USDT", "GOLD18", "EMAMI").index(q["code"])), "coins": coins,
                    "market": {"direction": "up" if up > down else "down" if down > up else "mixed" if changes else "unavailable",
                               "advancing": up, "declining": down, "sample_size": len(changes)},
                    "sentiment": sentiment if isinstance(sentiment, dict) else {"value": None},
                    "notice": "نرخ‌ها آخرین قیمت اعلامی منابع هستند؛ زمان هر نرخ را بررسی کنید."})
        return await self.cached("snapshot", load, TTL)

    async def history(self, symbol: str, days: int, *, source: str = "", force: bool = False) -> dict:
        coins = await self.crypto()
        active = coins[0]["source"] if coins else ""
        if source and source != active:
            return {"symbol": symbol, "days": days, "points": [], "status": "source_changed", "source": active, "currency": "USD"}
        async def load() -> dict:
            since = int(time.time()) - days * 86400
            try:
                rows = await trader.history(request_json, symbol, COINS[symbol][1], days, active) if active else []
                points = self.points(rows, since)
            except (ValueError, TypeError, KeyError):
                points = []
            return {"symbol": symbol, "days": days, "currency": "USD", "source": active,
                    "points": points, "status": "ok" if len(points) >= 2 else "unavailable", "fetched_at": iso_now(),
                    "updated_at": timestamp(points[-1][0]) if points else None, "refresh_after_seconds": 90}
        key = f"history:{active}:{symbol}:{days}"
        if force:
            self.cache.pop(key, None)
        return await self.cached(key, load, 90)

    @staticmethod
    def points(rows: list, since: int) -> list:
        if not isinstance(rows, list):
            return []
        points = {}
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            stamp, price = number(row[0], positive=True), number(row[1], positive=True)
            if stamp and price and since * 1000 <= stamp <= (time.time() + 60) * 1000:
                points[int(stamp)] = price
        return [[t, points[t]] for t in sorted(points)][-720:]


FEED_KEY = web.AppKey("market_feed", MarketFeed)
_SHARED_FEED = MarketFeed()


def shared_feed() -> MarketFeed:
    return _SHARED_FEED


def convert_snapshot(data: dict, amount: float, source: str, target: str) -> dict | None:
    """Instant arithmetic over one fetched snapshot, with cash USD distinct from USDT."""
    if number(amount) is None or amount < 0 or amount > 1e15:
        return None
    local = {row["code"]: row for row in data.get("everyday", [])}
    coins = {row["code"]: row for row in data.get("coins", [])}
    source, target = ({"SEKEE": "EMAMI", "RIAL": "IRR"}.get(code, code) for code in (source, target))
    rates = {"TOMAN": (1, []), "IRR": (.1, [])}
    for code, row in local.items():
        rates[code] = (row["price"], [row])
    peg, tether = coins.get("USDT"), local.get("USDT")
    if peg and tether:
        for code, row in coins.items():
            if code != "USDT":
                rates[code] = (row["price"] / peg["price"] * tether["price"], [row, peg, tether])
    if source in coins and target in coins:
        left, right = coins[source], coins[target]
        rate, used = left["price"] / right["price"], [left, right]
    elif source in rates and target in rates:
        rate = rates[source][0] / rates[target][0]
        used = rates[source][1] + rates[target][1]
    else:
        return None
    def fresh(row: dict) -> bool:
        return not row.get("stale") and time.time() - datetime.fromisoformat(row["fetched_at"]).timestamp() <= STALE_TTL

    if not all(fresh(row) for row in used):
        return None
    # A valid coin ratio must not carry an expired local equivalent as extra output.
    local_rate = rates.get(source)
    toman_value = amount * local_rate[0] if local_rate and all(fresh(row) for row in local_rate[1]) else None
    usd_quote = coins.get(source)
    usd_value = amount * usd_quote["price"] if usd_quote and fresh(usd_quote) else amount if source == "USD" else None
    if toman_value is not None:
        used += local_rate[1]
    if usd_value is not None and usd_quote:
        used.append(usd_quote)
    used = list({(row["code"], row["source"], row["currency"]): row for row in used}.values())
    return {"result": amount * rate, "rate": rate, "quotes": used,
            "toman_value": toman_value, "usd_value": usd_value}


def json_response(data: dict, *, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda v: json.dumps(v, ensure_ascii=False, allow_nan=False),
                             headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


async def market_handler(request: web.Request) -> web.Response:
    return json_response(await request.app[FEED_KEY].snapshot())


async def history_handler(request: web.Request) -> web.Response:
    symbol, days = request.query.get("symbol", "BTC").upper(), request.query.get("days", "7")
    source = request.query.get("source", "")
    if symbol not in COINS or days not in ("1", "7", "30") or (source and source not in trader.SOURCES):
        return json_response({"error": "ارز یا بازه زمانی معتبر نیست."}, status=400)
    return json_response(await request.app[FEED_KEY].history(symbol, int(days), source=source))


def register_market_routes(app: web.Application) -> None:
    feed = shared_feed()
    app[FEED_KEY] = feed
    app.on_cleanup.append(feed.close)
    app.router.add_get("/api/market", market_handler)
    app.router.add_get("/api/market/history", history_handler)

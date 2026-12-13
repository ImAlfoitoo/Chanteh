"""FINAL FROZEN Live Market & Converter service: 34 coins (24h/7d/30d), Gold/Copper/Silver (Global & Iran), Best/Worst Movers, and Conversational Converter.

100% real keyless public feeds — ZERO paid API keys, ZERO fabricated or hardcoded prices.
"""
from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TypeVar

import aiohttp

from core.config import settings
from utils.cache import TTLCache
from utils.http import http_session

T = TypeVar("T")

NAME = "crypto"
CACHE_TTL_SECONDS = 45.0
METALS_CACHE_TTL = 60.0
TOMAN_CACHE_TTL = 60.0
MOOD_CACHE_TTL = 300.0
STOCK_CACHE_TTL = 60.0

# 34 curated major cryptocurrencies (Page 1: 10 + Market Overview/Metals/Gainers, Page 2: 14 coins, Page 3: 10 coins)
COINS: dict[str, tuple[str, str, str]] = {
    # Page 1 — Coins 1-10
    "BTC": ("بیت‌کوین", "bitcoin", "🟠"),
    "ETH": ("اتریوم", "ethereum", "🔷"),
    "USDT": ("تتر", "tether", "💵"),
    "TON": ("تون‌کوین", "the-open-network", "💎"),
    "SOL": ("سولانا", "solana", "🟣"),
    "BNB": ("بایننس‌کوین", "binancecoin", "🟡"),
    "XRP": ("ریپل", "ripple", "⚪"),
    "TRX": ("ترون", "tron", "🔴"),
    "DOGE": ("دوج‌کوین", "dogecoin", "🐕"),
    "ADA": ("کاردانو", "cardano", "🔵"),
    # Page 2 — Coins 11-24 (10 + 4 extra replacing Overview/Metals/Gainers)
    "AVAX": ("آوالانچ", "avalanche-2", "🔺"),
    "LINK": ("چین‌لینک", "chainlink", "🔗"),
    "DOT": ("پولکادات", "polkadot", "🟣"),
    "POL": ("پالیگان", "polygon-ecosystem-token", "🟪"),
    "LTC": ("لایت‌کوین", "litecoin", "🪙"),
    "BCH": ("بیت‌کوین کش", "bitcoin-cash", "💚"),
    "SHIB": ("شیبا اینو", "shiba-inu", "🦊"),
    "UNI": ("یونی‌سواپ", "uniswap", "🦄"),
    "ATOM": ("کازماس", "cosmos", "⚛️"),
    "NEAR": ("نیر پروتکل", "near", "🌐"),
    "AAVE": ("آوه", "aave", "👻"),
    "INJ": ("اینجکتیو", "injective-protocol", "⚡"),
    "RENDER": ("رندر", "render-token", "🎨"),
    "FET": ("فچ‌ای‌آی", "fetch-ai", "🤖"),
    # Page 3 — Coins 25-34
    "SUI": ("سویی", "sui", "💧"),
    "APT": ("آپتوس", "aptos", "🌀"),
    "ARB": ("آربیتروم", "arbitrum", "🔷"),
    "OP": ("اپتیمیزم", "optimism", "🔴"),
    "XLM": ("استلار", "stellar", "🚀"),
    "ETC": ("اتریوم کلاسیک", "ethereum-classic", "🟢"),
    "ICP": ("اینترنت کامپیوتر", "internet-computer", "♾️"),
    "FIL": ("فایل‌کوین", "filecoin", "🗂"),
    "HBAR": ("هدرا", "hedera-hashgraph", "⬛"),
    "PEPE": ("پپه", "pepe", "🐸"),
}

# Major global stocks (keyless Yahoo Finance query2 -> query1, on-demand with 60s cache)
STOCKS: dict[str, tuple[str, str]] = {
    "AAPL": ("اپل (Apple)", "🍎"),
    "NVDA": ("انویدیا (NVIDIA)", "💚"),
    "TSLA": ("تسلا (Tesla)", "⚡"),
    "MSFT": ("مایکروسافت (Microsoft)", "🪟"),
    "AMZN": ("آمازون (Amazon)", "📦"),
    "GOOGL": ("گوگل (Alphabet)", "🔎"),
    "META": ("متا (Meta)", "♾️"),
}

BTN_ALL = "🌐 نمای کلی بازار"
BTN_METALS = "🥇 طلا، مس و نقره"
BTN_GAINERS = "📈 پیشرفت و افت"
COIN_BUTTONS: dict[str, str] = {f"{ico} {sym} · {fa}": sym for sym, (fa, _, ico) in COINS.items()}
SYMBOL_TO_BUTTON: dict[str, str] = {v: k for k, v in COIN_BUTTONS.items()}

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}
_TICKER_RE = re.compile(r"^[A-Z0-9]{2,10}$")
_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٬،٫", "01234567890123456789,,.")
_LB_PER_KG = 2.20462262185
_LAST_TOMAN_MAX_AGE = 1800.0  # 30 minutes max staleness for last-known-good Nobitex rate
HISTORY_CACHE_TTL = 90.0


@dataclass(frozen=True)
class CoinQuote:
    symbol: str
    name_fa: str
    price_usd: float
    change_24h: float | None = None
    change_7d: float | None = None
    change_30d: float | None = None
    high_24h: float | None = None
    low_24h: float | None = None
    market_cap: float | None = None
    volume_24h: float | None = None
    source: str = ""
    toman_per_usd: float | None = None
    fetched_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class MarketMood:
    fng_value: int | None = None
    fng_label: str = ""
    btc_dominance: float | None = None
    eth_dominance: float | None = None
    total_mcap_usd: float | None = None
    mcap_change_24h: float | None = None
    fetched_at: str = ""


@dataclass(frozen=True)
class MetalQuote:
    code: str
    name_fa: str
    price: float
    unit: str  # 'TOMAN' | 'USD' | 'USD/lb'
    change_pct: float | None = None
    source: str = ""
    timestamp: str = ""


@dataclass(frozen=True)
class MetalsSnapshot:
    items: dict[str, MetalQuote]
    dollar_toman: float | None
    usdt_toman: float | None
    fetched_at: str


@dataclass(frozen=True)
class ConversionResult:
    amount: float
    from_label: str
    to_label: str
    result: float
    unit_rate_text: str
    usd_value: float | None
    toman_value: float | None
    rial_value: float | None
    sources: str
    timestamp: str


_QUOTE_CACHE: TTLCache[str, CoinQuote] = TTLCache(ttl_seconds=CACHE_TTL_SECONDS, max_size=256)
_STALE_QUOTES: dict[str, CoinQuote] = {}
_STALE_QUOTES_MAX = 500


def _save_stale_quote(sym: str, quote: CoinQuote) -> None:
    if sym not in _STALE_QUOTES and len(_STALE_QUOTES) >= _STALE_QUOTES_MAX:
        _STALE_QUOTES.pop(next(iter(_STALE_QUOTES)), None)
    _STALE_QUOTES[sym] = quote
_TOMAN_CACHE: TTLCache[str, float] = TTLCache(ttl_seconds=TOMAN_CACHE_TTL, max_size=8)
_LAST_TOMAN: float | None = None
_LAST_TOMAN_TS: float = 0.0
_METALS_CACHE: TTLCache[str, MetalsSnapshot] = TTLCache(ttl_seconds=METALS_CACHE_TTL, max_size=8)
_MOOD_CACHE: TTLCache[str, MarketMood] = TTLCache(ttl_seconds=MOOD_CACHE_TTL, max_size=8)
_STOCK_CACHE: TTLCache[str, tuple[float, float | None, str]] = TTLCache(ttl_seconds=STOCK_CACHE_TTL, max_size=128)
_HISTORY_CACHE: TTLCache[tuple[str, int], tuple[list[float], str]] = TTLCache(ttl_seconds=HISTORY_CACHE_TTL, max_size=128)
_INFLIGHT: dict[tuple[int, str], asyncio.Task] = {}


def _is_valid_price(val: float) -> bool:
    return math.isfinite(val) and val > 0.0


async def _coalesce(key: str, factory: Callable[[], Awaitable[T]]) -> T:
    """Deduplicate concurrent identical cold-cache fetches within the active event loop."""
    loop_id = id(asyncio.get_running_loop())
    full_key = (loop_id, key)
    existing = _INFLIGHT.get(full_key)
    if existing is not None and not existing.done():
        return await existing

    async def _runner() -> T:
        try:
            return await factory()
        finally:
            cur = _INFLIGHT.get(full_key)
            if cur is task:
                _INFLIGHT.pop(full_key, None)

    task: asyncio.Task[T] = asyncio.create_task(_runner())
    _INFLIGHT[full_key] = task
    return await task


async def _first_valid(coros: list[Awaitable[T | None]]) -> T | None:
    """Run independent provider probes concurrently and return the first non-None result, cancelling stragglers."""
    if not coros:
        return None
    if len(coros) == 1:
        try:
            return await coros[0]
        except Exception:
            return None
    tasks = [asyncio.create_task(c) for c in coros]
    pending: set[asyncio.Task] = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            # Preserve deterministic priority order when multiple providers finish in the same tick
            for t in tasks:
                if t in done:
                    try:
                        res = t.result()
                    except Exception:
                        res = None
                    if res is not None:
                        return res
        return None
    finally:
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def clear_cache() -> None:
    global _LAST_TOMAN, _LAST_TOMAN_TS
    _QUOTE_CACHE.clear()
    _STALE_QUOTES.clear()
    _STOCK_CACHE.clear()
    _TOMAN_CACHE.clear()
    _LAST_TOMAN = None
    _LAST_TOMAN_TS = 0.0
    _METALS_CACHE.clear()
    _MOOD_CACHE.clear()
    _HISTORY_CACHE.clear()
    _INFLIGHT.clear()
    from modules.crypto.market import shared_feed
    shared_feed().cache.clear()


def _now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def normalize_digits(text: str) -> str:
    return (text or "").translate(_PERSIAN_DIGITS)


def parse_number(text: str) -> float | None:
    """Parse positive Persian/English numbers with optional magnitude words (هزار / میلیون / میلیارد)."""
    norm = normalize_digits(text).strip().replace(",", "").replace("_", "")
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(هزار|میلیون|ملیون|میلیارد|ملیارد|k|m|b)?$", norm, re.I)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    mult_tok = (m.group(2) or "").lower()
    mult_map = {
        "هزار": 1_000.0,
        "k": 1_000.0,
        "میلیون": 1_000_000.0,
        "ملیون": 1_000_000.0,
        "m": 1_000_000.0,
        "میلیارد": 1_000_000_000.0,
        "ملیارد": 1_000_000_000.0,
        "b": 1_000_000_000.0,
    }
    val *= mult_map.get(mult_tok, 1.0)
    return val if val > 0 else None


def format_usd(price: float) -> str:
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:,.4f}".rstrip("0").rstrip(".")
    if price >= 0.01:
        return f"${price:.5f}".rstrip("0").rstrip(".")
    return f"${price:.8f}".rstrip("0").rstrip(".")


def format_compact_usd(val: float) -> str:
    if val >= 1e12:
        return f"${val / 1e12:.2f}T"
    if val >= 1e9:
        return f"${val / 1e9:.2f}B"
    if val >= 1e6:
        return f"${val / 1e6:.2f}M"
    return f"${val:,.0f}"


def format_toman(amount: float) -> str:
    if amount >= 100:
        return f"{int(round(amount)):,} تومان"
    return f"{amount:,.1f} تومان"


def format_rial(amount: float) -> str:
    return f"{int(round(amount)):,} ریال"


def format_amount(val: float) -> str:
    if val >= 1000:
        return f"{val:,.2f}".rstrip("0").rstrip(".")
    if val >= 1:
        return f"{val:,.4f}".rstrip("0").rstrip(".")
    return f"{val:.6f}".rstrip("0").rstrip(".")


def _fmt_pct(v: float | None) -> str:
    if v is None:
        return "—"
    sign = "+" if v >= 0 else ""
    return f"{sign}{v:.2f}%"


# ---------- Real Live Market Fetchers (ZERO hardcoded/fake numbers) ----------


def _get_recent_toman() -> float | None:
    if _LAST_TOMAN is not None and (time.monotonic() - _LAST_TOMAN_TS) <= _LAST_TOMAN_MAX_AGE:
        return _LAST_TOMAN
    return None


async def fetch_usdt_toman(force: bool = False) -> float | None:
    """Fetch live USDT price in Iranian Toman via keyless Nobitex public orderbook (coalesced)."""
    if not force:
        cached = _TOMAN_CACHE.get("usdt_toman")
        if cached is not None:
            return cached

    async def _load() -> float | None:
        global _LAST_TOMAN, _LAST_TOMAN_TS
        url = "https://apiv2.nobitex.ir/v3/orderbook/USDTIRT"
        try:
            timeout = aiohttp.ClientTimeout(total=5, connect=2.5)
            async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
                async with s.get(url, proxy=req_proxy) as r:
                    if r.status != 200:
                        return _get_recent_toman()
                    data = await r.json(content_type=None)
            raw_rial = float(data.get("lastTradePrice") or 0)
            if _is_valid_price(raw_rial) and raw_rial > 10000:
                toman = raw_rial / 10.0
                _TOMAN_CACHE.set("usdt_toman", toman)
                _LAST_TOMAN = toman
                _LAST_TOMAN_TS = time.monotonic()
                return toman
        except Exception:
            pass
        return _get_recent_toman()

    return await _coalesce("toman:force" if force else "toman", _load)


async def get_market_mood(force: bool = False) -> MarketMood | None:
    """Fetch live Fear & Greed (alternative.me) + Global Market Cap & BTC/ETH Dominance (CoinGecko)."""
    if not force:
        cached = _MOOD_CACHE.get("mood")
        if cached is not None:
            return cached

    async def _load() -> MarketMood | None:
        async def _fng():
            url = "https://api.alternative.me/fng/?limit=1"
            try:
                timeout = aiohttp.ClientTimeout(total=5, connect=2.5)
                async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
                    async with s.get(url, proxy=req_proxy) as r:
                        if r.status != 200:
                            return None
                        d = await r.json(content_type=None)
                row = (d.get("data") or [{}])[0]
                if row.get("value") is not None:
                    return int(row["value"]), str(row.get("value_classification") or "")
            except Exception:
                return None
            return None

        async def _global():
            url = "https://api.coingecko.com/api/v3/global"
            try:
                timeout = aiohttp.ClientTimeout(total=5, connect=2.5)
                async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
                    async with s.get(url, proxy=req_proxy) as r:
                        if r.status != 200:
                            return None
                        d = (await r.json(content_type=None)).get("data") or {}
                pcts = d.get("market_cap_percentage") or {}
                mcap = (d.get("total_market_cap") or {}).get("usd")
                chg = d.get("market_cap_change_percentage_24h_usd")
                return (
                    float(pcts["btc"]) if "btc" in pcts else None,
                    float(pcts["eth"]) if "eth" in pcts else None,
                    float(mcap) if mcap else None,
                    float(chg) if chg is not None else None,
                )
            except Exception:
                return None

        fng_res, glob_res = await asyncio.gather(_fng(), _global(), return_exceptions=True)
        fng_val, fng_lbl = fng_res if isinstance(fng_res, tuple) else (None, "")
        btc_dom, eth_dom, mcap_usd, mcap_chg = glob_res if isinstance(glob_res, tuple) else (None, None, None, None)

        if fng_val is None and btc_dom is None and mcap_usd is None:
            return None
        mood = MarketMood(
            fng_value=fng_val,
            fng_label=fng_lbl,
            btc_dominance=btc_dom,
            eth_dominance=eth_dom,
            total_mcap_usd=mcap_usd,
            mcap_change_24h=mcap_chg,
            fetched_at=_now_str(),
        )
        _MOOD_CACHE.set("mood", mood)
        return mood

    return await _coalesce("mood:force" if force else "mood", _load)


async def _fetch_coingecko(symbol: str) -> CoinQuote | None:
    meta = COINS.get(symbol)
    if not meta:
        return None
    name_fa, cg_id, _ = meta
    url = "https://api.coingecko.com/api/v3/coins/markets"
    params = {"vs_currency": "usd", "ids": cg_id, "price_change_percentage": "24h,7d,30d"}
    try:
        timeout = aiohttp.ClientTimeout(total=5, connect=2.5)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params=params, proxy=req_proxy) as r:
                if r.status == 429:
                    return None
                if r.status == 200:
                    rows = await r.json(content_type=None)
                    if isinstance(rows, list) and rows and rows[0].get("current_price") is not None:
                        row = rows[0]
                        px = float(row["current_price"])
                        if not _is_valid_price(px):
                            return None
                        return CoinQuote(
                            symbol=symbol,
                            name_fa=name_fa,
                            price_usd=px,
                            change_24h=float(row["price_change_percentage_24h"]) if row.get("price_change_percentage_24h") is not None else None,
                            change_7d=float(row["price_change_percentage_7d_in_currency"]) if row.get("price_change_percentage_7d_in_currency") is not None else None,
                            change_30d=float(row["price_change_percentage_30d_in_currency"]) if row.get("price_change_percentage_30d_in_currency") is not None else None,
                            high_24h=float(row["high_24h"]) if row.get("high_24h") else None,
                            low_24h=float(row["low_24h"]) if row.get("low_24h") else None,
                            market_cap=float(row["market_cap"]) if row.get("market_cap") else None,
                            volume_24h=float(row["total_volume"]) if row.get("total_volume") else None,
                            source="CoinGecko",
                            fetched_at=_now_str(),
                        )
    except Exception:
        pass

    url2 = "https://api.coingecko.com/api/v3/simple/price"
    params2 = {"ids": cg_id, "vs_currencies": "usd", "include_24hr_change": "true"}
    try:
        timeout = aiohttp.ClientTimeout(total=4.5, connect=2.5)
        async with http_session(url2, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url2, params=params2, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
        row = data.get(cg_id) or {}
        if "usd" not in row:
            return None
        px = float(row["usd"])
        if not _is_valid_price(px):
            return None
        chg = row.get("usd_24h_change")
        return CoinQuote(
            symbol=symbol,
            name_fa=name_fa,
            price_usd=px,
            change_24h=float(chg) if chg is not None else None,
            source="CoinGecko",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def _fetch_kraken(symbol: str) -> CoinQuote | None:
    """Public USD spot ticker, including a real USDT/USD quote instead of a fixed peg."""
    url = "https://api.kraken.com/0/public/Ticker"
    pair = {"BTC": "XBTUSD", "USDT": "USDTZUSD"}.get(symbol, f"{symbol}USD")
    try:
        timeout = aiohttp.ClientTimeout(total=4.5, connect=2.5)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params={"pair": pair}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
        res = data.get("result") or {}
        row = next(iter(res.values()), None)
        if not row or not row.get("c"):
            return None
        last = float(row["c"][0])
        if not _is_valid_price(last):
            return None
        op = float(row.get("o") or 0)
        chg = ((last - op) / op * 100.0) if op > 0 else None
        return CoinQuote(
            symbol=symbol,
            name_fa=COINS[symbol][0] if symbol in COINS else symbol,
            price_usd=last,
            change_24h=chg,
            high_24h=float(row["h"][1]) if row.get("h") else None,
            low_24h=float(row["l"][1]) if row.get("l") else None,
            source="Kraken",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def _fetch_kraken_usdt() -> CoinQuote | None:
    return await _fetch_kraken("USDT")


async def _fetch_okx(symbol: str) -> CoinQuote | None:
    if symbol == "USDT":
        return None
    url = "https://www.okx.com/api/v5/market/ticker"
    try:
        timeout = aiohttp.ClientTimeout(total=4.5, connect=2.5)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params={"instId": f"{symbol}-USDT"}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                payload = await r.json(content_type=None)
        rows = payload.get("data") or []
        if not rows:
            return None
        d = rows[0]
        last = float(d["last"])
        if not _is_valid_price(last):
            return None
        op = float(d.get("open24h") or 0)
        chg = ((last - op) / op * 100.0) if op > 0 else None
        name_fa = COINS[symbol][0] if symbol in COINS else symbol
        return CoinQuote(
            symbol=symbol,
            name_fa=name_fa,
            price_usd=last,
            change_24h=chg,
            high_24h=float(d["high24h"]) if d.get("high24h") else None,
            low_24h=float(d["low24h"]) if d.get("low24h") else None,
            volume_24h=float(d["volCcy24h"]) if d.get("volCcy24h") else None,
            source="OKX",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def _fetch_kucoin(symbol: str) -> CoinQuote | None:
    if symbol == "USDT":
        return None
    url = "https://api.kucoin.com/api/v1/market/stats"
    try:
        timeout = aiohttp.ClientTimeout(total=4.5, connect=2.5)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params={"symbol": f"{symbol}-USDT"}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                payload = await r.json(content_type=None)
        d = payload.get("data") or {}
        if not d.get("last"):
            return None
        last = float(d["last"])
        if not _is_valid_price(last):
            return None
        rate = d.get("changeRate")
        name_fa = COINS[symbol][0] if symbol in COINS else symbol
        return CoinQuote(
            symbol=symbol,
            name_fa=name_fa,
            price_usd=last,
            change_24h=float(rate) * 100.0 if rate is not None else None,
            high_24h=float(d["high"]) if d.get("high") else None,
            low_24h=float(d["low"]) if d.get("low") else None,
            volume_24h=float(d["volValue"]) if d.get("volValue") else None,
            source="KuCoin",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def get_quote(
    symbol: str,
    *,
    force: bool = False,
    _toman_rate: float | None = None,
    _skip_coingecko: bool = False,
) -> CoinQuote | None:
    """Use the same exchange snapshot and currency bridge as the Mini App."""
    sym = (symbol or "").strip().upper().lstrip("$")
    if not _TICKER_RE.match(sym):
        return None
    rows = await get_market_overview(force=force)
    found = next((row for row in rows if row.symbol == sym), None)
    if found or sym in COINS:
        return found
    from modules.crypto.market import shared_feed
    row = await shared_feed().custom_quote(sym)
    if not row:
        return None
    rate = rows[0].toman_per_usd if rows else None
    return CoinQuote(sym, sym, row["price"], change_24h=row["change_24h"], source=row["source"],
                     toman_per_usd=rate, fetched_at=row["fetched_at"], updated_at=row["updated_at"] or "")


async def get_market_overview(force: bool = False) -> list[CoinQuote]:
    """Shared snapshot, source, timestamps and USD/Toman bridge for chat and web."""
    from modules.crypto.market import shared_feed
    feed = shared_feed()
    if force:
        await feed.crypto(force=True)
    snapshot = await feed.snapshot()
    return [CoinQuote(symbol=row["code"], name_fa=row["name"], price_usd=row["price_usd"],
                      change_24h=row["change_24h"], source=row["source"], fetched_at=row["fetched_at"],
                      updated_at=row["updated_at"] or "",
                      toman_per_usd=row["price_toman"] / row["price_usd"]
                      if row.get("price_toman") and not (row.get("irr_rate") or {}).get("stale") else None)
             for row in snapshot["coins"] if not row["stale"]]


# ---------- Live Gold, Copper, Silver, Coins, FX & Global Stocks ----------


def _parse_tgju_float(raw: str | int | float | None) -> float | None:
    if raw is None:
        return None
    s = str(raw).replace(",", "").strip()
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def _parse_tgju_change(item: dict) -> float | None:
    dp = item.get("dp")
    if dp is None:
        return None
    try:
        val = float(str(dp).replace(",", "").strip())
    except ValueError:
        return None
    dt = (item.get("dt") or "").lower()
    if dt == "low" and val > 0:
        return -val
    return val


def _tgju_timestamp(item: dict) -> str:
    # Preserve the publisher's full date/time/offset. Fetch time is not price update time.
    return str(item.get("ts") or "").strip()


def _price_updated(quote: MetalQuote) -> str:
    return f"آخرین به‌روزرسانی TGJU: {quote.timestamp or 'زمان توسط منبع اعلام نشده'}"


def _metal_source(quote: MetalQuote | None) -> str:
    if quote is None:
        return "TGJU (زمان توسط منبع اعلام نشده)"
    return f"TGJU ({_price_updated(quote)})" if quote.source == "TGJU" else quote.source


async def _fetch_tgju_live() -> dict[str, dict]:
    from modules.crypto.market import request_json
    for host in ("call1.tgju.org", "call2.tgju.org"):
        data = await request_json(f"https://{host}/ajax.json")
        rows = data.get("current") if isinstance(data, dict) else None
        if isinstance(rows, dict) and rows:
            return rows
    return {}


async def _fetch_gold_api_spot(symbol: str) -> tuple[float, str] | None:
    url = f"https://api.gold-api.com/price/{symbol}"
    try:
        timeout = aiohttp.ClientTimeout(total=5, connect=2.5)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                d = await r.json(content_type=None)
        price = float(d.get("price") or 0)
        if _is_valid_price(price):
            return price, (d.get("updatedAt") or _now_str())[:19].replace("T", " ")
    except Exception:
        pass
    return None


async def _fetch_yahoo_chart(ticker: str) -> tuple[float, float | None] | None:
    async def _one(host: str) -> tuple[float, float | None] | None:
        url = f"https://{host}/v8/finance/chart/{ticker}"
        try:
            timeout = aiohttp.ClientTimeout(total=4.5, connect=2.5)
            async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
                async with s.get(url, params={"range": "5d", "interval": "1d"}, proxy=req_proxy) as r:
                    if r.status != 200:
                        return None
                    d = await r.json(content_type=None)
            meta = ((d.get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
            price = float(meta.get("regularMarketPrice") or 0)
            prev = float(meta.get("chartPreviousClose") or 0)
            if _is_valid_price(price):
                chg = ((price - prev) / prev * 100.0) if _is_valid_price(prev) else None
                return price, chg
        except Exception:
            return None
        return None

    return await _first_valid([_one("query2.finance.yahoo.com"), _one("query1.finance.yahoo.com")])


async def _fetch_yahoo_commodity(ticker: str) -> float | None:
    res = await _fetch_yahoo_chart(ticker)
    return res[0] if res else None


async def get_stock_quote(ticker: str, force: bool = False) -> tuple[float, float | None, str] | None:
    tk = (ticker or "").strip().upper()
    if not tk:
        return None
    if not force:
        cached = _STOCK_CACHE.get(tk)
        if cached is not None:
            return cached

    async def _load() -> tuple[float, float | None, str] | None:
        res = await _fetch_yahoo_chart(tk)
        if not res:
            return None
        out = (res[0], res[1], "Yahoo Finance")
        _STOCK_CACHE.set(tk, out)
        return out

    return await _coalesce(f"stock:{tk}:force" if force else f"stock:{tk}", _load)


async def get_metals_and_gold(force: bool = False) -> MetalsSnapshot:
    """Fetch 100% live Gold, Copper, Silver, Coins, Brent Oil & Iranian FX (coalesced, parallel Yahoo fallbacks)."""
    if not force:
        cached = _METALS_CACHE.get("metals")
        if cached is not None:
            return cached

    async def _load() -> MetalsSnapshot:
        tgju_task = asyncio.create_task(_fetch_tgju_live())
        usdt_task = asyncio.create_task(fetch_usdt_toman(force=force))
        hg_task = asyncio.create_task(_fetch_gold_api_spot("HG"))
        xau_task = asyncio.create_task(_fetch_gold_api_spot("XAU"))
        xag_task = asyncio.create_task(_fetch_gold_api_spot("XAG"))

        tgju, usdt_toman, hg_spot, xau_spot, xag_spot = await asyncio.gather(
            tgju_task, usdt_task, hg_task, xau_task, xag_task,
            return_exceptions=True,
        )
        tgju = tgju if isinstance(tgju, dict) else {}
        usdt_toman = usdt_toman if isinstance(usdt_toman, (int, float)) else None
        hg_spot = hg_spot if isinstance(hg_spot, tuple) else None
        xau_spot = xau_spot if isinstance(xau_spot, tuple) else None
        xag_spot = xag_spot if isinstance(xag_spot, tuple) else None

        items: dict[str, MetalQuote] = {}
        dollar_toman: float | None = None
        yahoo_needed: list[tuple[str, str, str, str]] = []

        # 1. Global Markets FIRST: Gold Ounce (XAU), Copper (HG), Silver Ounce (XAG), Brent Oil
        ons_val = _parse_tgju_float(tgju["ons"].get("p")) if isinstance(tgju.get("ons"), dict) else None
        if xau_spot:
            items["XAU"] = MetalQuote("XAU", "انس جهانی طلا", xau_spot[0], "USD", None, "Gold-API", xau_spot[1])
        elif ons_val:
            o = tgju["ons"]
            items["XAU"] = MetalQuote("XAU", "انس جهانی طلا", ons_val, "USD", _parse_tgju_change(o), "TGJU", _tgju_timestamp(o))
        else:
            yahoo_needed.append(("XAU", "انس جهانی طلا", "USD", "GC=F"))

        if hg_spot:
            items["COPPER"] = MetalQuote("COPPER", "مس جهانی", hg_spot[0], "USD/lb", None, "Gold-API", hg_spot[1])
        else:
            yahoo_needed.append(("COPPER", "مس جهانی", "USD/lb", "HG=F"))

        silver_val = _parse_tgju_float(tgju["silver"].get("p")) if isinstance(tgju.get("silver"), dict) else None
        if xag_spot:
            items["XAG"] = MetalQuote("XAG", "انس جهانی نقره", xag_spot[0], "USD", None, "Gold-API", xag_spot[1])
        elif silver_val:
            sv = tgju["silver"]
            items["XAG"] = MetalQuote("XAG", "انس جهانی نقره", silver_val, "USD", _parse_tgju_change(sv), "TGJU", _tgju_timestamp(sv))
        else:
            yahoo_needed.append(("XAG", "انس جهانی نقره", "USD", "SI=F"))

        # Run any required Yahoo commodity fallbacks concurrently instead of sequentially
        if yahoo_needed:
            y_results = await asyncio.gather(
                *(_fetch_yahoo_commodity(tk) for _, _, _, tk in yahoo_needed),
                return_exceptions=True,
            )
            now_ts = _now_str()
            for (code, label, unit, _), y_val in zip(yahoo_needed, y_results):
                if isinstance(y_val, (int, float)) and _is_valid_price(float(y_val)):
                    items[code] = MetalQuote(code, label, float(y_val), unit, None, "Yahoo Finance", now_ts)

        brent_obj = tgju.get("oil_brent")
        brent_val = _parse_tgju_float(brent_obj.get("p")) if isinstance(brent_obj, dict) else None
        if brent_val and isinstance(brent_obj, dict):
            items["BRENT"] = MetalQuote(
                "BRENT", "نفت برنت", brent_val, "USD",
                _parse_tgju_change(brent_obj), "TGJU", _tgju_timestamp(brent_obj),
            )

        # 2. Iranian Market: Gold, Silver 999, Coins & Major Currencies (Rials -> Toman / 10)
        tgju_rial_map = (
            ("GOLD18", "geram18", "طلای ۱۸ عیار (هر گرم)"),
            ("GOLD24", "geram24", "طلای ۲۴ عیار (هر گرم)"),
            ("MESGHAL", "mesghal", "مثقال طلا"),
            ("SILVER999", "silver_999", "نقره ۹۹۹ (هر گرم)"),
            ("SEKEE", "sekee", "سکه امامی"),
            ("SEKEB", "sekeb", "سکه بهار آزادی"),
            ("NIM", "nim", "نیم سکه"),
            ("ROB", "rob", "ربع سکه"),
            ("GERAMI", "gerami", "سکه گرمی"),
            ("EUR_IRT", "price_eur", "یورو آزاد"),
            ("GBP_IRT", "price_gbp", "پوند انگلیس"),
            ("AED_IRT", "price_aed", "درهم امارات"),
            ("TRY_IRT", "price_try", "لیر ترکیه"),
        )
        for code, key, label in tgju_rial_map:
            raw_obj = tgju.get(key)
            if isinstance(raw_obj, dict):
                rial = _parse_tgju_float(raw_obj.get("p"))
                if rial:
                    items[code] = MetalQuote(
                        code=code, name_fa=label, price=rial / 10.0, unit="TOMAN",
                        change_pct=_parse_tgju_change(raw_obj), source="TGJU",
                        timestamp=_tgju_timestamp(raw_obj),
                    )

        dol_obj = tgju.get("price_dollar_rl")
        if isinstance(dol_obj, dict):
            dol_rial = _parse_tgju_float(dol_obj.get("p"))
            if dol_rial:
                dollar_toman = dol_rial / 10.0
                items["USD_IRT"] = MetalQuote(
                    code="USD_IRT", name_fa="دلار آزاد", price=dollar_toman, unit="TOMAN",
                    change_pct=_parse_tgju_change(dol_obj), source="TGJU",
                    timestamp=_tgju_timestamp(dol_obj),
                )

        snap = MetalsSnapshot(
            items=items, dollar_toman=dollar_toman, usdt_toman=usdt_toman,
            fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        if items:
            _METALS_CACHE.set("metals", snap)
        return snap

    return await _coalesce("metals:force" if force else "metals", _load)


# ---------- Conversational & Step-by-Step Converter ("تبدیل") ----------

_UNIT_ALIASES: dict[str, tuple[str, str]] = {
    "تومان": ("TOMAN", "تومان"),
    "تومن": ("TOMAN", "تومان"),
    "irt": ("TOMAN", "تومان"),
    "toman": ("TOMAN", "تومان"),
    "ریال": ("RIAL", "ریال"),
    "irr": ("RIAL", "ریال"),
    "rial": ("RIAL", "ریال"),
    "دلار": ("USD", "دلار (USD)"),
    "دلار آزاد": ("USD", "دلار (USD)"),
    "usd": ("USD", "دلار (USD)"),
    "$": ("USD", "دلار (USD)"),
    "یورو": ("EUR_IRT", "یورو (EUR)"),
    "یورو آزاد": ("EUR_IRT", "یورو (EUR)"),
    "eur": ("EUR_IRT", "یورو (EUR)"),
    "پوند": ("GBP_IRT", "پوند (GBP)"),
    "پوند انگلیس": ("GBP_IRT", "پوند (GBP)"),
    "gbp": ("GBP_IRT", "پوند (GBP)"),
    "درهم": ("AED_IRT", "درهم امارات"),
    "درهم امارات": ("AED_IRT", "درهم امارات"),
    "aed": ("AED_IRT", "درهم امارات"),
    "لیر": ("TRY_IRT", "لیر ترکیه"),
    "لیر ترکیه": ("TRY_IRT", "لیر ترکیه"),
    "try": ("TRY_IRT", "لیر ترکیه"),
    "تتر": ("USDT", "تتر (USDT)"),
    "بیت": ("BTC", "بیت‌کوین (BTC)"),
    "بیت کوین": ("BTC", "بیت‌کوین (BTC)"),
    "بیت‌کوین": ("BTC", "بیت‌کوین (BTC)"),
    "بیتکوین": ("BTC", "بیت‌کوین (BTC)"),
    "اتریوم": ("ETH", "اتریوم (ETH)"),
    "اتر": ("ETH", "اتریوم (ETH)"),
    "تون": ("TON", "تون‌کوین (TON)"),
    "تون کوین": ("TON", "تون‌کوین (TON)"),
    "تون‌کوین": ("TON", "تون‌کوین (TON)"),
    "سولانا": ("SOL", "سولانا (SOL)"),
    "بایننس": ("BNB", "بایننس‌کوین (BNB)"),
    "ریپل": ("XRP", "ریپل (XRP)"),
    "ترون": ("TRX", "ترون (TRX)"),
    "دوج": ("DOGE", "دوج‌کوین (DOGE)"),
    "دوج کوین": ("DOGE", "دوج‌کوین (DOGE)"),
    "دوج‌کوین": ("DOGE", "دوج‌کوین (DOGE)"),
    "کاردانو": ("ADA", "کاردانو (ADA)"),
    "شیبا": ("SHIB", "شیبا اینو (SHIB)"),
    "لایت کوین": ("LTC", "لایت‌کوین (LTC)"),
    "لایت‌کوین": ("LTC", "لایت‌کوین (LTC)"),
    "سویی": ("SUI", "سویی (SUI)"),
    "پپه": ("PEPE", "پپه (PEPE)"),
    "گرم": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "گرم طلا": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "گرم طلای 18": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "گرم طلا 18": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "طلا": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "طلا18": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "طلای 18": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "طلای 18 عیار": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "طلای 24": ("GOLD24", "گرم طلای ۲۴ عیار"),
    "طلا 24": ("GOLD24", "گرم طلای ۲۴ عیار"),
    "gold": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "gold18": ("GOLD18", "گرم طلای ۱۸ عیار"),
    "gold24": ("GOLD24", "گرم طلای ۲۴ عیار"),
    "مثقال": ("MESGHAL", "مثقال طلا"),
    "مثقال طلا": ("MESGHAL", "مثقال طلا"),
    "mesghal": ("MESGHAL", "مثقال طلا"),
    "سکه": ("SEKEE", "سکه امامی"),
    "سکه امامی": ("SEKEE", "سکه امامی"),
    "سکه تمام": ("SEKEE", "سکه امامی"),
    "sekee": ("SEKEE", "سکه امامی"),
    "سکه بهار": ("SEKEB", "سکه بهار آزادی"),
    "سکه بهار آزادی": ("SEKEB", "سکه بهار آزادی"),
    "نیم سکه": ("NIM", "نیم سکه"),
    "ربع سکه": ("ROB", "ربع سکه"),
    "سکه گرمی": ("GERAMI", "سکه گرمی"),
    "نقره": ("SILVER999", "گرم نقره ۹۹۹"),
    "گرم نقره": ("SILVER999", "گرم نقره ۹۹۹"),
    "silver": ("SILVER999", "گرم نقره ۹۹۹"),
    "انس": ("XAU", "انس جهانی طلا"),
    "اونس": ("XAU", "انس جهانی طلا"),
    "انس طلا": ("XAU", "انس جهانی طلا"),
    "اونس طلا": ("XAU", "انس جهانی طلا"),
    "انس جهانی طلا": ("XAU", "انس جهانی طلا"),
    "xau": ("XAU", "انس جهانی طلا"),
    "انس نقره": ("XAG", "انس جهانی نقره"),
    "اونس نقره": ("XAG", "انس جهانی نقره"),
    "xag": ("XAG", "انس جهانی نقره"),
    "مس": ("COPPER_KG", "کیلوگرم مس جهانی"),
    "کیلو مس": ("COPPER_KG", "کیلوگرم مس جهانی"),
    "copper": ("COPPER_KG", "کیلوگرم مس جهانی"),
}
for _sym, (_fa, _, _) in COINS.items():
    _fa_low = _fa.lower()
    _UNIT_ALIASES.setdefault(_fa_low, (_sym, f"{_fa} ({_sym})"))
    _UNIT_ALIASES.setdefault(_fa_low.replace("\u200c", " "), (_sym, f"{_fa} ({_sym})"))
    _UNIT_ALIASES.setdefault(_fa_low.replace("\u200c", ""), (_sym, f"{_fa} ({_sym})"))

CONVERTER_QUICK_UNITS: dict[str, tuple[str, str]] = {
    "TOMAN": ("تومان", "تومان"),
    "RIAL": ("ریال", "ریال"),
    "GOLD18": ("🥇 گرم طلا ۱۸", "گرم طلای ۱۸ عیار"),
    "SEKEE": ("🪙 سکه امامی", "سکه امامی"),
    "USD": ("💲 دلار (USD)", "دلار (USD)"),
    "EUR_IRT": ("💶 یورو (EUR)", "یورو (EUR)"),
    "XAU": ("🌍 انس طلا", "انس جهانی طلا"),
    "COPPER_KG": ("🥉 کیلو مس", "کیلوگرم مس جهانی"),
    "BTC": ("🟠 BTC", "بیت‌کوین (BTC)"),
    "TON": ("💎 TON", "تون‌کوین (TON)"),
}

_CONV_FILLER_RE = re.compile(
    r"\b(?:من|حدود|تقریباً|تقریبا|مقدار|تعداد|فقط|الان|دارم|داریم|می‌خوام|میخوام|می‌خواهم|میخواهم|"
    r"تبدیل\s*کنم|تبدیلش\s*کن|تبدیل\s*کن|برام\s*تبدیل\s*کن|حساب\s*کن|چقدر\s*میشه|چقدر\s*میشود|چقد\s*میشه|چنده|میشه|"
    r"i\s+have|have|convert|please)\b",
    re.I,
)


def _strip_conv_fillers(text: str) -> str:
    cleaned = _CONV_FILLER_RE.sub(" ", text)
    cleaned = re.sub(r"[؟?!،]+|(?<!\d)\.(?!\d)", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def resolve_unit_token(raw: str) -> tuple[str, str] | None:
    clean = _strip_conv_fillers(normalize_digits(raw)).strip().lower()
    clean = re.sub(r"^(?:رو\s+)?(?:به|to|in)\s+", "", clean, flags=re.I).strip()
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        return None
    if clean in _UNIT_ALIASES:
        return _UNIT_ALIASES[clean]
    up = clean.upper().lstrip("$")
    if up in COINS:
        return up, f"{COINS[up][0]} ({up})"
    if up in STOCKS:
        return up, STOCKS[up][0]
    if _TICKER_RE.match(up):
        return up, up
    return None


def parse_conversion_query(text: str) -> tuple[float, tuple[str, str], tuple[str, str] | None] | None:
    norm = _strip_conv_fillers(normalize_digits(text))
    # Support natural shorthand like "$100 به تومان", "100$ به تومان", "100دلار به تومان", "2BTC به تومان"
    norm = re.sub(r"^\$\s*([0-9][0-9,\.]*(?:\s*(?:k|m|b))?)\b", r"\1 $", norm, flags=re.I)
    norm = re.sub(r"^([0-9][0-9,\.]*(?:\s*(?:k|m|b))?)\s*\$", r"\1 $", norm, flags=re.I)
    norm = re.sub(r"^([0-9][0-9,\.]*)([\u0600-\u06FF])", r"\1 \2", norm)
    norm = re.sub(r"^([0-9][0-9,\.]*)([A-Za-z]{2,10})(?=\s+(?:به|to|in)\b|\s*(?:->|←|=))", r"\1 \2", norm, flags=re.I)
    m = re.match(r"^([0-9][0-9,\.]*(?:\s*(?:هزار|میلیون|ملیون|میلیارد|ملیارد|k|m|b))?)\s+(.+)$", norm, re.I)
    if not m:
        return None
    amount = parse_number(m.group(1))
    if amount is None:
        return None
    rest = m.group(2).strip()
    parts = re.split(r"\s+(?:رو\s+)?(?:به|to|in)\s+|\s*(?:->|←|=)\s*", rest, maxsplit=1, flags=re.I)
    src = resolve_unit_token(parts[0])
    if not src:
        return None
    if len(parts) == 2 and parts[1].strip():
        dst = resolve_unit_token(parts[1])
        if dst is None:
            return None
    else:
        dst = None
    return amount, src, dst


def parse_have_statement(text: str) -> tuple[float, tuple[str, str]] | None:
    raw = normalize_digits(text).strip()
    if not raw or re.search(r"\s+(?:به|to|in)\s+|->|←|=", raw, re.I):
        return None
    parsed = parse_conversion_query(raw)
    if not parsed:
        return None
    amount, src, dst = parsed
    return (amount, src) if dst is None else None


_METALS_UNIT_CODES = frozenset(
    {
        "USD", "GOLD18", "GOLD24", "MESGHAL", "SEKEE", "SEKEB", "NIM", "ROB", "GERAMI",
        "SILVER999", "EUR_IRT", "GBP_IRT", "AED_IRT", "TRY_IRT", "XAU", "XAG", "BRENT", "COPPER_KG",
    }
)
_LOCAL_UNIT_CODES = frozenset(
    {
        "TOMAN", "RIAL", "GOLD18", "GOLD24", "MESGHAL", "SEKEE", "SEKEB", "NIM", "ROB",
        "GERAMI", "SILVER999", "EUR_IRT", "GBP_IRT", "AED_IRT", "TRY_IRT",
    }
)


def _needs_metals_snap(unit_code: str) -> bool:
    return unit_code in _METALS_UNIT_CODES or unit_code in STOCKS


async def _unit_value_in_toman_and_usd(
    unit_code: str,
    *,
    snap: MetalsSnapshot | None = None,
    usdt_toman: float | None = None,
    quotes_map: dict[str, CoinQuote] | None = None,
    stocks_map: dict[str, tuple[float, float | None, str]] | None = None,
) -> tuple[float | None, float | None, str]:
    if unit_code in ("TOMAN", "RIAL"):
        scale = 1.0 if unit_code == "TOMAN" else 0.1
        rate = usdt_toman
        src = "Nobitex"
        if rate is None and snap is not None:
            if snap.usdt_toman:
                rate, src = snap.usdt_toman, "Nobitex"
            elif snap.dollar_toman:
                rate, src = snap.dollar_toman, _metal_source(snap.items.get("USD_IRT"))
        if rate is None:
            rate = await fetch_usdt_toman()
            src = "Nobitex"
        return scale, (scale / rate if rate else None), (src if rate else "")

    if unit_code == "USD":
        s = snap if snap is not None else await get_metals_and_gold()
        rate = s.dollar_toman or s.usdt_toman or usdt_toman
        src = _metal_source(s.items.get("USD_IRT")) if s.dollar_toman else ("Nobitex" if (s.usdt_toman or usdt_toman) else "")
        return rate, 1.0, src

    if unit_code in ("GOLD18", "GOLD24", "MESGHAL", "SEKEE", "SEKEB", "NIM", "ROB", "GERAMI", "SILVER999", "EUR_IRT", "GBP_IRT", "AED_IRT", "TRY_IRT"):
        s = snap if snap is not None else await get_metals_and_gold()
        mq = s.items.get(unit_code)
        if not mq:
            return None, None, ""
        usd_rate = s.dollar_toman or s.usdt_toman or usdt_toman
        return mq.price, (mq.price / usd_rate if usd_rate else None), _metal_source(mq)

    if unit_code in ("XAU", "XAG", "BRENT"):
        s = snap if snap is not None else await get_metals_and_gold()
        mq = s.items.get(unit_code)
        if not mq:
            return None, None, ""
        usd_rate = s.dollar_toman or s.usdt_toman or usdt_toman
        return (mq.price * usd_rate if usd_rate else None), mq.price, _metal_source(mq)

    if unit_code == "COPPER_KG":
        s = snap if snap is not None else await get_metals_and_gold()
        mq = s.items.get("COPPER")
        if not mq:
            return None, None, ""
        usd_per_kg = mq.price * _LB_PER_KG
        usd_rate = s.dollar_toman or s.usdt_toman or usdt_toman
        return (usd_per_kg * usd_rate if usd_rate else None), usd_per_kg, mq.source

    if unit_code in STOCKS:
        st = stocks_map.get(unit_code) if stocks_map is not None else None
        if st is None and stocks_map is None:
            st = await get_stock_quote(unit_code)
        if not st:
            return None, None, ""
        s = snap if snap is not None else await get_metals_and_gold()
        usd_rate = s.dollar_toman or s.usdt_toman or usdt_toman
        return (st[0] * usd_rate if usd_rate else None), st[0], st[2]

    q = quotes_map.get(unit_code) if quotes_map is not None else None
    if q is None and quotes_map is None:
        q = await get_quote(unit_code, _toman_rate=usdt_toman)
    if not q:
        return None, None, ""
    toman_rate = q.toman_per_usd or usdt_toman or (snap.usdt_toman if snap else None)
    toman_val = q.price_usd * toman_rate if toman_rate else None
    src = f"{q.source}+Nobitex" if toman_val else q.source
    return toman_val, q.price_usd, src


def _build_pair_conversion(
    amount: float,
    src_code: str,
    src_label: str,
    src_toman: float | None,
    src_usd: float | None,
    src_name: str,
    dst_code: str,
    dst_label: str,
    dst_toman: float | None,
    dst_usd: float | None,
    dst_name: str,
) -> ConversionResult | None:
    if dst_toman is None and dst_usd is None:
        return None
    total_usd = (amount * src_usd) if src_usd is not None else None
    total_toman = (amount * src_toman) if src_toman is not None else None
    total_rial = (total_toman * 10.0) if total_toman is not None else None

    prefer_toman = src_code in _LOCAL_UNIT_CODES or dst_code in _LOCAL_UNIT_CODES
    if prefer_toman and src_toman is not None and dst_toman is not None and dst_toman > 0:
        rate = src_toman / dst_toman
    elif src_usd is not None and dst_usd is not None and dst_usd > 0:
        rate = src_usd / dst_usd
    elif src_toman is not None and dst_toman is not None and dst_toman > 0:
        rate = src_toman / dst_toman
    else:
        return None

    res_val = amount * rate
    srcs = " / ".join(dict.fromkeys(s for s in (src_name, dst_name) if s))
    return ConversionResult(
        amount=amount, from_label=src_label, to_label=dst_label, result=res_val,
        unit_rate_text=f"1 {src_label} = {format_amount(rate)} {dst_label}",
        usd_value=total_usd, toman_value=total_toman, rial_value=total_rial,
        sources=srcs or "Live Market", timestamp=_now_str(),
    )


_INSTANT_UNITS = {*COINS, "TOMAN", "RIAL", "USD", "GOLD18", "SEKEE"}


def _snapshot_conversion(snapshot: dict, amount: float, src_code: str, src_label: str,
                         target: str, label: str) -> ConversionResult | None:
    from modules.crypto.market import convert_snapshot
    result = convert_snapshot(snapshot, amount, src_code, target)
    if result is None:
        return None
    sources = " / ".join(dict.fromkeys(
        f"{row['source']} ({row['updated_at'] or 'زمان نرخ اعلام نشده؛ دریافت: ' + row['fetched_at']})"
        for row in result["quotes"]))
    return ConversionResult(amount, src_label, label, result["result"],
        f"1 {src_label} = {format_amount(result['rate'])} {label}", result["usd_value"], result["toman_value"],
        result["toman_value"] * 10 if result["toman_value"] is not None else None,
        sources or "تبدیل ثابت واحد", snapshot["fetched_at"])


async def convert_from_units(
    amount: float,
    src_code: str,
    src_label: str,
    dst_code: str | None = None,
    dst_label: str | None = None,
) -> ConversionResult | None:
    if not math.isfinite(amount) or amount <= 0:
        return None

    target = dst_code or ("USD" if src_code in ("TOMAN", "RIAL") else "TOMAN")
    if src_code in _INSTANT_UNITS and target in _INSTANT_UNITS:
        from modules.crypto.market import shared_feed
        snapshot = await shared_feed().snapshot()
        label = dst_label or ("دلار (USD)" if target == "USD" else "تومان")
        return _snapshot_conversion(snapshot, amount, src_code, src_label, target, label)

    need_snap = _needs_metals_snap(src_code) or (dst_code is not None and _needs_metals_snap(dst_code))
    snap: MetalsSnapshot | None = None
    usdt_rate: float | None = None

    if dst_code is None or dst_label is None:
        if need_snap:
            snap = await get_metals_and_gold()
            usdt_rate = snap.usdt_toman
        src_toman, src_usd, src_name = await _unit_value_in_toman_and_usd(src_code, snap=snap, usdt_toman=usdt_rate)
        if src_code in ("TOMAN", "RIAL") and src_usd is None:
            # Fall back to TGJU dollar rate if Nobitex was unavailable
            snap = snap if snap is not None else await get_metals_and_gold()
            if snap.dollar_toman:
                scale = 1.0 if src_code == "TOMAN" else 0.1
                src_usd = scale / snap.dollar_toman
                src_name = _metal_source(snap.items.get("USD_IRT"))
        if src_toman is None and src_usd is None:
            return None

        total_usd = (amount * src_usd) if src_usd is not None else None
        total_toman = (amount * src_toman) if src_toman is not None else None
        total_rial = (total_toman * 10.0) if total_toman is not None else None

        if src_code in ("TOMAN", "RIAL"):
            if total_usd is None:
                return None
            dst_label = "دلار (USD)"
            res_val = total_usd
            unit_rate = f"1 {src_label} ≈ {format_usd(src_usd)}" if src_usd else ""
        elif total_toman is not None:
            dst_label = "تومان"
            res_val = total_toman
            unit_rate = f"1 {src_label} = {format_toman(src_toman)}"
        elif total_usd is not None:
            dst_label = "دلار (USD)"
            res_val = total_usd
            unit_rate = f"1 {src_label} = {format_usd(src_usd)}" if src_usd else ""
        else:
            return None
        return ConversionResult(
            amount=amount, from_label=src_label, to_label=dst_label, result=res_val,
            unit_rate_text=unit_rate, usd_value=total_usd, toman_value=total_toman,
            rial_value=total_rial, sources=src_name or "Live Market", timestamp=_now_str(),
        )

    # Pair conversion: fetch shared snapshot & distinct assets concurrently (zero redundant calls)
    codes = list(dict.fromkeys((src_code, dst_code)))
    crypto_codes = [c for c in codes if c not in _METALS_UNIT_CODES and c not in ("TOMAN", "RIAL") and c not in STOCKS]
    stock_codes = [c for c in codes if c in STOCKS]

    tasks: list[asyncio.Task] = []
    snap_idx = -1
    if need_snap:
        snap_idx = len(tasks)
        tasks.append(asyncio.create_task(get_metals_and_gold()))
    crypto_idxs: dict[str, int] = {}
    for c in crypto_codes:
        crypto_idxs[c] = len(tasks)
        tasks.append(asyncio.create_task(get_quote(c)))
    stock_idxs: dict[str, int] = {}
    for s in stock_codes:
        stock_idxs[s] = len(tasks)
        tasks.append(asyncio.create_task(get_stock_quote(s)))

    fetched = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
    if snap_idx >= 0 and isinstance(fetched[snap_idx], MetalsSnapshot):
        snap = fetched[snap_idx]
        usdt_rate = snap.usdt_toman

    quotes_map: dict[str, CoinQuote] = {}
    for c, idx in crypto_idxs.items():
        if isinstance(fetched[idx], CoinQuote):
            quotes_map[c] = fetched[idx]
            if usdt_rate is None and quotes_map[c].toman_per_usd:
                usdt_rate = quotes_map[c].toman_per_usd

    stocks_map: dict[str, tuple[float, float | None, str]] = {}
    for s, idx in stock_idxs.items():
        if isinstance(fetched[idx], tuple):
            stocks_map[s] = fetched[idx]

    src_toman, src_usd, src_name = await _unit_value_in_toman_and_usd(
        src_code, snap=snap, usdt_toman=usdt_rate, quotes_map=quotes_map, stocks_map=stocks_map,
    )
    if src_toman is None and src_usd is None:
        return None
    dst_toman, dst_usd, dst_name = await _unit_value_in_toman_and_usd(
        dst_code, snap=snap, usdt_toman=usdt_rate, quotes_map=quotes_map, stocks_map=stocks_map,
    )
    return _build_pair_conversion(
        amount, src_code, src_label, src_toman, src_usd, src_name,
        dst_code, dst_label, dst_toman, dst_usd, dst_name,
    )


async def convert_value(text: str) -> ConversionResult | None:
    parsed = parse_conversion_query(text)
    if not parsed:
        return None
    amount, (src_code, src_label), dst_pair = parsed
    dst_code, dst_label = dst_pair if dst_pair else (None, None)
    return await convert_from_units(amount, src_code, src_label, dst_code, dst_label)


async def convert_to_all_summary(amount: float, src_code: str, src_label: str) -> str | None:
    """Convert `amount` of `src_code` into Toman, Rial, USD, Gold 18K, BTC, and TON with 1 coalesced fetch wave."""
    if not math.isfinite(amount) or amount <= 0:
        return None
    targets = [
        ("TOMAN", "تومان", "🇮🇷"),
        ("RIAL", "ریال", "🧾"),
        ("USD", "دلار (USD)", "💲"),
        ("GOLD18", "گرم طلای ۱۸ عیار", "🥇"),
        ("BTC", "بیت‌کوین (BTC)", "🟠"),
        ("TON", "تون‌کوین (TON)", "💎"),
    ]
    active = [t for t in targets if t[0] != src_code]

    if src_code in _INSTANT_UNITS:
        from modules.crypto.market import shared_feed
        snapshot = await shared_feed().snapshot()
        valid = [(ico, label, result) for code, label, ico in active
                 if (result := _snapshot_conversion(snapshot, amount, src_code, src_label, code, label)) is not None]
        return _format_conversion_summary(amount, src_label, valid, snapshot["fetched_at"])

    # Fetch 1 shared MetalsSnapshot + each distinct needed crypto/stock quote ONCE in parallel
    all_codes = list(dict.fromkeys([src_code, *(dc for dc, _, _ in active)]))
    crypto_codes = [c for c in all_codes if c not in _METALS_UNIT_CODES and c not in ("TOMAN", "RIAL") and c not in STOCKS]
    stock_codes = [c for c in all_codes if c in STOCKS]

    tasks: list[asyncio.Task] = [asyncio.create_task(get_metals_and_gold())]
    crypto_idxs: dict[str, int] = {}
    for c in crypto_codes:
        crypto_idxs[c] = len(tasks)
        tasks.append(asyncio.create_task(get_quote(c)))
    stock_idxs: dict[str, int] = {}
    for s in stock_codes:
        stock_idxs[s] = len(tasks)
        tasks.append(asyncio.create_task(get_stock_quote(s)))

    fetched = await asyncio.gather(*tasks, return_exceptions=True)
    snap: MetalsSnapshot | None = fetched[0] if isinstance(fetched[0], MetalsSnapshot) else None
    usdt_rate: float | None = snap.usdt_toman if snap else None

    quotes_map: dict[str, CoinQuote] = {}
    for c, idx in crypto_idxs.items():
        if isinstance(fetched[idx], CoinQuote):
            quotes_map[c] = fetched[idx]
            if usdt_rate is None and quotes_map[c].toman_per_usd:
                usdt_rate = quotes_map[c].toman_per_usd

    stocks_map: dict[str, tuple[float, float | None, str]] = {}
    for s, idx in stock_idxs.items():
        if isinstance(fetched[idx], tuple):
            stocks_map[s] = fetched[idx]

    src_toman, src_usd, src_name = await _unit_value_in_toman_and_usd(
        src_code, snap=snap, usdt_toman=usdt_rate, quotes_map=quotes_map, stocks_map=stocks_map,
    )
    if src_toman is None and src_usd is None:
        return None

    valid: list[tuple[str, str, ConversionResult]] = []
    for dc, dl, ico in active:
        dst_toman, dst_usd, dst_name = await _unit_value_in_toman_and_usd(
            dc, snap=snap, usdt_toman=usdt_rate, quotes_map=quotes_map, stocks_map=stocks_map,
        )
        res = _build_pair_conversion(
            amount, src_code, src_label, src_toman, src_usd, src_name,
            dc, dl, dst_toman, dst_usd, dst_name,
        )
        if res is not None:
            valid.append((ico, dl, res))

    return _format_conversion_summary(amount, src_label, valid, _now_str())


def _format_conversion_summary(amount: float, src_label: str,
                               valid: list[tuple[str, str, ConversionResult]], timestamp: str) -> str | None:
    if not valid:
        return None
    lines = [
        "🌐 تبدیل جامع لحظه‌ای",
        f"📥 دارایی شما: {format_amount(amount)} {src_label}",
        "",
    ]
    srcs: set[str] = set()
    for ico, dl, r in valid:
        if dl == "تومان":
            val_s = format_toman(r.result)
        elif dl == "ریال":
            val_s = format_rial(r.result)
        elif dl == "دلار (USD)":
            val_s = format_usd(r.result)
        else:
            val_s = f"{format_amount(r.result)} {dl}"
        lines.append(f"{ico} {dl}: {val_s}")
        if r.sources:
            srcs.add(r.sources)
    lines.append("")
    lines.extend(f"📡 نرخ استفاده‌شده: {source}" for source in sorted(srcs))
    lines.append(f"🕒 زمان دریافت: {timestamp}")
    return "\n".join(lines)


# ---------- Clean Persian Formatting (UI-agnostic plain text; HTML cards built in handler.py) ----------


def format_quote(q: CoinQuote) -> str:
    ico = COINS[q.symbol][2] if q.symbol in COINS else "🪙"
    lines = [
        f"{ico} {q.name_fa} ({q.symbol})",
        f"💵 قیمت لحظه‌ای: {format_usd(q.price_usd)}",
    ]
    if q.toman_per_usd:
        lines.append(f"🇮🇷 معادل تومانی: {format_toman(q.price_usd * q.toman_per_usd)}")

    tf_parts: list[str] = []
    if q.change_24h is not None:
        tf_parts.append(f"24h: {_fmt_pct(q.change_24h)}")
    if q.change_7d is not None:
        tf_parts.append(f"7d: {_fmt_pct(q.change_7d)}")
    if q.change_30d is not None:
        tf_parts.append(f"30d: {_fmt_pct(q.change_30d)}")
    if tf_parts:
        lines.append("📊 تغییرات: " + " | ".join(tf_parts))

    if q.high_24h and q.low_24h:
        lines.append(f"↕️ بازه ۲۴ ساعته: {format_usd(q.low_24h)} تا {format_usd(q.high_24h)}")

    cap_parts: list[str] = []
    if q.market_cap:
        cap_parts.append(f"ارزش بازار: {format_compact_usd(q.market_cap)}")
    if q.volume_24h:
        cap_parts.append(f"حجم 24h: {format_compact_usd(q.volume_24h)}")
    if cap_parts:
        lines.append("💼 " + " | ".join(cap_parts))

    meta_parts = []
    if q.source:
        meta_parts.append(f"منبع: {q.source}")
    if q.fetched_at:
        meta_parts.append(f"زمان دریافت: {q.fetched_at}")
    if q.updated_at:
        meta_parts.append(f"آخرین اعلام منبع: {q.updated_at}")
    if meta_parts:
        lines.append("📡 " + " | ".join(meta_parts))
    return "\n".join(lines)


def format_overview(
    quotes: list[CoinQuote],
    dollar_toman: float | None = None,
    mood: MarketMood | None = None,
    snap: MetalsSnapshot | None = None,
) -> str:
    lines = [f"🌐 نمای کلی بازار زنده ({len(quotes)} ارز برتر)"]
    if mood:
        mood_parts: list[str] = []
        if mood.fng_value is not None:
            mood_parts.append(f"🧭 ترس و طمع: {mood.fng_value}/100 ({mood.fng_label})")
        if mood.btc_dominance is not None:
            mood_parts.append(f"🟠 دامیننس BTC: {mood.btc_dominance:.1f}%")
        if mood.total_mcap_usd:
            mc_str = format_compact_usd(mood.total_mcap_usd)
            if mood.mcap_change_24h is not None:
                mc_str += f" ({_fmt_pct(mood.mcap_change_24h)})"
            mood_parts.append(f"💼 ارزش کل بازار: {mc_str}")
        if mood_parts:
            lines.append("")
            lines.extend(mood_parts)

    lines.append("")
    for q in quotes[:8]:
        ico = COINS[q.symbol][2] if q.symbol in COINS else "🪙"
        chg_str = f" ({_fmt_pct(q.change_24h)})" if q.change_24h is not None else ""
        lines.append(f"{ico} {q.symbol}: {format_usd(q.price_usd)}{chg_str}")

    with_chg = [q for q in quotes if q.change_24h is not None and q.symbol != "USDT"]
    if with_chg:
        top_up = sorted(with_chg, key=lambda x: x.change_24h or 0, reverse=True)[:3]
        top_dn = sorted(with_chg, key=lambda x: x.change_24h or 0)[:2]
        fmt_p = lambda v: f"{'+' if v >= 0 else ''}{v:.1f}%"
        lines.append("")
        lines.append("🏆 بهترین‌ها (24h): " + " | ".join(f"{q.symbol} ({fmt_p(q.change_24h or 0)})" for q in top_up))
        lines.append("📉 بدترین‌ها (24h): " + " | ".join(f"{q.symbol} ({fmt_p(q.change_24h or 0)})" for q in top_dn))

    metals_lines: list[str] = []
    if snap and snap.items:
        if "XAU" in snap.items:
            metals_lines.append(f"🥇 انس جهانی طلا: {format_usd(snap.items['XAU'].price)}")
        if "COPPER" in snap.items:
            metals_lines.append(f"🥉 مس جهانی: {format_usd(snap.items['COPPER'].price)}/پوند")
        if "XAG" in snap.items:
            metals_lines.append(f"🥈 انس نقره: {format_usd(snap.items['XAG'].price)}")
        if "GOLD18" in snap.items:
            metals_lines.append(f"✨ طلا ۱۸ عیار ایران: {format_toman(snap.items['GOLD18'].price)}")
        if "SEKEE" in snap.items:
            metals_lines.append(f"🪙 سکه امامی: {format_toman(snap.items['SEKEE'].price)}")
        for code in ("XAU", "COPPER", "XAG", "GOLD18", "SEKEE", "USD_IRT"):
            quote = snap.items.get(code)
            if quote and quote.source == "TGJU":
                metals_lines.append(f"{quote.name_fa} — {_price_updated(quote)}")
    if dollar_toman:
        metals_lines.append(f"💲 دلار آزاد: {format_toman(dollar_toman)}")
    if snap and snap.usdt_toman:
        metals_lines.append(f"💵 تتر: {format_toman(snap.usdt_toman)}")
    if metals_lines:
        lines.append("")
        lines.extend(metals_lines)

    lines.append(f"🕒 بروزرسانی: {_now_str()}")
    return "\n".join(lines)


def format_gainers(quotes: list[CoinQuote]) -> str:
    """Format 24h Progress & Drop strictly ordered: بهترین‌ها FIRST, بدترین‌ها AFTER."""
    with_chg = [q for q in quotes if q.change_24h is not None and q.symbol != "USDT"]
    if not with_chg:
        return "⚠️ دریافت آمار تغییرات زنده بازار موقتاً ممکن نشد."
    top_up = sorted(with_chg, key=lambda x: x.change_24h or 0, reverse=True)[:5]
    top_dn = sorted(with_chg, key=lambda x: x.change_24h or 0)[:5]
    lines = [
        f"📈 پیشرفت و افت ۲۴ ساعته (از بین {len(quotes)} ارز برتر)",
        "",
        "🏆 بهترین‌ها (بیشترین رشد):",
    ]
    for i, q in enumerate(top_up, 1):
        d7 = f" | 7d: {_fmt_pct(q.change_7d)}" if q.change_7d is not None else ""
        lines.append(f"{i}. {q.symbol} ({q.name_fa}): {format_usd(q.price_usd)} — 🟢 {_fmt_pct(q.change_24h)}{d7}")
    lines.append("")
    lines.append("📉 بدترین‌ها (بیشترین افت):")
    for i, q in enumerate(top_dn, 1):
        d7 = f" | 7d: {_fmt_pct(q.change_7d)}" if q.change_7d is not None else ""
        lines.append(f"{i}. {q.symbol} ({q.name_fa}): {format_usd(q.price_usd)} — 🔴 {_fmt_pct(q.change_24h)}{d7}")
    lines.append("")
    lines.append(f"🕒 بروزرسانی: {_now_str()}")
    return "\n".join(lines)


def format_metals(snap: MetalsSnapshot) -> str:
    """Show Gold, Copper, Silver FIRST — clearly structured into بازارهای جهانی and بازار ایران."""
    if not snap.items:
        return "⚠️ دریافت قیمت زنده طلا، مس و نقره موقتاً ممکن نشد. لطفاً لحظاتی بعد دوباره امتحان کنید."
    lines = ["🥇 قیمت لحظه‌ای طلا، مس و نقره"]

    def _row(code: str, icon: str) -> None:
        m = snap.items.get(code)
        if not m:
            return
        chg = ""
        if m.change_pct is not None and m.change_pct != 0:
            sign = "+" if m.change_pct > 0 else ""
            chg = f" ({sign}{m.change_pct:.2f}%)"
        if m.unit == "TOMAN":
            p_str = format_toman(m.price)
        elif m.unit == "USD/lb":
            kg_usd = m.price * _LB_PER_KG
            p_str = f"{format_usd(m.price)}/پوند ({format_usd(kg_usd)}/کیلو)"
            usd_rate = snap.dollar_toman or snap.usdt_toman
            if usd_rate:
                p_str += f" ≈ {format_toman(kg_usd * usd_rate)}/کیلو"
        else:
            p_str = format_usd(m.price)
        lines.append(f"{icon} {m.name_fa}: {p_str}{chg}")
        if m.source == "TGJU":
            lines.append(f"  {_price_updated(m)}")

    # 1. Global Markets FIRST (Gold -> Copper -> Silver -> Brent)
    global_order = (("XAU", "🥇"), ("COPPER", "🥉"), ("XAG", "🥈"), ("BRENT", "🛢"))
    if any(c in snap.items for c, _ in global_order):
        lines.append("")
        lines.append("🌍 بازارهای جهانی")
        for c, ico in global_order:
            _row(c, ico)

    # 2. Iranian Market SECOND (Gold 18K/24K/Mesghal -> Silver 999 -> Coins -> Reference FX)
    iran_metals = (("GOLD18", "🥇"), ("GOLD24", "✨"), ("MESGHAL", "⚖️"), ("SILVER999", "🥈"))
    iran_coins = (("SEKEE", "🪙"), ("SEKEB", "🟡"), ("NIM", "🌓"), ("ROB", "🌘"), ("GERAMI", "🔸"))
    iran_fx = (("USD_IRT", "💲"), ("EUR_IRT", "💶"), ("GBP_IRT", "💷"), ("AED_IRT", "🇦🇪"), ("TRY_IRT", "🇹🇷"))
    if any(c in snap.items for c, _ in (*iran_metals, *iran_coins, *iran_fx)) or snap.usdt_toman:
        lines.append("")
        lines.append("🇮🇷 بازار ایران")
        for c, ico in iran_metals:
            _row(c, ico)
        for c, ico in iran_coins:
            _row(c, ico)
        for c, ico in iran_fx:
            _row(c, ico)
        if snap.usdt_toman:
            lines.append(f"💵 تتر (Nobitex): {format_toman(snap.usdt_toman)}")

    srcs = sorted({m.source for m in snap.items.values() if m.source})
    lines.append("")
    lines.append(f"📡 منابع: {', '.join(srcs)} | 🕒 زمان دریافت: {snap.fetched_at}")
    return "\n".join(lines)


def format_conversion(res: ConversionResult) -> str:
    if res.to_label == "تومان":
        main_out = format_toman(res.result)
    elif res.to_label == "ریال":
        main_out = format_rial(res.result)
    elif res.to_label == "دلار (USD)":
        main_out = format_usd(res.result)
    else:
        main_out = f"{format_amount(res.result)} {res.to_label}"

    lines = [
        "💱 نتیجه تبدیل لحظه‌ای",
        f"📥 {format_amount(res.amount)} {res.from_label}",
        f"📤 معادل: {main_out}",
    ]
    if res.usd_value is not None and res.to_label != "دلار (USD)":
        lines.append(f"💵 معادل دلار: {format_usd(res.usd_value)}")
    if res.toman_value is not None and res.to_label != "تومان":
        lines.append(f"🇮🇷 معادل تومان: {format_toman(res.toman_value)}")
    if res.rial_value is not None and res.to_label != "ریال":
        lines.append(f"🧾 معادل ریال: {format_rial(res.rial_value)}")
    if res.unit_rate_text:
        lines.append("")
        lines.append(f"📐 نرخ واحد: {res.unit_rate_text}")
    lines.append(f"📡 منبع زنده: {res.sources} | 🕒 {res.timestamp}")
    return "\n".join(lines)


# ---------- Real Live 7-Day Price History (ZERO fabricated data points) ----------


async def fetch_coin_history(symbol: str, days: int = 7, *, force: bool = False,
                             source: str = "") -> tuple[list[float], str] | None:
    """Read USD history from the active shared exchange, never race other charts."""
    sym = (symbol or "").strip().upper()
    if sym not in COINS or days not in (1, 7, 30, 365):
        return None
    from modules.crypto.market import shared_feed
    data = await shared_feed().history(sym, days, force=force, source=source)
    return ([row[1] for row in data["points"]], data["source"]) if data["status"] == "ok" else None

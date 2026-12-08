"""FINAL FROZEN Live Market & Converter service: 30 coins (24h/7d/30d), Gold/Copper/Silver (Global & Iran), Best/Worst Movers, and Conversational Converter.

100% real keyless public feeds — ZERO paid API keys, ZERO fabricated or hardcoded prices.
"""
from __future__ import annotations

import asyncio
import html
import re
import time
from dataclasses import dataclass
from datetime import datetime

import aiohttp

from core.config import settings
from utils.cache import TTLCache
from utils.http import http_session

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
_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٬،", "01234567890123456789,,")
_LB_PER_KG = 2.20462262185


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
_TOMAN_CACHE: TTLCache[str, float] = TTLCache(ttl_seconds=TOMAN_CACHE_TTL, max_size=8)
_LAST_TOMAN: float | None = None
_METALS_CACHE: TTLCache[str, MetalsSnapshot] = TTLCache(ttl_seconds=METALS_CACHE_TTL, max_size=8)
_MOOD_CACHE: TTLCache[str, MarketMood] = TTLCache(ttl_seconds=MOOD_CACHE_TTL, max_size=8)
_STOCK_CACHE: TTLCache[str, tuple[float, float | None, str]] = TTLCache(ttl_seconds=STOCK_CACHE_TTL, max_size=128)


def clear_cache() -> None:
    global _LAST_TOMAN
    _QUOTE_CACHE.clear()
    _STALE_QUOTES.clear()
    _STOCK_CACHE.clear()
    _TOMAN_CACHE.clear()
    _LAST_TOMAN = None
    _METALS_CACHE.clear()
    _MOOD_CACHE.clear()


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


async def fetch_usdt_toman(force: bool = False) -> float | None:
    """Fetch live USDT price in Iranian Toman via keyless Nobitex public orderbook."""
    global _LAST_TOMAN
    if not force:
        cached = _TOMAN_CACHE.get("usdt_toman")
        if cached is not None:
            return cached
    url = "https://apiv2.nobitex.ir/v3/orderbook/USDTIRT"
    try:
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, proxy=req_proxy) as r:
                if r.status != 200:
                    return _LAST_TOMAN
                data = await r.json(content_type=None)
        raw_rial = float(data.get("lastTradePrice") or 0)
        if raw_rial > 10000:
            toman = raw_rial / 10.0
            _TOMAN_CACHE.set("usdt_toman", toman)
            _LAST_TOMAN = toman
            return toman
    except Exception:
        pass
    return _LAST_TOMAN


async def get_market_mood(force: bool = False) -> MarketMood | None:
    """Fetch live Fear & Greed (alternative.me) + Global Market Cap & BTC/ETH Dominance (CoinGecko)."""
    if not force:
        cached = _MOOD_CACHE.get("mood")
        if cached is not None:
            return cached

    async def _fng():
        url = "https://api.alternative.me/fng/?limit=1"
        try:
            timeout = aiohttp.ClientTimeout(total=6, connect=3)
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
            timeout = aiohttp.ClientTimeout(total=6, connect=3)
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


async def _fetch_coingecko(symbol: str) -> CoinQuote | None:
    meta = COINS.get(symbol)
    if not meta:
        return None
    name_fa, cg_id, _ = meta
    url = "https://api.coingecko.com/api/v3/coins/markets"
    params = {"vs_currency": "usd", "ids": cg_id, "price_change_percentage": "24h,7d,30d"}
    try:
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params=params, proxy=req_proxy) as r:
                if r.status == 200:
                    rows = await r.json(content_type=None)
                    if isinstance(rows, list) and rows and rows[0].get("current_price") is not None:
                        row = rows[0]
                        return CoinQuote(
                            symbol=symbol,
                            name_fa=name_fa,
                            price_usd=float(row["current_price"]),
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
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with http_session(url2, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url2, params=params2, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
        row = data.get(cg_id) or {}
        if "usd" not in row:
            return None
        chg = row.get("usd_24h_change")
        return CoinQuote(
            symbol=symbol,
            name_fa=name_fa,
            price_usd=float(row["usd"]),
            change_24h=float(chg) if chg is not None else None,
            source="CoinGecko",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def _fetch_kraken_usdt() -> CoinQuote | None:
    """Real live USDT/USD spot quote via Kraken public ticker (never hardcoded $1.00)."""
    url = "https://api.kraken.com/0/public/Ticker"
    try:
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params={"pair": "USDTZUSD"}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
        res = data.get("result") or {}
        row = next(iter(res.values()), None)
        if not row or not row.get("c"):
            return None
        last = float(row["c"][0])
        op = float(row.get("o") or 0)
        chg = ((last - op) / op * 100.0) if op > 0 else None
        return CoinQuote(
            symbol="USDT",
            name_fa="تتر",
            price_usd=last,
            change_24h=chg,
            high_24h=float(row["h"][1]) if row.get("h") else None,
            low_24h=float(row["l"][1]) if row.get("l") else None,
            source="Kraken",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def _fetch_binance(symbol: str) -> CoinQuote | None:
    if symbol == "USDT":
        return None
    url = "https://api.binance.com/api/v3/ticker/24hr"
    try:
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params={"symbol": f"{symbol}USDT"}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                d = await r.json(content_type=None)
        if not d.get("lastPrice"):
            return None
        name_fa = COINS[symbol][0] if symbol in COINS else symbol
        return CoinQuote(
            symbol=symbol,
            name_fa=name_fa,
            price_usd=float(d["lastPrice"]),
            change_24h=float(d["priceChangePercent"]) if d.get("priceChangePercent") is not None else None,
            high_24h=float(d["highPrice"]) if d.get("highPrice") else None,
            low_24h=float(d["lowPrice"]) if d.get("lowPrice") else None,
            volume_24h=float(d["quoteVolume"]) if d.get("quoteVolume") else None,
            source="Binance",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def _fetch_okx(symbol: str) -> CoinQuote | None:
    if symbol == "USDT":
        return None
    url = "https://www.okx.com/api/v5/market/ticker"
    try:
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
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
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params={"symbol": f"{symbol}-USDT"}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                payload = await r.json(content_type=None)
        d = payload.get("data") or {}
        if not d.get("last"):
            return None
        rate = d.get("changeRate")
        name_fa = COINS[symbol][0] if symbol in COINS else symbol
        return CoinQuote(
            symbol=symbol,
            name_fa=name_fa,
            price_usd=float(d["last"]),
            change_24h=float(rate) * 100.0 if rate is not None else None,
            high_24h=float(d["high"]) if d.get("high") else None,
            low_24h=float(d["low"]) if d.get("low") else None,
            volume_24h=float(d["volValue"]) if d.get("volValue") else None,
            source="KuCoin",
            fetched_at=_now_str(),
        )
    except Exception:
        return None


async def get_quote(symbol: str, *, force: bool = False) -> CoinQuote | None:
    """Fetch 100% live quote for `symbol` (45s TTL cache, keyless multi-source fallback, never fabricated)."""
    sym = (symbol or "").strip().upper().lstrip("$")
    if not _TICKER_RE.match(sym):
        return None
    if not force:
        cached = _QUOTE_CACHE.get(sym)
        if cached is not None:
            return cached

    toman_task = asyncio.create_task(fetch_usdt_toman(force=force))
    quote: CoinQuote | None = None
    if sym == "USDT":
        for fn in (_fetch_coingecko, lambda _: _fetch_kraken_usdt()):
            quote = await fn(sym)
            if quote is not None:
                break
    else:
        for fn in (_fetch_binance, _fetch_okx, _fetch_coingecko, _fetch_kucoin):
            quote = await fn(sym)
            if quote is not None:
                break

    toman_rate = await toman_task
    if quote is None:
        return None
    prev_q = _STALE_QUOTES.get(sym)
    enriched = CoinQuote(
        symbol=quote.symbol,
        name_fa=quote.name_fa,
        price_usd=quote.price_usd,
        change_24h=quote.change_24h,
        change_7d=quote.change_7d if quote.change_7d is not None else (prev_q.change_7d if prev_q else None),
        change_30d=quote.change_30d if quote.change_30d is not None else (prev_q.change_30d if prev_q else None),
        high_24h=quote.high_24h,
        low_24h=quote.low_24h,
        market_cap=quote.market_cap if quote.market_cap is not None else (prev_q.market_cap if prev_q else None),
        volume_24h=quote.volume_24h if quote.volume_24h is not None else (prev_q.volume_24h if prev_q else None),
        source=quote.source,
        toman_per_usd=toman_rate,
        fetched_at=quote.fetched_at or _now_str(),
    )
    _QUOTE_CACHE.set(sym, enriched)
    _STALE_QUOTES[sym] = enriched
    return enriched


async def get_market_overview(force: bool = False) -> list[CoinQuote]:
    """Fetch live prices + 24h/7d/30d for all 34 curated coins in 1 batch."""
    toman_rate = await fetch_usdt_toman(force=force)
    if not force:
        cached_all = [q for s in COINS if (q := _QUOTE_CACHE.get(s)) is not None]
        if len(cached_all) == len(COINS):
            return cached_all

    id_to_sym = {cg_id: sym for sym, (_, cg_id, _) in COINS.items()}
    ids = ",".join(id_to_sym.keys())
    ts = _now_str()
    by_sym: dict[str, CoinQuote] = {}

    url_mkt = "https://api.coingecko.com/api/v3/coins/markets"
    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=4)
        async with http_session(url_mkt, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(
                url_mkt,
                params={"vs_currency": "usd", "ids": ids, "price_change_percentage": "24h,7d,30d", "per_page": "50"},
                proxy=req_proxy,
            ) as r:
                if r.status == 200:
                    rows = await r.json(content_type=None)
                    if isinstance(rows, list):
                        for row in rows:
                            sym = id_to_sym.get(row.get("id") or "")
                            if not sym or row.get("current_price") is None:
                                continue
                            fa = COINS[sym][0]
                            q = CoinQuote(
                                symbol=sym,
                                name_fa=fa,
                                price_usd=float(row["current_price"]),
                                change_24h=float(row["price_change_percentage_24h"]) if row.get("price_change_percentage_24h") is not None else None,
                                change_7d=float(row["price_change_percentage_7d_in_currency"]) if row.get("price_change_percentage_7d_in_currency") is not None else None,
                                change_30d=float(row["price_change_percentage_30d_in_currency"]) if row.get("price_change_percentage_30d_in_currency") is not None else None,
                                high_24h=float(row["high_24h"]) if row.get("high_24h") else None,
                                low_24h=float(row["low_24h"]) if row.get("low_24h") else None,
                                market_cap=float(row["market_cap"]) if row.get("market_cap") else None,
                                volume_24h=float(row["total_volume"]) if row.get("total_volume") else None,
                                source="CoinGecko",
                                toman_per_usd=toman_rate,
                                fetched_at=ts,
                            )
                            _QUOTE_CACHE.set(sym, q)
                            _STALE_QUOTES[sym] = q
                            by_sym[sym] = q
    except Exception:
        pass

    if len(by_sym) >= 18:
        return [by_sym[s] for s in COINS if s in by_sym]

    url_simple = "https://api.coingecko.com/api/v3/simple/price"
    try:
        timeout = aiohttp.ClientTimeout(total=8, connect=4)
        async with http_session(url_simple, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url_simple, params={"ids": ids, "vs_currencies": "usd", "include_24hr_change": "true"}, proxy=req_proxy) as r:
                if r.status == 200:
                    data = await r.json(content_type=None)
                    for sym, (fa, cg_id, _) in COINS.items():
                        row = data.get(cg_id) or {}
                        if "usd" in row:
                            chg = row.get("usd_24h_change")
                            q = CoinQuote(
                                symbol=sym,
                                name_fa=fa,
                                price_usd=float(row["usd"]),
                                change_24h=float(chg) if chg is not None else None,
                                source="CoinGecko",
                                toman_per_usd=toman_rate,
                                fetched_at=ts,
                            )
                            _QUOTE_CACHE.set(sym, q)
                            _STALE_QUOTES[sym] = q
                            by_sym[sym] = q
    except Exception:
        pass

    if len(by_sym) >= 12:
        return [by_sym[s] for s in COINS if s in by_sym]

    res = await asyncio.gather(*(get_quote(sym, force=force) for sym in list(COINS)[:10]), return_exceptions=True)
    return [q for q in res if isinstance(q, CoinQuote)]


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


async def _fetch_tgju_live() -> dict[str, dict]:
    url = "https://call1.tgju.org/ajax.json"
    try:
        timeout = aiohttp.ClientTimeout(total=8, connect=4)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, proxy=req_proxy) as r:
                if r.status != 200:
                    return {}
                data = await r.json(content_type=None)
        return data.get("current") or {}
    except Exception:
        return {}


async def _fetch_gold_api_spot(symbol: str) -> tuple[float, str] | None:
    url = f"https://api.gold-api.com/price/{symbol}"
    try:
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                d = await r.json(content_type=None)
        price = float(d.get("price") or 0)
        if price > 0:
            return price, (d.get("updatedAt") or _now_str())[:19].replace("T", " ")
    except Exception:
        pass
    return None


async def _fetch_yahoo_chart(ticker: str) -> tuple[float, float | None] | None:
    for host in ("query2.finance.yahoo.com", "query1.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{ticker}"
        try:
            timeout = aiohttp.ClientTimeout(total=6, connect=3)
            async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
                async with s.get(url, params={"range": "5d", "interval": "1d"}, proxy=req_proxy) as r:
                    if r.status != 200:
                        continue
                    d = await r.json(content_type=None)
            meta = ((d.get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
            price = float(meta.get("regularMarketPrice") or 0)
            prev = float(meta.get("chartPreviousClose") or 0)
            if price > 0:
                chg = ((price - prev) / prev * 100.0) if prev > 0 else None
                return price, chg
        except Exception:
            continue
    return None


async def _fetch_yahoo_commodity(ticker: str) -> float | None:
    res = await _fetch_yahoo_chart(ticker)
    return res[0] if res else None


async def get_stock_quote(ticker: str, force: bool = False) -> tuple[float, float | None, str] | None:
    tk = (ticker or "").strip().upper()
    if not force:
        cached = _STOCK_CACHE.get(tk)
        if cached is not None:
            return cached
    res = await _fetch_yahoo_chart(tk)
    if not res:
        return None
    out = (res[0], res[1], "Yahoo Finance")
    _STOCK_CACHE.set(tk, out)
    return out


async def get_metals_and_gold(force: bool = False) -> MetalsSnapshot:
    """Fetch 100% live Gold, Copper, Silver, Coins, Brent Oil & Iranian FX."""
    if not force:
        cached = _METALS_CACHE.get("metals")
        if cached is not None:
            return cached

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

    # 1. Global Markets FIRST: Gold Ounce (XAU), Copper (HG), Silver Ounce (XAG), Brent Oil
    if xau_spot:
        items["XAU"] = MetalQuote("XAU", "انس جهانی طلا", xau_spot[0], "USD", None, "Gold-API", xau_spot[1])
    elif isinstance(tgju.get("ons"), dict) and _parse_tgju_float(tgju["ons"].get("p")):
        o = tgju["ons"]
        items["XAU"] = MetalQuote("XAU", "انس جهانی طلا", _parse_tgju_float(o["p"]), "USD", _parse_tgju_change(o), "TGJU", (o.get("ts") or "")[:19])
    else:
        y_gc = await _fetch_yahoo_commodity("GC=F")
        if y_gc:
            items["XAU"] = MetalQuote("XAU", "انس جهانی طلا", y_gc, "USD", None, "Yahoo Finance", _now_str())

    if hg_spot:
        items["COPPER"] = MetalQuote("COPPER", "مس جهانی", hg_spot[0], "USD/lb", None, "Gold-API", hg_spot[1])
    else:
        y_hg = await _fetch_yahoo_commodity("HG=F")
        if y_hg:
            items["COPPER"] = MetalQuote("COPPER", "مس جهانی", y_hg, "USD/lb", None, "Yahoo Finance", _now_str())

    if xag_spot:
        items["XAG"] = MetalQuote("XAG", "انس جهانی نقره", xag_spot[0], "USD", None, "Gold-API", xag_spot[1])
    elif isinstance(tgju.get("silver"), dict) and _parse_tgju_float(tgju["silver"].get("p")):
        sv = tgju["silver"]
        items["XAG"] = MetalQuote("XAG", "انس جهانی نقره", _parse_tgju_float(sv["p"]), "USD", _parse_tgju_change(sv), "TGJU", (sv.get("ts") or "")[:19])
    else:
        y_si = await _fetch_yahoo_commodity("SI=F")
        if y_si:
            items["XAG"] = MetalQuote("XAG", "انس جهانی نقره", y_si, "USD", None, "Yahoo Finance", _now_str())

    brent_obj = tgju.get("oil_brent")
    if isinstance(brent_obj, dict) and _parse_tgju_float(brent_obj.get("p")):
        items["BRENT"] = MetalQuote(
            "BRENT", "نفت برنت", _parse_tgju_float(brent_obj["p"]), "USD",
            _parse_tgju_change(brent_obj), "TGJU", (brent_obj.get("ts") or "")[:19],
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
                    timestamp=(raw_obj.get("ts") or "")[:19],
                )

    dol_obj = tgju.get("price_dollar_rl")
    if isinstance(dol_obj, dict):
        dol_rial = _parse_tgju_float(dol_obj.get("p"))
        if dol_rial:
            dollar_toman = dol_rial / 10.0
            items["USD_IRT"] = MetalQuote(
                code="USD_IRT", name_fa="دلار آزاد", price=dollar_toman, unit="TOMAN",
                change_pct=_parse_tgju_change(dol_obj), source="TGJU",
                timestamp=(dol_obj.get("ts") or "")[:19],
            )

    snap = MetalsSnapshot(
        items=items, dollar_toman=dollar_toman, usdt_toman=usdt_toman, fetched_at=_now_str(),
    )
    if items:
        _METALS_CACHE.set("metals", snap)
    return snap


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
    "usd": ("USD", "دلار (USD)"),
    "$": ("USD", "دلار (USD)"),
    "یورو": ("EUR_IRT", "یورو (EUR)"),
    "eur": ("EUR_IRT", "یورو (EUR)"),
    "پوند": ("GBP_IRT", "پوند (GBP)"),
    "gbp": ("GBP_IRT", "پوند (GBP)"),
    "درهم": ("AED_IRT", "درهم امارات"),
    "aed": ("AED_IRT", "درهم امارات"),
    "لیر": ("TRY_IRT", "لیر ترکیه"),
    "try": ("TRY_IRT", "لیر ترکیه"),
    "تتر": ("USDT", "تتر (USDT)"),
    "بیت کوین": ("BTC", "بیت‌کوین (BTC)"),
    "بیت‌کوین": ("BTC", "بیت‌کوین (BTC)"),
    "بیتکوین": ("BTC", "بیت‌کوین (BTC)"),
    "اتریوم": ("ETH", "اتریوم (ETH)"),
    "تون": ("TON", "تون‌کوین (TON)"),
    "تون کوین": ("TON", "تون‌کوین (TON)"),
    "تون‌کوین": ("TON", "تون‌کوین (TON)"),
    "سولانا": ("SOL", "سولانا (SOL)"),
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
    "نیم سکه": ("NIM", "نیم سکه"),
    "ربع سکه": ("ROB", "ربع سکه"),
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
    dst = resolve_unit_token(parts[1]) if len(parts) == 2 and parts[1].strip() else None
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


async def _unit_value_in_toman_and_usd(unit_code: str) -> tuple[float | None, float | None, str]:
    if unit_code == "TOMAN":
        usdt = await fetch_usdt_toman()
        return 1.0, (1.0 / usdt if usdt else None), "Nobitex"
    if unit_code == "RIAL":
        usdt = await fetch_usdt_toman()
        return 0.1, (0.1 / usdt if usdt else None), "Nobitex"
    if unit_code == "USD":
        snap = await get_metals_and_gold()
        rate = snap.dollar_toman or snap.usdt_toman
        src = "TGJU" if snap.dollar_toman else ("Nobitex" if snap.usdt_toman else "")
        return rate, 1.0, src
    if unit_code in ("GOLD18", "GOLD24", "MESGHAL", "SEKEE", "SEKEB", "NIM", "ROB", "GERAMI", "SILVER999", "EUR_IRT", "GBP_IRT", "AED_IRT", "TRY_IRT"):
        snap = await get_metals_and_gold()
        mq = snap.items.get(unit_code)
        if not mq:
            return None, None, ""
        usd_rate = snap.dollar_toman or snap.usdt_toman
        return mq.price, (mq.price / usd_rate if usd_rate else None), mq.source
    if unit_code in ("XAU", "XAG", "BRENT"):
        snap = await get_metals_and_gold()
        mq = snap.items.get(unit_code)
        if not mq:
            return None, None, ""
        usd_rate = snap.dollar_toman or snap.usdt_toman
        return (mq.price * usd_rate if usd_rate else None), mq.price, mq.source
    if unit_code == "COPPER_KG":
        snap = await get_metals_and_gold()
        mq = snap.items.get("COPPER")
        if not mq:
            return None, None, ""
        usd_per_kg = mq.price * _LB_PER_KG
        usd_rate = snap.dollar_toman or snap.usdt_toman
        return (usd_per_kg * usd_rate if usd_rate else None), usd_per_kg, mq.source
    if unit_code in STOCKS:
        st = await get_stock_quote(unit_code)
        if not st:
            return None, None, ""
        snap = await get_metals_and_gold()
        usd_rate = snap.dollar_toman or snap.usdt_toman
        return (st[0] * usd_rate if usd_rate else None), st[0], st[2]

    q = await get_quote(unit_code)
    if not q:
        return None, None, ""
    toman_val = q.price_usd * q.toman_per_usd if q.toman_per_usd else None
    src = f"{q.source}+Nobitex" if toman_val else q.source
    return toman_val, q.price_usd, src


async def convert_from_units(
    amount: float,
    src_code: str,
    src_label: str,
    dst_code: str | None = None,
    dst_label: str | None = None,
) -> ConversionResult | None:
    if amount <= 0:
        return None
    src_toman, src_usd, src_name = await _unit_value_in_toman_and_usd(src_code)
    if src_toman is None and src_usd is None:
        return None

    total_usd = (amount * src_usd) if src_usd is not None else None
    total_toman = (amount * src_toman) if src_toman is not None else None
    total_rial = (total_toman * 10.0) if total_toman is not None else None

    if dst_code is None or dst_label is None:
        if src_code in ("TOMAN", "RIAL") and total_usd is not None:
            dst_code, dst_label = "USD", "دلار (USD)"
            res_val = total_usd
            unit_rate = f"1 {src_label} ≈ {format_usd(src_usd)}" if src_usd else ""
        elif total_toman is not None:
            dst_code, dst_label = "TOMAN", "تومان"
            res_val = total_toman
            unit_rate = f"1 {src_label} = {format_toman(src_toman)}"
        else:
            dst_code, dst_label = "USD", "دلار (USD)"
            res_val = total_usd or 0.0
            unit_rate = f"1 {src_label} = {format_usd(src_usd)}" if src_usd else ""
        return ConversionResult(
            amount=amount, from_label=src_label, to_label=dst_label, result=res_val,
            unit_rate_text=unit_rate, usd_value=total_usd, toman_value=total_toman,
            rial_value=total_rial, sources=src_name or "Live Market", timestamp=_now_str(),
        )

    dst_toman, dst_usd, dst_name = await _unit_value_in_toman_and_usd(dst_code)
    if dst_toman is None and dst_usd is None:
        return None

    local_codes = {
        "TOMAN", "RIAL", "GOLD18", "GOLD24", "MESGHAL", "SEKEE", "SEKEB", "NIM", "ROB",
        "GERAMI", "SILVER999", "EUR_IRT", "GBP_IRT", "AED_IRT", "TRY_IRT",
    }
    prefer_toman = src_code in local_codes or dst_code in local_codes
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


async def convert_value(text: str) -> ConversionResult | None:
    parsed = parse_conversion_query(text)
    if not parsed:
        return None
    amount, (src_code, src_label), dst_pair = parsed
    dst_code, dst_label = dst_pair if dst_pair else (None, None)
    return await convert_from_units(amount, src_code, src_label, dst_code, dst_label)


async def convert_to_all_summary(amount: float, src_code: str, src_label: str) -> str | None:
    targets = [
        ("TOMAN", "تومان", "🇮🇷"),
        ("RIAL", "ریال", "🧾"),
        ("USD", "دلار (USD)", "💲"),
        ("GOLD18", "گرم طلای ۱۸ عیار", "🥇"),
        ("BTC", "بیت‌کوین (BTC)", "🟠"),
        ("TON", "تون‌کوین (TON)", "💎"),
    ]
    active = [t for t in targets if t[0] != src_code]
    results = await asyncio.gather(
        *(convert_from_units(amount, src_code, src_label, dc, dl) for dc, dl, _ in active),
        return_exceptions=True,
    )
    valid = [(ico, dl, r) for (_, dl, ico), r in zip(active, results) if isinstance(r, ConversionResult)]
    if not valid:
        return None
    lines = [
        "🌐 <b>تبدیل جامع لحظه‌ای</b>\n",
        f"📥 دارایی شما: <b>{format_amount(amount)} {html.escape(src_label)}</b>\n",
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
            val_s = f"{format_amount(r.result)} {html.escape(dl)}"
        lines.append(f"{ico} <b>{html.escape(dl)}:</b> <code>{val_s}</code>")
        if r.sources:
            srcs.add(r.sources)
    lines.append(f"\n📡 منابع زنده: <code>{html.escape(', '.join(sorted(srcs))[:80])}</code> | 🕒 <code>{_now_str()}</code>")
    return "\n".join(lines)


# ---------- Clean Persian Formatting (Selective Icons, High Readability) ----------


def format_quote(q: CoinQuote) -> str:
    ico = COINS[q.symbol][2] if q.symbol in COINS else "🪙"
    lines = [
        f"{ico} <b>{html.escape(q.name_fa)} ({html.escape(q.symbol)})</b>\n",
        f"💵 قیمت لحظه‌ای: <b>{format_usd(q.price_usd)}</b>",
    ]
    if q.toman_per_usd:
        lines.append(f"🇮🇷 معادل تومانی: <b>{format_toman(q.price_usd * q.toman_per_usd)}</b>")

    tf_parts: list[str] = []
    if q.change_24h is not None:
        tf_parts.append(f"24h: <code>{_fmt_pct(q.change_24h)}</code>")
    if q.change_7d is not None:
        tf_parts.append(f"7d: <code>{_fmt_pct(q.change_7d)}</code>")
    if q.change_30d is not None:
        tf_parts.append(f"30d: <code>{_fmt_pct(q.change_30d)}</code>")
    if tf_parts:
        lines.append("📊 تغییرات: " + " | ".join(tf_parts))

    if q.high_24h and q.low_24h:
        lines.append(f"↕️ بازه ۲۴ ساعته: <code>{format_usd(q.low_24h)}</code> تا <code>{format_usd(q.high_24h)}</code>")

    cap_parts: list[str] = []
    if q.market_cap:
        cap_parts.append(f"ارزش بازار: <code>{format_compact_usd(q.market_cap)}</code>")
    if q.volume_24h:
        cap_parts.append(f"حجم ۲۴h: <code>{format_compact_usd(q.volume_24h)}</code>")
    if cap_parts:
        lines.append("💼 " + " | ".join(cap_parts))

    meta_parts = []
    if q.source:
        meta_parts.append(f"منبع: {html.escape(q.source)}")
    if q.fetched_at:
        meta_parts.append(f"ساعت: {html.escape(q.fetched_at)}")
    if meta_parts:
        lines.append("📡 <code>" + " | ".join(meta_parts) + "</code>")
    return "\n".join(lines)


def format_overview(
    quotes: list[CoinQuote],
    dollar_toman: float | None = None,
    mood: MarketMood | None = None,
    snap: MetalsSnapshot | None = None,
) -> str:
    lines = [f"🌐 <b>نمای کلی بازار زنده ({len(quotes)} ارز برتر)</b>\n"]
    if mood:
        mood_parts: list[str] = []
        if mood.fng_value is not None:
            mood_parts.append(f"🧭 ترس و طمع: <b>{mood.fng_value}/100</b> ({html.escape(mood.fng_label)})")
        if mood.btc_dominance is not None:
            mood_parts.append(f"🟠 دامیننس BTC: <b>{mood.btc_dominance:.1f}%</b>")
        if mood.total_mcap_usd:
            mc_str = format_compact_usd(mood.total_mcap_usd)
            if mood.mcap_change_24h is not None:
                mc_str += f" ({_fmt_pct(mood.mcap_change_24h)})"
            mood_parts.append(f"💼 ارزش کل بازار: <code>{mc_str}</code>")
        if mood_parts:
            lines.extend(mood_parts)
            lines.append("")

    toman_rate = next((q.toman_per_usd for q in quotes if q.toman_per_usd), None)
    for q in quotes[:8]:
        ico = COINS[q.symbol][2] if q.symbol in COINS else "🪙"
        chg_str = f" ({_fmt_pct(q.change_24h)})" if q.change_24h is not None else ""
        lines.append(f"{ico} <b>{q.symbol}</b>: <code>{format_usd(q.price_usd)}</code>{chg_str}")

    with_chg = [q for q in quotes if q.change_24h is not None and q.symbol != "USDT"]
    if with_chg:
        top_up = sorted(with_chg, key=lambda x: x.change_24h or 0, reverse=True)[:3]
        top_dn = sorted(with_chg, key=lambda x: x.change_24h or 0)[:2]
        fmt_p = lambda v: f"{'+' if v >= 0 else ''}{v:.1f}%"
        lines.append("\n🏆 <b>بهترین‌ها (۲۴h):</b> " + " | ".join(f"{q.symbol} ({fmt_p(q.change_24h or 0)})" for q in top_up))
        lines.append("📉 <b>بدترین‌ها (۲۴h):</b> " + " | ".join(f"{q.symbol} ({fmt_p(q.change_24h or 0)})" for q in top_dn))

    metals_lines: list[str] = []
    if snap and snap.items:
        if "XAU" in snap.items:
            metals_lines.append(f"🥇 انس جهانی طلا: <b>{format_usd(snap.items['XAU'].price)}</b>")
        if "COPPER" in snap.items:
            metals_lines.append(f"🥉 مس جهانی: <b>{format_usd(snap.items['COPPER'].price)}/پوند</b>")
        if "XAG" in snap.items:
            metals_lines.append(f"🥈 انس نقره: <b>{format_usd(snap.items['XAG'].price)}</b>")
        if "GOLD18" in snap.items:
            metals_lines.append(f"✨ طلا ۱۸ عیار ایران: <b>{format_toman(snap.items['GOLD18'].price)}</b>")
        if "SEKEE" in snap.items:
            metals_lines.append(f"🪙 سکه امامی: <b>{format_toman(snap.items['SEKEE'].price)}</b>")
    if dollar_toman:
        metals_lines.append(f"💲 دلار آزاد: <b>{format_toman(dollar_toman)}</b>")
    if toman_rate:
        metals_lines.append(f"💵 تتر (Nobitex): <b>{format_toman(toman_rate)}</b>")
    if metals_lines:
        lines.append("")
        lines.extend(metals_lines)

    lines.append(f"🕒 بروزرسانی: <code>{_now_str()}</code>")
    return "\n".join(lines)


def format_gainers(quotes: list[CoinQuote]) -> str:
    """Format 24h Progress & Drop strictly ordered: بهترین‌ها FIRST, بدترین‌ها AFTER."""
    with_chg = [q for q in quotes if q.change_24h is not None and q.symbol != "USDT"]
    if not with_chg:
        return "⚠️ دریافت آمار تغییرات زنده بازار موقتاً ممکن نشد."
    top_up = sorted(with_chg, key=lambda x: x.change_24h or 0, reverse=True)[:5]
    top_dn = sorted(with_chg, key=lambda x: x.change_24h or 0)[:5]
    lines = [
        f"📈 <b>پیشرفت و افت ۲۴ ساعته (از بین {len(quotes)} ارز برتر)</b>\n",
        "🏆 <b>بهترین‌ها (بیشترین رشد):</b>",
    ]
    for i, q in enumerate(top_up, 1):
        d7 = f" | 7d: {_fmt_pct(q.change_7d)}" if q.change_7d is not None else ""
        lines.append(f"{i}. <b>{q.symbol}</b> ({html.escape(q.name_fa)}): <code>{format_usd(q.price_usd)}</code> — 🟢 <b>{_fmt_pct(q.change_24h)}</b>{d7}")
    lines.append("\n📉 <b>بدترین‌ها (بیشترین افت):</b>")
    for i, q in enumerate(top_dn, 1):
        d7 = f" | 7d: {_fmt_pct(q.change_7d)}" if q.change_7d is not None else ""
        lines.append(f"{i}. <b>{q.symbol}</b> ({html.escape(q.name_fa)}): <code>{format_usd(q.price_usd)}</code> — 🔴 <b>{_fmt_pct(q.change_24h)}</b>{d7}")
    lines.append(f"\n🕒 بروزرسانی: <code>{_now_str()}</code>")
    return "\n".join(lines)


def format_metals(snap: MetalsSnapshot) -> str:
    """Show Gold, Copper, Silver FIRST — clearly structured into بازارهای جهانی and بازار ایران."""
    if not snap.items:
        return "⚠️ دریافت قیمت زنده طلا، مس و نقره موقتاً ممکن نشد. لطفاً لحظاتی بعد دوباره امتحان کنید."
    lines = ["🥇 <b>قیمت لحظه‌ای طلا، مس و نقره</b>"]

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
        lines.append(f"{icon} <b>{html.escape(m.name_fa)}:</b> <code>{p_str}</code>{chg}")

    # 1. Global Markets FIRST (Gold -> Copper -> Silver -> Brent)
    global_order = (("XAU", "🥇"), ("COPPER", "🥉"), ("XAG", "🥈"), ("BRENT", "🛢"))
    if any(c in snap.items for c, _ in global_order):
        lines.append("\n<b>🌍 بازارهای جهانی</b>")
        for c, ico in global_order:
            _row(c, ico)

    # 2. Iranian Market SECOND (Gold 18K/24K/Mesghal -> Silver 999 -> Coins -> Reference FX)
    iran_metals = (("GOLD18", "🥇"), ("GOLD24", "✨"), ("MESGHAL", "⚖️"), ("SILVER999", "🥈"))
    iran_coins = (("SEKEE", "🪙"), ("SEKEB", "🟡"), ("NIM", "🌓"), ("ROB", "🌘"), ("GERAMI", "🔸"))
    iran_fx = (("USD_IRT", "💲"), ("EUR_IRT", "💶"), ("GBP_IRT", "💷"), ("AED_IRT", "🇦🇪"), ("TRY_IRT", "🇹🇷"))
    if any(c in snap.items for c, _ in (*iran_metals, *iran_coins, *iran_fx)) or snap.usdt_toman:
        lines.append("\n<b>🇮🇷 بازار ایران</b>")
        for c, ico in iran_metals:
            _row(c, ico)
        for c, ico in iran_coins:
            _row(c, ico)
        for c, ico in iran_fx:
            _row(c, ico)
        if snap.usdt_toman:
            lines.append(f"💵 <b>تتر (Nobitex):</b> <code>{format_toman(snap.usdt_toman)}</code>")

    srcs = sorted({m.source for m in snap.items.values() if m.source})
    lines.append(f"\n📡 منابع زنده: <code>{', '.join(srcs)}</code> | 🕒 <code>{snap.fetched_at}</code>")
    return "\n".join(lines)


def format_conversion(res: ConversionResult) -> str:
    if res.to_label == "تومان":
        main_out = format_toman(res.result)
    elif res.to_label == "ریال":
        main_out = format_rial(res.result)
    elif res.to_label == "دلار (USD)":
        main_out = format_usd(res.result)
    else:
        main_out = f"{format_amount(res.result)} {html.escape(res.to_label)}"

    lines = [
        "💱 <b>نتیجه تبدیل لحظه‌ای</b>\n",
        f"📥 <b>{format_amount(res.amount)} {html.escape(res.from_label)}</b>",
        f"📤 معادل: <b>{main_out}</b>",
    ]
    if res.usd_value is not None and res.to_label != "دلار (USD)":
        lines.append(f"💵 معادل دلار: <code>{format_usd(res.usd_value)}</code>")
    if res.toman_value is not None and res.to_label != "تومان":
        lines.append(f"🇮🇷 معادل تومان: <code>{format_toman(res.toman_value)}</code>")
    if res.rial_value is not None and res.to_label != "ریال":
        lines.append(f"🧾 معادل ریال: <code>{format_rial(res.rial_value)}</code>")
    if res.unit_rate_text:
        lines.append(f"\n📐 نرخ واحد: <code>{html.escape(res.unit_rate_text)}</code>")
    lines.append(f"📡 منبع زنده: <code>{html.escape(res.sources)}</code> | 🕒 <code>{res.timestamp}</code>")
    return "\n".join(lines)


# ---------- Real Live 7-Day Price History (ZERO fabricated data points) ----------


async def fetch_coin_history(symbol: str, days: int = 7) -> tuple[list[float], str] | None:
    """Fetch real historical USD close prices (free keyless Binance klines -> CoinGecko market_chart -> Kraken OHLC).

    Supports multi-timeframe queries (`days`: 1 -> 24h, 7 -> 7d, 30 -> 30d, 365 -> all/1y).
    Returns `(prices_list, source_name)` or `None` if all public endpoints are unreachable.
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        return None
    days_clean = max(1, min(365, int(days)))
    if days_clean <= 1:
        b_interval, b_limit, k_interval, k_tail = "1h", 24, "60", 24
    elif days_clean <= 7:
        b_interval, b_limit, k_interval, k_tail = "4h", 42, "240", 42
    elif days_clean <= 30:
        b_interval, b_limit, k_interval, k_tail = "1d", 30, "1440", 30
    else:
        b_interval, b_limit, k_interval, k_tail = "1w", 52, "10080", 52

    # 1. Binance public klines
    if sym != "USDT":
        try:
            url = "https://api.binance.com/api/v3/klines"
            timeout = aiohttp.ClientTimeout(total=7, connect=3)
            async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
                async with s.get(url, params={"symbol": f"{sym}USDT", "interval": b_interval, "limit": str(b_limit)}, proxy=req_proxy) as r:
                    if r.status == 200:
                        rows = await r.json(content_type=None)
                        if isinstance(rows, list) and len(rows) >= 6:
                            pts = [float(row[4]) for row in rows if isinstance(row, list) and len(row) >= 5]
                            if len(pts) >= 6:
                                return pts, "Binance"
        except Exception:
            pass

    # 2. CoinGecko public market_chart
    meta = COINS.get(sym)
    if meta:
        cg_id = meta[1]
        try:
            url = f"https://api.coingecko.com/api/v3/coins/{cg_id}/market_chart"
            timeout = aiohttp.ClientTimeout(total=8, connect=3)
            async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
                async with s.get(url, params={"vs_currency": "usd", "days": str(days_clean)}, proxy=req_proxy) as r:
                    if r.status == 200:
                        data = await r.json(content_type=None)
                        prices = data.get("prices") or []
                        pts = [float(p[1]) for p in prices if isinstance(p, list) and len(p) >= 2]
                        if len(pts) >= 6:
                            return pts, "CoinGecko"
        except Exception:
            pass

    # 3. Kraken public OHLC fallback
    pair_map = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD", "USDT": "USDTZUSD", "XRP": "XRPUSD", "TON": "TONUSD"}
    kpair = pair_map.get(sym, f"{sym}USD")
    try:
        url = "https://api.kraken.com/0/public/OHLC"
        timeout = aiohttp.ClientTimeout(total=7, connect=3)
        async with http_session(url, settings.proxy_url, headers=_HEADERS, timeout=timeout) as (s, req_proxy):
            async with s.get(url, params={"pair": kpair, "interval": k_interval}, proxy=req_proxy) as r:
                if r.status == 200:
                    data = await r.json(content_type=None)
                    res = data.get("result") or {}
                    for k, rows in res.items():
                        if k != "last" and isinstance(rows, list) and len(rows) >= 6:
                            pts = [float(row[4]) for row in rows[-k_tail:] if isinstance(row, list) and len(row) >= 5]
                            if len(pts) >= 6:
                                return pts, "Kraken"
    except Exception:
        pass
    return None

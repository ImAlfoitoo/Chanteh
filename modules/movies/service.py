"""Real multi-source Movies, Series & Anime metadata engine + resilient Persian dubbed/subtitled adapter.

Strictly UI-agnostic (ZERO aiogram / database / bot_ui / keyboards imports).
ZERO hardcoded catalogs, ZERO synthetic fake titles, ZERO volatile user-state stores.

Metadata pipeline (keyless, fast, cached in SQLite `movies_catalog_cache` by caller):
  - TVMaze API (`api.tvmaze.com`): real series/anime seasons, exact episode counts, popular/schedule feeds, IMDb ID, rating, genres, poster.
  - IMDb Instant Suggestion API (`v3.sg.media-imdb.com`): real movies & series, `tt...` IDs, high-res posters, year.
  - Jikan API (`api.jikan.moe`): optional fast fallback for anime titles.
  - Wikipedia FA API (`fa.wikipedia.org`): authentic Persian title, Persian plot summary, and FA->EN interlanguage bridge,
    falling back to `modules.translator.service.translate_text(..., "fa", use_cache=True)` when needed.

Legacy parsers remain available for diagnostics; only public download portals enter live search
(prioritizing `دوبله فارسی` > `زیرنویس فارسی` > `زبان اصلی`):
  - 🔓 بدون سانسور (Uncensored): ZarinFilm (`zarinfilm.com`), ZarFilm (`zarfilm.com`), DigiMoviez (`digimoviez.com`),
    AniPlus (`aniplus.my` — prioritized for anime/animation).
  - 🛡️ با سانسور + فیلم‌های ایرانی (Censored & Iranian): Uptvs (`uptvs.com`), Doostihaa (`doostihaa.com`).
    Film2Movie is disabled. HexDownload and Film2Serial remain available for diagnostics/explicit configuration.
  - Parallel portal querying (`<= 6s` per portal) with bounded TTL HTTP caching, automatic bot-check/Cloudflare
    skipping (`_is_blocked_html`), approximate file-size extraction + HEAD Content-Length probe, and configurable
    `MOVIES_PERSIAN_MIRRORS`.
  - Pure offline-testable HTML parsers for all portals (`parse_zarinfilm_*`, `parse_zarfilm_*`, `parse_digimoviez_*`,
    `parse_aniplus_*`, `parse_film2serial_*`, `parse_doostihaa_*`, `parse_hexdownload_*`,
    `parse_persian_search_results_html`, `parse_persian_movie_page_html`).
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, quote, quote_plus, unquote, urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

from core.config import settings
from utils.cache import TTLCache
from utils.file_utils import safe_name
from utils.http import extract_og_images, http_session, is_public_http_url

log = logging.getLogger("chanteh.movies")

WIKI_USER_AGENT = "ChantehBot/1.0 (https://t.me/ChantehTools_bot)"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

CENSORSHIP_UNCENSORED = "uncensored"
CENSORSHIP_CENSORED = "censored"

UNCENSORED_MIRRORS: tuple[str, ...] = ()

CENSORED_MIRRORS: tuple[str, ...] = ()

DEFAULT_PERSIAN_MIRRORS: tuple[str, ...] = UNCENSORED_MIRRORS + CENSORED_MIRRORS
# Retain adapters for diagnostics/explicit configuration; never probe these in default user jobs.
DISABLED_DEFAULT_PORTALS = {
    "zarfilm.com": "PAYWALLED: subscription required (live container audit)",
    "zarinfilm.com": "PAYWALLED: login and subscription required (live container audit)",
    "zarinfilm.ir": "JavaScript redirect landing page; no public downloads",
    "digimoviez.com": "Paid/blocked download scraper disabled by requested source policy",
    "aniplus.my": "LOGIN_REQUIRED/PAYWALLED: public JSON hides direct links (live container audit)",
    "variko.org": "Legacy AniPlus download alias; no verified public download adapter",
    "film2movie.asia": "Disabled at Mahdi's request",
    "film2serial.ir": "TLS certificate expired (container probe 2026-12-11)",
    "hexdownload.co": "301 to hexdl.com; HTTP 200 Bot Verification requires reCAPTCHA even with Chrome TLS (container probe 2026-12-11)",
    "hexdl.com": "HTTP 200 Bot Verification requires reCAPTCHA (container probe 2026-12-11)",
    "upera.uptv.ir": "403 HTML: broken Uptvs mirror host (live audit); never return its links as download options",
    "upera.tv": "403 HTML: broken Uptvs mirror host (live audit); never return its links as download options",
    "zardfilm.in": "Public catalog; sampled foreign details HTTP 451, Iranian download redirects unavailable (container probe 2026-12-11)",
}

PORTAL_REGISTRY: tuple[dict[str, str], ...] = (
    {"key": "zarinfilm", "domain": "zarinfilm.com", "name_fa": "زرین‌فیلم", "base_url": "https://www.zarinfilm.com", "censorship": CENSORSHIP_UNCENSORED, "specialty": "general"},
    {"key": "zarfilm", "domain": "zarfilm.com", "name_fa": "زرفیلم", "base_url": "https://zarfilm.com", "censorship": CENSORSHIP_UNCENSORED, "specialty": "general"},
    {"key": "digimoviez", "domain": "digimoviez.com", "name_fa": "دیجی‌موویز", "base_url": "https://digimoviez.com", "censorship": CENSORSHIP_UNCENSORED, "specialty": "general"},
    {"key": "aniplus", "domain": "aniplus.my", "name_fa": "انی‌پلاس", "base_url": "https://aniplus.my", "censorship": CENSORSHIP_UNCENSORED, "specialty": "anime"},
    {"key": "uptvs", "domain": "uptvs.com", "name_fa": "آپ‌تی‌وی", "base_url": "https://www.uptvs.com", "censorship": CENSORSHIP_CENSORED, "specialty": "general"},
    {"key": "film2movie", "domain": "film2movie.asia", "name_fa": "فیلم‌تومووی", "base_url": "https://www.film2movie.asia", "censorship": CENSORSHIP_CENSORED, "specialty": "general"},
    {"key": "doostihaa", "domain": "doostihaa.com", "name_fa": "دوستی‌ها", "base_url": "https://www.doostihaa.com", "censorship": CENSORSHIP_CENSORED, "specialty": "general"},
    {"key": "hexdownload", "domain": "hexdownload.co", "name_fa": "هکس‌دانلود", "base_url": "https://hexdownload.co", "censorship": CENSORSHIP_CENSORED, "specialty": "general"},
    {"key": "film2serial", "domain": "film2serial.ir", "name_fa": "فیلم‌توسریال", "base_url": "https://film2serial.ir", "censorship": CENSORSHIP_CENSORED, "specialty": "general"},
    {"key": "zardfilm", "domain": "zardfilm.in", "name_fa": "زردفیلم", "base_url": "https://zardfilm.in", "censorship": "", "specialty": "mixed"},
)

_PORTAL_NAMES: dict[str, str] = {
    "zarinfilm.com": "زرین‌فیلم",
    "zarinfilm.ir": "زرین‌فیلم",
    "zarfilm.com": "زرفیلم",
    "zardfilm.in": "زردفیلم",
    "digimoviez.com": "دیجی‌موویز",
    "aniplus.my": "انی‌پلاس",
    "aniplus.pro": "انی‌پلاس",
    "variko.org": "انی‌پلاس",
    "filimo.com": "فیلیمو",
    "tv.filmnet.ir": "فیلم‌نت",
    "filmnet.ir": "فیلم‌نت",
    "sheyda.tv": "شیدا",
    "televika.com": "شیدا",
    "sorenvhs.ir": "دوبله سورن",
    "tehrandubshow.com": "تهران دابشو",
    "uptvs.com": "آپ‌تی‌وی",
    "film2movie.asia": "فیلم‌تومووی",
    "doostihaa.com": "دوستی‌ها",
    "hexdownload.co": "هکس‌دانلود",
    "hexdl.com": "هکس‌دانلود",
    "film2serial.ir": "فیلم‌توسریال",
    "film2media.ir": "فیلم‌تومدیا",
    "delfanmovie.ir": "دلفان‌مووی",
}

_PORTAL_CENSORSHIP: dict[str, str] = {
    "zarinfilm.com": CENSORSHIP_UNCENSORED,
    "zarinfilm.ir": CENSORSHIP_UNCENSORED,
    "zarfilm.com": CENSORSHIP_UNCENSORED,
    "digimoviez.com": CENSORSHIP_UNCENSORED,
    "aniplus.my": CENSORSHIP_UNCENSORED,
    "aniplus.pro": CENSORSHIP_UNCENSORED,
    "variko.org": CENSORSHIP_UNCENSORED,
    "filimo.com": CENSORSHIP_CENSORED,
    "tv.filmnet.ir": CENSORSHIP_CENSORED,
    "filmnet.ir": CENSORSHIP_CENSORED,
    "sheyda.tv": CENSORSHIP_CENSORED,
    "televika.com": CENSORSHIP_CENSORED,
    "sorenvhs.ir": CENSORSHIP_CENSORED,
    "tehrandubshow.com": CENSORSHIP_CENSORED,
    "uptvs.com": CENSORSHIP_CENSORED,
    "film2movie.asia": CENSORSHIP_CENSORED,
    "doostihaa.com": CENSORSHIP_CENSORED,
    "hexdownload.co": CENSORSHIP_CENSORED,
    "hexdl.com": CENSORSHIP_CENSORED,
    "film2serial.ir": CENSORSHIP_CENSORED,
    "film2media.ir": CENSORSHIP_CENSORED,
    "delfanmovie.ir": CENSORSHIP_CENSORED,
}

_PORTAL_NAME_TO_CENSORSHIP: dict[str, str] = {
    "زرین‌فیلم": CENSORSHIP_UNCENSORED,
    "زرین فیلم": CENSORSHIP_UNCENSORED,
    "zarinfilm": CENSORSHIP_UNCENSORED,
    "زرفیلم": CENSORSHIP_UNCENSORED,
    "zarfilm": CENSORSHIP_UNCENSORED,
    "دیجی‌موویز": CENSORSHIP_UNCENSORED,
    "دیجی موویز": CENSORSHIP_UNCENSORED,
    "digimoviez": CENSORSHIP_UNCENSORED,
    "انی‌پلاس": CENSORSHIP_UNCENSORED,
    "انی پلاس": CENSORSHIP_UNCENSORED,
    "aniplus": CENSORSHIP_UNCENSORED,
    "انیمیشن آرت": CENSORSHIP_UNCENSORED,
    "animateart": CENSORSHIP_UNCENSORED,
    "فیلیمو": CENSORSHIP_CENSORED,
    "filimo": CENSORSHIP_CENSORED,
    "فیلم‌نت": CENSORSHIP_CENSORED,
    "فیلم نت": CENSORSHIP_CENSORED,
    "filmnet": CENSORSHIP_CENSORED,
    "شیدا": CENSORSHIP_CENSORED,
    "sheida": CENSORSHIP_CENSORED,
    "سورن": CENSORSHIP_CENSORED,
    "دوبله سورن": CENSORSHIP_CENSORED,
    "soren": CENSORSHIP_CENSORED,
    "تهران دابشو": CENSORSHIP_CENSORED,
    "دوبله تهران دابشو": CENSORSHIP_CENSORED,
    "tehran dubshow": CENSORSHIP_CENSORED,
    "tehran_dubshow": CENSORSHIP_CENSORED,
    "آپ‌تی‌وی": CENSORSHIP_CENSORED,
    "آپ تی وی": CENSORSHIP_CENSORED,
    "uptvs": CENSORSHIP_CENSORED,
    "فیلم‌تومووی": CENSORSHIP_CENSORED,
    "فیلم تومووی": CENSORSHIP_CENSORED,
    "film2movie": CENSORSHIP_CENSORED,
    "دوستی‌ها": CENSORSHIP_CENSORED,
    "دوستی ها": CENSORSHIP_CENSORED,
    "doostihaa": CENSORSHIP_CENSORED,
    "هکس‌دانلود": CENSORSHIP_CENSORED,
    "هکس دانلود": CENSORSHIP_CENSORED,
    "hexdownload": CENSORSHIP_CENSORED,
    "hexdl": CENSORSHIP_CENSORED,
    "فیلم‌توسریال": CENSORSHIP_CENSORED,
    "فیلم توسریال": CENSORSHIP_CENSORED,
    "film2serial": CENSORSHIP_CENSORED,
}

GENRE_FILTER_CODES: tuple[tuple[str, str], ...] = (
    ("action", "اکشن"),
    ("drama", "درام"),
    ("comedy", "کمدی"),
    ("scifi", "علمی‌تخیلی"),
    ("horror", "ترسناک"),
    ("crime", "جنایی"),
    ("mystery", "معمایی"),
    ("thriller", "هیجان‌انگیز"),
    ("romance", "عاشقانه"),
    ("adventure", "ماجراجویی"),
    ("fantasy", "فانتزی"),
    ("animation", "انیمیشن"),
    ("anime", "انیمه"),
    ("documentary", "مستند"),
    ("family", "خانوادگی"),
    ("history", "تاریخی"),
    ("biography", "بیوگرافی"),
    ("iranian", "ایرانی"),
)

_GENRE_CODE_TO_FA: dict[str, str] = dict(GENRE_FILTER_CODES)

_CURRENT_YEAR = datetime.now(timezone.utc).year
YEAR_FILTER_SPECS: tuple[tuple[str, str], ...] = tuple(
    (f"e{year}", str(year).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")))
    for year in range(_CURRENT_YEAR, _CURRENT_YEAR - 8, -1)
) + tuple(
    (f"d{year}", "دهه " + str(year).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")))
    for year in range((_CURRENT_YEAR // 10) * 10, 1959, -10)
) + (("classic", "پیش از ۲۰۰۰"),)

_YEAR_SPEC_LABELS: dict[str, str] = {
    **dict(YEAR_FILTER_SPECS),
    "2024": "+۲۰۲۴",
    "2022": "+۲۰۲۲",
    "2020": "+۲۰۲۰",
    "2015": "+۲۰۱۵",
}

# Bounded ephemeral HTTP response TTL cache + dead-host circuit-breaker + SWR trending pool
_HTTP_TTL_CACHE: dict[str, tuple[float, object]] = {}
_HTTP_TTL_CACHE_MAX = 512
_HOST_COOLDOWN_UNTIL: dict[str, float] = {}
_HOST_COOLDOWN_SECONDS = 300.0
_PROVIDER_FAILURES: dict[str, dict] = {}
_TRENDING_SWR_POOL: dict[str, object] = {"items": [], "updated_at": 0.0}
_TRENDING_REFRESH_TASK: asyncio.Task | None = None
# Real titles seen in previous live searches/trending (no synthetic data): instant offline-friendly repeat search.
_SEARCH_MEMORY: dict[str, TitleItem] = {}
_SEARCH_MEMORY_MAX = 600
_HTML_PARSER_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="movies-html")
_BACKGROUND_FETCH = ContextVar("movies_background_fetch", default=False)


async def _parse_html(parser, *args):
    """Large portal pages must never block Telegram's event loop or its timeout clock."""
    return await asyncio.get_running_loop().run_in_executor(_HTML_PARSER_POOL, parser, *args)


async def _race_results(jobs: dict[str, object], *, timeout: float, grace: float | None = None) -> dict:
    tasks = {name: asyncio.ensure_future(job) for name, job in jobs.items()}
    pending = set(tasks.values())
    completed: set[asyncio.Task] = set()
    deadline = asyncio.get_running_loop().time() + max(0.01, timeout)
    try:
        while pending:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            done, pending = await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            completed |= done
            useful = any(not task.cancelled() and task.exception() is None and task.result() for task in done)
            if useful and grace is not None:
                deadline = min(deadline, asyncio.get_running_loop().time() + grace)
        for name, task in tasks.items():
            if task in completed and not task.cancelled() and task.exception() is not None:
                report = log.debug if _BACKGROUND_FETCH.get() else log.warning
                report("Movie provider job failed (%s): %s", name, task.exception())
        return {name: task.result() for name, task in tasks.items()
                if task in completed and not task.cancelled() and task.exception() is None}
    finally:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


def _host_key(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def download_portal_enabled(url: str) -> bool:
    """Apply disabled-host policy to configuration, cached hints, CDNs and redirects alike."""
    host = _host_key(url if "://" in url else "https://" + url)
    return bool(host) and not any(host == blocked or host.endswith("." + blocked)
                                  for blocked in DISABLED_DEFAULT_PORTALS)


def download_source_enabled(source: MediaSource) -> bool:
    return all(download_portal_enabled(value) for value in (source.mirror, source.page_url, source.url) if value)


def provider_failures() -> dict[str, dict]:
    """Exact last upstream errors for audit/admin diagnostics, without user secrets."""
    return {key: dict(value) for key, value in _PROVIDER_FAILURES.items()}


def _record_provider_failure(url: str, reason: str) -> None:
    host = _host_key(url)
    previous = _PROVIDER_FAILURES.get(host)
    _PROVIDER_FAILURES[host] = {"reason": reason, "time_utc": datetime.now(timezone.utc).isoformat()}
    if previous is None or previous["reason"] != reason:
        report = log.debug if _BACKGROUND_FETCH.get() or "Timeout" in reason or "deadline exceeded" in reason else log.warning
        report("Movie source unavailable (%s): %s", host, reason)


def is_host_on_cooldown(url: str) -> bool:
    h = _host_key(url)
    if not h:
        return False
    until = _HOST_COOLDOWN_UNTIL.get(h, 0.0)
    if until <= 0.0:
        return False
    if time.monotonic() >= until:
        _HOST_COOLDOWN_UNTIL.pop(h, None)
        return False
    return True


def _mark_host_cooldown(url: str, seconds: float = _HOST_COOLDOWN_SECONDS) -> None:
    h = _host_key(url)
    if h:
        _HOST_COOLDOWN_UNTIL[h] = time.monotonic() + max(5.0, float(seconds))


def _clear_host_cooldown(url: str) -> None:
    h = _host_key(url)
    if h:
        _HOST_COOLDOWN_UNTIL.pop(h, None)


def _ttl_cache_get(key: str) -> object | None:
    entry = _HTTP_TTL_CACHE.get(key)
    if entry is None:
        return None
    expires_at, val = entry
    if time.monotonic() >= expires_at:
        _HTTP_TTL_CACHE.pop(key, None)
        return None
    return val


def _ttl_cache_set(key: str, value: object, ttl_s: float = 300.0) -> None:
    now = time.monotonic()
    if len(_HTTP_TTL_CACHE) >= _HTTP_TTL_CACHE_MAX:
        expired = [k for k, (exp, _) in _HTTP_TTL_CACHE.items() if exp <= now]
        for k in expired:
            _HTTP_TTL_CACHE.pop(k, None)
        if len(_HTTP_TTL_CACHE) >= _HTTP_TTL_CACHE_MAX:
            oldest = min(_HTTP_TTL_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _HTTP_TTL_CACHE.pop(oldest, None)
    _HTTP_TTL_CACHE[key] = (now + max(1.0, float(ttl_s)), value)


def clear_http_cache() -> None:
    """Clear the bounded ephemeral HTTP response TTL cache, host cooldowns, and SWR trending snapshot."""
    _HTTP_TTL_CACHE.clear()
    _HOST_COOLDOWN_UNTIL.clear()
    _TRENDING_SWR_POOL["items"] = []
    _TRENDING_SWR_POOL["updated_at"] = 0.0

AUDIO_DUB = "دوبله فارسی"
AUDIO_SUB = "زیرنویس فارسی"
AUDIO_ORIG = "زبان اصلی"

_AUDIO_PRIORITY: dict[str, int] = {
    AUDIO_DUB: 0,
    AUDIO_SUB: 1,
    AUDIO_ORIG: 2,
}

_QUALITY_PRIORITY: dict[str, int] = {
    "720p": 0,
    "1080p": 1,
    "480p": 2,
    "2160p": 3,
    "360p": 4,
    "": 5,
}

_GENRE_FA: dict[str, str] = {
    "action": "اکشن",
    "adventure": "ماجراجویی",
    "animation": "انیمیشن",
    "anime": "انیمه",
    "biography": "بیوگرافی",
    "comedy": "کمدی",
    "crime": "جنایی",
    "documentary": "مستند",
    "drama": "درام",
    "family": "خانوادگی",
    "fantasy": "فانتزی",
    "history": "تاریخی",
    "horror": "ترسناک",
    "legal": "حقوقی",
    "medical": "پزشکی",
    "music": "موزیکال",
    "musical": "موزیکال",
    "mystery": "معمایی",
    "romance": "عاشقانه",
    "sci-fi": "علمی‌تخیلی",
    "science-fiction": "علمی‌تخیلی",
    "science fiction": "علمی‌تخیلی",
    "shounen": "شونن",
    "seinen": "سینن",
    "slice of life": "برشی از زندگی",
    "sports": "ورزشی",
    "supernatural": "ماورایی",
    "suspense": "دلهره‌آور",
    "thriller": "هیجان‌انگیز",
    "war": "جنگی",
    "western": "وسترن",
}

_FA_AR_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_ASCII_TO_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_NORM_FA_MAP = str.maketrans({"ي": "ی", "ك": "ک", "ة": "ه", "\u200c": " "})

_PERSIAN_ORDINALS: dict[str, int] = {
    "اول": 1,
    "یکم": 1,
    "دوم": 2,
    "سوم": 3,
    "چهارم": 4,
    "پنجم": 5,
    "ششم": 6,
    "هفتم": 7,
    "هشتم": 8,
    "نهم": 9,
    "دهم": 10,
}

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_IMDB_ID_RE = re.compile(r"\b(tt\d{7,10})\b", re.I)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_SE_EN_RE = re.compile(r"\bS(\d{1,2})[\s._\-]*E(\d{1,3})\b", re.I)
_SE_X_RE = re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.I)
_SEASON_EN_RE = re.compile(r"\b(?:season|s)\s*0?(\d{1,2})\b", re.I)
_EP_EN_RE = re.compile(r"\b(?:episode|ep|e)\s*0?(\d{1,3})\b", re.I)
_SEASON_FA_RE = re.compile(r"فصل\s*(\d{1,2}|اول|یکم|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم)")
_EP_FA_RE = re.compile(r"قسمت\s*(\d{1,3}|اول|یکم|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم)")
_QUALITY_RE = re.compile(r"\b(2160p|4k|1080p|720p|480p|360p|1080|720|480)\b", re.I)
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(GB|MB|KB|گیگابایت|مگابایت|گیگ|مگ)", re.I)
_IMDB_RATING_RE = re.compile(r"(?:imdb|امتیاز)[^0-9]{0,20}(\d(?:\.\d)?)(?![\d.,])\s*(?:/\s*10|از\s*10)?", re.I)
_MEDIA_EXT_RE = re.compile(r"\.(mkv|mp4|m4v|avi|mov|webm)(?:[?#].*)?$", re.I)
_SKIP_EXT_RE = re.compile(r"\.(srt|vtt|ass|ssa|jpg|jpeg|png|webp|gif|svg|css|js|ico|pdf|rar|zip)(?:[?#].*)?$", re.I)
_TRAILER_WORD_RE = re.compile(r"\btrailer\b|تریلر|تیزر|پیش[\s\u200c]*نمایش", re.I)
_DUB_RE = re.compile(r"دوبله|farsi[\s._\-]*dub|persian[\s._\-]*dub|\bdubbed\b|dual[\s._\-]*audio|دوزبانه|دو\s*زبانه", re.I)
_SUB_RE = re.compile(r"زیرنویس|softsub|hardsub|farsisub|persiansub|\bsubbed\b|چسبیده", re.I)
_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")


# ---------- Data Models ----------


@dataclass(frozen=True)
class MediaSource:
    """One real downloadable media release or verified Persian mirror page."""

    url: str
    quality: str = ""
    audio_tag: str = AUDIO_ORIG
    season: int = 0
    episode: int = 0
    size_label: str = ""
    size_bytes: int = 0
    mirror: str = ""
    page_url: str = ""
    label: str = ""
    censorship: str = ""  # "uncensored" | "censored" | ""
    title_key: str = ""  # Bound only after matching the requested title to its detail page.

    @property
    def is_direct_media(self) -> bool:
        return bool(self.url and is_public_http_url(self.url, require_tld=True))

    @property
    def effective_censorship(self) -> str:
        c = (self.censorship or "").strip().lower()
        if c in (CENSORSHIP_UNCENSORED, CENSORSHIP_CENSORED):
            return c
        return portal_censorship(self.mirror or self.page_url or self.url)

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "quality": self.quality,
            "audio_tag": self.audio_tag,
            "season": int(self.season),
            "episode": int(self.episode),
            "size_label": self.size_label,
            "size_bytes": int(self.size_bytes),
            "mirror": self.mirror,
            "page_url": self.page_url,
            "label": self.label,
            "censorship": self.effective_censorship,
            "title_key": self.title_key,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> MediaSource:
        mirror = str(raw.get("mirror") or "").strip()
        page_url = str(raw.get("page_url") or "").strip()
        url = str(raw.get("url") or "").strip()
        raw_c = str(raw.get("censorship") or "").strip().lower()
        cens = raw_c if raw_c in (CENSORSHIP_UNCENSORED, CENSORSHIP_CENSORED) else portal_censorship(mirror or page_url or url)
        return cls(
            url=url,
            quality=normalize_quality(str(raw.get("quality") or "")),
            audio_tag=str(raw.get("audio_tag") or AUDIO_ORIG).strip() or AUDIO_ORIG,
            season=max(0, int(raw.get("season") or 0)),
            episode=max(0, int(raw.get("episode") or 0)),
            size_label=str(raw.get("size_label") or "").strip(),
            size_bytes=max(0, int(raw.get("size_bytes") or 0)),
            mirror=mirror,
            page_url=page_url,
            label=str(raw.get("label") or "").strip(),
            censorship=cens,
            title_key=str(raw.get("title_key") or ""),
        )


@dataclass(frozen=True)
class TitleItem:
    """Real movie, series, or anime metadata record backed by SQLite `movies_catalog_cache`."""

    slug: str
    title_en: str
    title_fa: str
    kind: str = "فیلم"  # "فیلم" | "سریال" | "انیمه"
    year: str = ""
    imdb_id: str = ""
    imdb_rating: str = ""
    genres: str = ""
    poster_url: str = ""
    plot_fa: str = ""
    seasons: tuple[int, ...] = ()
    sources: tuple[MediaSource, ...] = ()
    plot_en: str = ""
    tvmaze_id: int = 0
    runtime_minutes: int = 0
    status: str = ""

    @property
    def is_movie(self) -> bool:
        return self.kind == "فیلم" and not self.seasons

    def to_cache_dict(self) -> dict:
        return {
            "slug": self.slug,
            "imdb_id": self.imdb_id,
            "title_en": self.title_en,
            "title_fa": self.title_fa or self.title_en,
            "kind": self.kind,
            "year": self.year,
            "imdb_rating": self.imdb_rating,
            "genres": self.genres,
            "poster_url": self.poster_url,
            "plot_fa": self.plot_fa,
            "plot_en": self.plot_en,
            "tvmaze_id": self.tvmaze_id,
            "runtime_minutes": self.runtime_minutes,
            "status": self.status,
            "seasons": list(self.seasons),
            "sources": [replace(s, title_key=s.title_key or _title_cache_key(self)).to_dict()
                        for s in self.sources[:2000] if _source_matches_title(s, self)],
        }

    @classmethod
    def from_cache_dict(cls, d: dict) -> TitleItem:
        raw_sources = d.get("sources") or []
        parsed_sources: list[MediaSource] = []
        for s in raw_sources:
            if isinstance(s, MediaSource):
                parsed_sources.append(s)
            elif isinstance(s, dict):
                parsed_sources.append(MediaSource.from_dict(s))
        raw_seasons = d.get("seasons") or ()
        seasons = tuple(max(0, int(x)) for x in raw_seasons)
        item = cls(
            slug=str(d.get("slug") or "").strip()[:24],
            imdb_id=str(d.get("imdb_id") or "").strip(),
            title_en=str(d.get("title_en") or "").strip(),
            title_fa=str(d.get("title_fa") or d.get("title_en") or "").strip(),
            kind=str(d.get("kind") or "فیلم").strip() or "فیلم",
            year=str(d.get("year") or "").strip(),
            imdb_rating=str(d.get("imdb_rating") or "").strip(),
            genres=str(d.get("genres") or "").strip(),
            poster_url=str(d.get("poster_url") or "").strip(),
            plot_fa=str(d.get("plot_fa") or "").strip(),
            plot_en=str(d.get("plot_en") or "").strip(),
            tvmaze_id=int(d.get("tvmaze_id") or 0),
            runtime_minutes=int(d.get("runtime_minutes") or 0),
            status=str(d.get("status") or ""),
            seasons=seasons,
            sources=tuple(parsed_sources),
        )
        # Legacy catalog snapshots can contain the old cross-title matches. Keep metadata,
        # but rediscover unbound releases instead of trusting those persisted URLs.
        return replace(item, sources=tuple(s for s in item.sources
                                          if s.title_key == _title_cache_key(item) and _source_matches_title(s, item)
                                          and download_source_enabled(s)))


# ---------- Pure Utility & Hierarchical Watched Progress Helpers ----------


def to_ascii_digits(text: str) -> str:
    return (text or "").translate(_FA_AR_DIGITS)


def to_fa_digits(value: int | str) -> str:
    return str(value).translate(_ASCII_TO_FA_DIGITS)


def normalize_text(text: str) -> str:
    cleaned = to_ascii_digits(text or "").strip().lower().translate(_NORM_FA_MAP)
    return re.sub(r"\s+", " ", cleaned)


def has_persian(text: str) -> bool:
    return bool(_PERSIAN_CHAR_RE.search(text or ""))


def make_slug(
    *,
    imdb_id: str = "",
    tvmaze_id: int = 0,
    mal_id: int = 0,
    title_en: str = "",
    title_fa: str = "",
    year: str = "",
    kind: str = "",
) -> str:
    """Create a deterministic, callback-safe ASCII slug (<= 24 chars)."""
    clean_imdb = (imdb_id or "").strip().lower()
    if re.fullmatch(r"tt\d{5,12}", clean_imdb):
        return f"tt_{clean_imdb[2:]}"[:24]
    if tvmaze_id and int(tvmaze_id) > 0:
        return f"tvm_{int(tvmaze_id)}"[:24]
    if mal_id and int(mal_id) > 0:
        return f"mal_{int(mal_id)}"[:24]
    seed = f"{normalize_text(title_en or title_fa)}|{year[:4]}" + (f"|{kind}" if kind else "")
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
    return f"mv_{digest}"


def is_episode_watched(watched_set: set[tuple[int, int]], season: int, episode: int) -> bool:
    """Return True if `(season, episode)` is marked watched."""
    return (max(0, int(season)), max(0, int(episode))) in watched_set


def season_progress(
    watched_set: set[tuple[int, int]],
    seasons: tuple[int, ...] | list[int],
    season: int,
) -> tuple[int, int]:
    """Return `(watched_count, total_episodes)` for 1-indexed `season`."""
    if not seasons or season < 1 or season > len(seasons):
        return (0, 0)
    total = int(seasons[season - 1])
    if total <= 0:
        return (0, 0)
    watched_count = sum(1 for ep in range(1, total + 1) if (season, ep) in watched_set)
    return (watched_count, total)


def is_season_complete(
    watched_set: set[tuple[int, int]],
    seasons: tuple[int, ...] | list[int],
    season: int,
) -> bool:
    """Return True iff EVERY episode `1..seasons[season-1]` is in `watched_set`."""
    watched_count, total = season_progress(watched_set, seasons, season)
    return total > 0 and watched_count == total


def is_title_complete(
    watched_set: set[tuple[int, int]],
    seasons: tuple[int, ...] | list[int],
) -> bool:
    """Return True iff standalone movie `(0, 0)` is watched OR every season of a series/anime is complete."""
    if not seasons:
        return (0, 0) in watched_set
    return any(seasons) and all(is_season_complete(watched_set, seasons, s)
                                for s, count in enumerate(seasons, 1) if count)


def next_unwatched_episode(
    watched_set: set[tuple[int, int]],
    seasons: tuple[int, ...] | list[int],
) -> tuple[int, int] | None:
    """Return the first `(season, episode)` not in `watched_set`, or `None` for movies / completed series."""
    if not seasons:
        return None
    for s_idx, total_eps in enumerate(seasons, start=1):
        ep_limit = max(0, int(total_eps))
        for ep in range(1, ep_limit + 1):
            if (s_idx, ep) not in watched_set:
                return (s_idx, ep)
    return None


def portal_display_name(mirror: str) -> str:
    """Return a clean Persian display name for all 9 Persian movie/anime portals."""
    raw = (mirror or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        raw = (urlparse(raw).hostname or raw).lower()
    host = raw.removeprefix("www.").strip("/")
    if host in _PORTAL_NAMES:
        return _PORTAL_NAMES[host]
    for domain, fa_name in _PORTAL_NAMES.items():
        if host.endswith("." + domain) or domain in host:
            return fa_name
    return host


def portal_censorship(url_or_name: str) -> str:
    """Classify a portal URL, hostname, or Persian name as `'uncensored'`, `'censored'`, or `''`."""
    raw = (url_or_name or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in (CENSORSHIP_UNCENSORED, CENSORSHIP_CENSORED):
        return low
    if low in _PORTAL_NAME_TO_CENSORSHIP:
        return _PORTAL_NAME_TO_CENSORSHIP[low]
    norm = normalize_text(raw)
    if norm in _PORTAL_NAME_TO_CENSORSHIP:
        return _PORTAL_NAME_TO_CENSORSHIP[norm]
    host = (urlparse(low).hostname or low) if "://" in low else low
    host = host.removeprefix("www.").strip("/")
    if host in _PORTAL_CENSORSHIP:
        return _PORTAL_CENSORSHIP[host]
    for domain, code in _PORTAL_CENSORSHIP.items():
        if host.endswith("." + domain) or domain in host:
            return code
    for key, code in _PORTAL_NAME_TO_CENSORSHIP.items():
        if key in norm or key in low:
            return code
    return ""


PROVIDER_SLOT_KEYS: tuple[str, ...] = (
    "zardfilm", "zarrinfilm", "zarfilm", "aniplus", "animateart", "filimo", "filmnet", "sheida", "soren", "tehran_dubshow",
)

_PROVIDER_KEY_BY_HOST: dict[str, str] = {
    "zardfilm.in": "zardfilm",
    "zarinfilm.com": "zarrinfilm",
    "zarinfilm.ir": "zarrinfilm",
    "zarfilm.com": "zarfilm",
    "aniplus.my": "aniplus",
    "aniplus.pro": "aniplus",
    "variko.org": "aniplus",
    "t.me": "aniplus",  # fallback; AnimotionArt paths are disambiguated in provider_key_for_name
    "filimo.com": "filimo",
    "tv.filmnet.ir": "filmnet",
    "filmnet.ir": "filmnet",
    "sheyda.tv": "sheida",
    "tv.sheyda.tv": "sheida",
    "televika.com": "sheida",  # Sheida content on Televika
    "sorenvhs.ir": "soren",
    "tehrandubshow.com": "tehran_dubshow",
}

_PROVIDER_KEY_BY_NAME: dict[str, str] = {
    **{fa_name: _PROVIDER_KEY_BY_HOST.get(domain, "") for domain, fa_name in _PORTAL_NAMES.items()},
    "زردفیلم": "zardfilm",
    "زرین‌فیلم": "zarrinfilm",
    "زرین فیلم": "zarrinfilm",
    "زرفیلم": "zarfilm",
    "انیمیشن آرت": "animateart",
    "انی‌پلاس": "aniplus",
    "انی پلاس": "aniplus",
    "فیلیمو": "filimo",
    "فیلم‌نت": "filmnet",
    "فیلم نت": "filmnet",
    "شیدا": "sheida",
    "سورن": "soren",
    "دوبله سورن": "soren",
    "تهران دابشو": "tehran_dubshow",
    "دوبله تهران دابشو": "tehran_dubshow",
}
_PROVIDER_KEY_BY_NAME = {k: v for k, v in _PROVIDER_KEY_BY_NAME.items() if v}


def provider_key_for_name(name: str) -> str:
    """Canonical provider key for a slot key, host, URL, or Persian display name ('' if unknown)."""
    raw = (name or "").strip()
    if not raw:
        return ""
    low = raw.lower().replace("-", "_").replace(" ", "_")
    if low in PROVIDER_SLOT_KEYS:
        return low
    if raw in _PROVIDER_KEY_BY_NAME:
        return _PROVIDER_KEY_BY_NAME[raw]
    host = (urlparse(raw.lower()).hostname or raw.lower()) if "://" in raw else raw.lower()
    host = host.removeprefix("www.").strip("/")
    if host == "t.me" and "://" in raw:
        tg_path = urlparse(raw.lower()).path
        if "animotionart" in tg_path or "animateart" in tg_path:
            return "animateart"
        if "aniplus" in tg_path:
            return "aniplus"
    if host in _PROVIDER_KEY_BY_HOST:
        return _PROVIDER_KEY_BY_HOST[host]
    for domain, key in _PROVIDER_KEY_BY_HOST.items():
        if host.endswith("." + domain) or domain in host:
            return key
    norm = normalize_text(raw)
    for fa_name, key in _PROVIDER_KEY_BY_NAME.items():
        if norm and norm == normalize_text(fa_name):
            return key
    return ""


def provider_key_for_source(source: MediaSource) -> str:
    """Canonical provider key for a release: slot key → host/name → display-name slug fallback."""
    for candidate in (source.mirror, source.page_url, source.label, source.url):
        key = provider_key_for_name(candidate)
        if key:
            return key
    display = portal_display_name(source.mirror or source.page_url or source.label or source.url)
    return re.sub(r"[^0-9a-z]+", "_", display.lower().strip()).strip("_")[:64]


def censorship_badge_label(code: str) -> str:
    """Return `'🔓 بدون سانسور'` or `'🛡️ با سانسور'` for censorship code (or empty string if unknown)."""
    c = (code or "").strip().lower()
    if c in (CENSORSHIP_UNCENSORED, "u"):
        return "🔓 بدون سانسور"
    if c in (CENSORSHIP_CENSORED, "c"):
        return "🛡️ با سانسور"
    return ""


def filter_sources_by_censorship(sources: Iterable[MediaSource], mode: str = "all") -> list[MediaSource]:
    """Filter `MediaSource` items by censorship mode: `'all'`, `'uncensored'` (`'u'`), or `'censored'` (`'c'`)."""
    src_list = list(sources)
    m = (mode or "all").strip().lower()
    if m in ("", "all", "a", "همه"):
        return src_list
    target = CENSORSHIP_UNCENSORED if m in (CENSORSHIP_UNCENSORED, "u", "بدون سانسور") else (
        CENSORSHIP_CENSORED if m in (CENSORSHIP_CENSORED, "c", "با سانسور") else ""
    )
    if not target:
        return src_list
    return [s for s in src_list if s.effective_censorship == target]


def available_censorship_modes(sources: Iterable[MediaSource]) -> set[str]:
    """Return the set of non-empty censorship codes present across `sources`."""
    modes: set[str] = set()
    for s in sources:
        c = s.effective_censorship
        if c:
            modes.add(c)
    return modes


def best_censorship_badges(item: TitleItem) -> list[str]:
    """Return ordered deduplicated censorship badges (`🔓 بدون سانسور`, `🛡️ با سانسور`) found on `item.sources`."""
    modes = available_censorship_modes(item.sources)
    badges: list[str] = []
    if CENSORSHIP_UNCENSORED in modes:
        badges.append(censorship_badge_label(CENSORSHIP_UNCENSORED))
    if CENSORSHIP_CENSORED in modes:
        badges.append(censorship_badge_label(CENSORSHIP_CENSORED))
    return badges


_BLOCKED_HTML_MARKERS: tuple[str, ...] = (
    "<title>bot verification</title>",
    "lsrecaptcha-form",
    "cf-browser-verification",
    "cdn-cgi/challenge-platform",
    "attention required! | cloudflare",
    "just a moment...",
    "checking your browser before accessing",
    "verify you are human",
    "ddos-guard",
    "arvancloud",
    "access denied |",
)


def _is_blocked_html(html_text: str) -> bool:
    """Detect bot-verification, Cloudflare, CAPTCHA, or error interstitial pages so portals are skipped cleanly."""
    if not html_text or len(html_text.strip()) < 40:
        return True
    head = html_text[:6000].lower()
    if any(marker in head for marker in _BLOCKED_HTML_MARKERS):
        # Short challenge/interstitial pages or explicit Bot Verification / Cloudflare titles
        if (
            len(html_text) < 25000
            or "<title>bot verification</title>" in head
            or "lsrecaptcha-form" in head
            or "cdn-cgi/challenge-platform" in head
            or "<title>just a moment...</title>" in head
        ):
            return True
    # Short HTTP error pages masquerading as 200
    if len(html_text) < 4000 and any(
        err in head for err in ("<title>403 forbidden", "<title>502 bad gateway", "<title>503 service", "<title>access denied")
    ):
        return True
    return False


def audio_badge_label(audio_tag: str) -> str:
    """Return a clear icon + Persian badge for a release audio/subtitle tag."""
    if audio_tag == AUDIO_DUB:
        return f"🎙️ {AUDIO_DUB}"
    if audio_tag == AUDIO_SUB:
        return f"📝 {AUDIO_SUB}"
    return f"🔊 {AUDIO_ORIG}"


def format_approx_size(size_bytes: int = 0, size_label: str = "") -> str:
    """Format a compact approximate size label such as `~950 MB` or `1.4 GB`."""
    lbl = (size_label or "").strip()
    if lbl:
        return lbl
    b = max(0, int(size_bytes or 0))
    if b <= 0:
        return ""
    gb = 1024 * 1024 * 1024
    mb = 1024 * 1024
    if b >= gb:
        return f"~{b / gb:.1f} GB"
    if b >= mb:
        return f"~{round(b / mb)} MB"
    return f"~{max(1, round(b / 1024))} KB"


def best_portal_names(item: TitleItem) -> list[str]:
    """Return deduplicated Persian portal names present across `item.sources`."""
    seen: list[str] = []
    for s in item.sources:
        name = portal_display_name(s.mirror or s.page_url or s.url)
        if name and name not in seen:
            seen.append(name)
    return seen


def select_best_portal_group(
    sources: Iterable[MediaSource],
    *,
    censorship_pref: str = "all",
    source_offset: int = 0,
    provider_scores: dict[str, int] | None = None,
    exclude_portal: str = "",
) -> tuple[str, list[MediaSource], int, int, bool]:
    """Select ONLY the single best, most complete portal matching `censorship_pref` (never dumping multiple portals).

    Returns `(portal_name, portal_sources, active_offset, total_portals, matched_censorship)`.
    When `total_portals > 1`, the caller can offer an optional `🔄 تغییر منبع` button incrementing `source_offset`.
    `provider_scores` (provider key → net user rating) ranks higher-rated portals first;
    `exclude_portal` (Persian display name) drops one portal so «تغییر منبع» never re-serves it.
    """
    src_list = [s for s in sources if s.is_direct_media or s.page_url]
    if not src_list:
        return "", [], 0, 0, False

    pref = (censorship_pref or "all").strip().lower()
    if pref in ("u", "بدون سانسور"):
        pref = CENSORSHIP_UNCENSORED
    elif pref in ("c", "با سانسور"):
        pref = CENSORSHIP_CENSORED
    elif pref not in (CENSORSHIP_UNCENSORED, CENSORSHIP_CENSORED):
        pref = "all"

    matched = filter_sources_by_censorship(src_list, pref) if pref != "all" else list(src_list)
    matched_pref = bool(matched) if pref != "all" else True
    # The requested version is a contract: absence must never select the opposite version.
    if not matched:
        return "", [], 0, 0, False
    working = matched

    groups: dict[str, list[MediaSource]] = {}
    for s in working:
        pname = portal_display_name(s.mirror or s.page_url or s.url) or "منبع اصلی"
        groups.setdefault(pname, []).append(s)
    if exclude_portal:
        groups.pop(exclude_portal.strip(), None)
        if not groups:
            return "", [], 0, 0, False

    def _portal_rank(item_kv: tuple[str, list[MediaSource]]) -> tuple[int, int, int, int, int, int, int]:
        pname, p_sources = item_kv
        direct = [x for x in p_sources if x.is_direct_media]
        pool_for_rank = direct or p_sources
        # Self-ranking: user-rated providers move up. Unknown scores count as neutral 0.
        net = int((provider_scores or {}).get(provider_key_for_name(pname), 0))
        cens_match = 0 if (pref == "all" or any(x.effective_censorship == pref for x in pool_for_rank)) else 1
        has_direct = 0 if direct else 1
        best_audio = min((_AUDIO_PRIORITY.get(x.audio_tag, 9) for x in pool_for_rank), default=9)
        distinct_quals = len({x.quality for x in direct if x.quality})
        best_q = min((_QUALITY_PRIORITY.get(x.quality, 9) for x in pool_for_rank), default=9)
        episodes = len({(x.season, x.episode) for x in direct})
        return (cens_match, has_direct, -net, -episodes, -distinct_quals, best_audio, best_q)

    ranked = sorted(groups.items(), key=_portal_rank)
    total_portals = len(ranked)
    eff_offset = int(source_offset or 0) % max(1, total_portals)
    chosen_name, chosen_sources = ranked[eff_offset]
    direct_only = [s for s in chosen_sources if s.is_direct_media]
    return chosen_name, sort_sources(direct_only or chosen_sources), eff_offset, total_portals, matched_pref


def best_single_portal_summary(item: TitleItem, censorship_pref: str = "all") -> tuple[str, str, int]:
    """Return `(best_portal_name, effective_censorship_badge, total_portals)` for a clean non-cluttered Title Card."""
    pname, psources, _off, total_p, _matched = select_best_portal_group(
        item.sources,
        censorship_pref=censorship_pref,
        source_offset=0,
    )
    badge = ""
    if psources:
        badge = censorship_badge_label(psources[0].effective_censorship)
    return pname, badge, total_p


# ---------- Pro Search (Persian + English + Finglish + Combined Filter Parsing + Suggestions) ----------

_FINGLISH_TITLE_ALIASES: dict[str, str] = {
    "interstelar": "Interstellar",
    "interstellar": "Interstellar",
    "miyane setarei": "Interstellar",
    "mian setarei": "Interstellar",
    "miyan setarei": "Interstellar",
    "breking bad": "Breaking Bad",
    "beriking bad": "Breaking Bad",
    "breaking bad": "Breaking Bad",
    "atak an taytan": "Attack on Titan",
    "attack on titan": "Attack on Titan",
    "hamle be titan": "Attack on Titan",
    "hamleh be titan": "Attack on Titan",
    "van pis": "One Piece",
    "one pis": "One Piece",
    "wan pis": "One Piece",
    "geym af teronz": "Game of Thrones",
    "game of terons": "Game of Thrones",
    "baziye takhto taj": "Game of Thrones",
    "bazi takht o taj": "Game of Thrones",
    "baziye morakab": "Squid Game",
    "eskuid geym": "Squid Game",
    "squid geym": "Squid Game",
    "oppenhaymer": "Oppenheimer",
    "openheimer": "Oppenheimer",
    "openhaymer": "Oppenheimer",
    "insepshen": "Inception",
    "inseption": "Inception",
    "talghin": "Inception",
    "talqin": "Inception",
    "piki belaynderz": "Peaky Blinders",
    "piki blaynders": "Peaky Blinders",
    "stranger tings": "Stranger Things",
    "estrenjer tingz": "Stranger Things",
    "akharin bazmandegan": "The Last of Us",
    "last af as": "The Last of Us",
    "marde ankabooti": "Spider-Man",
    "espayderman": "Spider-Man",
    "spiderman": "Spider-Man",
    "betman": "Batman",
    "shovalie tariki": "The Dark Knight",
    "pedarkhande": "The Godfather",
    "godfader": "The Godfather",
    "demon esleyer": "Demon Slayer",
    "kimetsu": "Demon Slayer",
    "jojotso kaysen": "Jujutsu Kaisen",
    "jujutsu kaysen": "Jujutsu Kaisen",
    "naroto": "Naruto",
    "vaykingha": "Vikings",
    "severans": "Severance",
    "doun": "Dune",
    "telmase": "Dune",
    "chernobil": "Chernobyl",
    "frendz": "Friends",
    "shoshank": "The Shawshank Redemption",
    "restegari dar shoshank": "The Shawshank Redemption",
    "میان ستاره ای": "Interstellar",
    "بین ستاره ای": "Interstellar",
    "بریکینگ بد": "Breaking Bad",
    "حمله به تایتان": "Attack on Titan",
    "اتک آن تایتان": "Attack on Titan",
    "وان پیس": "One Piece",
    "بازی تاج و تخت": "Game of Thrones",
    "جداسازی": "Severance",
}

_QUERY_KIND_TOKENS: dict[str, str] = {
    "فیلم": "فیلم",
    "سینمایی": "فیلم",
    "film": "فیلم",
    "movie": "فیلم",
    "movies": "فیلم",
    "sinamayi": "فیلم",
    "سریال": "سریال",
    "serial": "سریال",
    "series": "سریال",
    "انیمه": "انیمه",
    "anime": "انیمه",
}

_QUERY_GENRE_TOKENS: dict[str, str] = {
    "اکشن": "action",
    "action": "action",
    "akshan": "action",
    "akshen": "action",
    "درام": "drama",
    "drama": "drama",
    "deram": "drama",
    "کمدی": "comedy",
    "طنز": "comedy",
    "comedy": "comedy",
    "komedi": "comedy",
    "tanz": "comedy",
    "علمی تخیلی": "scifi",
    "علمی‌تخیلی": "scifi",
    "تخیلی": "scifi",
    "scifi": "scifi",
    "sci-fi": "scifi",
    "elmi takhayoli": "scifi",
    "ترسناک": "horror",
    "وحشت": "horror",
    "horror": "horror",
    "tarsnak": "horror",
    "جنایی": "crime",
    "پلیسی": "crime",
    "crime": "crime",
    "jenayi": "crime",
    "معمایی": "mystery",
    "رازآلود": "mystery",
    "mystery": "mystery",
    "moamayi": "mystery",
    "هیجان انگیز": "thriller",
    "هیجان‌انگیز": "thriller",
    "دلهره آور": "thriller",
    "thriller": "thriller",
    "hayajan angiz": "thriller",
    "عاشقانه": "romance",
    "رمانتیک": "romance",
    "romance": "romance",
    "asheghane": "romance",
    "ماجراجویی": "adventure",
    "ماجرایی": "adventure",
    "adventure": "adventure",
    "majrajuyi": "adventure",
    "فانتزی": "fantasy",
    "fantasy": "fantasy",
    "fantezi": "fantasy",
    "انیمیشن": "animation",
    "کارتون": "animation",
    "animation": "animation",
    "animeshen": "animation",
    "مستند": "documentary",
    "documentary": "documentary",
    "mostanad": "documentary",
    "خانوادگی": "family",
    "family": "family",
    "khanevadegi": "family",
    "تاریخی": "history",
    "جنگی": "history",
    "history": "history",
    "war": "history",
    "tarikhi": "history",
    "jangi": "history",
    "بیوگرافی": "biography",
    "زندگینامه": "biography",
    "biography": "biography",
    "ایرانی": "iranian",
    "iranian": "iranian",
    "irani": "iranian",
}


@dataclass(frozen=True)
class ProSearchPlan:
    raw_query: str
    title_query: str
    resolved_en: str = ""
    kind: str | None = None
    genre: str | None = None
    year_spec: str | None = None
    censorship: str | None = None

    @property
    def is_pure_filter(self) -> bool:
        return not self.title_query and any((self.kind, self.genre, self.year_spec, self.censorship))


def _phonetic_skeleton(text: str) -> str:
    """Build a vowel-collapsed ASCII consonant skeleton so Finglish typos match English titles reliably."""
    s = re.sub(r"[^a-z0-9]+", "", (text or "").lower())
    s = (
        s.replace("sh", "S")
        .replace("ch", "C")
        .replace("kh", "K")
        .replace("gh", "G")
        .replace("ph", "f")
        .replace("ck", "k")
        .replace("qu", "k")
    )
    if len(s) <= 3:
        return s.lower()
    first = s[0]
    rest = re.sub(r"[aeiouy]+", "", s[1:])
    rest = re.sub(r"(.)\1+", r"\1", rest)
    return (first + rest).lower()


def resolve_finglish_query(query: str, *, candidate_pool: Iterable[TitleItem] = ()) -> str:
    """Resolve Finglish / misspelled Latin queries (e.g. `interstelar`, `miyane setarei`, `atak an taytan`)."""
    norm = normalize_text(query)
    if not norm:
        return ""
    if norm in _FINGLISH_TITLE_ALIASES:
        return _FINGLISH_TITLE_ALIASES[norm]
    if has_persian(norm):
        return ""
    for alias, target in _FINGLISH_TITLE_ALIASES.items():
        if len(norm) >= 5 and (norm == alias or alias in norm):
            return target

    skel = _phonetic_skeleton(norm)
    if len(skel) >= 4:
        for alias, target in _FINGLISH_TITLE_ALIASES.items():
            if _phonetic_skeleton(alias) == skel:
                return target
        for item in candidate_pool:
            if item.title_en and _phonetic_skeleton(item.title_en) == skel:
                return item.title_en
    return ""


def parse_pro_search_query(raw_query: str, *, candidate_pool: Iterable[TitleItem] = ()) -> ProSearchPlan:
    """Parse Persian, English, Finglish, and combined queries (e.g. `فیلم اکشن 2024 بدون سانسور`)."""
    raw = re.sub(r"\s+", " ", (raw_query or "").strip())[:100]
    if not raw:
        return ProSearchPlan(raw_query="", title_query="")

    working = re.sub(r'^(فیلم|سریال|انیمه)\u200c?ها(?:ی)?\b', r'\1', normalize_text(raw))
    detected_cens: str | None = None
    for phrase, c_val in (
        ("بدون سانسور", CENSORSHIP_UNCENSORED),
        ("بدونه سانسور", CENSORSHIP_UNCENSORED),
        ("bedone sansor", CENSORSHIP_UNCENSORED),
        ("bedoon sansor", CENSORSHIP_UNCENSORED),
        ("bedoon sansoor", CENSORSHIP_UNCENSORED),
        ("uncensored", CENSORSHIP_UNCENSORED),
        ("با سانسور", CENSORSHIP_CENSORED),
        ("سانسور شده", CENSORSHIP_CENSORED),
        ("سانسورشده", CENSORSHIP_CENSORED),
        ("ba sansor", CENSORSHIP_CENSORED),
        ("censored", CENSORSHIP_CENSORED),
    ):
        if phrase in working:
            detected_cens = c_val
            working = working.replace(phrase, " ")
            break

    detected_genre: str | None = None
    # Match multi-word genres first (`علمی تخیلی`, `هیجان انگیز`, `elmi takhayoli`)
    for g_phrase in sorted(_QUERY_GENRE_TOKENS, key=len, reverse=True):
        pattern = rf"(?:^|\s){re.escape(g_phrase)}(?=\s|$)"
        if re.search(pattern, working):
            # Only strip genre word if accompanied by another filter/type token so searching the movie "Action" or "Comedy" still works when standalone English
            tokens_count = len(working.split())
            if tokens_count >= 2 or has_persian(g_phrase) or g_phrase in ("akshan", "komedi", "tarsnak", "jenayi", "moamayi", "mostanad", "irani"):
                detected_genre = _QUERY_GENRE_TOKENS[g_phrase]
                working = re.sub(pattern, " ", working, count=1)
                break

    detected_year: str | None = None
    span = re.search(r'\b((?:19|20)\d\d)\s*(?:تا|[-–])\s*((?:19|20)\d\d)\b', working)
    if span:
        detected_year = '-'.join(sorted(span.groups()))
        working = working[:span.start()] + ' ' + working[span.end():]
    elif detected_genre or working.strip().partition(' ')[0] in _QUERY_KIND_TOKENS:
        era = re.search(r'\b(کلاسیک و قدیمی|کلاسیک|قدیمی|قدیم|جدید و روز|جدید)\b', working)
        if era:
            detected_year = f'2021-{datetime.now(timezone.utc).year}' if era[0].startswith('جدید') else '1888-2009'
            working = working[:era.start()] + ' ' + working[era.end():]
    decade = re.search(r"(?:دهه\s+|\bdecade\s+)((?:19|20)\d0)(?:s)?(?=\s|$)", working)
    if decade:
        detected_year = f"d{decade.group(1)}"
        working = working[:decade.start()] + " " + working[decade.end():]
    m_yr = re.search(r"(?:^|\s)((?:19|20)\d{2})(?=\s|$)", working)
    if m_yr:
        yr_str = m_yr.group(1)
        # Keep standalone year titles like "1917" or "2012" as title queries unless paired with other words!
        if len(working.split()) >= 2 or detected_genre or detected_cens:
            detected_year = f"e{yr_str}"
            working = (working[: m_yr.start()] + " " + working[m_yr.end() :]).strip()

    tokens = [t for t in working.split() if t]
    detected_kind: str | None = None
    if tokens and tokens[0] in _QUERY_KIND_TOKENS:
        detected_kind = _QUERY_KIND_TOKENS[tokens[0]]
        tokens = tokens[1:]

    # Strip filler Persian prepositions when user wrote a natural phrase like "فیلم های جدید اکشن"
    if detected_kind or detected_genre or detected_year or detected_cens:
        tokens = [t for t in tokens if t not in ("های", "ها", "جدید", "بهترین", "ترند", "محبوب", "از", "در", "سال")]

    clean_title = " ".join(tokens).strip()
    pool_items = list(candidate_pool) or list(_TRENDING_SWR_POOL.get("items") or [])  # type: ignore[arg-type]
    resolved_en = resolve_finglish_query(clean_title or raw, candidate_pool=pool_items) if clean_title else ""

    return ProSearchPlan(
        raw_query=raw,
        title_query=clean_title,
        resolved_en=resolved_en,
        kind=detected_kind,
        genre=detected_genre,
        year_spec=detected_year,
        censorship=detected_cens,
    )


DEFAULT_SEARCH_SUGGESTIONS: tuple[tuple[str, str], ...] = (
    ("🎬 میان‌ستاره‌ای (Interstellar)", "Interstellar"),
    ("📺 بریکینگ بد (Breaking Bad)", "Breaking Bad"),
    ("🎌 حمله به تایتان (Attack on Titan)", "Attack on Titan"),
    ("🎬 تلماسه ۲ (Dune: Part Two)", "Dune: Part Two"),
    ("📺 جداسازی (Severance)", "Severance"),
    ("🎌 وان پیس (One Piece)", "One Piece"),
)


def suggest_search_queries(
    raw_query: str = "",
    *,
    pool: Iterable[TitleItem] = (),
    limit: int = 6,
) -> list[tuple[str, str]]:
    """Return clickable `(button_label, query_or_slug)` search suggestions from live pool & fuzzy matches."""
    cap = max(1, int(limit))
    live_pool = _discovery_pool(list(pool) or list(_TRENDING_SWR_POOL.get("items") or []))
    q_norm = normalize_text(raw_query)
    out: list[tuple[str, str]] = []
    seen_q: set[str] = set()

    if q_norm:
        resolved = resolve_finglish_query(q_norm, candidate_pool=live_pool)
        if resolved and normalize_text(resolved) != q_norm:
            seen_q.add(normalize_text(resolved))
            out.append((f"💡 {resolved}", resolved))

        q_skel = _phonetic_skeleton(q_norm)
        for it in live_pool:
            t_en = (it.title_en or "").strip()
            t_fa = (it.title_fa or "").strip()
            probe = normalize_text(f"{t_fa} {t_en}")
            match = (
                (len(q_norm) >= 2 and q_norm in probe)
                or (len(q_skel) >= 3 and t_en and q_skel in _phonetic_skeleton(t_en))
            )
            if match:
                target = t_en or t_fa
                nk = normalize_text(target)
                if nk and nk not in seen_q:
                    seen_q.add(nk)
                    disp = t_fa if (t_fa and has_persian(t_fa)) else target
                    icon = "🎌" if it.kind == "انیمه" else ("📺" if it.kind == "سریال" else "🎬")
                    out.append((f"{icon} {disp[:34]}", f"slug:{it.slug}"))
                    if len(out) >= cap:
                        return out

    for it in live_pool:
        target = it.title_en or it.title_fa
        nk = normalize_text(target)
        if nk and nk not in seen_q:
            seen_q.add(nk)
            disp = it.title_fa if has_persian(it.title_fa) else target
            icon = {"فیلم": "🎬", "سریال": "📺", "انیمه": "🎌"}.get(it.kind, "🎬")
            out.append((f"{icon} {disp[:34]} {it.year[:4]}".rstrip(), f"slug:{it.slug}"))
            if len(out) >= cap:
                return out[:cap]

    for lbl, q_val in DEFAULT_SEARCH_SUGGESTIONS:
        nk = normalize_text(q_val)
        if nk not in seen_q:
            seen_q.add(nk)
            out.append((lbl, q_val))
            if len(out) >= cap:
                break
    return out


def normalize_quality(raw: str) -> str:
    s = to_ascii_digits(raw or "").lower()
    if "2160" in s or "4k" in s:
        return "2160p"
    if "1080" in s:
        return "1080p"
    if "720" in s:
        return "720p"
    if "480" in s:
        return "480p"
    if "360" in s:
        return "360p"
    return ""


def detect_audio_tag(text: str) -> str:
    norm = normalize_text(text)
    if _DUB_RE.search(norm):
        return AUDIO_DUB
    if _SUB_RE.search(norm):
        return AUDIO_SUB
    return AUDIO_ORIG


def _parse_size_label(text: str) -> tuple[str, int]:
    norm = to_ascii_digits(text or "")
    m = _SIZE_RE.search(norm)
    if not m:
        return "", 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("gb", "گیگابایت", "گیگ"):
        return f"{val:g} GB", int(val * 1024 * 1024 * 1024)
    if unit in ("mb", "مگابایت", "مگ"):
        return f"{val:g} MB", int(val * 1024 * 1024)
    return f"{val:g} KB", int(val * 1024)


def _fa_num(token: str) -> int:
    t = to_ascii_digits(token or "").strip()
    if t.isdigit():
        return int(t)
    return _PERSIAN_ORDINALS.get(t, 0)


def extract_season_episode(text: str, default_season: int = 0) -> tuple[int, int]:
    """Extract `(season, episode)` from English (`S01E02`, `1x02`) or Persian (`فصل 1 قسمت 2`) strings."""
    s_txt = to_ascii_digits(text or "").replace("_", ".")
    m = _SE_EN_RE.search(s_txt)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _SE_X_RE.search(s_txt)
    if m:
        return int(m.group(1)), int(m.group(2))
    ms_fa = _SEASON_FA_RE.search(s_txt)
    me_fa = _EP_FA_RE.search(s_txt)
    season = _fa_num(ms_fa.group(1)) if ms_fa else 0
    episode = _fa_num(me_fa.group(1)) if me_fa else 0
    if not season:
        ms_en = _SEASON_EN_RE.search(s_txt)
        if ms_en:
            season = int(ms_en.group(1))
    if not episode:
        me_en = _EP_EN_RE.search(s_txt)
        if me_en:
            episode = int(me_en.group(1))
    if episode > 0 and season == 0:
        season = default_season or 1
    return season, episode


def translate_genres_fa(genres: Iterable[str]) -> str:
    out: list[str] = []
    seen: set[str] = set()
    for g in genres:
        clean = (g or "").strip()
        if not clean:
            continue
        fa = _GENRE_FA.get(clean.lower(), clean)
        if fa not in seen:
            seen.add(fa)
            out.append(fa)
    return " · ".join(out[:4])


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    txt = html.unescape(_HTML_TAG_RE.sub(" ", raw))
    return re.sub(r"\s+", " ", txt).strip()


def sort_sources(sources: Iterable[MediaSource]) -> list[MediaSource]:
    """Sort media sources strictly prioritizing `دوبله فارسی` > `زیرنویس فارسی` > `زبان اصلی`, then quality."""
    dedup: dict[tuple, MediaSource] = {}
    for src in sources:
        if not (src.url or src.page_url):
            continue
        key = (src.title_key, src.page_url, src.url, src.season, src.episode, src.effective_censorship)
        existing = dedup.get(key)
        if existing is None:
            dedup[key] = src
        else:
            # Prefer richer audio tag / explicit season+episode
            if _AUDIO_PRIORITY.get(src.audio_tag, 9) < _AUDIO_PRIORITY.get(existing.audio_tag, 9):
                dedup[key] = src
    return sorted(
        dedup.values(),
        key=lambda s: (
            0 if s.is_direct_media else 1,
            _AUDIO_PRIORITY.get(s.audio_tag, 9),
            _QUALITY_PRIORITY.get(s.quality, 9),
            s.season,
            s.episode,
        ),
    )


def valid_selection(item: TitleItem, season: int, episode: int) -> bool:
    if item.is_movie:
        return (season, episode) == (0, 0)
    return 1 <= season <= len(item.seasons) and 1 <= episode <= item.seasons[season - 1]


def select_episode_sources(item: TitleItem, season: int, episode: int) -> list[MediaSource]:
    """Return sorted direct downloadable media sources for `(season, episode)` (or movie `(0, 0)`)."""
    if not valid_selection(item, season, episode):
        return []
    direct = [s for s in item.sources if s.is_direct_media and _source_matches_title(s, item)]
    if not direct:
        return []
    if item.is_movie:
        if (season, episode) != (0, 0):
            return []
        exact = [s for s in direct if s.season == 0 and s.episode == 0]
        return sort_sources(exact)
    if season <= 0 or episode <= 0:
        return []
    exact = [s for s in direct if s.season == season and s.episode == episode]
    if exact:
        return sort_sources(exact)
    return []


def filter_sources_by_quality(sources: list[MediaSource], quality: str = "") -> list[MediaSource]:
    q = normalize_quality(quality)
    if not q:
        return list(sources)
    hits = [s for s in sources if s.quality == q]
    return hits or list(sources)


def best_audio_badge(item: TitleItem) -> str:
    """Return the highest-priority Persian audio/sub tag detected across `item.sources`."""
    tags = [s.audio_tag for s in item.sources if s.audio_tag in (AUDIO_DUB, AUDIO_SUB)]
    if AUDIO_DUB in tags:
        return f"🎙️ {AUDIO_DUB}"
    if AUDIO_SUB in tags:
        return f"📝 {AUDIO_SUB}"
    return ""


def best_mirror_url(item: TitleItem) -> str:
    for s in item.sources:
        if s.page_url and is_public_http_url(s.page_url, require_tld=True):
            return s.page_url
    return ""


def get_persian_mirrors(*, prefer_anime: bool = False, censorship: str = "") -> tuple[str, ...]:
    """Return enabled default/configured portals; preserve version choice and Film2Movie opt-out."""
    raw = (os.getenv("MOVIES_PERSIAN_MIRRORS") or "").strip()
    if not raw:
        base_mirrors = list(DEFAULT_PERSIAN_MIRRORS)
    else:
        out: list[str] = []
        for part in raw.split(","):
            m = part.strip().rstrip("/")
            if not m:
                continue
            if "://" not in m:
                m = "https://" + m
            if is_public_http_url(m, require_tld=True) and m not in out:
                out.append(m)
        base_mirrors = out if out else list(DEFAULT_PERSIAN_MIRRORS)

    base_mirrors = [m for m in base_mirrors if download_portal_enabled(m)]
    c_norm = (censorship or "").strip().lower()
    if c_norm in (CENSORSHIP_UNCENSORED, "u"):
        base_mirrors = [m for m in base_mirrors if portal_censorship(m) == CENSORSHIP_UNCENSORED]
    elif c_norm in (CENSORSHIP_CENSORED, "c"):
        base_mirrors = [m for m in base_mirrors if portal_censorship(m) == CENSORSHIP_CENSORED]

    if prefer_anime:
        anime_first = [m for m in base_mirrors if "aniplus" in m.lower()]
        others = [m for m in base_mirrors if "aniplus" not in m.lower()]
        base_mirrors = anime_first + others

    return tuple(base_mirrors)


def build_mirror_search_url(mirror_base: str, query: str) -> str:
    base = mirror_base.rstrip("/")
    host = (urlparse(base).hostname or "").lower()
    if "zarinfilm" in host:
        return f"{base}/search?q={quote_plus(query)}"
    if "zarfilm" in host:
        return f"{base}/?s={quote_plus(query)}"
    if "digimoviez" in host:
        return f"{base}/?s={quote_plus(query)}"
    if "aniplus" in host:
        return f"{base}/search?s={quote_plus(query)}"
    if "uptvs" in host:
        return f"{base}/search/?q={quote_plus(query)}"
    if "film2movie" in host:
        return f"{base}/search/{quote(query, safe='')}"
    if "doostihaa" in host or "hexdownload" in host or "hexdl" in host or "film2serial" in host:
        return f"{base}/?s={quote_plus(query)}"
    return f"{base}/?s={quote_plus(query)}"


# ---------- Pure Metadata API Parsers (100% Offline-Testable) ----------


def _runtime(value: object) -> int:
    raw = str(value or '').strip().lower()
    if raw.isdecimal() and len(raw) <= 4:
        return int(raw)
    hours = re.search(r'\b(\d{1,2})\s*h', raw)
    minutes = re.search(r'\b(\d{1,3})\s*m', raw)
    return (int(hours[1]) * 60 if hours else 0) + (int(minutes[1]) if minutes else 0)


def _release_status(value: object) -> str:
    label = str(value or '').strip().lower()
    if label in {'ended', 'finished', 'finished airing', 'completed'}:
        return 'finished'
    if label in {'running', 'currently airing', 'current', 'returning series', 'releasing'}:
        return 'ongoing'
    return ''


def parse_tvmaze_search(payload: object) -> list[TitleItem]:
    """Parse `https://api.tvmaze.com/search/shows?q=...` JSON response into `TitleItem` list."""
    if not isinstance(payload, list):
        return []
    out: list[TitleItem] = []
    for entry in payload[:10]:
        if not isinstance(entry, dict):
            continue
        show = entry.get("show")
        if not isinstance(show, dict):
            continue
        name = str(show.get("name") or "").strip()
        if not name:
            continue
        tvm_id = int(show.get("id") or 0)
        externals = show.get("externals") if isinstance(show.get("externals"), dict) else {}
        imdb_id = str(externals.get("imdb") or "").strip()
        genres_raw = show.get("genres") if isinstance(show.get("genres"), list) else []
        lang = str(show.get("language") or "").lower()
        show_type = str(show.get("type") or "").lower()
        is_anime = (
            any(str(g).lower() == "anime" for g in genres_raw)
            or (show_type == "animation" and lang == "japanese")
        )
        kind = "انیمه" if is_anime else "سریال"
        premiered = str(show.get("premiered") or "")[:4]
        ended = str(show.get("ended") or "")[:4]
        if premiered and ended and ended != premiered:
            year = f"{premiered}–{ended}"
        else:
            year = premiered
        avg = (show.get("rating") or {}).get("average") if isinstance(show.get("rating"), dict) else None
        imdb_rating = f"{float(avg):.1f}/10" if avg is not None else ""
        img = show.get("image") if isinstance(show.get("image"), dict) else {}
        poster_url = str(img.get("original") or img.get("medium") or "").strip()
        summary_en = strip_html(str(show.get("summary") or ""))[:700]
        slug = make_slug(imdb_id=imdb_id, tvmaze_id=tvm_id, title_en=name, year=year)
        out.append(
            TitleItem(
                slug=slug,
                title_en=name,
                title_fa=name,
                kind=kind,
                year=year,
                imdb_id=imdb_id,
                imdb_rating=imdb_rating,
                genres=translate_genres_fa(genres_raw),
                poster_url=poster_url,
                plot_fa="",
                seasons=(),
                plot_en=summary_en,
                tvmaze_id=tvm_id,
                runtime_minutes=_runtime(show.get('runtime') or show.get('averageRuntime')),
                status=_release_status(show.get('status')) or ('finished' if ended else ''),
            )
        )
    return out


def parse_tvmaze_show_episodes(payload: object) -> tuple[int, ...]:
    """Parse `/shows/{id}?embed=episodes` or `/shows/{id}/episodes` into `(s1_eps, s2_eps, ...)`."""
    episodes: list[dict] = []
    if isinstance(payload, dict):
        embedded = payload.get("_embedded")
        if isinstance(embedded, dict) and isinstance(embedded.get("episodes"), list):
            episodes = embedded["episodes"]
    elif isinstance(payload, list):
        episodes = payload
    if not episodes:
        return ()
    by_season: dict[int, set[int]] = {}
    for ep in episodes:
        if not isinstance(ep, dict):
            continue
        s_num = ep.get("season")
        e_num = ep.get("number")
        if isinstance(s_num, int) and s_num >= 1 and isinstance(e_num, int) and e_num >= 1:
            by_season.setdefault(s_num, set()).add(e_num)
    if not by_season:
        return ()
    max_s = max(by_season)
    return tuple(max(by_season.get(s, ()), default=0) for s in range(1, max_s + 1))


def _optimize_imdb_poster(url: str) -> str:
    clean = (url or "").strip()
    if clean.endswith("._V1_.jpg") and "media-amazon.com" in clean:
        return clean[:-9] + "._V1_UX800_.jpg"
    return clean


def parse_imdb_suggestions(payload: object) -> list[TitleItem]:
    """Parse IMDb Instant Suggestion API (`v3.sg.media-imdb.com/suggestion/...`) into `TitleItem` list."""
    if not isinstance(payload, dict):
        return []
    rows = payload.get("d")
    if not isinstance(rows, list):
        return []
    out: list[TitleItem] = []
    for row in rows[:10]:
        if not isinstance(row, dict):
            continue
        imdb_id = str(row.get("id") or "").strip()
        if not imdb_id.startswith("tt"):
            continue
        title_en = str(row.get("l") or "").strip()
        if not title_en:
            continue
        qid = str(row.get("qid") or row.get("q") or "").strip().lower()
        if qid in ("videogame", "video game", "podcastseries", "podcastepisode", "musicvideo"):
            continue
        is_series = qid in ("tvseries", "tvminiseries", "tv series", "tv mini-series", "tv mini series")
        kind = "سریال" if is_series else "فیلم"
        yr_range = str(row.get("yr") or "").strip().replace("-", "–")
        year = yr_range or (str(row.get("y")) if row.get("y") else "")
        img = row.get("i") if isinstance(row.get("i"), dict) else {}
        poster_url = _optimize_imdb_poster(str(img.get("imageUrl") or ""))
        cast = str(row.get("s") or "").strip()
        slug = make_slug(imdb_id=imdb_id, title_en=title_en, year=year)
        out.append(
            TitleItem(
                slug=slug,
                title_en=title_en,
                title_fa=title_en,
                kind=kind,
                year=year,
                imdb_id=imdb_id,
                poster_url=poster_url,
                plot_en=f"Starring: {cast}" if cast else "",
            )
        )
    return out


def parse_jikan_anime(payload: object) -> list[TitleItem]:
    """Parse Jikan v4 anime search response (`api.jikan.moe/v4/anime`) into `TitleItem` list."""
    if not isinstance(payload, dict):
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    out: list[TitleItem] = []
    for row in rows[:25]:
        if not isinstance(row, dict):
            continue
        mal_id = int(row.get("mal_id") or 0)
        title_en = str(row.get("title_english") or row.get("title") or "").strip()
        if not title_en:
            continue
        atype = str(row.get("type") or "").lower()
        eps = int(row.get("episodes") or 0)
        kind = "فیلم" if atype == "movie" else "انیمه"
        seasons = () if kind == "فیلم" else ((eps,) if eps > 0 else ())
        year = str(row.get("year") or "")
        if not year:
            aired = row.get("aired") if isinstance(row.get("aired"), dict) else {}
            year = str(aired.get("from") or "")[:4]
        score = row.get("score")
        rating = f"{float(score):.1f}/10" if score else ""
        genres_raw = [g.get("name", "") for g in (row.get("genres") or []) if isinstance(g, dict)]
        images = row.get("images") if isinstance(row.get("images"), dict) else {}
        jpg = images.get("jpg") if isinstance(images.get("jpg"), dict) else {}
        poster_url = str(jpg.get("large_image_url") or jpg.get("image_url") or "").strip()
        synopsis = strip_html(str(row.get("synopsis") or ""))[:700]
        slug = make_slug(mal_id=mal_id, title_en=title_en, year=year)
        out.append(
            TitleItem(
                slug=slug,
                title_en=title_en,
                title_fa=title_en,
                kind=kind,
                year=year,
                imdb_rating=rating,
                genres=translate_genres_fa(genres_raw),
                poster_url=poster_url,
                seasons=seasons,
                plot_en=synopsis,
                runtime_minutes=_runtime(row.get('duration')),
                status=_release_status(row.get('status')),
            )
        )
    return out


def parse_kitsu_anime(payload: object) -> list[TitleItem]:
    """Real keyless Kitsu JSON:API anime metadata; no media availability implied."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return []
    items = []
    for row in payload["data"][:20]:
        attrs = row.get("attributes") or {}
        titles = attrs.get("titles") or {}
        title = str(titles.get("en") or attrs.get("canonicalTitle") or titles.get("en_jp") or "").strip()
        if not title:
            continue
        episodes = int(attrs.get("episodeCount") or 0)
        year = str(attrs.get("startDate") or "")[:4]
        items.append(TitleItem(
            slug="kitsu_" + str(row["id"]), title_en=title, title_fa=title,
            runtime_minutes=_runtime(attrs.get('episodeLength')),
            status=_release_status(attrs.get('status')),
            kind="فیلم" if attrs.get("subtype") == "movie" else "انیمه", year=year,
            genres="انیمه", poster_url=str((attrs.get("posterImage") or {}).get("large") or ""),
            seasons=() if attrs.get("subtype") == "movie" else ((episodes,) if episodes else ()),
            plot_en=strip_html(str(attrs.get("synopsis") or ""))[:700],
        ))
    return items


_WIKI_MEDIA_HINTS = ("فیلم", "سریال", "مجموعه تلویزیونی", "انیمه", "سینمایی", "مانگا", "کارگردانی", "پخش")


def _clean_wiki_title(title: str) -> str:
    return re.sub(r"\s*\([^)]*(?:فیلم|سریال|مجموعه|انیمه|مانگا|\d{4})[^)]*\)\s*$", "", (title or "").strip()).strip()


def parse_wikipedia_fa_response(payload: object, *, expected_en: str = "") -> tuple[str, str, str]:
    """Parse MediaWiki FA API JSON returning `(title_fa, plot_fa, en_title)`."""
    if not isinstance(payload, dict):
        return "", "", ""
    pages = (payload.get("query") or {}).get("pages")
    if not isinstance(pages, dict):
        return "", "", ""

    exp_norm = normalize_text(expected_en) if expected_en else ""
    ranked: list[tuple[int, int, str, str, str]] = []
    for page in pages.values():
        if not isinstance(page, dict) or page.get("missing") is not None:
            continue
        title = str(page.get("title") or "").strip()
        extract = strip_html(str(page.get("extract") or ""))
        if not title or "ابهام‌زدایی" in title or "ابهام‌زدایی" in extract[:140]:
            continue
        score = 0
        combined = f"{title} {extract[:240]}"
        for kw in _WIKI_MEDIA_HINTS:
            if kw in combined:
                score += 2
        if "شخصیت" in extract[:160] or title.startswith("فهرست"):
            score -= 6
        if len(extract) >= 40:
            score += 1
        en_title = ""
        langlinks = page.get("langlinks")
        if isinstance(langlinks, list) and langlinks:
            first = langlinks[0]
            if isinstance(first, dict):
                en_title = str(first.get("*") or first.get("title") or "").strip()
                en_title = re.sub(r"\s*\([^)]*(?:film|TV series|series|anime|miniseries)\)\s*$", "", en_title, flags=re.I).strip()
        if exp_norm and en_title and normalize_text(en_title) == exp_norm:
            score += 20
        idx_order = int(page.get("index") or 99)
        ranked.append((-score, idx_order, _clean_wiki_title(title), extract[:650], en_title))

    if not ranked:
        return "", "", ""
    ranked.sort(key=lambda r: (r[0], r[1]))
    _, _, title_fa, plot_fa, en_title = ranked[0]  # type: ignore[misc]
    return title_fa, plot_fa, en_title


# ---------- Pure Persian Movie/Series Mirror HTML Parsers (Offline-Testable) ----------


def _collect_badge_text(node) -> str:
    """Collect text plus `title`/`aria-label` attributes from icon badges inside a card/section."""
    parts: list[str] = []
    for attr in ("title", "aria-label"):
        val = str(node.get(attr) or "").strip()
        if val:
            parts.append(val)
    for child in node.find_all(["span", "div", "a", "i", "small"]):
        for attr in ("title", "aria-label"):
            val = str(child.get(attr) or "").strip()
            if val:
                parts.append(val)
    return " ".join(parts)


def parse_zarinfilm_search_html(page_html: str, base_url: str = "https://www.zarinfilm.com") -> list[dict]:
    """Pure offline-testable parser for ZarinFilm (`zarinfilm.com` / `zarinfilm.ir`) search & homepage cards."""
    if not page_html or _is_blocked_html(page_html):
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    host = (urlparse(base_url).hostname or "www.zarinfilm.com").lower()
    seen_urls: set[str] = set()
    hits: list[dict] = []

    cards = soup.select("a.imdb-card[href], a[data-imdb][href]")
    if not cards:
        cards = [
            a
            for a in soup.select("a[href]")
            if re.search(r"/(?:film|series|serial|anime)/tt\d{6,10}", str(a.get("href") or ""), re.I)
        ]

    for card in cards:
        raw_href = (card.get("href") or "").strip()
        if not raw_href:
            continue
        href = urljoin(base_url, raw_href)
        if not is_public_http_url(href, require_tld=True) or href in seen_urls:
            continue

        imdb_id = str(card.get("data-imdb") or "").strip().lower()
        if not imdb_id:
            im = _IMDB_ID_RE.search(href)
            imdb_id = im.group(1).lower() if im else ""

        en_el = card.select_one(".imdb-card-en")
        fa_el = card.select_one(".imdb-card-fa, .imdb-card-title")
        title_en = strip_html(en_el.get_text(" ", strip=True)) if en_el else ""
        title_fa = strip_html(fa_el.get_text(" ", strip=True)) if fa_el else ""
        if not title_fa:
            aria = str(card.get("aria-label") or "").strip()
            aria = re.sub(r"^نمایش\s+جزئیات\s+", "", aria).strip()
            if aria and has_persian(aria):
                title_fa = aria
        if not title_fa and not title_en:
            raw_t = strip_html(card.get_text(" ", strip=True))
            if has_persian(raw_t):
                title_fa = raw_t[:120]
            else:
                title_en = raw_t[:120]
        if not title_fa and not title_en:
            continue

        year_el = card.select_one(".imdb-card-year-top, .imdb-card-year")
        year_txt = to_ascii_digits(strip_html(year_el.get_text(" ", strip=True)) if year_el else "")
        ym = _YEAR_RE.search(year_txt or to_ascii_digits(card.get_text(" ", strip=True)))
        year = ym.group(1) if ym else ""

        rat_el = card.select_one(".rating-text, .imdb-rating")
        rat_raw = to_ascii_digits(strip_html(rat_el.get_text(" ", strip=True)) if rat_el else "")
        rm = re.search(r"(\d(?:\.\d)?)", rat_raw)
        imdb_rating = f"{rm.group(1)}/10" if rm else ""

        poster = ""
        img = card.find("img")
        if img:
            raw_src = str(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "").strip()
            if raw_src and not raw_src.startswith("data:"):
                poster = urljoin(base_url, raw_src)

        raw_kind = str(card.get("data-kind") or card.get("data-type") or "").strip().lower()
        path_low = urlparse(href).path.lower()
        genre_els = card.select(".imdb-card-genres span, .genre-chip")
        genres_list = [strip_html(g.get_text(" ", strip=True)) for g in genre_els if strip_html(g.get_text(" ", strip=True))]
        badge_ctx = f"{card.get_text(' ', strip=True)} {_collect_badge_text(card)}"

        if "anime" in raw_kind or "/anime/" in path_low or "انیمه" in badge_ctx:
            kind = "انیمه"
        elif raw_kind in ("series", "serial", "tv") or "/series/" in path_low or "/serial/" in path_low:
            kind = "سریال"
        else:
            kind = "فیلم"

        seen_urls.add(href)
        display_title = f"{title_fa} ({title_en})" if (title_fa and title_en and title_fa.lower() != title_en.lower()) else (title_fa or title_en)
        hits.append(
            {
                "url": href,
                "title": display_title[:160],
                "title_fa": title_fa[:120],
                "title_en": title_en[:120],
                "imdb_id": imdb_id,
                "kind": kind,
                "genres": " · ".join(genres_list[:4]),
                "poster_url": poster if is_public_http_url(poster, require_tld=True) else "",
                "audio_tag": detect_audio_tag(badge_ctx),
                "year": year,
                "imdb_rating": imdb_rating,
                "mirror": host,
                "portal_name": portal_display_name(host),
                "censorship": portal_censorship(host) or CENSORSHIP_UNCENSORED,
                "plot_fa": "",
                "snippet": strip_html(card.get_text(" ", strip=True))[:280],
            }
        )
        if len(hits) >= 12:
            break
    return hits


def parse_zarinfilm_detail_html(page_html: str, page_url: str = "https://www.zarinfilm.com/") -> dict:
    """Pure offline-testable detail-page parser for ZarinFilm (`zarinfilm.com` / `zarinfilm.ir`)."""
    base = _parse_generic_persian_movie_page_html(page_html, page_url)
    if not page_html or _is_blocked_html(page_html):
        return base

    soup = _detail_soup(page_html)
    host = (urlparse(page_url).hostname or "www.zarinfilm.com").lower() if page_url else "www.zarinfilm.com"

    # Extract rich ZarinFilm hero section metadata (genres, plot, IMDb rating, dub/sub badges)
    hero = soup.select_one(".film-hero-section, .series-hero-section, .media-hero")
    genres_list: list[str] = []
    for a in (hero or soup).select("a[href*='/genre/']"):
        gt = strip_html(a.get_text(" ", strip=True))
        if gt and len(gt) <= 30 and gt not in genres_list:
            genres_list.append(gt)
        if len(genres_list) >= 4:
            break
    if genres_list:
        base["genres"] = " · ".join(genres_list)

    if not base.get("plot_fa") and hero is not None:
        hero_txt = strip_html(hero.get_text(" ", strip=True))
        m_plot = re.search(r"خلاصه[‌\u200c\s]*داستان\s*[:：\-]?\s*(.+)", hero_txt)
        if m_plot and len(m_plot.group(1).strip()) >= 25:
            base["plot_fa"] = m_plot.group(1).strip()[:550]

    if hero is not None:
        english = hero.select_one(".hero-title-en")
        if english:
            base["title_en"] = english.get_text(" ", strip=True)
    if hero is not None or not base.get("imdb_rating"):
        rat_el = (hero or soup).select_one("#heroRatingText, .rating-text, .imdb-score, .film-rating")
        if rat_el:
            rm = re.search(r"(\d(?:\.\d)?)", to_ascii_digits(rat_el.get_text(" ", strip=True)))
            if rm:
                base["imdb_rating"] = f"{rm.group(1)}/10"

    if not base.get("imdb_id"):
        im = _IMDB_ID_RE.search(page_url or "")
        if im:
            base["imdb_id"] = im.group(1).lower()

    # Check dub/sub badges on the page even when download links are membership-gated
    badge_txt = _collect_badge_text(hero or soup)
    full_head = strip_html((hero or soup).get_text(" ", strip=True))[:1800]
    detected_audio = detect_audio_tag(f"{badge_txt} {full_head}")
    if detected_audio != AUDIO_ORIG and base.get("audio_tag") == AUDIO_ORIG:
        base["audio_tag"] = detected_audio
        if base["sources"] and not base["sources"][0].is_direct_media:
            src0 = base["sources"][0]
            base["sources"][0] = MediaSource(
                url=src0.url,
                quality=src0.quality,
                audio_tag=detected_audio,
                season=src0.season,
                episode=src0.episode,
                size_label=src0.size_label,
                size_bytes=src0.size_bytes,
                mirror=src0.mirror or host,
                page_url=src0.page_url or page_url,
                label=f"{portal_display_name(host)} · {detected_audio}",
                censorship=portal_censorship(host) or CENSORSHIP_UNCENSORED,
            )
    base["portal_name"] = portal_display_name(host)
    base["censorship"] = portal_censorship(host) or CENSORSHIP_UNCENSORED
    return base


def parse_zarfilm_search_html(page_html: str, base_url: str = "https://zarfilm.com") -> list[dict]:
    """Pure offline-testable parser for ZarFilm (`zarfilm.com`) `article.zf-media-card` search & homepage grids."""
    if not page_html or _is_blocked_html(page_html):
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    host = (urlparse(base_url).hostname or "zarfilm.com").lower()
    seen_urls: set[str] = set()
    hits: list[dict] = []

    cards = soup.select("article.zf-media-card, .zf-media-card")
    for card in cards:
        anchor = card.select_one("a.zf-card-link[href], .zf-card-title a[href], a[href]")
        if not anchor:
            continue
        href = urljoin(base_url, (anchor.get("href") or "").strip())
        if not is_public_http_url(href, require_tld=True) or href in seen_urls:
            continue
        path_low = urlparse(href).path.lower()
        if any(seg in path_low for seg in ("/tag/", "/category/", "/pricing", "/app/", "/wp-login")):
            continue

        title_el = card.select_one(".zf-card-title, h3, h2")
        title_raw = strip_html(title_el.get_text(" ", strip=True)) if title_el else ""
        if not title_raw:
            aria = str(anchor.get("aria-label") or "").strip()
            title_raw = re.sub(r"^جزئیات\s+و\s+تماشای\s+", "", aria).strip()
        if len(title_raw) < 2:
            continue

        title_fa = title_raw if has_persian(title_raw) else ""
        title_en = "" if has_persian(title_raw) else title_raw
        if not title_en:
            en_el = card.select_one(".zf-story-title, .zf-card-en")
            if en_el:
                cand_en = strip_html(en_el.get_text(" ", strip=True))
                if cand_en and not has_persian(cand_en):
                    title_en = cand_en

        img = card.select_one("img.zf-card-image, img")
        poster = ""
        if img:
            raw_src = str(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "").strip()
            if raw_src and not raw_src.startswith("data:"):
                poster = urljoin(base_url, raw_src)

        badges_box = card.select_one(".zf-card-badges")
        badge_txt = _collect_badge_text(badges_box) if badges_box else _collect_badge_text(card)
        audio_tag = detect_audio_tag(f"{badge_txt} {card.get_text(' ', strip=True)}")

        story_p = card.select_one(".zf-card-story-panel p, .zf-card-story p")
        plot_fa = strip_html(story_p.get_text(" ", strip=True))[:500] if story_p else ""

        genre_spans = [strip_html(sp.get_text(" ", strip=True)) for sp in card.select(".zf-card-genre-chips span")]
        genres = " · ".join(g for g in genre_spans if g)[:120]

        card_classes = " ".join(card.get("class") or []).lower()
        if "انیمه" in genres or "/anime/" in path_low:
            kind = "انیمه"
        elif "zf-card-series" in card_classes or "/series/" in path_low or "/serial/" in path_low:
            kind = "سریال"
        else:
            kind = "فیلم"

        block_txt = strip_html(card.get_text(" ", strip=True))
        ym = _YEAR_RE.search(to_ascii_digits(f"{href} {block_txt}"))
        rm = _IMDB_RATING_RE.search(to_ascii_digits(block_txt))
        if not rm:
            rat_el = card.select_one(".zf-card-imdb, .zf-card-rating, .imdb-rate")
            if rat_el:
                m_r = re.search(r"(\d(?:\.\d)?)", to_ascii_digits(rat_el.get_text(" ", strip=True)))
                imdb_rating = f"{m_r.group(1)}/10" if m_r else ""
            else:
                imdb_rating = ""
        else:
            imdb_rating = f"{rm.group(1)}/10"

        seen_urls.add(href)
        hits.append(
            {
                "url": href,
                "title": title_raw[:160],
                "title_fa": title_fa[:120],
                "title_en": title_en[:120],
                "imdb_id": "",
                "kind": kind,
                "genres": genres,
                "poster_url": poster if is_public_http_url(poster, require_tld=True) else "",
                "audio_tag": audio_tag,
                "year": ym.group(1) if ym else "",
                "imdb_rating": imdb_rating,
                "mirror": host,
                "portal_name": portal_display_name(host),
                "censorship": portal_censorship(host) or CENSORSHIP_UNCENSORED,
                "plot_fa": plot_fa,
                "snippet": (plot_fa or block_txt)[:280],
            }
        )
        if len(hits) >= 12:
            break
    return hits


def parse_zarfilm_detail_html(page_html: str, page_url: str = "https://zarfilm.com/") -> dict:
    """Pure offline-testable detail-page parser for ZarFilm (`zarfilm.com`) `.single_dlbox` & `.plot`."""
    base = _parse_generic_persian_movie_page_html(page_html, page_url)
    if not page_html or _is_blocked_html(page_html):
        return base

    soup = _detail_soup(page_html)
    host = (urlparse(page_url).hostname or "zarfilm.com").lower() if page_url else "zarfilm.com"

    rating = soup.select_one(".zf-imdb-score .zf-score-number strong")
    if rating and re.fullmatch(r"\d(?:\.\d)?", rating.get_text(strip=True)):
        base["imdb_rating"] = rating.get_text(strip=True) + "/10"

    # Extract authentic Persian plot from ZarFilm's `.plot` container
    plot_el = soup.select_one(".plot, .single-plot, .zf-card-story-panel p")
    if plot_el:
        ptxt = strip_html(plot_el.get_text(" ", strip=True))
        if has_persian(ptxt) and len(ptxt) >= 20:
            base["plot_fa"] = ptxt[:550]

    # Walk ZarFilm `.inner_dl_box_n_single` sections FIRST so exact section audio/size context wins over generic walk
    extracted: list[MediaSource] = []
    seen_structured_urls: set[str] = set()
    season_eps_map: dict[int, set[int]] = {}
    best_meta_audio = base.get("audio_tag") or AUDIO_ORIG
    best_meta_size = ""
    best_meta_size_bytes = 0
    best_meta_quality = ""

    for sec in soup.select(".inner_dl_box_n_single, .dl_box_item"):
        h3 = sec.select_one(".title_rows_dls h3, h3, .title_dl")
        lbl_badge = sec.select_one(".label_dl_row")
        sec_head = strip_html(
            " ".join(
                t
                for t in (
                    h3.get_text(" ", strip=True) if h3 else "",
                    lbl_badge.get_text(" ", strip=True) if lbl_badge else "",
                )
                if t
            )
        )
        sec_audio = detect_audio_tag(sec_head)
        sec_season, _ = extract_season_episode(sec_head)
        if _AUDIO_PRIORITY.get(sec_audio, 9) < _AUDIO_PRIORITY.get(best_meta_audio, 9):
            best_meta_audio = sec_audio

        for row in sec.select(".item_row_dl, .dl_row"):
            row_txt = strip_html(row.get_text(" ", strip=True))
            row_audio = detect_audio_tag(row_txt)
            if row_audio == AUDIO_ORIG and sec_audio != AUDIO_ORIG:
                row_audio = sec_audio
            if _AUDIO_PRIORITY.get(row_audio, 9) < _AUDIO_PRIORITY.get(best_meta_audio, 9):
                best_meta_audio = row_audio

            quality = normalize_quality(row_txt) or "720p"
            size_label, size_bytes = _parse_size_label(row_txt)
            if size_label and not best_meta_size:
                best_meta_size = size_label
                best_meta_size_bytes = size_bytes
                best_meta_quality = quality

            a = row.select_one("a.dllink[href], a[href]")
            if not a:
                continue
            raw_href = _public_media_href(a, page_url)
            a_classes = " ".join(a.get("class") or []).lower()
            row_classes = " ".join(row.get("class") or []).lower()
            if _is_gated_link(a) or "vip_link" in a_classes or "vip_row" in row_classes or "/pricing" in raw_href.lower():
                continue

            href = urljoin(page_url, raw_href) if page_url else raw_href
            if not is_public_http_url(href, require_tld=True) or _SKIP_EXT_RE.search(href):
                continue
            decoded_href = unquote(href)
            if not _MEDIA_EXT_RE.search(decoded_href):
                continue
            if _TRAILER_WORD_RE.search(f"{row_txt} {decoded_href}"):
                continue

            season, ep = _media_episode(a, href, sec_season)
            if season < 0:
                continue
            if season > 0 and ep > 0:
                season_eps_map.setdefault(season, set()).add(ep)
            lbl_parts = [p for p in (quality, row_audio, size_label) if p]
            seen_structured_urls.add(href)
            extracted.append(
                MediaSource(
                    url=href,
                    quality=quality,
                    audio_tag=row_audio,
                    season=season,
                    episode=ep,
                    size_label=size_label,
                    size_bytes=size_bytes,
                    mirror=host,
                    page_url=page_url,
                    label=" · ".join(lbl_parts),
                    censorship=portal_censorship(host) or CENSORSHIP_UNCENSORED,
                )
            )

    for s in base.get("sources", []):
        if s.is_direct_media and s.url not in seen_structured_urls:
            extracted.append(s)

    sorted_sources = sort_sources(extracted)
    if not sorted_sources and page_url and is_public_http_url(page_url, require_tld=True):
        lbl_parts = [p for p in (portal_display_name(host), best_meta_audio, best_meta_size) if p]
        sorted_sources = [
            MediaSource(
                url="",
                quality=best_meta_quality,
                audio_tag=best_meta_audio,
                size_label=best_meta_size,
                size_bytes=best_meta_size_bytes,
                mirror=host,
                page_url=page_url,
                label=" · ".join(lbl_parts),
                censorship=portal_censorship(host) or CENSORSHIP_UNCENSORED,
            )
        ]

    base["sources"] = sorted_sources
    base["audio_tag"] = sorted_sources[0].audio_tag if sorted_sources else best_meta_audio
    if season_eps_map and not base.get("seasons"):
        max_s = max(season_eps_map)
        base["seasons"] = tuple(max(season_eps_map.get(s, {0})) for s in range(1, max_s + 1))
    base["portal_name"] = portal_display_name(host)
    base["censorship"] = portal_censorship(host) or CENSORSHIP_UNCENSORED
    return base


# ---------- Dedicated Parsers for DigiMoviez, AniPlus, Film2Serial, Doostihaa, HexDownload ----------


def _clean_fa_movie_title(raw: str) -> tuple[str, str]:
    """Split a Persian portal heading like `دانلود فیلم میان ستاره ای Interstellar 2014` into `(title_fa, title_en)`."""
    cleaned = to_ascii_digits(raw or "").strip()
    ordinal = r"(?:\d+|اول|یکم|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم)"
    # Episode posts put the episode before the series name; it is not part of the title.
    cleaned = re.sub(rf"^(?:دانلود\s+(?:رایگان\s+)?)?قسمت\s*{ordinal}\s+(?=سریال\s)", "", cleaned)
    cleaned = re.sub(rf"^(?:دانلود\s+(?:رایگان\s+)?)?(?:فصل\s*{ordinal}\s*)?(?:فیلم|سریال|انیمه|انیمیشن)\s+", "", cleaned).strip()
    cleaned = re.sub(rf"\s*(?:قسمت\s*{ordinal}.*|فصل\s*{ordinal}.*|با\s+(?:دوبله|زیرنویس|کیفیت).*|لینک\s+مستقیم.*|بدون\s+سانسور.*)$", "", cleaned).strip()
    cleaned = re.sub(r"\b(?:2160|1080|720|480|360)p\b.*$|\b(?:bluray|web[ .-]?dl|webrip|hdrip)\b.*$", "", cleaned, flags=re.I).strip()
    cleaned = _YEAR_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\b1[34]\d{2}\b", " ", cleaned)
    en_tokens = re.findall(r"[A-Za-z][A-Za-z0-9:&.'\- ]{1,100}", cleaned)
    title_en = ""
    for tok in en_tokens:
        cand = tok.strip(" -:|()")
        if cand and cand.lower() not in ("download", "imdb", "hd", "farsi", "dubbed", "subbed", "uptvs", "film2movie", "digimoviez", "aniplus", "film2serial", "doostihaa", "hexdownload"):
            title_en = re.sub(r"\s+(?:19|20)\d{2}$", "", cand).strip()
            break
    fa_part = re.sub(r"[A-Za-z][A-Za-z0-9:&.'\- ]*|[:.'\-()]", " ", cleaned)
    fa_part = re.sub(r"\s+", " ", fa_part).strip(" -:|،")
    title_fa = fa_part if (fa_part and has_persian(fa_part) and len(fa_part) >= 2) else ""
    return title_fa, title_en


def parse_digimoviez_search_html(page_html: str, base_url: str = "https://digimoviez.com") -> list[dict]:
    """Pure offline-testable parser for DigiMoviez (`digimoviez.com`) `item_def_loop` search & listing cards."""
    if not page_html or _is_blocked_html(page_html):
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    host = (urlparse(base_url).hostname or "digimoviez.com").lower()
    seen_urls: set[str] = set()
    hits: list[dict] = []

    cards = soup.select("article.item_def_loop, div.item_def_loop, .item_def_loop")
    if not cards:
        cards = soup.select("article.post, .main_site article")

    for card in cards:
        anchor = card.select_one(
            "h2 a[href], .title_h a[href], .lato_font a[href], .read_more a[href], .inner_cover a[href], a[href]"
        )
        if not anchor:
            continue
        href = urljoin(base_url, (anchor.get("href") or "").strip())
        if not is_public_http_url(href, require_tld=True) or href in seen_urls:
            continue
        path_low = urlparse(href).path.lower()
        if any(seg in path_low for seg in ("/tag/", "/category/", "/genre/", "/actors/", "/directors/", "/wp-login")):
            continue

        title_el = card.select_one("h2 a, .title_h a, .lato_font a, h2, h3")
        title_raw = strip_html(title_el.get_text(" ", strip=True)) if title_el else strip_html(anchor.get_text(" ", strip=True) or str(anchor.get("title") or ""))
        if len(title_raw) < 2:
            continue
        title_fa, title_en = _clean_fa_movie_title(title_raw)

        img = card.select_one(".inner_cover img, img")
        poster = ""
        if img:
            raw_src = str(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "").strip()
            if raw_src and not raw_src.startswith("data:"):
                poster = urljoin(base_url, raw_src)

        plot_el = card.select_one(".plot_text, .lab_plot, .desc_item")
        plot_fa = strip_html(plot_el.get_text(" ", strip=True))[:500] if plot_el else ""
        if plot_fa and not has_persian(plot_fa):
            plot_fa = ""

        rat_el = card.select_one(".rate_num, .imdb_rate, .imdb_rating")
        imdb_rating = ""
        if rat_el:
            rm = re.search(r"(\d(?:\.\d)?)", to_ascii_digits(rat_el.get_text(" ", strip=True)))
            if rm:
                imdb_rating = f"{rm.group(1)}/10"

        block_txt = strip_html(card.get_text(" ", strip=True))
        if not imdb_rating:
            rm2 = _IMDB_RATING_RE.search(to_ascii_digits(block_txt))
            if rm2:
                imdb_rating = f"{rm2.group(1)}/10"

        ym = _YEAR_RE.search(to_ascii_digits(f"{title_raw} {href} {block_txt[:220]}"))
        year = ym.group(1) if ym else ""

        genres_els = card.select(".genre_list a, .meta_genre a, a[href*='/genre/']")
        genres = " · ".join(
            dict.fromkeys(strip_html(g.get_text(" ", strip=True)) for g in genres_els if strip_html(g.get_text(" ", strip=True)))
        )[:120]

        badge_ctx = f"{title_raw} {block_txt} {_collect_badge_text(card)}"
        if "انیمه" in badge_ctx or "/anime/" in path_low:
            kind = "انیمه"
        elif "سریال" in title_raw or "/serie/" in path_low or "/series/" in path_low:
            kind = "سریال"
        else:
            kind = "فیلم"

        seen_urls.add(href)
        hits.append(
            {
                "url": href,
                "title": title_raw[:160],
                "title_fa": title_fa[:120],
                "title_en": title_en[:120],
                "imdb_id": "",
                "kind": kind,
                "genres": genres,
                "poster_url": poster if is_public_http_url(poster, require_tld=True) else "",
                "audio_tag": detect_audio_tag(badge_ctx),
                "year": year,
                "imdb_rating": imdb_rating,
                "mirror": host,
                "portal_name": portal_display_name(host),
                "censorship": CENSORSHIP_UNCENSORED,
                "plot_fa": plot_fa,
                "snippet": (plot_fa or block_txt)[:280],
            }
        )
        if len(hits) >= 12:
            break
    return hits


def parse_digimoviez_detail_html(page_html: str, page_url: str = "https://digimoviez.com/") -> dict:
    """Pure offline-testable detail-page parser for DigiMoviez (`digimoviez.com`) `.plot_text` & `.dllink_holder_ham`."""
    base = _parse_generic_persian_movie_page_html(page_html, page_url)
    if not page_html or _is_blocked_html(page_html):
        return base

    soup = _detail_soup(page_html)
    host = (urlparse(page_url).hostname or "digimoviez.com").lower() if page_url else "digimoviez.com"

    plot_el = soup.select_one(".plot_text, .content_plot")
    if plot_el:
        ptxt = strip_html(plot_el.get_text(" ", strip=True))
        if has_persian(ptxt) and len(ptxt) >= 20:
            base["plot_fa"] = ptxt[:550]

    if not base.get("imdb_rating"):
        rat_el = soup.select_one(".rate_num, .imdb_rate")
        if rat_el:
            rm = re.search(r"(\d(?:\.\d)?)", to_ascii_digits(rat_el.get_text(" ", strip=True)))
            if rm:
                base["imdb_rating"] = f"{rm.group(1)}/10"

    genres_list: list[str] = []
    for a in soup.select(".meta_genre a, a[href*='/genre/']"):
        gt = strip_html(a.get_text(" ", strip=True))
        if gt and len(gt) <= 30 and gt not in genres_list:
            genres_list.append(gt)
        if len(genres_list) >= 4:
            break
    if genres_list:
        base["genres"] = " · ".join(genres_list)

    extracted: list[MediaSource] = []
    seen_urls: set[str] = set()
    season_eps_map: dict[int, set[int]] = {}
    best_meta_audio = base.get("audio_tag") or AUDIO_ORIG

    for holder in soup.select(".dllink_holder_ham, .boxdl_body .box_dl, .dllinks .item_box"):
        head_el = holder.select_one(".title_dllink .right_title, .title_dllink, h3, h4")
        sec_head = strip_html(head_el.get_text(" ", strip=True)) if head_el else ""
        sec_audio = detect_audio_tag(sec_head)
        sec_season, _ = extract_season_episode(sec_head)
        if _AUDIO_PRIORITY.get(sec_audio, 9) < _AUDIO_PRIORITY.get(best_meta_audio, 9):
            best_meta_audio = sec_audio

        for row in holder.select(".itemdl, .part_item, .row_data, li"):
            row_txt = strip_html(row.get_text(" ", strip=True))
            row_audio = detect_audio_tag(row_txt)
            if row_audio == AUDIO_ORIG and sec_audio != AUDIO_ORIG:
                row_audio = sec_audio
            quality = normalize_quality(row_txt) or "720p"
            size_label, size_bytes = _parse_size_label(row_txt)

            for a in row.select("a[href]"):
                raw_href = _public_media_href(a, page_url)
                if _is_gated_link(a):
                    continue
                if not raw_href or any(k in raw_href.lower() for k in ("/pricing", "/vip", "/login", "/register", "javascript:")):
                    continue
                href = urljoin(page_url, raw_href) if page_url else raw_href
                if not is_public_http_url(href, require_tld=True) or href in seen_urls or _SKIP_EXT_RE.search(href):
                    continue
                decoded_href = unquote(href)
                if not _MEDIA_EXT_RE.search(decoded_href):
                    continue
                if _TRAILER_WORD_RE.search(f"{row_txt} {decoded_href}"):
                    continue
                season, ep = _media_episode(a, href, sec_season)
                if season < 0:
                    continue
                if season > 0 and ep > 0:
                    season_eps_map.setdefault(season, set()).add(ep)
                q_eff = normalize_quality(decoded_href) or quality
                lbl_parts = [p for p in (q_eff, row_audio, size_label) if p]
                seen_urls.add(href)
                extracted.append(
                    MediaSource(
                        url=href,
                        quality=q_eff,
                        audio_tag=row_audio,
                        season=season,
                        episode=ep,
                        size_label=size_label,
                        size_bytes=size_bytes,
                        mirror=host,
                        page_url=page_url,
                        label=" · ".join(lbl_parts),
                        censorship=CENSORSHIP_UNCENSORED,
                    )
                )

    for s in base.get("sources", []):
        if s.is_direct_media and s.url not in seen_urls:
            extracted.append(s)

    sorted_sources = sort_sources(extracted)
    if not sorted_sources and page_url and is_public_http_url(page_url, require_tld=True):
        sorted_sources = [
            MediaSource(
                url="",
                quality="",
                audio_tag=best_meta_audio,
                mirror=host,
                page_url=page_url,
                label=f"{portal_display_name(host)} · {best_meta_audio}",
                censorship=CENSORSHIP_UNCENSORED,
            )
        ]

    base["sources"] = sorted_sources
    base["audio_tag"] = sorted_sources[0].audio_tag if sorted_sources else best_meta_audio
    if season_eps_map and not base.get("seasons"):
        max_s = max(season_eps_map)
        base["seasons"] = tuple(max(season_eps_map.get(s, {0})) for s in range(1, max_s + 1))
    base["portal_name"] = portal_display_name(host)
    base["censorship"] = CENSORSHIP_UNCENSORED
    return base


_ANIPLUS_ANIME_URL_RE = re.compile(r"/anime/\d+/[A-Za-z0-9\-_]+", re.I)
_ANIPLUS_SKIP_SEGS = ("/anime/schedule", "/anime/type", "/anime/status", "/anime/genre", "/anime/studio", "/anime/source", "/anime/theme", "/login", "/register")


def parse_aniplus_search_html(page_html: str, base_url: str = "https://aniplus.my") -> list[dict]:
    """Pure offline-testable parser for AniPlus (`aniplus.my`) anime/animation cards & search results."""
    if not page_html or _is_blocked_html(page_html):
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    host = (urlparse(base_url).hostname or "aniplus.my").lower()
    seen_urls: set[str] = set()
    hits: list[dict] = []

    cards = soup.select("article.anime-card, .anime-card, .animo-card, .search-card, a.trending-item[href]")
    if not cards:
        cards = [a for a in soup.select("a[href]") if _ANIPLUS_ANIME_URL_RE.search(str(a.get("href") or ""))]

    for card in cards:
        anchor = card if card.name == "a" else card.select_one("a[href]")
        if not anchor:
            continue
        raw_href = (anchor.get("href") or "").strip()
        if not raw_href:
            continue
        href = urljoin(base_url, raw_href)
        if not is_public_http_url(href, require_tld=True) or href in seen_urls:
            continue
        path_low = urlparse(href).path.lower()
        if any(seg in path_low for seg in _ANIPLUS_SKIP_SEGS):
            continue
        if not (_ANIPLUS_ANIME_URL_RE.search(path_low) or "/movie/" in path_low or "/series/" in path_low):
            continue

        title_el = card.select_one(".trending-title, .anime-title, .card-title, h3, h2")
        title_raw = strip_html(title_el.get_text(" ", strip=True)) if title_el else ""
        if not title_raw:
            title_raw = str(anchor.get("title") or "").strip()
        if not title_raw:
            img_t = card.find("img")
            if img_t:
                title_raw = str(img_t.get("alt") or "").strip()
        if len(title_raw) < 2:
            continue

        title_fa = title_raw if has_persian(title_raw) else ""
        title_en = "" if has_persian(title_raw) else title_raw

        score_el = card.select_one(".trending-score, .anime-score, .score")
        imdb_rating = ""
        if score_el:
            rm = re.search(r"(\d(?:\.\d{1,2})?)", to_ascii_digits(score_el.get_text(" ", strip=True)))
            if rm:
                imdb_rating = f"{float(rm.group(1)):.1f}/10"

        type_el = card.select_one(".trending-type, .anime-type")
        type_txt = strip_html(type_el.get_text(" ", strip=True)) if type_el else ""
        kind = "انیمه"

        img = card.find("img")
        poster = ""
        if img:
            raw_src = str(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "").strip()
            if raw_src and not raw_src.startswith("data:"):
                poster = urljoin(base_url, raw_src)

        block_txt = strip_html(card.get_text(" ", strip=True))
        ym = _YEAR_RE.search(to_ascii_digits(block_txt))
        audio_tag = detect_audio_tag(f"{block_txt} {_collect_badge_text(card)}")
        if audio_tag == AUDIO_ORIG:
            audio_tag = AUDIO_SUB  # AniPlus specializes in Persian-subbed anime

        seen_urls.add(href)
        hits.append(
            {
                "url": href,
                "title": title_raw[:160],
                "title_fa": title_fa[:120],
                "title_en": title_en[:120],
                "imdb_id": "",
                "kind": kind,
                "genres": "انیمه" if not type_txt else f"انیمه · {type_txt[:30]}",
                "poster_url": poster if is_public_http_url(poster, require_tld=True) else "",
                "audio_tag": audio_tag,
                "year": ym.group(1) if ym else "",
                "imdb_rating": imdb_rating,
                "mirror": host,
                "portal_name": portal_display_name(host),
                "censorship": CENSORSHIP_UNCENSORED,
                "plot_fa": "",
                "snippet": block_txt[:280],
            }
        )
        if len(hits) >= 12:
            break
    return hits


def parse_aniplus_detail_html(page_html: str, page_url: str = "https://aniplus.my/") -> dict:
    """Pure offline-testable detail-page parser for AniPlus (`aniplus.my`) anime/episode pages."""
    base = _parse_generic_persian_movie_page_html(page_html, page_url)
    if not page_html or _is_blocked_html(page_html):
        return base

    soup = BeautifulSoup(page_html, "html.parser")
    host = (urlparse(page_url).hostname or "aniplus.my").lower() if page_url else "aniplus.my"

    if not base.get("plot_fa"):
        for sel in (".anime-synopsis", ".anime-story", ".story-text", ".synopsis", ".anime-description"):
            el = soup.select_one(sel)
            if el:
                ptxt = strip_html(el.get_text(" ", strip=True))
                if has_persian(ptxt) and len(ptxt) >= 20:
                    base["plot_fa"] = ptxt[:550]
                    break

    if not base.get("imdb_rating"):
        sc_el = soup.select_one(".anime-score, .trending-score, .mal-score, .rating-value")
        if sc_el:
            rm = re.search(r"(\d(?:\.\d{1,2})?)", to_ascii_digits(sc_el.get_text(" ", strip=True)))
            if rm:
                base["imdb_rating"] = f"{float(rm.group(1)):.1f}/10"

    genres_list: list[str] = []
    for a in soup.select("a[href*='/anime/genre/'], .anime-genres a, .genre-tag"):
        gt = strip_html(a.get_text(" ", strip=True))
        if gt and len(gt) <= 30 and gt not in genres_list:
            genres_list.append(gt)
        if len(genres_list) >= 4:
            break
    if genres_list:
        base["genres"] = " · ".join(genres_list)

    tagged_sources = [
        MediaSource(
            url=s.url,
            quality=s.quality,
            audio_tag=s.audio_tag if s.audio_tag != AUDIO_ORIG else AUDIO_SUB,
            season=s.season,
            episode=s.episode,
            size_label=s.size_label,
            size_bytes=s.size_bytes,
            mirror=s.mirror or host,
            page_url=s.page_url or page_url,
            label=s.label,
            censorship=CENSORSHIP_UNCENSORED,
        )
        for s in base.get("sources", [])
    ]
    base["sources"] = sort_sources(tagged_sources)
    base["audio_tag"] = base["sources"][0].audio_tag if base["sources"] else AUDIO_SUB
    base["kind"] = "انیمه"
    base["portal_name"] = portal_display_name(host)
    base["censorship"] = CENSORSHIP_UNCENSORED
    return base


def _parse_wp_censored_search_html(page_html: str, base_url: str, *, selectors: str) -> list[dict]:
    """Shared offline-testable WordPress search parser for Film2Serial, Doostihaa, and HexDownload (🛡️ با سانسور)."""
    if not page_html or _is_blocked_html(page_html):
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    host = (urlparse(base_url).hostname or "").lower()
    cens = portal_censorship(host) or CENSORSHIP_CENSORED
    seen_urls: set[str] = set()
    hits: list[dict] = []

    blocks = soup.select(selectors)
    if "doostihaa" in host:
        blocks = soup.select("article.dst-post-card") or blocks
    if not blocks:
        blocks = soup.select("article, .post")

    for block in blocks:
        anchor = block.select_one("h2 a[href], h3 a[href], .post-title a[href], .title a[href], a[rel='bookmark'][href], a[href]")
        if not anchor:
            continue
        href = urljoin(base_url, (anchor.get("href") or "").strip())
        if not is_public_http_url(href, require_tld=True) or href in seen_urls:
            continue
        p = urlparse(href)
        path_low = p.path.lower()
        if p.path.strip("/") == "" or any(seg in path_low for seg in ("/tag/", "/category/", "/author/", "/page/", "/wp-login", "/contact", "/about")):
            continue

        title_raw = strip_html(anchor.get_text(" ", strip=True) or str(anchor.get("title") or ""))
        compact = block.select_one(".dst-mapt-link[data-full-title], .dst-grid-showcase-title-link")
        if compact is not None:
            title_raw = str(compact.get("data-full-title") or compact.get_text(" ", strip=True)).strip(" .")
        if len(title_raw) < 2:
            continue
        block_text = strip_html(block.get_text(" ", strip=True))[:450]
        if not _has_movie_post_signal(title_raw, block_text, path_low):
            continue

        title_fa, title_en = _clean_fa_movie_title(title_raw)
        img = block.find("img")
        poster = ""
        if img:
            raw_src = str(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "").strip()
            if raw_src and not raw_src.startswith("data:"):
                poster = urljoin(base_url, raw_src)
        ym = _YEAR_RE.search(to_ascii_digits(f"{title_raw} {block_text}"))
        rm = _IMDB_RATING_RE.search(to_ascii_digits(block_text))
        classes = " ".join(block.get("class") or [])
        kind_probe = f"{title_raw} {classes} {block_text}"
        kind = "انیمه" if "انیمه" in kind_probe or "type-anime" in classes else ("سریال" if "سریال" in kind_probe or "type-series" in classes or "/series/" in path_low else "فیلم")
        iranian = "iranian" in classes or "ایرانی" in block_text or "🇮🇷" in block_text or any(
            path in urlparse(base_url).path for path in ("/topics/iranian-movies", "/topics/multimedia/iranian-series"))

        seen_urls.add(href)
        hits.append(
            {
                "url": href,
                "title": title_raw[:160],
                "title_fa": title_fa[:120],
                "title_en": title_en[:120],
                "imdb_id": "",
                "kind": kind,
                "genres": "ایرانی" if iranian else "",
                "poster_url": poster if is_public_http_url(poster, require_tld=True) else "",
                "audio_tag": detect_audio_tag(f"{title_raw} {block_text}"),
                "year": ym.group(1) if ym else "",
                "imdb_rating": f"{rm.group(1)}/10" if rm else "",
                "mirror": host,
                "portal_name": portal_display_name(host),
                "censorship": cens,
                "plot_fa": "",
                "snippet": block_text[:280],
            }
        )
        if len(hits) >= 10:
            break
    return hits


def parse_film2serial_search_html(page_html: str, base_url: str = "https://film2serial.ir") -> list[dict]:
    """Pure offline-testable parser for Film2Serial (`film2serial.ir`, 🛡️ با سانسور)."""
    return _parse_wp_censored_search_html(page_html, base_url, selectors="article, .post, .film, .box")


def parse_film2serial_detail_html(page_html: str, page_url: str = "https://film2serial.ir/") -> dict:
    """Pure offline-testable detail-page parser for Film2Serial (`film2serial.ir`, 🛡️ با سانسور)."""
    res = _parse_generic_persian_movie_page_html(page_html, page_url)
    res["censorship"] = CENSORSHIP_CENSORED
    return res


def parse_doostihaa_search_html(page_html: str, base_url: str = "https://www.doostihaa.com") -> list[dict]:
    """Pure offline-testable parser for Doostihaa (`doostihaa.com`, 🛡️ با سانسور + فیلم‌های ایرانی)."""
    return _parse_wp_censored_search_html(page_html, base_url, selectors=".postbox, article, .post")


def parse_doostihaa_detail_html(page_html: str, page_url: str = "https://www.doostihaa.com/") -> dict:
    """Pure offline-testable detail-page parser for Doostihaa (`doostihaa.com`, 🛡️ با سانسور)."""
    res = _parse_generic_persian_movie_page_html(page_html, page_url)
    res["censorship"] = CENSORSHIP_CENSORED
    return res


def parse_zardfilm_search_html(page_html: str, base_url: str = "https://zardfilm.in") -> list[dict]:
    """ZardFilm's public catalog cards, excluding menus and episode notices."""
    if not page_html or _is_blocked_html(page_html):
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    result = []
    seen = set()
    for card in soup.select("article.zc"):
        anchor = card.select_one(".zc-title a[href]")
        if anchor is None:
            continue
        url = urljoin(base_url, anchor["href"])
        if url in seen or not is_public_http_url(url, require_tld=True) or not re.fullmatch(r"/movie/[^/]+/?", urlparse(url).path):
            continue
        fa = card.select_one(".zc-fa")
        en = card.select_one(".zc-en")
        title_fa, title_en = _clean_fa_movie_title(anchor.get_text(" ", strip=True))
        title_fa = fa.get_text(" ", strip=True) if fa else title_fa
        title_en = en.get_text(" ", strip=True) if en else title_en
        facts = card.select_one(".zc-facts")
        year = re.search(r"\b((?:13|14|19|20)\d{2})\b", to_ascii_digits(facts.get_text(" ", strip=True))) if facts else None
        image = card.select_one("img[src]")
        genres = [node.get_text(" ", strip=True) for node in card.select(".zc-genres span")]
        country = card.select_one(".zc-country")
        if country and "ایران" in country.get_text():
            genres.append("ایرانی")
        seen.add(url)
        result.append({"url": url, "title": title_fa or title_en, "title_fa": title_fa, "title_en": title_en,
                       "kind": "سریال" if "zc--series" in (card.get("class") or []) else "فیلم",
                       "year": year.group(1) if year else "", "genres": " · ".join(genres),
                       "poster_url": urljoin(base_url, image["src"]) if image else "", "mirror": "zardfilm.in",
                       "censorship": "", "audio_tag": detect_audio_tag(card.get_text(" ", strip=True))})
    return result[:32]


def parse_hexdownload_search_html(page_html: str, base_url: str = "https://hexdownload.co") -> list[dict]:
    """Pure offline-testable parser for HexDownload (`hexdownload.co` / `hexdl.com`, skips Bot Verification)."""
    if _is_blocked_html(page_html):
        return []
    return _parse_wp_censored_search_html(page_html, base_url, selectors="article, .post, .movie-card, .box")


def parse_hexdownload_detail_html(page_html: str, page_url: str = "https://hexdownload.co/") -> dict:
    """Pure offline-testable detail-page parser for HexDownload (`hexdownload.co` / `hexdl.com`, skips Bot Verification)."""
    if _is_blocked_html(page_html):
        return _parse_generic_persian_movie_page_html("", page_url)
    res = _parse_generic_persian_movie_page_html(page_html, page_url)
    res["censorship"] = CENSORSHIP_CENSORED
    return res


def parse_persian_search_results_html(page_html: str, base_url: str) -> list[dict]:
    """Extract movie/series/anime post hits from all 9 Persian portals (skipping bot-check/Cloudflare pages)."""
    if not page_html or _is_blocked_html(page_html):
        return []
    host = (urlparse(base_url).hostname or "").lower()
    if host.removeprefix("www.") == "zardfilm.in":
        return parse_zardfilm_search_html(page_html, base_url)
    if "zarinfilm" in host:
        zf_hits = parse_zarinfilm_search_html(page_html, base_url)
        if zf_hits:
            return zf_hits
    if "zarfilm" in host:
        z_hits = parse_zarfilm_search_html(page_html, base_url)
        if z_hits:
            return z_hits
    if "digimoviez" in host:
        dm_hits = parse_digimoviez_search_html(page_html, base_url)
        if dm_hits:
            return dm_hits
    if "aniplus" in host:
        ap_hits = parse_aniplus_search_html(page_html, base_url)
        if ap_hits:
            return ap_hits
    if "film2serial" in host:
        f2s_hits = parse_film2serial_search_html(page_html, base_url)
        if f2s_hits:
            return f2s_hits
    if "doostihaa" in host:
        d_hits = parse_doostihaa_search_html(page_html, base_url)
        if d_hits:
            return d_hits
    if "hexdownload" in host or "hexdl" in host:
        h_hits = parse_hexdownload_search_html(page_html, base_url)
        if h_hits:
            return h_hits

    soup = BeautifulSoup(page_html, "html.parser")
    if soup.select_one("a.imdb-card[href]"):
        zf_hits = parse_zarinfilm_search_html(page_html, base_url)
        if zf_hits:
            return zf_hits
    if soup.select_one("article.zf-media-card"):
        z_hits = parse_zarfilm_search_html(page_html, base_url)
        if z_hits:
            return z_hits
    if soup.select_one(".item_def_loop"):
        dm_hits = parse_digimoviez_search_html(page_html, base_url)
        if dm_hits:
            return dm_hits
    if soup.select_one("a.trending-item[href*='/anime/']"):
        ap_hits = parse_aniplus_search_html(page_html, base_url)
        if ap_hits:
            return ap_hits

    seen_urls: set[str] = set()
    hits: list[dict] = []

    candidates = soup.select("article, .post, .movie-item, .film-item, .search-item, .box, .card")
    if "uptvs.com" in host:
        candidates = soup.select('a[href*="/contents/"][title]') or candidates
    if not candidates:
        candidates = soup.find_all(["h2", "h3"])

    for block in candidates:
        anchor = None
        for sel in ("h2 a[href]", "h3 a[href]", ".title a[href]", ".post-title a[href]", "a[title][href]", "a[href]"):
            anchor = block.select_one(sel)
            if anchor and (anchor.get("href") or "").strip():
                break
        if anchor is None and block.name == "a":
            anchor = block
        if not anchor:
            continue
        href = urljoin(base_url, (anchor.get("href") or "").strip())
        if not is_public_http_url(href, require_tld=True):
            continue
        p = urlparse(href)
        path_low = p.path.lower()
        if any(seg in path_low for seg in ("/tag/", "/category/", "/author/", "/page/", "/wp-login", "/contact", "/about")):
            continue
        if p.path.strip("/") == "" or href in seen_urls:
            continue

        title = strip_html(str(anchor.get("title") or "") if "uptvs.com" in host and anchor.get("title")
                           else anchor.get_text(" ", strip=True) or str(anchor.get("title") or ""))
        if len(title) < 2:
            continue
        block_text = strip_html(block.get_text(" ", strip=True))[:450]
        if not _has_movie_post_signal(title, block_text, path_low):
            continue

        seen_urls.add(href)
        img = block.find("img")
        poster = ""
        if img:
            raw_src = str(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "").strip()
            if raw_src and not raw_src.startswith("data:"):
                poster = urljoin(base_url, raw_src)
        ym = _YEAR_RE.search(to_ascii_digits(block_text))
        rm = _IMDB_RATING_RE.search(to_ascii_digits(block_text))
        title_fa, title_en = _clean_fa_movie_title(title)
        if not title_en:
            # Uptvs cards include the original name after their translated heading.
            # A marketing URL slug is not a title alias ("download ... full movie").
            _, title_en = _clean_fa_movie_title(block_text)
        if not title_en:
            slug_title = re.sub(r"\.html?$", "", unquote(p.path).rstrip("/").rsplit("/", 1)[-1])
            slug_title = re.sub(r"[-_]+", " ", slug_title)
            slug_title = re.sub(r"^download\s+(?:film|movie|series|serial)\s+", "", slug_title, flags=re.I)
            if not re.search(r"\b(?:download|full|quality|free|uptv|uptvs)\b", slug_title, re.I):
                _, title_en = _clean_fa_movie_title(slug_title)
        hits.append(
            {
                "url": href,
                "title": title[:160],
                "title_fa": title_fa,
                "title_en": title_en,
                "kind": "سریال" if "سریال" in title else "انیمه" if "انیمه" in title else "فیلم",
                "genres": "ایرانی" if "/category/irani" in base_url or "ایرانی" in title else "",
                "poster_url": poster if is_public_http_url(poster, require_tld=True) else "",
                "audio_tag": detect_audio_tag(f"{title} {block_text}"),
                "year": ym.group(1) if ym else "",
                "imdb_rating": f"{rm.group(1)}/10" if rm else "",
                "mirror": host,
                "portal_name": portal_display_name(host),
                "censorship": portal_censorship(host),
                "snippet": block_text[:280],
            }
        )
        if len(hits) >= 24:
            break
    return hits


def _has_movie_post_signal(title: str, block_text: str, path_low: str) -> bool:
    if any(tok in path_low for seg_group in (("/contents/", "/movie/", "/series/", "/film/", "/serial/", "/anime/", ".html"),) for tok in seg_group):
        return True
    combined = normalize_text(f"{title} {block_text}")
    return any(
        kw in combined
        for kw in ("دانلود", "فیلم", "سریال", "انیمه", "دوبله", "زیرنویس", "imdb", "1080p", "720p", "480p")
    )


def _extract_heading_context(tag) -> str:
    """Gather immediate box/row/heading context around a download `<a>` tag to detect audio tag, season, quality."""
    pieces: list[str] = []
    cur = tag
    for _ in range(4):
        parent = getattr(cur, "parent", None)
        if parent is None or getattr(parent, "name", None) in ("body", "html", "[document]"):
            break
        # Check preceding sibling headings inside this container
        prev = cur.find_previous_sibling(["h2", "h3", "h4", "h5", "strong", "div", "p", "span"])
        if prev is not None:
            ptxt = strip_html(prev.get_text(" ", strip=True))
            if ptxt and len(ptxt) <= 180:
                pieces.append(ptxt)
        if getattr(parent, "name", None) in ("li", "tr", "p", "div", "section"):
            txt = strip_html(parent.get_text(" ", strip=True))
            if txt and len(txt) <= 280:
                pieces.append(txt)
        cur = parent
    return " | ".join(pieces)


def _extract_persian_plot(soup: BeautifulSoup) -> str:
    """Extract concise Persian synopsis (`خلاصه داستان`) from a movie/series page."""
    for el in soup.find_all(["p", "div", "section"]):
        txt = strip_html(el.get_text(" ", strip=True))
        if not txt or len(txt) > 900:
            continue
        if "خلاصه داستان" in txt:
            cleaned = re.sub(r"^.*?خلاصه داستان\s*[:：\-]?\s*", "", txt).strip()
            if len(cleaned) >= 25:
                return cleaned[:550]
            nxt = el.find_next_sibling(["p", "div"])
            if nxt:
                ntxt = strip_html(nxt.get_text(" ", strip=True))
                if 25 <= len(ntxt) <= 700:
                    return ntxt[:550]
    for attr_name, attr_val in (("property", "og:description"), ("name", "description")):
        meta = soup.find("meta", attrs={attr_name: attr_val})
        if meta and meta.get("content"):
            desc = strip_html(str(meta.get("content")))
            if has_persian(desc) and len(desc) >= 25:
                return desc[:550]
    return ""


def _detail_soup(page_html: str) -> BeautifulSoup:
    """Remove recommendations, user comments, and navigation before reading title identity."""
    soup = BeautifulSoup(page_html, "html.parser")
    for node in soup.select(
        "aside, nav, footer, .related-posts, .related_posts, .related-movies, .related, .sidebar, "
        ".recommendations, .zf-single-related-cards, .single-tab-related_content, .single-tab-related_list, "
        ".single_userlist_items, .film-more-section, .similar-films, .similar-series, .comments, #comments, "
        ".single-tab-comments, .dst-related-posts, .toolek_rating_holder"
    ):
        node.decompose()
    for card in soup.select(".zf-media-card, a.imdb-card, .item_def_loop, article.zc, article.dst-post-card"):
        if card.select_one("h1") is None:
            card.decompose()
    return soup


def _is_gated_link(node) -> bool:
    for parent in [node, *node.parents]:
        classes = set(parent.get("class") or [])
        if classes & {"vip_link", "vip_row", "paid-row", "paid-box", "download-gate", "download-membership", "guest_line_comments"}:
            return True
        if str(parent.get("data-premium") or parent.get("data-vip") or "").lower() in ("1", "true"):
            return True
    return False


def _public_media_href(node, page_url: str) -> str:
    """Read literal public links exposed by the page, including normal download buttons."""
    if _is_gated_link(node):
        return ""
    for attribute in ("href", "data-download-url", "data-download", "data-url", "data-href", "data-link"):
        raw = html.unescape(str(node.get(attribute) or "").strip())
        if not raw or raw.lower().startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        href = urljoin(page_url, raw)
        if re.search(r"/(?:pricing|vip|login|register|subscribe|subscription)(?:/|$)", urlparse(href).path, re.I):
            return ""
        # Read ordinary redirect parameters only; encrypted payloads and scripts are never decoded.
        for key in ("url", "download", "file", "link"):
            value = (parse_qs(urlparse(href).query).get(key) or [""])[0]
            if value.startswith(("http://", "https://")) and _MEDIA_EXT_RE.search(unquote(value)):
                href = value
                break
        if is_public_http_url(href, require_tld=True) and not _SKIP_EXT_RE.search(href) and _MEDIA_EXT_RE.search(unquote(href)):
            return href
    return ""


def _media_episode(node, href: str, default_season: int) -> tuple[int, int]:
    parsed = urlparse(href)
    filename = Path(unquote((parse_qs(parsed.query).get("f") or [parsed.path])[0])).name
    file_pair = extract_season_episode(filename, default_season=default_season)
    effective_season = file_pair[0] or default_season
    text_pair = extract_season_episode(node.get_text(" ", strip=True), default_season=effective_season)
    pairs = [pair for pair in (file_pair, text_pair) if pair[1]]
    explicit_seasons = {pair[0] for pair in (extract_season_episode(filename), extract_season_episode(node.get_text(" ", strip=True)))
                        if pair[0] and not pair[1]}
    # Uptvs uses opaque CDN IDs: the episode identity lives in the same card-content
    # as its quality links. Only a row containing one distinct episode may supply it.
    row_classes = {"item_row_dl", "itemdl", "download-item", "episode-download-group", "zdl-ep", "card-content", "card"}
    for row in list(node.parents)[:6]:
        if row.name not in ("li", "tr", "p") and not row_classes.intersection(row.get("class") or []):
            continue
        text = to_ascii_digits(row.get_text(" ", strip=True)).replace("_", ".")
        episodes = {_fa_num(m.group(1)) for m in _EP_FA_RE.finditer(text)}
        episodes.update(int(m.group(1)) for m in _EP_EN_RE.finditer(text))
        episodes.update(int(m.group(2)) for regex in (_SE_EN_RE, _SE_X_RE) for m in regex.finditer(text))
        if len(episodes) > 1:
            # A group can contain several independently named files. Its combined
            # text cannot override a file's own episode or identify an opaque URL.
            return pairs[0] if pairs and len(set(pairs)) == 1 and not explicit_seasons - {pairs[0][0]} else (-1, -1)
        row_pair = extract_season_episode(text, default_season=effective_season)
        if row_pair[1]:
            pairs.append(row_pair)
            break
    if pairs and (len(set(pairs)) != 1 or explicit_seasons - {pairs[0][0]}):
        return -1, -1
    return pairs[0] if pairs else (0, 0)


def _download_access_status(soup: BeautifulSoup, sources: list[MediaSource]) -> str:
    if any(s.is_direct_media for s in sources):
        return "public_links"
    if soup.select_one(".vip_link, .download-membership, .subscription-tiles"):
        return "subscription_required"
    if soup.select_one(".guest_line_comments, [data-popup='login_box']"):
        return "login_required"
    gate = soup.select_one(".download-gate")
    if gate and "اشتراک" in gate.get_text():
        return "subscription_required"
    return "no_public_links"


def parse_persian_movie_page_html(page_html: str, page_url: str = "") -> dict:
    """Pure offline-testable parser dispatching all 9 Persian portals (skipping blocked/bot-check pages)."""
    if not page_html or _is_blocked_html(page_html):
        return _parse_generic_persian_movie_page_html("", page_url)
    host = (urlparse(page_url).hostname or "").lower() if page_url else ""
    if "zarinfilm" in host or "film-hero-section" in page_html or "site-download-panel" in page_html:
        return parse_zarinfilm_detail_html(page_html, page_url)
    if "zarfilm" in host or "inner_dl_box_n_single" in page_html or "single_dlbox" in page_html:
        return parse_zarfilm_detail_html(page_html, page_url)
    if "digimoviez" in host or "dllink_holder_ham" in page_html or "boxdl_movies" in page_html:
        return parse_digimoviez_detail_html(page_html, page_url)
    if "aniplus" in host or "anime-release-summary" in page_html:
        return parse_aniplus_detail_html(page_html, page_url)
    if "film2serial" in host:
        return parse_film2serial_detail_html(page_html, page_url)
    if "doostihaa" in host:
        return parse_doostihaa_detail_html(page_html, page_url)
    if "hexdownload" in host or "hexdl" in host:
        return parse_hexdownload_detail_html(page_html, page_url)
    return _parse_generic_persian_movie_page_html(page_html, page_url)


def _parse_generic_persian_movie_page_html(page_html: str, page_url: str = "") -> dict:
    """Core offline-testable parser for Persian movie/series pages (uptvs, film2movie, film2serial, doostihaa, etc.).

    Extracts:
      - `title_fa`, `title_en`, `imdb_id`, `imdb_rating`, `year`, `poster_url`, `plot_fa`, `audio_tag`, `censorship`
      - `sources`: list[MediaSource] sorted with `دوبله فارسی` > `زیرنویس فارسی` > `زبان اصلی`
      - `seasons`: tuple[int, ...] inferred from series episodes if present
    """
    if not page_html or _is_blocked_html(page_html):
        return {
            "title_fa": "",
            "title_en": "",
            "imdb_id": "",
            "imdb_rating": "",
            "year": "",
            "poster_url": "",
            "plot_fa": "",
            "audio_tag": AUDIO_ORIG,
            "sources": [],
            "seasons": (),
            "page_url": page_url,
            "censorship": portal_censorship(page_url),
        }

    soup = _detail_soup(page_html)
    host = (urlparse(page_url).hostname or "").lower() if page_url else ""

    h1 = soup.find("h1")
    title_raw = strip_html(h1.get_text(" ", strip=True)) if h1 else ""
    if not title_raw and soup.title:
        title_raw = strip_html(soup.title.get_text(" ", strip=True))
    title_fa, title_en = _clean_fa_movie_title(title_raw)
    title_fa = title_fa or title_en

    # Extract English title from Latin tokens inside H1/title if present
    en_tokens = re.findall(r"[A-Za-z][A-Za-z0-9:.'\- ]{1,60}", title_raw)
    title_en = title_en or ""
    for tok in en_tokens if not title_fa else ():
        cand = tok.strip(" -:|")
        if cand and cand.lower() not in ("download", "imdb", "hd", "farsi", "dubbed", "subbed", "uptvs", "film2movie"):
            if not title_en:
                title_en = cand
            break

    full_text = strip_html(soup.get_text(" ", strip=True))
    full_ascii = to_ascii_digits(full_text)

    primary = soup.select_one("article:has(h1), main:has(h1)") or soup
    imdb_link = primary.select_one("a[href*='imdb.com/title/']")
    canonical = soup.select_one("link[rel='canonical'][href]")
    imdb_probe = str(imdb_link.get("href") or "") if imdb_link else str(canonical.get("href") or "") if canonical else ""
    imdb_m = _IMDB_ID_RE.search(imdb_probe)
    imdb_id = imdb_m.group(1).lower() if imdb_m else ""

    rating_m = _IMDB_RATING_RE.search(full_ascii[:4000])
    imdb_rating = f"{rating_m.group(1)}/10" if rating_m else ""
    rating_node = primary.select_one(".imdb_holder_single, .zf-imdb-score .zf-score-number strong, .hero-rating .ring-text")
    if rating_node:
        match = re.search(r"(?<![\d.])(\d(?:\.\d)?)(?![\d.])", to_ascii_digits(rating_node.get_text(" ", strip=True)))
        if match:
            imdb_rating = match.group(1) + "/10"

    year_m = _YEAR_RE.search(to_ascii_digits(title_raw) or full_ascii[:1500])
    year = year_m.group(1) if year_m else ""

    og_imgs = extract_og_images(page_html, page_url) if page_url else []
    poster_url = og_imgs[0] if og_imgs else ""
    if not poster_url:
        img = soup.select_one(".poster img, .post-thumbnail img, article img")
        if img:
            raw_src = str(img.get("data-src") or img.get("src") or "").strip()
            if raw_src and not raw_src.startswith("data:"):
                poster_url = urljoin(page_url, raw_src) if page_url else raw_src

    plot_fa = _extract_persian_plot(soup)
    page_audio = detect_audio_tag(f"{title_raw} {full_text[:1200]}")

    extracted_sources: list[MediaSource] = []
    season_eps_map: dict[int, set[int]] = {}
    current_heading_season, title_episode = extract_season_episode(title_raw)
    current_heading_audio = ""

    # Walk headings and anchors in document order so section headings ("فصل 2 - دوبله فارسی") propagate accurately!
    for node in primary.find_all(["h2", "h3", "h4", "h5", "a", "button"]):
        if node.name in ("h2", "h3", "h4", "h5"):
            htxt = strip_html(node.get_text(" ", strip=True))
            if htxt:
                s_h, _ = extract_season_episode(htxt)
                if s_h > 0:
                    current_heading_season = s_h
                h_audio = detect_audio_tag(htxt)
                if h_audio != AUDIO_ORIG:
                    current_heading_audio = h_audio
            continue

        href = _public_media_href(node, page_url)
        if not href:
            continue

        link_text = strip_html(node.get_text(" ", strip=True) or str(node.get("title") or ""))
        decoded_href = unquote(href)
        is_media_file = bool(_MEDIA_EXT_RE.search(decoded_href))
        if not is_media_file:
            continue
        if _TRAILER_WORD_RE.search(f"{link_text} {decoded_href}"):
            continue

        ctx = _extract_heading_context(node)
        combined = f"{link_text} {decoded_href} {ctx}"
        audio_tag = detect_audio_tag(f"{link_text} {decoded_href}")
        if audio_tag == AUDIO_ORIG:
            audio_tag = detect_audio_tag(ctx)
        if audio_tag == AUDIO_ORIG and current_heading_audio:
            audio_tag = current_heading_audio
        if audio_tag == AUDIO_ORIG and page_audio != AUDIO_ORIG:
            audio_tag = page_audio

        quality = normalize_quality(link_text) or normalize_quality(decoded_href) or normalize_quality(ctx) or "720p"
        # Storage folders such as /S10/Film/ are server IDs, not a movie's season.
        season, ep = _media_episode(node, href, current_heading_season)
        if season < 0:
            continue
        if (season, ep) == (0, 0) and title_episode:
            season, ep = extract_season_episode(title_raw)

        if season > 0 and ep > 0:
            season_eps_map.setdefault(season, set()).add(ep)

        size_label, size_bytes = _parse_size_label(f"{link_text} {ctx}")
        lbl_parts = [p for p in (quality, audio_tag, size_label) if p]
        extracted_sources.append(
            MediaSource(
                url=href,
                quality=quality,
                audio_tag=audio_tag,
                season=season,
                episode=ep,
                size_label=size_label,
                size_bytes=size_bytes,
                mirror=host,
                page_url=page_url,
                label=" · ".join(lbl_parts),
                censorship=portal_censorship(host or page_url),
            )
        )

    sorted_sources = sort_sources(extracted_sources)
    if not sorted_sources and page_url and is_public_http_url(page_url, require_tld=True):
        sorted_sources = [
            MediaSource(
                url="",
                quality="",
                audio_tag=page_audio,
                mirror=host,
                page_url=page_url,
                label=f"صفحه منبع ({host})",
                censorship=portal_censorship(host or page_url),
            )
        ]

    inferred_seasons: tuple[int, ...] = ()
    if season_eps_map:
        max_s = max(season_eps_map)
        inferred_seasons = tuple(max(season_eps_map.get(s, {0})) for s in range(1, max_s + 1))

    return {
        "title_fa": title_fa,
        "title_en": title_en,
        "imdb_id": imdb_id,
        "imdb_rating": imdb_rating,
        "year": year,
        "poster_url": poster_url,
        "plot_fa": plot_fa,
        "audio_tag": sorted_sources[0].audio_tag if sorted_sources else page_audio,
        "sources": sorted_sources,
        "seasons": inferred_seasons,
        "page_url": page_url,
        "portal_name": portal_display_name(host),
        "censorship": portal_censorship(host or page_url),
        "kind": "انیمه" if "انیمه" in title_raw else "سریال" if "سریال" in title_raw or inferred_seasons else "فیلم" if "فیلم" in title_raw else "",
        "access_status": _download_access_status(soup, sorted_sources),
    }


# ---------- Pure Trending / Popular Parsers & Smart Genre/Year Filtering ----------


def _norm_genre_token(text: str) -> str:
    """Normalize Persian/English genre strings (ignoring half-space, hyphens, spaces)."""
    raw = normalize_text(text)
    if raw in _GENRE_CODE_TO_FA:
        raw = normalize_text(_GENRE_CODE_TO_FA[raw])
    elif raw in _GENRE_FA:
        raw = normalize_text(_GENRE_FA[raw])
    return re.sub(r"[\s\-_·،,/]+", "", raw)


def year_spec_label(year_spec: str | int | None) -> str:
    if year_spec is None:
        return ""
    s = str(year_spec).strip()
    if not s or s in ("all", "0"):
        return ""
    if s in _YEAR_SPEC_LABELS:
        return _YEAR_SPEC_LABELS[s]
    if re.fullmatch(r'\d{4}-\d{4}', s):
        return to_fa_digits(s.replace('-', ' تا '))
    if s.startswith("e") and s[1:].isdigit():
        return to_fa_digits(s[1:])
    if s.isdigit():
        return f"+{to_fa_digits(s)}"
    return s


def matches_year_spec(item_year: str, *, min_year: int | None = None, year_spec: str | None = None) -> bool:
    """Check whether `item_year` (e.g. `2024` or `2013–2023`) matches `min_year` and/or `year_spec` (`e2024`, `d2010`, `d1990`)."""
    years = [int(y) for y in re.findall(r'\b(?:18[89]\d|19\d\d|20\d\d)\b', to_ascii_digits(item_year or ""))]
    if min_year is not None and int(min_year) > 0:
        if not years or max(years) < int(min_year):
            return False
    spec = (year_spec or "").strip().lower()
    if not spec or spec in ("all", "همه", "0"):
        return True
    if not years:
        return False
    lo, hi = min(years), max(years)
    if span := re.fullmatch(r'(\d{4})-(\d{4})', to_ascii_digits(spec)):
        return int(span[1]) <= lo <= int(span[2])
    if spec.startswith("e") and spec[1:].isdigit():
        target = int(spec[1:])
        return lo <= target <= hi
    if spec == "d2020":
        return hi >= 2020 and lo <= 2029
    if spec == "d2010":
        return hi >= 2010 and lo <= 2019
    if spec == "d2000":
        return hi >= 2000 and lo <= 2009
    if spec.startswith("d") and spec[1:].isdigit():
        decade = int(spec[1:])
        return hi >= decade and lo <= decade + 9
    if spec in ("classic", "lt2000"):
        return lo < 2000
    if spec.isdigit():
        return hi >= int(spec)
    return False


def _is_iranian_title(it: TitleItem) -> bool:
    g_norm = normalize_text(it.genres or "")
    if "ایرانی" in g_norm or "iranian" in g_norm:
        return True
    # A translated foreign title is not evidence of an Iranian production.
    return False


def filter_titles(
    items: Iterable[TitleItem],
    *,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    kind: str | None = None,
    censorship: str | None = None,
    include_unknown_versions: bool = False,
    min_rating: int | None = None,
    anime_attr: str | None = None,
    runtime: str | None = None,
    status: str | None = None,
) -> list[TitleItem]:
    """Combine catalogue filters, excluding unknown scores or episode counts when required."""
    kind_target = ""
    if kind:
        k_low = normalize_text(kind)
        if k_low in ("m", "movie", "film", "فیلم"):
            kind_target = "فیلم"
        elif k_low in ("s", "series", "tv", "سریال"):
            kind_target = "سریال"
        elif k_low in ("a", "anime", "انیمه"):
            kind_target = "انیمه"
        elif k_low not in ("all", "همه"):
            kind_target = kind.strip()

    raw_g = normalize_text(genre or "")
    is_iranian_filter = raw_g in ("iranian", "ایرانی", "irani")
    is_anime_genre = raw_g in ("anime", "انیمه")
    genre_target = "" if (not raw_g or raw_g in ("all", "همه") or is_iranian_filter) else _norm_genre_token(genre or "")
    cens_raw = (censorship or "").strip().lower()
    cens_target = (
        CENSORSHIP_UNCENSORED
        if cens_raw in (CENSORSHIP_UNCENSORED, "u")
        else (CENSORSHIP_CENSORED if cens_raw in (CENSORSHIP_CENSORED, "c") else "")
    )

    out: list[TitleItem] = []
    for it in items:
        if kind_target and it.kind != kind_target:
            continue
        if status and it.status != status:
            continue
        if runtime:
            minutes = it.runtime_minutes
            if not {'short': 0 < minutes <= 30, 'medium': 30 < minutes <= 60,
                    'long': minutes > 60}.get(runtime, False):
                continue
        if min_rating is not None:
            score = to_ascii_digits(str(it.imdb_rating)).strip().replace('٫', '.').replace(',', '.')
            match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(?:/\s*10)?', score)
            if not match or not min_rating <= float(match[1]) <= 10:
                continue
        if anime_attr:
            if it.kind != "انیمه" or not it.seasons:
                continue
            episodes = sum(it.seasons)
            if not {
                "short": 1 <= episodes <= 12 and min(it.seasons) > 0,
                "medium": 13 <= episodes <= 26 and min(it.seasons) > 0,
                "long": episodes >= 27,
                "multi": len(it.seasons) >= 2,
            }.get(anime_attr, False):
                continue
        if is_iranian_filter and not _is_iranian_title(it):
            continue
        if is_anime_genre:
            if it.kind != "انیمه" and "انیمه" not in (it.genres or ""):
                continue
        elif genre_target:
            raw_tokens = re.split(r"[·،,|/]+", it.genres or "")
            norm_tokens = [_norm_genre_token(tok) for tok in raw_tokens if tok.strip()]
            # History bucket also matches War (`جنگی`)
            matched_g = any(genre_target in nt or nt in genre_target for nt in norm_tokens if nt)
            if not matched_g and raw_g in ("history", "تاریخی"):
                matched_g = any("جنگی" in nt for nt in norm_tokens)
            if not matched_g:
                continue
        if not matches_year_spec(it.year, min_year=min_year, year_spec=year_spec):
            continue
        if cens_target:
            modes = available_censorship_modes(it.sources)
            # Only exclude titles whose known portal sources strictly contradict cens_target, OR when filtering portals explicitly
            if (not modes and not include_unknown_versions) or (modes and cens_target not in modes):
                continue
        out.append(it)
    return out


def parse_tvmaze_popular(
    shows_payload: object,
    schedule_payload: object = None,
    *,
    limit: int = 24,
) -> list[TitleItem]:
    """Parse live TVMaze `/shows?page=0` and/or `/schedule` JSON into real trending `TitleItem` records."""
    raw_shows: list[dict] = []
    if isinstance(schedule_payload, list):
        for entry in schedule_payload:
            if isinstance(entry, dict) and isinstance(entry.get("show"), dict):
                raw_shows.append(entry["show"])
    if isinstance(shows_payload, list):
        for show in shows_payload:
            if isinstance(show, dict):
                raw_shows.append(show)

    if not raw_shows:
        return []

    def _score(sh: dict) -> tuple[float, float]:
        weight = float(sh.get("weight") or 0)
        rating = float(((sh.get("rating") or {}).get("average") if isinstance(sh.get("rating"), dict) else 0) or 0)
        return (weight, rating)

    ranked = sorted(raw_shows, key=_score, reverse=True)
    out: list[TitleItem] = []
    seen_ids: set[str] = set()
    for show in ranked:
        name = str(show.get("name") or "").strip()
        if not name:
            continue
        tvm_id = int(show.get("id") or 0)
        externals = show.get("externals") if isinstance(show.get("externals"), dict) else {}
        imdb_id = str(externals.get("imdb") or "").strip()
        slug = make_slug(imdb_id=imdb_id, tvmaze_id=tvm_id, title_en=name)
        if slug in seen_ids:
            continue
        seen_ids.add(slug)

        genres_raw = show.get("genres") if isinstance(show.get("genres"), list) else []
        lang = str(show.get("language") or "").lower()
        show_type = str(show.get("type") or "").lower()
        is_anime = any(str(g).lower() == "anime" for g in genres_raw) or (show_type == "animation" and lang == "japanese")
        kind = "انیمه" if is_anime else "سریال"
        premiered = str(show.get("premiered") or "")[:4]
        ended = str(show.get("ended") or "")[:4]
        year = f"{premiered}–{ended}" if (premiered and ended and ended != premiered) else premiered
        avg = (show.get("rating") or {}).get("average") if isinstance(show.get("rating"), dict) else None
        imdb_rating = f"{float(avg):.1f}/10" if avg is not None else ""
        img = show.get("image") if isinstance(show.get("image"), dict) else {}
        poster_url = str(img.get("original") or img.get("medium") or "").strip()
        summary_en = strip_html(str(show.get("summary") or ""))[:700]
        out.append(
            TitleItem(
                slug=slug,
                title_en=name,
                title_fa=name,
                kind=kind,
                year=year,
                imdb_id=imdb_id,
                imdb_rating=imdb_rating,
                genres=translate_genres_fa(genres_raw),
                poster_url=poster_url,
                plot_fa="",
                seasons=(),
                plot_en=summary_en,
                tvmaze_id=tvm_id,
                runtime_minutes=_runtime(show.get('runtime') or show.get('averageRuntime')),
                status=_release_status(show.get('status')) or ('finished' if ended else ''),
            )
        )
        if len(out) >= limit:
            break
    return out


def infer_genres_from_title(text: str) -> str:
    """Extract genre names explicitly stated in a real portal title (e.g. `قاتل (فیلم اکشن ۲۰۲۴)` -> `اکشن`)."""
    probe = normalize_text(text or "")
    if not probe:
        return ""
    found: list[str] = []
    for phrase, code in _QUERY_GENRE_TOKENS.items():
        if not has_persian(phrase):
            continue
        fa = _GENRE_CODE_TO_FA.get(code, "")
        if fa and fa not in found and normalize_text(phrase) in probe:
            found.append(fa)
    return " · ".join(found)


def parse_portal_latest_to_titles(hits: Iterable[dict], *, limit: int = 20) -> list[TitleItem]:
    """Convert real ZarinFilm / ZarFilm / Uptvs latest-release card dicts into `TitleItem` objects."""
    out: list[TitleItem] = []
    seen: set[str] = set()
    for mh in hits:
        if not isinstance(mh, dict):
            continue
        title_fa = str(mh.get("title_fa") or "").strip()
        title_en = str(mh.get("title_en") or "").strip()
        fallback_t = str(mh.get("title") or "").strip()
        if not title_fa and not title_en:
            if has_persian(fallback_t):
                title_fa = fallback_t
            else:
                title_en = fallback_t
        if not title_fa and not title_en:
            continue
        imdb_id = str(mh.get("imdb_id") or "").strip().lower()
        year = str(mh.get("year") or "").strip()
        kind = str(mh.get("kind") or "").strip()
        if kind not in ("فیلم", "سریال", "انیمه"):
            probe = f"{title_fa} {fallback_t}"
            kind = "انیمه" if "انیمه" in probe else ("سریال" if any(w in probe for w in ("سریال", "فصل")) else "فیلم")
        slug = make_slug(imdb_id=imdb_id, title_en=title_en, title_fa=title_fa, year=year, kind=kind)

        page_url = str(mh.get("url") or "").strip()
        mirror = str(mh.get("mirror") or "").strip()
        cens = str(mh.get("censorship") or "").strip().lower() or portal_censorship(mirror or page_url)
        declared_genres = str(mh.get("genres") or "").strip()
        inferred_genres = infer_genres_from_title(f"{title_fa} {title_en} {fallback_t}")
        genres = declared_genres
        for g in inferred_genres.split(" · "):
            if g and g not in genres:
                genres = f"{genres} · {g}".strip(" ·") if genres else g
        hint_src = MediaSource(
            url="",
            quality="",
            audio_tag=str(mh.get("audio_tag") or AUDIO_ORIG),
            mirror=mirror,
            page_url=page_url,
            label=f"{portal_display_name(mirror or page_url)} · {mh.get('audio_tag') or AUDIO_ORIG}",
            censorship=cens,
        )
        if slug in seen:
            index = next(i for i, item in enumerate(out) if item.slug == slug)
            out[index] = replace(out[index], sources=tuple(sort_sources([*out[index].sources, hint_src])))
            continue
        seen.add(slug)
        out.append(
            TitleItem(
                slug=slug,
                title_en=title_en,
                title_fa=title_fa or title_en,
                kind=kind,
                year=year,
                imdb_id=imdb_id,
                imdb_rating=str(mh.get("imdb_rating") or "").strip(),
                genres=genres,
                poster_url=str(mh.get("poster_url") or "").strip(),
                plot_fa=str(mh.get("plot_fa") or "").strip(),
                seasons=(),
                sources=(hint_src,) if page_url else (),
            )
        )
        if len(out) >= limit:
            break
    return out


# ---------- Async Live Metadata & Persian Mirror Engine ----------


async def _fetch_json(url: str, *, params: dict | None = None, headers: dict | None = None, timeout_s: float = 4.0) -> object | None:
    if is_host_on_cooldown(url):
        return None
    req_headers = {"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    eff_timeout = max(0.2, min(float(timeout_s), 3.0))
    timeout = aiohttp.ClientTimeout(total=eff_timeout, connect=min(2.5, eff_timeout))
    try:
        async with http_session(url, settings.proxy_url, headers=req_headers, timeout=timeout) as (sess, proxy):
            async with sess.get(url, params=params, proxy=proxy) as resp:
                if resp.status != 200:
                    _record_provider_failure(url, f"HTTP {resp.status}")
                    if resp.status == 429:
                        _mark_host_cooldown(url, 90.0)
                    elif resp.status in (403, 500, 502, 503, 504, 521, 522):
                        _mark_host_cooldown(url, 180.0)
                    return None
                data = await resp.json(content_type=None)
                if isinstance(data, dict) and data.get("error"):
                    _record_provider_failure(url, f"API error: {data['error']}")
                    _mark_host_cooldown(url, 90.0)
                    return None
                _clear_host_cooldown(url)
                return data
    except Exception as exc:
        # A slow endpoint is not an access restriction on every request to this host.
        if not isinstance(exc, asyncio.TimeoutError):
            _mark_host_cooldown(url, 60.0)
        _record_provider_failure(url, f"{type(exc).__name__}: {exc}")
        return None


async def _fetch_hexdownload_html(url: str, *, timeout_s: float, referer: str = "") -> str:
    """Use matching Chrome TLS/headers and domain-scoped cookies, without treating a CAPTCHA as data."""
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin" if referer and _host_key(referer) == _host_key(url) else "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }
    if referer:
        headers["Referer"] = referer
    eff_timeout = max(0.2, min(float(timeout_s), 6.0))
    try:
        async with asyncio.timeout(eff_timeout):
            async with AsyncSession(
                impersonate="chrome", headers=headers, timeout=eff_timeout,
                cookies=_ttl_cache_get("hexdownload:cookies"), proxy=settings.proxy_url or None,
            ) as session:
                async with session.stream("GET", url, allow_redirects=True, max_redirects=5) as resp:
                    if resp.status_code != 200:
                        _record_provider_failure(url, f"HTTP {resp.status_code} at {resp.url} (Chrome TLS)")
                        if resp.status_code in (403, 429, 500, 502, 503, 504, 521, 522):
                            _mark_host_cooldown(url)
                        return ""
                    raw = bytearray()
                    async for chunk in resp.aiter_content():
                        raw.extend(chunk)
                        if len(raw) > 1_500_000:
                            _record_provider_failure(url, "HTML response exceeded 1500000-byte parsing limit")
                            return ""
                    body = raw.decode(resp.encoding or "utf-8", errors="replace")
                    if _is_blocked_html(body):
                        blocker = "Bot Verification; reCAPTCHA required" if "lsrecaptcha-form" in body.lower() else "challenge/bot-check HTML"
                        _record_provider_failure(url, f"HTTP 200 at {resp.url}: {blocker} (Chrome TLS); not usable source data")
                        _mark_host_cooldown(url)
                        return ""
                    _ttl_cache_set("hexdownload:cookies", session.cookies, ttl_s=1800)
                    _clear_host_cooldown(url)
                    return body
    except Exception as exc:
        if not isinstance(exc, asyncio.TimeoutError):
            _mark_host_cooldown(url)
        _record_provider_failure(url, f"{type(exc).__name__}: {exc} (Chrome TLS)")
        return ""


async def _fetch_html(url: str, *, timeout_s: float = 2.8, referer: str = "") -> str:
    if is_host_on_cooldown(url):
        return ""
    if _host_key(url) in ("hexdownload.co", "hexdl.com"):
        return await _fetch_hexdownload_html(url, timeout_s=timeout_s, referer=referer)
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if referer:
        headers["Referer"] = referer
    eff_timeout = max(0.2, min(float(timeout_s), 6.0))
    timeout = aiohttp.ClientTimeout(total=eff_timeout, connect=min(2.2, eff_timeout))
    try:
        async with http_session(url, settings.proxy_url, headers=headers, timeout=timeout) as (sess, proxy):
            async with sess.get(url, proxy=proxy, allow_redirects=True) as resp:
                if resp.status != 200:
                    _record_provider_failure(url, f"HTTP {resp.status}")
                    if resp.status in (403, 500, 502, 503, 504, 521, 522):
                        _mark_host_cooldown(url, _HOST_COOLDOWN_SECONDS)
                    return ""
                # Bound parsing/memory costs even when a mirror serves a huge challenge page.
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    raw.extend(chunk)
                    if len(raw) > 1_500_000:
                        _record_provider_failure(url, "HTML response exceeded 1500000-byte parsing limit")
                        return ""
                body = raw.decode(resp.charset or "utf-8", errors="replace")
                if _is_blocked_html(body):
                    _mark_host_cooldown(url, _HOST_COOLDOWN_SECONDS)
                    _record_provider_failure(url, "HTTP 200 challenge/bot-check HTML; not usable source data")
                    return ""
                _clear_host_cooldown(url)
                return body
    except Exception as exc:
        # Discovery's short deadline must not disable a later, independent title lookup.
        if not isinstance(exc, asyncio.TimeoutError):
            _mark_host_cooldown(url, _HOST_COOLDOWN_SECONDS)
        _record_provider_failure(url, f"{type(exc).__name__}: {exc}")
        return ""


_FA_EN_TITLE_CACHE: TTLCache[str, tuple[str, str]] = TTLCache(ttl_seconds=21600, max_size=500)


async def fetch_wikipedia_fa_langlink(query: str) -> tuple[str, str]:
    """Fast Persian Wikipedia title + English interlanguage title (no plot payload).

    Skipping `prop=extracts` roughly halves response weight, so FA->EN resolution fits inside the
    live search budget; the full plot is fetched lazily when the user opens the title card.
    """
    q = (query or "").strip()
    if not q:
        return "", ""
    cache_key = normalize_text(q)
    cached = _FA_EN_TITLE_CACHE.get(cache_key)
    if cached:
        return cached

    async def _langlink_call() -> tuple[str, str]:
        params = {
            "action": "query",
            "generator": "search",
            "gsrsearch": q,
            "gsrlimit": "3",
            "prop": "langlinks",
            "lllang": "en",
            "format": "json",
        }
        data = await _fetch_json(
            "https://fa.wikipedia.org/w/api.php",
            params=params,
            headers={"User-Agent": WIKI_USER_AGENT},
            timeout_s=3.0,
        )
        title_fa, _plot_fa, en_title = parse_wikipedia_fa_response(
            data, expected_en=q if re.search(r"[A-Za-z]", q) else ""
        )
        return title_fa, en_title

    async def _rest_search_title() -> str:
        data = await _fetch_json(
            "https://fa.wikipedia.org/w/rest.php/v1/search/page",
            params={"q": q, "limit": "3"},
            headers={"User-Agent": WIKI_USER_AGENT},
            timeout_s=2.4,
        )
        pages = (data or {}).get("pages") if isinstance(data, dict) else None
        if not isinstance(pages, list):
            return ""
        for page in pages:
            if not isinstance(page, dict):
                continue
            title = _clean_wiki_title(str(page.get("title") or ""))
            desc = str(page.get("description") or "")
            if title and "ابهام‌زدایی" not in title and "ابهام‌زدایی" not in desc:
                return title
        return ""

    negative_key = f"wiki_lang_miss:{cache_key}"
    if _ttl_cache_get(negative_key) or is_host_on_cooldown("https://fa.wikipedia.org"):
        return "", ""
    # Always cancel both requests, including when the enclosing search deadline expires.
    tasks = [asyncio.create_task(_langlink_call()), asyncio.create_task(_rest_search_title())]
    try:
        done, _ = await asyncio.wait(tasks, timeout=1.4)
        results = [task.result() if task in done and not task.cancelled() and task.exception() is None else None
                   for task in tasks]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    title_fa, en_title = results[0] or ("", "")
    result = (title_fa or results[1] or "", en_title)
    if any(result):
        _FA_EN_TITLE_CACHE.set(cache_key, result)
    else:
        _ttl_cache_set(negative_key, True, ttl_s=90)
    return result


async def fetch_wikipedia_fa(query: str) -> tuple[str, str, str]:
    """Query Persian Wikipedia API (with official User-Agent) for Persian title, plot, and English interlanguage title."""
    q = (query or "").strip()
    if not q:
        return "", "", ""
    cache_key = f"wiki_metadata:{normalize_text(q)}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, tuple):
        return cached
    url = "https://fa.wikipedia.org/w/api.php"
    params = {
        "action": "query",
        "generator": "search",
        "gsrsearch": q,
        "gsrlimit": "4",
        "prop": "extracts|langlinks",
        "exintro": "1",
        "explaintext": "1",
        "exsentences": "3",
        "lllang": "en",
        "format": "json",
    }
    try:
        data = await asyncio.wait_for(_fetch_json(
            url, params=params, headers={"User-Agent": WIKI_USER_AGENT}, timeout_s=1.4), timeout=1.5)
    except asyncio.TimeoutError:
        _record_provider_failure(url, "Wikipedia metadata deadline exceeded (1.5s)")
        data = None
    result = parse_wikipedia_fa_response(data, expected_en=q if re.search(r"[A-Za-z]", q) else "")
    _ttl_cache_set(cache_key, result, ttl_s=21600 if any(result) else 90)
    return result


async def fetch_tvmaze_search(query: str) -> list[TitleItem]:
    q = (query or "").strip()
    if not q:
        return []
    data = await _fetch_json("https://api.tvmaze.com/search/shows", params={"q": q}, timeout_s=7.0)
    return parse_tvmaze_search(data)


async def fetch_tvmaze_seasons(*, tvmaze_id: int = 0, imdb_id: str = "", title_en: str = "") -> tuple[tuple[int, ...], str, str, str]:
    """Fetch exact real seasons tuple + optional rating/genres/plot_en from TVMaze."""
    show_id = int(tvmaze_id or 0)
    show_data: dict | None = None

    if show_id <= 0 and imdb_id:
        looked = await _fetch_json("https://api.tvmaze.com/lookup/shows", params={"imdb": imdb_id}, timeout_s=6.0)
        if isinstance(looked, dict) and looked.get("id"):
            show_id = int(looked["id"])
            show_data = looked
    if show_id <= 0 and title_en:
        hits = await fetch_tvmaze_search(title_en)
        if hits:
            norm_t = normalize_text(title_en)
            best = next((h for h in hits if normalize_text(h.title_en) == norm_t
                         and (not imdb_id or h.imdb_id == imdb_id)), None)
            show_id = best.tvmaze_id if best else 0

    if show_id <= 0:
        return (), "", "", ""

    full = await _fetch_json(
        f"https://api.tvmaze.com/shows/{show_id}",
        params={"embed": "episodes"},
        timeout_s=8.0,
    )
    if not isinstance(full, dict):
        return (), "", "", ""
    seasons = parse_tvmaze_show_episodes(full)
    avg = (full.get("rating") or {}).get("average") if isinstance(full.get("rating"), dict) else None
    rating = f"{float(avg):.1f}/10" if avg is not None else ""
    genres = translate_genres_fa(full.get("genres") or [])
    plot_en = strip_html(str(full.get("summary") or ""))[:700]
    if not rating and isinstance(show_data, dict):
        s_avg = (show_data.get("rating") or {}).get("average") if isinstance(show_data.get("rating"), dict) else None
        if s_avg is not None:
            rating = f"{float(s_avg):.1f}/10"
    return seasons, rating, genres, plot_en


async def fetch_imdb_suggestions(query: str) -> list[TitleItem]:
    q = re.sub(r"[^A-Za-z0-9\s]", " ", (query or "").strip())
    q = re.sub(r"\s+", " ", q).strip().lower()
    if not q:
        return []
    cache_key = f"imdb_suggest:{q}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, list):
        return list(cached)
    first = q[0]
    if not first.isalnum():
        first = "a"
    url = f"https://v3.sg.media-imdb.com/suggestion/{first}/{quote(q)}.json"
    data = await _fetch_json(url, timeout_s=7.0)
    items = parse_imdb_suggestions(data)
    if items:
        _ttl_cache_set(cache_key, items, ttl_s=900.0)
    return items


async def fetch_jikan_anime(query: str) -> list[TitleItem]:
    q = (query or "").strip()
    if not q:
        return []
    data = await _fetch_json("https://api.jikan.moe/v4/anime", params={"q": q, "limit": "5"}, timeout_s=5.0)
    return parse_jikan_anime(data)


async def fetch_kitsu_anime(query: str = "") -> list[TitleItem]:
    endpoint = "https://kitsu.io/api/edge/anime" if query else "https://kitsu.io/api/edge/trending/anime"
    params = {"filter[text]": query, "page[limit]": "6"} if query else {"limit": "10"}
    cache_key = f"kitsu:{query.lower()}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, list):
        return list(cached)
    items = parse_kitsu_anime(await _fetch_json(
        endpoint, params=params, headers={"Accept": "application/vnd.api+json"}, timeout_s=2.6))
    if items:
        _ttl_cache_set(cache_key, items, ttl_s=900)
    return items


_MIRROR_STOPWORDS = {
    "فیلم", "فیلم‌ها", "فیلمها", "سریال", "انیمه", "انیمیشن", "دانلود", "بدون", "سانسور",
    "سانسورشده", "با", "و", "از", "در", "سال", "جدید", "بهترین", "the", "movie", "film",
    "series", "anime", "animation", "uncensored", "censored", "download", "new", "best",
}


def _title_cache_key(item: TitleItem) -> str:
    if item.imdb_id:
        return f"v3:imdb:{item.imdb_id.lower()}"
    tvmaze_slug = re.fullmatch(r"tvm_(\d+)", item.slug)
    tvmaze_id = item.tvmaze_id or (int(tvmaze_slug.group(1)) if tvmaze_slug else 0)
    if tvmaze_id:
        return f"v3:tvmaze:{tvmaze_id}"
    seed = (normalize_text(item.title_en or item.title_fa), item.year[:4], item.kind)
    return "v3:title:" + hashlib.sha256(repr(seed).encode()).hexdigest()[:20]


def _title_forms(raw: str) -> set[str]:
    """Compare complete title names, ignoring portal decoration, punctuation and release year."""
    raw = normalize_text(raw)
    raw = re.split(r"با\s+(?:دوبله|زیرنویس)|دوبله\s+فارسی|زیرنویس\s+فارسی|بدون\s+سانسور", raw)[0]
    fa, en = _clean_fa_movie_title(raw)
    forms = set()
    for value in (raw, fa, en):
        value = _YEAR_RE.sub(" ", value)
        value = re.sub(r"[\W_]+", " ", value)
        tokens = [t for t in value.split() if t not in {
            "دانلود", "رایگان", "فیلم", "سریال", "انیمه", "انیمیشن", "download", "movie", "film", "series",
        }]
        if tokens[:1] == ["the"]:
            tokens = tokens[1:]
        if tokens:
            forms.add(" ".join(tokens))
    return forms


def _matches_title(item: TitleItem, record: dict) -> bool:
    """A conflicting ID/year always loses; otherwise require an exact full title alias."""
    actual_id = str(record.get("imdb_id") or "").lower()
    if item.imdb_id and actual_id:
        if item.imdb_id.lower() != actual_id:
            return False
    expected_year = _YEAR_RE.search(item.year)
    actual_year = _YEAR_RE.search(str(record.get("year") or ""))
    if expected_year and actual_year and expected_year.group() != actual_year.group():
        return False
    if item.is_movie and (record.get("kind") in ("سریال", "انیمه") or record.get("seasons")):
        return False
    if item.kind in ("سریال", "انیمه") and record.get("kind") == "فیلم":
        return False
    wanted = _title_forms(item.title_en) | _title_forms(item.title_fa)
    found = set().union(*(_title_forms(str(record.get(k) or "")) for k in ("title_en", "title_fa", "title")))
    if wanted & found:
        return True
    if item.imdb_id and item.imdb_id.lower() == actual_id:
        # An exact ID can bridge translated headings, but cannot override a conflicting English title.
        comparable = bool(item.title_en and record.get("title_en")) or (
            has_persian(item.title_fa) and has_persian(str(record.get("title_fa") or "")))
        return not comparable
    return False


def _source_matches_title(source: MediaSource, item: TitleItem) -> bool:
    if source.title_key and source.title_key != _title_cache_key(item):
        return False
    if item.is_movie and (source.season or source.episode):
        return False
    # Reject explicit conflicting IDs or descriptive release names, even on a matching page.
    parsed = urlparse(source.url)
    path = unquote((parse_qs(parsed.query).get("f") or [parsed.path])[0])
    filename = path.rsplit("/", 1)[-1]
    if item.is_movie:
        release_year = _YEAR_RE.search(filename.replace("_", "."))
        wanted_year = _YEAR_RE.search(item.year)
        if release_year and wanted_year and release_year.group(1) != wanted_year.group(1):
            return False
    episode_name = filename.replace("_", ".")
    pair = _SE_EN_RE.search(episode_name) or _SE_X_RE.search(episode_name)
    if pair and (int(pair.group(1)), int(pair.group(2))) != (source.season, source.episode):
        return False
    episode = _EP_EN_RE.search(episode_name)
    if episode and int(episode.group(1)) != source.episode:
        return False
    ids = _IMDB_ID_RE.findall(filename)
    if ids and item.imdb_id:
        return {value.lower() for value in ids} == {item.imdb_id.lower()}
    release_name = re.sub(r"\.(?:mkv|mp4|m4v|avi|mov|webm)$", "", filename, flags=re.I)
    parts = re.split(r"(?:19|20)\d{2}|s\d{1,2}[\s._-]*e\d{1,3}|\b(?:episode|ep|e)\d{1,3}|\d{3,4}p", release_name.replace("_", "."), maxsplit=1, flags=re.I)
    release = parts[0]
    release = re.sub(r"[\W_]+", " ", normalize_text(release)).strip()
    wanted = _title_forms(item.title_en) | _title_forms(item.title_fa)
    if release and any(release == title or release == "the " + title for title in wanted):
        return True
    # Short codes and opaque file names need the already verified page identity.
    if release in {"movie", "film", "video", "media", "file", "source", "download"}:
        return True
    words = release.split()
    return not (len(release) >= 4 and any(w.isalpha() and len(w) >= 4 for w in words))


def _mirror_hit_matches_query(hit: dict, query: str, *, prefer_anime: bool = False) -> bool:
    """Keep only portal hits whose own real title/year genuinely relate to the user's query."""
    raw_probe = " ".join(
        str(hit.get(k) or "") for k in ("title", "title_fa", "title_en", "year", "genres", "audio_tag")
    )
    raw_probe += " " + unquote(urlparse(str(hit.get("url") or "")).path)
    probe = normalize_text(to_ascii_digits(raw_probe))
    qn = normalize_text(to_ascii_digits(query or ""))
    if not probe or not qn:
        return False
    if qn in probe:
        return True
    years = re.findall(r"(?:19|20)\d{2}", qn)
    tokens = [
        t for t in qn.split()
        if len(t) >= 2 and t not in _MIRROR_STOPWORDS and not t.isdigit()
    ]
    if not tokens and not years:
        return True
    token_match = all(re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", probe) for tok in tokens)
    year_match = all(yr in probe for yr in years)
    if tokens and years:
        return token_match and year_match
    if years:
        return year_match
    return token_match


async def search_persian_mirrors(
    query: str,
    *,
    max_mirrors: int = 9,
    prefer_anime: bool = False,
    censorship: str = "",
    race_deadline_s: float = 2.4,
    exclude_hosts: set[str] | None = None,
    expected: TitleItem | None = None,
) -> list[dict]:
    """Query configured Persian portals in parallel with fast-return racing (`<= 2.4s`) + TTL caching."""
    q = (query or "").strip()
    if not q:
        return []
    mirrors = tuple(m for m in get_persian_mirrors(prefer_anime=prefer_anime, censorship=censorship)
                    if _host_key(m) not in (exclude_hosts or set()))[:max_mirrors]
    if not mirrors:
        return []
    cache_key = f"mirrors:v2:{_title_cache_key(expected) if expected else 'search'}:{normalize_text(q)}:{int(prefer_anime)}:{censorship}:{','.join(mirrors)}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, list):
        return [dict(h) for h in cached]

    async def _one(base: str) -> list[dict]:
        search_url = build_mirror_search_url(base, q)
        page = await _fetch_html(search_url, timeout_s=min(3.0, race_deadline_s))
        hits = await _parse_html(parse_persian_search_results_html, page, base) if page else []
        # Only relevant hits may shorten the race. Unrelated sidebar cards used
        # to cancel slower providers and then get filtered to an empty result.
        return [hit for hit in hits if _mirror_hit_matches_query(hit, q, prefer_anime=prefer_anime)
                and (expected is None or _matches_title(expected, hit))]

    batches = await _race_results({m: _one(m) for m in mirrors}, timeout=race_deadline_s)

    merged: list[dict] = []
    seen: set[str] = set()
    for batch in batches.values():
        if isinstance(batch, list):
            for hit in batch:
                u = hit.get("url") or ""
                if u and u not in seen:
                    seen.add(u)
                    if not hit.get("censorship"):
                        hit["censorship"] = portal_censorship(hit.get("mirror") or u)
                    merged.append(hit)

    merged = [h for h in merged if _mirror_hit_matches_query(h, q, prefer_anime=prefer_anime)]
    merged.sort(
        key=lambda h: (
            0 if (prefer_anime and "aniplus" in str(h.get("mirror") or "").lower()) else 1,
            _AUDIO_PRIORITY.get(h.get("audio_tag", AUDIO_ORIG), 9),
        )
    )
    result = merged[:24]
    # A fast search miss must not poison enrichment's wider request budget for five minutes.
    if result:
        _ttl_cache_set(cache_key, result, ttl_s=300.0)
    return result


def _dedupe_title_key(it: TitleItem) -> str:
    if it.imdb_id:
        return f"imdb:{it.imdb_id.strip().lower()}"
    if not it.year and it.slug:
        # A shared title alone cannot establish that two releases are the same work.
        return f"slug:{it.slug}"
    en_clean = re.sub(r"[^a-z0-9]+", "", (it.title_en or "").lower())
    if len(en_clean) >= 2:
        return f"en:{en_clean}:{it.year[:4]}:{it.kind}"
    fa_clean = re.sub(r"\s+", "", normalize_text(it.title_fa))
    return f"fa:{fa_clean}:{it.year[:4]}:{it.kind}"


def _remember_titles(items: Iterable[TitleItem]) -> None:
    """Keep real, previously fetched titles in a bounded in-memory pool for instant repeat/search-offline hits."""
    for it in items:
        key = _dedupe_title_key(it)
        if key:
            _SEARCH_MEMORY[key] = it
    if len(_SEARCH_MEMORY) > _SEARCH_MEMORY_MAX:
        for old_key in list(_SEARCH_MEMORY)[: max(1, len(_SEARCH_MEMORY) - _SEARCH_MEMORY_MAX)]:
            _SEARCH_MEMORY.pop(old_key, None)


def _local_search_matches(query: str, *, limit: int) -> list[TitleItem]:
    """Instant real-data lookup over the warm trending pool + previously seen titles (zero network)."""
    q_norm = normalize_text(query)
    if not q_norm:
        return []
    tokens = [t for t in q_norm.split() if len(t) >= 2]
    seen: set[str] = set()
    hits: list[TitleItem] = []
    pool = [*list(_TRENDING_SWR_POOL.get("items") or []), *list(_SEARCH_MEMORY.values())]  # type: ignore[arg-type]
    for it in pool:
        if not isinstance(it, TitleItem):
            continue
        probe = normalize_text(f"{it.title_fa or ''} {it.title_en or ''}")
        matched = q_norm in probe or (tokens and all(tok in probe for tok in tokens))
        if not matched:
            continue
        key = _dedupe_title_key(it)
        if key in seen:
            continue
        seen.add(key)
        hits.append(it)
        if len(hits) >= max(1, int(limit)):
            break
    return hits


def parse_cinemeta_catalog(payload: object, *, kind: str) -> list[TitleItem]:
    """Parse the public, keyless catalog; every displayed title comes from an actual feed."""
    if not isinstance(payload, dict):
        return []
    items = []
    for row in payload.get("metas", []):
        imdb = str(row.get("imdb_id") or row.get("id") or "")
        title = str(row.get("name") or "").strip()
        if not title or not _IMDB_ID_RE.fullmatch(imdb):
            continue
        items.append(TitleItem(
            slug=make_slug(imdb_id=imdb), imdb_id=imdb, title_en=title, title_fa=title,
            kind=kind, year=str(row.get("releaseInfo") or row.get("year") or ""),
            genres=translate_genres_fa(row.get("genres") or []),
            poster_url=str(row.get("poster") or ""), plot_en=str(row.get("description") or ""),
            imdb_rating=str(row.get("imdbRating") or ""),
            runtime_minutes=_runtime(row.get('runtime')),
            status=_release_status(row.get('status')),
        ))
    return items


async def _build_fresh_trending_pool(*, race_deadline_s: float = 2.6) -> list[TitleItem]:
    """Build a rich, strictly deduplicated multi-tab trending pool (Movies + Series + Anime).

    Every request is hard-bounded by the caller's deadline; background warming uses a wider
    budget (still capped at 3s per request) so slow portals never delay a live user click.
    """
    page_timeout_s = min(6.0 if _BACKGROUND_FETCH.get() else 3.0, max(1.2, float(race_deadline_s) - 0.2))
    json_timeout_s = min(2.6, max(1.0, float(race_deadline_s) - 0.4))
    mirrors = get_persian_mirrors()
    listing_urls: list[tuple[str, str]] = []
    listing_slots = asyncio.Semaphore(4)
    for m in mirrors:
        low = m.lower()
        base = m.rstrip("/")
        if any(p in low for p in ("zarinfilm", "zarfilm", "digimoviez", "aniplus", "uptvs", "film2movie")):
            listing_urls.append((base, base))
            if "zarfilm" in low:
                listing_urls.append((f"{base}/page/2/", base))
                listing_urls.append((f"{base}/series/", base))
            elif "digimoviez" in low:
                listing_urls.append((f"{base}/page/2/", base))
                listing_urls.append((f"{base}/serie/", base))
            elif "aniplus" in low:
                listing_urls.append((f"{base}/?page=2", base))
            elif "uptvs" in low:
                listing_urls.append((f"{base}/page/2", base))

    async def _scrape_listing(fetch_url: str, base_url: str) -> list[TitleItem]:
        async with listing_slots:
            page = await _fetch_html(fetch_url, timeout_s=page_timeout_s)
        if not page:
            return []
        hits = await _parse_html(parse_persian_search_results_html, page, base_url)
        return parse_portal_latest_to_titles(hits, limit=18)

    async def _tvmaze_feed() -> list[TitleItem]:
        sched_res = await _fetch_json("https://api.tvmaze.com/schedule", timeout_s=json_timeout_s)
        sched_data = sched_res if isinstance(sched_res, list) else []
        return parse_tvmaze_popular([], sched_data, limit=80)

    async def _tvmaze_anime_feed() -> list[TitleItem]:
        batches = await _race_results({
            "season": _fetch_json("https://api.jikan.moe/v4/seasons/now", params={"limit": 25}, timeout_s=json_timeout_s),
            "streaming": _fetch_json("https://api.tvmaze.com/schedule/web", timeout_s=json_timeout_s),
        }, timeout=json_timeout_s)
        anime = parse_jikan_anime(batches.get("season"))
        current_shows = parse_tvmaze_popular([], batches.get("streaming") or [], limit=200)
        return [*anime, *(item for item in current_shows if item.kind == "انیمه")]

    async def _catalog(media_type: str, kind: str) -> list[TitleItem]:
        payload = await _fetch_json(f"https://v3-cinemeta.strem.io/catalog/{media_type}/top.json", timeout_s=json_timeout_s)
        return parse_cinemeta_catalog(payload, kind=kind)

    tasks = [asyncio.create_task(fetch_kitsu_anime())]
    tasks.extend(asyncio.create_task(_scrape_listing(u, b)) for u, b in listing_urls[:12])
    tasks.append(asyncio.create_task(_tvmaze_feed()))
    tasks.append(asyncio.create_task(_tvmaze_anime_feed()))
    tasks.append(asyncio.create_task(_catalog("movie", "فیلم")))
    tasks.append(asyncio.create_task(_catalog("series", "سریال")))

    try:
        done, pending = await asyncio.wait(tasks, timeout=min(8.0, max(0.1, float(race_deadline_s))))
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    merged_map: dict[str, TitleItem] = {}
    alias_to_primary: dict[str, str] = {}
    order: list[str] = []

    def _add_trend(it: TitleItem) -> None:
        primary_k = _dedupe_title_key(it)
        en_alias = f"en:{re.sub(r'[^a-z0-9]+', '', (it.title_en or '').lower())}:{it.year[:4]}" if it.title_en else ""
        fa_alias = f"fa:{''.join(normalize_text(it.title_fa).split())}:{it.year[:4]}" if has_persian(it.title_fa) else ""

        existing_k = None
        for cand_k in (primary_k, en_alias, fa_alias):
            if cand_k and cand_k in merged_map:
                existing_k = cand_k
                break
            if cand_k and cand_k in alias_to_primary:
                existing_k = alias_to_primary[cand_k]
                break

        if existing_k is not None:
            merged_map[existing_k] = _merge_title_items(merged_map[existing_k], it)
            for a_k in (primary_k, en_alias, fa_alias):
                if a_k:
                    alias_to_primary[a_k] = existing_k
        else:
            merged_map[primary_k] = it
            order.append(primary_k)
            for a_k in (primary_k, en_alias, fa_alias):
                if a_k:
                    alias_to_primary[a_k] = primary_k

    buckets: list[list[TitleItem]] = []
    for d_task in tasks:
        if d_task not in done:
            continue
        try:
            res = d_task.result()
            if isinstance(res, list) and res:
                buckets.append(res)
        except Exception as exc:
            report = log.debug if _BACKGROUND_FETCH.get() else log.warning
            report("Movie trending provider failed: %s", exc)

    max_len = max((len(b) for b in buckets), default=0)
    for idx in range(max_len):
        for b in buckets:
            if idx < len(b):
                _add_trend(b[idx])

    return [merged_map[k] for k in order]


def _merge_trending_pools(
    fresh: list[TitleItem], existing: list[TitleItem], *, cap: int = 240
) -> list[TitleItem]:
    """Merge fresh + previously warmed real titles so a partial portal timeout never shrinks Trending."""
    merged: dict[str, TitleItem] = {}
    order: list[str] = []

    def _add(it: TitleItem) -> None:
        key = _dedupe_title_key(it)
        if key in merged:
            merged[key] = _merge_title_items(merged[key], it)
            return
        merged[key] = it
        order.append(key)

    for it in fresh:
        _add(it)
    for it in existing:
        _add(it)
    return [merged[k] for k in order[:cap]]


async def warm_trending_once(*, race_deadline_s: float = 3.0, background: bool = False) -> int:
    """Refresh the Stale-While-Revalidate trending snapshot atomically and return item count."""
    token = _BACKGROUND_FETCH.set(background)
    try:
        pool = await _build_fresh_trending_pool(race_deadline_s=race_deadline_s)
    finally:
        _BACKGROUND_FETCH.reset(token)
    if pool:
        previous = _TRENDING_SWR_POOL.get("items")
        prev_list = list(previous) if isinstance(previous, list) else []
        pool = _merge_trending_pools(pool, prev_list)
        _TRENDING_SWR_POOL["items"] = pool
        _TRENDING_SWR_POOL["updated_at"] = time.monotonic()
        _remember_titles(pool)
        pool_key = f"trending:pool:{','.join(get_persian_mirrors()[:6])}"
        _ttl_cache_set(pool_key, pool, ttl_s=900.0)
    return len(pool)


def _trigger_background_trending_refresh() -> None:
    global _TRENDING_REFRESH_TASK
    if _TRENDING_REFRESH_TASK is not None and not _TRENDING_REFRESH_TASK.done():
        return
    try:
        loop = asyncio.get_running_loop()
        _TRENDING_REFRESH_TASK = loop.create_task(warm_trending_once(race_deadline_s=8.0, background=True))
    except RuntimeError:
        pass


async def trending_warmer_loop(*, interval_s: float = 900.0) -> None:
    """Background task started by `main.py` so Trending opens in `< 0.05s` from the very first user click."""
    await asyncio.sleep(10.0)
    while True:
        try:
            count = await warm_trending_once(race_deadline_s=8.0, background=True)
            log.debug("Movies SWR trending pool refreshed (%d unique titles)", count)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Movies trending warmer hiccup: %s", exc)
        await asyncio.sleep(max(120.0, float(interval_s)))


def _discovery_pool(live: list[TitleItem]) -> list[TitleItem]:
    """Supplement the live snapshot without persisting fallback entries as live trends."""
    from .catalog import balanced_titles, curated_titles

    curated = curated_titles()
    merged = _merge_trending_pools(live, curated, cap=len(live) + len(curated))
    return balanced_titles(merged)


def supplement_title_hits(hits: list[TitleItem], title: str) -> list[TitleItem]:
    """Keep search rank while filling missing metadata before applying strict filters."""
    from .catalog import curated_titles

    term = normalize_text(title)
    if not term:
        return hits
    picks = [it for it in curated_titles() if term in normalize_text(it.title_en)
             or term in normalize_text(it.title_fa)]
    return _merge_trending_pools(hits, picks, cap=len(hits) + len(picks))


async def fetch_trending_page(
    *,
    kind: str | None = None,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    censorship: str | None = None,
    page: int = 1,
    per_page: int = 8,
    force_refresh: bool = False,
    min_rating: int | None = None,
    anime_attr: str | None = None,
    runtime: str | None = None,
    status: str | None = None,
) -> tuple[list[TitleItem], int]:
    """Return `(page_items, total_matching)` from the fresh deduplicated SWR trending pool (`< 0.05s` warm)."""
    pool_key = f"trending:pool:{','.join(get_persian_mirrors()[:6])}"
    now = time.monotonic()
    swr_items = _TRENDING_SWR_POOL.get("items")
    swr_age = now - float(_TRENDING_SWR_POOL.get("updated_at") or 0.0)  # type: ignore[arg-type]

    if isinstance(swr_items, list) and swr_items:
        pool = list(swr_items)
        if force_refresh or swr_age > 900.0:
            _trigger_background_trending_refresh()
    else:
        cached = _ttl_cache_get(pool_key)
        if isinstance(cached, list) and cached:
            pool = list(cached)
        else:
            pool = await _build_fresh_trending_pool(race_deadline_s=1.45)
            if pool:
                _TRENDING_SWR_POOL["items"] = pool
                _TRENDING_SWR_POOL["updated_at"] = now
                _ttl_cache_set(pool_key, pool, ttl_s=900.0)
            else:
                _trigger_background_trending_refresh()

    filtered = filter_titles(
        _discovery_pool(pool),
        genre=genre,
        min_year=min_year,
        year_spec=year_spec,
        kind=kind,
        censorship=censorship,
        include_unknown_versions=True,
        min_rating=min_rating,
        anime_attr=anime_attr,
        runtime=runtime,
        status=status,
    )
    eff_per_page = max(1, int(per_page))
    total = len(filtered)
    eff_page = max(1, int(page))
    start = (eff_page - 1) * eff_per_page
    return filtered[start : start + eff_per_page], total


async def fetch_trending_titles(
    *,
    kind: str | None = None,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    censorship: str | None = None,
    limit: int = 10,
    offset: int = 0,
) -> list[TitleItem]:
    """Backwards-compatible wrapper over `fetch_trending_page` returning real deduplicated trending titles."""
    items, _total = await fetch_trending_page(
        kind=kind,
        genre=genre,
        min_year=min_year,
        year_spec=year_spec,
        censorship=censorship,
        page=1,
        per_page=max(1, int(offset) + int(limit)),
    )
    return items[max(0, int(offset)) : max(0, int(offset)) + max(1, int(limit))]


async def fetch_iranian_titles() -> list[TitleItem]:
    """Use actual Iranian categories instead of guessing nationality from Persian lettering."""
    key = "iranian:public-categories:v1"
    cached = _ttl_cache_get(key)
    if isinstance(cached, list):
        return list(cached)
    urls = ("https://www.uptvs.com/category/irani", "https://www.doostihaa.com/topics/iranian-movies",
            "https://www.doostihaa.com/topics/multimedia/iranian-series")
    async def one(url):
        page = await _fetch_html(url, timeout_s=4)
        hits = await _parse_html(parse_persian_search_results_html, page, url) if page else []
        return parse_portal_latest_to_titles(hits, limit=24)
    batches = await _race_results({url: one(url) for url in urls}, timeout=4.5)
    unique = {}
    for batch in batches.values():
        for item in batch:
            if _is_iranian_title(item):
                unique.setdefault(_dedupe_title_key(item), item)
    items = list(unique.values())
    if items:
        _remember_titles(items)
        _ttl_cache_set(key, items, ttl_s=300)
    return items


async def query_filtered_titles(
    *,
    kind: str | None = None,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    censorship: str | None = None,
    page: int = 1,
    per_page: int = 8,
) -> tuple[list[TitleItem], int]:
    """Combined 4-way multi-filter (`Type + Genre + Year + Censorship`) augmenting SWR pool with live portal hits when needed."""
    if normalize_text(genre or "") in ("iranian", "irani", "ایرانی"):
        items = filter_titles(await fetch_iranian_titles(), kind=kind, genre="iranian", min_year=min_year,
                              year_spec=year_spec, censorship=censorship)
        start = (max(1, page) - 1) * max(1, per_page)
        return items[start:start + max(1, per_page)], len(items)
    page_items, total = await fetch_trending_page(
        kind=kind,
        genre=genre,
        min_year=min_year,
        year_spec=year_spec,
        censorship=censorship,
        page=page,
        per_page=per_page,
    )
    if total >= 6 or not (genre or year_spec or min_year):
        return page_items, total

    # Augment sparse specific filter combinations with a fast live portal search!
    q_parts: list[str] = []
    if kind in ("فیلم", "سریال", "انیمه"):
        q_parts.append(kind)
    if genre and genre != "all":
        q_parts.append(_GENRE_CODE_TO_FA.get(genre, genre))
    if year_spec and year_spec.startswith("e") and year_spec[1:].isdigit():
        q_parts.append(year_spec[1:])
    elif min_year:
        q_parts.append(str(min_year))
    live_q = " ".join(q_parts).strip()
    if not live_q:
        return page_items, total

    prefer_anime = kind == "انیمه" or genre == "anime"
    mirror_hits = await search_persian_mirrors(
        live_q,
        max_mirrors=6,
        prefer_anime=prefer_anime,
        censorship=censorship or "",
        race_deadline_s=1.2,
    )
    extra_titles = parse_portal_latest_to_titles(mirror_hits, limit=20)

    base_all, _ = await fetch_trending_page(
        kind=kind,
        genre=genre,
        min_year=min_year,
        year_spec=year_spec,
        censorship=censorship,
        page=1,
        per_page=200,
    )
    seen_keys = {_dedupe_title_key(x) for x in base_all}
    combined = list(base_all)
    for et in filter_titles(extra_titles, genre=genre, min_year=min_year, year_spec=year_spec, kind=kind, censorship=censorship):
        dk = _dedupe_title_key(et)
        if dk not in seen_keys:
            seen_keys.add(dk)
            combined.append(et)

    eff_per = max(1, int(per_page))
    eff_p = max(1, int(page))
    start = (eff_p - 1) * eff_per
    return combined[start : start + eff_per], len(combined)


async def _translate_to_fa(text: str) -> str:
    clean = (text or "").strip()
    if not clean:
        return ""
    if has_persian(clean):
        return clean
    try:
        from modules.translator.service import translate_text

        translated = await asyncio.wait_for(translate_text(clean[:600], "fa", use_cache=True), timeout=9.0)
        return (translated or "").strip()
    except Exception as exc:
        log.debug("movies plot fa translate fallback failed: %s", exc)
        return ""


async def _translate_query_to_en(query: str) -> str:
    clean = (query or "").strip()
    if not clean or not has_persian(clean):
        return clean
    try:
        from modules.translator.service import translate_text

        translated = await asyncio.wait_for(translate_text(clean[:100], "en", use_cache=True), timeout=7.0)
        return (translated or "").strip()
    except Exception:
        return ""


def _merge_title_items(primary: TitleItem, secondary: TitleItem) -> TitleItem:
    """Merge metadata from two sources (e.g. IMDb + TVMaze) keeping the richest non-empty fields."""
    if not _matches_title(primary, {"title_en": secondary.title_en, "title_fa": secondary.title_fa,
                                    "imdb_id": secondary.imdb_id, "year": secondary.year,
                                    "kind": secondary.kind, "seasons": secondary.seasons}):
        return primary
    slug = primary.slug if primary.slug.startswith("tt_") else (secondary.slug if secondary.slug.startswith("tt_") else primary.slug)
    seasons = primary.seasons or secondary.seasons
    kind = primary.kind
    if secondary.kind == "انیمه" or primary.kind == "انیمه":
        kind = "انیمه"
    elif seasons and kind == "فیلم":
        kind = "سریال"
    elif secondary.kind == "سریال" and kind == "فیلم" and not primary.seasons:
        kind = "سریال"
    title_fa = primary.title_fa if has_persian(primary.title_fa) else (secondary.title_fa if has_persian(secondary.title_fa) else primary.title_fa or secondary.title_fa)
    return TitleItem(
        slug=slug,
        title_en=primary.title_en or secondary.title_en,
        title_fa=title_fa or primary.title_en or secondary.title_en,
        kind=kind,
        year=primary.year or secondary.year,
        imdb_id=primary.imdb_id or secondary.imdb_id,
        imdb_rating=primary.imdb_rating or secondary.imdb_rating,
        genres=primary.genres or secondary.genres,
        poster_url=primary.poster_url or secondary.poster_url,
        plot_fa=primary.plot_fa or secondary.plot_fa,
        seasons=seasons,
        sources=tuple(sort_sources([*primary.sources, *secondary.sources])),
        plot_en=primary.plot_en or secondary.plot_en,
        tvmaze_id=primary.tvmaze_id or secondary.tvmaze_id,
        runtime_minutes=primary.runtime_minutes or secondary.runtime_minutes,
        status=primary.status or secondary.status,
    )


async def search_titles(
    query: str,
    *,
    limit: int = 6,
    censorship: str = "",
) -> list[TitleItem]:
    """Pro Search supporting Persian, English, Finglish, and combined filter queries in `< 1–2s`."""
    raw_q = re.sub(r"\s+", " ", (query or "").strip())[:100]
    if not raw_q:
        return []

    plan = parse_pro_search_query(raw_q)
    eff_cens = plan.censorship or censorship or ""

    # Pure combined filter query (e.g. "فیلم اکشن 2024 بدون سانسور" or "anime tarsnak")
    if plan.is_pure_filter:
        result = await _race_results({"filtered": query_filtered_titles(
            kind=plan.kind,
            genre=plan.genre,
            year_spec=plan.year_spec,
            censorship=eff_cens or None,
            page=1,
            per_page=max(1, int(limit)),
        )}, timeout=4.7 if plan.genre == "iranian" else 1.7)
        if 'filtered' in result:
            filtered_hits, _ = result['filtered']
        else:
            filtered_hits = filter_titles(
                _discovery_pool(list(_TRENDING_SWR_POOL.get('items') or [])),
                kind=plan.kind, genre=plan.genre, year_spec=plan.year_spec,
                censorship=eff_cens or None, include_unknown_versions=True)
        return filtered_hits[:limit]

    search_cache_key = f"prosearch:{normalize_text(raw_q)}:{eff_cens}:{limit}"
    cached_hits = _ttl_cache_get(search_cache_key)
    if isinstance(cached_hits, list) and cached_hits:
        return list(cached_hits)[:limit]

    # Instant real-data lookup first (warm trending + previously seen titles) so even a slow live
    # provider never leaves the user with an empty screen.
    core_q = plan.resolved_en or plan.title_query or raw_q
    local_hits = _local_search_matches(core_q, limit=limit * 3)
    if local_hits:
        local_hits = filter_titles(local_hits, kind=plan.kind, genre=plan.genre, year_spec=plan.year_spec)
        if eff_cens:
            local_hits = [item for item in local_hits if not available_censorship_modes(item.sources)
                          or eff_cens in available_censorship_modes(item.sources)]
        if local_hits:
            return local_hits[:limit]
    en_query = core_q
    if has_persian(core_q) and re.search(r"[a-zA-Z]{3}", core_q):
        en_query = " ".join(re.findall(r"[A-Za-z][A-Za-z0-9'\-]*", core_q))
    wiki_fa_title = ""
    wiki_fa_plot = ""

    is_anime_query = (
        plan.kind == "انیمه"
        or plan.genre == "anime"
        or any(
            k in f"{raw_q.lower()} {en_query.lower()}"
            for k in ("anime", "انیمه", "انیمیشن", "animation", "naruto", "one piece", "attack on titan", "jujutsu", "demon slayer", "bleach")
        )
    )

    loop = asyncio.get_running_loop()
    is_persian_query = has_persian(en_query)
    overall_budget_s = 3.6 if is_persian_query else 1.65
    deadline = loop.time() + overall_budget_s

    # Fire Persian mirror search IMMEDIATELY in parallel with Persian->English resolution so Wikipedia never stalls mirrors!
    mirror_task = asyncio.create_task(
        search_persian_mirrors(
            core_q,
            max_mirrors=9,
            prefer_anime=is_anime_query,
            censorship=eff_cens,
            race_deadline_s=3.3 if is_persian_query else 1.5,
        )
    )

    if is_persian_query:
        # Resolve the RAW user text (keeps ZWNJ) so Wikipedia's Persian page lookup succeeds.
        # Langlink-only call is much lighter than full extracts and fits the live search budget;
        # the full Persian plot is fetched lazily when the user opens the title card.
        try:
            resolution = await _race_results({
                "wiki": fetch_wikipedia_fa_langlink(core_q),
                "translation": _translate_query_to_en(core_q),
            }, timeout=0.55, grace=0.04)
        except BaseException:
            mirror_task.cancel()
            await asyncio.gather(mirror_task, return_exceptions=True)
            raise
        if isinstance(resolution.get("wiki"), tuple):
            wiki_fa_title, wiki_en = resolution["wiki"]
            if wiki_en:
                en_query = wiki_en
        translated = resolution.get("translation")
        if en_query == core_q and isinstance(translated, str) and translated and not has_persian(translated):
            en_query = translated

    meta_tasks: dict[str, asyncio.Task] = {
        "imdb": asyncio.create_task(fetch_imdb_suggestions(en_query)),
        "tvm": asyncio.create_task(fetch_tvmaze_search(en_query)),
        "mirrors": mirror_task,
    }
    if is_anime_query:
        meta_tasks["kitsu"] = asyncio.create_task(fetch_kitsu_anime(en_query))
    if is_anime_query and not is_host_on_cooldown("https://api.jikan.moe/v4/anime"):
        meta_tasks["jikan"] = asyncio.create_task(fetch_jikan_anime(en_query))

    budgets = {"imdb": 1.2, "tvm": 1.5, "kitsu": 2.0, "jikan": 2.6, "mirrors": 3.4}
    remaining = max(0.01, deadline - loop.time())
    batches = await asyncio.gather(*(asyncio.wait_for(task, min(remaining, budgets[name]))
                                     for name, task in meta_tasks.items()), return_exceptions=True)
    completed_meta = dict(zip(meta_tasks, batches))

    def _task_list(name: str) -> list:
        result = completed_meta.get(name)
        return result if isinstance(result, list) else []

    imdb_list: list[TitleItem] = _task_list("imdb")
    tvm_list: list[TitleItem] = _task_list("tvm")
    mirror_list: list[dict] = _task_list("mirrors")
    jikan_list: list[TitleItem] = _task_list("jikan")
    kitsu_list: list[TitleItem] = _task_list("kitsu")

    merged_by_key: dict[str, TitleItem] = {}
    order: list[str] = []

    def _add(it: TitleItem) -> None:
        key = it.imdb_id.lower() if it.imdb_id else f"t:{normalize_text(it.title_en or it.title_fa)}:{it.year[:4]}"
        if key not in merged_by_key and it.title_en:
            nt = normalize_text(it.title_en)
            for ex_k, ex_v in merged_by_key.items():
                if normalize_text(ex_v.title_en) == nt and _matches_title(ex_v, {
                    "title_en": it.title_en, "imdb_id": it.imdb_id, "year": it.year,
                }):
                    key = ex_k
                    break
        if key in merged_by_key:
            merged_by_key[key] = _merge_title_items(merged_by_key[key], it)
        else:
            merged_by_key[key] = it
            order.append(key)

    for it in imdb_list:
        _add(it)
    for it in tvm_list:
        _add(it)
    for it in kitsu_list:
        _add(it)
    for it in jikan_list:
        _add(it)

    items = [merged_by_key[k] for k in order]

    if mirror_list and items:
        for idx, it in enumerate(items[: max(limit, 10)]):
            matched_mirrors: list[dict] = []
            seen_hosts: set[str] = set()
            for mh in mirror_list:
                if _matches_title(it, mh):
                    m_host = str(mh.get("mirror") or "")
                    if m_host not in seen_hosts:
                        seen_hosts.add(m_host)
                        matched_mirrors.append(mh)
            if matched_mirrors:
                hint_sources = [
                    MediaSource(
                        url="",
                        quality="",
                        audio_tag=mh.get("audio_tag") or AUDIO_ORIG,
                        mirror=mh.get("mirror") or "",
                        page_url=mh.get("url") or "",
                        label=mh.get("title") or "",
                        censorship=mh.get("censorship") or portal_censorship(mh.get("mirror") or mh.get("url") or ""),
                    )
                    for mh in matched_mirrors[:6]
                ]
                best_fa = ""
                best_genres = it.genres
                best_plot = it.plot_fa
                best_year = it.year
                best_rating = it.imdb_rating
                best_poster = it.poster_url
                for mh in matched_mirrors:
                    if not best_fa and mh.get("title_fa") and has_persian(str(mh.get("title_fa"))):
                        best_fa = str(mh["title_fa"])
                    if not best_genres and mh.get("genres"):
                        best_genres = str(mh["genres"])
                    if not best_plot and mh.get("plot_fa"):
                        best_plot = str(mh["plot_fa"])
                    if not best_year and mh.get("year"):
                        best_year = str(mh["year"])
                    if not best_rating and mh.get("imdb_rating"):
                        best_rating = str(mh["imdb_rating"])
                    if not best_poster and mh.get("poster_url"):
                        best_poster = str(mh["poster_url"])

                eff_fa = it.title_fa
                if not has_persian(eff_fa):
                    eff_fa = best_fa or (wiki_fa_title if idx == 0 and wiki_fa_title else eff_fa)
                if idx == 0 and wiki_fa_plot and not best_plot:
                    best_plot = wiki_fa_plot

                items[idx] = TitleItem(
                    slug=it.slug,
                    title_en=it.title_en,
                    title_fa=eff_fa,
                    kind=it.kind,
                    year=best_year,
                    imdb_id=it.imdb_id,
                    imdb_rating=best_rating,
                    genres=best_genres,
                    poster_url=best_poster,
                    plot_fa=best_plot,
                    seasons=it.seasons,
                    sources=tuple(sort_sources([*it.sources, *hint_sources])),
                    plot_en=it.plot_en,
                    tvmaze_id=it.tvmaze_id,
                )
    elif items and wiki_fa_title and not has_persian(items[0].title_fa):
        top = items[0]
        items[0] = TitleItem(
            slug=top.slug,
            title_en=top.title_en,
            title_fa=wiki_fa_title,
            kind=top.kind,
            year=top.year,
            imdb_id=top.imdb_id,
            imdb_rating=top.imdb_rating,
            genres=top.genres,
            poster_url=top.poster_url,
            plot_fa=top.plot_fa or wiki_fa_plot,
            seasons=top.seasons,
            sources=top.sources,
            plot_en=top.plot_en,
            tvmaze_id=top.tvmaze_id,
        )

    if not items and mirror_list:
        items = parse_portal_latest_to_titles(mirror_list, limit=max(limit, 10))

    # Persian query resolved by Wikipedia but every live provider missed the time window:
    # return that real title (no synthetic data) so the user never stares at an empty screen;
    # opening it lazily enriches plot + portal sources.
    if not items and is_persian_query and wiki_fa_title:
        fallback_en = en_query if en_query and not has_persian(en_query) else ""
        items = [
            TitleItem(
                slug=make_slug(imdb_id="", title_en=fallback_en, title_fa=wiki_fa_title, year=""),
                title_en=fallback_en,
                title_fa=wiki_fa_title,
                kind=plan.kind or ("انیمه" if is_anime_query else "فیلم"),
                year="",
                sources=(),
            )
        ]

    # Apply inline combined filters if the user typed e.g. "Batman 2022" or "سریال Dark"
    if items and (plan.kind or plan.genre or plan.year_spec):
        narrowed = filter_titles(
            items,
            kind=plan.kind,
            genre=plan.genre,
            year_spec=plan.year_spec,
        )
        items = narrowed

    # Rank items matching user's preferred censorship mode first (without hiding famous titles awaiting enrichment)
    if eff_cens in (CENSORSHIP_UNCENSORED, CENSORSHIP_CENSORED):
        items = [x for x in items if not available_censorship_modes(x.sources)
                 or eff_cens in available_censorship_modes(x.sources)]

    # Prepend instant real-data matches so slow live providers never hide known results.
    if local_hits:
        existing_keys = {_dedupe_title_key(x) for x in items}
        items = [x for x in local_hits if _dedupe_title_key(x) not in existing_keys] + items

    final_items = items[:limit]
    if not final_items:
        matches = supplement_title_hits([], core_q)
        final_items = filter_titles(matches, kind=plan.kind, genre=plan.genre, year_spec=plan.year_spec,
                                    censorship=eff_cens, include_unknown_versions=True)[:limit]
    if final_items:
        _remember_titles(final_items)
        _ttl_cache_set(search_cache_key, final_items, ttl_s=300.0)
    return final_items


def _is_media_header(head: bytes) -> bool:
    return bool(
        head.startswith((b"\x1aE\xdf\xa3", b"FLV", b"\x00\x00\x01\xba"))
        or head[4:8] in (b"ftyp", b"styp", b"moov", b"mdat", b"wide", b"free")
        or (head.startswith(b"RIFF") and head[8:12] == b"AVI ")
    )


def _media_mime(value: str) -> bool:
    mime = value.partition(';')[0].strip().lower()
    return mime.startswith('video/') or mime in {'application/octet-stream', 'application/x-matroska', 'application/mp4'}


async def verify_media_source(source: MediaSource, *, timeout_s: float = 4.0, fresh: bool = False) -> MediaSource | None:
    """Read 32 real media bytes and an exact HTTP size; never trust a portal's size label.

    Redirects are checked before following, TLS stays verified, and even servers ignoring
    Range cannot cause an entire large movie to be buffered by this probe.
    """
    cache_key = f"verified_media:v2:{source.title_key}:{source.season}:{source.episode}:{source.page_url}:{source.url}"
    cached = _ttl_cache_get(cache_key)
    if not fresh and isinstance(cached, int):
        return _with_verified_size(source, cached) if cached else None

    async def probe() -> int:
        url = source.url
        headers = {"User-Agent": BROWSER_USER_AGENT, "Range": "bytes=0-511", "Accept-Encoding": "identity"}
        if source.page_url and is_public_http_url(source.page_url, require_tld=True):
            headers["Referer"] = source.page_url
        for _ in range(7):
            if not await asyncio.to_thread(is_public_http_url, url, require_tld=True, resolve_dns=True):
                raise ValueError("Movie download did not resolve exclusively to public addresses")
            async with http_session(url, settings.proxy_url, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=timeout_s, connect=min(2.5, timeout_s))) as (session, proxy):
                async with session.get(url, proxy=proxy, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location")
                        if not location:
                            raise ValueError("Movie redirect has no Location")
                        url = urljoin(url, location)
                        continue
                    if response.status not in (200, 206):
                        raise ValueError(f"Movie binary probe HTTP {response.status}")
                    ctype = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                    if not _media_mime(ctype):
                        raise ValueError(f"Movie source is not binary media: {ctype}")
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise ValueError("Encoded movie response has no exact decoded size")
                    head = await response.content.readexactly(32)
                    if not _is_media_header(head):
                        raise ValueError("Movie source has no supported media file signature")
                    if response.status == 206:
                        match = re.fullmatch(r"bytes 0-\d+/(\d+)", response.headers.get("Content-Range", ""))
                        size = int(match.group(1)) if match else 0
                    else:
                        size = int(response.headers.get("Content-Length") or 0)
                    if size < len(head):
                        raise ValueError("Movie source did not provide an exact full file size")
                    return size
        raise ValueError("Movie download exceeded six redirects")

    try:
        size = await asyncio.wait_for(probe(), timeout=timeout_s)
    except Exception as exc:
        _record_provider_failure(source.url, f"{type(exc).__name__}: {exc}")
        _ttl_cache_set(cache_key, 0, ttl_s=30)
        return None
    _ttl_cache_set(cache_key, size, ttl_s=90)
    return _with_verified_size(source, size)


def _with_verified_size(source: MediaSource, size: int) -> MediaSource:
    label = format_approx_size(size)
    return replace(source, size_bytes=size, size_label=label,
                   label=" · ".join(part for part in (source.quality, source.audio_tag, label) if part))


async def resolve_delivery_fallback(
    item: TitleItem, selected: MediaSource, *, max_bytes: int,
) -> tuple[MediaSource | None, str]:
    """Offer one verified smaller release, preserving episode, censorship and audio.

    If no 480p/720p release fits, return the selected verified direct file. The
    caller must explicitly offer the changed quality before starting a transfer.
    """
    candidates = [s for s in sort_sources(item.sources)
                  if s.url != selected.url and s.is_direct_media and s.quality in ("480p", "720p")
                  and (s.season, s.episode) == (selected.season, selected.episode)
                  and s.effective_censorship == selected.effective_censorship
                  and s.audio_tag == selected.audio_tag]
    # Prefer 720p when it fits; page size estimates never exclude a potential smaller file.
    candidates.sort(key=lambda s: s.quality != "720p")
    semaphore = asyncio.Semaphore(3)

    async def verify(source):
        async with semaphore:
            return await verify_media_source(source, timeout_s=3.0)

    jobs = {str(index): verify(s) for index, s in enumerate([selected, *candidates[:8]])}
    verified = await _race_results(jobs, timeout=9.5)
    for index in range(len(jobs)):
        source = verified.get(str(index))
        if source is not None and 0 < source.size_bytes <= max_bytes:
            return source, "smaller"
    selected_verified = verified.get("0")
    if selected_verified is not None:
        return selected_verified, "direct"
    return None, "unavailable"


async def probe_media_size(url: str, *, referer: str = "", timeout_s: float = 3.5) -> tuple[str, int]:
    """Quick TTL-cached HEAD probe returning `(approx_size_label, content_length_bytes)`."""
    if not is_public_http_url(url, require_tld=True):
        return "", 0
    cache_key = f"headsize:{url}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, tuple) and len(cached) == 2:
        return str(cached[0]), int(cached[1])

    headers = {"User-Agent": BROWSER_USER_AGENT}
    if referer and is_public_http_url(referer, require_tld=True):
        headers["Referer"] = referer
    timeout = aiohttp.ClientTimeout(total=timeout_s, connect=min(2.5, timeout_s))
    try:
        async with http_session(url, settings.proxy_url, headers=headers, timeout=timeout) as (sess, proxy):
            async with sess.head(url, proxy=proxy, allow_redirects=True) as resp:
                if resp.status == 200:
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "text/html" not in ctype and "application/xhtml" not in ctype:
                        clen = int(resp.headers.get("Content-Length") or 0)
                        if clen > 0:
                            lbl = format_approx_size(clen)
                            _ttl_cache_set(cache_key, (lbl, clen), ttl_s=900.0)
                            return lbl, clen
    except Exception as exc:
        log.debug("movies HEAD size probe failed (%s): %s", url, exc)
    _ttl_cache_set(cache_key, ("", 0), ttl_s=180.0)
    return "", 0


async def hydrate_source_sizes(sources: list[MediaSource], *, max_probes: int = 3) -> list[MediaSource]:
    """Fill missing approximate file sizes on top direct media sources via concurrent HEAD Content-Length probes."""
    if not sources:
        return []
    out = list(sources)
    probe_indices = [
        idx
        for idx, s in enumerate(out)
        if s.is_direct_media and not s.size_label and not s.size_bytes
    ][:max_probes]
    if not probe_indices:
        return out

    results = await asyncio.gather(
        *(probe_media_size(out[i].url, referer=out[i].page_url) for i in probe_indices),
        return_exceptions=True,
    )
    for idx, res in zip(probe_indices, results):
        if isinstance(res, tuple) and len(res) == 2:
            lbl, sz = res
            if lbl or sz > 0:
                s = out[idx]
                eff_lbl = lbl or format_approx_size(sz)
                lbl_parts = [p for p in (s.quality, s.audio_tag, eff_lbl) if p]
                out[idx] = MediaSource(
                    url=s.url,
                    quality=s.quality,
                    audio_tag=s.audio_tag,
                    season=s.season,
                    episode=s.episode,
                    size_label=eff_lbl,
                    size_bytes=sz,
                    mirror=s.mirror,
                    page_url=s.page_url,
                    label=" · ".join(lbl_parts),
                    censorship=s.effective_censorship,
                    title_key=s.title_key,
                )
    return out


async def enrich_title(item: TitleItem, *, censorship: str = "", include_sizes: bool = False) -> TitleItem:
    """Enrich metadata with bounded Wikipedia calls and the active Persian portals."""
    seasons = item.seasons
    imdb_rating = item.imdb_rating
    genres = item.genres
    plot_fa = item.plot_fa
    plot_en = item.plot_en
    title_fa = item.title_fa
    title_en = item.title_en
    poster_url = item.poster_url
    imdb_id = item.imdb_id
    kind = item.kind
    sources = [s for s in item.sources if _source_matches_title(s, item) and download_source_enabled(s)]
    deadline = asyncio.get_running_loop().time() + 8.0
    is_anime = (
        kind == "انیمه"
        or "انیمه" in (genres or "")
        or "انیمیشن" in (genres or "")
    )

    tasks: dict[str, asyncio.Task] = {}

    if (kind in ("سریال", "انیمه") or item.tvmaze_id) and not seasons:
        tasks["tvmaze"] = asyncio.create_task(
            fetch_tvmaze_seasons(tvmaze_id=item.tvmaze_id, imdb_id=imdb_id, title_en=title_en)
        )

    if not plot_fa or not has_persian(title_fa):
        wiki_q = title_fa if has_persian(title_fa) else (title_en or title_fa)
        if wiki_q:
            tasks["wiki"] = asyncio.create_task(fetch_wikipedia_fa(wiki_q))

    has_direct = any(s.is_direct_media for s in filter_sources_by_censorship(sources, censorship or "all"))
    mirror_pages = []
    for s in filter_sources_by_censorship(sources, censorship or "all"):
        if s.page_url and is_public_http_url(s.page_url, require_tld=True) and s.page_url not in mirror_pages:
            mirror_pages.append(s.page_url)

    if not has_direct:
        if mirror_pages:
            tasks["mirror_pages"] = asyncio.create_task(_fetch_and_parse_mirror_pages(mirror_pages[:4], expected=item))
        else:
            q_mirror = title_en or title_fa
            if q_mirror:
                tasks["mirror_search"] = asyncio.create_task(
                    _search_and_parse_best_mirror(q_mirror, title_fa, prefer_anime=is_anime, censorship=censorship, expected=item)
                )

    def _apply_mirror_dict(mp_res: dict) -> None:
        nonlocal plot_fa, imdb_rating, imdb_id, poster_url, seasons, title_fa, genres
        if not _matches_title(item, mp_res):
            return
        if mp_res.get("sources"):
            sources.extend(replace(s, title_key=_title_cache_key(item)) for s in mp_res["sources"]
                           if _source_matches_title(s, item) and download_source_enabled(s))
        if mp_res.get("plot_fa") and not plot_fa:
            plot_fa = mp_res["plot_fa"]
        if mp_res.get("imdb_rating") and not imdb_rating:
            imdb_rating = mp_res["imdb_rating"]
        if mp_res.get("imdb_id") and not imdb_id:
            imdb_id = mp_res["imdb_id"]
        if mp_res.get("poster_url") and not poster_url:
            poster_url = mp_res["poster_url"]
        if mp_res.get("seasons") and not seasons:
            seasons = tuple(mp_res["seasons"])
        if mp_res.get("title_fa") and not has_persian(title_fa):
            title_fa = mp_res["title_fa"]
        if mp_res.get("genres") and not genres:
            genres = mp_res["genres"]

    if tasks:
        res_map = await _race_results(tasks, timeout=8.0)

        tvm_res = res_map.get("tvmaze")
        if isinstance(tvm_res, tuple) and len(tvm_res) == 4:
            t_seasons, t_rating, t_genres, t_plot_en = tvm_res
            if t_seasons:
                seasons = t_seasons
            if t_rating and not imdb_rating:
                imdb_rating = t_rating
            if t_genres and not genres:
                genres = t_genres
            if t_plot_en and not plot_en:
                plot_en = t_plot_en

        wiki_res = res_map.get("wiki")
        if isinstance(wiki_res, tuple) and len(wiki_res) == 3:
            w_title_fa, w_plot_fa, w_en = wiki_res
            if w_title_fa and not has_persian(title_fa):
                title_fa = w_title_fa
            if w_plot_fa and not plot_fa:
                plot_fa = w_plot_fa
            if w_en and not title_en:
                title_en = w_en

        mp_pages_res = res_map.get("mirror_pages")
        if isinstance(mp_pages_res, list):
            for mp_dict in mp_pages_res:
                if isinstance(mp_dict, dict):
                    _apply_mirror_dict(mp_dict)
        elif isinstance(res_map.get("mirror_search"), dict):
            _apply_mirror_dict(res_map["mirror_search"])

    # Multi-source fallback: if initial portal(s) (e.g. ZarinFilm/ZarFilm/DigiMoviez VIP gate) returned zero direct media links,
    # automatically probe remaining enabled portals without changing the requested version.
    remaining = deadline - asyncio.get_running_loop().time()
    tried_hosts = {_host_key(u) for u in [*mirror_pages, *(s.page_url for s in sources)] if u}
    if not any(s.is_direct_media for s in filter_sources_by_censorship(sources, censorship or "all")) and tried_hosts and remaining > 0.1:
        fallback_batch = await _race_results({"fallback": _search_and_parse_best_mirror(
            title_en or title_fa, title_fa, exclude_hosts=tried_hosts,
            prefer_anime=is_anime, censorship=censorship, expected=item,
        )}, timeout=remaining)
        fallback_res = fallback_batch.get("fallback")
        if isinstance(fallback_res, dict):
            _apply_mirror_dict(fallback_res)

    sorted_sources = sort_sources(sources)
    if include_sizes and any(s.is_direct_media and not s.size_label and not s.size_bytes for s in sorted_sources):
        size_batch = await _race_results({"sizes": hydrate_source_sizes(sorted_sources, max_probes=3)},
                                         timeout=max(0.01, deadline - asyncio.get_running_loop().time()))
        sorted_sources = size_batch.get("sizes", sorted_sources)

    if not plot_fa and plot_en:
        translated = await _race_results({"plot": _translate_to_fa(plot_en)},
                                         timeout=max(0.01, deadline - asyncio.get_running_loop().time()))
        plot_fa = translated.get("plot", "")

    if seasons and kind == "فیلم":
        kind = "سریال"

    enriched = TitleItem(
        slug=item.slug,
        title_en=title_en,
        title_fa=title_fa or title_en,
        kind=kind,
        year=item.year,
        imdb_id=imdb_id,
        imdb_rating=imdb_rating,
        genres=genres,
        poster_url=poster_url,
        plot_fa=plot_fa,
        seasons=seasons,
        sources=tuple(sorted_sources),
        plot_en=plot_en,
        tvmaze_id=item.tvmaze_id,
    )
    # Discovery can add the exact IMDb ID to a title previously identified by its name.
    # Rebind only the already matched sources so a newly learned ID cannot orphan them in SQLite.
    return replace(enriched, sources=tuple(replace(s, title_key=_title_cache_key(enriched)) for s in sorted_sources
                                           if _source_matches_title(replace(s, title_key=""), enriched)))


async def refresh_release(item: TitleItem, old: MediaSource) -> MediaSource | None:
    """Refresh a previously delivered legacy release without switching versions."""
    if not old.page_url or not valid_selection(item, old.season, old.episode):
        return None
    page = await _fetch_and_parse_mirror_page(old.page_url, expected=item, fresh=True)
    for row in (page or {}).get('sources', []):
        if (row.season, row.episode, row.quality, row.effective_censorship, row.audio_tag) != (
                old.season, old.episode, old.quality, old.effective_censorship, old.audio_tag):
            continue
        if row.url != old.url and row.is_direct_media and row.page_url == old.page_url:
            return row
    return None


async def _fetch_and_parse_mirror_page(page_url: str, *, expected: TitleItem | None = None, fresh: bool = False) -> dict | None:
    if not is_public_http_url(page_url, require_tld=True) or not download_portal_enabled(page_url):
        return None
    cache_key = f"mpage:v2:{_title_cache_key(expected) if expected else 'unbound'}:{page_url}"
    cached = _ttl_cache_get(cache_key)
    if not fresh and isinstance(cached, dict):
        return {**cached, "sources": list(cached.get("sources", []))}
    page_html = await _fetch_html(page_url, timeout_s=4.0)
    if not page_html:
        return None
    parsed = await _parse_html(parse_persian_movie_page_html, page_html, page_url)
    if expected is not None:
        if not _matches_title(expected, parsed):
            _record_provider_failure(page_url, "Detail page title/ID does not match the requested title; releases rejected")
            return None
        parsed["sources"] = [replace(s, title_key=_title_cache_key(expected)) for s in parsed.get("sources", [])
                             if _source_matches_title(s, expected) and download_source_enabled(s)]
    if not any(source.is_direct_media for source in parsed.get("sources", [])):
        access = parsed.get("access_status") or "no_public_links"
        _record_provider_failure(page_url, f"HTTP 200 metadata page; {access}; no public direct media links exposed")
    _ttl_cache_set(cache_key, parsed, ttl_s=600.0)
    return {**parsed, "sources": list(parsed.get("sources", []))}


async def _fetch_and_parse_mirror_pages(page_urls: list[str], *, expected: TitleItem | None = None) -> list[dict]:
    results = await _race_results({url: _fetch_and_parse_mirror_page(url, expected=expected) for url in page_urls}, timeout=4.2)
    return [r for r in results.values() if isinstance(r, dict)]


async def _search_and_parse_best_mirror(
    title_en: str,
    title_fa: str = "",
    *,
    exclude_hosts: set[str] | None = None,
    prefer_anime: bool = False,
    censorship: str = "",
    expected: TitleItem | None = None,
) -> dict | None:
    expected = expected or TitleItem(make_slug(title_en=title_en, title_fa=title_fa), title_en, title_fa)
    queries = {title for title in (title_en, title_fa) if title}
    batches = await _race_results({q: search_persian_mirrors(q, max_mirrors=9, prefer_anime=prefer_anime,
                                                            censorship=censorship, race_deadline_s=3.0,
                                                            exclude_hosts=exclude_hosts, expected=expected)
                                   for q in queries}, timeout=3.2)
    hits = [hit for batch in batches.values() for hit in batch]
    if not hits:
        return None

    skip = exclude_hosts or set()
    candidates: list[dict] = []
    seen_hosts: set[str] = set()
    for h in hits:
        if not _matches_title(expected, h):
            continue
        h_host = (urlparse(h.get("url") or "").hostname or "").lower().removeprefix("www.")
        if not h_host or h_host in skip or h_host in seen_hosts:
            continue
        seen_hosts.add(h_host)
        candidates.append(h)

    if not candidates:
        return None

    # Probe up to 4 distinct portals concurrently so slow mirrors never stall and both uncensored & censored sources surface!
    parsed_list = await _fetch_and_parse_mirror_pages([c["url"] for c in candidates[:4]], expected=expected)
    merged_sources: list[MediaSource] = []
    best_meta: dict | None = None
    for parsed in parsed_list:
        if not isinstance(parsed, dict):
            continue
        if best_meta is None:
            best_meta = dict(parsed)
        else:
            for fld in ("plot_fa", "imdb_rating", "imdb_id", "poster_url", "genres", "title_fa"):
                if parsed.get(fld) and not best_meta.get(fld):
                    best_meta[fld] = parsed[fld]
            if parsed.get("seasons") and not best_meta.get("seasons"):
                best_meta["seasons"] = parsed["seasons"]
        merged_sources.extend(parsed.get("sources") or [])

    if best_meta is None:
        return None
    best_meta["sources"] = sort_sources(merged_sources)
    return best_meta


# ---------- Direct Media Streaming Downloader (Cap-Safe, SSRF-Safe) ----------


async def probe_and_download_media(
    url: str,
    dest_dir: Path,
    *,
    max_bytes: int,
    filename_hint: str = "movie.mp4",
    referer: str = "",
) -> tuple[Path | None, int, str]:
    """Stream-download a direct public media file up to `max_bytes` using a 1 MB buffer.

    Returns `(path_or_none, size_bytes, status)` where `status` is one of:
      - `"ok"`: downloaded cleanly to `path_or_none`
      - `"too_large"`: exceeds `max_bytes` (caller should deliver direct browser link)
      - `"html_page"`: server returned HTML instead of direct media (needs browser download)
      - `"error"`: invalid URL or network failure
    """
    if not is_public_http_url(url, require_tld=True):
        return None, 0, "error"

    headers = {"User-Agent": BROWSER_USER_AGENT}
    if referer and is_public_http_url(referer, require_tld=True):
        headers["Referer"] = referer

    timeout = aiohttp.ClientTimeout(total=300, connect=12, sock_read=45)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / safe_name(filename_hint, default="movie.mp4")

    try:
        async with http_session(url, settings.proxy_url, headers=headers, timeout=timeout) as (sess, proxy):
            # Quick HEAD probe to reject >500 MB or HTML interstitials without downloading
            try:
                async with sess.head(url, proxy=proxy, allow_redirects=True) as head_resp:
                    if head_resp.status == 200:
                        ctype = (head_resp.headers.get("Content-Type") or "").lower()
                        if "text/html" in ctype or "application/xhtml" in ctype:
                            return None, 0, "html_page"
                        clen = int(head_resp.headers.get("Content-Length") or 0)
                        if clen > max_bytes:
                            return None, clen, "too_large"
            except Exception:
                pass

            async with sess.get(url, proxy=proxy, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None, 0, "error"
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if not _media_mime(ctype):
                    return None, 0, "html_page"
                clen = int(resp.headers.get("Content-Length") or 0)
                if clen > max_bytes:
                    return None, clen, "too_large"

                prefix = await resp.content.readexactly(32)
                if not _is_media_header(prefix) or len(prefix) > max_bytes:
                    return None, 0, "error"
                written = len(prefix)
                with target.open("wb") as fout:
                    fout.write(prefix)
                    async for chunk in resp.content.iter_chunked(1024 * 1024):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > max_bytes:
                            fout.close()
                            target.unlink(missing_ok=True)
                            return None, written, "too_large"
                        fout.write(chunk)
                from utils.media_probe import probe_media
                info = await asyncio.to_thread(probe_media, target)
                if (clen and written != clen) or not info or not info.has_video or info.duration <= 0:
                    target.unlink(missing_ok=True)
                    return None, 0, "error"
                return target, written, "ok"
    except Exception as exc:
        log.warning("Movie download failed (%s): %s", _host_key(url), type(exc).__name__)
        target.unlink(missing_ok=True)
        return None, 0, "error"

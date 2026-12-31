"""Keyless Movies, Series & Anime metadata and discovery service (Official Trailers Hub).

Strictly UI-agnostic (ZERO aiogram / database / bot_ui / keyboards imports).
ZERO movie/series download scrapers, ZERO pirated mirrors, ZERO hardcoded catalogs.

Metadata sources (all free & keyless):
  - Cinemeta (`v3-cinemeta.strem.io`): trending movies/series, rich metadata, season counts, official YouTube trailer IDs.
  - IMDb Instant Suggestion (`v3.sg.media-imdb.com`): fast movie/series search, IMDb `tt...` IDs, high-res posters.
  - TVMaze (`api.tvmaze.com`): series/anime seasons, exact episode counts, schedule, runtime, status, ratings.
  - Jikan / MyAnimeList (`api.jikan.moe`): anime search, seasonal feeds, scores, official trailer IDs.
  - AniList GraphQL (`graphql.anilist.co`): anime search & metadata with official YouTube trailers.
  - Kitsu (`kitsu.io/api/edge`): anime fallback metadata & trailer IDs.
  - Wikipedia FA (`fa.wikipedia.org`): authentic Persian titles, synopses, and FA->EN interlanguage bridge,
    falling back to `modules.translator.service.translate_text(..., "fa", use_cache=True)`.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Iterable
from urllib.parse import quote

import aiohttp

from core.config import settings
from utils.cache import TTLCache
from utils.http import http_session

log = logging.getLogger("chanteh.movies")

WIKI_USER_AGENT = "ChantehBot/1.0 (https://t.me/ChantehTools_bot)"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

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

def _current_year() -> int:
    return datetime.now(timezone.utc).year


def _build_year_filter_specs(year_now: int | None = None) -> tuple[tuple[str, str], ...]:
    yr = year_now if year_now is not None else _current_year()
    return tuple(
        (f"e{year}", str(year).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")))
        for year in range(yr, yr - 8, -1)
    ) + tuple(
        (f"d{year}", "دهه " + str(year).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")))
        for year in range((yr // 10) * 10, 1959, -10)
    ) + (("classic", "پیش از ۲۰۰۰"),)


YEAR_FILTER_SPECS: tuple[tuple[str, str], ...] = _build_year_filter_specs()

_YEAR_SPEC_LABELS: dict[str, str] = {
    **dict(YEAR_FILTER_SPECS),
    "2024": "+۲۰۲۴",
    "2022": "+۲۰۲۲",
    "2020": "+۲۰۲۰",
    "2015": "+۲۰۱۵",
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

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_IMDB_ID_RE = re.compile(r"\b(tt\d{7,10})\b", re.I)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_YT_ID_RE = re.compile(r"^[\w-]{11}$")

# Bounded ephemeral HTTP response TTL cache + dead-host circuit-breaker + SWR trending pool
_HTTP_TTL_CACHE: dict[str, tuple[float, object]] = {}
_HTTP_TTL_CACHE_MAX = 512
_HOST_COOLDOWN_UNTIL: dict[str, float] = {}
_HOST_COOLDOWN_SECONDS = 300.0
_PROVIDER_FAILURES: dict[str, dict] = {}
_TRENDING_SWR_POOL: dict[str, object] = {"items": [], "updated_at": 0.0}
_TRENDING_REFRESH_TASK: asyncio.Task | None = None
_SEARCH_MEMORY: dict[str, TitleItem] = {}
_SEARCH_MEMORY_MAX = 600
_BACKGROUND_FETCH = ContextVar("movies_background_fetch", default=False)
_FA_EN_TITLE_CACHE: TTLCache[str, tuple[str, str]] = TTLCache(ttl_seconds=21600, max_size=500)


# ---------- Ephemeral Cache & Circuit-Breaker Helpers ----------


def _host_key(url: str) -> str:
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def provider_failures() -> dict[str, dict]:
    return {k: dict(v) for k, v in _PROVIDER_FAILURES.items()}


def _record_provider_failure(url: str, reason: str) -> None:
    host = _host_key(url) or url[:64]
    _PROVIDER_FAILURES[host] = {
        "url": url[:180],
        "reason": str(reason)[:240],
        "at": time.time(),
    }


def is_host_on_cooldown(url: str) -> bool:
    host = _host_key(url)
    if not host:
        return False
    until = _HOST_COOLDOWN_UNTIL.get(host, 0.0)
    if until <= 0:
        return False
    if time.monotonic() >= until:
        _HOST_COOLDOWN_UNTIL.pop(host, None)
        return False
    return True


def _mark_host_cooldown(url: str, seconds: float = _HOST_COOLDOWN_SECONDS) -> None:
    host = _host_key(url)
    if host:
        _HOST_COOLDOWN_UNTIL[host] = time.monotonic() + max(5.0, float(seconds))


def _clear_host_cooldown(url: str) -> None:
    host = _host_key(url)
    if host:
        _HOST_COOLDOWN_UNTIL.pop(host, None)


def _ttl_cache_get(key: str) -> object | None:
    entry = _HTTP_TTL_CACHE.get(key)
    if entry is None:
        return None
    expires_at, value = entry
    if time.monotonic() >= expires_at:
        _HTTP_TTL_CACHE.pop(key, None)
        return None
    return value


def _ttl_cache_set(key: str, value: object, ttl_s: float = 300.0) -> None:
    now = time.monotonic()
    if len(_HTTP_TTL_CACHE) >= _HTTP_TTL_CACHE_MAX:
        expired = [k for k, (exp, _v) in _HTTP_TTL_CACHE.items() if now >= exp]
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
    _PROVIDER_FAILURES.clear()
    _TRENDING_SWR_POOL["items"] = []
    _TRENDING_SWR_POOL["updated_at"] = 0.0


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
            if not done:
                break
            completed.update(done)
            if grace is not None and any(
                not t.cancelled() and t.exception() is None and bool(t.result()) for t in done
            ):
                extra = min(grace, max(0.0, deadline - asyncio.get_running_loop().time()))
                if pending and extra > 0:
                    more, pending = await asyncio.wait(pending, timeout=extra)
                    completed.update(more)
                break
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    out: dict = {}
    for name, task in tasks.items():
        if task in completed and not task.cancelled():
            try:
                out[name] = task.result()
            except Exception:
                continue
    return out


# ---------- Data Model ----------


@dataclass(frozen=True)
class TitleItem:
    """Movie, series, or anime metadata record backed by SQLite `movies_catalog_cache`."""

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
    plot_en: str = ""
    tvmaze_id: int = 0
    runtime_minutes: int = 0
    status: str = ""
    trailer_yt_id: str = ""
    trailer_url: str = ""
    sources: tuple = ()  # Always empty — retained only for legacy cache dict compatibility.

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
            "trailer_yt_id": self.trailer_yt_id,
            "trailer_url": self.trailer_url,
            "sources": [],
        }

    @classmethod
    def from_cache_dict(cls, d: dict) -> TitleItem:
        raw_seasons = d.get("seasons") or ()
        seasons = tuple(max(0, int(x)) for x in raw_seasons)
        yt_id = str(d.get("trailer_yt_id") or "").strip()
        if yt_id and not _YT_ID_RE.fullmatch(yt_id):
            yt_id = ""
        return cls(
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
            trailer_yt_id=yt_id,
            trailer_url=str(d.get("trailer_url") or "").strip(),
            sources=(),
        )


# ---------- Pure Utility & Watched Progress Helpers ----------


def to_ascii_digits(text: str) -> str:
    return (text or "").translate(_FA_AR_DIGITS)


def to_fa_digits(value: int | str) -> str:
    return str(value).translate(_ASCII_TO_FA_DIGITS)


def normalize_text(text: str) -> str:
    cleaned = to_ascii_digits(text or "").strip().lower().translate(_NORM_FA_MAP)
    return re.sub(r"\s+", " ", cleaned)


def has_persian(text: str) -> bool:
    return bool(_PERSIAN_CHAR_RE.search(text or ""))


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = _HTML_TAG_RE.sub(" ", html.unescape(str(raw)))
    return re.sub(r"\s+", " ", text).strip()


def translate_genres_fa(genres: Iterable[str]) -> str:
    seen: list[str] = []
    for raw in genres:
        key = normalize_text(str(raw or ""))
        if not key:
            continue
        label = _GENRE_FA.get(key) or _GENRE_CODE_TO_FA.get(key) or str(raw).strip()
        if label and label not in seen:
            seen.append(label)
    return "، ".join(seen[:5])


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


def valid_selection(item: TitleItem, season: int, episode: int) -> bool:
    if season == 0 and episode == 0:
        return item.is_movie
    return 1 <= season <= len(item.seasons) and 1 <= episode <= item.seasons[season - 1]


def is_episode_watched(watched_set: set[tuple[int, int]], season: int, episode: int) -> bool:
    return (max(0, int(season)), max(0, int(episode))) in watched_set


def season_progress(
    watched_set: set[tuple[int, int]],
    seasons: tuple[int, ...] | list[int],
    season: int,
) -> tuple[int, int]:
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
    watched_count, total = season_progress(watched_set, seasons, season)
    return total > 0 and watched_count == total


def is_title_complete(
    watched_set: set[tuple[int, int]],
    seasons: tuple[int, ...] | list[int],
) -> bool:
    if not seasons:
        return (0, 0) in watched_set
    return any(seasons) and all(
        is_season_complete(watched_set, seasons, s) for s, count in enumerate(seasons, 1) if count
    )


def next_unwatched_episode(
    watched_set: set[tuple[int, int]],
    seasons: tuple[int, ...] | list[int],
) -> tuple[int, int] | None:
    if not seasons:
        return None
    for s_idx, total_eps in enumerate(seasons, start=1):
        ep_limit = max(0, int(total_eps))
        for ep in range(1, ep_limit + 1):
            if (s_idx, ep) not in watched_set:
                return (s_idx, ep)
    return None


def _title_forms(raw: str) -> set[str]:
    """Compare complete title names ignoring punctuation, leading articles, and trailing year."""
    norm = normalize_text(raw)
    if not norm:
        return set()
    forms: set[str] = set()
    cleaned = re.sub(r"\(\s*(?:19|20)\d{2}\s*\)", " ", norm)
    cleaned = re.sub(r"[^a-z0-9\u0600-\u06FF\s]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned:
        forms.add(cleaned)
        no_art = re.sub(r"^(?:the|a|an)\s+", "", cleaned).strip()
        if no_art:
            forms.add(no_art)
    return forms


def _titles_compatible(primary: TitleItem, secondary: TitleItem) -> bool:
    if primary.imdb_id and secondary.imdb_id:
        return primary.imdb_id.lower() == secondary.imdb_id.lower()
    if primary.kind and secondary.kind and (primary.kind == "فیلم") != (secondary.kind == "فیلم"):
        return False
    y1 = str(primary.year or "")[:4]
    y2 = str(secondary.year or "")[:4]
    if y1.isdigit() and y2.isdigit() and abs(int(y1) - int(y2)) > 1:
        return False
    f1 = _title_forms(primary.title_en) | _title_forms(primary.title_fa)
    f2 = _title_forms(secondary.title_en) | _title_forms(secondary.title_fa)
    return bool(f1 & f2)


# ---------- Pro Search (Persian + English + Finglish + Combined Filter Parsing) ----------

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

    @property
    def is_pure_filter(self) -> bool:
        return not self.title_query and any((self.kind, self.genre, self.year_spec))


def _phonetic_skeleton(text: str) -> str:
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
    raw = re.sub(r"\s+", " ", (raw_query or "").strip())[:100]
    if not raw:
        return ProSearchPlan(raw_query="", title_query="")

    working = re.sub(r"^(فیلم|سریال|انیمه)\u200c?ها(?:ی)?\b", r"\1", normalize_text(raw))

    detected_genre: str | None = None
    for g_phrase in sorted(_QUERY_GENRE_TOKENS, key=len, reverse=True):
        pattern = rf"(?:^|\s){re.escape(g_phrase)}(?=\s|$)"
        if re.search(pattern, working):
            tokens_count = len(working.split())
            if tokens_count >= 2 or has_persian(g_phrase) or g_phrase in (
                "akshan", "komedi", "tarsnak", "jenayi", "moamayi", "mostanad", "irani"
            ):
                detected_genre = _QUERY_GENRE_TOKENS[g_phrase]
                working = re.sub(pattern, " ", working, count=1)
                break

    detected_year: str | None = None
    span = re.search(r"\b((?:19|20)\d\d)\s*(?:تا|[-–])\s*((?:19|20)\d\d)\b", working)
    if span:
        detected_year = "-".join(sorted(span.groups()))
        working = working[: span.start()] + " " + working[span.end() :]
    elif detected_genre or working.strip().partition(" ")[0] in _QUERY_KIND_TOKENS:
        era = re.search(r"\b(کلاسیک و قدیمی|کلاسیک|قدیمی|قدیم|جدید و روز|جدید)\b", working)
        if era:
            detected_year = (
                f"2021-{datetime.now(timezone.utc).year}" if era[0].startswith("جدید") else "1888-2009"
            )
            working = working[: era.start()] + " " + working[era.end() :]
    decade = re.search(r"(?:دهه\s+|\bdecade\s+)((?:19|20)\d0)(?:s)?(?=\s|$)", working)
    if decade:
        detected_year = f"d{decade.group(1)}"
        working = working[: decade.start()] + " " + working[decade.end() :]
    m_yr = re.search(r"(?:^|\s)((?:19|20)\d{2})(?=\s|$)", working)
    if m_yr:
        yr_str = m_yr.group(1)
        if len(working.split()) >= 2 or detected_genre:
            detected_year = f"e{yr_str}"
            working = (working[: m_yr.start()] + " " + working[m_yr.end() :]).strip()

    tokens = [t for t in working.split() if t]
    detected_kind: str | None = None
    if tokens and tokens[0] in _QUERY_KIND_TOKENS:
        detected_kind = _QUERY_KIND_TOKENS[tokens[0]]
        tokens = tokens[1:]

    if detected_kind or detected_genre or detected_year:
        tokens = [t for t in tokens if t not in ("های", "ها", "جدید", "بهترین", "ترند", "محبوب", "از", "در", "سال", "تریلر")]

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


# ---------- Pure Metadata API Parsers (100% Offline-Testable) ----------


def _runtime(value: object) -> int:
    raw = str(value or "").strip().lower()
    if raw.isdecimal() and len(raw) <= 4:
        return int(raw)
    hours = re.search(r"\b(\d{1,2})\s*h", raw)
    minutes = re.search(r"\b(\d{1,3})\s*m", raw)
    return (int(hours[1]) * 60 if hours else 0) + (int(minutes[1]) if minutes else 0)


def _release_status(value: object) -> str:
    label = str(value or "").strip().lower()
    if label in {"ended", "finished", "finished airing", "completed"}:
        return "finished"
    if label in {"running", "currently airing", "current", "returning series", "releasing"}:
        return "ongoing"
    return ""


def _extract_cinemeta_trailer_yt_id(meta: dict) -> str:
    trailers = meta.get("trailers")
    if isinstance(trailers, list):
        for entry in trailers:
            if not isinstance(entry, dict):
                continue
            src = str(entry.get("source") or "").strip()
            if _YT_ID_RE.fullmatch(src):
                return src
    streams = meta.get("trailerStreams")
    if isinstance(streams, list):
        for entry in streams:
            if isinstance(entry, dict):
                yt_id = str(entry.get("ytId") or "").strip()
                if _YT_ID_RE.fullmatch(yt_id):
                    return yt_id
    return ""


def parse_tvmaze_search(payload: object) -> list[TitleItem]:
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
        year = f"{premiered}–{ended}" if (premiered and ended and ended != premiered) else premiered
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
                plot_en=summary_en,
                tvmaze_id=tvm_id,
                runtime_minutes=_runtime(show.get("runtime") or show.get("averageRuntime")),
                status=_release_status(show.get("status")) or ("finished" if ended else ""),
            )
        )
    return out


def parse_tvmaze_show_episodes(payload: object) -> tuple[int, ...]:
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


def parse_tvmaze_popular(
    shows_payload: object,
    schedule_payload: object = None,
    *,
    limit: int = 24,
) -> list[TitleItem]:
    raw_shows: list[dict] = []
    if isinstance(schedule_payload, list):
        for entry in schedule_payload:
            if isinstance(entry, dict) and isinstance(entry.get("show"), dict):
                raw_shows.append(entry["show"])
    if isinstance(shows_payload, list):
        for show in shows_payload:
            if isinstance(show, dict):
                raw_shows.append(show)
    out: list[TitleItem] = []
    seen: set[int] = set()
    for show in raw_shows:
        sid = int(show.get("id") or 0)
        if sid and sid in seen:
            continue
        if sid:
            seen.add(sid)
        parsed = parse_tvmaze_search([{"show": show}])
        if parsed:
            out.append(parsed[0])
            if len(out) >= limit:
                break
    return out


def _optimize_imdb_poster(url: str) -> str:
    clean = (url or "").strip()
    if clean.endswith("._V1_.jpg") and "media-amazon.com" in clean:
        return clean[:-9] + "._V1_UX800_.jpg"
    return clean


def parse_imdb_suggestions(payload: object) -> list[TitleItem]:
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
        trailer = row.get("trailer") if isinstance(row.get("trailer"), dict) else {}
        yt_id = str(trailer.get("youtube_id") or "").strip()
        if not _YT_ID_RE.fullmatch(yt_id):
            yt_id = ""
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
                runtime_minutes=_runtime(row.get("duration")),
                status=_release_status(row.get("status")),
                trailer_yt_id=yt_id,
                trailer_url=f"https://www.youtube.com/watch?v={yt_id}" if yt_id else "",
            )
        )
    return out


def parse_kitsu_anime(payload: object) -> list[TitleItem]:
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
        yt_id = str(attrs.get("youtubeVideoId") or "").strip()
        if not _YT_ID_RE.fullmatch(yt_id):
            yt_id = ""
        items.append(
            TitleItem(
                slug="kitsu_" + str(row["id"]),
                title_en=title,
                title_fa=title,
                runtime_minutes=_runtime(attrs.get("episodeLength")),
                status=_release_status(attrs.get("status")),
                kind="فیلم" if attrs.get("subtype") == "movie" else "انیمه",
                year=year,
                genres="انیمه",
                poster_url=str((attrs.get("posterImage") or {}).get("large") or ""),
                seasons=() if attrs.get("subtype") == "movie" else ((episodes,) if episodes else ()),
                plot_en=strip_html(str(attrs.get("synopsis") or ""))[:700],
                trailer_yt_id=yt_id,
                trailer_url=f"https://www.youtube.com/watch?v={yt_id}" if yt_id else "",
            )
        )
    return items


def parse_anilist_anime(payload: object) -> list[TitleItem]:
    if not isinstance(payload, dict):
        return []
    rows = ((payload.get("data") or {}).get("Page") or {}).get("media")
    if not isinstance(rows, list):
        return []
    items: list[TitleItem] = []
    for row in rows[:10]:
        if not isinstance(row, dict):
            continue
        titles = row.get("title") or {}
        title_en = str(titles.get("english") or titles.get("romaji") or titles.get("native") or "").strip()
        if not title_en:
            continue
        mal_id = int(row.get("idMal") or 0)
        anilist_id = int(row.get("id") or 0)
        year = str((row.get("startDate") or {}).get("year") or "")
        fmt = str(row.get("format") or "").upper()
        eps = int(row.get("episodes") or 0)
        kind = "فیلم" if fmt == "MOVIE" else "انیمه"
        score = row.get("averageScore")
        rating = f"{float(score) / 10.0:.1f}/10" if score else ""
        cover = row.get("coverImage") or {}
        poster_url = str(cover.get("extraLarge") or cover.get("large") or "").strip()
        trailer = row.get("trailer") or {}
        yt_id = str(trailer.get("id") or "").strip() if trailer.get("site") == "youtube" else ""
        if not _YT_ID_RE.fullmatch(yt_id):
            yt_id = ""
        slug = make_slug(mal_id=mal_id, title_en=title_en, year=year) if mal_id else f"al_{anilist_id}"[:24]
        items.append(
            TitleItem(
                slug=slug,
                title_en=title_en,
                title_fa=title_en,
                kind=kind,
                year=year,
                imdb_rating=rating,
                genres=translate_genres_fa(row.get("genres") or []),
                poster_url=poster_url,
                seasons=() if kind == "فیلم" else ((eps,) if eps else ()),
                plot_en=strip_html(str(row.get("description") or ""))[:700],
                runtime_minutes=_runtime(row.get("duration")),
                status=_release_status(row.get("status")),
                trailer_yt_id=yt_id,
                trailer_url=f"https://www.youtube.com/watch?v={yt_id}" if yt_id else "",
            )
        )
    return items


def parse_cinemeta_catalog(payload: object, *, kind: str) -> list[TitleItem]:
    if not isinstance(payload, dict):
        return []
    items = []
    for row in payload.get("metas", []):
        imdb = str(row.get("imdb_id") or row.get("id") or "")
        title = str(row.get("name") or "").strip()
        if not title or not _IMDB_ID_RE.fullmatch(imdb):
            continue
        yt_id = _extract_cinemeta_trailer_yt_id(row)
        items.append(
            TitleItem(
                slug=make_slug(imdb_id=imdb),
                imdb_id=imdb,
                title_en=title,
                title_fa=title,
                kind=kind,
                year=str(row.get("releaseInfo") or row.get("year") or ""),
                genres=translate_genres_fa(row.get("genres") or []),
                poster_url=str(row.get("poster") or ""),
                plot_en=str(row.get("description") or ""),
                imdb_rating=str(row.get("imdbRating") or ""),
                runtime_minutes=_runtime(row.get("runtime")),
                status=_release_status(row.get("status")),
                trailer_yt_id=yt_id,
                trailer_url=f"https://www.youtube.com/watch?v={yt_id}" if yt_id else "",
            )
        )
    return items


def parse_cinemeta_meta(payload: object) -> dict:
    """Extract seasons, rating, runtime, plot, and official YouTube trailer ID from Cinemeta `/meta/...json`."""
    meta = (payload or {}).get("meta") if isinstance(payload, dict) else None
    if not isinstance(meta, dict):
        return {}
    by_season: dict[int, set[int]] = {}
    for vid in meta.get("videos") or []:
        if not isinstance(vid, dict):
            continue
        s = vid.get("season")
        e = vid.get("episode") or vid.get("number")
        if isinstance(s, int) and s >= 1 and isinstance(e, int) and e >= 1:
            by_season.setdefault(s, set()).add(e)
    seasons = tuple(max(by_season.get(s, ()), default=0) for s in range(1, max(by_season) + 1)) if by_season else ()
    yt_id = _extract_cinemeta_trailer_yt_id(meta)
    return {
        "seasons": seasons,
        "imdb_rating": f"{meta['imdbRating']}/10" if meta.get("imdbRating") and "/10" not in str(meta["imdbRating"]) else str(meta.get("imdbRating") or ""),
        "genres": translate_genres_fa(meta.get("genres") or []),
        "plot_en": strip_html(str(meta.get("description") or ""))[:700],
        "poster_url": str(meta.get("poster") or "").strip(),
        "runtime_minutes": _runtime(meta.get("runtime")),
        "status": _release_status(meta.get("status")),
        "trailer_yt_id": yt_id,
        "trailer_url": f"https://www.youtube.com/watch?v={yt_id}" if yt_id else "",
    }


_WIKI_MEDIA_HINTS = ("فیلم", "سریال", "مجموعه تلویزیونی", "انیمه", "سینمایی", "مانگا", "کارگردانی", "پخش")


def _clean_wiki_title(title: str) -> str:
    return re.sub(r"\s*\([^)]*(?:فیلم|سریال|مجموعه|انیمه|مانگا|\d{4})[^)]*\)\s*$", "", (title or "").strip()).strip()


def parse_wikipedia_fa_response(payload: object, *, expected_en: str = "") -> tuple[str, str, str]:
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
    _, _, title_fa, plot_fa, en_title = ranked[0]
    return title_fa, plot_fa, en_title


# ---------- Pure Filtering ----------


def _norm_genre_token(text: str) -> str:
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
    if re.fullmatch(r"\d{4}-\d{4}", s):
        return to_fa_digits(s.replace("-", " تا "))
    if s.startswith("e") and s[1:].isdigit():
        return to_fa_digits(s[1:])
    if s.isdigit():
        return f"+{to_fa_digits(s)}"
    return s


def matches_year_spec(item_year: str, *, min_year: int | None = None, year_spec: str | None = None) -> bool:
    years = [int(y) for y in re.findall(r"\b(?:18[89]\d|19\d\d|20\d\d)\b", to_ascii_digits(item_year or ""))]
    if min_year is not None and int(min_year) > 0:
        if not years or max(years) < int(min_year):
            return False
    spec = (year_spec or "").strip().lower()
    if not spec or spec in ("all", "همه", "0"):
        return True
    if not years:
        return False
    lo, hi = min(years), max(years)
    if span := re.fullmatch(r"(\d{4})-(\d{4})", to_ascii_digits(spec)):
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
    return "ایرانی" in g_norm or "iranian" in g_norm


def filter_titles(
    items: Iterable[TitleItem],
    *,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    kind: str | None = None,
    censorship: str | None = None,  # noqa: ARG001 - ignored compatibility kwarg
    include_unknown_versions: bool = True,  # noqa: ARG001 - ignored compatibility kwarg
    min_rating: int | None = None,
    anime_attr: str | None = None,
    runtime: str | None = None,
    status: str | None = None,
) -> list[TitleItem]:
    """Combine catalogue filters on real metadata fields."""
    del censorship, include_unknown_versions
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

    out: list[TitleItem] = []
    for it in items:
        if kind_target and it.kind != kind_target:
            continue
        if status and it.status != status:
            continue
        if runtime:
            minutes = it.runtime_minutes
            if not {"short": 0 < minutes <= 30, "medium": 30 < minutes <= 60, "long": minutes > 60}.get(runtime, False):
                continue
        if min_rating is not None:
            score = to_ascii_digits(str(it.imdb_rating)).strip().replace("٫", ".").replace(",", ".")
            match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:/\s*10)?", score)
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
            matched_g = any(genre_target in nt or nt in genre_target for nt in norm_tokens if nt)
            if not matched_g and raw_g in ("history", "تاریخی"):
                matched_g = any("جنگی" in nt for nt in norm_tokens)
            if not matched_g:
                continue
        if not matches_year_spec(it.year, min_year=min_year, year_spec=year_spec):
            continue
        out.append(it)
    return out


# ---------- Async HTTP Fetchers (Keyless Public APIs) ----------


async def _fetch_json(url: str, *, params: dict | None = None, headers: dict | None = None, timeout_s: float = 4.0) -> object | None:
    if is_host_on_cooldown(url):
        return None
    req_headers = {"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    eff_timeout = max(0.2, min(float(timeout_s), 4.0))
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
        if not isinstance(exc, asyncio.TimeoutError):
            _mark_host_cooldown(url, 60.0)
        _record_provider_failure(url, f"{type(exc).__name__}: {exc}")
        return None


async def _fetch_html(url: str, *, timeout_s: float = 2.8, referer: str = "") -> str:
    if is_host_on_cooldown(url):
        return ""
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,fa;q=0.7",
    }
    if referer:
        headers["Referer"] = referer
    eff_timeout = max(0.2, min(float(timeout_s), 5.0))
    timeout = aiohttp.ClientTimeout(total=eff_timeout, connect=min(2.2, eff_timeout))
    try:
        async with http_session(url, settings.proxy_url, headers=headers, timeout=timeout) as (sess, proxy):
            async with sess.get(url, proxy=proxy, allow_redirects=True) as resp:
                if resp.status != 200:
                    _record_provider_failure(url, f"HTTP {resp.status}")
                    if resp.status in (403, 500, 502, 503, 504, 521, 522):
                        _mark_host_cooldown(url, _HOST_COOLDOWN_SECONDS)
                    return ""
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    raw.extend(chunk)
                    if len(raw) > 1_500_000:
                        return ""
                _clear_host_cooldown(url)
                return raw.decode(resp.charset or "utf-8", errors="replace")
    except Exception as exc:
        if not isinstance(exc, asyncio.TimeoutError):
            _mark_host_cooldown(url, _HOST_COOLDOWN_SECONDS)
        _record_provider_failure(url, f"{type(exc).__name__}: {exc}")
        return ""


async def fetch_wikipedia_fa_langlink(query: str) -> tuple[str, str]:
    q = (query or "").strip()
    if not q:
        return "", ""
    cache_key = normalize_text(q)
    cached = _FA_EN_TITLE_CACHE.get(cache_key)
    if cached:
        return cached

    async def _langlink_call() -> tuple[str, str]:
        data = await _fetch_json(
            "https://fa.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": q,
                "gsrlimit": "3",
                "prop": "langlinks",
                "lllang": "en",
                "format": "json",
            },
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
    tasks = [asyncio.create_task(_langlink_call()), asyncio.create_task(_rest_search_title())]
    try:
        done, _ = await asyncio.wait(tasks, timeout=1.4)
        results = [
            task.result() if task in done and not task.cancelled() and task.exception() is None else None
            for task in tasks
        ]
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
        data = await asyncio.wait_for(
            _fetch_json(url, params=params, headers={"User-Agent": WIKI_USER_AGENT}, timeout_s=1.4),
            timeout=1.5,
        )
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
    data = await _fetch_json("https://api.tvmaze.com/search/shows", params={"q": q}, timeout_s=3.5)
    return parse_tvmaze_search(data)


async def fetch_tvmaze_seasons(*, tvmaze_id: int = 0, imdb_id: str = "", title_en: str = "") -> tuple[tuple[int, ...], str, str, str]:
    show_id = int(tvmaze_id or 0)
    show_data: dict | None = None
    if show_id <= 0 and imdb_id:
        looked = await _fetch_json("https://api.tvmaze.com/lookup/shows", params={"imdb": imdb_id}, timeout_s=3.0)
        if isinstance(looked, dict) and looked.get("id"):
            show_id = int(looked["id"])
            show_data = looked
    if show_id <= 0 and title_en:
        hits = await fetch_tvmaze_search(title_en)
        if hits:
            norm_t = normalize_text(title_en)
            best = next(
                (h for h in hits if normalize_text(h.title_en) == norm_t and (not imdb_id or h.imdb_id == imdb_id)),
                None,
            )
            show_id = best.tvmaze_id if best else 0
    if show_id <= 0:
        return (), "", "", ""
    full = await _fetch_json(f"https://api.tvmaze.com/shows/{show_id}", params={"embed": "episodes"}, timeout_s=3.8)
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
    first = q[0] if q[0].isalnum() else "a"
    url = f"https://v3.sg.media-imdb.com/suggestion/{first}/{quote(q)}.json"
    data = await _fetch_json(url, timeout_s=3.5)
    items = parse_imdb_suggestions(data)
    if items:
        _ttl_cache_set(cache_key, items, ttl_s=900.0)
    return items


async def fetch_jikan_anime(query: str) -> list[TitleItem]:
    q = (query or "").strip()
    if not q:
        return []
    data = await _fetch_json("https://api.jikan.moe/v4/anime", params={"q": q, "limit": "5"}, timeout_s=3.5)
    return parse_jikan_anime(data)


async def fetch_kitsu_anime(query: str = "") -> list[TitleItem]:
    endpoint = "https://kitsu.io/api/edge/anime" if query else "https://kitsu.io/api/edge/trending/anime"
    if is_host_on_cooldown(endpoint):
        return []
    params = {"filter[text]": query, "page[limit]": "6"} if query else {"limit": "10"}
    cache_key = f"kitsu:{query.lower()}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, list):
        return list(cached)
    try:
        items = parse_kitsu_anime(
            await _fetch_json(endpoint, params=params, headers={"Accept": "application/vnd.api+json"}, timeout_s=2.6)
        )
    except Exception as exc:
        _record_provider_failure(endpoint, f"{type(exc).__name__}: {exc}")
        return []
    if items:
        _ttl_cache_set(cache_key, items, ttl_s=900)
    return items


async def fetch_anilist_anime(query: str) -> list[TitleItem]:
    q = (query or "").strip()
    if not q or is_host_on_cooldown("https://graphql.anilist.co"):
        return []
    cache_key = f"anilist:{q.lower()}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, list):
        return list(cached)
    endpoint = "https://graphql.anilist.co"
    gql = (
        "query($q:String!){Page(perPage:6){media(type:ANIME,search:$q){"
        "id idMal title{english romaji native} startDate{year} format episodes duration status "
        "averageScore genres description(asHtml:false) coverImage{large extraLarge} "
        "trailer{id site}}}}"
    )
    try:
        async with http_session(endpoint, settings.proxy_url, timeout=aiohttp.ClientTimeout(total=3.2)) as (sess, proxy):
            async with sess.post(endpoint, json={"query": gql, "variables": {"q": q}}, proxy=proxy) as resp:
                if resp.status != 200:
                    _record_provider_failure(endpoint, f"HTTP {resp.status}")
                    return []
                payload = await resp.json(content_type=None)
    except Exception as exc:
        _record_provider_failure(endpoint, f"{type(exc).__name__}: {exc}")
        return []
    items = parse_anilist_anime(payload)
    if items:
        _ttl_cache_set(cache_key, items, ttl_s=900)
    return items


async def fetch_cinemeta_meta(imdb_id: str, *, kind: str = "فیلم") -> dict:
    clean_id = (imdb_id or "").strip().lower()
    if not _IMDB_ID_RE.fullmatch(clean_id):
        return {}
    media_type = "movie" if kind == "فیلم" else "series"
    cache_key = f"cinemeta_meta:{media_type}:{clean_id}"
    cached = _ttl_cache_get(cache_key)
    if isinstance(cached, dict):
        return cached
    data = await _fetch_json(f"https://v3-cinemeta.strem.io/meta/{media_type}/{clean_id}.json", timeout_s=3.2)
    parsed = parse_cinemeta_meta(data)
    if parsed:
        _ttl_cache_set(cache_key, parsed, ttl_s=1800)
    return parsed


# ---------- Trending Pool, Discovery & Search ----------


def _dedupe_title_key(it: TitleItem) -> str:
    if it.imdb_id:
        return f"imdb:{it.imdb_id.lower()}"
    if it.tvmaze_id:
        return f"tvm:{it.tvmaze_id}"
    return f"t:{normalize_text(it.title_en or it.title_fa)}:{it.year[:4]}:{it.kind}"


def _remember_titles(items: Iterable[TitleItem]) -> None:
    for it in items:
        if not it.slug:
            continue
        if len(_SEARCH_MEMORY) >= _SEARCH_MEMORY_MAX and it.slug not in _SEARCH_MEMORY:
            _SEARCH_MEMORY.pop(next(iter(_SEARCH_MEMORY)), None)
        _SEARCH_MEMORY[it.slug] = it


def _local_search_matches(query: str, *, limit: int) -> list[TitleItem]:
    q_norm = normalize_text(query)
    if not q_norm:
        return []
    candidates = list(_SEARCH_MEMORY.values()) + list(_TRENDING_SWR_POOL.get("items") or [])  # type: ignore[arg-type]
    hits: list[TitleItem] = []
    seen: set[str] = set()
    for it in candidates:
        key = _dedupe_title_key(it)
        if key in seen:
            continue
        probe = normalize_text(f"{it.title_en} {it.title_fa}")
        if q_norm in probe or any(q_norm == f for f in _title_forms(it.title_en) | _title_forms(it.title_fa)):
            seen.add(key)
            hits.append(it)
            if len(hits) >= max(1, int(limit)):
                break
    return hits


def _merge_title_items(primary: TitleItem, secondary: TitleItem) -> TitleItem:
    if not _titles_compatible(primary, secondary):
        return primary
    slug = primary.slug if primary.slug.startswith("tt_") else (
        secondary.slug if secondary.slug.startswith("tt_") else primary.slug
    )
    seasons = primary.seasons or secondary.seasons
    kind = primary.kind
    if secondary.kind == "انیمه" or primary.kind == "انیمه":
        kind = "انیمه"
    elif seasons and kind == "فیلم":
        kind = "سریال"
    elif secondary.kind == "سریال" and kind == "فیلم" and not primary.seasons:
        kind = "سریال"
    title_fa = primary.title_fa if has_persian(primary.title_fa) else (
        secondary.title_fa if has_persian(secondary.title_fa) else primary.title_fa or secondary.title_fa
    )
    yt_id = primary.trailer_yt_id or secondary.trailer_yt_id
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
        plot_en=primary.plot_en or secondary.plot_en,
        tvmaze_id=primary.tvmaze_id or secondary.tvmaze_id,
        runtime_minutes=primary.runtime_minutes or secondary.runtime_minutes,
        status=primary.status or secondary.status,
        trailer_yt_id=yt_id,
        trailer_url=primary.trailer_url or secondary.trailer_url or (f"https://www.youtube.com/watch?v={yt_id}" if yt_id else ""),
        sources=(),
    )


async def _build_fresh_trending_pool(*, race_deadline_s: float = 2.6) -> list[TitleItem]:
    json_timeout_s = min(2.6, max(1.0, float(race_deadline_s) - 0.3))

    async def _tvmaze_feed() -> list[TitleItem]:
        sched = await _fetch_json("https://api.tvmaze.com/schedule", timeout_s=json_timeout_s)
        return parse_tvmaze_popular([], sched if isinstance(sched, list) else [], limit=80)

    async def _anime_feed() -> list[TitleItem]:
        batches = await _race_results(
            {
                "season": _fetch_json("https://api.jikan.moe/v4/seasons/now", params={"limit": 25}, timeout_s=json_timeout_s),
                "streaming": _fetch_json("https://api.tvmaze.com/schedule/web", timeout_s=json_timeout_s),
            },
            timeout=json_timeout_s,
        )
        anime = parse_jikan_anime(batches.get("season"))
        shows = parse_tvmaze_popular([], batches.get("streaming") or [], limit=200)
        return [*anime, *(it for it in shows if it.kind == "انیمه")]

    async def _catalog(media_type: str, kind: str) -> list[TitleItem]:
        payload = await _fetch_json(f"https://v3-cinemeta.strem.io/catalog/{media_type}/top.json", timeout_s=json_timeout_s)
        return parse_cinemeta_catalog(payload, kind=kind)

    tasks = [
        asyncio.create_task(fetch_kitsu_anime()),
        asyncio.create_task(_tvmaze_feed()),
        asyncio.create_task(_anime_feed()),
        asyncio.create_task(_catalog("movie", "فیلم")),
        asyncio.create_task(_catalog("series", "سریال")),
    ]
    try:
        done, _pending = await asyncio.wait(tasks, timeout=min(8.0, max(0.1, float(race_deadline_s))))
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    buckets: list[list[TitleItem]] = []
    for t in tasks:
        if t in done:
            try:
                res = t.result()
                if isinstance(res, list) and res:
                    buckets.append(res)
            except Exception as exc:
                report = log.debug if _BACKGROUND_FETCH.get() else log.warning
                report("Movies trending source failed: %s", exc)

    merged: dict[str, TitleItem] = {}
    order: list[str] = []
    max_len = max((len(b) for b in buckets), default=0)
    for idx in range(max_len):
        for bucket in buckets:
            if idx >= len(bucket):
                continue
            it = bucket[idx]
            key = _dedupe_title_key(it)
            if key in merged:
                merged[key] = _merge_title_items(merged[key], it)
            else:
                merged[key] = it
                order.append(key)
    return [merged[k] for k in order]


def _merge_trending_pools(fresh: list[TitleItem], existing: list[TitleItem], *, cap: int = 240) -> list[TitleItem]:
    merged: dict[str, TitleItem] = {}
    order: list[str] = []
    for it in (*fresh, *existing):
        key = _dedupe_title_key(it)
        if key in merged:
            merged[key] = _merge_title_items(merged[key], it)
            continue
        merged[key] = it
        order.append(key)
    return [merged[k] for k in order[:cap]]


async def warm_trending_once(*, race_deadline_s: float = 3.0, background: bool = False) -> int:
    token = _BACKGROUND_FETCH.set(background)
    try:
        pool = await _build_fresh_trending_pool(race_deadline_s=race_deadline_s)
    finally:
        _BACKGROUND_FETCH.reset(token)
    if pool:
        prev = _TRENDING_SWR_POOL.get("items")
        pool = _merge_trending_pools(pool, list(prev) if isinstance(prev, list) else [])
        _TRENDING_SWR_POOL["items"] = pool
        _TRENDING_SWR_POOL["updated_at"] = time.monotonic()
        _remember_titles(pool)
        _ttl_cache_set("trending:pool:trailers-hub", pool, ttl_s=900.0)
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


def _discovery_pool(live: list[TitleItem]) -> list[TitleItem]:
    from .catalog import balanced_titles, curated_titles

    curated = curated_titles()
    merged = _merge_trending_pools(live, curated, cap=len(live) + len(curated))
    return balanced_titles(merged)


def supplement_title_hits(hits: list[TitleItem], title: str) -> list[TitleItem]:
    from .catalog import curated_titles

    term = normalize_text(title)
    if not term:
        return hits
    picks = [
        it for it in curated_titles() if term in normalize_text(it.title_en) or term in normalize_text(it.title_fa)
    ]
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
    del censorship
    pool_key = "trending:pool:trailers-hub"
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
        min_rating=min_rating,
        anime_attr=anime_attr,
        runtime=runtime,
        status=status,
    )
    eff_per_page = max(1, int(per_page))
    eff_page = max(1, int(page))
    start = (eff_page - 1) * eff_per_page
    return filtered[start : start + eff_per_page], len(filtered)


async def fetch_trending_titles(
    *,
    kind: str | None = None,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    limit: int = 10,
    offset: int = 0,
) -> list[TitleItem]:
    items, _ = await fetch_trending_page(
        kind=kind,
        genre=genre,
        min_year=min_year,
        year_spec=year_spec,
        page=1,
        per_page=max(1, int(offset) + int(limit)),
    )
    return items[max(0, int(offset)) : max(0, int(offset)) + max(1, int(limit))]


async def query_filtered_titles(
    *,
    kind: str | None = None,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    page: int = 1,
    per_page: int = 8,
) -> tuple[list[TitleItem], int]:
    return await fetch_trending_page(
        kind=kind,
        genre=genre,
        min_year=min_year,
        year_spec=year_spec,
        page=page,
        per_page=per_page,
    )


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


async def search_titles(query: str, *, limit: int = 6) -> list[TitleItem]:
    """Keyless parallel search across IMDb, TVMaze, Jikan, AniList, Kitsu, and Wikipedia FA."""
    raw_q = re.sub(r"\s+", " ", (query or "").strip())[:100]
    if not raw_q:
        return []

    plan = parse_pro_search_query(raw_q)
    if plan.is_pure_filter:
        items, _ = await query_filtered_titles(
            kind=plan.kind,
            genre=plan.genre,
            year_spec=plan.year_spec,
            page=1,
            per_page=max(1, int(limit)),
        )
        return items[:limit]

    cache_key = f"search:{normalize_text(raw_q)}:{limit}"
    cached_hits = _ttl_cache_get(cache_key)
    if isinstance(cached_hits, list) and cached_hits:
        return list(cached_hits)[:limit]

    core_q = plan.resolved_en or plan.title_query or raw_q
    local_hits = filter_titles(
        _local_search_matches(core_q, limit=limit * 3),
        kind=plan.kind, genre=plan.genre, year_spec=plan.year_spec,
    )

    en_query = core_q
    if has_persian(core_q) and re.search(r"[a-zA-Z]{3}", core_q):
        en_query = " ".join(re.findall(r"[A-Za-z][A-Za-z0-9'\-]*", core_q))

    wiki_fa_title = ""
    if has_persian(en_query):
        resolution = await _race_results(
            {
                "wiki": fetch_wikipedia_fa_langlink(core_q),
                "translation": _translate_query_to_en(core_q),
            },
            timeout=1.2,
            grace=0.08,
        )
        if isinstance(resolution.get("wiki"), tuple):
            wiki_fa_title, wiki_en = resolution["wiki"]
            if wiki_en:
                en_query = wiki_en
        translated = resolution.get("translation")
        if en_query == core_q and isinstance(translated, str) and translated and not has_persian(translated):
            en_query = translated

    is_anime_query = (
        plan.kind == "انیمه"
        or plan.genre == "anime"
        or any(
            k in f"{raw_q.lower()} {en_query.lower()}"
            for k in ("anime", "انیمه", "انیمیشن", "animation", "naruto", "one piece", "attack on titan", "jujutsu", "demon slayer", "frieren")
        )
    )

    jobs: dict[str, object] = {
        "imdb": fetch_imdb_suggestions(en_query),
        "tvm": fetch_tvmaze_search(en_query),
    }
    if is_anime_query:
        jobs["kitsu"] = fetch_kitsu_anime(en_query)
        jobs["anilist"] = fetch_anilist_anime(en_query)
        if not is_host_on_cooldown("https://api.jikan.moe/v4/anime"):
            jobs["jikan"] = fetch_jikan_anime(en_query)

    results = await _race_results(jobs, timeout=3.4)
    merged: dict[str, TitleItem] = {}
    order: list[str] = []
    for key_name in ("imdb", "tvm", "anilist", "kitsu", "jikan"):
        for it in results.get(key_name) or []:
            k = it.imdb_id.lower() if it.imdb_id else f"t:{normalize_text(it.title_en or it.title_fa)}:{it.year[:4]}"
            if k not in merged and it.title_en:
                nt = normalize_text(it.title_en)
                for ex_k, ex_v in merged.items():
                    if normalize_text(ex_v.title_en) == nt and _titles_compatible(ex_v, it):
                        k = ex_k
                        break
            if k in merged:
                merged[k] = _merge_title_items(merged[k], it)
            else:
                merged[k] = it
                order.append(k)

    items = [merged[k] for k in order]
    if items and wiki_fa_title and not has_persian(items[0].title_fa):
        items[0] = replace(items[0], title_fa=wiki_fa_title)
    elif not items and wiki_fa_title:
        fallback_en = en_query if en_query and not has_persian(en_query) else ""
        items = [
            TitleItem(
                slug=make_slug(title_en=fallback_en, title_fa=wiki_fa_title),
                title_en=fallback_en,
                title_fa=wiki_fa_title,
                kind=plan.kind or ("انیمه" if is_anime_query else "فیلم"),
            )
        ]

    if items and (plan.kind or plan.genre or plan.year_spec):
        items = filter_titles(items, kind=plan.kind, genre=plan.genre, year_spec=plan.year_spec)

    if local_hits:
        items = _merge_trending_pools(items, local_hits, cap=max(limit, len(items) + len(local_hits)))

    if not items:
        matches = supplement_title_hits([], core_q)
        items = filter_titles(matches, kind=plan.kind, genre=plan.genre, year_spec=plan.year_spec)

    final_items = items[:limit]
    if final_items:
        _remember_titles(final_items)
        _ttl_cache_set(cache_key, final_items, ttl_s=300.0)
    return final_items


async def enrich_title(item: TitleItem) -> TitleItem:
    """Enrich a TitleItem with Wikipedia FA plot, TVMaze/Cinemeta seasons, and official YouTube trailer ID."""
    q_en = item.title_en or item.title_fa
    jobs: dict[str, object] = {}
    if not item.plot_fa or not has_persian(item.title_fa):
        jobs["wiki"] = fetch_wikipedia_fa(q_en or item.title_fa)
    if item.imdb_id:
        jobs["cinemeta"] = fetch_cinemeta_meta(item.imdb_id, kind=item.kind)
    if item.kind in ("سریال", "انیمه") and not item.seasons:
        jobs["tvm"] = fetch_tvmaze_seasons(tvmaze_id=item.tvmaze_id, imdb_id=item.imdb_id, title_en=item.title_en)

    results = await _race_results(jobs, timeout=3.8) if jobs else {}

    title_fa = item.title_fa
    plot_fa = item.plot_fa
    plot_en = item.plot_en
    rating = item.imdb_rating
    genres = item.genres
    poster_url = item.poster_url
    seasons = item.seasons
    runtime = item.runtime_minutes
    status = item.status
    trailer_yt_id = item.trailer_yt_id
    trailer_url = item.trailer_url

    wiki = results.get("wiki")
    if isinstance(wiki, tuple):
        w_title, w_plot, _w_en = wiki
        if w_title and not has_persian(title_fa):
            title_fa = w_title
        if w_plot and not plot_fa:
            plot_fa = w_plot

    cm = results.get("cinemeta")
    if isinstance(cm, dict) and cm:
        if not seasons and cm.get("seasons"):
            seasons = cm["seasons"]
        rating = rating or cm.get("imdb_rating", "")
        genres = genres or cm.get("genres", "")
        plot_en = plot_en or cm.get("plot_en", "")
        poster_url = poster_url or cm.get("poster_url", "")
        runtime = runtime or int(cm.get("runtime_minutes") or 0)
        status = status or cm.get("status", "")
        if not trailer_yt_id and cm.get("trailer_yt_id"):
            trailer_yt_id = cm["trailer_yt_id"]
            trailer_url = cm.get("trailer_url") or f"https://www.youtube.com/watch?v={trailer_yt_id}"

    tvm = results.get("tvm")
    if isinstance(tvm, tuple):
        t_seasons, t_rating, t_genres, t_plot_en = tvm
        if t_seasons and not seasons:
            seasons = t_seasons
        rating = rating or t_rating
        genres = genres or t_genres
        plot_en = plot_en or t_plot_en

    if not plot_fa and plot_en:
        translated = await _translate_to_fa(plot_en)
        if translated:
            plot_fa = translated

    return replace(
        item,
        title_fa=title_fa or item.title_en,
        plot_fa=plot_fa,
        plot_en=plot_en,
        imdb_rating=rating,
        genres=genres,
        poster_url=poster_url,
        seasons=seasons,
        runtime_minutes=runtime,
        status=status,
        trailer_yt_id=trailer_yt_id,
        trailer_url=trailer_url,
        sources=(),
    )

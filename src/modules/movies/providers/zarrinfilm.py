"""ZarrinFilm (zarinfilm.com / zarinfilm.ir) resolver — direct IMDb route + multi-mirror HTML fallback."""
from __future__ import annotations

import re

from .. import service as svc
from .base import BaseProvider, _is_real_media_row, _safe_matches, finalize_sources, resolve_html_portal

BASE_URL = "https://www.zarinfilm.com"
MIRROR_URLS: tuple[str, ...] = ("https://www.zarinfilm.com", "https://zarinfilm.ir")
MIRROR = "zarrinfilm"
_IMDB_RE = re.compile(r"^tt\d{6,10}$", re.I)


async def _resolve_by_imdb_route(
    item: svc.TitleItem,
    base_url: str,
    season: int,
    episode: int,
) -> list[svc.MediaSource]:
    """ZarinFilm serves title pages directly at `/film/{imdb_id}` and `/series/{imdb_id}`."""
    imdb_id = (getattr(item, "imdb_id", "") or "").strip()
    if not _IMDB_RE.match(imdb_id):
        return []
    route = "film" if item.is_movie else "series"
    detail_url = f"{base_url.rstrip('/')}/{route}/{imdb_id.lower()}"
    detail_html = await svc._fetch_html(detail_url, timeout_s=2.0, referer=base_url + "/")
    if not detail_html:
        return []
    try:
        parsed = await svc._parse_html(svc.parse_zarinfilm_detail_html, detail_html, detail_url)
    except Exception:
        return []
    if not isinstance(parsed, dict):
        return []
    if not _safe_matches(item, parsed) and imdb_id.lower() not in (parsed.get("imdb_id") or "").lower():
        return []
    sources = [
        row
        for row in (parsed.get("sources") or [])
        if isinstance(row, svc.MediaSource) and _is_real_media_row(row)
    ]
    return finalize_sources(
        item,
        sources,
        mirror=MIRROR,
        censorship=svc.CENSORSHIP_UNCENSORED,
        season=season,
        episode=episode,
        page_url=detail_url,
    )


class ZarrinFilmProvider(BaseProvider):
    name = "zarrinfilm"
    display_name = "ZarrinFilm"
    is_censored = False
    timeout = 6
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        for base in MIRROR_URLS:
            direct = await _resolve_by_imdb_route(item, base, season, episode)
            if direct:
                return direct
        for base in MIRROR_URLS:
            rows = await resolve_html_portal(
                item,
                season,
                episode,
                base_url=base,
                search_parser=svc.parse_zarinfilm_search_html,
                detail_parser=svc.parse_zarinfilm_detail_html,
                mirror=MIRROR,
                censorship=svc.CENSORSHIP_UNCENSORED,
                timeout_s=2.0,
            )
            if rows:
                return rows
        return []


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    return await ZarrinFilmProvider().resolve(item, season, episode)

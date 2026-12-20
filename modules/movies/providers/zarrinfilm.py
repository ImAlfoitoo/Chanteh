"""ZarrinFilm (zarinfilm.com) resolver — uncensored via dedicated parsers."""
from __future__ import annotations

from .. import service as svc
from .base import BaseProvider, resolve_html_portal

BASE_URL = "https://www.zarinfilm.com"
MIRROR = "zarrinfilm"


class ZarrinFilmProvider(BaseProvider):
    name = "zarrinfilm"
    display_name = "ZarrinFilm"
    is_censored = False
    timeout = 6
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        return await resolve_html_portal(
            item,
            season,
            episode,
            base_url=BASE_URL,
            search_parser=svc.parse_zarinfilm_search_html,
            detail_parser=svc.parse_zarinfilm_detail_html,
            mirror=MIRROR,
            censorship=svc.CENSORSHIP_UNCENSORED,
            timeout_s=2.2,
        )


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    return await ZarrinFilmProvider().resolve(item, season, episode)

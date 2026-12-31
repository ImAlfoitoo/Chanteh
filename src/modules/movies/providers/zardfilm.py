"""ZardFilm (zardfilm.in) resolver — uncensored catalog via service parsers.

Async search (WordPress ``?s=``) falls back to the public homepage cards;
the detail page is parsed with the generic Persian movie parser. Foreign
details often answer HTTP 451 and paywalled pages expose no direct media,
so those truthfully return ``[]``.
"""
from __future__ import annotations

from .. import service as svc
from .base import BaseProvider, resolve_html_portal

BASE_URL = "https://zardfilm.in"
MIRROR = "zardfilm"


class ZardFilmProvider(BaseProvider):
    name = "zardfilm"
    display_name = "ZardFilm"
    is_censored = False
    timeout = 5
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        return await resolve_html_portal(
            item,
            season,
            episode,
            base_url=BASE_URL,
            search_parser=svc.parse_zardfilm_search_html,
            detail_parser=svc.parse_persian_movie_page_html,
            mirror=MIRROR,
            censorship=svc.CENSORSHIP_UNCENSORED,
            timeout_s=2.2,
            fallback_home=True,
        )


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    return await ZardFilmProvider().resolve(item, season, episode)

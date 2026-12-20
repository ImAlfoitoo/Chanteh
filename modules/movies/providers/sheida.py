"""Sheida resolver — censored, via the Televika (Filimo-platform) API.

``sheyda.tv`` itself is an Angular shell; its catalogue is served by the
Televika platform, whose ``searchrecom`` endpoint is POST-only. The shared
GET-only helper therefore returns ``[]`` unless a public payload exposes a
real direct media URL.
"""
from __future__ import annotations

from .. import service as svc
from .base import BaseProvider, platform_hits, resolve_json_platform

BASE_URL = "https://www.televika.com"
SEARCH_API = "https://www.televika.com/api/en/v1/movie/movie/searchrecom"
DETAIL_API = "https://www.televika.com/api/en/v1/movie/movie/get/"
MIRROR = "sheida"


def parse_filimo_search_json(data: object) -> list[dict]:
    """Normalize nested Televika search JSON into comparable hit records."""
    return platform_hits(data)


# Clearer alias for this provider's own payload shape.
parse_sheida_search_json = parse_filimo_search_json


class SheidaProvider(BaseProvider):
    name = "sheida"
    display_name = "Sheida"
    is_censored = True
    timeout = 5
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        return await resolve_json_platform(
            item,
            season,
            episode,
            base_url=BASE_URL,
            search_api=SEARCH_API,
            mirror=MIRROR,
            censorship=svc.CENSORSHIP_CENSORED,
            detail_api=DETAIL_API,
            timeout_s=2.2,
        )


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    return await SheidaProvider().resolve(item, season, episode)

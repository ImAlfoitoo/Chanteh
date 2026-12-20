"""Filimo (filimo.com) resolver — censored movies/series.

The public ``searchrecom`` endpoint is POST-only (GET answers 405), so the
shared GET-only platform helper truthfully returns ``[]`` unless a public
JSON payload ever exposes a real direct media URL. Page/streaming links
are never returned as downloads.
"""
from __future__ import annotations

from .. import service as svc
from .base import BaseProvider, platform_hits, resolve_json_platform

BASE_URL = "https://www.filimo.com"
SEARCH_API = "https://www.filimo.com/api/fa/v1/movie/movie/searchrecom"
DETAIL_API = "https://www.filimo.com/api/fa/v1/movie/movie/get/"
MIRROR = "filimo"


def parse_filimo_search_json(data: object) -> list[dict]:
    """Normalize nested Filimo search JSON into comparable hit records."""
    return platform_hits(data)


class FilimoProvider(BaseProvider):
    name = "filimo"
    display_name = "Filimo"
    is_censored = True
    timeout = 3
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
            timeout_s=2.0,
        )


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    return await FilimoProvider().resolve(item, season, episode)

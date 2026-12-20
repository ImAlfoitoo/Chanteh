"""Tehran DubShow (tehrandubshow.com) dub resolver.

WordPress portfolio pages for this studio expose external mirror/Aparat
links rather than direct media files. The adapter therefore returns fresh
``AUDIO_DUB`` rows only when an official studio page actually exposes a
real direct media URL; otherwise it truthfully returns ``[]``.
"""
from __future__ import annotations

from .. import service as svc
from .base import BaseProvider, resolve_html_portal

BASE_URL = "https://tehrandubshow.com"
MIRROR = "tehran_dubshow"
STUDIO_NAMES = ("تهران دابشو", "Tehran Dub Show", "TehranDubShow")
STUDIO_HOSTS = ("tehrandubshow.com",)


class TehranDubshowProvider(BaseProvider):
    name = "tehran_dubshow"
    display_name = "Tehran DubShow"
    is_censored = True
    timeout = 5.5
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        return await resolve_html_portal(
            item,
            season,
            episode,
            base_url=BASE_URL,
            search_parser=svc.parse_persian_search_results_html,
            detail_parser=svc.parse_persian_movie_page_html,
            mirror=MIRROR,
            label="دوبله تهران دابشو",
            censorship=svc.CENSORSHIP_CENSORED,
            audio_tag=svc.AUDIO_DUB,
            studio_names=STUDIO_NAMES,
            studio_hosts=STUDIO_HOSTS,
            timeout_s=2.4,
        )


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    return await TehranDubshowProvider().resolve(item, season, episode)

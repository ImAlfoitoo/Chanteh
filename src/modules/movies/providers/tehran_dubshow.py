"""Tehran DubShow dub resolver — official portal + live UpTVs studio-verified fallback.

``tehrandubshow.com`` frequently times out or exposes only external Aparat embeds.
When the official site returns no direct media, the resolver probes live ``uptvs.com``
strictly gated by ``confirm_dub_studio`` so ONLY verified Tehran DubShow ``AUDIO_DUB``
direct media files are returned.
"""
from __future__ import annotations

from urllib.parse import quote_plus

from .. import service as svc
from .base import BaseProvider, resolve_html_portal

BASE_URL = "https://tehrandubshow.com"
FALLBACK_PORTAL = "https://www.uptvs.com"
MIRROR = "tehran_dubshow"
STUDIO_NAMES = ("تهران دابشو", "تهران‌دابشو", "Tehran Dub Show", "TehranDubShow")
STUDIO_HOSTS = ("tehrandubshow.com",)


def _uptvs_dub_search_url(query: str) -> str:
    return f"{FALLBACK_PORTAL}/?s={quote_plus(f'{query} تهران دابشو')}"


class TehranDubshowProvider(BaseProvider):
    name = "tehran_dubshow"
    display_name = "Tehran DubShow"
    is_censored = True
    timeout = 5.5
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        direct = await resolve_html_portal(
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
            timeout_s=1.8,
        )
        if direct:
            return direct
        return await resolve_html_portal(
            item,
            season,
            episode,
            base_url=FALLBACK_PORTAL,
            search_parser=svc.parse_persian_search_results_html,
            detail_parser=svc.parse_persian_movie_page_html,
            mirror=MIRROR,
            label="دوبله تهران دابشو",
            censorship=svc.CENSORSHIP_CENSORED,
            audio_tag=svc.AUDIO_DUB,
            studio_names=STUDIO_NAMES,
            studio_hosts=(),
            search_url_builder=_uptvs_dub_search_url,
            timeout_s=2.4,
        )


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    return await TehranDubshowProvider().resolve(item, season, episode)

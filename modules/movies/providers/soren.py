"""Soren (sorenvhs.ir) dub resolver — studio-confirmed ``AUDIO_DUB`` only.

The VOD catalogue is paid (``isPaid``/``is_paid``) and its ``rest_api``
search currently errors, so the adapter returns ``[]`` unless fresh public
JSON exposes a real direct media URL for a confirmed Soren release.
"""
from __future__ import annotations

from .. import service as svc
from .base import (
    BaseProvider,
    _gregorian_year,
    _safe_matches,
    confirm_dub_studio,
    finalize_sources,
    media_sources_from_data,
    pick_best_hit,
    search_queries,
)

BASE_URL = "https://sorenvhs.ir"
API_BASE = "https://sorenvhs.ir/rest_api"
SEARCH_API = f"{API_BASE}/v104/search"
DETAIL_API = f"{API_BASE}/v105/single_details"
MIRROR = "soren"
STUDIO_NAMES = ("دوبله سورن", "سورن", "Soren VOD", "Soren")
STUDIO_HOSTS = ("sorenvhs.ir",)


def _soren_hits(data: object) -> list[dict]:
    """Collect Soren catalogue objects (slug + title) from nested JSON."""
    hits: list[dict] = []
    seen: set[str] = set()

    def walk(node: object, depth: int = 0) -> None:
        if depth > 10 or len(hits) >= 24:
            return
        if isinstance(node, dict):
            slug = str(node.get("slug") or "").strip()
            title = str(node.get("title") or node.get("name") or node.get("original_name") or "").strip()
            if slug and title and slug not in seen:
                seen.add(slug)
                raw_type = str(node.get("type") or "").lower()
                is_series = bool(node.get("isSeries") or node.get("is_series") or raw_type in ("series", "tvseries"))
                hits.append(
                    {
                        "url": f"{BASE_URL}/watch/{slug}",
                        "title": title[:160],
                        "title_fa": title if svc.has_persian(title) else "",
                        "title_en": "" if svc.has_persian(title) else title[:120],
                        "year": _gregorian_year(node.get("year") or node.get("release_year") or ""),
                        "kind": "سریال" if is_series else "فیلم",
                        "imdb_id": "",
                        "_raw": node,
                        "_slug": slug,
                    }
                )
            for child in node.values():
                walk(child, depth + 1)
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child, depth + 1)

    walk(data)
    return hits


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    for query in search_queries(item):
        try:
            data = await svc._fetch_json(SEARCH_API, params={"q": query}, timeout_s=2.0)
        except Exception:
            data = None
        if data is None:
            continue
        hit = pick_best_hit(item, _soren_hits(data))
        if not hit:
            continue
        raw = hit.get("_raw") or {}
        if not confirm_dub_studio(
            f"{raw} {hit.get('title') or ''}",
            (str(hit.get("url") or ""), BASE_URL + "/"),
            names=STUDIO_NAMES,
            hosts=STUDIO_HOSTS,
        ):
            continue
        sources = media_sources_from_data(raw, str(hit.get("url") or BASE_URL), skip_paid=True)
        if not sources and hit.get("_slug"):
            try:
                detail_data = await svc._fetch_json(
                    DETAIL_API, params={"slug": str(hit["_slug"])}, timeout_s=1.5
                )
            except Exception:
                detail_data = None
            if detail_data is not None:
                sources = media_sources_from_data(detail_data, str(hit.get("url") or BASE_URL), skip_paid=True)
        rows = finalize_sources(
            item,
            sources,
            mirror=MIRROR,
            label="دوبله سورن",
            censorship=svc.CENSORSHIP_CENSORED,
            audio_tag=svc.AUDIO_DUB,
            season=season,
            episode=episode,
            page_url=str(hit.get("url") or BASE_URL),
        )
        if rows:
            return rows
        if _safe_matches(item, hit):
            # Exact Soren release found, but paid / no public direct media.
            return []
    return []


class SorenProvider(BaseProvider):
    name = "soren"
    display_name = "Soren"
    is_censored = True
    timeout = 4.5
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        return await resolve(item, season, episode)

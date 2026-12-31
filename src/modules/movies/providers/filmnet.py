"""FilmNet (tv.filmnet.ir) resolver — censored, Next.js ``__NEXT_DATA__``.

Search pages and detail pages are server-rendered Next.js documents.
Detail JSON exposes ``video_files`` profiles (``primary_file`` is a bool,
not a URL) and purchase pricing, so in practice no public direct media URL
is returned; the adapter extracts one only if a real media URL appears.
"""
from __future__ import annotations

import json
import re
from urllib.parse import quote_plus, urljoin

from .. import service as svc
from .base import (
    BaseProvider,
    _safe_matches,
    finalize_sources,
    media_sources_from_data,
    pick_best_hit,
    search_queries,
)

BASE_URL = "https://tv.filmnet.ir"
MIRROR = "filmnet"
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_CONTENTS_HREF_RE = re.compile(r'href="((?:https?://[^"/]+)?/contents/([^"/\s]+)/([^"\'\s<>]+))"')


def _next_data(page_html: str) -> dict | None:
    match = _NEXT_DATA_RE.search(page_html or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _kind_for(type_raw: str, slug: str) -> str:
    raw = (type_raw or "").lower()
    if raw in ("series", "serial", "episode"):
        return "سریال"
    if raw in ("single_video", "movie", "film"):
        return "فیلم"
    if re.search(r"S\d{1,2}[\s._\-]*E\d{1,3}", slug or "", re.I):
        return "سریال"
    return ""


def _hit_from_node(node: dict, base_url: str) -> dict:
    slug = str(node.get("slug") or "").strip()
    short_id = str(node.get("short_id") or "").strip()
    title = str(node.get("title") or "").strip()
    original = str(node.get("original_name") or "").strip()
    return {
        "url": f"{base_url.rstrip('/')}/contents/{short_id}/{slug}",
        "title": title or original or slug.replace("-", " "),
        "title_fa": title if svc.has_persian(title) else "",
        "title_en": original,
        # FilmNet years are Jalali (1402...); omitting avoids false conflicts
        # with the Gregorian year of the requested title.
        "year": "",
        "kind": _kind_for(str(node.get("type") or ""), slug),
        "imdb_id": "",
        "mirror": "tv.filmnet.ir",
        "censorship": svc.CENSORSHIP_CENSORED,
    }


def parse_filmnet_search_html(page_html: str, base_url: str = BASE_URL) -> list[dict]:
    """Collect content hits from Next.js JSON plus rendered ``/contents/`` anchors."""
    hits: list[dict] = []
    seen: set[str] = set()
    data = _next_data(page_html)
    if data is not None:
        page_props = (data.get("props") or {}).get("pageProps") or {}

        def walk(node: object, depth: int = 0) -> None:
            if depth > 10 or len(hits) >= 32:
                return
            if isinstance(node, dict):
                if node.get("short_id") and node.get("slug"):
                    hit = _hit_from_node(node, base_url)
                    if hit["url"] not in seen:
                        seen.add(hit["url"])
                        hits.append(hit)
                for child in node.values():
                    walk(child, depth + 1)
            elif isinstance(node, list):
                for child in node:
                    walk(child, depth + 1)

        walk(page_props)

    for href, _short_id, slug in _CONTENTS_HREF_RE.findall(page_html or ""):
        url = urljoin(base_url, href)
        if url in seen:
            continue
        seen.add(url)
        clean_slug = slug.rstrip("/")
        hits.append(
            {
                "url": url,
                "title": clean_slug.replace("-", " "),
                "title_fa": "",
                "title_en": clean_slug.replace("-", " "),
                "year": "",
                "kind": _kind_for("", clean_slug),
                "imdb_id": "",
                "mirror": "tv.filmnet.ir",
                "censorship": svc.CENSORSHIP_CENSORED,
            }
        )
        if len(hits) >= 32:
            break
    return hits


def parse_filmnet_detail_html(page_html: str, page_url: str = BASE_URL) -> dict:
    """Parse a FilmNet content page: identity, direct sources, episode pages."""
    data = _next_data(page_html)
    page_props = ((data or {}).get("props") or {}).get("pageProps") or {}
    content = page_props.get("content")
    if not isinstance(content, dict):
        aggregate = page_props.get("aggregate") if isinstance(page_props.get("aggregate"), dict) else {}
        content = aggregate.get("video_content") if isinstance(aggregate.get("video_content"), dict) else {}
    title = str(content.get("title") or "")
    original = str(content.get("original_name") or "")
    slug = str(content.get("slug") or "")
    sources = media_sources_from_data(content.get("video_files"), page_url)
    if page_props.get("seasons") is not None:
        sources += media_sources_from_data(page_props.get("seasons"), page_url)
    if isinstance(content.get("episodes"), (list, dict)):
        sources += media_sources_from_data(content.get("episodes"), page_url)

    episodes: list[dict] = []
    seen_ep: set[str] = set()

    def walk_episodes(node: object, depth: int = 0) -> None:
        if depth > 10:
            return
        if isinstance(node, dict):
            ep_slug = str(node.get("slug") or "")
            short_id = str(node.get("short_id") or "")
            if short_id and ep_slug:
                ep_title = str(node.get("title") or node.get("original_name") or "")
                ep_season, ep_no = svc.extract_season_episode(f"{ep_slug} {ep_title}")
                if ep_no:
                    ep_url = f"{BASE_URL}/contents/{short_id}/{ep_slug.strip()}"
                    if ep_url not in seen_ep:
                        seen_ep.add(ep_url)
                        episodes.append(
                            {"url": ep_url, "title": ep_title, "season": ep_season, "episode": ep_no}
                        )
            for child in node.values():
                walk_episodes(child, depth + 1)
        elif isinstance(node, list):
            for child in node:
                walk_episodes(child, depth + 1)

    walk_episodes(page_props)
    return {
        "url": page_url,
        "title": title or original,
        "title_fa": title if svc.has_persian(title) else "",
        "title_en": original,
        "year": "",
        "kind": _kind_for(str(content.get("type") or ""), slug),
        "imdb_id": "",
        "sources": sources,
        "_episodes": episodes,
        "censorship": svc.CENSORSHIP_CENSORED,
    }


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    for query in search_queries(item):
        search_url = f"{BASE_URL}/search?q={quote_plus(query)}"
        page_html = await svc._fetch_html(search_url, timeout_s=2.0)
        if not page_html:
            continue
        try:
            hits = await svc._parse_html(parse_filmnet_search_html, page_html, BASE_URL)
        except Exception:
            hits = []
        hit = pick_best_hit(item, hits or [])
        if not hit or not hit.get("url"):
            continue
        detail_url = str(hit["url"])
        detail_html = await svc._fetch_html(detail_url, timeout_s=2.0, referer=search_url)
        if not detail_html:
            continue
        try:
            parsed = await svc._parse_html(parse_filmnet_detail_html, detail_html, detail_url)
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            continue
        if not (_safe_matches(item, hit) or _safe_matches(item, parsed)):
            continue
        rows = finalize_sources(
            item,
            parsed.get("sources") or [],
            mirror=MIRROR,
            censorship=svc.CENSORSHIP_CENSORED,
            season=season,
            episode=episode,
            page_url=detail_url,
        )
        if rows:
            return rows
        # Series page without the requested episode file: open that episode page.
        if season or episode:
            for ep in parsed.get("_episodes") or []:
                if (ep.get("season"), ep.get("episode")) != (season, episode):
                    continue
                if ep.get("url") == detail_url:
                    continue
                ep_html = await svc._fetch_html(str(ep["url"]), timeout_s=2.0, referer=detail_url)
                if not ep_html:
                    continue
                try:
                    ep_parsed = await svc._parse_html(parse_filmnet_detail_html, ep_html, str(ep["url"]))
                except Exception:
                    ep_parsed = None
                if isinstance(ep_parsed, dict):
                    rows = finalize_sources(
                        item,
                        ep_parsed.get("sources") or [],
                        mirror=MIRROR,
                        censorship=svc.CENSORSHIP_CENSORED,
                        season=season,
                        episode=episode,
                        page_url=str(ep["url"]),
                    )
                    if rows:
                        return rows
                break
        # Exact title found, but the content is purchase-gated / has no direct URL.
        return []
    return []


class FilmNetProvider(BaseProvider):
    name = "filmnet"
    display_name = "FilmNet"
    is_censored = True
    timeout = 4
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        return await resolve(item, season, episode)

"""AniPlus resolver — uncensored anime.

Tries the aniplus.my/pro site flow (service parsers) first, then the public
``@aniplus`` Telegram channel. Only real direct media URLs are returned;
mini-bot deep links and channel page links are never downloads.
"""
from __future__ import annotations

from urllib.parse import quote_plus, urlparse

from bs4 import BeautifulSoup

from .. import service as svc
from .base import (
    BaseProvider,
    _safe_matches,
    direct_sources_from_html,
    finalize_sources,
    pick_best_hit,
    resolve_html_portal,
    search_queries,
)

BASE_URL = "https://aniplus.my"
CHANNEL_URL = "https://t.me/s/aniplus"
BOT_USERNAME = "AniPlusMiniBot"
MIRROR = "aniplus"


def parse_aniplus_channel_html(page_html: str, base_url: str = CHANNEL_URL) -> list[dict]:
    """Parse AniPlus Telegram channel search results (``.tgme_widget_message``)."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    results: list[dict] = []
    for msg in soup.select(".tgme_widget_message"):
        post_url = ""
        data_post = str(msg.get("data-post") or "")
        if data_post:
            post_url = f"https://t.me/s/{data_post}"
        if not post_url:
            link = msg.select_one(".tgme_widget_message_date a[href]")
            post_url = str(link.get("href") or "") if link else ""
        if not post_url:
            continue
        text_el = msg.select_one(".tgme_widget_message_text")
        text = text_el.get_text(" ", strip=True) if text_el else ""
        bold = msg.select_one(".tgme_widget_message_text b, .tgme_widget_message_text strong")
        title = bold.get_text(" ", strip=True) if bold else (text.split("\n")[0][:120] if text else "")
        results.append(
            {
                "url": post_url,
                "title": title or text[:120],
                "title_fa": title if svc.has_persian(title) else "",
                "title_en": "" if svc.has_persian(title) else title,
                "text": text[:500],
            }
        )
    return results


def parse_aniplus_post_html(page_html: str, page_url: str = CHANNEL_URL + "/") -> dict:
    """Extract only real direct media URLs from the matched Telegram post."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    messages = soup.select(".tgme_widget_message")
    post_id = urlparse(page_url or "").path.rstrip("/").rsplit("/", 1)[-1]
    if messages and post_id.isdigit():
        matched = [m for m in messages if str(m.get("data-post") or "").endswith(f"/{post_id}")]
        if matched:
            messages = matched
    fragment = "".join(str(m) for m in messages) if messages else (page_html or "")
    sources = direct_sources_from_html(fragment, page_url)
    return {"sources": sources, "audio_tag": svc.AUDIO_SUB}


async def _resolve_telegram(item: svc.TitleItem, season: int, episode: int) -> list[svc.MediaSource]:
    for query in search_queries(item):
        search_url = f"{CHANNEL_URL}?q={quote_plus(query)}"
        search_html = await svc._fetch_html(search_url, timeout_s=2.2)
        if not search_html:
            continue
        try:
            hits = await svc._parse_html(parse_aniplus_channel_html, search_html, CHANNEL_URL)
        except Exception:
            hits = []
        hit = pick_best_hit(item, hits or [])
        if not hit or not hit.get("url"):
            continue
        post_url = str(hit["url"])
        post_html = await svc._fetch_html(post_url, timeout_s=2.2, referer=search_url)
        try:
            parsed = await svc._parse_html(
                parse_aniplus_post_html, post_html or search_html, post_url
            )
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            continue
        rows = finalize_sources(
            item,
            parsed.get("sources") or [],
            mirror=MIRROR,
            censorship=svc.CENSORSHIP_UNCENSORED,
            default_audio=svc.AUDIO_SUB,
            season=season,
            episode=episode,
            page_url=post_url,
        )
        if rows:
            return rows
        if _safe_matches(item, hit):
            return []
    return []


async def resolve(item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
    rows = await resolve_html_portal(
        item,
        season,
        episode,
        base_url=BASE_URL,
        search_parser=svc.parse_aniplus_search_html,
        detail_parser=svc.parse_aniplus_detail_html,
        mirror=MIRROR,
        censorship=svc.CENSORSHIP_UNCENSORED,
        default_audio=svc.AUDIO_SUB,
        timeout_s=1.8,
    )
    if rows:
        return rows
    return await _resolve_telegram(item, season, episode)


class AniPlusProvider(BaseProvider):
    name = "aniplus"
    display_name = "AniPlus"
    is_censored = False
    timeout = 7
    base_url = BASE_URL

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        return await resolve(item, season, episode)

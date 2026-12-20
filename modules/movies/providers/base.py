"""Shared helpers for async movie provider adapters.

Every adapter exposes ``async def resolve(item, season=0, episode=0)`` and
returns fresh ``MediaSource`` rows only for real, public direct media URLs.
Parsed page identity is bound with ``title_key``; signed URLs are never cached.
"""
from __future__ import annotations

import html
import re
from typing import Any, Iterable
from urllib.parse import quote_plus, unquote, urljoin, urlparse

from bs4 import BeautifulSoup

from .. import service as svc

MEDIA_EXT_RE = re.compile(r"\.(?:mp4|mkv|m4v|avi|mov|webm|m3u8|mpd)(?:[?#].*)?$", re.I)
TRAILER_RE = re.compile(r"\btrailer\b|\bteaser\b|تریلر|تیزر|پیش[\s\u200c]*نمایش", re.I)
_URL_RE = re.compile(r"(?:https?:)?//[^\"'\s<>\\]+|/[^\"'\s<>\\]+")


class BaseProvider:
    """Lightweight compatibility base for provider adapters."""

    name: str = ""
    display_name: str = ""
    is_censored: bool = False
    timeout: float = 10
    base_url: str = ""

    async def resolve(self, item: svc.TitleItem, season: int = 0, episode: int = 0) -> list[svc.MediaSource]:
        # Compatibility default: a bare provider has no sources to offer.
        # Real adapters override this with their own async resolve().
        return []

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}: {self.display_name or self.name}>"


def search_queries(item: svc.TitleItem) -> list[str]:
    """Return distinct non-empty title queries, preferring Persian then English."""
    out: list[str] = []
    for value in (getattr(item, "title_fa", ""), getattr(item, "title_en", "")):
        q = (value or "").strip()
        if q and q not in out:
            out.append(q)
    return out


def _media_url_from_text(raw: str, base_url: str = "") -> str:
    if not raw:
        return ""
    candidate = html.unescape(str(raw)).strip().replace("\\/", "/")
    if not candidate or candidate.lower().startswith(("javascript:", "mailto:", "tel:", "#")):
        return ""
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif base_url and not candidate.startswith(("http://", "https://")):
        candidate = urljoin(base_url, candidate)
    if not svc.is_public_http_url(candidate, require_tld=True):
        return ""
    decoded = unquote(candidate)
    if not MEDIA_EXT_RE.search(decoded):
        return ""
    if TRAILER_RE.search(decoded):
        return ""
    return candidate


def extract_media_urls(value: Any, base_url: str = "") -> list[str]:
    """Recursively collect public direct-media URLs from strings/dicts/lists."""
    found: list[str] = []

    def add(url: str) -> None:
        clean = _media_url_from_text(url, base_url)
        if clean and clean not in found:
            found.append(clean)

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(node, dict):
            for child in node.values():
                walk(child, depth + 1)
        elif isinstance(node, (list, tuple, set)):
            for child in node:
                walk(child, depth + 1)
        elif isinstance(node, str):
            text = html.unescape(node).replace("\\/", "/")
            stripped = text.strip()
            if "://" in stripped and MEDIA_EXT_RE.search(unquote(stripped)) and " " not in stripped:
                add(stripped)
            for match in _URL_RE.findall(text):
                add(match)

    walk(value)
    return found


def direct_sources_from_html(
    page_html: str,
    page_url: str,
    *,
    default_season: int = 0,
) -> list[svc.MediaSource]:
    """Extract direct media links from HTML anchors, players, and embedded JSON."""
    if not page_html or len(page_html.strip()) < 20:
        return []
    out: list[svc.MediaSource] = []
    seen: set[str] = set()

    def add(url: str, context: str = "") -> None:
        clean = _media_url_from_text(url, page_url)
        if not clean or clean in seen:
            return
        if TRAILER_RE.search(f"{context} {clean}"):
            return
        seen.add(clean)
        decoded = unquote(clean)
        text = svc.strip_html(context)
        combined = f"{text} {decoded}"
        quality = svc.normalize_quality(combined) or svc.normalize_quality(decoded) or "720p"
        audio = svc.detect_audio_tag(combined)
        season, episode = svc.extract_season_episode(f"{combined}", default_season=default_season)
        size_label, size_bytes = svc._parse_size_label(combined)
        host = (urlparse(page_url).hostname or "").lower()
        out.append(
            svc.MediaSource(
                url=clean,
                quality=quality,
                audio_tag=audio,
                season=season,
                episode=episode,
                size_label=size_label,
                size_bytes=size_bytes,
                mirror=host,
                page_url=page_url,
                label=" · ".join(p for p in (quality, audio, size_label) if p),
            )
        )

    try:
        soup = BeautifulSoup(page_html, "html.parser")
    except Exception:
        soup = None

    if soup is not None:
        for tag in soup.find_all(["a", "video", "source", "button"]):
            attrs = (
                "href", "src", "data-src", "data-url", "data-href", "data-link",
                "data-download", "data-download-url", "data-file",
            )
            ctx = " ".join(
                part for part in (
                    text_value(tag),
                    str(tag.get("title") or ""),
                    str(tag.get("aria-label") or ""),
                    str(tag.get("alt") or ""),
                ) if part
            )
            if ctx and len(ctx) < 260:
                parent = tag.parent
                if parent is not None and getattr(parent, "name", "") in ("li", "tr", "p", "div", "article"):
                    parent_ctx = text_value(parent)
                    if len(parent_ctx) < 420:
                        ctx = f"{ctx} {parent_ctx}"
            for attr in attrs:
                raw = tag.get(attr)
                if not raw:
                    continue
                href = urljoin(page_url, html.unescape(str(raw)).strip()) if page_url else str(raw).strip()
                # Redirect wrappers can expose an ordinary direct media query parameter.
                for key in ("url", "download", "file", "link"):
                    try:
                        from urllib.parse import parse_qs

                        val = (parse_qs(urlparse(href).query).get(key) or [""])[0]
                    except Exception:
                        val = ""
                    if val.startswith(("http://", "https://")) and MEDIA_EXT_RE.search(unquote(val)):
                        href = val
                        break
                add(href, ctx)

    for media_url in extract_media_urls(page_html, page_url):
        add(media_url)
    return out


def text_value(node: Any) -> str:
    try:
        return svc.strip_html(node.get_text(" ", strip=True))
    except Exception:
        return ""


def pick_best_hit(item: svc.TitleItem, hits: Iterable[dict], *, require_exact: bool = False) -> dict | None:
    """Choose the hit that genuinely corresponds to the requested title/year."""
    if not hits:
        return None
    title_en = svc.normalize_text(item.title_en or "")
    title_fa = svc.normalize_text(item.title_fa or "")
    year = str(item.year or "")[:4]
    wanted_year = year if re.fullmatch(r"\d{4}", year) else ""
    best: tuple[float, int, dict] | None = None
    for idx, hit in enumerate(hits):
        if not isinstance(hit, dict):
            continue
        score = 0.0
        try:
            exact = svc._matches_title(item, hit)
        except Exception:
            exact = False
        if exact:
            score += 100.0
        hit_probe = " ".join(
            str(hit.get(k) or "") for k in ("title", "title_fa", "title_en")
        )
        hit_norm = svc.normalize_text(svc.to_ascii_digits(hit_probe))
        hit_year_match = re.search(r"\b((?:13|14|19|20)\d{2})\b", hit_norm)
        hit_year = hit_year_match.group(1) if hit_year_match else str(hit.get("year") or "")[:4]
        if wanted_year and hit_year and hit_year != wanted_year:
            if exact:
                # A conflicting year always loses even when a title string looks similar.
                score -= 200.0
            else:
                continue
        if title_en and title_en in hit_norm:
            score += 45.0
        if title_fa and title_fa in hit_norm:
            score += 45.0
        if wanted_year and hit_year == wanted_year:
            score += 8.0
        hit_kind = str(hit.get("kind") or "").strip()
        if hit_kind and item.kind and hit_kind == item.kind:
            score += 4.0
        if item.is_movie and hit_kind in ("سریال", "انیمه"):
            score -= 30.0
        if not exact and not require_exact:
            # Require a real title containment, not just a weak year/kind match.
            if not ((title_en and title_en in hit_norm) or (title_fa and title_fa in hit_norm)):
                continue
        elif require_exact and not exact:
            continue
        if score <= 0:
            continue
        candidate = (score, -idx, hit)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    return best[2] if best else None


def confirm_dub_studio(
    text: str,
    urls: Iterable[str] = (),
    *,
    names: Iterable[str] = (),
    hosts: Iterable[str] = (),
) -> bool:
    """Confirm that a result comes from the named dubbing studio."""
    norm_text = svc.normalize_text(text or "")
    for name in names:
        needle = svc.normalize_text(name or "")
        if needle and needle in norm_text:
            return True
    for url in urls:
        host = (urlparse(str(url or "")).hostname or "").lower().removeprefix("www.")
        if not host:
            continue
        for official in hosts:
            official_host = str(official or "").lower().removeprefix("www.")
            if official_host and (host == official_host or host.endswith("." + official_host)):
                return True
    return False


def finalize_sources(
    item: svc.TitleItem,
    sources: Iterable[svc.MediaSource],
    *,
    mirror: str,
    label: str = "",
    censorship: str = "",
    audio_tag: str | None = None,
    default_audio: str = "",
    season: int = 0,
    episode: int = 0,
    page_url: str = "",
    title_key: str = "",
) -> list[svc.MediaSource]:
    """Return fresh, bound MediaSource rows for real direct media only."""
    bound_key = title_key or svc._title_cache_key(item)
    out: list[svc.MediaSource] = []
    seen: set[tuple[str, int, int]] = set()
    for row in sources:
        if not isinstance(row, svc.MediaSource):
            continue
        if not row.is_direct_media or TRAILER_RE.search(row.url):
            continue
        sel_season, sel_episode = int(row.season or 0), int(row.episode or 0)
        if item.is_movie:
            if sel_season or sel_episode:
                continue
            sel_season = sel_episode = 0
        else:
            if season or episode:
                if not (sel_season or sel_episode):
                    sel_season, sel_episode = int(season or 0), int(episode or 0)
                elif (sel_season, sel_episode) != (int(season or 0), int(episode or 0)):
                    continue
            elif sel_season == 0 and sel_episode > 0:
                sel_season = 1
        row_audio = audio_tag or row.audio_tag or default_audio or svc.AUDIO_ORIG
        if row_audio == svc.AUDIO_ORIG and default_audio:
            row_audio = default_audio
        row_censor = censorship or row.censorship or svc.portal_censorship(row.page_url or row.url or mirror)
        clean_url = row.url.strip()
        key = (clean_url, sel_season, sel_episode)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            svc.MediaSource(
                url=clean_url,
                quality=svc.normalize_quality(row.quality) or row.quality,
                audio_tag=row_audio,
                season=sel_season,
                episode=sel_episode,
                size_label=row.size_label,
                size_bytes=row.size_bytes,
                mirror=mirror,
                page_url=row.page_url or page_url,
                label=row.label or label,
                censorship=row_censor,
                title_key=bound_key,
            )
        )
    return svc.sort_sources(out)


def _safe_matches(item: svc.TitleItem, record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    try:
        return bool(svc._matches_title(item, record))
    except Exception:
        return False


def _is_real_media_row(row: svc.MediaSource) -> bool:
    if not row.url:
        return False
    decoded = unquote(row.url)
    return bool(MEDIA_EXT_RE.search(decoded))


async def resolve_html_portal(
    item: svc.TitleItem,
    season: int = 0,
    episode: int = 0,
    *,
    base_url: str,
    search_parser,
    detail_parser,
    mirror: str,
    censorship: str = "",
    timeout_s: float = 2.2,
    search_url_builder=None,
    studio_names: Iterable[str] = (),
    studio_hosts: Iterable[str] = (),
    audio_tag: str | None = None,
    default_audio: str = "",
    fallback_home: bool = False,
    label: str = "",
) -> list[svc.MediaSource]:
    """Shared search -> best hit -> detail flow for HTML portals.

    Returns fresh direct-media rows only. An exactly matched title whose
    detail page exposes no public direct media (paywall/login/451) yields
    ``[]`` immediately instead of misrepresenting page links as downloads.
    """
    for query in search_queries(item):
        search_url = (
            search_url_builder(query)
            if search_url_builder is not None
            else svc.build_mirror_search_url(base_url, query)
        )
        hit: dict | None = None
        used_url = search_url
        for attempt in range(2 if fallback_home else 1):
            page_url_try = search_url if attempt == 0 else base_url
            page_html = await svc._fetch_html(page_url_try, timeout_s=timeout_s)
            if not page_html:
                continue
            try:
                hits = await svc._parse_html(search_parser, page_html, base_url)
            except Exception:
                hits = []
            hit = pick_best_hit(item, hits or [])
            used_url = page_url_try
            if hit:
                break
        if not hit:
            continue
        detail_url = str(hit.get("url") or "").strip()
        if not detail_url or not svc.is_public_http_url(detail_url, require_tld=True):
            continue
        detail_html = await svc._fetch_html(detail_url, timeout_s=timeout_s, referer=used_url)
        if not detail_html:
            continue
        if studio_names or studio_hosts:
            if not confirm_dub_studio(
                detail_html,
                (detail_url, str(hit.get("url") or "")),
                names=tuple(studio_names),
                hosts=tuple(studio_hosts),
            ):
                continue
        try:
            parsed = await svc._parse_html(detail_parser, detail_html, detail_url)
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            continue
        identity_ok = _safe_matches(item, hit) or _safe_matches(item, parsed)
        if not identity_ok:
            continue
        sources = [
            row
            for row in (parsed.get("sources") or [])
            if isinstance(row, svc.MediaSource) and _is_real_media_row(row)
        ]
        rows = finalize_sources(
            item,
            sources,
            mirror=mirror,
            label=label,
            censorship=censorship,
            audio_tag=audio_tag,
            default_audio=default_audio,
            season=season,
            episode=episode,
            page_url=detail_url,
        )
        if rows:
            return rows
        # Exact title matched but gated / no public direct links: truthful [].
        return []
    return []


_TRAILER_KEYS = {"trailers", "teaser", "teasers", "trailer"}
_PAID_KEYS = ("is_paid", "isPaid", "paid", "is_vip", "vip_only", "is_locked", "locked")


def media_sources_from_data(
    value: Any,
    page_url: str = "",
    *,
    skip_paid: bool = False,
) -> list[svc.MediaSource]:
    """Collect real direct-media URLs from nested API/JSON data.

    Trailer/teaser subtrees are skipped; context (profile/quality/title
    scalars of ancestors) supplies quality, audio and episode coordinates.
    """
    out: list[svc.MediaSource] = []
    seen: set[str] = set()

    def walk(node: Any, context: str = "", depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(node, dict):
            if skip_paid and any(node.get(key) in (True, 1, "1", "true", "True") for key in _PAID_KEYS):
                return
            scalars = []
            for key, child in node.items():
                if str(key).lower() in _TRAILER_KEYS:
                    continue
                if isinstance(child, (str, int, float)) and child != "":
                    scalars.append(f"{key} {child}")
            ctx = (" ".join([context, " ".join(scalars)])).strip()[-500:]
            for key, child in node.items():
                if str(key).lower() in _TRAILER_KEYS:
                    continue
                walk(child, f"{ctx} {key}", depth + 1)
        elif isinstance(node, (list, tuple, set)):
            for child in node:
                walk(child, context, depth + 1)
        elif isinstance(node, str):
            url = _media_url_from_text(node, page_url)
            if not url or url in seen:
                return
            if TRAILER_RE.search(f"{context} {url}"):
                return
            seen.add(url)
            decoded = unquote(url)
            combined = f"{context} {decoded}"
            quality = svc.normalize_quality(combined) or svc.normalize_quality(decoded) or "720p"
            audio = svc.detect_audio_tag(combined)
            ep_season, ep_no = svc.extract_season_episode(combined)
            size_label, size_bytes = svc._parse_size_label(combined)
            out.append(
                svc.MediaSource(
                    url=url,
                    quality=quality,
                    audio_tag=audio,
                    season=ep_season,
                    episode=ep_no,
                    size_label=size_label,
                    size_bytes=size_bytes,
                    mirror=page_url,
                    page_url=page_url,
                    label=" · ".join(p for p in (quality, audio, size_label) if p),
                )
            )

    walk(value)
    return out


def _gregorian_year(value: Any) -> str:
    """Return a 19xx/20xx year; Jalali (13xx/14xx) years are omitted, not converted."""
    found = re.search(r"\b((?:19|20)\d{2})\b", svc.to_ascii_digits(str(value or "")))
    return found.group(1) if found else ""


def platform_hits(data: Any) -> list[dict]:
    """Walk nested Filimo/Televika-style JSON and collect movie-like objects."""
    hits: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 10:
            return
        if isinstance(node, dict):
            title_fa_raw = str(node.get("movie_title") or node.get("title") or node.get("original_name") or "")
            title_en_raw = str(
                node.get("movie_title_en") or node.get("original_name") or node.get("title_en") or ""
            )
            movie_id = str(node.get("movie_id") or node.get("id") or node.get("uid") or node.get("link_key") or "")
            has_title = bool(title_fa_raw.strip() or title_en_raw.strip())
            looks_like_movie = has_title and bool(movie_id or node.get("short_id") or node.get("slug"))
            if looks_like_movie:
                serial = node.get("serial") if isinstance(node.get("serial"), dict) else {}
                type_raw = str(node.get("type") or "").lower()
                if serial.get("enable") or type_raw in ("series", "serial", "episode"):
                    kind = "سریال"
                elif type_raw in ("single_video", "movie", "film"):
                    kind = "فیلم"
                else:
                    kind = "سریال" if "سریال" in title_fa_raw else "فیلم"
                key = (movie_id, svc.normalize_text(title_en_raw or title_fa_raw))
                if key not in seen:
                    seen.add(key)
                    hits.append(
                        {
                            "url": "",
                            "title": (title_fa_raw or title_en_raw)[:160],
                            "title_fa": title_fa_raw[:120] if svc.has_persian(title_fa_raw) else "",
                            "title_en": title_en_raw[:120],
                            "year": _gregorian_year(
                                node.get("pro_year") or node.get("year") or node.get("release_year") or ""
                            ),
                            "kind": kind,
                            "imdb_id": (re.search(r"\b(tt\d{7,10})\b", str(node), re.I).group(1).lower()
                                        if re.search(r"\b(tt\d{7,10})\b", str(node), re.I) else ""),
                            "poster_url": str(node.get("cover") or node.get("poster") or ""),
                            "_raw": node,
                            "_id": movie_id,
                            "_uid": str(node.get("uid") or node.get("link_key") or movie_id),
                        }
                    )
                    if len(hits) >= 24:
                        return
            for child in node.values():
                walk(child, depth + 1)
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child, depth + 1)

    walk(data)
    return hits


async def resolve_json_platform(
    item: svc.TitleItem,
    season: int = 0,
    episode: int = 0,
    *,
    base_url: str,
    search_api: str,
    mirror: str,
    censorship: str = "",
    detail_api: str | None = None,
    default_audio: str = "",
    timeout_s: float = 2.2,
) -> list[svc.MediaSource]:
    """GET-only searchrecom flow for Filimo-platform services.

    The real search endpoints are POST-only and answer GET with 405 in
    production, so this truthfully returns ``[]`` there; if a public JSON
    payload ever exposes direct media URLs they are returned fresh.
    """
    for query in search_queries(item):
        try:
            data = await svc._fetch_json(search_api, params={"q": query}, timeout_s=timeout_s)
        except Exception:
            data = None
        if data is None:
            continue
        hits = platform_hits(data)
        hit = pick_best_hit(item, hits)
        if not hit:
            continue
        sources = media_sources_from_data(hit.get("_raw"), base_url, skip_paid=True)
        if not sources and detail_api and hit.get("_id"):
            for detail_url in (f"{detail_api}{hit['_id']}", f"{detail_api}?id={hit['_id']}"):
                try:
                    detail_data = await svc._fetch_json(detail_url, timeout_s=1.2)
                except Exception:
                    detail_data = None
                if detail_data is None:
                    continue
                sources = media_sources_from_data(detail_data, detail_url, skip_paid=True)
                if sources:
                    break
        page_url = str(hit.get("url") or base_url)
        rows = finalize_sources(
            item,
            sources,
            mirror=mirror,
            censorship=censorship,
            default_audio=default_audio,
            season=season,
            episode=episode,
            page_url=page_url,
        )
        if rows:
            return rows
        if _safe_matches(item, hit):
            return []
    return []

"""Downloader link resolver: detects platform + media type and decides which actions each link really supports.

Real, keyless backends only:
* iTunes Search/Lookup API (Apple Music metadata + official 30 s preview)
* Spotify / SoundCloud oEmbed (title + artist)
* Pinterest page metadata (image vs video pin, original-size image URL)
* yt-dlp metadata probe (YouTube title / duration / live state)
* File Fetcher probe (direct media/file URLs)
"""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup

from core.config import settings
from modules.downloader import service
from utils.http import fetch_public_url, http_session

# ---------- actions ----------

ACTION_LABELS: dict[str, str] = {
    "video": "🎬 دانلود ویدیو",
    "post": "📥 دانلود ویدیو یا عکس پست",
    "image": "🖼 دانلود عکس",
    "audio": "🎵 دانلود فایل صوتی (MP3)",
    "music": "🎧 پیدا کردن و دانلود موزیک",
    "info": "ℹ️ اطلاعات آهنگ",
    "preview": "▶️ پیش‌شنیدن ۳۰ ثانیه‌ای",
    "file": "📥 دانلود فایل",
    "generic": "📥 تلاش برای دانلود",
}

VIDEO_QUALITIES: list[tuple[str, str]] = [
    ("🎬 کیفیت بالا (1080p)", "1080"),
    ("📺 کیفیت متوسط (720p)", "720"),
    ("📱 کم‌حجم (480p)", "480"),
    ("⚡ کم‌حجم‌تر (360p)", "360"),
    ("🎵 فایل صوتی (MP3)", "mp3"),
]
MUSIC_MODES: list[tuple[str, str]] = [
    ("🎧 شناسایی آهنگ و دانلود با کیفیت بالا", "find_music"),
    ("🎵 فایل صوتی — کیفیت بالا (MP3 192k)", "mp3"),
    ("🔉 فایل صوتی — کیفیت متوسط (MP3 128k)", "mp3_mid"),
]
AUDIO_QUALITIES: list[tuple[str, str]] = [
    ("🎵 کیفیت بالا (MP3 192k)", "mp3"),
    ("🔉 کیفیت متوسط / کم‌حجم (MP3 128k)", "mp3_mid"),
]

# actions that open a quality/format selector before running
SELECTOR_ACTIONS = {
    "video": VIDEO_QUALITIES,
    "post": VIDEO_QUALITIES,
    "music": MUSIC_MODES,
    "audio": AUDIO_QUALITIES,
}
# actions that run immediately -> execution code
DIRECT_CODES = {"image": "image", "info": "info", "preview": "preview", "file": "file", "generic": "720"}

_POST_PLATFORMS = {"twitter", "threads", "reddit", "facebook", "linkedin"}
_BROWSER_HEADERS = {"User-Agent": service.BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}

# ---------- model ----------


@dataclass
class LinkInfo:
    url: str
    platform: str  # service.PLATFORMS key | "direct" | "web"
    kind: str  # video | post | image | audio | track | album | direct | web
    title: str = ""
    author: str = ""
    album: str = ""
    duration: int = 0
    size: int = 0
    thumb: str = ""
    preview_url: str = ""
    media_url: str = ""
    file_name: str = ""
    tracks: list[dict] = field(default_factory=list)
    note: str = ""
    is_live: bool = False

    @property
    def platform_name(self) -> str:
        if self.platform in service.PLATFORMS:
            return service.PLATFORMS[self.platform][0]
        return "فایل مستقیم" if self.platform == "direct" else "وب‌سایت"


def actions_for(info: LinkInfo) -> list[str]:
    """Ordered list of really-supported actions for this exact link."""
    p, k = info.platform, info.kind
    if p == "direct":
        return ["file"]
    if p == "web":
        return ["generic"]
    if p == "pinterest":
        return {"video": ["video"], "image": ["image"]}.get(k, ["video", "image"])
    if p == "instagram":
        if k == "image":
            return ["image", "post"]
        if k == "post":
            return ["video", "image", "music"]
        return ["video", "music"]
    if p in ("applemusic", "spotify"):
        acts = ["audio"]
        if info.preview_url:
            acts.append("preview")
        if info.title:
            acts.append("info")
        return [] if k == "album" and info.tracks else acts
    if p == "soundcloud":
        acts = ["audio"]
        if info.title:
            acts.append("info")
        return acts
    acts = ["post" if (k == "post" or p in _POST_PLATFORMS) else "video"]
    if p in ("tiktok", "youtube", "snapchat"):
        acts.append("audio")
    if p in service.MUSIC_BRIDGE_PLATFORMS:
        acts.append("music")
    return acts


# ---------- link session store (callback_data must stay < 64 bytes) ----------

from utils.cache import UserTokenStore

_TTL = 1800
_LINKS: UserTokenStore[LinkInfo] = UserTokenStore(ttl_seconds=_TTL, max_size=300, token_nbytes=5)


def register_link(user_id: int, info: LinkInfo) -> str:
    return _LINKS.register(int(user_id or 0), info)


def get_link(tok: str, user_id: int) -> LinkInfo | None:
    return _LINKS.get(tok, int(user_id or 0))


# ---------- helpers ----------


def _timeout(total: float = 12) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=total, connect=6)


async def _get_json(url: str, params: dict | None = None) -> dict | None:
    try:
        async with http_session(url, settings.proxy_url, headers=_BROWSER_HEADERS, timeout=_timeout()) as (s, req_proxy):
            async with s.get(url, params=params, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
                return data if isinstance(data, dict) else None
    except Exception:
        return None


async def _get_text(url: str, limit: int = 600_000) -> tuple[str, str]:
    """Return `(final_url, html_text)`; empty html on failure. Validates every redirect hop for SSRF."""
    try:
        async with fetch_public_url(url, proxy_url=settings.proxy_url, headers=_BROWSER_HEADERS, timeout=_timeout(15)) as r:
            if r.status != 200:
                return str(r.url), ""
            raw = await r.content.read(limit)
            return str(r.url), raw.decode("utf-8", errors="replace")
    except Exception:
        return url, ""


def _og(soup: BeautifulSoup, prop: str) -> str:
    tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
    return (tag.get("content") or "").strip() if tag else ""


# ---------- per-platform resolvers ----------

_PIN_VIDEO_RE = re.compile(r"https://v\d*\.pinimg\.com/videos/[^\"'\\\s<>]+\.(?:mp4|m3u8)")
_IG_SHORTCODE_RE = re.compile(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")
_IG_HAS_VIDEO_RE = re.compile(r'"video_url"\s*:\s*"https?:|EmbeddedMediaVideo', re.I)
_IG_HAS_IMAGE_RE = re.compile(r'"display_url"\s*:\s*"https?:|EmbeddedMediaImage', re.I)


def _parse_ig_embed_blocking(url: str, html_text: str, is_reel: bool) -> LinkInfo:
    soup = BeautifulSoup(html_text, "html.parser")
    title = _og(soup, "og:title")
    thumb = _og(soup, "og:image")
    if thumb and "static.cdninstagram.com" in thumb:
        thumb = ""
    cap_div = soup.find("div", class_="Caption")
    if cap_div and not title:
        title = cap_div.get_text(" ", strip=True)[:120]
    has_vid = bool(_IG_HAS_VIDEO_RE.search(html_text) or _og(soup, "og:video"))
    has_img = bool(_IG_HAS_IMAGE_RE.search(html_text) or thumb)
    if is_reel or has_vid:
        return LinkInfo(url, "instagram", "video", title=title, thumb=thumb)
    if has_img and not has_vid:
        return LinkInfo(url, "instagram", "image", title=title, thumb=thumb, media_url=thumb)
    return LinkInfo(url, "instagram", "post", title=title, thumb=thumb)


async def probe_instagram(url: str) -> LinkInfo:
    """Inspect an Instagram reel/post via public embed HTML to detect video vs image & extract caption/thumb."""
    path = (urlparse(url).path or "").lower()
    is_reel = any(seg in path for seg in ("/reel/", "/reels/", "/tv/"))
    m = _IG_SHORTCODE_RE.search(urlparse(url).path or "")
    if not m:
        return LinkInfo(url, "instagram", "video" if is_reel else "post")
    sc = m.group(1)
    emb_kind = "reel" if is_reel else "p"
    _, html_text = await _get_text(f"https://www.instagram.com/{emb_kind}/{sc}/embed/captioned/", limit=350_000)
    if not html_text:
        return LinkInfo(url, "instagram", "video" if is_reel else "post", note="metadata_unavailable")
    return await asyncio.to_thread(_parse_ig_embed_blocking, url, html_text, is_reel)


def _parse_pinterest_blocking(final_url: str, html_text: str) -> LinkInfo:
    soup = BeautifulSoup(html_text, "html.parser")
    title = _og(soup, "og:title")
    video = _og(soup, "og:video") or _og(soup, "og:video:secure_url")
    m = _PIN_VIDEO_RE.search(html_text)
    image = _og(soup, "og:image")
    if image:
        image = re.sub(r"/(?:\d+x\d*|\d+x)/", "/originals/", image)
    if video or m:
        return LinkInfo(final_url, "pinterest", "video", title=title, thumb=image, media_url=video or (m.group(0) if m else ""))
    if image:
        return LinkInfo(final_url, "pinterest", "image", title=title, thumb=image, media_url=image)
    return LinkInfo(final_url, "pinterest", "unknown", title=title)


async def probe_pinterest(url: str) -> LinkInfo:
    """Decide whether a pin is an image or a video from its public page metadata."""
    final_url, html_text = await _get_text(url)
    if not html_text:
        return LinkInfo(final_url, "pinterest", "unknown", note="metadata_unavailable")
    return await asyncio.to_thread(_parse_pinterest_blocking, final_url, html_text)


def _apple_country(url: str) -> str:
    seg = (urlparse(url).path.strip("/").split("/") or [""])[0]
    return seg.lower() if re.fullmatch(r"[a-z]{2}", seg or "") else "us"


def _apple_collection_id(url: str) -> str | None:
    m = re.search(r"/(?:album|playlist)/[^/]+/(?:pl\.)?(\d+)", urlparse(url).path)
    return m.group(1) if m else None


def _art(url: str) -> str:
    return re.sub(r"/\d+x\d+(bb)?\.", "/600x600bb.", url or "")


async def probe_apple_music(url: str) -> LinkInfo:
    """Apple Music metadata + official 30 s preview through the free iTunes Lookup API."""
    country = _apple_country(url)
    api = "https://itunes.apple.com/lookup"
    track_id = service._extract_apple_track_id(url)
    if track_id:
        data = await _get_json(api, {"id": track_id, "country": country})
        items = (data or {}).get("results") or []
        if items:
            t = items[0]
            return LinkInfo(
                url, "applemusic", "track",
                title=(t.get("trackName") or "").strip(), author=(t.get("artistName") or "").strip(),
                album=(t.get("collectionName") or "").strip(),
                duration=int((t.get("trackTimeMillis") or 0) / 1000),
                thumb=_art(t.get("artworkUrl100") or ""), preview_url=t.get("previewUrl") or "",
            )
    coll = _apple_collection_id(url)
    if coll:
        data = await _get_json(api, {"id": coll, "entity": "song", "country": country})
        items = (data or {}).get("results") or []
        songs = [i for i in items if i.get("wrapperType") == "track"][:10]
        head = next((i for i in items if i.get("wrapperType") == "collection"), {})
        if songs:
            tracks = [
                {"title": s.get("trackName") or "", "artist": s.get("artistName") or "", "preview": s.get("previewUrl") or ""}
                for s in songs
            ]
            return LinkInfo(
                url, "applemusic", "album",
                title=(head.get("collectionName") or songs[0].get("collectionName") or "").strip(),
                author=(head.get("artistName") or songs[0].get("artistName") or "").strip(),
                thumb=_art(head.get("artworkUrl100") or songs[0].get("artworkUrl100") or ""), tracks=tracks,
            )
    return LinkInfo(url, "applemusic", "track", note="metadata_unavailable")


async def probe_spotify(url: str) -> LinkInfo:
    data = await _get_json("https://open.spotify.com/oembed", {"url": url})
    title = ((data or {}).get("title") or "").strip()
    author = ((data or {}).get("author_name") or "").strip()
    thumb = ((data or {}).get("thumbnail_url") or "").strip()
    if not title or not author:
        _, page_html = await _get_text(url, limit=350_000)
        if page_html:
            soup = BeautifulSoup(page_html, "html.parser")
            og_title = _og(soup, "og:title") or (soup.title.get_text(strip=True) if soup.title else "")
            og_desc = _og(soup, "og:description")
            if not title:
                title = re.sub(r"\s*-\s*song(?:\s+and\s+lyrics)?\s+by.*$", "", og_title, flags=re.I)
                title = re.sub(r"\s*\|\s*Spotify$", "", title, flags=re.I).strip()
            if not author:
                if "·" in og_desc:
                    parts = [p.strip() for p in og_desc.split("·") if p.strip()]
                    if parts:
                        author = parts[0]
                if not author:
                    m_by = re.search(r"song(?:\s+and\s+lyrics)?\s+by\s+([^|\-]+)", og_title, flags=re.I)
                    if m_by:
                        author = m_by.group(1).strip()
            if not thumb:
                thumb = _og(soup, "og:image")
    if not title:
        return LinkInfo(url, "spotify", "track", note="metadata_unavailable")
    return LinkInfo(url, "spotify", "track", title=title, author=author, thumb=thumb)


async def probe_soundcloud(url: str) -> LinkInfo:
    data = await _get_json("https://soundcloud.com/oembed", {"format": "json", "url": url})
    if not data:
        return LinkInfo(url, "soundcloud", "audio", note="metadata_unavailable")
    return LinkInfo(
        url, "soundcloud", "audio",
        title=(data.get("title") or "").strip(), author=(data.get("author_name") or "").strip(),
        thumb=data.get("thumbnail_url") or "",
    )


def _probe_ytdlp_blocking(url: str) -> dict:
    import yt_dlp

    opts: dict = {
        "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
        "socket_timeout": 10, "retries": 1, "extractor_retries": 1,
        "http_headers": {"User-Agent": service.BROWSER_UA},
    }
    if settings.proxy_url:
        opts["proxy"] = settings.proxy_url
    if getattr(settings, "cookies_file", ""):
        opts["cookiefile"] = settings.cookies_file
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return info or {}


async def probe_tiktok(url: str) -> LinkInfo:
    """Instant keyless TikTok oEmbed probe (title, author, thumbnail — zero CPU overhead)."""
    data = await _get_json("https://www.tiktok.com/oembed", {"url": url})
    if not data:
        return LinkInfo(url, "tiktok", "video", note="metadata_unavailable")
    return LinkInfo(
        url, "tiktok", "video",
        title=(data.get("title") or "").strip()[:120],
        author=(data.get("author_name") or "").strip(),
        thumb=(data.get("thumbnail_url") or "").strip(),
    )


async def probe_youtube(url: str) -> LinkInfo:
    """Fast keyless YouTube oEmbed first (<0.4s, preview-safe), enriched with yt-dlp in full production mode."""
    from core import config as _cfg

    oembed = await _get_json("https://www.youtube.com/oembed", {"url": url, "format": "json"})
    title = ((oembed or {}).get("title") or "").strip()
    author = ((oembed or {}).get("author_name") or "").strip()
    thumb = ((oembed or {}).get("thumbnail_url") or "").strip()
    if getattr(_cfg.settings, "ui_preview_mode", False):
        return LinkInfo(
            url, "youtube", "video",
            title=title, author=author, thumb=thumb,
            note="" if title else "metadata_unavailable",
        )
    try:
        meta = await asyncio.wait_for(asyncio.to_thread(_probe_ytdlp_blocking, url), timeout=20)
        return LinkInfo(
            url, "youtube", "video",
            title=(meta.get("title") or title).strip(),
            author=(meta.get("uploader") or meta.get("channel") or author).strip(),
            duration=int(meta.get("duration") or 0),
            thumb=(meta.get("thumbnail") or thumb),
            is_live=bool(meta.get("is_live")),
        )
    except Exception:
        if title:
            return LinkInfo(url, "youtube", "video", title=title, author=author, thumb=thumb)
        return LinkInfo(url, "youtube", "video", note="metadata_unavailable")


def _extract_title_blocking(page_html: str) -> str:
    soup = BeautifulSoup(page_html, "html.parser")
    return (soup.title.get_text(" ", strip=True) if soup.title else "")[:120]


async def probe_direct(url: str) -> LinkInfo:
    from modules.file_fetcher import service as ff

    try:
        info = await asyncio.wait_for(ff.probe(url), timeout=30)
    except Exception:
        return LinkInfo(url, "web", "web", note="unreachable")
    if info["is_file"]:
        return LinkInfo(info["url"], "direct", "direct", title=info["name"], file_name=info["name"], size=info["size"])
    title = ""
    raw_html = info.get("html") or ""
    if raw_html:
        try:
            title = await asyncio.to_thread(_extract_title_blocking, raw_html)
        except Exception:
            pass
    return LinkInfo(info["url"], "web", "web", title=title)


async def analyze(url: str) -> LinkInfo:
    """Resolve a user link into a `LinkInfo` (never raises — degrades to a safe generic menu)."""
    norm = service.normalize_download_url(url)
    platform = service.detect_platform(norm)
    if platform is None:
        return await probe_direct(norm)
    if platform == "pinterest":
        return await probe_pinterest(norm)
    if platform == "applemusic":
        return await probe_apple_music(norm)
    if platform == "spotify":
        return await probe_spotify(norm)
    if platform == "soundcloud":
        return await probe_soundcloud(norm)
    if platform == "youtube":
        return await probe_youtube(norm)
    if platform == "tiktok":
        return await probe_tiktok(norm)
    if platform == "instagram":
        return await probe_instagram(norm)
    if platform in _POST_PLATFORMS:
        return LinkInfo(norm, platform, "post")
    return LinkInfo(norm, platform, "video")


# ---------- direct media downloads used by non-yt-dlp actions ----------


async def download_binary(url: str, dest: Path, *, max_bytes: int | None = None) -> Path:
    """Stream a public media URL (Apple preview, Pinterest image, direct media) to `dest` with Limit Bypass ceiling."""
    if max_bytes is None:
        from utils.file_utils import get_max_bypass_bytes

        max_bytes = get_max_bypass_bytes()
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    async with fetch_public_url(url, proxy_url=settings.proxy_url, headers=_BROWSER_HEADERS, timeout=_timeout(120)) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            async for chunk in r.content.iter_chunked(262144):
                total += len(chunk)
                if total > max_bytes:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise ValueError(f"too_big:{total}")
                fh.write(chunk)
    if total == 0:
        dest.unlink(missing_ok=True)
        raise RuntimeError("empty download")
    return dest


def safe_stem(text: str, default: str = "chanteh") -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (text or "").strip())[:60].strip(" .")
    return clean or default


def search_query(info: LinkInfo, track: dict | None = None) -> str:
    if track:
        return f"{track.get('title', '')} {track.get('artist', '')}".strip()
    return f"{info.title} {info.author}".strip()

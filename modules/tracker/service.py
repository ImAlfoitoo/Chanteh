"""Real Smart Tracker engine: SQLite WAL + FTS5, t.me/s/ channel scraper, RSS/Atom & web parser,
high-precision Persian normalization, public Telegram search (DDGS + live t.me/s/), and async alert poller.

100% UI-agnostic (zero aiogram / bot_ui imports). Zero personal Telegram account (API_ID/API_HASH) required.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from dataclasses import dataclass
from datetime import datetime
import hashlib
import html as html_lib
import logging
import mimetypes
from pathlib import Path
import re
from typing import Awaitable, Callable
from urllib.parse import unquote, urljoin, urlparse
import xml.etree.ElementTree as ET

import aiohttp
from bs4 import BeautifulSoup

from core.config import settings
from database import db
from utils.file_utils import get_max_bypass_bytes, safe_name
from utils.http import http_session, is_public_http_url

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

log = logging.getLogger("chanteh.tracker")

CAPTURE_SIGNATURE = "📡 شکارشده توسط رصدگر هوشمند چنته | @ChantehTools_bot"
MAX_SOURCES_PER_USER = 30
MAX_POLL_CONCURRENCY = 5

# source_type -> (icon, label_fa)
SOURCE_TYPES: dict[str, tuple[str, str]] = {
    "telegram": ("📢", "کانال تلگرام"),
    "telegram_bot": ("📢", "کانال متصل شما"),
    "rss": ("📰", "فید RSS / Atom"),
    "web": ("🌐", "وب‌سایت"),
}

# ---------- 1. High-Precision Persian Text Normalizer & Query Parser ----------

_ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_BIDI_MARKS_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_PUNCT_TO_SPACE_RE = re.compile(r"[^\w\u0600-\u06FF]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

_PERSIAN_CHAR_MAP = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ة": "ه",
        "ۀ": "ه",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ؤ": "و",
        "\u200c": " ",  # ZWNJ / half-space -> space for consistent multi-word matching
        "۰": "0",
        "۱": "1",
        "۲": "2",
        "۳": "3",
        "۴": "4",
        "۵": "5",
        "۶": "6",
        "۷": "7",
        "۸": "8",
        "۹": "9",
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
    }
)


def normalize_persian(text: str) -> str:
    """Normalize Persian/Arabic text for high-precision, noise-free search & matching."""
    if not text:
        return ""
    s = _BIDI_MARKS_RE.sub("", text)
    s = _ARABIC_DIACRITICS_RE.sub("", s)
    s = s.translate(_PERSIAN_CHAR_MAP).lower()
    s = _PUNCT_TO_SPACE_RE.sub(" ", s)
    return _MULTI_SPACE_RE.sub(" ", s).strip()


def normalize_compact(text: str) -> str:
    """Space-stripped normalized form so 'بیت‌کوین', 'بیت کوین', and 'بیتکوین' all match."""
    return normalize_persian(text).replace(" ", "")


@dataclass(frozen=True)
class ParsedQuery:
    raw: str
    phrases: tuple[str, ...]
    terms: tuple[str, ...]
    excludes: tuple[str, ...]
    fts_expr: str


_QUOTE_PHRASE_RE = re.compile(r'"([^"]+)"|«([^»]+)»')


def parse_search_query(raw: str) -> ParsedQuery:
    """Parse exact phrases ("..."), positive terms, and excluded terms (-word) into a safe FTS5 query."""
    src = (raw or "").strip()
    phrases: list[str] = []

    def _collect_phrase(m: re.Match) -> str:
        val = normalize_persian(m.group(1) or m.group(2) or "")
        if val and val not in phrases:
            phrases.append(val)
        return " "

    remainder = _QUOTE_PHRASE_RE.sub(_collect_phrase, src)
    terms: list[str] = []
    excludes: list[str] = []

    for tok in remainder.split():
        if tok.startswith("-") and len(tok) > 1:
            ex = normalize_persian(tok[1:])
            if ex and ex not in excludes:
                excludes.append(ex)
        else:
            norm = normalize_persian(tok)
            for sub in norm.split():
                if sub and sub not in terms:
                    terms.append(sub)

    fts_parts: list[str] = []
    for ph in phrases[:4]:
        safe_ph = ph.replace('"', "")
        if safe_ph:
            fts_parts.append(f'"{safe_ph}"')
    for tm in terms[:8]:
        safe_tm = tm.replace('"', "")
        if len(safe_tm) >= 2:
            fts_parts.append(f"{safe_tm}*")
        elif safe_tm:
            fts_parts.append(f'"{safe_tm}"')

    fts_expr = " AND ".join(fts_parts)
    return ParsedQuery(
        raw=src,
        phrases=tuple(phrases),
        terms=tuple(terms),
        excludes=tuple(excludes),
        fts_expr=fts_expr,
    )


def parse_keywords_input(raw: str) -> tuple[str, ...]:
    """Parse comma/newline/Persian-comma separated keywords into clean unique tuples."""
    parts = re.split(r"[,،\n;]+", raw or "")
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        cleaned = _MULTI_SPACE_RE.sub(" ", p.strip())[:50]
        key = normalize_persian(cleaned)
        if cleaned and key and key not in seen:
            seen.add(key)
            out.append(cleaned)
    return tuple(out[:15])


def matches_keywords(
    text: str,
    include_keywords: tuple[str, ...] | list[str] = (),
    exclude_keywords: tuple[str, ...] | list[str] = (),
) -> bool:
    """Persian-normalized keyword rule evaluator (supports ZWNJ/half-space & compact variants)."""
    norm = normalize_persian(text)
    compact = norm.replace(" ", "")
    for ex in exclude_keywords:
        nex = normalize_persian(ex)
        if nex and (nex in norm or (len(nex) >= 4 and nex.replace(" ", "") in compact)):
            return False
    if not include_keywords:
        return True
    for inc in include_keywords:
        ninc = normalize_persian(inc)
        if ninc and (ninc in norm or (len(ninc) >= 4 and ninc.replace(" ", "") in compact)):
            return True
    return False


# ---------- 2. Source Input Normalization & Auto-Detection ----------

class SourceError(ValueError):
    """Invalid, private, or unreachable source."""


_TG_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_TG_URL_RE = re.compile(r"^(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:/.*)?$", re.I)
_RSS_HINT_RE = re.compile(r"(?:\.rss|\.xml|\.atom|/feed/?|/rss/?|/atom/?)(?:\?.*)?$", re.I)


def parse_source_input(raw: str, hint_type: str | None = None) -> tuple[str, str, str, str]:
    """Normalize user input into `(source_type, handle_or_url, fetch_url, default_name)`.

    Raises `SourceError` for private/non-public URLs or invalid inputs.
    """
    txt = (raw or "").strip()
    if not txt:
        raise SourceError("آدرس یا آیدی منبع خالی است.")

    # 1. Public Telegram channel (@username, t.me/username, t.me/s/username)
    m_url = _TG_URL_RE.match(txt)
    if m_url:
        ch = m_url.group(1)
        if ch.lower() in ("joinchat", "addstickers", "share", "proxy", "socks", "iv", "s"):
            raise SourceError("لینک خصوصی یا دعوت تلگرام قابل رصد عمومی نیست؛ آیدی عمومی کانال را بفرستید.")
        return "telegram", f"@{ch}", f"https://t.me/s/{ch}", ch

    if txt.startswith("@") or (hint_type == "telegram" and _TG_USERNAME_RE.match(txt.lstrip("@"))):
        ch = txt.lstrip("@").strip()
        if not _TG_USERNAME_RE.match(ch):
            raise SourceError("آیدی کانال تلگرام نامعتبر است (مثال: @zoomit_ir یا https://t.me/zoomit_ir).")
        return "telegram", f"@{ch}", f"https://t.me/s/{ch}", ch

    # 2. Public HTTP(S) URL (RSS/Atom or Website)
    url = txt if re.match(r"^https?://", txt, re.I) else f"https://{txt}"
    if not is_public_http_url(url, require_tld=True, resolve_dns=False):
        raise SourceError("آدرس واردشده عمومی یا معتبر نیست. آیدی کانال تلگرام (@channel) یا لینک کامل سایت/RSS بفرستید.")

    parsed = urlparse(url)
    host = (parsed.hostname or "website").lower().removeprefix("www.")
    stype = "rss" if (hint_type == "rss" or _RSS_HINT_RE.search(url)) else "web"
    return stype, url, url, host[:40]


# ---------- 3. Pure Parsers (t.me/s/, RSS/Atom, Website HTML) ----------

def _clean_text_block(raw: str) -> str:
    txt = html_lib.unescape(raw or "")
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _make_title_and_body(text: str, fallback_title: str) -> tuple[str, str]:
    clean = _clean_text_block(text)
    if not clean:
        return fallback_title[:120], ""
    first_line = clean.splitlines()[0].strip()
    title = first_line[:110] + ("…" if len(first_line) > 110 else "")
    return title or fallback_title[:120], clean[:3500]


_BG_URL_RE = re.compile(r"background-image\s*:\s*url\(\s*['\"]?([^'\"\)\s]+)['\"]?\s*\)", re.I)
_TG_POST_PERMALINK_RE = re.compile(r"^https?://(?:t\.me|telegram\.me)/(?:s/)?[A-Za-z][A-Za-z0-9_]{3,31}(?:/\d+)?(?:\?.*)?$", re.I)
_MEDIA_EXT_TO_TYPE = {
    ".jpg": "photo",
    ".jpeg": "photo",
    ".png": "photo",
    ".webp": "photo",
    ".bmp": "photo",
    ".mp4": "video",
    ".mov": "video",
    ".webm": "video",
    ".mkv": "video",
    ".m4v": "video",
    ".gif": "video",
    ".ogg": "voice",
    ".oga": "voice",
    ".opus": "voice",
    ".mp3": "audio",
    ".m4a": "audio",
    ".wav": "audio",
    ".flac": "audio",
}
_DEFAULT_EXT_BY_TYPE = {
    "photo": ".jpg",
    "video": ".mp4",
    "voice": ".ogg",
    "audio": ".mp3",
    "document": ".bin",
}
_MEDIA_STREAM_CHUNK = 256 * 1024  # 256 KB streaming chunks


def _normalize_media_url(raw_url: str | None, base_url: str = "https://t.me/") -> str:
    s = html_lib.unescape((raw_url or "").strip()).strip("'\"")
    if not s or s.startswith(("data:", "javascript:", "blob:", "#")):
        return ""
    if s.startswith("//"):
        s = "https:" + s
    elif not re.match(r"^https?://", s, re.I):
        s = urljoin(base_url, s)
    if not re.match(r"^https?://", s, re.I):
        return ""
    return s[:600]


def _extract_bg_url(style: str | None, base_url: str = "https://t.me/") -> str:
    if not style:
        return ""
    m = _BG_URL_RE.search(html_lib.unescape(style))
    return _normalize_media_url(m.group(1), base_url=base_url) if m else ""


def _media_type_from_mime_or_url(mime: str = "", url: str = "", medium: str = "", fallback: str = "document") -> str:
    m_low = (medium or "").strip().lower()
    if m_low == "image":
        return "photo"
    if m_low == "video":
        return "video"
    if m_low == "audio":
        return "audio"

    ct = (mime or "").split(";", 1)[0].strip().lower()
    if ct.startswith("image/"):
        return "video" if ct == "image/gif" else "photo"
    if ct.startswith("video/"):
        return "video"
    if ct in ("audio/ogg", "audio/opus", "application/ogg"):
        return "voice"
    if ct.startswith("audio/"):
        return "audio"

    ext = Path(urlparse(url).path).suffix.lower()
    if ext in _MEDIA_EXT_TO_TYPE:
        return _MEDIA_EXT_TO_TYPE[ext]
    return fallback


def _guess_media_name(url: str, mtype: str, idx: int, explicit_name: str = "") -> str:
    clean_explicit = _clean_text_block(explicit_name)
    if clean_explicit:
        return safe_name(clean_explicit, default=f"{mtype}_{idx}{_DEFAULT_EXT_BY_TYPE.get(mtype, '.bin')}", max_len=110)
    raw_path = unquote(urlparse(url).path or "")
    candidate = Path(raw_path).name
    if candidate and "." in candidate and len(candidate) <= 100:
        return safe_name(candidate, default=f"{mtype}_{idx}{_DEFAULT_EXT_BY_TYPE.get(mtype, '.bin')}", max_len=110)
    return f"{mtype}_{idx}{_DEFAULT_EXT_BY_TYPE.get(mtype, '.bin')}"


def _extract_tg_media(msg_div) -> tuple[list[dict], bool, list[str]]:
    """Extract all photos (including media-group albums), videos/GIFs/round videos, voice/audio, and documents."""
    media: list[dict] = []
    seen_urls: set[str] = set()
    doc_notes: list[str] = []

    def _add(mtype: str, raw_url: str | None, explicit_name: str = "") -> bool:
        if len(media) >= 10:
            return False
        url = _normalize_media_url(raw_url)
        if not url or url in seen_urls:
            return False
        seen_urls.add(url)
        media.append(
            {
                "type": mtype,
                "url": url,
                "name": _guess_media_name(url, mtype, len(media) + 1, explicit_name=explicit_name),
            }
        )
        return True

    # 1. Photos & Photo Albums (covers both single photo and all items inside .tgme_widget_message_grouped_layer)
    for photo_el in msg_div.select("a.tgme_widget_message_photo_wrap, .tgme_widget_message_photo_wrap"):
        if photo_el.find_parent(class_="tgme_widget_message_reply"):
            continue
        bg = _extract_bg_url(photo_el.get("style"))
        if bg:
            _add("photo", bg)
            continue
        img = photo_el.find("img", src=True)
        if img:
            _add("photo", img.get("src"))

    # 2. Videos / GIFs / Round Videos (direct <video>/<source> first; fallback to video thumb/poster if no stream URL)
    raw_video_containers = [
        el
        for el in msg_div.select(
            ".tgme_widget_message_video_player, .tgme_widget_message_roundvideo_player, "
            ".tgme_widget_message_roundvideo_wrap, .tgme_widget_message_video_wrap"
        )
        if not el.find_parent(class_="tgme_widget_message_reply")
    ]
    container_ids = {id(el) for el in raw_video_containers}
    # Process leaf video containers in exact forward DOM order so multi-video albums keep their original order
    video_containers = [
        el for el in raw_video_containers if not any(id(desc) in container_ids for desc in el.find_all(True))
    ]
    handled_videos: set[int] = set()
    handled_thumbs: set[int] = set()
    for container in video_containers:
        vid_tags = container.find_all("video")
        got_direct = False
        for v in vid_tags:
            if id(v) in handled_videos:
                got_direct = True
                continue
            v_src = v.get("src")
            if not v_src:
                src_el = v.find("source", src=True)
                v_src = src_el.get("src") if src_el else ""
            if v_src and _add("video", v_src):
                handled_videos.add(id(v))
                got_direct = True
        thumb_els = container.select(".tgme_widget_message_video_thumb, .tgme_widget_message_roundvideo_thumb")
        if got_direct:
            for th in thumb_els:
                handled_thumbs.add(id(th))
            continue
        # No direct video stream URL -> fallback to video poster / thumb image
        got_thumb = False
        for th in thumb_els:
            if id(th) in handled_thumbs:
                continue
            handled_thumbs.add(id(th))
            th_url = _extract_bg_url(th.get("style"))
            if th_url and _add("photo", th_url, explicit_name=f"video_preview_{len(media) + 1}.jpg"):
                got_thumb = True
        if not got_thumb:
            for v in vid_tags:
                if v.get("poster") and _add("photo", v.get("poster"), explicit_name=f"video_preview_{len(media) + 1}.jpg"):
                    got_thumb = True
        if not got_thumb:
            c_bg = _extract_bg_url(container.get("style"))
            if c_bg:
                _add("photo", c_bg, explicit_name=f"video_preview_{len(media) + 1}.jpg")

    # Catch any standalone <video> or .tgme_widget_message_video_thumb outside standard wrappers
    for v in msg_div.find_all("video"):
        if id(v) in handled_videos or v.find_parent(class_="tgme_widget_message_reply"):
            continue
        v_src = v.get("src")
        if not v_src:
            src_el = v.find("source", src=True)
            v_src = src_el.get("src") if src_el else ""
        if v_src:
            _add("video", v_src)
        elif v.get("poster"):
            _add("photo", v.get("poster"), explicit_name=f"video_preview_{len(media) + 1}.jpg")
    for th in msg_div.select(".tgme_widget_message_video_thumb, .tgme_widget_message_roundvideo_thumb"):
        if id(th) not in handled_thumbs and not th.find_parent(class_="tgme_widget_message_reply"):
            th_url = _extract_bg_url(th.get("style"))
            if th_url:
                _add("photo", th_url, explicit_name=f"video_preview_{len(media) + 1}.jpg")

    # 3. Voice & Audio (<audio src="...">)
    for aud in msg_div.find_all("audio"):
        a_src = aud.get("src")
        if not a_src:
            src_el = aud.find("source", src=True)
            a_src = src_el.get("src") if src_el else ""
        if not a_src:
            continue
        cls = " ".join(aud.get("class") or []).lower()
        is_voice = "voice" in cls or bool(aud.find_parent(class_=re.compile(r"voice", re.I)))
        mtype = "voice" if is_voice else _media_type_from_mime_or_url("", a_src, fallback="audio")
        _add(mtype, a_src)

    # 4. Documents / Files (.tgme_widget_message_document_wrap / .tgme_widget_message_document)
    doc_nodes = msg_div.select(".tgme_widget_message_document_wrap") or msg_div.select(".tgme_widget_message_document")
    for doc_el in doc_nodes:
        t_el = doc_el.select_one(".tgme_widget_message_document_title")
        e_el = doc_el.select_one(".tgme_widget_message_document_extra")
        doc_title = _clean_text_block(t_el.get_text(" ", strip=True)) if t_el else ""
        doc_extra = _clean_text_block(e_el.get_text(" ", strip=True)) if e_el else ""
        if doc_title:
            note = f"{doc_title} ({doc_extra})" if doc_extra else doc_title
            if note not in doc_notes:
                doc_notes.append(note)
        href = doc_el.get("href")
        if not href:
            a_el = doc_el.find("a", href=True)
            href = a_el.get("href") if a_el else ""
        norm_href = _normalize_media_url(href)
        if norm_href and not _TG_POST_PERMALINK_RE.match(norm_href):
            _add("document", norm_href, explicit_name=doc_title)

    has_media = bool(media) or bool(doc_notes) or bool(
        msg_div.select_one(
            ".tgme_widget_message_photo_wrap, video, audio, .tgme_widget_message_video_wrap, "
            ".tgme_widget_message_video_player, .tgme_widget_message_video_thumb, "
            ".tgme_widget_message_document_wrap, .tgme_widget_message_document, "
            ".tgme_widget_message_voice, .tgme_widget_message_roundvideo_wrap, "
            ".message_media_not_supported_label"
        )
    )
    return media, has_media, doc_notes


def parse_telegram_preview_html(page_html: str, channel: str) -> tuple[str, list[dict]]:
    """Parse `https://t.me/s/<channel>` HTML into `(channel_title, items)` with full media assets (pure, offline-testable)."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    title_el = soup.select_one(".tgme_channel_info_header_title") or soup.select_one(".tgme_page_title")
    channel_title = _clean_text_block(title_el.get_text(" ", strip=True)) if title_el else f"@{channel}"

    wraps = soup.select("div.tgme_widget_message_wrap")
    items: list[dict] = []
    seen_keys: set[str] = set()

    for wrap in wraps:
        msg_div = wrap.select_one("div.tgme_widget_message")
        if not msg_div:
            continue
        data_post = (msg_div.get("data-post") or "").strip()
        if not data_post or data_post in seen_keys:
            continue

        text_el = msg_div.select_one("div.tgme_widget_message_text.js-message_text")
        if not text_el:
            for cand in msg_div.select("div.tgme_widget_message_text"):
                if not cand.find_parent(class_="tgme_widget_message_reply"):
                    text_el = cand
                    break
        if text_el:
            for br in text_el.find_all("br"):
                br.replace_with("\n")
            raw_text = text_el.get_text("", strip=False)
        else:
            raw_text = ""

        media_items, has_media, doc_notes = _extract_tg_media(msg_div)
        if not raw_text.strip() and not has_media:
            continue

        time_el = msg_div.select_one("a.tgme_widget_message_date time") or msg_div.select_one("time")
        pub_at = (time_el.get("datetime") or time_el.get_text(strip=True)) if time_el else ""
        post_url = f"https://t.me/{data_post}"
        fallback_title = f"📎 {doc_notes[0]}" if doc_notes else f"پست رسانه‌ای در {channel_title}"
        title, body = _make_title_and_body(raw_text, fallback_title)
        if doc_notes:
            doc_line = "📎 فایل پیوست: " + " | ".join(doc_notes[:3])
            if doc_notes[0] not in body:
                body = f"{body}\n\n{doc_line}".strip() if body else doc_line
        if not body and has_media:
            body = "📎 پست رسانه‌ای (تصویر/ویدیو/فایل)"

        seen_keys.add(data_post)
        items.append(
            {
                "external_key": f"tg:{data_post}",
                "title": title,
                "body": body[:3500],
                "norm_title": normalize_persian(title),
                "norm_body": normalize_persian(body[:3500]),
                "post_url": post_url,
                "published_at": _format_pub_time(pub_at),
                "has_media": has_media,
                "media": media_items,
            }
        )

    # Return newest-first order
    items.reverse()
    return channel_title[:60], items


def _strip_xml_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _html_to_plain(fragment: str) -> str:
    if not fragment:
        return ""
    if "<" not in fragment:
        return _clean_text_block(fragment)
    soup = BeautifulSoup(fragment, "html.parser")
    for bad in soup(["script", "style"]):
        bad.decompose()
    return _clean_text_block(soup.get_text(" ", strip=True))


def _collect_xml_media(node: ET.Element, feed_url: str, media_out: list[dict], seen_urls: set[str]) -> None:
    """Extract `<enclosure>`, `<media:content>`, `<media:thumbnail>`, `<media:group>`, and Atom enclosure `<link>`."""
    st = _strip_xml_ns(node.tag)
    if st == "group":
        for ch in node:
            _collect_xml_media(ch, feed_url, media_out, seen_urls)
        return

    raw_url = ""
    mime = (node.attrib.get("type") or "").strip()
    medium = (node.attrib.get("medium") or "").strip()
    fallback = "document"

    if st == "enclosure":
        raw_url = (node.attrib.get("url") or "").strip()
    elif st == "link" and (node.attrib.get("rel") or "").lower() == "enclosure":
        raw_url = (node.attrib.get("href") or "").strip()
    elif st == "content" and node.attrib.get("url"):
        raw_url = (node.attrib.get("url") or "").strip()
        fallback = "photo"
    elif st == "thumbnail" and node.attrib.get("url"):
        raw_url = (node.attrib.get("url") or "").strip()
        fallback = "photo"
    elif st == "image" and node.attrib.get("href"):
        raw_url = (node.attrib.get("href") or "").strip()
        fallback = "photo"

    if not raw_url or len(media_out) >= 10:
        return
    url = _normalize_media_url(raw_url, base_url=feed_url)
    if not url or url in seen_urls:
        return
    seen_urls.add(url)
    mtype = _media_type_from_mime_or_url(mime, url, medium=medium, fallback=fallback)
    media_out.append(
        {
            "type": mtype,
            "url": url,
            "name": _guess_media_name(url, mtype, len(media_out) + 1),
        }
    )


def parse_rss_xml(xml_bytes: bytes, feed_url: str) -> tuple[str, list[dict]]:
    """Parse RSS 2.0 / Atom / RDF XML bytes into `(feed_title, items)` with full media enclosures (pure, offline-testable)."""
    root = ET.fromstring(xml_bytes)
    root_tag = _strip_xml_ns(root.tag)
    feed_title = urlparse(feed_url).hostname or "RSS"
    items: list[dict] = []

    if root_tag == "feed":
        # Atom feed
        for child in root:
            t = _strip_xml_ns(child.tag)
            if t == "title" and (child.text or "").strip():
                feed_title = _clean_text_block(child.text or "")
            elif t == "entry":
                title_txt = ""
                body_txt = ""
                link_url = ""
                entry_id = ""
                pub = ""
                media_list: list[dict] = []
                seen_media: set[str] = set()
                for sub in child:
                    st = _strip_xml_ns(sub.tag)
                    if st == "title":
                        title_txt = _html_to_plain(sub.text or "")
                    elif st == "content" and sub.attrib.get("url"):
                        _collect_xml_media(sub, feed_url, media_list, seen_media)
                    elif st in ("content", "summary") and not body_txt:
                        body_txt = _html_to_plain(sub.text or "")
                    elif st == "id":
                        entry_id = (sub.text or "").strip()
                    elif st in ("published", "updated") and not pub:
                        pub = (sub.text or "").strip()
                    elif st == "link":
                        rel = (sub.attrib.get("rel") or "alternate").lower()
                        href = (sub.attrib.get("href") or "").strip()
                        if rel == "enclosure" and href:
                            _collect_xml_media(sub, feed_url, media_list, seen_media)
                        elif href and (not link_url or rel == "alternate"):
                            link_url = href
                    elif st in ("enclosure", "thumbnail", "group", "image"):
                        _collect_xml_media(sub, feed_url, media_list, seen_media)
                post_url = urljoin(feed_url, link_url) if link_url else feed_url
                key_seed = entry_id or post_url or title_txt
                if not key_seed:
                    continue
                ext_key = "rss:" + hashlib.sha1(key_seed.encode("utf-8", errors="ignore")).hexdigest()[:20]
                title = (title_txt or body_txt[:90] or "مطلب جدید")[:180]
                body = (body_txt or title)[:3500]
                items.append(
                    {
                        "external_key": ext_key,
                        "title": title,
                        "body": body,
                        "norm_title": normalize_persian(title),
                        "norm_body": normalize_persian(body),
                        "post_url": post_url,
                        "published_at": _format_pub_time(pub),
                        "has_media": bool(media_list),
                        "media": media_list,
                    }
                )
    else:
        # RSS 2.0 / RDF
        channel = root.find("channel")
        if channel is not None:
            t_el = channel.find("title")
            if t_el is not None and (t_el.text or "").strip():
                feed_title = _clean_text_block(t_el.text or "")
            raw_entries = list(channel.findall("item"))
        else:
            raw_entries = [el for el in root if _strip_xml_ns(el.tag) == "item"]

        for entry in raw_entries[:40]:
            title_txt = ""
            body_txt = ""
            link_url = ""
            guid = ""
            pub = ""
            media_list = []
            seen_media = set()
            for sub in entry:
                st = _strip_xml_ns(sub.tag)
                if st == "title":
                    title_txt = _html_to_plain(sub.text or "")
                elif st in ("encoded", "description"):
                    cand = _html_to_plain(sub.text or "")
                    if len(cand) > len(body_txt):
                        body_txt = cand
                elif st == "link" and (sub.text or "").strip():
                    link_url = (sub.text or "").strip()
                elif st == "guid" and (sub.text or "").strip():
                    guid = (sub.text or "").strip()
                elif st in ("pubdate", "date") and not pub:
                    pub = (sub.text or "").strip()
                elif st in ("enclosure", "content", "thumbnail", "group", "image"):
                    _collect_xml_media(sub, feed_url, media_list, seen_media)
            post_url = urljoin(feed_url, link_url) if link_url else feed_url
            key_seed = guid or post_url or title_txt
            if not key_seed:
                continue
            ext_key = "rss:" + hashlib.sha1(key_seed.encode("utf-8", errors="ignore")).hexdigest()[:20]
            title = (title_txt or body_txt[:90] or "خبر جدید")[:180]
            body = (body_txt or title)[:3500]
            items.append(
                {
                    "external_key": ext_key,
                    "title": title,
                    "body": body,
                    "norm_title": normalize_persian(title),
                    "norm_body": normalize_persian(body),
                    "post_url": post_url,
                    "published_at": _format_pub_time(pub),
                    "has_media": bool(media_list),
                    "media": media_list,
                }
            )

    return feed_title[:60], items[:30]


def discover_rss_and_parse_web(page_html: str, page_url: str) -> tuple[str | None, str, list[dict]]:
    """Inspect a webpage for an RSS/Atom `<link rel="alternate">` OR extract article links directly."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    site_title = _clean_text_block(soup.title.string) if soup.title and soup.title.string else (urlparse(page_url).hostname or "وب‌سایت")

    # 1. Auto-discover RSS/Atom alternate feed
    for link in soup.find_all("link", rel=True, href=True):
        rels = " ".join(link.get("rel") or []).lower() if isinstance(link.get("rel"), list) else str(link.get("rel")).lower()
        ltype = (link.get("type") or "").lower()
        if "alternate" in rels and any(t in ltype for t in ("rss", "atom", "xml")):
            feed_href = urljoin(page_url, str(link["href"]).strip())
            if is_public_http_url(feed_href, require_tld=True, resolve_dns=False):
                return feed_href, site_title[:60], []

    # 2. Fallback: extract article cards / headlines directly from HTML
    for bad in soup(["script", "style", "noscript", "nav", "footer"]):
        bad.decompose()

    items: list[dict] = []
    seen_urls: set[str] = set()
    containers = soup.select("article") or soup.select("main a[href], h2 a[href], h3 a[href]")
    for node in containers:
        if node.name == "a":
            a = node
            body_text = ""
        else:
            a = node.find("a", href=True)
            if not a:
                continue
            p_el = node.find("p")
            body_text = _clean_text_block(p_el.get_text(" ", strip=True)) if p_el else ""
        title_txt = _clean_text_block(a.get_text(" ", strip=True))
        if len(title_txt) < 10:
            continue
        href = urljoin(page_url, str(a["href"]).strip())
        if not href.startswith(("http://", "https://")) or href in seen_urls:
            continue
        seen_urls.add(href)
        ext_key = "web:" + hashlib.sha1(href.encode("utf-8", errors="ignore")).hexdigest()[:20]
        body = (body_text or title_txt)[:2000]
        media_list: list[dict] = []
        if node.name != "a":
            img = node.find("img", src=True)
            img_url = _normalize_media_url(img.get("src"), base_url=page_url) if img else ""
            if img_url and is_public_http_url(img_url, require_tld=True, resolve_dns=False):
                media_list.append({"type": "photo", "url": img_url, "name": _guess_media_name(img_url, "photo", 1)})
        items.append(
            {
                "external_key": ext_key,
                "title": title_txt[:180],
                "body": body,
                "norm_title": normalize_persian(title_txt[:180]),
                "norm_body": normalize_persian(body),
                "post_url": href,
                "published_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "has_media": bool(media_list),
                "media": media_list,
            }
        )
        if len(items) >= 20:
            break

    return None, site_title[:60], items


def _format_pub_time(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return datetime.now().strftime("%Y-%m-%d %H:%M")
    # ISO-8601 like 2026-12-09T10:15:00+00:00 -> 2026-12-09 10:15
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", s)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    return s[:32]


# ---------- 4. Live Async Network Fetchers ----------

async def _http_get_bytes(url: str, *, max_bytes: int = 2 * 1024 * 1024, timeout_sec: float = 12.0) -> tuple[bytes, str]:
    if not await asyncio.to_thread(is_public_http_url, url, require_tld=True, resolve_dns=True):
        raise SourceError("آدرس نامعتبر یا غیرعمومی است.")
    timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=min(5.0, timeout_sec))
    headers = {"User-Agent": _BROWSER_UA, "Accept-Language": "fa,en;q=0.9"}
    async with http_session(url, settings.proxy_url, headers=headers, timeout=timeout) as (sess, req_proxy):
        async with sess.get(url, proxy=req_proxy, allow_redirects=True) as resp:
            if resp.status != 200:
                raise SourceError(f"دسترسی به منبع ممکن نشد (HTTP {resp.status}).")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > max_bytes:
                    break
                chunks.append(chunk)
            return b"".join(chunks), str(resp.url)


async def download_post_media(
    media_items: list[dict] | tuple[dict, ...],
    workdir: Path,
    *,
    max_files: int = 10,
    timeout_sec: float = 25.0,
) -> list[tuple[str, Path, str]]:
    """Safely download public post media assets into `workdir` (SSRF-checked, 256 KB streaming, bypass-limit capped).

    Returns ordered list of `(media_type, local_path, display_name)`.
    """
    if not media_items:
        return []
    cap = max(1, min(10, int(max_files)))
    max_bytes = get_max_bypass_bytes()
    workdir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(3)
    timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=8)
    headers = {"User-Agent": _BROWSER_UA, "Accept": "*/*"}

    async def _download_one(idx: int, item: dict) -> tuple[int, str, Path, str] | None:
        if not isinstance(item, dict):
            return None
        url = _normalize_media_url(item.get("url"))
        if not url or not await asyncio.to_thread(is_public_http_url, url, require_tld=True, resolve_dns=True):
            return None
        declared_type = str(item.get("type") or "photo").strip().lower()
        raw_name = str(item.get("name") or "").strip()

        async with sem:
            target: Path | None = None
            try:
                async with http_session(url, settings.proxy_url, headers=headers, timeout=timeout) as (sess, req_proxy):
                    async with sess.get(url, proxy=req_proxy, allow_redirects=True) as resp:
                        if resp.status != 200:
                            return None
                        final_url = str(resp.url)
                        if final_url != url and not await asyncio.to_thread(
                            is_public_http_url, final_url, require_tld=True, resolve_dns=True
                        ):
                            return None
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit() and int(cl) > max_bytes:
                            return None
                        ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                        # Reject HTML error pages returned by CDNs instead of actual media
                        if ct in ("text/html", "application/xhtml+xml"):
                            return None

                        eff_type = declared_type
                        if eff_type not in ("photo", "video", "voice", "audio", "document"):
                            eff_type = _media_type_from_mime_or_url(ct, final_url, fallback="document")
                        elif ct and (ct.startswith("video/") or ct == "image/gif"):
                            eff_type = "video"
                        elif ct and eff_type == "document":
                            guessed = _media_type_from_mime_or_url(ct, final_url, fallback="document")
                            if guessed in ("photo", "video", "voice", "audio"):
                                eff_type = guessed

                        display_name = _guess_media_name(final_url, eff_type, idx + 1, explicit_name=raw_name)
                        if not Path(display_name).suffix:
                            ext = mimetypes.guess_extension(ct) if ct else None
                            display_name = f"{display_name}{ext or _DEFAULT_EXT_BY_TYPE.get(eff_type, '.bin')}"
                        display_name = safe_name(display_name, default=f"media_{idx + 1}.bin", max_len=120)
                        target = workdir / f"{idx:02d}_{display_name}"

                        written = 0
                        with target.open("wb") as fh:
                            async for chunk in resp.content.iter_chunked(_MEDIA_STREAM_CHUNK):
                                if not chunk:
                                    continue
                                written += len(chunk)
                                if written > max_bytes:
                                    fh.close()
                                    target.unlink(missing_ok=True)
                                    return None
                                fh.write(chunk)
                        if written <= 0:
                            target.unlink(missing_ok=True)
                            return None
                        return idx, eff_type, target, display_name
            except Exception as exc:
                log.debug("tracker media download failed (%s): %s", url, exc)
                if target is not None:
                    target.unlink(missing_ok=True)
                return None

    results = await asyncio.gather(
        *[_download_one(i, it) for i, it in enumerate(list(media_items)[:cap])],
        return_exceptions=True,
    )
    ordered = [r for r in results if isinstance(r, tuple)]
    ordered.sort(key=lambda tup: tup[0])
    return [(mtype, path, fname) for _, mtype, path, fname in ordered]


async def fetch_telegram_channel(channel_username: str, *, pages: int = 1, timeout_sec: float = 12.0) -> tuple[str, list[dict]]:
    """Fetch public Telegram channel posts via `https://t.me/s/<channel>` without any userbot."""
    ch = channel_username.lstrip("@").strip()
    if not _TG_USERNAME_RE.match(ch):
        raise SourceError("آیدی کانال تلگرام معتبر نیست.")
    url = f"https://t.me/s/{ch}"
    raw_bytes, _ = await _http_get_bytes(url, timeout_sec=timeout_sec)
    page_html = raw_bytes.decode("utf-8", errors="replace")
    title, items = await asyncio.to_thread(parse_telegram_preview_html, page_html, ch)
    if not items and "tgme_page_extra" not in page_html and "tgme_channel_info" not in page_html:
        raise SourceError("این کانال عمومی نیست یا پیش‌نمایش وب آن در تلگرام غیرفعال است.")

    if pages > 1 and items:
        # Optional 2nd page of older history (?before=<min_post_id>)
        post_nums = []
        for it in items:
            m = re.search(r"/(\d+)$", it.get("post_url", ""))
            if m:
                post_nums.append(int(m.group(1)))
        if post_nums:
            oldest_id = min(post_nums)
            try:
                more_bytes, _ = await _http_get_bytes(f"{url}?before={oldest_id}", timeout_sec=12.0)
                _, more_items = await asyncio.to_thread(
                    parse_telegram_preview_html, more_bytes.decode("utf-8", errors="replace"), ch
                )
                seen = {it["external_key"] for it in items}
                for it in more_items:
                    if it["external_key"] not in seen:
                        seen.add(it["external_key"])
                        items.append(it)
            except Exception:
                pass
    return title, items


async def fetch_rss_feed(url: str, *, timeout_sec: float = 12.0) -> tuple[str, list[dict]]:
    raw_bytes, final_url = await _http_get_bytes(url, timeout_sec=timeout_sec)
    try:
        return await asyncio.to_thread(parse_rss_xml, raw_bytes, final_url)
    except ET.ParseError as exc:
        raise SourceError("ساختار XML فید RSS/Atom معتبر نیست.") from exc


async def fetch_source_live(source_type: str, fetch_url: str, handle_or_url: str) -> tuple[str, str, str, list[dict]]:
    """Fetch live items for any source. Returns `(effective_type, effective_fetch_url, resolved_name, items)`."""
    if source_type == "telegram":
        ch = handle_or_url.lstrip("@").strip()
        if "/" in ch:
            m = _TG_URL_RE.match(ch)
            ch = m.group(1) if m else ch.rsplit("/", 1)[-1]
        title, items = await fetch_telegram_channel(ch, pages=1)
        return "telegram", f"https://t.me/s/{ch}", title, items

    if source_type == "rss":
        title, items = await fetch_rss_feed(fetch_url)
        return "rss", fetch_url, title, items

    # Web source: auto-discover RSS/Atom if available, else parse article cards
    raw_bytes, final_url = await _http_get_bytes(fetch_url, timeout_sec=12.0)
    page_html = raw_bytes.decode("utf-8", errors="replace")
    rss_url, site_title, web_items = await asyncio.to_thread(discover_rss_and_parse_web, page_html, final_url)
    if rss_url:
        try:
            feed_title, rss_items = await fetch_rss_feed(rss_url)
            if rss_items:
                return "rss", rss_url, feed_title or site_title, rss_items
        except Exception:
            pass
    return "web", final_url, site_title, web_items


# ---------- 5. Persistent Source Management & Sync ----------

async def add_and_sync_source(
    user_id: int,
    raw_input: str,
    *,
    hint_type: str | None = None,
    include_keywords: tuple[str, ...] = (),
) -> tuple[dict, bool, int]:
    """Validate, persist in SQLite WAL, and perform an initial live sync (seeding FTS5 without alert spam).

    Returns `(source_dict, created_new, indexed_item_count)`.
    """
    existing = await db.tracker_list_sources(user_id, limit=MAX_SOURCES_PER_USER + 1)
    stype, handle, fetch_url, default_name = parse_source_input(raw_input, hint_type=hint_type)

    already = next((s for s in existing if s["fetch_url"] == fetch_url), None)
    if already:
        _, new_items = await sync_source(user_id, already["id"], initial_seed=True)
        updated = await db.tracker_get_source(user_id, already["id"]) or already
        return updated, False, len(new_items)

    if len(existing) >= MAX_SOURCES_PER_USER:
        raise SourceError(f"حداکثر {MAX_SOURCES_PER_USER} منبع فعال برای هر کاربر مجاز است؛ ابتدا یکی را حذف کنید.")

    # Verify live reachability & auto-resolve title/RSS before saving
    eff_type, eff_url, resolved_name, live_items = await fetch_source_live(stype, fetch_url, handle)
    src, created = await db.tracker_add_source(
        user_id,
        eff_type,
        resolved_name or default_name,
        handle,
        eff_url,
        include_keywords=include_keywords,
        alerts_enabled=True,
    )
    inserted = await db.tracker_upsert_items(user_id, src["id"], live_items, mark_alert_sent=True)
    last_key = live_items[0]["external_key"] if live_items else ""
    await db.tracker_update_source_meta(src["id"], last_item_key=last_key, mark_polled=True)
    fresh = await db.tracker_get_source(user_id, src["id"]) or src
    return fresh, created, len(inserted)


async def sync_source(user_id: int, source_id: int, *, initial_seed: bool = False) -> tuple[dict | None, list[dict]]:
    """Fetch latest posts for one persisted source, index into FTS5, and return matching NEW items."""
    src = await db.tracker_get_source(user_id, source_id)
    if not src:
        return None, []
    if src["source_type"] == "telegram_bot":
        return src, []  # Linked channels arrive through Bot API updates, never public-page scraping.
    eff_type, eff_url, resolved_name, live_items = await fetch_source_live(
        src["source_type"], src["fetch_url"], src["handle_or_url"]
    )
    is_first_poll = initial_seed or not src.get("last_polled_at")
    inserted = await db.tracker_upsert_items(user_id, source_id, live_items, mark_alert_sent=is_first_poll)
    last_key = live_items[0]["external_key"] if live_items else src.get("last_item_key", "")
    await db.tracker_update_source_meta(
        source_id,
        name=resolved_name if resolved_name and resolved_name != src["name"] else None,
        fetch_url=eff_url if eff_url != src["fetch_url"] else None,
        source_type=eff_type if eff_type != src["source_type"] else None,
        last_item_key=last_key,
        mark_polled=True,
    )
    refreshed = await db.tracker_get_source(user_id, source_id) or src
    if is_first_poll:
        return refreshed, inserted

    inc = refreshed.get("include_keywords") or ()
    exc = refreshed.get("exclude_keywords") or ()
    matched = [
        it for it in inserted if matches_keywords(f"{it.get('title', '')} {it.get('body', '')}", inc, exc)
    ]
    return refreshed, matched


# ---------- 6. Mode 1: High-Precision Search Across User's Saved Sources (FTS5 + Persian Ranking) ----------

def _score_relevance(title: str, body: str, pq: ParsedQuery, *, bm25: float = 0.0, live_verified: bool = False) -> float:
    ntitle = normalize_persian(title)
    nbody = normalize_persian(body)
    combined = f"{ntitle} {nbody}".strip()
    compact = combined.replace(" ", "")

    # Hard exclusion filter
    for ex in pq.excludes:
        if ex and (ex in combined or (len(ex) >= 4 and ex.replace(" ", "") in compact)):
            return -1.0

    # Exact quoted phrase enforcement
    for ph in pq.phrases:
        if ph not in combined and ph.replace(" ", "") not in compact:
            return -1.0

    score = max(0.0, -float(bm25)) * 4.0
    if live_verified:
        score += 15.0

    full_norm = normalize_persian(pq.raw)
    if full_norm and (full_norm in combined or (len(full_norm) >= 4 and full_norm.replace(" ", "") in compact)):
        score += 40.0
    if full_norm and full_norm in ntitle:
        score += 20.0

    matched_terms = 0
    for tm in pq.terms:
        if tm in ntitle:
            score += 12.0
            matched_terms += 1
        elif tm in combined or (len(tm) >= 4 and tm in compact):
            score += 6.0
            matched_terms += 1
    if pq.terms and matched_terms == len(pq.terms):
        score += 25.0
    elif pq.terms and matched_terms == 0 and not pq.phrases:
        return -1.0

    return round(score, 2)


async def search_my_sources(user_id: int, raw_query: str, *, limit: int = 12) -> tuple[list[dict], list[dict]]:
    """High-precision Persian FTS5 search across the user's saved sources & indexed posts.

    Returns `(matching_sources, ranked_items)`.
    """
    pq = parse_search_query(raw_query)
    sources = await db.tracker_list_sources(user_id, limit=50)
    q_norm = normalize_persian(raw_query)

    # 1. Match saved source names/handles/keywords
    matched_sources = [
        s
        for s in sources
        if q_norm
        and (
            q_norm in normalize_persian(f"{s['name']} {s['handle_or_url']} {' '.join(s['include_keywords'])}")
            or (pq.terms and all(t in normalize_persian(f"{s['name']} {s['handle_or_url']}") for t in pq.terms))
        )
    ]

    # 2. Primary SQLite FTS5 BM25 search
    candidates: list[dict] = []
    if pq.fts_expr:
        try:
            candidates = await db.tracker_search_fts(user_id, pq.fts_expr, limit=40)
        except Exception as exc:
            log.warning("tracker FTS5 search fallback (%s): %s", pq.fts_expr, exc)

    # 3. Compact fallback for ZWNJ-glued Persian queries (e.g., 'بیتکوین' vs 'بیت کوین')
    if len(candidates) < limit and (pq.terms or pq.phrases):
        recent = await db.tracker_recent_items(user_id, limit=120)
        seen_ids = {it["id"] for it in candidates}
        for it in recent:
            if it["id"] not in seen_ids:
                candidates.append(it)

    scored: list[tuple[float, dict]] = []
    for it in candidates:
        sc = _score_relevance(it["title"], it["body"], pq, bm25=it.get("bm25", 0.0))
        if sc >= 0:
            item_copy = dict(it)
            item_copy["score"] = sc
            scored.append((sc, item_copy))

    scored.sort(key=lambda pair: (pair[0], pair[1].get("id", 0)), reverse=True)
    return matched_sources[:6], [it for _, it in scored[:limit]]


# ---------- 7. Mode 2: Public Telegram Channel & Post Search (Keyless OSS DDGS + Live t.me/s/) ----------

@dataclass(frozen=True)
class PublicTelegramHit:
    channel: str
    channel_title: str
    title: str
    snippet: str
    post_url: str
    published_at: str
    has_media: bool
    live_verified: bool
    score: float
    media: tuple[tuple[str, str, str], ...] = ()

    def media_dicts(self) -> list[dict]:
        return [{"type": t, "url": u, "name": n} for t, u, n in self.media]


_TME_LINK_RE = re.compile(r"https?://(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:/(\d+))?", re.I)


def _ddgs_telegram_search_blocking(query: str, max_results: int = 18) -> list[dict]:
    """Run keyless DuckDuckGo/metasearch (`ddgs`) scoped to public `t.me` channels & posts concurrently."""
    try:
        from ddgs import DDGS
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # type: ignore
        except ImportError:
            return []

    clean_q = _MULTI_SPACE_RE.sub(" ", (query or "").strip())
    if not clean_q:
        return []
    queries = (f"site:t.me/s/ {clean_q}", f"site:t.me {clean_q}")

    def _run_one(q: str) -> list[dict]:
        rows: list[dict] = []
        try:
            with DDGS(timeout=7) as ddgs:
                for row in ddgs.text(q, max_results=max_results):
                    href = str(row.get("href") or row.get("link") or "").strip()
                    if href and _TME_LINK_RE.match(href):
                        rows.append(row)
        except Exception as exc:
            log.debug("ddgs telegram search query failed (%s): %s", q, exc)
        return rows

    pool = ThreadPoolExecutor(max_workers=len(queries))
    try:
        futures = [pool.submit(_run_one, q) for q in queries]
        cf_wait(futures, timeout=8.5)
        hits: list[dict] = []
        seen_hrefs: set[str] = set()
        for fut in futures:
            if not fut.done() or fut.cancelled():
                continue
            try:
                batch = fut.result(timeout=0)
            except Exception:
                continue
            for row in batch:
                href = str(row.get("href") or row.get("link") or "").strip()
                if href and href not in seen_hrefs:
                    seen_hrefs.add(href)
                    hits.append(row)
        return hits
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


async def search_public_telegram(raw_query: str, *, limit: int = 10) -> list[PublicTelegramHit]:
    """Search public Telegram channels/posts without any userbot, enriched & verified live via `t.me/s/`."""
    pq = parse_search_query(raw_query)
    if not pq.terms and not pq.phrases:
        return []

    try:
        raw_hits = await asyncio.wait_for(
            asyncio.to_thread(_ddgs_telegram_search_blocking, raw_query, 18),
            timeout=10.5,
        )
    except asyncio.TimeoutError:
        raw_hits = []
    discovered_channels: list[str] = []
    web_results: list[PublicTelegramHit] = []
    seen_urls: set[str] = set()

    for row in raw_hits:
        href = str(row.get("href") or row.get("link") or "").strip()
        m = _TME_LINK_RE.match(href)
        if not m:
            continue
        ch = m.group(1)
        if ch.lower() in ("joinchat", "addstickers", "share", "s", "iv"):
            continue
        if ch.lower() not in [c.lower() for c in discovered_channels]:
            discovered_channels.append(ch)
        post_id = m.group(2)
        canon_url = f"https://t.me/{ch}/{post_id}" if post_id else f"https://t.me/s/{ch}"
        if canon_url in seen_urls:
            continue
        title = _clean_text_block(str(row.get("title") or f"@{ch}"))[:140]
        snippet = _clean_text_block(str(row.get("body") or row.get("snippet") or ""))[:450]
        sc = _score_relevance(title, snippet, pq, live_verified=False)
        if sc < 0:
            # Allow channel discovery hits with mild score if query words appear loosely
            sc = 1.0 if not pq.excludes else -1.0
        if sc >= 0:
            seen_urls.add(canon_url)
            web_results.append(
                PublicTelegramHit(
                    channel=ch,
                    channel_title=f"@{ch}",
                    title=title,
                    snippet=snippet or f"کانال عمومی @{ch}",
                    post_url=canon_url,
                    published_at="ایندکس عمومی وب",
                    has_media=False,
                    live_verified=False,
                    score=sc,
                )
            )

    # Enrich top 4 discovered public channels directly via live `t.me/s/<channel>` for exact Persian matches!
    sem = asyncio.Semaphore(4)

    async def _probe_channel(ch_name: str) -> list[PublicTelegramHit]:
        async with sem:
            try:
                ch_title, posts = await asyncio.wait_for(
                    fetch_telegram_channel(ch_name, pages=1, timeout_sec=6.0),
                    timeout=6.5,
                )
            except Exception:
                return []
        found: list[PublicTelegramHit] = []
        for p in posts:
            sc = _score_relevance(p["title"], p["body"], pq, live_verified=True)
            if sc > 0:
                found.append(
                    PublicTelegramHit(
                        channel=ch_name,
                        channel_title=ch_title,
                        title=p["title"],
                        snippet=p["body"][:450],
                        post_url=p["post_url"],
                        published_at=p["published_at"],
                        has_media=bool(p["has_media"]),
                        live_verified=True,
                        score=sc,
                        media=tuple(
                            (str(m.get("type") or "photo"), str(m.get("url") or ""), str(m.get("name") or ""))
                            for m in (p.get("media") or [])
                            if isinstance(m, dict) and m.get("url")
                        ),
                    )
                )
        return found

    live_batches = await asyncio.gather(*[_probe_channel(ch) for ch in discovered_channels[:4]], return_exceptions=True)
    merged: dict[str, PublicTelegramHit] = {}
    for batch in live_batches:
        if isinstance(batch, list):
            for hit in batch:
                prev = merged.get(hit.post_url)
                if prev is None or hit.score > prev.score:
                    merged[hit.post_url] = hit
    for hit in web_results:
        if hit.post_url not in merged:
            merged[hit.post_url] = hit

    ranked = sorted(merged.values(), key=lambda h: (h.live_verified, h.score), reverse=True)
    return ranked[:limit]


# ---------- 8. Mode 3: Lightweight Async Background Alert Poller ----------

NotifyCallback = Callable[[int, dict, dict], Awaitable[None]]


async def poll_due_sources_once(notify_cb: NotifyCallback, *, batch_limit: int = 30) -> int:
    """Poll active user sources once with bounded concurrency and notify users on new matching posts."""
    sources = await db.tracker_list_due_sources(limit=batch_limit)
    if not sources:
        return 0

    sem = asyncio.Semaphore(MAX_POLL_CONCURRENCY)
    alerts_sent = 0

    async def _poll_one(src: dict) -> int:
        async with sem:
            try:
                refreshed, matched_items = await asyncio.wait_for(
                    sync_source(src["user_id"], src["id"], initial_seed=False),
                    timeout=15.0,
                )
            except Exception as exc:
                log.debug("tracker poll skipped source %s (%s): %s", src.get("id"), src.get("fetch_url"), exc)
                await db.tracker_update_source_meta(src["id"], mark_polled=True)
                return 0
        if not refreshed or not matched_items:
            return 0

        sent_ids: list[int] = []
        # Deliver up to 5 newest matching items per poll cycle to avoid flooding the user
        for item in reversed(matched_items[:5]):
            try:
                await notify_cb(refreshed["user_id"], refreshed, item)
                if item.get("id"):
                    sent_ids.append(int(item["id"]))
                await asyncio.sleep(0.35)
            except Exception as exc:
                log.debug("tracker alert notify failed uid=%s: %s", refreshed["user_id"], exc)
        if sent_ids:
            await db.tracker_mark_alerts_sent(sent_ids)
        return len(sent_ids)

    counts = await asyncio.gather(*[_poll_one(s) for s in sources], return_exceptions=True)
    for c in counts:
        if isinstance(c, int):
            alerts_sent += c
    return alerts_sent


async def tracker_poller_loop(notify_cb: NotifyCallback, *, interval: int | None = None) -> None:
    """Background async loop polling active tracker sources on a polite interval (with periodic DB pruning)."""
    wait_sec = max(30, int(interval if interval is not None else getattr(settings, "tracker_poll_interval_seconds", 180)))
    # Brief initial delay so bot startup & polling settle first
    await asyncio.sleep(15)
    cycle = 0
    while True:
        try:
            sent = await poll_due_sources_once(notify_cb)
            if sent:
                log.info("Tracker poller delivered %d live alert(s)", sent)
            cycle += 1
            if cycle % 20 == 0:
                pruned = await db.tracker_prune_items(max_age_days=30, max_per_source=250)
                if pruned:
                    log.info("Tracker periodic prune removed %d stale item(s)", pruned)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Tracker background poller cycle failed")
        await asyncio.sleep(wait_sec)

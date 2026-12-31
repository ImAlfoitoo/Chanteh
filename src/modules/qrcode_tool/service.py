"""QR Code generator & smart scanner (pure UI-agnostic business logic: Text/URL/Wi-Fi/vCard + SQLite file_id deep links)."""
from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

import qrcode
from PIL import Image, ImageOps

if TYPE_CHECKING:
    import cv2
    import numpy as np

from database import db
from utils.http import is_public_http_url

NAME = "qrcode_tool"
BOT_USERNAME = "ChantehTools_bot"
QR_TOKEN_PREFIX = "qr_"
MAX_QR_BYTES = 2500
_DIRECT_VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi")
_URL_ONLY_RE = re.compile(r"^https?://[^\s<>\"']+$", re.I)
_QR_TOKEN_RE = re.compile(r"^qr_[A-Za-z0-9_-]{6,32}$")
_LM_TOKEN_RE = re.compile(r"^lm_[A-Za-z0-9_-]{6,32}$")

_WIFI_SHORT_RE = re.compile(r"^(?:wifi|وای[\u200c\s]?فای)\s*[:：]\s*(.+?)\s*/\s*(.*)$", re.I)
_VCARD_SHORT_RE = re.compile(r"^(?:vcard|contact|مخاطب)\s*[:：]\s*(.+)$", re.I)


def split_escaped(text: str, sep: str) -> list[str]:
    """Split text on unescaped `sep` characters (honouring ZXing backslash escapes like \\; and \\:)."""
    parts: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == sep:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    parts.append("".join(buf))
    return parts


def parse_wifi_payload(code: str) -> dict[str, str]:
    """Parse ZXing `WIFI:T:...;S:...;P:...;;` string into clean fields."""
    fields: dict[str, str] = {}
    if not (code or "").upper().startswith("WIFI:"):
        return fields
    for part in split_escaped(code[5:], ";"):
        if ":" in part:
            k, v = part.split(":", 1)
            fields[k.upper()] = v
    return {"ssid": fields.get("S", ""), "password": fields.get("P", ""), "security": fields.get("T", "")}


def parse_vcard_payload(code: str) -> dict[str, str]:
    """Extract name, phone, and email from a vCard payload."""
    name = tel = email = ""
    for ln in (code or "").splitlines():
        u = ln.upper()
        if u.startswith("FN:") and not name:
            name = ln.split(":", 1)[1].strip()
        elif u.startswith("TEL") and ":" in ln and not tel:
            tel = ln.split(":", 1)[1].strip()
        elif u.startswith("EMAIL") and ":" in ln and not email:
            email = ln.split(":", 1)[1].strip()
    return {"name": name, "tel": tel, "email": email}


def new_qr_token() -> str:
    """Generate a compact unguessable token (`qr_...`) for photo/file QR deep links."""
    return f"{QR_TOKEN_PREFIX}{secrets.token_urlsafe(8)}"


def is_valid_qr_token(token: str) -> bool:
    return bool(_QR_TOKEN_RE.match((token or "").strip()))


def build_qr_deep_link(token: str, bot_username: str = BOT_USERNAME) -> str:
    uname = (bot_username or BOT_USERNAME).lstrip("@")
    return f"https://t.me/{uname}?start={token}"


def _extract_start_payload(raw_url: str, bot_username: str = BOT_USERNAME) -> str:
    """Extract `?start=<payload>` from a Chanteh Telegram deep link URL, or empty string."""
    try:
        p = urlparse((raw_url or "").strip())
    except Exception:
        return ""
    host = (p.hostname or "").strip().lower().removeprefix("www.")
    if host not in ("t.me", "telegram.me", "telegram.dog"):
        return ""
    path_uname = (p.path or "").strip("/").lower()
    if path_uname != (bot_username or BOT_USERNAME).lstrip("@").lower():
        return ""
    starts = parse_qs(p.query).get("start") or []
    return (starts[0] or "").strip() if starts else ""


def extract_chanteh_qr_token(raw_url: str, bot_username: str = BOT_USERNAME) -> str | None:
    payload = _extract_start_payload(raw_url, bot_username=bot_username)
    return payload if is_valid_qr_token(payload) else None


def extract_chanteh_lm_token(raw_url: str, bot_username: str = BOT_USERNAME) -> str | None:
    payload = _extract_start_payload(raw_url, bot_username=bot_username)
    return payload if _LM_TOKEN_RE.match(payload) else None


async def create_media_qr_link(creator_id: int, item: dict) -> tuple[str, str, str]:
    """Store uploaded photo/file Telegram `file_id` in SQLite WAL (zero disk) and return `(token, deep_link_url, title)`."""
    from modules.link_maker import service as lm_service

    token = new_qr_token()
    title = lm_service.summarize_items([item])
    await db.link_create(
        token,
        creator_id,
        title,
        [item],
        description="فایل متصل به QR Code اختصاصی چنته",
    )
    return token, build_qr_deep_link(token), title


async def resolve_qr_media_link(token: str) -> tuple[str, dict | None]:
    """Pure SQLite resolver for `qr_<token>` deep links; returns `('ok'|'not_found'|'disabled', link_dict)`."""
    if not is_valid_qr_token(token):
        return "not_found", None
    link = await db.link_get(token)
    if not link or not link["items"]:
        return "not_found", None
    if not link["is_active"]:
        return "disabled", link
    await db.link_increment_views(token)
    updated = dict(link)
    updated["views"] = int(link.get("views") or 0) + 1
    return "ok", updated


def classify_qr_payload(code: str) -> tuple[str, dict]:
    """Classify decoded QR content for smart content-aware actions.

    Returns `(kind, meta)` where `kind` is one of:
    `'chanteh_qr' | 'chanteh_lm' | 'wifi' | 'vcard' | 'tel' | 'mailto' | 'geo' | 'video_url' | 'web_url' | 'plain_text'`.
    """
    raw = (code or "").strip()
    qr_tok = extract_chanteh_qr_token(raw)
    if qr_tok:
        return "chanteh_qr", {"token": qr_tok, "url": raw}
    lm_tok = extract_chanteh_lm_token(raw)
    if lm_tok:
        return "chanteh_lm", {"token": lm_tok, "url": raw}

    upper = raw.upper()
    if upper.startswith("WIFI:"):
        return "wifi", {"raw": raw}
    if upper.startswith("BEGIN:VCARD"):
        return "vcard", {"raw": raw}
    if upper.startswith("TEL:"):
        return "tel", {"value": raw[4:].strip()}
    if upper.startswith("MAILTO:"):
        return "mailto", {"value": raw[7:].strip()}
    if upper.startswith("GEO:"):
        return "geo", {"value": raw[4:].split("?", 1)[0].strip()}

    if _URL_ONLY_RE.match(raw):
        p = urlparse(raw)
        host = (p.hostname or "").lower().removeprefix("www.")
        path_low = (p.path or "").lower()
        if path_low.endswith(_DIRECT_VIDEO_EXTS):
            return "video_url", {"url": raw, "host": host, "mode": "direct", "platform": None}
        from modules.downloader import service as dl_service

        plat = dl_service.detect_platform(raw)
        if plat and plat not in dl_service.AUDIO_ONLY:
            return "video_url", {"url": raw, "host": host, "mode": "platform", "platform": plat}
        return "web_url", {"url": raw, "host": host}

    return "plain_text", {"text": raw}


def _extract_html_title_blocking(html_text: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "html.parser")
    return (soup.title.get_text(" ", strip=True) if soup.title else "")[:120]


async def fetch_page_title(url: str, timeout_sec: float = 3.5) -> str:
    """Best-effort fast HTML <title> preview for decoded public website QR links (never raises)."""
    if not is_public_http_url(url):
        return ""
    import asyncio
    import aiohttp

    from core.config import settings
    from utils.http import http_session

    try:
        timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=2.5)
        headers = {"User-Agent": "Mozilla/5.0 (Chanteh QR preview)"}
        async with http_session(url, settings.proxy_url, headers=headers, timeout=timeout) as (s, req_proxy):
            async with s.get(url, proxy=req_proxy, allow_redirects=True) as r:
                ctype = (r.headers.get("Content-Type") or "").lower()
                if r.status != 200 or "html" not in ctype:
                    return ""
                chunk = await r.content.read(32768)
        return await asyncio.to_thread(_extract_html_title_blocking, chunk.decode("utf-8", errors="replace"))
    except Exception:
        return ""


def _escape_wifi_field(val: str) -> str:
    return re.sub(r"([\\;,:\"])", r"\\\1", val.strip())


def normalize_qr_input(data: str) -> str:
    """Convert human-friendly Wi-Fi (`wifi: Name / Pass`) or vCard (`vcard: Name / Phone / Email`) shorthands into standard QR payloads."""
    text = (data or "").strip()
    if not text:
        return text
    up = text.upper()
    if up.startswith(("WIFI:T:", "BEGIN:VCARD")):
        return text
    m = _WIFI_SHORT_RE.match(text)
    if m:
        ssid, pwd = m.group(1).strip(), m.group(2).strip()
        if ssid:
            sec = "WPA" if pwd else "nopass"
            return f"WIFI:T:{sec};S:{_escape_wifi_field(ssid)};P:{_escape_wifi_field(pwd)};;"
    mv = _VCARD_SHORT_RE.match(text)
    if mv:
        parts = [p.strip() for p in mv.group(1).split("/") if p.strip()]
        if parts:
            lines = ["BEGIN:VCARD", "VERSION:3.0", f"FN:{parts[0]}"]
            for p in parts[1:]:
                if "@" in p:
                    lines.append(f"EMAIL:{p}")
                else:
                    lines.append(f"TEL:{p}")
            lines.append("END:VCARD")
            return "\n".join(lines)
    return text


def generate_qr(data: str, outdir: Path, filename: str = "qrcode.png") -> Path:
    """Generate a crisp PNG QR code from text, URL, or Wi-Fi payload."""
    text = normalize_qr_input(data)
    if not text:
        raise ValueError("empty qr data")
    if len(text.encode("utf-8")) > MAX_QR_BYTES:
        raise ValueError("too_long")
    outdir.mkdir(parents=True, exist_ok=True)
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=4,
    )
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    out = outdir / filename
    img.save(out, format="PNG")
    return out


def _detect_with_zxing(candidates: list[np.ndarray]) -> list[str]:
    """Primary fast C++ QR decoder via zxing-cpp (handles rotation, skew, blur, dark-mode, multi-QR)."""
    try:
        import zxingcpp
    except ImportError:
        return []
    results: list[str] = []
    for arr in candidates:
        try:
            hits = zxingcpp.read_barcodes(arr, formats=zxingcpp.BarcodeFormat.QRCode)
        except Exception:
            continue
        for h in hits:
            txt = (h.text or "").strip()
            if txt and txt not in results:
                results.append(txt)
        if results:
            return results
    return results


def _detect_from_bgr(detector: cv2.QRCodeDetector, bgr: np.ndarray) -> list[str]:
    found: list[str] = []
    try:
        ok, decoded, _, _ = detector.detectAndDecodeMulti(bgr)
        if ok and decoded:
            found.extend(d for d in decoded if d)
    except Exception:
        pass
    if not found:
        try:
            val, _, _ = detector.detectAndDecode(bgr)
            if val:
                found.append(val)
        except Exception:
            pass
    return found


def decode_qr(image_path: Path) -> list[str]:
    """Decode QR code(s) using zxing-cpp primary + staged Pillow/OpenCV preprocessing & fallback."""
    import cv2
    import numpy as np

    with Image.open(image_path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        if max(im.size) > 1600:
            im.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        elif min(im.size) < 300:
            im = im.resize((im.width * 2, im.height * 2), Image.Resampling.BICUBIC)
        rgb = np.array(im)

        # Fast-path: 95% of clean QR images decode immediately from raw RGB without building 10 OpenCV views
        fast_hits = _detect_with_zxing([rgb])
        if fast_hits:
            return fast_hits
        enhanced = np.array(ImageOps.autocontrast(im.convert("L")))

    inverted = cv2.bitwise_not(enhanced)
    pad = cv2.copyMakeBorder(enhanced, 28, 28, 28, 28, cv2.BORDER_CONSTANT, value=255)
    inv_pad = cv2.copyMakeBorder(inverted, 28, 28, 28, 28, cv2.BORDER_CONSTANT, value=255)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    _, otsu = cv2.threshold(enhanced, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    otsu_pad = cv2.copyMakeBorder(otsu, 32, 32, 32, 32, cv2.BORDER_CONSTANT, value=255)
    adaptive = cv2.adaptiveThreshold(enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 7)

    # Stage 1: blazing-fast zxing-cpp C++ engine across key preprocessed views
    zx_hits = _detect_with_zxing([enhanced, inverted, pad, inv_pad, clahe, otsu_pad, adaptive])
    if zx_hits:
        return zx_hits

    # Stage 2: OpenCV QRCodeDetector fallback
    detector = cv2.QRCodeDetector()
    results: list[str] = []
    for candidate in (bgr, gray, enhanced, clahe, otsu, pad, otsu_pad, adaptive, inverted, inv_pad):
        for text in _detect_from_bgr(detector, candidate):
            if text not in results:
                results.append(text)
        if results:
            break
    return results

"""Shared media inspection, URL canonicalization, archive pre-flight, and Persian text utilities."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse


@dataclass(frozen=True)
class MediaInfo:
    duration: float = 0.0
    has_video: bool = False
    has_audio: bool = False
    width: int = 0
    height: int = 0
    video_codec: str = ""
    audio_codec: str = ""


def probe_media(path: Path | str) -> MediaInfo | None:
    """Inspect media duration, streams, and dimensions in-process via PyAV (no subprocess)."""
    try:
        import av

        with av.open(str(path)) as container:
            dur = float(container.duration / av.time_base) if container.duration else 0.0
            v_streams = list(container.streams.video)
            a_streams = list(container.streams.audio)
            # Filter out attached-pic album art streams when checking real video streams
            real_v = [s for s in v_streams if not (getattr(s, "disposition", 0) & 0x0400)]
            if not real_v and v_streams:
                # Keep if container is clearly a video format
                ext = Path(path).suffix.lower()
                if ext in (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".3gp", ".gif"):
                    real_v = v_streams
            v0 = real_v[0] if real_v else None
            a0 = a_streams[0] if a_streams else None
            if dur <= 0 and a0 and a0.duration and a0.time_base:
                dur = float(a0.duration * a0.time_base)
            elif dur <= 0 and v0 and v0.duration and v0.time_base:
                dur = float(v0.duration * v0.time_base)
            return MediaInfo(
                duration=max(0.0, dur),
                has_video=bool(v0),
                has_audio=bool(a0),
                width=int(getattr(getattr(v0, "codec_context", None), "width", 0) or 0),
                height=int(getattr(getattr(v0, "codec_context", None), "height", 0) or 0),
                video_codec=(v0.codec_context.name if v0 and getattr(v0, "codec_context", None) else ""),
                audio_codec=(a0.codec_context.name if a0 and getattr(a0, "codec_context", None) else ""),
            )
    except Exception:
        return None


# Query parameters that are strictly tracking/sharing noise and safe to strip for caching
_TRACKING_PARAMS = frozenset({
    "igsh", "igshid", "img_index", "si", "fbclid", "gclid", "mc_cid", "mc_eid",
    "feature", "pp", "s", "t", "ref", "ref_src", "ref_url", "is_from_webapp",
    "sender_device", "sender_web_id", "_r", "share_id", "share_app_id",
})


def canonicalize_url(url: str) -> str:
    """Normalize a URL for cache keys by stripping tracking query parameters & fragments."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        p = urlparse(raw)
        if not p.scheme or not p.netloc:
            return raw
        host = (p.hostname or "").lower()
        netloc = f"{host}:{p.port}" if p.port else host
        kept_q = [
            (k, v) for k, v in parse_qsl(p.query, keep_blank_values=False)
            if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
        ]
        # Keep stable order by sorting only if multiple params exist
        query = urlencode(kept_q, doseq=True)
        path = p.path.rstrip("/") if p.path != "/" else "/"
        return urlunparse((p.scheme.lower(), netloc, path, "", query, ""))
    except Exception:
        return raw


@dataclass(frozen=True)
class ArchiveInspection:
    file_count: int
    total_size: int
    encrypted: bool
    has_unsafe_paths: bool


def parse_7z_slt(output: str) -> ArchiveInspection:
    """Parse `7z l -slt` output to check uncompressed size, count, encryption, and path safety."""
    file_count = 0
    total_size = 0
    encrypted = False
    has_unsafe = False

    block: dict[str, str] = {}
    in_entries = False

    def _flush(b: dict[str, str]) -> None:
        nonlocal file_count, total_size, encrypted, has_unsafe
        if not b or "Path" not in b:
            return
        path_val = b.get("Path", "")
        is_folder = b.get("Folder", "-") == "+"
        if b.get("Encrypted", "-") == "+":
            encrypted = True
        norm = path_val.replace("\\", "/")
        if norm.startswith("/") or ".." in Path(norm).parts or re.match(r"^[A-Za-z]:", norm):
            has_unsafe = True
        if b.get("Symbolic Link") or "l" in (b.get("Attributes", "").lower().split()[0] if b.get("Attributes") else ""):
            # Unix mode 'l' (lrwxrwxrwx) indicates symlink in 7z slt
            mode = b.get("Mode", "")
            if mode.startswith("l") or b.get("Symbolic Link"):
                has_unsafe = True
        if not is_folder:
            file_count += 1
            try:
                total_size += max(0, int(b.get("Size", "0") or 0))
            except ValueError:
                pass

    for line in (output or "").splitlines():
        s = line.strip()
        if s == "----------":
            in_entries = True
            block = {}
            continue
        if not in_entries:
            if s.lower().startswith("encrypted = +"):
                encrypted = True
            continue
        if not s:
            _flush(block)
            block = {}
            continue
        if " = " in s:
            k, v = s.split(" = ", 1)
            block[k.strip()] = v.strip()
    _flush(block)
    return ArchiveInspection(
        file_count=file_count,
        total_size=total_size,
        encrypted=encrypted,
        has_unsafe_paths=has_unsafe,
    )


_ARABIC_TO_PERSIAN = str.maketrans({
    "\u064a": "\u06cc",  # ي -> ی
    "\u0649": "\u06cc",  # ى -> ی
    "\u0643": "\u06a9",  # ك -> ک
    "\u06c0": "\u0647",  # ۀ -> ه
})


def normalize_persian(text: str) -> str:
    """Normalize Arabic Yeh/Kaf to standard Persian forms while preserving newlines & ZWNJ."""
    if not text:
        return ""
    out = text.translate(_ARABIC_TO_PERSIAN)
    # Remove invisible BOM/bidi noise but preserve ZWNJ (\u200c)
    out = re.sub(r"[\ufeff\u200b\u200e\u200f]", "", out)
    # Collapse horizontal spaces per line without destroying paragraph breaks
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in out.splitlines()]
    return "\n".join(lines).strip()

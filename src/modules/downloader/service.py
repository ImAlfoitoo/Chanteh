"""Downloader: 13 platforms via yt-dlp (free). Spotify/Apple Music -> YouTube audio."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from core.config import BASE_DIR, TOOLS, settings
from database import db
from utils.errors import friendly_error as _ui_friendly_error
from utils.http import extract_og_images, fetch_public_url, http_session, is_public_http_url
from utils.media_probe import canonicalize_url
from utils.job_queue import in_job, run_blocking, run_cmd
from utils.file_utils import UPLOAD_LIMIT, FileTooBig

NAME = "downloader"

# key -> (clean display label, domains)
PLATFORMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "instagram": ("Instagram", ("instagram.com", "instagr.am", "ddinstagram.com", "kkinstagram.com", "vxinstagram.com", "uuinstagram.com")),
    "tiktok": ("TikTok", ("tiktok.com",)),
    "twitter": ("X / Twitter", ("twitter.com", "x.com", "t.co", "vxtwitter.com", "fxtwitter.com", "fixupx.com")),
    "facebook": ("Facebook", ("facebook.com", "fb.watch", "fb.com", "fb.me")),
    "threads": ("Threads", ("threads.net", "threads.com")),
    "reddit": ("Reddit", ("reddit.com", "redd.it")),
    "pinterest": ("Pinterest", ("pinterest.com", "pin.it")),
    "linkedin": ("LinkedIn", ("linkedin.com", "lnkd.in")),
    "snapchat": ("Snapchat", ("snapchat.com", "t.snapchat.com")),
    "youtube": ("YouTube", ("youtube.com", "youtu.be", "music.youtube.com")),
    "soundcloud": ("SoundCloud", ("soundcloud.com", "snd.sc")),
    "spotify": ("Spotify", ("open.spotify.com", "spotify.com", "spoti.fi", "spotify.link")),
    "applemusic": ("Apple Music", ("music.apple.com", "itunes.apple.com")),
}
LABEL_TO_KEY = {v[0]: k for k, v in PLATFORMS.items()}
AUDIO_ONLY = {"soundcloud", "spotify", "applemusic"}
MUSIC_BRIDGE_PLATFORMS = {"instagram", "tiktok", "twitter", "threads", "facebook", "reddit", "snapchat", "youtube"}
GALLERY_FALLBACK_PLATFORMS = {"instagram", "pinterest", "threads", "twitter", "reddit", "facebook"}

# quality label -> code
Q_BEST = "🎬 بهترین کیفیت / Best MP4"
Q_720 = "📺 720p / HD"
Q_480 = "📱 480p / متوسط"
Q_360 = "⚡ 360p / کم‌حجم"
Q_MP3 = "🎵 MP3 / فقط صوت"
Q_FIND_MUSIC = "🎧 پیدا کردن آهنگ ویدیو / Find Music"
QUALITY_CODES = {
    Q_BEST: "1080",
    Q_720: "720",
    Q_480: "480",
    Q_360: "360",
    Q_MP3: "mp3",
    Q_FIND_MUSIC: "find_music",
}
CODE_LABELS = {v: k for k, v in QUALITY_CODES.items()}

AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov"}
TEMP_EXTS = {".part", ".ytdl", ".temp", ".tmp", ".json", ".description", ".vtt", ".srt"}

# Abort early before wasting minutes downloading files Telegram cannot accept (>50MB)
MAX_VIDEO_BYTES = UPLOAD_LIMIT + 2 * 1024 * 1024  # ~51MB grace for container overhead
MAX_AUDIO_SRC_BYTES = 85 * 1024 * 1024  # source stream before MP3 transcode
DOWNLOAD_TIMEOUT = 180  # seconds hard ceiling per download job

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def qualities_for(platform: str) -> list[str]:
    if platform in AUDIO_ONLY:
        return [Q_MP3]
    if platform in MUSIC_BRIDGE_PLATFORMS:
        return [Q_BEST, Q_720, Q_480, Q_360, Q_MP3, Q_FIND_MUSIC]
    return [Q_BEST, Q_720, Q_480, Q_360, Q_MP3]


URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


def extract_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(").,;،") if m else None


_PINTEREST_RE = re.compile(r"^(?:[\w-]+\.)?pinterest\.[a-z]{2,3}(?:\.[a-z]{2})?$")


_MIRROR_HOSTS: dict[str, str] = {
    "vxtwitter.com": "x.com",
    "fxtwitter.com": "x.com",
    "fixupx.com": "x.com",
    "mobile.twitter.com": "x.com",
    "mobile.x.com": "x.com",
    "ddinstagram.com": "instagram.com",
    "kkinstagram.com": "instagram.com",
    "vxinstagram.com": "instagram.com",
    "uuinstagram.com": "instagram.com",
    "m.youtube.com": "youtube.com",
    "old.reddit.com": "www.reddit.com",
}


def normalize_download_url(url: str) -> str:
    """Normalize social mirror domains (vxtwitter/fxtwitter/ddinstagram/m.youtube) to canonical hosts for yt-dlp."""
    try:
        p = urlparse(url)
    except Exception:
        return url
    host = (p.hostname or "").lower()
    bare = host.removeprefix("www.")
    target_host = _MIRROR_HOSTS.get(host) or _MIRROR_HOSTS.get(bare)
    if not target_host:
        return url
    netloc = f"{target_host}:{p.port}" if p.port else target_host
    return p._replace(netloc=netloc).geturl()


def detect_platform(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    if _PINTEREST_RE.match(host):
        return "pinterest"
    for key, (_, domains) in PLATFORMS.items():
        for d in domains:
            if host == d or host.endswith("." + d):
                return key
    return None


AUDIO_CODES = ("mp3", "mp3_mid")


def format_selector(code: str, big: bool = False) -> str:
    """yt-dlp format selector. `big=True` drops the 45 MB caps because Limit Bypass chunks large outputs."""
    if code in AUDIO_CODES:
        if big:
            return "bestaudio[ext=m4a]/bestaudio/best"
        return "bestaudio[filesize<=50M]/bestaudio[ext=m4a]/bestaudio/best"
    h = int(code)
    if big:
        return f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/bv*[height<={h}]+ba/b[height<={h}]"
    return (
        f"bv*[height<={h}][filesize<=45M]+ba[filesize<=8M]/"
        f"b[height<={h}][filesize<=49M]/"
        f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={h}]+ba/b[height<={h}]"
    )


def cache_key(platform: str, code: str, url: str) -> str:
    source = canonicalize_url(normalize_download_url(url)) if platform in PLATFORMS else url
    return db.file_cache_key(f"dl:{platform}:{source}", code)


def legacy_cache_key(platform: str, code: str, url: str) -> str:
    return f"dl:{platform}:{code}:{canonicalize_url(url)}"


def parse_music_meta(platform: str, title: str, desc: str = "") -> str:
    """Turn Spotify/Apple page metadata into a YouTube search query."""
    title = (title or "").replace("\u200e", "").replace("\u200f", "").strip()
    desc = (desc or "").replace("\u200e", "").replace("\u200f", "").strip()
    if platform == "applemusic":
        title = re.sub(r"\s+on Apple Music$", "", title, flags=re.I)
        title = re.sub(r"^Listen to\s+", "", title, flags=re.I)
        title = re.sub(r"\s+by\s+", " ", title, flags=re.I)
        return title.strip()
    # spotify: og:description looks like "Artist · Song · 2020"
    artist = ""
    if "·" in desc:
        parts = [p.strip() for p in desc.split("·") if p.strip()]
        if parts:
            artist = parts[0]
    if not artist:
        m_by = re.search(r"song(?:\s+and\s+lyrics)?\s+by\s+([^|\-]+)", title, flags=re.I)
        if m_by:
            artist = m_by.group(1).strip()
    title = re.sub(r"\s*-\s*song and lyrics by.*$", "", title, flags=re.I)
    title = re.sub(r"\s*-\s*song by.*$", "", title, flags=re.I)
    title = re.sub(r"\s*\|\s*Spotify$", "", title, flags=re.I)
    if artist and artist.lower() not in title.lower():
        return f"{title} {artist}".strip()
    return title.strip()


def _extract_apple_track_id(url: str) -> str | None:
    p = urlparse(url)
    m = re.search(r"(?:^|&)i=(\d+)", p.query)
    if m:
        return m.group(1)
    if "/song/" in p.path:
        m2 = re.search(r"/(\d+)(?:/)?$", p.path)
        if m2:
            return m2.group(1)
    return None


def _parse_music_og_blocking(page_html: str, platform: str) -> str:
    soup = BeautifulSoup(page_html, "html.parser")

    def og(prop: str) -> str:
        tag = soup.find("meta", attrs={"property": prop})
        return tag.get("content", "") if tag else ""

    page_title = soup.title.get_text(strip=True) if soup.title else ""
    return parse_music_meta(platform, og("og:title") or page_title, og("og:description"))


async def resolve_music_query(url: str, platform: str) -> str:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=18, connect=8)
    # 1. Fast keyless official APIs before HTML scraping
    if platform == "applemusic":
        track_id = _extract_apple_track_id(url)
        if track_id:
            api = "https://itunes.apple.com/lookup"
            try:
                async with http_session(api, settings.proxy_url, headers={"User-Agent": BROWSER_UA}, timeout=timeout) as (s, req_proxy):
                    async with s.get(api, params={"id": track_id}, proxy=req_proxy) as r:
                        if r.status == 200:
                            data = await r.json(content_type=None)
                            items = data.get("results") or []
                            if items:
                                tname = (items[0].get("trackName") or items[0].get("collectionName") or "").strip()
                                artist = (items[0].get("artistName") or "").strip()
                                if tname:
                                    return f"{tname} {artist}".strip()
            except Exception:
                pass
    oembed_title = ""
    if platform == "spotify":
        oembed = "https://open.spotify.com/oembed"
        try:
            async with http_session(oembed, settings.proxy_url, headers={"User-Agent": BROWSER_UA}, timeout=timeout) as (s, req_proxy):
                async with s.get(oembed, params={"url": url}, proxy=req_proxy) as r:
                    if r.status == 200:
                        data = await r.json(content_type=None)
                        title = (data.get("title") or "").strip()
                        author = (data.get("author_name") or "").strip()
                        if title and author:
                            return f"{title} {author}".strip() if author.lower() not in title.lower() else title
                        oembed_title = title
        except Exception:
            pass

    # 2. Fallback: scrape OpenGraph tags from the public page (validates every redirect hop)
    try:
        async with fetch_public_url(url, proxy_url=settings.proxy_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout) as r:
            r.raise_for_status()
            raw = await r.content.read(600_000)
            page_html = raw.decode("utf-8", errors="replace")
        query = await asyncio.to_thread(_parse_music_og_blocking, page_html, platform)
        if query:
            return query
    except Exception:
        if oembed_title:
            return oembed_title
        raise
    if oembed_title:
        return oembed_title
    raise ValueError("track name not found")


def friendly_error(exc: Exception) -> str:
    """Map noisy yt-dlp / network exceptions into a clear Persian message."""
    low = str(exc).lower()
    if "track name not found" in low:
        return "اطلاعات آهنگ از لینک استخراج نشد. مطمئن شوید لینک عمومی و معتبر است."
    if "confirm your age" in low or "age-restricted" in low or "age restricted" in low:
        return "این ویدیو دارای محدودیت سنی (Age-Restricted) است و بدون ورود به حساب قابل دانلود نیست."
    if "not available in your country" in low or "geo-restricted" in low or "country" in low and "blocked" in low:
        return "این محتوا در منطقه جغرافیایی سرور مسدود شده است (Geo-Blocked)."
    if "live event will begin" in low or "is live" in low or "live stream" in low:
        return "پخش زنده (Live) قابل دانلود نیست؛ پس از پایان لایو دوباره امتحان کنید."
    if "drm" in low or "widevine" in low:
        return "این ویدیو دارای قفل حفاظتی (DRM) است و قابل دانلود نیست."
    return _ui_friendly_error(exc, context="download")


def _size_limit(code: str, big: bool = False) -> int:
    """Hard byte ceiling for one download: Limit Bypass ceiling when `big`, Telegram upload cap otherwise."""
    if big:
        from utils.file_utils import get_max_bypass_bytes

        return get_max_bypass_bytes()
    return MAX_AUDIO_SRC_BYTES if code in AUDIO_CODES else MAX_VIDEO_BYTES


def _make_progress_hook(code: str, on_progress: Callable[[int, int], None] | None = None, big: bool = False):
    """Abort immediately if estimated/downloaded size exceeds the allowed ceiling."""
    limit = _size_limit(code, big)

    def hook(d: dict) -> None:
        if d.get("status") != "downloading":
            return
        downloaded = int(d.get("downloaded_bytes") or 0)
        total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
        if downloaded > limit:
            raise FileTooBig(downloaded)
        # Only abort on estimate once we have >1MB downloaded (initial HLS estimates can fluctuate wildly)
        if total > limit and (d.get("total_bytes") or downloaded >= 1024 * 1024):
            raise FileTooBig(total)
        if on_progress is not None:
            try:
                on_progress(downloaded, total)
            except Exception:
                pass

    return hook


def _ydl_options(
    workdir: Path,
    code: str,
    on_progress: Callable[[int, int], None] | None = None,
    *,
    is_search: bool = False,
    extra_opts: dict | None = None,
    big: bool = False,
) -> dict:
    limit = _size_limit(code, big)
    opts: dict = {
        "outtmpl": str(workdir / "%(title).80s.%(ext)s"),
        "format": format_selector(code, big),
        "format_sort": ["res", "ext:mp4:m4a", "proto:https"],
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "windowsfilenames": True,
        "writethumbnail": False,
        "writeinfojson": False,
        "writesubtitles": False,
        "keepvideo": False,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 15,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 2,
        "max_filesize": limit,
        "http_headers": {"User-Agent": BROWSER_UA},
        "progress_hooks": [_make_progress_hook(code, on_progress, big)],
        "postprocessor_args": {"ffmpeg": ["-threads", str(getattr(settings, "ffmpeg_threads", 2))]},
    }
    if is_search:
        import yt_dlp

        # Skip live streams and multi-hour mixes when resolving music search queries
        opts["match_filter"] = yt_dlp.utils.match_filter_func("!is_live & duration <= 900")
        opts["max_downloads"] = 1
    if TOOLS.get("ffmpeg"):
        opts["ffmpeg_location"] = str(Path(TOOLS["ffmpeg"]).parent)
    if settings.proxy_url:
        opts["proxy"] = settings.proxy_url
    if getattr(settings, "cookies_file", ""):
        opts["cookiefile"] = settings.cookies_file
    if code in AUDIO_CODES:
        abr = "128" if code == "mp3_mid" else "192"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": abr},
            {"key": "FFmpegMetadata"},
        ]
    else:
        opts["merge_output_format"] = "mp4"
    if extra_opts:
        opts.update(extra_opts)
    return opts


def _filter_requested_outputs(files: list[Path], code: str) -> list[Path]:
    """Return ONLY files matching the user's explicit request — never unsolicited sidecars."""
    clean = [p for p in files if p.is_file() and p.suffix.lower() not in TEMP_EXTS and not p.name.endswith(".part")]
    if code in AUDIO_CODES:
        mp3s = [p for p in clean if p.suffix.lower() == ".mp3"]
        if mp3s:
            return sorted(mp3s)
        audios = [p for p in clean if p.suffix.lower() in AUDIO_EXTS]
        return sorted(audios)
    # Video/post mode: drop any stray thumbnail image if a video with the same stem exists
    video_stems = {p.stem for p in clean if p.suffix.lower() in VIDEO_EXTS}
    result = [
        p for p in clean
        if not (p.stem in video_stems and p.suffix.lower() not in VIDEO_EXTS)
    ]
    return sorted(result)


def _download_blocking(
    target: str,
    workdir: Path,
    code: str,
    on_progress: Callable[[int, int], None] | None = None,
    extra_opts: dict | None = None,
    big: bool = False,
) -> list[Path]:
    import yt_dlp

    workdir.mkdir(parents=True, exist_ok=True)
    is_search = target.startswith(("ytsearch", "scsearch"))
    opts = _ydl_options(workdir, code, on_progress, is_search=is_search, extra_opts=extra_opts, big=big)
    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            ydl.download([target])
        except yt_dlp.utils.MaxDownloadsReached:
            pass
    return _filter_requested_outputs(list(workdir.iterdir()), code)


async def _download_worker(engine: str, target: str, workdir: Path, code: str, *, timeout: float,
                           on_progress=None, extra_opts=None, big: bool = False) -> list[Path]:
    """Isolate synchronous downloaders and their FFmpeg children in a killable process."""
    root = workdir.resolve()
    request = json.dumps([engine, target, str(root), code, extra_opts, big])
    files = []
    oversized = 0

    def receive(line: str) -> None:
        nonlocal oversized
        if not line.startswith("chanteh:"):
            return
        data = json.loads(line.removeprefix("chanteh:"))
        if "progress" in data and on_progress:
            on_progress(*data["progress"])
        elif "oversized" in data:
            oversized = int(data["oversized"])
        elif "files" in data:
            for name in data["files"]:
                path = (root / name).resolve()
                if path.is_relative_to(root) and path.is_file():
                    files.append(path)

    await run_cmd([sys.executable, "-m", "modules.downloader.service", request], timeout=timeout,
                  cwd=BASE_DIR, on_line=receive)
    if oversized:
        raise FileTooBig(oversized)
    return files


async def download_with_ytdlp(target: str, workdir: Path, code: str, on_progress=None,
                              extra_opts=None, big: bool = False, *, timeout: float = DOWNLOAD_TIMEOUT) -> list[Path]:
    if in_job():
        return await _download_worker("yt", target, workdir, code, timeout=timeout, on_progress=on_progress,
                                      extra_opts=extra_opts, big=big)
    args = (target, workdir, code)
    if on_progress or extra_opts or big:
        args += (on_progress, extra_opts, big)
    return await asyncio.wait_for(asyncio.to_thread(_download_blocking, *args), timeout=timeout)


async def _extract_mp3_local(src: Path, outdir: Path, bitrate: str = "192k") -> Path:
    from core.config import tool

    out = outdir / f"{src.stem}.mp3"
    await run_cmd(
        [
            tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
            "-threads", str(getattr(settings, "ffmpeg_threads", 2)),
            "-i", str(src), "-vn", "-codec:a", "libmp3lame", "-b:a", bitrate, str(out),
        ],
        timeout=120,
    )
    return out


async def _download_pytubefix_fallback(url: str, code: str, workdir: Path) -> list[Path]:
    """Independent open-source YouTube fallback via `pytubefix` when yt-dlp hits 403/n-sig/bot checks."""
    def _run() -> Path | None:
        try:
            from pytubefix import YouTube
        except ImportError:
            return None
        proxies = {"http": settings.proxy_url, "https": settings.proxy_url} if settings.proxy_url else None
        yt = YouTube(url, proxies=proxies) if proxies else YouTube(url)
        fb_dir = workdir / "pytubefix"
        fb_dir.mkdir(parents=True, exist_ok=True)
        if code in AUDIO_CODES:
            stream = yt.streams.filter(only_audio=True).order_by("abr").desc().first()
        else:
            max_h = int(code) if code.isdigit() else 720
            prog = [
                s for s in yt.streams.filter(progressive=True, file_extension="mp4")
                if int((s.resolution or "0p").rstrip("p") or 0) <= max_h
            ]
            prog.sort(key=lambda s: int((s.resolution or "0p").rstrip("p") or 0), reverse=True)
            stream = prog[0] if prog else None
        if not stream:
            return None
        from utils.file_utils import get_max_bypass_bytes

        cap_bytes = max(MAX_AUDIO_SRC_BYTES if code in AUDIO_CODES else MAX_VIDEO_BYTES, get_max_bypass_bytes())
        if getattr(stream, "filesize", 0) and stream.filesize > cap_bytes:
            raise FileTooBig(stream.filesize)
        out_str = stream.download(output_path=str(fb_dir))
        return Path(out_str) if out_str else None

    try:
        if in_job():
            return await _download_worker("pytube", url, workdir, code, timeout=90)
        dl_path = await asyncio.wait_for(asyncio.to_thread(_run), timeout=90)
    except FileTooBig:
        raise
    except Exception:
        return []
    if not dl_path or not dl_path.exists():
        return []
    if code in AUDIO_CODES and dl_path.suffix.lower() != ".mp3":
        try:
            abr = "128k" if code == "mp3_mid" else "192k"
            mp3 = await _extract_mp3_local(dl_path, dl_path.parent, bitrate=abr)
            dl_path.unlink(missing_ok=True)
            return [mp3]
        except Exception:
            return [dl_path]
    return [dl_path]


_TWEET_ID_RE = re.compile(r"/([^/]+)/status/(\d+)")


async def _download_fxtwitter_fallback(url: str, code: str, workdir: Path) -> list[Path]:
    """Keyless open-source X/Twitter JSON fallback (api.fxtwitter.com / api.vxtwitter.com)."""
    import aiohttp

    m = _TWEET_ID_RE.search(urlparse(url).path or "")
    if not m:
        return []
    user, tid = m.group(1), m.group(2)
    fx_dir = workdir / "fxtwitter"
    fx_dir.mkdir(parents=True, exist_ok=True)
    timeout = aiohttp.ClientTimeout(total=20, connect=8)
    media_urls: list[tuple[str, str]] = []  # (kind, url)

    for api in (f"https://api.fxtwitter.com/{user}/status/{tid}", f"https://api.vxtwitter.com/{user}/status/{tid}"):
        try:
            async with http_session(api, settings.proxy_url, headers={"User-Agent": BROWSER_UA}, timeout=timeout) as (s, req_proxy):
                async with s.get(api, proxy=req_proxy) as r:
                    if r.status != 200:
                        continue
                    data = await r.json(content_type=None)
            tweet = data.get("tweet") or data
            media = tweet.get("media") or {}
            for v in media.get("videos") or []:
                if v.get("url"):
                    media_urls.append(("video", v["url"]))
            for p in media.get("photos") or []:
                if p.get("url"):
                    media_urls.append(("photo", p["url"]))
            for ext_m in tweet.get("media_extended") or []:
                if ext_m.get("url"):
                    k = "video" if ext_m.get("type") in ("video", "gif") else "photo"
                    media_urls.append((k, ext_m["url"]))
            if media_urls:
                break
        except Exception:
            continue

    if not media_urls:
        return []
    if code in AUDIO_CODES:
        media_urls = [item for item in media_urls if item[0] == "video"][:1]
    from utils.file_utils import get_max_bypass_bytes

    max_bytes = max(UPLOAD_LIMIT, get_max_bypass_bytes())
    outs: list[Path] = []
    try:
        for idx, (kind, murl) in enumerate(media_urls[:8], 1):
            async with fetch_public_url(murl, proxy_url=settings.proxy_url, headers={"User-Agent": BROWSER_UA}, timeout=aiohttp.ClientTimeout(total=180, connect=10)) as mr:
                if mr.status != 200:
                    continue
                clen = int(mr.headers.get("Content-Length") or 0)
                if clen > max_bytes:
                    raise FileTooBig(clen)
                ext = ".mp4" if kind == "video" else ".jpg"
                dest = fx_dir / f"tweet_{tid}_{idx}{ext}"
                written = 0
                with open(dest, "wb") as fh:
                    async for chunk in mr.content.iter_chunked(262144):
                        written += len(chunk)
                        if written > max_bytes:
                            fh.close()
                            dest.unlink(missing_ok=True)
                            raise FileTooBig(written)
                        fh.write(chunk)
                if code in AUDIO_CODES and kind == "video":
                    abr = "128k" if code == "mp3_mid" else "192k"
                    mp3 = await _extract_mp3_local(dest, fx_dir, bitrate=abr)
                    dest.unlink(missing_ok=True)
                    outs.append(mp3)
                else:
                    outs.append(dest)
    except FileTooBig:
        raise
    except Exception:
        return outs
    return outs


_IG_SHORTCODE_RE = re.compile(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")
_IG_VIDEO_URL_RE = re.compile(r'"video_url"\s*:\s*"(https?:[^"]+)"')
_IG_DISPLAY_URL_RE = re.compile(r'"display_url"\s*:\s*"(https?:[^"]+)"')


def _extract_ig_embed_candidates_blocking(page_html: str, purl: str, code: str) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    for vm in _IG_VIDEO_URL_RE.findall(page_html):
        clean = vm.replace("\\u0026", "&").replace("\\/", "/")
        if clean not in [u for _, u in candidates]:
            candidates.append(("video", clean))
    soup = BeautifulSoup(page_html, "html.parser")
    for tag in soup.find_all("meta", attrs={"property": ("og:video", "og:video:secure_url")}):
        v = (tag.get("content") or "").strip()
        if v.startswith("http") and v not in [u for _, u in candidates]:
            candidates.append(("video", v))
    for vtag in soup.find_all("video"):
        src_v = (vtag.get("src") or "").strip()
        if src_v.startswith("http") and src_v not in [u for _, u in candidates]:
            candidates.append(("video", src_v))
    if not candidates and code not in AUDIO_CODES:
        for dm in _IG_DISPLAY_URL_RE.findall(page_html):
            clean = dm.replace("\\u0026", "&").replace("\\/", "/")
            if clean not in [u for _, u in candidates]:
                candidates.append(("photo", clean))
        for og_img in extract_og_images(page_html, purl):
            if "static.cdninstagram.com" not in og_img and og_img not in [u for _, u in candidates]:
                candidates.append(("photo", og_img))
    return candidates


async def _download_instagram_embed_fallback(url: str, code: str, workdir: Path) -> list[Path]:
    """Keyless public Instagram post/reel extractor via official embed page & public mirrors."""
    import aiohttp

    m = _IG_SHORTCODE_RE.search(urlparse(url).path or "")
    if not m:
        return []
    shortcode = m.group(1)
    emb_dir = workdir / "ig_embed"
    emb_dir.mkdir(parents=True, exist_ok=True)

    is_reel = any(seg in (urlparse(url).path or "").lower() for seg in ("/reel/", "/reels/", "/tv/"))
    if is_reel:
        probe_urls = (
            f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
            f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
            f"https://d.kkinstagram.com/p/{shortcode}/",
            f"https://d.ddinstagram.com/p/{shortcode}/",
        )
    else:
        probe_urls = (
            f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
            f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
            f"https://d.kkinstagram.com/p/{shortcode}/",
            f"https://d.ddinstagram.com/p/{shortcode}/",
        )
    media_candidates: list[tuple[str, str]] = []  # (kind, direct_url)
    timeout = aiohttp.ClientTimeout(total=18, connect=8)
    headers = {"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}

    for purl in probe_urls:
        try:
            async with fetch_public_url(purl, proxy_url=settings.proxy_url, headers=headers, timeout=timeout) as r:
                if r.status != 200:
                    continue
                ctype = (r.headers.get("Content-Type") or "").lower()
                if "video/" in ctype:
                    media_candidates.append(("video", str(r.url)))
                    break
                if "image/" in ctype and code not in AUDIO_CODES:
                    media_candidates.append(("photo", str(r.url)))
                    break
                raw = await r.content.read(600_000)
                page_html = raw.decode("utf-8", errors="replace")
            found = await asyncio.to_thread(_extract_ig_embed_candidates_blocking, page_html, purl, code)
            for item in found:
                if item[1] not in [u for _, u in media_candidates]:
                    media_candidates.append(item)
            if media_candidates:
                break
        except Exception:
            continue

    if not media_candidates:
        return []
    if code in AUDIO_CODES:
        media_candidates = [it for it in media_candidates if it[0] == "video"][:1]
        if not media_candidates:
            return []

    from utils.file_utils import get_max_bypass_bytes

    max_bytes = max(UPLOAD_LIMIT, get_max_bypass_bytes())
    outs: list[Path] = []
    try:
        for idx, (kind, murl) in enumerate(media_candidates[:5], 1):
            async with fetch_public_url(murl, proxy_url=settings.proxy_url, headers=headers, timeout=aiohttp.ClientTimeout(total=180, connect=10)) as mr:
                if mr.status != 200:
                    continue
                clen = int(mr.headers.get("Content-Length") or 0)
                if clen > max_bytes:
                    raise FileTooBig(clen)
                ext = ".mp4" if kind == "video" else ".jpg"
                dest = emb_dir / f"ig_{shortcode}_{idx}{ext}"
                written = 0
                with open(dest, "wb") as fh:
                    async for chunk in mr.content.iter_chunked(262144):
                        written += len(chunk)
                        if written > max_bytes:
                            fh.close()
                            dest.unlink(missing_ok=True)
                            raise FileTooBig(written)
                        fh.write(chunk)
                if dest.stat().st_size == 0:
                    dest.unlink(missing_ok=True)
                    continue
                if code in AUDIO_CODES and kind == "video":
                    abr = "128k" if code == "mp3_mid" else "192k"
                    mp3 = await _extract_mp3_local(dest, emb_dir, bitrate=abr)
                    dest.unlink(missing_ok=True)
                    outs.append(mp3)
                else:
                    outs.append(dest)
    except FileTooBig:
        raise
    except Exception:
        return outs
    return await run_blocking(_dedupe_files, outs)


async def _download_instaloader_fallback(url: str, code: str, workdir: Path) -> list[Path]:
    """Open-source Instagram public post/reel/carousel fallback via `instaloader`."""
    m = _IG_SHORTCODE_RE.search(urlparse(url).path or "")
    if not m:
        return []
    shortcode = m.group(1)

    def _run() -> list[Path]:
        try:
            import instaloader
        except ImportError:
            return []
        ig_dir = workdir / "instaloader"
        ig_dir.mkdir(parents=True, exist_ok=True)
        loader = instaloader.Instaloader(
            dirname_pattern=str(ig_dir),
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            post_metadata_txt_pattern="",
            quiet=True,
        )
        if settings.proxy_url:
            loader.context._session.proxies = {"http": settings.proxy_url, "https": settings.proxy_url}
        post = instaloader.Post.from_shortcode(loader.context, shortcode)
        loader.download_post(post, target=shortcode)
        found = sorted(
            p for p in ig_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in (VIDEO_EXTS | {".jpg", ".jpeg", ".png", ".webp"}) and p.stat().st_size > 0
        )
        return _dedupe_files(found)[:10]

    try:
        if in_job():
            return await _download_worker("instaloader", url, workdir, code, timeout=45)
        files = await asyncio.wait_for(asyncio.to_thread(_run), timeout=45)
    except Exception:
        return []
    if code in AUDIO_CODES:
        vids = [p for p in files if p.suffix.lower() in VIDEO_EXTS]
        if not vids:
            return []
        try:
            abr = "128k" if code == "mp3_mid" else "192k"
            return [await _extract_mp3_local(vids[0], vids[0].parent, bitrate=abr)]
        except Exception:
            return []
    return files


def _dedupe_files(paths: list[Path]) -> list[Path]:
    """Drop byte-identical duplicate images/files using streaming 256 KB hashes (zero RAM spikes)."""
    seen: set[str] = set()
    unique: list[Path] = []
    for p in paths:
        try:
            h = hashlib.sha256()
            with p.open("rb") as fh:
                while chunk := fh.read(262144):
                    h.update(chunk)
            digest = h.hexdigest()
        except OSError:
            continue
        if digest not in seen:
            seen.add(digest)
            unique.append(p)
    return unique


async def _download_gallery_fallback(url: str, workdir: Path) -> list[Path]:
    """Fallback for photo posts & image carousels (Instagram/Pinterest/Threads/X) via gallery-dl + OG image."""
    gal_dir = workdir / "gallery"
    gal_dir.mkdir(parents=True, exist_ok=True)
    # 1. Try gallery-dl (proven OSS extractor for image posts & multi-photo carousels)
    args = [sys.executable, "-m", "gallery_dl", "--quiet", "--range", "1-10", "-D", str(gal_dir)]
    if settings.proxy_url:
        args += ["--proxy", settings.proxy_url]
    if getattr(settings, "cookies_file", ""):
        args += ["--cookies", settings.cookies_file]
    args.append(url)
    try:
        await run_cmd(args, timeout=45)
        found = sorted(p for p in gal_dir.rglob("*") if p.is_file() and p.suffix.lower() not in TEMP_EXTS and p.stat().st_size > 0)
        if found:
            return (await run_blocking(_dedupe_files, found))[:10]
    except Exception:
        pass

    # 2. Fallback to OpenGraph / Twitter card image for public photo pages
    import aiohttp

    try:
        timeout = aiohttp.ClientTimeout(total=15, connect=8)
        async with fetch_public_url(url, proxy_url=settings.proxy_url, headers={"User-Agent": BROWSER_UA}, timeout=timeout) as r:
            if r.status != 200:
                return []
            raw_html = await r.content.read(600_000)
            page_html = raw_html.decode("utf-8", errors="replace")
            img_urls = await asyncio.to_thread(extract_og_images, page_html, str(r.url))
        outs: list[Path] = []
        for idx, img_url in enumerate(img_urls[:5], 1):
            async with fetch_public_url(img_url, proxy_url=settings.proxy_url, headers={"User-Agent": BROWSER_UA}, timeout=timeout) as ir:
                if ir.status != 200:
                    continue
                ctype = ir.headers.get("Content-Type", "").lower()
                if "image/" not in ctype:
                    continue
                clen = int(ir.headers.get("Content-Length") or 0)
                if clen > UPLOAD_LIMIT:
                    continue
                ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
                dest = gal_dir / f"photo_{idx}{ext}"
                written = 0
                too_large = False
                with open(dest, "wb") as fh:
                    async for chunk in ir.content.iter_chunked(131072):
                        written += len(chunk)
                        if written > UPLOAD_LIMIT:
                            too_large = True
                            break
                        fh.write(chunk)
                if too_large or written == 0:
                    dest.unlink(missing_ok=True)
                    continue
                outs.append(dest)
        return outs
    except Exception:
        return []


async def download(
    url: str,
    platform: str,
    code: str,
    workdir: Path,
    on_progress: Callable[[int, int], None] | None = None,
    big: bool = False,
) -> list[Path]:
    """Multi-engine free OSS downloader: yt-dlp -> alt clients / pytubefix / fxtwitter / instaloader / gallery-dl / OG.

    `big=True` lets yt-dlp fetch outputs above Telegram's 50 MB cap (up to the Limit Bypass ceiling);
    delivery then goes through `send_path` -> Limit Bypass chunking.
    """
    norm_url = normalize_download_url(url)
    target = norm_url
    if platform in ("spotify", "applemusic"):
        target = f"ytsearch1:{await resolve_music_query(norm_url, platform)} audio"
    job_timeout = DOWNLOAD_TIMEOUT * 3 if big else DOWNLOAD_TIMEOUT
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            files = await download_with_ytdlp(target, workdir, code, on_progress, big=big, timeout=job_timeout)
            if files:
                return files
            break
        except FileTooBig:
            raise
        except Exception as exc:
            last_exc = exc
            low = str(exc).lower()
            is_transient = any(t in low for t in ("connection reset", "timed out", "502", "503", "temporarily unavailable"))
            if attempt == 0 and is_transient:
                await asyncio.sleep(1.0)
                continue
            break

    # Multi-engine free OSS fallbacks when primary yt-dlp fails or returns empty
    if platform == "youtube":
        # 1. Alternate YouTube player clients via yt-dlp
        try:
            alt_opts = {"extractor_args": {"youtube": {"player_client": ["android", "ios", "tv_embedded"]}}}
            alt_files = await download_with_ytdlp(target, workdir / "yt_alt", code, on_progress, alt_opts, big,
                                                  timeout=job_timeout)
            if alt_files:
                return alt_files
        except FileTooBig:
            raise
        except Exception:
            pass
        # 2. Independent open-source pytubefix engine
        pt_files = await _download_pytubefix_fallback(norm_url, code, workdir)
        if pt_files:
            return pt_files

    elif platform == "twitter":
        fx_files = await _download_fxtwitter_fallback(norm_url, code, workdir)
        if fx_files:
            return fx_files

    elif platform == "instagram":
        emb_files = await _download_instagram_embed_fallback(norm_url, code, workdir)
        if emb_files:
            return emb_files
        if code not in AUDIO_CODES:
            gal_files = await _download_gallery_fallback(norm_url, workdir)
            if gal_files:
                return gal_files
        ig_files = await _download_instaloader_fallback(norm_url, code, workdir)
        if ig_files:
            return ig_files

    elif code not in AUDIO_CODES and platform in GALLERY_FALLBACK_PLATFORMS:
        gal_files = await _download_gallery_fallback(norm_url, workdir)
        if gal_files:
            return gal_files

    if last_exc is not None:
        raise last_exc
    return []


def _is_direct_track_url(url: str | None) -> bool:
    if not url or not is_public_http_url(url, require_tld=True):
        return False
    p = urlparse(url)
    host = (p.hostname or "").lower().removeprefix("www.")
    path = (p.path or "").lower()
    if host in ("youtu.be",):
        return bool(path.strip("/"))
    if host in ("youtube.com", "music.youtube.com"):
        return path.startswith("/watch") or path.startswith("/shorts/")
    if host in ("soundcloud.com", "snd.sc"):
        segs = [s for s in path.split("/") if s]
        return len(segs) >= 2 and segs[0] not in ("search", "discover", "sets")
    return False


async def download_query(
    query: str,
    workdir: Path,
    code: str = "mp3",
    on_progress: Callable[[int, int], None] | None = None,
    preferred_url: str | None = None,
) -> list[Path]:
    """Search YouTube (with SoundCloud fallback for MP3) and download the best matching track/video."""
    suffix = "audio" if code in AUDIO_CODES else "official music video"
    candidates: list[str] = []
    direct_first = _is_direct_track_url(preferred_url)
    if direct_first and preferred_url:
        candidates.append(preferred_url)
    candidates.append(f"ytsearch3:{query} {suffix}")
    if code in AUDIO_CODES:
        if preferred_url and not direct_first:
            candidates.append(preferred_url)
        candidates.append(f"scsearch2:{query}")
    last_exc: Exception | None = None
    for idx, target in enumerate(candidates):
        sub_dir = workdir if idx == 0 else (workdir / f"fb_{idx}")
        try:
            files = await download_with_ytdlp(target, sub_dir, code, on_progress)
            if files:
                return files
        except FileTooBig:
            raise
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    return []


def file_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav"):
        return "audio"
    if ext in (".mp4", ".mkv", ".webm", ".mov"):
        return "video"
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        return "photo"
    return "document"


def _worker_main(request: str) -> None:
    engine, target, folder, code, extra_opts, big = json.loads(request)
    root = Path(folder)

    def emit(**data) -> None:
        print("chanteh:" + json.dumps(data), flush=True)

    try:
        if engine == "yt":
            files = _download_blocking(target, root, code, lambda n, total: emit(progress=[n, total]), extra_opts, big)
        else:
            fallback = {"pytube": _download_pytubefix_fallback, "instaloader": _download_instaloader_fallback}[engine]
            files = asyncio.run(fallback(target, code, root))
    except FileTooBig as exc:
        emit(oversized=exc.args[0])
        return
    emit(files=[str(p.resolve().relative_to(root)) for p in files])


if __name__ == "__main__":
    _worker_main(sys.argv[1])

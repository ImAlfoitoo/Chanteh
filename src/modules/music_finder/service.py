"""Music finder: parallel Shazam recognition, YouTube Music/iTunes/Deezer ranked search, LRCLIB lyrics & direct link resolver."""
from __future__ import annotations

import asyncio
import hashlib
import html
import inspect
import io
import json
import re
import shutil
import socket
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import aiohttp

from core.config import settings, tool
from utils.http import build_connector, http_session, is_socks_proxy
from utils.media_probe import normalize_persian, probe_media
from utils.proc import run_cmd

NAME = "music_finder"

# Strict display priority requested by owner: SoundCloud -> Apple Music -> Spotify first, then others
PLATFORM_PRIORITY: tuple[str, ...] = ("soundcloud", "apple_music", "spotify", "shazam", "deezer", "youtube_music")
PLATFORM_META: dict[str, tuple[str, str]] = {
    "soundcloud": ("🟠", "SoundCloud"),
    "apple_music": ("🍎", "Apple Music"),
    "spotify": ("🟢", "Spotify"),
    "shazam": ("🔵", "Shazam"),
    "deezer": ("🟣", "Deezer"),
    "youtube_music": ("▶️", "YouTube Music"),
}
_SC_NON_TRACK_SEGMENTS = {
    "tags", "discover", "search", "stream", "charts", "people", "upload",
    "terms-of-use", "pages", "jobs", "imprint", "popular", "stations", "you",
}
_YTM_SEARCH_URL = "https://music.youtube.com/youtubei/v1/search?prettyPrint=false"
_YTM_SONGS_PARAMS = "EgWKAQIIAWoKEAMQBBAJEAoQBQ=="
_YTM_CLIENT_CTX = {
    "client": {
        "clientName": "WEB_REMIX",
        "clientVersion": "1.20250101.01.00",
        "hl": "en",
        "gl": "US",
    }
}
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ~90 top Persian artists, bands, and classic song titles for Persian -> Finglish query expansion & cache folding
_PERSIAN_ARTIST_MAP: dict[str, str] = {
    "محمدرضا شجریان": "Mohammadreza Shajarian",
    "همایون شجریان": "Homayoun Shajarian",
    "شجریان": "Shajarian",
    "مرغ سحر": "Morgh-e Sahar",
    "شادمهر عقیلی": "Shadmehr Aghili",
    "شادمهر": "Shadmehr Aghili",
    "تقدیر": "Taghdir",
    "محسن چاوشی": "Mohsen Chavoshi",
    "چاوشی": "Mohsen Chavoshi",
    "محسن یگانه": "Mohsen Yeganeh",
    "یگانه": "Mohsen Yeganeh",
    "مرتضی پاشایی": "Morteza Pashaei",
    "پاشایی": "Morteza Pashaei",
    "سیاوش قمیشی": "Siavash Ghomayshi",
    "قمیشی": "Siavash Ghomayshi",
    "احسان خواجه امیری": "Ehsan Khajeh Amiri",
    "خواجه امیری": "Ehsan Khajeh Amiri",
    "محسن ابراهیم زاده": "Mohsen Ebrahimzadeh",
    "رضا بهرام": "Reza Bahram",
    "رضا صادقی": "Reza Sadeghi",
    "علیرضا طلیسچی": "Alireza Talischi",
    "بهنام بانی": "Behnam Bani",
    "حامد همایون": "Hamed Homayoun",
    "مهدی احمدوند": "Mehdi Ahmadvand",
    "امیر تتلو": "Amir Tataloo",
    "تتلو": "Tataloo",
    "ماکان بند": "Macan Band",
    "هوروش بند": "Hoorosh Band",
    "پازل بند": "Puzzle Band",
    "ایوان بند": "Evan Band",
    "سون بند": "7 Band",
    "گرشا رضایی": "Garsha Rezaei",
    "آرون افشار": "Aron Afshar",
    "مجید رضوی": "Majid Razavi",
    "سینا درخشنده": "Sina Derakhshandeh",
    "سینا پارسیان": "Sina Parsian",
    "ناصر زینعلی": "Naser Zeynali",
    "سهراب پاکزاد": "Sohrab Pakzad",
    "علی یاسینی": "Ali Yasini",
    "حمید هیراد": "Hamid Hiraad",
    "شروین حاجی پور": "Shervin Hajipour",
    "مازیار فلاحی": "Mazyar Fallahi",
    "فرزاد فرزین": "Farzad Farzin",
    "سیروان خسروی": "Sirvan Khosravi",
    "زانیار خسروی": "Xaniar Khosravi",
    "زانیار": "Xaniar",
    "بنیامین بهادری": "Benyamin Bahadori",
    "بنیامین": "Benyamin",
    "اشوان": "Ashvan",
    "مسعود صادقلو": "Masoud Sadeghloo",
    "معین زد": "Moein Z",
    "معین": "Moein",
    "هایده": "Hayedeh",
    "مهستی": "Mahasti",
    "حمیرا": "Homeyra",
    "گوگوش": "Googoosh",
    "ابی": "Ebi",
    "داریوش": "Dariush",
    "فرهاد مهراد": "Farhad Mehrad",
    "فرهاد": "Farhad",
    "فریدون فروغی": "Fereydoun Foroughi",
    "فرامرز اصلانی": "Faramarz Aslani",
    "لیلا فروهر": "Leila Forouhar",
    "شهره": "Shohreh",
    "اندی": "Andy",
    "منصور": "Mansour",
    "آرش": "Arash",
    "کامران و هومن": "Kamran Hooman",
    "شهرام شب پره": "Shahram Shabpareh",
    "مارتیک": "Martik",
    "ویگن": "Viguen",
    "ستار": "Sattar",
    "عارف": "Aref",
    "افشین": "Afshin",
    "راغب": "Ragheb",
    "حامیم": "Haamim",
    "مسیح و آرش": "Masih Arash",
    "چارتار": "Chaartaar",
    "پالت": "Pallett",
    "کاوه آفاق": "Kaveh Afagh",
    "روزبه بمانی": "Roozbeh Bemani",
    "شایع": "Shayea",
    "یاس": "Yas",
    "هیچکس": "Hichkas",
    "پیشرو": "Reza Pishro",
    "فدایی": "Fadaei",
    "بهرام": "Bahram",
    "زدبازی": "Zedbazi",
    "لیتو": "Behzad Leito",
    "خلسه": "Khalse",
    "پوتک": "Putak",
    "عرفان": "Erfan",
    "سیجل": "Sijal",
    "ساسی": "Sasy",
    "تهی": "Tohi",
    "بهونه": "Bahoneh",
    "سرنوشت": "Sarnevesht",
    "بارون": "Baroon",
    "دلتنگی": "Deltangi",
    "عاشقی": "Asheghi",
    "بغض": "Boghze",
    "کوچه": "Koocheh",
    "خورشید": "Khorshid",
    "آزادی": "Azadi",
    "بی تو": "Bi To",
}
_PERSIAN_MAP_KEYS = tuple(sorted(_PERSIAN_ARTIST_MAP.keys(), key=len, reverse=True))
_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_PUNCT_FOLD_RE = re.compile(r"[^\w\u0600-\u06FF]+", re.UNICODE)
_VARIANT_WORDS = ("remix", "karaoke", "instrumental", "live", "cover", "slowed", "nightcore", "sped up", "8d")


def normalize_music_query(raw: str) -> tuple[str, str]:
    """Normalize Persian/Latin query and return `(primary_q, romanized_q)` for multi-source search."""
    text = normalize_persian(raw or "")
    text = _DIACRITICS_RE.sub("", text)
    text = text.replace("\u200c", " ")
    text = re.sub(r"[«»\"'`]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "", ""

    romanized = text
    replaced = False
    for fa_key in _PERSIAN_MAP_KEYS:
        if fa_key in romanized:
            romanized = re.sub(rf"(?<![\w\u0600-\u06FF]){re.escape(fa_key)}(?![\w\u0600-\u06FF])", _PERSIAN_ARTIST_MAP[fa_key], romanized)
            replaced = True
    romanized = re.sub(r"\s+", " ", romanized).strip()
    # Keep romanized_q only when we actually expanded Persian terms into Latin
    if not replaced or romanized.lower() == text.lower():
        return text, ""
    return text, romanized


def _fold_token(text: str) -> str:
    _, rom = normalize_music_query(text)
    base = rom or normalize_persian(text or "")
    base = _DIACRITICS_RE.sub("", base).replace("\u200c", " ").lower()
    base = _PUNCT_FOLD_RE.sub(" ", base)
    return re.sub(r"\s+", " ", base).strip()


def canonical_track_cache_key(
    code: str,
    *,
    video_id: str = "",
    artist: str = "",
    title: str = "",
    query: str = "",
) -> str:
    """Build a canonical cache key so Persian, Finglish & YTM video_id hits share one cached Telegram file_id."""
    clean_code = (code or "mp3").strip().lower()
    vid = (video_id or "").strip()
    if vid:
        return f"mf3:{clean_code}:ytm:{vid}"
    base = f"{artist} {title}".strip() if (artist or title) else (query or "")
    folded = _fold_token(base)
    if not folded:
        folded = (query or "").strip().lower()
    if len(folded) > 100:
        digest = hashlib.sha1(folded.encode("utf-8")).hexdigest()[:16]
        return f"mf3:{clean_code}:h:{digest}"
    return f"mf3:{clean_code}:txt:{folded}"


def _parse_duration_sec(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        return max(0, val)
    text = str(raw).strip()
    if not text:
        return 0
    if text.isdigit():
        return max(0, int(text))
    parts = text.split(":")
    if 2 <= len(parts) <= 3 and all(p.strip().isdigit() for p in parts):
        nums = [int(p.strip()) for p in parts]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return 0


def format_duration(seconds: int | float | None) -> str:
    """Format seconds into `M:SS` or `H:MM:SS` (empty string when unknown)."""
    if not seconds:
        return ""
    total = int(round(float(seconds)))
    if total <= 0:
        return ""
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _upgrade_ytm_thumb(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if "googleusercontent.com" in raw:
        return re.sub(r"=w\d+-h\d+[^&\s]*", "=w600-h600-l90-rj", raw)
    return raw


def _extract_yt_video_id(url: str) -> str:
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    try:
        p = urlparse(raw)
    except Exception:
        return ""
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host == "youtu.be":
        seg = p.path.strip("/").split("/")[0]
        return seg if re.fullmatch(r"[A-Za-z0-9_-]{8,15}", seg) else ""
    if host in ("youtube.com", "music.youtube.com"):
        if p.path.lower().startswith("/shorts/"):
            return ""
        vid = (parse_qs(p.query).get("v") or [""])[0].strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{8,15}", vid):
            return vid
    return ""


def classify_music_url(url: str) -> str | None:
    """Classify a public music URL into one of our canonical platform keys (or None)."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    try:
        p = urlparse(raw)
    except Exception:
        return None
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    parts = [seg for seg in (p.path or "").split("/") if seg]

    if host == "soundcloud.com":
        if len(parts) >= 2 and parts[0].lower() not in _SC_NON_TRACK_SEGMENTS and parts[1].lower() != "sets":
            return "soundcloud"
        return None
    if host == "music.apple.com":
        return "apple_music" if parts else None
    if host == "open.spotify.com":
        if len(parts) >= 2 and "track" in [s.lower() for s in parts[:2]]:
            return "spotify"
        return None
    if host == "spoti.fi":
        return "spotify" if parts else None
    if host == "shazam.com":
        return "shazam" if parts else None
    if host in ("deezer.com", "deezer.page.link"):
        return "deezer" if parts else None
    if host == "music.youtube.com" and _extract_yt_video_id(raw):
        return "youtube_music"
    if host in ("youtu.be", "youtube.com") and _extract_yt_video_id(raw):
        return "youtube_music"
    return None


def _order_links(links: dict[str, str]) -> dict[str, str]:
    ordered: dict[str, str] = {}
    for key in PLATFORM_PRIORITY:
        val = (links.get(key) or "").strip()
        if val:
            ordered[key] = val
    return ordered


_SAMPLE_FILTER_MODES: dict[str, str] = {
    "clean": "highpass=f=70,lowpass=f=15000,afftdn=nf=-26:nr=14:tn=1,dynaudnorm=f=150:g=11:p=0.92",
    "music_focus": "stereotools=mlev=0.18:slev=1.25,highpass=f=75,dynaudnorm=f=150:g=11:p=0.92",
    "speed_up": "asetrate=44100*1.16,aresample=44100,dynaudnorm=f=150:g=11:p=0.92",
    "slow_down": "asetrate=44100*0.86,aresample=44100,dynaudnorm=f=150:g=11:p=0.92",
}


async def extract_sample(
    src: Path,
    outdir: Path,
    seconds: int = 12,
    start: int = 0,
    filename: str = "sample.wav",
    normalize: bool = False,
    mode: str = "raw",
) -> Path:
    """Extract a mono 44.1kHz WAV sample with optional noise-cancelling, voiceover attenuation, or tempo compensation."""
    outdir.mkdir(parents=True, exist_ok=True)
    wav = outdir / filename
    args = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(getattr(settings, "ffmpeg_threads", 2))]
    if start > 0:
        args += ["-ss", str(start)]
    args += ["-i", str(src), "-t", str(seconds)]
    af = _SAMPLE_FILTER_MODES.get(mode)
    if not af and normalize:
        af = _SAMPLE_FILTER_MODES["clean"]
    if af:
        args += ["-af", af]
    args += ["-ac", "1", "-ar", "44100", "-vn", str(wav)]
    await run_cmd(args, timeout=60)
    if not wav.exists() or wav.stat().st_size <= 44:
        raise RuntimeError("empty audio sample")
    return wav


async def _find_peak_offset(src: Path, workdir: Path, window_sec: int = 12) -> int:
    """Locate the highest-energy musical window (skipping silent intros/outros) using a fast 8kHz probe."""
    import wave as _wave
    import numpy as np

    workdir.mkdir(parents=True, exist_ok=True)
    probe_wav = workdir / "_energy_probe.wav"
    try:
        await run_cmd(
            [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(getattr(settings, "ffmpeg_threads", 2)), "-i", str(src), "-t", "120", "-ac", "1", "-ar", "8000", "-vn", str(probe_wav)],
            timeout=30,
        )
        if not probe_wav.exists() or probe_wav.stat().st_size <= 44:
            return 0

        def _scan_rms() -> int:
            with _wave.open(str(probe_wav), "rb") as w:
                sr = w.getframerate()
                raw = w.readframes(w.getnframes())
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            total_sec = int(len(arr) / max(1, sr))
            if total_sec <= window_sec + 4:
                return 0
            step = 4
            best_sec = 0
            best_rms = -1.0
            for s in range(0, max(1, total_sec - window_sec + 1), step):
                seg = arr[s * sr : (s + window_sec) * sr]
                if seg.size == 0:
                    continue
                rms = float(np.sqrt(np.mean(seg ** 2)))
                if rms > best_rms:
                    best_rms = rms
                    best_sec = s
            return best_sec

        return await asyncio.to_thread(_scan_rms)
    except Exception:
        return 0
    finally:
        probe_wav.unlink(missing_ok=True)


def _extract_hub_links(track: dict) -> dict[str, str]:
    """Pull Apple Music / Spotify / SoundCloud links embedded in Shazam's hub payload."""
    found: dict[str, str] = {}
    hub = track.get("hub") or {}
    for opt in hub.get("options") or []:
        for act in opt.get("actions") or []:
            uri = act.get("uri") or ""
            k = classify_music_url(uri)
            if k and k not in found:
                found[k] = uri
    for prov in hub.get("providers") or []:
        for act in prov.get("actions") or []:
            uri = act.get("uri") or ""
            k = classify_music_url(uri)
            if k and k not in found:
                found[k] = uri
    return _order_links(found)


def parse_track(raw: dict) -> dict | None:
    """Normalize a raw shazamio response into clean metadata dict (or None if unmatched)."""
    track = raw.get("track") if isinstance(raw, dict) else None
    if not track or not track.get("title"):
        return None
    album, year = "", ""
    for sec in track.get("sections") or []:
        for item in sec.get("metadata") or []:
            k = (item.get("title") or "").lower()
            v = (item.get("text") or "").strip()
            if k == "album" and not album:
                album = v
            elif k in ("released", "year") and not year:
                year = v
    images = track.get("images") or {}
    out: dict = {
        "title": track.get("title", "").strip(),
        "artist": (track.get("subtitle") or "").strip(),
        "album": album,
        "year": year,
        "cover_url": images.get("coverarthq") or images.get("coverart") or "",
        "shazam_url": track.get("url") or "",
    }
    genre = ((track.get("genres") or {}).get("primary") or "").strip()
    if genre:
        out["genre"] = genre
    hub_links = _extract_hub_links(track)
    if hub_links:
        out["links"] = hub_links
    return out


def _create_shazam(proxy_url: str):
    """Instantiate Shazam with a shared IPv4/timeout/SOCKS-aware HTTPClient."""
    from shazamio import Shazam

    try:
        from aiohttp_retry import ExponentialRetry, RetryClient
        from shazamio.client import HTTPClient

        class _ShazamHTTPClient(HTTPClient):
            def __init__(self, proxy: str = "") -> None:
                super().__init__(retry_options=ExponentialRetry(attempts=2, start_timeout=0.5))
                self._proxy = proxy

            def _ensure_client(self):
                loop = asyncio.get_running_loop()
                if self._retry_client is None or (self._loop is not loop and not self._closed):
                    old_client = self._retry_client
                    old_loop = self._loop
                    if old_client is not None:
                        try:
                            if old_loop is not None and not old_loop.is_closed():
                                old_loop.call_soon_threadsafe(lambda c=old_client: old_loop.create_task(c.close()))
                            else:
                                raw_sess = getattr(old_client, "_client", None)
                                conn = getattr(raw_sess, "connector", None) if raw_sess is not None else None
                                if conn is not None and not conn.closed:
                                    conn._close()
                        except Exception:
                            pass
                    if is_socks_proxy(self._proxy):
                        connector = build_connector(self._proxy)
                    else:
                        connector = aiohttp.TCPConnector(family=socket.AF_INET)
                    session = aiohttp.ClientSession(
                        connector=connector,
                        timeout=aiohttp.ClientTimeout(total=12, connect=5),
                    )
                    self._retry_client = RetryClient(
                        client_session=session,
                        retry_options=self.retry_options,
                        raise_for_status=False,
                        trace_configs=[self.trace_config],
                    )
                    self._loop = loop
                return self._retry_client

        req_proxy = None if is_socks_proxy(proxy_url) else (proxy_url or None)
        return Shazam(http_client=_ShazamHTTPClient(proxy_url)), req_proxy
    except TypeError:
        # Fallback for unit-test FakeShazam() mocks that accept no args
        return Shazam(), proxy_url or None


def _supports_max_skew(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if "max_skew" in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


async def _call_shazam_recognize(
    client,
    wav_path: Path,
    req_proxy: str | None,
    *,
    max_skew: float | None = 0.005,
    timeout: float = 12.0,
) -> dict | None:
    kwargs: dict = {"proxy": req_proxy}
    if max_skew is not None and _supports_max_skew(client.recognize):
        kwargs["max_skew"] = max_skew
    try:
        raw = await asyncio.wait_for(client.recognize(str(wav_path), **kwargs), timeout=timeout)
    except TypeError:
        kwargs.pop("max_skew", None)
        raw = await asyncio.wait_for(client.recognize(str(wav_path), **kwargs), timeout=timeout)
    return parse_track(raw)


async def _run_first_match(tasks: list[tuple[asyncio.Task, str]]) -> dict | None:
    """Await recognition tasks concurrently, cancelling siblings immediately on the first positive match."""
    pending = {t: note for t, note in tasks}
    try:
        while pending:
            done, _ = await asyncio.wait(pending.keys(), return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                note = pending.pop(t, "")
                try:
                    info = t.result()
                except Exception:
                    continue
                if info:
                    if note and not info.get("match_note"):
                        info["match_note"] = note
                    for rem in pending:
                        rem.cancel()
                    if pending:
                        await asyncio.gather(*pending.keys(), return_exceptions=True)
                    return info
    finally:
        for rem in list(pending.keys()):
            if not rem.done():
                rem.cancel()
    return None


async def _lyrics_whisper_fallback(src: Path, workdir: Path) -> dict | None:
    """Hybrid fallback: transcribe sung lyrics via TinyASR/Whisper and search online metadata."""
    try:
        from modules.voice_to_text import service as vt_s

        clip = await extract_sample(src, workdir, seconds=16, start=0, filename="lyrics_clip.wav", mode="clean")
        res = await vt_s.transcribe_rich(clip, workdir / "lyr_vt", language=None)
        text = (res.get("text") if isinstance(res, dict) else "") or ""
        words = [w for w in re.findall(r"[\w\u0600-\u06FF']+", text) if len(w) >= 2]
        if len(words) < 4:
            return None
        snippet = " ".join(words[:10])
        found = await search_by_text(snippet)
        if found and found.get("title") and found.get("artist"):
            found["match_note"] = "تشخیص از متن خوانده‌شده"
            return found
    except Exception:
        return None
    return None


async def _try_gtcrn_sample(src: Path, workdir: Path, start: int) -> Path | None:
    try:
        from modules.noise_cancelling import service as nc_service

        wav16 = workdir / "sample_16k.wav"
        wav16_clean = workdir / "sample_16k_gtcrn.wav"
        wav44_clean = workdir / "sample_gtcrn_44k.wav"
        args16 = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(getattr(settings, "ffmpeg_threads", 2))]
        if start > 0:
            args16 += ["-ss", str(start)]
        args16 += ["-i", str(src), "-t", "12", "-ac", "1", "-ar", "16000", "-vn", str(wav16)]
        await run_cmd(args16, timeout=30)
        if not wav16.exists() or wav16.stat().st_size <= 44:
            return None
        denoised_ok = await asyncio.to_thread(nc_service.denoise_wav_gtcrn_fast, wav16, wav16_clean)
        if not denoised_ok or not wav16_clean.exists() or wav16_clean.stat().st_size <= 44:
            return None
        await run_cmd(
            [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(getattr(settings, "ffmpeg_threads", 2)), "-i", str(wav16_clean), "-ac", "1", "-ar", "44100", str(wav44_clean)],
            timeout=25,
        )
        return wav44_clean if (wav44_clean.exists() and wav44_clean.stat().st_size > 44) else None
    except Exception:
        return None


async def recognize(src: Path, workdir: Path) -> dict | None:
    """Fast parallel multi-stage music recognition (~1.5-3s typical, ~15s worst-case)."""
    wav = await extract_sample(src, workdir, seconds=12, start=0, filename="sample.wav")
    minfo = probe_media(src)
    duration_sec = float(minfo.duration) if minfo and minfo.duration else 0.0
    shazam, req_proxy = _create_shazam(settings.proxy_url)

    async with shazam as client:
        # Stage 1: direct 0..12s window; for long clips (>=28s), race mid-clip window in parallel!
        if duration_sec >= 28.0:
            mid_off = min(max(12, int(duration_sec * 0.35)), max(12, int(duration_sec) - 13))
            try:
                wav_mid = await extract_sample(src, workdir, seconds=12, start=mid_off, filename="sample_off_1.wav")
                info = await _run_first_match([
                    (asyncio.create_task(_call_shazam_recognize(client, wav, req_proxy, max_skew=0.005)), ""),
                    (asyncio.create_task(_call_shazam_recognize(client, wav_mid, req_proxy, max_skew=0.005)), ""),
                ])
                if info:
                    return info
            except Exception:
                info = await _call_shazam_recognize(client, wav, req_proxy, max_skew=0.005)
                if info:
                    return info
        else:
            info = await _call_shazam_recognize(client, wav, req_proxy, max_skew=0.005)
            if info:
                return info
            # Energy-guided / late offset fallback for shorter clips (20-27s)
            peak_sec = await _find_peak_offset(src, workdir, window_sec=12)
            if peak_sec >= 4 or duration_sec >= 18.0:
                alt_off = peak_sec if peak_sec >= 4 else 12
                try:
                    wav_alt = await extract_sample(src, workdir, seconds=12, start=alt_off, filename="sample_off_1.wav")
                    info = await _call_shazam_recognize(client, wav_alt, req_proxy, max_skew=0.005)
                    if info:
                        return info
                except Exception:
                    pass

        base_off = await _find_peak_offset(src, workdir, window_sec=12)
        base_off = base_off if base_off >= 4 else 0

        # Stage 2: parallel noisy / voiceover rescue (clean + music_focus + optional denoised sample)
        stage2_tasks: list[tuple[asyncio.Task, str]] = []
        for mode_name, fname, note in (
            ("clean", "sample_clean.wav", "تشخیص پس از حذف نویز صوتی"),
            ("music_focus", "sample_music_focus.wav", "تشخیص با کاهش صدای گوینده روی ویدیو"),
        ):
            try:
                wav_p = await extract_sample(src, workdir, seconds=12, start=base_off, filename=fname, mode=mode_name)
                stage2_tasks.append((
                    asyncio.create_task(_call_shazam_recognize(client, wav_p, req_proxy, max_skew=0.005)),
                    note,
                ))
            except Exception:
                continue
        if stage2_tasks:
            info = await _run_first_match(stage2_tasks)
            if info:
                return info

        wav_gtcrn = await _try_gtcrn_sample(src, workdir, base_off)
        if wav_gtcrn is not None:
            try:
                info = await _call_shazam_recognize(client, wav_gtcrn, req_proxy, max_skew=0.005)
                if info:
                    info["match_note"] = "تشخیص پس از حذف نویز"
                    return info
            except Exception:
                pass

        # Stage 3: parallel tempo/remix rescue with max_skew=None (accepts slowed / sped-up tracks)
        stage3_tasks: list[tuple[asyncio.Task, str]] = []
        for mode_name, fname, note in (
            ("speed_up", "sample_speedup.wav", "تشخیص با جبران سرعت (Slowed / Remix)"),
            ("slow_down", "sample_slowdown.wav", "تشخیص با جبران سرعت (Sped-up / Nightcore)"),
        ):
            try:
                wav_p = await extract_sample(src, workdir, seconds=12, start=base_off, filename=fname, mode=mode_name)
                stage3_tasks.append((
                    asyncio.create_task(_call_shazam_recognize(client, wav_p, req_proxy, max_skew=None)),
                    note,
                ))
            except Exception:
                continue
        if stage3_tasks:
            info = await _run_first_match(stage3_tasks)
            if info:
                return info

    # Optional Chromaprint/AcoustID fallback when fpcalc + key are configured
    cp_info = await _chromaprint_fallback(src)
    if cp_info:
        return cp_info

    # Stage 4: STT lyrics match fallback (TinyASR + Whisper)
    return await _lyrics_whisper_fallback(src, workdir)


async def _chromaprint_fallback(src: Path) -> dict | None:
    """Optional zero-cost Chromaprint (`fpcalc`) + AcoustID lookup when configured on server."""
    import os
    from core.config import detect_optional_tool

    fpcalc = detect_optional_tool("fpcalc")
    api_key = os.getenv("ACOUSTID_API_KEY", "").strip()
    if not fpcalc or not api_key:
        return None
    try:
        _, out, _ = await run_cmd([fpcalc, "-json", str(src)], timeout=30)
        parsed = json.loads(out)
        duration = int(round(float(parsed.get("duration") or 0)))
        fp = (parsed.get("fingerprint") or "").strip()
        if duration <= 0 or not fp:
            return None
        endpoint = "https://api.acoustid.org/v2/lookup"
        timeout = aiohttp.ClientTimeout(total=10, connect=5)
        async with http_session(endpoint, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            async with s.get(
                endpoint,
                params={"client": api_key, "duration": str(duration), "fingerprint": fp, "meta": "recordings+releasegroups"},
                proxy=req_proxy,
            ) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
        for res in data.get("results") or []:
            for rec in res.get("recordings") or []:
                title = (rec.get("title") or "").strip()
                artists = ", ".join((a.get("name") or "").strip() for a in (rec.get("artists") or []) if a.get("name"))
                if title:
                    rgs = rec.get("releasegroups") or []
                    album = (rgs[0].get("title") or "").strip() if rgs else ""
                    info = await search_by_text(f"{artists} {title}".strip())
                    if info:
                        info["match_note"] = "تشخیص با اثرانگشت صوتی"
                        return info
                    return {
                        "title": title,
                        "artist": artists,
                        "album": album,
                        "year": "",
                        "cover_url": "",
                        "shazam_url": "",
                        "match_note": "تشخیص با اثرانگشت صوتی",
                    }
    except Exception:
        return None
    return None


def _prepare_cover_images_blocking(cover_path: Path, outdir: Path) -> tuple[bytes | None, Path | None]:
    """Normalize cover art into (id3_jpeg_bytes <= 600px, tg_thumb_path <= 320px & < 200KB)."""
    from PIL import Image, ImageOps

    if not cover_path or not cover_path.is_file():
        return None, None
    try:
        with Image.open(cover_path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            id3_im = im.copy()
            id3_im.thumbnail((600, 600), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            id3_im.save(buf, "JPEG", quality=88, optimize=True)
            id3_bytes = buf.getvalue()

            thumb_im = im.copy()
            thumb_im.thumbnail((320, 320), Image.Resampling.LANCZOS)
            thumb_path = outdir / "tg_thumb.jpg"
            thumb_im.save(thumb_path, "JPEG", quality=84, optimize=True)
            return id3_bytes, thumb_path
    except Exception:
        return None, None


def _embed_id3_blocking(
    mp3_path: Path,
    *,
    title: str = "",
    artist: str = "",
    album: str = "",
    year: str = "",
    genre: str = "",
    lyrics: str = "",
    cover_bytes: bytes | None = None,
) -> Path:
    """Write ID3v2.3 metadata (TIT2, TPE1, TALB, TDRC, TCON, USLT) and embedded Front Cover (APIC)."""
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TCON, TDRC, TIT2, TPE1, USLT

    try:
        tags = ID3(str(mp3_path))
    except ID3NoHeaderError:
        tags = ID3()

    if title:
        tags.delall("TIT2")
        tags.add(TIT2(encoding=3, text=title))
    if artist:
        tags.delall("TPE1")
        tags.add(TPE1(encoding=3, text=artist))
    if album:
        tags.delall("TALB")
        tags.add(TALB(encoding=3, text=album))
    if year:
        tags.delall("TDRC")
        tags.add(TDRC(encoding=3, text=str(year)))
    if genre:
        tags.delall("TCON")
        tags.add(TCON(encoding=3, text=genre))
    if lyrics:
        tags.delall("USLT")
        lang = "fas" if _PERSIAN_CHAR_RE.search(lyrics) else "eng"
        tags.add(USLT(encoding=3, lang=lang, desc="Lyrics", text=lyrics))
    if cover_bytes:
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_bytes))

    tags.save(str(mp3_path), v2_version=3)
    return mp3_path


async def ensure_mp3_with_cover(
    audio_path: Path,
    workdir: Path,
    *,
    info: dict | None = None,
    cover_path: Path | None = None,
) -> tuple[Path, Path | None]:
    """Guarantee a genuine `.mp3` with embedded ID3 metadata + cover art, returning `(mp3_path, tg_thumb_path)`."""
    workdir.mkdir(parents=True, exist_ok=True)
    target_mp3 = audio_path
    if audio_path.suffix.lower() != ".mp3":
        safe_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", audio_path.stem).strip(" ._") or "track"
        converted = workdir / f"{safe_stem}.mp3"
        await run_cmd(
            [
                tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
                "-threads", str(settings.ffmpeg_threads),
                "-i", str(audio_path), "-vn",
                "-ar", "44100", "-codec:a", "libmp3lame", "-b:a", "192k",
                str(converted),
            ],
            timeout=180,
        )
        if converted.exists() and converted.stat().st_size > 0:
            target_mp3 = converted

    meta = info or {}
    title = (meta.get("title") or "").strip()
    artist = (meta.get("artist") or "").strip()
    album = (meta.get("album") or "").strip()
    year = (meta.get("year") or "").strip()
    genre = (meta.get("genre") or "").strip()
    lyrics = (meta.get("lyrics_plain") or "").strip()
    if title:
        raw_name = f"{artist} - {title}" if artist else title
        clean_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", raw_name).strip(" ._-")[:90]
        if clean_name:
            named = workdir / f"{clean_name}.mp3"
            if named.resolve() != target_mp3.resolve():
                try:
                    await asyncio.to_thread(shutil.copy2, target_mp3, named)
                    target_mp3 = named
                except Exception:
                    pass

    if cover_path is None and meta.get("cover_url"):
        cover_path = await fetch_cover(meta["cover_url"], workdir)

    id3_bytes, tg_thumb = await asyncio.to_thread(_prepare_cover_images_blocking, cover_path, workdir) if cover_path else (None, None)

    if any((title, artist, album, year, genre, lyrics, id3_bytes)):
        try:
            await asyncio.to_thread(
                _embed_id3_blocking,
                target_mp3,
                title=title,
                artist=artist,
                album=album,
                year=year,
                genre=genre,
                lyrics=lyrics,
                cover_bytes=id3_bytes,
            )
        except Exception:
            pass

    return target_mp3, tg_thumb


async def fetch_cover(url: str, workdir: Path) -> Path | None:
    """Download cover art locally with size guard (Telegram prefers uploaded file <= 10 MB)."""
    from utils.file_utils import PHOTO_LIMIT

    if not url:
        return None
    dest = workdir / "cover.jpg"
    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=4)
        async with http_session(url, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            async with s.get(url, proxy=req_proxy) as r:
                ctype = (r.headers.get("Content-Type") or "").lower()
                clen = int(r.headers.get("Content-Length") or 0)
                if clen > PHOTO_LIMIT:
                    return None
                if r.status == 200 and (not ctype or "image/" in ctype):
                    data = await r.content.read(PHOTO_LIMIT + 1)
                    if data and len(data) <= PHOTO_LIMIT:
                        await asyncio.to_thread(dest.write_bytes, data)
                        return dest
    except Exception:
        return None
    return None


# ---------- Multi-Source Ranked Search (YouTube Music InnerTube + iTunes + Deezer + ytsearch fallback) ----------


def _parse_ytm_card(card: dict) -> dict | None:
    vid = (card.get("onTap") or {}).get("watchEndpoint", {}).get("videoId") or ""
    if not vid:
        return None
    title = "".join(r.get("text", "") for r in (card.get("title") or {}).get("runs") or []).strip()
    if not title:
        return None
    sub_parts = [p.strip() for p in "".join(r.get("text", "") for r in (card.get("subtitle") or {}).get("runs") or []).split("•") if p.strip()]
    kind_tok = sub_parts[0].lower() if sub_parts else ""
    if kind_tok in ("artist", "album", "playlist", "podcast", "profile"):
        return None
    rest = sub_parts[1:] if kind_tok in ("song", "video", "single", "ep") else sub_parts
    artist = ""
    album = ""
    dur_sec = 0
    for part in rest:
        if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", part):
            dur_sec = _parse_duration_sec(part)
        elif re.search(r"\b(?:views?|plays?)\b", part, re.I):
            continue
        elif not artist:
            artist = part
        elif not album:
            album = part
    thumbs = ((card.get("thumbnail") or {}).get("musicThumbnailRenderer") or {}).get("thumbnail", {}).get("thumbnails") or []
    cover = _upgrade_ytm_thumb(thumbs[-1].get("url", "")) if thumbs else ""
    watch_url = f"https://music.youtube.com/watch?v={vid}"
    return {
        "title": title,
        "artist": artist,
        "album": album,
        "year": "",
        "duration_sec": dur_sec,
        "cover_url": cover,
        "video_id": vid,
        "source_url": watch_url,
        "source_platform": "YouTube Music",
        "shazam_url": watch_url,
        "links": {"youtube_music": watch_url},
        "_source": "ytm_top",
    }


def _parse_ytm_list_item(item: dict) -> dict | None:
    ri = item.get("musicResponsiveListItemRenderer") or {}
    if not ri:
        return None
    vid = (ri.get("playlistItemData") or {}).get("videoId") or ""
    flex_cols = ri.get("flexColumns") or []
    if not vid:
        for col in flex_cols:
            for run in ((col.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}).get("runs") or []:
                vid = vid or ((run.get("navigationEndpoint") or {}).get("watchEndpoint") or {}).get("videoId") or ""
    if not vid:
        return None
    col_texts = [
        "".join(r.get("text", "") for r in ((col.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}).get("runs") or []).strip()
        for col in flex_cols
    ]
    if not col_texts or not col_texts[0]:
        return None
    title = col_texts[0]
    artist = ""
    album = ""
    dur_sec = 0
    if len(col_texts) >= 2:
        parts = [p.strip() for p in col_texts[1].split("•") if p.strip()]
        for part in parts:
            if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", part):
                dur_sec = _parse_duration_sec(part)
            elif re.search(r"\b(?:views?|plays?)\b", part, re.I):
                continue
            elif part.lower() in ("song", "video"):
                continue
            elif not artist:
                artist = part
            elif not album:
                album = part
    thumbs = ((ri.get("thumbnail") or {}).get("musicThumbnailRenderer") or {}).get("thumbnail", {}).get("thumbnails") or []
    cover = _upgrade_ytm_thumb(thumbs[-1].get("url", "")) if thumbs else ""
    watch_url = f"https://music.youtube.com/watch?v={vid}"
    return {
        "title": title,
        "artist": artist,
        "album": album,
        "year": "",
        "duration_sec": dur_sec,
        "cover_url": cover,
        "video_id": vid,
        "source_url": watch_url,
        "source_platform": "YouTube Music",
        "shazam_url": watch_url,
        "links": {"youtube_music": watch_url},
        "_source": "ytm_song",
    }


def _parse_ytm_response(data: dict, limit: int = 8) -> list[dict]:
    tabs = ((data.get("contents") or {}).get("tabbedSearchResultsRenderer") or {}).get("tabs") or []
    if not tabs:
        return []
    shelves = (((tabs[0].get("tabRenderer") or {}).get("content") or {}).get("sectionListRenderer") or {}).get("contents") or []
    out: list[dict] = []
    for sh in shelves:
        if "musicCardShelfRenderer" in sh:
            item = _parse_ytm_card(sh["musicCardShelfRenderer"])
            if item:
                out.append(item)
        elif "musicShelfRenderer" in sh:
            for raw_item in (sh["musicShelfRenderer"].get("contents") or []):
                parsed = _parse_ytm_list_item(raw_item)
                if parsed:
                    out.append(parsed)
                if len(out) >= limit:
                    return out
    return out[:limit]


async def _search_ytmusic(term: str, limit: int = 8) -> list[dict]:
    """Keyless YouTube Music InnerTube search (Top result + Songs shelf in parallel, ~0.8-1.8s)."""
    clean = (term or "").strip()
    if len(clean) < 2:
        return []
    timeout = aiohttp.ClientTimeout(total=4.0, connect=2.5)
    try:
        async with http_session(_YTM_SEARCH_URL, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            songs_payload = {"context": _YTM_CLIENT_CTX, "query": clean, "params": _YTM_SONGS_PARAMS}
            top_payload = {"context": _YTM_CLIENT_CTX, "query": clean}

            async def _fetch(payload: dict) -> list[dict]:
                async with s.post(_YTM_SEARCH_URL, json=payload, proxy=req_proxy) as r:
                    if r.status != 200:
                        return []
                    data = await r.json(content_type=None)
                    return _parse_ytm_response(data, limit=limit)

            res_songs, res_top = await asyncio.gather(_fetch(songs_payload), _fetch(top_payload), return_exceptions=True)
            items: list[dict] = []
            seen_vids: set[str] = set()
            for batch in (res_songs, res_top):
                if isinstance(batch, list):
                    for it in batch:
                        vid = it.get("video_id") or ""
                        if vid and vid not in seen_vids:
                            seen_vids.add(vid)
                            items.append(it)
            return items[:limit]
    except Exception:
        return []


async def _search_itunes_many(term: str, limit: int = 6) -> list[dict]:
    """Query Apple's keyless iTunes Search API returning rich track metadata + 30s preview."""
    endpoint = "https://itunes.apple.com/search"
    timeout = aiohttp.ClientTimeout(total=4.0, connect=2.5)
    try:
        async with http_session(endpoint, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            async with s.get(endpoint, params={"term": term, "media": "music", "limit": str(limit)}, proxy=req_proxy) as r:
                if r.status != 200:
                    return []
                data = await r.json(content_type=None)
    except Exception:
        return []
    out: list[dict] = []
    for it in data.get("results") or []:
        title = (it.get("trackName") or "").strip()
        if not title:
            continue
        cover = (it.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
        track_url = (it.get("trackViewUrl") or "").strip()
        dur_ms = it.get("trackTimeMillis") or 0
        links = {"apple_music": track_url} if classify_music_url(track_url) == "apple_music" else {}
        item: dict = {
            "title": title,
            "artist": (it.get("artistName") or "").strip(),
            "album": (it.get("collectionName") or "").strip(),
            "year": (it.get("releaseDate") or "")[:4],
            "genre": (it.get("primaryGenreName") or "").strip(),
            "duration_sec": int(round(dur_ms / 1000)) if dur_ms else 0,
            "preview_url": (it.get("previewUrl") or "").strip(),
            "cover_url": cover,
            "shazam_url": track_url,
            "source_platform": "Apple Music",
            "_source": "itunes",
        }
        if links:
            item["links"] = links
        out.append(item)
    return out


async def _search_deezer_many(term: str, limit: int = 6) -> list[dict]:
    """Query keyless Deezer Search API returning rich metadata + cover_xl + 30s MP3 preview."""
    endpoint = "https://api.deezer.com/search/track"
    timeout = aiohttp.ClientTimeout(total=4.0, connect=2.5)
    try:
        async with http_session(endpoint, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            async with s.get(endpoint, params={"q": term, "limit": str(limit)}, proxy=req_proxy) as r:
                if r.status != 200:
                    return []
                data = await r.json(content_type=None)
    except Exception:
        return []
    out: list[dict] = []
    for it in data.get("data") or []:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        artist = ((it.get("artist") or {}).get("name") or "").strip()
        album_obj = it.get("album") or {}
        cover = album_obj.get("cover_xl") or album_obj.get("cover_big") or album_obj.get("cover_medium") or ""
        link = (it.get("link") or "").strip()
        item: dict = {
            "title": title,
            "artist": artist,
            "album": (album_obj.get("title") or "").strip(),
            "year": "",
            "duration_sec": _parse_duration_sec(it.get("duration")),
            "preview_url": (it.get("preview") or "").strip(),
            "cover_url": cover,
            "shazam_url": link,
            "source_platform": "Deezer",
            "_source": "deezer",
        }
        if classify_music_url(link) == "deezer":
            item["links"] = {"deezer": link}
        out.append(item)
    return out


async def _search_itunes(term: str) -> dict | None:
    """Backward-compatible single-hit iTunes wrapper."""
    items = await _search_itunes_many(term, limit=5)
    if not items:
        return None
    low_term = term.lower()
    want_variant = any(w in low_term for w in _VARIANT_WORDS)
    if not want_variant:
        for cand in items:
            t = (cand.get("title") or "").lower()
            if not any(w in t for w in ("remix", "karaoke", "instrumental")):
                return {k: v for k, v in cand.items() if not k.startswith("_")}
    return {k: v for k, v in items[0].items() if not k.startswith("_")}


async def _search_deezer(term: str) -> dict | None:
    """Backward-compatible single-hit Deezer wrapper."""
    items = await _search_deezer_many(term, limit=1)
    if not items:
        return None
    return {k: v for k, v in items[0].items() if not k.startswith("_")}


def _ytsearch_flat_blocking(query: str, limit: int = 5) -> list[dict]:
    """Fast flat yt-dlp YouTube fallback for classical/indie tracks when <2 API hits are returned."""
    import yt_dlp

    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "socket_timeout": 4,
        "retries": 1,
    }
    if settings.proxy_url:
        opts["proxy"] = settings.proxy_url
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            res = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        out: list[dict] = []
        for entry in (res or {}).get("entries") or []:
            if not isinstance(entry, dict):
                continue
            vid = (entry.get("id") or "").strip()
            raw_url = (entry.get("url") or entry.get("webpage_url") or "").strip()
            if vid and not raw_url.startswith("http"):
                raw_url = f"https://music.youtube.com/watch?v={vid}"
            if not vid:
                vid = _extract_yt_video_id(raw_url)
            title = (entry.get("title") or "").strip()
            if not title or not raw_url.startswith("http"):
                continue
            thumbs = entry.get("thumbnails") or []
            cover = (entry.get("thumbnail") or (thumbs[-1].get("url") if thumbs else "") or "").strip()
            out.append({
                "title": title,
                "artist": (entry.get("channel") or entry.get("uploader") or "").strip(),
                "album": "",
                "year": "",
                "duration_sec": _parse_duration_sec(entry.get("duration")),
                "cover_url": cover,
                "video_id": vid,
                "source_url": raw_url,
                "source_platform": "YouTube",
                "shazam_url": raw_url,
                "links": {"youtube_music": raw_url} if vid else {},
                "_source": "yt_flat",
            })
        return out
    except Exception:
        return []


def _merge_track_into(dst: dict, src: dict) -> None:
    """Merge complementary fields from `src` into `dst` (YTM video_id + iTunes/Deezer metadata/preview/art)."""
    for field in ("video_id", "album", "year", "genre", "preview_url", "duration_sec", "cover_url", "source_url"):
        if not dst.get(field) and src.get(field):
            dst[field] = src[field]
    # Prefer high-res square cover art over ytimg hqdefault thumbnails
    if src.get("cover_url") and "i.ytimg.com" in str(dst.get("cover_url") or "") and "i.ytimg.com" not in src["cover_url"]:
        dst["cover_url"] = src["cover_url"]
    # Keep YouTube Music watch URL as download source_url when available
    if src.get("video_id") and (not dst.get("source_url") or "music.youtube.com" not in str(dst.get("source_url"))):
        dst["source_url"] = f"https://music.youtube.com/watch?v={src['video_id']}"
    merged_links = dict(dst.get("links") or {})
    for k, v in (src.get("links") or {}).items():
        if v and k not in merged_links:
            merged_links[k] = v
    if merged_links:
        dst["links"] = _order_links(merged_links)
    if not dst.get("shazam_url") and src.get("shazam_url"):
        dst["shazam_url"] = src["shazam_url"]


def _track_score(track: dict, q_tokens: set[str], want_variant: bool) -> float:
    title_f = _fold_token(track.get("title") or "")
    artist_f = _fold_token(track.get("artist") or "")
    full_tokens = set((title_f + " " + artist_f).split())
    overlap = len(q_tokens & full_tokens) / max(1, len(q_tokens)) if q_tokens else 0.0
    score = overlap * 10.0

    joined = f"{title_f} {artist_f}"
    if not want_variant and any(w in title_f for w in _VARIANT_WORDS):
        score -= 3.5
    if track.get("video_id"):
        score += 2.2
    if track.get("_source") == "ytm_song":
        score += 1.6
    elif track.get("_source") == "ytm_top":
        score += 1.2
    if track.get("preview_url"):
        score += 0.8
    if track.get("cover_url") and "i.ytimg.com" not in track["cover_url"]:
        score += 0.7
    if track.get("album"):
        score += 0.4
    if track.get("year"):
        score += 0.3
    dur = int(track.get("duration_sec") or 0)
    if 60 <= dur <= 600:
        score += 0.5
    elif dur > 900:
        score -= 4.0
    if q_tokens and q_tokens.issubset(set(joined.split())):
        score += 2.5
    return score


async def search_tracks(query: str, limit: int = 12) -> list[dict]:
    """Fast parallel multi-source ranked track search (YouTube Music InnerTube + iTunes + Deezer)."""
    primary_q, romanized_q = normalize_music_query(query)
    if len(primary_q) < 2:
        return []
    alt_q = romanized_q or primary_q
    tasks = [
        asyncio.create_task(_search_ytmusic(primary_q, limit=8)),
        asyncio.create_task(_search_itunes_many(alt_q, limit=6)),
        asyncio.create_task(_search_deezer_many(alt_q, limit=6)),
    ]
    done, pending = await asyncio.wait(tasks, timeout=4.2)
    for p in pending:
        p.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    raw_items: list[dict] = []
    for t in done:
        try:
            batch = t.result()
            if isinstance(batch, list):
                raw_items.extend(batch)
        except Exception:
            continue

    merged: list[dict] = []
    by_key: dict[tuple[str, str], dict] = {}
    by_vid: dict[str, dict] = {}

    def _ingest(cand: dict) -> None:
        item = dict(cand)
        vid = (item.get("video_id") or "").strip()
        if vid and vid in by_vid:
            _merge_track_into(by_vid[vid], item)
            return
        t_fold = _fold_token(item.get("title") or "")
        a_fold = _fold_token(item.get("artist") or "")
        if not t_fold:
            return
        key = (a_fold, t_fold)
        if key in by_key:
            _merge_track_into(by_key[key], item)
            if vid:
                by_vid[vid] = by_key[key]
            return
        # Secondary match when title matches identically and duration differs <= 6s (or artist contains the other)
        dur = int(item.get("duration_sec") or 0)
        for ex in merged:
            ex_t = _fold_token(ex.get("title") or "")
            ex_a = _fold_token(ex.get("artist") or "")
            ex_dur = int(ex.get("duration_sec") or 0)
            artist_compat = bool(a_fold and ex_a and (a_fold in ex_a or ex_a in a_fold))
            if t_fold == ex_t and (artist_compat or (dur > 0 and ex_dur > 0 and abs(dur - ex_dur) <= 6)):
                _merge_track_into(ex, item)
                if vid:
                    by_vid[vid] = ex
                by_key[key] = ex
                return
        merged.append(item)
        by_key[key] = item
        if vid:
            by_vid[vid] = item

    for cand in raw_items:
        _ingest(cand)

    # Fallback to fast flat ytsearch5 ONLY if < 2 hits
    if len(merged) < 2:
        try:
            yt_hits = await asyncio.wait_for(asyncio.to_thread(_ytsearch_flat_blocking, primary_q, 5), timeout=5.0)
            for cand in yt_hits:
                _ingest(cand)
        except Exception:
            pass

    q_tokens = set(_fold_token(romanized_q or primary_q).split()) | set(_fold_token(primary_q).split())
    want_variant = any(w in primary_q.lower() for w in _VARIANT_WORDS)
    merged.sort(key=lambda tr: _track_score(tr, q_tokens, want_variant), reverse=True)
    cleaned: list[dict] = []
    for tr in merged[:limit]:
        out = {k: v for k, v in tr.items() if not k.startswith("_")}
        if out.get("links"):
            out["links"] = _order_links(out["links"])
        cleaned.append(out)
    return cleaned


# ---------- Keyless Lyrics via LRCLIB ----------


async def fetch_lyrics(title: str, artist: str = "", duration: int = 0) -> dict | None:
    """Fetch plain + synced `.lrc` lyrics from keyless LRCLIB API (~450-900ms)."""
    clean_title = (title or "").strip()
    clean_artist = (artist or "").strip()
    if not clean_title:
        return None
    _, title_rom = normalize_music_query(clean_title)
    _, artist_rom = normalize_music_query(clean_artist)

    candidates: list[tuple[str, str]] = [(clean_title, clean_artist)]
    if title_rom or artist_rom:
        pair = (title_rom or clean_title, artist_rom or clean_artist)
        if pair not in candidates:
            candidates.append(pair)

    timeout = aiohttp.ClientTimeout(total=6, connect=3)
    try:
        async with http_session("https://lrclib.net/api/get", settings.proxy_url, timeout=timeout) as (s, req_proxy):
            # Step 1: exact /api/get
            for t_name, a_name in candidates:
                if not a_name:
                    continue
                try:
                    async with s.get(
                        "https://lrclib.net/api/get",
                        params={"track_name": t_name, "artist_name": a_name},
                        proxy=req_proxy,
                    ) as r:
                        if r.status == 200:
                            data = await r.json(content_type=None)
                            plain = (data.get("plainLyrics") or "").strip()
                            synced = (data.get("syncedLyrics") or "").strip()
                            if plain or synced:
                                return {
                                    "plain": plain,
                                    "synced": synced,
                                    "track": (data.get("trackName") or t_name).strip(),
                                    "artist": (data.get("artistName") or a_name).strip(),
                                    "duration": _parse_duration_sec(data.get("duration")),
                                }
                except Exception:
                    continue

            # Step 2: /api/search fallback with duration matching (±10s)
            search_queries: list[str] = []
            for t_name, a_name in candidates:
                q = f"{a_name} {t_name}".strip()
                if q and q not in search_queries:
                    search_queries.append(q)
            for q in search_queries:
                try:
                    async with s.get("https://lrclib.net/api/search", params={"q": q}, proxy=req_proxy) as r:
                        if r.status != 200:
                            continue
                        rows = await r.json(content_type=None)
                except Exception:
                    continue
                if not isinstance(rows, list):
                    continue
                best: dict | None = None
                best_score = -1.0
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    plain = (row.get("plainLyrics") or "").strip()
                    synced = (row.get("syncedLyrics") or "").strip()
                    if not (plain or synced):
                        continue
                    score = 0.0
                    if synced:
                        score += 2.0
                    if plain:
                        score += 1.0
                    if row.get("instrumental"):
                        score -= 5.0
                    r_dur = _parse_duration_sec(row.get("duration"))
                    if duration and r_dur:
                        diff = abs(r_dur - int(duration))
                        if diff <= 10:
                            score += 4.0
                        elif diff <= 25:
                            score += 1.5
                        else:
                            score -= 2.0
                    t_fold = _fold_token(row.get("trackName") or "")
                    if t_fold and (t_fold == _fold_token(clean_title) or (title_rom and t_fold == _fold_token(title_rom))):
                        score += 3.0
                    if score > best_score:
                        best_score = score
                        best = {
                            "plain": plain,
                            "synced": synced,
                            "track": (row.get("trackName") or clean_title).strip(),
                            "artist": (row.get("artistName") or clean_artist).strip(),
                            "duration": r_dur,
                        }
                if best:
                    return best
    except Exception:
        return None
    return None


# ---------- Fast HTTP Direct Music Link Resolver (0.5-1.5s, Zero Double-Download) ----------


def _extract_meta_tag(page_html: str, prop: str) -> str:
    pattern = rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']'
    m = re.search(pattern, page_html, re.I)
    if not m:
        pattern2 = rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']'
        m = re.search(pattern2, page_html, re.I)
    return html.unescape(m.group(1)).strip() if m else ""


def _parse_spotify_og_artist_year(og_desc: str) -> tuple[str, str]:
    # Typical Spotify og:description: "The Weeknd · Song · 2020" or "Listen to X on Spotify. Artist · Song · 2020"
    desc = (og_desc or "").strip()
    if not desc:
        return "", ""
    cleaned = re.sub(r"^Listen to .+? on Spotify\.\s*", "", desc, flags=re.I)
    parts = [p.strip() for p in re.split(r"\s*[·•|]\s*", cleaned) if p.strip()]
    artist = ""
    year = ""
    for p in parts:
        if re.fullmatch(r"(19|20)\d{2}", p):
            year = p
        elif p.lower() in ("song", "single", "album", "ep", "track", "spotify"):
            continue
        elif not artist:
            artist = p
    return artist, year


async def resolve_music_link(url: str) -> dict | None:
    """Resolve Spotify / Apple Music / Deezer / SoundCloud / YouTube Music link via fast HTTP (zero download/Shazam)."""
    raw = (url or "").strip()
    plat = classify_music_url(raw)
    if not plat or plat == "shazam":
        return None
    timeout = aiohttp.ClientTimeout(total=6, connect=3)
    base_info: dict | None = None

    try:
        async with http_session(raw, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            if plat == "spotify":
                target = raw
                title = artist = year = cover = ""
                try:
                    async with s.get(target, headers={"User-Agent": _BROWSER_UA}, proxy=req_proxy, allow_redirects=True) as r:
                        target = str(r.url)
                        if r.status == 200:
                            page_html = await r.text(errors="ignore")
                            title = _extract_meta_tag(page_html, "og:title")
                            og_desc = _extract_meta_tag(page_html, "og:description")
                            cover = _extract_meta_tag(page_html, "og:image")
                            artist, year = _parse_spotify_og_artist_year(og_desc)
                except Exception:
                    pass
                if not title:
                    try:
                        async with s.get("https://open.spotify.com/oembed", params={"url": target}, proxy=req_proxy) as r:
                            if r.status == 200:
                                data = await r.json(content_type=None)
                                title = (data.get("title") or "").strip()
                                artist = artist or (data.get("author_name") or "").strip()
                                cover = cover or (data.get("thumbnail_url") or "").strip()
                    except Exception:
                        pass
                if title:
                    base_info = {
                        "title": title,
                        "artist": artist,
                        "album": "",
                        "year": year,
                        "cover_url": cover,
                        "shazam_url": target,
                        "source_platform": "Spotify",
                        "links": {"spotify": target},
                    }

            elif plat == "apple_music":
                p = urlparse(raw)
                qs_i = (parse_qs(p.query).get("i") or [""])[0].strip()
                track_id = qs_i if qs_i.isdigit() else ""
                if not track_id:
                    m_id = re.search(r"/(\d{5,15})(?:\?|$|/)", p.path)
                    track_id = m_id.group(1) if m_id else ""
                if track_id:
                    async with s.get("https://itunes.apple.com/lookup", params={"id": track_id}, proxy=req_proxy) as r:
                        if r.status == 200:
                            data = await r.json(content_type=None)
                            for it in data.get("results") or []:
                                if it.get("trackName"):
                                    cover = (it.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
                                    track_url = (it.get("trackViewUrl") or raw).strip()
                                    base_info = {
                                        "title": (it.get("trackName") or "").strip(),
                                        "artist": (it.get("artistName") or "").strip(),
                                        "album": (it.get("collectionName") or "").strip(),
                                        "year": (it.get("releaseDate") or "")[:4],
                                        "genre": (it.get("primaryGenreName") or "").strip(),
                                        "duration_sec": int(round((it.get("trackTimeMillis") or 0) / 1000)),
                                        "preview_url": (it.get("previewUrl") or "").strip(),
                                        "cover_url": cover,
                                        "shazam_url": track_url,
                                        "source_platform": "Apple Music",
                                        "links": {"apple_music": track_url},
                                    }
                                    break

            elif plat == "deezer":
                target = raw
                m_dz = re.search(r"/track/(\d+)", raw)
                dz_id = m_dz.group(1) if m_dz else ""
                if not dz_id and "deezer.page.link" in raw.lower():
                    async with s.get(raw, proxy=req_proxy, allow_redirects=True) as r:
                        target = str(r.url)
                        m_dz = re.search(r"/track/(\d+)", target)
                        dz_id = m_dz.group(1) if m_dz else ""
                if dz_id:
                    async with s.get(f"https://api.deezer.com/track/{dz_id}", proxy=req_proxy) as r:
                        if r.status == 200:
                            it = await r.json(content_type=None)
                            if it.get("title"):
                                album_obj = it.get("album") or {}
                                link = (it.get("link") or target).strip()
                                base_info = {
                                    "title": (it.get("title") or "").strip(),
                                    "artist": ((it.get("artist") or {}).get("name") or "").strip(),
                                    "album": (album_obj.get("title") or "").strip(),
                                    "year": (it.get("release_date") or "")[:4],
                                    "duration_sec": _parse_duration_sec(it.get("duration")),
                                    "preview_url": (it.get("preview") or "").strip(),
                                    "cover_url": album_obj.get("cover_xl") or album_obj.get("cover_big") or "",
                                    "shazam_url": link,
                                    "source_platform": "Deezer",
                                    "links": {"deezer": link},
                                }

            elif plat == "soundcloud":
                async with s.get("https://soundcloud.com/oembed", params={"format": "json", "url": raw}, proxy=req_proxy) as r:
                    if r.status == 200:
                        data = await r.json(content_type=None)
                        raw_title = (data.get("title") or "").strip()
                        author = (data.get("author_name") or "").strip()
                        if author and raw_title.lower().endswith(f" by {author.lower()}"):
                            raw_title = raw_title[: -(len(author) + 4)].strip()
                        if raw_title:
                            base_info = {
                                "title": raw_title,
                                "artist": author,
                                "album": "",
                                "year": "",
                                "cover_url": (data.get("thumbnail_url") or "").strip(),
                                "source_url": raw,
                                "shazam_url": raw,
                                "source_platform": "SoundCloud",
                                "links": {"soundcloud": raw},
                            }

            elif plat == "youtube_music":
                vid = _extract_yt_video_id(raw)
                watch_url = f"https://music.youtube.com/watch?v={vid}" if vid else raw
                async with s.get("https://www.youtube.com/oembed", params={"format": "json", "url": f"https://www.youtube.com/watch?v={vid}" if vid else raw}, proxy=req_proxy) as r:
                    if r.status == 200:
                        data = await r.json(content_type=None)
                        title = (data.get("title") or "").strip()
                        author = re.sub(r"\s*-\s*Topic$", "", (data.get("author_name") or "").strip(), flags=re.I)
                        if title:
                            base_info = {
                                "title": title,
                                "artist": author,
                                "album": "",
                                "year": "",
                                "cover_url": (data.get("thumbnail_url") or "").strip(),
                                "video_id": vid,
                                "source_url": watch_url,
                                "shazam_url": watch_url,
                                "source_platform": "YouTube Music",
                                "links": {"youtube_music": watch_url},
                            }
    except Exception:
        pass

    if not base_info:
        return None

    # Enrich via fast multi-source search to attach YTM video_id, cover, preview & cross-platform links
    search_q = f"{base_info.get('artist', '')} {base_info.get('title', '')}".strip()
    if len(search_q) >= 2:
        try:
            hits = await asyncio.wait_for(search_tracks(search_q, limit=5), timeout=3.8)
            if hits:
                top = hits[0]
                if base_info.get("video_id"):
                    orig_vid = base_info["video_id"]
                    orig_src = base_info.get("source_url")
                    _merge_track_into(base_info, top)
                    base_info["video_id"] = orig_vid
                    if orig_src:
                        base_info["source_url"] = orig_src
                elif plat == "soundcloud":
                    orig_src = base_info.get("source_url")
                    _merge_track_into(base_info, top)
                    if orig_src:
                        base_info["source_url"] = orig_src
                else:
                    _merge_track_into(base_info, top)
        except Exception:
            pass
    if base_info.get("links"):
        base_info["links"] = _order_links(base_info["links"])
    return base_info


# ---------- Legacy Helpers Kept for Optional Deep Scrape & Backward Compatibility ----------


def _ddgs_find_url_blocking(query: str, target_platform: str, limit: int = 6) -> tuple[str, str]:
    """Search the open web via keyless ddgs (bing/duckduckgo) for a verified track URL on `target_platform`."""
    hint_map = {
        "soundcloud": "soundcloud",
        "apple_music": "music.apple.com",
        "spotify": "spotify",
    }
    hint = hint_map.get(target_platform, "")
    if not hint:
        return "", ""
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS

    proxy = settings.proxy_url or None
    q = f"{query} {hint}".strip()
    for eff_proxy in ((proxy, None) if proxy else (None,)):
        for backend in ("bing", "duckduckgo"):
            try:
                with DDGS(proxy=eff_proxy, timeout=8) as d:
                    try:
                        rows = list(d.text(q, max_results=limit, backend=backend))
                    except TypeError:
                        rows = list(d.text(q, max_results=limit))
                for r in rows or []:
                    href = (r.get("href") or "").strip()
                    if classify_music_url(href) == target_platform:
                        return href, (r.get("title") or "").strip()
            except Exception:
                continue
    return "", ""


def _scsearch_first_blocking(query: str) -> dict | None:
    """Resolve top SoundCloud public track URL & metadata via yt-dlp `scsearch1:`."""
    import yt_dlp

    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
        "socket_timeout": 7,
        "retries": 1,
    }
    if settings.proxy_url:
        opts["proxy"] = settings.proxy_url
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            res = ydl.extract_info(f"scsearch1:{query}", download=False)
        entries = (res or {}).get("entries") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            url = (entry.get("webpage_url") or entry.get("url") or "").strip()
            if classify_music_url(url) == "soundcloud":
                return {
                    "url": url,
                    "title": (entry.get("title") or "").strip(),
                    "artist": (entry.get("uploader") or entry.get("artist") or "").strip(),
                    "cover_url": (entry.get("thumbnail") or "").strip(),
                }
    except Exception:
        return None
    return None


async def discover_platform_links(
    query: str,
    existing: dict[str, str] | None = None,
    timeout: float = 3.0,
    *,
    fast_only: bool = True,
) -> dict[str, str]:
    """Query free music APIs concurrently (fast_only skips slow ddgs/scsearch scraping)."""
    term = (query or "").strip()
    found: dict[str, str] = {}
    for k, v in (existing or {}).items():
        if v and k in PLATFORM_META:
            found[k] = v.strip()
    if len(term) < 2:
        return _order_links(found)
    _, rom = normalize_music_query(term)
    api_term = rom or term

    async def _find_apple() -> tuple[str, str]:
        it = await _search_itunes(api_term)
        if it:
            am = (it.get("links") or {}).get("apple_music") or ""
            if am:
                return "apple_music", am
        if not fast_only:
            url, _ = await asyncio.to_thread(_ddgs_find_url_blocking, term, "apple_music")
            return "apple_music", url
        return "apple_music", ""

    async def _find_deezer() -> tuple[str, str]:
        dz = await _search_deezer(api_term)
        if dz:
            dlink = (dz.get("links") or {}).get("deezer") or ""
            if dlink:
                return "deezer", dlink
        return "deezer", ""

    async def _find_ytm() -> tuple[str, str]:
        hits = await _search_ytmusic(term, limit=2)
        if hits and hits[0].get("source_url"):
            return "youtube_music", hits[0]["source_url"]
        return "youtube_music", ""

    async def _find_sc_ddgs() -> tuple[str, str]:
        url, _ = await asyncio.to_thread(_ddgs_find_url_blocking, term, "soundcloud")
        return "soundcloud", url

    async def _find_sc_yt() -> tuple[str, str]:
        sc = await asyncio.to_thread(_scsearch_first_blocking, term)
        return ("soundcloud", sc["url"]) if sc and sc.get("url") else ("soundcloud", "")

    async def _find_spotify() -> tuple[str, str]:
        url, _ = await asyncio.to_thread(_ddgs_find_url_blocking, term, "spotify")
        return "spotify", url

    tasks: list[asyncio.Task] = []
    if "apple_music" not in found:
        tasks.append(asyncio.create_task(_find_apple()))
    if "deezer" not in found:
        tasks.append(asyncio.create_task(_find_deezer()))
    if "youtube_music" not in found:
        tasks.append(asyncio.create_task(_find_ytm()))
    if not fast_only:
        if "soundcloud" not in found:
            tasks.append(asyncio.create_task(_find_sc_ddgs()))
            tasks.append(asyncio.create_task(_find_sc_yt()))
        if "spotify" not in found:
            tasks.append(asyncio.create_task(_find_spotify()))

    if tasks:
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for t in done:
            try:
                k, url = t.result()
                if url and k not in found:
                    found[k] = url
            except Exception:
                continue
    return _order_links(found)


async def enrich_links(info: dict, timeout: float = 3.0, *, fast_only: bool = True) -> dict:
    """Return a copy of track `info` enriched with fast API links (no 11s ddgs stall by default)."""
    out = dict(info)
    existing: dict[str, str] = dict(out.get("links") or {})
    sh_url = (out.get("shazam_url") or "").strip()
    if sh_url:
        k = classify_music_url(sh_url)
        if k and k not in existing:
            existing[k] = sh_url
    query = f"{out.get('artist', '')} {out.get('title', '')}".strip()
    try:
        links = await discover_platform_links(query, existing, timeout=timeout, fast_only=fast_only)
    except Exception:
        links = _order_links(existing)
    if links:
        out["links"] = links
    return out


async def search_by_text(query: str) -> dict | None:
    """Top-hit wrapper around `search_tracks()` kept for backward compatibility."""
    hits = await search_tracks(query, limit=6)
    return hits[0] if hits else None


_DEFAULT_SEARCH_BY_TEXT = search_by_text

_PLAYER_CHROME_LINE_RE = re.compile(
    r"^\s*(?:playing\s+from|now\s+playing|up\s+next|lyrics|queue|shuffle|repeat|"
    r"spotify|apple\s*music|soundcloud|deezer|shazam|youtube\s*music|"
    r"suggested\s+for\s+you|similar\s+songs|recommended)\b",
    re.I,
)
_PLAYER_CHROME_RE = re.compile(
    r"\b(?:spotify|apple\s*music|soundcloud|deezer|shazam|youtube\s*music|playing\s+from|"
    r"now\s+playing|up\s+next|lyrics|queue|shuffle|repeat|subscribe|follow|share|like|"
    r"library|search|home|premium|wifi|wi-fi|lte|5g|4g|3g)\b",
    re.I,
)


def extract_song_query_from_image(image_path: Path) -> str:
    """Extract a clean song/artist search query from a screenshot via hybrid OCR, stripping player chrome."""
    from modules.converter.service import ocr_image_to_text

    raw = ocr_image_to_text(image_path)
    lines: list[str] = []
    for ln in raw.splitlines():
        if _PLAYER_CHROME_LINE_RE.match(ln):
            continue
        clean = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "", ln)
        clean = re.sub(r"\b\d{1,3}\s*%", "", clean)
        clean = _PLAYER_CHROME_RE.sub("", clean)
        clean = re.sub(r"[<>«»|•·©®™]+", " ", clean)
        clean = re.sub(r"\s+", " ", clean).strip(" -–—:;,./\\")
        if len(clean) >= 2 and not re.fullmatch(r"[\d\s.%/:+\-]+", clean):
            lines.append(clean)
        if len(lines) >= 2:
            break
    return " ".join(lines)[:120].strip()


# ---------- Remix & AI Audio Discovery + Local FFmpeg Engines ----------

REMIX_PRESETS: dict[str, tuple[str, str]] = {
    "slowed": (
        "Slowed + Reverb (ریمیکس آرام و فضایی)",
        "asetrate=44100*0.86,aresample=44100,aecho=0.8:0.86:55:0.38,dynaudnorm=f=150:g=11:p=0.92",
    ),
    "nightcore": (
        "Nightcore (ریمیکس تند و پرانرژی)",
        "asetrate=44100*1.18,aresample=44100,treble=g=2.5,dynaudnorm=f=150:g=11:p=0.92",
    ),
    "club_bass": (
        "Club Bass Boost (ریمیکس بیس‌دار)",
        "bass=g=8:f=75:w=0.6,acompressor=threshold=-16dB:ratio=3,dynaudnorm=f=150:g=11:p=0.92",
    ),
}

AI_AUDIO_PRESETS: dict[str, tuple[str, str]] = {
    "karaoke": (
        "کاهش صدای خوانندهٔ وسط ضبط (ممکن است کامل حذف نشود)",
        "stereotools=mlev=0.05:slev=1.18,highpass=f=45,dynaudnorm=f=150:g=11:p=0.92",
    ),
    "voice_shift": (
        "تغییر زیر و بمی صدا",
        "asetrate=44100*1.12,aresample=44100,atempo=0.892,equalizer=f=3200:width_type=q:width=1.4:g=3,dynaudnorm=f=150:g=11:p=0.92",
    ),
    "spatial_8d": (
        "چرخش صدا بین دو گوش (با هدفون)",
        "apulsator=hz=0.14:amount=0.85,aecho=0.8:0.82:35:0.25,dynaudnorm=f=150:g=11:p=0.92",
    ),
    "lofi": (
        "صدای گرم و آرام Lo-Fi",
        "lowpass=f=3600,highpass=f=120,aecho=0.7:0.75:45:0.2,dynaudnorm=f=150:g=11:p=0.92",
    ),
}


def _ytsearch_track_blocking(query: str, *, mode: str = "remix") -> dict | None:
    """Search real SoundCloud or YouTube public tracks for Remix / AI Cover with verified source URL."""
    import yt_dlp

    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
        "socket_timeout": 8,
        "retries": 1,
    }
    if settings.proxy_url:
        opts["proxy"] = settings.proxy_url
    prefixes = ("scsearch3:", "ytsearch3:") if mode == "remix" else ("ytsearch3:", "scsearch3:")
    for pref in prefixes:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                res = ydl.extract_info(f"{pref}{query}", download=False)
            entries = (res or {}).get("entries") or []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                url = (entry.get("webpage_url") or entry.get("url") or "").strip()
                title = (entry.get("title") or "").strip()
                dur = float(entry.get("duration") or 0)
                if not url.startswith(("http://", "https://")) or not title:
                    continue
                if dur and dur > 900:
                    continue
                plat = classify_music_url(url)
                links = {plat: url} if plat else {}
                vid = _extract_yt_video_id(url)
                return {
                    "title": title,
                    "artist": (entry.get("uploader") or entry.get("channel") or entry.get("artist") or "").strip(),
                    "album": "",
                    "year": str(entry.get("release_year") or (entry.get("upload_date") or "")[:4]),
                    "duration_sec": int(round(dur)) if dur else 0,
                    "cover_url": (entry.get("thumbnail") or "").strip(),
                    "video_id": vid,
                    "shazam_url": url,
                    "source_url": url,
                    "source_platform": "SoundCloud" if "soundcloud.com" in url.lower() else ("YouTube" if "youtu" in url.lower() else "Web"),
                    "links": links,
                    "mode": mode,
                }
        except Exception:
            continue
    return None


async def search_variant(query: str, mode: str = "remix") -> dict | None:
    """Find a genuine online Remix or AI Cover/Version with real source URL & metadata."""
    clean = (query or "").strip()
    if len(clean) < 2:
        return None
    suffix = "remix" if mode == "remix" else "AI cover"
    search_term = clean if suffix.lower() in clean.lower() else f"{clean} {suffix}"
    found = await asyncio.to_thread(_ytsearch_track_blocking, search_term, mode=mode)
    if found:
        return found
    if mode == "remix":
        it = await _search_itunes(search_term)
        if it and it.get("title"):
            it["mode"] = "remix"
            it["source_url"] = (it.get("links") or {}).get("apple_music") or it.get("shazam_url") or ""
            it["source_platform"] = "Apple Music"
            return it
    return None


async def transform_audio_local(src: Path, outdir: Path, preset_key: str, *, mode: str = "remix") -> tuple[Path, str]:
    """Apply real local audio filters (no neural model) and return (mp3_path, label)."""
    table = REMIX_PRESETS if mode == "remix" else AI_AUDIO_PRESETS
    if preset_key not in table:
        raise ValueError(f"unsupported_audio_effect:{preset_key}")
    label, af_chain = table[preset_key]
    outdir.mkdir(parents=True, exist_ok=True)
    output_kind = "remix" if mode == "remix" else "effects"
    out = outdir / f"{src.stem}_{output_kind}_{preset_key}.mp3"
    args = [
        tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
        "-threads", str(settings.ffmpeg_threads),
        "-i", str(src), "-vn",
        "-af", af_chain,
        "-ar", "44100", "-ac", "2",
        "-codec:a", "libmp3lame", "-b:a", "192k",
        str(out),
    ]
    await run_cmd(args, timeout=180)
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("empty audio output")
    return out, label


def ordered_track_links(info: dict) -> tuple[dict[str, str], str]:
    """Return `(ordered_platform_links, fallback_source_url)` purely as structured data (UI-agnostic)."""
    links: dict[str, str] = {}
    for k, u in (info.get("links") or {}).items():
        if u and k in PLATFORM_META:
            links[k] = u
    sh_url = (info.get("source_url") or info.get("shazam_url") or "").strip()
    if sh_url:
        k = classify_music_url(sh_url)
        if k and k not in links:
            links[k] = sh_url
    return _order_links(links), sh_url


def format_info(info: dict, *, badge: str = "") -> str:
    """Format recognized/found track metadata into clean plain text (100% UI-agnostic, zero HTML)."""
    mode = info.get("mode") or ""
    header_badge = badge or (
        "🎛 ریمیکس پیدا‌شده" if mode == "remix"
        else ("🤖 نسخه هوش مصنوعی" if mode == "ai" else "🎵 آهنگ شناسایی‌شده")
    )
    title_str = str(info.get("title") or "")
    artist_str = str(info.get("artist") or "نامشخص")

    meta_lines = [
        f"◈ عنوان: {title_str}",
        f"◉ خواننده / سازنده: {artist_str}",
    ]
    if info.get("album"):
        meta_lines.append(f"○ آلبوم: {info['album']}")
    if info.get("year"):
        meta_lines.append(f"○ سال انتشار: {info['year']}")
    if info.get("duration_sec"):
        meta_lines.append(f"○ مدت زمان: {format_duration(info['duration_sec'])}")
    if info.get("genre"):
        meta_lines.append(f"○ سبک: {info['genre']}")
    if info.get("match_note"):
        meta_lines.append(f"○ روش تشخیص: {info['match_note']}")

    ordered, sh_url = ordered_track_links(info)
    source_lines: list[str] = []
    if ordered:
        link_chips = [f"{PLATFORM_META[key][0]} {PLATFORM_META[key][1]} ({raw_url})" for key, raw_url in ordered.items()]
        source_lines.append("🔗 منبع و لینک‌ها: " + " | ".join(link_chips))
    elif sh_url:
        plat_name = info.get("source_platform") or ("Shazam" if "shazam.com" in sh_url.lower() else "لینک منبع")
        source_lines.append(f"🔗 منبع: {plat_name} ({sh_url})")
    else:
        source_lines.append("🔗 منبع: جست‌وجوی آزاد وب")

    return f"{header_badge}\n\n" + "\n".join(meta_lines + [""] + source_lines)

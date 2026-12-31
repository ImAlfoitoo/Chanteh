"""Music finder: Shazam audio recognition + web-wide multi-source discovery (SoundCloud, Apple Music, Spotify, Deezer)."""
from __future__ import annotations

import asyncio
import html
import re
from pathlib import Path
from urllib.parse import urlparse

import aiohttp

from core.config import settings, tool
from utils.http import build_connector, http_session, is_socks_proxy
from utils.proc import run_cmd

NAME = "music_finder"

# Strict display priority requested by owner: SoundCloud -> Apple Music -> Spotify first, then others
PLATFORM_PRIORITY: tuple[str, ...] = ("soundcloud", "apple_music", "spotify", "shazam", "deezer")
PLATFORM_META: dict[str, tuple[str, str]] = {
    "soundcloud": ("🟠", "SoundCloud"),
    "apple_music": ("🍎", "Apple Music"),
    "spotify": ("🟢", "Spotify"),
    "shazam": ("🔵", "Shazam"),
    "deezer": ("🟣", "Deezer"),
}
_SC_NON_TRACK_SEGMENTS = {
    "tags", "discover", "search", "stream", "charts", "people", "upload",
    "terms-of-use", "pages", "jobs", "imprint", "popular", "stations", "you",
}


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
        # Prefer direct track URLs: soundcloud.com/<artist>/<track> (exclude generic hub/tag pages)
        if len(parts) >= 2 and parts[0].lower() not in _SC_NON_TRACK_SEGMENTS and parts[1].lower() != "sets":
            return "soundcloud"
        return None
    if host == "music.apple.com":
        return "apple_music" if parts else None
    if host == "open.spotify.com":
        if len(parts) >= 2 and parts[0].lower() in ("track", "intl-fa", "intl-en", "intl-de", "intl-fr", "intl-es"):
            if "track" in [s.lower() for s in parts[:2]]:
                return "spotify"
        return None
    if host == "shazam.com":
        return "shazam" if parts else None
    if host == "deezer.com":
        return "deezer" if parts else None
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
    if not wav.exists() or wav.stat().st_size <= 44:  # 44 bytes = empty WAV header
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
    """Instantiate Shazam with a SOCKS-capable HTTPClient when proxy_url uses socks*."""
    from shazamio import Shazam

    if is_socks_proxy(proxy_url):
        try:
            from aiohttp_retry import RetryClient
            from shazamio.client import HTTPClient

            class _SocksHTTPClient(HTTPClient):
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
                        session = aiohttp.ClientSession(connector=build_connector(proxy_url))
                        self._retry_client = RetryClient(
                            client_session=session,
                            retry_options=self.retry_options,
                            raise_for_status=False,
                            trace_configs=[self.trace_config],
                        )
                        self._loop = loop
                    return self._retry_client

            return Shazam(http_client=_SocksHTTPClient()), None
        except TypeError:
            # Fallback for unit-test FakeShazam() mocks that take no args
            return Shazam(), proxy_url or None
    return Shazam(), proxy_url or None


async def _lyrics_whisper_fallback(src: Path, workdir: Path) -> dict | None:
    """SongRec-inspired hybrid fallback: extract sung lyrics via local offline Whisper and match online metadata."""
    try:
        from modules.voice_to_text import service as vt_s

        if vt_s._find_local_whisper_snapshot(settings.whisper_model) is None:
            return None
        clip = await extract_sample(src, workdir, seconds=16, start=0, filename="lyrics_clip.wav", mode="clean")
        text, _ = await vt_s.transcribe(clip, workdir / "lyr_vt", language=None)
        words = [w for w in re.findall(r"[\w\u0600-\u06FF']+", text or "") if len(w) >= 2]
        if len(words) < 4:
            return None
        snippet = " ".join(words[:10])
        found = await search_by_text(snippet)
        if found and found.get("title") and found.get("artist"):
            found["match_note"] = "تشخیص از متن خوانده‌شده (Lyrics Match)"
            return found
    except Exception:
        return None
    return None


async def recognize(src: Path, workdir: Path) -> dict | None:
    """Multi-stage robust music recognition (peak window + noise suppression + voiceover reduction + remix speed recovery + lyrics fallback)."""
    wav = await extract_sample(src, workdir, seconds=12, start=0, filename="sample.wav")
    shazam, req_proxy = _create_shazam(settings.proxy_url)
    async with shazam as client:
        # Pass 1: clean direct start window
        raw = await asyncio.wait_for(client.recognize(str(wav), proxy=req_proxy), timeout=25)
        info = parse_track(raw)
        if info:
            return info

        # Pass 2: energy-guided musical peak window + mid/late offsets (skips silent intros or talking)
        peak_sec = await _find_peak_offset(src, workdir, window_sec=12)
        offsets: list[int] = []
        if peak_sec >= 4:
            offsets.append(peak_sec)
        for off in (20, 50):
            if all(abs(off - existing) >= 6 for existing in offsets):
                offsets.append(off)
        for idx, offset in enumerate(offsets, 1):
            try:
                wav_alt = await extract_sample(src, workdir, seconds=12, start=offset, filename=f"sample_off_{idx}.wav")
            except Exception:
                continue
            raw_alt = await asyncio.wait_for(client.recognize(str(wav_alt), proxy=req_proxy), timeout=25)
            info = parse_track(raw_alt)
            if info:
                return info

        # Pass 2.5: ultra-light neural GTCRN (0.51 MB, <40 MB RAM) noise removal for noisy cafe/street voice clips
        base_off = peak_sec if peak_sec >= 4 else 0
        try:
            from modules.noise_cancelling import service as nc_service

            wav16 = workdir / "sample_16k.wav"
            wav16_clean = workdir / "sample_16k_gtcrn.wav"
            wav44_clean = workdir / "sample_gtcrn_44k.wav"
            args16 = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(getattr(settings, "ffmpeg_threads", 2))]
            if base_off > 0:
                args16 += ["-ss", str(base_off)]
            args16 += ["-i", str(src), "-t", "12", "-ac", "1", "-ar", "16000", "-vn", str(wav16)]
            await run_cmd(args16, timeout=45)
            if wav16.exists() and wav16.stat().st_size > 44:
                denoised_ok = await asyncio.to_thread(nc_service.denoise_wav_gtcrn_fast, wav16, wav16_clean)
                if denoised_ok and wav16_clean.exists() and wav16_clean.stat().st_size > 44:
                    await run_cmd(
                        [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(getattr(settings, "ffmpeg_threads", 2)), "-i", str(wav16_clean), "-ac", "1", "-ar", "44100", str(wav44_clean)],
                        timeout=30,
                    )
                    if wav44_clean.exists() and wav44_clean.stat().st_size > 44:
                        raw_g = await asyncio.wait_for(client.recognize(str(wav44_clean), proxy=req_proxy), timeout=25)
                        info = parse_track(raw_g)
                        if info:
                            info["match_note"] = "تشخیص پس از حذف نویز عصبی (GTCRN)"
                            return info
        except Exception:
            pass

        # Pass 3: spectral noise suppression + bandpass + loudness normalization (rescues noisy mic/club/wind clips)
        for mode_name, fname, note in (
            ("clean", "sample_clean.wav", "تشخیص پس از حذف نویز صوتی"),
            ("music_focus", "sample_music_focus.wav", "تشخیص با کاهش صدای گوینده روی ویدیو"),
            ("speed_up", "sample_speedup.wav", "تشخیص با جبران سرعت (Slowed / Remix)"),
            ("slow_down", "sample_slowdown.wav", "تشخیص با جبران سرعت (Sped-up / Nightcore)"),
        ):
            try:
                wav_p = await extract_sample(src, workdir, seconds=12, start=base_off, filename=fname, mode=mode_name)
                raw_p = await asyncio.wait_for(client.recognize(str(wav_p), proxy=req_proxy), timeout=25)
                info = parse_track(raw_p)
                if info:
                    info["match_note"] = note
                    return info
            except Exception:
                continue

    # Pass 4: optional Chromaprint / AcoustID open-source fingerprint fallback (if fpcalc is installed on VPS)
    cp_info = await _chromaprint_fallback(src)
    if cp_info:
        return cp_info

    # Pass 5: offline Whisper lyrics match fallback (when acoustic fingerprint is heavily distorted)
    return await _lyrics_whisper_fallback(src, workdir)


async def _chromaprint_fallback(src: Path) -> dict | None:
    """Optional zero-cost Chromaprint (`fpcalc`) + AcoustID public lookup when `fpcalc` is installed on the server."""
    import os
    from core.config import detect_optional_tool

    fpcalc = detect_optional_tool("fpcalc")
    api_key = os.getenv("ACOUSTID_API_KEY", "").strip()
    if not fpcalc or not api_key:
        return None
    try:
        _, out, _ = await run_cmd([fpcalc, "-json", str(src)], timeout=30)
        import json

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
                        info["match_note"] = "تشخیص با اثرانگشت صوتی Chromaprint"
                        return info
                    return {
                        "title": title,
                        "artist": artists,
                        "album": album,
                        "year": "",
                        "cover_url": "",
                        "shazam_url": "",
                        "match_note": "تشخیص با اثرانگشت صوتی Chromaprint",
                    }
    except Exception:
        return None
    return None


def _prepare_cover_images_blocking(cover_path: Path, outdir: Path) -> tuple[bytes | None, Path | None]:
    """Normalize cover art into (id3_jpeg_bytes <= 600px, tg_thumb_path <= 320px & < 200KB)."""
    from PIL import Image, ImageOps
    import io

    if not cover_path or not cover_path.is_file():
        return None, None
    try:
        with Image.open(cover_path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            # Embedded ID3 APIC cover (max 600x600 crisp JPEG)
            id3_im = im.copy()
            id3_im.thumbnail((600, 600), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            id3_im.save(buf, "JPEG", quality=88, optimize=True)
            id3_bytes = buf.getvalue()

            # Telegram Bot API audio thumbnail (must be JPEG <= 320x320 and <= 200 KB)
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
    cover_bytes: bytes | None = None,
) -> Path:
    """Write real ID3v2.3 metadata (TIT2, TPE1, TALB, TDRC) and embedded Front Cover (APIC) into an MP3 file."""
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TDRC, TIT2, TPE1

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

    # Rename nicely to "<Artist> - <Title>.mp3" when metadata is available
    meta = info or {}
    title = (meta.get("title") or "").strip()
    artist = (meta.get("artist") or "").strip()
    album = (meta.get("album") or "").strip()
    year = (meta.get("year") or "").strip()
    if title:
        raw_name = f"{artist} - {title}" if artist else title
        clean_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", raw_name).strip(" ._-")[:90]
        if clean_name:
            named = workdir / f"{clean_name}.mp3"
            if named.resolve() != target_mp3.resolve():
                try:
                    import shutil

                    await asyncio.to_thread(shutil.copy2, target_mp3, named)
                    target_mp3 = named
                except Exception:
                    pass

    if cover_path is None and meta.get("cover_url"):
        cover_path = await fetch_cover(meta["cover_url"], workdir)

    id3_bytes, tg_thumb = await asyncio.to_thread(_prepare_cover_images_blocking, cover_path, workdir) if cover_path else (None, None)

    if any((title, artist, album, year, id3_bytes)):
        try:
            await asyncio.to_thread(
                _embed_id3_blocking,
                target_mp3,
                title=title,
                artist=artist,
                album=album,
                year=year,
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
        timeout = aiohttp.ClientTimeout(total=15, connect=8)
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


async def _search_itunes(term: str) -> dict | None:
    """Query Apple's keyless iTunes Search API (returns verified Apple Music URL + cover art)."""
    endpoint = "https://itunes.apple.com/search"
    timeout = aiohttp.ClientTimeout(total=8, connect=4)
    try:
        async with http_session(endpoint, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            async with s.get(endpoint, params={"term": term, "media": "music", "limit": "5"}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
    except Exception:
        return None
    items = data.get("results") or []
    if not items:
        return None
    # Prefer original track over Remix / Karaoke / Instrumental unless user asked for it
    low_term = term.lower()
    want_variant = any(w in low_term for w in ("remix", "karaoke", "instrumental", "live", "cover"))
    it = items[0]
    if not want_variant:
        for cand in items:
            t = (cand.get("trackName") or "").lower()
            if not any(w in t for w in ("remix", "karaoke", "instrumental")):
                it = cand
                break
    cover = (it.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
    release = (it.get("releaseDate") or "")[:4]
    track_url = (it.get("trackViewUrl") or "").strip()
    links = {"apple_music": track_url} if classify_music_url(track_url) == "apple_music" else {}
    out: dict = {
        "title": (it.get("trackName") or "").strip(),
        "artist": (it.get("artistName") or "").strip(),
        "album": (it.get("collectionName") or "").strip(),
        "year": release,
        "cover_url": cover,
        "shazam_url": track_url,
    }
    if links:
        out["links"] = links
    return out


async def _search_deezer(term: str) -> dict | None:
    """Fallback song metadata search via keyless Deezer public API (strong regional/Persian coverage)."""
    endpoint = "https://api.deezer.com/search/track"
    timeout = aiohttp.ClientTimeout(total=9, connect=5)
    try:
        async with http_session(endpoint, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            async with s.get(endpoint, params={"q": term, "limit": "1"}, proxy=req_proxy) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
    except Exception:
        return None
    items = data.get("data") or []
    if not items:
        return None
    it = items[0]
    artist = (it.get("artist") or {}).get("name") or ""
    album_obj = it.get("album") or {}
    cover = album_obj.get("cover_xl") or album_obj.get("cover_big") or album_obj.get("cover_medium") or ""
    link = (it.get("link") or "").strip()
    out: dict = {
        "title": (it.get("title") or "").strip(),
        "artist": artist.strip(),
        "album": (album_obj.get("title") or "").strip(),
        "year": "",
        "cover_url": cover,
        "shazam_url": link,
    }
    if classify_music_url(link) == "deezer":
        out["links"] = {"deezer": link}
    return out


def _ddgs_find_url_blocking(query: str, target_platform: str, limit: int = 6) -> tuple[str, str]:
    """Search the open web via keyless ddgs (bing/duckduckgo) for a verified track URL on `target_platform`.

    Returns `(url, title)` or `("", "")`.
    """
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
    timeout: float = 7.0,
) -> dict[str, str]:
    """Query multiple free web sources concurrently and keep every link that completes within `timeout`."""
    term = (query or "").strip()
    found: dict[str, str] = {}
    for k, v in (existing or {}).items():
        if v and k in PLATFORM_META:
            found[k] = v.strip()
    if len(term) < 2:
        return _order_links(found)

    async def _find_sc_ddgs() -> tuple[str, str]:
        url, _ = await asyncio.to_thread(_ddgs_find_url_blocking, term, "soundcloud")
        return "soundcloud", url

    async def _find_sc_yt() -> tuple[str, str]:
        sc = await asyncio.to_thread(_scsearch_first_blocking, term)
        return ("soundcloud", sc["url"]) if sc and sc.get("url") else ("soundcloud", "")

    async def _find_apple() -> tuple[str, str]:
        it = await _search_itunes(term)
        if it:
            am = (it.get("links") or {}).get("apple_music") or ""
            if am:
                return "apple_music", am
        url, _ = await asyncio.to_thread(_ddgs_find_url_blocking, term, "apple_music")
        return "apple_music", url

    async def _find_spotify() -> tuple[str, str]:
        url, _ = await asyncio.to_thread(_ddgs_find_url_blocking, term, "spotify")
        return "spotify", url

    async def _find_deezer() -> tuple[str, str]:
        dz = await _search_deezer(term)
        if dz:
            dlink = (dz.get("links") or {}).get("deezer") or ""
            if dlink:
                return "deezer", dlink
        return "deezer", ""

    tasks: list[asyncio.Task] = []
    if "soundcloud" not in found:
        tasks.append(asyncio.create_task(_find_sc_ddgs()))
        tasks.append(asyncio.create_task(_find_sc_yt()))
    if "apple_music" not in found:
        tasks.append(asyncio.create_task(_find_apple()))
    if "spotify" not in found:
        tasks.append(asyncio.create_task(_find_spotify()))
    if "deezer" not in found:
        tasks.append(asyncio.create_task(_find_deezer()))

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


async def enrich_links(info: dict, timeout: float = 11.0) -> dict:
    """Return a copy of track `info` enriched with web-wide platform links (SoundCloud -> Apple Music -> Spotify)."""
    out = dict(info)
    existing: dict[str, str] = dict(out.get("links") or {})
    sh_url = (out.get("shazam_url") or "").strip()
    if sh_url:
        k = classify_music_url(sh_url)
        if k and k not in existing:
            existing[k] = sh_url
    query = f"{out.get('artist', '')} {out.get('title', '')}".strip()
    try:
        links = await discover_platform_links(query, existing, timeout=timeout)
    except Exception:
        links = _order_links(existing)
    if links:
        out["links"] = links
    return out


async def search_by_text(query: str) -> dict | None:
    """Web-wide music search combining iTunes (Apple Music), Deezer, and SoundCloud/open-web fallback."""
    term = (query or "").strip()
    if len(term) < 2:
        return None
    it_task = asyncio.create_task(_search_itunes(term))
    dz_task = asyncio.create_task(_search_deezer(term))
    it, dz = await asyncio.gather(it_task, dz_task, return_exceptions=True)
    it = it if isinstance(it, dict) else None
    dz = dz if isinstance(dz, dict) else None

    if it and it.get("title"):
        links = dict(it.get("links") or {})
        if dz and (dz.get("links") or {}).get("deezer"):
            links["deezer"] = dz["links"]["deezer"]
        if links:
            it["links"] = _order_links(links)
        return it
    if dz and dz.get("title"):
        return dz

    # Web-wide fallback (catches SoundCloud-only, remix, and indie Persian tracks)
    sc = await asyncio.to_thread(_scsearch_first_blocking, term)
    if sc and sc.get("title"):
        return {
            "title": sc["title"],
            "artist": sc.get("artist") or "",
            "album": "",
            "year": "",
            "cover_url": sc.get("cover_url") or "",
            "shazam_url": sc["url"],
            "links": {"soundcloud": sc["url"]},
        }
    for plat in ("soundcloud", "spotify", "apple_music"):
        url, page_title = await asyncio.to_thread(_ddgs_find_url_blocking, term, plat)
        if url:
            clean_title = re.sub(r"\s*[-|•·]\s*(SoundCloud|Spotify|Apple Music).*$", "", page_title, flags=re.I).strip()
            return {
                "title": clean_title or term,
                "artist": "",
                "album": "",
                "year": "",
                "cover_url": "",
                "shazam_url": url,
                "links": {plat: url},
            }
    return None


def extract_song_query_from_image(image_path: Path) -> str:
    """Extract a clean song/artist search query from a screenshot or cover image via Tesseract OCR."""
    from modules.converter.service import ocr_image_to_text

    raw = ocr_image_to_text(image_path)
    lines: list[str] = []
    for ln in raw.splitlines():
        clean = re.sub(r"\b\d{1,2}:\d{2}\b", "", ln).strip(" -–—|•·:;")
        if len(clean) >= 2 and not re.fullmatch(r"[\d\s.%/:]+", clean):
            lines.append(clean)
        if len(lines) >= 2:
            break
    return " ".join(lines)[:120].strip()


# ---------- Remix & AI Audio (گوش مصنوعی / هوش مصنوعی) Discovery + Local FFmpeg Engines ----------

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
                if dur and dur > 900:  # skip >15m mixes/streams
                    continue
                plat = classify_music_url(url)
                links = {plat: url} if plat else {}
                return {
                    "title": title,
                    "artist": (entry.get("uploader") or entry.get("channel") or entry.get("artist") or "").strip(),
                    "album": "",
                    "year": str(entry.get("release_year") or (entry.get("upload_date") or "")[:4]),
                    "cover_url": (entry.get("thumbnail") or "").strip(),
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
    # Secondary free metadata search via iTunes / Deezer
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

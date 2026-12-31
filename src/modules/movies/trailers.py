"""Free, keyless multi-source official trailer resolver & Telegram MP4 normalizer.

Connected official trailer sources (100% free & keyless — zero cookies, zero paid APIs):
  1. Cinemeta / IMDb trailer metadata (`v3-cinemeta.strem.io`)
  2. IMDb JSON-LD official trailer video (`www.imdb.com/title/tt.../`)
  3. Apple iTunes Store official direct movie trailer preview (`.m4v`/`.mp4`)
  4. Wikidata SPARQL official trailer IDs (`wdt:P1651` YouTube / `wdt:P4015` Vimeo via IMDb `wdt:P345`)
  5. Jikan / MyAnimeList official anime trailer (`api.jikan.moe`)
  6. AniList GraphQL official anime trailer (`graphql.anilist.co`)
  7. Kitsu JSON:API official anime trailer (`kitsu.io/api/edge`)
  8. Official verified YouTube channel search (`yt-dlp` flat search, strictly title/season/episode matched)
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import sys

import aiohttp

from core.config import settings, tool
from modules.movies import service
from utils.http import http_session
from utils.job_queue import run_blocking, run_cmd
from utils.media_probe import probe_media

log = logging.getLogger("chanteh.movies.trailers")
MAX_TRAILER_BYTES = 48_000_000  # Below both Telegram's cap and the shared sender's cap.
MAX_SOURCE_BYTES = 96_000_000
MAX_DURATION = 600
_OFFICIAL_CHANNELS = {
    "warner bros pictures", "paramount pictures", "sony pictures entertainment",
    "universal pictures", "20th century studios", "searchlightpictures", "searchlight pictures",
    "netflix", "prime video", "amazon prime video", "apple tv", "apple tv plus",
    "hbo", "hbo max", "max", "disney", "walt disney studios", "pixar", "marvel entertainment",
    "lionsgate movies", "a24", "focus features", "crunchyroll", "aniplex usa",
    "toho animation", "kadokawaanime", "kadokawa anime", "bbc", "amc", "fx networks", "showtime",
    "hbo max uk", "warner bros uk ireland", "paramount movies", "funimation", "netflix anime",
    "crunchyroll dubs", "imdb", "rotten tomatoes trailers", "rotten tomatoes tv", "peacock", "hulu", "disney plus",
    "star wars", "dc", "universal pictures uk", "sony pictures classics", "neon", "mubi",
    "mgm", "amazon mgm studios", "studiocanaluk", "muse asia", "ani one asia", "vizmedia",
    "shonen jump",
}
_UNWANTED = re.compile(r"\b(?:reaction|review|recap|explained|breakdown|concept|fanmade|fan.made|full.movie)\b", re.I)
_SEASON = re.compile(r"\b(?:(?:season|staffel)\s*(\d+)|s(\d+)|(\d+)(?:st|nd|rd|th)\s+season)\b", re.I)
_TRAILER = re.compile(r"\b(?:trailer|teaser|pv|promo|preview)\b", re.I)
_PAIR = re.compile(r"\b(?:s(\d+)\s*e(\d+)|(\d+)x(\d+))\b", re.I)
_EPISODE = re.compile(r"\b(?:episode|ep\.?|e)\s*#?(\d+)\b", re.I)
_JSONLD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)
_IMDB_VIDEO_RE = re.compile(r"(vi\d{5,12})", re.I)
TOTAL_SECONDS = 120


class TrailerUnavailable(RuntimeError):
    """No matching, publicly downloadable promotional video was available."""

    def __init__(self, message, watch_url=""):
        super().__init__(message)
        self.watch_url = watch_url


@dataclass(frozen=True)
class TrailerCandidate:
    url: str
    title: str
    provider: str
    direct_url: bool = False


@dataclass(frozen=True)
class TrailerFile:
    path: Path
    provider: str
    height: int
    duration: float


def matches_trailer(item: service.TitleItem, title: str, season: int = 0, episode: int = 0) -> bool:
    """A sequel, reaction, or another season cannot satisfy the requested trailer."""
    if not _TRAILER.search(title) or _UNWANTED.search(title):
        return False
    title = _PAIR.sub(lambda m: f"Season {m[1] or m[3]} Episode {m[2] or m[4]}", title)
    seasons = {int(next(group for group in match.groups() if group)) for match in _SEASON.finditer(title)}
    episodes = {int(m[1]) for m in _EPISODE.finditer(title)}
    if episode:
        if seasons != ({season} if season else set()) or episodes != {episode}:
            return False
    elif season == 1:
        if seasons not in ({1}, set()) or episodes:
            return False
    elif seasons != ({season} if season else set()) or episodes:
        return False
    prefix = _TRAILER.split(title, maxsplit=1)[0]
    prefix = _EPISODE.sub(" ", _SEASON.sub(" ", prefix))
    if episode:
        prefix = re.split(r'[“"]', prefix, maxsplit=1)[0]
    prefix = re.sub(
        r"\b(?:official|original|theatrical|international|final|new|main|hd|4k|uhd|movie|tv|series|english|dub|dubbed|subtitled|exclusive|exklusiv|extended|offizieller|offiziell)\b",
        " ",
        prefix,
        flags=re.I,
    )
    wanted = service._title_forms(item.title_en) | service._title_forms(item.title_fa)
    return bool(wanted & service._title_forms(prefix))


def _youtube_url(value: str) -> str:
    return f"https://www.youtube.com/watch?v={value}" if re.fullmatch(r"[\w-]{11}", value) else ""


def _vimeo_url(value: str) -> str:
    return f"https://vimeo.com/{value}" if re.fullmatch(r"\d{5,15}", value) else ""


def parse_wikidata_trailer_rows(payload: object, title: str) -> list[TrailerCandidate]:
    """Parse Wikidata SPARQL JSON bindings into prioritized YouTube/Vimeo official trailer candidates."""
    bindings = ((payload or {}).get("results") or {}).get("bindings") if isinstance(payload, dict) else None
    if not isinstance(bindings, list):
        return []
    role_yt: list[TrailerCandidate] = []
    other_yt: list[TrailerCandidate] = []
    vimeo_cands: list[TrailerCandidate] = []
    seen: set[str] = set()
    for row in bindings:
        if not isinstance(row, dict):
            continue
        yt_val = str((row.get("yt") or {}).get("value") or "").strip()
        yt_role = str((row.get("role") or {}).get("value") or "").strip()
        if yt_val:
            yt_url = _youtube_url(yt_val)
            if yt_url and yt_url not in seen:
                seen.add(yt_url)
                cand = TrailerCandidate(yt_url, title, "Wikidata / YouTube")
                if yt_role.endswith("/Q622550"):
                    role_yt.append(cand)
                else:
                    other_yt.append(cand)
        vimeo_val = str((row.get("vimeo") or {}).get("value") or "").strip()
        if vimeo_val:
            vimeo_url = _vimeo_url(vimeo_val)
            if vimeo_url and vimeo_url not in seen:
                seen.add(vimeo_url)
                vimeo_cands.append(TrailerCandidate(vimeo_url, title, "Wikidata / Vimeo"))
    return role_yt + other_yt + vimeo_cands


async def _wikidata_trailer(item: service.TitleItem, season: int, episode: int) -> list[TrailerCandidate]:
    """Optional keyless Wikidata SPARQL lookup for official YouTube (`P1651`) / Vimeo (`P4015`) IDs."""
    imdb_id = (item.imdb_id or "").strip().lower()
    if season or episode or not re.fullmatch(r"tt\d{6,10}", imdb_id):
        return []
    sparql = (
        "SELECT DISTINCT ?yt ?role ?vimeo WHERE { "
        f'?item wdt:P345 "{imdb_id}" . '
        "OPTIONAL { ?item p:P1651 ?st . ?st ps:P1651 ?yt . OPTIONAL { ?st pq:P3831 ?role . } } "
        "OPTIONAL { ?item wdt:P4015 ?vimeo . } "
        "} LIMIT 6"
    )
    try:
        data = await service._fetch_json(
            "https://query.wikidata.org/sparql",
            params={"query": sparql, "format": "json"},
            headers={"User-Agent": service.WIKI_USER_AGENT, "Accept": "application/sparql-results+json"},
            timeout_s=4.0,
        )
    except Exception:
        return []
    return parse_wikidata_trailer_rows(data, item.title_en or item.title_fa or imdb_id)


async def _cinemeta_trailer(item: service.TitleItem, season: int, episode: int) -> list[TrailerCandidate]:
    if season or episode:
        return []
    out: list[TrailerCandidate] = []
    if item.trailer_yt_id:
        url = _youtube_url(item.trailer_yt_id)
        if url:
            out.append(TrailerCandidate(url, item.title_en or item.title_fa, "Cinemeta / IMDb"))
    if item.imdb_id and not out:
        meta = await service.fetch_cinemeta_meta(item.imdb_id, kind=item.kind)
        url = _youtube_url(str(meta.get("trailer_yt_id") or ""))
        if url:
            out.append(TrailerCandidate(url, item.title_en or item.title_fa, "Cinemeta / IMDb"))
    return out


async def _imdb_trailer(item: service.TitleItem, season: int, episode: int) -> list[TrailerCandidate]:
    if season or episode or not re.fullmatch(r"tt\d{6,10}", (item.imdb_id or "").lower()):
        return []
    page_html = await service._fetch_html(f"https://www.imdb.com/title/{item.imdb_id.lower()}/", timeout_s=3.0)
    if not page_html:
        return []
    for raw in _JSONLD_RE.findall(page_html):
        try:
            data = json.loads(raw.strip())
        except Exception:
            continue
        blocks = data if isinstance(data, list) else [data]
        for block in blocks:
            if not isinstance(block, dict):
                continue
            trailer = block.get("trailer")
            if not isinstance(trailer, dict):
                continue
            for field_name in ("embedUrl", "url", "contentUrl"):
                val = str(trailer.get(field_name) or "").strip()
                m = _IMDB_VIDEO_RE.search(val)
                if m:
                    vi_id = m.group(1).lower()
                    return [
                        TrailerCandidate(
                            f"https://www.imdb.com/video/{vi_id}/",
                            str(trailer.get("name") or item.title_en or item.title_fa),
                            "IMDb Official",
                        )
                    ]
    return []


async def _itunes_trailer(item: service.TitleItem, season: int, episode: int) -> list[TrailerCandidate]:
    if not item.is_movie or season or episode:
        return []
    query = (item.title_en or item.title_fa or "").strip()
    if not query:
        return []
    data = await service._fetch_json(
        "https://itunes.apple.com/search",
        params={"term": query, "media": "movie", "entity": "movie", "limit": "5"},
        timeout_s=3.0,
    )
    rows = (data or {}).get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    wanted = service._title_forms(item.title_en) | service._title_forms(item.title_fa)
    year = (item.year or "")[:4]
    for row in rows:
        if not isinstance(row, dict):
            continue
        track_name = str(row.get("trackName") or "").strip()
        preview_url = str(row.get("previewUrl") or "").strip()
        if not track_name or not preview_url.startswith("https://"):
            continue
        if not preview_url.lower().split("?", 1)[0].endswith((".m4v", ".mp4", ".mov")):
            continue
        if not (wanted & service._title_forms(track_name)):
            continue
        rel_year = str(row.get("releaseDate") or "")[:4]
        if year.isdigit() and rel_year.isdigit() and abs(int(rel_year) - int(year)) > 1:
            continue
        return [TrailerCandidate(preview_url, f"{track_name} Official Trailer", "Apple iTunes Official", direct_url=True)]
    return []


async def _jikan(item: service.TitleItem, season: int) -> list[TrailerCandidate]:
    if (item.kind != "انیمه" and "انیمه" not in item.genres) or season > 1:
        return []
    mal = re.fullmatch(r"mal_(\d+)", item.slug)
    if mal:
        payload = await service._fetch_json(f"https://api.jikan.moe/v4/anime/{mal.group(1)}/full")
        rows = [(payload or {}).get("data", {})]
    else:
        payload = await service._fetch_json(
            "https://api.jikan.moe/v4/anime", params={"q": item.title_en or item.title_fa, "limit": 5}
        )
        rows = (payload or {}).get("data", [])
    wanted = service._title_forms(item.title_en) | service._title_forms(item.title_fa)
    candidates = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        names = [str(row.get("title") or ""), str(row.get("title_english") or "")]
        names += [str(t.get("title") or "") for t in row.get("titles", []) if isinstance(t, dict)]
        matched = (
            int(row.get("mal_id") or 0) == int(mal.group(1))
            if mal
            else any(wanted & service._title_forms(name) for name in names)
        )
        if not matched or (season > 1 and not any(matches_trailer(item, name + " Official Trailer", season) for name in names)):
            continue
        year = str(row.get("year") or (row.get("aired") or {}).get("from") or "")[:4]
        if not mal and item.year[:4].isdigit() and year.isdigit() and year != item.year[:4]:
            continue
        trailer = row.get("trailer") or {}
        url = _youtube_url(str(trailer.get("youtube_id") or ""))
        if url:
            candidates.append(TrailerCandidate(url, names[0], "Jikan / MyAnimeList"))
    return candidates


async def _anime(item: service.TitleItem, season: int, provider: str) -> list[TrailerCandidate]:
    query = item.title_en or item.title_fa
    if season:
        query += f" Season {season}"
    if provider == "Kitsu":
        data = await service._fetch_json(
            "https://kitsu.io/api/edge/anime",
            params={"filter[text]": query},
            headers={"Accept": "application/vnd.api+json"},
            timeout_s=2.6,
        )
        rows = [entry["attributes"] for entry in (data or {}).get("data", [])]
    else:
        endpoint = "https://graphql.anilist.co"
        gql = """query($q:String!){Page(perPage:6){media(type:ANIME,search:$q){
            idMal title{english romaji native} startDate{year} trailer{id site}}}}"""
        async with http_session(endpoint, settings.proxy_url, timeout=aiohttp.ClientTimeout(total=4)) as (session, proxy):
            async with session.post(endpoint, json={"query": gql, "variables": {"q": query}}, proxy=proxy) as response:
                response.raise_for_status()
                rows = (await response.json())["data"]["Page"]["media"]
    result = []
    for row in rows:
        names = (row.get("titles") or row.get("title") or {}).values()
        if not any(name and matches_trailer(item, name + " Trailer", season) for name in names):
            continue
        date = row.get("startDate") or ""
        year = str(date.get("year") if isinstance(date, dict) else date)[:4]
        if not season and year.isdigit() and item.year[:4].isdigit() and year != item.year[:4]:
            continue
        if not season and item.slug.startswith("mal_") and row.get("idMal") and item.slug != f"mal_{row['idMal']}":
            continue
        trailer = row.get("trailer") or {}
        video = trailer.get("id") if trailer.get("site") == "youtube" else row.get("youtubeVideoId")
        url = _youtube_url(video or "")
        if url:
            result.append(TrailerCandidate(url, query, provider))
    return result


async def _youtube_search(item: service.TitleItem, season: int, episode: int = 0) -> list[TrailerCandidate]:
    title = item.title_en or item.title_fa
    season_query = f" season {season}" if season else ""
    year_query = item.year[:4] if item.is_movie else ""
    queries = [
        f"ytsearch5:{title} {year_query}{season_query} official trailer",
        f'ytsearch8:"{title}" {item.year[:4] if not season else ""}{season_query} official trailer',
    ]
    if episode:
        name = ""
        if item.tvmaze_id:
            row = await service._fetch_json(
                f"https://api.tvmaze.com/shows/{item.tvmaze_id}/episodebynumber",
                params={"season": season, "number": episode},
                timeout_s=2,
            )
            if isinstance(row, dict) and (row.get("season"), row.get("number")) == (season, episode):
                name = row.get("name") or ""
        queries = [
            f"ytsearch8:{title} season {season} episode {episode} official preview",
            f"ytsearch8:{title} {season}x{episode:02d} {name} promo",
        ]
    for query in queries:
        result = await _youtube_query(item, season, query, episode)
        if result:
            return result
    return []


async def _youtube_query(item: service.TitleItem, season: int, query: str, episode: int = 0) -> list[TrailerCandidate]:
    cmd = [
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-cache-dir", "--no-colors",
        "--dump-single-json", "--flat-playlist", "--skip-download", "--no-warnings",
        "--socket-timeout", "8", "--retries", "1", "--extractor-retries", "1",
    ]
    if settings.proxy_url:
        cmd.extend(["--proxy", settings.proxy_url])
    cmd.append(query)
    _, output, _ = await run_cmd(cmd, timeout=15)
    rows = json.loads(output).get("entries") or []
    candidates = []
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        channel = re.sub(
            r"\s+", " ", re.sub(r"[^\w ]", "", str(row.get("channel") or row.get("uploader") or "").lower())
        ).strip()
        name = str(row.get("title") or "")
        years = service._YEAR_RE.findall(name)
        titles = service._title_forms(item.title_en) | service._title_forms(item.title_fa)
        verified = row.get("channel_is_verified")
        title_channel = verified is True and any(
            a.replace(" ", "") == b.replace(" ", "") for a in service._title_forms(channel) for b in titles
        )
        official = verified in (True, None) and channel in _OFFICIAL_CHANNELS
        if not (official or title_channel) or not matches_trailer(item, name, season, episode):
            continue
        if item.is_movie and item.year[:4].isdigit() and years and item.year[:4] not in years:
            continue
        duration = float(row.get("duration") or 0)
        if duration and not 8 <= duration <= MAX_DURATION:
            continue
        url = _youtube_url(str(row.get("id") or ""))
        if url:
            candidates.append(TrailerCandidate(url, name, "YouTube · " + str(row.get("channel") or channel)))
    return candidates


async def resolve_trailer_links(item: service.TitleItem, *, season: int = 0, episode: int = 0) -> list[TrailerCandidate]:
    """Fast metadata-only lookup across Cinemeta, IMDb, Apple iTunes, Jikan, AniList, and Kitsu."""
    jobs = []
    if not season and not episode:
        jobs.append(_itunes_trailer(item, season, episode))
        jobs.append(_cinemeta_trailer(item, season, episode))
        jobs.append(_imdb_trailer(item, season, episode))
        jobs.append(_wikidata_trailer(item, season, episode))
    if (item.kind == "انیمه" or "انیمه" in item.genres) and not episode:
        jobs.extend((_jikan(item, season), _anime(item, season, "AniList"), _anime(item, season, "Kitsu")))
    if not jobs:
        return []
    batches = await asyncio.gather(*jobs, return_exceptions=True)
    seen: set[str] = set()
    out: list[TrailerCandidate] = []
    for batch in batches:
        if not isinstance(batch, list):
            continue
        for cand in batch:
            if cand.url not in seen:
                seen.add(cand.url)
                out.append(cand)
    return out


async def _download_direct(candidate: TrailerCandidate, dest: Path) -> Path:
    out_path = dest / "source.mp4"
    timeout = aiohttp.ClientTimeout(total=40, connect=8)
    async with http_session(candidate.url, settings.proxy_url, timeout=timeout) as (session, proxy):
        async with session.get(candidate.url, proxy=proxy, allow_redirects=True) as resp:
            if resp.status != 200:
                raise TrailerUnavailable(f"Direct trailer HTTP {resp.status}")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and ("text/" in ctype or "json" in ctype or "html" in ctype):
                raise TrailerUnavailable(f"Direct trailer returned non-video content-type: {ctype}")
            total = 0
            with out_path.open("wb") as handle:
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    total += len(chunk)
                    if total > MAX_SOURCE_BYTES:
                        out_path.unlink(missing_ok=True)
                        raise TrailerUnavailable("Direct trailer exceeded size limit")
                    handle.write(chunk)
    head = out_path.read_bytes()[:32] if out_path.is_file() else b""
    if not out_path.is_file() or out_path.stat().st_size < 1024 or head.lstrip().lower().startswith((b"<!doc", b"<html", b"{")):
        out_path.unlink(missing_ok=True)
        raise TrailerUnavailable("Direct trailer did not contain valid video bytes")
    return out_path


async def _download(candidate: TrailerCandidate, dest: Path) -> Path:
    if candidate.direct_url:
        return await _download_direct(candidate, dest)
    cmd = [
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-cache-dir", "--no-colors",
        "--no-playlist", "--no-warnings", "--no-progress", "--socket-timeout", "10", "--retries", "1",
        "--fragment-retries", "1", "--extractor-retries", "1", "--concurrent-fragments", "1",
        "--max-filesize", str(MAX_SOURCE_BYTES),
        "--match-filters", f"!is_live & !is_drm & duration >= 8 & duration <= {MAX_DURATION}",
        "--format", "bv[height<=720][height>=480][ext=mp4]+ba[ext=m4a]/b[height<=720][height>=480][ext=mp4]/bv[height<=720][height>=480]+ba/b[height<=720]/b",
        "--merge-output-format", "mp4", "--output", str(dest / "source.%(ext)s"),
    ]
    if settings.proxy_url:
        cmd.extend(["--proxy", settings.proxy_url])
    cmd.append(candidate.url)
    await run_cmd(cmd, timeout=45)
    files = [p for p in dest.iterdir() if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")]
    if len(files) != 1 or not 0 < files[0].stat().st_size <= MAX_SOURCE_BYTES:
        raise TrailerUnavailable("Trailer download did not produce one bounded video file")
    return files[0]


async def _telegram_mp4(source: Path, output: Path) -> TrailerFile:
    info = await run_blocking(probe_media, source)
    if not info or not info.has_video or not info.has_audio or not 8 <= info.duration <= MAX_DURATION:
        raise TrailerUnavailable("Trailer has no usable audio/video or its duration exceeds the trailer limit")
    ffmpeg = tool("ffmpeg")
    common = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0"]
    compatible = info.video_codec == "h264" and info.audio_codec == "aac" and info.height <= 720 and info.width <= 1280
    if compatible and source.stat().st_size < MAX_TRAILER_BYTES:
        await run_cmd([*common, "-c", "copy", "-movflags", "+faststart", str(output)], timeout=30)
    else:
        bitrate = min(1_600_000, int(MAX_TRAILER_BYTES * 8 * 0.88 / info.duration) - 96_000)
        for multiplier in (1.0, 0.65):
            target = max(120_000, int(bitrate * multiplier))
            await run_cmd(
                [
                    *common,
                    "-vf", "scale=w=854:h=480:force_original_aspect_ratio=decrease:force_divisible_by=2",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    "-b:v", str(target), "-maxrate", str(target), "-bufsize", str(target * 2),
                    "-threads", str(min(2, settings.ffmpeg_threads)), "-c:a", "aac", "-b:a", "96k",
                    "-movflags", "+faststart", str(output),
                ],
                timeout=180,
            )
            if 0 < output.stat().st_size < MAX_TRAILER_BYTES:
                break
    final = await run_blocking(probe_media, output)
    if (
        not final or not final.has_video or not final.has_audio
        or final.video_codec != "h264" or final.audio_codec != "aac"
        or final.height > 720 or final.width > 1280
        or not 8 <= final.duration <= MAX_DURATION
        or not 0 < output.stat().st_size < MAX_TRAILER_BYTES
    ):
        output.unlink(missing_ok=True)
        raise TrailerUnavailable("Trailer could not be converted within the Telegram video limit")
    return TrailerFile(output, "", final.height, final.duration)


async def fetch_trailer(
    item: service.TitleItem,
    dest: Path,
    *,
    season: int = 0,
    episode: int = 0,
    on_processing: Callable[[], None] | None = None,
) -> TrailerFile:
    try:
        async with asyncio.timeout(TOTAL_SECONDS):
            return await _fetch(item, dest, season, episode, on_processing)
    except TimeoutError as exc:
        (dest / "trailer.mp4").unlink(missing_ok=True)
        raise TrailerUnavailable("Trailer deadline exceeded") from exc


async def _fetch(item, dest, season, episode, on_processing):
    """Resolve free keyless official trailer sources and return actual playable MP4 bytes."""
    from utils.queue_manager import PreviewModeIdle

    if settings.ui_preview_mode:
        raise PreviewModeIdle("ui_preview_mode_active")
    if episode < 0 or ((season or episode) and not service.valid_selection(item, season, episode or 1)):
        raise ValueError("Invalid trailer season")
    dest.mkdir(parents=True, exist_ok=True)
    candidates = await resolve_trailer_links(item, season=season, episode=episode)
    seen: set[str] = set()
    watch_url = ""
    tried_metadata_providers: set[str] = set()
    failures: list[str] = []
    for stage in range(2):
        if stage == 1:
            try:
                candidates = await _youtube_search(item, season, episode)
            except Exception as exc:
                failures.append(str(exc))
                candidates = []
        for candidate in candidates:
            if candidate.url in seen or len(seen) >= (3 if stage == 0 else 4):
                continue
            if stage == 0 and candidate.provider in tried_metadata_providers:
                continue
            tried_metadata_providers.add(candidate.provider)
            seen.add(candidate.url)
            if not candidate.direct_url:
                watch_url = watch_url or candidate.url
            from tempfile import TemporaryDirectory

            try:
                with TemporaryDirectory(prefix="trailer-", dir=dest) as folder:
                    source = await _download(candidate, Path(folder))
                    if on_processing:
                        on_processing()
                    result = await _telegram_mp4(source, dest / "trailer.mp4")
                    return TrailerFile(result.path, candidate.provider, result.height, result.duration)
            except Exception as exc:
                failures.append(str(exc))
                (dest / "trailer.mp4").unlink(missing_ok=True)
                if "sign in to confirm" in str(exc).lower():
                    watch_url = watch_url or candidate.url
                    log.warning("YouTube bot-check on %s; trying remaining candidates", candidate.provider)
                    continue
                log.warning("Public trailer unavailable (%s): %s", candidate.provider, exc)
    raise TrailerUnavailable("; ".join(failures)[-1400:] or "No matching public trailer found", watch_url)

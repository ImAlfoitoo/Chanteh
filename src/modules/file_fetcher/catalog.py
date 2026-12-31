"""Version-exact software lookup using publisher releases and open repositories.

Search never treats arbitrary search-engine pages as trusted downloads. Every
candidate needs a successful bounded binary GET and an exact byte count before
it is offered. Failures are retained, logged and exposed to the caller.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import logging
import os
import re
import time
from urllib.parse import quote, unquote, urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

from core.config import settings
from utils.http import http_session, is_public_http_url
from modules.file_fetcher import service

log = logging.getLogger("chanteh.file_catalog")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PLATFORMS = {
    "windows": ("windows", "win64", "win32", "ویندوز"),
    "macos": ("macos", "mac os", "osx", "darwin", "مک"),
    "android": ("android", "apk", "اندروید"),
    "linux": ("linux", "appimage", "لینوکس"),
    "ios": ("ios", "iphone", "آیفون"),
}
_REPOS = {
    "godot": "godotengine/godot", "گودوت": "godotengine/godot",
    "7zip": "ip7z/7zip", "7-zip": "ip7z/7zip", "7 zip": "ip7z/7zip",
    "rufus": "pbatard/rufus", "obs": "obsproject/obs-studio",
    "obs studio": "obsproject/obs-studio", "termux": "termux/termux-app",
    "mindustry": "Anuken/Mindustry", "supertuxkart": "supertuxkart/stk-code",
    "ab download manager": "amir1376/ab-download-manager",
    "audacity": "audacity/audacity", "ventoy": "ventoy/Ventoy",
    "sharex": "ShareX/ShareX", "kodi": "xbmc/xbmc",
}
_CACHE: dict[tuple, tuple[float, dict]] = {}


@dataclass(frozen=True)
class SoftwareQuery:
    name: str
    version: str = ""
    platform: str = "windows"
    architecture: str = ""


def parse_query(text: str, platform: str = "windows") -> SoftwareQuery:
    value = text.translate(_DIGITS).strip()[:180]
    for key, labels in _PLATFORMS.items():
        for label in labels:
            pattern = rf"(?<!\w){re.escape(label)}(?!\w)"
            if re.search(pattern, value, re.I):
                platform = key
                value = re.sub(pattern, " ", value, flags=re.I)
    architecture = ""
    for key, pattern in (
        ("arm64", r"\b(?:arm64|aarch64|arm64-v8a)\b"),
        ("x64", r"\b(?:x64|x86_64|amd64|64bit|64-bit)\b"),
        ("x86", r"\b(?:x86|i686|32bit|32-bit)\b"),
        ("armv7", r"\b(?:armv7|armeabi-v7a)\b"),
    ):
        if re.search(pattern, value, re.I):
            architecture = key
            value = re.sub(pattern, " ", value, flags=re.I)
            break
    explicit = re.search(r"(?:\bversion\b|\bver\b|نسخه|\bv)\s*[:=]?\s*v?([0-9][\w.+-]*)", value, re.I)
    version_match = explicit or re.search(r"(?<![\w.])v?(\d+(?:\.\d+)+(?:[-+][a-zA-Z0-9.-]+)?)(?![\w.])", value)
    version = version_match.group(1) if version_match else ""
    if not version_match:
        version_match = re.search(r"\s(\d{1,4})\s*$", value)
        version = version_match.group(1) if version_match else ""
    if version_match:
        value = value[:version_match.start()] + " " + value[version_match.end():]
    value = re.sub(r"\b(?:download|latest)\b|دانلود|آخرین\s*نسخه|برنامه|بازی", " ", value, flags=re.I)
    value = re.sub(r"\s+", " ", value).strip(" -،:")
    return SoftwareQuery(value, version, platform, architecture)


def version_matches(actual: str, requested: str) -> bool:
    """v4.3 / 4.3-stable match 4.3; 4.3.1 and 4.30 never do."""
    def canonical(value):
        return re.sub(r"-stable$", "", value.lower().strip().removeprefix("v"))
    return not requested or canonical(actual) == canonical(requested)


def _issue(issues: list[dict], source: str, exc: Exception | str) -> None:
    reason = f"{type(exc).__name__}: {exc}" if isinstance(exc, Exception) else exc
    issues.append({"source": source, "reason": reason})
    log.warning("Software source failed (%s): %s", source, reason)


def _headers_for(url: str) -> dict[str, str]:
    headers = dict(service.HEADERS)
    host = (urlparse(url).hostname or "").lower()
    if host == "api.github.com":
        token = (os.environ.get("GITHUB_TOKEN") or getattr(settings, "github_token", "") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


async def _json(url: str, *, params=None):
    async def request():
        async with http_session(url, settings.proxy_url, headers=_headers_for(url),
                                timeout=aiohttp.ClientTimeout(total=14, connect=6)) as (session, proxy):
            async with session.get(url, params=params, proxy=proxy) as response:
                response.raise_for_status()
                data = await _read_limited(response, 4_000_000)
                import json
                return json.loads(data)
    return await service.github_retry(url, request)


async def _read_limited(response, limit: int) -> bytes:
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        data.extend(chunk)
        if len(data) > limit:
            raise ValueError(f"response exceeds {limit} bytes")
    return bytes(data)


async def _text(url: str) -> str:
    async def request():
        async with http_session(url, settings.proxy_url, headers=service.HEADERS,
                                timeout=aiohttp.ClientTimeout(total=14, connect=6)) as (session, proxy):
            async with session.get(url, proxy=proxy) as response:
                response.raise_for_status()
                raw = await _read_limited(response, 2_000_000)
                return raw.decode("utf-8", "replace")
    return await service.github_retry(url, request)


def _architecture(name: str) -> str:
    lower = name.lower()
    if any(x in lower for x in ("arm64", "aarch64", "arm64-v8a")):
        return "arm64"
    if any(x in lower for x in ("x86_64", "x64", "amd64", "win64", "linux64", "intel64")):
        return "x64"
    if any(x in lower for x in ("armv7", "armeabi-v7a", "arm32")):
        return "armv7"
    if any(x in lower for x in ("x86", "win32", "i686", "32bit", "32-bit")):
        return "x86"
    if any(x in lower for x in ("universal", "all-arch")) or lower.endswith(".jar"):
        return "universal"
    return ""


def _compatible(name: str, query: SoftwareQuery) -> bool:
    lower = name.lower()
    if any(token in lower for token in ("debugsym", "symbols", "headless", "source", "templates", "export_template")):
        return False
    if not lower.endswith(service.OS_EXTS[query.platform]):
        return False
    excludes = {
        "windows": ("linux", "macos", "darwin", "osx", "android", "ios"),
        "macos": ("windows", "win64", "win32", "linux", "android", "ios"),
        "linux": ("windows", "win64", "win32", "macos", "darwin", "osx", "android", "ios"),
        "android": (), "ios": (),
    }
    if any(token in lower for token in excludes[query.platform]):
        return False
    if lower.endswith((".zip", ".7z", ".tar.gz", ".tar.xz")):
        signals = {
            "windows": ("win", "windows"), "macos": ("mac", "osx", "darwin"),
            "linux": ("linux", "ubuntu", "debian"), "android": (), "ios": (),
        }
        if not any(token in lower for token in signals[query.platform]):
            return False
    arch = _architecture(name)
    return not query.architecture or arch in (query.architecture, "universal")


async def _github(query: SoftwareQuery, issues: list[dict]) -> list[dict]:
    if query.name.lower() in ("vlc", "vlc media player"):
        return []  # VideoLAN publishes official builds outside GitHub Releases.
    repos = []
    if query.name.lower() in _REPOS:
        repos = [_REPOS[query.name.lower()]]
    elif re.fullmatch(r"[\w.-]+/[\w.-]+", query.name):
        repos = [query.name]
    else:
        data = await _json("https://api.github.com/search/repositories", params={"q": f"{query.name} in:name", "sort": "stars", "per_page": 3})
        wanted = re.sub(r"\W", "", query.name.lower())
        repos = [row["full_name"] for row in data.get("items", [])
                 if wanted == re.sub(r"\W", "", row["name"].lower())
                 or wanted == re.sub(r"\W", "", row["name"].lower()).removesuffix("app")]
    items = []
    for repo in repos[:2]:
        endpoint = f"https://api.github.com/repos/{repo}/releases"
        releases = []
        if query.version:
            for tag in (query.version, f"v{query.version}", f"{query.version}-stable"):
                try:
                    release = await _json(endpoint + "/tags/" + quote(tag, safe=""))
                    releases = [release]
                    break
                except aiohttp.ClientResponseError as exc:
                    if exc.status != 404:
                        raise
            if not releases:
                rows = await _json(endpoint, params={"per_page": 30})
                releases = [row for row in rows if version_matches(str(row.get("tag_name", "")), query.version)]
        else:
            try:
                releases = [await _json(endpoint + "/latest")]
            except aiohttp.ClientResponseError as exc:
                if exc.status != 404:
                    raise
                releases = (await _json(endpoint, params={"per_page": 5}))[:1]
        for release in releases[:1]:
            if release.get("draft"):
                continue
            tag = str(release.get("tag_name") or "")
            for asset in release.get("assets", []):
                name = asset.get("name") or ""
                if not _compatible(name, query):
                    continue
                digest = asset.get("digest") or ""
                items.append({"title": repo.split("/")[-1], "version": tag, "platform": query.platform,
                              "architecture": _architecture(name), "name": name,
                              "url": asset["browser_download_url"], "size": int(asset.get("size") or 0),
                              "source": "GitHub · " + repo, "page_url": release.get("html_url", ""),
                               "sha256": digest[7:] if re.fullmatch(r"sha256:[a-fA-F0-9]{64}", digest) else "",
                              "requirements": "برای اجرای این فایل، Java باید روی دستگاه نصب باشد." if name.lower().endswith(".jar") else ""})
            if not any(item.get("source") == "GitHub · " + repo for item in items):
                _issue(issues, "GitHub · " + repo, "Release exists but has no binary matching requested platform/architecture")
        if not releases:
            _issue(issues, "GitHub · " + repo, "Requested exact version was not found in release tags or recent 30 releases")
    return items


async def _fdroid(query: SoftwareQuery, issues: list[dict]) -> list[dict]:
    if query.platform != "android":
        return []
    search = await _json("https://search.f-droid.org/api/search_apps", params={"q": query.name})
    apps = sorted(search.get("apps") or [], key=lambda a: a.get("name", "").lower() != query.name.lower())
    items = []
    for app in apps[:3]:
        if re.sub(r"\W", "", app.get("name", "").lower()) != re.sub(r"\W", "", query.name.lower()):
            continue
        url = app.get("url") or ""
        if urlparse(url).hostname != "f-droid.org":
            continue
        page = await _text(url)
        soup = BeautifulSoup(page, "html.parser")
        for entry in soup.select(".package-version"):
            header = entry.select_one(".package-version-header")
            match = re.search(r"Version\s+(\S+)", header.get_text(" ", strip=True) if header else "")
            version = match.group(1) if match else ""
            if not version or not version_matches(version, query.version):
                continue
            link = entry.select_one('.package-version-download a[href$=".apk"]')
            if not link:
                continue
            download_url = urljoin(url, link["href"])
            if urlparse(download_url).hostname != "f-droid.org":
                continue
            arches = [node.get_text(strip=True) for node in entry.select(".package-nativecode")]
            if query.architecture and not any(_architecture(x) == query.architecture for x in arches):
                continue
            items.append({"title": app["name"], "version": version, "platform": "android", "architecture": ", ".join(arches) or "universal",
                          "name": unquote(urlparse(download_url).path.rsplit("/", 1)[-1]), "url": download_url,
                          "size": 0, "source": "F-Droid", "page_url": url, "sha256": ""})
            if not query.version:
                break
        if not items:
            _issue(issues, "F-Droid", "Exact requested version/architecture not published on package page; archive not assumed")
    return items


async def _homebrew(query: SoftwareQuery, issues: list[dict]) -> list[dict]:
    if query.platform != "macos":
        return []
    slug = re.sub(r"[^a-z0-9-]", "-", query.name.lower()).strip("-")
    data = await _json(f"https://formulae.brew.sh/api/cask/{quote(slug)}.json")
    version = str(data.get("version") or "")
    if not version_matches(version, query.version):
        _issue(issues, "Homebrew", f"Only current version {version} is available; requested {query.version}")
        return []
    url = data.get("url") or ""
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    if not _compatible(name, query):
        _issue(issues, "Homebrew", "Current download has no verified match for requested platform/architecture")
        return []
    digest = str(data.get("sha256") or "")
    return [{"title": (data.get("name") or [query.name])[0], "version": version, "platform": "macos",
             "architecture": _architecture(name), "name": name, "url": url, "size": 0,
             "source": "Homebrew · publisher download", "page_url": data.get("homepage") or "",
             "sha256": digest if re.fullmatch(r"[a-fA-F0-9]{64}", digest) else ""}]


async def _videolan(query: SoftwareQuery, issues: list[dict]) -> list[dict]:
    if query.name.lower() not in ("vlc", "vlc media player"):
        return []
    if not query.version or query.platform not in ("windows", "macos", "android"):
        if query.platform != "macos":
            _issue(issues, "VideoLAN", "For publisher archive lookup, supply an exact VLC version and Windows/macOS/Android")
        return []
    if not re.fullmatch(r"\d+(?:\.\d+){1,3}", query.version):
        return []
    folder = "macosx" if query.platform == "macos" else ("android" if query.platform == "android" else ("win32" if query.architecture == "x86" else "win64"))
    base = f"https://download.videolan.org/pub/videolan/vlc/{query.version}/{folder}/"
    page = await _text(base)
    items = []
    for anchor in BeautifulSoup(page, "html.parser").select("a[href]"):
        name = anchor["href"]
        if "/" in name or not _compatible(name, query) or not name.lower().endswith((".exe", ".dmg", ".apk")):
            continue
        url = urljoin(base, name)
        digest = ""
        try:
            checksum = await _text(url + ".sha256")
            match = re.search(r"\b[a-fA-F0-9]{64}\b", checksum)
            digest = match.group(0).lower() if match else ""
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            _issue(issues, "VideoLAN SHA256", exc)
        items.append({"title": "VLC media player", "version": query.version, "platform": query.platform,
                      "architecture": _architecture(name) or ("x64" if folder == "win64" else ""),
                      "name": name, "url": url, "size": 0, "source": "VideoLAN official archive", "page_url": base, "sha256": digest})
    return items


async def verify_candidate(item: dict) -> dict:
    return await service.github_retry(item["url"], lambda: _verify_candidate_once(item))


async def _verify_candidate_once(item: dict) -> dict:
    """Probe real bytes, reject HTML/ad traps and unknown sizes. Follow only public redirects."""
    url = item["url"]
    if not is_public_http_url(url, require_tld=True):
        raise ValueError("Non-public download URL")
    headers = {**service.HEADERS, "Range": "bytes=0-511"}
    for _ in range(7):
        # DNS validation runs off the event loop and also protects redirect targets.
        if not await asyncio.to_thread(is_public_http_url, url, require_tld=True, resolve_dns=True):
            raise ValueError(f"Download DNS did not resolve exclusively to public addresses: {urlparse(url).hostname}")
        async with http_session(url, settings.proxy_url, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=18, connect=6)) as (session, proxy):
            async with session.get(url, proxy=proxy, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers.get("Location", ""))
                    continue
                response.raise_for_status()
                if response.status not in (200, 206):
                    raise ValueError(f"Unexpected download HTTP {response.status}")
                ctype = response.headers.get("Content-Type", "").split(";")[0].lower()
                if response.headers.get("Content-Encoding"):
                    raise ValueError("Encoded binary response cannot provide an exact decoded byte count")
                if not ctype or ctype.startswith("text/") or ctype in ("application/xhtml+xml", "application/json"):
                    raise ValueError(f"Download is not binary: Content-Type={ctype}")
                head = await response.content.read(512)
                if not head or head.lstrip().lower().startswith((b"<!doctype html", b"<html")):
                    raise ValueError("Empty or disguised HTML download")
                content_range = response.headers.get("Content-Range", "")
                size = int(content_range.rsplit("/", 1)[-1]) if response.status == 206 and re.fullmatch(r"bytes \d+-\d+/\d+", content_range) else int(response.headers.get("Content-Length") or 0)
                if size <= 0:
                    raise ValueError("Exact download size not provided by server")
                if item.get("size") and int(item["size"]) != size:
                    raise ValueError(f"Catalog/header size mismatch: {item['size']} != {size}")
                result = {**item, "size": size, "content_type": ctype, "http_status": response.status,
                          "verified": True, "verified_at": time.time()}
                # Original stable URL is retained; temporary signed redirect URLs expire.
                return result
    raise ValueError("Download exceeded six redirects")


async def search_software(text: str, platform: str = "windows") -> dict:
    query = parse_query(text, platform)
    if not query.name:
        raise ValueError("empty_software_name")
    key = (query.name.lower(), query.version, query.platform, query.architecture)
    cached = _CACHE.get(key)
    if cached and time.monotonic() - cached[0] < 180:
        return cached[1]
    issues = []
    async def source(name, job):
        try:
            return await job(query, issues)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError) as exc:
            _issue(issues, name, exc)
            return []
    batches = await asyncio.gather(source("GitHub", _github), source("F-Droid", _fdroid),
                                   source("Homebrew", _homebrew), source("VideoLAN", _videolan))
    candidates = [item for batch in batches for item in batch]
    candidates.sort(key=lambda item: (item.get("architecture") not in (query.architecture or "x64", "universal"),
                                      "mono" in item["name"].lower(),
                                      not item["name"].lower().endswith((".exe", ".dmg", ".apk")), item["name"]))
    verified = []
    seen = set()
    semaphore = asyncio.Semaphore(3)
    async def validate(item):
        async with semaphore:
            try:
                return await verify_candidate(item)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                _issue(issues, item["source"] + " · " + item["name"], exc)
                return None
    for item in await asyncio.gather(*(validate(item) for item in candidates[:6])):
        if item and item["url"] not in seen:
            seen.add(item["url"])
            verified.append(item)
    result = {"query": asdict(query), "items": verified, "issues": issues}
    # A transient failed lookup must remain immediately retryable by the user.
    if verified:
        _CACHE[key] = (time.monotonic(), result)
    if len(_CACHE) > 128:
        _CACHE.pop(next(iter(_CACHE)))
    return result

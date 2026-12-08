"""File fetcher: direct/cloud links or web search -> download -> send with exact filenames."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

from core.config import settings
from utils.http import http_session

NAME = "file_fetcher"

OS_LABELS: dict[str, str] = {
    "windows": "Windows",
    "android": "Android",
    "ios": "iOS",
    "linux": "Linux",
}
LABEL_TO_OS = {v: k for k, v in OS_LABELS.items()}
OS_QUERY_WORD = {"windows": "Windows", "android": "Android APK", "ios": "iOS IPA", "linux": "Linux"}
OS_EXTS: dict[str, tuple[str, ...]] = {
    "windows": (".exe", ".msi", ".msix", ".zip", ".7z"),
    "android": (".apk", ".apks", ".xapk", ".aab"),
    "ios": (".ipa",),
    "linux": (".deb", ".rpm", ".appimage", ".tar.gz", ".tar.xz", ".tar.bz2", ".run", ".sh", ".snap"),
}
ALL_FILE_EXTS = tuple({e for v in OS_EXTS.values() for e in v} | {
    ".rar", ".pdf", ".iso", ".dmg", ".gz", ".bz2", ".xz", ".mp3", ".mp4", ".mkv", ".docx", ".xlsx", ".pptx",
    ".txt", ".csv", ".json", ".xml", ".epub", ".mobi", ".whl", ".jar", ".img", ".bin", ".001", ".z01",
    ".jpg", ".jpeg", ".png", ".webp", ".svg",
})

MAX_BYTES = 49 * 1024 * 1024
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
PART_RE = re.compile(r"(\.part\d+\.rar|\.r\d{2}|\.z\d{2}|\.\d{3})$", re.I)
HEADERS = {"User-Agent": "Mozilla/5.0 (Chanteh file fetcher)"}


def extract_urls(text: str) -> list[str]:
    seen, out = set(), []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(").,;،")
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def normalize_url(url: str) -> str:
    """Convert common cloud-share & repo links into direct-download links."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host in ("drive.google.com", "docs.google.com"):
        m = re.search(r"/d/([\w-]+)", p.path) or re.search(r"[?&]id=([\w-]+)", p.query)
        if m:
            return f"https://drive.usercontent.google.com/download?id={m.group(1)}&export=download&confirm=t"
    if host.endswith("dropbox.com"):
        q = re.sub(r"([?&])dl=0", r"\1dl=1", p.query)
        if "dl=1" not in q:
            q = (q + "&" if q else "") + "dl=1"
        return p._replace(query=q).geturl()
    if host == "github.com" and "/blob/" in p.path:
        return f"https://raw.githubusercontent.com{p.path.replace('/blob/', '/', 1)}"
    if host == "gitlab.com" and "/-/blob/" in p.path:
        return p._replace(path=p.path.replace("/-/blob/", "/-/raw/", 1)).geturl()
    if host == "huggingface.co" and "/blob/" in p.path:
        return p._replace(path=p.path.replace("/blob/", "/resolve/", 1)).geturl()
    if host in ("1drv.ms", "onedrive.live.com") or host.endswith(".sharepoint.com"):
        if "download=1" not in p.query:
            q = (p.query + "&" if p.query else "") + "download=1"
            return p._replace(query=q).geturl()
    if host == "sourceforge.net" and "/files/" in p.path and not p.path.rstrip("/").endswith("/download"):
        if looks_like_file(url):
            return p._replace(path=p.path.rstrip("/") + "/download").geturl()
    if host.endswith("pixeldrain.com") and p.path.startswith("/u/"):
        fid = p.path.split("/u/", 1)[1].strip("/")
        if fid:
            return f"https://pixeldrain.com/api/file/{fid}?download"
    return url


def natural_key(name: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def order_parts(names: list[str]) -> list[int]:
    """Indices in send order: natural order if all look like split parts, else as given."""
    idx = list(range(len(names)))
    if len(names) > 1 and all(PART_RE.search(n) for n in names):
        idx.sort(key=lambda i: natural_key(names[i]))
    return idx


_CTYPE_EXT: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-7z-compressed": ".7z",
    "application/vnd.rar": ".rar",
    "application/x-rar-compressed": ".rar",
    "application/vnd.android.package-archive": ".apk",
    "application/x-msdownload": ".exe",
    "application/gzip": ".gz",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "audio/mpeg": ".mp3",
    "video/mp4": ".mp4",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def filename_from_headers(headers, url: str) -> str:
    cd = headers.get("Content-Disposition", "") if headers else ""
    m = re.search(r"filename\*\s*=\s*[\w-]+'[^']*'([^;]+)", cd, re.I) or re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    if m:
        name = unquote(m.group(1)).strip()
    else:
        name = unquote(Path(urlparse(url).path).name)
    name = name or "file"
    if headers and "." not in Path(name).name:
        ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = _CTYPE_EXT.get(ctype, "")
        if ext:
            name += ext
    return name


def find_os_links(html: str, base_url: str, os_key: str) -> list[str]:
    exts = OS_EXTS[os_key]
    soup = BeautifulSoup(html, "html.parser")
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        path = unquote(urlparse(href).path).lower()
        if path.endswith(exts) and href not in out:
            out.append(href)
    out.sort(key=lambda u: natural_key(unquote(Path(urlparse(u).path).name)))
    return out


def looks_like_file(url: str) -> bool:
    return unquote(urlparse(url).path).lower().endswith(ALL_FILE_EXTS)


def _safe_int(val: str | None) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _timeout(total: int = 300) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=total, connect=12)


MAX_HTML_PROBE_BYTES = 2 * 1024 * 1024


def _gdrive_confirm_url(page_html: str, current_url: str) -> str | None:
    """Extract direct confirmation URL from Google Drive's virus-scan HTML interstitial."""
    soup = BeautifulSoup(page_html, "html.parser")
    form = soup.find("form", id="download-form") or soup.find("form", attrs={"action": re.compile(r"download", re.I)})
    if not form or not form.get("action"):
        return None
    from urllib.parse import urlencode

    params = {
        inp.get("name"): inp.get("value", "")
        for inp in form.find_all("input")
        if inp.get("name")
    }
    if not params:
        return None
    action = urljoin(current_url, form["action"])
    sep = "&" if "?" in action else "?"
    return f"{action}{sep}{urlencode(params)}"


def _mediafire_direct_url(page_html: str, current_url: str) -> str | None:
    """Extract direct download URL from a MediaFire file landing page."""
    soup = BeautifulSoup(page_html, "html.parser")
    btn = soup.find("a", id="downloadButton") or soup.find("a", attrs={"aria-label": re.compile(r"download", re.I)})
    href = (btn.get("href") or "").strip() if btn else ""
    if href and href.startswith(("http://", "https://")) and "mediafire.com/file/" not in href:
        return href
    return None


async def probe(url: str) -> dict:
    """{'is_file', 'name', 'size', 'html'} for a URL (html only when it is a web page)."""
    url = normalize_url(url)
    async with http_session(url, settings.proxy_url, headers=HEADERS, timeout=_timeout(25)) as (s, req_proxy):
        async with s.get(url, proxy=req_proxy, allow_redirects=True) as r:
            r.raise_for_status()
            ctype = r.headers.get("Content-Type", "").lower()
            name = filename_from_headers(r.headers, str(r.url))
            cd = "attachment" in r.headers.get("Content-Disposition", "").lower()
            if "text/html" in ctype and not cd:
                raw = await r.content.read(MAX_HTML_PROBE_BYTES)
                text = raw.decode("utf-8", errors="replace")
                cur = str(r.url)
                if "drive.google" in cur or "drive.usercontent.google.com" in cur:
                    confirm = _gdrive_confirm_url(text, cur)
                    if confirm:
                        return {"is_file": True, "name": name or "gdrive_file", "size": 0, "html": "", "url": confirm}
                if "mediafire.com" in cur:
                    mf_direct = _mediafire_direct_url(text, cur)
                    if mf_direct:
                        mf_name = unquote(Path(urlparse(mf_direct).path).name) or name
                        return {"is_file": True, "name": mf_name, "size": 0, "html": "", "url": mf_direct}
                return {"is_file": False, "name": name, "size": 0, "html": text, "url": cur}
            return {"is_file": True, "name": name, "size": _safe_int(r.headers.get("Content-Length")),
                    "html": "", "url": str(r.url)}


async def _stream_response_to_file(
    r,
    dest: Path,
    max_bytes: int,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    from utils.tg_files import safe_name

    name = safe_name(filename_from_headers(r.headers, str(r.url)))
    declared = _safe_int(r.headers.get("Content-Length"))
    if declared > max_bytes:
        raise ValueError(f"too_big:{declared}")
    target = dest / name
    n = 1
    while target.exists():  # same name twice: separate subfolder keeps the exact name
        target = dest / f"_{n}" / name
        target.parent.mkdir(exist_ok=True)
        n += 1
    total = 0
    with open(target, "wb") as fh:
        async for chunk in r.content.iter_chunked(256 * 1024):
            total += len(chunk)
            if total > max_bytes:
                fh.close()
                target.unlink(missing_ok=True)
                raise ValueError(f"too_big:{total}")
            fh.write(chunk)
            if on_progress is not None:
                try:
                    on_progress(total, declared)
                except Exception:
                    pass
    return target


async def download_file(
    url: str,
    dest: Path,
    max_bytes: int | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Stream to dest/<original filename>. Uses Limit Bypass ceiling (up to 500 MB) unless caller sets max_bytes."""
    if max_bytes is None:
        from utils import limit_bypass

        max_bytes = max(MAX_BYTES, limit_bypass.get_max_bypass_bytes())
    url = normalize_url(url)
    dest.mkdir(parents=True, exist_ok=True)
    async with http_session(url, settings.proxy_url, headers=HEADERS, timeout=_timeout(600)) as (s, req_proxy):
        async with s.get(url, proxy=req_proxy, allow_redirects=True) as r:
            r.raise_for_status()
            ctype = r.headers.get("Content-Type", "").lower()
            cd = "attachment" in r.headers.get("Content-Disposition", "").lower()
            if "text/html" in ctype and not cd and ("drive.google" in str(r.url) or "drive.usercontent.google.com" in str(r.url)):
                html_text = (await r.content.read(MAX_HTML_PROBE_BYTES)).decode("utf-8", errors="replace")
                confirm = _gdrive_confirm_url(html_text, str(r.url))
                if confirm:
                    async with s.get(confirm, proxy=req_proxy, allow_redirects=True) as r2:
                        r2.raise_for_status()
                        return await _stream_response_to_file(r2, dest, max_bytes, on_progress=on_progress)
            if "text/html" in ctype and not cd and "mediafire.com" in str(r.url):
                html_text = (await r.content.read(MAX_HTML_PROBE_BYTES)).decode("utf-8", errors="replace")
                mf_direct = _mediafire_direct_url(html_text, str(r.url))
                if mf_direct:
                    async with s.get(mf_direct, proxy=req_proxy, allow_redirects=True) as r2:
                        r2.raise_for_status()
                        return await _stream_response_to_file(r2, dest, max_bytes, on_progress=on_progress)
            return await _stream_response_to_file(r, dest, max_bytes, on_progress=on_progress)


def _ddgs_search_blocking(query: str, limit: int) -> list[dict]:
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS

    proxy = settings.proxy_url or None
    for eff_proxy in ((proxy, None) if proxy else (None,)):
        try:
            with DDGS(proxy=eff_proxy, timeout=8) as d:
                try:
                    rows = list(d.text(query, max_results=limit, backend="duckduckgo"))
                except TypeError:
                    rows = list(d.text(query, max_results=limit))
                out = [{"title": r.get("title", ""), "href": r.get("href", "")} for r in rows if r.get("href")]
                if out:
                    return out
        except Exception:
            continue
    return []


async def _search_github_repos(name: str, os_key: str, limit: int = 4) -> list[dict]:
    """Search GitHub public repositories (whose /releases/latest yield direct OS binaries)."""
    endpoint = "https://api.github.com/search/repositories"
    q = f"{name} {OS_QUERY_WORD[os_key]}" if os_key in ("android", "ios") else name
    try:
        async with http_session(endpoint, settings.proxy_url, headers=HEADERS, timeout=_timeout(12)) as (s, req_proxy):
            async with s.get(endpoint, params={"q": q, "sort": "stars", "per_page": str(limit)}, proxy=req_proxy) as r:
                if r.status != 200:
                    return []
                data = await r.json(content_type=None)
        return [
            {"title": f"GitHub: {it.get('full_name', '')}", "href": it.get("html_url", "")}
            for it in (data.get("items") or [])[:limit]
            if it.get("html_url")
        ]
    except Exception:
        return []


async def _search_fdroid(name: str, limit: int = 4) -> list[dict]:
    """Search F-Droid free Android app catalog (direct APK download pages)."""
    endpoint = "https://search.f-droid.org/api/search_apps"
    try:
        async with http_session(endpoint, settings.proxy_url, headers=HEADERS, timeout=_timeout(12)) as (s, req_proxy):
            async with s.get(endpoint, params={"q": name}, proxy=req_proxy) as r:
                if r.status != 200:
                    return []
                data = await r.json(content_type=None)
        return [
            {"title": f"F-Droid: {a.get('name', '')}", "href": a.get("url", "")}
            for a in (data.get("apps") or [])[:limit]
            if a.get("url")
        ]
    except Exception:
        return []


async def search_web(name: str, os_key: str, limit: int = 5) -> list[dict]:
    """Combine reliable catalog APIs (F-Droid / GitHub Releases) with web search fallback."""
    results: list[dict] = []
    seen: set[str] = set()

    def _add(items: list[dict]) -> None:
        for it in items:
            href = (it.get("href") or "").strip()
            if href and href not in seen:
                seen.add(href)
                results.append({"title": it.get("title") or href, "href": href})

    if os_key == "android":
        _add(await _search_fdroid(name, limit=3))
    _add(await _search_github_repos(name, os_key, limit=3))
    if len(results) < limit:
        query = f"{name} download {OS_QUERY_WORD[os_key]}"
        try:
            _add(await asyncio.to_thread(_ddgs_search_blocking, query, limit))
        except Exception:
            pass
    return results[:limit]


_GH_REPO_RE = re.compile(r"^/([^/]+)/([^/]+?)(?:/(?:releases(?:/tag/([^/]+))?)?)?/?$", re.I)


_OS_EXCLUDE_TOKENS: dict[str, tuple[str, ...]] = {
    "windows": ("linux", "macos", "darwin", "osx", "ubuntu", "debian", "freebsd", "android", "ios"),
    "linux": ("win32", "win64", "windows", "macos", "darwin", "osx", "android", "ios"),
    "android": ("windows", "linux", "macos", "darwin", "ios"),
    "ios": ("windows", "linux", "android", "macos"),
}


def _filter_assets_for_os(assets: list[dict], os_key: str) -> list[dict]:
    """Filter GitHub release assets by OS extension and drop obvious wrong-OS archives."""
    exts = OS_EXTS[os_key]
    matched: list[dict] = []
    for asset in assets:
        name = asset.get("name") or ""
        dl_url = asset.get("browser_download_url") or ""
        if dl_url and name.lower().endswith(exts):
            matched.append({"url": dl_url, "name": name, "size": _safe_int(asset.get("size"))})
    if not matched:
        return []
    bad_tokens = _OS_EXCLUDE_TOKENS.get(os_key, ())
    clean = [m for m in matched if not any(tok in m["name"].lower() for tok in bad_tokens)]
    chosen = clean or matched
    chosen.sort(key=lambda x: natural_key(x["name"]))
    return chosen[:10]


async def _plan_github_release(url: str, os_key: str) -> list[dict] | None:
    """Resolve GitHub repo or /releases page directly via GitHub public Releases API."""
    p = urlparse(url)
    if (p.hostname or "").lower() != "github.com":
        return None
    if "/blob/" in p.path or "/releases/download/" in p.path:
        return None
    m = _GH_REPO_RE.match(p.path)
    if not m:
        return None
    owner, repo, tag = m.group(1), m.group(2), m.group(3)
    if owner.lower() in ("search", "topics", "explore", "settings", "login"):
        return None
    api_url = (
        f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
        if tag
        else f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    )
    data = None
    try:
        async with http_session(api_url, settings.proxy_url, headers=HEADERS, timeout=_timeout(15)) as (s, req_proxy):
            async with s.get(api_url, proxy=req_proxy) as r:
                if r.status == 200:
                    data = await r.json(content_type=None)
                elif r.status == 404 and not tag:
                    # Prerelease-only repos return 404 on /releases/latest -> check recent releases
                    list_url = f"https://api.github.com/repos/{owner}/{repo}/releases"
                    async with s.get(list_url, params={"per_page": "3"}, proxy=req_proxy) as r2:
                        if r2.status == 200:
                            rels = await r2.json(content_type=None)
                            for rel in rels or []:
                                if not rel.get("draft") and rel.get("assets"):
                                    data = rel
                                    break
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    matched = _filter_assets_for_os(data.get("assets") or [], os_key)
    return matched if matched else None


async def plan_from_url(url: str, os_key: str) -> list[dict]:
    """Resolve a user URL (direct file, GitHub release, or web page) into [{url,name,size}] entries."""
    gh_plan = await _plan_github_release(url, os_key)
    if gh_plan:
        return gh_plan
    info = await probe(url)
    if info["is_file"]:
        return [{"url": info["url"], "name": info["name"], "size": info["size"]}]
    links = find_os_links(info["html"], info["url"], os_key)
    return [{"url": u, "name": unquote(Path(urlparse(u).path).name), "size": 0} for u in links[:10]]

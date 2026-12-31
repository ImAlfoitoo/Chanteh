"""Real GitHub Git/Pages REST hosting; atomic commits and per-site ownership.

No expiration, fake URLs, force-pushes, executable server code or credential logs.
Every user's site lives in an opaque, independently deletable folder. A live URL
is exposed only after its unique deployment marker and HTML return HTTP 200.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
import re
import stat
import uuid
import zipfile

import aiohttp

from core.config import settings
from database import db
from utils.http import http_session

BRANCH = "chanteh-pages"
MAX_FILES, MAX_TOTAL, MAX_FILE = 150, 40 * 1024 * 1024, 10 * 1024 * 1024
STATIC_EXTS = frozenset(".html .htm .css .js .mjs .json .map .txt .xml .svg .png .jpg .jpeg .gif .webp .avif .ico .woff .woff2 .ttf .otf .wasm .webmanifest .pdf .mp4 .webm .mp3 .ogg .wav .csv".split())
_LOCKS: dict[tuple[int, str, str], asyncio.Lock] = {}


class HostingError(ValueError):
    pass


class NotConfigured(HostingError):
    pass


class GitHubError(HostingError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"GitHub HTTP {status}")


@dataclass(frozen=True)
class HostingConfig:
    token: str = field(repr=False)
    username: str
    repo: str


def config() -> HostingConfig:
    token, owner, repo = settings.github_token, settings.github_username, settings.github_pages_repo
    if not token or not owner or not repo:
        raise NotConfigured("اتصال میزبانی GitHub هنوز توسط مدیر ربات تنظیم نشده است.")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", owner) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", repo):
        raise NotConfigured("نام حساب یا مخزن میزبانی معتبر نیست؛ به مدیر ربات اطلاع دهید.")
    return HostingConfig(token, owner, repo)


def prepare_bundle(path: Path) -> dict[str, bytes]:
    """Read bounded bytes without extracting ZIPs; reject traversal, secrets and symlinks."""
    files = {}
    if path.suffix.lower() in (".html", ".htm"):
        if not 0 < path.stat().st_size <= MAX_FILE:
            raise HostingError("فایل HTML باید خالی نباشد و حداکثر ۱۰ مگابایت باشد.")
        files["index.html"] = path.read_bytes()
    elif path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                entries = archive.infolist()
                if len(entries) > MAX_FILES * 2:
                    raise HostingError("تعداد فایل‌های بسته زیاد است؛ فقط فایل‌های نهایی سایت را بفرستید.")
                total = 0
                for entry in entries:
                    # zipfile normalizes Windows separators in .filename; inspect original bytes' name.
                    name = entry.orig_filename
                    normalized = PurePosixPath(name)
                    if ("\\" in name or name.startswith("/") or re.search(r"[\x00-\x1f:]", name)
                            or any(part in ("", ".", "..") for part in name.rstrip("/").split("/"))
                            or stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1):
                        raise HostingError("بسته ZIP مسیر نامعتبر، پیوند فایل یا رمز دارد.")
                    if entry.is_dir():
                        continue
                    if "__MACOSX" in normalized.parts or normalized.name == ".DS_Store":
                        continue
                    if any(part.startswith(".") for part in normalized.parts) or normalized.suffix.lower() not in STATIC_EXTS:
                        raise HostingError("بسته فقط باید فایل‌های عمومی سایت باشد؛ فایل پنهان، تنظیمات خصوصی یا برنامه سمت سرور را بردارید.")
                    if entry.file_size > MAX_FILE or total + entry.file_size > MAX_TOTAL or len(files) >= MAX_FILES:
                        raise HostingError("بسته باید حداکثر ۱۵۰ فایل، هر فایل تا ۱۰ و مجموع تا ۴۰ مگابایت باشد.")
                    if entry.file_size > max(1, entry.compress_size) * 250:
                        raise HostingError("فشرده‌سازی این بسته بیش از حد است؛ فایل‌های نهایی کوچک‌تری بفرستید.")
                    if name.casefold() in {key.casefold() for key in files}:
                        raise HostingError("نام فایل تکراری در بسته وجود دارد.")
                    buf = bytearray()
                    with archive.open(entry) as stream:
                        while chunk := stream.read(64 * 1024):
                            buf.extend(chunk)
                            if len(buf) > MAX_FILE or (total + len(buf)) > MAX_TOTAL:
                                raise HostingError("حجم واقعی فایل‌های بسته از سقف مجاز (۱۰ مگابایت هر فایل / ۴۰ مگابایت کل) بیشتر است.")
                    total += len(buf)
                    files[name] = bytes(buf)
        except zipfile.BadZipFile as exc:
            raise HostingError("بسته ZIP سالم نیست.") from exc
        if "index.html" not in files:
            roots = {PurePosixPath(name).parts[0] for name in files}
            if len(roots) == 1 and f"{next(iter(roots))}/index.html" in files:
                prefix = next(iter(roots)) + "/"
                files = {name[len(prefix):]: body for name, body in files.items()}
            else:
                raise HostingError("فایل اصلی بسته باید index.html باشد.")
    else:
        raise HostingError("یک فایل HTML یا بسته ZIP سایت بفرستید.")
    if not files.get("index.html"):
        raise HostingError("صفحه index.html خالی است.")
    if any(name.casefold() == "chanteh-deployment.txt" for name in files):
        raise HostingError("نام chanteh-deployment.txt برای بررسی انتشار رزرو شده است.")
    return files


class GitHubPages:
    api_origin = "https://api.github.com"

    def __init__(self, cfg: HostingConfig | None = None):
        self.cfg = cfg or config()
        self.root = f"/repos/{self.cfg.username}/{self.cfg.repo}"

    async def request(self, method: str, path: str, body: dict | None = None, *, missing_ok=False):
        url = self.api_origin + path
        headers = {"Authorization": f"Bearer {self.cfg.token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "Chanteh-static-host"}
        try:
            async with http_session(url, settings.proxy_url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as (session, proxy):
                async with session.request(method, url, json=body, proxy=proxy, allow_redirects=False) as response:
                    if response.status == 404 and missing_ok:
                        return None
                    if response.status not in (200, 201, 202, 204):
                        raise GitHubError(response.status)
                    return await response.json() if response.status != 204 else {}
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise HostingError("ارتباط با میزبان برقرار نشد؛ از «سایت‌های من» دوباره بررسی کنید.") from None

    async def setup(self):
        me = await self.request("GET", "/user")
        if me.get("login", "").casefold() != self.cfg.username.casefold():
            raise NotConfigured("حساب کلید دسترسی با حساب میزبانی یکسان نیست.")
        repo = await self.request("GET", self.root, missing_ok=True)
        if repo is None:
            repo = await self.request("POST", "/user/repos", {"name": self.cfg.repo, "private": False, "auto_init": True})
        if repo.get("private"):
            raise NotConfigured("برای میزبانی رایگان، مخزن عمومی جداگانه انتخاب کنید.")
        pages = await self.request("GET", self.root + "/pages", missing_ok=True)
        if pages and (pages.get("source", {}).get("branch") != BRANCH or pages.get("source", {}).get("path") != "/"):
            raise NotConfigured("این مخزن سایت دیگری دارد؛ برای چنته یک مخزن جداگانه انتخاب کنید.")
        branch = await self.request("GET", self.root + f"/git/ref/heads/{BRANCH}", missing_ok=True)
        if branch is None:
            default = await self.request("GET", self.root + f"/git/ref/heads/{repo['default_branch']}")
            try:
                await self.request("POST", self.root + "/git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": default["object"]["sha"]})
            except GitHubError as exc:
                if exc.status != 422:
                    raise
                await self.request("GET", self.root + f"/git/ref/heads/{BRANCH}")
        return pages

    async def commit(self, changes: list[dict], title: str) -> str:
        # Optimistic ref update preserves commits made by other clients/processes.
        for attempt in range(3):
            ref = await self.request("GET", self.root + f"/git/ref/heads/{BRANCH}")
            parent = ref["object"]["sha"]
            commit = await self.request("GET", self.root + f"/git/commits/{parent}")
            tree = await self.request("POST", self.root + "/git/trees", {"base_tree": commit["tree"]["sha"], "tree": changes})
            created = await self.request("POST", self.root + "/git/commits", {"message": title, "tree": tree["sha"], "parents": [parent]})
            try:
                await self.request("PATCH", self.root + f"/git/refs/heads/{BRANCH}", {"sha": created["sha"], "force": False})
                return created["sha"]
            except GitHubError as exc:
                if exc.status not in (409, 422) or attempt == 2:
                    raise
        raise HostingError("انتشار هم‌زمان کامل نشد؛ دوباره تلاش کنید.")

    def lock(self):
        key = (id(asyncio.get_running_loop()), self.cfg.username, self.cfg.repo)
        return _LOCKS.setdefault(key, asyncio.Lock())

    async def publish(self, user_id: int, path: Path) -> dict:
        files = await asyncio.to_thread(prepare_bundle, path)
        site_id, marker = uuid.uuid4().hex[:16], uuid.uuid4().hex
        async with self.lock():
            pages = await self.setup()
            await db.hosted_site_create(site_id, user_id, path.stem[:80], self.cfg.username, self.cfg.repo, BRANCH)
            changes = [{"path": ".nojekyll", "mode": "100644", "type": "blob", "content": ""}]
            files["chanteh-deployment.txt"] = marker.encode()
            for name, content in files.items():
                blob = await self.request("POST", self.root + "/git/blobs", {"content": base64.b64encode(content).decode(), "encoding": "base64"})
                changes.append({"path": f"sites/{site_id}/{name}", "mode": "100644", "type": "blob", "sha": blob["sha"]})
            sha = await self.commit(changes, f"Publish Chanteh site {site_id}")
            await db.hosted_site_update(user_id, site_id, status="building", commit_sha=sha, marker=marker)
            if pages is None:
                await self.request("POST", self.root + "/pages", {"build_type": "legacy", "source": {"branch": BRANCH, "path": "/"}})
            await self.request("POST", self.root + "/pages/builds", {})
        return await self.status(user_id, site_id)

    async def owned(self, user_id, site_id):
        site = await db.hosted_site_get(user_id, site_id)
        if not site or not re.fullmatch(r"[a-f0-9]{16}", site_id):
            raise HostingError("این سایت متعلق به شما نیست یا پیدا نشد.")
        if (site["owner"], site["repo"], site["branch"]) != (self.cfg.username, self.cfg.repo, BRANCH):
            raise NotConfigured("تنظیمات میزبان این سایت تغییر کرده؛ به مدیر ربات اطلاع دهید.")
        return site

    def public_url(self, site_id):
        repo = "" if self.cfg.repo.casefold() == f"{self.cfg.username}.github.io".casefold() else self.cfg.repo + "/"
        return f"https://{self.cfg.username.lower()}.github.io/{repo}sites/{site_id}/"

    async def public_get(self, url):
        try:
            # Authentication is NEVER sent to the public website/CDN.
            async with http_session(url, settings.proxy_url, timeout=aiohttp.ClientTimeout(total=8)) as (session, proxy):
                async with session.get(url, proxy=proxy, allow_redirects=False) as response:
                    return response.status, await response.content.read(512)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return 0, b""

    async def status(self, user_id: int, site_id: str) -> dict:
        site = await self.owned(user_id, site_id)
        if site["status"] in ("deleted", "deleting", "prepared"):
            return site
        pages = await self.request("GET", self.root + "/pages", missing_ok=True)
        if pages is None:
            await self.request("POST", self.root + "/pages", {"build_type": "legacy", "source": {"branch": BRANCH, "path": "/"}})
            await self.request("POST", self.root + "/pages/builds", {})
        elif pages.get("source", {}).get("branch") != BRANCH or pages.get("source", {}).get("path") != "/":
            raise NotConfigured("تنظیمات انتشار مخزن تغییر کرده؛ به مدیر ربات اطلاع دهید.")
        build = await self.request("GET", self.root + "/pages/builds/latest", missing_ok=True)
        url = self.public_url(site_id)
        marker_status, marker = await self.public_get(url + "chanteh-deployment.txt?deployment=" + site["deployment_marker"])
        index_status, _ = await self.public_get(url)
        status = "live" if marker_status == index_status == 200 and marker.decode(errors="replace").strip() == site["deployment_marker"] else "failed" if build and build.get("status") == "errored" else "building"
        await db.hosted_site_update(user_id, site_id, status=status, commit_sha=site["commit_sha"], marker=site["deployment_marker"], live_url=url if status == "live" else "")
        return await self.owned(user_id, site_id)

    async def delete(self, user_id: int, site_id: str) -> dict:
        async with self.lock():
            site = await self.owned(user_id, site_id)
            if site["status"] == "deleted":
                return site
            ref = await self.request("GET", self.root + f"/git/ref/heads/{BRANCH}")
            current = await self.request("GET", self.root + f"/git/commits/{ref['object']['sha']}")
            tree = await self.request("GET", self.root + f"/git/trees/{current['tree']['sha']}?recursive=1")
            if tree.get("truncated"):
                raise HostingError("فهرست میزبان کامل دریافت نشد؛ حذف انجام نشد.")
            prefix = f"sites/{site_id}/"
            changes = [{"path": row["path"], "mode": "100644", "type": "blob", "sha": None}
                       for row in tree["tree"] if row.get("type") == "blob" and row["path"].startswith(prefix)]
            sha = await self.commit(changes, f"Delete Chanteh site {site_id}") if changes else site["commit_sha"]
            await db.hosted_site_update(user_id, site_id, status="deleted", commit_sha=sha)
            await self.request("POST", self.root + "/pages/builds", {})
            return await self.owned(user_id, site_id)

"""Real Cloudflare Pages (static sites) & Cloudflare Workers (24/7 Telegram Bot + Webhook) deployers.

Security invariants:
- User API tokens and Telegram bot tokens are held ONLY ephemerally in memory during the deploy call.
- Tokens use ``repr=False`` on dataclasses, are NEVER logged, and NEVER stored in SQLite or public repos.
- Worker bot deployments bind ``BOT_TOKEN`` and ``WEBHOOK_SECRET`` as encrypted Cloudflare ``secret_text``
  bindings (never embedded in JavaScript source) and register Telegram ``setWebhook`` with ``secret_token``.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import mimetypes
import re
import secrets
import uuid

import aiohttp

from core.config import settings
from database import db
from utils.http import http_session

MAX_WORKER_SCRIPT_BYTES = 1024 * 1024  # 1 MiB ES module limit
_ACCOUNT_ID_RE = re.compile(r"^[a-fA-F0-9]{32}$")
_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")
_BOT_TOKEN_RE = re.compile(r"^\d{6,15}:[A-Za-z0-9_-]{25,64}$")


class CloudflareError(ValueError):
    """Raised when a Cloudflare API or Telegram setWebhook call fails cleanly."""

    def __init__(self, message: str, *, status: int = 0):
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class CloudflareConfig:
    token: str = field(repr=False)
    account_id: str
    pages_project: str = ""


@dataclass(frozen=True)
class PagesDeployResult:
    site_id: str
    project_name: str
    deployment_id: str
    live_url: str
    file_count: int


@dataclass(frozen=True)
class WorkerDeployResult:
    site_id: str
    worker_name: str
    worker_url: str
    webhook_url: str
    webhook_set: bool
    template_id: str


def default_cloudflare_config() -> CloudflareConfig | None:
    token = (getattr(settings, "cloudflare_api_token", "") or "").strip()
    account_id = (getattr(settings, "cloudflare_account_id", "") or "").strip()
    project = (getattr(settings, "cloudflare_pages_project", "") or "").strip()
    if token and _ACCOUNT_ID_RE.match(account_id):
        return CloudflareConfig(token=token, account_id=account_id.lower(), pages_project=project)
    return None


def validate_account_id(raw: str) -> str:
    val = (raw or "").strip().lower()
    if not _ACCOUNT_ID_RE.match(val):
        raise CloudflareError("شناسهٔ اکانت کلودفلر (Account ID) باید دقیقاً ۳۲ کاراکتر هگزادسیمال باشد.")
    return val


def validate_cf_token(raw: str) -> str:
    val = (raw or "").strip()
    if len(val) < 20 or len(val) > 256 or any(ch.isspace() for ch in val):
        raise CloudflareError("توکن API کلودفلر معتبر نیست؛ لطفاً توکن کامل را بدون فاصله ارسال کنید.")
    return val


def validate_bot_token(raw: str) -> str:
    val = (raw or "").strip()
    if not _BOT_TOKEN_RE.match(val):
        raise CloudflareError("توکن ربات تلگرام (از @BotFather) معتبر نیست؛ ساختار صحیح مانند 123456:ABC... است.")
    return val


def normalize_slug(raw: str, *, fallback_prefix: str = "chanteh") -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", (raw or "").strip().lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:48].strip("-")
    if len(cleaned) < 2 or not _SLUG_RE.match(cleaned):
        cleaned = f"{fallback_prefix}-{uuid.uuid4().hex[:8]}"
    return cleaned


def validate_worker_script(raw: bytes | str) -> str:
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not data or len(data) > MAX_WORKER_SCRIPT_BYTES:
        raise CloudflareError("اسکریپت Worker باید غیرخالی و حداکثر ۱ مگابایت باشد.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CloudflareError("فایل Worker باید متن UTF-8 معتبر (.js یا .mjs) باشد.") from exc
    if "export default" not in text:
        raise CloudflareError("فایل Worker باید ساختار ES Module (export default { async fetch(...) }) داشته باشد؛ اسکریپت‌های قدیمی Service Worker پشتیبانی نمی‌شوند.")
    return text


# ---------- Ready-to-deploy 24/7 Telegram Bot ES Module Worker Templates ----------

_WORKER_SEC_HELPERS = """function escHtml(v) {
  return String(v ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function safeEqual(a, b) {
  const enc = new TextEncoder();
  const x = enc.encode(String(a || ""));
  const y = enc.encode(String(b || ""));
  let diff = x.length ^ y.length;
  const n = Math.max(x.length, y.length);
  for (let i = 0; i < n; i++) diff |= (x[i] || 0) ^ (y[i] || 0);
  return diff === 0;
}
"""

BOT_TEMPLATES: dict[str, dict[str, str]] = {
    "welcome": {
        "title": "👋 ربات خوش‌آمدگویی و معرفی",
        "desc": "پاسخ خودکار به /start و /help با کارت معرفی فارسی و بررسی امن Webhook Secret",
        "script": _WORKER_SEC_HELPERS + """export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return new Response(JSON.stringify({ ok: true, bot: env.BOT_TITLE || "Chanteh Worker Bot" }), {
        headers: { "content-type": "application/json; charset=utf-8" },
      });
    }
    if (request.method !== "POST" || url.pathname !== "/webhook") {
      return new Response("Not Found", { status: 404 });
    }
    const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!env.WEBHOOK_SECRET || !safeEqual(secret, env.WEBHOOK_SECRET)) {
      return new Response("Forbidden", { status: 403 });
    }
    const update = await request.json().catch(() => null);
    const msg = update?.message;
    if (!msg?.chat?.id) return new Response("ok");
    const text = (msg.text || "").trim();
    const title = escHtml(env.BOT_TITLE || "ربات هوشمند شما");
    const reply = text.startsWith("/help")
      ? `<b>راهنمای ${title}</b>\\n<blockquote>این ربات به‌صورت ۲۴ ساعته روی Cloudflare Workers فعال است.</blockquote>`
      : `<b>سلام! به ${title} خوش آمدید 👋</b>\\n<blockquote>پیام شما دریافت شد. این ربات بدون سرور VPS و به‌صورت ۲۴/۷ فعال است.</blockquote>`;
    await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendMessage`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ chat_id: msg.chat.id, text: reply, parse_mode: "HTML" }),
    });
    return new Response("ok");
  },
};
""",
    },
    "support": {
        "title": "🎧 ربات پشتیبانی و تیکت",
        "desc": "دریافت پیام کاربران و ارسال خودکار به ادمین (یا ثبت تیکت فوری) به‌صورت ۲۴ ساعته",
        "script": _WORKER_SEC_HELPERS + """export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return new Response(JSON.stringify({ ok: true, mode: "support", bot: env.BOT_TITLE || "Support Bot" }), {
        headers: { "content-type": "application/json; charset=utf-8" },
      });
    }
    if (request.method !== "POST" || url.pathname !== "/webhook") {
      return new Response("Not Found", { status: 404 });
    }
    const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!env.WEBHOOK_SECRET || !safeEqual(secret, env.WEBHOOK_SECRET)) {
      return new Response("Forbidden", { status: 403 });
    }
    const update = await request.json().catch(() => null);
    const msg = update?.message;
    if (!msg?.chat?.id) return new Response("ok");
    const api = `https://api.telegram.org/bot${env.BOT_TOKEN}`;
    const text = (msg.text || "").trim();
    const title = escHtml(env.BOT_TITLE || "ما");
    if (text === "/start") {
      await fetch(`${api}/sendMessage`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          chat_id: msg.chat.id,
          parse_mode: "HTML",
          text: `<b>🎧 پشتیبانی ${title}</b>\\n<blockquote>پیام یا سوال خود را همینجا بنویسید تا به تیم پشتیبانی منتقل شود.</blockquote>`,
        }),
      });
      return new Response("ok");
    }
    if (env.ADMIN_CHAT_ID) {
      const sender = escHtml(msg.from?.username ? `@${msg.from.username}` : `${msg.from?.id || "?"}`);
      await fetch(`${api}/sendMessage`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          chat_id: env.ADMIN_CHAT_ID,
          parse_mode: "HTML",
          text: `📩 <b>پیام جدید از ${sender}</b> (<code>${escHtml(msg.chat.id)}</code>)\\n<blockquote>${escHtml(text)}</blockquote>`,
        }),
      });
    }
    await fetch(`${api}/sendMessage`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        chat_id: msg.chat.id,
        parse_mode: "HTML",
        text: "✅ <b>پیام شما ثبت شد.</b> در اسرع وقت پاسخ دریافت خواهید کرد.",
      }),
    });
    return new Response("ok");
  },
};
""",
    },
    "linkhub": {
        "title": "🔗 ربات کارت ویزیت و لینکدونی",
        "desc": "نمایش دکمه‌های شیشه‌ای معرفی شبکه‌های اجتماعی، وب‌سایت و ارتباط مستقیم",
        "script": _WORKER_SEC_HELPERS + """export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return new Response(JSON.stringify({ ok: true, mode: "linkhub", bot: env.BOT_TITLE || "LinkHub Bot" }), {
        headers: { "content-type": "application/json; charset=utf-8" },
      });
    }
    if (request.method !== "POST" || url.pathname !== "/webhook") {
      return new Response("Not Found", { status: 404 });
    }
    const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!env.WEBHOOK_SECRET || !safeEqual(secret, env.WEBHOOK_SECRET)) {
      return new Response("Forbidden", { status: 403 });
    }
    const update = await request.json().catch(() => null);
    const msg = update?.message;
    if (!msg?.chat?.id) return new Response("ok");
    const title = escHtml(env.BOT_TITLE || "کارت دیجیتال من");
    const rawSite = String(env.SITE_URL || "https://t.me").trim();
    const siteUrl = /^https?:\\/\\//i.test(rawSite) ? rawSite : "https://t.me";
    await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendMessage`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        chat_id: msg.chat.id,
        parse_mode: "HTML",
        text: `<b>✨ ${title}</b>\\n<blockquote>راه‌های ارتباطی و لینک‌های رسمی ما از طریق دکمه‌های زیر در دسترس است.</blockquote>`,
        reply_markup: {
          inline_keyboard: [[{ text: "🌐 وب‌سایت رسمی", url: siteUrl }]],
        },
      }),
    });
    return new Response("ok");
  },
};
""",
    },
}


class CloudflarePagesDeployer:
    """Deploys static bundles to Cloudflare Pages via Direct Upload REST API."""

    api_origin = "https://api.cloudflare.com/client/v4"

    def __init__(self, cfg: CloudflareConfig):
        self.cfg = CloudflareConfig(
            token=validate_cf_token(cfg.token),
            account_id=validate_account_id(cfg.account_id),
            pages_project=cfg.pages_project,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | list | None = None,
        data=None,
        missing_ok: bool = False,
        bearer_override: str | None = None,
    ):
        url = self.api_origin.rstrip("/") + path
        token = bearer_override if bearer_override is not None else self.cfg.token
        headers = {"Authorization": f"Bearer {token}", "User-Agent": "Chanteh-Cloudflare-Deploy/2.0"}
        try:
            async with http_session(url, settings.proxy_url, headers=headers, timeout=aiohttp.ClientTimeout(total=45)) as (session, proxy):
                async with session.request(method, url, json=json_body, data=data, proxy=proxy, allow_redirects=False) as resp:
                    if resp.status == 404 and missing_ok:
                        return None
                    payload = await resp.json(content_type=None)
                    if resp.status not in (200, 201, 202) or not payload.get("success", False):
                        errs = payload.get("errors") if isinstance(payload, dict) else None
                        detail = (errs[0].get("message") if isinstance(errs, list) and errs and isinstance(errs[0], dict) else f"HTTP {resp.status}")
                        raise CloudflareError(f"خطای کلودفلر Pages: {detail}", status=resp.status)
                    return payload.get("result")
        except CloudflareError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise CloudflareError("ارتباط با Cloudflare Pages برقرار نشد؛ توکن و دسترسی Pages:Edit را بررسی کنید.") from None

    async def publish(self, user_id: int, files: dict[str, bytes], *, project_name: str = "", title: str = "سایت کلودفلر") -> PagesDeployResult:
        project = normalize_slug(project_name or self.cfg.pages_project or title, fallback_prefix="chanteh-site")
        acct = self.cfg.account_id
        existing = await self._request("GET", f"/accounts/{acct}/pages/projects/{project}", missing_ok=True)
        if existing is None:
            await self._request(
                "POST",
                f"/accounts/{acct}/pages/projects",
                json_body={"name": project, "production_branch": "main"},
            )

        # Cloudflare Pages v4 3-step Direct Upload:
        #   1) GET /accounts/{acct}/pages/projects/{project}/upload-token -> JWT
        #   2) POST /pages/assets/upload (base64 + real MIME, deduplicated hashes)
        #   3) POST /pages/assets/upsert-hashes
        #   4) POST /accounts/{acct}/pages/projects/{project}/deployments (manifest)
        token_res = await self._request("GET", f"/accounts/{acct}/pages/projects/{project}/upload-token")
        upload_jwt = str((token_res or {}).get("jwt") or "").strip()
        if not upload_jwt:
            raise CloudflareError("توکن آپلود فایل‌های Cloudflare Pages دریافت نشد.")

        manifest: dict[str, str] = {}
        upload_items: list[dict] = []
        seen_hashes: set[str] = set()
        for rel_name, content in files.items():
            clean_path = "/" + rel_name.lstrip("/")
            digest = hashlib.sha256(content).hexdigest()[:32]
            manifest[clean_path] = digest
            if digest not in seen_hashes:
                seen_hashes.add(digest)
                mime, _ = mimetypes.guess_type(rel_name)
                upload_items.append({
                    "key": digest,
                    "value": base64.b64encode(content).decode("ascii"),
                    "metadata": {"contentType": mime or "application/octet-stream"},
                    "base64": True,
                })

        if upload_items:
            await self._request("POST", "/pages/assets/upload", json_body=upload_items, bearer_override=upload_jwt)
        await self._request("POST", "/pages/assets/upsert-hashes", json_body={"hashes": list(seen_hashes)}, bearer_override=upload_jwt)

        form = aiohttp.FormData()
        form.add_field("manifest", json.dumps(manifest), content_type="application/json")
        result = await self._request("POST", f"/accounts/{acct}/pages/projects/{project}/deployments", data=form)
        deploy_id = str((result or {}).get("id") or uuid.uuid4().hex[:12])
        live_url = str((result or {}).get("url") or f"https://{project}.pages.dev")
        site_id = uuid.uuid4().hex[:16]
        await db.hosted_site_create(site_id, user_id, title[:80], "cloudflare-pages", project, "main")
        await db.hosted_site_update(user_id, site_id, status="live", commit_sha=deploy_id[:40], marker="cf-pages", live_url=live_url)
        return PagesDeployResult(
            site_id=site_id,
            project_name=project,
            deployment_id=deploy_id,
            live_url=live_url,
            file_count=len(files),
        )


class CloudflareWorkerBotDeployer:
    """Deploys a 24/7 Telegram Bot ES module to Cloudflare Workers + registers Telegram setWebhook."""

    api_origin = "https://api.cloudflare.com/client/v4"
    telegram_api_origin = "https://api.telegram.org"

    def __init__(self, cfg: CloudflareConfig):
        self.cfg = CloudflareConfig(
            token=validate_cf_token(cfg.token),
            account_id=validate_account_id(cfg.account_id),
        )

    async def _cf_request(self, method: str, path: str, *, json_body: dict | None = None, data=None, missing_ok: bool = False):
        url = self.api_origin.rstrip("/") + path
        headers = {"Authorization": f"Bearer {self.cfg.token}", "User-Agent": "Chanteh-Cloudflare-Worker/2.0"}
        try:
            async with http_session(url, settings.proxy_url, headers=headers, timeout=aiohttp.ClientTimeout(total=45)) as (session, proxy):
                async with session.request(method, url, json=json_body, data=data, proxy=proxy, allow_redirects=False) as resp:
                    if resp.status == 404 and missing_ok:
                        return None
                    payload = await resp.json(content_type=None)
                    if resp.status not in (200, 201, 202) or not payload.get("success", False):
                        errs = payload.get("errors") if isinstance(payload, dict) else None
                        detail = (errs[0].get("message") if isinstance(errs, list) and errs and isinstance(errs[0], dict) else f"HTTP {resp.status}")
                        raise CloudflareError(f"خطای کلودفلر Workers: {detail}", status=resp.status)
                    return payload.get("result")
        except CloudflareError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise CloudflareError("ارتباط با Cloudflare Workers برقرار نشد؛ توکن و دسترسی Workers Scripts:Edit را بررسی کنید.") from None

    async def _set_telegram_webhook(self, bot_token: str, webhook_url: str, webhook_secret: str) -> bool:
        url = f"{self.telegram_api_origin.rstrip('/')}/bot{bot_token}/setWebhook"
        body = {
            "url": webhook_url,
            "secret_token": webhook_secret,
            "drop_pending_updates": True,
        }
        try:
            async with http_session(url, settings.proxy_url, timeout=aiohttp.ClientTimeout(total=20)) as (session, proxy):
                async with session.post(url, json=body, proxy=proxy, allow_redirects=False) as resp:
                    payload = await resp.json(content_type=None)
                    return resp.status == 200 and bool(isinstance(payload, dict) and payload.get("ok"))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return False

    async def deploy_bot(
        self,
        user_id: int,
        worker_name: str,
        script_js: str,
        bot_token: str,
        *,
        bot_title: str = "ربات کلودفلر",
        template_id: str = "custom",
        extra_vars: dict[str, str] | None = None,
    ) -> WorkerDeployResult:
        clean_name = normalize_slug(worker_name, fallback_prefix="chanteh-bot")
        clean_script = validate_worker_script(script_js)
        clean_bot_token = validate_bot_token(bot_token)
        webhook_secret = secrets.token_urlsafe(24)
        acct = self.cfg.account_id

        # 1. Discover the account's *.workers.dev subdomain
        sub_info = await self._cf_request("GET", f"/accounts/{acct}/workers/subdomain", missing_ok=True)
        subdomain = str((sub_info or {}).get("subdomain") or "").strip()
        if not subdomain:
            raise CloudflareError("زیردامنه workers.dev در اکانت کلودفلر شما فعال نیست؛ ابتدا از داشبورد Cloudflare آن را بسازید.")

        # 2. Upload ES module + encrypted secret bindings (BOT_TOKEN & WEBHOOK_SECRET stay server-side secrets)
        bindings: list[dict[str, str]] = [
            {"type": "secret_text", "name": "BOT_TOKEN", "text": clean_bot_token},
            {"type": "secret_text", "name": "WEBHOOK_SECRET", "text": webhook_secret},
            {"type": "plain_text", "name": "BOT_TITLE", "text": (bot_title or clean_name)[:80]},
        ]
        for k, v in (extra_vars or {}).items():
            if re.fullmatch(r"[A-Z][A-Z0-9_]{1,31}", k) and v:
                bindings.append({"type": "plain_text", "name": k, "text": str(v)[:256]})

        metadata = {
            "main_module": "worker.mjs",
            "compatibility_date": "2026-01-01",
            "bindings": bindings,
        }
        form = aiohttp.FormData()
        form.add_field("metadata", json.dumps(metadata), content_type="application/json")
        form.add_field("worker.mjs", clean_script.encode("utf-8"), filename="worker.mjs", content_type="application/javascript+module")

        await self._cf_request("PUT", f"/accounts/{acct}/workers/scripts/{clean_name}", data=form)

        # 3. Enable public workers.dev route
        await self._cf_request(
            "POST",
            f"/accounts/{acct}/workers/scripts/{clean_name}/subdomain",
            json_body={"enabled": True},
        )

        worker_url = f"https://{clean_name}.{subdomain}.workers.dev"
        webhook_url = f"{worker_url}/webhook"

        # 4. Register Telegram Webhook automatically using the ephemeral token + secret
        webhook_ok = await self._set_telegram_webhook(clean_bot_token, webhook_url, webhook_secret)

        # 5. Store ONLY non-secret metadata in SQLite
        site_id = uuid.uuid4().hex[:16]
        await db.hosted_site_create(site_id, user_id, f"🤖 {bot_title[:68]}", "cloudflare-worker", clean_name, "workers")
        await db.hosted_site_update(
            user_id,
            site_id,
            status="live" if webhook_ok else "building",
            commit_sha=template_id[:32],
            marker="cf-worker",
            live_url=worker_url,
        )
        return WorkerDeployResult(
            site_id=site_id,
            worker_name=clean_name,
            worker_url=worker_url,
            webhook_url=webhook_url,
            webhook_set=webhook_ok,
            template_id=template_id,
        )

"""Expanded Mini App JSON API routes: live tool catalog, engine readiness, instant translator, QR builder & deploy guide."""
from __future__ import annotations

import asyncio
import base64
import os
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path

from aiohttp import web

from core.config import settings
from engines.registry import engine_inventory
from modules.qrcode_tool import service as qr_service
from modules.translator import service as tr_service
from modules.website_host import cloudflare as cf_deploy
from utils.queue_manager import run_limited

BOT_USERNAME = (os.environ.get("BOT_USERNAME") or getattr(settings, "bot_username", "") or "ChantehTools_bot").lstrip("@")
MAX_TRANSLATE_CHARS = 2500
MAX_QR_CHARS = 1000
_RATE_WINDOW_S = 60.0
_RATE_MAX_TRANSLATE = 12
_RATE_MAX_QR = 20
_RATE_BUCKETS: dict[tuple[str, str], deque[float]] = defaultdict(deque)
_CATALOG_CACHE: tuple[float, dict] | None = None
_CATALOG_TTL_S = 60.0


def _client_ip(request: web.Request) -> str:
    fwd = (request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote or "unknown")


def _rate_allow(ip: str, bucket: str, limit: int) -> bool:
    now = time.monotonic()
    key = (bucket, ip)
    q = _RATE_BUCKETS[key]
    cutoff = now - _RATE_WINDOW_S
    while q and q[0] < cutoff:
        q.popleft()
    if len(_RATE_BUCKETS) > 5000:
        for k in list(_RATE_BUCKETS):
            if not _RATE_BUCKETS[k] or _RATE_BUCKETS[k][-1] < cutoff:
                _RATE_BUCKETS.pop(k, None)
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def _sanitize_engines(raw: dict) -> dict:
    """Expose boolean readiness & high-level names only — never internal package versions."""
    out: dict = {}
    if isinstance(raw, dict):
        for section, val in raw.items():
            if not isinstance(val, dict):
                continue
            out[section] = {
                k: v for k, v in val.items()
                if "version" not in k.lower() and k not in ("path", "binary", "exe")
            }
    return out


async def _cached_engines() -> dict:
    global _CATALOG_CACHE
    now = time.monotonic()
    if _CATALOG_CACHE and (now - _CATALOG_CACHE[0]) < _CATALOG_TTL_S:
        return _CATALOG_CACHE[1]
    inv = _sanitize_engines(await asyncio.to_thread(engine_inventory))
    _CATALOG_CACHE = (now, inv)
    return inv

_TOOL_CATALOG: tuple[dict, ...] = (
    {
        "category": "اسناد، متن و هوش مصنوعی",
        "icon": "🌐",
        "items": [
            {"id": "translator", "name": "ترجمه متن و فایل", "desc": "۸ زبان زنده همراه با ترجمه اسناد، PDF و زیرنویس"},
            {"id": "converter", "name": "تبدیل فرمت و استخراج متن", "desc": "تبدیل بیش از ۳۰ نوع فایل و استخراج متن فارسی و انگلیسی از عکس"},
            {"id": "voice_to_text", "name": "تبدیل ویس به متن", "desc": "تبدیل گفتار و ویدیو به متن و زیرنویس دقیق"},
            {"id": "archiver", "name": "فشرده‌سازی و استخراج", "desc": "ساخت و باز کردن فایل‌های فشرده با بخش‌بندی هوشمند فایل‌های بزرگ"},
            {"id": "file_security", "name": "بررسی امنیتی فایل", "desc": "اسکن بدافزار و بررسی سلامت فایل‌های مشکوک"},
        ],
    },
    {
        "category": "صوت، تصویر و ویدیو",
        "icon": "🎬",
        "items": [
            {"id": "noise_cancelling", "name": "حذف نویز صدا و ویدیو", "desc": "پاک‌سازی هوشمند صدای باد، فن و همهمه پس‌زمینه"},
            {"id": "image_quality", "name": "بهبود کیفیت عکس", "desc": "افزایش وضوح و بزرگ‌نمایی تصاویر تار و قدیمی"},
            {"id": "video_quality", "name": "بهینه‌سازی و کیفیت ویدیو", "desc": "تغییر کیفیت، کاهش حجم و آماده‌سازی ویدیو برای تلگرام"},
            {"id": "audio_quality", "name": "بهبود کیفیت صدا", "desc": "تقویت، یکنواخت‌سازی بلندی صدا و تبدیل فرمت صوتی"},
            {"id": "sticker_maker", "name": "استیکرساز", "desc": "تبدیل عکس و ویدیو به استیکر ثابت، ویدیویی و گیف"},
            {"id": "web_optimizer", "name": "بهینه‌ساز فایل‌های وب", "desc": "سبک‌سازی تصاویر و فایل‌های سایت برای بارگذاری سریع‌تر"},
        ],
    },
    {
        "category": "رسانه، فیلم و بازار",
        "icon": "📥",
        "items": [
            {"id": "downloader", "name": "دانلودر همه‌کاره", "desc": "دریافت ویدیو، عکس و صدا از لینک‌های عمومی شبکه‌های اجتماعی"},
            {"id": "music_finder", "name": "آهنگ‌یاب هوشمند", "desc": "پیدا کردن نام آهنگ از روی صدا یا ویدیو"},
            {"id": "movies", "name": "فیلم، سریال و تریلرهای رسمی", "desc": "جستجو، مشخصات کامل و تماشای تریلرهای رسمی فیلم، سریال و انیمه"},
            {"id": "crypto", "name": "بازار ارز، طلا و کریپتو", "desc": "نرخ لحظه‌ای دلار، تتر، طلا، سکه، رمزارز و نمودار تاریخی"},
            {"id": "app_finder", "name": "دریافت برنامه و فایل", "desc": "جستجو و دریافت نسخه امن نرم‌افزارهای رایگان و فایل‌های مستقیم"},
        ],
    },
    {
        "category": "لینک، کیوآر و دیپلوی",
        "icon": "☁️",
        "items": [
            {"id": "website_host", "name": "میزبانی سایت و ربات ۲۴ ساعته", "desc": "انتشار سایت ثابت و راه‌اندازی ربات تلگرام ۲۴ ساعته روی کلودفلر"},
            {"id": "qrcode_tool", "name": "ساخت و خواندن QR", "desc": "ساخت کد QR برای متن، لینک یا فایل و خواندن هوشمند از تصویر"},
            {"id": "link_maker", "name": "لینک‌ساز و اشتراک فایل", "desc": "ساخت لینک اشتراکی برای پیام‌ها، عکس‌ها و اسناد"},
            {"id": "group_channel", "name": "ابزار گروه و کانال", "desc": "استفاده سریع در گروه و کانال با دستور کوتاه"},
        ],
    },
)


def _deploy_guide_payload() -> dict:
    return {
        "platforms": [
            {
                "id": "cloudflare_workers",
                "name": "Cloudflare Workers",
                "badge": "ربات تلگرام ۲۴ ساعته",
                "supports_bots": True,
                "supports_static": True,
                "free_tier": "۱۰۰,۰۰۰ درخواست روزانه رایگان (Webhook)",
                "summary": "بهترین گزینه رایگان برای اجرای ۲۴ ساعته ربات تلگرام بدون سرور VPS. چنته کد ربات را منتشر و اتصال خودکار را تنظیم می‌کند.",
                "token_permissions": ["Workers Scripts: Edit", "Account Settings: Read"],
            },
            {
                "id": "cloudflare_pages",
                "name": "Cloudflare Pages",
                "badge": "سایت استاتیک + CDN جهانی",
                "supports_bots": False,
                "supports_static": True,
                "free_tier": "پهنای باند نامحدود و HTTPS خودکار",
                "summary": "انتشار مستقیم فایل HTML یا بسته ZIP با آدرس امن pages.dev.",
                "token_permissions": ["Cloudflare Pages: Edit"],
            },
            {
                "id": "github_pages",
                "name": "GitHub Pages",
                "badge": "فقط سایت استاتیک",
                "supports_bots": False,
                "supports_static": True,
                "free_tier": "میزبانی رایگان روی مخزن عمومی گیت‌هاب",
                "summary": "مناسب صفحات معرفی، رزومه و مستندات استاتیک. برای ربات ۲۴ ساعته از Cloudflare Workers استفاده کنید.",
                "token_permissions": ["Contents: Read & Write", "Pages: Read & Write"],
            },
        ],
        "worker_templates": [
            {"id": key, "title": meta["title"], "desc": meta["desc"]}
            for key, meta in cf_deploy.BOT_TEMPLATES.items()
        ]
        + [
            {
                "id": "custom",
                "title": "📄 اسکریپت سفارشی (.js / .mjs)",
                "desc": "آپلود مستقیم فایل Worker خودتان با ثبت امن کلیدهای ربات",
            }
        ],
        "security_note": "توکن‌های کاربران هرگز در دیتابیس یا گزارش‌ها ذخیره نمی‌شوند و فقط به‌صورت امن به کلودفلر ارسال می‌شوند.",
        "bot_url": f"https://t.me/{BOT_USERNAME}",
    }


async def api_tools_catalog(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "ok": True,
            "bot_username": BOT_USERNAME,
            "bot_url": f"https://t.me/{BOT_USERNAME}",
            "categories": list(_TOOL_CATALOG),
            "engines": await _cached_engines(),
            "languages": tr_service.LANGUAGES,
        },
        headers={"Cache-Control": "public, max-age=60"},
    )


async def api_tools_translate(request: web.Request) -> web.Response:
    if not _rate_allow(_client_ip(request), "translate", _RATE_MAX_TRANSLATE):
        return web.json_response({"ok": False, "error": "تعداد درخواست‌ها زیاد است؛ یک دقیقه دیگر دوباره تلاش کنید."}, status=429)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "درخواست JSON معتبر نیست."}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "بدنه درخواست نامعتبر است."}, status=400)

    text = str(body.get("text") or "").strip()
    target = str(body.get("target") or tr_service.AUTO_TARGET).strip().lower()
    offline_only = bool(body.get("offline_only"))
    if not text:
        return web.json_response({"ok": False, "error": "متنی برای ترجمه وارد نشده است."}, status=400)
    if len(text) > MAX_TRANSLATE_CHARS:
        return web.json_response(
            {"ok": False, "error": f"حداکثر طول مجاز در مینی‌اپ {MAX_TRANSLATE_CHARS} کاراکتر است."},
            status=400,
        )
    if target != tr_service.AUTO_TARGET and target not in tr_service.LANGUAGES:
        return web.json_response({"ok": False, "error": "کد زبان مقصد پشتیبانی نمی‌شود."}, status=400)

    src_detected = tr_service.detect_source_language(text)
    eff_target = tr_service.resolve_target_language(text, target)
    try:
        if offline_only:
            translated, eff_target = await run_limited(
                asyncio.to_thread, tr_service.translate_offline_only, text, eff_target, user_id=0
            )
            if not translated:
                return web.json_response(
                    {"ok": False, "error": "ترجمه آفلاین فعلاً برای فارسی و انگلیسی فعال است."},
                    status=422,
                )
            engine_used = "مترجم آفلاین"
        else:
            translated = await asyncio.wait_for(
                run_limited(tr_service.translate_text, text, eff_target, use_cache=True, user_id=0),
                timeout=20.0,
            )
            engine_used = "مترجم هوشمند"
    except asyncio.TimeoutError:
        return web.json_response({"ok": False, "error": "زمان پاسخ ترجمه تمام شد؛ دوباره تلاش کنید."}, status=504)
    except Exception:
        return web.json_response({"ok": False, "error": "ترجمه در این لحظه انجام نشد."}, status=502)

    return web.json_response(
        {
            "ok": True,
            "translated": translated,
            "source_detected": src_detected,
            "target": eff_target,
            "target_label": tr_service.LANGUAGES.get(eff_target, eff_target),
            "engine": engine_used,
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_tools_qr(request: web.Request) -> web.Response:
    if not _rate_allow(_client_ip(request), "qr", _RATE_MAX_QR):
        return web.json_response({"ok": False, "error": "تعداد درخواست‌ها زیاد است؛ یک دقیقه دیگر دوباره تلاش کنید."}, status=429)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "درخواست JSON معتبر نیست."}, status=400)
    text = str((body or {}).get("text") or "").strip() if isinstance(body, dict) else ""
    if not text:
        return web.json_response({"ok": False, "error": "متن یا لینک برای ساخت QR وارد کنید."}, status=400)
    if len(text) > MAX_QR_CHARS:
        return web.json_response({"ok": False, "error": f"حداکثر طول مجاز {MAX_QR_CHARS} کاراکتر است."}, status=400)

    def _build_qr_b64() -> str:
        with tempfile.TemporaryDirectory(prefix="chanteh_qr_") as tmp:
            out_path = qr_service.generate_qr(text, Path(tmp), filename="qr.png")
            return base64.b64encode(out_path.read_bytes()).decode("ascii")

    try:
        b64 = await run_limited(asyncio.to_thread, _build_qr_b64, user_id=0)
    except Exception:
        return web.json_response({"ok": False, "error": "ساخت کد QR ناموفق بود."}, status=500)

    return web.json_response(
        {"ok": True, "data_url": f"data:image/png;base64,{b64}", "length": len(text)},
        headers={"Cache-Control": "no-store"},
    )


async def api_tools_deploy_guide(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, **_deploy_guide_payload()}, headers={"Cache-Control": "no-store"})


def register_tools_routes(app: web.Application) -> None:
    app.router.add_get("/api/tools/catalog", api_tools_catalog)
    app.router.add_post("/api/tools/translate", api_tools_translate)
    app.router.add_post("/api/tools/qr", api_tools_qr)
    app.router.add_get("/api/tools/deploy-guide", api_tools_deploy_guide)

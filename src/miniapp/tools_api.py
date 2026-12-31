"""Expanded Mini App JSON API routes: live tool catalog, engine readiness, instant translator, QR builder & deploy guide."""
from __future__ import annotations

import asyncio
import base64
import tempfile
from pathlib import Path

from aiohttp import web

from engines.registry import engine_inventory
from modules.qrcode_tool import service as qr_service
from modules.translator import service as tr_service
from modules.website_host import cloudflare as cf_deploy

BOT_USERNAME = "ChantehTools_bot"
MAX_TRANSLATE_CHARS = 2500
MAX_QR_CHARS = 1000

_TOOL_CATALOG: tuple[dict, ...] = (
    {
        "category": "اسناد، متن و هوش مصنوعی",
        "icon": "🌐",
        "items": [
            {"id": "translator", "name": "ترجمه متن و فایل", "desc": "۸ زبان زنده + موتور عصبی آفلاین CTranslate2 و ترجمه PDF/DOCX/SRT"},
            {"id": "converter", "name": "تبدیل فرمت و OCR", "desc": "۳۱ فرمت فایل + OCR ترکیبی Tesseract فارسی و RapidOCR ONNX"},
            {"id": "voice_to_text", "name": "تبدیل ویس به متن", "desc": "faster-whisper INT8 با Silero VAD و خروجی TXT/PDF/SRT"},
            {"id": "archiver", "name": "فشرده‌سازی و استخراج", "desc": "ساخت و استخراج ZIP / 7Z / RAR / TAR با عبور از سقف حجم"},
            {"id": "file_security", "name": "اسکن امنیتی فایل", "desc": "بررسی سلامت فایل با ClamAV و تشخیص ساختار مشکوک"},
        ],
    },
    {
        "category": "صوت، تصویر و ویدیو",
        "icon": "🎬",
        "items": [
            {"id": "noise_cancelling", "name": "حذف نویز هوش مصنوعی", "desc": "حذف نویز گفتار با مدل‌های sherpa-onnx GTCRN و DPDFNet"},
            {"id": "image_quality", "name": "بهبود کیفیت عکس", "desc": "بزرگ‌نمایی و شفاف‌سازی ONNX (Real-ESRGAN x4v3 / SPAN / ESPCN)"},
            {"id": "video_quality", "name": "بهینه‌سازی و کیفیت ویدیو", "desc": "تغییر رزولوشن، فشرده‌سازی و افزایش کیفیت ویدیو با FFmpeg"},
            {"id": "audio_quality", "name": "بهبود کیفیت صدا", "desc": "تقویت، نرمال‌سازی لودنس و تبدیل فرمت‌های صوتی"},
            {"id": "sticker_maker", "name": "استیکرساز", "desc": "تبدیل عکس و ویدیو به استیکر استاندارد تلگرام"},
            {"id": "web_optimizer", "name": "بهینه‌ساز تصاویر وب", "desc": "فشرده‌سازی WebP/AVIF سبک برای سایت و سئو"},
        ],
    },
    {
        "category": "رسانه، فیلم و بازار",
        "icon": "📥",
        "items": [
            {"id": "downloader", "name": "دانلودر همه‌کاره", "desc": "دانلود از یوتیوب، اینستاگرام، تیک‌تاک و صدها سایت با yt-dlp"},
            {"id": "music_finder", "name": "آهنگ‌یاب هوشمند", "desc": "تشخیص نام آهنگ از روی صدا یا ویدیو با ShazamIO"},
            {"id": "movies", "name": "فیلم، سریال و تریلرهای رسمی", "desc": "جستجو، مشخصات کامل و تماشای تریلرهای رسمی فیلم، سریال، انیمه و فصل‌ها (بدون دانلودر غیررسمی)"},
            {"id": "crypto", "name": "بازار ارز، طلا و کریپتو", "desc": "نرخ زنده دلار، تتر، طلا، سکه، رمزارز و نمودار تاریخی"},
            {"id": "app_finder", "name": "یابنده برنامه و بازی", "desc": "جستجو و دریافت نسخه امن نرم‌افزار و بازی‌ها"},
        ],
    },
    {
        "category": "لینک، کیوآر و دیپلوی",
        "icon": "☁️",
        "items": [
            {"id": "website_host", "name": "میزبانی سایت و ربات ۲۴ ساعته", "desc": "انتشار سایت روی GitHub/Cloudflare Pages و دیپلوی ربات روی Cloudflare Workers"},
            {"id": "qrcode_tool", "name": "ساخت و خواندن QR", "desc": "ساخت QR برای متن/لینک/فایل و اسکن هوشمند با zxing-cpp"},
            {"id": "link_maker", "name": "لینک‌ساز و اشتراک فایل", "desc": "ساخت لینک اشتراکی برای فایل‌ها و اسناد"},
            {"id": "group_channel", "name": "ابزار گروه و کانال", "desc": "کار در گروه/کانال با پیشوند ch و مدیریت جوین اجباری"},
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
                "summary": "بهترین گزینه رایگان برای اجرای ۲۴ ساعته ربات تلگرام بدون سرور VPS. چنته اسکریپت ES Module را دیپلوی و Webhook امن را خودکار متصل می‌کند.",
                "token_permissions": ["Workers Scripts: Edit", "Account Settings: Read"],
            },
            {
                "id": "cloudflare_pages",
                "name": "Cloudflare Pages",
                "badge": "سایت استاتیک + CDN جهانی",
                "supports_bots": False,
                "supports_static": True,
                "free_tier": "پهنای باند نامحدود و HTTPS خودکار",
                "summary": "انتشار مستقیم فایل HTML یا بسته ZIP روی شبکه لبه کلودفلر با دامنه pages.dev.",
                "token_permissions": ["Cloudflare Pages: Edit"],
            },
            {
                "id": "github_pages",
                "name": "GitHub Pages",
                "badge": "فقط سایت استاتیک",
                "supports_bots": False,
                "supports_static": True,
                "free_tier": "میزبانی رایگان روی مخزن عمومی گیت‌هاب",
                "summary": "مناسب صفحات معرفی، رزومه و مستندات استاتیک. گیت‌هاب پیجز سرور بک‌اند ندارد و برای ربات ۲۴ ساعته باید از Cloudflare Workers استفاده کنید.",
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
                "desc": "آپلود مستقیم فایل Worker خودتان با تزریق امن BOT_TOKEN و WEBHOOK_SECRET",
            }
        ],
        "security_note": "توکن‌های کاربران هرگز در دیتابیس یا لاگ ذخیره نمی‌شوند و فقط به‌صورت Secret رمزنگاری‌شده به کلودفلر ارسال می‌شوند.",
        "bot_url": f"https://t.me/{BOT_USERNAME}",
    }


async def api_tools_catalog(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "ok": True,
            "bot_username": BOT_USERNAME,
            "bot_url": f"https://t.me/{BOT_USERNAME}",
            "categories": list(_TOOL_CATALOG),
            "engines": await asyncio.to_thread(engine_inventory),
            "languages": tr_service.LANGUAGES,
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_tools_translate(request: web.Request) -> web.Response:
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
            translated, eff_target = await asyncio.to_thread(tr_service.translate_offline_only, text, eff_target)
            if not translated:
                return web.json_response(
                    {"ok": False, "error": "موتور آفلاین فعلاً برای جفت فارسی ↔ انگلیسی فعال است."},
                    status=422,
                )
            engine_used = "CTranslate2 Offline"
        else:
            translated = await asyncio.wait_for(
                tr_service.translate_text(text, eff_target, use_cache=True),
                timeout=20.0,
            )
            engine_used = tr_service.last_engine_used(text, eff_target)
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
        b64 = await asyncio.to_thread(_build_qr_b64)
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

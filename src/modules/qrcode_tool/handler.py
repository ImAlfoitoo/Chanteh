"""QR tool handler (Overhauled): clean Inline mode controls, Text/URL/Wi-Fi/vCard/Photo/File-to-QR, and Smart QR Reader with instant file restore & 1-tap copy."""
from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from PIL import UnidentifiedImageError

from core.config import settings
from core.emoji_helper import emoji
from core.handlers import clear_state, register_back
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from modules.downloader import service as dl_service
from modules.file_fetcher import service as ff_service
from modules.link_maker import service as lm_service
from modules.qrcode_tool import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    glass_box,
    output_actions_kb,
    register_ctx_payload,
    related_actions_kb,
    safe_copy_btn,
    step_card,
    tool_card,
)
from utils.job_queue import progress, run_blocking
from utils.queue_manager import PreviewModeIdle, run_limited
from utils.tg_files import FileTooBig, cleanup, new_workdir, save_incoming, send_path, with_signature

log = logging.getLogger("chanteh.qrcode_tool")
router = Router(name="qrcode_tool")
LABEL = TOOL_LABELS["qrcode_tool"]

MODE_MAKE = "🎨 ساخت QR / Generate"
MODE_READ = "📷 خواندن QR / Scan"

_QR_MEDIA_FILTER = F.photo | F.document | F.video | F.audio | F.voice | F.animation | F.video_note


class QRSG(StatesGroup):
    mode = State()
    wait_text = State()
    wait_image = State()


def _mode_inline_kb() -> InlineKeyboardMarkup:
    """100% neutral Inline mode selector (strict color rule: color ONLY on Reply Back/Home)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎨 ساخت کد QR", callback_data="qr:mode:make"),
                InlineKeyboardButton(text="📷 خواندن کد QR", callback_data="qr:mode:read"),
            ]
        ]
    )


async def _show_modes(message: Message, state: FSMContext) -> None:
    await state.set_state(QRSG.mode)
    # Message 1: Main glass tool_card sets Back/Home-only Reply keyboard
    await message.answer(
        tool_card(
            emoji("qr"),
            "ساخت و خواندن کد QR",
            "متن یا لینک را به تصویر مربع‌شکل قابل اسکن تبدیل کنید؛ با فرستادن عکس چنین کدی، محتوای آن را بخوانید.",
            [
                "<b>تبدیل عکس یا فایل به QR Code:</b> ساخت کد اختصاصی برای عکس یا فایل تا هر زمان دوباره دریافت شود",
                "<b>ساخت QR متنی، Wi-Fi و vCard:</b> تولید تصویر PNG خوانا با میان‌بر سریع <code>wifi: نام / رمز</code> و <code>vcard: نام / تلفن / ایمیل</code>",
                "<b>اسکن هوشمند QR:</b> بازیابی مستقیم عکس/فایل چنته، خروجی آماده <code>.vcf</code> برای مخاطب، کپی یک‌لمسی رمز Wi-Fi و تشخیص خودکار لینک/ویدیو",
            ],
            f"حداکثر طول متن ساخت QR حدود {service.MAX_QR_BYTES} بایت؛ برای خواندن، تصاویر ثابت تا 20 MB پشتیبانی می‌شود.",
            "برای خواندن کد، تمام کد باید در عکس واضح باشد.",
            send_now="ابتدا «ساخت کد QR» یا «خواندن کد QR» را بزنید. برای ساخت، متن، لینک یا فایل بفرستید و برای خواندن، عکس کد را بفرستید",
            example="برای ساخت کد یک سایت، لینک آن را بفرستید، مثلاً <code>https://example.com</code>",
            output="تصویر کد یا محتوای داخل آن",
        ),
        reply_markup=grid([], placeholder="ابتدا ساخت یا خواندن کد را انتخاب کنید…"),
        parse_mode="HTML",
    )
    await message.answer(
        "می‌خواهید کد بسازید یا آن را بخوانید؟",
        reply_markup=_mode_inline_kb(),
        parse_mode="HTML",
    )


register_back(QRSG.wait_text, _show_modes)
register_back(QRSG.wait_image, _show_modes)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_modes(message, state)


async def _enter_make_mode(message: Message, state: FSMContext) -> None:
    await state.set_state(QRSG.wait_text)
    await message.answer(
        step_card(
            "🎨",
            "ساخت QR Code (متن، لینک، Wi-Fi، vCard یا عکس و فایل)",
            [
                "◈ <b>عکس یا فایل به QR:</b> هر عکس، PDF، سند، ویدیو، صوت یا ویس بفرستید تا QR کد اختصاصی چنته ساخته شود.",
                "◉ <b>میان‌برهای سریع:</b>\n"
                "  • Wi-Fi: <code>wifi: MyWifi / 12345678</code>\n"
                "  • مخاطب: <code>vcard: علی رضایی / +989120000000 / ali@mail.com</code>\n"
                "  • لینک یا متن دلخواه (تا حدود ۲۵۰۰ بایت)",
            ],
            "متن، لینک، اطلاعات Wi-Fi/vCard یا عکس/فایل مورد نظر را ارسال کنید:",
        ),
        reply_markup=grid([], placeholder="متن، لینک، Wi-Fi/vCard یا عکس/فایل بفرستید…"),
        parse_mode="HTML",
    )


async def _enter_read_mode(message: Message, state: FSMContext) -> None:
    await state.set_state(QRSG.wait_image)
    await message.answer(
        step_card(
            "📷",
            "خواندن هوشمند QR Code",
            [
                "◈ <b>بازیابی عکس/فایل:</b> اگر QR مربوط به عکس یا فایل چنته باشد، فایل اصلی بلافاصله تحویل داده می‌شود.",
                "◉ <b>استخراج هوشمند:</b> تشخیص خودکار لینک وب، ویدیو، Wi-Fi (با کپی رمز)، کارت مخاطب (با فایل <code>.vcf</code>)، شماره تماس، ایمیل و موقعیت مکانی.",
                "○ <b>محدودیت:</b> تصاویر ثابت تا ۲۰MB.",
            ],
            "تصویر حاوی QR کد را بفرستید (عکس، فایل تصویر یا استیکر ثابت):",
        ),
        reply_markup=grid([], placeholder="تصویر حاوی QR Code را ارسال کنید…"),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "qr:mode:make")
async def cb_pick_make(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("حالت ساخت QR فعال شد ✅")
    if call.message:
        await _enter_make_mode(call.message, state)


@router.callback_query(F.data == "qr:mode:read")
async def cb_pick_read(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("حالت خواندن QR فعال شد ✅")
    if call.message:
        await _enter_read_mode(call.message, state)


# Backward-compatible Reply handlers for legacy callers/tests
@router.message(QRSG.mode, F.text == MODE_MAKE)
async def pick_make(message: Message, state: FSMContext) -> None:
    await _enter_make_mode(message, state)


@router.message(QRSG.mode, F.text == MODE_READ)
async def pick_read(message: Message, state: FSMContext) -> None:
    await _enter_read_mode(message, state)


@router.message(QRSG.mode, ~F.text.in_(MENU_TEXTS))
async def invalid_mode(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً «ساخت کد QR» یا «خواندن کد QR» را بزنید.",
        reply_markup=_mode_inline_kb(),
        parse_mode="HTML",
    )


@router.message(QRSG.wait_text, F.text, ~F.text.in_(MENU_TEXTS))
async def make_qr(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    async with progress(message, uid, "ساخت کد QR") as status:
        await _make_qr(message, uid, status)


async def _make_qr(message, uid, status):
    workdir = new_workdir(uid)
    try:
        normalized = service.normalize_qr_input(message.text or "")
        out = await run_limited(run_blocking, service.generate_qr, normalized, workdir, user_id=uid)
        kind, _ = service.classify_qr_payload(normalized)
        kind_fa = {
            "wifi": "شبکه Wi-Fi",
            "vcard": "کارت مخاطب (vCard)",
            "web_url": "لینک وب",
            "video_url": "لینک ویدیو",
            "tel": "شماره تماس",
            "mailto": "ایمیل",
            "geo": "موقعیت مکانی",
        }.get(kind, "متن")
        preview = normalized if len(normalized) <= 120 else normalized[:119].rstrip() + "…"
        caption = step_card(
            "🎨",
            f"QR Code آماده است ({kind_fa})",
            [f"◈ <code>{html.escape(preview)}</code>"],
        )
        copy_btn = safe_copy_btn("📋 کپی محتوای QR", normalized, allow_truncate=False)
        kb = InlineKeyboardMarkup(inline_keyboard=[[copy_btn]]) if copy_btn else None
        await status.advance(3)
        await send_path(message, out, kind="photo", caption=caption, reply_markup=kb)
    except ValueError as exc:
        if "too_long" in str(exc):
            await message.answer(
                f"{emoji('error')} متن بیش از حد طولانی است (حداکثر حدود {service.MAX_QR_BYTES} بایت). متن کوتاه‌تری بفرستید.",
                parse_mode="HTML",
            )
        else:
            await message.answer(f"{emoji('error')} متن خالی است. لطفاً متن یا لینک معتبر بفرستید.", parse_mode="HTML")
    except Exception as exc:
        log.warning("qr generate failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ساخت QR کد ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


async def deliver_qr_media(message, token: str) -> str:
    """Deliver a resolved `qr_<token>` deep link directly via Telegram `file_id` (UI delivery layer)."""
    from modules.link_maker import handler as lm_handler

    status, link = await service.resolve_qr_media_link(token)
    if status == "not_found" or not link:
        await message.answer(
            step_card("⚠️", "محتوای QR Code یافت نشد", ["◈ فایل متصل به این QR Code یافت نشد یا منقضی شده است."]),
            parse_mode="HTML",
        )
        return "not_found"
    if status == "disabled":
        await message.answer(
            step_card("🔒", "QR Code غیرفعال است", ["◈ این QR Code توسط سازنده غیرفعال شده است."]),
            parse_mode="HTML",
        )
        return "disabled"

    views_now = int(link.get("views") or 0)
    items = link["items"]
    breakdown = lm_service.describe_items_breakdown(items)
    title = html.escape(link["title"] or "فایل QR Code")
    await message.answer(
        step_card(
            "📷",
            "محتوای QR Code اختصاصی چنته",
            [
                f"🏷 <b>عنوان:</b> {title}",
                f"📦 <b>محتوا:</b> {breakdown}",
                f"👁 <b>بازدید:</b> <code>{views_now}</code>",
            ],
        ),
        parse_mode="HTML",
    )
    from utils import limit_bypass

    if len(items) > limit_bypass.get_item_threshold():
        await limit_bypass.deliver_items_sequenced(message, items, title=link["title"] or "محتوای QR کد")
    else:
        for item in items:
            await lm_handler.deliver_item(message, item)
    return "ok"


@router.message(QRSG.wait_text, _QR_MEDIA_FILTER)
async def make_qr_from_media(message: Message, state: FSMContext) -> None:
    """Convert an uploaded photo or file into a clean scannable Chanteh deep-link QR code (zero disk storage)."""
    from modules.link_maker import handler as lm_handler

    item = lm_handler.extract_item_from_message(message)
    if not item or not item.get("file_id"):
        await message.answer(
            f"{emoji('error')} فایل یا عکس ارسال‌شده قابل ثبت نیست. لطفاً عکس، سند، ویدیو، صوت یا ویس معتبر بفرستید.",
            parse_mode="HTML",
        )
        return
    uid = message.from_user.id if message.from_user else 0
    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    async with progress(message, uid, "ساخت کد QR برای فایل") as status:
        await _media_qr(message, uid, item, status)


async def _media_qr(message, uid, item, status):
    workdir = new_workdir(uid)
    try:
        token, deep_url, title = await service.create_media_qr_link(uid, item)
        out = await run_limited(run_blocking, service.generate_qr, deep_url, workdir, "media_qr.png", user_id=uid)
        copy_btn = safe_copy_btn("📋 کپی لینک QR", deep_url, allow_truncate=False)
        row_qr = ([copy_btn] if copy_btn else []) + [InlineKeyboardButton(text="🔗 باز کردن در چنته", url=deep_url)]
        kb = InlineKeyboardMarkup(inline_keyboard=[row_qr])
        caption = step_card(
            "🎨",
            "QR Code اختصاصی عکس/فایل آماده است",
            [
                f"🏷 <b>عنوان:</b> {html.escape(title)}",
                f"🔗 <b>لینک:</b> <code>{html.escape(deep_url)}</code>",
                "💡 <b>راهنما:</b> با اسکن این QR Code توسط دوربین گوشی یا بخش «خواندن QR» چنته، عکس یا فایل اصلی مستقیماً تحویل داده می‌شود.",
            ],
        )
        await status.advance(3)
        await send_path(message, out, kind="photo", caption=caption, reply_markup=kb)
    except Exception as exc:
        log.warning("media qr generate failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ساخت QR کد از فایل ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.message(QRSG.wait_text, ~F.text.in_(MENU_TEXTS))
async def invalid_make_input(message: Message) -> None:
    await message.answer(
        f"{emoji('qr')} در حالت ساخت QR هستید؛ لطفاً متن، لینک، Wi-Fi، vCard یا عکس/فایل بفرستید.",
        parse_mode="HTML",
    )


def _format_qr_item(code: str) -> str:
    """Format decoded QR content; adds clean readable breakdown for WIFI / vCard / tel / mailto / geo payloads."""
    raw = f"<code>{html.escape(code)}</code>"
    upper = code.upper()
    if upper.startswith("WIFI:"):
        wf = service.parse_wifi_payload(code)
        if not wf.get("ssid"):
            return raw
        lines = [f"📶 <b>شبکه Wi-Fi:</b> <code>{html.escape(wf['ssid'])}</code>"]
        if wf.get("password"):
            lines.append(f"🔑 <b>رمز عبور:</b> <code>{html.escape(wf['password'])}</code>")
        if wf.get("security"):
            lines.append(f"🔒 <b>امنیت:</b> {html.escape(wf['security'])}")
        return "\n".join(lines)
    if upper.startswith("BEGIN:VCARD"):
        vc = service.parse_vcard_payload(code)
        if any(vc.values()):
            lines = ["👤 <b>کارت مخاطب (vCard)</b>"]
            if vc["name"]:
                lines.append(f"• نام: <b>{html.escape(vc['name'])}</b>")
            if vc["tel"]:
                lines.append(f"• تلفن: <code>{html.escape(vc['tel'])}</code>")
            if vc["email"]:
                lines.append(f"• ایمیل: <code>{html.escape(vc['email'])}</code>")
            return "\n".join(lines)
    if upper.startswith("TEL:"):
        return f"📞 <b>شماره تماس:</b> <code>{html.escape(code[4:].strip())}</code>"
    if upper.startswith("MAILTO:"):
        return f"✉️ <b>ایمیل:</b> <code>{html.escape(code[7:].strip())}</code>"
    if upper.startswith("GEO:"):
        coords = code[4:].split("?", 1)[0].strip()
        if "," in coords:
            lat, lon = [c.strip() for c in coords.split(",", 1)]
            maps_url = html.escape(f"https://maps.google.com/?q={lat},{lon}", quote=True)
            return f'📍 <b>موقعیت مکانی:</b> <code>{html.escape(coords)}</code>\n🗺 <a href="{maps_url}">مشاهده روی نقشه</a>'
    return raw


@router.message(QRSG.wait_image, F.photo | F.document | F.sticker)
async def read_qr(message: Message, state: FSMContext) -> None:
    sticker = getattr(message, "sticker", None)
    if sticker and (getattr(sticker, "is_animated", False) or getattr(sticker, "is_video", False)):
        await message.answer(f"{emoji('error')} فقط تصویر ثابت (عکس، فایل تصویری یا استیکر ثابت) قابل اسکن است.", parse_mode="HTML")
        return
    uid = message.from_user.id if message.from_user else 0
    async with progress(message, uid, "خواندن کد QR") as status:
        await _read_qr(message, uid, status)


async def _read_qr(message, uid, status):
    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir)
        codes = await run_limited(run_blocking, service.decode_qr, src, user_id=uid)
        if not codes:
            await message.answer(
                f"{emoji('error')} هیچ QR کدی در تصویر شناسایی نشد. عکس واضح‌تر و بدون بریدگی بفرستید.",
                parse_mode="HTML",
            )
            return
        if len(codes) == 1:
            code = codes[0]
            kind, meta = service.classify_qr_payload(code)
            if kind not in {"video_url", "web_url"}:
                await status.advance(3)

            if kind == "chanteh_qr":
                await deliver_qr_media(message, meta["token"])
                return

            if kind == "chanteh_lm":
                from modules.link_maker import handler as lm_handler

                await lm_handler.deliver_link(message, meta["token"])
                return

            if kind == "wifi":
                wf = service.parse_wifi_payload(code)
                body = _format_qr_item(code)
                btns: list[InlineKeyboardButton] = []
                pw_btn = safe_copy_btn("📋 کپی رمز Wi-Fi", wf.get("password") or "")
                ssid_btn = safe_copy_btn("📶 کپی نام شبکه", wf.get("ssid") or "")
                if pw_btn:
                    btns.append(pw_btn)
                if ssid_btn:
                    btns.append(ssid_btn)
                kb = InlineKeyboardMarkup(inline_keyboard=[btns]) if btns else None
                await message.answer(
                    with_signature(step_card(emoji("ok"), "اطلاعات Wi-Fi در QR Code شناسایی شد", [body]), max_len=4096),
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return

            if kind == "vcard":
                vc = service.parse_vcard_payload(code)
                body = _format_qr_item(code)
                tel_btn = safe_copy_btn("📋 کپی شماره تماس", vc.get("tel") or "")
                kb = InlineKeyboardMarkup(inline_keyboard=[[tel_btn]]) if tel_btn else None
                await message.answer(
                    with_signature(step_card(emoji("ok"), "کارت مخاطب در QR Code شناسایی شد", [body]), max_len=4096),
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                vcf_path = workdir / "contact.vcf"
                await run_blocking(vcf_path.write_text, code, encoding="utf-8")
                await send_path(message, vcf_path, display_name="contact.vcf", caption=bidi_safe("👤 فایل مخاطب آماده ذخیره (vCard)"))
                return

            if kind == "video_url":
                url = meta["url"]
                esc_url = html.escape(url, quote=True)
                host = html.escape(meta.get("host") or "ویدیو")
                is_pub = service.is_public_http_url(url)
                vid_row: list[InlineKeyboardButton] = []
                if is_pub:
                    vid_row.append(InlineKeyboardButton(text="🌐 باز کردن لینک ویدیو", url=url))
                vid_copy = safe_copy_btn("📋 کپی لینک", url, allow_truncate=False)
                if vid_copy:
                    vid_row.append(vid_copy)
                await message.answer(
                    with_signature(
                        step_card(
                            emoji("ok"),
                            "لینک ویدیو در QR Code شناسایی شد",
                            [
                                f'🎬 <a href="{esc_url}">{host}</a>' if is_pub else f"🎬 <b>{host}</b>",
                                f"<code>{html.escape(url)}</code>",
                            ],
                        ),
                        max_len=4096,
                    ),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[vid_row]) if vid_row else None,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                try:
                    if not is_pub:
                        raise ValueError("private_url_blocked")
                    if meta.get("mode") == "direct":
                        vpath = await run_limited(ff_service.download_file, url, workdir / "qr_vid", user_id=uid)
                        files = [vpath]
                    else:
                        files = await run_limited(dl_service.download, url, meta["platform"], "720", workdir / "qr_vid", user_id=uid)
                    if not files:
                        raise RuntimeError("no video")
                    await status.advance(3)
                    fid, ftype = await send_path(message, files[0], kind=dl_service.file_kind(files[0]))
                    if fid:
                        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": files[0].name})
                        await message.answer(
                            "✨ <b>اقدام پیشنهادی:</b>",
                            reply_markup=output_actions_kb(ftype, files[0].name, source="qrcode_tool", token=ctx_tok),
                            parse_mode="HTML",
                        )
                except FileTooBig:
                    await message.answer(
                        f"{emoji('error')} حجم این ویدیو بیشتر از سقف مجاز است؛ از لینک بالا مشاهده کنید.",
                        parse_mode="HTML",
                    )
                except ValueError as exc:
                    if str(exc).startswith("too_big:"):
                        await message.answer(
                            f"{emoji('error')} حجم این ویدیو بیشتر از سقف مجاز است؛ از لینک بالا مشاهده کنید.",
                            parse_mode="HTML",
                        )
                    else:
                        log.info("qr video auto-fetch fallback (%s): %s", url, exc)
                        await message.answer(
                            "ℹ️ دریافت مستقیم ویدیو ممکن نشد (ممکن است خصوصی یا محدود باشد)؛ لینک مستقیم بالا آماده استفاده است.",
                            parse_mode="HTML",
                        )
                except Exception as exc:
                    log.info("qr video auto-fetch fallback (%s): %s", url, exc)
                    await message.answer(
                        "ℹ️ دریافت مستقیم ویدیو ممکن نشد (ممکن است خصوصی یا محدود باشد)؛ لینک مستقیم بالا آماده استفاده است.",
                        parse_mode="HTML",
                    )
                return

            if kind == "web_url":
                url = meta["url"]
                host = html.escape(meta.get("host") or "وب‌سایت")
                is_pub = service.is_public_http_url(url)
                title = await service.fetch_page_title(url) if is_pub else ""
                await status.advance(3)
                box_lines = [f'🌍 <a href="{html.escape(url, quote=True)}">{host}</a>' if is_pub else f"🌍 <b>{host}</b>"]
                if title:
                    box_lines.append(f"🏷 <b>عنوان صفحه:</b> {html.escape(title)}")
                box_lines.append(f"<code>{html.escape(url)}</code>")
                ctx_tok = register_ctx_payload(uid, {"item_type": "text", "text_content": url})
                row1: list[InlineKeyboardButton] = []
                if is_pub:
                    row1.append(InlineKeyboardButton(text="🌐 باز کردن لینک", url=url))
                copy_btn = safe_copy_btn("📋 کپی لینک", url, allow_truncate=False)
                if copy_btn:
                    row1.append(copy_btn)
                kb_rows = ([row1] if row1 else []) + related_actions_kb([
                    ("🔗 ساخت لینک چنته", f"ctx:mklink:{ctx_tok}"),
                    ("📦 دریافت فایل از لینک", "ctx:goto:file_fetcher"),
                ]).inline_keyboard
                await message.answer(
                    with_signature(step_card(emoji("ok"), "لینک وب‌سایت در QR Code", box_lines), max_len=4096),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
                    parse_mode="HTML",
                )
                return

            body = _format_qr_item(code)
            reply = with_signature(step_card(emoji("ok"), "محتوای QR Code", [body]))
            if len(reply) > 4096:
                from utils import limit_bypass

                txt_path = workdir / "qr_content.txt"
                await run_blocking(txt_path.write_text, code, encoding="utf-8-sig")
                await send_path(message, txt_path, display_name="qr_content.txt", caption=bidi_safe("📱 محتوای QR Code"))
                lb_tok = limit_bypass.register_long_text(uid, code, title="محتوای QR Code")
                await message.answer(
                    "✨ <b>اقدام پیشنهادی:</b>",
                    reply_markup=related_actions_kb([
                        ("📑 خواندن بخش‌بندی‌شده (حذف خودکار)", f"lb:txt:{lb_tok}"),
                        ("🌐 ترجمه فایل", "ctx:goto:translator"),
                    ]),
                    parse_mode="HTML",
                )
            else:
                rows: list[list[InlineKeyboardButton]] = []
                if kind in ("tel", "mailto"):
                    val = meta.get("value") or code
                    val_btn = safe_copy_btn("📋 کپی مقدار", val)
                    if val_btn:
                        rows.append([val_btn])
                elif kind == "plain_text" and len(code) >= 2:
                    txt_btn = safe_copy_btn("📋 کپی متن", code, allow_truncate=False)
                    if txt_btn:
                        rows.append([txt_btn])
                    ctx_tok = register_ctx_payload(uid, {"item_type": "text", "text_content": code[:3800]})
                    rows.extend(related_actions_kb([
                        ("🌐 ترجمه سریع", f"ctx:tr:{ctx_tok}"),
                        ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"),
                    ]).inline_keyboard)
                kb = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
                await message.answer(reply, reply_markup=kb, parse_mode="HTML")
        else:
            await status.advance(3)
            joined_plain = "\n\n".join(f"{idx}. {c}" for idx, c in enumerate(codes, 1))
            body = "\n\n".join(f"<b>{idx}.</b> {_format_qr_item(c)}" for idx, c in enumerate(codes, 1))
            reply = with_signature(step_card(emoji("ok"), f"{len(codes)} کد QR در تصویر شناسایی شد", [body]))
            if len(reply) > 4096:
                from utils import limit_bypass

                txt_path = workdir / "qr_content.txt"
                await run_blocking(txt_path.write_text, joined_plain, encoding="utf-8-sig")
                await send_path(message, txt_path, display_name="qr_content.txt", caption=bidi_safe(f"📱 محتوای {len(codes)} کد QR"))
                lb_tok = limit_bypass.register_long_text(uid, joined_plain, title="محتوای QR Code")
                await message.answer(
                    "✨ <b>اقدام پیشنهادی:</b>",
                    reply_markup=related_actions_kb([
                        ("📑 خواندن بخش‌بندی‌شده (حذف خودکار)", f"lb:txt:{lb_tok}"),
                        ("🌐 ترجمه فایل", "ctx:goto:translator"),
                    ]),
                    parse_mode="HTML",
                )
            else:
                await message.answer(reply, parse_mode="HTML")
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم تصویر بیش از سقف مجاز است", ["◈ حداکثر حجم تصویر 20 MB است."]),
            parse_mode="HTML",
        )
    except UnidentifiedImageError:
        await message.answer(
            step_card(emoji("error"), "تصویر معتبر نیست", ["◈ لطفاً عکس ثابت (PNG / JPG / WEBP) ارسال کنید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("qr decode failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "خواندن QR کد ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.message(QRSG.wait_image, ~F.text.in_(MENU_TEXTS))
async def invalid_read_input(message: Message) -> None:
    await message.answer(
        f"{emoji('qr')} در حالت خواندن QR هستید؛ لطفاً عکس یا فایل تصویری بفرستید.",
        parse_mode="HTML",
    )

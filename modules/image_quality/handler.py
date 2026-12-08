"""Image Quality Changer handler: receive image -> choose quality preset -> send result."""
from __future__ import annotations

import asyncio
import html
import logging
import time
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from PIL import UnidentifiedImageError

from core.emoji_helper import emoji
from core.handlers import cleanup_state_workdir, clear_state, register_back
from core.keyboards import MENU_TEXTS, grid
from database import db
from modules.image_quality import service
from utils.bot_ui import (
    format_error_reply,
    register_ctx_payload,
    related_actions_kb,
    safe_delete,
    step_card,
    tool_card,
)
from utils.queue_manager import run_limited
from utils.tg_files import FileTooBig, cleanup, human_size, new_workdir, save_incoming, send_path

log = logging.getLogger("chanteh.image_quality")
router = Router(name="image_quality")
LABEL = "🖼 افزایش کیفیت عکس / Photo"


class ImageQualitySG(StatesGroup):
    waiting_image = State()
    choose_quality = State()


async def _ask_image(message: Message, state: FSMContext) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, src_path=None, orig_size=0, orig_dims="")
    await state.set_state(ImageQualitySG.waiting_image)
    await message.answer(
        tool_card(
            emoji("image_quality"),
            "افزایش کیفیت عکس / Image Quality",
            "افزایش وضوح عکس و بهبود جزئیات چهره با مدل‌های عصبی سبک و بهینه ONNX (Real-ESRGAN Compact، SPAN، ESPCN و YuNet) یا کاهش حجم دقیق.",
            [
                "<b>AI Super-Res 2x و Real-ESRGAN 4x:</b> افزایش وضوح با مدل فوق‌سبک <code>realesr-general-x4v3</code> (تنها ۴.۶MB) + پشتیبانی از <code>SPAN</code> و <code>ESPCN</code>",
                "<b>ترمیم چهره (Face Clarity):</b> تشخیص خودکار چهره با <code>YuNet</code> و شفاف‌سازی هوشمند جزئیات چهره با مصرف رم بسیار پایین",
                "۴ سطح فشرده‌سازی دقیق از <code>High 92%</code> تا <code>Compact 32%</code> با ارسال بدون افت مجدد تلگرام",
            ],
            "سقف فایل ورودی ۲۰MB و خروجی ۵۰MB؛ فقط تصاویر ثابت (JPG / PNG / WEBP / BMP / TIFF / AVIF یا استیکر ثابت).",
            "عکس مورد نظر را بفرستید:",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )


def _presets_inline_kb() -> InlineKeyboardMarkup:
    """Strictly neutral Inline preset selector (Reply keyboard stays clean Back/Home navigation)."""
    items = list(service.PRESETS.items())
    rows: list[list[InlineKeyboardButton]] = []
    # Top 3 AI enhancement modes as crisp full-width / 2-col rows, followed by 2x2 compression tiers
    for label, preset in items[:3]:
        rows.append([InlineKeyboardButton(text=label, callback_data=f"iq:q:{preset}")])
    comp = items[3:]
    for i in range(0, len(comp), 2):
        rows.append([InlineKeyboardButton(text=lbl, callback_data=f"iq:q:{pr}") for lbl, pr in comp[i : i + 2]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _ask_image(message, state)


def _is_valid_incoming_image(message: Message) -> bool:
    sticker = getattr(message, "sticker", None)
    if sticker:
        return not getattr(sticker, "is_animated", False) and not getattr(sticker, "is_video", False)
    if message.photo:
        return True
    if message.document:
        return service.is_supported_image(message.document.file_name or "")
    return False


@router.message(ImageQualitySG.waiting_image, F.photo | F.document | F.sticker)
@router.message(ImageQualitySG.choose_quality, F.photo | F.document | F.sticker)
async def receive_image(message: Message, state: FSMContext) -> None:
    if not _is_valid_incoming_image(message):
        await message.answer(
            f"{emoji('error')} لطفاً یک تصویر معتبر (JPG / PNG / WEBP یا استیکر ثابت) ارسال کنید.",
            parse_mode="HTML",
        )
        return
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, src_path=None)

    uid = message.from_user.id if message.from_user else 0
    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
        info = await asyncio.to_thread(service.inspect_image, src)
    except FileTooBig:
        cleanup(workdir)
        await message.answer(f"{emoji('error')} حداکثر حجم تصویر ورودی ۲۰MB است.", parse_mode="HTML")
        return
    except UnidentifiedImageError:
        cleanup(workdir)
        await message.answer(f"{emoji('error')} فایل ارسال‌شده تصویر سالم یا معتبری نیست.", parse_mode="HTML")
        return
    except Exception as exc:
        cleanup(workdir)
        log.warning("image_quality inspect failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "بررسی تصویر ناموفق بود", exc), parse_mode="HTML")
        return

    dims = f"{info.width}×{info.height}"
    await state.update_data(workdir=str(workdir), src_path=str(src), orig_size=info.size_bytes, orig_dims=dims)
    await state.set_state(ImageQualitySG.choose_quality)
    await message.answer(
        step_card(
            emoji("ok"),
            f"تصویر دریافت شد ({dims} | {human_size(info.size_bytes)})",
            [
                "◈ <b>AI Super-Res 2x:</b> ارتقای ۲ برابری با موتور عصبی سبک <code>Real-ESRGAN Compact / SPAN</code>.",
                "◈ <b>Real-ESRGAN 4x:</b> افزایش وضوح تا ۴ برابر با کاشی‌بندی کم‌مصرف.",
                "◈ <b>Face Clarity:</b> تشخیص خودکار چهره با <code>YuNet</code> و بهبود وضوح صورت.",
                "◈ <b>High / Medium / Low / Compact:</b> تنظیم دقیق کیفیت و حجم فایل.",
            ],
            "سطح کیفیت یا وضوح مورد نظر را از دکمه‌های شیشه‌ای انتخاب کنید:",
        ),
        reply_markup=_presets_inline_kb(),
        parse_mode="HTML",
    )


register_back(ImageQualitySG.choose_quality, _ask_image)


async def _run_image_preset(message: Message, state: FSMContext, preset: str, label_text: str, uid: int) -> None:
    data = await state.get_data()
    src_str = data.get("src_path")
    workdir_str = data.get("workdir")
    if not src_str or not workdir_str or not Path(src_str).exists():
        await _ask_image(message, state)
        return

    src = Path(src_str)
    workdir = Path(workdir_str)
    status = await message.answer(f"{emoji('wait')} در حال پردازش تصویر…", parse_mode="HTML")
    out_dir = workdir / f"out_{preset}"
    t0 = time.perf_counter()
    try:
        out, out_info = await run_limited(service.change_quality, src, out_dir, preset, user_id=uid)
        elapsed = time.perf_counter() - t0
        orig_sz = int(data.get("orig_size") or src.stat().st_size)
        orig_dims = data.get("orig_dims") or ""
        new_dims = f"{out_info.width}×{out_info.height}"
        if orig_sz > 0:
            diff_pct = round((1 - out_info.size_bytes / orig_sz) * 100)
            delta = f" ({diff_pct}% کاهش حجم)" if diff_pct > 0 else ""
        else:
            delta = ""
        engine_line = f"\n🧠 موتور: <code>{html.escape(out_info.engine)}</code>" if out_info.engine else ""
        face_line = (
            f"\n👤 چهره‌های ترمیم‌شده: <b>{out_info.faces_restored}</b>"
            if out_info.faces_restored > 0
            else ("\nℹ️ چهره‌ای در تصویر تشخیص داده نشد؛ کل تصویر با Real-ESRGAN ارتقا یافت." if preset == "face_restore" else "")
        )
        cap = (
            f"🖼 <b>{html.escape(label_text)}</b>\n"
            f"📐 {orig_dims} ← {new_dims} | ⏱ {elapsed:.1f}s\n"
            f"📦 {human_size(orig_sz)} ← {human_size(out_info.size_bytes)}{delta}{engine_line}{face_line}"
        )
        # Send as document so Telegram does not re-compress and alter the chosen quality
        fid, ftype = await send_path(message, out, display_name=out.name, caption=cap, kind="document")
        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
        await message.answer(
            "✨ اقدام پیشنهادی:",
            reply_markup=related_actions_kb([
                ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"),
                ("🔄 تبدیل فرمت (PDF/PNG/Sticker)", "ctx:goto:converter"),
            ]),
        )
    except FileTooBig:
        await message.answer(
            f"{emoji('error')} حجم خروجی از سقف مجاز تلگرام (۵۰MB) بیشتر شد. کیفیت متوسط یا کم‌حجم را امتحان کنید.",
            parse_mode="HTML",
        )
    except UnidentifiedImageError:
        await message.answer(f"{emoji('error')} فایل ارسال‌شده تصویر معتبری نیست.", parse_mode="HTML")
    except Exception as exc:
        log.warning("image_quality process failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "تغییر کیفیت تصویر ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(out_dir)
        await safe_delete(status)


@router.callback_query(F.data.startswith("iq:q:"))
async def cb_apply_quality(call: CallbackQuery, state: FSMContext) -> None:
    preset = call.data.split(":", 2)[2]
    label_text = service.PRESET_LABELS.get(preset)
    if not label_text:
        await call.answer("این گزینه معتبر نیست.", show_alert=True)
        return
    uid = call.from_user.id if call.from_user else 0
    await call.answer(f"انتخاب شد: {label_text}")
    if call.message:
        await _run_image_preset(call.message, state, preset, label_text, uid)


@router.message(ImageQualitySG.choose_quality, F.text.in_(set(service.PRESETS)))
async def apply_quality(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    preset = service.PRESETS[message.text]
    await _run_image_preset(message, state, preset, message.text, uid)


@router.message(ImageQualitySG.waiting_image, ~F.text.in_(MENU_TEXTS))
async def invalid_waiting_image(message: Message) -> None:
    await message.answer(
        f"{emoji('image_quality')} لطفاً یک عکس یا فایل تصویری بفرستید (برای بازگشت «بازگشت» را بزنید).",
        parse_mode="HTML",
    )


@router.message(ImageQualitySG.choose_quality, ~F.text.in_(MENU_TEXTS))
async def invalid_quality_choice(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً یکی از سطوح کیفیت زیر را انتخاب کنید یا عکس جدیدی بفرستید:",
        reply_markup=_presets_inline_kb(),
        parse_mode="HTML",
    )

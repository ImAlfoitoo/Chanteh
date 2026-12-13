"""Dedicated Noise Cancelling handler: receive voice/audio/video -> choose neural suppression level -> send clean result.

Strict color rule: ONLY Back (blue) and Home (red) carry color via core.keyboards.grid().
"""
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

from core.config import ToolMissing
from core.emoji_helper import emoji
from core.handlers import cleanup_state_workdir, clear_state, register_back
from core.keyboards import MENU_TEXTS, grid
from modules.noise_cancelling import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    ltr,
    register_ctx_payload,
    related_actions_kb,
    safe_delete,
    step_card,
    tool_card,
)
from utils.queue_manager import run_limited
from utils.tg_files import FileTooBig, MEDIA_FILTER, cleanup, human_size, new_workdir, save_incoming, send_path

log = logging.getLogger("chanteh.noise_cancelling")
router = Router(name="noise_cancelling")
LABEL = "🔇 حذف صدای مزاحم"


class NoiseCancelSG(StatesGroup):
    waiting_media = State()
    choose_level = State()


async def _ask_media(message: Message, state: FSMContext) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, src_path=None, orig_size=0, orig_dur=0.0, is_video=False)
    await state.set_state(NoiseCancelSG.waiting_media)
    await message.answer(
        tool_card(
            emoji("noise_cancelling"),
            "حذف صدای مزاحم",
            "حذف هوشمند نویز پس‌زمینه (باد، فن، خش‌خش میکروفون، خیابان و شلوغی محیط) از ویس، فایل صوتی و صدای ویدیو با حفظ طبیعی بودن صدا.",
            [
                "<b>پاک‌سازی هوشمند و سریع:</b> سه سطح قدرت برای ویس روزمره، صدای طبیعی و محیط‌های شلوغ، بدون افت کیفیت صدا",
                "<b>۴ سطح انتخابی:</b> پاک‌سازی فوق‌سریع، طبیعی 48kHz، حذف نویز قوی و حذف نویز حداکثری (محیط‌های شلوغ)",
                "<b>پشتیبانی از ویدیو:</b> جایگزینی صدای پاک‌سازی‌شده روی ویدیو بدون افت کیفیت تصویر",
            ],
            "فایل تا ۲۰ مگابایت و حداکثر ۲۰ دقیقه؛ حذف کامل همه صداهای مزاحم همیشه ممکن نیست.",
            "ویس، فایل صوتی یا ویدیوی خود را ارسال کنید:",
            breadcrumb="🏠 منو › 🧰 ابزارها › 🧹 حذف نویز",
            send_now="ویس تلگرام، فایل صوتی (MP3 / OGG / WAV / M4A / FLAC) یا ویدیوی خود را بفرستید",
            example="ویسی که در آن صدای باد یا فن شنیده می‌شود",
            output="نسخه صوت یا ویدیو با صدای مزاحم کمتر در همین چت",
        ),
        reply_markup=grid([], placeholder="ویس، فایل صوتی یا ویدیو ارسال کنید…"),
        parse_mode="HTML",
    )


register_back(NoiseCancelSG.choose_level, _ask_media)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _ask_media(message, state)


def _is_valid_media(message: Message) -> bool:
    if message.voice or message.audio or message.video or message.video_note:
        return True
    if message.document:
        return service.is_supported_media(message.document.file_name or "")
    return False


@router.message(NoiseCancelSG.waiting_media, MEDIA_FILTER)
@router.message(NoiseCancelSG.choose_level, MEDIA_FILTER)
async def receive_media(message: Message, state: FSMContext) -> None:
    if not _is_valid_media(message):
        await message.answer(
            step_card(
                emoji("error"),
                "فرمت ورودی پشتیبانی نمی‌شود",
                ["◈ لطفاً یک ویس، فایل صوتی (MP3 / OGG / WAV / M4A / FLAC) یا ویدیو ارسال کنید."],
            ),
            parse_mode="HTML",
        )
        return
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, src_path=None)

    uid = message.from_user.id if message.from_user else 0
    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
        info = await asyncio.to_thread(service.inspect_media, src)
    except FileTooBig:
        cleanup(workdir)
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم فایل ورودی 20 MB است."]),
            parse_mode="HTML",
        )
        return
    except ValueError:
        cleanup(workdir)
        await message.answer(
            step_card(emoji("error"), "فایل صوتی معتبر نیست", ["◈ فایل ارسال‌شده دارای جریان صوتی معتبر نیست."]),
            parse_mode="HTML",
        )
        return
    except Exception as exc:
        cleanup(workdir)
        log.warning("noise_cancelling inspect failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "بررسی فایل ناموفق بود", exc), parse_mode="HTML")
        return
    except BaseException:
        cleanup(workdir)
        raise

    dur_note = f" | {int(info.duration)}s" if info.duration > 0 else ""
    orig_size = src.stat().st_size
    is_vid = bool(message.video or message.video_note or (info.has_video and service.is_video_file(src)))
    await state.update_data(
        workdir=str(workdir),
        src_path=str(src),
        orig_size=orig_size,
        orig_dur=info.duration,
        is_video=is_vid,
    )
    await state.set_state(NoiseCancelSG.choose_level)
    kind_fa = "ویدیو (حذف نویز صدا با حفظ کیفیت تصویر)" if is_vid else "فایل صوتی / ویس"
    await message.answer(
        step_card(
            emoji("ok"),
            f"فایل دریافت شد ({human_size(orig_size)}{dur_note})",
            [
                f"◈ <b>نوع فایل:</b> {kind_fa}.",
                "",
                "  ▸ <b>پاک‌سازی فوق‌سریع:</b> بسیار سریع و کم‌مصرف (ایده‌آل برای ویس‌های روزمره).",
                "  ▸ <b>پاک‌سازی طبیعی (Natural 48kHz):</b> حفظ کامل لحن طبیعی صدا + حذف نویز ملایم.",
                "  ▸ <b>حذف نویز قوی (Deep Neural 48kHz):</b> حذف باد، فن، کولر و نویز میکروفون.",
                "  ▸ <b>حذف نویز حداکثری (Extreme):</b> قوی‌ترین حالت برای محیط‌های بسیار شلوغ.",
            ],
            "سطح نویز کنسلینگ را از دکمه‌های شیشه‌ای انتخاب کنید:",
        ),
        reply_markup=_levels_inline_kb(),
        parse_mode="HTML",
    )


def _levels_inline_kb() -> InlineKeyboardMarkup:
    """Strictly neutral Inline suppression-level selector (Reply keyboard stays clean Back/Home navigation)."""
    rows = [[InlineKeyboardButton(text=lbl, callback_data=f"nc:l:{lvl}")] for lbl, lvl in service.PRESETS.items()]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _run_noise_cancel(message: Message, state: FSMContext, level: str, label_text: str, uid: int) -> None:
    data = await state.get_data()
    src_str = data.get("src_path")
    workdir_str = data.get("workdir")
    if not src_str or not workdir_str or not Path(src_str).exists():
        await _ask_media(message, state)
        return

    src = Path(src_str)
    workdir = Path(workdir_str)
    orig_sz = int(data.get("orig_size") or src.stat().st_size)
    keep_video = bool(data.get("is_video", False))

    status = await message.answer(
        bidi_safe(f"{emoji('wait')} در حال حذف نویز عصبی ({html.escape(label_text)})…"),
        parse_mode="HTML",
    )
    out_dir = workdir / f"out_{level}"
    t0 = time.perf_counter()
    try:
        res = await run_limited(
            service.cancel_noise, src, out_dir, level, keep_video=keep_video, user_id=uid, status_msg=status
        )
        elapsed = time.perf_counter() - t0
        cap_lines = ["صدای مزاحم کاهش یافت؛ فایل جدید را در پایین دریافت کنید."]
        if res.noise_reduction_db >= 1.0:
            cap_lines.append(f"📉 <b>کاهش کف نویز:</b> <b>{ltr(f'{res.noise_reduction_db:.1f} dB')}</b>")
        cap_lines.append(
            f"◉ <b>حجم:</b> {ltr(human_size(orig_sz))} ← {ltr(human_size(res.size_bytes))}  |  ⏱ {ltr(f'{elapsed:.1f}s')}"
        )
        cap = step_card("🔇", html.escape(label_text), cap_lines)
        kind = "video" if res.is_video else "audio"
        fid, ftype = await send_path(message, res.output_path, display_name=res.output_path.name, caption=cap, kind=kind)
        next_btns: list[tuple[str, str]] = []
        if fid:
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": res.output_path.name})
            next_btns.append(("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"))
        next_btns.append(("🎙 تبدیل به متن", "ctx:goto:voice_to_text"))
        await message.answer(
            "✨ <b>اقدام پیشنهادی:</b>",
            reply_markup=related_actions_kb(next_btns),
            parse_mode="HTML",
        )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم خروجی بیش از سقف مجاز است", ["◈ حجم خروجی از سقف مجاز ارسال (۵۰۰MB) بیشتر شد."]),
            parse_mode="HTML",
        )
    except ValueError as exc:
        if "media_too_long" in str(exc):
            await message.answer(
                step_card(emoji("error"), "مدت فایل طولانی است", ["◈ مدت فایل بیش از سقف مجاز (۲۰ دقیقه) است."]),
                parse_mode="HTML",
            )
        else:
            await message.answer(
                step_card(emoji("error"), "فایل صوتی معتبر نیست", ["◈ فایل ارسال‌شده جریان صوتی معتبری ندارد."]),
                parse_mode="HTML",
            )
    except ToolMissing as exc:
        await message.answer(
            step_card(emoji("error"), "پاک‌سازی صدا فعلاً آماده نیست", ["کمی بعد فایل را دوباره بفرستید؛ اگر مشکل ادامه داشت از بخش پشتیبانی پیام بدهید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("noise_cancelling process failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "حذف نویز ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(out_dir)
        await safe_delete(status)


@router.callback_query(F.data.startswith("nc:l:"))
async def cb_apply_noise_cancel(call: CallbackQuery, state: FSMContext) -> None:
    level = call.data.split(":", 2)[2]
    label_text = service.PRESET_LABELS.get(level)
    if not label_text:
        await call.answer("این گزینه معتبر نیست.", show_alert=True)
        return
    data = await state.get_data()
    src_str = data.get("src_path")
    if not src_str or not Path(src_str).exists():
        await call.answer("این فایل منقضی شده است؛ لطفاً دوباره فایل بفرستید.", show_alert=True)
        if call.message:
            await _ask_media(call.message, state)
        return
    uid = call.from_user.id if call.from_user else 0
    await call.answer(f"انتخاب شد: {label_text}")
    if call.message:
        await _run_noise_cancel(call.message, state, level, label_text, uid)


@router.message(NoiseCancelSG.choose_level, F.text.in_(set(service.PRESETS)))
async def apply_noise_cancel(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    level = service.PRESETS[message.text]
    await _run_noise_cancel(message, state, level, message.text, uid)


@router.message(NoiseCancelSG.waiting_media, ~F.text.in_(MENU_TEXTS))
async def invalid_waiting_media(message: Message) -> None:
    await message.answer(
        f"{emoji('noise_cancelling')} لطفاً یک ویس، فایل صوتی یا ویدیو ارسال کنید (برای بازگشت «بازگشت» را بزنید).",
        parse_mode="HTML",
    )


@router.message(NoiseCancelSG.choose_level, ~F.text.in_(MENU_TEXTS))
async def invalid_level_choice(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً یکی از سطوح نویز کنسلینگ زیر را انتخاب کنید یا فایل جدیدی بفرستید:",
        reply_markup=_levels_inline_kb(),
        parse_mode="HTML",
    )

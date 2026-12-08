"""Video Quality Changer handler: receive video -> choose resolution/quality -> send re-encoded MP4."""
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
from database import db
from modules.video_quality import service
from utils.bot_ui import (
    format_error_reply,
    pop_pending_job,
    pre_action_kb,
    register_ctx_payload,
    register_pending_job,
    related_actions_kb,
    safe_clear_markup,
    safe_delete,
    step_card,
    tool_card,
)
from utils.queue_manager import run_limited
from utils.tg_files import FileTooBig, cleanup, human_size, new_workdir, save_incoming, send_path

log = logging.getLogger("chanteh.video_quality")
router = Router(name="video_quality")
LABEL = "🎞 افزایش کیفیت ویدیو / Video"
HEAVY_VIDEO_BYTES = 3 * 1024 * 1024  # Show pre-action quick summary & cancel for videos >= 3MB or >= 45s
HEAVY_VIDEO_SECONDS = 45.0


class VideoQualitySG(StatesGroup):
    waiting_video = State()
    choose_quality = State()


async def _ask_video(message: Message, state: FSMContext) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, src_path=None, orig_size=0, orig_dims="")
    await state.set_state(VideoQualitySG.waiting_video)
    await message.answer(
        tool_card(
            emoji("video_quality"),
            "افزایش کیفیت ویدیو / Video Quality",
            "ارتقای وضوح هوشمند ویدیو (شبیه RTX VSR) یا تغییر رزولوشن و کاهش حجم ویدیو به فرمت سازگار MP4.",
            [
                "حالت <b>AI Enhance 1080p / 720p</b> (حذف بلوک‌های فشرده‌سازی، نویزگیری هوشمند، بزرگ‌نمایی Lanczos، شارپ‌کردن FidelityFX CAS و شفاف‌سازی صدا)",
                "تغییر سریع کیفیت به <code>1080p</code>، <code>720p</code>، <code>480p</code>، <code>360p</code> و <code>240p</code> با حفظ نسبت عمودی/افقی",
            ],
            "سقف ویدیوی ورودی ۲۰MB، خروجی ۵۰MB؛ مدت حداکثر <b>۱۰ دقیقه</b> برای تغییر کیفیت عادی و <b>۳ دقیقه</b> برای حالت <code>AI Enhance</code>.",
            "ویدیوی مورد نظر را بفرستید:",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )


register_back(VideoQualitySG.choose_quality, _ask_video)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _ask_video(message, state)


def _is_valid_incoming_video(message: Message) -> bool:
    if message.video or message.animation or message.video_note:
        return True
    if message.document:
        return service.is_supported_video(message.document.file_name or "")
    return False


@router.message(VideoQualitySG.waiting_video, F.video | F.document | F.animation | F.video_note)
@router.message(VideoQualitySG.choose_quality, F.video | F.document | F.animation | F.video_note)
async def receive_video(message: Message, state: FSMContext) -> None:
    if not _is_valid_incoming_video(message):
        await message.answer(
            f"{emoji('error')} لطفاً یک فایل ویدیویی معتبر (MP4 / MKV / MOV / WebM…) ارسال کنید.",
            parse_mode="HTML",
        )
        return
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, src_path=None)

    uid = message.from_user.id if message.from_user else 0
    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
        summary = await asyncio.to_thread(service.inspect_video, src)
    except FileTooBig:
        cleanup(workdir)
        await message.answer(f"{emoji('error')} حداکثر حجم ویدیوی ورودی ۲۰MB است.", parse_mode="HTML")
        return
    except ValueError:
        cleanup(workdir)
        await message.answer(f"{emoji('error')} فایل ارسال‌شده دارای جریان ویدیویی معتبر نیست.", parse_mode="HTML")
        return
    except Exception as exc:
        cleanup(workdir)
        log.warning("video_quality inspect failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "بررسی ویدیو ناموفق بود", exc), parse_mode="HTML")
        return

    dims = f"{summary.width}×{summary.height}" if summary.width and summary.height else "نامشخص"
    dur_note = f" | {int(summary.duration)}s" if summary.duration > 0 else ""
    await state.update_data(
        workdir=str(workdir),
        src_path=str(src),
        orig_size=summary.size_bytes,
        orig_dims=dims,
        orig_dur=summary.duration,
    )
    await state.set_state(VideoQualitySG.choose_quality)
    await message.answer(
        step_card(
            emoji("ok"),
            f"ویدیو دریافت شد ({dims} | {human_size(summary.size_bytes)}{dur_note})",
            [
                "◈ <b>AI Enhance 1080p / 720p:</b> پاک‌سازی نویز و فشرده‌سازی + افزایش وضوح واقعی (تا ۳ دقیقه).",
                "◈ <b>1080p تا 240p:</b> بازکدگذاری سریع برای کاهش حجم یا تغییر رزولوشن (تا ۱۰ دقیقه).",
            ],
            "کیفیت خروجی مورد نظر را از دکمه‌های شیشه‌ای انتخاب کنید:",
        ),
        reply_markup=_presets_inline_kb(),
        parse_mode="HTML",
    )


def _presets_inline_kb() -> InlineKeyboardMarkup:
    """Strictly neutral Inline quality selector (Reply keyboard stays clean Back/Home navigation)."""
    items = list(service.PRESETS.items())
    rows: list[list[InlineKeyboardButton]] = []
    ai_items = [(lbl, c) for lbl, c in items if "enhance" in c]
    std_items = [(lbl, c) for lbl, c in items if "enhance" not in c]
    for lbl, c in ai_items:
        rows.append([InlineKeyboardButton(text=lbl, callback_data=f"vq:q:{c}")])
    for i in range(0, len(std_items), 2):
        rows.append([InlineKeyboardButton(text=lbl, callback_data=f"vq:q:{c}") for lbl, c in std_items[i : i + 2]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _execute_video_quality(
    message: Message,
    src: Path,
    workdir: Path,
    code: str,
    label_text: str,
    orig_sz: int,
    orig_dims: str,
    uid: int,
) -> None:
    status_label = html.escape(label_text)
    status = await message.answer(f"{emoji('wait')} در حال پردازش ویدیو ({status_label})…", parse_mode="HTML")
    out_dir = workdir / f"out_{code}"
    t0 = time.perf_counter()
    try:
        out, out_sum = await run_limited(service.change_quality, src, out_dir, code, user_id=uid)
        elapsed = time.perf_counter() - t0
        new_dims = f"{out_sum.width}×{out_sum.height}" if out_sum.width and out_sum.height else code
        if orig_sz > 0:
            diff_pct = round((1 - out_sum.size_bytes / orig_sz) * 100)
            delta = f" ({diff_pct}% کاهش حجم)" if diff_pct > 0 else ""
        else:
            delta = ""
        engine_line = "\n🧠 پردازش: <code>FFmpeg Deblock + Denoise + Lanczos + FidelityFX CAS</code>" if out_sum.enhanced else ""
        cap = (
            f"🎞 <b>{status_label}</b>\n"
            f"📐 {orig_dims} ← {new_dims} | ⏱ {elapsed:.1f}s\n"
            f"📦 {human_size(orig_sz)} ← {human_size(out_sum.size_bytes)}{delta}{engine_line}"
        )
        fid, ftype = await send_path(message, out, display_name=out.name, caption=cap, kind="video")
        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
        await message.answer(
            "✨ اقدام پیشنهادی:",
            reply_markup=related_actions_kb([
                ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"),
                ("🔄 تبدیل به GIF / MP3", "ctx:goto:converter"),
            ]),
        )
    except FileTooBig:
        await message.answer(
            f"{emoji('error')} حجم ویدیوی خروجی از سقف مجاز تلگرام (۵۰MB) بیشتر شد. کیفیت پایین‌تر (مثل 480p یا 360p) را انتخاب کنید.",
            parse_mode="HTML",
        )
    except ValueError as exc:
        if "enhance_too_long" in str(exc):
            await message.answer(
                f"{emoji('error')} مدت ویدیو برای حالت <b>AI Enhance</b> بیش از سقف ۳ دقیقه است (جهت جلوگیری از فشار سنگین CPU).\n"
                "💡 برای ویدیوهای طولانی‌تر از گزینه‌های سریع <code>720p</code> یا <code>480p</code> استفاده کنید.",
                parse_mode="HTML",
            )
        elif "video_too_long" in str(exc):
            await message.answer(
                f"{emoji('error')} مدت ویدیو بیش از سقف مجاز (۱۰ دقیقه) است.",
                parse_mode="HTML",
            )
        else:
            await message.answer(f"{emoji('error')} فایل ارسال‌شده ویدیوی معتبری نیست.", parse_mode="HTML")
    except ToolMissing as exc:
        await message.answer(f"{emoji('error')} ابزار لازم نصب نیست: {exc}", parse_mode="HTML")
    except Exception as exc:
        log.warning("video_quality process failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "تغییر کیفیت ویدیو ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(out_dir)
        await safe_delete(status)


async def _dispatch_video_preset(message: Message, state: FSMContext, code: str, label_text: str, uid: int) -> None:
    data = await state.get_data()
    src_str = data.get("src_path")
    workdir_str = data.get("workdir")
    if not src_str or not workdir_str or not Path(src_str).exists():
        await _ask_video(message, state)
        return

    src = Path(src_str)
    workdir = Path(workdir_str)
    orig_sz = int(data.get("orig_size") or src.stat().st_size)
    orig_dims = data.get("orig_dims") or ""
    orig_dur = float(data.get("orig_dur") or 0.0)

    # Pre-action summary & instant cancel on heavy videos (>= 3MB or >= 45s)
    if orig_sz >= HEAVY_VIDEO_BYTES or orig_dur >= HEAVY_VIDEO_SECONDS:
        tok = register_pending_job(
            uid,
            {
                "src": str(src),
                "workdir": str(workdir),
                "code": code,
                "label": label_text,
                "orig_sz": orig_sz,
                "orig_dims": orig_dims,
            },
        )
        await message.answer(
            step_card(
                "📋",
                "تأیید پردازش ویدیو",
                [
                    f"◈ <b>فایل:</b> <code>{html.escape(src.name)}</code> ({orig_dims} | {human_size(orig_sz)})",
                    f"◉ <b>کیفیت هدف:</b> <b>{html.escape(label_text)}</b>",
                ],
                "برای شروع پردازش یا لغو فوری، انتخاب کنید:",
            ),
            reply_markup=pre_action_kb(tok, prefix="vqpj"),
            parse_mode="HTML",
        )
        return

    await _execute_video_quality(message, src, workdir, code, label_text, orig_sz, orig_dims, uid)


@router.callback_query(F.data.startswith("vq:q:"))
async def cb_apply_quality(call: CallbackQuery, state: FSMContext) -> None:
    code = call.data.split(":", 2)[2]
    label_map = {v: k for k, v in service.PRESETS.items()}
    label_text = label_map.get(code)
    if not label_text:
        await call.answer("این گزینه معتبر نیست.", show_alert=True)
        return
    uid = call.from_user.id if call.from_user else 0
    await call.answer(f"انتخاب شد: {label_text}")
    if call.message:
        await _dispatch_video_preset(call.message, state, code, label_text, uid)


@router.message(VideoQualitySG.choose_quality, F.text.in_(set(service.PRESETS)))
async def apply_quality(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    code = service.PRESETS[message.text]
    await _dispatch_video_preset(message, state, code, message.text, uid)


@router.callback_query(F.data.startswith("vqpj:"))
async def handle_video_pending(call: CallbackQuery) -> None:
    _, action, tok = call.data.split(":", 2)
    uid = call.from_user.id if call.from_user else 0
    job = pop_pending_job(tok, uid)
    await safe_clear_markup(call)
    if not job:
        await call.answer("این عملیات قبلاً اجرا یا لغو شده است.")
        return
    if action == "no":
        await call.answer("لغو شد ❌")
        await call.message.answer("❌ تغییر کیفیت ویدیو لغو شد (می‌توانید کیفیت دیگری انتخاب کنید یا «بازگشت» بزنید).")
        return
    await call.answer("شروع پردازش…")
    src = Path(job["src"])
    if not src.exists():
        await call.message.answer(f"{emoji('error')} فایل موقت منقضی شده؛ لطفاً ویدیو را دوباره ارسال کنید.", parse_mode="HTML")
        return
    await _execute_video_quality(
        call.message,
        src,
        Path(job["workdir"]),
        job["code"],
        job["label"],
        int(job["orig_sz"]),
        job["orig_dims"],
        uid,
    )


@router.message(VideoQualitySG.waiting_video, ~F.text.in_(MENU_TEXTS))
async def invalid_waiting_video(message: Message) -> None:
    await message.answer(
        f"{emoji('video_quality')} لطفاً یک ویدیو ارسال کنید (برای بازگشت «بازگشت» را بزنید).",
        parse_mode="HTML",
    )


@router.message(VideoQualitySG.choose_quality, ~F.text.in_(MENU_TEXTS))
async def invalid_quality_choice(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً یکی از کیفیت‌های زیر را انتخاب کنید یا ویدیوی جدیدی بفرستید:",
        reply_markup=_presets_inline_kb(),
        parse_mode="HTML",
    )

"""Audio Quality Enhancement handler: receive voice/audio/video -> choose DSP preset -> send crisp MP3."""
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
from modules.audio_quality import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    glass_box,
    ltr,
    pop_pending_job,
    pre_action_kb,
    register_ctx_payload,
    register_pending_job,
    output_actions_kb,
    safe_clear_markup,
    safe_delete,
    step_card,
    tool_card,
)
from utils.queue_manager import run_limited
from utils.tg_files import FileTooBig, MEDIA_FILTER, cleanup, human_size, new_workdir, save_incoming, send_path

log = logging.getLogger("chanteh.audio_quality")
router = Router(name="audio_quality")
LABEL = "🔊 واضح‌تر کردن صدا"
HEAVY_AUDIO_BYTES = 4 * 1024 * 1024


class AudioQualitySG(StatesGroup):
    waiting_audio = State()
    choose_quality = State()


async def _ask_audio(message: Message, state: FSMContext) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, src_path=None, orig_size=0, orig_dur=0.0)
    await state.set_state(AudioQualitySG.waiting_audio)
    await message.answer(
        tool_card(
            emoji("audio_quality"),
            "شفاف‌تر و بلندتر کردن صدا",
            "پاک‌سازی نویز، رفع بم و خفگی صدا، افزایش بلندی صداهای ضعیف و شفاف‌سازی حرفه‌ای ویس و فایل صوتی.",
            [
                "۴ پروفایل آماده (<code>Studio Voice</code>، <code>Deep Denoise</code>، <code>Loud &amp; Clear</code> و <code>Music Clarity</code>)",
                "پردازش دو مرحله‌ای دقیق (حذف صدای بم مزاحم، نویزگیری، شفاف‌سازی و یکسان‌سازی بلندی صدا)",
            ],
            "فایل تا ۲۰ مگابایت و حداکثر ۱۵ دقیقه.",
            "ویس، فایل صوتی یا ویدیوی خود را ارسال کنید:",
            breadcrumb="🏠 منو › 🧰 ابزارها › ✨ کیفیت › 🎵 بهبود صدا",
            send_now="یک ویس یا فایل صوتی بفرستید؛ سپس نوع بهبود را انتخاب کنید",
            example="ویس جلسه که صدای گوینده در آن ضعیف است",
            output="نسخه واضح‌تر صدا به‌صورت فایل آهنگ در همین چت",
        ),
        reply_markup=grid([], placeholder="ویس، فایل صوتی یا ویدیو ارسال کنید…"),
        parse_mode="HTML",
    )


register_back(AudioQualitySG.choose_quality, _ask_audio)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _ask_audio(message, state)


def _is_valid_incoming_audio(message: Message) -> bool:
    if message.voice or message.audio or message.video or message.video_note:
        return True
    if message.document:
        return service.is_supported_audio(message.document.file_name or "")
    return False


@router.message(AudioQualitySG.waiting_audio, MEDIA_FILTER)
@router.message(AudioQualitySG.choose_quality, MEDIA_FILTER)
async def receive_audio(message: Message, state: FSMContext) -> None:
    if not _is_valid_incoming_audio(message):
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
        summary = await asyncio.to_thread(service.inspect_audio, src)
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
        log.warning("audio_quality inspect failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "بررسی فایل صوتی ناموفق بود", exc), parse_mode="HTML")
        return
    except BaseException:
        cleanup(workdir)
        raise

    dur_note = f" | {int(summary.duration)}s" if summary.duration > 0 else ""
    await state.update_data(workdir=str(workdir), src_path=str(src), orig_size=summary.size_bytes, orig_dur=summary.duration)
    await state.set_state(AudioQualitySG.choose_quality)
    await message.answer(
        step_card(
            emoji("ok"),
            f"فایل صوتی دریافت شد ({human_size(summary.size_bytes)}{dur_note})",
            [
                "◈ برای ویس و پادکست «گفتار واضح» پیشنهاد می‌شود.",
                "◉ برای صدای محیط شلوغ «حذف نویز قوی» و برای صدای آهسته «بلندتر کردن صدا» را بزنید.",
            ],
            "حالت بهبود کیفیت صدا را از دکمه‌های شیشه‌ای انتخاب کنید:",
        ),
        reply_markup=_presets_inline_kb(),
        parse_mode="HTML",
    )


def _presets_inline_kb() -> InlineKeyboardMarkup:
    """Strictly neutral Inline DSP preset selector (Reply keyboard stays clean Back/Home navigation)."""
    rows = [[InlineKeyboardButton(text=lbl, callback_data=f"aq:q:{pr}")] for lbl, pr in service.PRESETS.items()]
    speeds = [InlineKeyboardButton(text=f'سرعت {rate}×', callback_data=f'aq:q:{key}') for key, rate in service.SPEEDS.items()]
    rows.extend([speeds[:2], speeds[2:]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _execute_audio_enhance(
    message: Message,
    src: Path,
    workdir: Path,
    preset: str,
    label_text: str,
    orig_sz: int,
    uid: int,
) -> None:
    status = await message.answer(
        bidi_safe(f"{emoji('wait')} در حال بهبود کیفیت صدا ({html.escape(label_text)})…"),
        parse_mode="HTML",
    )
    out_dir = workdir / f"out_{preset}"
    t0 = time.perf_counter()
    try:
        out, out_sum = await run_limited(service.enhance_audio, src, out_dir, preset, user_id=uid, status_msg=status)
        elapsed = time.perf_counter() - t0
        desc = 'سرعت پخش با حفظ زیر و بمی صدا تغییر کرد.' if preset in service.SPEEDS else html.escape(str(service.PRESET_SPECS[preset][-1]))
        cap = step_card(
            "🎧",
            html.escape(label_text),
            [
                f"◈ {desc}",
                f"◉ {ltr(human_size(orig_sz))} ← {ltr(human_size(out_sum.size_bytes))}  |  ⏱ {ltr(f'{elapsed:.1f}s')}",
            ],
        )
        fid, ftype = await send_path(message, out, display_name=out.name, caption=cap, kind="audio")
        ctx_tok = None
        if fid:
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
        await message.answer(
            "✨ <b>اقدام پیشنهادی:</b>",
            reply_markup=output_actions_kb(ftype, out.name, source="audio_quality", token=ctx_tok),
            parse_mode="HTML",
        )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم خروجی بیش از سقف مجاز است", ["◈ حجم خروجی از سقف مجاز ارسال (۵۰۰MB) بیشتر شد."]),
            parse_mode="HTML",
        )
    except ValueError as exc:
        if "audio_too_long" in str(exc):
            await message.answer(
                step_card(emoji("error"), "مدت فایل صوتی طولانی است", ["◈ مدت فایل صوتی بیش از سقف مجاز (۱۵ دقیقه) است."]),
                parse_mode="HTML",
            )
        else:
            await message.answer(
                step_card(emoji("error"), "فایل صوتی معتبر نیست", ["◈ فایل ارسال‌شده جریان صوتی معتبری ندارد."]),
                parse_mode="HTML",
            )
    except ToolMissing as exc:
        await message.answer(
            step_card(emoji("error"), "پردازش صدا فعلاً آماده نیست", ["کمی بعد فایل را دوباره بفرستید؛ اگر مشکل ادامه داشت از بخش پشتیبانی پیام بدهید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("audio_quality process failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "افزایش کیفیت صوت ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(out_dir)
        await safe_delete(status)


async def _dispatch_audio_preset(message: Message, state: FSMContext, preset: str, label_text: str, uid: int) -> None:
    data = await state.get_data()
    src_str = data.get("src_path")
    workdir_str = data.get("workdir")
    if not src_str or not workdir_str or not Path(src_str).exists():
        await _ask_audio(message, state)
        return

    src = Path(src_str)
    workdir = Path(workdir_str)
    orig_sz = int(data.get("orig_size") or src.stat().st_size)

    if orig_sz >= HEAVY_AUDIO_BYTES:
        tok = register_pending_job(uid, {"src": str(src), "workdir": str(workdir), "preset": preset, "label": label_text, "orig_sz": orig_sz})
        await message.answer(
            step_card(
                "📋",
                "تأیید پردازش صوت",
                [
                    f"◈ <b>فایل:</b> <code>{html.escape(src.name)}</code> ({human_size(orig_sz)})",
                    f"◉ <b>پروفایل انتخابی:</b> <b>{html.escape(label_text)}</b>",
                ],
                "شروع کنم یا لغو شود؟",
            ),
            reply_markup=pre_action_kb(tok, prefix="aqpj"),
            parse_mode="HTML",
        )
        return

    await _execute_audio_enhance(message, src, workdir, preset, label_text, orig_sz, uid)


@router.callback_query(F.data.startswith("aq:q:"))
async def cb_apply_quality(call: CallbackQuery, state: FSMContext) -> None:
    preset = call.data.split(":", 2)[2]
    label_map = {v: k for k, v in service.PRESETS.items()}
    label_map.update({key: f'سرعت {rate}×' for key, rate in service.SPEEDS.items()})
    label_text = label_map.get(preset)
    if not label_text:
        await call.answer("این گزینه معتبر نیست.", show_alert=True)
        return
    src_str = (await state.get_data()).get("src_path")
    if not src_str or not Path(src_str).exists():
        await call.answer("این فایل منقضی شده است؛ لطفاً دوباره فایل صوتی بفرستید.", show_alert=True)
        if call.message:
            await _ask_audio(call.message, state)
        return
    uid = call.from_user.id if call.from_user else 0
    await call.answer(f"انتخاب شد: {label_text}")
    if call.message:
        await _dispatch_audio_preset(call.message, state, preset, label_text, uid)


@router.message(AudioQualitySG.choose_quality, F.text.in_(set(service.PRESETS)))
async def apply_quality(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    preset = service.PRESETS[message.text]
    await _dispatch_audio_preset(message, state, preset, message.text, uid)


@router.callback_query(F.data.startswith("aqpj:"))
async def handle_audio_pending(call: CallbackQuery) -> None:
    _, choice, tok = call.data.split(":", 2)
    uid = call.from_user.id if call.from_user else 0
    job = pop_pending_job(tok, uid)
    if not job:
        await call.answer("این عملیات قبلاً اجرا یا لغو شده است.")
        await safe_clear_markup(call)
        return
    if choice == "no":
        await call.answer("لغو شد ❌")
        await safe_clear_markup(call)
        if call.message:
            await call.message.answer(
                step_card("❌", "افزایش کیفیت صوت لغو شد", ["◈ می‌توانید پروفایل دیگری انتخاب کنید یا فایل جدیدی بفرستید."]),
                reply_markup=_presets_inline_kb(),
                parse_mode="HTML",
            )
        return
    await call.answer("شروع پردازش…")
    await safe_clear_markup(call)
    if not call.message:
        return
    src = Path(job["src"])
    if not src.exists():
        await call.message.answer(
            step_card(emoji("error"), "فایل موقت منقضی شد", ["◈ لطفاً فایل صوتی را دوباره ارسال کنید."]),
            parse_mode="HTML",
        )
        return
    await _execute_audio_enhance(call.message, src, Path(job["workdir"]), job["preset"], job["label"], int(job["orig_sz"]), uid)


@router.message(AudioQualitySG.waiting_audio, ~F.text.in_(MENU_TEXTS))
async def invalid_waiting_audio(message: Message) -> None:
    await message.answer(
        f"{emoji('audio_quality')} لطفاً یک ویس، فایل صوتی یا ویدیو ارسال کنید (برای بازگشت «بازگشت» را بزنید).",
        parse_mode="HTML",
    )


@router.message(AudioQualitySG.choose_quality, ~F.text.in_(MENU_TEXTS))
async def invalid_quality_choice(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً یکی از حالات بهبود کیفیت صدا را از دکمه‌های شیشه‌ای انتخاب کنید یا فایل جدیدی بفرستید:",
        reply_markup=_presets_inline_kb(),
        parse_mode="HTML",
    )

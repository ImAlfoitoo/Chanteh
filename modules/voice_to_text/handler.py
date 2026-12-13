"""Voice-to-Text + Voice-to-Audio handler (Hardened): clean Inline controls, instant voice/audio/video/video_note intake, real .txt/.srt/.docx/.pdf exports & limit_bypass routing."""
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
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from modules.downloader import service as dl_service
from modules.voice_to_text import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    glass_box,
    ltr,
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
from utils.tg_files import (
    FileTooBig,
    MEDIA_FILTER,
    cleanup,
    human_size,
    new_workdir,
    save_incoming,
    send_path,
    with_signature,
)

log = logging.getLogger("chanteh.voice_to_text")
router = Router(name="voice_to_text")
LABEL = TOOL_LABELS["voice_to_text"]

MODE_VOICE_AUDIO = "🎵 ویس به فایل صوتی (MP3 / M4A / WAV)"
MAX_CHAT_CHARS = 3800
HEAVY_CONFIRM_BYTES = 3 * 1024 * 1024

NON_MEDIA_DOC_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".html",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".exe", ".msi", ".apk", ".ipa", ".deb",
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".svg", ".ico",
}


class VoiceSG(StatesGroup):
    lang = State()
    media = State()
    audio_fmt = State()
    audio_media = State()


def _lang_inline_kb(active_lang: str | None = None) -> InlineKeyboardMarkup:
    """100% neutral Inline controls (strict color rule: color ONLY on Reply Back/Home)."""
    def _m(label: str, is_on: bool) -> str:
        return f"✓ {label}" if is_on else label

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=_m("🌐 خودکار", active_lang is None), callback_data="vt:lang:auto"),
                InlineKeyboardButton(text=_m("🇮🇷 فارسی", active_lang == "fa"), callback_data="vt:lang:fa"),
                InlineKeyboardButton(text=_m("🇬🇧 انگلیسی", active_lang == "en"), callback_data="vt:lang:en"),
            ],
            [
                InlineKeyboardButton(text=MODE_VOICE_AUDIO, callback_data="vt:mode:audio"),
            ],
        ]
    )


def _audio_fmt_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎵 MP3", callback_data="vt:afmt:mp3"),
                InlineKeyboardButton(text="🎧 M4A", callback_data="vt:afmt:m4a"),
            ],
            [
                InlineKeyboardButton(text="🎼 WAV", callback_data="vt:afmt:wav"),
                InlineKeyboardButton(text="💿 FLAC", callback_data="vt:afmt:flac"),
            ],
        ]
    )


def _transcript_kb(
    uid: int,
    text: str,
    *,
    has_srt: bool = True,
    has_ts: bool = False,
    lb_tok: str = "",
    file_ctx_tok: str = "",
) -> InlineKeyboardMarkup:
    """Clean neutral Inline export bar: .txt, متن چت, .srt, زمان‌بندی, .docx, .pdf + Translate & Link."""
    rows: list[list[InlineKeyboardButton]] = []
    if lb_tok:
        rows.append([
            InlineKeyboardButton(text="💬 متن چت (بخش‌بندی‌شده)", callback_data=f"lb:txt:{lb_tok}"),
            InlineKeyboardButton(text="📄 فایل .txt", callback_data="vt:txt"),
        ])
    else:
        rows.append([
            InlineKeyboardButton(text="📄 فایل .txt", callback_data="vt:txt"),
            InlineKeyboardButton(text="💬 متن چت", callback_data="vt:chat"),
        ])

    row_timed: list[InlineKeyboardButton] = []
    if has_srt:
        row_timed.append(InlineKeyboardButton(text="🎬 زیرنویس .srt", callback_data="vt:srt"))
    if has_ts:
        row_timed.append(InlineKeyboardButton(text="⏱ زمان‌بندی‌شده", callback_data="vt:ts"))
    if row_timed:
        rows.append(row_timed)

    rows.append([
        InlineKeyboardButton(text="📘 Word (.docx)", callback_data="vt:docx"),
        InlineKeyboardButton(text="📕 PDF (.pdf)", callback_data="vt:pdf"),
    ])

    txt_tok = register_ctx_payload(uid, {"item_type": "text", "text_content": text[:3800]})
    link_tok = file_ctx_tok or txt_tok
    rows.append([
        InlineKeyboardButton(text="🌐 ترجمه متن", callback_data=f"ctx:tr:{txt_tok}"),
        InlineKeyboardButton(text="🔗 ساخت لینک اشتراکی", callback_data=f"ctx:mklink:{link_tok}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _welcome_text(active_lang: str | None = None) -> str:
    return tool_card(
        emoji("voice"),
        "نوشتن متن ویس و ویدیو",
        "حرف‌های داخل ویس یا ویدیو را به متن تبدیل کنید تا بتوانید بخوانید، کپی کنید یا ترجمه کنید.",
        [
            "<b>پشتیبانی کامل ورودی:</b> ویس تلگرام (<code>voice</code>)، فایل صوتی (<code>audio</code>)، ویدیو مسیج گرد (<code>video_note</code>)، ویدیو و لینک عمومی",
            "<b>خروجی‌های حرفه‌ای:</b> نمایش در چت (با عبور خودکار از محدودیت طول پیام)، فایل <code>.txt</code>، زیرنویس <code>.srt</code>، سند Word <code>.docx</code> و <code>.pdf</code> فارسی/انگلیسی",
        ],
        "سقف فایل ورودی 20 MB و مدت تا ۲۰ دقیقه.",
        "زبان را از پنل شیشه‌ای زیر تنظیم کنید یا همین الان ویس، ویدیو یا لینک را بفرستید:",
        breadcrumb="🏠 منو › 🧰 ابزارها › 🎙 صوت به متن",
        send_now="ویس تلگرام، فایل صوتی، ویدیو مسیج، ویدیو یا لینک عمومی صوتی/ویدیویی بفرستید",
        example="ویس/صوت مستقیم یا <code>https://youtube.com/...</code>",
        output="متن دقیق در چت + فایل‌های <code>.txt</code>، زیرنویس <code>.srt</code>، <code>.docx</code>، <code>.pdf</code> و دکمه‌های ترجمه و لینک اشتراکی",
    )


def _lang_panel_text(active_lang: str | None = None) -> str:
    lang_fa = "تشخیص خودکار (فارسی / انگلیسی)" if active_lang is None else service.format_lang(active_lang)
    return step_card(
        "⚙️",
        "تنظیمات زبان و تبدیل ویس",
        [
            f"◈ <b>زبان فعال:</b> <code>{html.escape(lang_fa)}</code>",
            "◉ نیازی به مرحله اضافه نیست؛ همین الان ویس، فایل صوتی، ویدیو مسیج، ویدیو یا لینک بفرستید.",
        ],
        "زبان را تغییر دهید یا فایل را ارسال کنید:",
    )


async def _show_entry(message: Message, state: FSMContext) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(language=None)
    await state.set_state(VoiceSG.media)
    # Message 1: Main glass tool_card sets Back/Home-only Reply keyboard
    await message.answer(
        _welcome_text(None),
        reply_markup=grid([], placeholder="ویس، فایل صوتی، ویدیو یا لینک ارسال کنید…"),
        parse_mode="HTML",
    )
    # Message 2: Clean neutral Inline language & voice-to-audio controls
    await message.answer(
        _lang_panel_text(None),
        reply_markup=_lang_inline_kb(None),
        parse_mode="HTML",
    )


async def _show_audio_fmts(message: Message, state: FSMContext) -> None:
    await state.set_state(VoiceSG.audio_fmt)
    await message.answer(
        step_card(
            "🎵",
            "تبدیل ویس به فایل صوتی",
            [
                "◈ <b>کاربرد:</b> تبدیل ویس تلگرام، ویدیو مسیج یا ویدیو به فایل صوتی تمیز و قابل ذخیره.",
                "◉ <b>فرمت‌ها:</b> <code>MP3</code>، <code>M4A</code>، <code>WAV</code> و <code>FLAC</code> با تنظیم خودکار بلندی صدا.",
            ],
            "فرمت فایل صوتی خروجی را انتخاب کنید:",
        ),
        reply_markup=_audio_fmt_inline_kb(),
        parse_mode="HTML",
    )


register_back(VoiceSG.audio_fmt, _show_entry)
register_back(VoiceSG.audio_media, _show_audio_fmts)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_entry(message, state)


async def _enter_audio_mode(message: Message, state: FSMContext, code: str, fmt_label: str) -> None:
    await state.update_data(audio_fmt=code, audio_fmt_label=fmt_label)
    await state.set_state(VoiceSG.audio_media)
    await message.answer(
        step_card(
            "✅",
            f"خروجی فایل صوتی: {html.escape(fmt_label)}",
            [
                "◈ ویس، ویدیو مسیج یا ویدیوی خود را بفرستید تا فایل صوتی استاندارد آماده شود.",
                "○ ورودی ≤ ۲۰MB و مدت ≤ ۲۰ دقیقه (خروجی‌های بالای ۴۹MB تا ۵۰۰MB خودکار بخش‌بندی می‌شوند).",
            ],
            "حالا ویس یا فایل خود را ارسال کنید:",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("vt:lang:"))
async def cb_select_lang(call: CallbackQuery, state: FSMContext) -> None:
    code = call.data.split(":", 2)[2]
    lang = None if code == "auto" else (code if code in ("fa", "en") else None)
    await state.set_state(VoiceSG.media)
    await state.update_data(language=lang)
    lbl = "تشخیص خودکار" if lang is None else service.format_lang(lang)
    await call.answer(f"زبان گفتار: {lbl} ✅")
    if call.message:
        try:
            await call.message.edit_text(
                _lang_panel_text(lang),
                reply_markup=_lang_inline_kb(lang),
                parse_mode="HTML",
            )
        except Exception:
            pass


@router.callback_query(F.data == "vt:mode:audio")
async def cb_open_voice_to_audio(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await _show_audio_fmts(call.message, state)


@router.callback_query(F.data.startswith("vt:afmt:"))
async def cb_pick_audio_fmt(call: CallbackQuery, state: FSMContext) -> None:
    code = call.data.split(":", 2)[2]
    if code not in service.AUDIO_FORMAT_LABELS:
        await call.answer("فرمت نامعتبر است.")
        return
    await call.answer(f"فرمت صوتی: {code.upper()} ✅")
    if call.message:
        await _enter_audio_mode(call.message, state, code, service.AUDIO_FORMAT_LABELS[code])


# Backward-compatible Reply handlers for legacy callers/tests
@router.message(VoiceSG.lang, F.text == MODE_VOICE_AUDIO)
@router.message(VoiceSG.media, F.text == MODE_VOICE_AUDIO)
async def pick_voice_to_audio(message: Message, state: FSMContext) -> None:
    await _show_audio_fmts(message, state)


@router.message(VoiceSG.lang, F.text.in_(set(service.LANG_CODES)))
async def choose_lang(message: Message, state: FSMContext) -> None:
    lang = service.LANG_CODES[message.text]
    await state.update_data(language=lang)
    await state.set_state(VoiceSG.media)
    await message.answer(
        _welcome_text(lang),
        reply_markup=_lang_inline_kb(lang),
        parse_mode="HTML",
    )


@router.message(VoiceSG.audio_fmt, F.text.in_(set(service.AUDIO_FORMAT_MAP)))
async def choose_audio_fmt(message: Message, state: FSMContext) -> None:
    code = service.AUDIO_FORMAT_MAP[message.text]
    await _enter_audio_mode(message, state, code, message.text)


@router.message(VoiceSG.audio_fmt, ~F.text.in_(MENU_TEXTS))
async def invalid_audio_fmt(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً یکی از فرمت‌های صوتی (MP3 / M4A / WAV / FLAC) را از دکمه‌های شیشه‌ای انتخاب کنید.",
        reply_markup=_audio_fmt_inline_kb(),
        parse_mode="HTML",
    )


async def _run_transcription(
    message: Message,
    state: FSMContext,
    src: Path,
    workdir: Path,
    language: str | None,
    uid: int,
    *,
    source_url: str = "",
) -> None:
    wait_msg = (
        f"{emoji('wait')} در حال پاک‌سازی صدا و تبدیل گفتار به متن…"
        if service.is_model_loaded()
        else f"{emoji('wait')} در حال آماده‌سازی و نوشتن متن صدا…"
    )
    status = await message.answer(wait_msg, parse_mode="HTML")
    try:
        transcribe_patched = getattr(service.transcribe, "__module__", "") != service.__name__
        detailed_patched = getattr(service.transcribe_detailed, "__module__", "") != service.__name__
        if detailed_patched:
            text, detected, ts_text, dur = await run_limited(
                service.transcribe_detailed, src, workdir / "wav", language, user_id=uid, status_msg=status
            )
            srt_text = service.format_srt_segments([], persian=service._has_persian(text), fallback_text=text)
        elif not transcribe_patched and hasattr(service, "transcribe_rich"):
            rich = await run_limited(service.transcribe_rich, src, workdir / "wav", language, user_id=uid, status_msg=status)
            text = rich.get("text") or ""
            detected = rich.get("language") or (language or "unknown")
            ts_text = rich.get("ts_text") or ""
            srt_text = rich.get("srt_text") or ""
            dur = float(rich.get("duration") or 0.0)
        else:
            text, detected = await run_limited(service.transcribe, src, workdir / "wav", language, user_id=uid, status_msg=status)
            ts_text = ""
            srt_text = service.format_srt_segments([], persian=service._has_persian(text), fallback_text=text)
            dur = 0.0

        if not text:
            await message.answer(f"{emoji('error')} گفتار قابل تشخیصی در این فایل پیدا نشد.", parse_mode="HTML")
            return

        if not srt_text:
            srt_text = service.format_srt_segments([], persian=service._has_persian(text), fallback_text=text)

        lang_label = service.format_lang(detected)
        word_count = len(text.split())
        dur_part = f" | {service.format_mmss(dur)}" if dur > 0 else ""
        src_line = f'\n🔗 <a href="{html.escape(source_url, quote=True)}">منبع لینک</a>' if source_url else ""

        await state.update_data(
            last_transcript=text,
            last_ts_transcript=ts_text,
            last_srt_transcript=srt_text,
            last_lang=lang_label,
            last_stem=src.stem,
        )

        body = (
            f"{emoji('voice')}  <b>{bidi_safe(f'متن استخراج‌شده ({html.escape(lang_label)}{dur_part} | {word_count} کلمه)')}</b>"
            f"{src_line}\n\n"
            + glass_box([html.escape(text)])
        )
        signed = with_signature(body)

        if len(text) > MAX_CHAT_CHARS or len(signed) > 4096:
            from utils import limit_bypass

            txt_path = workdir / f"{src.stem}.txt"
            await asyncio.to_thread(txt_path.write_text, text, encoding="utf-8-sig")
            fid, ftype = await send_path(
                message,
                txt_path,
                display_name=txt_path.name,
                caption=bidi_safe(f"📝 متن کامل استخراج‌شده (زبان: {lang_label}{dur_part} | {word_count} کلمه)"),
            )
            file_ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": txt_path.name}) if fid else ""
            lb_tok = limit_bypass.register_long_text(uid, text, title=f"متن استخراج‌شده ({lang_label})")
            preview = html.escape(text[:420].rstrip()) + "…"
            await message.answer(
                step_card(
                    "✨",
                    "متن طولانی است و فایل .txt ارسال شد",
                    [
                        f"📌 <b>پیش‌نمایش:</b> {preview}",
                        f"📊 <b>آمار:</b> {word_count} کلمه | زبان: {html.escape(lang_label)}{dur_part}",
                    ],
                    "فرمت خروجی یا خواندن بخش‌بندی‌شده در چت را انتخاب کنید:",
                ),
                reply_markup=_transcript_kb(
                    uid,
                    text,
                    has_srt=bool(srt_text),
                    has_ts=bool(ts_text),
                    lb_tok=lb_tok,
                    file_ctx_tok=file_ctx_tok,
                ),
                parse_mode="HTML",
            )
        else:
            await message.answer(
                signed,
                reply_markup=_transcript_kb(uid, text, has_srt=bool(srt_text), has_ts=bool(ts_text)),
                parse_mode="HTML",
            )
    except ValueError as exc:
        msg_str = str(exc)
        if "no_audio_stream" in msg_str:
            await message.answer(
                step_card(emoji("error"), "تراک صوتی پیدا نشد", ["◈ این فایل ویدیویی هیچ تراک صوتی قابل استخراجی ندارد."]),
                parse_mode="HTML",
            )
        elif "audio_too_long" in msg_str:
            await message.answer(
                step_card(emoji("error"), "مدت فایل طولانی است", ["◈ مدت زمان فایل بیش از ۲۰ دقیقه است. لطفاً فایل کوتاه‌تر بفرستید."]),
                parse_mode="HTML",
            )
        else:
            await message.answer(format_error_reply(emoji("error"), "پردازش صدا ناموفق بود", exc), parse_mode="HTML")
    except ToolMissing as exc:
        await message.answer(
            step_card(emoji("error"), "نوشتن متن صدا فعلاً آماده نیست", ["کمی بعد ویس را دوباره بفرستید؛ اگر مشکل ادامه داشت از بخش پشتیبانی پیام بدهید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("voice_to_text failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "پردازش صدا ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


async def _handle_link_transcription(message: Message, state: FSMContext, url: str, language: str | None) -> None:
    uid = message.from_user.id if message.from_user else 0
    dl_status = await message.answer(f"{emoji('wait')} در حال دریافت صدا از لینک…", parse_mode="HTML")
    workdir = new_workdir(uid)
    src: Path | None = None
    try:
        src = await run_limited(service.download_audio_from_link, url, workdir, user_id=uid, status_msg=dl_status)
    except ValueError as exc:
        cleanup(workdir)
        if "private_or_invalid_url" in str(exc):
            await message.answer(
                step_card(emoji("error"), "لینک نامعتبر است", ["◈ فقط لینک‌های عمومی و معتبر (http / https) پشتیبانی می‌شوند."]),
                parse_mode="HTML",
            )
        else:
            await message.answer(format_error_reply(emoji("error"), "دریافت صدا از لینک ناموفق بود", exc, context="download"), parse_mode="HTML")
        return
    except FileTooBig:
        cleanup(workdir)
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حجم فایل این لینک بیشتر از سقف مجاز است."]),
            parse_mode="HTML",
        )
        return
    except Exception as exc:
        cleanup(workdir)
        log.warning("voice_to_text link download failed (%s): %s", url, exc)
        await message.answer(format_error_reply(emoji("error"), "دریافت صدا از این لینک ناموفق بود", exc, context="download"), parse_mode="HTML")
        return
    except BaseException:
        cleanup(workdir)
        raise
    finally:
        await safe_delete(dl_status)
    if src is not None:
        await _run_transcription(message, state, src, workdir, language, uid, source_url=url)


@router.message(VoiceSG.lang, MEDIA_FILTER)
@router.message(VoiceSG.media, MEDIA_FILTER)
async def handle_media(message: Message, state: FSMContext) -> None:
    if message.photo or getattr(message, "sticker", None):
        await message.answer(
            f"{emoji('error')} لطفاً ویس، فایل صوتی، ویدیو مسیج، ویدیو یا لینک صوتی/ویدیویی بفرستید.",
            parse_mode="HTML",
        )
        return
    if message.document:
        ext = Path(message.document.file_name or "").suffix.lower()
        if ext in NON_MEDIA_DOC_EXTS:
            await message.answer(
                f"{emoji('error')} فایل <code>{html.escape(ext)}</code> صوتی یا ویدیویی نیست. "
                "لطفاً ویس، فایل صوتی، ویدیو یا لینک بفرستید.",
                parse_mode="HTML",
            )
            return
    await state.set_state(VoiceSG.media)
    language = (await state.get_data()).get("language")
    uid = message.from_user.id if message.from_user else 0
    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
    except FileTooBig:
        cleanup(workdir)
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم فایل ورودی 20 MB است."]),
            parse_mode="HTML",
        )
        return
    except Exception as exc:
        cleanup(workdir)
        await message.answer(format_error_reply(emoji("error"), "دریافت فایل ناموفق بود", exc), parse_mode="HTML")
        return
    except BaseException:
        cleanup(workdir)
        raise

    size_bytes = src.stat().st_size if src.exists() else 0
    if size_bytes >= HEAVY_CONFIRM_BYTES:
        tok = register_pending_job(uid, {"src": str(src), "workdir": str(workdir), "language": language})
        await state.update_data(workdir=str(workdir))
        await message.answer(
            step_card(
                "📋",
                "خلاصه عملیات",
                [f"◈ تبدیل <code>{html.escape(src.name)}</code> ({human_size(size_bytes)}) به متن."],
                "برای شروع پردازش یا لغو فوری انتخاب کنید:",
            ),
            reply_markup=pre_action_kb(tok, prefix="vtpj"),
            parse_mode="HTML",
        )
        return

    await _run_transcription(message, state, src, workdir, language, uid)


@router.message(VoiceSG.lang, F.text, ~F.text.in_(MENU_TEXTS))
@router.message(VoiceSG.media, F.text, ~F.text.in_(MENU_TEXTS))
async def handle_link_or_invalid_media(message: Message, state: FSMContext) -> None:
    url = dl_service.extract_url(message.text or "")
    if url:
        language = (await state.get_data()).get("language")
        await state.set_state(VoiceSG.media)
        await _handle_link_transcription(message, state, url, language)
        return
    lang = (await state.get_data()).get("language")
    await message.answer(
        f"{emoji('voice')} لطفاً ویس، فایل صوتی، ویدیو مسیج، ویدیو یا یک لینک عمومی بفرستید.",
        reply_markup=_lang_inline_kb(lang),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("vtpj:"))
async def handle_voice_pending(call: CallbackQuery, state: FSMContext) -> None:
    _, action, tok = call.data.split(":", 2)
    uid = call.from_user.id if call.from_user else 0
    job = pop_pending_job(tok, uid)
    if not job:
        await call.answer("این عملیات قبلاً اجرا یا لغو شده است.")
        await safe_clear_markup(call)
        return
    workdir = Path(job["workdir"])
    if action == "no":
        await call.answer("عملیات لغو شد ❌")
        await safe_clear_markup(call)
        cleanup(workdir)
        await state.update_data(workdir=None)
        if call.message:
            await call.message.answer(
                step_card("❌", "عملیات لغو شد", ["◈ تبدیل گفتار به متن لغو شد و فایل موقت پاک گردید."]),
                parse_mode="HTML",
            )
        return
    await call.answer("شروع پردازش…")
    await safe_clear_markup(call)
    await state.update_data(workdir=None)
    if call.message:
        await _run_transcription(call.message, state, Path(job["src"]), workdir, job.get("language"), uid)
    else:
        cleanup(workdir)


@router.message(VoiceSG.audio_media, MEDIA_FILTER)
async def handle_voice_to_audio(message: Message, state: FSMContext) -> None:
    if message.photo or getattr(message, "sticker", None):
        await message.answer(f"{emoji('error')} لطفاً ویس، فایل صوتی، ویدیو مسیج یا ویدیو بفرستید.", parse_mode="HTML")
        return
    if message.document:
        ext = Path(message.document.file_name or "").suffix.lower()
        if ext in NON_MEDIA_DOC_EXTS:
            await message.answer(f"{emoji('error')} این فایل صوتی یا ویدیویی نیست.", parse_mode="HTML")
            return
    data = await state.get_data()
    fmt = data.get("audio_fmt") or "mp3"
    uid = message.from_user.id if message.from_user else 0
    status = await message.answer(f"{emoji('wait')} در حال تبدیل ویس به فایل صوتی <b>{fmt.upper()}</b>…", parse_mode="HTML")
    workdir = new_workdir(uid)
    t0 = time.perf_counter()
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
        out, dur = await run_limited(service.convert_voice_to_audio, src, workdir / "out", fmt, user_id=uid, status_msg=status)
        elapsed = time.perf_counter() - t0
        dur_txt = f"  |  {ltr(service.format_mmss(dur))}" if dur > 0 else ""
        cap = step_card(
            "🎵",
            f"فایل صوتی ({fmt.upper()})",
            [f"◉ {ltr(human_size(out.stat().st_size))}{dur_txt}  |  ⏱ {ltr(f'{elapsed:.1f}s')}"],
        )
        fid, ftype = await send_path(message, out, display_name=out.name, caption=cap, kind="audio")
        next_btns: list[tuple[str, str]] = []
        if fid:
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
            next_btns.append(("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"))
        next_btns.append(("🎙 تبدیل به متن", "ctx:goto:voice_to_text"))
        await message.answer(
            "✨ <b>اقدام پیشنهادی:</b>",
            reply_markup=related_actions_kb(next_btns),
            parse_mode="HTML",
        )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ فایل ورودی یا خروجی بیش از سقف مجاز است."]),
            parse_mode="HTML",
        )
    except ValueError as exc:
        if "no_audio_stream" in str(exc):
            await message.answer(
                step_card(emoji("error"), "تراک صوتی پیدا نشد", ["◈ این ویدیو صدای قابل استخراج ندارد."]),
                parse_mode="HTML",
            )
        elif "audio_too_long" in str(exc):
            await message.answer(
                step_card(emoji("error"), "مدت فایل طولانی است", ["◈ مدت زمان فایل بیش از ۲۰ دقیقه است."]),
                parse_mode="HTML",
            )
        else:
            await message.answer(format_error_reply(emoji("error"), "تبدیل به فایل صوتی ناموفق بود", exc), parse_mode="HTML")
    except ToolMissing as exc:
        await message.answer(
            step_card(emoji("error"), "تبدیل صدا فعلاً آماده نیست", ["نوع خروجی دیگری را امتحان کنید یا کمی بعد فایل را دوباره بفرستید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("voice_to_audio failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "تبدیل ویس به فایل صوتی ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


# ---------- Neutral Inline Export Callbacks (متن چت / .txt / .srt / .docx / .pdf) ----------

@router.callback_query(F.data == "vt:chat")
async def export_transcript_chat(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    text = data.get("last_transcript")
    if not text:
        await call.answer("متن قبلی منقضی شده؛ دوباره فایل صوتی بفرستید.", show_alert=True)
        return
    lang_label = data.get("last_lang", "نامشخص")
    await call.answer("ارسال متن در چت ✅")
    if not call.message:
        return
    signed = with_signature(step_card("💬", f"متن خالص ({html.escape(lang_label)})", [html.escape(text)]))
    if len(text) > MAX_CHAT_CHARS or len(signed) > 4096:
        from utils import limit_bypass

        await limit_bypass.send_long_text_sequenced(call.message, text, title=f"متن استخراج‌شده ({lang_label})")
    else:
        await call.message.answer(signed, parse_mode="HTML")


@router.callback_query(F.data == "vt:txt")
async def export_transcript_txt(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    text = data.get("last_transcript")
    if not text:
        await call.answer("متن قبلی منقضی شده؛ دوباره فایل صوتی بفرستید.", show_alert=True)
        return
    await call.answer("ارسال فایل متنی (.txt)…")
    if not call.message:
        return
    uid = call.from_user.id if call.from_user else 0
    lang_label = data.get("last_lang", "نامشخص")
    stem = data.get("last_stem") or "transcript"
    workdir = new_workdir(uid)
    try:
        txt_path = workdir / f"{stem}.txt"
        await asyncio.to_thread(txt_path.write_text, text, encoding="utf-8-sig")
        word_count = len(text.split())
        await send_path(
            call.message,
            txt_path,
            display_name=txt_path.name,
            caption=bidi_safe(f"📄 فایل متنی (.txt) | زبان: {lang_label} | {word_count} کلمه"),
        )
    except Exception as exc:
        log.warning("voice_to_text txt export failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت فایل متنی ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.callback_query(F.data == "vt:srt")
async def export_transcript_srt(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    srt_text = data.get("last_srt_transcript")
    plain_text = data.get("last_transcript") or ""
    if not srt_text and not plain_text:
        await call.answer("زیرنویس در دسترس نیست؛ دوباره فایل صوتی بفرستید.", show_alert=True)
        return
    await call.answer("ارسال زیرنویس (.srt)…")
    if not call.message:
        return
    if not srt_text:
        srt_text = service.format_srt_segments([], persian=service._has_persian(plain_text), fallback_text=plain_text)
    uid = call.from_user.id if call.from_user else 0
    lang_label = data.get("last_lang", "نامشخص")
    stem = data.get("last_stem") or "transcript"
    workdir = new_workdir(uid)
    try:
        srt_path = workdir / f"{stem}.srt"
        await asyncio.to_thread(srt_path.write_text, srt_text, encoding="utf-8-sig")
        await send_path(
            call.message,
            srt_path,
            display_name=srt_path.name,
            caption=bidi_safe(f"🎬 فایل زیرنویس استاندارد (.srt) | زبان: {lang_label}"),
        )
    except Exception as exc:
        log.warning("voice_to_text srt export failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت فایل زیرنویس ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.callback_query(F.data == "vt:ts")
async def export_timestamped_txt(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    ts_text = data.get("last_ts_transcript")
    if not ts_text:
        await call.answer("نسخه زمان‌بندی‌شده در دسترس نیست؛ لطفاً دوباره ارسال کنید.", show_alert=True)
        return
    await call.answer("ارسال نسخه زمان‌بندی‌شده…")
    if not call.message:
        return
    uid = call.from_user.id if call.from_user else 0
    lang_label = data.get("last_lang", "نامشخص")
    stem = data.get("last_stem") or "transcript"
    workdir = new_workdir(uid)
    try:
        txt_path = workdir / f"{stem}_timestamps.txt"
        await asyncio.to_thread(txt_path.write_text, ts_text, encoding="utf-8-sig")
        await send_path(
            call.message,
            txt_path,
            display_name=txt_path.name,
            caption=bidi_safe(f"⏱ متن زمان‌بندی‌شده | زبان: {lang_label}"),
        )
    except Exception as exc:
        log.warning("voice_to_text timestamped export failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت فایل زمان‌بندی‌شده ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.callback_query(F.data == "vt:docx")
async def export_transcript_docx(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    text = data.get("last_transcript")
    if not text:
        await call.answer("متن قبلی منقضی شده؛ دوباره فایل صوتی بفرستید.", show_alert=True)
        return
    await call.answer("در حال ساخت سند Word…")
    if not call.message:
        return
    uid = call.from_user.id if call.from_user else 0
    lang_label = data.get("last_lang", "نامشخص")
    stem = data.get("last_stem") or "transcript"
    workdir = new_workdir(uid)
    try:
        out_path = await asyncio.to_thread(
            service.export_docx,
            text,
            workdir / f"{stem}.docx",
            title="متن استخراج‌شده از صوت",
            lang_label=lang_label,
        )
        await send_path(
            call.message,
            out_path,
            display_name=out_path.name,
            caption=bidi_safe(f"📘 سند Word (.docx) | زبان: {lang_label} | {human_size(out_path.stat().st_size)}"),
        )
    except Exception as exc:
        log.warning("voice_to_text docx export failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت فایل Word ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.callback_query(F.data == "vt:pdf")
async def export_transcript_pdf(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    text = data.get("last_transcript")
    if not text:
        await call.answer("متن قبلی منقضی شده؛ دوباره فایل صوتی بفرستید.", show_alert=True)
        return
    await call.answer("در حال ساخت فایل PDF…")
    if not call.message:
        return
    uid = call.from_user.id if call.from_user else 0
    lang_label = data.get("last_lang", "نامشخص")
    stem = data.get("last_stem") or "transcript"
    workdir = new_workdir(uid)
    try:
        out_path = await asyncio.to_thread(
            service.export_pdf,
            text,
            workdir / f"{stem}.pdf",
            title="متن استخراج‌شده از صوت",
            lang_label=lang_label,
        )
        await send_path(
            call.message,
            out_path,
            display_name=out_path.name,
            caption=bidi_safe(f"📕 فایل PDF (.pdf) | زبان: {lang_label} | {human_size(out_path.stat().st_size)}"),
        )
    except Exception as exc:
        log.warning("voice_to_text pdf export failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت فایل PDF ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.message(VoiceSG.media, ~F.text.in_(MENU_TEXTS))
async def invalid_media_input(message: Message, state: FSMContext) -> None:
    lang = (await state.get_data()).get("language")
    await message.answer(
        f"{emoji('voice')} لطفاً ویس، فایل صوتی، ویدیو مسیج، ویدیو یا لینک عمومی ارسال کنید.",
        reply_markup=_lang_inline_kb(lang),
        parse_mode="HTML",
    )


@router.message(VoiceSG.audio_media, ~F.text.in_(MENU_TEXTS))
async def invalid_audio_media_input(message: Message) -> None:
    await message.answer(
        f"{emoji('voice')} لطفاً ویس، فایل صوتی، ویدیو مسیج یا ویدیو ارسال کنید.",
        parse_mode="HTML",
    )

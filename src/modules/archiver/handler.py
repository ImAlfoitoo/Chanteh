"""Archiver & Smart Compression handler: clean Inline actions, universal Smart Compression, and direct bridge to Web Optimizer."""
from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import time
import zipfile
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import ToolMissing
from core.emoji_helper import emoji
from core.handlers import cleanup_state_workdir, clear_state, register_back
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from modules.archiver import service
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
from utils.job_queue import progress, run_blocking
from utils.tg_files import FileTooBig, MEDIA_FILTER, cleanup, human_size, new_workdir, save_incoming, send_path

log = logging.getLogger("chanteh.archiver")
router = Router(name="archiver")
LABEL = TOOL_LABELS["archiver"]
HEAVY_ARCH_BYTES = 4 * 1024 * 1024
_COLLECT_LOCKS: dict[int, asyncio.Lock] = {}


def _collect_lock(uid: int) -> asyncio.Lock:
    lock = _COLLECT_LOCKS.get(uid)
    if lock is None:
        if len(_COLLECT_LOCKS) > 2000:
            _COLLECT_LOCKS.clear()
        lock = asyncio.Lock()
        _COLLECT_LOCKS[uid] = lock
    return lock


A_COMPRESS = "📉 کاهش حجم هوشمند"
A_WEB_OPT = "🌐 بهینه‌سازی وب و سایت"
A_ZIP = "📦 ساخت ZIP"
A_7Z = "🧊 ساخت 7z"
A_EXTRACT = "📂 باز کردن فایل فشرده"
A_MERGE = "🧩 ترکیب فایل‌های فشرده"
A_CONVERT = "🔁 تغییر نوع فایل فشرده"
ACTIONS = {
    A_COMPRESS: "compress",
    A_WEB_OPT: "web_opt",
    A_ZIP: "zip",
    A_7Z: "7z",
    A_EXTRACT: "extract",
    A_MERGE: "merge",
    A_CONVERT: "convert",
}

FMT_ZIP, FMT_7Z = "📦 ZIP (استاندارد)", "🧊 7z (فوق‌فشرده)"
FMT_MAP = {FMT_ZIP: "zip", FMT_7Z: "7z", "ZIP": "zip", "7z": "7z"}
DONE = "✅ پایان و ساخت"
MAX_COLLECT_FILES = 30
ZIP_PAGE_SIZE = 8
ZIP_TTL = 15 * 60


def _empty_zip() -> dict:
    return dict(zip_path=None, zip_token=None, zip_owner=None, zip_names=[], zip_selected=[],
                zip_expires=0, zip_page=0, zip_upload=None)


class ArchSG(StatesGroup):
    action = State()
    fmt = State()
    collect = State()


def _actions_inline_kb() -> InlineKeyboardMarkup:
    """100% neutral Inline action menu (strict color rule: color ONLY on Reply Back/Home)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=A_COMPRESS, callback_data="ar:act:compress"),
                InlineKeyboardButton(text=A_WEB_OPT, callback_data="ar:act:web_opt"),
            ],
            [
                InlineKeyboardButton(text=A_ZIP, callback_data="ar:act:zip"),
                InlineKeyboardButton(text=A_7Z, callback_data="ar:act:7z"),
            ],
            [
                InlineKeyboardButton(text=A_EXTRACT, callback_data="ar:act:extract"),
                InlineKeyboardButton(text=A_MERGE, callback_data="ar:act:merge"),
            ],
            [
                InlineKeyboardButton(text=A_CONVERT, callback_data="ar:act:convert"),
            ],
        ]
    )


def _done_inline_kb(count: int = 0) -> InlineKeyboardMarkup:
    lbl = f"{DONE} ({count} فایل)" if count > 0 else DONE
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=lbl, callback_data="ar:done")]])


def _compress_level_kb(level: str = "balanced") -> InlineKeyboardMarkup:
    """Neutral Inline compression strength toggle."""
    b_txt = "✓ متعادل (پیشنهادی)" if level == "balanced" else "⚖️ متعادل (پیشنهادی)"
    s_txt = "✓ فشرده‌سازی قوی" if level == "strong" else "🔥 فشرده‌سازی قوی"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=b_txt, callback_data="ar:lvl:balanced"),
                InlineKeyboardButton(text=s_txt, callback_data="ar:lvl:strong"),
            ]
        ]
    )


def _fmt_inline_kb(action: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=FMT_ZIP, callback_data=f"ar:fmt:{action}:zip"),
                InlineKeyboardButton(text=FMT_7Z, callback_data=f"ar:fmt:{action}:7z"),
            ]
        ]
    )


async def _show_actions(message: Message, state: FSMContext) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(files=[], workdir=None, compress_level="balanced", **_empty_zip())
    await state.set_state(ArchSG.action)
    # Message 1: Main glass tool_card sets Back/Home-only Reply keyboard
    await message.answer(
        tool_card(
            emoji("archive"),
            "کاهش حجم و باز کردن فایل فشرده",
            "حجم فایل را کمتر کنید، چند فایل را در یک بسته بگذارید یا فایل‌های داخل یک بسته فشرده را بیرون بیاورید.",
            [
                "<b>کاهش حجم هوشمند:</b> پذیرش <b>هر نوع فایل</b> (عکس، PDF، Word/Excel/PowerPoint، ویدیو، صوت، آرشیو و فایل عمومی) + لینک دانلود مستقیم چنته",
                "<b>بهینه‌سازی وب و سایت:</b> ابزار تخصصی توسعه‌دهندگان وب (<code>WebP / AVIF / JPEG / PNG</code>، سایزبندی ریسپانسیو، مینیفای <code>HTML/CSS/JS/SVG</code> و گزارش سرعت)",
                "<b>مدیریت آرشیو:</b> ساخت، استخراج امن، ادغام و تبدیل <code>ZIP / 7z / RAR / TAR.GZ</code> با عبور هوشمند از محدودیت تلگرام",
            ],
            "هر فایل ورودی تا ۲۰ مگابایت؛ کاهش حجم عکس و ویدیو ممکن است کمی از کیفیت کم کند.",
            "برای بسته‌بندی چند فایل، ابتدا «ساخت ZIP» یا «ساخت 7z» را بزنید.",
            send_now="برای انتخاب فایل‌های داخل ZIP یا کاهش حجم فایل‌های دیگر، فایل را مستقیم بفرستید",
            example="یک عکس از گالری یا فایل جزوه <code>PDF</code>",
            output="فایل کم‌حجم‌تر، بستهٔ فشرده یا فایل‌های داخل آن در همین گفتگو",
        ),
        reply_markup=grid([], placeholder="ارسال مستقیم فایل برای کاهش حجم است…"),
        parse_mode="HTML",
    )
    # Message 2: Clean neutral Inline action controls
    await message.answer(
        bidi_safe("برای بسته‌های دیگر، اول «باز کردن فایل فشرده» را بزنید و بعد بسته را بفرستید."),
        reply_markup=_actions_inline_kb(),
        parse_mode="HTML",
    )


async def _back_from_collect(message: Message, state: FSMContext) -> None:
    action = (await state.get_data()).get("action")
    await cleanup_state_workdir(state)
    await state.update_data(files=[], workdir=None)
    if action in ("merge", "convert"):
        await _show_fmt(message, state, action)
    else:
        await _show_actions(message, state)


async def _show_fmt(message: Message, state: FSMContext, action: str) -> None:
    await state.set_state(ArchSG.fmt)
    icon = "🧩" if action == "merge" else "🔁"
    title = "ادغام آرشیوها" if action == "merge" else "تبدیل فرمت آرشیو"
    await message.answer(
        step_card(
            icon,
            title,
            ["◈ فرمت آرشیو خروجی را بین <code>ZIP</code> (سازگار با همه دستگاه‌ها) یا <code>7z</code> (فوق‌فشرده) انتخاب کنید."],
            "فرمت خروجی را بزنید:",
        ),
        reply_markup=_fmt_inline_kb(action),
        parse_mode="HTML",
    )


register_back(ArchSG.fmt, _show_actions)
register_back(ArchSG.collect, _back_from_collect)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_actions(message, state)


async def _enter_action(message: Message, state: FSMContext, action: str) -> None:
    await cleanup_state_workdir(state)
    if action == "web_opt":
        from modules.web_optimizer import handler as web_opt_h

        await web_opt_h.open_tool(message, state)
        return
    await state.update_data(
        action=action,
        files=[],
        workdir=None,
        fmt=action if action in ("zip", "7z") else None,
        compress_level="balanced",
        **_empty_zip(),
    )
    if action in ("merge", "convert"):
        await _show_fmt(message, state, action)
        return
    await _ask_files(message, state, action)


@router.callback_query(F.data.startswith("ar:act:"))
async def cb_choose_action(call: CallbackQuery, state: FSMContext) -> None:
    action = call.data.split(":", 2)[2]
    if action not in set(ACTIONS.values()):
        await call.answer("عملیات نامعتبر است.")
        return
    await call.answer()
    if call.message:
        await _enter_action(call.message, state, action)


@router.callback_query(F.data.startswith("ar:fmt:"))
async def cb_choose_fmt(call: CallbackQuery, state: FSMContext) -> None:
    parts = call.data.split(":", 3)
    action = parts[2] if len(parts) > 2 else "convert"
    fmt = parts[3] if len(parts) > 3 else "zip"
    if action not in ("merge", "convert") or fmt not in ("zip", "7z"):
        await call.answer("فرمت یا عملیات نامعتبر است.")
        return
    await state.update_data(action=action, fmt=fmt)
    await call.answer(f"فرمت خروجی: {fmt.upper()} ✅")
    if call.message:
        await _ask_files(call.message, state, action)


@router.callback_query(F.data.startswith("ar:lvl:"))
async def cb_set_compress_level(call: CallbackQuery, state: FSMContext) -> None:
    lvl = call.data.split(":", 2)[2]
    if lvl not in ("balanced", "strong"):
        await call.answer()
        return
    await state.update_data(compress_level=lvl)
    lbl = "متعادل (کیفیت بالا)" if lvl == "balanced" else "فشرده‌سازی قوی"
    await call.answer(f"سطح فشرده‌سازی: {lbl} ✅")
    if call.message:
        try:
            await call.message.edit_reply_markup(reply_markup=_compress_level_kb(lvl))
        except Exception:
            pass


@router.message(ArchSG.action, F.text.in_(set(ACTIONS)))
async def choose_action(message: Message, state: FSMContext) -> None:
    await _enter_action(message, state, ACTIONS[message.text])


@router.message(ArchSG.action, MEDIA_FILTER)
async def direct_file_smart_compress(message: Message, state: FSMContext) -> None:
    """Direct ZIP uploads open the picker. Other files use smart compression."""
    is_zip = (getattr(getattr(message, 'document', None), 'file_name', '') or '').lower().endswith('.zip')
    await state.update_data(action='extract' if is_zip else 'compress', files=[], workdir=None, compress_level="balanced")
    await state.set_state(ArchSG.collect)
    await receive_file(message, state)


@router.message(ArchSG.action, ~F.text.in_(MENU_TEXTS))
async def invalid_action(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} برای کاهش حجم، فایل را مستقیم بفرستید. برای کارهای دیگر، ابتدا یکی از دکمه‌های زیر را بزنید.",
        reply_markup=_actions_inline_kb(),
        parse_mode="HTML",
    )


@router.message(ArchSG.fmt, F.text.in_(set(FMT_MAP)))
async def choose_fmt(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.update_data(fmt=FMT_MAP[message.text])
    await _ask_files(message, state, data.get("action") or "convert")


@router.message(ArchSG.fmt, ~F.text.in_(MENU_TEXTS))
async def invalid_fmt(message: Message, state: FSMContext) -> None:
    action = (await state.get_data()).get("action") or "convert"
    await message.answer(
        f"{emoji('error')} لطفاً فرمت خروجی (ZIP یا 7z) را انتخاب کنید.",
        reply_markup=_fmt_inline_kb(action),
        parse_mode="HTML",
    )


async def _ask_files(message: Message, state: FSMContext, action: str) -> None:
    await state.set_state(ArchSG.collect)
    data = await state.get_data()
    fmt = (data.get("fmt") or "").upper()
    level = data.get("compress_level") or "balanced"
    if action == "compress":
        await message.answer(
            step_card(
                "📉",
                "کاهش حجم هوشمند (همه فرمت‌ها)",
                [
                    "◈ <b>پشتیبانی جامع:</b> عکس، PDF (با حفظ متن قابل جست‌وجو)، فایل‌های آفیس (<code>DOCX / XLSX / PPTX</code>)، ویدیو، صوت، آرشیو و فایل‌های عمومی.",
                    "◉ <b>بدون خرابی فایل:</b> قوی‌ترین الگوریتم امن متناسب با نوع فایل اعمال شده و اگر فایل از قبل بهینه باشد، تغییر مخرب نمی‌دهد.",
                    "🔗 پس از کاهش حجم، فایل مستقیم ارسال شده و می‌توانید با یک لمس <b>لینک دانلود اختصاصی چنته</b> بسازید.",
                ],
                "سطح فشرده‌سازی را انتخاب کرده و هر فایلی را ارسال کنید:",
            ),
            reply_markup=_compress_level_kb(level),
            parse_mode="HTML",
        )
        return

    texts = {
        "zip": step_card(
            "📦",
            "ساخت آرشیو ZIP",
            [
                "◈ بسته‌بندی چند فایل در یک آرشیو استاندارد سازگار با موبایل و کامپیوتر.",
                f"○ حداکثر {MAX_COLLECT_FILES} فایل (هر فایل ≤ ۲۰MB).",
            ],
            f"فایل‌ها را بفرستید و در پایان «{DONE}» را بزنید:",
        ),
        "7z": step_card(
            "🧊",
            "ساخت آرشیو فوق‌فشرده 7z",
            [
                "◈ ساخت آرشیو 7z با حجم کمتر نسبت به ZIP.",
                f"○ حداکثر {MAX_COLLECT_FILES} فایل (هر فایل ≤ ۲۰MB).",
            ],
            f"فایل‌ها را بفرستید و در پایان «{DONE}» را بزنید:",
        ),
        "merge": step_card(
            "🧩",
            f"ادغام آرشیوها ← {fmt}",
            [
                "◈ ترکیب ۲ یا چند آرشیو (ZIP / RAR / 7z / TAR.GZ) بدون بازنویسی فایل‌های همنام.",
                "○ حداقل ۲ آرشیو بدون رمز (سقف امن ۲۵۰MB / ۱۰۰۰ فایل).",
            ],
            f"آرشیوها را بفرستید و سپس «{DONE}» را بزنید:",
        ),
        "convert": step_card(
            "🔁",
            f"تبدیل فرمت آرشیو ← {fmt}",
            [
                f"◈ تبدیل آرشیوهای ZIP / RAR / 7z / TAR.GZ به <code>{fmt}</code>.",
                "○ آرشیو بدون رمز تا ۲۰MB.",
            ],
            "فایل آرشیو را ارسال کنید:",
        ),
        "extract": step_card(
            "📂",
            "استخراج آرشیو",
            [
                "◈ در بستهٔ ZIP می‌توانید چند فایل یا همه را انتخاب کنید. محتوای RAR / 7z / TAR.GZ جداگانه ارسال می‌شود.",
                "○ آرشیو بدون رمز با سقف امن ۲۵۰MB / ۱۰۰۰ فایل.",
            ],
            "فایل آرشیو را ارسال کنید:",
        ),
    }
    if action in ("zip", "7z", "merge"):
        await message.answer(
            texts[action],
            reply_markup=_done_inline_kb(0),
            parse_mode="HTML",
        )
    else:
        await message.answer(
            texts[action],
            reply_markup=grid([], placeholder="فایل آرشیو مورد نظر را ارسال کنید…"),
            parse_mode="HTML",
        )


@router.message(ArchSG.collect, MEDIA_FILTER)
async def receive_file(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    data = await state.get_data()
    action = data.get("action")
    if action not in set(ACTIONS.values()):
        await _show_actions(message, state)
        return
    if action in ("zip", "7z", "merge"):
        async with _collect_lock(uid):
            fresh = await state.get_data()
            existing_files = list(fresh.get("files", []))
            if len(existing_files) >= MAX_COLLECT_FILES:
                await message.answer(
                    f"{emoji('error')} حداکثر {MAX_COLLECT_FILES} فایل در هر عملیات مجاز است. «{DONE}» را بزنید.",
                    parse_mode="HTML",
                )
                return
            created_wd = not bool(fresh.get("workdir"))
            workdir = Path(fresh["workdir"]) if fresh.get("workdir") else new_workdir(uid)
            try:
                path = await save_incoming(message.bot, message, workdir / "in")
            except FileTooBig:
                if created_wd and not existing_files:
                    cleanup(workdir)
                await message.answer(
                    step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم هر فایل ورودی 20 MB است."]),
                    parse_mode="HTML",
                )
                return
            except Exception as exc:
                if created_wd and not existing_files:
                    cleanup(workdir)
                await message.answer(format_error_reply(emoji("error"), "دریافت فایل ناموفق بود", exc), parse_mode="HTML")
                return
            except BaseException:
                if created_wd and not existing_files:
                    cleanup(workdir)
                raise
            if action == "merge" and not service.is_archive(path):
                path.unlink(missing_ok=True)
                if created_wd and not existing_files:
                    cleanup(workdir)
                await message.answer(
                    step_card(
                        emoji("error"),
                        "فقط فایل آرشیو پذیرفته می‌شود",
                        ["◈ برای ادغام فقط فایل آرشیو (ZIP / RAR / 7z / TAR.GZ) بفرستید."],
                    ),
                    parse_mode="HTML",
                )
                return
            files = existing_files + [str(path)]
            await state.update_data(workdir=str(workdir), files=files)
        total_sz = sum(Path(f).stat().st_size for f in files if Path(f).exists())
        name_esc = html.escape(path.name)
        if action == "merge":
            next_hint = "آرشیو دوم را بفرستید:" if len(files) < 2 else f"آرشیو بعدی را بفرستید یا دکمه «{DONE}» را بزنید:"
            await message.answer(
                step_card(
                    emoji("ok"),
                    f"آرشیو {len(files)} دریافت شد",
                    [f"◈ <code>{name_esc}</code>  |  مجموع: {ltr(human_size(total_sz))}"],
                    next_hint,
                ),
                reply_markup=_done_inline_kb(len(files)) if len(files) >= 2 else None,
                parse_mode="HTML",
            )
        else:
            await message.answer(
                step_card(
                    emoji("ok"),
                    f"فایل {len(files)} دریافت شد",
                    [f"◈ <code>{name_esc}</code>  |  مجموع: {ltr(human_size(total_sz))}"],
                    f"فایل بعدی را بفرستید یا دکمه «{DONE}» را بزنید:",
                ),
                reply_markup=_done_inline_kb(len(files)),
                parse_mode="HTML",
            )
        return

    # Single-file actions (extract / convert / compress)
    if action == 'extract':
        upload = secrets.token_hex(8)
        async with _collect_lock(uid):
            fresh = await state.get_data()
            if fresh.get('action') != action or await state.get_state() != ArchSG.collect.state:
                return
            await cleanup_state_workdir(state)
            await state.update_data(workdir=None, **(_empty_zip() | {'zip_upload': upload}))
    workdir = new_workdir(uid)
    try:
        path = await save_incoming(message.bot, message, workdir / "in")
    except FileTooBig:
        cleanup(workdir)
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم هر فایل ورودی 20 MB است."]),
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
    if action == 'extract' and path.suffix.lower() == '.zip':
        published = False
        try:
            entries = await run_blocking(service.zip_members, path)
            names = [
                f"{i + 1}. {item.filename if len(item.filename) <= 42 else '…' + item.filename[-41:]} · {human_size(item.file_size)}"
                for i, item in enumerate(entries)
            ]
            token = secrets.token_hex(6)
            async with _collect_lock(uid):
                if (await state.get_data()).get('zip_upload') != upload or await state.get_state() != ArchSG.collect.state:
                    return
                await message.answer(_zip_card(len(names), 0), reply_markup=_zip_keyboard(token, names, [], 0), parse_mode='HTML')
                if (await state.get_data()).get('zip_upload') != upload:
                    return
                await state.update_data(workdir=str(workdir), zip_path=str(path), zip_owner=uid,
                                        zip_token=token, zip_names=names, zip_selected=[], zip_expires=time.time() + ZIP_TTL)
                published = True
        except (ValueError, zipfile.BadZipFile, OSError, NotImplementedError):
            await message.answer(step_card('📦', 'باز کردن بسته ممکن نیست', [
                'یک بستهٔ سالم و بدون رمز با نام‌های معتبر بفرستید. حداکثر ۱۰۰۰ مورد و ۲۵۰ مگابایت پس از استخراج مجاز است.',
            ]), parse_mode='HTML')
        finally:
            if not published:
                cleanup(workdir)
        return
    if action == 'extract' and (await state.get_data()).get('zip_upload') != upload:
        cleanup(workdir)
        return
    size_bytes = path.stat().st_size if path.exists() else 0
    level = data.get("compress_level") or "balanced"
    if size_bytes >= HEAVY_ARCH_BYTES:
        tok = register_pending_job(
            uid,
            {
                "path": str(path),
                "workdir": str(workdir),
                "action": action,
                "fmt": data.get("fmt"),
                "compress_level": level,
            },
        )
        old_wd = data.get("workdir")
        if old_wd and Path(old_wd) != workdir:
            cleanup(Path(old_wd))
        await state.update_data(workdir=str(workdir))
        action_fa = {
            "extract": "استخراج آرشیو",
            "convert": "تبدیل فرمت آرشیو",
            "compress": "کاهش حجم هوشمند",
        }.get(action, action)
        await message.answer(
            step_card(
                "📋",
                "خلاصه عملیات",
                [
                    f"◈ <b>فایل:</b> <code>{html.escape(path.name)}</code> ({ltr(human_size(size_bytes))})",
                    f"◉ <b>عملیات:</b> <b>{action_fa}</b>",
                ],
                "شروع کنم یا لغو شود؟",
            ),
            reply_markup=pre_action_kb(tok, prefix="arpj"),
            parse_mode="HTML",
        )
        return
    await _process(
        message,
        state,
        [path],
        workdir,
        action=action,
        fmt=data.get("fmt"),
        compress_level=level,
        uid=uid,
    )


def _zip_card(count: int, selected: int, page: int = 0) -> str:
    pages = (count + ZIP_PAGE_SIZE - 1) // ZIP_PAGE_SIZE
    return step_card('📦', 'انتخاب فایل‌های ZIP', [f'صفحهٔ {page + 1} از {pages} • {selected} انتخاب از {count} فایل',
                     'برای انتخاب یا لغو انتخاب روی نام فایل بزنید. انتخاب‌ها در صفحه‌های دیگر هم حفظ می‌شوند.',
                     'این فهرست تا ۱۵ دقیقه معتبر است.'])


def _zip_keyboard(token, names, selected, page):
    def button(label, action):
        return InlineKeyboardButton(text=bidi_safe(label), callback_data=f'ar:zip:{token}:{action}')
    start = page * ZIP_PAGE_SIZE
    rows = [[button(('✅ ' if i in selected else '') + names[i], str(i))]
            for i in range(start, min(start + ZIP_PAGE_SIZE, len(names)))]
    nav = []
    if page:
        nav.append(button('قبلی', f'p{page-1}'))
    if start + ZIP_PAGE_SIZE < len(names):
        nav.append(button('بعدی', f'p{page+1}'))
    if nav:
        rows.append(nav)
    rows.extend([[button('دریافت انتخاب‌ها', 'send'), button('دریافت همه', 'all')], [button('انصراف', 'cancel')]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith('ar:zip:'))
async def cb_zip(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id
    match = re.fullmatch(r'ar:zip:([0-9a-f]{12}):(all|send|cancel|p?[0-9]{1,4})', call.data or '')
    if not match or not callable(getattr(call.message, 'answer', None)):
        await call.answer('این گزینه معتبر نیست.', show_alert=True)
        return
    token, action = match.groups()
    async with _collect_lock(uid):
        data = await state.get_data()
        if (data.get('zip_token') != token or data.get('zip_owner') != uid or not data.get('workdir')
                or data.get('action') != 'extract' or await state.get_state() != ArchSG.collect.state
                or not data.get('zip_path') or Path(data['zip_path']).parent != Path(data['workdir']) / 'in'):
            await call.answer('این فهرست منقضی شده است. دوباره فایل را بفرستید.', show_alert=True)
            return
        folder = Path(data['workdir'])
        path = Path(data['zip_path'])
        if time.time() >= data.get('zip_expires', 0) or not path.is_file() or path.is_symlink():
            await state.update_data(workdir=None, **_empty_zip())
            cleanup(folder)
            await call.answer('این فهرست منقضی شده است. دوباره فایل را بفرستید.', show_alert=True)
            return
        names, selected = data['zip_names'], list(data['zip_selected'])
        if action not in ('all', 'send', 'cancel'):
            raw = action.removeprefix('p')
            index = int(raw)
            paging = action.startswith('p')
            page = index if paging else index // ZIP_PAGE_SIZE
            current = data['zip_page']
            if index >= len(names) or page * ZIP_PAGE_SIZE >= len(names) or abs(page - current) != int(paging):
                await call.answer('گزینه معتبر نیست.')
                return
            if not paging:
                if index in selected:
                    selected.remove(index)
                else:
                    selected.append(index)
            try:
                await call.message.edit_text(_zip_card(len(names), len(selected), page), parse_mode='HTML',
                                             reply_markup=_zip_keyboard(token, names, selected, page))
            except Exception:
                await call.answer('به‌روزرسانی فهرست ممکن نشد. دوباره تلاش کنید.', show_alert=True)
                return
            if (await state.get_data()).get('zip_token') == token:
                await state.update_data(zip_selected=selected, zip_page=page)
            await call.answer()
            return
        if action == 'send' and not selected:
            await call.answer('ابتدا فایل‌ها را انتخاب کنید.', show_alert=True)
            return
        await state.update_data(workdir=None, **_empty_zip())
    try:
        await call.answer('انتخاب لغو شد.' if action == 'cancel' else 'در حال آماده‌سازی فایل‌ها…')
        if action == 'cancel':
            await safe_delete(call.message)
        else:
            await safe_clear_markup(call)
            await _process(call.message, state, [path], folder, uid=uid, action='extract',
                           selected=list(range(len(names))) if action == 'all' else selected)
    finally:
        cleanup(folder)


@router.callback_query(F.data.startswith("arpj:"))
async def handle_archiver_pending(call: CallbackQuery, state: FSMContext) -> None:
    _, choice, tok = call.data.split(":", 2)
    uid = call.from_user.id if call.from_user else 0
    job = pop_pending_job(tok, uid)
    if not job:
        await call.answer("این عملیات قبلاً اجرا یا لغو شده است.")
        await safe_clear_markup(call)
        return
    workdir = Path(job["workdir"])
    if (await state.get_data()).get('workdir') != str(workdir):
        cleanup(workdir)
        await call.answer('این عملیات منقضی شده است.')
        return
    if choice == "no":
        await call.answer("عملیات لغو شد ❌")
        await safe_clear_markup(call)
        cleanup(workdir)
        await state.update_data(workdir=None)
        if call.message:
            await call.message.answer(
                step_card("❌", "عملیات لغو شد", ["◈ فایل موقت پاک‌سازی شد."]),
                parse_mode="HTML",
            )
        return
    await call.answer("شروع عملیات…")
    await safe_clear_markup(call)
    await state.update_data(workdir=None)
    if call.message:
        await _process(
            call.message,
            state,
            [Path(job["path"])],
            workdir,
            action=job["action"],
            fmt=job.get("fmt"),
            compress_level=job.get("compress_level") or "balanced",
            uid=uid,
        )
    else:
        cleanup(workdir)


async def _trigger_finish(message: Message, state: FSMContext, uid: int) -> None:
    async with _collect_lock(uid):
        data = await state.get_data()
        action = data.get("action")
        fmt = data.get("fmt")
        files = [Path(f) for f in data.get("files", [])]
        wd_str = data.get("workdir")
        if not files or not wd_str:
            await message.answer(
                step_card(emoji("error"), "هنوز فایلی نفرستاده‌اید", ["◈ ابتدا حداقل یک فایل ارسال کنید."]),
                parse_mode="HTML",
            )
            return
        if action == "merge" and len(files) < 2:
            await message.answer(
                step_card(
                    emoji("error"),
                    "تعداد آرشیو کافی نیست",
                    ["◈ برای ادغام حداقل ۲ فایل آرشیو لازم است؛ آرشیو بعدی را بفرستید."],
                ),
                parse_mode="HTML",
            )
            return
        await state.update_data(files=[], workdir=None)
    await _process(message, state, files, Path(wd_str), action=action, fmt=fmt, uid=uid)


@router.callback_query(F.data == "ar:done")
async def cb_finish(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    data = await state.get_data()
    action = data.get("action")
    files = data.get("files") or []
    if not files or not data.get("workdir"):
        await call.answer("هنوز هیچ فایلی نفرستاده‌اید.", show_alert=True)
        return
    if action == "merge" and len(files) < 2:
        await call.answer("برای ادغام حداقل ۲ فایل آرشیو لازم است.", show_alert=True)
        return
    await call.answer("شروع ساخت آرشیو…")
    await safe_clear_markup(call)
    if call.message:
        await _trigger_finish(call.message, state, uid)


@router.message(ArchSG.collect, F.text == DONE)
async def finish(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    await _trigger_finish(message, state, uid)


@router.message(ArchSG.collect, ~F.text.in_(MENU_TEXTS | {DONE}))
async def invalid_collect_input(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    action = data.get("action", "compress")
    count = len(data.get("files") or [])
    if action in ("zip", "7z", "merge"):
        hint = f"لطفاً فایل بفرستید یا دکمه «{DONE}» را بزنید."
        kb = _done_inline_kb(count) if (count >= 2 or (action != "merge" and count > 0)) else None
    elif action == "compress":
        hint = "لطفاً فایل مورد نظر برای کاهش حجم هوشمند را ارسال کنید یا سطح فشرده‌سازی را تنظیم نمایید."
        kb = _compress_level_kb(data.get("compress_level") or "balanced")
    else:
        hint = "لطفاً فایل آرشیو مورد نظر را ارسال کنید."
        kb = None
    await message.answer(f"{emoji('error')} {hint}", reply_markup=kb, parse_mode="HTML")


async def _process(
    message: Message,
    state: FSMContext,
    files: list[Path],
    workdir: Path,
    *,
    action: str | None = None,
    fmt: str | None = None,
    compress_level: str = "balanced",
    uid: int | None = None,
    selected: list[int] | None = None,
) -> None:
    if action is None:
        data = await state.get_data()
        action, fmt = data["action"], data.get("fmt")
        compress_level = data.get("compress_level") or compress_level
    uid = uid if uid is not None else (message.from_user.id if message.from_user else 0)
    try:
        async with progress(message, uid, "کار با فایل فشرده") as status:
            await _process_files(message, files, workdir, action, fmt, compress_level, uid, selected, status)
    finally:
        cleanup(workdir)
        if selected is None and (await state.get_data()).get('workdir') == str(workdir):
            await state.update_data(files=[], workdir=None)


async def _process_files(message, files, workdir, action, fmt, compress_level, uid, selected, status):
    try:
        if action in ("zip", "7z"):
            out = await run_limited(service.make_archive, files, workdir / "out" / "chanteh", fmt, user_id=uid, status_msg=status)
            await status.advance(3)
            cap = bidi_safe(f"📦 آرشیو {fmt.upper()} ساخته شد ({len(files)} فایل | {human_size(out.stat().st_size)})")
            fid, ftype = await send_path(message, out, caption=cap)
            if fid:
                ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
                await message.answer(
                    "✨ <b>اقدام پیشنهادی:</b>",
                    reply_markup=output_actions_kb(ftype, out.name, source="archiver", token=ctx_tok),
                    parse_mode="HTML",
                )
        elif action == "extract":
            if not service.is_archive(files[0]):
                raise service.Unsupported("not archive")
            if selected is not None:
                extracted = await run_limited(service.extract_selected, files[0], workdir / 'ex', selected, user_id=uid, status_msg=status)
            else:
                extracted = await run_limited(service.extract, files[0], workdir / "ex", user_id=uid, status_msg=status)
            from utils import limit_bypass

            await status.advance(3)
            if len(extracted) > limit_bypass.get_item_threshold():
                await message.answer(
                    step_card(
                        "📂",
                        f"{len(extracted)} فایل استخراج شد",
                        [
                            f"◈ <b>آرشیو:</b> <code>{html.escape(files[0].name)}</code>",
                            "فایل‌ها را به‌ترتیب ذخیره کنید. هر بخش پس از زمان اعلام‌شده پاک می‌شود.",
                        ],
                    ),
                    parse_mode="HTML",
                )
                await limit_bypass.deliver_files_sequenced(
                    message,
                    extracted,
                    title=files[0].name,
                    delete_after_send=True,
                )
            else:
                if len(extracted) > 1:
                    await message.answer(
                        step_card(
                            "📂",
                            f"{len(extracted)} فایل استخراج شد",
                            [f"◈ <b>آرشیو:</b> <code>{html.escape(files[0].name)}</code>"],
                        ),
                        parse_mode="HTML",
                    )
                for f in extracted:
                    try:
                        await send_path(message, f, display_name=f.name)
                    except FileTooBig:
                        await message.answer(
                            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", [f"◈ <code>{html.escape(f.name)}</code> از سقف مجاز بزرگ‌تر است."]),
                            parse_mode="HTML",
                        )
                    except ValueError:
                        await message.answer(f"ℹ️ «{html.escape(f.name)}» خالی (۰ بایت) است و رد شد.", parse_mode="HTML")
        elif action in ("merge", "convert"):
            if not all(service.is_archive(f) for f in files):
                raise service.Unsupported("not archive")
            out_name = "merged" if action == "merge" else service._clean_stem(files[0])
            out = await run_limited(service.merge_or_convert, files, workdir, fmt, out_name, user_id=uid, status_msg=status)
            await status.advance(3)
            sz = human_size(out.stat().st_size)
            cap = bidi_safe(
                f"🧩 {len(files)} آرشیو در یک فایل {fmt.upper()} ادغام شد ({sz})"
                if action == "merge"
                else f"🔁 تبدیل به {fmt.upper()} انجام شد ({sz})"
            )
            fid, ftype = await send_path(message, out, caption=cap)
            if fid:
                ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
                await message.answer(
                    "✨ <b>اقدام پیشنهادی:</b>",
                    reply_markup=output_actions_kb(ftype, out.name, source="archiver", token=ctx_tok),
                    parse_mode="HTML",
                )
        elif action == "compress":
            out, note = await run_limited(service.smart_compress, files[0], workdir / "out", compress_level, user_id=uid, status_msg=status)
            await status.advance(3)
            orig_sz, out_sz = files[0].stat().st_size, out.stat().st_size
            if orig_sz > 0 and out_sz < orig_sz:
                pct = round((1 - out_sz / orig_sz) * 100, 1)
                saved = human_size(orig_sz - out_sz)
                delta = f"<b>{pct}% کاهش حجم</b> ({saved} صرفه‌جویی)"
            else:
                delta = "حجم فایل کمتر نشد"
            cap = step_card(
                "📉",
                "کاهش حجم هوشمند",
                [
                    f"◈ {ltr(human_size(orig_sz))} ← {ltr(human_size(out_sz))}",
                    f"◉ {html.escape(note)}",
                ],
            )
            fid, ftype = await send_path(message, out, display_name=out.name, caption=cap, kind="document")
            ctx_tok = None
            if fid:
                ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
            await message.answer(
                step_card(
                    "✨",
                    "گزارش کاهش حجم هوشمند",
                    [
                        f"◈ <b>فایل نهایی:</b> <code>{html.escape(out.name)}</code>",
                        f"◉ <b>نتیجه:</b> {ltr(human_size(orig_sz))} ← {ltr(human_size(out_sz))} ({delta})",
                        f"○ <b>روش هوشمند:</b> {html.escape(note)}",
                    ],
                    "برای ادامه یکی از گزینه‌های زیر را انتخاب کنید:",
                ),
                reply_markup=output_actions_kb(ftype, out.name, source="archiver", token=ctx_tok),
                parse_mode="HTML",
            )
    except service.EncryptedArchive:
        await message.answer(step_card(emoji("error"), "آرشیو رمزدار است", ["◈ این آرشیو رمزدار است و قابل استخراج نیست."]), parse_mode="HTML")
    except service.ArchiveTooLarge:
        await message.answer(
            step_card(emoji("error"), "آرشیو بیش از سقف امن است", ["◈ حجم یا تعداد فایل‌های داخل این آرشیو بیش از سقف امن است."]),
            parse_mode="HTML",
        )
    except service.SplitArchiveIncomplete:
        await message.answer(
            step_card(
                emoji("error"),
                "آرشیو چندپارتی ناقص است",
                ["◈ این فایل بخشی از یک آرشیو چندپارتی (Split) است و سایر پارت‌ها موجود نیستند."],
            ),
            parse_mode="HTML",
        )
    except service.Unsupported:
        await message.answer(
            step_card(emoji("error"), "فایل نامناسب است", ["◈ نوع فایل برای این عملیات مناسب نیست یا آرشیو خالی است."]),
            parse_mode="HTML",
        )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم خروجی بیش از سقف مجاز است", ["◈ حجم خروجی از سقف مجاز ارسال (۵۰۰MB) بیشتر است."]),
            parse_mode="HTML",
        )
    except ToolMissing as exc:
        await message.answer(
            step_card(emoji("error"), "کار با فایل فشرده فعلاً ممکن نیست", ["کمی بعد دوباره تلاش کنید؛ اگر مشکل ادامه داشت از بخش پشتیبانی پیام بدهید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("archiver failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "عملیات آرشیو ناموفق بود", exc), parse_mode="HTML")

"""Archiver & Smart Compression handler: clean Inline actions, universal Smart Compression, and direct bridge to Web Optimizer."""
from __future__ import annotations

import asyncio
import html
import logging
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
    format_error_reply,
    glass_box,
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
A_EXTRACT = "📂 استخراج آرشیو"
A_MERGE = "🧩 ادغام آرشیو"
A_CONVERT = "🔁 تبدیل آرشیو"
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
MAX_EXTRACT_SEND = 30
MAX_COLLECT_FILES = 30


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


def _compress_level_kb(level: str = "balanced") -> InlineKeyboardMarkup:
    """Neutral Inline compression strength toggle."""
    b_txt = "✓ ⚖️ متعادل (پیشنهادی)" if level == "balanced" else "⚖️ متعادل (پیشنهادی)"
    s_txt = "✓ 🔥 فشرده‌سازی قوی" if level == "strong" else "🔥 فشرده‌سازی قوی"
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
    await state.update_data(files=[], workdir=None, compress_level="balanced")
    await state.set_state(ArchSG.action)
    # Message 1: Main glass tool_card sets Back/Home-only Reply keyboard
    await message.answer(
        tool_card(
            emoji("archive"),
            "آرشیو و فشرده‌سازی هوشمند / Archive & Compress",
            "کاهش حجم هوشمند هر نوع فایل بدون خرابی، بهینه‌سازی تخصصی وب و سایت (Core Web Vitals) و مدیریت کامل آرشیوها.",
            [
                "<b>کاهش حجم هوشمند:</b> پذیرش <b>هر نوع فایل</b> (عکس، PDF، Word/Excel/PowerPoint، ویدیو، صوت، آرشیو و فایل عمومی) + لینک دانلود مستقیم چنته",
                "<b>بهینه‌سازی وب و سایت:</b> ابزار تخصصی توسعه‌دهندگان وب (<code>WebP / AVIF / JPEG / PNG</code>، سایزبندی ریسپانسیو، مینیفای <code>HTML/CSS/JS/SVG</code> و گزارش سرعت)",
                "<b>مدیریت آرشیو:</b> ساخت، استخراج امن، ادغام و تبدیل <code>ZIP / 7z / RAR / TAR.GZ</code> با عبور هوشمند از محدودیت تلگرام",
            ],
            "سقف هر فایل ورودی ۲۰MB؛ فایل‌های بزرگ‌تر از ۴۹MB به‌صورت خودکار بخش‌بندی و تحویل داده می‌شوند.",
            "عملیات مورد نظر را از پنل شیشه‌ای زیر انتخاب کنید (یا مستقیم هر فایلی را برای کاهش حجم هوشمند بفرستید):",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )
    # Message 2: Clean neutral Inline action controls
    await message.answer(
        step_card(
            "⚙️",
            "انتخاب عملیات آرشیو و فشرده‌سازی",
            ["◈ برای شروع فوری «کاهش حجم هوشمند» می‌توانید بدون کلیک، مستقیم فایل خود را بفرستید."],
            "یا یکی از دکمه‌های زیر را بزنید:",
        ),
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
    title = "🧩 ادغام آرشیوها" if action == "merge" else "🔁 تبدیل فرمت آرشیو"
    await message.answer(
        step_card(
            "📦",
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
    if fmt not in ("zip", "7z"):
        await call.answer("فرمت نامعتبر است.")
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
    """Zero-friction shortcut: sending any file directly on Archiver's main screen runs Smart Compression immediately!"""
    await state.update_data(action="compress", files=[], workdir=None, compress_level="balanced")
    await state.set_state(ArchSG.collect)
    await receive_file(message, state)


@router.message(ArchSG.action, ~F.text.in_(MENU_TEXTS))
async def invalid_action(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً یکی از گزینه‌های شیشه‌ای بالا را بزنید (یا مستقیم فایل خود را برای «کاهش حجم هوشمند» بفرستید).",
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
                "◈ باز کردن فایل‌های ZIP / RAR / 7z / TAR.GZ و ارسال جداگانه محتویات (با عبور هوشمند از محدودیت ارسال انبوه).",
                "○ آرشیو بدون رمز با سقف امن ۲۵۰MB / ۱۰۰۰ فایل.",
            ],
            "فایل آرشیو را ارسال کنید:",
        ),
    }
    kb = grid([DONE] if action in ("zip", "7z", "merge") else [])
    await message.answer(texts[action], reply_markup=kb, parse_mode="HTML")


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
                await message.answer(f"{emoji('error')} حداکثر حجم هر فایل ورودی ۲۰MB است.", parse_mode="HTML")
                return
            if action == "merge" and not service.is_archive(path):
                path.unlink(missing_ok=True)
                if created_wd and not existing_files:
                    cleanup(workdir)
                await message.answer(
                    f"{emoji('error')} برای ادغام فقط فایل آرشیو (ZIP / RAR / 7z / TAR.GZ) بفرستید.",
                    parse_mode="HTML",
                )
                return
            files = existing_files + [str(path)]
            await state.update_data(workdir=str(workdir), files=files)
        total_sz = sum(Path(f).stat().st_size for f in files if Path(f).exists())
        name_esc = html.escape(path.name)
        if action == "merge":
            next_hint = "آرشیو دوم را بفرستید." if len(files) < 2 else f"آرشیو بعدی را بفرستید یا «{DONE}» را بزنید."
            await message.answer(
                f"{emoji('ok')} آرشیو {len(files)} دریافت شد: <code>{name_esc}</code> (مجموع {human_size(total_sz)})\n{next_hint}",
                parse_mode="HTML",
            )
        else:
            await message.answer(
                f"{emoji('ok')} دریافت شد: <code>{name_esc}</code> ({len(files)} فایل | مجموع {human_size(total_sz)})\n"
                f"فایل بعدی را بفرستید یا «{DONE}» را بزنید.",
                parse_mode="HTML",
            )
        return

    # Single-file actions (extract / convert / compress)
    workdir = new_workdir(uid)
    try:
        path = await save_incoming(message.bot, message, workdir / "in")
    except FileTooBig:
        cleanup(workdir)
        await message.answer(f"{emoji('error')} حداکثر حجم هر فایل ورودی ۲۰MB است.", parse_mode="HTML")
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
        await state.update_data(workdir=str(workdir))
        action_fa = {
            "extract": "استخراج آرشیو",
            "convert": "تبدیل فرمت آرشیو",
            "compress": "کاهش حجم هوشمند",
        }.get(action, action)
        await message.answer(
            f"📋 <b>خلاصه عملیات:</b> <code>{html.escape(path.name)}</code> ({human_size(size_bytes)}) — <b>{action_fa}</b>\n"
            "شروع کنم یا لغو شود؟",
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
    )


@router.callback_query(F.data.startswith("arpj:"))
async def handle_archiver_pending(call: CallbackQuery, state: FSMContext) -> None:
    _, choice, tok = call.data.split(":", 2)
    uid = call.from_user.id if call.from_user else 0
    job = pop_pending_job(tok, uid)
    await safe_clear_markup(call)
    if not job:
        await call.answer("این عملیات قبلاً اجرا یا لغو شده است.")
        return
    workdir = Path(job["workdir"])
    if choice == "no":
        cleanup(workdir)
        await state.update_data(workdir=None)
        await call.answer("عملیات لغو شد ❌")
        await call.message.answer("❌ عملیات لغو شد و فایل موقت پاک گردید.")
        return
    await call.answer("شروع عملیات…")
    await state.update_data(workdir=None)
    await _process(
        call.message,
        state,
        [Path(job["path"])],
        workdir,
        action=job["action"],
        fmt=job.get("fmt"),
        compress_level=job.get("compress_level") or "balanced",
    )


@router.message(ArchSG.collect, F.text == DONE)
async def finish(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    async with _collect_lock(uid):
        data = await state.get_data()
        action = data.get("action")
        fmt = data.get("fmt")
        files = [Path(f) for f in data.get("files", [])]
        wd_str = data.get("workdir")
        if not files or not wd_str:
            await message.answer("هنوز فایلی نفرستاده‌اید.")
            return
        if action == "merge" and len(files) < 2:
            await message.answer(
                f"{emoji('error')} برای ادغام حداقل ۲ فایل آرشیو لازم است؛ آرشیو بعدی را بفرستید.",
                parse_mode="HTML",
            )
            return
        await state.update_data(files=[], workdir=None)
    await _process(message, state, files, Path(wd_str), action=action, fmt=fmt)


@router.message(ArchSG.collect, ~F.text.in_(MENU_TEXTS | {DONE}))
async def invalid_collect_input(message: Message, state: FSMContext) -> None:
    action = (await state.get_data()).get("action", "compress")
    hint = f"لطفاً فایل بفرستید یا «{DONE}» را بزنید." if action in ("zip", "7z", "merge") else "لطفاً فایل مورد نظر را ارسال کنید."
    await message.answer(f"{emoji('error')} {hint}", parse_mode="HTML")


async def _process(
    message: Message,
    state: FSMContext,
    files: list[Path],
    workdir: Path,
    *,
    action: str | None = None,
    fmt: str | None = None,
    compress_level: str = "balanced",
) -> None:
    if action is None:
        data = await state.get_data()
        action, fmt = data["action"], data.get("fmt")
        compress_level = data.get("compress_level") or compress_level
    uid = message.from_user.id if message.from_user else 0
    status = await message.answer(f"{emoji('wait')} در حال پردازش…", parse_mode="HTML")
    try:
        if action in ("zip", "7z"):
            out = await run_limited(service.make_archive, files, workdir / "out" / "chanteh", fmt, user_id=uid)
            cap = f"📦 آرشیو {fmt.upper()} ساخته شد ({len(files)} فایل | {human_size(out.stat().st_size)})"
            fid, ftype = await send_path(message, out, caption=cap)
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
            await message.answer(
                "✨ اقدام پیشنهادی:",
                reply_markup=related_actions_kb([("🔗 دریافت لینک دانلود چنته", f"ctx:mklink:{ctx_tok}")]),
            )
        elif action == "extract":
            if not service.is_archive(files[0]):
                raise service.Unsupported("not archive")
            extracted = await run_limited(service.extract, files[0], workdir / "ex", user_id=uid)
            from utils import limit_bypass

            if len(extracted) > limit_bypass.get_item_threshold():
                await message.answer(
                    f"📂 <b>{len(extracted)} فایل</b> از <code>{html.escape(files[0].name)}</code> استخراج شد.\n"
                    "⏳ ارسال مرحله‌ای با حذف خودکار برای عبور از محدودیت تلگرام آغاز می‌شود…",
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
                        f"📂 <b>{len(extracted)} فایل</b> از <code>{html.escape(files[0].name)}</code> استخراج شد:",
                        parse_mode="HTML",
                    )
                for f in extracted:
                    try:
                        await send_path(message, f, display_name=f.name)
                    except FileTooBig:
                        await message.answer(f"{emoji('error')} «{html.escape(f.name)}» از سقف مجاز بزرگ‌تر است.", parse_mode="HTML")
                    except ValueError:
                        await message.answer(f"ℹ️ «{html.escape(f.name)}» خالی (۰ بایت) است و رد شد.", parse_mode="HTML")
        elif action in ("merge", "convert"):
            if not all(service.is_archive(f) for f in files):
                raise service.Unsupported("not archive")
            out_name = "merged" if action == "merge" else service._clean_stem(files[0])
            out = await run_limited(service.merge_or_convert, files, workdir, fmt, out_name, user_id=uid)
            sz = human_size(out.stat().st_size)
            cap = f"🧩 {len(files)} آرشیو در یک فایل {fmt.upper()} ادغام شد ({sz})" if action == "merge" else f"🔁 تبدیل به {fmt.upper()} انجام شد ({sz})"
            fid, ftype = await send_path(message, out, caption=cap)
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
            await message.answer(
                "✨ اقدام پیشنهادی:",
                reply_markup=related_actions_kb([("🔗 دریافت لینک دانلود چنته", f"ctx:mklink:{ctx_tok}")]),
            )
        elif action == "compress":
            out, note = await run_limited(service.smart_compress, files[0], workdir / "out", compress_level, user_id=uid)
            orig_sz, out_sz = files[0].stat().st_size, out.stat().st_size
            if orig_sz > 0 and out_sz < orig_sz:
                pct = round((1 - out_sz / orig_sz) * 100, 1)
                saved = human_size(orig_sz - out_sz)
                delta = f"<b>{pct}% کاهش حجم</b> ({saved} صرفه‌جویی)"
            else:
                delta = "فایل از قبل بهینه بوده است"
            cap = f"📉 <b>کاهش حجم هوشمند</b>\n📦 {human_size(orig_sz)} ← {human_size(out_sz)}\n⚡ {html.escape(note)}"
            fid, ftype = await send_path(message, out, display_name=out.name, caption=cap, kind="document")
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
            await message.answer(
                "✨ <b>گزارش کاهش حجم هوشمند:</b>\n\n"
                + glass_box([
                    f"📦 <b>فایل نهایی:</b> <code>{html.escape(out.name)}</code>",
                    f"📊 <b>نتیجه:</b> {human_size(orig_sz)} ← {human_size(out_sz)} ({delta})",
                    f"⚙️ <b>روش هوشمند:</b> {html.escape(note)}",
                    "🔗 برای دریافت <b>لینک دانلود اختصاصی چنته</b> روی دکمه زیر بزنید.",
                ]),
                reply_markup=related_actions_kb([
                    ("🔗 دریافت لینک دانلود چنته", f"ctx:mklink:{ctx_tok}"),
                    ("🌐 بهینه‌سازی تخصصی وب", "ctx:goto:web_optimizer"),
                ]),
                parse_mode="HTML",
            )
    except service.EncryptedArchive:
        await message.answer(f"{emoji('error')} این آرشیو رمزدار است و قابل استخراج نیست.", parse_mode="HTML")
    except service.ArchiveTooLarge:
        await message.answer(f"{emoji('error')} حجم یا تعداد فایل‌های داخل این آرشیو بیش از سقف امن است و قابل استخراج نیست.", parse_mode="HTML")
    except service.SplitArchiveIncomplete:
        await message.answer(
            f"{emoji('error')} این فایل بخشی از یک آرشیو چندپارتی (Split) است و سایر پارت‌ها موجود نیستند.",
            parse_mode="HTML",
        )
    except service.Unsupported:
        await message.answer(f"{emoji('error')} نوع فایل برای این عملیات مناسب نیست یا آرشیو خالی است.", parse_mode="HTML")
    except FileTooBig:
        await message.answer(f"{emoji('error')} خروجی از سقف ارسال تلگرام بزرگ‌تر است.", parse_mode="HTML")
    except ToolMissing as exc:
        await message.answer(f"{emoji('error')} ابزار لازم نصب نیست: {exc}", parse_mode="HTML")
    except Exception as exc:
        log.warning("archiver failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "عملیات آرشیو ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await state.update_data(files=[], workdir=None)
        await safe_delete(status)

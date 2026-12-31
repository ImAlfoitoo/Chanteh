"""Converter handler: target-first formats, static/video stickers, GIF and PDF merge."""
from __future__ import annotations

import asyncio
import html
import logging
import math
import time
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup
from PIL import UnidentifiedImageError

from core.config import ToolMissing
from core.emoji_helper import emoji
from core.handlers import cleanup_state_workdir, clear_state, register_back
from core.keyboards import MENU_TEXTS, NESTED_LABELS, TOOL_LABELS, grid
from modules.converter import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    ltr,
    pop_pending_job,
    pre_action_kb,
    register_ctx_payload,
    register_pending_job,
    output_actions_kb,
    safe_clear_markup,
    step_card,
    tool_card,
)
from utils.job_queue import Job, cancel_job, deliver_files, run_blocking, run_job, send_path
from utils.tg_files import FileTooBig, MEDIA_FILTER, cleanup, human_size, new_workdir, save_incoming

log = logging.getLogger("chanteh.converter")
router = Router(name="converter")
# One state-independent callback for progress cards across all heavy modules.
router.callback_query.register(cancel_job, F.data.startswith("job:cancel:"))
LABEL = TOOL_LABELS["converter"]

DONE_PDF = "✅ ساخت PDF"
DONE_MERGE_PDF = "✅ ادغام PDFها"
PAGE_NEXT = "▶️ فرمت‌های بعدی"
PAGE_PREV = "◀️ فرمت‌های قبلی"
PAGE_BUTTONS = {PAGE_NEXT, PAGE_PREV}
PER_PAGE = 12
_PAGE_SIZES = (13, 10, 11)
MAX_PDF_IMAGES = 30
HEAVY_CONFIRM_BYTES = 4 * 1024 * 1024  # Show pre-action quick summary & cancel for >= 4MB media/PDF

_PDF_LOCKS: dict[int, asyncio.Lock] = {}


def _pdf_lock(uid: int) -> asyncio.Lock:
    lock = _PDF_LOCKS.get(uid)
    if lock is None:
        if len(_PDF_LOCKS) > 2000:
            _PDF_LOCKS.clear()
        lock = asyncio.Lock()
        _PDF_LOCKS[uid] = lock
    return lock


class ConvertSG(StatesGroup):
    target = State()
    stickers = State()
    file = State()


def total_pages() -> int:
    if sum(_PAGE_SIZES) == len(service.TARGETS):
        return len(_PAGE_SIZES)
    return max(1, math.ceil(len(service.TARGETS) / PER_PAGE))


def _page_slice(page: int) -> tuple[int, int]:
    if sum(_PAGE_SIZES) == len(service.TARGETS):
        start = sum(_PAGE_SIZES[:page])
        return start, start + _PAGE_SIZES[page]
    return page * PER_PAGE, (page + 1) * PER_PAGE


def targets_page_kb(page: int = 0) -> ReplyKeyboardMarkup:
    """Compatibility navigation for old clients; format choices live in targets_inline_kb."""
    return grid([], placeholder="فرمت خروجی را انتخاب کنید یا نامش را بنویسید…")


async def _show_targets(message: Message, state: FSMContext, page: int = 0) -> None:
    await cleanup_state_workdir(state)
    pages = total_pages()
    page = max(0, min(page, pages - 1))
    await state.update_data(pdf_images=[], merge_pdfs=[], workdir=None, page=page, target=None, from_stickers=False)
    await state.set_state(ConvertSG.target)
    await message.answer("🔄 تبدیل نوع فایل", reply_markup=targets_page_kb(page))
    await message.answer(
        tool_card(
            emoji("convert"),
            "انتخاب خروجی",
            "نوع فایل را تغییر دهید، چند PDF را یکی کنید یا استیکر بسازید.",
            [
                "اسناد و PDF: <code>PDF</code>، <code>ادغام PDF</code>، <code>DOCX</code>، <code>TXT</code>، <code>MD</code>، <code>HTML</code>، <code>RTF</code>، <code>XLSX</code>، <code>CSV</code>، <code>PPTX</code> + OCR فارسی/انگلیسی",
                "تصویر و استیکر: <code>PNG</code>، <code>JPG</code>، <code>WEBP</code>، استیکر ثابت و ویدیویی، <code>BMP</code>، <code>TIFF</code>، <code>ICO</code>، <code>AVIF</code>، <code>SVG</code>",
                "صوت و ویدیو: <code>MP3</code>، <code>OGG</code>، <code>WAV</code>، <code>M4A</code>، <code>FLAC</code>، <code>AAC</code>، <code>OPUS</code>، <code>GIF</code>، <code>MP4</code>، <code>WEBM</code>، <code>MKV</code>، <code>MOV</code>، <code>AVI</code>",
            ],
            "هر فایل تا ۲۰ مگابایت.",
            "برای دیدن فرمت‌های دیگر از دکمه‌های پایین فهرست استفاده کنید.",
            send_now="خروجی را انتخاب کنید یا نام آن را بنویسید، سپس فایل را بفرستید",
            example="برای جدا کردن صدای ویدیو، اول <code>mp3</code> بنویسید و بعد ویدیو را بفرستید.",
            output="فایل تبدیل‌شده در همین گفتگو",
        ),
        reply_markup=targets_inline_kb(page),
        parse_mode="HTML",
    )


def target_label(code: str) -> str:
    label = service.TARGETS[code]
    if code in ("pdf_merge", "ocr_pdf"):
        return label
    if code in ("sticker", "video_sticker"):
        return "🧩 استیکر ثابت" if code == "sticker" else label
    kinds = {"pdf": "سند", "docx": "ورد", "gif": "گیف", "xlsx": "اکسل", "pptx": "اسلاید",
             "csv": "جدول", "html": "صفحه وب", "ico": "آیکون", "ogg": "ویس"}
    kind = kinds.get(code)
    if not kind:
        kind = ("عکس" if code in service.IMAGE_TARGETS else "صدا" if code in service.AUDIO_TARGETS
                else "ویدیو" if code in service.VIDEO_TARGETS else "متن")
    return f"{label.split()[0]} {kind} {code.upper()}"


def targets_inline_kb(page: int = 0) -> InlineKeyboardMarkup:
    page = max(0, min(page, total_pages() - 1))
    start, end = _page_slice(page)
    buttons = [InlineKeyboardButton(text=target_label(code), callback_data=f"cv:target:{code}")
               for code in list(service.TARGETS)[start:end]]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.insert(0, [InlineKeyboardButton(text=NESTED_LABELS["sticker_maker"], callback_data="gc:open:sticker_maker")])
    pages = []
    if page:
        pages.append(InlineKeyboardButton(text=PAGE_PREV, callback_data=f"cv:page:{page - 1}"))
    if page < total_pages() - 1:
        pages.append(InlineKeyboardButton(text=PAGE_NEXT, callback_data=f"cv:page:{page + 1}"))
    if pages:
        rows.append(pages)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("cv:target:"))
async def cb_choose_target(call: CallbackQuery, state: FSMContext) -> None:
    target = (call.data or "").split(":", 2)[2]
    await call.answer()
    if target in service.TARGETS and call.message:
        await _select_target(call.message, state, target)


@router.callback_query(F.data.startswith("cv:page:"))
async def cb_target_page(call: CallbackQuery, state: FSMContext) -> None:
    raw = (call.data or "").rsplit(":", 1)[-1]
    page = max(0, min(int(raw) if raw.isdigit() else 0, total_pages() - 1))
    await call.answer()
    await state.update_data(page=page)
    if call.message:
        await call.message.edit_reply_markup(reply_markup=targets_inline_kb(page))


async def _back_from_file(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("from_stickers") and data.get("target"):
        from modules.sticker_maker.handler import open_tool
        await open_tool(message, state)
        return
    page = int(data.get("page", 0))
    await _show_targets(message, state, page=page)


register_back(ConvertSG.file, _back_from_file)
register_back(ConvertSG.stickers, _back_from_file)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_targets(message, state, page=0)


def _done_pdf_inline_kb(count: int = 0) -> InlineKeyboardMarkup:
    lbl = f"{DONE_PDF} ({count} تصویر)" if count > 0 else DONE_PDF
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=lbl, callback_data="cv:done:pdf")]])


def _done_merge_inline_kb(count: int = 0) -> InlineKeyboardMarkup:
    lbl = f"{DONE_MERGE_PDF} ({count} فایل)" if count > 0 else DONE_MERGE_PDF
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=lbl, callback_data="cv:done:merge")]])


@router.message(ConvertSG.target, F.text.in_(PAGE_BUTTONS))
async def paginate_targets(message: Message, state: FSMContext) -> None:
    cur = int((await state.get_data()).get("page", 0))
    nxt = cur + 1 if message.text == PAGE_NEXT else cur - 1
    pages = total_pages()
    nxt = max(0, min(nxt, pages - 1))
    await state.update_data(page=nxt)
    await message.answer(
        step_card(
            emoji("convert"),
            f"فرمت‌های تبدیل — صفحه {nxt + 1} از {pages}",
            ["◈ فرمت خروجی را انتخاب کنید یا نام آن را بنویسید."],
            "پس از انتخاب، فایل را بفرستید.",
        ),
        reply_markup=targets_inline_kb(nxt),
        parse_mode="HTML",
    )


async def _select_target(message: Message, state: FSMContext, target: str) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(target=target, pdf_images=[], merge_pdfs=[], workdir=None)
    await state.set_state(ConvertSG.file)
    lines = [
        f"◈ <b>ورودی‌های قابل قبول:</b> {html.escape(service.target_hint(target))}",
        "",
        "○ <b>محدودیت:</b> ورودی ≤ 20 MB، رسانه تا ۱۵ دقیقه (خروجی‌های بالای ۴۹MB تا ۵۰۰MB خودکار بخش‌بندی می‌شوند).",
    ]
    if target == "pdf":
        lines.append(f"💡 <b>نکته:</b> برای ساخت یک PDF از چند عکس، عکس‌ها را پشت‌سرهم بفرستید و سپس دکمه «{DONE_PDF}» را بزنید.")
    elif target == "pdf_merge":
        lines.append(f"💡 <b>روش کار:</b> ۲ تا {service.MAX_MERGE_PDFS} فایل PDF را به ترتیب دلخواه بفرستید و در پایان دکمه «{DONE_MERGE_PDF}» را بزنید.")
    await message.answer(
        step_card(
            "✅",
            f"تبدیل به {html.escape(target_label(target))}",
            lines,
            "حالا فایل خود را ارسال کنید:",
        ),
        reply_markup=grid([], placeholder="فایل مورد نظر را برای تبدیل ارسال کنید…"),
        parse_mode="HTML",
    )


@router.message(ConvertSG.target, F.text.in_(set(service.LABEL_TO_TARGET)))
@router.message(ConvertSG.stickers, F.text.in_(set(service.LABEL_TO_TARGET)))
async def choose_target(message: Message, state: FSMContext) -> None:
    await _select_target(message, state, service.LABEL_TO_TARGET[message.text])


@router.message(ConvertSG.target, ~F.text.in_(MENU_TEXTS | PAGE_BUTTONS))
@router.message(ConvertSG.stickers, ~F.text.in_(MENU_TEXTS | PAGE_BUTTONS))
async def invalid_target(message: Message, state: FSMContext) -> None:
    typed = (message.text or "").strip().lower().lstrip(".")
    alias = {"jpeg": "jpg", "word": "docx", "tif": "tiff", "markdown": "md", "htm": "html", "merge": "pdf_merge", "ادغام": "pdf_merge"}.get(typed, typed)
    if alias in service.TARGETS:
        await _select_target(message, state, alias)
        return
    if await state.get_state() == ConvertSG.stickers.state:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧩 استیکر ثابت", callback_data="cv:target:sticker")],
            [InlineKeyboardButton(text="🎭 استیکر ویدیویی", callback_data="cv:target:video_sticker"),
             InlineKeyboardButton(text="🎞 ساخت گیف", callback_data="cv:target:gif")],
        ])
        await message.answer(
            f"{emoji('error')} لطفاً یکی از سه گزینه «استیکر ثابت»، «استیکر ویدیویی» یا «ساخت گیف» را انتخاب کنید.",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return
    page = int((await state.get_data()).get("page", 0))
    await message.answer(
        f"{emoji('error')} ابتدا فرمت خروجی را با دکمه‌های زیر انتخاب کنید یا نام آن را بنویسید (مثلاً <code>gif</code>). سپس فایل را بفرستید.",
        reply_markup=targets_inline_kb(page),
        parse_mode="HTML",
    )


async def _do_finish_images_pdf(message: Message, state: FSMContext, uid: int) -> None:
    async with _pdf_lock(uid):
        data = await state.get_data()
        imgs = [Path(p) for p in data.get("pdf_images", [])]
        wd_str = data.get("workdir")
        if not imgs or not wd_str:
            await message.answer(
                step_card(emoji("error"), "هنوز عکسی نفرستاده‌اید", ["◈ ابتدا یک یا چند عکس ارسال کنید."]),
                parse_mode="HTML",
            )
            return
        await state.update_data(pdf_images=[], workdir=None)
    await run_job(message, uid, "ساخت PDF از تصاویر", _images_pdf, imgs, stage=2, workdir=Path(wd_str))


async def _images_pdf(job: Job, imgs: list[Path]) -> None:
    message, uid = job.message, job.user_id
    succeeded = False
    try:
        out = await service.images_to_pdf(imgs, job.workdir / "out" / "chanteh_images.pdf")
        await job.advance(3)
        fid, ftype = await send_path(
            message,
            out,
            display_name=out.name,
            caption=bidi_safe(f"📄 PDF ساخته‌شده از {len(imgs)} تصویر ({human_size(out.stat().st_size)})"),
        )
        ctx_tok = None
        if fid:
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
        await message.answer(
            "✨ <b>اقدام پیشنهادی:</b>",
            reply_markup=output_actions_kb(ftype, out.name, source="converter", token=ctx_tok),
            parse_mode="HTML",
        )
        succeeded = True
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم PDF بیش از سقف مجاز است", ["◈ حجم PDF خروجی از سقف مجاز ارسال (۵۰۰MB) بیشتر است. تعداد عکس کمتری بفرستید."]),
            parse_mode="HTML",
        )
    except UnidentifiedImageError:
        await message.answer(
            step_card(emoji("error"), "تصویر معتبر نیست", ["◈ یکی از فایل‌ها تصویر معتبر یا سالمی نیست."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("images_to_pdf failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ساخت PDF ناموفق بود", exc), parse_mode="HTML")
    if succeeded:
        await message.answer(
            step_card(
                "📄",
                "آماده تبدیل بعدی",
                ["◈ می‌توانید فایل یا عکس‌های جدید بفرستید یا «بازگشت» را بزنید."],
            ),
            reply_markup=grid([], placeholder="فایل مورد نظر را برای تبدیل ارسال کنید…"),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "cv:done:pdf")
async def cb_finish_images_pdf(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    data = await state.get_data()
    if not data.get("pdf_images") or not data.get("workdir"):
        await call.answer("هنوز هیچ عکسی نفرستاده‌اید.", show_alert=True)
        return
    await call.answer("شروع ساخت PDF…")
    await safe_clear_markup(call)
    if call.message:
        await _do_finish_images_pdf(call.message, state, uid)


@router.message(ConvertSG.file, F.text == DONE_PDF)
async def finish_images_pdf(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    await _do_finish_images_pdf(message, state, uid)


async def _do_finish_merge_pdfs(message: Message, state: FSMContext, uid: int) -> None:
    async with _pdf_lock(uid):
        data = await state.get_data()
        pdfs = [Path(p) for p in data.get("merge_pdfs", [])]
        wd_str = data.get("workdir")
        if len(pdfs) < 2 or not wd_str:
            await message.answer(
                step_card(
                    emoji("error"),
                    "تعداد فایل PDF کافی نیست",
                    [f"◈ برای ادغام حداقل ۲ فایل PDF لازم است (تا الان {len(pdfs)} فایل دریافت شده)."],
                ),
                parse_mode="HTML",
            )
            return
        await state.update_data(merge_pdfs=[], workdir=None)
    await run_job(message, uid, "ادغام فایل‌های PDF", _merge_pdfs, pdfs, stage=2, workdir=Path(wd_str))


async def _merge_pdfs(job: Job, pdfs: list[Path]) -> None:
    message, uid = job.message, job.user_id
    t0 = time.perf_counter()
    try:
        out = await service.merge_pdfs(pdfs, job.workdir / "out" / "merged.pdf")
        elapsed = time.perf_counter() - t0
        await job.advance(3)
        fid, ftype = await send_path(
            message,
            out,
            display_name=out.name,
            caption=bidi_safe(f"📚 {len(pdfs)} فایل PDF در یک سند ادغام شد | 📦 {human_size(out.stat().st_size)} | ⏱ {elapsed:.1f}s"),
        )
        ctx_tok = None
        if fid:
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
        await message.answer(
            "✨ <b>اقدام پیشنهادی:</b>",
            reply_markup=output_actions_kb(ftype, out.name, source="converter", token=ctx_tok),
            parse_mode="HTML",
        )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم PDF ادغام‌شده بیش از سقف مجاز است", ["◈ حجم خروجی از سقف مجاز ارسال (۵۰۰MB) بیشتر است."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("merge_pdfs failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ادغام فایل‌های PDF ناموفق بود", exc), parse_mode="HTML")


@router.callback_query(F.data == "cv:done:merge")
async def cb_finish_merge_pdfs(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    data = await state.get_data()
    pdfs = data.get("merge_pdfs") or []
    if len(pdfs) < 2 or not data.get("workdir"):
        await call.answer(f"برای ادغام حداقل ۲ فایل PDF لازم است (فعلاً {len(pdfs)} فایل).", show_alert=True)
        return
    await call.answer("شروع ادغام PDFها…")
    await safe_clear_markup(call)
    if call.message:
        await _do_finish_merge_pdfs(call.message, state, uid)


@router.message(ConvertSG.file, F.text == DONE_MERGE_PDF)
async def finish_merge_pdfs(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    await _do_finish_merge_pdfs(message, state, uid)


async def _run_single_conversion(job: Job, target: str, src: Path) -> None:
    message, uid = job.message, job.user_id
    job.stage(2)
    t0 = time.perf_counter()
    try:
        total_p = 0
        outs = await service.convert(target, src, job.workdir / "out")
        if target in service.IMAGE_TARGETS and service.kind_of(src) == "pdf":
            try:
                total_p = await run_blocking(service.pdf_page_count, src)
            except Exception:
                total_p = 0
        elapsed = time.perf_counter() - t0
        last_fid, last_ftype, last_name = "", "document", ""
        from utils import limit_bypass

        await job.advance(3)
        if len(outs) > limit_bypass.get_item_threshold():
            await deliver_files(
                message,
                outs,
                title=f"تبدیل به {target.upper()} ({len(outs)} فایل)",
                kind_fn=service.output_kind,
                caption_fn=lambda o, idx, tot: bidi_safe(f"🔄 <b>{target.upper()}</b> ({idx}/{tot}) | 📦 {human_size(o.stat().st_size)}"),
            )
        else:
            for idx, o in enumerate(outs):
                out_sz = o.stat().st_size
                if len(outs) == 1:
                    name = service.TARGETS[target] if target == 'ocr_pdf' else target.upper()
                    cap = bidi_safe(f"🔄 <b>{name}</b> | 📦 {human_size(out_sz)} | ⏱ {elapsed:.1f}s")
                else:
                    cap = bidi_safe(f"🔄 <b>{target.upper()}</b> ({idx + 1}/{len(outs)}) | 📦 {human_size(out_sz)}")
                last_fid, last_ftype = await send_path(message, o, kind=service.output_kind(o), caption=cap)
                last_name = o.name
        if total_p > service.PDF_IMAGE_LIMIT:
            await message.answer(
                bidi_safe(f"ℹ️ این PDF دارای {total_p} صفحه است؛ {service.PDF_IMAGE_LIMIT} صفحه‌ی اول تبدیل شد."),
                parse_mode="HTML",
            )
        if last_fid and len(outs) == 1:
            ctx_tok = register_ctx_payload(uid, {"item_type": last_ftype, "file_id": last_fid, "file_name": last_name})
            await message.answer(
                "✨ <b>اقدام پیشنهادی:</b>",
                reply_markup=output_actions_kb(last_ftype, last_name, source="converter", token=ctx_tok),
                parse_mode="HTML",
            )
    except service.Unsupported as exc:
        if "ocr_page_limit" in str(exc):
            await message.answer(
                step_card(
                    emoji("error"),
                    "PDF قابل پردازش نیست",
                    [
                        f"◈ برای ساخت PDF قابل جست‌وجو، فایل نباید رمزدار باشد و باید حداکثر <b>{service.PDF_IMAGE_LIMIT} صفحه</b> داشته باشد.",
                    ],
                ),
                parse_mode="HTML",
            )
        else:
            await message.answer(
                step_card(
                    emoji("error"),
                    "تبدیل این نوع فایل ممکن نیست",
                    [
                        f"◈ این فایل به «{html.escape(service.TARGETS[target])}» قابل تبدیل نیست.",
                        f"◉ <b>ورودی مناسب:</b> {html.escape(service.target_hint(target))}",
                    ],
                ),
                parse_mode="HTML",
            )
    except UnidentifiedImageError:
        await message.answer(
            step_card(emoji("error"), "تصویر معتبر نیست", ["◈ فایل ارسال‌شده تصویر معتبر یا سالمی نیست."]),
            parse_mode="HTML",
        )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ سقف ورودی ۲۰MB و سقف ارسال خروجی ۵۰۰MB است."]),
            parse_mode="HTML",
        )
    except ToolMissing as exc:
        await message.answer(
            step_card(emoji("error"), "تبدیل این فایل فعلاً ممکن نیست", ["نوع خروجی دیگری انتخاب کنید یا کمی بعد فایل را دوباره بفرستید."]),
            parse_mode="HTML",
        )
    except ValueError as exc:
        if "media_too_long" in str(exc):
            await message.answer(
                step_card(emoji("error"), "مدت فایل طولانی است", ["◈ مدت فایل صوتی/ویدیویی بیش از سقف ۱۵ دقیقه است."]),
                parse_mode="HTML",
            )
        elif "empty_file" in str(exc):
            await message.answer(
                step_card(emoji("error"), "فایل خروجی خالی بود", ["◈ خروجی معتبری برای ارسال تولید نشد."]),
                parse_mode="HTML",
            )
        else:
            await message.answer(format_error_reply(emoji("error"), "تبدیل ناموفق بود", exc), parse_mode="HTML")
    except Exception as exc:
        log.warning("convert failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "تبدیل ناموفق بود", exc), parse_mode="HTML")


@router.message(ConvertSG.file, MEDIA_FILTER)
async def handle_file(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    target = data.get("target")
    if target not in service.TARGETS:
        await _show_targets(message, state, page=0)
        return
    uid = message.from_user.id if message.from_user else 0

    sticker = getattr(message, "sticker", None)
    if sticker and getattr(sticker, "is_animated", False):
        await message.answer(
            f"{emoji('error')} استیکرهای متحرک برداری (.tgs) قابل تبدیل نیستند؛ استیکرهای ثابت (WEBP) و ویدیویی (WEBM) پشتیبانی می‌شوند.",
            parse_mode="HTML",
        )
        return

    # Multi-PDF merge collector
    if target == "pdf_merge":
        is_pdf_doc = bool(message.document) and (message.document.file_name or "").lower().endswith(".pdf")
        if not is_pdf_doc:
            await message.answer(f"{emoji('error')} برای ادغام PDF لطفاً فقط فایل با پسوند <code>.pdf</code> بفرستید.", parse_mode="HTML")
            return
        async with _pdf_lock(uid):
            fresh = await state.get_data()
            pdfs = list(fresh.get("merge_pdfs", []))
            if len(pdfs) >= service.MAX_MERGE_PDFS:
                await message.answer(
                    step_card(
                        emoji("error"),
                        "سقف تعداد PDF پر شد",
                        [f"◈ حداکثر {service.MAX_MERGE_PDFS} فایل PDF قابل ادغام است."],
                        f"دکمه «{DONE_MERGE_PDF}» را بزنید:",
                    ),
                    reply_markup=_done_merge_inline_kb(len(pdfs)),
                    parse_mode="HTML",
                )
                return
            created_wd = not bool(fresh.get("workdir"))
            workdir = Path(fresh["workdir"]) if fresh.get("workdir") else new_workdir(uid)
            try:
                src = await save_incoming(message.bot, message, workdir / "pdfs")
            except FileTooBig:
                if created_wd and not pdfs:
                    cleanup(workdir)
                await message.answer(
                    step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم هر PDF ورودی 20 MB است."]),
                    parse_mode="HTML",
                )
                return
            except Exception as exc:
                if created_wd and not pdfs:
                    cleanup(workdir)
                await message.answer(format_error_reply(emoji("error"), "دریافت فایل ناموفق بود", exc), parse_mode="HTML")
                return
            except BaseException:
                if created_wd and not pdfs:
                    cleanup(workdir)
                raise
            pdfs.append(str(src))
            await state.update_data(workdir=str(workdir), merge_pdfs=pdfs)
        next_hint = "فایل PDF دوم را بفرستید:" if len(pdfs) < 2 else f"PDF بعدی را بفرستید یا دکمه «{DONE_MERGE_PDF}» را بزنید:"
        await message.answer(
            step_card(
                emoji("ok"),
                f"فایل PDF شماره {len(pdfs)} دریافت شد",
                [f"◈ <code>{html.escape(src.name)}</code>"],
                next_hint,
            ),
            reply_markup=_done_merge_inline_kb(len(pdfs)) if len(pdfs) >= 2 else None,
            parse_mode="HTML",
        )
        return

    # Multi-image -> single PDF collector
    is_static_sticker = bool(sticker) and not getattr(sticker, "is_video", False)
    is_incoming_image = bool(message.photo) or is_static_sticker or (
        bool(message.document) and service.kind_of(message.document.file_name or "") == "image"
    )
    if target == "pdf" and is_incoming_image:
        async with _pdf_lock(uid):
            fresh = await state.get_data()
            imgs = list(fresh.get("pdf_images", []))
            if len(imgs) >= MAX_PDF_IMAGES:
                await message.answer(
                    step_card(
                        emoji("error"),
                        "سقف تعداد تصویر پر شد",
                        [f"◈ حداکثر {MAX_PDF_IMAGES} تصویر در یک PDF مجاز است."],
                        f"دکمه «{DONE_PDF}» را بزنید:",
                    ),
                    reply_markup=_done_pdf_inline_kb(len(imgs)),
                    parse_mode="HTML",
                )
                return
            created_wd = not bool(fresh.get("workdir"))
            workdir = Path(fresh["workdir"]) if fresh.get("workdir") else new_workdir(uid)
            try:
                src = await save_incoming(message.bot, message, workdir / "imgs")
            except FileTooBig:
                if created_wd and not imgs:
                    cleanup(workdir)
                await message.answer(
                    step_card(emoji("error"), "حجم تصویر بیش از سقف مجاز است", ["◈ حداکثر حجم هر تصویر ورودی 20 MB است."]),
                    parse_mode="HTML",
                )
                return
            except Exception as exc:
                if created_wd and not imgs:
                    cleanup(workdir)
                await message.answer(format_error_reply(emoji("error"), "دریافت تصویر ناموفق بود", exc), parse_mode="HTML")
                return
            except BaseException:
                if created_wd and not imgs:
                    cleanup(workdir)
                raise
            imgs.append(str(src))
            await state.update_data(workdir=str(workdir), pdf_images=imgs)
        await message.answer(
            step_card(
                emoji("ok"),
                f"تصویر {len(imgs)} دریافت شد",
                ["◈ تصویر بعدی را بفرستید یا دکمه ساخت PDF را بزنید."],
            ),
            reply_markup=_done_pdf_inline_kb(len(imgs)),
            parse_mode="HTML",
        )
        return

    await run_job(message, uid, f"تبدیل به {html.escape(service.TARGETS[target])}", _receive_single, state, target)


async def _receive_single(job: Job, state: FSMContext, target: str) -> None:
    message, uid, workdir = job.message, job.user_id, job.workdir
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم فایل ورودی 20 MB است."]),
            parse_mode="HTML",
        )
        return
    except Exception as exc:
        await message.answer(format_error_reply(emoji("error"), "دریافت فایل ناموفق بود", exc), parse_mode="HTML")
        return

    # Pre-action summary & instant cancel on heavy files (>= 4MB)
    size_bytes = src.stat().st_size if src.exists() else 0
    if size_bytes >= HEAVY_CONFIRM_BYTES:
        job.stage(2)
        tok = register_pending_job(uid, {"target": target, "src": str(src), "workdir": str(workdir)})
        await cleanup_state_workdir(state)
        await state.update_data(workdir=str(workdir))
        await job.advance(3)
        await message.answer(
            step_card(
                "📋",
                "خلاصه عملیات تبدیل",
                [
                    f"◈ <b>فایل:</b> <code>{html.escape(src.name)}</code> ({ltr(human_size(size_bytes))})",
                    f"◉ <b>فرمت مقصد:</b> <b>{html.escape(service.TARGETS[target])}</b>",
                ],
                "شروع کنم یا لغو شود؟",
            ),
            reply_markup=pre_action_kb(tok, prefix="cvpj"),
            parse_mode="HTML",
        )
        job.retain_workdir()
        return

    await _run_single_conversion(job, target, src)


@router.callback_query(F.data.startswith("cvpj:"))
async def handle_converter_pending(call: CallbackQuery, state: FSMContext) -> None:
    _, action, tok = call.data.split(":", 2)
    uid = call.from_user.id if call.from_user else 0
    job = pop_pending_job(tok, uid)
    if not job:
        await call.answer("این عملیات قبلاً اجرا یا لغو شده است.")
        await safe_clear_markup(call)
        return
    workdir = Path(job["workdir"])
    if (await state.get_data()).get("workdir") != str(workdir) or not Path(job["src"]).is_file():
        cleanup(workdir)
        await call.answer("این فایل منقضی شده است. از آخرین درخواست استفاده کنید.", show_alert=True)
        await safe_clear_markup(call)
        return
    await state.update_data(workdir=None)
    if action == "no":
        await call.answer("عملیات لغو شد ❌")
        await safe_clear_markup(call)
        cleanup(workdir)
        if call.message:
            await call.message.answer(
                step_card("❌", "تبدیل فایل لغو شد", ["◈ فایل موقت پاک‌سازی شد."]),
                parse_mode="HTML",
            )
        return
    await call.answer("شروع تبدیل…")
    await safe_clear_markup(call)
    if call.message:
        await run_job(call.message, uid, "تبدیل فایل", _run_single_conversion,
                      job["target"], Path(job["src"]), stage=2, workdir=workdir)
    else:
        cleanup(workdir)


@router.message(ConvertSG.file, ~F.text.in_(MENU_TEXTS | {DONE_PDF, DONE_MERGE_PDF}))
async def invalid_file_input(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    target = data.get("target", "pdf")
    kb = None
    if target == "pdf" and data.get("pdf_images"):
        kb = _done_pdf_inline_kb(len(data["pdf_images"]))
    elif target == "pdf_merge" and len(data.get("merge_pdfs") or []) >= 2:
        kb = _done_merge_inline_kb(len(data["merge_pdfs"]))
    await message.answer(
        bidi_safe(f"{emoji('error')} لطفاً فایل ارسال کنید ({html.escape(service.target_hint(target))}). برای تغییر فرمت «بازگشت» را بزنید."),
        reply_markup=kb,
        parse_mode="HTML",
    )

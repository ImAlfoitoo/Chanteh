"""Converter handler: flat 32-format Target-First converter (3 balanced pages, pure format conversions + PDF merge)."""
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
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup
from PIL import UnidentifiedImageError

from core.config import ToolMissing
from core.emoji_helper import emoji
from core.handlers import cleanup_state_workdir, clear_state, register_back
from core.keyboards import BTN_BACK, BTN_PREV, MENU_TEXTS, TOOL_LABELS, grid, nav_row
from database import db
from modules.converter import service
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
from utils.tg_files import FileTooBig, MEDIA_FILTER, cleanup, human_size, new_workdir, save_incoming, send_path

log = logging.getLogger("chanteh.converter")
router = Router(name="converter")
LABEL = TOOL_LABELS["converter"]

DONE_PDF = "✅ ساخت PDF"
DONE_MERGE_PDF = "✅ ادغام PDFها"
PAGE_NEXT = "▶️ فرمت‌های بعدی"
PAGE_PREV = "◀️ فرمت‌های قبلی"
PAGE_BUTTONS = {PAGE_NEXT, PAGE_PREV}
PER_PAGE = 12
_PAGE_SIZES = (12, 10, 10)  # 3 even 2-column pages totaling 32 pure format-conversion targets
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
    """Build flat 2-column neutral ReplyKeyboard of individual target formats + pagination + colored Back/Home."""
    pages = total_pages()
    page = max(0, min(page, pages - 1))
    all_labels = list(service.LABEL_TO_TARGET)
    start, end = _page_slice(page)
    chunk = all_labels[start:end]
    rows: list[list[KeyboardButton]] = [[KeyboardButton(text=t) for t in chunk[i : i + 2]] for i in range(0, len(chunk), 2)]
    nav_page: list[KeyboardButton] = []
    if page > 0:
        nav_page.append(KeyboardButton(text=PAGE_PREV))
    if page < pages - 1:
        nav_page.append(KeyboardButton(text=PAGE_NEXT))
    if nav_page:
        rows.append(nav_page)
    rows.append(nav_row(include_prev=True))
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="فرمت خروجی را انتخاب یا تایپ کنید…",
    )


async def _show_targets(message: Message, state: FSMContext, page: int = 0) -> None:
    await cleanup_state_workdir(state)
    pages = total_pages()
    page = max(0, min(page, pages - 1))
    await state.update_data(pdf_images=[], merge_pdfs=[], workdir=None, page=page, target=None)
    await state.set_state(ConvertSG.target)
    await message.answer(
        tool_card(
            emoji("convert"),
            f"تبدیل فرمت / Converter (صفحه {page + 1} از {pages})",
            "تبدیل مستقیم فایل‌ها بین ۳۲ فرمت مختلف + ادغام چند PDF (پرمصرف‌ترین فرمت‌ها در صفحه اول قرار دارند).",
            [
                "اسناد و PDF: <code>PDF</code>، <code>ادغام PDF</code>، <code>DOCX</code>، <code>TXT</code>، <code>MD</code>، <code>HTML</code>، <code>RTF</code>، <code>XLSX</code>، <code>CSV</code>، <code>PPTX</code> + OCR فارسی/انگلیسی",
                "تصویر و استیکر: <code>PNG</code>، <code>JPG</code>، <code>WEBP</code>، <code>Sticker</code>، <code>BMP</code>، <code>TIFF</code>، <code>ICO</code>، <code>AVIF</code>، <code>SVG</code>",
                "صوت و ویدیو: <code>MP3</code>، <code>OGG</code>، <code>WAV</code>، <code>M4A</code>، <code>FLAC</code>، <code>AAC</code>، <code>OPUS</code>، <code>GIF</code>، <code>MP4</code>، <code>WEBM</code>، <code>MKV</code>، <code>MOV</code>، <code>AVI</code>",
            ],
            "ورودی ≤ ۲۰MB و خروجی ≤ ۵۰MB؛ برای کاهش حجم فایل‌ها از بخش «آرشیو و فشرده‌سازی ← کاهش حجم هوشمند» استفاده کنید.",
            "فرمت خروجی مورد نظر را انتخاب کنید (یا نام فرمت مثل <code>gif</code> یا <code>flac</code> را تایپ کنید):",
        ),
        reply_markup=targets_page_kb(page),
        parse_mode="HTML",
    )


async def _back_from_file(message: Message, state: FSMContext) -> None:
    page = int((await state.get_data()).get("page", 0))
    await _show_targets(message, state, page=page)


register_back(ConvertSG.file, _back_from_file)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_targets(message, state, page=0)


@router.message(ConvertSG.target, F.text.in_(PAGE_BUTTONS))
async def paginate_targets(message: Message, state: FSMContext) -> None:
    cur = int((await state.get_data()).get("page", 0))
    nxt = cur + 1 if message.text == PAGE_NEXT else cur - 1
    pages = total_pages()
    nxt = max(0, min(nxt, pages - 1))
    await state.update_data(page=nxt)
    await message.answer(
        f"{emoji('convert')}  <b>فرمت‌های تبدیل</b> — صفحه {nxt + 1} از {pages}\n\n▸ فرمت مقصد را انتخاب کنید:",
        reply_markup=targets_page_kb(nxt),
        parse_mode="HTML",
    )


async def _select_target(message: Message, state: FSMContext, target: str) -> None:
    await cleanup_state_workdir(state)
    await state.update_data(target=target, pdf_images=[], merge_pdfs=[], workdir=None)
    await state.set_state(ConvertSG.file)
    extra = ""
    kb = grid([])
    if target == "pdf":
        extra = f"\n💡 <b>نکته:</b> برای ساخت یک PDF از چند عکس، عکس‌ها را پشت‌سرهم بفرستید و سپس «{DONE_PDF}» را بزنید."
    elif target == "pdf_merge":
        extra = f"\n💡 <b>روش کار:</b> ۲ تا {service.MAX_MERGE_PDFS} فایل PDF را به ترتیب دلخواه بفرستید و در پایان «{DONE_MERGE_PDF}» را بزنید."
        kb = grid([DONE_MERGE_PDF])
    await message.answer(
        step_card(
            "✅",
            f"گزینه انتخابی: {html.escape(service.TARGETS[target])}",
            [
                f"◈ <b>ورودی‌های قابل قبول:</b> {service.target_hint(target)}",
                "",
                f"○ <b>محدودیت:</b> ورودی ≤ ۲۰MB، خروجی ≤ ۵۰MB (رسانه تا ۱۵ دقیقه).{extra}",
            ],
            "حالا فایل خود را ارسال کنید:",
        ),
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.message(ConvertSG.target, F.text.in_(set(service.LABEL_TO_TARGET)))
async def choose_target(message: Message, state: FSMContext) -> None:
    await _select_target(message, state, service.LABEL_TO_TARGET[message.text])


@router.message(ConvertSG.target, ~F.text.in_(MENU_TEXTS | PAGE_BUTTONS))
async def invalid_target(message: Message, state: FSMContext) -> None:
    typed = (message.text or "").strip().lower().lstrip(".")
    alias = {"jpeg": "jpg", "word": "docx", "tif": "tiff", "markdown": "md", "htm": "html"}.get(typed, typed)
    if alias in service.TARGETS:
        await _select_target(message, state, alias)
        return
    page = int((await state.get_data()).get("page", 0))
    await message.answer(
        f"{emoji('error')}  لطفاً یکی از فرمت‌های کیبورد را انتخاب کنید، نام فرمت را تایپ کنید (مثلاً <code>gif</code> یا <code>docx</code>) یا صفحه را عوض کنید.",
        reply_markup=targets_page_kb(page),
        parse_mode="HTML",
    )


@router.message(ConvertSG.file, F.text == DONE_PDF)
async def finish_images_pdf(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    async with _pdf_lock(uid):
        data = await state.get_data()
        imgs = [Path(p) for p in data.get("pdf_images", [])]
        wd_str = data.get("workdir")
        if not imgs or not wd_str:
            await message.answer(f"{emoji('error')} هنوز عکسی نفرستاده‌اید.", parse_mode="HTML")
            return
        await state.update_data(pdf_images=[], workdir=None)
    workdir = Path(wd_str)
    status = await message.answer(f"{emoji('wait')} در حال ساخت PDF از {len(imgs)} تصویر…", parse_mode="HTML")
    try:
        out = await run_limited(service.images_to_pdf, imgs, workdir / "out" / "chanteh_images.pdf", user_id=uid)
        fid, ftype = await send_path(message, out, display_name=out.name, caption=f"📄 PDF ساخته‌شده از {len(imgs)} تصویر ({human_size(out.stat().st_size)})")
        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
        await message.answer(
            "✨ اقدام پیشنهادی:",
            reply_markup=related_actions_kb([("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}")]),
        )
    except FileTooBig:
        await message.answer(f"{emoji('error')} حجم PDF خروجی از سقف ۵۰MB بیشتر است. تعداد عکس کمتری بفرستید.", parse_mode="HTML")
    except UnidentifiedImageError:
        await message.answer(f"{emoji('error')} یکی از فایل‌ها تصویر معتبر یا سالمی نیست.", parse_mode="HTML")
    except Exception as exc:
        log.warning("images_to_pdf failed: %s", exc)
        await message.answer(f"{emoji('error')} ساخت PDF ناموفق بود:\n<code>{html.escape(str(exc)[-200:])}</code>", parse_mode="HTML")
    finally:
        cleanup(workdir)
        await message.answer(
            step_card(
                "📄",
                "آماده تبدیل بعدی",
                ["◈ می‌توانید فایل یا عکس‌های جدید بفرستید یا «بازگشت» را بزنید."],
            ),
            reply_markup=grid([]),
            parse_mode="HTML",
        )
        await safe_delete(status)


@router.message(ConvertSG.file, F.text == DONE_MERGE_PDF)
async def finish_merge_pdfs(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    async with _pdf_lock(uid):
        data = await state.get_data()
        pdfs = [Path(p) for p in data.get("merge_pdfs", [])]
        wd_str = data.get("workdir")
        if len(pdfs) < 2 or not wd_str:
            await message.answer(
                f"{emoji('error')} برای ادغام حداقل ۲ فایل PDF لازم است (تا الان {len(pdfs)} فایل دریافت شده).",
                reply_markup=grid([DONE_MERGE_PDF]),
                parse_mode="HTML",
            )
            return
        await state.update_data(merge_pdfs=[], workdir=None)
    workdir = Path(wd_str)
    status = await message.answer(f"{emoji('wait')} در حال ادغام {len(pdfs)} فایل PDF…", parse_mode="HTML")
    t0 = time.perf_counter()
    try:
        out = await run_limited(service.merge_pdfs, pdfs, workdir / "out" / "merged.pdf", user_id=uid)
        elapsed = time.perf_counter() - t0
        fid, ftype = await send_path(
            message,
            out,
            display_name=out.name,
            caption=f"📚 {len(pdfs)} فایل PDF در یک سند ادغام شد | 📦 {human_size(out.stat().st_size)} | ⏱ {elapsed:.1f}s",
        )
        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
        await message.answer(
            "✨ اقدام پیشنهادی:",
            reply_markup=related_actions_kb([
                ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"),
                ("🗜 کاهش حجم فایل", "ctx:goto:archiver"),
            ]),
        )
    except FileTooBig:
        await message.answer(f"{emoji('error')} حجم PDF ادغام‌شده از سقف ۵۰MB بیشتر است.", parse_mode="HTML")
    except Exception as exc:
        log.warning("merge_pdfs failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ادغام فایل‌های PDF ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


async def _run_single_conversion(message: Message, target: str, src: Path, workdir: Path, uid: int) -> None:
    status = await message.answer(f"{emoji('wait')} در حال پردازش (<b>{html.escape(service.TARGETS[target])}</b>)…", parse_mode="HTML")
    t0 = time.perf_counter()
    try:
        total_p = 0
        if target in service.IMAGE_TARGETS and service.kind_of(src) == "pdf":
            try:
                total_p = await asyncio.to_thread(service.pdf_page_count, src)
            except Exception:
                total_p = 0
        orig_sz = src.stat().st_size if src.exists() else 0
        outs = await run_limited(service.convert, target, src, workdir / "out", user_id=uid)
        elapsed = time.perf_counter() - t0
        last_fid, last_ftype, last_name = "", "document", ""
        from utils import limit_bypass

        if len(outs) > limit_bypass.get_item_threshold():
            await limit_bypass.deliver_files_sequenced(
                message,
                outs,
                title=f"تبدیل به {target.upper()} ({len(outs)} فایل)",
                kind_fn=service.output_kind,
                caption_fn=lambda o, idx, tot: f"🔄 <b>{target.upper()}</b> ({idx}/{tot}) | 📦 {human_size(o.stat().st_size)}",
                delete_after_send=True,
            )
        else:
            for idx, o in enumerate(outs):
                out_sz = o.stat().st_size
                if len(outs) == 1:
                    cap = f"🔄 <b>{target.upper()}</b> | 📦 {human_size(out_sz)} | ⏱ {elapsed:.1f}s"
                else:
                    cap = f"🔄 <b>{target.upper()}</b> ({idx + 1}/{len(outs)}) | 📦 {human_size(out_sz)}"
                last_fid, last_ftype = await send_path(message, o, kind=service.output_kind(o), caption=cap)
                last_name = o.name
        if total_p > service.PDF_IMAGE_LIMIT:
            await message.answer(
                f"ℹ️ این PDF دارای {total_p} صفحه است؛ {service.PDF_IMAGE_LIMIT} صفحه‌ی اول تبدیل شد."
            )
        if last_fid and len(outs) == 1:
            ctx_tok = register_ctx_payload(uid, {"item_type": last_ftype, "file_id": last_fid, "file_name": last_name})
            next_btns = [("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}")]
            if target in service.VIDEO_TARGETS:
                next_btns.append(("🎞 تغییر کیفیت ویدیو", "ctx:goto:video_quality"))
            elif target == "pdf":
                next_btns.append(("🗜 آرشیو و کاهش حجم", "ctx:goto:archiver"))
            await message.answer("✨ اقدام پیشنهادی:", reply_markup=related_actions_kb(next_btns))
    except service.Unsupported:
        await message.answer(
            f"{emoji('error')} این نوع فایل به «{html.escape(service.TARGETS[target])}» قابل تبدیل نیست.\n"
            f"📥 ورودی مناسب: {service.target_hint(target)}",
            parse_mode="HTML",
        )
    except UnidentifiedImageError:
        await message.answer(f"{emoji('error')} فایل ارسال‌شده تصویر معتبر یا سالمی نیست.", parse_mode="HTML")
    except FileTooBig:
        await message.answer(f"{emoji('error')} حجم فایل بیشتر از حد مجاز تلگرام است (ورودی ≤ ۲۰MB، خروجی ≤ ۵۰MB).", parse_mode="HTML")
    except ToolMissing as exc:
        await message.answer(f"{emoji('error')} ابزار لازم نصب نیست: {exc}", parse_mode="HTML")
    except ValueError as exc:
        if "media_too_long" in str(exc):
            await message.answer(
                f"{emoji('error')} مدت فایل صوتی/ویدیویی بیش از سقف ۱۵ دقیقه است. فایل کوتاه‌تری ارسال کنید.",
                parse_mode="HTML",
            )
        elif "empty_file" in str(exc):
            await message.answer(f"{emoji('error')} فایل خروجی خالی بود و قابل ارسال نیست.", parse_mode="HTML")
        else:
            await message.answer(f"{emoji('error')} تبدیل ناموفق بود:\n<code>{html.escape(str(exc)[-250:])}</code>", parse_mode="HTML")
    except Exception as exc:
        log.warning("convert failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "تبدیل ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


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
                    f"{emoji('error')} حداکثر {service.MAX_MERGE_PDFS} فایل PDF قابل ادغام است. «{DONE_MERGE_PDF}» را بزنید.",
                    reply_markup=grid([DONE_MERGE_PDF]),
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
                await message.answer(f"{emoji('error')} حداکثر حجم هر PDF ورودی ۲۰MB است.", parse_mode="HTML")
                return
            pdfs.append(str(src))
            await state.update_data(workdir=str(workdir), merge_pdfs=pdfs)
        next_hint = "فایل PDF دوم را بفرستید." if len(pdfs) < 2 else f"PDF بعدی را بفرستید یا «{DONE_MERGE_PDF}» را بزنید."
        await message.answer(
            f"{emoji('ok')} فایل PDF شماره {len(pdfs)} دریافت شد: <code>{html.escape(src.name)}</code>\n{next_hint}",
            reply_markup=grid([DONE_MERGE_PDF]),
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
                    f"{emoji('error')} حداکثر {MAX_PDF_IMAGES} تصویر در یک PDF مجاز است. «{DONE_PDF}» را بزنید.",
                    reply_markup=grid([DONE_PDF]), parse_mode="HTML",
                )
                return
            created_wd = not bool(fresh.get("workdir"))
            workdir = Path(fresh["workdir"]) if fresh.get("workdir") else new_workdir(uid)
            try:
                src = await save_incoming(message.bot, message, workdir / "imgs")
            except FileTooBig:
                if created_wd and not imgs:
                    cleanup(workdir)
                await message.answer(f"{emoji('error')} حداکثر حجم هر تصویر ورودی ۲۰MB است.", parse_mode="HTML")
                return
            imgs.append(str(src))
            await state.update_data(workdir=str(workdir), pdf_images=imgs)
        await message.answer(
            f"{emoji('ok')} تصویر {len(imgs)} دریافت شد. تصویر بعدی را بفرستید یا «{DONE_PDF}» را بزنید.",
            reply_markup=grid([DONE_PDF]), parse_mode="HTML",
        )
        return

    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
    except FileTooBig:
        cleanup(workdir)
        await message.answer(f"{emoji('error')} حجم فایل بیشتر از حد مجاز تلگرام است (ورودی ≤ ۲۰MB).", parse_mode="HTML")
        return
    except Exception as exc:
        cleanup(workdir)
        await message.answer(format_error_reply(emoji("error"), "دریافت فایل ناموفق بود", exc), parse_mode="HTML")
        return

    # Pre-action summary & instant cancel on heavy files (>= 4MB)
    size_bytes = src.stat().st_size if src.exists() else 0
    if size_bytes >= HEAVY_CONFIRM_BYTES:
        tok = register_pending_job(uid, {"target": target, "src": str(src), "workdir": str(workdir)})
        await state.update_data(workdir=str(workdir))
        await message.answer(
            f"📋 <b>خلاصه عملیات:</b> تبدیل <code>{html.escape(src.name)}</code> ({human_size(size_bytes)}) ← <b>{html.escape(service.TARGETS[target])}</b>\n"
            "شروع کنم یا لغو شود؟",
            reply_markup=pre_action_kb(tok, prefix="cvpj"),
            parse_mode="HTML",
        )
        return

    await _run_single_conversion(message, target, src, workdir, uid)


@router.callback_query(F.data.startswith("cvpj:"))
async def handle_converter_pending(call: CallbackQuery, state: FSMContext) -> None:
    _, action, tok = call.data.split(":", 2)
    uid = call.from_user.id if call.from_user else 0
    job = pop_pending_job(tok, uid)
    await safe_clear_markup(call)
    if not job:
        await call.answer("این عملیات قبلاً اجرا یا لغو شده است.")
        return
    workdir = Path(job["workdir"])
    if action == "no":
        cleanup(workdir)
        await state.update_data(workdir=None)
        await call.answer("عملیات لغو شد ❌")
        await call.message.answer("❌ تبدیل فایل لغو شد و فایل موقت پاک گردید.")
        return
    await call.answer("شروع تبدیل…")
    await state.update_data(workdir=None)
    await _run_single_conversion(call.message, job["target"], Path(job["src"]), workdir, uid)


@router.message(ConvertSG.file, ~F.text.in_(MENU_TEXTS | {DONE_PDF, DONE_MERGE_PDF}))
async def invalid_file_input(message: Message, state: FSMContext) -> None:
    target = (await state.get_data()).get("target", "pdf")
    await message.answer(
        f"{emoji('error')} لطفاً فایل ارسال کنید ({service.target_hint(target)}). برای تغییر فرمت «بازگشت» را بزنید.",
        parse_mode="HTML",
    )

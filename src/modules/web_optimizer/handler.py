"""Dedicated Web & Site Optimization handler (Core Web Vitals): clean Inline controls, batch bundle & speed metrics."""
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
from core.keyboards import MENU_TEXTS, grid
from modules.web_optimizer import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    glass_box,
    ltr,
    output_actions_kb,
    register_ctx_payload,
    safe_copy_btn,
    step_card,
    tool_card,
)
from utils.job_queue import progress
from utils.queue_manager import run_limited
from utils.tg_files import FileTooBig, MEDIA_FILTER, cleanup, human_size, new_workdir, save_incoming, send_path

log = logging.getLogger("chanteh.web_optimizer")
router = Router(name="web_optimizer")
MAX_BATCH_FILES = 20
_BATCH_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}


def _batch_lock(uid: int) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), int(uid))
    lock = _BATCH_LOCKS.get(key)
    if lock is None:
        if len(_BATCH_LOCKS) > 2000:
            for stale_k in [k for k, l in _BATCH_LOCKS.items() if not l.locked()]:
                _BATCH_LOCKS.pop(stale_k, None)
        lock = asyncio.Lock()
        _BATCH_LOCKS[key] = lock
    return lock


class WebOptSG(StatesGroup):
    ready = State()


def _controls_kb(preset: str, max_width: int, batch_mode: bool, batch_count: int = 0) -> InlineKeyboardMarkup:
    """100% neutral Inline dashboard (strict color rule: NO style on any inline button)."""
    def _mark(label: str, active: bool) -> str:
        return f"✓ {label}" if active else label

    row_fmt1 = [
        InlineKeyboardButton(text=_mark("⚡ WebP", preset == "webp"), callback_data="wo:fmt:webp"),
        InlineKeyboardButton(text=_mark("🚀 AVIF", preset == "avif"), callback_data="wo:fmt:avif"),
    ]
    row_fmt2 = [
        InlineKeyboardButton(text=_mark("🖼 JPEG", preset == "jpeg"), callback_data="wo:fmt:jpeg"),
        InlineKeyboardButton(text=_mark("🎨 PNG", preset == "png"), callback_data="wo:fmt:png"),
    ]
    row_w1 = [
        InlineKeyboardButton(text=_mark("🖥 1920px", max_width == 1920), callback_data="wo:w:1920"),
        InlineKeyboardButton(text=_mark("💻 1280px", max_width == 1280), callback_data="wo:w:1280"),
        InlineKeyboardButton(text=_mark("📱 768px", max_width == 768), callback_data="wo:w:768"),
    ]
    row_w2 = [
        InlineKeyboardButton(text=_mark("🪪 400px", max_width == 400), callback_data="wo:w:400"),
        InlineKeyboardButton(text=_mark("📐 ابعاد اصلی", max_width == 0), callback_data="wo:w:0"),
    ]
    row_batch = [
        InlineKeyboardButton(
            text=f"📦 حالت دسته‌ای: {'روشن' if batch_mode else 'خاموش'}",
            callback_data="wo:batch:toggle",
        ),
    ]
    rows = [row_fmt1, row_fmt2, row_w1, row_w2, row_batch]
    if batch_mode and batch_count > 0:
        rows.append([
            InlineKeyboardButton(
                text=f"✅ ساخت بسته وب ({batch_count} فایل)",
                callback_data="wo:batch:run",
            ),
            InlineKeyboardButton(text="🗑 پاک کردن صف", callback_data="wo:batch:clear"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _result_kb(uid: int, file_id: str, file_type: str, file_name: str, html_snippet: str = "") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    snip_btn = safe_copy_btn("📋 کپی کد HTML بهینه (Lazy)", html_snippet, allow_truncate=False)
    if snip_btn:
        rows.append([snip_btn])
    ctx_tok = None
    if file_id:
        ctx_tok = register_ctx_payload(uid, {"item_type": file_type, "file_id": file_id, "file_name": file_name})
    rows.extend(output_actions_kb(file_type, file_name, source="web_optimizer", token=ctx_tok).inline_keyboard)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _dashboard_text(preset: str, max_width: int, batch_mode: bool, batch_count: int = 0) -> str:
    return tool_card(
        "🌐",
        "بهینه‌سازی وب و سایت",
        "حجم عکس و فایل‌های سایت را کمتر کنید تا صفحه سریع‌تر باز شود؛ تنظیمات پیش‌فرض برای شروع آماده‌اند.",
        [
            "<b>تصاویر سبک‌تر:</b> تبدیل تکی یا دسته‌ای به WebP، AVIF، JPEG یا PNG مناسب سایت",
            "<b>فایل‌های سایت و رسانه:</b> سبک‌سازی HTML، CSS، JS، SVG، JSON، PDF و ویدیو با گزارش سرعت بارگذاری",
        ],
        "سقف هر فایل ورودی ۲۰MB (حالت دسته‌ای تا ۲۰ فایل در یک بسته ZIP همراه با تگ‌های HTML؛ بسته‌های بزرگ‌تر از ۴۹MB تا ۵۰۰MB خودکار بخش‌بندی می‌شوند).",
        "در صورت نیاز، ابتدا اندازه و نوع خروجی را انتخاب کنید.",
        send_now="یک عکس یا فایل سایت را بفرستید",
        example="عکس <code>PNG / JPG</code> یا فایل <code>style.css</code> / <code>app.js</code>",
        output="نسخه کم‌حجم‌تر فایل به‌همراه مقایسه حجم قبلی و جدید",
    )


async def _back_to_archiver(message: Message, state: FSMContext) -> None:
    from modules.archiver import handler as arch_h

    await cleanup_state_workdir(state)
    await arch_h.open_tool(message, state)


register_back(WebOptSG.ready, _back_to_archiver)


def _settings_card_text(preset: str, max_width: int, batch_mode: bool, batch_count: int = 0) -> str:
    fmt_name = service.FMT_LABELS.get(preset, service.FMT_LABELS["webp"])
    w_name = service.WIDTH_PRESETS.get(max_width, "1920px")
    mode_txt = f"دسته‌ای ({batch_count} فایل در صف)" if batch_mode else "تکی (پردازش فوری)"
    return step_card(
        "⚙️",
        "تنظیمات بهینه‌سازی وب",
        [
            f"◈ <b>فرمت خروجی تصویر:</b> <code>{html.escape(fmt_name)}</code>",
            f"◉ <b>حداکثر عرض تصویر:</b> <code>{html.escape(w_name)}</code> | <b>حالت:</b> {mode_txt}",
        ],
        "با همین تنظیمات عکس یا فایل سایت را بفرستید یا ابتدا تنظیمات را تغییر دهید.",
    )


async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(WebOptSG.ready)
    await state.update_data(wo_preset="webp", wo_width=1920, wo_batch=False, wo_files=[], workdir=None)
    # Message 1: Main glass tool_card sets Back/Home-only Reply keyboard
    await message.answer(
        _dashboard_text("webp", 1920, False, 0),
        reply_markup=grid([], placeholder="عکس یا فایل وب (HTML/CSS/JS/SVG/PDF/MP4) بفرستید…"),
        parse_mode="HTML",
    )
    # Message 2: Live-editable neutral Inline settings dashboard
    await message.answer(
        _settings_card_text("webp", 1920, False, 0),
        reply_markup=_controls_kb("webp", 1920, False, 0),
        parse_mode="HTML",
    )


async def _refresh_dashboard(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    preset = data.get("wo_preset") or "webp"
    max_w = int(data.get("wo_width", 1920))
    batch = bool(data.get("wo_batch", False))
    count = len(data.get("wo_files") or [])
    if call.message:
        try:
            await call.message.edit_text(
                _settings_card_text(preset, max_w, batch, count),
                reply_markup=_controls_kb(preset, max_w, batch, count),
                parse_mode="HTML",
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("wo:fmt:"))
async def cb_set_format(call: CallbackQuery, state: FSMContext) -> None:
    fmt = call.data.split(":", 2)[2]
    if fmt not in service.FMT_LABELS:
        await call.answer("فرمت نامعتبر است.")
        return
    await state.set_state(WebOptSG.ready)
    await state.update_data(wo_preset=fmt)
    await call.answer(f"فرمت خروجی روی {fmt.upper()} تنظیم شد ✅")
    await _refresh_dashboard(call, state)


@router.callback_query(F.data.startswith("wo:w:"))
async def cb_set_width(call: CallbackQuery, state: FSMContext) -> None:
    try:
        max_w = int(call.data.split(":", 2)[2])
    except ValueError:
        await call.answer("مقدار نامعتبر است.")
        return
    if max_w not in service.WIDTH_PRESETS:
        max_w = 1920
    await state.set_state(WebOptSG.ready)
    await state.update_data(wo_width=max_w)
    await call.answer(f"حداکثر عرض تصویر: {service.WIDTH_PRESETS[max_w]} ✅")
    await _refresh_dashboard(call, state)


@router.callback_query(F.data == "wo:batch:toggle")
async def cb_toggle_batch(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    async with _batch_lock(uid):
        data = await state.get_data()
        new_mode = not bool(data.get("wo_batch", False))
        if not new_mode:
            await cleanup_state_workdir(state)
            await state.update_data(wo_batch=False, wo_files=[], workdir=None)
        else:
            await state.update_data(wo_batch=True)
        await state.set_state(WebOptSG.ready)
    await call.answer("حالت دسته‌ای روشن شد 📦" if new_mode else "حالت پردازش تکی فوری فعال شد ⚡")
    await _refresh_dashboard(call, state)


@router.callback_query(F.data == "wo:batch:clear")
async def cb_clear_batch(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    async with _batch_lock(uid):
        await cleanup_state_workdir(state)
        await state.update_data(wo_files=[], workdir=None)
    await call.answer("صف فایل‌ها پاک شد 🗑")
    await _refresh_dashboard(call, state)


@router.callback_query(F.data == "wo:batch:run")
async def cb_run_batch(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    async with _batch_lock(uid):
        data = await state.get_data()
        files = [Path(p) for p in data.get("wo_files") or [] if Path(p).exists()]
        wd_str = data.get("workdir")
        preset = data.get("wo_preset") or "webp"
        max_w = int(data.get("wo_width", 1920))
        if not files or not wd_str:
            await call.answer("هنوز فایلی در صف نیست.", show_alert=True)
            return
        await state.update_data(wo_files=[], workdir=None)
    await call.answer("شروع بهینه‌سازی دسته‌ای وب…")
    workdir = Path(wd_str)
    if not call.message:
        cleanup(workdir)
        return
    try:
        async with progress(call.message, uid, f"بهینه‌سازی {len(files)} فایل برای وب") as status:
            await _run_batch(call, uid, status, files, workdir, preset, max_w)
    finally:
        cleanup(workdir)
        await _refresh_dashboard(call, state)


async def _run_batch(call, uid, status, files, workdir, preset, max_w):
    try:
        bundle, results, metrics = await run_limited(
            service.optimize_batch,
            files,
            workdir / "out",
            preset=preset,
            max_width=max_w,
            user_id=uid,
            status_msg=status,
        )
        orig_sz = int(metrics["orig_bytes"])
        new_sz = int(metrics["new_bytes"])
        pct = float(metrics["saved_pct"])
        cap = step_card(
            "🌐",
            f"بسته بهینه‌سازی وب ({len(results)} فایل)",
            [f"◉ {ltr(human_size(orig_sz))} ← {ltr(human_size(new_sz))} ({pct:.1f}% کاهش حجم)"],
        )
        await status.advance(3)
        fid, ftype = await send_path(call.message, bundle, display_name=bundle.name, caption=cap, kind="document")
        summary_lines = [
            f"📦 <b>مجموع حجم:</b> {ltr(human_size(orig_sz))} ← {ltr(human_size(new_sz))} (<b>{pct:.1f}%</b> صرفه‌جویی)",
            f"⚡ <b>سرعت لود 4G:</b> {ltr(service.format_ms(int(metrics['load_4g_before_ms'])))} ← {ltr(service.format_ms(int(metrics['load_4g_after_ms'])))}",
            f"📶 <b>سرعت لود 3G:</b> {ltr(service.format_ms(int(metrics['load_3g_before_ms'])))} ← {ltr(service.format_ms(int(metrics['load_3g_after_ms'])))}" + (f" ({metrics['speedup_x']}x سریع‌تر)" if float(metrics['speedup_x']) > 1.0 else ""),
            "📄 فایل <code>img_snippets.html</code> با تگ‌های آماده <code>&lt;img loading=\"lazy\"&gt;</code> داخل بسته قرار دارد.",
        ]
        await call.message.answer(
            step_card(
                "✨",
                "گزارش سرعت و کیفیت وب (پردازش دسته‌ای)",
                summary_lines,
                "برای ساخت لینک اشتراکی بسته یا بازگشت به آرشیو از دکمه‌های زیر استفاده کنید:" if fid else "",
            ),
            reply_markup=_result_kb(uid, fid, ftype, bundle.name),
            parse_mode="HTML",
        )
    except FileTooBig:
        await call.message.answer(
            step_card(emoji("error"), "حجم بسته نهایی بیش از سقف مجاز است", ["◈ تعداد فایل‌ها را کمتر کنید یا عرض تصویر را کاهش دهید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("web_optimizer batch failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "بهینه‌سازی دسته‌ای ناموفق بود", exc), parse_mode="HTML")


@router.message(WebOptSG.ready, MEDIA_FILTER)
async def handle_asset(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    data = await state.get_data()
    preset = data.get("wo_preset") or "webp"
    max_w = int(data.get("wo_width", 1920))
    batch_mode = bool(data.get("wo_batch", False))

    if batch_mode:
        async with _batch_lock(uid):
            fresh = await state.get_data()
            existing = list(fresh.get("wo_files") or [])
            if len(existing) >= MAX_BATCH_FILES:
                await message.answer(
                    f"{emoji('error')} سقف صف دسته‌ای ({MAX_BATCH_FILES} فایل) پر شده است. دکمه «✅ ساخت بسته وب» را بزنید.",
                    reply_markup=_controls_kb(preset, max_w, True, len(existing)),
                    parse_mode="HTML",
                )
                return
            created_wd = not bool(fresh.get("workdir"))
            workdir = Path(fresh["workdir"]) if fresh.get("workdir") else new_workdir(uid)
            try:
                src = await save_incoming(message.bot, message, workdir / "in")
            except FileTooBig:
                if created_wd and not existing:
                    cleanup(workdir)
                await message.answer(
                    step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم هر فایل ورودی 20 MB است."]),
                    parse_mode="HTML",
                )
                return
            except Exception as exc:
                if created_wd and not existing:
                    cleanup(workdir)
                await message.answer(format_error_reply(emoji("error"), "دریافت فایل ناموفق بود", exc), parse_mode="HTML")
                return
            except BaseException:
                if created_wd and not existing:
                    cleanup(workdir)
                raise
            files = existing + [str(src)]
            await state.update_data(workdir=str(workdir), wo_files=files)
        total_sz = sum(Path(f).stat().st_size for f in files if Path(f).exists())
        await message.answer(
            step_card(
                "📦",
                f"فایل {len(files)} به صف وب اضافه شد",
                [
                    f"◈ <b>فایل:</b> <code>{html.escape(src.name)}</code>",
                    f"◉ <b>مجموع صف:</b> {len(files)} فایل ({human_size(total_sz)})",
                ],
                "فایل بعدی را بفرستید یا دکمه پردازش بسته را بزنید:",
            ),
            reply_markup=_controls_kb(preset, max_w, True, len(files)),
            parse_mode="HTML",
        )
        return

    # Single-asset instant optimization
    async with progress(message, uid, "بهینه‌سازی فایل برای وب") as status:
        await _run_single(message, uid, status, preset, max_w)


async def _run_single(message, uid, status, preset, max_w):
    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
        res = await run_limited(
            service.optimize_single,
            src,
            workdir / "out",
            preset=preset,
            max_width=max_w,
            user_id=uid,
            status_msg=status,
        )
        delta_txt = (
            f"<b>{res.saved_pct:.1f}%</b> کاهش ({human_size(res.saved_bytes)} صرفه‌جویی)"
            if res.saved_bytes > 0
            else "حجم فایل کمتر نشد"
        )
        cap = step_card(
            "🌐",
            f"بهینه‌سازی وب ({res.effective_format.upper()})",
            [f"◉ {ltr(human_size(res.orig_bytes))} ← {ltr(human_size(res.new_bytes))}  |  {delta_txt}"],
        )
        await status.advance(3)
        fid, ftype = await send_path(message, res.out_path, display_name=res.out_path.name, caption=cap, kind="document")

        report_lines = [
            f"⚡ <b>عملیات:</b> {html.escape(res.note)}",
            f"📦 <b>حجم فایل:</b> {ltr(human_size(res.orig_bytes))} ← {ltr(human_size(res.new_bytes))} ({delta_txt})",
        ]
        if res.orig_dims and res.new_dims:
            dims_txt = (
                f"{ltr(f'{res.orig_dims[0]}×{res.orig_dims[1]}')} ← {ltr(f'{res.new_dims[0]}×{res.new_dims[1]} px')}"
                if res.orig_dims != res.new_dims
                else ltr(f"{res.new_dims[0]}×{res.new_dims[1]} px")
            )
            report_lines.append(f"📐 <b>ابعاد تصویر:</b> {dims_txt}")
        report_lines.append(
            f"🚀 <b>سرعت لود 4G:</b> {ltr(service.format_ms(res.load_4g_before_ms))} ← {ltr(service.format_ms(res.load_4g_after_ms))}"
        )
        report_lines.append(
            f"📶 <b>سرعت لود 3G:</b> {ltr(service.format_ms(res.load_3g_before_ms))} ← {ltr(service.format_ms(res.load_3g_after_ms))}" + (f" ({res.speedup_x}x سریع‌تر)" if res.speedup_x > 1.0 else "")
        )
        if res.html_snippet:
            report_lines.append(f"🧩 <b>کد آماده:</b> <code>{html.escape(res.html_snippet)}</code>")

        await message.answer(
            step_card(
                "✨",
                "گزارش سرعت و کیفیت وب",
                report_lines,
                "برای ساخت لینک اشتراکی یا کپی کد آماده از دکمه‌های زیر استفاده کنید:" if (fid or res.html_snippet) else "",
            ),
            reply_markup=_result_kb(uid, fid, ftype, res.out_path.name, res.html_snippet),
            parse_mode="HTML",
        )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم فایل ورودی 20 MB است."]),
            parse_mode="HTML",
        )
    except ToolMissing as exc:
        await message.answer(
            step_card(emoji("error"), "کاهش حجم فعلاً آماده نیست", ["کمی بعد فایل را دوباره بفرستید یا از بخش «کاهش حجم و فایل فشرده» استفاده کنید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("web_optimizer single failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "بهینه‌سازی وب ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.message(WebOptSG.ready, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def invalid_web_input(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await message.answer(
        f"{emoji('error')} لطفاً عکس یا فایل وب (<code>HTML / CSS / JS / SVG / JSON / PDF / MP4</code>) ارسال کنید.",
        reply_markup=_controls_kb(
            data.get("wo_preset") or "webp",
            int(data.get("wo_width", 1920)),
            bool(data.get("wo_batch", False)),
            len(data.get("wo_files") or []),
        ),
        parse_mode="HTML",
    )

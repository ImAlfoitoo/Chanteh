"""File Fetcher sub-agent: zero-friction direct URL / cloud / repo / app search + ClamAV + Limit Bypass delivery.

UX contract:
* Smart Button Separation: Reply keyboard carries ONLY navigation (Back blue / Home red).
* Contextual controls (OS filter for app/release pages, ClamAV virus scan toggle, AB Download Manager,
  search results, and download confirmation) live cleanly as neutral Inline buttons inside messages.
* Large files (>49 MB up to 500 MB) and multi-part plans (>5 files) stream cleanly via `limit_bypass`.
"""
from __future__ import annotations

import asyncio
import html
import inspect
import logging
import time
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.emoji_helper import emoji
from core.handlers import clear_state
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from modules.file_fetcher import catalog, service
from utils import clam
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    friendly_error as _ui_friendly_error,
    glass_box,
    register_ctx_payload,
    related_actions_kb,
    safe_clear_markup,
    safe_delete,
    safe_edit_text,
    step_card,
    tool_card,
)
from utils.http import is_public_http_url
from utils.queue_manager import run_limited
from utils.tg_files import (
    MEDIA_FILTER,
    FileTooBig,
    cleanup,
    human_size,
    new_workdir,
    save_incoming,
    send_path,
    with_signature,
)

log = logging.getLogger("chanteh.file_fetcher")
router = Router(name="file_fetcher")
LABEL = TOOL_LABELS["file_fetcher"]

SCAN_OFF = "🛡 ویروس‌یابی هوشمند: خاموش"
SCAN_ON = "🛡 ویروس‌یابی هوشمند: روشن ✅"
BTN_ABDM = "⚡ AB Download Manager (رایگان)"
ABDM_URL = "https://github.com/amir1376/ab-download-manager"

_OS_ICONS: dict[str, str] = {
    "windows": "💻 Windows",
    "android": "🤖 Android",
    "ios": "🍎 iOS",
    "linux": "🐧 Linux",
    "macos": "🍏 macOS",
}


class FetchSG(StatesGroup):
    input = State()


# ---------- Neutral Inline Keyboards (Strict Color Rule: style=None everywhere) ----------


def hub_inline_kb(os_key: str = "windows", scan: bool = False) -> InlineKeyboardMarkup:
    """Contextual inline dashboard inside the File Fetcher card (all buttons neutral)."""
    os_keys = list(service.OS_LABELS)
    os_rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(os_keys), 2):
        row: list[InlineKeyboardButton] = []
        for k in os_keys[i : i + 2]:
            base = _OS_ICONS.get(k, service.OS_LABELS[k])
            mark = "✓ " if k == os_key else ""
            row.append(InlineKeyboardButton(text=f"{mark}{base}", callback_data=f"ff:os:{k}"))
        os_rows.append(row)

    os_rows.append([InlineKeyboardButton(text=SCAN_ON if scan else SCAN_OFF, callback_data="ff:scan")])
    os_rows.append([InlineKeyboardButton(text=BTN_ABDM, callback_data="ff:abdm")])
    return InlineKeyboardMarkup(inline_keyboard=os_rows)


def abdm_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 دریافت مستقیم آخرین نسخه در چنته", callback_data="ff:abdm_dl")],
            [InlineKeyboardButton(text="🌐 مشاهده مخزن رسمی GitHub", url=ABDM_URL)],
            [InlineKeyboardButton(text="↩️ بازگشت به دریافت فایل", callback_data="ff:home")],
        ]
    )


def _confirm_kb(extra: list[list[InlineKeyboardButton]] | None = None) -> InlineKeyboardMarkup:
    rows = list(extra or [])
    rows.append(
        [
            InlineKeyboardButton(text="✅ دانلود و ارسال", callback_data="ff:go"),
            InlineKeyboardButton(text="❌ انصراف", callback_data="ff:no"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Card Builders ----------


def _hub_card_text(os_key: str = "windows", scan: bool = False) -> str:
    return tool_card(
        emoji("file"),
        "دریافت فایل از اینترنت",
        "فایل یک لینک اینترنتی را بگیرید یا برنامه و بازی رایگان را با نام، نسخه و سیستم‌عامل دقیق پیدا کنید.",
        [
            "<b>پیدا کردن فایل نصب:</b> نام و نسخه را بنویسید؛ فقط فایل‌های قابل دریافت از سازنده یا مخزن عمومی پیشنهاد می‌شوند.",
            "<b>فایل‌های حجیم (تا 500 MB):</b> فایل‌های بزرگ‌تر از 49 MB به‌صورت خودکار بخش‌بندی و با تایمر حذف خودکار ارسال می‌شوند",
            "<b>ویروس‌یابی هوشمند:</b> بررسی خودکار فایل‌های دریافتی یا فایل ارسالی شما از طریق پنل شیشه‌ای زیر",
        ],
        "برنامه‌ها و بازی‌های پولی یا نیازمند ورود قابل دریافت نیستند. نسخهٔ درخواستی بدون اجازه عوض نمی‌شود؛ اگر پیدا نشد، اعلام می‌کنیم. فایل ارسالی برای بررسی ویروس حداکثر ۲۰ مگابایت است.",
        "لینک دانلود (تک یا چندپارتی) یا نام برنامه مورد نظر را بفرستید:",
        breadcrumb="🏠 منو › 🧰 ابزارها › 📦 دریافت فایل",
        send_now="لینک دانلود یا نام برنامه را بفرستید؛ برای بررسی ویروس، خود فایل را ارسال کنید",
        example="<code>VLC 3.0.21 Windows x64</code> یا <code>Termux 0.118.0 Android</code>",
        output="نام، نسخه، سیستم‌عامل و حجم دقیق؛ سپس فایل تا ۵۰۰ مگابایت یا لینک مستقیم برای فایل بزرگ‌تر. فایل نصب پیش از ارسال ویروس‌یابی می‌شود.",
    )


async def _show_hub(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    os_key = data.get("os") or "windows"
    scan = bool(data.get("scan", False))
    await state.update_data(os=os_key, scan=scan)
    await state.set_state(FetchSG.input)
    # Reply keyboard holds ONLY navigation (Back / Home)
    await message.answer(
        _hub_card_text(os_key, scan),
        reply_markup=grid([], placeholder="لینک فایل یا نام برنامه را ارسال کنید…"),
        parse_mode="HTML",
    )
    await message.answer(
        step_card(
            "⚙️",
            "تنظیمات سریع دریافت فایل",
            [
                f"◈ سیستم‌عامل فعال: <b>{service.OS_LABELS.get(os_key, 'Windows')}</b>",
                f"◉ ویروس‌یابی هوشمند: <b>{'روشن' if scan else 'خاموش'}</b>",
                "○ برای لینک مستقیم (PDF، ZIP، ویدیو و…) نیازی به تغییر سیستم‌عامل نیست.",
            ],
        ),
        reply_markup=hub_inline_kb(os_key, scan),
        parse_mode="HTML",
    )


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.update_data(os="windows", scan=False)
    await _show_hub(message, state)


# ---------- Inline Dashboard Callbacks ----------


@router.callback_query(F.data == "ff:home")
async def cb_hub_home(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    data = await state.get_data()
    os_key = data.get("os") or "windows"
    scan = bool(data.get("scan", False))
    if call.message:
        await safe_edit_text(
            call.message,
            step_card(
                "⚙️",
                "تنظیمات سریع دریافت فایل",
                [
                    f"◈ سیستم‌عامل فعال: <b>{service.OS_LABELS.get(os_key, 'Windows')}</b>",
                    f"◉ ویروس‌یابی هوشمند: <b>{'روشن' if scan else 'خاموش'}</b>",
                ],
                "لینک فایل یا نام برنامه را در چت ارسال کنید:",
            ),
            reply_markup=hub_inline_kb(os_key, scan),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("ff:os:"))
async def cb_pick_os(call: CallbackQuery, state: FSMContext) -> None:
    os_key = call.data.split(":", 2)[2]
    if os_key not in service.OS_LABELS:
        await call.answer("سیستم‌عامل نامعتبر است.", show_alert=True)
        return
    await state.update_data(os=os_key)
    scan = bool((await state.get_data()).get("scan", False))
    await call.answer(f"سیستم‌عامل روی {service.OS_LABELS[os_key]} تنظیم شد ✅")
    if call.message:
        await safe_edit_text(
            call.message,
            step_card(
                "⚙️",
                "تنظیمات سریع دریافت فایل",
                [
                    f"◈ سیستم‌عامل فعال: <b>{service.OS_LABELS[os_key]}</b>",
                    f"◉ ویروس‌یابی هوشمند: <b>{'روشن' if scan else 'خاموش'}</b>",
                ],
                "حالا لینک دانلود یا نام برنامه را بفرستید:",
            ),
            reply_markup=hub_inline_kb(os_key, scan),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "ff:scan")
async def cb_toggle_scan(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    scan = not bool(data.get("scan", False))
    os_key = data.get("os") or "windows"
    await state.update_data(scan=scan)
    await call.answer("ویروس‌یابی فعال شد ✅" if scan else "ویروس‌یابی غیرفعال شد")
    if call.message:
        await safe_edit_text(
            call.message,
            step_card(
                "⚙️",
                "تنظیمات سریع دریافت فایل",
                [
                    f"◈ سیستم‌عامل فعال: <b>{service.OS_LABELS.get(os_key, 'Windows')}</b>",
                    f"◉ ویروس‌یابی هوشمند: <b>{'روشن (فایل‌های دریافتی و ارسالی بررسی می‌شوند)' if scan else 'خاموش'}</b>",
                ],
                "لینک فایل، نام برنامه یا فایل مورد نظر برای اسکن را بفرستید:",
            ),
            reply_markup=hub_inline_kb(os_key, scan),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "ff:abdm")
async def cb_open_abdm(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            step_card(
                "⚡",
                "AB Download Manager (رایگان و متن‌باز)",
                [
                    "◈ دانلود منیجر سریع و مدرن (جایگزین رایگان IDM) برای مدیریت و افزایش سرعت دانلود فایل‌های حجیم و چندپارتی.",
                    "◉ پشتیبانی از دانلود چندرشته‌ای، صف دانلود، افزونه مرورگر و نسخه‌های رسمی <b>Windows</b> و <b>Linux</b>.",
                    f'🔗 مخزن رسمی: <a href="{ABDM_URL}">amir1376/ab-download-manager</a>',
                ],
                "می‌توانید آخرین نسخه را مستقیم همین‌جا دریافت کنید یا صفحه رسمی را باز کنید:",
            ),
            reply_markup=abdm_inline_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "ff:abdm_dl")
async def fetch_abdm_latest(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("در حال بررسی آخرین نسخه AB Download Manager…")
    if not call.message:
        return
    os_key = (await state.get_data()).get("os") or "windows"
    if os_key not in ("windows", "linux"):
        await call.message.answer("این برنامه برای سیستم‌عامل انتخابی شما در این مسیر فایل ندارد. Windows یا Linux را از تنظیمات انتخاب کنید.")
        return
    status = await call.message.answer(
        bidi_safe(f"{emoji('wait')} در حال بررسی آخرین نسخه در GitHub ({service.OS_LABELS[os_key]})…"),
        parse_mode="HTML",
    )
    try:
        plan = await service.plan_from_url(ABDM_URL, os_key)
    except Exception as exc:
        log.warning("AB Download Manager release resolution failed: %s: %s", type(exc).__name__, exc)
        await call.message.answer(
            step_card(
                emoji("error"),
                "دریافت خودکار نسخه ممکن نشد",
                [f"◈ می‌توانید آخرین نسخه را مستقیم از صفحه GitHub دریافت کنید:\n<code>{ABDM_URL}</code>"],
            ),
            reply_markup=abdm_inline_kb(),
            parse_mode="HTML",
        )
        return
    finally:
        await safe_delete(status)
    await _show_plan(call.message, state, plan)


# ---------- Plan & Input Resolution ----------

_NO_PUBLISHER_CHECKSUM = (
    "در اطلاعات در دسترسِ سازنده، شناسهٔ رسمی تطبیق فایل (SHA-256) ارائه نشده است؛ "
    "شناسه‌ای که ربات محاسبه می‌کند به‌تنهایی تأیید رسمی سازنده نیست."
)


def _friendly_fetch_error(exc: Exception) -> str:
    low = str(exc).lower()
    if "html_download" in low:
        return "منبع به‌جای فایل، صفحهٔ وب یا صفحهٔ ورود فرستاد. لینک مستقیم دیگری از سازنده بفرستید."
    if "checksum_mismatch" in low or "size_mismatch" in low:
        return "اندازه یا شناسهٔ فایل با اطلاعات منبع یکسان نیست؛ ارسال متوقف شد. دوباره جست‌وجو کنید."
    if "scan_unavailable" in low:
        return "بررسی ویروس کامل نشد؛ فایل نصب ارسال نشد. کمی بعد دوباره تلاش کنید."
    if "empty_download" in low:
        return "منبع فایل خالی فرستاد؛ لینک مستقیم دیگری بفرستید."
    if "404" in low or "not found" in low:
        return "لینک مورد نظر پیدا نشد یا حذف شده است (404)."
    if "403" in low or "401" in low or "forbidden" in low or "unauthorized" in low:
        return "دسترسی به این لینک مسدود است یا نیاز به ورود دارد."
    return _ui_friendly_error(exc)


async def _show_plan(message: Message, state: FSMContext, plan: list[dict], failed_count: int = 0) -> None:
    if not plan:
        await message.answer(
            f"{emoji('error')} فایل قابل دانلودی در این آدرس پیدا نشد (اگر صفحه برنامه است، سیستم‌عامل را از پنل شیشه‌ای تغییر دهید).",
            parse_mode="HTML",
        )
        return
    order = service.order_parts([p["name"] for p in plan])
    plan = [plan[i] for i in order]
    await state.update_data(plan=plan)
    lines = [
        f"▸ <code>{html.escape(p['name'])}</code>" + (f" ({human_size(p['size'])})" if p.get("size") else "")
        for p in plan[:15]
    ]
    if len(plan) == 1 and plan[0].get("title"):
        item = plan[0]
        lines = [f"<b>نام:</b> {html.escape(item['title'])}",
                 f"<b>نسخه:</b> <code>{html.escape(item.get('version', ''))}</code>",
                 f"<b>سیستم‌عامل:</b> {html.escape(service.OS_LABELS.get(item.get('platform'), ''))}",
                 f"<b>نوع دستگاه:</b> {html.escape(item.get('architecture') or 'در نام فایل مشخص نشده')}",
                 f"<b>حجم دقیق:</b> {item['size']:,} بایت ({human_size(item['size'])})",
                 f"<b>منبع:</b> {html.escape(item.get('source', ''))}",
                 f"<b>فایل:</b> <code>{html.escape(item['name'])}</code>"]
        lines.append("فایل نصب پیش از ارسال از نظر ویروس بررسی می‌شود؛ این بررسی تضمین بی‌خطر بودن نیست.")
        if item.get("requirements"):
            lines.append(html.escape(item["requirements"]))
        if item.get("sha256"):
            lines.append(f"<b>شناسهٔ تطبیق فایل با منبع:</b> <code>{item['sha256']}</code>")
        else:
            lines.append(_NO_PUBLISHER_CHECKSUM)
        from utils.file_utils import get_max_bypass_bytes
        if item["size"] > get_max_bypass_bytes():
            await state.update_data(plan=[])
            lines.append("حجم این فایل از سقف ارسال ربات بیشتر است. لینک مستقیم بررسی شد؛ فایل توسط ربات دریافت یا ویروس‌یابی نشده است.")
            if not item.get("sha256"):
                lines.append("منبع شناسهٔ تطبیق منتشر نکرده است؛ برای این فایل بزرگ، دریافت تأییدشده ارائه نمی‌شود. نسخهٔ کم‌حجم‌تری بخواهید یا لینک رسمی دارای شناسهٔ فایل بفرستید.")
                await message.answer(step_card("⚠️", "تأیید فایل بزرگ کامل نشد", lines), parse_mode="HTML")
                return
            await message.answer(step_card("📦", "دریافت فایل بزرگ", lines, "برای دریافت فایل، دکمهٔ زیر را بزنید:"),
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                     InlineKeyboardButton(text="⬇️ دریافت از منبع اصلی", url=item["url"])]]), parse_mode="HTML")
            return
    if not (len(plan) == 1 and plan[0].get("title")) and any(not p.get("sha256") for p in plan):
        lines.append(_NO_PUBLISHER_CHECKSUM)
    if len(plan) > 15:
        lines.append(f"▸ و {len(plan) - 15} فایل دیگر…")
    if any((p.get("size") or 0) > 49 * 1024 * 1024 for p in plan):
        lines.append("")
        lines.append("📦 فایل‌های بزرگ‌تر از ۴۹MB به‌صورت خودکار بخش‌بندی و با تایمر حذف خودکار تحویل داده می‌شوند.")
    if failed_count:
        lines.append(f"⚠️ {failed_count} لینک قابل بررسی نبود و رد شد.")
    extra = []
    if len((await state.get_data()).get("software_results") or []) > 1:
        extra = [[InlineKeyboardButton(text="🔄 گزینهٔ بررسی‌شدهٔ بعدی", callback_data="ff:next")]]
    await message.answer(
        step_card("📋", f"فایل‌های آماده دریافت ({len(plan)} مورد)", lines, "آیا دانلود و ارسال آغاز شود؟"),
        reply_markup=_confirm_kb(extra),
        parse_mode="HTML",
    )


@router.message(FetchSG.input, F.text, ~F.text.in_(MENU_TEXTS))
async def handle_input(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        return
    data = await state.get_data()
    os_key = data.get("os") or "windows"
    await state.update_data(plan=[], software_results=[], software_index=0)
    urls = service.extract_urls(text)
    if urls:
        safe_urls = [u for u in urls if is_public_http_url(u)]
        if not safe_urls:
            await message.answer(
                f"{emoji('error')} آدرس‌های داخلی یا خصوصی مجاز نیستند؛ لطفاً یک لینک عمومی معتبر بفرستید.",
                parse_mode="HTML",
            )
            return
        urls = safe_urls

    status = await message.answer(f"{emoji('wait')} در حال بررسی…", parse_mode="HTML")
    try:
        if urls:
            await state.update_data(software_results=[], software_index=0, plan=[])
            failed = 0
            if len(urls) == 1:
                plan = await service.plan_from_url(urls[0], os_key)
            else:
                plan = []
                for u in urls[:20]:
                    try:
                        plan += (await service.plan_from_url(u, os_key))[:1]
                    except Exception as exc:
                        log.warning("fetch multi-url probe failed %s: %s", u, exc)
                        failed += 1
            await _show_plan(message, state, plan, failed_count=failed)
        else:
            if len(text) < 2:
                await message.answer(f"{emoji('error')} لطفاً لینک کامل یا نام دقیق‌تری بفرستید.", parse_mode="HTML")
                return
            found = await catalog.search_software(text, os_key)
            results = found["items"]
            await state.update_data(plan=[], software_results=results, software_index=0,
                                    search_issues=found["issues"], results=[])
            if not results:
                requested = found["query"]
                reasons = []
                for issue in found["issues"]:
                    reason = issue["reason"]
                    if "403" in reason or "429" in reason:
                        reasons.append("دسترسی یکی از منابع محدود شد؛ کمی بعد دوباره تلاش کنید.")
                    elif "Timeout" in reason:
                        reasons.append("یکی از منابع در زمان مجاز پاسخ نداد.")
                    elif "version" in reason.lower():
                        reasons.append("نسخهٔ دقیق درخواستی در نسخه‌های منتشرشدهٔ منبع پیدا نشد.")
                suffix = "\n" + "\n".join(dict.fromkeys(reasons)) if reasons else ""
                await message.answer(
                    f"{emoji('error')} فایل نصب قابل تأییدی برای «{html.escape(requested['name'])}»"
                    f"{(' نسخهٔ ' + html.escape(requested['version'])) if requested['version'] else ''}"
                    f" در {service.OS_LABELS.get(requested['platform'], '')} پیدا نشد.{suffix}\n"
                    "نام و نسخه را بررسی کنید یا لینک رسمی همان فایل را بفرستید.",
                    parse_mode="HTML",
                )
                return
            if found["issues"]:
                await message.answer("⚠️ بعضی منابع پاسخ قابل استفاده ندادند؛ گزینهٔ زیر جداگانه بررسی شده است.")
            await _show_plan(message, state, [results[0]])
    except Exception as exc:
        log.warning("fetch plan failed: %s", exc)
        hint = _friendly_fetch_error(exc)
        if hint:
            await message.answer(step_card(emoji("error"), "بررسی درخواست ناموفق بود", [f"◈ {hint}"]), parse_mode="HTML")
        else:
            await message.answer(format_error_reply(emoji("error"), "بررسی درخواست ناموفق بود", exc), parse_mode="HTML")
    finally:
        await safe_delete(status)


# ---------- Uploaded File ClamAV Scan ----------


@router.callback_query(F.data == "ff:next")
async def next_software_result(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    results = data.get("software_results") or []
    if not results:
        await call.answer("این فهرست منقضی شده؛ دوباره نام برنامه را بفرستید.", show_alert=True)
        return
    index = (int(data.get("software_index", 0)) + 1) % len(results)
    await state.update_data(software_index=index)
    await call.answer()
    await _clear_markup(call)
    if call.message:
        await _show_plan(call.message, state, [results[index]])


def _scan_text(name: str, status: str, detail: str) -> str:
    n = f"<code>{html.escape(name)}</code>"
    line = {
        "clean": "✅ در این بررسی بدافزاری شناسایی نشد؛ نتیجه تضمین بی‌خطر بودن فایل نیست.",
        "infected": f"🚨 آلوده شناسایی شد: <b>{html.escape(detail)}</b>",
        "unavailable": f"⚠️ موتور ویروس‌یاب در دسترس نیست ({html.escape(detail)}).",
    }.get(status, f"⚠️ خطا در اسکن: {html.escape(detail[-150:])}")
    return with_signature(step_card(emoji("scan"), "نتیجه ویروس‌یابی", [f"◈ <b>فایل:</b> {n}", f"◉ {line}"]))


@router.message(FetchSG.input, MEDIA_FILTER)
async def handle_upload_scan(message: Message, state: FSMContext) -> None:
    from core.config import settings
    from utils.queue_manager import PreviewModeIdle

    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    status = await message.answer(f"{emoji('wait')} در حال بررسی فایل از نظر ویروس…", parse_mode="HTML")
    uid = message.from_user.id if message.from_user else 0
    workdir = new_workdir(uid)
    try:
        path = await save_incoming(message.bot, message, workdir)
        scan_status, detail = await run_limited(clam.scan_file, path, user_id=uid, status_msg=status)
        await message.answer(_scan_text(path.name, scan_status, detail), parse_mode="HTML")
    except FileTooBig:
        await message.answer(f"{emoji('error')} حداکثر حجم فایل ارسالی برای اسکن مستقیم ۲۰MB است.", parse_mode="HTML")
    except Exception as exc:
        log.warning("upload clam scan failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ویروس‌یابی فایل ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


# ---------- Search Result Selection & Download Execution ----------


async def _clear_markup(call: CallbackQuery) -> None:
    await safe_clear_markup(call)


@router.callback_query(F.data.startswith("ff:r:"))
async def pick_result(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    results = data.get("results") or []
    try:
        i = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer("دکمه نامعتبر است.")
        return
    await call.answer()
    if not call.message:
        return
    if i < 0 or i >= len(results):
        await call.message.answer(
            step_card(emoji("error"), "فهرست منقضی شد", ["◈ لطفاً دوباره جست‌وجو کنید."]),
            parse_mode="HTML",
        )
        return
    status = await call.message.answer(f"{emoji('wait')} در حال بررسی صفحه دانلود…", parse_mode="HTML")
    try:
        plan = await service.plan_from_url(results[i]["href"], data.get("os", "windows"))
    except Exception as exc:
        hint = _friendly_fetch_error(exc)
        if hint:
            await call.message.answer(step_card(emoji("error"), "بررسی صفحه ناموفق بود", [f"◈ {hint}"]), parse_mode="HTML")
        else:
            await call.message.answer(format_error_reply(emoji("error"), "بررسی صفحه ناموفق بود", exc), parse_mode="HTML")
        return
    finally:
        await safe_delete(status)
    await _show_plan(call.message, state, plan)


@router.callback_query(F.data == "ff:no")
async def cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(plan=[])
    await call.answer("لغو شد")
    await _clear_markup(call)
    if call.message:
        await safe_edit_text(
            call.message,
            step_card("❌", "دریافت فایل لغو شد", ["◈ می‌توانید لینک یا نام برنامه جدیدی ارسال کنید."]),
            parse_mode="HTML",
        )


def _supported_dl_kwargs(func, **kwargs) -> dict:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def _grouped_scan_report(scan_results: list[tuple[str, str, str]]) -> str:
    """Build one clean grouped ClamAV summary card instead of spamming one message per file."""
    clean_cnt = sum(1 for _, st, _ in scan_results if st == "clean")
    infected = [(name, det) for name, st, det in scan_results if st == "infected"]
    unavail = sum(1 for _, st, _ in scan_results if st == "unavailable")
    err_cnt = sum(1 for _, st, _ in scan_results if st not in ("clean", "infected", "unavailable"))
    lines = [f"◈ <b>مجموع فایل‌های اسکن‌شده:</b> {len(scan_results)} مورد"]
    if clean_cnt:
        lines.append(f"✅ <b>پاک:</b> {clean_cnt} فایل")
    if infected:
        lines.append(f"🚨 <b>آلوده (مسدود و حذف‌شده):</b> {len(infected)} فایل")
        for name, det in infected[:8]:
            lines.append(f"  ▸ <code>{html.escape(name)}</code> — <b>{html.escape(det)}</b>")
    if unavail:
        lines.append(f"⚠️ <b>موتور ویروس‌یاب در دسترس نبود:</b> {unavail} فایل")
    if err_cnt:
        lines.append(f"⚠️ <b>خطا در اسکن:</b> {err_cnt} فایل")
    return with_signature(step_card(emoji("scan"), "گزارش تجمیعی ویروس‌یابی", lines))


@router.callback_query(F.data == "ff:go")
async def go(call: CallbackQuery, state: FSMContext) -> None:
    from core.config import settings
    from utils.queue_manager import PreviewModeIdle

    data = await state.get_data()
    plan = data.get("plan") or []
    if not plan:
        await call.answer("این درخواست قبلاً اجرا یا لغو شده است.")
        await _clear_markup(call)
        return
    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    # Clear plan immediately to prevent duplicate downloads on rapid double-tap
    await state.update_data(plan=[])
    await call.answer("در حال شروع دانلود…")
    await _clear_markup(call)

    scan = bool(data.get("scan", False))
    uid = call.from_user.id if call.from_user else 0
    msg = call.message
    if not msg:
        return
    workdir = new_workdir(uid)
    status = await msg.answer(f"{emoji('wait')} در حال دانلود ({len(plan)} فایل)…", parse_mode="HTML")
    last_edit = [0.0]
    loop = asyncio.get_running_loop()

    def _make_progress(label_name: str):
        def _cb(done: int, total: int) -> None:
            now = time.monotonic()
            if now - last_edit[0] < 4.0 or not hasattr(status, "edit_text"):
                return
            last_edit[0] = now
            short = html.escape(label_name[:40])
            if total > 0:
                pct = min(99, int(done * 100 / total))
                txt = bidi_safe(f"{emoji('wait')} دریافت <code>{short}</code>… {pct}% ({human_size(done)} / {human_size(total)})")
            else:
                txt = bidi_safe(f"{emoji('wait')} دریافت <code>{short}</code>… ({human_size(done)})")
            asyncio.run_coroutine_threadsafe(safe_edit_text(status, txt, parse_mode="HTML"), loop)
        return _cb

    try:
        from aiogram.types import FSInputFile
        from utils import limit_bypass
        from utils.file_utils import UPLOAD_LIMIT

        scan_results: list[tuple[str, str, str]] = []
        skipped_notes: list[str] = []

        async def check_download(path: Path, item: dict) -> bool:
            if item.get("verified") or item.get("sha256"):
                item["computed_sha256"] = await service.verify_download(path, item)
            mandatory_scan = item.get("verified") or path.suffix.lower() in (".exe", ".msi", ".msix", ".apk", ".ipa", ".dmg", ".pkg", ".deb", ".rpm", ".appimage", ".sh", ".bat", ".cmd", ".ps1")
            if scan or mandatory_scan:
                scan_status, detail = await run_limited(clam.scan_file, path, user_id=uid, status_msg=status)
                scan_results.append((path.name, scan_status, detail))
                if len(plan) == 1:
                    await msg.answer(_scan_text(path.name, scan_status, detail), parse_mode="HTML")
                if scan_status == "infected":
                    return False
                if mandatory_scan and scan_status != "clean":
                    raise ValueError(f"scan_unavailable:{scan_status}:{detail}")
            return True

        if len(plan) > limit_bypass.get_item_threshold():
            # Stream one file at a time (download -> optional scan -> send -> immediate unlink) to avoid buffering 20x500MB!
            await safe_delete(status)
            status = None

            def _make_lazy_sender(item: dict):
                async def _send(idx: int, total: int):
                    item_dir = workdir / f"item_{idx}"
                    path: Path | None = None
                    try:
                        dl_kw = _supported_dl_kwargs(
                            service.download_file,
                            on_progress=_make_progress(item.get("name") or "file"),
                        )
                        try:
                            path = await run_limited(service.download_file, item["url"], item_dir, user_id=uid, status_msg=status, **dl_kw)
                        except ValueError as exc:
                            if not str(exc).startswith("too_big:"):
                                raise
                            parts = str(exc).split(":")
                            size = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
                            size_note = f" ({human_size(size)})" if size else ""
                            skipped_notes.append(f"▸ <code>{html.escape(item['name'])}</code>: بزرگ‌تر از سقف مجاز{size_note}")
                            return None
                        if not await check_download(path, item):
                            return None
                        raw_cap = f"📁 فایل {idx} از {total}: {html.escape(path.name)}"
                        if path.stat().st_size > UPLOAD_LIMIT:
                            await limit_bypass.send_large_file_sequenced(
                                msg,
                                path,
                                display_name=path.name,
                                caption=raw_cap,
                            )
                            return None
                        cap = with_signature(raw_cap, max_len=1024)
                        return await msg.answer_document(
                            FSInputFile(path, filename=path.name),
                            caption=cap,
                            parse_mode="HTML",
                        )
                    finally:
                        cleanup(item_dir)
                return _send

            await limit_bypass.deliver_sequential_with_autodelete(
                msg,
                [_make_lazy_sender(it) for it in plan],
                title=f"دریافت فایل ({len(plan)} مورد)",
                is_binary_split=False,
                user_id=uid,
            )
            if scan_results:
                await msg.answer(_grouped_scan_report(scan_results), parse_mode="HTML")
            if skipped_notes:
                await msg.answer(
                    step_card(emoji("error"), "فایل‌های ردشده", skipped_notes[:12]),
                    parse_mode="HTML",
                )
        else:
            # Small batch (<= threshold): stream-send each file immediately and unlink right after upload
            for idx, item in enumerate(plan, 1):
                item_dir = workdir / f"item_{idx}"
                try:
                    try:
                        dl_kw = _supported_dl_kwargs(
                            service.download_file,
                            on_progress=_make_progress(item.get("name") or "file"),
                        )
                        path = await run_limited(service.download_file, item["url"], item_dir, user_id=uid, status_msg=status, **dl_kw)
                    except ValueError as exc:
                        if not str(exc).startswith("too_big:"):
                            raise
                        parts = str(exc).split(":")
                        size = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
                        size_note = f" ({human_size(size)})" if size else ""
                        await msg.answer(
                            f"{emoji('error')} «{html.escape(item['name'])}» بزرگ‌تر از سقف مجاز سرور است{size_note} و قابل دریافت نیست.",
                            parse_mode="HTML",
                        )
                        continue
                    if not await check_download(path, item):
                        continue
                    fid, ftype = await send_path(msg, path, display_name=path.name)
                    if item.get("computed_sha256"):
                        await msg.answer(
                            step_card("🔎", "شناسهٔ فایل دریافت‌شده", [
                                f"<b>حجم دقیق:</b> {path.stat().st_size:,} بایت",
                                f"<b>SHA-256:</b> <code>{item['computed_sha256']}</code>",
                                "با شناسهٔ منتشرشدهٔ منبع تطبیق داده شد." if item.get("sha256") else
                                 _NO_PUBLISHER_CHECKSUM,
                            ]), parse_mode="HTML")
                    from utils.file_utils import UPLOAD_LIMIT
                    if len(plan) == 1 and fid and path.stat().st_size <= UPLOAD_LIMIT:
                        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": path.name})
                        await msg.answer(
                            "✨  <b>فایل آماده است</b>\n\n"
                            + glass_box([f"📄 <code>{html.escape(path.name)}</code>"]),
                            reply_markup=related_actions_kb([
                                ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"),
                                ("🔄 تبدیل فرمت", "ctx:goto:converter"),
                                ("🗜 فشرده‌سازی", "ctx:goto:archiver"),
                            ]),
                            parse_mode="HTML",
                        )
                finally:
                    cleanup(item_dir)
            if len(plan) > 1 and scan_results:
                await msg.answer(_grouped_scan_report(scan_results), parse_mode="HTML")
    except FileTooBig:
        await msg.answer(f"{emoji('error')} حجم فایل بیش از سقف مجاز سرور است.", parse_mode="HTML")
    except Exception as exc:
        log.warning("fetch go failed: %s", exc)
        hint = _friendly_fetch_error(exc)
        if hint:
            await msg.answer(step_card(emoji("error"), "دانلود ناموفق بود", [f"◈ {hint}"]), parse_mode="HTML")
        else:
            await msg.answer(format_error_reply(emoji("error"), "دانلود ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)

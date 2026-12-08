"""Core handlers: /start (with Link Maker deep-link delivery), support, tools menu, step-back, contextual bridges, hidden /admin."""
from __future__ import annotations

import html
import importlib
from typing import Awaitable, Callable

from aiogram import F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import CallbackQuery, Message

from core.config import settings
from core.emoji_helper import emoji
from core.keyboards import (
    BTN_BACK,
    BTN_PREV,
    BTN_SUPPORT,
    BTN_TOOLS,
    COMING_SOON_MAIN_BTNS,
    EXTRA_MODULE_ROUTERS,
    MENU_TEXTS,
    TOOL_LABELS,
    main_menu,
    tools_menu,
)
from database import db
from utils.bot_ui import get_ctx_payload, glass_box, step_card
from utils.sys_health import format_health_html
from utils.tg_files import cleanup

router = Router(name="core")

BackHandler = Callable[[Message, FSMContext], Awaitable[None]]
_BACK_HANDLERS: dict[str, BackHandler] = {}


def register_back(state: State, handler: BackHandler) -> None:
    """Register a 1-step-back handler for a module FSM state."""
    if state.state:
        _BACK_HANDLERS[state.state] = handler


async def cleanup_state_workdir(state: FSMContext) -> None:
    """Remove any pending temp workdir stored in FSM data before clearing state."""
    get_data = getattr(state, "get_data", None)
    if not get_data:
        return
    try:
        data = await get_data()
    except Exception:
        return
    workdir = data.get("workdir") if isinstance(data, dict) else None
    if workdir:
        cleanup(workdir)


async def clear_state(state: FSMContext) -> None:
    """Clean temp workdir (if any) and clear FSM state."""
    await cleanup_state_workdir(state)
    await state.clear()


def is_admin(user_id: int | None) -> bool:
    return bool(user_id) and settings.admin_id != 0 and user_id == settings.admin_id


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    u = message.from_user
    if u:
        await db.upsert_user(u.id, u.username, u.full_name)
    await clear_state(state)

    # Check for Link Maker (`lm_`) or QR Media (`qr_`) deep link payload
    raw_text = (getattr(message, "text", None) or "").strip()
    parts = raw_text.split(maxsplit=1)
    payload = parts[1].strip() if len(parts) == 2 else ""
    if payload.startswith("lm_"):
        from modules.link_maker import handler as lm_handler

        await lm_handler.deliver_link(message, payload)
        return
    if payload.startswith("qr_"):
        from modules.qrcode_tool import handler as qr_handler

        await qr_handler.deliver_qr_media(message, payload)
        return

    await message.answer(
        f"{emoji('welcome')}  <b>به چنته خوش آمدید.</b>\n\n"
        + glass_box([
            "◈ جعبه‌ابزار رایگان و همه‌کاره برای کارهای روزمره در تلگرام.",
            "",
            "  ▸ دانلود رسانه، دریافت فایل و تبدیل ۳۳ فرمت به همراه PDF.",
            "  ▸ آرشیو، افزایش کیفیت عکس، ویدیو و صوت، موزیک‌یاب و QR Code.",
            "  ▸ صوت به متن، ترجمه هوشمند، لینکسازی و بازار لحظه‌ای.",
        ])
        + "\n\n▸ گزینه مورد نظر را از منو انتخاب کنید:",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(F.text.in_(COMING_SOON_MAIN_BTNS))
async def main_menu_coming_soon(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    section = html.escape((message.text or "").strip())
    await message.answer(
        step_card(
            "⏳",
            f"{section} — به زودی",
            [
                "◈ این بخش در حال آماده‌سازی است و <b>به زودی</b> در چنته فعال خواهد شد.",
                "",
                "◉ تا آن زمان می‌توانید از ابزارهای فعال و بخش ارز دیجیتال استفاده کنید.",
            ],
            "گزینه دیگری را از منوی اصلی انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(F.text == BTN_TOOLS)
async def tools(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await message.answer(
        step_card(
            emoji("tools"),
            f"ابزارهای چنته ({len(TOOL_LABELS)} ابزار رایگان)",
            [
                "◈ هر ابزار راهنمای کوتاه، امکانات و محدودیت‌های شفاف دارد.",
                "",
                "◉ برای بازگشت به مرحله قبل «بازگشت» و برای شروع مجدد «منوی اصلی» را بزنید.",
            ],
            "ابزار مورد نظر را انتخاب کنید:",
        ),
        reply_markup=tools_menu(),
        parse_mode="HTML",
    )


@router.message(F.text == BTN_PREV)
async def prev_menu(message: Message, state: FSMContext) -> None:
    get_state = getattr(state, "get_state", None)
    cur = await get_state() if get_state else None
    step_back = _BACK_HANDLERS.get(cur) if cur else None
    if step_back is not None:
        await step_back(message, state)
        return
    await clear_state(state)
    await message.answer(
        step_card(
            emoji("tools"),
            "ابزارهای چنته",
            ["◈ به فهرست ابزارها بازگشتید."],
            "ابزار مورد نظر را انتخاب کنید:",
        ),
        reply_markup=tools_menu(),
        parse_mode="HTML",
    )


@router.message(F.text == BTN_BACK)
async def back(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await message.answer(
        step_card(
            "🏠",
            "منوی اصلی چنته",
            ["◈ عملیات فعلی بسته شد و به منوی اصلی بازگشتید."],
            "گزینه مورد نظر را انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await message.answer(
        step_card(
            "📖",
            "راهنمای سریع چنته (@ChantehTools_bot)",
            [
                "◈ <b>دانلودر خودکار:</b> لینک شبکه اجتماعی یا فایل مستقیم را در هر لحظه ارسال کنید.",
                "◈ <b>ابزارها:</b> دریافت فایل، تبدیل ۳۲ فرمت، آرشیو و کاهش حجم هوشمند، بهینه‌ساز وب، ارتقای کیفیت عکس/ویدیو/صوت و حذف نویز عصبی.",
                "◈ <b>ابزارهای هوشمند:</b> موزیک‌یاب، تبدیل صوت به متن، ترجمه هوشمند، QR Code و لینکسازی بدون مصرف دیسک.",
                "◈ <b>ناوبری سریع:</b> دکمه آبی «بازگشت» یک مرحله به عقب می‌رود و دکمه قرمز «منوی اصلی» یا دستور /cancel عملیات جاری را لغو می‌کند.",
            ],
            "یکی از بخش‌های زیر را انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await message.answer(
        step_card(
            "⏹",
            "لغو عملیات و بازگشت",
            ["◈ وضعیت فعلی و فایل‌های موقت پاک‌سازی شدند."],
            "گزینه مورد نظر را از منوی اصلی انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(Command("admin"))
async def admin(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return  # hidden: silently ignore
    await message.answer(
        f"{emoji('admin')}  <b>آمار و سلامت چنته</b>\n\n"
        + glass_box([
            f"◉ کاربران: <code>{await db.count_users()}</code>  |  فعال امروز: <code>{await db.count_active_today()}</code>",
            f"◈ کش فایل: <code>{await db.count_cache()}</code>  |  لینک‌ها: <code>{await db.count_links()}</code>",
        ])
        + f"\n\n{format_health_html()}",
        parse_mode="HTML",
    )


# ---------- Contextual Follow-Up Bridges (1-tap Link Maker / Translator / Tool jump) ----------


@router.callback_query(F.data.startswith("ctx:mklink:"))
async def cb_ctx_make_link(call: CallbackQuery) -> None:
    tok = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    payload = get_ctx_payload(tok, uid)
    if not payload:
        await call.answer("این میانبر منقضی شده؛ از بخش «لینکسازی» اقدام کنید.", show_alert=True)
        return
    from modules.link_maker import handler as lm_h, service as lm_s

    await call.answer("در حال ساخت لینک اشتراکی…")
    item = {
        "item_type": payload["item_type"],
        "file_id": payload.get("file_id"),
        "text_content": payload.get("text_content"),
        "file_name": payload.get("file_name"),
    }
    try:
        link_token, url = await lm_s.create_link(uid, [item])
    except ValueError as exc:
        if "link_limit_reached" in str(exc):
            await call.message.answer(
                f"{emoji('error')} به سقف مجاز لینک‌ها رسیده‌اید. از «لینکسازی ← لینک‌های من» لینک‌های قدیمی را حذف کنید.",
                parse_mode="HTML",
            )
            return
        await call.message.answer(f"{emoji('error')} ساخت لینک ناموفق بود.", parse_mode="HTML")
        return
    title = lm_s.summarize_items([item])
    await call.message.answer(
        lm_h.format_link_card(url, title, 1, is_active=True, views=0),
        reply_markup=lm_h.link_card_kb(link_token, url, is_active=True),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("ctx:goto:"))
async def cb_ctx_goto_tool(call: CallbackQuery, state: FSMContext) -> None:
    tool_key = call.data.split(":", 2)[2]
    allowed = set(TOOL_LABELS) | set(EXTRA_MODULE_ROUTERS)
    if tool_key not in allowed:
        await call.answer()
        return
    await call.answer()
    mod = importlib.import_module(f"modules.{tool_key}.handler")
    await mod.open_tool(call.message, state)


@router.callback_query(F.data.startswith("ctx:tr:"))
async def cb_ctx_translate_text(call: CallbackQuery, state: FSMContext) -> None:
    tok = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    payload = get_ctx_payload(tok, uid)
    if not payload or not payload.get("text_content"):
        await call.answer("متن منقضی شده؛ از ابزار ترجمه استفاده کنید.", show_alert=True)
        return
    from modules.translator import service as tr_s
    from utils.queue_manager import run_limited
    from utils.tg_files import with_signature

    text = payload["text_content"]
    # Smart target language: if text contains Persian, translate to English; else to Persian
    target = "en" if any("\u0600" <= ch <= "\u06FF" for ch in text) else "fa"
    await call.answer(f"در حال ترجمه به {tr_s.LANGUAGES.get(target, target)}…")
    try:
        translated = await run_limited(tr_s.translate_text, text, target, user_id=uid)
        signed = with_signature(f"🌐 <b>ترجمه ({tr_s.LANGUAGES.get(target, target)}):</b>\n\n{html.escape(translated)}")
        if len(signed) > 4096:
            from utils import limit_bypass

            await limit_bypass.send_long_text_sequenced(
                call.message,
                translated,
                title=f"ترجمه ({tr_s.LANGUAGES.get(target, target)})",
            )
        else:
            await call.message.answer(signed, parse_mode="HTML")
    except Exception:
        await call.message.answer(f"{emoji('error')} ترجمه سریع ناموفق بود؛ از ابزار ترجمه دوباره امتحان کنید.", parse_mode="HTML")


# ---------- Universal Limit Bypass Engine Global Callbacks ----------


@router.callback_query(F.data.startswith("lb:next:"))
async def cb_limit_bypass_next(call: CallbackQuery) -> None:
    from utils import limit_bypass

    sid = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    res = limit_bypass.confirm_next(sid, uid)
    if res == "ok":
        await call.answer("تأیید شد؛ بخش فعلی پاک و بخش بعدی ارسال می‌شود ✅")
    elif res == "forbidden":
        await call.answer("این ارسال متعلق به کاربر دیگری است.", show_alert=True)
    else:
        await call.answer("زمان این بخش به پایان رسیده است.")


@router.callback_query(F.data.startswith("lb:stop:"))
async def cb_limit_bypass_stop(call: CallbackQuery) -> None:
    from utils import limit_bypass

    sid = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    res = limit_bypass.cancel_session(sid, uid)
    if res == "ok":
        await call.answer("ارسال بخش‌های بعدی متوقف شد ⏹")
    elif res == "forbidden":
        await call.answer("این ارسال متعلق به کاربر دیگری است.", show_alert=True)
    else:
        await call.answer("ارسال قبلاً به پایان رسیده است.")


@router.callback_query(F.data.startswith("lb:txt:"))
async def cb_limit_bypass_long_text(call: CallbackQuery) -> None:
    from utils import limit_bypass

    tok = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    entry = limit_bypass.get_registered_long_text(tok, uid)
    if not entry:
        await call.answer("این متن منقضی شده است؛ لطفاً از فایل متنی ارسال‌شده استفاده کنید.", show_alert=True)
        return
    text, title = entry
    await call.answer("ارسال بخش‌بندی‌شده با حذف خودکار آغاز شد ⏳")
    if call.message:
        await limit_bypass.send_long_text_sequenced(call.message, text, title=title)


@router.message(StateFilter(None), ~F.text.in_(MENU_TEXTS))
async def idle_fallback(message: Message, state: FSMContext | None = None) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    if raw.startswith("/"):
        await message.answer(
            step_card(
                "ℹ️",
                "دستور ناشناخته",
                [
                    "◈ این دستور تعریف نشده است.",
                    "◉ از دستورهای /start ، /help یا /cancel و یا دکمه‌های منو استفاده کنید.",
                ],
                "گزینه مورد نظر را انتخاب کنید:",
            ),
            reply_markup=main_menu(),
            parse_mode="HTML",
        )
        return
    if state is not None and ("http://" in raw.lower() or "https://" in raw.lower()):
        from modules.downloader import handler as dl_h, service as dl_s
        from modules.file_fetcher import handler as ff_h, service as ff_s

        url = dl_s.extract_url(raw)
        if url:
            if dl_s.detect_platform(url):
                await state.set_state(dl_h.DownloaderSG.link)
                await dl_h.handle_link(message, state)
                return
            await state.update_data(os="windows", scan=False)
            await state.set_state(ff_h.FetchSG.input)
            await ff_h.handle_input(message, state)
            return
    await message.answer(
        step_card(
            emoji("tools"),
            "آماده دریافت دستور یا لینک",
            [
                f"◈ برای دسترسی به امکانات، بخش «{BTN_TOOLS}» را باز کنید یا لینک خود را مستقیماً همین‌جا بفرستید.",
            ],
            "گزینه مورد نظر را انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )

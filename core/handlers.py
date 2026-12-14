"""Core handlers: beginner-first /start (with Link Maker, QR & Referral attribution), /invite, channel join check, tools menu, step-back, contextual bridges, hidden /admin."""
from __future__ import annotations

import html
import importlib
from typing import Awaitable, Callable
from urllib.parse import quote

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update

from core.config import settings
from core.emoji_helper import emoji
from core.keyboards import (
    BTN_BACK,
    BTN_PREV,
    BTN_TOOLS,
    EXTRA_MODULE_ROUTERS,
    MENU_TEXTS,
    TOOL_LABELS,
    NESTED_LABELS,
    SITE_URL,
    PRICES_URL,
    site_button,
    main_menu,
    tools_menu,
)
from core.middlewares import (
    membership_prompt,
    build_channel_join_prompt,
    check_user_joined_official_channel,
    clear_channel_cache,
)
from database import db
from utils.bot_ui import get_ctx_payload, glass_box, safe_copy_btn, step_card
from utils.cache import UserTokenStore
from utils.tg_files import cleanup

router = Router(name="core")

DEFAULT_BOT_USERNAME = "ChantehTools_bot"
_CACHED_BOT_USERNAME: str = ""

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


async def is_admin(user_id: int | None) -> bool:
    from core import admin_auth
    return await admin_auth.is_admin(user_id)


async def _resolve_bot_username(bot) -> str:
    global _CACHED_BOT_USERNAME
    if _CACHED_BOT_USERNAME:
        return _CACHED_BOT_USERNAME
    if bot is not None and hasattr(bot, "get_me"):
        try:
            me = await bot.get_me()
            uname = (getattr(me, "username", None) or "").strip().lstrip("@")
            if uname:
                _CACHED_BOT_USERNAME = uname
                return uname
        except Exception:
            pass
    return DEFAULT_BOT_USERNAME


def build_referral_link(user_id: int, bot_username: str = DEFAULT_BOT_USERNAME) -> str:
    uname = (bot_username or DEFAULT_BOT_USERNAME).strip().lstrip("@") or DEFAULT_BOT_USERNAME
    return f"https://t.me/{uname}?start=ref_{int(user_id)}"


def add_group_kb(*, private: bool = True) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="➕ افزودن به گروه", url="https://t.me/ChantehTools_bot?startgroup=true"),
    ], [
        site_button("🌐 سایت چنته", SITE_URL, private=private),
        site_button("📱 بازار و حسابگر", PRICES_URL, private=private),
    ]])


async def _build_referral_view(user_id: int, bot=None) -> tuple[str, InlineKeyboardMarkup]:
    uname = await _resolve_bot_username(bot)
    ref_link = build_referral_link(user_id, uname)
    stats = await db.get_referral_stats(user_id)
    chan_cfg = await db.get_official_channel()

    lines = [
        "◈ <b>این بخش چه‌کار می‌کند؟</b> لینک دعوت مخصوص شما را می‌سازد تا چنته را به دوستانتان معرفی کنید.",
        f"🔗 <b>لینک اختصاصی شما:</b>\n<code>{html.escape(ref_link)}</code>",
        f"👥 <b>دوستانی که با لینک شما عضو شده‌اند:</b> <code>{stats['referral_count']}</code> نفر",
    ]
    recent = stats.get("recent_invitees") or []
    if recent:
        lines.append("")
        lines.append("🌟 <b>آخرین دعوت‌های موفق شما:</b>")
        for r in recent[:5]:
            nm = html.escape((r.get("full_name") or "").strip()[:22]) or f"کاربر {r['user_id']}"
            lines.append(f"  ▸ {nm}")
    lines.extend(
        [
            "",
            "◉ <b>چطور استفاده کنم؟</b> روی «📋 کپی لینک دعوت» یا «📤 ارسال برای دوستان» در پایین بزنید.",
        ]
    )

    share_text = "جعبه‌ابزار رایگان چنته (دانلود از اینستاگرام و یوتیوب، فیلم و سریال، حذف نویز، ویس به متن و کلی ابزار کاربردی):"
    share_url = f"https://t.me/share/url?url={quote(ref_link, safe='')}&text={quote(share_text, safe='')}"

    rows: list[list[InlineKeyboardButton]] = []
    cp = safe_copy_btn("📋 کپی لینک دعوت اختصاصی", ref_link)
    if cp is not None:
        rows.append([cp])
    rows.append([InlineKeyboardButton(text="📤 ارسال مستقیم لینک برای دوستان", url=share_url)])
    if chan_cfg.get("enabled", True) and chan_cfg.get("url"):
        rows.append([InlineKeyboardButton(text="📢 کانال رسمی چنته", url=chan_cfg["url"])])
    rows.append([InlineKeyboardButton(text="🔄 بروزرسانی تعداد دعوت‌ها", callback_data="core:ref")])

    return step_card("🎁", "دعوت دوستان و لینک اختصاصی شما", lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _notify_inviter(bot, inviter_id: int, invitee_name: str) -> None:
    if bot is None or not hasattr(bot, "send_message"):
        return
    try:
        stats = await db.get_referral_stats(inviter_id)
        safe_nm = html.escape((invitee_name or "یک کاربر جدید").strip()[:28])
        card = step_card(
            "🎉",
            "یک دوست جدید با لینک شما وارد چنته شد!",
            [
                f"◈ <b>{safe_nm}</b> با لینک دعوت اختصاصی شما ربات را شروع کرد.",
                f"👥 <b>مجموع دعوت‌های موفق شما:</b> <code>{stats['referral_count']}</code> نفر",
            ],
        )
        await bot.send_message(inviter_id, card, parse_mode="HTML")
    except Exception:
        pass


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    from core.group_support import is_group
    if is_group(message):
        await cmd_menu(message, state)
        return
    u = getattr(message, "from_user", None)
    if u:
        await db.upsert_user(u.id, getattr(u, "username", None), getattr(u, "full_name", None))
    await clear_state(state)

    # Force-Join gate FIRST (defense in depth behind the middleware): no deep-link
    # delivery or referral credit may run before membership is confirmed.
    bot = getattr(message, "bot", None)
    chan_cfg = await db.get_official_channel()
    if u and not await is_admin(u.id):
        prompt = await membership_prompt(bot, u.id)
        if prompt:
            await message.answer(prompt[0], reply_markup=prompt[1], parse_mode="HTML")
            return
        if chan_cfg.get("enabled", True) and chan_cfg.get("force_join") and chan_cfg.get("channel"):
            joined = await check_user_joined_official_channel(bot, u.id, chan_cfg, strict=True)
            if not joined:
                prompt_html, join_kb = build_channel_join_prompt(chan_cfg)
                await message.answer(prompt_html, reply_markup=join_kb, parse_mode="HTML")
                return

    # Check for Link Maker (`lm_`), QR Media (`qr_`), or Referral (`ref_<uid>`) deep link payload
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

    if payload.startswith("ref_") and payload[4:].isdigit() and u:
        inviter_id = int(payload[4:])
        credited = await db.register_referral(inviter_id, u.id)
        if credited:
            await _notify_inviter(bot, inviter_id, getattr(u, "full_name", "") or getattr(u, "username", ""))

    welcome_lines = [
        "<b>کاربرد:</b> چنته کارهای روزمره با فایل، فیلم، متن و خبر را در همین تلگرام انجام می‌دهد.",
        "<b>برای شروع:</b> یکی از ۴ بخش پایین را بزنید؛ راهنمای همان بخش می‌گوید چه چیزی بفرستید.",
        "<b>مثال:</b> برای ترجمه، «🧰 ابزارها» و سپس «🌐 ترجمه متن و فایل» را بزنید و متن را بفرستید.",
        "<b>نتیجه:</b> پاسخ یا فایل آماده در همین چت به شما می‌رسد.",
        "🎁 برای گرفتن لینک دعوت شخصی و دیدن تعداد دعوت‌ها /invite را بزنید.",
    ]
    if chan_cfg.get("enabled", True) and (chan_cfg.get("channel") or chan_cfg.get("url")):
        ch_disp = html.escape(chan_cfg.get("channel") or chan_cfg.get("url") or "")
        welcome_lines.append(f"📢 <b>کانال رسمی چنته:</b> {ch_disp}")

    await message.answer(
        f"{emoji('welcome')}  <b>به چنته خوش آمدید!</b>\n\n"
        + glass_box(welcome_lines)
        + "\n\n▸ برای شروع، یکی از ۴ دکمه منوی پایین صفحه را بزنید (یا لینک دانلود خود را مستقیم همین‌جا بفرستید):",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await send_start_links(message)


async def send_start_links(message: Message) -> None:
    await message.answer(
        "سایت چنته یا بازار و حسابگر را باز کنید. برای استفاده در گروه، چنته را اضافه کنید و /menu را بفرستید.",
        reply_markup=add_group_kb(private=getattr(getattr(message, "chat", None), "type", None) == "private"),
    )


@router.message(Command("invite", "referral"))
async def cmd_invite(message: Message, state: FSMContext | None = None) -> None:
    if state is not None and hasattr(state, "clear"):
        await clear_state(state)
    u = getattr(message, "from_user", None)
    uid = int(u.id) if u and getattr(u, "id", None) else 0
    if not uid:
        return
    text, kb = await _build_referral_view(uid, getattr(message, "bot", None))
    await message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


@router.callback_query(F.data == "core:ref")
async def cb_referral_card(call: CallbackQuery) -> None:
    uid = call.from_user.id if call.from_user else 0
    if not uid:
        await call.answer()
        return
    await call.answer("آمار دعوت‌های شما بروزرسانی شد 🎁")
    bot = getattr(call, "bot", None) or getattr(getattr(call, "message", None), "bot", None)
    text, kb = await _build_referral_view(uid, bot)
    if call.message and hasattr(call.message, "edit_text"):
        try:
            await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
            return
        except Exception:
            pass
    if call.message:
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


async def _edit_join_prompt(message, text: str, kb) -> None:
    """Edit the join-check prompt in place (text or caption), never crash the callback."""
    try:
        if getattr(message, "photo", None):
            await message.edit_caption(caption=text, reply_markup=kb, parse_mode="HTML")
        else:
            await message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        try:
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass


@router.callback_query(F.data == "core:chkjoin")
async def cb_verify_channel_join(call: CallbackQuery, state: FSMContext | None = None) -> None:
    uid = call.from_user.id if call.from_user else 0
    clear_channel_cache(uid)
    chan_cfg = await db.get_official_channel()
    bot = getattr(call, "bot", None) or getattr(getattr(call, "message", None), "bot", None)
    if not call.message or getattr(call.message.chat, 'type', 'private') != 'private':
        await call.answer()
        return
    prompt = await membership_prompt(bot, uid, live=True)
    if prompt:
        await call.answer('عضویت در همهٔ موارد هنوز تأیید نشده است.', show_alert=True)
        await _edit_join_prompt(call.message, prompt[0], prompt[1])
        return
    if chan_cfg.get("enabled", True) and chan_cfg.get("force_join") and chan_cfg.get("channel") and not await is_admin(uid):
        joined = await check_user_joined_official_channel(bot, uid, chan_cfg, bypass_cache=True, strict=True)
        if not joined:
            await call.answer("هنوز عضو کانال نشده‌اید؛ ابتدا دکمه عضویت در کانال را بزنید 📢", show_alert=True)
            text, kb = build_channel_join_prompt(chan_cfg)
            await _edit_join_prompt(call.message, text, kb)
            return
    # Unlock smoothly: drop any stale FSM state so the next message opens the main menu cleanly.
    if state is not None:
        try:
            await clear_state(state)
        except Exception:
            pass
    await call.answer("عضویت شما تأیید شد! خوش آمدید ✅")
    if call.message:
        await call.message.answer(
            step_card(
                "✅",
                "عضویت شما تأیید شد",
                [
                    "◈ ممنون از همراهی شما! اکنون همه بخش‌های چنته برای شما باز است.",
                    "◉ یکی از ۴ بخش منوی پایین صفحه را انتخاب کنید.",
                ],
                "بخش دلخواه را انتخاب کنید:",
            ),
            reply_markup=main_menu(),
            parse_mode="HTML",
        )
        await send_start_links(call.message)


@router.message(F.text == BTN_TOOLS)
async def tools(message: Message, state: FSMContext, *, inline: bool = False) -> None:
    from core.group_support import is_group

    await clear_state(state)
    use_inline = inline or is_group(message)
    await message.answer(
        step_card(
            emoji("tools"),
            "جعبه‌ابزار چنته",
            [
                "<b>ساخت استیکر</b> در «تبدیل نوع فایل» است.",
                "<b>میزبانی وب‌سایت</b> در «ساخت لینک و اشتراک‌گذاری» است.",
                "برای نوشتن گفتار ویس یا ویدیو، «تبدیل متن» را بزنید.",
            ],
            "ابزار را انتخاب کنید و در پاسخ به راهنمای آن پیام بفرستید." if use_inline else "یکی از ابزارهای پایین را انتخاب کنید.",
        ),
        reply_markup=tools_inline_kb() if use_inline else tools_menu(),
        parse_mode="HTML",
    )


def tools_inline_kb() -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text=label, callback_data=f"gc:open:{key}") for key, label in TOOL_LABELS.items()]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 2] for i in range(0, len(buttons), 2)])


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext) -> None:
    from core.group_support import is_group, section_buttons
    if not is_group(message):
        await back(message, state)
        return
    await clear_state(state)
    await message.answer(step_card("🧰", "چنته در گروه", [
        "قیمت بازار، فیلم و ابزارهای فایل را همین‌جا استفاده کنید.",
        f'<a href="{SITE_URL}">سایت چنته</a> · <a href="{PRICES_URL}">بازار و حسابگر</a>',
        "مثال: <code>/crypto BTC</code> یا <code>/movie Interstellar</code>.",
        "برای تبدیل، روی یک فایل پاسخ دهید و <code>/convert gif</code> بنویسید.",
        "برای ادامه هر کار، متن یا فایل را در پاسخ به پیام راهنمای ربات بفرستید؛ پاسخ را در همین گروه می‌گیرید.",
        "دسترسی سریع: <code>ch</code> یا <code>/ch</code>؛ برای نمونه <code>ch crypto BTC</code>.",
    ], "یک بخش را انتخاب کنید:"), reply_markup=section_buttons(), parse_mode="HTML", disable_web_page_preview=True)


@router.callback_query(F.data == "gc:tools")
async def cb_group_tools(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await tools(call.message, state, inline=True)


@router.callback_query(F.data.startswith("gc:open:"))
async def cb_group_open(call: CallbackQuery, state: FSMContext) -> None:
    key = (call.data or "").split(":", 2)[2]
    if key not in set(TOOL_LABELS) | set(EXTRA_MODULE_ROUTERS):
        await call.answer("ابزار معتبر نیست.")
        return
    await call.answer()
    if call.message:
        await importlib.import_module(f"modules.{key}.handler").open_tool(call.message, state)


@router.callback_query(F.data == "gc:home")
async def cb_group_home(call: CallbackQuery, state: FSMContext) -> None:
    """Return to the four-section inline root."""
    await call.answer()
    if not call.message:
        return
    from core.group_support import is_group

    if is_group(call.message):
        await cmd_menu(call.message, state)
    else:
        await _send_quick_menu(call.message, state)


@router.callback_query(F.data == "gc:back")
async def cb_group_back(call: CallbackQuery, state: FSMContext) -> None:
    """Use the active module's registered one-step back handler."""
    await call.answer()
    if not call.message:
        return
    if await state.get_state() is None:
        from core.group_support import is_group

        if is_group(call.message):
            await cmd_menu(call.message, state)
        else:
            await _send_quick_menu(call.message, state)
        return
    await prev_menu(call.message, state)


@router.callback_query(F.data.startswith("gc:text:"))
async def cb_group_text_action(call: CallbackQuery, state: FSMContext, dispatcher, bot) -> None:
    """Replay a converted reply-keyboard choice as the requesting user's message."""
    from core.group_support import GROUP_TEXT_ACTIONS

    token = (call.data or "").split(":", 2)[-1]
    uid = call.from_user.id if call.from_user else 0
    text = GROUP_TEXT_ACTIONS.pop(token, uid)
    if not text or not call.message:
        await call.answer("این گزینه منقضی شده است؛ دوباره /ch را بفرستید.", show_alert=True)
        return
    await call.answer()
    # Top-level tool labels do not require an FSM state; open them directly.
    for key, label in (TOOL_LABELS | NESTED_LABELS).items():
        if text == label:
            await importlib.import_module(f"modules.{key}.handler").open_tool(call.message, state)
            return
    bot_user = await bot.me()
    bot_message = call.message.model_copy(update={"from_user": bot_user}).as_(bot)
    synthetic = call.message.model_copy(
        update={
            "from_user": call.from_user,
            "text": text,
            "caption": None,
            "entities": None,
            "reply_to_message": bot_message,
        }
    ).as_(bot)
    await dispatcher.feed_update(bot, Update(update_id=-abs(hash((call.id, token))), message=synthetic))


@router.message(Command("tools", "movie", "movies", "crypto", "convert", "converter", "sticker", "gif", "file", "file_fetcher", "download", "voice", "transcribe", "translate", "host", "sites"))
async def cmd_feature(message: Message, state: FSMContext, command: CommandObject) -> None:
    from core.group_support import payload_message
    name, args = command.command.lower(), (command.args or "").strip()
    key = {"movie": "movies", "movies": "movies", "crypto": "crypto", "convert": "converter", "converter": "converter",
           "sticker": "sticker_maker", "gif": "converter", "file": "file_fetcher", "file_fetcher": "file_fetcher",
           "download": "downloader", "voice": "voice_to_text", "transcribe": "voice_to_text", "translate": "translator",
           "host": "website_host", "sites": "website_host"}.get(name)
    if name == "tools":
        await tools(message, state)
        return
    mod = importlib.import_module(f"modules.{key}.handler")
    if name in ("convert", "converter", "gif", "sticker"):
        from modules.converter import handler as converter, service
        target = "gif" if name == "gif" else args.lower().lstrip(".")
        if name == "sticker":
            target = "video_sticker" if args.lower() in ("video", "webm", "ویدیو") else "sticker"
        if target in service.TARGETS:
            await clear_state(state)
            await converter._select_target(message, state, target)
            if message.reply_to_message:
                await converter.handle_file(payload_message(message, use_reply=True), state)
            return
    await mod.open_tool(message, state)
    content = payload_message(message, args, use_reply=bool(message.reply_to_message))
    if name in ("host", "sites"):
        if name == "sites":
            await mod.show_sites(message)
        elif message.reply_to_message:
            await mod.receive_bundle(content, state)
    elif args or message.reply_to_message:
        if key == "crypto":
            await state.set_state(mod.CryptoSG.prices)
            await mod.lookup_custom_symbol(content, state)
        elif key == "movies":
            await mod.receive_search_query(content, state)
        elif key == "file_fetcher":
            await mod.handle_input(content, state)
        elif key == "downloader":
            await mod.handle_link(content, state)
        elif key == "voice_to_text":
            await state.update_data(language=None)
            await mod.handle_media(content, state)
        elif key == "translator":
            if content.document:
                await mod.translate_user_doc(content, state)
            elif content.text:
                await mod.translate_user_text(content, state)


_QUICK_ALIASES: dict[str, str] = {
    "menu": "menu",
    "home": "menu",
    "start": "menu",
    "منو": "menu",
    "منوی اصلی": "menu",
    "tools": "tools",
    "tool": "tools",
    "ابزار": "tools",
    "ابزارها": "tools",
    "crypto": "crypto",
    "ارز": "crypto",
    "ارز دیجیتال": "crypto",
    "movie": "movies",
    "movies": "movies",
    "فیلم": "movies",
    "فیلم و سریال": "movies",
    "سریال": "movies",
    "انیمه": "movies",
    "support": "support",
    "helpdesk": "support",
    "پشتیبانی": "support",
    "convert": "convert",
    "converter": "converter",
    "تبدیل نوع فایل": "converter",
    "تبدیل": "convert",
    "download": "download",
    "downloader": "download",
    "دانلود": "download",
    "دانلود عکس و ویدیو": "download",
    "file": "file",
    "file_fetcher": "file",
    "دریافت فایل": "file",
    "دریافت فایل از لینک": "file",
    "link": "link_maker",
    "link_maker": "link_maker",
    "لینک": "link_maker",
    "لینک ساز": "link_maker",
    "ساخت لینک اشتراک گذاری": "link_maker",
    "ساخت لینک و اشتراک گذاری": "link_maker",
    "voice": "voice",
    "transcribe": "voice",
    "voice_to_text": "voice",
    "صوت به متن": "voice",
    "تبدیل متن": "voice",
    "translate": "translate",
    "translator": "translate",
    "ترجمه": "translate",
    "ترجمه متن و فایل": "translate",
    "sticker": "sticker",
    "sticker_maker": "sticker",
    "استیکر": "sticker",
    "ساخت استیکر": "sticker",
    "gif": "gif",
    "host": "host",
    "sites": "sites",
    "website_host": "host",
    "میزبانی": "host",
    "میزبانی وب سایت": "host",
    "quality": "quality",
    "کیفیت": "quality",
    "بهبود عکس و صدا و ویدیو": "quality",
    "بهبود عکس، صدا و ویدیو": "quality",
    "music": "music_finder",
    "music_finder": "music_finder",
    "آهنگ": "music_finder",
    "پیدا کردن آهنگ": "music_finder",
    "qr": "qrcode_tool",
    "qrcode": "qrcode_tool",
    "qrcode_tool": "qrcode_tool",
    "کیوآر": "qrcode_tool",
    "ساخت و خواندن کد qr": "qrcode_tool",
    "archiver": "archiver",
    "کاهش حجم و فایل فشرده": "archiver",
    "فشرده سازی": "archiver",
    "web_optimizer": "web_optimizer",
    "بهینه سازی وب": "web_optimizer",
    "image_quality": "image_quality",
    "بهبود عکس": "image_quality",
    "video_quality": "video_quality",
    "بهبود ویدیو": "video_quality",
    "audio_quality": "audio_quality",
    "بهبود صدا": "audio_quality",
    "noise": "noise_cancelling",
    "noise_cancelling": "noise_cancelling",
    "حذف نویز": "noise_cancelling",
}

_QUICK_ACTIONS: UserTokenStore[str] = UserTokenStore(ttl_seconds=15 * 60, max_size=1000, token_nbytes=6)


def _quick_normalize(value: str) -> str:
    return " ".join(value.casefold().replace("\u200c", " ").split())


def _quick_alias(value: str) -> str:
    normalized = _quick_normalize(value).lstrip("/")
    return _QUICK_ALIASES.get(normalized, normalized)


def _quick_target_and_args(query: str) -> tuple[str, str]:
    """Resolve the longest quick alias while preserving the user's argument text."""
    clean = query.strip()
    # Keep a case-preserving copy for module arguments while matching the same
    # whitespace/zero-width-joiner rules as the alias table.
    display_clean = " ".join(clean.replace("\u200c", " ").split())
    normalized = display_clean.casefold()
    for alias, target in sorted(_QUICK_ALIASES.items(), key=lambda item: len(_quick_normalize(item[0])), reverse=True):
        normalized_alias = _quick_normalize(alias)
        if normalized == normalized_alias:
            return target, ""
        if normalized.startswith(normalized_alias + " "):
            return target, display_clean[len(normalized_alias):].strip()
    parts = display_clean.split(maxsplit=1)
    return _quick_alias(parts[0]), parts[1].strip() if len(parts) == 2 else ""


async def _send_quick_menu(message: Message, state: FSMContext) -> None:
    from core.group_support import section_buttons

    await clear_state(state)
    await message.answer(
        step_card(
            "⚡",
            "منوی سریع چنته",
            [
                "◈ با «ch» یا «/ch» هر زمان به چهار بخش اصلی چنته برگردید.",
                "◉ اجرای سریع: <code>ch crypto BTC</code>، <code>ch movie Interstellar</code> یا ارسال لینک با <code>ch</code>.",
            ],
            "یک بخش را انتخاب کنید:",
        ),
        reply_markup=section_buttons(),
        parse_mode="HTML",
    )


def _is_plain_quick_invocation(message: Message) -> bool:
    from core.group_support import quick_query

    return quick_query(getattr(message, "text", None)) is not None


def _quick_action_markup(query: str, user_id: int) -> InlineKeyboardMarkup:
    token = _QUICK_ACTIONS.register(user_id, query)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 جستجوی فیلم و سریال", callback_data=f"ch:act:{token}:movie")],
        [InlineKeyboardButton(text="💎 جستجوی بازار", callback_data=f"ch:act:{token}:crypto")],
        [InlineKeyboardButton(text="🧰 باز کردن ابزارها", callback_data=f"ch:act:{token}:tools")],
    ])


@router.callback_query(F.data.startswith("ch:act:"))
async def cb_quick_action(call: CallbackQuery, state: FSMContext) -> None:
    parts = (call.data or "").split(":")
    token = parts[2] if len(parts) > 2 else ""
    action = parts[3] if len(parts) > 3 else ""
    uid = call.from_user.id if call.from_user else 0
    query = _QUICK_ACTIONS.pop(token, uid)
    if query is None or not call.message:
        await call.answer("این میانبر منقضی شده است؛ دوباره ch را بفرستید.", show_alert=True)
        return
    await call.answer()
    if action == "movie":
        await cmd_feature(call.message, state, CommandObject(command="movies", args=query))
    elif action == "crypto":
        await cmd_feature(call.message, state, CommandObject(command="crypto", args=query))
    elif action == "tools":
        await tools(call.message, state, inline=True)


async def _run_quick_query(message: Message, state: FSMContext, raw_query: str) -> None:
    query = raw_query.strip()
    if not query:
        await _send_quick_menu(message, state)
        return

    target, args = _quick_target_and_args(query)

    if target == "menu":
        await _send_quick_menu(message, state)
        return
    if target == "support":
        await clear_state(state)
        mod = importlib.import_module("modules.support.handler")
        await mod.open_tool(message, state)
        return
    if target in {"tools", "movie", "movies", "crypto", "convert", "converter", "sticker", "gif", "file", "download", "voice", "translate", "host", "sites"}:
        await cmd_feature(message, state, CommandObject(command=target, args=args))
        return
    if target in set(TOOL_LABELS) | set(EXTRA_MODULE_ROUTERS):
        await clear_state(state)
        mod = importlib.import_module(f"modules.{target}.handler")
        await mod.open_tool(message, state)
        return

    lowered = _quick_normalize(query)
    if "http://" in lowered or "https://" in lowered:
        await cmd_feature(message, state, CommandObject(command="download", args=query))
        return
    if any(marker in lowered.split() for marker in {"btc", "bitcoin", "eth", "ethereum", "usdt", "bnb", "sol", "xrp", "usd", "دلار", "تومان", "طلا", "سکه", "قیمت"}):
        await cmd_feature(message, state, CommandObject(command="crypto", args=query))
        return

    # Do not silently guess that an unknown phrase is a movie title.
    uid = message.from_user.id if message.from_user else 0
    await clear_state(state)
    await message.answer(
        step_card(
            "⚡",
            "میانبر سریع چنته",
            [
                f"◈ عبارت «{html.escape(query[:120])}» را برای کدام بخش می‌خواهید؟",
                "◉ یکی از مسیرهای زیر را انتخاب کنید تا همان عبارت بدون تکرار ارسال شود.",
            ],
            "یک اقدام را انتخاب کنید:",
        ),
        reply_markup=_quick_action_markup(query, uid),
        parse_mode="HTML",
    )


@router.message(Command("ch", ignore_case=True))
async def cmd_ch(message: Message, state: FSMContext, command: CommandObject) -> None:
    await _run_quick_query(message, state, command.args or "")


@router.message(_is_plain_quick_invocation)
async def plain_ch(message: Message, state: FSMContext) -> None:
    from core.group_support import quick_query

    await _run_quick_query(message, state, quick_query(message.text) or "")



@router.message(F.text == BTN_PREV)
async def prev_menu(message: Message, state: FSMContext) -> None:
    get_state = getattr(state, "get_state", None)
    cur = await get_state() if get_state else None
    step_back = _BACK_HANDLERS.get(cur) if cur else None
    if step_back is not None:
        await step_back(message, state)
        return
    await tools(message, state)


@router.message(F.text == BTN_BACK)
async def back(message: Message, state: FSMContext) -> None:
    from core.group_support import is_group
    if is_group(message):
        await cmd_menu(message, state)
        return
    await clear_state(state)
    await message.answer(
        step_card(
            "🏠",
            "منوی اصلی چنته",
            ["◈ کار قبلی بسته شد و به صفحه اصلی برگشتید."],
            "یکی از ۴ بخش منوی پایین را انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext) -> None:
    from core.group_support import is_group
    if is_group(message):
        await cmd_menu(message, state)
        return
    await clear_state(state)
    await message.answer(
        step_card(
            "📖",
            "راهنمای ساده استفاده از چنته (@ChantehTools_bot)",
            [
                "◈ <b>۱. دسترسی سریع:</b> با <code>ch</code> یا <code>/ch</code> منوی چهار بخش را باز کنید؛ مثلاً <code>ch crypto BTC</code> یا <code>ch movie Interstellar</code>.",
                "◈ <b>۲. دانلود سریع لینک‌ها:</b> هر لینک اینستاگرام، یوتیوب، تیک‌تاک یا لینک مستقیم فایل دارید، بدون رفتن به هیچ منویی مستقیم همین‌جا بفرستید!",
                "◈ <b>۳. فیلم، سریال و انیمه:</b> از دکمه «🎬 فیلم و سریال» نوع نسخه (🔓 بدون سانسور یا 🛡️ با سانسور) را انتخاب کنید، اسم فیلم را بنویسید یا از لیست ترندها انتخاب کنید.",
                "◈ <b>۴. ابزارهای روزمره:</b> از دکمه «🧰 ابزارها» می‌توانید ویس را به متن تبدیل کنید، نویز صدا را بگیرید، کیفیت عکس و ویدیو را بالا ببرید، فایل‌ها را به PDF تبدیل کنید یا آهنگ ناشناس را پیدا کنید.",
                "◈ <b>۵. دعوت دوستان:</b> با دستور /invite لینک دعوت مخصوص خودتان را بگیرید و برای دوستانتان بفرستید.",
                "◈ <b>۶. بازگشت و لغو:</b> هر جا منصرف شدید دکمه آبی «بازگشت»، دکمه قرمز «منوی اصلی» یا دستور /cancel را بزنید.",
            ],
            "یکی از بخش‌های منوی پایین را انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    from core.group_support import is_group
    if is_group(message):
        await cmd_menu(message, state)
        return
    await clear_state(state)
    await message.answer(
        step_card(
            "⏹",
            "عملیات لغو شد",
            ["◈ کار فعلی متوقف شد و به صفحه اصلی برگشتید."],
            "یکی از گزینه‌های منوی اصلی را انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(Command("admin"))
async def admin(message: Message, state: FSMContext | None = None) -> None:
    from core import admin_panel

    await admin_panel.open_admin_dashboard(message, state)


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
                step_card(
                    emoji("error"),
                    "سقف مجاز لینک‌ها پر شد",
                    ["◈ به سقف مجاز لینک‌ها رسیده‌اید. از «لینکسازی ← لینک‌های من» لینک‌های قدیمی را حذف کنید."],
                ),
                parse_mode="HTML",
            )
            return
        await call.message.answer(
            step_card(emoji("error"), "ساخت لینک ناموفق بود", ["◈ لطفاً دوباره تلاش کنید."]),
            parse_mode="HTML",
        )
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
        lang_name = tr_s.LANGUAGES.get(target, target)
        signed = with_signature(step_card("🌐", f"ترجمه ({lang_name})", [html.escape(translated)]))
        if len(signed) > 4096:
            from utils import limit_bypass

            await limit_bypass.send_long_text_sequenced(
                call.message,
                translated,
                title=f"ترجمه ({lang_name})",
            )
        else:
            await call.message.answer(signed, parse_mode="HTML")
    except Exception:
        await call.message.answer(
            step_card(emoji("error"), "ترجمه سریع ناموفق بود", ["◈ از ابزار ترجمه هوشمند دوباره امتحان کنید."]),
            parse_mode="HTML",
        )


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
                "این دستور شناخته نشد",
                [
                    "◈ دستور واردشده در ربات وجود ندارد.",
                    "◉ می‌توانید از دستورهای /start (شروع)، /help (راهنما)، /invite (دعوت دوستان) یا دکمه‌های منوی پایین استفاده کنید.",
                ],
                "یکی از دکمه‌های منوی پایین را انتخاب کنید:",
            ),
            reply_markup=main_menu(),
            parse_mode="HTML",
        )
        return
    if state is not None and ("http://" in raw.lower() or "https://" in raw.lower()):
        from modules.downloader import handler as dl_h, service as dl_s
        from modules.file_fetcher import handler as ff_h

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
            "ابتدا بخش مورد نظرتان را انتخاب کنید",
            [
                "◈ اگر لینک دانلود (اینستاگرام، یوتیوب یا فایل مستقیم) دارید، همان لینک را بفرستید تا خودکار دانلود شود.",
                f"◉ برای بقیه کارها (مثل فیلم و سریال، ترجمه، تبدیل فایل یا قیمت ارز) ابتدا یکی از دکمه‌های منوی پایین مثل «{BTN_TOOLS}» را بزنید.",
            ],
            "یکی از ۴ بخش منوی پایین را انتخاب کنید:",
        ),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


from core import admin_panel as _admin_panel

register_back(_admin_panel.AdminSG.search_user, _admin_panel._back_to_admin_dashboard)
register_back(_admin_panel.AdminSG.add_chat, _admin_panel._back_to_admin_dashboard)
register_back(_admin_panel.AdminSG.direct_id, _admin_panel._back_to_admin_dashboard)
register_back(_admin_panel.AdminSG.change_admin, _admin_panel._back_to_admin_dashboard)
register_back(_admin_panel.AdminSG.broadcast_compose, _admin_panel._back_to_admin_dashboard)
register_back(_admin_panel.AdminSG.reply_ticket, _admin_panel._back_to_admin_dashboard)
register_back(_admin_panel.AdminSG.set_official_channel, _admin_panel._back_to_admin_dashboard)
router.include_router(_admin_panel.router)

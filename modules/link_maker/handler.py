"""Link Maker handler: Chanteh deep links, external URLs, signed forwardable posts with neutral glass URL buttons, and creator controls."""
from __future__ import annotations

import asyncio
import html
import logging
from urllib.parse import quote

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.emoji_helper import emoji
from core.handlers import clear_state, register_back
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from database import db
from modules.link_maker import service
from modules.qrcode_tool import service as qr_service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    glass_box,
    safe_clear_markup,
    safe_copy_btn,
    safe_edit_text,
    step_card,
    tool_card,
)
from utils.queue_manager import run_limited
from utils.tg_files import cleanup, new_workdir, send_path, with_signature

log = logging.getLogger("chanteh.link_maker")
router = Router(name="link_maker")
LABEL = TOOL_LABELS["link_maker"]

BTN_SINGLE = "✨ ساخت لینک تک‌موردی"
BTN_BUNDLE = "📦 ساخت لینک چندموردی (بسته)"
BTN_ATTACH_POST = "📌 قرار دادن لینک زیر پیام"
BTN_EXTERNAL = "🌐 ثبت لینک عمومی"
BTN_MY_LINKS = "📋 لینک‌های من"
BTN_DEFAULT_SIG = "✍️ امضای پیش‌فرض من"
BTN_DONE_BUNDLE = "✅ پایان و ساخت لینک"

BTN_SKIP_TITLE = "⏭ عنوان خودکار"
BTN_POST_PICK_EXISTING = "🔗 انتخاب از لینک‌های من"
BTN_POST_QUICK_CHANTEH = "➕ ساخت سریع لینک چنته"
BTN_POST_CUSTOM_URL = "🌐 وارد کردن لینک دلخواه"
BTN_SUGGEST_GET = "📥 دریافت فایل در چنته"
BTN_SUGGEST_OPEN = "🔗 مشاهده لینک"
BTN_SIG_USE_SAVED = "✅ استفاده از امضای ذخیره‌شده"
BTN_SIG_NONE = "🚫 بدون امضا"
BTN_SIG_CLEAR = "🗑 حذف امضای پیش‌فرض"

_MENU_BUTTONS = [
    BTN_SINGLE,
    BTN_BUNDLE,
    BTN_ATTACH_POST,
    BTN_EXTERNAL,
    BTN_MY_LINKS,
    BTN_DEFAULT_SIG,
]
_MENU_BTNS = set(_MENU_BUTTONS)
_POST_SOURCE_BTNS = {BTN_POST_PICK_EXISTING, BTN_POST_QUICK_CHANTEH, BTN_POST_CUSTOM_URL}
_BUNDLE_LOCKS: dict[int, asyncio.Lock] = {}


def _bundle_lock(uid: int) -> asyncio.Lock:
    lock = _BUNDLE_LOCKS.get(uid)
    if lock is None:
        if len(_BUNDLE_LOCKS) > 2000:
            _BUNDLE_LOCKS.clear()
        lock = asyncio.Lock()
        _BUNDLE_LOCKS[uid] = lock
    return lock


class LinkMakerSG(StatesGroup):
    menu = State()
    single = State()
    bundle = State()
    external_url = State()
    external_title = State()
    edit_meta = State()
    default_sig = State()
    # 4-step «قرار دادن لینک زیر پیام» flow
    post_link_source = State()
    post_quick_bundle = State()
    post_custom_url = State()
    post_btn_text = State()
    post_signature = State()
    post_content = State()


# ---------- Telegram Message Extraction, Card Formatting & Delivery Helpers (UI Layer) ----------


def extract_item_from_message(message) -> dict | None:
    """Extract Telegram `file_id` / text metadata from an incoming Message without saving anything to disk."""
    caption = (getattr(message, "caption", None) or "").strip() or None
    if getattr(message, "photo", None):
        return {"item_type": "photo", "file_id": message.photo[-1].file_id, "text_content": caption, "file_name": None}
    if getattr(message, "video", None):
        v = message.video
        return {"item_type": "video", "file_id": v.file_id, "text_content": caption, "file_name": getattr(v, "file_name", None)}
    if getattr(message, "audio", None):
        a = message.audio
        return {"item_type": "audio", "file_id": a.file_id, "text_content": caption, "file_name": getattr(a, "file_name", None) or getattr(a, "title", None)}
    if getattr(message, "voice", None):
        return {"item_type": "voice", "file_id": message.voice.file_id, "text_content": caption, "file_name": None}
    if getattr(message, "document", None):
        d = message.document
        return {"item_type": "document", "file_id": d.file_id, "text_content": caption, "file_name": getattr(d, "file_name", None)}
    if getattr(message, "animation", None):
        an = message.animation
        return {"item_type": "animation", "file_id": an.file_id, "text_content": caption, "file_name": getattr(an, "file_name", None)}
    if getattr(message, "video_note", None):
        return {"item_type": "video_note", "file_id": message.video_note.file_id, "text_content": None, "file_name": None}
    if getattr(message, "sticker", None):
        return {"item_type": "sticker", "file_id": message.sticker.file_id, "text_content": None, "file_name": None}
    text = (getattr(message, "text", None) or "").strip()
    if text:
        return {"item_type": "text", "file_id": None, "text_content": text[: service.MAX_TEXT_LEN], "file_name": None}
    return None


def format_link_card(
    url: str,
    title: str,
    item_count: int,
    *,
    is_active: bool = True,
    views: int = 0,
    description: str = "",
    external_url: str = "",
) -> str:
    """Format a BiDi-safe frosted-glass link card for both Chanteh deep links and external URLs."""
    state_badge = "🟢 فعال" if is_active else "🔒 غیرفعال"
    if external_url:
        kind_txt = "لینک عمومی / خارجی"
    elif item_count > 1:
        kind_txt = f"بسته اختصاصی چنته ({item_count} مورد)"
    else:
        kind_txt = "تک‌موردی (اختصاصی چنته)"

    lines = [
        f"🏷 <b>عنوان:</b> {html.escape(title or 'بدون عنوان')}",
        f"📦 <b>نوع:</b> {kind_txt}",
        f"◉ <b>وضعیت:</b> {state_badge}  |  👁 <b>بازدید:</b> <code>{views}</code>",
    ]
    if description.strip():
        lines.append(f"📝 <b>توضیحات:</b> {html.escape(description.strip())}")

    return (
        f"🔗 <b>لینک اشتراکی شما آماده است</b>\n\n"
        f"{glass_box(lines)}\n\n"
        f"<code>{html.escape(url)}</code>"
    )


def url_post_kb(button_text: str, url: str) -> InlineKeyboardMarkup:
    """Build a strictly neutral glass inline URL button (NO custom color, NO signature on button)."""
    clean_text = (button_text or "🔗 مشاهده لینک").strip()[: service.MAX_BUTTON_TEXT_LEN] or "🔗 مشاهده لینک"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=clean_text, url=url)]])


async def send_post_with_url_button(
    message,
    item: dict,
    *,
    button_text: str,
    url: str,
    signature: str = "",
) -> bool:
    """Send a clean forwardable post: signature INSIDE message text/caption, neutral glass URL button BELOW."""
    itype = item.get("item_type") or ""
    if itype not in service.SUPPORTED_POST_TYPES:
        return False

    kb = url_post_kb(button_text, url)
    raw_text = item.get("text_content") or ""
    fid = item.get("file_id")

    if itype == "text":
        body = service.compose_signed_text(raw_text, signature, max_len=4096)
        if not body:
            return False
        await message.answer(body, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        return True

    if not fid:
        return False
    cap = service.compose_signed_text(raw_text, signature, max_len=1024) or None

    if itype == "photo":
        await message.answer_photo(fid, caption=cap, reply_markup=kb, parse_mode="HTML")
    elif itype == "video":
        await message.answer_video(fid, caption=cap, reply_markup=kb, parse_mode="HTML")
    elif itype == "audio":
        await message.answer_audio(fid, caption=cap, reply_markup=kb, parse_mode="HTML")
    elif itype == "voice":
        await message.answer_voice(fid, caption=cap, reply_markup=kb, parse_mode="HTML")
    elif itype == "animation":
        await message.answer_animation(fid, caption=cap, reply_markup=kb, parse_mode="HTML")
    else:
        await message.answer_document(fid, caption=cap, reply_markup=kb, parse_mode="HTML")
    return True


async def deliver_item(message, item: dict) -> None:
    """Deliver a single stored item directly via Telegram `file_id` (zero local disk I/O)."""
    itype = item["item_type"]
    fid = item.get("file_id")
    raw_text = item.get("text_content") or ""

    if itype == "text":
        body = with_signature(html.escape(raw_text) or "(متن خالی)")
        if len(body) > 4096:
            from utils import limit_bypass

            await limit_bypass.send_long_text_sequenced(message, raw_text, title="متن اشتراکی چنته")
            return
        await message.answer(body, parse_mode="HTML")
        return

    cap = with_signature(html.escape(raw_text), max_len=1024) if raw_text else with_signature("", max_len=1024)
    if itype == "photo" and fid:
        await message.answer_photo(fid, caption=cap, parse_mode="HTML")
    elif itype == "video" and fid:
        await message.answer_video(fid, caption=cap, parse_mode="HTML")
    elif itype == "audio" and fid:
        await message.answer_audio(fid, caption=cap, parse_mode="HTML")
    elif itype == "voice" and fid:
        await message.answer_voice(fid, caption=cap, parse_mode="HTML")
    elif itype == "animation" and fid:
        await message.answer_animation(fid, caption=cap, parse_mode="HTML")
    elif itype == "video_note" and fid:
        await message.answer_video_note(fid)
    elif itype == "sticker" and fid:
        await message.answer_sticker(fid)
    elif fid:
        await message.answer_document(fid, caption=cap, parse_mode="HTML")


async def deliver_link(message, token: str) -> str:
    """Resolve `token` via pure service and deliver frosted-glass info card + stored items via `file_id`."""
    status, link = await service.resolve_link_for_delivery(token)
    if status == "not_found" or not link:
        await message.answer(
            "⚠️ این لینک وجود ندارد یا توسط سازنده به‌صورت دائمی حذف شده است.",
            parse_mode="HTML",
        )
        return "not_found"
    if status == "disabled":
        await message.answer(
            "🔒 این لینک در حال حاضر توسط سازنده غیرفعال شده و محتوای آن قابل مشاهده نیست.",
            parse_mode="HTML",
        )
        return "disabled"

    views_now = int(link.get("views") or 0)
    items = link["items"]
    ext_url = (link.get("external_url") or "").strip()
    title = html.escape(link["title"] or "محتوای اشتراکی")
    desc = (link.get("description") or "").strip()

    if ext_url:
        info_lines = [
            f"🏷 <b>عنوان:</b> {title}",
            "🌐 <b>نوع:</b> لینک عمومی / خارجی",
            f"👁 <b>بازدید:</b> <code>{views_now}</code>",
        ]
        if desc:
            info_lines.append(f"📝 <b>توضیحات:</b> {html.escape(desc)}")
        info_lines.append("💡 <b>راهنما:</b> برای باز کردن مقصد روی دکمه شیشه‌ای زیر بزنید.")
        await message.answer(
            f"🌐  <b>{bidi_safe('لینک اشتراکی چنته')}</b>\n\n{glass_box(info_lines)}",
            reply_markup=url_post_kb("🔗 باز کردن لینک", ext_url),
            parse_mode="HTML",
        )
        return "ok"

    breakdown = service.describe_items_breakdown(items)
    info_lines = [
        f"🏷 <b>عنوان:</b> {title}",
        f"📊 <b>محتویات:</b> {len(items)} مورد ({breakdown})",
        f"👁 <b>بازدید:</b> <code>{views_now}</code>",
    ]
    if desc:
        info_lines.append(f"📝 <b>توضیحات:</b> {html.escape(desc)}")
    from utils import limit_bypass

    use_sequenced = len(items) > limit_bypass.get_item_threshold()
    guide = (
        "💡 <b>راهنما:</b> به دلیل تعداد بالای فایل‌ها، آیتم‌ها به‌صورت مرحله‌ای با حذف خودکار ارسال می‌شوند تا چت شلوغ نشود."
        if use_sequenced
        else "💡 <b>راهنما:</b> محتوای کامل این لینک بلافاصله در ادامه ارسال می‌شود."
    )
    info_lines.append(guide)

    await message.answer(
        f"📦  <b>{bidi_safe('محتوای لینک اشتراکی چنته')}</b>\n\n{glass_box(info_lines)}",
        parse_mode="HTML",
    )
    if use_sequenced:
        await limit_bypass.deliver_items_sequenced(message, items, title=link["title"] or "بسته اشتراکی چنته")
    else:
        for item in items:
            await deliver_item(message, item)
    return "ok"


def link_card_kb(token: str, url: str, is_active: bool = True) -> InlineKeyboardMarkup:
    """Clean neutral link management buttons (strict color rule: no color outside Back/Home)."""
    share_url = f"https://t.me/share/url?url={quote(url, safe='')}&text={quote('محتوای اشتراکی از چنته 🔗', safe='')}"
    toggle_text = "⏸ غیرفعال کردن" if is_active else "▶️ فعال‌سازی مجدد"
    copy_btn = safe_copy_btn("📋 کپی سریع لینک", url, allow_truncate=False)
    top_row = [copy_btn, InlineKeyboardButton(text="📤 اشتراک‌گذاری", url=share_url)] if copy_btn else [InlineKeyboardButton(text="📤 اشتراک‌گذاری", url=share_url)]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            top_row,
            [
                InlineKeyboardButton(text="📌 قرار دادن زیر پیام", callback_data=f"lm:post:{token}"),
                InlineKeyboardButton(text="📝 عنوان و توضیح", callback_data=f"lm:meta:{token}"),
            ],
            [
                InlineKeyboardButton(text="📱 ساخت QR لینک", callback_data=f"lm:qr:{token}"),
                InlineKeyboardButton(text=toggle_text, callback_data=f"lm:tog:{token}"),
            ],
            [
                InlineKeyboardButton(text="🗑 حذف دائم", callback_data=f"lm:del:{token}"),
            ],
        ]
    )


def _menu_inline_kb() -> InlineKeyboardMarkup:
    """100% neutral Inline dashboard for Link Maker (Reply carries ONLY Back/Home)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=BTN_SINGLE, callback_data="lm:menu:single"),
                InlineKeyboardButton(text=BTN_BUNDLE, callback_data="lm:menu:bundle"),
            ],
            [
                InlineKeyboardButton(text=BTN_ATTACH_POST, callback_data="lm:menu:post"),
                InlineKeyboardButton(text=BTN_EXTERNAL, callback_data="lm:menu:ext"),
            ],
            [
                InlineKeyboardButton(text=BTN_MY_LINKS, callback_data="lm:menu:mine"),
                InlineKeyboardButton(text=BTN_DEFAULT_SIG, callback_data="lm:menu:sig"),
            ],
        ]
    )


def _post_source_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=BTN_POST_PICK_EXISTING, callback_data="lm:psrc:existing")],
            [
                InlineKeyboardButton(text=BTN_POST_QUICK_CHANTEH, callback_data="lm:psrc:quick"),
                InlineKeyboardButton(text=BTN_POST_CUSTOM_URL, callback_data="lm:psrc:url"),
            ],
        ]
    )


def _post_btn_suggest_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=BTN_SUGGEST_GET, callback_data="lm:pbtn:get"),
                InlineKeyboardButton(text=BTN_SUGGEST_OPEN, callback_data="lm:pbtn:open"),
            ]
        ]
    )


def _post_sig_inline_kb(has_saved: bool) -> InlineKeyboardMarkup:
    row: list[InlineKeyboardButton] = []
    if has_saved:
        row.append(InlineKeyboardButton(text=BTN_SIG_USE_SAVED, callback_data="lm:psig:saved"))
    row.append(InlineKeyboardButton(text=BTN_SIG_NONE, callback_data="lm:psig:none"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def _bundle_done_inline_kb(quick: bool = False) -> InlineKeyboardMarkup:
    cb = "lm:qbundle:done" if quick else "lm:bundle:done"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=BTN_DONE_BUNDLE, callback_data=cb)]]
    )


async def _show_menu(message: Message, state: FSMContext) -> None:
    await state.update_data(bundle_items=[], quick_bundle_items=[])
    await state.set_state(LinkMakerSG.menu)
    # Message 1: Main glass tool_card sets Back/Home-only Reply keyboard
    await message.answer(
        tool_card(
            emoji("link"),
            "ساخت لینک برای اشتراک‌گذاری",
            "برای متن یا فایل‌هایتان یک لینک بسازید تا دیگران با باز کردن آن، محتوا را از همین ربات دریافت کنند.",
            [
                "<b>لینک اختصاصی چنته</b> (تک‌موردی یا بسته تا ۲۰ آیتم) با ذخیره شناسه تلگرام بدون اشغال فضای سرور و نمایش کارت کامل به گیرنده",
                "<b>لینک عمومی دلخواه</b> برای ثبت و استفاده از هر آدرس اینترنتی معتبر در کنار لینک‌های چنته",
                "<b>قرار دادن لینک زیر پیام</b>: ساخت پست آماده فوروارد با امضا داخل متن/کپشن و دکمه شیشه‌ای خنثی زیر پیام",
                "ذخیره <b>امضای پیش‌فرض</b> در حافظه چنته + مدیریت کامل و آمار بازدید در «لینک‌های من»",
            ],
            f"تا {service.MAX_BUNDLE_ITEMS} آیتم در هر بسته و حداکثر {service.MAX_LINKS_PER_USER} لینک فعال برای هر کاربر.",
            "عملیات مورد نظر را از پنل شیشه‌ای زیر انتخاب کنید:",
            breadcrumb="🏠 منو › 🧰 ابزارها › 🔗 لینکسازی",
            send_now="«ساخت لینک» را بزنید؛ سپس متن یا فایل مورد نظرتان را بفرستید",
            example="عکس، ویدیو، PDF، متن دلخواه یا لینک <code>https://example.com</code>",
            output="لینک اشتراکی اختصاصی چنته همراه با کارت آمار، دکمه کپی، QR Code و امکان قرار دادن زیر پیام",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )
    # Message 2: 100% neutral Inline action menu
    await message.answer(
        step_card(
            "⚙️",
            "منوی عملیات لینکسازی",
            ["◈ همه امکانات ساخت لینک، دکمه شیشه‌ای زیر پیام و مدیریت لینک‌ها در یک نگاه:"],
            "گزینه دلخواه را بزنید:",
        ),
        reply_markup=_menu_inline_kb(),
        parse_mode="HTML",
    )


async def _prompt_external_url(message: Message, state: FSMContext) -> None:
    await state.set_state(LinkMakerSG.external_url)
    await message.answer(
        step_card(
            "🌐",
            "ثبت لینک عمومی / دلخواه",
            [
                "◈ <b>کاربرد:</b> هر لینک عمومی معتبر (وب‌سایت، کانال تلگرام، اینستاگرام، یوتیوب و…) را ثبت کنید تا همیشه در «لینک‌های من» آماده باشد.",
                "○ <b>قالب مجاز:</b> آدرس‌های معتبر با <code>https://</code> یا <code>http://</code> (یا دامنه کامل مثل <code>t.me/ChantehTools_bot</code>).",
            ],
            "لینک عمومی مورد نظر را ارسال کنید:",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )


async def _prompt_post_source(message: Message, state: FSMContext) -> None:
    await state.update_data(quick_bundle_items=[])
    await state.set_state(LinkMakerSG.post_link_source)
    await message.answer(
        step_card(
            "📌",
            "قرار دادن لینک زیر پیام — گام ۱ از ۴ (انتخاب لینک)",
            [
                "◈ می‌توانید از <b>لینک‌های ساخته‌شده در چنته</b> استفاده کنید، همین الان یک <b>لینک جدید چنته</b> بسازید، یا هر <b>لینک عمومی دلخواه</b> را وارد کنید.",
                "◉ نکته: همچنین می‌توانید همین‌جا مستقیماً یک آدرس اینترنتی معتبر بفرستید.",
            ],
            "منبع لینک را از دکمه‌های زیر انتخاب کنید یا لینک دلخواه را بفرستید:",
        ),
        reply_markup=_post_source_inline_kb(),
        parse_mode="HTML",
    )


async def _prompt_post_btn_text(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    target_url = data.get("post_url") or ""
    link_title = data.get("post_link_title") or ""
    lines = [
        f"🔗 <b>لینک انتخاب‌شده:</b> <code>{html.escape(target_url)}</code>",
    ]
    if link_title:
        lines.insert(0, f"🏷 <b>عنوان لینک:</b> {html.escape(link_title)}")
    lines.append(f"◈ متنی را وارد کنید که روی <b>دکمه شیشه‌ای زیر پیام</b> نمایش داده شود (حداکثر {service.MAX_BUTTON_TEXT_LEN} کاراکتر).")
    await state.set_state(LinkMakerSG.post_btn_text)
    await message.answer(
        step_card(
            "🔘",
            "قرار دادن لینک زیر پیام — گام ۲ از ۴ (عنوان دکمه شیشه‌ای)",
            lines,
            "عنوان دکمه را بنویسید یا یکی از پیشنهادهای شیشه‌ای زیر را بزنید:",
        ),
        reply_markup=_post_btn_suggest_inline_kb(),
        parse_mode="HTML",
    )


async def _prompt_post_signature(message: Message, state: FSMContext, *, user_id: int | None = None) -> None:
    uid = user_id if user_id is not None else (message.from_user.id if message.from_user else 0)
    saved_sig = await db.user_signature_get(uid)
    await state.set_state(LinkMakerSG.post_signature)
    lines = [
        "◈ امضای شما به‌صورت مرتب <b>داخل متن یا کپشن پیام</b> (در انتهای پیام) قرار می‌گیرد و روی دکمه شیشه‌ای نوشته نمی‌شود.",
        "◉ هر امضای جدیدی که اینجا بنویسید، به‌صورت خودکار به‌عنوان <b>امضای پیش‌فرض</b> شما در چنته ذخیره می‌شود.",
    ]
    if saved_sig:
        lines.append(f"✍️ <b>امضای ذخیره‌شده فعلی:</b> <code>{html.escape(saved_sig)}</code>")
    await message.answer(
        step_card(
            "✍️",
            "قرار دادن لینک زیر پیام — گام ۳ از ۴ (امضای داخل پیام)",
            lines,
            "متن امضای جدید را بفرستید یا یکی از دکمه‌های زیر را بزنید:",
        ),
        reply_markup=_post_sig_inline_kb(bool(saved_sig)),
        parse_mode="HTML",
    )


async def _prompt_post_content(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    target_url = data.get("post_url") or ""
    btn_text = data.get("post_btn_text") or BTN_SUGGEST_OPEN
    sig = (data.get("post_signature") or "").strip()
    sig_display = f"<code>{html.escape(sig)}</code>" if sig else "بدون امضا"
    await state.set_state(LinkMakerSG.post_content)
    await message.answer(
        step_card(
            "📨",
            "قرار دادن لینک زیر پیام — گام ۴ از ۴ (ارسال پیام یا رسانه)",
            [
                f"🔗 <b>لینک دکمه:</b> <code>{html.escape(target_url)}</code>",
                f"🔘 <b>متن دکمه شیشه‌ای:</b> {html.escape(btn_text)}",
                f"✍️ <b>امضای داخل پیام:</b> {sig_display}",
                "",
                "◈ هر <b>متن، عکس، ویدیو، فایل، صوت، ویس یا گیف</b> بفرستید تا نسخه تمیز و آماده فوروارد با دکمه شیشه‌ای زیر آن تحویل بگیرید.",
            ],
            "پیام یا رسانه مورد نظر را ارسال کنید:",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )


register_back(LinkMakerSG.single, _show_menu)
register_back(LinkMakerSG.bundle, _show_menu)
register_back(LinkMakerSG.external_url, _show_menu)
register_back(LinkMakerSG.external_title, _prompt_external_url)
register_back(LinkMakerSG.edit_meta, _show_menu)
register_back(LinkMakerSG.default_sig, _show_menu)
register_back(LinkMakerSG.post_link_source, _show_menu)
register_back(LinkMakerSG.post_quick_bundle, _prompt_post_source)
register_back(LinkMakerSG.post_custom_url, _prompt_post_source)
register_back(LinkMakerSG.post_btn_text, _prompt_post_source)
register_back(LinkMakerSG.post_signature, _prompt_post_btn_text)
register_back(LinkMakerSG.post_content, _prompt_post_signature)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_menu(message, state)


@router.message(LinkMakerSG.menu, F.text == BTN_SINGLE)
async def pick_single(message: Message, state: FSMContext) -> None:
    await state.set_state(LinkMakerSG.single)
    await message.answer(
        step_card(
            "✨",
            "ساخت لینک تک‌موردی (اختصاصی چنته)",
            [
                "◈ <b>کاربرد:</b> یک متن، عکس، ویدیو، ویس، فایل صوتی یا سند بفرستید تا بلافاصله لینک اختصاصی آن ساخته شود.",
                "◉ پس از ساخت می‌توانید عنوان/توضیح اضافه کنید یا مستقیماً دکمه شیشه‌ای آن را زیر پیام قرار دهید.",
                "○ <b>محدودیت:</b> متن تا ۳۸۰۰ کاراکتر؛ بدون اشغال هارد سرور.",
            ],
            "محتوای خود را ارسال کنید:",
        ),
        reply_markup=grid([]),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.menu, F.text == BTN_BUNDLE)
async def pick_bundle(message: Message, state: FSMContext) -> None:
    await state.update_data(bundle_items=[])
    await state.set_state(LinkMakerSG.bundle)
    await message.answer(
        step_card(
            "📦",
            "ساخت لینک چندموردی (بسته اختصاصی چنته)",
            [
                "◈ <b>کاربرد:</b> چند عکس، ویدیو، فایل، ویس یا متن را پشت‌سرهم بفرستید تا همه داخل <b>یک لینک واحد</b> قرار گیرند.",
                "◉ وقتی کاربر لینک را باز کند، کارت مشخصات کامل به همراه تمام فایل‌ها و پیام‌ها برایش ارسال می‌شود.",
                f"○ <b>محدودیت:</b> حداکثر {service.MAX_BUNDLE_ITEMS} مورد در هر بسته.",
            ],
            f"آیتم‌ها را بفرستید و در پایان «{BTN_DONE_BUNDLE}» را بزنید:",
        ),
        reply_markup=_bundle_done_inline_kb(quick=False),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.menu, F.text == BTN_EXTERNAL)
async def pick_external(message: Message, state: FSMContext) -> None:
    await _prompt_external_url(message, state)


@router.message(LinkMakerSG.menu, F.text == BTN_ATTACH_POST)
async def pick_attach_post(message: Message, state: FSMContext) -> None:
    await _prompt_post_source(message, state)


@router.message(LinkMakerSG.menu, F.text == BTN_DEFAULT_SIG)
async def pick_default_sig(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    saved = await db.user_signature_get(uid)
    await state.set_state(LinkMakerSG.default_sig)
    lines = [
        "◈ این امضا در بخش «قرار دادن لینک زیر پیام» برای استفاده سریع در دسترس خواهد بود و <b>داخل متن یا کپشن پیام</b> قرار می‌گیرد.",
        f"✍️ <b>امضای فعلی:</b> {f'<code>{html.escape(saved)}</code>' if saved else 'هنوز تنظیم نشده است.'}",
        f"○ <b>محدودیت:</b> حداکثر {service.MAX_SIGNATURE_LEN} کاراکتر.",
    ]
    kb = (
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=BTN_SIG_CLEAR, callback_data="lm:sig:clear")]]
        )
        if saved
        else grid([], placeholder="متن امضای پیش‌فرض خود را بفرستید…")
    )
    await message.answer(
        step_card("✍️", "مدیریت امضای پیش‌فرض", lines, "متن امضای دلخواه خود را ارسال کنید:"),
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.default_sig, F.text == BTN_SIG_CLEAR)
async def clear_default_sig(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    await db.user_signature_set(uid, "")
    await message.answer(
        step_card(emoji("ok"), "امضای پیش‌فرض حذف شد", ["◈ امضای ذخیره‌شده شما با موفقیت پاک شد."]),
        parse_mode="HTML",
    )
    await _show_menu(message, state)


@router.message(LinkMakerSG.default_sig, ~F.text.in_(MENU_TEXTS | {BTN_SIG_CLEAR}))
async def save_default_sig(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    if not raw:
        await message.answer(
            step_card(emoji("error"), "ورودی معتبر نیست", ["◈ لطفاً متن امضا را به‌صورت پیام متنی ارسال کنید."]),
            parse_mode="HTML",
        )
        return
    uid = message.from_user.id if message.from_user else 0
    clean = raw[:service.MAX_SIGNATURE_LEN]
    await db.user_signature_set(uid, clean)
    await message.answer(
        step_card(emoji("ok"), "امضای پیش‌فرض ذخیره شد", [f"<code>{html.escape(clean)}</code>"]),
        parse_mode="HTML",
    )
    await _show_menu(message, state)


async def _build_my_links_view(uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    links = await db.link_list_by_creator(uid, limit=15)
    if not links:
        return (
            step_card(
                "📋",
                "لینک‌های شما",
                [
                    "◈ شما هنوز هیچ لینکی نساخته‌اید.",
                    "◉ برای ساخت اولین لینک، یکی از گزینه‌های منوی لینکسازی را انتخاب کنید.",
                ],
            ),
            None,
        )
    lines: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []
    for idx, lk in enumerate(links, 1):
        badge = "🟢" if lk["is_active"] else "🔒"
        title = html.escape(lk["title"] or "بدون عنوان")
        url = service.link_target_url(lk)
        kind_tag = "🌐 عمومی" if lk.get("external_url") else f"{lk['item_count']} مورد"
        lines.append(
            f"{idx}. {badge} <b>{title}</b> ({kind_tag} | 👁 {lk['views']})\n"
            f"   <code>{html.escape(url)}</code>"
        )
        tog_lbl = f"{idx}. {'⏸ غیرفعال' if lk['is_active'] else '▶️ فعال'}"
        rows.append(
            [
                InlineKeyboardButton(text=f"{idx}. 📌 زیر پیام", callback_data=f"lm:post:{lk['token']}"),
                InlineKeyboardButton(text=tog_lbl, callback_data=f"lm:tog:{lk['token']}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(text=f"{idx}. 📱 QR", callback_data=f"lm:qr:{lk['token']}"),
                InlineKeyboardButton(text=f"{idx}. 🗑 حذف", callback_data=f"lm:del:{lk['token']}"),
            ]
        )
    return step_card("📋", f"لینک‌های شما ({len(links)} مورد اخیر)", lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(LinkMakerSG.menu, F.text == BTN_MY_LINKS)
async def show_my_links(message: Message, state: FSMContext, *, user_id: int | None = None) -> None:
    uid = user_id if user_id is not None else (message.from_user.id if message.from_user else 0)
    text, kb = await _build_my_links_view(uid)
    if len(text) > 4096:
        from utils import limit_bypass

        await limit_bypass.send_long_text_sequenced(message, text, title="فهرست لینک‌های من", strip_html=True)
        if kb:
            await message.answer("⚙️ <b>دکمه‌های مدیریت لینک‌ها:</b>", reply_markup=kb, parse_mode="HTML")
        return
    await message.answer(
        text,
        reply_markup=kb or _menu_inline_kb(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@router.message(LinkMakerSG.menu, ~F.text.in_(MENU_TEXTS | _MENU_BTNS))
async def invalid_menu(message: Message) -> None:
    await message.answer(
        f"{emoji('error')} لطفاً یکی از گزینه‌های شیشه‌ای لینکسازی را انتخاب کنید.",
        reply_markup=_menu_inline_kb(),
        parse_mode="HTML",
    )


# ---------- Single & Bundle Chanteh Deep Links ----------


@router.message(LinkMakerSG.single, ~F.text.in_(MENU_TEXTS))
async def receive_single_item(message: Message, state: FSMContext) -> None:
    item = extract_item_from_message(message)
    if not item:
        await message.answer(
            f"{emoji('error')} لطفاً یک متن، عکس، ویدیو، ویس، فایل صوتی یا سند بفرستید.",
            parse_mode="HTML",
        )
        return
    uid = message.from_user.id if message.from_user else 0
    try:
        token, url = await service.create_link(uid, [item])
    except ValueError as exc:
        if "link_limit_reached" in str(exc):
            await message.answer(
                f"{emoji('error')} به سقف مجاز ({service.MAX_LINKS_PER_USER} لینک) رسیده‌اید. "
                "از «📋 لینک‌های من» لینک‌های قدیمی را حذف کنید.",
                parse_mode="HTML",
            )
            return
        await message.answer(f"{emoji('error')} ساخت لینک ناموفق بود.", parse_mode="HTML")
        return

    title = service.summarize_items([item])
    await message.answer(
        format_link_card(url, title, 1, is_active=True, views=0),
        reply_markup=link_card_kb(token, url, is_active=True),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.bundle, F.text == BTN_DONE_BUNDLE)
async def finish_bundle(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    async with _bundle_lock(uid):
        data = await state.get_data()
        items = list(data.get("bundle_items") or [])
        if not items:
            await message.answer(f"{emoji('error')} هنوز هیچ محتوایی نفرستاده‌اید.", parse_mode="HTML")
            return
        await state.update_data(bundle_items=[])
    try:
        token, url = await service.create_link(uid, items)
    except ValueError as exc:
        if "link_limit_reached" in str(exc):
            await message.answer(
                f"{emoji('error')} به سقف مجاز ({service.MAX_LINKS_PER_USER} لینک) رسیده‌اید. "
                "ابتدا از «📋 لینک‌های من» یک لینک قدیمی را حذف کنید.",
                parse_mode="HTML",
            )
            return
        await message.answer(f"{emoji('error')} ساخت لینک بسته ناموفق بود.", parse_mode="HTML")
        return

    title = service.summarize_items(items)
    await message.answer(
        format_link_card(url, title, len(items), is_active=True, views=0),
        reply_markup=link_card_kb(token, url, is_active=True),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.bundle, ~F.text.in_(MENU_TEXTS | {BTN_DONE_BUNDLE}))
async def receive_bundle_item(message: Message, state: FSMContext) -> None:
    item = extract_item_from_message(message)
    if not item:
        await message.answer(f"{emoji('error')} نوع محتوای ارسال‌شده پشتیبانی نمی‌شود.", parse_mode="HTML")
        return
    uid = message.from_user.id if message.from_user else 0
    async with _bundle_lock(uid):
        items = list((await state.get_data()).get("bundle_items") or [])
        if len(items) >= service.MAX_BUNDLE_ITEMS:
            await message.answer(
                step_card(
                    emoji("error"),
                    "سقف تعداد آیتم‌های بسته پر شد",
                    [f"◈ حداکثر {service.MAX_BUNDLE_ITEMS} آیتم در هر بسته مجاز است."],
                    f"دکمه «{BTN_DONE_BUNDLE}» را بزنید:",
                ),
                reply_markup=_bundle_done_inline_kb(quick=False),
                parse_mode="HTML",
            )
            return
        items.append(item)
        await state.update_data(bundle_items=items)
    await message.answer(
        step_card(
            emoji("ok"),
            f"مورد {len(items)} به بسته اضافه شد",
            [f"◈ {html.escape(service.summarize_items([item]))}"],
            f"مورد بعدی را بفرستید یا دکمه «{BTN_DONE_BUNDLE}» را بزنید:",
        ),
        reply_markup=_bundle_done_inline_kb(quick=False),
        parse_mode="HTML",
    )


# ---------- External / Public URL Registration ----------


async def _finalize_external_link(
    message: Message,
    state: FSMContext,
    uid: int,
    pending_url: str,
    title: str = "",
    description: str = "",
) -> None:
    try:
        token, url = await service.create_external_link(uid, pending_url, title or None, description=description)
    except ValueError as exc:
        if "link_limit_reached" in str(exc):
            await message.answer(
                step_card(
                    emoji("error"),
                    "سقف مجاز لینک‌ها پر شد",
                    [
                        f"◈ به سقف مجاز ({service.MAX_LINKS_PER_USER} لینک) رسیده‌اید.",
                        "◉ ابتدا از «📋 لینک‌های من» یک لینک قدیمی را حذف کنید.",
                    ],
                ),
                parse_mode="HTML",
            )
            return
        await message.answer(
            step_card(emoji("error"), "ثبت لینک ناموفق بود", ["◈ لطفاً دوباره تلاش کنید."]),
            parse_mode="HTML",
        )
        return

    link = await db.link_get(token)
    saved_title = (link or {}).get("title") or title or url
    await message.answer(
        format_link_card(
            url,
            saved_title,
            0,
            is_active=True,
            views=0,
            description=description,
            external_url=url,
        ),
        reply_markup=link_card_kb(token, url, is_active=True),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await _show_menu(message, state)


@router.callback_query(F.data == "lm:ext:skip")
async def cb_skip_external_title(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    pending_url = data.get("pending_external_url") or ""
    if not pending_url:
        await call.answer("لینک منقضی شده؛ دوباره وارد کنید.", show_alert=True)
        return
    await state.update_data(pending_external_url=None)
    await call.answer("ثبت با عنوان خودکار…")
    await safe_clear_markup(call)
    uid = call.from_user.id if call.from_user else 0
    if call.message:
        await _finalize_external_link(call.message, state, uid, pending_url)


@router.message(LinkMakerSG.external_url, ~F.text.in_(MENU_TEXTS))
async def receive_external_url(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    url = service.normalize_external_url(raw)
    if not url:
        await message.answer(
            step_card(
                emoji("error"),
                "لینک واردشده معتبر نیست",
                ["◈ لطفاً یک آدرس عمومی معتبر با <code>https://</code> ارسال کنید."],
            ),
            parse_mode="HTML",
        )
        return
    await state.update_data(pending_external_url=url)
    await state.set_state(LinkMakerSG.external_title)
    await message.answer(
        step_card(
            "🏷",
            "عنوان و توضیح لینک عمومی (اختیاری)",
            [
                f"🌐 <b>لینک ثبت‌شده:</b> <code>{html.escape(url)}</code>",
                "◈ می‌توانید فقط یک عنوان بنویسید، یا با خط عمودی عنوان و توضیح را جدا کنید:\n<code>عنوان لینک | توضیح کوتاه اختیاری</code>",
            ],
            f"عنوان را بفرستید یا دکمه «{BTN_SKIP_TITLE}» را بزنید:",
        ),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=BTN_SKIP_TITLE, callback_data="lm:ext:skip")]]
        ),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.external_title, ~F.text.in_(MENU_TEXTS))
async def receive_external_title(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    data = await state.get_data()
    pending_url = data.get("pending_external_url") or ""
    if not pending_url:
        await _prompt_external_url(message, state)
        return
    title = ""
    description = ""
    if raw and raw != BTN_SKIP_TITLE:
        if "|" in raw:
            t_part, d_part = raw.split("|", 1)
            title, description = t_part.strip(), d_part.strip()
        else:
            title = raw
    uid = message.from_user.id if message.from_user else 0
    await _finalize_external_link(message, state, uid, pending_url, title, description)


# ---------- Edit Title / Description for an Existing Link ----------


@router.message(LinkMakerSG.edit_meta, ~F.text.in_(MENU_TEXTS))
async def receive_link_meta(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    if not raw:
        await message.answer(f"{emoji('error')} لطفاً متن عنوان یا توضیحات را ارسال کنید.", parse_mode="HTML")
        return
    data = await state.get_data()
    token = data.get("edit_meta_token") or ""
    uid = message.from_user.id if message.from_user else 0
    link = await db.link_get(token)
    if not token or not link or link["creator_id"] != uid:
        await message.answer(f"{emoji('error')} این لینک دیگر در دسترس نیست.", parse_mode="HTML")
        await _show_menu(message, state)
        return

    if "|" in raw:
        t_part, d_part = raw.split("|", 1)
        new_title = t_part.strip() or link["title"]
        new_desc = d_part.strip()
    else:
        new_title = raw.strip()
        new_desc = link.get("description") or ""

    await db.link_update_meta(token, uid, title=new_title, description=new_desc)
    await state.update_data(edit_meta_token=None)
    updated = await db.link_get(token)
    url = service.link_target_url(updated)
    await message.answer(
        format_link_card(
            url,
            updated["title"],
            len(updated["items"]),
            is_active=updated["is_active"],
            views=updated["views"],
            description=updated.get("description", ""),
            external_url=updated.get("external_url", ""),
        ),
        reply_markup=link_card_kb(token, url, is_active=updated["is_active"]),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await _show_menu(message, state)


# ---------- 4-Step Flow: «📌 قرار دادن لینک زیر پیام» ----------


@router.message(LinkMakerSG.post_link_source, F.text == BTN_POST_PICK_EXISTING)
async def post_pick_existing_links(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    links = [lk for lk in await db.link_list_by_creator(uid, limit=15) if lk["is_active"]]
    if not links:
        await message.answer(
            step_card(
                emoji("error"),
                "لینک فعالی یافت نشد",
                [
                    "◈ هنوز هیچ لینک فعالی در «لینک‌های من» ندارید.",
                    f"◉ می‌توانید «{BTN_POST_QUICK_CHANTEH}» یا «{BTN_POST_CUSTOM_URL}» را انتخاب کنید.",
                ],
            ),
            reply_markup=_post_source_inline_kb(),
            parse_mode="HTML",
        )
        return
    rows: list[list[InlineKeyboardButton]] = []
    for idx, lk in enumerate(links[:12], 1):
        kind_ic = "🌐" if lk.get("external_url") else "🔗"
        label = f"{idx}. {kind_ic} {(lk['title'] or 'بدون عنوان')[:36]}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"lm:pick:{lk['token']}")])
    await message.answer(
        f"📋  <b>{bidi_safe('انتخاب لینک برای قرار دادن زیر پیام')}</b>\n\n"
        + glass_box(["◈ روی لینک مورد نظر از فهرست زیر بزنید تا به مرحله تعیین عنوان دکمه بروید."]),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.post_link_source, F.text == BTN_POST_QUICK_CHANTEH)
async def post_start_quick_chanteh(message: Message, state: FSMContext) -> None:
    await state.update_data(quick_bundle_items=[])
    await state.set_state(LinkMakerSG.post_quick_bundle)
    await message.answer(
        step_card(
            "➕",
            "ساخت سریع لینک اختصاصی چنته",
            [
                "◈ یک یا چند فایل، عکس، ویدیو، ویس یا متن بفرستید تا لینک اختصاصی چنته ساخته شود و بلافاصله روی دکمه شیشه‌ای زیر پیام قرار گیرد.",
                f"○ حداکثر {service.MAX_BUNDLE_ITEMS} آیتم در هر بسته.",
            ],
            f"محتواها را بفرستید و سپس «{BTN_DONE_BUNDLE}» را بزنید:",
        ),
        reply_markup=_bundle_done_inline_kb(quick=True),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.post_link_source, F.text == BTN_POST_CUSTOM_URL)
async def post_start_custom_url(message: Message, state: FSMContext) -> None:
    await state.set_state(LinkMakerSG.post_custom_url)
    await message.answer(
        step_card(
            "🌐",
            "وارد کردن لینک دلخواه (URL عمومی)",
            [
                "◈ هر آدرس اینترنتی عمومی معتبر (وب‌سایت، تلگرام، یوتیوب، اینستاگرام و…) را بفرستید تا روی دکمه شیشه‌ای زیر پیام قرار گیرد.",
            ],
            "لینک مورد نظر را ارسال کنید:",
        ),
        reply_markup=grid([], placeholder="لینک عمومی معتبر (https://...) را بفرستید…"),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.post_link_source, ~F.text.in_(MENU_TEXTS | _POST_SOURCE_BTNS))
async def post_direct_url_or_invalid(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    direct_url = service.normalize_external_url(raw)
    if direct_url:
        await state.update_data(post_url=direct_url, post_link_title="لینک دلخواه")
        await _prompt_post_btn_text(message, state)
        return
    await message.answer(
        step_card(
            emoji("error"),
            "منبع لینک را انتخاب کنید",
            ["◈ یکی از گزینه‌های زیر را انتخاب کنید یا یک لینک عمومی معتبر بفرستید."],
        ),
        reply_markup=_post_source_inline_kb(),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.post_quick_bundle, F.text == BTN_DONE_BUNDLE)
async def post_finish_quick_chanteh(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    async with _bundle_lock(uid):
        items = list((await state.get_data()).get("quick_bundle_items") or [])
        if not items:
            await message.answer(
                step_card(emoji("error"), "هنوز محتوایی نفرستاده‌اید", ["◈ حداقل یک فایل یا متن ارسال کنید."]),
                parse_mode="HTML",
            )
            return
        await state.update_data(quick_bundle_items=[])
    try:
        token, url = await service.create_link(uid, items)
    except ValueError as exc:
        if "link_limit_reached" in str(exc):
            await message.answer(
                step_card(
                    emoji("error"),
                    "سقف مجاز لینک‌ها پر شد",
                    [
                        f"◈ به سقف مجاز ({service.MAX_LINKS_PER_USER} لینک) رسیده‌اید.",
                        "◉ ابتدا از «📋 لینک‌های من» یک لینک قدیمی را حذف کنید.",
                    ],
                ),
                parse_mode="HTML",
            )
            return
        await message.answer(
            step_card(emoji("error"), "ساخت لینک ناموفق بود", ["◈ لطفاً دوباره تلاش کنید."]),
            parse_mode="HTML",
        )
        return

    title = service.summarize_items(items)
    await state.update_data(post_url=url, post_link_title=title, post_token=token)
    await message.answer(
        step_card(emoji("ok"), "لینک اختصاصی چنته ساخته شد", [f"<code>{html.escape(url)}</code>"]),
        parse_mode="HTML",
    )
    await _prompt_post_btn_text(message, state)


@router.message(LinkMakerSG.post_quick_bundle, ~F.text.in_(MENU_TEXTS | {BTN_DONE_BUNDLE}))
async def post_receive_quick_item(message: Message, state: FSMContext) -> None:
    item = extract_item_from_message(message)
    if not item:
        await message.answer(
            step_card(emoji("error"), "نوع محتوا پشتیبانی نمی‌شود", ["◈ لطفاً فایل، عکس، ویدیو، صوت، ویس یا متن بفرستید."]),
            parse_mode="HTML",
        )
        return
    uid = message.from_user.id if message.from_user else 0
    async with _bundle_lock(uid):
        items = list((await state.get_data()).get("quick_bundle_items") or [])
        if len(items) >= service.MAX_BUNDLE_ITEMS:
            await message.answer(
                step_card(
                    emoji("error"),
                    "سقف تعداد آیتم‌ها پر شد",
                    [f"◈ حداکثر {service.MAX_BUNDLE_ITEMS} آیتم مجاز است."],
                    f"دکمه «{BTN_DONE_BUNDLE}» را بزنید:",
                ),
                reply_markup=_bundle_done_inline_kb(quick=True),
                parse_mode="HTML",
            )
            return
        items.append(item)
        await state.update_data(quick_bundle_items=items)
    await message.answer(
        step_card(
            emoji("ok"),
            f"مورد {len(items)} اضافه شد",
            [f"◈ {html.escape(service.summarize_items([item]))}"],
            f"مورد بعدی را بفرستید یا دکمه «{BTN_DONE_BUNDLE}» را بزنید:",
        ),
        reply_markup=_bundle_done_inline_kb(quick=True),
        parse_mode="HTML",
    )


@router.message(LinkMakerSG.post_custom_url, ~F.text.in_(MENU_TEXTS))
async def post_receive_custom_url(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    url = service.normalize_external_url(raw)
    if not url:
        await message.answer(
            f"{emoji('error')} آدرس واردشده معتبر نیست. لطفاً یک لینک عمومی معتبر با <code>https://</code> ارسال کنید.",
            parse_mode="HTML",
        )
        return
    await state.update_data(post_url=url, post_link_title="لینک دلخواه")
    await _prompt_post_btn_text(message, state)


@router.message(LinkMakerSG.post_btn_text, ~F.text.in_(MENU_TEXTS))
async def post_receive_btn_text(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    if not raw:
        await message.answer(f"{emoji('error')} لطفاً متن عنوان دکمه شیشه‌ای را به‌صورت متنی ارسال کنید.", parse_mode="HTML")
        return
    clean_label = raw[:service.MAX_BUTTON_TEXT_LEN]
    await state.update_data(post_btn_text=clean_label)
    await _prompt_post_signature(message, state)


@router.message(LinkMakerSG.post_signature, F.text == BTN_SIG_NONE)
async def post_choose_no_sig(message: Message, state: FSMContext) -> None:
    await state.update_data(post_signature="")
    await _prompt_post_content(message, state)


@router.message(LinkMakerSG.post_signature, F.text == BTN_SIG_USE_SAVED)
async def post_choose_saved_sig(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else 0
    saved = await db.user_signature_get(uid)
    await state.update_data(post_signature=saved)
    await _prompt_post_content(message, state)


@router.message(LinkMakerSG.post_signature, ~F.text.in_(MENU_TEXTS | {BTN_SIG_NONE, BTN_SIG_USE_SAVED}))
async def post_receive_custom_sig(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    if not raw:
        await message.answer(
            f"{emoji('error')} لطفاً متن امضا را ارسال کنید یا «{BTN_SIG_NONE}» را بزنید.",
            parse_mode="HTML",
        )
        return
    uid = message.from_user.id if message.from_user else 0
    clean = raw[:service.MAX_SIGNATURE_LEN]
    await db.user_signature_set(uid, clean)
    await state.update_data(post_signature=clean)
    await _prompt_post_content(message, state)


@router.message(LinkMakerSG.post_content, ~F.text.in_(MENU_TEXTS))
async def post_receive_content(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    target_url = data.get("post_url") or ""
    btn_text = data.get("post_btn_text") or BTN_SUGGEST_OPEN
    sig = data.get("post_signature") or ""
    if not target_url:
        await _prompt_post_source(message, state)
        return

    item = extract_item_from_message(message)
    if not item:
        await message.answer(
            f"{emoji('error')} لطفاً یک متن، عکس، ویدیو، فایل، صوت، ویس یا گیف ارسال کنید.",
            parse_mode="HTML",
        )
        return
    if item["item_type"] not in service.SUPPORTED_POST_TYPES:
        await message.answer(
            f"{emoji('error')} تلگرام امکان قرار دادن متن/امضا روی استیکر یا ویدیومسیج را نمی‌دهد. "
            "لطفاً متن، عکس، ویدیو، فایل، صوت، ویس یا گیف ارسال کنید.",
            parse_mode="HTML",
        )
        return

    ok = await send_post_with_url_button(
        message,
        item,
        button_text=btn_text,
        url=target_url,
        signature=sig,
    )
    if not ok:
        await message.answer(f"{emoji('error')} ساخت پیام ناموفق بود. لطفاً محتوای معتبری ارسال کنید.", parse_mode="HTML")
        return

    await message.answer(
        f"{emoji('ok')}  <b>پیام شما با دکمه شیشه‌ای لینک آماده است!</b>\n\n"
        + glass_box([
            "◈ پیام بالا را می‌توانید مستقیماً به هر کانال، گروه یا مخاطبی فوروارد کنید.",
            "◉ اگر پیام دیگری با همین لینک و تنظیمات دارید بفرستید، یا از «بازگشت» / «منوی اصلی» خارج شوید.",
        ]),
        reply_markup=grid([]),
        parse_mode="HTML",
    )


# ---------- Inline Callbacks (Neutral Glass Controls) ----------


@router.callback_query(F.data.startswith("lm:menu:"))
async def cb_menu_action(call: CallbackQuery, state: FSMContext) -> None:
    act = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    await call.answer()
    if not call.message:
        return
    if act == "single":
        await pick_single(call.message, state)
    elif act == "bundle":
        await pick_bundle(call.message, state)
    elif act == "post":
        await _prompt_post_source(call.message, state)
    elif act == "ext":
        await _prompt_external_url(call.message, state)
    elif act == "mine":
        await show_my_links(call.message, state, user_id=uid)
    elif act == "sig":
        saved = await db.user_signature_get(uid)
        await state.set_state(LinkMakerSG.default_sig)
        lines = [
            "◈ این امضا در بخش «قرار دادن لینک زیر پیام» برای استفاده سریع در دسترس خواهد بود و <b>داخل متن یا کپشن پیام</b> قرار می‌گیرد.",
            f"✍️ <b>امضای فعلی:</b> {f'<code>{html.escape(saved)}</code>' if saved else 'هنوز تنظیم نشده است.'}",
            f"○ <b>محدودیت:</b> حداکثر {service.MAX_SIGNATURE_LEN} کاراکتر.",
        ]
        kb = (
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=BTN_SIG_CLEAR, callback_data="lm:sig:clear")]])
            if saved
            else None
        )
        await call.message.answer(
            step_card("✍️", "مدیریت امضای پیش‌فرض", lines, "متن امضای دلخواه خود را ارسال کنید:"),
            reply_markup=kb,
            parse_mode="HTML",
        )


@router.callback_query(F.data == "lm:sig:clear")
async def cb_clear_default_sig(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    await db.user_signature_set(uid, "")
    await call.answer("امضای پیش‌فرض حذف شد ✅")
    if call.message:
        await call.message.answer(f"{emoji('ok')} امضای پیش‌فرض شما حذف شد.", parse_mode="HTML")
        await _show_menu(call.message, state)


@router.callback_query(F.data == "lm:bundle:done")
async def cb_finish_bundle(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    async with _bundle_lock(uid):
        data = await state.get_data()
        items = list(data.get("bundle_items") or [])
        if not items:
            await call.answer("هنوز هیچ محتوایی نفرستاده‌اید.", show_alert=True)
            return
        await state.update_data(bundle_items=[])
    await call.answer("در حال ساخت لینک بسته…")
    await safe_clear_markup(call)
    if not call.message:
        return
    try:
        token, url = await service.create_link(uid, items)
    except ValueError as exc:
        if "link_limit_reached" in str(exc):
            await call.message.answer(f"{emoji('error')} به سقف مجاز ({service.MAX_LINKS_PER_USER} لینک) رسیده‌اید.", parse_mode="HTML")
            return
        await call.message.answer(f"{emoji('error')} ساخت لینک بسته ناموفق بود.", parse_mode="HTML")
        return
    title = service.summarize_items(items)
    await call.message.answer(
        format_link_card(url, title, len(items), is_active=True, views=0),
        reply_markup=link_card_kb(token, url, is_active=True),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "lm:qbundle:done")
async def cb_finish_quick_bundle(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id if call.from_user else 0
    async with _bundle_lock(uid):
        items = list((await state.get_data()).get("quick_bundle_items") or [])
        if not items:
            await call.answer("هنوز هیچ محتوایی نفرستاده‌اید.", show_alert=True)
            return
        await state.update_data(quick_bundle_items=[])
    await call.answer("در حال ساخت لینک چنته…")
    await safe_clear_markup(call)
    if not call.message:
        return
    try:
        token, url = await service.create_link(uid, items)
    except ValueError as exc:
        if "link_limit_reached" in str(exc):
            await call.message.answer(
                step_card(
                    emoji("error"),
                    "سقف مجاز لینک‌ها پر شد",
                    [f"◈ به سقف مجاز ({service.MAX_LINKS_PER_USER} لینک) رسیده‌اید. ابتدا از «📋 لینک‌های من» یک لینک قدیمی را حذف کنید."],
                ),
                parse_mode="HTML",
            )
            return
        await call.message.answer(
            step_card(emoji("error"), "ساخت لینک ممکن نشد", ["◈ لطفاً دوباره تلاش کنید."]),
            parse_mode="HTML",
        )
        return
    title = service.summarize_items(items)
    await state.update_data(post_url=url, post_link_title=title, post_token=token)
    await call.message.answer(
        step_card(emoji("ok"), "لینک اختصاصی چنته ساخته شد", [f"<code>{html.escape(url)}</code>"]),
        parse_mode="HTML",
    )
    await _prompt_post_btn_text(call.message, state)


@router.callback_query(F.data.startswith("lm:psrc:"))
async def cb_post_source(call: CallbackQuery, state: FSMContext) -> None:
    choice = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    await call.answer()
    if not call.message:
        return
    if choice == "existing":
        links = [lk for lk in await db.link_list_by_creator(uid, limit=15) if lk["is_active"]]
        if not links:
            await call.message.answer(
                f"{emoji('error')} هنوز هیچ لینک فعالی در «لینک‌های من» ندارید.",
                reply_markup=_post_source_inline_kb(),
                parse_mode="HTML",
            )
            return
        rows = [
            [InlineKeyboardButton(text=f"{i}. {'🌐' if lk.get('external_url') else '🔗'} {(lk['title'] or 'بدون عنوان')[:36]}", callback_data=f"lm:pick:{lk['token']}")]
            for i, lk in enumerate(links[:12], 1)
        ]
        await call.message.answer(
            f"📋 <b>{bidi_safe('انتخاب لینک برای قرار دادن زیر پیام')}</b>\n\n"
            + glass_box(["◈ روی لینک مورد نظر از فهرست زیر بزنید:"]),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode="HTML",
        )
    elif choice == "quick":
        await post_start_quick_chanteh(call.message, state)
    elif choice == "url":
        await post_start_custom_url(call.message, state)


@router.callback_query(F.data.startswith("lm:pbtn:"))
async def cb_post_btn_suggest(call: CallbackQuery, state: FSMContext) -> None:
    choice = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    label = BTN_SUGGEST_GET if choice == "get" else BTN_SUGGEST_OPEN
    await state.update_data(post_btn_text=label)
    await call.answer(f"عنوان دکمه: {label} ✅")
    if call.message:
        await _prompt_post_signature(call.message, state, user_id=uid)


@router.callback_query(F.data.startswith("lm:psig:"))
async def cb_post_sig_choice(call: CallbackQuery, state: FSMContext) -> None:
    choice = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    if choice == "saved":
        saved = await db.user_signature_get(uid)
        await state.update_data(post_signature=saved)
        await call.answer("امضای ذخیره‌شده انتخاب شد ✅")
    else:
        await state.update_data(post_signature="")
        await call.answer("بدون امضا ✅")
    if call.message:
        await _prompt_post_content(call.message, state)


@router.callback_query(F.data.startswith("lm:pick:"))
async def cb_pick_link_for_post(call: CallbackQuery, state: FSMContext) -> None:
    token = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    link = await db.link_get(token)
    if not link or link["creator_id"] != uid:
        await call.answer("این لینک یافت نشد یا متعلق به شما نیست.", show_alert=True)
        return
    url = service.link_target_url(link)
    await state.update_data(post_url=url, post_link_title=link["title"], post_token=token)
    await call.answer("لینک انتخاب شد ✅")
    if call.message:
        await _prompt_post_btn_text(call.message, state)


@router.callback_query(F.data.startswith("lm:post:"))
async def cb_attach_link_to_post(call: CallbackQuery, state: FSMContext) -> None:
    token = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    link = await db.link_get(token)
    if not link or link["creator_id"] != uid:
        await call.answer("این لینک یافت نشد یا متعلق به شما نیست.", show_alert=True)
        return
    url = service.link_target_url(link)
    await state.update_data(post_url=url, post_link_title=link["title"], post_token=token)
    await call.answer("وارد مرحله ساخت پیام با دکمه شیشه‌ای شدید ✅")
    if call.message:
        await _prompt_post_btn_text(call.message, state)


@router.callback_query(F.data.startswith("lm:meta:"))
async def cb_edit_link_meta(call: CallbackQuery, state: FSMContext) -> None:
    token = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    link = await db.link_get(token)
    if not link or link["creator_id"] != uid:
        await call.answer("این لینک یافت نشد یا متعلق به شما نیست.", show_alert=True)
        return
    await state.update_data(edit_meta_token=token)
    await state.set_state(LinkMakerSG.edit_meta)
    await call.answer("عنوان یا توضیح جدید را ارسال کنید.")
    if call.message:
        await call.message.answer(
            step_card(
                "📝",
                "ویرایش عنوان و توضیحات لینک",
                [
                    f"🏷 <b>عنوان فعلی:</b> {html.escape(link['title'] or 'بدون عنوان')}",
                    f"📝 <b>توضیح فعلی:</b> {html.escape(link.get('description') or 'ندارد')}",
                    "◈ برای ثبت هر دو، با خط عمودی جدا کنید:\n<code>عنوان جدید | توضیحات کامل برای نمایش به گیرنده</code>",
                ],
                "عنوان یا «عنوان | توضیحات» را ارسال کنید:",
            ),
            reply_markup=grid([]),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("lm:tog:"))
async def cb_toggle_link(call: CallbackQuery) -> None:
    token = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    link = await db.link_get(token)
    if not link or link["creator_id"] != uid:
        await call.answer("این لینک یافت نشد یا متعلق به شما نیست.", show_alert=True)
        return
    new_active = not link["is_active"]
    await db.link_set_active(token, uid, new_active)
    url = service.link_target_url(link)
    await call.answer("لینک فعال شد ✅" if new_active else "لینک غیرفعال شد 🔒")
    if call.message and "لینک اشتراکی شما" in (call.message.text or ""):
        await safe_edit_text(
            call.message,
            format_link_card(
                url,
                link["title"],
                len(link["items"]),
                is_active=new_active,
                views=link["views"],
                description=link.get("description", ""),
                external_url=link.get("external_url", ""),
            ),
            reply_markup=link_card_kb(token, url, is_active=new_active),
            parse_mode="HTML",
        )
    elif call.message and "لینک‌های شما" in (call.message.text or ""):
        new_text, new_kb = await _build_my_links_view(uid)
        if len(new_text) > 4096:
            from utils.tg_files import _safe_truncate

            new_text = _safe_truncate(new_text, 4090) + "…"
        await safe_edit_text(call.message, new_text, reply_markup=new_kb, parse_mode="HTML")
    elif call.message:
        badge = "🟢 فعال شد" if new_active else "🔒 غیرفعال شد"
        await call.message.answer(f"وضعیت لینک «<b>{html.escape(link['title'])}</b>»: {badge}", parse_mode="HTML")


@router.callback_query(F.data.startswith("lm:del:"))
async def cb_delete_link(call: CallbackQuery) -> None:
    token = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    ok = await db.link_delete(token, uid)
    if not ok:
        await call.answer("این لینک قبلاً حذف شده یا متعلق به شما نیست.", show_alert=True)
        return
    await call.answer("لینک برای همیشه حذف شد 🗑")
    if call.message and "لینک اشتراکی شما" in (call.message.text or ""):
        await safe_edit_text(call.message, "🗑 این لینک توسط شما به‌صورت دائمی حذف شد.", parse_mode="HTML")
    elif call.message and "لینک‌های شما" in (call.message.text or ""):
        new_text, new_kb = await _build_my_links_view(uid)
        if len(new_text) > 4096:
            from utils.tg_files import _safe_truncate

            new_text = _safe_truncate(new_text, 4090) + "…"
        await safe_edit_text(call.message, new_text, reply_markup=new_kb, parse_mode="HTML")
    elif call.message:
        await call.message.answer("🗑 لینک انتخاب‌شده به‌صورت دائمی حذف شد.", parse_mode="HTML")


@router.callback_query(F.data.startswith("lm:qr:"))
async def cb_link_qr(call: CallbackQuery) -> None:
    token = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    link = await db.link_get(token)
    if not link or link["creator_id"] != uid:
        await call.answer("لینک یافت نشد.", show_alert=True)
        return
    await call.answer("در حال ساخت QR Code…")
    if not call.message:
        return
    url = service.link_target_url(link)
    workdir = new_workdir(uid)
    try:
        qr_path = await run_limited(asyncio.to_thread, qr_service.generate_qr, url, workdir, user_id=uid)
        await send_path(
            call.message,
            qr_path,
            kind="photo",
            caption=step_card(
                "📱",
                f"QR Code لینک «{html.escape(link['title'])}»",
                [f"<code>{html.escape(url)}</code>"],
            ),
        )
    except Exception as exc:
        log.warning("link_maker qr failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت QR Code لینک ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)

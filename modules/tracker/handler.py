"""Live «🔔 رصدگر هوشمند» Full-Media Channel Browser, Daily Feed & Manager UI/FSM handler.

Backed by SQLite WAL + FTS5, full-media t.me/s/ & RSS/Atom parsers, and async background polling.

Strict invariants:
  - ReplyKeyboard strictly for navigation (`input_field_placeholder <= 64 chars`), color ONLY on Back/Home.
  - Every Inline button has style=None and callback_data <= 64 UTF-8 bytes with `tk:` prefix (zero collision).
  - CopyTextButton strictly via utils.bot_ui.safe_copy_btn().
  - Non-nested <blockquote> glass cards with bidi_safe() and CAPTURE_SIGNATURE.
  - Full-media post delivery (photos, albums via send_media_group, videos, docs, voice) with guaranteed temp cleanup.
"""
from __future__ import annotations

import asyncio
import html
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    KeyboardButton,
    Message,
    ChatMemberUpdated,
    ReplyKeyboardMarkup,
)

from core.config import BOT_SIGNATURE
from core.handlers import back as core_back, clear_state, register_back
from core.keyboards import BTN_TRACKER, MENU_TEXTS, nav_row
from database import db
from modules.tracker import service
from utils.bot_ui import bidi_safe, safe_copy_btn, safe_delete, step_card, tool_card
from utils.cache import UserTokenStore
from utils.file_utils import PHOTO_LIMIT, UPLOAD_LIMIT
from utils.queue_manager import run_limited
from utils.tg_files import _with_flood_retry, cleanup, new_workdir, send_chat_action, send_path, with_signature

log = logging.getLogger("chanteh.tracker")
router = Router(name="tracker")
LABEL = BTN_TRACKER

BTN_DAILY = "📅 خوراک روزانه کانال‌ها"
BTN_MANAGE = "⚙️ کانال‌ها و منابع من"
BTN_SEARCH_MINE = "🔍 جستجو در منابع من"
BTN_SEARCH_TG = "🌐 جستجو در تلگرام"
BTN_ADD = "➕ افزودن کانال / منبع"
BTN_SAVED = "⭐ پست‌های ذخیره‌شده"
_TRACKER_MENU_BTNS = frozenset({BTN_DAILY, BTN_MANAGE, BTN_SEARCH_MINE, BTN_SEARCH_TG, BTN_ADD, BTN_SAVED})

_PUB_HIT_STORE: UserTokenStore[service.PublicTelegramHit] = UserTokenStore(ttl_seconds=1800, max_size=300, token_nbytes=5)
_PAGE_SIZE = 8
_DAILY_DIGEST_COUNT = 5


class TrackerSG(StatesGroup):
    menu = State()
    add_source = State()
    search_mine = State()
    search_tg = State()
    kw_include = State()
    kw_exclude = State()
    link_channel = State()


def tracker_menu_kb() -> ReplyKeyboardMarkup:
    """Clean 3x2 neutral ReplyKeyboard navigation + colored Back/Home."""
    return ReplyKeyboardMarkup(
        keyboard=[
            nav_row(include_prev=True),
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="مرور خوراک روزانه، جستجو یا مدیریت کانال‌ها…",
    )


def _uid_from(obj: Message | CallbackQuery) -> int:
    user = getattr(obj, "from_user", None)
    return int(user.id) if user else 0


async def _reply_or_edit(msg: Message, text: str, *, edit: bool = True, **kwargs) -> None:
    """Edit text message in place, or reply with a fresh message if `msg` is a media message."""
    is_media_msg = bool(
        getattr(msg, "photo", None)
        or getattr(msg, "video", None)
        or getattr(msg, "document", None)
        or getattr(msg, "voice", None)
        or getattr(msg, "audio", None)
        or (getattr(msg, "caption", None) and not getattr(msg, "text", None))
    )
    if edit and not is_media_msg and hasattr(msg, "edit_text"):
        try:
            await msg.edit_text(text, **kwargs)
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
    await msg.answer(text, **kwargs)


def _media_badge(item: dict) -> str:
    media = item.get("media") or []
    if len(media) >= 2:
        return "🎞️"
    if len(media) == 1:
        t = str(media[0].get("type") or "").lower()
        return {"photo": "🖼️", "video": "🎬", "voice": "🎙️", "audio": "🎵", "document": "📎"}.get(t, "📎")
    if item.get("has_media"):
        return "📎"
    return service.SOURCE_TYPES.get(item.get("source_type", "web"), ("🌐", ""))[0]


def _media_summary_label(item: dict) -> str:
    media = item.get("media") or []
    if len(media) >= 2:
        return f"🎞️ آلبوم ({len(media)} رسانه)"
    if len(media) == 1:
        t = str(media[0].get("type") or "").lower()
        return {
            "photo": "🖼️ تصویر",
            "video": "🎬 ویدیو",
            "voice": "🎙️ پیام صوتی",
            "audio": "🎵 فایل صوتی",
            "document": "📎 سند / فایل",
        }.get(t, "📎 رسانه")
    if item.get("has_media"):
        return "📎 دارای رسانه"
    return "📝 متنی"


# ---------- Inline Keyboards (Strictly Neutral style=None, callback_data <= 64 bytes) ----------


def _entry_inline_kb(src_count: int, daily_count: int = 0, saved_count: int = 0) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="📢 اتصال کانال خودم", callback_data="tk:link")],
        [
            InlineKeyboardButton(text=f"📅 خوراک روزانه ({daily_count})", callback_data="tk:daily"),
            InlineKeyboardButton(text=f"⚙️ منابع من ({src_count})", callback_data="tk:mgr:0"),
        ],
        [
            InlineKeyboardButton(text="🔍 جستجو در منابع من", callback_data="tk:sm"),
            InlineKeyboardButton(text="🌐 جستجو در تلگرام", callback_data="tk:stg"),
        ],
        [
            InlineKeyboardButton(text="➕ افزودن کانال / منبع", callback_data="tk:add"),
            InlineKeyboardButton(text=f"⭐ ذخیره‌شده ({saved_count})", callback_data="tk:saved:0"),
        ],
    ]
    if src_count > 0:
        rows.append([InlineKeyboardButton(text="📡 همه پست‌های اخیر", callback_data="tk:feed")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _add_type_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 کانال تلگرام عمومی (@channel)", callback_data="tk:type:telegram")],
            [InlineKeyboardButton(text="📰 فید RSS / Atom", callback_data="tk:type:rss")],
            [InlineKeyboardButton(text="🌐 وب‌سایت خبری / وبلاگ", callback_data="tk:type:web")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home")],
        ]
    )


def _source_control_kb(src: dict) -> InlineKeyboardMarkup:
    sid = src["id"]
    tog_lbl = "⏸️ توقف رصد" if src["is_active"] else "▶️ فعال‌سازی رصد"
    alrt_lbl = "🔔 اعلان: روشن" if src["alerts_enabled"] else "🔕 اعلان: خاموش"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📅 پست‌های امروز", callback_data=f"tk:sdaily:{sid}"),
                InlineKeyboardButton(text="🔄 بررسی الان (Sync)", callback_data=f"tk:sync:{sid}"),
            ],
            [
                InlineKeyboardButton(text="📰 همه پست‌های منبع", callback_data=f"tk:sfeed:{sid}"),
                InlineKeyboardButton(text="🎯 فیلتر کلمات", callback_data=f"tk:kw:{sid}"),
            ],
            [
                InlineKeyboardButton(text=tog_lbl, callback_data=f"tk:tog:{sid}"),
                InlineKeyboardButton(text=alrt_lbl, callback_data=f"tk:alrt:{sid}"),
            ],
            [
                InlineKeyboardButton(text="🗑️ حذف منبع", callback_data=f"tk:del:{sid}"),
                InlineKeyboardButton(text="🔙 فهرست منابع", callback_data="tk:mgr:0"),
            ],
        ]
    )


def _manage_list_kb(sources: list[dict], page: int = 0) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(sources) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = sources[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]
    rows: list[list[InlineKeyboardButton]] = []
    for src in chunk:
        ico = service.SOURCE_TYPES.get(src["source_type"], ("🌐", "وب"))[0]
        badge = "🟢" if src["is_active"] else "⏸️"
        bell = "🔔" if src["alerts_enabled"] else "🔕"
        cnt = src.get("item_count", 0)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{badge}{bell} {ico} {src['name'][:28]} ({cnt})",
                    callback_data=f"tk:src:{src['id']}",
                )
            ]
        )
    if total_pages > 1:
        nav_btns: list[InlineKeyboardButton] = []
        if page > 0:
            nav_btns.append(InlineKeyboardButton(text="◀️ قبلی", callback_data=f"tk:mgr:{page - 1}"))
        if page + 1 < total_pages:
            nav_btns.append(InlineKeyboardButton(text="بعدی ▶️", callback_data=f"tk:mgr:{page + 1}"))
        if nav_btns:
            rows.append(nav_btns)
    rows.append(
        [
            InlineKeyboardButton(text="➕ افزودن منبع", callback_data="tk:add"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _keyword_menu_kb(src_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ شکار فقط با کلمات خاص", callback_data=f"tk:kwinc:{src_id}")],
            [InlineKeyboardButton(text="🚫 حذف پست‌های حاوی کلمه", callback_data=f"tk:kwexc:{src_id}")],
            [InlineKeyboardButton(text="🧹 پاک کردن همه فیلترها", callback_data=f"tk:kwclr:{src_id}")],
            [InlineKeyboardButton(text="🔙 بازگشت به منبع", callback_data=f"tk:src:{src_id}")],
        ]
    )


def _item_detail_kb(
    item: dict,
    *,
    nav_btns: list[InlineKeyboardButton] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if nav_btns:
        rows.append(nav_btns)
    item_id = item.get("id")
    if item_id:
        rows.append(
            [
                InlineKeyboardButton(text="⭐ ذخیره پست", callback_data=f"tk:save:{item_id}"),
                InlineKeyboardButton(text="📤 کپی تمیز", callback_data=f"tk:share:{item_id}"),
            ]
        )
    row_media: list[InlineKeyboardButton] = []
    if item_id and (item.get("has_media") or item.get("media")) and item.get("post_url"):
        row_media.append(InlineKeyboardButton(text="📥 دانلود رسانه", callback_data=f"tk:dl:{item_id}"))
    if str(item.get("post_url") or "").startswith(("http://", "https://")):
        row_media.append(InlineKeyboardButton(text="🔗 مشاهده در منبع", url=item["post_url"]))
    if row_media:
        rows.append(row_media)
    rows.append(
        [
            InlineKeyboardButton(text="📅 خوراک روزانه", callback_data="tk:daily"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _saved_detail_kb(saved: dict) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row1: list[InlineKeyboardButton] = []
    if (saved.get("has_media") or saved.get("media")) and saved.get("post_url"):
        row1.append(InlineKeyboardButton(text="📥 دانلود رسانه", callback_data=f"tk:svdl:{saved['id']}"))
    if str(saved.get("post_url") or "").startswith(("http://", "https://")):
        row1.append(InlineKeyboardButton(text="🔗 مشاهده در منبع", url=saved["post_url"]))
    if row1:
        rows.append(row1)
    clean_txt = f"{saved.get('title', '')}\n\n{(saved.get('body') or '')[:160]}\n\n{service.CAPTURE_SIGNATURE}"
    cp = safe_copy_btn("📤 کپی تمیز", clean_txt, allow_truncate=True)
    if cp:
        rows.append([cp])
    rows.append(
        [
            InlineKeyboardButton(text="🗑️ حذف از ذخیره‌شده", callback_data=f"tk:svdel:{saved['id']}"),
            InlineKeyboardButton(text="⭐ فهرست ذخیره‌شده", callback_data="tk:saved:0"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _daily_feed_kb(items: list[dict], *, scope: str = "all", source_id: int | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if items:
        digest_cnt = min(_DAILY_DIGEST_COUNT, len(items))
        rows.append(
            [
                InlineKeyboardButton(text="📖 مرور دونه به دونه", callback_data=f"tk:dnav:{scope}:0"),
                InlineKeyboardButton(text=f"📬 بسته روزانه ({digest_cnt})", callback_data=f"tk:ddigest:{scope}"),
            ]
        )
        for it in items[:10]:
            badge = _media_badge(it)
            rows.append([InlineKeyboardButton(text=f"{badge} {it['title'][:46]}", callback_data=f"tk:item:{it['id']}")])
    else:
        rows.append(
            [
                InlineKeyboardButton(text="📡 همه پست‌های اخیر", callback_data="tk:feed"),
                InlineKeyboardButton(text="⚙️ منابع من", callback_data="tk:mgr:0"),
            ]
        )
    back_row = [InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"tk:src:{source_id}" if source_id else "tk:home")]
    rows.append(back_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _saved_list_kb(saved_items: list[dict], page: int = 0) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(saved_items) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = saved_items[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]
    rows: list[list[InlineKeyboardButton]] = []
    for sv in chunk:
        badge = _media_badge(sv)
        rows.append([InlineKeyboardButton(text=f"⭐{badge} {sv['title'][:44]}", callback_data=f"tk:sv:{sv['id']}")])
    if total_pages > 1:
        nav_btns: list[InlineKeyboardButton] = []
        if page > 0:
            nav_btns.append(InlineKeyboardButton(text="◀️ قبلی", callback_data=f"tk:saved:{page - 1}"))
        if page + 1 < total_pages:
            nav_btns.append(InlineKeyboardButton(text="بعدی ▶️", callback_data=f"tk:saved:{page + 1}"))
        if nav_btns:
            rows.append(nav_btns)
    rows.append(
        [
            InlineKeyboardButton(text="📅 خوراک روزانه", callback_data="tk:daily"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_mine_results_kb(sources: list[dict], items: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for it in items[:8]:
        badge = _media_badge(it)
        rows.append([InlineKeyboardButton(text=f"{badge} {it['title'][:46]}", callback_data=f"tk:item:{it['id']}")])
    for src in sources[:4]:
        ico = service.SOURCE_TYPES.get(src["source_type"], ("🌐", ""))[0]
        rows.append([InlineKeyboardButton(text=f"📌 {ico} {src['name'][:36]}", callback_data=f"tk:src:{src['id']}")])
    rows.append(
        [
            InlineKeyboardButton(text="🔍 جستجوی جدید", callback_data="tk:sm"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _public_tg_results_kb(uid: int, hits: list[service.PublicTelegramHit]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for h in hits[:8]:
        tok = _PUB_HIT_STORE.register(uid, h)
        badge = "✅" if h.live_verified else "🔎"
        m_ico = "🖼️" if h.media else ""
        label = f"{badge}{m_ico} @{h.channel}: {h.title[:32]}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"tk:pub:{tok}")])
    rows.append(
        [
            InlineKeyboardButton(text="🌐 جستجوی جدید تلگرام", callback_data="tk:stg"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _public_hit_detail_kb(hit: service.PublicTelegramHit, tok: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    top_row: list[InlineKeyboardButton] = []
    if hit.channel and len(f"tk:addch:{hit.channel}".encode("utf-8")) <= 64:
        top_row.append(InlineKeyboardButton(text=f"➕ افزودن @{hit.channel}", callback_data=f"tk:addch:{hit.channel}"))
    top_row.append(InlineKeyboardButton(text="⭐ ذخیره پست", callback_data=f"tk:pubsave:{tok}"))
    rows.append(top_row)
    row2: list[InlineKeyboardButton] = []
    if hit.post_url.startswith(("http://", "https://")):
        row2.append(InlineKeyboardButton(text="🔗 مشاهده در تلگرام", url=hit.post_url))
    cp = safe_copy_btn("📋 کپی لینک", hit.post_url, allow_truncate=False)
    if cp:
        row2.append(cp)
    if row2:
        rows.append(row2)
    rows.append(
        [
            InlineKeyboardButton(text="🌐 جستجوی جدید", callback_data="tk:stg"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Card & Caption Renderers ----------


def _entry_card_html(src_count: int, daily_count: int = 0, saved_count: int = 0) -> str:
    return with_signature(
        tool_card(
            "🔔",
            "دنبال‌کردن خبرهای کانال‌ها و سایت‌ها",
            "کانال یا سایت دلخواه را اضافه کنید تا پست‌های تازه آن را اینجا ببینید و خبرهای مهم را پیدا کنید.",
            [
                "<b>خوراک روزانه کانال‌ها:</b> مرور پست‌های ۲۴ ساعت اخیر به همراه تصاویر، آلبوم‌ها و ویدیوهای واقعی یا دریافت بسته روزانه",
                "<b>جستجو در منابع من و تلگرام:</b> جستجوی دقیق با نرمال‌سازی فارسی (ی/ک/نیم‌فاصله)، <code>\"عبارت دقیق\"</code> و <code>-کلمه_حذفی</code>",
                "<b>اعلان زنده تمام‌رسانه‌ای و نشانک‌ها:</b> ارسال خودکار پست‌های جدید همراه با رسانه و ذخیره ۱-کلیکه پست‌های مهم",
            ],
            f"منابع شما: {src_count}  |  پست‌های امروز: {daily_count}  |  ذخیره‌شده‌ها: {saved_count}",
            "یکی از گزینه‌های زیر را انتخاب کنید:",
            breadcrumb="🏠 منو › 🔔 رصدگر هوشمند",
            send_now="«➕ افزودن کانال / منبع» را بزنید؛ سپس آیدی کانال عمومی یا لینک سایت را بفرستید",
            example="<code>@zoomit_ir</code> یا <code>https://t.me/zoomit_ir</code>",
            output="خوراک روزانه، جستجوی دقیق فارسی و اعلان خودکار پست‌های جدید همراه با عکس، آلبوم، ویدیو و فایل",
        )
    )


def _source_card_html(src: dict) -> str:
    ico, st_lbl = service.SOURCE_TYPES.get(src["source_type"], ("🌐", "وب"))
    st_badge = "🟢 فعال" if src["is_active"] else "⏸️ متوقف‌شده"
    alrt_badge = "🔔 روشن" if src["alerts_enabled"] else "🔕 خاموش"
    inc = "، ".join(src["include_keywords"]) if src["include_keywords"] else "همه پست‌ها"
    exc = "، ".join(src["exclude_keywords"]) if src["exclude_keywords"] else "ندارد"
    polled = src.get("last_polled_at") or "هنوز همگام‌سازی نشده"
    return with_signature(
        step_card(
            ico,
            html.escape(src["name"]),
            [
                f"📌 <b>نوع منبع:</b> {st_lbl}  |  <b>آدرس:</b> <code>{html.escape(src['handle_or_url'])}</code>",
                f"⚙️ <b>وضعیت رصد:</b> {st_badge}  |  <b>اعلان خودکار:</b> {alrt_badge}",
                f"✅ <b>فیلتر شکار:</b> {html.escape(inc)}",
                f"🚫 <b>کلمات مسدود:</b> {html.escape(exc)}",
                f"🗂️ <b>پست‌های قابل جستجو:</b> <code>{src.get('item_count', 0)}</code>  |  🕒 <code>{html.escape(polled)}</code>",
            ],
            "عملیات مورد نظر را انتخاب کنید:",
        )
    )


def _post_card_html(
    item: dict,
    *,
    source_label: str | None = None,
    is_alert: bool = False,
    media_note: str | None = None,
) -> str:
    ico, st_lbl = service.SOURCE_TYPES.get(item.get("source_type", "web"), ("🌐", "وب"))
    src_name = source_label or item.get("source_name") or "منبع"
    pub = item.get("published_at") or item.get("saved_at") or item.get("fetched_at") or ""
    body_preview = item.get("body") or ""
    if len(body_preview) > 2500:
        body_preview = body_preview[:2500].rstrip() + "…"
    header_icon = "🔔" if is_alert else ico
    header_title = (
        f"پست جدید از {html.escape(src_name)}"
        if is_alert
        else html.escape(item.get("title") or "پست")
    )
    lines: list[str] = []
    if is_alert:
        lines.append(f"{ico} <b>{html.escape(item.get('title') or 'مطلب جدید')}</b> ({st_lbl})")
        if pub:
            lines.append(f"🕒 <code>{html.escape(pub)}</code>  |  {_media_summary_label(item)}")
    else:
        lines.append(f"📌 <b>منبع:</b> {html.escape(src_name)} ({st_lbl})  |  {_media_summary_label(item)}")
        if pub:
            lines.append(f"🕒 <code>{html.escape(pub)}</code>")
    if media_note:
        lines.append("")
        lines.append(media_note)
    if body_preview:
        lines.append("")
        lines.append(html.escape(body_preview))
    card = step_card(header_icon, header_title, lines)
    return f"{card}\n\n<i>{html.escape(service.CAPTURE_SIGNATURE)}</i>"


def _post_caption_raw(
    item: dict,
    *,
    source_label: str | None = None,
    is_alert: bool = False,
) -> str:
    ico, _ = service.SOURCE_TYPES.get(item.get("source_type", "web"), ("🌐", "وب"))
    src_name = source_label or item.get("source_name") or "منبع"
    pub = item.get("published_at") or item.get("saved_at") or item.get("fetched_at") or ""
    title = (item.get("title") or "").strip()
    body = (item.get("body") or "").strip()
    head_prefix = f"🔔 <b>پست جدید از {html.escape(src_name)}</b>" if is_alert else f"{ico} <b>{html.escape(src_name)}</b>"
    meta = f"{head_prefix}  |  🕒 <code>{html.escape(pub)}</code>" if pub else head_prefix
    parts = [meta]
    if title and title not in body[: len(title) + 20]:
        parts.append(f"<b>{html.escape(title)}</b>")
    if body:
        parts.append(html.escape(body))
    return bidi_safe("\n\n".join(parts))


# Backwards-compatible aliases
def _item_card_html(item: dict) -> str:
    return _post_card_html(item, is_alert=False)


def _alert_card_html(source: dict, item: dict) -> str:
    return _post_card_html(item, source_label=source.get("name"), is_alert=True)


# ---------- Full-Media Post Delivery Engine ----------


async def _send_single_media_via_bot(
    bot: Bot,
    chat_id: int,
    mtype: str,
    fpath,
    fname: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> None:
    f_in = FSInputFile(fpath, filename=fname)
    extra: dict = {"caption": caption, "parse_mode": "HTML"}
    if reply_markup is not None:
        extra["reply_markup"] = reply_markup

    size = fpath.stat().st_size if fpath.exists() else 0
    if size <= 0 or size > UPLOAD_LIMIT:
        raise ValueError(f"alert_media_size_out_of_bounds:{size}")
    if mtype == "photo" and size <= PHOTO_LIMIT:
        try:
            await _with_flood_retry(lambda: bot.send_photo(chat_id, f_in, **extra))
            return
        except (TelegramForbiddenError, TelegramRetryAfter):
            raise
        except Exception:
            await _with_flood_retry(lambda: bot.send_document(chat_id, f_in, **extra))
            return
    if mtype == "video":
        await _with_flood_retry(lambda: bot.send_video(chat_id, f_in, supports_streaming=True, **extra))
        return
    if mtype == "voice":
        send_voice = getattr(bot, "send_voice", None)
        if send_voice:
            try:
                await _with_flood_retry(lambda: send_voice(chat_id, f_in, **extra))
                return
            except (TelegramForbiddenError, TelegramRetryAfter):
                raise
            except Exception:
                pass
        await _with_flood_retry(lambda: bot.send_audio(chat_id, f_in, **extra))
        return
    if mtype == "audio":
        await _with_flood_retry(lambda: bot.send_audio(chat_id, f_in, **extra))
        return
    await _with_flood_retry(lambda: bot.send_document(chat_id, f_in, **extra))


async def deliver_full_post(
    target_or_bot: Message | Bot,
    chat_id_or_msg: int | Message,
    item: dict,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    source_label: str | None = None,
    is_alert: bool = False,
) -> bool:
    """Deliver a tracker post with ALL real media (photos, albums via send_media_group, videos, docs, voice).

    Supports both interactive calls (`deliver_full_post(msg, msg, item, ...)`) and
    live background alerts (`deliver_full_post(bot, user_id, item, ...)`).
    Always cleans up temporary downloaded files in `finally:`.
    """
    if hasattr(chat_id_or_msg, "answer"):
        msg_obj: Message | None = chat_id_or_msg  # type: ignore[assignment]
        bot_obj: Bot | None = getattr(msg_obj, "bot", None) or (
            target_or_bot if not hasattr(target_or_bot, "answer") else None  # type: ignore[assignment]
        )
        chat_id = int(
            getattr(getattr(msg_obj, "chat", None), "id", 0)
            or getattr(getattr(msg_obj, "from_user", None), "id", 0)
            or 0
        )
    else:
        msg_obj = None
        bot_obj = target_or_bot  # type: ignore[assignment]
        chat_id = int(chat_id_or_msg)

    media_list = [m for m in (item.get("media") or []) if isinstance(m, dict) and (m.get("url") or m.get("type") == "telegram_post")]
    has_media = bool(item.get("has_media") or media_list)
    full_card = _post_card_html(item, source_label=source_label, is_alert=is_alert)
    raw_caption = _post_caption_raw(item, source_label=source_label, is_alert=is_alert)
    clamped_caption = with_signature(raw_caption, max_len=1024)
    caption_truncated = (len(raw_caption) + 2 + len(BOT_SIGNATURE)) > 1024

    if media_list and media_list[0].get("type") == "telegram_post" and bot_obj is not None:
        post = media_list[0]
        owner_id = int(item.get("user_id") or (chat_id if msg_obj is None else getattr(msg_obj.from_user, "id", 0)))
        try:
            member = await bot_obj.get_chat_member(post["telegram_chat_id"], owner_id)
        except Exception:
            return False
        if member.status not in ("creator", "administrator"):
            if msg_obj is not None:
                await msg_obj.answer("دسترسی مدیریت این کانال دیگر تأیید نمی‌شود؛ کانال را دوباره متصل کنید.")
            return False
        try:
            await bot_obj.copy_message(chat_id=chat_id, from_chat_id=post["telegram_chat_id"],
                                       message_id=post["telegram_message_id"], reply_markup=reply_markup)
            return True
        except Exception:
            # Deleted/protected posts retain their text and original-channel link below.
            media_list = []

    async def _send_text(text: str, kb: InlineKeyboardMarkup | None) -> None:
        if msg_obj is not None:
            if len(text) > 4096:
                from utils import limit_bypass

                await limit_bypass.send_long_text_sequenced(
                    msg_obj,
                    item.get("body") or text,
                    title=(item.get("title") or "پست")[:60],
                )
                if kb is not None:
                    await _with_flood_retry(
                        lambda: msg_obj.answer("⚙️ <b>اقدامات پست:</b>", reply_markup=kb, parse_mode="HTML")
                    )
                return
            await _with_flood_retry(
                lambda: msg_obj.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
            )
            return
        assert bot_obj is not None
        await _with_flood_retry(
            lambda: bot_obj.send_message(
                chat_id,
                text[:4090],
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        )

    if media_list:
        if msg_obj is not None:
            first_t = str(media_list[0].get("type") or "photo").lower()
            act = {"video": "upload_video", "voice": "upload_voice", "audio": "upload_audio", "document": "upload_document"}.get(
                first_t, "upload_photo"
            )
            await send_chat_action(msg_obj, act)
        workdir = new_workdir(chat_id or 0)
        try:
            downloaded = await service.download_post_media(media_list, workdir, max_files=10)
            if len(downloaded) >= 2:
                groupable_visual: list[tuple[str, object, str]] = []
                others: list[tuple[str, object, str]] = []
                for t, p, n in downloaded:
                    sz = p.stat().st_size if p.exists() else 0
                    if t == "photo" and 0 < sz <= PHOTO_LIMIT:
                        groupable_visual.append((t, p, n))
                    elif t == "video" and 0 < sz <= UPLOAD_LIMIT:
                        groupable_visual.append((t, p, n))
                    else:
                        others.append((t, p, n))
                all_groupable_docs = all(
                    t == "document" and p.exists() and 0 < p.stat().st_size <= UPLOAD_LIMIT
                    for t, p, _ in downloaded
                )

                if len(groupable_visual) >= 2:
                    media_group: list[InputMediaPhoto | InputMediaVideo] = []
                    for idx, (mtype, fpath, fname) in enumerate(groupable_visual[:10]):
                        f_in = FSInputFile(fpath, filename=fname)
                        cap_kw = {"caption": clamped_caption, "parse_mode": "HTML"} if idx == 0 else {}
                        if mtype == "video":
                            media_group.append(InputMediaVideo(media=f_in, supports_streaming=True, **cap_kw))
                        else:
                            media_group.append(InputMediaPhoto(media=f_in, **cap_kw))

                    group_sent = False
                    try:
                        if msg_obj is not None and hasattr(msg_obj, "answer_media_group"):
                            await _with_flood_retry(lambda: msg_obj.answer_media_group(media_group))
                            group_sent = True
                        elif bot_obj is not None:
                            await _with_flood_retry(lambda: bot_obj.send_media_group(chat_id, media_group))
                            group_sent = True
                    except (TelegramForbiddenError, TelegramRetryAfter):
                        raise
                    except Exception as mg_exc:
                        log.debug("tracker send_media_group fallback to sequential send: %s", mg_exc)

                    if group_sent:
                        # Deliver any extra non-visual or oversized attachments cleanly (send_path uses limit_bypass!)
                        for mtype, fpath, fname in others:
                            if msg_obj is not None:
                                await send_path(msg_obj, fpath, display_name=fname, caption=f"📎 {html.escape(fname)}", kind=mtype, sign=False)
                            elif bot_obj is not None:
                                await _send_single_media_via_bot(bot_obj, chat_id, mtype, fpath, fname, f"📎 {html.escape(fname)}", None)

                        src_name = source_label or item.get("source_name") or "منبع"
                        action_text = (
                            full_card
                            if caption_truncated
                            else f"🎞️ <b>آلبوم رسانه‌ای ({len(groupable_visual)} فایل)</b>  |  📌 {html.escape(src_name)}"
                        )
                        if reply_markup is not None or caption_truncated:
                            await _send_text(action_text, reply_markup)
                        return True

                if all_groupable_docs:
                    doc_group: list[InputMediaDocument] = []
                    for idx, (_, fpath, fname) in enumerate(downloaded[:10]):
                        f_in = FSInputFile(fpath, filename=fname)
                        cap_kw = {"caption": clamped_caption, "parse_mode": "HTML"} if idx == len(downloaded[:10]) - 1 else {}
                        doc_group.append(InputMediaDocument(media=f_in, **cap_kw))
                    try:
                        if msg_obj is not None and hasattr(msg_obj, "answer_media_group"):
                            await _with_flood_retry(lambda: msg_obj.answer_media_group(doc_group))
                            if reply_markup is not None or caption_truncated:
                                await _send_text(full_card if caption_truncated else f"📎 <b>{len(doc_group)} فایل پیوست</b>", reply_markup)
                            return True
                        if bot_obj is not None:
                            await _with_flood_retry(lambda: bot_obj.send_media_group(chat_id, doc_group))
                            if reply_markup is not None or caption_truncated:
                                await _send_text(full_card if caption_truncated else f"📎 <b>{len(doc_group)} فایل پیوست</b>", reply_markup)
                            return True
                    except (TelegramForbiddenError, TelegramRetryAfter):
                        raise
                    except Exception as dg_exc:
                        log.debug("tracker doc media_group fallback to sequential send: %s", dg_exc)

                # Mixed, oversized, or fallback non-groupable types: send each file in order + action bar
                for idx, (mtype, fpath, fname) in enumerate(downloaded):
                    cap_i = clamped_caption if idx == 0 else f"📎 {html.escape(fname)}"
                    if msg_obj is not None:
                        await send_path(msg_obj, fpath, display_name=fname, caption=cap_i, kind=mtype, sign=False)
                    elif bot_obj is not None:
                        await _send_single_media_via_bot(bot_obj, chat_id, mtype, fpath, fname, cap_i, None)
                if reply_markup is not None or caption_truncated:
                    await _send_text(full_card if caption_truncated else "⚙️ <b>اقدامات پست:</b>", reply_markup)
                return True

            if len(downloaded) == 1:
                mtype, fpath, fname = downloaded[0]
                kind = mtype if mtype in ("photo", "video", "voice", "audio", "document") else "document"
                over_upload = fpath.exists() and fpath.stat().st_size > UPLOAD_LIMIT
                use_overflow = caption_truncated or over_upload
                inline_rm = None if use_overflow else reply_markup

                if msg_obj is not None:
                    await send_path(
                        msg_obj,
                        fpath,
                        display_name=fname,
                        caption=clamped_caption,
                        kind=kind,
                        sign=False,
                        reply_markup=inline_rm,
                    )
                elif bot_obj is not None:
                    await _send_single_media_via_bot(bot_obj, chat_id, kind, fpath, fname, clamped_caption, inline_rm)

                if use_overflow:
                    await _send_text(full_card, reply_markup)
                return True
        except (TelegramForbiddenError, TelegramRetryAfter):
            raise
        except Exception as exc:
            log.warning("tracker full-media delivery degraded to text card (%s): %s", item.get("post_url"), exc)
        finally:
            cleanup(workdir)

    if has_media:
        degraded = _post_card_html(
            item,
            source_label=source_label,
            is_alert=is_alert,
            media_note=(
                "⚠️ <i>پیش‌نمایش مستقیم رسانه این پست در سرور مبدا محدود شده است؛ "
                "برای مشاهده یا دریافت فایل از «🔗 مشاهده در منبع» یا «📥 دانلود رسانه» استفاده کنید.</i>"
            ),
        )
        await _send_text(degraded, reply_markup)
        return True

    await _send_text(full_card, reply_markup)
    return True


async def send_live_alert(bot: Bot, user_id: int, source: dict, item: dict) -> None:
    """Deliver a live background alert with full media safely to `user_id`."""
    kb = _item_detail_kb(item)
    try:
        await deliver_full_post(
            bot,
            user_id,
            item,
            reply_markup=kb,
            source_label=source.get("name"),
            is_alert=True,
        )
    except TelegramForbiddenError:
        await db.tracker_toggle_alerts(user_id, source["id"])
    except TelegramRetryAfter:
        raise


# ---------- Entry & Back Hook ----------


async def _home_counts(uid: int) -> tuple[int, int, int]:
    sources, daily, saved = await asyncio.gather(
        db.tracker_list_sources(uid),
        db.tracker_daily_items(uid, hours=24, limit=25),
        db.tracker_list_saved(uid, limit=25),
    )
    return len(sources), len(daily), len(saved)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(TrackerSG.menu)
    uid = _uid_from(message)
    src_cnt, daily_cnt, saved_cnt = await _home_counts(uid)
    await message.answer(
        _entry_card_html(src_cnt, daily_cnt, saved_cnt),
        reply_markup=tracker_menu_kb(),
        parse_mode="HTML",
    )
    await message.answer("برای دیدن پست‌ها یا اتصال کانال خودتان، یک گزینه را بزنید.", reply_markup=_entry_inline_kb(src_cnt, daily_cnt, saved_cnt))


async def _back_to_tracker_menu(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.menu)
    uid = _uid_from(message)
    src_cnt, daily_cnt, saved_cnt = await _home_counts(uid)
    await message.answer(
        _entry_card_html(src_cnt, daily_cnt, saved_cnt),
        reply_markup=tracker_menu_kb(),
        parse_mode="HTML",
    )


register_back(TrackerSG.menu, core_back)
for _sub_state in (
    TrackerSG.add_source,
    TrackerSG.search_mine,
    TrackerSG.search_tg,
    TrackerSG.kw_include,
    TrackerSG.kw_exclude,
    TrackerSG.link_channel,
):
    register_back(_sub_state, _back_to_tracker_menu)


@router.callback_query(F.data == "tk:home")
async def cb_home(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(TrackerSG.menu)
    uid = _uid_from(call)
    src_cnt, daily_cnt, saved_cnt = await _home_counts(uid)
    if call.message:
        await _reply_or_edit(
            call.message,
            _entry_card_html(src_cnt, daily_cnt, saved_cnt),
            edit=True,
            reply_markup=_entry_inline_kb(src_cnt, daily_cnt, saved_cnt),
            parse_mode="HTML",
        )


# ---------- 1. Daily Channel Feed & Full-Media Browser ----------


async def _show_daily_feed(
    target: Message,
    uid: int,
    *,
    source_id: int | None = None,
    edit: bool = False,
) -> None:
    scope = str(source_id) if source_id is not None else "all"
    src_title = ""
    if source_id is not None:
        items, src = await asyncio.gather(
            db.tracker_daily_items(uid, source_id=source_id, hours=24, limit=20),
            db.tracker_get_source(uid, source_id),
        )
        src_title = src["name"] if src else f"منبع #{source_id}"
    else:
        items = await db.tracker_daily_items(uid, source_id=None, hours=24, limit=20)

    if not items:
        heading = f"پست‌های ۲۴ ساعت اخیر ({html.escape(src_title)})" if src_title else "خوراک روزانه کانال‌ها (۲۴ ساعت اخیر)"
        card = with_signature(
            step_card(
                "📅",
                heading,
                [
                    "◈ در ۲۴ ساعت گذشته پستی در این بخش ثبت نشده است.",
                    "◉ می‌توانید «📡 همه پست‌های اخیر» را ببینید یا از «⚙️ منابع من» همگام‌سازی زنده بزنید.",
                ],
            )
        )
    else:
        media_cnt = sum(1 for it in items if it.get("has_media") or it.get("media"))
        heading = f"پست‌های امروز: {html.escape(src_title)} ({len(items)})" if src_title else f"خوراک روزانه کانال‌ها ({len(items)} پست)"
        card = with_signature(
            step_card(
                "📅",
                heading,
                [
                    f"🗓️ <b>بازه زمانی:</b> ۲۴ ساعت اخیر  |  🖼️ <b>دارای رسانه:</b> <code>{media_cnt}</code> مورد",
                    "📖 برای ورق زدن کامل پست‌ها همراه با عکس/آلبوم/ویدیو روی «مرور دونه به دونه» یا هر عنوان بزنید:",
                ],
            )
        )
    kb = _daily_feed_kb(items, scope=scope, source_id=source_id)
    await _reply_or_edit(target, card, edit=edit, reply_markup=kb, parse_mode="HTML")


@router.message(StateFilter(None, TrackerSG), F.text == BTN_DAILY)
async def btn_daily_feed(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.menu)
    await _show_daily_feed(message, _uid_from(message), source_id=None, edit=False)


@router.callback_query(F.data == "tk:daily")
async def cb_daily_feed(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(TrackerSG.menu)
    if call.message:
        await _show_daily_feed(call.message, _uid_from(call), source_id=None, edit=True)


@router.callback_query(F.data.startswith("tk:sdaily:"))
async def cb_source_daily_feed(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await _show_daily_feed(call.message, _uid_from(call), source_id=int(raw_id), edit=True)


@router.callback_query(F.data.startswith("tk:dnav:"))
async def cb_daily_nav(call: CallbackQuery) -> None:
    parts = call.data.split(":", 3)
    if len(parts) != 4 or not parts[3].isdigit():
        await call.answer("آدرس مرور نامعتبر است.", show_alert=True)
        return
    scope, idx = parts[2], int(parts[3])
    source_id = int(scope) if scope.isdigit() else None
    uid = _uid_from(call)
    items = await db.tracker_daily_items(uid, source_id=source_id, hours=24, limit=20)
    if not items:
        await call.answer("پستی در ۲۴ ساعت اخیر موجود نیست.", show_alert=True)
        return
    idx = max(0, min(idx, len(items) - 1))
    item = items[idx]
    await call.answer(f"پست {idx + 1} از {len(items)}")

    nav_btns: list[InlineKeyboardButton] = []
    if idx > 0:
        nav_btns.append(InlineKeyboardButton(text=f"◀️ قبلی ({idx}/{len(items)})", callback_data=f"tk:dnav:{scope}:{idx - 1}"))
    if idx + 1 < len(items):
        nav_btns.append(InlineKeyboardButton(text=f"بعدی ({idx + 2}/{len(items)}) ▶️", callback_data=f"tk:dnav:{scope}:{idx + 1}"))
    if call.message:
        await deliver_full_post(
            call.message,
            call.message,
            item,
            reply_markup=_item_detail_kb(item, nav_btns=nav_btns or None),
        )


@router.callback_query(F.data.startswith("tk:ddigest:"))
async def cb_daily_digest(call: CallbackQuery) -> None:
    scope = call.data.split(":", 2)[2]
    source_id = int(scope) if scope.isdigit() else None
    uid = _uid_from(call)
    items = await db.tracker_daily_items(uid, source_id=source_id, hours=24, limit=_DAILY_DIGEST_COUNT)
    if not items:
        await call.answer("پستی برای ارسال بسته روزانه پیدا نشد.", show_alert=True)
        return
    await call.answer(f"در حال ارسال {len(items)} پست روزانه با رسانه…")
    if not call.message:
        return
    for pos, item in enumerate(items):
        await deliver_full_post(
            call.message,
            call.message,
            item,
            reply_markup=_item_detail_kb(item),
        )
        if pos + 1 < len(items):
            await asyncio.sleep(0.25)


# ---------- 2. Saved Posts / Bookmarks (⭐ پست‌های ذخیره‌شده) ----------


async def _show_saved_list(target: Message, uid: int, *, page: int = 0, edit: bool = False) -> None:
    saved_items = await db.tracker_list_saved(uid, limit=40)
    if not saved_items:
        card = with_signature(
            step_card(
                "⭐",
                "پست‌های ذخیره‌شده شما",
                [
                    "◈ هنوز هیچ پستی را ذخیره نکرده‌اید.",
                    "◉ هنگام مشاهده هر پست روی «⭐ ذخیره پست» بزنید تا همیشه همراه با رسانه‌هایش در دسترس باشد.",
                ],
            )
        )
    else:
        card = with_signature(
            step_card(
                "⭐",
                f"پست‌های ذخیره‌شده ({len(saved_items)} مورد)",
                ["◈ برای مشاهده مجدد پست با تمام تصاویر، ویدیوها و فایل‌هایش روی هر عنوان بزنید:"],
            )
        )
    await _reply_or_edit(target, card, edit=edit, reply_markup=_saved_list_kb(saved_items, page=page), parse_mode="HTML")


@router.message(StateFilter(None, TrackerSG), F.text == BTN_SAVED)
async def btn_saved_posts(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.menu)
    await _show_saved_list(message, _uid_from(message), page=0, edit=False)


@router.callback_query(F.data.startswith("tk:saved:"))
async def cb_saved_list(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(TrackerSG.menu)
    raw_p = call.data.split(":", 2)[2]
    page = int(raw_p) if raw_p.isdigit() else 0
    if call.message:
        await _show_saved_list(call.message, _uid_from(call), page=page, edit=True)


@router.callback_query(F.data.startswith("tk:save:"))
async def cb_save_item(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("پست نامعتبر است.", show_alert=True)
        return
    uid = _uid_from(call)
    item = await db.tracker_get_item(uid, int(raw_id))
    if not item:
        await call.answer("این پست دیگر موجود نیست.", show_alert=True)
        return
    _, created = await db.tracker_save_post(
        uid,
        source_name=item.get("source_name") or "",
        title=item.get("title") or "پست",
        body=item.get("body") or "",
        post_url=item.get("post_url") or f"item:{item['id']}",
        media=item.get("media") or [],
    )
    await call.answer("در پست‌های ذخیره‌شده ثبت شد ⭐" if created else "این پست قبلاً ذخیره شده است ⭐")


@router.callback_query(F.data.startswith("tk:sv:"))
async def cb_view_saved(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("شناسه نامعتبر است.", show_alert=True)
        return
    saved = await db.tracker_get_saved(_uid_from(call), int(raw_id))
    if not saved:
        await call.answer("این پست ذخیره‌شده پیدا نشد یا حذف شده است.", show_alert=True)
        return
    await call.answer("در حال دریافت پست و رسانه‌ها…" if saved.get("media") else "")
    if call.message:
        await deliver_full_post(
            call.message,
            call.message,
            saved,
            reply_markup=_saved_detail_kb(saved),
        )


@router.callback_query(F.data.startswith("tk:svdel:"))
async def cb_delete_saved(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("شناسه نامعتبر است.", show_alert=True)
        return
    uid = _uid_from(call)
    ok = await db.tracker_delete_saved(uid, int(raw_id))
    await call.answer("از لیست ذخیره‌شده حذف شد 🗑️" if ok else "قبلاً حذف شده است.")
    if call.message:
        await _show_saved_list(call.message, uid, page=0, edit=True)


@router.callback_query(F.data.startswith("tk:svdl:"))
async def cb_saved_download_handoff(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("شناسه نامعتبر است.", show_alert=True)
        return
    saved = await db.tracker_get_saved(_uid_from(call), int(raw_id))
    if not saved:
        await call.answer("این پست ذخیره‌شده پیدا نشد.", show_alert=True)
        return
    await call.answer()
    url = saved.get("post_url") or ""
    rows: list[list[InlineKeyboardButton]] = []
    cp_url = safe_copy_btn("📋 کپی لینک پست برای دانلودر", url, allow_truncate=False)
    if cp_url:
        rows.append([cp_url])
    if url.startswith(("http://", "https://")):
        rows.append([InlineKeyboardButton(text="🔗 باز کردن پست اصلی", url=url)])
    rows.append(
        [
            InlineKeyboardButton(text="⬇️ رفتن به دانلودر چنته", callback_data="ctx:goto:downloader"),
            InlineKeyboardButton(text="🔙 بازگشت به پست", callback_data=f"tk:sv:{saved['id']}"),
        ]
    )
    if call.message:
        await _reply_or_edit(
            call.message,
            with_signature(
                step_card(
                    "📥",
                    "دانلود رسانه با چنته",
                    [
                        f"🎬 <b>پست:</b> {html.escape(saved['title'][:80])}",
                        f"📦 <b>وضعیت رسانه:</b> {_media_summary_label(saved)}",
                        f"🔗 <code>{html.escape(url)}</code>",
                        "◈ لینک را کپی کرده یا وارد «دانلودر» شوید و بفرستید تا فایل/ویدیو با بالاترین کیفیت دانلود شود.",
                    ],
                )
            ),
            edit=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


# ---------- 3. Add Source Flow (Live Validation + Initial FTS5 Seed) ----------


async def _show_add_prompt(target: Message, state: FSMContext, *, edit: bool = False) -> None:
    await state.set_state(TrackerSG.add_source)
    await state.update_data(add_hint_type=None)
    card = with_signature(
        step_card(
            "➕",
            "افزودن کانال یا منبع جدید به رصدگر هوشمند",
            [
                "📢 <b>کانال تلگرام عمومی:</b> مثلاً <code>@zoomit_ir</code> یا <code>https://t.me/telegram</code>",
                "📰 <b>فید RSS / Atom:</b> لینک مستقیم فید XML/RSS سایت",
                "🌐 <b>وب‌سایت:</b> آدرس سایت (فید RSS آن در صورت وجود خودکار کشف می‌شود)",
                "",
                "◈ می‌توانید همین الان آیدی یا لینک را مستقیماً بفرستید یا نوع منبع را از دکمه‌ها انتخاب کنید.",
            ],
        )
    )
    await _reply_or_edit(target, card, edit=edit, reply_markup=_add_type_kb(), parse_mode="HTML")


@router.message(StateFilter(None, TrackerSG), F.text == BTN_ADD)
async def btn_add_source(message: Message, state: FSMContext) -> None:
    await _show_add_prompt(message, state, edit=False)


@router.callback_query(F.data == "tk:add")
async def cb_add_source(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await _show_add_prompt(call.message, state, edit=True)


async def prompt_link_channel(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.link_channel)
    await message.answer(step_card("📢", "اتصال کانال خودتان", [
        "چنته را به مدیران کانالتان اضافه کنید؛ سپس یک پست کانال را اینجا فوروارد کنید.",
        "برای کانال عمومی، آیدی مثل <code>@my_channel</code> هم کافی است.",
        "پست‌های جدید پس از اتصال در رصدگر شما ثبت می‌شوند؛ آرشیو قدیمی خودکار وارد نمی‌شود.",
        "دسترسی شما به مدیریت کانال بررسی می‌شود. کانال خصوصی باید فوروارد را مجاز بداند؛ در غیر این صورت شناسه عددی کانال را بفرستید.",
    ], "یک پست کانالتان را فوروارد کنید:"), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="➕ افزودن چنته به کانال", url="https://t.me/ChantehTools_bot?startchannel=true&admin=post_messages"),
    ]]), parse_mode="HTML")


@router.callback_query(F.data == "tk:link")
async def cb_link_channel(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await prompt_link_channel(call.message, state)


@router.message(TrackerSG.link_channel, ~F.text.in_(MENU_TEXTS))
async def receive_link_channel(message: Message, state: FSMContext) -> None:
    from modules.tracker.channels import link_channel
    origin = getattr(message, "forward_origin", None)
    channel = getattr(origin, "chat", None)
    raw = (message.text or "").strip()
    if raw.startswith(("https://t.me/", "http://t.me/")):
        raw = "@" + raw.split("t.me/", 1)[1].removeprefix("s/").split("/", 1)[0]
    reference = channel.id if channel else int(raw) if raw.lstrip("-").isdigit() else raw
    if not reference:
        await message.answer("یک پست کانال را فوروارد کنید یا آیدی عمومی کانال را بفرستید.")
        return
    try:
        source, _ = await link_channel(message.bot, message.from_user.id, reference)
        await state.set_state(TrackerSG.menu)
        await message.answer(step_card("📢", "کانال متصل شد", [
            html.escape(source["name"]), "پست‌های جدید این کانال در رصدگر شما دیده می‌شوند.",
        ], "برای مدیریت، یکی از دکمه‌های زیر را بزنید:"), reply_markup=_source_control_kb(source), parse_mode="HTML")
    except service.SourceError as exc:
        await message.answer(html.escape(str(exc)), parse_mode="HTML")
    except Exception:
        await message.answer("کانال در دسترس نیست؛ آیدی و دسترسی مدیریت خودتان و ربات را بررسی کنید.")


@router.my_chat_member()
async def channel_membership(event: ChatMemberUpdated) -> None:
    from modules.tracker.channels import link_channel
    if event.chat.type != "channel":
        return
    if event.new_chat_member.status not in ("creator", "administrator"):
        await db.tracker_channel_disable(event.chat.id)
        return
    if event.from_user and not event.from_user.is_bot:
        try:
            await link_channel(event.bot, event.from_user.id, event.chat.id)
        except Exception:
            log.info("Channel link could not be verified; the admin can retry with /channel.")


@router.channel_post()
@router.edited_channel_post()
async def receive_channel_post(message: Message) -> None:
    from modules.tracker.channels import ingest_post
    await ingest_post(message, message.bot, notify=send_live_alert)


@router.callback_query(F.data.startswith("tk:type:"))
async def cb_pick_source_type(call: CallbackQuery, state: FSMContext) -> None:
    stype = call.data.split(":", 2)[2]
    if stype not in service.SOURCE_TYPES:
        await call.answer("نوع منبع نامعتبر است.", show_alert=True)
        return
    await call.answer()
    await state.set_state(TrackerSG.add_source)
    await state.update_data(add_hint_type=stype)
    ico, lbl = service.SOURCE_TYPES[stype]
    examples = {
        "telegram": "<code>@telegram</code> یا <code>https://t.me/zoomit_ir</code>",
        "rss": "<code>https://example.com/feed.xml</code>",
        "web": "<code>https://digiato.com</code>",
    }
    if call.message:
        await _reply_or_edit(
            call.message,
            with_signature(
                step_card(
                    ico,
                    f"ثبت {lbl}",
                    [
                        f"◈ آیدی یا آدرس عمومی مورد نظر را ارسال کنید (مثال: {examples.get(stype, '')}).",
                        "◉ پس از ثبت، آخرین پست‌ها همراه با رسانه‌هایشان برای جستجوی سریع ذخیره می‌شوند.",
                    ],
                )
            ),
            edit=True,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:add")]]
            ),
            parse_mode="HTML",
        )


@router.message(TrackerSG.add_source, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_new_source(message: Message, state: FSMContext) -> None:
    uid = _uid_from(message)
    data = await state.get_data()
    hint_type = data.get("add_hint_type")
    raw = (message.text or "").strip()
    status = await message.answer(bidi_safe("⏳ در حال بررسی کانال یا سایت و دریافت پست‌های تازه…"), parse_mode="HTML")
    try:
        src, created, indexed = await run_limited(
            service.add_and_sync_source,
            uid,
            raw,
            hint_type=hint_type,
            user_id=uid,
        )
        await state.set_state(TrackerSG.menu)
        headline = "منبع جدید با موفقیت ثبت و همگام‌سازی شد ✅" if created else "این منبع قبلاً ثبت شده بود و بروزرسانی شد 🔄"
        ico, st_lbl = service.SOURCE_TYPES.get(src["source_type"], ("🌐", "وب"))
        await message.answer(
            with_signature(
                step_card(
                    ico,
                    headline,
                    [
                        f"📌 <b>نام:</b> {html.escape(src['name'])} ({st_lbl})",
                        f"🔗 <b>آدرس:</b> <code>{html.escape(src['handle_or_url'])}</code>",
                        f"🗂️ <b>پست‌های آماده جستجو:</b> <code>{src.get('item_count', indexed)}</code> مورد",
                        "🔔 رصد خودکار تمام‌رسانه‌ای برای پست‌های جدید این منبع فعال است.",
                    ],
                )
            ),
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )
    except service.SourceError as exc:
        await message.answer(
            step_card("❌", "افزودن کانال یا سایت کامل نشد", ["لینک یا آیدی را بررسی کنید؛ کانال باید عمومی و قابل مشاهده باشد. سپس دوباره بفرستید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("tracker add source error (%s): %s", raw, exc)
        await message.answer(
            step_card("⚠️", "خطا در ارتباط با منبع", ["◈ منبع در دسترس نبود یا پاسخ معتبر ارسال نکرد؛ لطفاً آدرس را بررسی کنید."]),
            parse_mode="HTML",
        )
    finally:
        await safe_delete(status)


@router.callback_query(F.data.startswith("tk:addch:"))
async def cb_quick_add_channel(call: CallbackQuery, state: FSMContext) -> None:
    ch = call.data.split(":", 2)[2].strip()
    uid = _uid_from(call)
    await call.answer(f"در حال افزودن @{ch}…")
    try:
        src, _, _ = await run_limited(
            service.add_and_sync_source,
            uid,
            f"@{ch}",
            hint_type="telegram",
            user_id=uid,
        )
        await state.set_state(TrackerSG.menu)
        if call.message:
            await _reply_or_edit(
                call.message,
                _source_card_html(src),
                edit=True,
                reply_markup=_source_control_kb(src),
                parse_mode="HTML",
            )
    except Exception as exc:
        if call.message:
            await call.message.answer(
                step_card("❌", f"افزودن @{html.escape(ch)} کامل نشد", ["عمومی بودن و درست بودن آیدی کانال را بررسی کنید و دوباره بفرستید."]),
                parse_mode="HTML",
            )


# ---------- 4. Search Mode 1: 🔍 جستجو در منابع من (SQLite FTS5 + Persian Normalization) ----------


async def _prompt_search_mine(target: Message, state: FSMContext, *, edit: bool = False) -> None:
    await state.set_state(TrackerSG.search_mine)
    card = with_signature(
        step_card(
            "🔍",
            "جستجوی دقیق در منابع من",
            [
                "◈ کلمه، چند کلمه یا <code>\"عبارت دقیق\"</code> مورد نظر خود را بفرستید.",
                "◉ مثال‌ها: <code>بیت کوین تحلیل</code>  |  <code>\"هوش مصنوعی\" -تبلیغات</code>",
                "نتیجه‌ها شامل پست‌های کانال‌ها و سایت‌هایی است که خودتان اضافه کرده‌اید.",
            ],
        )
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📅 خوراک روزانه", callback_data="tk:daily"),
                InlineKeyboardButton(text="📡 همه پست‌ها", callback_data="tk:feed"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home")],
        ]
    )
    await _reply_or_edit(target, card, edit=edit, reply_markup=kb, parse_mode="HTML")


@router.message(StateFilter(None, TrackerSG), F.text == BTN_SEARCH_MINE)
async def btn_search_mine(message: Message, state: FSMContext) -> None:
    await _prompt_search_mine(message, state, edit=False)


@router.callback_query(F.data == "tk:sm")
async def cb_search_mine(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await _prompt_search_mine(call.message, state, edit=True)


@router.message(TrackerSG.search_mine, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_search_mine(message: Message, state: FSMContext) -> None:
    uid = _uid_from(message)
    query = (message.text or "").strip()
    sources, items = await service.search_my_sources(uid, query, limit=12)
    await state.set_state(TrackerSG.menu)
    if not sources and not items:
        all_sources = await db.tracker_list_sources(uid)
        hint = (
            "هنوز هیچ منبعی ثبت نکرده‌اید؛ ابتدا از «➕ افزودن کانال / منبع» کانال یا سایت اضافه کنید."
            if not all_sources
            else "هیچ پستی در منابع ذخیره‌شده شما با این عبارت مطابقت نداشت؛ می‌توانید «🌐 جستجو در تلگرام» را امتحان کنید."
        )
        await message.answer(
            with_signature(step_card("🔎", f"نتیجه‌ای برای «{html.escape(query[:60])}» پیدا نشد", [f"◈ {hint}"])),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🌐 جستجو در کل تلگرام", callback_data="tk:stg"),
                        InlineKeyboardButton(text="➕ افزودن منبع", callback_data="tk:add"),
                    ],
                    [InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home")],
                ]
            ),
            parse_mode="HTML",
        )
        return

    lines = [
        f"🎯 <b>نتایج دقیق یافت‌شده:</b> <code>{len(items)}</code> پست  |  <code>{len(sources)}</code> منبع",
        "◈ برای مشاهده کامل پست همراه با عکس/ویدیو، ذخیره یا کپی تمیز روی هر مورد بزنید:",
    ]
    await message.answer(
        with_signature(step_card("🔍", f"جستجو در منابع من: {html.escape(query[:50])}", lines)),
        reply_markup=_search_mine_results_kb(sources, items),
        parse_mode="HTML",
    )


# ---------- 5. Search Mode 2: 🌐 جستجو در تلگرام (Public OSS Search + Live t.me/s/) ----------


async def _prompt_search_tg(target: Message, state: FSMContext, *, edit: bool = False) -> None:
    await state.set_state(TrackerSG.search_tg)
    card = with_signature(
        step_card(
            "🌐",
            "جستجو در کانال‌های عمومی تلگرام",
            [
                "◈ موضوع، نام کانال یا عبارت دقیق مورد نظر را بفرستید (مثلاً: <code>\"هوش مصنوعی\" فارسی</code> یا <code>اخبار بیت‌کوین</code>).",
                "◉ کانال‌ها و پست‌های عمومی مرتبط را می‌بینید؛ روی هر نتیجه بزنید تا باز شود.",
                "✨ می‌توانید هر کانالِ یافت‌شده را با یک کلیک به لیست رصد اضافه یا پست را ذخیره کنید.",
            ],
        )
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home")]])
    await _reply_or_edit(target, card, edit=edit, reply_markup=kb, parse_mode="HTML")


@router.message(StateFilter(None, TrackerSG), F.text == BTN_SEARCH_TG)
async def btn_search_tg(message: Message, state: FSMContext) -> None:
    await _prompt_search_tg(message, state, edit=False)


@router.callback_query(F.data == "tk:stg")
async def cb_search_tg(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await _prompt_search_tg(call.message, state, edit=True)


@router.message(TrackerSG.search_tg, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_search_tg(message: Message, state: FSMContext) -> None:
    uid = _uid_from(message)
    query = (message.text or "").strip()
    status = await message.answer(bidi_safe("⏳ در حال جستجوی کانال‌ها و پست‌های عمومی تلگرام…"), parse_mode="HTML")
    try:
        hits = await run_limited(service.search_public_telegram, query, limit=10, user_id=uid)
        await state.set_state(TrackerSG.menu)
        if not hits:
            await message.answer(
                with_signature(
                    step_card(
                        "🌐",
                        f"نتیجه‌ای در تلگرام برای «{html.escape(query[:60])}» یافت نشد",
                        ["◈ عبارت کوتاه‌تر یا کلمات کلیدی ساده‌تر امتحان کنید."],
                    )
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🌐 جستجوی مجدد", callback_data="tk:stg")],
                        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home")],
                    ]
                ),
                parse_mode="HTML",
            )
            return

        live_cnt = sum(1 for h in hits if h.live_verified)
        lines = [
            f"📡 <b>نتایج یافت‌شده:</b> <code>{len(hits)}</code> مورد (<code>{live_cnt}</code> پست تأییدشده زنده از <code>t.me/s/</code>)",
            "◈ روی هر نتیجه بزنید تا پست (همراه رسانه در صورت وجود)، لینک و دکمه افزودن مستقیم کانال نمایش داده شود:",
        ]
        await message.answer(
            with_signature(step_card("🌐", f"نتایج تلگرام: {html.escape(query[:50])}", lines)),
            reply_markup=_public_tg_results_kb(uid, hits),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("public telegram search failed (%s): %s", query, exc)
        await message.answer(
            step_card("⚠️", "خطا در جستجوی عمومی تلگرام", ["◈ ارتباط با موتور جستجو موقتاً ناموفق بود؛ لحظاتی بعد دوباره تلاش کنید."]),
            parse_mode="HTML",
        )
    finally:
        await safe_delete(status)


@router.callback_query(F.data.startswith("tk:pub:"))
async def cb_view_public_hit(call: CallbackQuery) -> None:
    tok = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    hit = _PUB_HIT_STORE.get(tok, uid)
    if not hit:
        await call.answer("این نتیجه منقضی شده؛ دوباره جستجو کنید.", show_alert=True)
        return
    media_dicts = hit.media_dicts()
    await call.answer("در حال دریافت پست و رسانه‌ها…" if media_dicts else "")
    if not call.message:
        return
    kb = _public_hit_detail_kb(hit, tok)
    if media_dicts:
        item_like = {
            "source_type": "telegram",
            "source_name": f"{hit.channel_title} (@{hit.channel})",
            "title": hit.title,
            "body": hit.snippet,
            "post_url": hit.post_url,
            "published_at": hit.published_at,
            "has_media": True,
            "media": media_dicts,
        }
        await deliver_full_post(call.message, call.message, item_like, reply_markup=kb)
        return

    badge = "✅ کانال در دسترس است" if hit.live_verified else "🔎 نتیجه جستجوی اینترنتی"
    card = with_signature(
        step_card(
            "📢",
            html.escape(hit.title),
            [
                f"📌 <b>کانال:</b> {html.escape(hit.channel_title)} (<code>@{html.escape(hit.channel)}</code>)",
                f"🏷 <b>وضعیت:</b> {badge}  |  🕒 <code>{html.escape(hit.published_at)}</code>",
                "",
                html.escape(hit.snippet),
            ],
        )
    )
    await _reply_or_edit(
        call.message,
        card,
        edit=True,
        reply_markup=kb,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("tk:pubsave:"))
async def cb_save_public_hit(call: CallbackQuery) -> None:
    tok = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    hit = _PUB_HIT_STORE.get(tok, uid)
    if not hit:
        await call.answer("این نتیجه منقضی شده است.", show_alert=True)
        return
    _, created = await db.tracker_save_post(
        uid,
        source_name=hit.channel_title or f"@{hit.channel}",
        title=hit.title,
        body=hit.snippet,
        post_url=hit.post_url,
        media=hit.media_dicts(),
    )
    await call.answer("در پست‌های ذخیره‌شده ثبت شد ⭐" if created else "این پست قبلاً ذخیره شده است ⭐")


# ---------- 6. Manage Sources, Sync & Keywords ----------


async def _show_manage(target: Message, uid: int, *, page: int = 0, edit: bool = False) -> None:
    sources = await db.tracker_list_sources(uid, limit=50)
    if not sources:
        card = with_signature(
            step_card(
                "⚙️",
                "کانال‌ها و منابع من",
                ["◈ هنوز هیچ منبعی ثبت نکرده‌اید.", "◉ با زدن «➕ افزودن منبع» اولین کانال تلگرام، RSS یا سایت خود را اضافه کنید."],
            )
        )
    else:
        active_cnt = sum(1 for s in sources if s["is_active"])
        alert_cnt = sum(1 for s in sources if s["is_active"] and s["alerts_enabled"])
        card = with_signature(
            step_card(
                "⚙️",
                f"کانال‌ها و منابع شما ({len(sources)} منبع)",
                [
                    f"🟢 <b>فعال:</b> <code>{active_cnt}</code>  |  🔔 <b>اعلان خودکار:</b> <code>{alert_cnt}</code>",
                    "◈ برای مرور پست‌های امروز، همگام‌سازی فوری، فیلتر کلمات یا حذف روی هر منبع بزنید:",
                ],
            )
        )
    kb = _manage_list_kb(sources, page=page)
    await _reply_or_edit(target, card, edit=edit, reply_markup=kb, parse_mode="HTML")


@router.message(StateFilter(None, TrackerSG), F.text == BTN_MANAGE)
async def btn_manage(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.menu)
    await _show_manage(message, _uid_from(message), page=0, edit=False)


@router.callback_query(F.data.startswith("tk:mgr:"))
async def cb_manage(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(TrackerSG.menu)
    raw_p = call.data.split(":", 2)[2]
    page = int(raw_p) if raw_p.isdigit() else 0
    if call.message:
        await _show_manage(call.message, _uid_from(call), page=page, edit=True)


@router.callback_query(F.data.startswith("tk:src:"))
async def cb_source_detail(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    src = await db.tracker_get_source(_uid_from(call), int(raw_id))
    if not src:
        await call.answer("این منبع پیدا نشد یا حذف شده است.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await _reply_or_edit(
            call.message,
            _source_card_html(src),
            edit=True,
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:sync:"))
async def cb_sync_source(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    uid = _uid_from(call)
    await call.answer("در حال همگام‌سازی زنده…")
    try:
        src, new_items = await run_limited(service.sync_source, uid, int(raw_id), initial_seed=False, user_id=uid)
    except Exception as exc:
        if call.message:
            await call.message.answer(
                step_card("⚠️", "دریافت پست‌های تازه کامل نشد", ["کمی بعد «بروزرسانی» را بزنید؛ پست‌های قبلی را می‌توانید همچنان ببینید."]),
                parse_mode="HTML",
            )
        return
    if not src:
        return
    if call.message:
        extra = (
            f"\n\n✨ <b>{len(new_items)} پست جدید</b> آماده مشاهده و جستجو شد."
            if new_items
            else "\n\n◉ پست جدیدی نسبت به بررسی قبلی وجود نداشت."
        )
        await _reply_or_edit(
            call.message,
            _source_card_html(src) + extra,
            edit=True,
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:tog:"))
async def cb_toggle_source(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    src = await db.tracker_toggle_source(_uid_from(call), int(raw_id))
    if not src:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer("رصد فعال شد ▶️" if src["is_active"] else "رصد متوقف شد ⏸️")
    if call.message:
        await _reply_or_edit(
            call.message,
            _source_card_html(src),
            edit=True,
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:alrt:"))
async def cb_toggle_alerts(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    src = await db.tracker_toggle_alerts(_uid_from(call), int(raw_id))
    if not src:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer("اعلان خودکار روشن شد 🔔" if src["alerts_enabled"] else "اعلان خودکار خاموش شد 🔕")
    if call.message:
        await _reply_or_edit(
            call.message,
            _source_card_html(src),
            edit=True,
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:del:"))
async def cb_delete_source(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    uid = _uid_from(call)
    ok = await db.tracker_delete_source(uid, int(raw_id))
    await call.answer("منبع و پست‌های کش‌شده آن حذف شد 🗑️" if ok else "منبع قبلاً حذف شده است.")
    if call.message:
        await _show_manage(call.message, uid, page=0, edit=True)


# ---------- Keyword Filter Flows ----------


@router.callback_query(F.data.startswith("tk:kw:"))
async def cb_kw_menu(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    src = await db.tracker_get_source(_uid_from(call), int(raw_id))
    if not src:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer()
    inc = "، ".join(src["include_keywords"]) if src["include_keywords"] else "همه پست‌ها"
    exc = "، ".join(src["exclude_keywords"]) if src["exclude_keywords"] else "ندارد"
    if call.message:
        await _reply_or_edit(
            call.message,
            with_signature(
                step_card(
                    "🎯",
                    f"فیلتر کلمات: {html.escape(src['name'])}",
                    [
                        f"✅ <b>کلمات شکار (اعلان فقط در صورت وجود):</b> {html.escape(inc)}",
                        f"🚫 <b>کلمات مسدود (حذف از اعلان):</b> {html.escape(exc)}",
                        "✨ اختلاف «ی» و «ک» فارسی و عربی، جستجو را مختل نمی‌کند.",
                    ],
                )
            ),
            edit=True,
            reply_markup=_keyword_menu_kb(src["id"]),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:kwinc:"))
async def cb_kw_include_prompt(call: CallbackQuery, state: FSMContext) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    await call.answer()
    await state.set_state(TrackerSG.kw_include)
    await state.update_data(kw_src_id=int(raw_id))
    if call.message:
        await call.message.answer(
            step_card(
                "✅",
                "ثبت کلمات شکار",
                ["◈ کلمات یا عبارات مورد نظر را با کاما (،) جدا کرده و ارسال کنید (مثال: <code>تخفیف، بیت کوین، هوش مصنوعی</code>)."],
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:kwexc:"))
async def cb_kw_exclude_prompt(call: CallbackQuery, state: FSMContext) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    await call.answer()
    await state.set_state(TrackerSG.kw_exclude)
    await state.update_data(kw_src_id=int(raw_id))
    if call.message:
        await call.message.answer(
            step_card(
                "🚫",
                "ثبت کلمات مسدود",
                ["◈ کلمات تبلیغاتی یا ناخواسته را با کاما (،) جدا کرده و ارسال کنید (مثال: <code>تبلیغات، اسپانسر، رزرو</code>)."],
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:kwclr:"))
async def cb_kw_clear(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    src = await db.tracker_set_keywords(_uid_from(call), int(raw_id), include_keywords=(), exclude_keywords=())
    if not src:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer("تمام فیلترهای کلمات پاک شد 🧹")
    if call.message:
        await _reply_or_edit(
            call.message,
            _source_card_html(src),
            edit=True,
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.message(TrackerSG.kw_include, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_kw_include(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    src_id = int(data.get("kw_src_id") or 0)
    kws = service.parse_keywords_input(message.text or "")
    src = await db.tracker_set_keywords(_uid_from(message), src_id, include_keywords=kws)
    await state.set_state(TrackerSG.menu)
    if not src:
        await message.answer(step_card("❌", "منبع پیدا نشد", ["◈ لطفاً از «⚙️ کانال‌ها و منابع من» دوباره انتخاب کنید."]), parse_mode="HTML")
        return
    await message.answer(_source_card_html(src), reply_markup=_source_control_kb(src), parse_mode="HTML")


@router.message(TrackerSG.kw_exclude, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_kw_exclude(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    src_id = int(data.get("kw_src_id") or 0)
    kws = service.parse_keywords_input(message.text or "")
    src = await db.tracker_set_keywords(_uid_from(message), src_id, exclude_keywords=kws)
    await state.set_state(TrackerSG.menu)
    if not src:
        await message.answer(step_card("❌", "منبع پیدا نشد", ["◈ لطفاً از «⚙️ کانال‌ها و منابع من» دوباره انتخاب کنید."]), parse_mode="HTML")
        return
    await message.answer(_source_card_html(src), reply_markup=_source_control_kb(src), parse_mode="HTML")


# ---------- 7. Recent Feed, Full-Media Item Detail, Download Handoff & Clean Share ----------


async def _show_feed(target: Message, uid: int, *, source_id: int | None = None, edit: bool = True) -> None:
    items = await db.tracker_recent_items(uid, source_id=source_id, limit=12)
    if not items:
        card = with_signature(
            step_card("📡", "پستی ذخیره نشده است", ["◈ ابتدا منبعی اضافه کنید یا «🔄 بررسی الان» را بزنید."])
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="➕ افزودن منبع", callback_data="tk:add")],
                [InlineKeyboardButton(text="🔙 بازگشت", callback_data="tk:home")],
            ]
        )
    else:
        card = with_signature(
            step_card(
                "📡",
                f"آخرین پست‌های دریافت‌شده ({len(items)} مورد)",
                ["◈ برای مشاهده کامل پست همراه با عکس، آلبوم، ویدیو یا فایل روی هر عنوان بزنید:"],
            )
        )
        rows = [
            [
                InlineKeyboardButton(
                    text=f"{_media_badge(it)} {it['title'][:46]}",
                    callback_data=f"tk:item:{it['id']}",
                )
            ]
            for it in items[:10]
        ]
        rows.append(
            [
                InlineKeyboardButton(text="📅 خوراک روزانه", callback_data="tk:daily"),
                InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"tk:src:{source_id}" if source_id else "tk:home"),
            ]
        )
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await _reply_or_edit(target, card, edit=edit, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "tk:feed")
async def cb_feed(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await _show_feed(call.message, _uid_from(call), source_id=None, edit=True)


@router.callback_query(F.data.startswith("tk:sfeed:"))
async def cb_source_feed(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await _show_feed(call.message, _uid_from(call), source_id=int(raw_id), edit=True)


@router.callback_query(F.data.startswith("tk:item:"))
async def cb_view_item(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("پست نامعتبر است.", show_alert=True)
        return
    item = await db.tracker_get_item(_uid_from(call), int(raw_id))
    if not item:
        await call.answer("این پست منقضی شده یا حذف شده است.", show_alert=True)
        return
    await call.answer("در حال دریافت پست و رسانه‌ها…" if item.get("media") else "")
    if not call.message:
        return
    await deliver_full_post(
        call.message,
        call.message,
        item,
        reply_markup=_item_detail_kb(item),
    )


@router.callback_query(F.data.startswith("tk:share:"))
async def cb_clean_share(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("پست نامعتبر است.", show_alert=True)
        return
    item = await db.tracker_get_item(_uid_from(call), int(raw_id))
    if not item:
        await call.answer("پست پیدا نشد.", show_alert=True)
        return
    await call.answer("نسخه تمیز آماده کپی شد ✅")
    clean_share = f"{item['title']}\n\n{item['body'][:180]}\n\n{service.CAPTURE_SIGNATURE}"
    rows: list[list[InlineKeyboardButton]] = []
    cp_btn = safe_copy_btn("📋 کپی متن تمیز", clean_share, allow_truncate=True)
    if cp_btn:
        rows.append([cp_btn])
    rows.append(
        [
            InlineKeyboardButton(text="⭐ ذخیره پست", callback_data=f"tk:save:{item['id']}"),
            InlineKeyboardButton(text="🔙 بازگشت به پست", callback_data=f"tk:item:{item['id']}"),
        ]
    )
    if call.message:
        await _reply_or_edit(
            call.message,
            step_card(
                "📤",
                "کپی و اشتراک‌گذاری تمیز",
                [html.escape(item["title"]), "", html.escape(item["body"][:800]), "", f"<i>{html.escape(service.CAPTURE_SIGNATURE)}</i>"],
            ),
            edit=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tk:dl:"))
async def cb_download_handoff(call: CallbackQuery) -> None:
    raw_id = call.data.split(":", 2)[2]
    if not raw_id.isdigit():
        await call.answer("پست نامعتبر است.", show_alert=True)
        return
    uid = _uid_from(call)
    item = await db.tracker_get_item(uid, int(raw_id))
    if not item:
        await call.answer("پست پیدا نشد.", show_alert=True)
        return
    await call.answer()
    url = item.get("post_url") or ""
    rows: list[list[InlineKeyboardButton]] = []
    cp_url = safe_copy_btn("📋 کپی لینک پست برای دانلودر", url, allow_truncate=False)
    if cp_url:
        rows.append([cp_url])
    if url.startswith(("http://", "https://")):
        rows.append([InlineKeyboardButton(text="🔗 باز کردن پست اصلی", url=url)])
    rows.append(
        [
            InlineKeyboardButton(text="⬇️ رفتن به دانلودر چنته", callback_data="ctx:goto:downloader"),
            InlineKeyboardButton(text="🔙 بازگشت به پست", callback_data=f"tk:item:{item['id']}"),
        ]
    )
    if call.message:
        await _reply_or_edit(
            call.message,
            with_signature(
                step_card(
                    "📥",
                    "دانلود رسانه با چنته",
                    [
                        f"🎬 <b>پست:</b> {html.escape(item['title'][:80])}",
                        f"📦 <b>وضعیت رسانه:</b> {_media_summary_label(item)}",
                        f"🔗 <code>{html.escape(url)}</code>",
                        "◈ لینک را کپی کرده یا وارد «دانلودر» شوید و بفرستید تا فایل/ویدیو با بالاترین کیفیت دانلود شود.",
                    ],
                )
            ),
            edit=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

"""Full hidden `/admin` management dashboard for Chanteh.

Features:
  1. Main live dashboard (`/admin` & `adm:home`): users, active today/7d, banned, queues, movies, maintenance, CPU/RAM/SSD.
  2. User management (`adm:users`, `adm:usearch`, `adm:u:<uid>`, `adm:ban:<uid>`, `adm:unban:<uid>`): recent users, search by ID/@username/name, detail card, 1-tap Ban/Unban with admin-ban protection.
  3. Smart Broadcast (`adm:bc`, `adm:bc:all`, `adm:bc:7d`, `adm:bc:send`, `adm:bc:cancel`): audience picker (all / active 7d), text/media/forwarded compose, live preview + confirm, throttled delivery with `TelegramRetryAfter` & exact sent/blocked/failed report.
  4. System dashboard: confirmed cleanup of old files, maintenance, backup, diagnostics and settings refresh.
  5. Queues (`adm:queues`, `adm:mreqs`, `adm:mreq:<id>:done|rej`, `adm:tix`, `adm:tix:<id>`, `adm:treply:<id>`): 1-tap Movie Request resolve + user notification, and Support Ticket detail + inline reply + guarded `safe_copy_btn` `/reply`.

Strict invariants:
  - Owner-only by default. Queue actions and diagnostics explicitly allow operational admins.
  - Strictly neutral inline buttons (`style=None`), `adm:` callback prefix, `callback_data <= 64` UTF-8 bytes.
  - All `CopyTextButton` created exclusively via `utils.bot_ui.safe_copy_btn()`.
  - BiDi-safe, non-nested `<blockquote>` glass cards.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import time
from contextvars import ContextVar

from aiogram import F, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core import admin_auth
from core.config import TEMP_DIR, settings
from core.emoji_helper import emoji
from core.keyboards import MENU_TEXTS
from core.middlewares import clear_channel_cache, clear_maintenance_cache
from database import db
from utils.bot_ui import bidi_safe, glass_box, safe_copy_btn, step_card
from utils.sys_health import format_health_html
from utils.temp_cleaner import clean_once

log = logging.getLogger("chanteh.admin")
router = Router(name="admin_panel")

UNAUTHORIZED_ALERT = "دسترسی غیرمجاز"
OWNER_ONLY = "این بخش فقط در دسترس مالک اصلی است. لطفاً از پنل ادمین کمکی استفاده کنید."
BROADCAST_DELAY_SECONDS = 0.05
DIAGNOSTIC_LABEL = '🧪 تست ربات (سلامت کامل)'
REFRESH_LABEL = '🔄 به‌روزرسانی ربات و کش'
CANCEL_LABEL = '❌ انصراف'


class AdminSG(StatesGroup):
    add_chat = State()
    direct_id = State()
    change_admin = State()
    search_user = State()
    broadcast_compose = State()
    reply_ticket = State()
    set_official_channel = State()


# ---------- Gatekeeper & Safe Helpers ----------


def _uid_from(obj: Message | CallbackQuery) -> int:
    user = getattr(obj, "from_user", None)
    return int(user.id) if user and getattr(user, "id", None) else 0


async def _clear_state_safe(state: FSMContext | None) -> None:
    if state is None:
        return
    clear_fn = getattr(state, "clear", None)
    if clear_fn:
        try:
            await clear_fn()
        except Exception:
            pass


async def _set_state_safe(state: FSMContext | None, target: State) -> None:
    if state is not None and hasattr(state, "set_state"):
        await state.set_state(target)


async def _update_data_safe(state: FSMContext | None, **kwargs: object) -> None:
    if state is not None and hasattr(state, "update_data"):
        await state.update_data(**kwargs)


async def _get_data_safe(state: FSMContext | None) -> dict:
    if state is None or not hasattr(state, "get_data"):
        return {}
    try:
        data = await state.get_data()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _guard_callback(call: CallbackQuery, *, operational: bool = False) -> bool:
    uid = _uid_from(call)
    if not call.message or getattr(getattr(call.message, 'chat', None), 'type', 'private') != 'private':
        await call.answer('پنل مدیریت را در گفت‌وگوی خصوصی ربات باز کنید.', show_alert=True)
        return False
    if admin_auth.is_owner(uid):
        return True
    member = await admin_auth.is_admin(uid)
    if member and operational:
        return True
    await call.answer(OWNER_ONLY if member else UNAUTHORIZED_ALERT, show_alert=True)
    return False


async def _guard_input(message: Message, state: FSMContext, *, operational: bool = False) -> bool:
    uid = _uid_from(message)
    if getattr(getattr(message, 'chat', None), 'type', 'private') == 'private':
        if admin_auth.is_owner(uid) or (operational and await admin_auth.is_admin(uid)):
            return True
    await _clear_state_safe(state)
    await message.answer(step_card('🔒', 'دسترسی محدود', [UNAUTHORIZED_ALERT if operational else OWNER_ONLY]), parse_mode='HTML')
    return False


def _not_menu_or_cmd(msg: Message) -> bool:
    """Allow text/media/forwarded admin input while letting reply-menu buttons & slash commands route cleanly."""
    txt = (getattr(msg, "text", None) or "").strip()
    if txt in MENU_TEXTS:
        return False
    is_forwarded = bool(
        getattr(msg, "forward_origin", None)
        or getattr(msg, "forward_from", None)
        or getattr(msg, "forward_from_chat", None)
        or getattr(msg, "forward_sender_name", None)
    )
    if txt.startswith("/") and not is_forwarded:
        return False
    return True


async def _remember_panel(call: CallbackQuery, state: FSMContext | None) -> None:
    await _update_data_safe(state, panel_id=call.message.message_id)


_panel_state: ContextVar[FSMContext | None] = ContextVar('admin_panel_state', default=None)


@router.callback_query.middleware()
async def _active_panel(handler, call: CallbackQuery, data: dict):
    """Keep old keyboards from clearing a newer panel or another tool's input."""
    state = data.get('state')
    if state is None or not call.message:
        return await handler(call, data)
    panel_id = (await _get_data_safe(state)).get('panel_id')
    current = await state.get_state()
    if (panel_id and panel_id != call.message.message_id) or (current and not current.startswith('AdminSG:')):
        await call.answer('این پنل دیگر فعال نیست. برای شروع دوباره /admin را بفرستید.', show_alert=True)
        return
    token = _panel_state.set(state)
    try:
        return await handler(call, data)
    finally:
        _panel_state.reset(token)


async def _render_input(message: Message, state: FSMContext, text: str, *, reply_markup: InlineKeyboardMarkup):
    """An FSM update is the admin's message. Edit the bot's panel in the same chat."""
    panel_id = (await _get_data_safe(state)).get('panel_id')
    options = dict(reply_markup=reply_markup, parse_mode='HTML', disable_web_page_preview=True)
    if panel_id:
        try:
            await message.bot.edit_message_text(text=text, chat_id=message.chat.id, message_id=panel_id, **options)
            return panel_id
        except Exception as exc:
            if 'message is not modified' in str(exc).lower():
                return panel_id
    replacement = await message.answer(text, **options)
    panel_id = getattr(replacement, 'message_id', None)
    await _update_data_safe(state, panel_id=panel_id)
    return panel_id


def _input_kb(back: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='🔙 بازگشت', callback_data=back),
        InlineKeyboardButton(text=CANCEL_LABEL, callback_data='adm:cancel'),
    ]])


def _result_kb(back: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='🔙 بازگشت', callback_data=back),
        InlineKeyboardButton(text='🏠 داشبورد', callback_data='adm:home'),
    ]])


async def _render_message(
    msg: Message | None,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    edit: bool = True,
    input_state: FSMContext | None = None,
) -> None:
    if msg is None:
        return
    if input_state is not None:
        panel_id = await _render_input(msg, input_state, text, reply_markup=reply_markup)
        await input_state.clear()
        if panel_id:
            await input_state.update_data(panel_id=panel_id)
        return
    state = _panel_state.get()
    if edit and hasattr(msg, "edit_text"):
        # A long-running task can finish after the owner has opened a new panel.
        active = (await _get_data_safe(state)).get('panel_id')
        if state and not active and not await state.get_state():
            await state.update_data(panel_id=msg.message_id)
        try:
            await msg.edit_text(
                text,
                reply_markup=reply_markup,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
    replacement = await msg.answer(
        text,
        reply_markup=reply_markup,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    if getattr(replacement, 'message_id', None) and (await _get_data_safe(state)).get('panel_id') == msg.message_id:
        await _update_data_safe(state, panel_id=replacement.message_id)


def _short_ts(ts: str | None) -> str:
    s = (ts or "").strip()
    return s[:16] if s else "—"


def _fmt_user_label(u: dict) -> str:
    name = (u.get("full_name") or "").strip()
    uname = (u.get("username") or "").strip().lstrip("@")
    if name and uname:
        return f"{name[:16]} (@{uname[:14]})"
    if uname:
        return f"@{uname[:22]}"
    if name:
        return name[:24]
    return f"کاربر {u.get('user_id', '')}"


def _detect_broadcast_kind(message: Message) -> str:
    is_fwd = bool(
        getattr(message, "forward_origin", None)
        or getattr(message, "forward_from", None)
        or getattr(message, "forward_from_chat", None)
        or getattr(message, "forward_sender_name", None)
    )
    if is_fwd:
        return "پیام فورواردشده"
    if getattr(message, "photo", None):
        return "تصویر"
    if getattr(message, "video", None):
        return "ویدیو"
    if getattr(message, "document", None):
        return "سند / فایل"
    if getattr(message, "voice", None):
        return "پیام صوتی (Voice)"
    if getattr(message, "audio", None):
        return "فایل صوتی (Audio)"
    if getattr(message, "animation", None):
        return "گیف / انیمیشن"
    if getattr(message, "sticker", None):
        return "استیکر"
    if (getattr(message, "text", None) or "").strip():
        return "پیام متنی"
    return ""


# ---------- Keyboards (Strictly Neutral style=None, callback_data <= 64 bytes) ----------


def dashboard_kb(maintenance: bool) -> InlineKeyboardMarkup:
    maint_lbl = f"🔧 حالت تعمیر: {'روشن' if maintenance else 'خاموش'}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👥 مدیریت ادمین‌ها", callback_data="adm:admins"),
             InlineKeyboardButton(text="📢 عضویت اجباری", callback_data="adm:join")],
            [
                InlineKeyboardButton(text="👤 مدیریت کاربران", callback_data="adm:users"),
                InlineKeyboardButton(text="✉️ ارسال پیام و همگانی", callback_data="adm:messages"),
            ],
            [
                InlineKeyboardButton(text="💾 بکاپ و سیستم", callback_data="adm:sys"),
                InlineKeyboardButton(text="📥 صف پشتیبانی و فیلم", callback_data="adm:queues"),
            ],
            [
                InlineKeyboardButton(text="📢 کانال رسمی و دعوت‌ها", callback_data="adm:chan"),
                InlineKeyboardButton(text="💾 نسخه پشتیبان", callback_data="adm:backup"),
            ],
            [
                InlineKeyboardButton(text=DIAGNOSTIC_LABEL, callback_data='adm:diag'),
                InlineKeyboardButton(text=REFRESH_LABEL, callback_data='adm:refresh'),
            ],
            [
                InlineKeyboardButton(text=maint_lbl, callback_data=f'adm:maint:{int(not maintenance)}:home'),
                InlineKeyboardButton(text="🔄 بروزرسانی آمار", callback_data="adm:home"),
            ],
        ]
    )


def users_list_kb(users: list[dict], *, show_retry_search: bool = False, protected=(), banned=False, page=0) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🔍 جستجوی مجدد (ID یا @username)" if show_retry_search else "🔍 جستجوی کاربر (ID یا @username)",
                callback_data="adm:usearch",
            )
        ]
    ]
    rows.append([InlineKeyboardButton(text='🕒 کاربران اخیر', callback_data='adm:users'),
                 InlineKeyboardButton(text='🚫 مسدودها', callback_data='adm:list:banned:0')])
    for u in users[:10]:
        badge = "🚫" if u.get("is_banned") else ("🛡️" if u.get("user_id") in protected else "👤")
        lbl = f"{badge} {_fmt_user_label(u)} · {u['user_id']}"[:52]
        rows.append([InlineKeyboardButton(text=lbl, callback_data=f"adm:u:{u['user_id']}")])
    nav = []
    section = 'banned' if banned else 'recent'
    if page:
        nav.append(InlineKeyboardButton(text='قبلی', callback_data=f'adm:list:{section}:{page-1}'))
    if len(users) > 10:
        nav.append(InlineKeyboardButton(text='بعدی', callback_data=f'adm:list:{section}:{page+1}'))
    if nav:
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(text="🔄 به‌روزرسانی", callback_data=f'adm:list:{section}:{page}' if not show_retry_search else 'adm:usearch'),
            InlineKeyboardButton(text="🔙 داشبورد", callback_data="adm:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def user_detail_kb(user_id: int, *, is_banned: bool, protected: bool = False, viewer_owner: bool = False, is_subadmin: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if not protected and not admin_auth.is_owner(user_id):
        if is_banned:
            rows.append([InlineKeyboardButton(text="✅ رفع مسدودیت (Unban)", callback_data=f"adm:unban:{user_id}")])
        else:
            rows.append([InlineKeyboardButton(text="🚫 مسدود کردن (Ban)", callback_data=f"adm:ban:{user_id}")])
    if viewer_owner and not admin_auth.is_owner(user_id):
        role_lbl = "⬇️ حذف از ادمین‌ها" if is_subadmin else "⬆️ ارتقا به ادمین کمکی"
        rows.append([InlineKeyboardButton(text=role_lbl, callback_data=f"adm:role:{user_id}")])
    if not is_banned:
        rows.append([InlineKeyboardButton(text='✉️ پیام مستقیم به کاربر', callback_data=f'adm:dm:{user_id}')])
    rows.append([InlineKeyboardButton(text='👥 مدیریت ادمین‌ها', callback_data='adm:admins')])
    cp = safe_copy_btn("📋 کپی شناسه عددی کاربر", str(user_id))
    if cp is not None:
        rows.append([cp])
    rows.append(
        [
            InlineKeyboardButton(text="👥 فهرست کاربران", callback_data="adm:users"),
            InlineKeyboardButton(text="🔙 داشبورد", callback_data="adm:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def broadcast_audience_kb(all_count: int, active_7d_count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"👥 همه کاربران ({all_count})", callback_data="adm:bc:all")],
            [InlineKeyboardButton(text=f"⚡ کاربران فعال ۷ روز اخیر ({active_7d_count})", callback_data="adm:bc:7d")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:messages")],
        ]
    )


def broadcast_confirm_kb(direct=False, token='') -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ تأیید و ارسال مستقیم" if direct else "✅ تأیید و ارسال همگانی", callback_data=f'adm:bc:send:{token}'),
                InlineKeyboardButton(text=CANCEL_LABEL, callback_data=f'adm:bc:cancel:{token}'),
            ]
        ]
    )


def system_kb(maintenance: bool) -> InlineKeyboardMarkup:
    maint_lbl = f"🔧 حالت تعمیر: {'روشن' if maintenance else 'خاموش'}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🧹 پاک‌سازی فایل‌های موقت", callback_data="adm:clean"),
                InlineKeyboardButton(text=DIAGNOSTIC_LABEL, callback_data='adm:diag'),
            ],
            [
                InlineKeyboardButton(text="💾 بکاپ فوری دیتابیس", callback_data="adm:backup"),
                InlineKeyboardButton(text="🔄 بروزرسانی سیستم", callback_data="adm:sys"),
            ],
            [
                InlineKeyboardButton(text=maint_lbl, callback_data=f'adm:maint:{int(not maintenance)}:sys'),
                InlineKeyboardButton(text="🔙 بازگشت به داشبورد", callback_data="adm:home"),
            ],
        ]
    )


def queues_kb(open_tickets: int, open_movie_requests: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=f"🎫 صف پشتیبانی ({open_tickets})", callback_data="adm:tix"),
                InlineKeyboardButton(text=f"🎬 درخواست فیلم ({open_movie_requests})", callback_data="adm:mreqs"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت به داشبورد", callback_data="adm:home")],
        ]
    )


def movie_requests_kb(reqs: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for r in reqs[:8]:
        rid = r["id"]
        q_short = (r.get("query") or "")[:16]
        rows.append(
            [
                InlineKeyboardButton(text=f"✅ تایید #{rid} ({q_short})", callback_data=f"adm:mreq:{rid}:done"),
                InlineKeyboardButton(text=f"❌ رد #{rid}", callback_data=f"adm:mreq:{rid}:rej"),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="🔄 بروزرسانی", callback_data="adm:mreqs"),
            InlineKeyboardButton(text="🔙 صف‌ها", callback_data="adm:queues"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tickets_list_kb(tickets: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for t in tickets[:10]:
        tid = t["id"]
        msg_prev = (t.get("message") or "").replace("\n", " ").strip()[:26]
        rows.append([InlineKeyboardButton(text=f"🎫 #{tid} · {msg_prev}", callback_data=f"adm:tix:{tid}")])
    rows.append(
        [
            InlineKeyboardButton(text="🔄 بروزرسانی", callback_data="adm:tix"),
            InlineKeyboardButton(text="🔙 صف‌ها", callback_data="adm:queues"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def ticket_detail_kb(ticket: dict, *, owner: bool = False) -> InlineKeyboardMarkup:
    tid = ticket["id"]
    uid = ticket["user_id"]
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="💬 پاسخ سریع", callback_data=f"adm:treply:{tid}"),
        ]
    ]
    if owner:
        rows[0].append(InlineKeyboardButton(text="👤 پروفایل کاربر", callback_data=f"adm:u:{uid}"))
    cp = safe_copy_btn(f"📋 کپی دستور /reply {tid}", f"/reply {tid} ")
    if cp is not None:
        rows.append([cp])
    rows.append(
        [
            InlineKeyboardButton(text="🔙 صف تیکت‌ها", callback_data="adm:tix"),
            InlineKeyboardButton(text="🏠 داشبورد", callback_data="adm:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- 1. Main Dashboard Rendering ----------


async def _build_dashboard_view(*, banner: str = "", owner: bool = True) -> tuple[str, InlineKeyboardMarkup]:
    if not owner:
        stats = await db.admin_basic_counts()
        text = step_card('📊', 'پنل مدیریت چنته · ادمین کمکی', [
            f"کاربران: <code>{stats['users']}</code> · فعال ۲۴ ساعت اخیر: <code>{stats['active_today']}</code>",
            f"تیکت‌های باز: <code>{stats['open_tickets']}</code> · درخواست‌های آرشیو: <code>{stats['open_movie_requests']}</code>",
        ])
        kb = queues_kb(stats['open_tickets'], stats['open_movie_requests'])
        kb.inline_keyboard[-1] = [InlineKeyboardButton(text=DIAGNOSTIC_LABEL, callback_data='adm:diag'),
                                  InlineKeyboardButton(text='🔄 به‌روزرسانی آمار', callback_data='adm:home')]
        return bidi_safe(text), kb
    counts, (_, active_chats), all_admins = await asyncio.gather(
        db.admin_dashboard_counts(),
        db.membership_snapshot(),
        admin_auth.admin_ids(),
    )
    sub_admins = max(0, len(all_admins) - 1)
    maint_badge = "🔴 روشن (فقط مدیران)" if counts["maintenance"] else "🟢 خاموش (عادی)"
    chan_val = counts.get("official_channel") or ""
    if chan_val:
        chan_badge = f"<code>{html.escape(chan_val)}</code> ({'🔒 عضویت اجباری' if counts.get('official_channel_force') else '💡 پیشنهادی'})"
    else:
        chan_badge = "تنظیم نشده"
    top_lines: list[str] = []
    if banner:
        top_lines.extend([banner, ""])
    top_lines.extend(
        [
            f"🟢 ربات آنلاین · کش فایل: <code>{counts['file_cache']}</code>",
            f"👤 کل کاربران: <code>{counts['users']}</code> · مسدود: <code>{counts['banned']}</code>",
            f"فعال در ۲۴ ساعت: <code>{counts['active_today']}</code> · ۷ روز: <code>{counts['active_7d']}</code>",
            f"👥 مالک + <code>{sub_admins}</code> ادمین کمکی",
            f"{'🟢' if active_chats else '🔴'} عضویت اجباری فعال: <code>{len(active_chats)}</code> کانال/گروه",
            f"📢 <b>کانال رسمی:</b> {chan_badge}",
            f"📥 <b>صف‌ها:</b> تیکت باز <code>{counts['open_tickets']}</code>  |  درخواست فیلم <code>{counts['open_movie_requests']}</code>",
            f"🔧 <b>حالت تعمیر:</b> {maint_badge}",
        ]
    )
    text = f"{emoji('admin')}  <b>پنل مدیریت چنته · مالک اصلی</b>\n\n" + glass_box(top_lines)
    return bidi_safe(text + '\n\nبرای مدیریت ربات، یک بخش را انتخاب کنید.'), dashboard_kb(bool(counts["maintenance"]))


async def open_admin_dashboard(message: Message, state: FSMContext | None = None) -> None:
    """Entry point for hidden `/admin` command (backwards-compatible when `state` is omitted)."""
    if getattr(getattr(message, 'chat', None), 'type', 'private') != 'private' or not await admin_auth.is_admin(_uid_from(message)):
        return  # hidden: silently ignore non-admins
    await _clear_state_safe(state)
    text, kb = await _build_dashboard_view(owner=admin_auth.is_owner(_uid_from(message)))
    panel = await message.answer(text, reply_markup=kb, parse_mode="HTML")
    if getattr(panel, 'message_id', None):
        await _update_data_safe(state, panel_id=panel.message_id)


@router.callback_query(F.data == "adm:home")
@router.callback_query(F.data == 'adm:cancel')
async def cb_admin_home(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call, operational=True):
        return
    if call.data == 'adm:cancel' and (not state or not await state.get_state() or
                                     (await _get_data_safe(state)).get('panel_id') != call.message.message_id):
        await call.answer('این مرحله دیگر فعال نیست.', show_alert=True)
        return
    await _clear_state_safe(state)
    await call.answer()
    text, kb = await _build_dashboard_view(owner=admin_auth.is_owner(_uid_from(call)))
    await _render_message(call.message, text, reply_markup=kb, edit=True)


async def _render_admins(msg, *, page=0, banner='', input_state=None):
    ids = [uid for uid in await admin_auth.admin_ids() if not admin_auth.is_owner(uid)]
    page = min(max(0, page), max(0, (len(ids) - 1) // 40))
    lines = [banner] if banner else []
    lines.extend([f'مالک اصلی: <code>{settings.admin_id}</code>', f'ادمین‌های کمکی: {len(ids)}'])
    lines.extend(f'• <code>{uid}</code>' for uid in ids[page * 40:(page + 1) * 40])
    rows = [
        [InlineKeyboardButton(text='➕ افزودن ادمین کمکی', callback_data='adm:admins:add')],
        [InlineKeyboardButton(text='➖ حذف ادمین کمکی', callback_data='adm:admins:remove')],
        [InlineKeyboardButton(text='📋 لیست ادمین‌ها', callback_data='adm:admins:0')],
    ]
    if len(ids) > 40:
        rows.append([InlineKeyboardButton(text=label, callback_data=f'adm:admins:{target}')
                     for target, label in ((page - 1, 'قبلی'), (page + 1, 'بعدی')) if 0 <= target * 40 < len(ids)])
    rows.append([InlineKeyboardButton(text='🔙 بازگشت', callback_data='adm:home')])
    await _render_message(msg, bidi_safe(step_card('👥', 'مدیریت ادمین‌ها', lines)),
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), input_state=input_state)


@router.callback_query(F.data == 'adm:admins')
@router.callback_query(F.data.startswith('adm:admins:'))
async def cb_admin_roles(call: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_callback(call):
        return
    await call.answer()
    await state.clear()
    action = call.data.split(':')[-1]
    if action not in ('add', 'remove'):
        await _render_admins(call.message, page=int(action) if action.isdecimal() else 0)
        return
    await _remember_panel(call, state)
    await state.update_data(admin_action=action)
    await state.set_state(AdminSG.change_admin)
    label = 'افزودن' if action == 'add' else 'حذف'
    await _render_message(call.message, step_card('👤', f'{label} ادمین کمکی', [
        'شناسهٔ عددی کاربر تلگرام را بفرستید، مثلاً <code>123456789</code>.',
        'ادمین کمکی به آمار پایه، تست سلامت ربات، تیکت‌ها و درخواست‌های آرشیو دسترسی دارد.',
    ]), reply_markup=_input_kb('adm:admins'))


@router.message(AdminSG.change_admin, _not_menu_or_cmd)
async def msg_admin_roles(message: Message, state: FSMContext) -> None:
    if not await _guard_input(message, state):
        return
    action = (await state.get_data()).get('admin_action')
    uid = admin_auth.parse_user_id(message.text or '')
    if not uid or admin_auth.is_owner(uid):
        await _render_input(message, state, step_card('⚠️', 'شناسه نامعتبر', ['شناسهٔ عددی کاربری غیر از مالک اصلی را بفرستید، مثلاً <code>123456789</code>.']), reply_markup=_input_kb('adm:admins'))
        return
    if action not in ('add', 'remove'):
        return
    await state.set_state(None)
    add = action == 'add'
    changed = await admin_auth.set_sub_admin(uid, add)
    if add:
        note = 'اضافه شد' if changed else 'از قبل ادمین کمکی بود'
    else:
        note = 'حذف شد' if changed else 'ادمین کمکی نبود'
    await _render_admins(message, banner=f'کاربر <code>{uid}</code> {note}.', input_state=state)


# ---------- 2. User Management ----------


async def _can_verify(bot, chat_id: int) -> bool:
    try:
        async with asyncio.timeout(5):
            member = await bot.get_chat_member(chat_id=chat_id, user_id=bot.id)
        return member.status in ('administrator', 'creator')
    except Exception:
        return False


async def _join_input_is_active(
    state: FSMContext,
    session: str,
    row_id: int | None,
    expected_chat_id: int | None,
) -> bool:
    """Ensure an async join lookup still belongs to the input that started it."""
    data = await state.get_data()
    return (
        data.get('join_session') == session
        and data.get('join_row') == row_id
        and data.get('join_expected') == expected_chat_id
    )


async def _join_panel(
    msg,
    *,
    edit=True,
    check=False,
    state=None,
    banner='',
    session: str | None = None,
    row_id: int | None = None,
    expected_chat_id: int | None = None,
) -> int | None:
    chats = await db.mandatory_chats()
    lines = [banner] if banner else []
    lines.append('کاربران عادی در گفت‌وگوی خصوصی باید عضو همهٔ موارد روشن باشند.')
    rows = []
    health = await asyncio.gather(*(_can_verify(msg.bot, t['chat_id']) for t in chats))
    if (
        state is not None
        and session is not None
        and not await _join_input_is_active(state, session, row_id, expected_chat_id)
    ):
        return None
    for n, (t, verified) in enumerate(zip(chats, health), 1):
        active = t['is_active']
        title = html.escape(' '.join(t['title'].split())[:35])
        badge = '✅ ربات ادمین است' if verified else '⚠️ دسترسی تأیید نشد، ربات را مدیر کنید'
        lines.append(f"{n}. <b>{title}</b> · <code>{t['chat_id']}</code>\n"
                     f"{'🟢 روشن' if active else '⚪ خاموش'} · {badge}")
        key = f"{t['id']}:{t['chat_id']}"
        # Keep each row scannable on mobile; deletion confirmation and weekly
        # replacement remain separate neutral actions.
        rows.append([
            InlineKeyboardButton(text=f"{n} · {'خاموش کردن' if active else 'روشن کردن'}",
                                 callback_data=f"adm:join:{'off' if active else 'on'}:{key}"),
            InlineKeyboardButton(text=f'حذف {n}', callback_data=f'adm:join:ask:{key}'),
        ])
        rows.append([
            InlineKeyboardButton(text=f'🔁 تعویض {n}', callback_data=f'adm:join:swap:{key}'),
        ])
    if not chats:
        lines.append('هنوز کانال یا گروهی ثبت نشده است.')
    elif not all(health):
        lines.append('برای موارد تأییدنشده، ربات را مدیر کنید و دوباره تست بگیرید یا آن‌ها را خاموش کنید.')
    elif check:
        lines.append('✅ ربات در همهٔ موارد دسترسی مدیریت دارد.')
    if chats:
        lines.append('برای جایگزینی سریع کانال هفتگی یا ویرایش لینک، «تعویض» همان شماره را بزنید.')
    rows.extend([[InlineKeyboardButton(text='➕ افزودن کانال جدید', callback_data='adm:join:add'),
                  InlineKeyboardButton(text='🧪 تست دسترسی ربات', callback_data='adm:join:check')],
                 [InlineKeyboardButton(text='داشبورد', callback_data='adm:home')]])
    text = step_card('📢', 'عضویت اجباری', lines, 'یکی از گزینه‌های زیر را انتخاب کنید.')
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if state is not None:
        return await _render_input(msg, state, text, reply_markup=kb)
    else:
        await _render_message(msg, text, reply_markup=kb, edit=edit)
    return None


@router.callback_query(F.data == 'adm:join')
@router.callback_query(F.data.startswith('adm:join:'))
async def cb_join(call: CallbackQuery, state: FSMContext):
    if not await _guard_callback(call):
        return
    current_state = await state.get_state()
    if current_state and (
        current_state != AdminSG.add_chat.state or call.data != 'adm:join'
    ):
        # The same message is edited in place, so an old join keyboard can
        # otherwise cancel a newer admin input that happens to share its ID.
        await call.answer('این پنل دیگر فعال نیست. برای شروع دوباره /admin را بفرستید.', show_alert=True)
        return
    match = re.fullmatch(r'adm:join:(on|off|ask|remove|swap):(\d{1,19})(?::(-\d{1,16}))?', call.data)
    target = None
    if match:
        op, key, expected = match.groups()
        target = next((t for t in await db.mandatory_chats() if t['id'] == int(key)), None)
        if not target or (expected and int(expected) != target['chat_id']):
            await call.answer('این مورد تغییر کرده است. دوباره انتخاب کنید.', show_alert=True)
            return
    # Do not clear an active input until the callback has passed its row/version
    # check.  A stale button must not cancel a newer add or weekly replacement.
    await state.clear()
    if call.data == 'adm:join:add' or (target and op == 'swap'):
        await call.answer()
        await state.set_state(AdminSG.add_chat)
        await _remember_panel(call, state)
        join_session = secrets.token_hex(8)
        lines = []
        if target:
            await state.update_data(
                join_session=join_session,
                join_row=target['id'],
                join_expected=target['chat_id'],
            )
            lines.append(f"جایگزین «{html.escape(target['title'])}» را بفرستید. وضعیت روشن یا خاموش حفظ می‌شود.")
            lines.append('برای ویرایش، همان مورد را با لینک تازه بفرستید.')
        else:
            await state.update_data(join_session=join_session, join_row=None, join_expected=None)
            lines.append('پس از تأیید دسترسی، عضویت در مورد جدید اجباری می‌شود.')
        lines.extend([
            'ابتدا ربات را مدیر کنید. سپس یک پست از کانال یا گروه فوروارد کنید یا یکی از این نمونه‌ها را بفرستید.',
            'عمومی: <code>@channel_name</code> یا <code>https://t.me/channel_name</code>',
            'خصوصی: <code>-1001234567890 https://t.me/+Example</code>',
        ])
        title = 'تعویض هفتگی' if target else 'افزودن کانال یا گروه'
        await _render_message(call.message, step_card('📢', title, lines), reply_markup=_input_kb('adm:join'))
        return
    if target:
        if op == 'ask':
            await call.answer()
            await _render_message(call.message, step_card('🗑', 'حذف از فهرست عضویت', [
                f"«{html.escape(target['title'])}» از فهرست عضویت اجباری حذف شود؟",
            ]), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text='بله، حذف شود', callback_data=f"adm:join:remove:{key}:{target['chat_id']}"),
                InlineKeyboardButton(text='انصراف', callback_data='adm:join'),
            ]]))
            return
        if op == 'on' and not await _can_verify(call.bot, target['chat_id']):
            await call.answer('دسترسی بررسی عضویت تأیید نشد. ربات را مدیر کنید.', show_alert=True)
            return
        changed = await db.update_mandatory_chat(
            int(key),
            active=None if op == 'remove' else op == 'on',
            expected_chat_id=target['chat_id'],
        )
        if not changed:
            await call.answer('این مورد تغییر کرده است. دوباره انتخاب کنید.', show_alert=True)
            await _join_panel(call.message)
            return
        clear_channel_cache()
    await call.answer()
    await _join_panel(call.message, check=call.data == 'adm:join:check')


_JOIN_NAME = r'[A-Za-z][A-Za-z0-9_]{3,31}'
_JOIN_INVITE = r'(?:https://)?t\.me/((?:\+|joinchat/)[A-Za-z0-9_-]+)/?'


async def _join_destination(message):
    origin = getattr(message, 'forward_origin', None)
    forwarded = (getattr(origin, 'chat', None) or getattr(origin, 'sender_chat', None)
                 or getattr(message, 'forward_from_chat', None))
    invite = ''
    if forwarded is not None:
        # Never take a destination or invite from the body of a forwarded post.
        if forwarded.type not in ('channel', 'group', 'supergroup'):
            raise ValueError
        if getattr(forwarded, 'username', None) or getattr(forwarded, 'invite_link', None):
            return forwarded, invite
        ref = forwarded.id
    else:
        if origin or getattr(message, 'forward_from', None) or getattr(message, 'forward_sender_name', None):
            raise ValueError
        parts = (message.text or getattr(message, 'caption', None) or '').split()
        if not 1 <= len(parts) <= 2:
            raise ValueError
        public = re.fullmatch(rf'(?:@({_JOIN_NAME})|(?:https://)?t\.me/({_JOIN_NAME})/?)', parts[0])
        if public and len(parts) == 1:
            ref = '@' + (public[1] or public[2])
        elif re.fullmatch(r'-[1-9][0-9]{0,15}', parts[0]):
            ref = int(parts[0])
            if len(parts) == 2:
                link = re.fullmatch(_JOIN_INVITE, parts[1])
                if not link:
                    raise ValueError
                invite = 'https://t.me/' + link[1]
        else:
            raise ValueError
    async with asyncio.timeout(5):
        chat = await message.bot.get_chat(ref)
    if isinstance(ref, int) and chat.id != ref:
        raise ValueError
    return chat, invite


@router.message(AdminSG.add_chat, _not_menu_or_cmd)
async def msg_join(message: Message, state: FSMContext):
    if not await _guard_input(message, state):
        return

    data = await state.get_data()
    session = data.get('join_session')
    row_id = data.get('join_row')
    expected_chat_id = data.get('join_expected')
    if not session:
        # Keep direct/unit callers compatible while every real panel flow gets a
        # unique session from cb_join before it starts asynchronous work.
        session = secrets.token_hex(8)
        row_id = None
        expected_chat_id = None
        await state.update_data(join_session=session, join_row=row_id, join_expected=expected_chat_id)

    async def still_active() -> bool:
        return await _join_input_is_active(state, session, row_id, expected_chat_id)

    async def retry(reason):
        if not await still_active():
            return
        await _render_input(message, state, step_card('⚠️', 'ثبت انجام نشد', [
            reason, 'نمونه: <code>@channel_name</code> یا <code>-1001234567890 https://t.me/+Example</code>',
        ], 'اطلاعات را دوباره بفرستید.'), reply_markup=_input_kb('adm:join'))

    try:
        chat, invite = await _join_destination(message)
    except ValueError:
        await retry('نام کاربری، شناسه و لینک دعوت یا پست فورواردشده از کانال یا گروه را بررسی کنید.')
        return
    except Exception:
        await retry('کانال یا گروه پیدا نشد. شناسه و مدیر بودن ربات را بررسی کنید.')
        return
    if chat.type not in ('group', 'supergroup', 'channel') or chat.id >= 0:
        await retry('فقط کانال یا گروه قابل ثبت است.')
        return
    if not await _can_verify(message.bot, chat.id):
        await retry('دسترسی بررسی عضویت تأیید نشد. ابتدا ربات را مدیر کنید.')
        return
    if not await still_active():
        return
    username = getattr(chat, 'username', None)
    if username and re.fullmatch(_JOIN_NAME, username):
        url = f'https://t.me/{username}'
    else:
        link = re.fullmatch(_JOIN_INVITE, invite or getattr(chat, 'invite_link', None) or '')
        if not link:
            await retry('شناسهٔ عددی را همراه لینک دعوت معتبر تلگرام بفرستید.')
            return
        url = 'https://t.me/' + link[1]
    title = chat.title or username or str(chat.id)
    if row_id is not None:
        current_rows = await db.mandatory_chats()
        selected = next((row for row in current_rows if row['id'] == int(row_id)), None)
        if not selected or selected['chat_id'] != int(expected_chat_id):
            await retry('این مورد تغییر کرده است. از فهرست، کانال یا گروه دیگری را انتخاب کنید.')
            return
        saved = await db.replace_mandatory_chat(
            int(row_id),
            chat.id,
            title,
            url,
            expected_chat_id=int(expected_chat_id),
        )
        if not saved:
            await retry('فهرست تغییر کرده یا این مورد تکراری است. از فهرست، مورد دیگری انتخاب کنید.')
            return
        banner = '✅ اطلاعات کانال یا گروه به‌روز شد.' if expected_chat_id == chat.id else '✅ مورد انتخابی به‌روز شد.'
    else:
        chats = await db.mandatory_chats()
        if any(t['chat_id'] == chat.id for t in chats):
            await retry('این مورد قبلاً ثبت شده است. برای ویرایش از «تعویض» استفاده کنید.')
            return
        if len(chats) >= 20:
            await retry('حداکثر ۲۰ مورد قابل ثبت است. به فهرست برگردید و یک مورد را تعویض یا حذف کنید.')
            return
        await db.save_mandatory_chat(chat.id, title, url)
        banner = '✅ مورد جدید به فهرست اضافه شد.'
    if not await still_active():
        return
    clear_channel_cache()
    panel_id = await _join_panel(
        message,
        state=state,
        banner=banner,
        session=session,
        row_id=row_id,
        expected_chat_id=expected_chat_id,
    )
    if panel_id is None:
        return
    await state.clear()
    await state.update_data(panel_id=panel_id)


async def _render_users_list(
    msg: Message | None,
    *,
    query: str = "",
    banned: bool = False,
    page: int = 0,
    input_state: FSMContext | None = None,
) -> None:
    if query:
        users = await db.admin_search_users(query, limit=10)
        counts = {}
    else:
        users, counts = await asyncio.gather(
            db.admin_search_users(query, limit=11, banned=banned, offset=page*10),
            db.admin_dashboard_counts(),
        )
    if query:
        title = f"نتایج جستجوی کاربر: «{html.escape(query[:40])}»"
        if not users:
            lines = [
                f"◈ هیچ کاربری با عبارت <code>{html.escape(query[:40])}</code> پیدا نشد.",
                "◉ می‌توانید شناسه عددی (ID)، @username یا بخشی از نام کاربر را جستجو کنید.",
            ]
        else:
            lines = [f"◈ <b>{len(users)}</b> کاربر مطابق با جستجو پیدا شد:"]
            for u in users:
                st = "🚫 مسدود" if u["is_banned"] else "✅ فعال"
                uname = f"@{html.escape(u['username'])}" if u["username"] else "—"
                lines.append(f"  ▸ <code>{u['user_id']}</code> | {html.escape(u['full_name'] or '—')} ({uname}) · {st}")
    else:
        title = ('کاربران مسدود' if banned else 'مدیریت کاربران چنته') + f' · صفحه {page + 1}'
        lines = [
            f"◈ <b>کل کاربران:</b> <code>{counts['users']}</code>  |  فعال ۲۴ ساعت اخیر: <code>{counts['active_today']}</code>  |  مسدود: <code>{counts['banned']}</code>",
            "",
        ]
        if not users:
            lines.append("◉ این فهرست خالی است.")
        else:
            lines.append('برای مشاهدهٔ جزئیات روی نام کاربر بزنید.')
            for u in users[:10]:
                st = "🚫" if u["is_banned"] else "✅"
                uname = f"@{html.escape(u['username'])}" if u["username"] else "بدون آیدی"
                lines.append(f"  ▸ {st} <code>{u['user_id']}</code> · {html.escape(u['full_name'] or '—')} ({uname})")

    await _render_message(
        msg,
        step_card("👥", title, lines),
        reply_markup=users_list_kb(users, show_retry_search=bool(query), protected=await admin_auth.admin_ids(), banned=banned, page=page),
        input_state=input_state,
    )


async def _render_user_detail(
    msg: Message | None,
    user_id: int,
    *,
    edit: bool = True,
    detail: dict | None = None,
    viewer_owner: bool = False,
) -> bool:
    detail = detail if detail is not None else await db.admin_get_user_detail(user_id)
    if not detail:
        return False
    uname = f"@{html.escape(detail['username'])}" if detail["username"] else "ندارد"
    full_name = html.escape(detail["full_name"] or "—")
    protected = await admin_auth.is_admin(user_id)
    role = 'مالک اصلی' if admin_auth.is_owner(user_id) else ('ادمین کمکی' if protected else 'کاربر عادی')
    if protected:
        status_txt = "🛡️ مدیر سیستم (محافظت‌شده)"
    elif detail["is_banned"]:
        status_txt = "🚫 مسدودشده (Banned)"
    else:
        status_txt = "✅ فعال"

    lines = [
        f"◈ <b>شناسه عددی:</b> <code>{detail['user_id']}</code>",
        f"◈ <b>نام:</b> {full_name}  |  <b>نام کاربری:</b> {uname}",
        f"◈ <b>وضعیت:</b> {status_txt}",
        f"◈ <b>نقش:</b> {role}",
        f"🕒 <b>عضویت:</b> <code>{html.escape(_short_ts(detail['joined_at']))}</code>  |  <b>آخرین فعالیت:</b> <code>{html.escape(_short_ts(detail['last_seen']))}</code>",
        "",
        f"🔗 <b>لینک‌های اشتراکی:</b> <code>{detail['links_count']}</code>  |  🎫 <b>تیکت‌ها:</b> <code>{detail['tickets_count']}</code>",
        f"🎁 <b>دعوت‌های موفق:</b> <code>{detail.get('referral_count', 0)}</code>  |  <b>معرف:</b> <code>{detail.get('referred_by') or '—'}</code>",
        f"🎬 <b>فیلم دیده‌شده:</b> <code>{detail['movies_watched']}</code>  |  ⭐ <b>دنبال‌شده:</b> <code>{detail['movies_follows']}</code>",
    ]
    await _render_message(
        msg,
        step_card("👤", f"پروفایل کاربر #{user_id}", lines),
        reply_markup=user_detail_kb(user_id, is_banned=bool(detail["is_banned"]), protected=protected, viewer_owner=viewer_owner, is_subadmin=protected),
        edit=edit,
    )
    return True


@router.callback_query(F.data.startswith('adm:list:'))
@router.callback_query(F.data == "adm:users")
async def cb_admin_users(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _clear_state_safe(state)
    await call.answer()
    match = re.fullmatch(r'adm:list:(recent|banned):(\d{1,9})', call.data)
    await _render_users_list(call.message, banned=bool(match and match[1] == 'banned'), page=int(match[2]) if match else 0)


@router.callback_query(F.data == "adm:usearch")
async def cb_admin_user_search(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _clear_state_safe(state)
    await _remember_panel(call, state)
    await _set_state_safe(state, AdminSG.search_user)
    await call.answer()
    kb = _input_kb('adm:users')
    await _render_message(
        call.message,
        step_card(
            "🔍",
            "جستجوی کاربر",
            [
                "◈ شناسه عددی کاربر (مثل <code>123456789</code>)، نام کاربری (مثل <code>@username</code>) یا بخشی از نام او را ارسال کنید.",
            ],
            "عبارت جستجو را بفرستید:",
        ),
        reply_markup=kb,
        edit=True,
    )


@router.message(AdminSG.search_user, _not_menu_or_cmd)
async def msg_admin_user_search(message: Message, state: FSMContext) -> None:
    if not await _guard_input(message, state):
        return
    query = (getattr(message, "text", None) or "").strip()
    if not query or len(query) > 128:
        await _render_input(message, state,
            step_card("⚠️", "عبارت جستجو نامعتبر است", ["◈ لطفاً شناسه عددی، @username یا نام کاربر را به صورت متنی بفرستید."]),
            reply_markup=_input_kb('adm:users'),
        )
        return
    await _render_users_list(message, query=query, input_state=state)


@router.callback_query(F.data.startswith("adm:u:"))
async def cb_admin_user_detail(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _clear_state_safe(state)
    raw = (call.data or "").split(":", 2)[2]
    if not admin_auth.parse_user_id(raw):
        await call.answer("شناسه کاربر نامعتبر است.", show_alert=True)
        return
    uid_int = int(raw)
    detail = await db.admin_get_user_detail(uid_int)
    if not detail:
        await call.answer("کاربر پیدا نشد.", show_alert=True)
        return
    await call.answer()
    await _render_user_detail(call.message, uid_int, edit=True, detail=detail, viewer_owner=admin_auth.is_owner(_uid_from(call)))


@router.callback_query(F.data.startswith("adm:ban:"))
async def cb_admin_ban_user(call: CallbackQuery) -> None:
    await _set_user_ban(call, True)


@router.callback_query(F.data.startswith("adm:unban:"))
async def cb_admin_unban_user(call: CallbackQuery) -> None:
    await _set_user_ban(call, False)


async def _set_user_ban(call: CallbackQuery, banned: bool) -> None:
    if not await _guard_callback(call):
        return
    target_uid = admin_auth.parse_user_id(call.data.split(':', 2)[2])
    if not target_uid or not await db.admin_search_users(str(target_uid)):
        await call.answer('کاربر پیدا نشد.', show_alert=True)
        return
    if banned and await admin_auth.is_admin(target_uid):
        await call.answer('امکان مسدود کردن مدیر سیستم وجود ندارد.', show_alert=True)
        return
    await db.set_banned(target_uid, banned=banned)
    await call.answer('کاربر مسدود شد 🚫' if banned else 'رفع مسدودیت کاربر انجام شد ✅')
    await _render_user_detail(call.message, target_uid, viewer_owner=True)


@router.callback_query(F.data.startswith("adm:role:"))
async def cb_admin_toggle_role(call: CallbackQuery) -> None:
    """Owner-only one-tap promote/demote sub-admin from the user profile card."""
    if not await _guard_callback(call):
        return
    raw = (call.data or "").split(":", 2)[2]
    if not admin_auth.parse_user_id(raw) or not await db.admin_search_users(raw):
        await call.answer("کاربر پیدا نشد.", show_alert=True)
        return
    target_uid = int(raw)
    if admin_auth.is_owner(target_uid):
        await call.answer("مالک اصلی قابل تغییر نیست.", show_alert=True)
        return
    # Two taps on the same profile must request the same change.
    markup = getattr(call.message, 'reply_markup', None)
    action = next((b for row in markup.inline_keyboard for b in row if b.callback_data == call.data), None) if markup else None
    promote = action.text.startswith('⬆') if action else not await admin_auth.is_admin(target_uid)
    changed = await admin_auth.set_sub_admin(target_uid, promote)
    await call.answer(("کاربر ادمین کمکی شد ⬆️" if promote else "کاربر از ادمین‌ها حذف شد ⬇️") if changed else "وضعیتی تغییر نکرد.")
    await _render_user_detail(call.message, target_uid, edit=True, viewer_owner=admin_auth.is_owner(_uid_from(call)))


# ---------- 3. Smart Broadcast ----------


@router.callback_query(F.data == 'adm:messages')
@router.callback_query(F.data == 'adm:dm')
@router.callback_query(F.data.startswith('adm:dm:'))
async def cb_messages(call: CallbackQuery, state: FSMContext):
    if not await _guard_callback(call):
        return
    await state.clear()
    await call.answer()
    await _remember_panel(call, state)
    if call.data.startswith('adm:dm:'):
        await _direct_target(call.message, state, call.data.split(':', 2)[2])
        return
    rows = []
    if call.data == 'adm:dm':
        await state.set_state(AdminSG.direct_id)
        hint = 'برای دیدن نام گیرنده، شناسهٔ عددی کاربر را بفرستید، مثلاً <code>123456789</code>.'
        rows = _input_kb('adm:messages').inline_keyboard
    else:
        hint = 'نوع ارسال را انتخاب کنید. پیش از ارسال، پیام و گیرنده را تأیید می‌کنید.'
        rows = [[InlineKeyboardButton(text='پیام مستقیم به کاربر', callback_data='adm:dm')],
                [InlineKeyboardButton(text='ارسال همگانی', callback_data='adm:bc')]]
        rows.append([InlineKeyboardButton(text='🔙 بازگشت', callback_data='adm:home')])
    await _render_message(call.message, step_card('✉️', 'ارسال پیام', [hint]),
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), edit=True)


@router.message(AdminSG.direct_id, _not_menu_or_cmd)
async def msg_direct_id(message: Message, state: FSMContext):
    if await _guard_input(message, state):
        await _direct_target(message, state, message.text)


async def _direct_target(message, state, raw):
    uid = admin_auth.parse_user_id(raw)
    matches = await db.admin_search_users(str(uid)) if uid else []
    if not uid or (matches and matches[0]['is_banned']):
        await state.set_state(AdminSG.direct_id)
        await _render_input(message, state, step_card('⚠️', 'گیرنده در دسترس نیست', ['کاربر پیدا نشد یا مسدود است. شناسهٔ یک کاربر فعال را بفرستید، مثلاً <code>123456789</code>.']), reply_markup=_input_kb('adm:messages'))
        return
    name = html.escape(matches[0]['full_name']) if matches else 'شناسه خارج از فهرست کاربران'
    label = f"{name} · <code>{uid}</code>"
    await state.update_data(bc_direct=uid, bc_ready=False, bc_audience_label=label, bc_active_days=None, bc_session=secrets.token_hex(8))
    await state.set_state(AdminSG.broadcast_compose)
    await _render_input(message, state, step_card('✉️', 'پیام مستقیم به کاربر', [label, 'مثلاً «درخواست شما بررسی شد» یا یک عکس را برای پیش‌نمایش بفرستید.']), reply_markup=_input_kb('adm:messages'))


@router.callback_query(F.data == "adm:bc")
async def cb_broadcast_menu(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _clear_state_safe(state)
    await call.answer()
    all_count, active_count = await db.admin_broadcast_counts()
    await _render_message(
        call.message,
        step_card(
            "📢",
            "ارسال همگانی هوشمند",
            [
                f"◈ <b>همه کاربران غیرمسدود:</b> <code>{all_count}</code> کاربر",
                f"⚡ <b>کاربران فعال ۷ روز اخیر:</b> <code>{active_count}</code> کاربر",
                "",
                "◉ ارسال همگانی از متن، عکس، ویدیو، فایل، صوت، ویس و پیام فورواردشده پشتیبانی می‌کند و پیش از ارسال نهایی، پیش‌نمایش زنده نمایش می‌دهد.",
            ],
            "گروه هدف را انتخاب کنید:",
        ),
        reply_markup=broadcast_audience_kb(all_count, active_count),
        edit=True,
    )


async def _start_broadcast_compose(call: CallbackQuery, state: FSMContext | None, *, active_days: int | None) -> None:
    all_count, active_count = await db.admin_broadcast_counts()
    target_count = active_count if active_days else all_count
    if not target_count:
        await call.answer("هیچ گیرنده‌ای در این گروه هدف وجود ندارد.", show_alert=True)
        return
    audience_label = "کاربران فعال ۷ روز اخیر" if active_days else "همه کاربران"
    await _clear_state_safe(state)
    await _remember_panel(call, state)
    await _set_state_safe(state, AdminSG.broadcast_compose)
    await _update_data_safe(
        state,
        bc_active_days=active_days,
        bc_direct=None,
        bc_session=secrets.token_hex(8),
        bc_audience_label=audience_label,
        bc_ready=False,
    )
    await call.answer()
    kb = _input_kb('adm:bc')
    await _render_message(
        call.message,
        step_card(
            "✍️",
            "تنظیم پیام همگانی",
            [
                f"◈ <b>گروه هدف:</b> {audience_label}",
                f"👥 <b>تعداد گیرندگان:</b> <code>{target_count}</code> کاربر",
                "",
                "◉ پیام خود را ارسال یا فوروارد کنید (متن، عکس، ویدیو، سند، صوت یا پیام صوتی).",
            ],
            "پیام همگانی را بفرستید:",
        ),
        reply_markup=kb,
        edit=True,
    )


@router.callback_query(F.data == "adm:bc:all")
async def cb_broadcast_all(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _start_broadcast_compose(call, state, active_days=None)


@router.callback_query(F.data == "adm:bc:7d")
async def cb_broadcast_7d(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _start_broadcast_compose(call, state, active_days=7)


@router.message(AdminSG.broadcast_compose, _not_menu_or_cmd)
async def msg_broadcast_compose(message: Message, state: FSMContext) -> None:
    if not await _guard_input(message, state):
        return
    data = await _get_data_safe(state)
    if not data.get('bc_session'):
        return
    back = _input_kb('adm:messages' if data.get('bc_direct') else 'adm:bc')
    await state.update_data(bc_ready=False, bc_pending=message.message_id)
    kind = _detect_broadcast_kind(message)
    if not kind:
        await _render_input(message, state,
            step_card("⚠️", "نوع پیام پشتیبانی نمی‌شود", ["◈ لطفاً متن، عکس، ویدیو، سند، صوت، ویس یا یک پیام فورواردشده بفرستید."]),
            reply_markup=back,
        )
        return

    active_days = data.get("bc_active_days")
    direct = data.get('bc_direct')
    audience_label = data.get("bc_audience_label") or ("کاربران فعال ۷ روز اخیر" if active_days else "همه کاربران")
    if direct:
        target_count = 1
    else:
        all_count, active_count = await db.admin_broadcast_counts()
        target_count = active_count if active_days else all_count

    chat_obj = getattr(message, "chat", None)
    src_chat_id = int(getattr(chat_obj, "id", 0) or _uid_from(message))
    src_msg_id = int(getattr(message, "message_id", 0) or 0)
    raw_text = message.text or message.caption or ''

    preview_copied = False
    bot = getattr(message, "bot", None)
    if bot is not None and hasattr(bot, "copy_message") and src_chat_id and src_msg_id:
        try:
            preview = await bot.copy_message(chat_id=src_chat_id, from_chat_id=src_chat_id, message_id=src_msg_id)
            src_msg_id = getattr(preview, 'message_id', None) or src_msg_id
            preview_copied = True
        except Exception:
            log.debug('Could not copy broadcast preview')

    current = await state.get_data()
    if current.get('bc_session') != data['bc_session'] or current.get('bc_pending') != message.message_id:
        return

    lines = [
        f"◈ <b>گروه هدف:</b> {audience_label}",
        f"👥 <b>تعداد گیرندگان:</b> <code>{target_count}</code> کاربر",
        f"📦 <b>نوع پیام:</b> {kind}",
    ]
    if raw_text:
        excerpt = html.escape(raw_text[:280]) + ("…" if len(raw_text) > 280 else "")
        lines.extend(["", f"👁 <b>پیش‌نمایش:</b>\n{excerpt}"])
    if not preview_copied:
        await _render_input(message, state, step_card('⚠️', 'پیش‌نمایش آماده نشد', ['پیام دیگری بفرستید.']), reply_markup=back)
        return
    token = secrets.token_hex(8)
    confirmation = await _render_input(message, state,
        step_card("👁", "پیش‌نمایش و تأیید ارسال مستقیم" if direct else "پیش‌نمایش و تأیید ارسال همگانی", lines,
                  'نسخهٔ پیام و گیرنده را بررسی کنید. برای تغییر، پیام دیگری بفرستید یا ارسال را تأیید کنید.'),
        reply_markup=broadcast_confirm_kb(bool(direct), token),
    )
    current = await state.get_data()
    if current.get('bc_session') != data['bc_session'] or current.get('bc_pending') != message.message_id:
        return
    await state.update_data(bc_ready=True, bc_src_chat_id=src_chat_id, bc_fallback_text=raw_text, bc_src_message_id=src_msg_id,
                            bc_confirmation=confirmation, bc_token=token)


def _current_preview(call: CallbackQuery, data: dict, action: str) -> bool:
    return bool(data.get('bc_ready') and data.get('bc_token')
                and data.get('bc_confirmation') == call.message.message_id
                and call.data == f"adm:bc:{action}:{data['bc_token']}")


@router.callback_query(F.data == "adm:bc:cancel")
@router.callback_query(F.data.startswith('adm:bc:cancel:'))
async def cb_broadcast_cancel(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    if not _current_preview(call, await _get_data_safe(state), 'cancel'):
        await call.answer('این پیش‌نمایش دیگر معتبر نیست.', show_alert=True)
        return
    await _clear_state_safe(state)
    await call.answer("ارسال پیام لغو شد")
    text, kb = await _build_dashboard_view()
    await _render_message(call.message, text, reply_markup=kb, edit=True)


async def _deliver_one_broadcast(
    bot,
    target_uid: int,
    *,
    src_chat_id: int,
    src_msg_id: int,
    fallback_text: str,
) -> str:
    """Deliver broadcast item to one user with TelegramRetryAfter handling. Returns `'ok' | 'blocked' | 'failed'`."""
    for attempt in range(3):
        try:
            if hasattr(bot, "copy_message") and src_chat_id and src_msg_id:
                await bot.copy_message(chat_id=target_uid, from_chat_id=src_chat_id, message_id=src_msg_id)
            else:
                await bot.send_message(chat_id=target_uid, text=fallback_text or "📢 پیام جدید از چنته", parse_mode="HTML")
            return "ok"
        except TelegramRetryAfter as exc:
            if attempt >= 2:
                return "failed"
            wait_sec = max(0.05, float(getattr(exc, "retry_after", 1.0)))
            await asyncio.sleep(wait_sec)
        except TelegramForbiddenError:
            return "blocked"
        except Exception as exc:
            low = str(exc).lower()
            if "forbidden" in low or "blocked" in low or "deactivated" in low:
                return "blocked"
            return "failed"
    return "failed"


_delivery_lock = asyncio.Lock()


@router.callback_query(F.data == "adm:bc:send")
@router.callback_query(F.data.startswith('adm:bc:send:'))
async def cb_broadcast_send(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    if _delivery_lock.locked():
        await call.answer('ارسال قبلی هنوز تمام نشده است.', show_alert=True)
        return
    async with _delivery_lock:
        await _send_confirmed(call, state)


async def _send_confirmed(call, state):
    data = await _get_data_safe(state)
    if not _current_preview(call, data, 'send'):
        await call.answer("پیام آماده‌ای برای ارسال وجود ندارد.", show_alert=True)
        return

    bot = getattr(call, "bot", None) or getattr(getattr(call, "message", None), "bot", None)
    if bot is None:
        await call.answer("اتصال ربات برای ارسال در دسترس نیست.", show_alert=True)
        return

    # Clear state immediately to prevent accidental double-send on rapid clicks
    await state.clear()
    direct = data.get('bc_direct')
    mode = 'مستقیم' if direct else 'همگانی'
    await call.answer(f"ارسال {mode} آغاز شد")
    active_days = data.get("bc_active_days")
    audience_label = data.get("bc_audience_label") or ("کاربران فعال ۷ روز اخیر" if active_days else "همه کاربران")
    src_chat_id = int(data.get("bc_src_chat_id") or 0)
    src_msg_id = int(data.get("bc_src_message_id") or 0)
    fallback_text = str(data.get("bc_fallback_text") or "")

    if direct:
        matches = await db.admin_search_users(str(direct))
        if matches and matches[0]['is_banned']:
            await _render_message(call.message, step_card('⚠️', 'پیام ارسال نشد', ['گیرنده مسدود شده یا پیدا نشد. کاربر دیگری انتخاب کنید.']), reply_markup=_result_kb('adm:messages'))
            return
        targets = [direct]
    else:
        targets = await db.admin_list_broadcast_targets(active_days=active_days)
    await _render_message(
        call.message,
        step_card(
            "⏳",
            f"در حال ارسال {mode}…",
            [
                f"◈ <b>گروه هدف:</b> {audience_label}",
                f"👥 <b>گیرندگان:</b> <code>{len(targets)}</code> کاربر",
            ],
        ),
        reply_markup=None,
        edit=True,
    )

    sent_ok = 0
    blocked = 0
    failed = 0
    updated_at = time.monotonic()
    for idx, uid in enumerate(targets):
        outcome = await _deliver_one_broadcast(
            bot,
            uid,
            src_chat_id=src_chat_id,
            src_msg_id=src_msg_id,
            fallback_text=fallback_text,
        )
        if outcome == "ok":
            sent_ok += 1
        elif outcome == "blocked":
            blocked += 1
        else:
            failed += 1
        done = idx + 1
        if done < len(targets) and time.monotonic() - updated_at >= 3:
            progress = step_card('⏳', f'در حال ارسال {mode}', [audience_label,
                f'بررسی شد: <code>{done}</code> از <code>{len(targets)}</code>',
                f'موفق: {sent_ok} · مسدود: {blocked} · خطا: {failed}'])
            try:
                await call.message.edit_text(progress, parse_mode='HTML')
            except Exception:
                log.debug('Could not update broadcast progress')
            updated_at = time.monotonic()
        if BROADCAST_DELAY_SECONDS > 0 and idx + 1 < len(targets):
            await asyncio.sleep(BROADCAST_DELAY_SECONDS)

    report_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✉️ ارسال پیام جدید", callback_data="adm:messages"),
                InlineKeyboardButton(text="🔙 داشبورد", callback_data="adm:home"),
            ]
        ]
    )
    await _render_message(
        call.message,
        step_card(
            "📊",
            f"گزارش ارسال {mode}",
            [
                f"◈ <b>گروه هدف:</b> {audience_label} (کل: <code>{len(targets)}</code>)",
                "",
                f"✅ <b>موفق:</b> <code>{sent_ok}</code>  |  🚫 <b>مسدودکرده ربات:</b> <code>{blocked}</code>  |  ⚠️ <b>خطا:</b> <code>{failed}</code>",
            ],
        ),
        reply_markup=report_kb,
        edit=True,
    )


# ---------- 4. Live System & SSD Dashboard ----------


async def _build_system_view(*, banner: str = "") -> tuple[str, InlineKeyboardMarkup]:
    counts, health_html = await asyncio.gather(
        db.admin_dashboard_counts(),
        asyncio.to_thread(format_health_html),
    )
    maint_badge = "🔴 روشن (فقط مدیران)" if counts["maintenance"] else "🟢 خاموش"
    lines: list[str] = []
    if banner:
        lines.extend([banner, ""])
    lines.extend(
        [
            f"🎬 <b>فیلم و سریال:</b> <code>{counts['movies_cached']}</code> کش  |  <code>{counts['movies_watched']}</code> دیده‌شده",
            f"🗂 <b>کش فایل تلگرام:</b> <code>{counts['file_cache']}</code> رکورد  |  🔗 لینک‌ها: <code>{counts['links']}</code>",
            f"🔧 <b>حالت تعمیر:</b> {maint_badge}",
        ]
    )
    text = f"🖥  <b>سیستم و حافظه SSD چنته</b>\n\n{glass_box(lines)}\n\n{glass_box([health_html])}"
    return text, system_kb(bool(counts["maintenance"]))


@router.callback_query(F.data == "adm:sys")
async def cb_admin_system(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _clear_state_safe(state)
    await call.answer()
    text, kb = await _build_system_view()
    await _render_message(call.message, text, reply_markup=kb, edit=True)


@router.callback_query(F.data == 'adm:diag')
@router.callback_query(F.data == 'adm:refresh')
async def cb_admin_diagnostics(call: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_callback(call, operational=call.data == 'adm:diag'):
        return
    from core import admin_diagnostics

    await call.answer()
    await state.clear()
    if call.data == 'adm:refresh':
        try:
            banner = await admin_diagnostics.refresh_settings()
        except Exception:
            banner = '⚠️ تنظیمات تازه نشد. دوباره تلاش کنید.'
        text, kb = await _build_dashboard_view(banner=html.escape(banner))
    else:
        await _render_message(call.message, step_card('🧪', 'تست ربات (سلامت کامل)', ['در حال بررسی وضعیت ربات…']))
        try:
            text = await admin_diagnostics.diagnostic_report(call.bot)
        except Exception:
            text = step_card('⚠️', 'گزارش آماده نشد', ['بررسی را دوباره اجرا کنید.'])
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='🔄 بررسی دوباره', callback_data='adm:diag'),
            InlineKeyboardButton(text='🔙 بازگشت', callback_data='adm:home'),
        ]])
    await _render_message(call.message, text, reply_markup=kb)


async def _confirm_action(call: CallbackQuery, state: FSMContext, action: str, text: str, back: str) -> bool:
    if call.data == action:
        await call.answer()
        await state.clear()
        await _remember_panel(call, state)
        confirm = f'{action}:yes:{secrets.token_hex(6)}'
        await state.update_data(confirm=confirm)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='✅ تأیید', callback_data=confirm),
            InlineKeyboardButton(text=CANCEL_LABEL, callback_data=f'adm:abort:{confirm.rsplit(":", 1)[1]}:{back}'),
        ]])
        await _render_message(call.message, text, reply_markup=kb)
        return False
    data = await state.get_data()
    if data.get('panel_id') != call.message.message_id or data.get('confirm') != call.data:
        await call.answer('این درخواست دیگر معتبر نیست.', show_alert=True)
        return False
    await state.clear()
    return True


@router.callback_query(F.data.startswith('adm:abort:'))
async def cb_admin_abort(call: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_callback(call):
        return
    data = await state.get_data()
    match = re.fullmatch(r'adm:abort:([a-f0-9]{12}):(sys|home)', call.data)
    if not match or data.get('panel_id') != call.message.message_id or not data.get('confirm', '').endswith(':' + match[1]):
        await call.answer('این درخواست دیگر معتبر نیست.', show_alert=True)
        return
    await state.clear()
    await call.answer('لغو شد')
    text, kb = await (_build_system_view() if match[2] == 'sys' else _build_dashboard_view())
    await _render_message(call.message, text, reply_markup=kb)


@router.callback_query(F.data == "adm:clean")
@router.callback_query(F.data.startswith('adm:clean:yes:'))
async def cb_admin_clean_temp(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    max_age = max(3600, getattr(settings, 'temp_max_age_seconds', 900))
    prompt = step_card('🧹', 'پاک‌سازی فایل‌های موقت', [
        f'فایل‌های موقت بدون تغییر در {max_age // 60} دقیقهٔ اخیر و موارد قدیمی حافظهٔ پنهان پاک می‌شوند.',
    ], 'پاک‌سازی انجام شود؟')
    if not await _confirm_action(call, state, 'adm:clean', prompt, 'sys'):
        return
    await call.answer('پاک‌سازی شروع شد')
    removed_temp = await asyncio.to_thread(clean_once, TEMP_DIR, max_age)
    pruned_cache = await db.prune_file_cache(
        max_age_days=getattr(settings, "file_cache_ttl_days", 30),
        max_rows=getattr(settings, "file_cache_max_rows", 20000),
    )
    banner = (
        f"🧹 <b>پاک‌سازی انجام شد:</b> "
        f"فایل موقت: <code>{removed_temp}</code>  |  "
        f"کش فایل=<code>{pruned_cache}</code>"
    )
    text, kb = await _build_system_view(banner=banner)
    await _render_message(call.message, text, reply_markup=kb, edit=True)


@router.callback_query(F.data == "adm:maint")
@router.callback_query(F.data.startswith('adm:maint:'))
async def cb_admin_toggle_maintenance(call: CallbackQuery) -> None:
    if not await _guard_callback(call):
        return
    match = re.fullmatch('adm:maint:([01]):(home|sys)', call.data)
    if not match:
        await call.answer('پنل را به‌روز کنید و دوباره تلاش کنید.', show_alert=True)
        return
    new_state = await db.set_maintenance_mode(match[1] == '1')
    clear_maintenance_cache()
    await call.answer("حالت تعمیر روشن شد 🔧" if new_state else "حالت تعمیر خاموش شد ✅")

    if match[2] == 'sys':
        text, kb = await _build_system_view()
    else:
        text, kb = await _build_dashboard_view()
    await _render_message(call.message, text, reply_markup=kb, edit=True)


# ---------- 5. Movie Requests & Support Queues ----------


@router.callback_query(F.data == "adm:queues")
async def cb_admin_queues(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call, operational=True):
        return
    await _clear_state_safe(state)
    await call.answer()
    counts = await db.admin_basic_counts()
    await _render_message(
        call.message,
        step_card(
            "📥",
            "صف پشتیبانی و درخواست‌های فیلم",
            [
                f"🎫 <b>تیکت‌های پشتیبانی باز:</b> <code>{counts['open_tickets']}</code>",
                f"🎬 <b>درخواست‌های فیلم و سریال باز:</b> <code>{counts['open_movie_requests']}</code>",
            ],
            "صف مورد نظر را انتخاب کنید:",
        ),
        reply_markup=queues_kb(counts["open_tickets"], counts["open_movie_requests"]),
        edit=True,
    )


async def _render_movie_requests(msg: Message | None, *, edit: bool = True, banner: str = "") -> None:
    reqs = await db.admin_list_open_movie_requests(limit=12)
    lines: list[str] = []
    if banner:
        lines.extend([banner, ""])
    if not reqs:
        lines.append("✅ هیچ درخواست فیلم و سریال بازی در صف وجود ندارد.")
    else:
        lines.append(f"◈ <b>{len(reqs)}</b> درخواست باز آماده بررسی:")
        for r in reqs[:8]:
            uname = f"@{html.escape(r['username'])}" if r["username"] else f"ID:{r['user_id']}"
            lines.append(
                f"  ▸ <b>#{r['id']}</b>  {html.escape(r['query'][:60])}  ({uname} · <code>{html.escape(_short_ts(r['created_at']))}</code>)"
            )
    await _render_message(
        msg,
        step_card("🎬", "صف درخواست‌های فیلم و سریال", lines),
        reply_markup=movie_requests_kb(reqs),
        edit=edit,
    )


@router.callback_query(F.data == "adm:mreqs")
async def cb_admin_movie_requests(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call, operational=True):
        return
    await _clear_state_safe(state)
    await call.answer()
    await _render_movie_requests(call.message, edit=True)


@router.callback_query(F.data.startswith("adm:mreq:"))
async def cb_admin_resolve_movie_request(call: CallbackQuery) -> None:
    if not await _guard_callback(call, operational=True):
        return
    parts = (call.data or "").split(":")
    if len(parts) != 4 or not re.fullmatch(r'[1-9][0-9]{0,17}', parts[2]) or parts[3] not in ("done", "rej"):
        await call.answer("درخواست نامعتبر است.", show_alert=True)
        return
    req_id = int(parts[2])
    new_status = "done" if parts[3] == "done" else "rejected"
    resolved = await db.admin_resolve_movie_request(req_id, status=new_status)
    if not resolved:
        await call.answer("این درخواست پیدا نشد یا قبلاً بررسی شده است.", show_alert=True)
        return

    await call.answer("درخواست تأیید شد ✅" if new_status == "done" else "درخواست رد شد ❌")
    bot = getattr(call, "bot", None) or getattr(getattr(call, "message", None), "bot", None)
    notified = False
    if bot is not None and resolved.get("user_id"):
        if new_status == "done":
            user_card = step_card(
                "🎬",
                f"درخواست فیلم #{req_id} تأیید شد",
                [
                    f"◈ عنوان درخواستی: <b>{html.escape(resolved['query'])}</b>",
                    "◉ این عنوان بررسی و به فهرست فیلم و سریال چنته اضافه شد. اکنون می‌توانید آن را جستجو کنید.",
                ],
            )
        else:
            user_card = step_card(
                "🎬",
                f"وضعیت درخواست فیلم #{req_id}",
                [
                    f"◈ عنوان درخواستی: <b>{html.escape(resolved['query'])}</b>",
                    "◉ متأسفانه این عنوان در حال حاضر در منابع در دسترس نبود و درخواست بسته شد. می‌توانید نام انگلیسی یا دقیق‌تر آن را دوباره ثبت کنید.",
                ],
            )
        try:
            await bot.send_message(resolved["user_id"], user_card, parse_mode="HTML")
            notified = True
        except Exception as exc:
            log.debug("movie request user notify failed uid=%s: %s", resolved["user_id"], exc)

    notify_note = " (به کاربر اطلاع داده شد)" if notified else " (اطلاع‌رسانی به کاربر ممکن نشد)"
    if new_status == "done":
        banner = f"✅ درخواست <code>#{req_id}</code> ({html.escape(resolved['query'][:40])}) تأیید شد{notify_note}."
    else:
        banner = f"❌ درخواست <code>#{req_id}</code> ({html.escape(resolved['query'][:40])}) رد شد{notify_note}."

    await _render_movie_requests(call.message, edit=True, banner=banner)


async def _render_tickets_list(msg: Message | None, *, edit: bool = True) -> None:
    tickets = await db.admin_list_open_tickets(limit=12)
    if not tickets:
        lines = ["✅ هیچ تیکت باز پشتیبانی در صف وجود ندارد."]
    else:
        lines = [f"◈ <b>{len(tickets)}</b> تیکت باز در انتظار پاسخ:"]
        for t in tickets[:10]:
            uname = f"@{html.escape(t['username'])}" if t["username"] else f"ID:{t['user_id']}"
            prev = html.escape((t["message"] or "").replace("\n", " ").strip()[:55])
            lines.append(f"  ▸ <b>#{t['id']}</b> ({uname}): {prev}")
    await _render_message(
        msg,
        step_card("🎫", "صف تیکت‌های پشتیبانی", lines),
        reply_markup=tickets_list_kb(tickets),
        edit=edit,
    )


@router.callback_query(F.data == "adm:tix")
async def cb_admin_tickets(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call, operational=True):
        return
    await _clear_state_safe(state)
    await call.answer()
    await _render_tickets_list(call.message, edit=True)


@router.callback_query(F.data.startswith("adm:tix:"))
async def cb_admin_ticket_detail(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call, operational=True):
        return
    await _clear_state_safe(state)
    raw = (call.data or "").split(":", 2)[2]
    if not re.fullmatch(r'[1-9][0-9]{0,17}', raw):
        await call.answer("شماره تیکت نامعتبر است.", show_alert=True)
        return
    ticket = await db.ticket_get(int(raw))
    if not ticket:
        await call.answer("تیکت پیدا نشد.", show_alert=True)
        return
    await call.answer()
    uname = f"@{html.escape(ticket['username'])}" if ticket["username"] else "بدون نام کاربری"
    status_lbl = "🟢 پاسخ داده‌شده" if ticket["status"] == "answered" else "🟡 باز (در انتظار پاسخ)"
    lines = [
        f"◈ <b>کاربر:</b> <code>{ticket['user_id']}</code> ({uname})",
        f"◈ <b>وضعیت:</b> {status_lbl}",
        "",
        html.escape((ticket["message"] or "")[:2400]),
    ]
    if ticket.get("answer"):
        lines.extend(["", f"↳ <b>پاسخ ثبت‌شده:</b> {html.escape(ticket['answer'][:1000])}"])
    await _render_message(
        call.message,
        step_card("🎫", f"جزئیات تیکت پشتیبانی #{ticket['id']}", lines),
        reply_markup=ticket_detail_kb(ticket, owner=admin_auth.is_owner(_uid_from(call))),
        edit=True,
    )


@router.callback_query(F.data.startswith("adm:treply:"))
async def cb_admin_ticket_reply_start(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call, operational=True):
        return
    raw = (call.data or "").split(":", 2)[2]
    if not re.fullmatch(r'[1-9][0-9]{0,17}', raw):
        await call.answer("شماره تیکت نامعتبر است.", show_alert=True)
        return
    tid = int(raw)
    ticket = await db.ticket_get(tid)
    if not ticket:
        await call.answer("تیکت پیدا نشد.", show_alert=True)
        return
    if ticket['status'] != 'open':
        await call.answer('این تیکت قبلاً پاسخ گرفته است.', show_alert=True)
        return
    await _clear_state_safe(state)
    await _remember_panel(call, state)
    await _set_state_safe(state, AdminSG.reply_ticket)
    await _update_data_safe(state, reply_ticket_id=tid)
    await call.answer()
    kb = _input_kb(f'adm:tix:{tid}')
    await _render_message(
        call.message,
        step_card(
            "💬",
            f"پاسخ سریع به تیکت #{tid}",
            [
                f"◈ <b>کاربر:</b> <code>{ticket['user_id']}</code>",
                f"◉ <b>متن کاربر:</b> {html.escape((ticket['message'] or '')[:260])}",
            ],
            "متن پاسخ خود را ارسال کنید تا مستقیماً به کاربر تحویل شود:",
        ),
        reply_markup=kb,
        edit=True,
    )


@router.message(AdminSG.reply_ticket, _not_menu_or_cmd)
async def msg_admin_ticket_reply(message: Message, state: FSMContext) -> None:
    if not await _guard_input(message, state, operational=True):
        return
    reply_text = (getattr(message, "text", None) or "").strip()
    if not reply_text or len(reply_text) > 3500:
        await _render_input(message, state,
            step_card("⚠️", "پاسخ معتبر نیست", ["متن پاسخ را در حداکثر ۳۵۰۰ نویسه بفرستید."]),
            reply_markup=_input_kb('adm:tix'),
        )
        return
    data = await _get_data_safe(state)
    tid = int(data.get("reply_ticket_id") or 0)
    await state.set_state(None)
    ticket = await db.ticket_answer(tid, reply_text) if tid else None
    if not ticket:
        await _render_message(
            message, step_card(emoji('error'), 'پاسخ ثبت نشد', ['تیکت پیدا نشد یا قبلاً پاسخ گرفته است. به صف تیکت‌ها برگردید.']),
            reply_markup=_result_kb('adm:tix'), input_state=state,
        )
        return

    bot = getattr(message, "bot", None)
    delivered = False
    delivery_note = "◉ پاسخ در دیتابیس ذخیره شد."
    if bot is not None:
        user_card = step_card("💬", f"پاسخ پشتیبانی به درخواست #{ticket['id']}", [html.escape(reply_text)])
        try:
            await bot.send_message(ticket["user_id"], user_card, parse_mode="HTML")
            delivered = True
            delivery_note = f"✅ پاسخ با موفقیت به کاربر <code>{ticket['user_id']}</code> ارسال شد."
        except TelegramForbiddenError:
            delivery_note = "🚫 پاسخ ذخیره شد اما کاربر ربات را مسدود (Block) کرده است."
        except Exception:
            delivery_note = '⚠️ پاسخ ذخیره شد اما ارسال به کاربر ناموفق بود.'

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎫 صف تیکت‌ها", callback_data="adm:tix"),
                InlineKeyboardButton(text="🏠 داشبورد", callback_data="adm:home"),
            ]
        ]
    )
    await _render_message(message,
        step_card(
            emoji("ok") if delivered else "ℹ️",
            f"پاسخ تیکت #{ticket['id']} ثبت شد",
            [delivery_note],
        ),
        reply_markup=kb,
        input_state=state,
    )


async def _back_to_admin_dashboard(message: Message, state: FSMContext) -> None:
    if not await admin_auth.is_admin(_uid_from(message)):
        await _clear_state_safe(state)
        return
    await open_admin_dashboard(message, state)


# ---------- 6. Instant Database Backup & Official Channel / Referral Management ----------


def channel_settings_kb(cfg: dict) -> InlineKeyboardMarkup:
    has_chan = bool(cfg.get("channel") or cfg.get("url"))
    force_lbl = (
        f"🔒 عضویت اجباری: {'روشن ✅' if cfg.get('force_join') else 'خاموش (فقط پیشنهادی)'}"
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="✏️ تنظیم یا تغییر کانال رسمی", callback_data="adm:chan:set")],
    ]
    if has_chan:
        rows.append([InlineKeyboardButton(
            text=f"📢 نمایش کانال: {'روشن' if cfg.get('enabled', True) else 'خاموش'}", callback_data="adm:chan:prompt",
        )])
        rows.append([InlineKeyboardButton(text=force_lbl, callback_data="adm:chan:tog")])
        rows.append([InlineKeyboardButton(text="🗑 حذف کانال رسمی", callback_data="adm:chan:clr")])
    rows.append(
        [
            InlineKeyboardButton(text="🔄 بروزرسانی", callback_data="adm:chan"),
            InlineKeyboardButton(text="🔙 داشبورد", callback_data="adm:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render_channel_and_referrals(msg: Message | None, *, edit: bool = True, banner: str = "", input_state=None) -> None:
    cfg, total_refs, leaders, last_bk = await asyncio.gather(
        db.get_official_channel(),
        db.count_referrals(),
        db.top_referrers(limit=8),
        db.setting_get("last_db_backup_at", ""),
    )
    ch_disp = cfg.get("channel") or cfg.get("url") or "تنظیم نشده"
    if not (cfg.get("channel") or cfg.get("url")):
        mode_disp = "⚪ غیرفعال (کانالی ثبت نشده)"
    elif not cfg.get("enabled", True):
        mode_disp = "⚪ نمایش کانال و بررسی عضویت خاموش است"
    elif cfg.get("force_join"):
        mode_disp = "🔒 عضویت اجباری فعال (کاربر پیش از استفاده عضو می‌شود)"
    else:
        mode_disp = "💡 نمایش پیشنهادی در راهنما و دعوت‌ها (بدون قفل اجباری)"

    lines: list[str] = []
    if banner:
        lines.extend([banner, ""])
    lines.extend(
        [
            f"📢 <b>کانال رسمی فعلی:</b> <code>{html.escape(ch_disp)}</code>",
            f"⚙️ <b>حالت عضویت:</b> {mode_disp}",
            f"💾 <b>آخرین بکاپ ارسالی:</b> <code>{html.escape(last_bk or 'هنوز ارسال نشده')}</code>",
            "",
            f"🎁 <b>کل دعوت‌های موفق ثبت‌شده:</b> <code>{total_refs}</code> دعوت",
        ]
    )
    if leaders:
        lines.append("🏆 <b>برترین دعوت‌کنندگان چنته:</b>")
        for idx, row in enumerate(leaders, start=1):
            uname = f"@{html.escape(row['username'])}" if row.get("username") else f"ID:{row['user_id']}"
            fname = html.escape((row.get("full_name") or "").strip()[:20])
            who = f"{fname} ({uname})" if fname else uname
            lines.append(f"  {idx}. {who} — <code>{row['referral_count']}</code> نفر")
    else:
        lines.append("○ هنوز دعوتی با لینک اختصاصی ثبت نشده است.")

    await _render_message(
        msg,
        step_card("📢", "کانال رسمی چنته و آمار دعوت دوستان", lines),
        reply_markup=channel_settings_kb(cfg),
        edit=edit,
        input_state=input_state,
    )


@router.callback_query(F.data == "adm:backup")
@router.callback_query(F.data.startswith('adm:backup:yes:'))
async def cb_admin_backup_now(call: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_callback(call):
        return
    from utils.db_backup import send_backup_to_admin

    last = await db.setting_get('last_db_backup_at', '') or 'هنوز ارسال نشده'
    prompt = step_card('💾', 'نسخه پشتیبان', [
        'فایل فشردهٔ اطلاعات ربات فقط برای مالک اصلی ارسال می‌شود.',
        f'آخرین ارسال: <code>{html.escape(last)}</code>',
    ], 'نسخهٔ تازه ساخته و ارسال شود؟')
    if not await _confirm_action(call, state, 'adm:backup', prompt, 'sys'):
        return
    await call.answer()
    await _render_message(call.message, step_card('💾', 'نسخه پشتیبان', ['در حال ساخت و ارسال فایل…']))
    try:
        ok, result_msg = await send_backup_to_admin(call.bot, reason='بکاپ فوری توسط مدیر')
    except Exception:
        ok = False
    banner = '✅ ' + html.escape(result_msg) if ok else '⚠️ نسخه پشتیبان ارسال نشد. کمی بعد دوباره تلاش کنید.'
    text, kb = await _build_system_view(banner=banner)
    await _render_message(call.message, text, reply_markup=kb, edit=True)


@router.callback_query(F.data == "adm:chan")
async def cb_admin_channel_menu(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _clear_state_safe(state)
    await call.answer()
    await _render_channel_and_referrals(call.message, edit=True)


@router.callback_query(F.data == "adm:chan:set")
async def cb_admin_channel_set_start(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not await _guard_callback(call):
        return
    await _clear_state_safe(state)
    await _remember_panel(call, state)
    await _set_state_safe(state, AdminSG.set_official_channel)
    await call.answer()
    kb = _input_kb('adm:chan')
    await _render_message(
        call.message,
        step_card(
            "✏️",
            "تنظیم کانال رسمی چنته",
            [
                "◈ آیدی کانال عمومی (مثل <code>@ChantehChannel</code>) یا لینک آن (مثل <code>https://t.me/ChantehChannel</code>) را بفرستید.",
                "◉ نکته: اگر قصد فعال کردن <b>عضویت اجباری</b> را دارید، ابتدا ربات چنته را در کانال ادمین کنید تا بتواند عضویت کاربران را بررسی کند.",
            ],
            "آیدی یا لینک کانال را بفرستید:",
        ),
        reply_markup=kb,
        edit=True,
    )


@router.message(AdminSG.set_official_channel, _not_menu_or_cmd)
async def msg_admin_channel_set(message: Message, state: FSMContext) -> None:
    if not await _guard_input(message, state):
        return
    raw = (getattr(message, "text", None) or "").strip()
    if not raw:
        await _render_input(message, state,
            step_card("⚠️", "ورودی خالی است", ["◈ لطفاً آیدی کانال (مثل <code>@ChantehChannel</code>) را ارسال کنید."]),
            reply_markup=_input_kb('adm:chan'),
        )
        return
    try:
        target, url = db.normalize_channel_target(raw)
        if (await db.get_official_channel())['force_join']:
            ref = int(target) if target.lstrip('-').isdigit() else target
            if not ref or not url or not await _can_verify(message.bot, ref):
                await _render_input(message, state, step_card('⚠️', 'کانال تغییر نکرد', [
                    'ابتدا ربات را مدیر کنید و شناسه و لینک معتبر بفرستید.',
                ]), reply_markup=_input_kb('adm:chan'))
                return
        cfg = await db.set_official_channel(raw)
    except ValueError:
        await _render_input(message, state,
            step_card(
                "⚠️",
                "فرمت کانال معتبر نیست",
                ["◈ لطفاً آیدی معتبر مانند <code>@ChantehChannel</code> یا لینک <code>https://t.me/ChantehChannel</code> بفرستید."],
            ),
            reply_markup=_input_kb('adm:chan'),
        )
        return
    clear_channel_cache()
    ch_disp = cfg.get("channel") or cfg.get("url")
    await _render_channel_and_referrals(
        message,
        input_state=state,
        banner=f"✅ کانال رسمی روی <code>{html.escape(ch_disp)}</code> تنظیم شد.",
    )


@router.callback_query(F.data == "adm:chan:tog")
async def cb_admin_channel_toggle_force(call: CallbackQuery) -> None:
    if not await _guard_callback(call):
        return
    cfg = await db.get_official_channel()
    if not (cfg.get("channel") or cfg.get("url")):
        await call.answer("ابتدا آیدی کانال رسمی را ثبت کنید.", show_alert=True)
        return
    if not (cfg.get("channel") and cfg.get('url')) and not cfg.get("force_join"):
        await call.answer("برای عضویت اجباری باید آیدی عمومی (@channel) یا شناسه کانال ثبت شده باشد.", show_alert=True)
        return
    new_force = not bool(cfg.get("force_join"))
    if new_force:
        # Never arm a gate the bot cannot actually verify: it must be admin in the channel.
        bot = getattr(call, "bot", None) or getattr(getattr(call, "message", None), "bot", None)
        target = str(cfg.get("channel") or "").strip()
        chat_ref = int(target) if target.lstrip("-").isdigit() else target
        if bot is None or not await _can_verify(bot, chat_ref):
            await call.answer("🧪 تست دسترسی ربات ناموفق بود: ربات را در کانال مدیر کنید، سپس دوباره تلاش کنید.", show_alert=True)
            return
    await db.setting_set("official_channel_force", "1" if new_force else "0")
    clear_channel_cache()
    await call.answer("عضویت اجباری روشن شد 🔒" if new_force else "عضویت اجباری خاموش شد ✅")
    await _render_channel_and_referrals(call.message, edit=True)


@router.callback_query(F.data == "adm:chan:prompt")
async def cb_admin_channel_toggle_prompt(call: CallbackQuery) -> None:
    if not await _guard_callback(call):
        return
    cfg = await db.get_official_channel()
    await db.setting_set("official_channel_prompt", "0" if cfg.get("enabled", True) else "1")
    clear_channel_cache()
    await call.answer("تنظیم نمایش کانال ذخیره شد")
    await _render_channel_and_referrals(call.message, edit=True)


@router.callback_query(F.data == "adm:chan:clr")
async def cb_admin_channel_clear(call: CallbackQuery) -> None:
    if not await _guard_callback(call):
        return
    await db.set_official_channel("", force_join=False)
    clear_channel_cache()
    await call.answer("کانال رسمی حذف شد 🗑")
    await _render_channel_and_referrals(call.message, edit=True, banner="🗑 تنظیمات کانال رسمی پاک شد.")

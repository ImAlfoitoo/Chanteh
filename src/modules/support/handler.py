"""Support sub-agent: contact card, FAQ, text/photo/document tickets, quota tracking and resilient admin `/reply`."""
from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core import admin_auth
from core.config import settings
from core.emoji_helper import emoji
from core.handlers import back as core_back, clear_state, is_admin, register_back
from core.keyboards import BTN_SUPPORT, MENU_TEXTS, grid, main_menu
from database import db
from modules.support import service
from utils.bot_ui import glass_box, safe_copy_btn, safe_edit_text, step_card, tool_card
from utils.tg_files import _safe_truncate

log = logging.getLogger("chanteh.support")
router = Router(name="support")
LABEL = BTN_SUPPORT


class SupportSG(StatesGroup):
    home = State()
    compose = State()


def _uid_from(obj: Message | CallbackQuery) -> int:
    user = getattr(obj, "from_user", None)
    return int(user.id) if user and getattr(user, "id", None) else 0


async def _set_state_safe(state: FSMContext | None, target: State) -> None:
    if state is not None and hasattr(state, "set_state"):
        await state.set_state(target)


def home_kb(open_count: int = 0) -> InlineKeyboardMarkup:
    """Neutral balanced inline actions (strict color rule: no color outside Back/Home)."""
    mine_label = (
        f"📋 درخواست‌های من ({open_count}/{service.MAX_OPEN_TICKETS})"
        if open_count > 0
        else "📋 درخواست‌های من"
    )
    row2 = [InlineKeyboardButton(text="❓ راهنمای سریع", callback_data="sp:faq")]
    contact = service.support_contact().lstrip("@")
    if contact:
        row2.append(InlineKeyboardButton(text="💬 گفت‌وگو در تلگرام", url=f"https://t.me/{contact}"))
    rows = [
        [
            InlineKeyboardButton(text="✉️ ارسال پیام به پشتیبانی", callback_data="sp:new"),
            InlineKeyboardButton(text=mine_label, callback_data="sp:mine"),
        ],
        row2,
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def faq_kb(active_idx: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"● {q}" if i == active_idx else q,
                callback_data=f"sp:faq:{i}",
            )
        ]
        for i, (q, _) in enumerate(service.FAQ)
    ]
    rows.append(
        [
            InlineKeyboardButton(text="✉️ ارسال پیام", callback_data="sp:new"),
            InlineKeyboardButton(text="↩️ بازگشت به پشتیبانی", callback_data="sp:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def ticket_confirm_kb() -> InlineKeyboardMarkup:
    """Quick 1-tap follow-up actions shown on ticket creation confirmation."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 درخواست‌های من", callback_data="sp:mine"),
                InlineKeyboardButton(text="🏠 بازگشت به پشتیبانی", callback_data="sp:home"),
            ]
        ]
    )


def mine_kb(*, has_quota: bool = True) -> InlineKeyboardMarkup:
    row: list[InlineKeyboardButton] = []
    if has_quota:
        row.append(InlineKeyboardButton(text="✉️ ارسال پیام جدید", callback_data="sp:new"))
    row.append(InlineKeyboardButton(text="↩️ بازگشت به پشتیبانی", callback_data="sp:home"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def _admin_ticket_kb(ticket_id: int) -> InlineKeyboardMarkup | None:
    """1-tap copy button for `/reply <id>` using guarded safe_copy_btn()."""
    btn = safe_copy_btn(f"📋 کپی دستور پاسخ (#{ticket_id})", f"/reply {ticket_id} ")
    if btn is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[btn]])


def _user_reply_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 درخواست‌های من", callback_data="sp:mine"),
                InlineKeyboardButton(text="🏠 بازگشت به پشتیبانی", callback_data="sp:home"),
            ]
        ]
    )


def _home_text(open_count: int = 0) -> str:
    contact = html.escape(service.support_contact() or "هنوز تنظیم نشده")
    quota_note = service.format_quota_summary(open_count)
    return tool_card(
        emoji("support"),
        "پشتیبانی چنته",
        "اگر کاری انجام نشد یا پیشنهادی دارید، پیام بدهید و پاسخ پشتیبانی را در همین چت بگیرید.",
        [
            "ثبت تیکت متنی، اسکرین‌شات (عکس با توضیح) یا فایل/سند همراه با توضیح و دریافت پاسخ مدیر در همین چت",
            f"پیگیری وضعیت درخواست‌ها، راهنمای سریع و آیدی ارتباط مستقیم: {contact}",
        ],
        f"{quota_note} — فایل ضمیمه تا ۲۰ مگابایت. ارتباط مستقیم: {contact}",
        "یکی از گزینه‌های زیر را انتخاب کنید:",
        breadcrumb="🏠 منو › 💬 پشتیبانی",
        send_now="روی «✉️ ارسال پیام به پشتیبانی» بزنید و متن، اسکرین‌شات یا فایل با توضیح بفرستید (یا «❓ راهنمای سریع» را ببینید)",
        example="<code>لینک دانلود اینستاگرام خطا می‌دهد</code>",
        output="ثبت درخواست با شماره پیگیری و ارسال مستقیم پاسخ پشتیبانی در همین چت",
    )


def _format_admin_ticket(
    ticket_id: int,
    user_id: int,
    username: str | None,
    text: str,
    *,
    attachment_note: str | None = None,
    max_body: int = 1500,
) -> str:
    uname = f"@{html.escape(username)}" if username else "بدون نام کاربری"
    body = (text or "").strip()
    if len(body) > max_body:
        body = body[: max_body - 1].rstrip() + "…"
    lines = [f"◈ <b>کاربر:</b> <code>{user_id}</code> ({uname})"]
    if attachment_note:
        lines.append(f"📎 <b>ضمیمه:</b> {html.escape(attachment_note)}")
    lines.extend(
        [
            "",
            html.escape(body),
            "",
            f"◉ <b>پاسخ سریع:</b> <code>/reply {ticket_id} متن پاسخ</code>",
        ]
    )
    return step_card("📩", f"درخواست پشتیبانی #{ticket_id}", lines)


async def _notify_admin_text(
    bot,
    ticket_id: int,
    user_id: int,
    username: str | None,
    text: str,
    *,
    attachment_note: str | None = None,
    recipient: int | None = None,
) -> bool:
    if not settings.admin_id or bot is None:
        return False
    try:
        card = _safe_truncate(
            _format_admin_ticket(
                ticket_id,
                user_id,
                username,
                text,
                attachment_note=attachment_note,
            ),
            4096,
        )
        delivered = False
        for uid in ((recipient,) if recipient else await admin_auth.admin_ids()):
            try:
                await bot.send_message(uid, card, reply_markup=_admin_ticket_kb(ticket_id), parse_mode="HTML")
                delivered = True
            except Exception as exc:
                log.warning('Support ticket %s notification failed: %s', ticket_id, type(exc).__name__)
        return delivered
    except Exception as exc:
        log.warning("support: admin text notify failed for ticket %s: %s", ticket_id, exc)
        return False


async def _notify_admin_media(
    bot,
    ticket_id: int,
    user_id: int,
    username: str | None,
    caption: str,
    *,
    media_kind: str,
    file_id: str,
    attachment_label: str,
) -> tuple[bool, bool]:
    """Forward photo/document to admin; fall back to text notification if media forward fails.

    Returns `(delivered_any, media_delivered)`.
    """
    if not settings.admin_id or bot is None:
        return False, False
    admin_cap = _safe_truncate(
        _format_admin_ticket(
            ticket_id,
            user_id,
            username,
            caption,
            attachment_note=attachment_label,
            max_body=600,
        ),
        1024,
    )
    kb = _admin_ticket_kb(ticket_id)
    delivered = media_sent = False
    for uid in await admin_auth.admin_ids():
        try:
            send = bot.send_photo if media_kind == 'photo' else bot.send_document
            await send(uid, file_id, caption=admin_cap, reply_markup=kb, parse_mode='HTML')
            delivered = media_sent = True
        except Exception:
            delivered |= await _notify_admin_text(
                bot, ticket_id, user_id, username, caption, recipient=uid,
                attachment_note=f'{attachment_label} (ارسال مستقیم فایل ناموفق بود)',
            )
    return delivered, media_sent


async def _finish_ticket_submission(
    message: Message,
    state: FSMContext,
    uid: int,
    ticket_id: int,
    *,
    delivered: bool,
    media_delivered: bool = False,
    attachment_kind: str | None = None,
) -> None:
    await clear_state(state)
    open_count = await service.get_open_count(uid)
    quota_line = service.format_quota_summary(open_count)
    if attachment_kind == "photo":
        if media_delivered:
            note = "◉ مدیر به همراه اسکرین‌شات مطلع شد و پاسخ را همین‌جا دریافت می‌کنید."
        elif delivered:
            note = "◉ متن درخواست به مدیر ارسال شد (ارسال مستقیم تصویر ناموفق بود) و پاسخ را همین‌جا دریافت می‌کنید."
        else:
            note = "◉ درخواست شما ثبت شد و در اولین فرصت بررسی می‌شود."
    elif attachment_kind == "document":
        if media_delivered:
            note = "◉ مدیر به همراه فایل ضمیمه مطلع شد و پاسخ را همین‌جا دریافت می‌کنید."
        elif delivered:
            note = "◉ متن درخواست به مدیر ارسال شد (ارسال مستقیم فایل ناموفق بود) و پاسخ را همین‌جا دریافت می‌کنید."
        else:
            note = "◉ درخواست شما ثبت شد و در اولین فرصت بررسی می‌شود."
    else:
        note = (
            "◉ مدیر مطلع شد و پاسخ را همین‌جا دریافت می‌کنید."
            if delivered
            else "◉ درخواست شما ذخیره شد و در اولین فرصت بررسی می‌شود."
        )

    # Restore main menu keyboard cleanly before posting the 1-tap inline confirmation card
    await message.answer(
        f"{emoji('ok')} پیام شما دریافت شد و منوی اصلی بازیابی گردید.",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await message.answer(
        step_card(
            emoji("ok"),
            "درخواست شما ثبت شد",
            [
                f"◈ <b>شماره پیگیری:</b> <code>#{ticket_id}</code>",
                note,
                f"○ {quota_line}",
            ],
        ),
        reply_markup=ticket_confirm_kb(),
        parse_mode="HTML",
    )


async def _show_limit_reached(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await message.answer(
        f"{emoji('error')} سهمیه تیکت‌های باز شما تکمیل است؛ منوی اصلی بازیابی شد.",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await message.answer(
        step_card(
            emoji("error"),
            "سقف درخواست‌های باز پر شده است",
            [
                f"◈ شما هم‌اکنون {service.MAX_OPEN_TICKETS}/{service.MAX_OPEN_TICKETS} درخواست بدون پاسخ دارید.",
                "◉ لطفاً تا پاسخ مدیر منتظر بمانید یا وضعیت درخواست‌های قبلی خود را بررسی کنید.",
            ],
        ),
        reply_markup=ticket_confirm_kb(),
        parse_mode="HTML",
    )


async def _show_home(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _set_state_safe(state, SupportSG.home)
    open_count = await service.get_open_count(_uid_from(message))
    await message.answer(_home_text(open_count), reply_markup=home_kb(open_count), parse_mode="HTML")


async def _back_from_compose(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _set_state_safe(state, SupportSG.home)
    open_count = await service.get_open_count(_uid_from(message))
    await message.answer(
        step_card("↩️", "بازگشت به پشتیبانی", ["◈ ارسال پیام لغو شد و منوی اصلی بازیابی گردید."]),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await message.answer(_home_text(open_count), reply_markup=home_kb(open_count), parse_mode="HTML")


register_back(SupportSG.home, core_back)
register_back(SupportSG.compose, _back_from_compose)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_home(message, state)


@router.message(Command("reply"))
async def admin_reply(message: Message, command: CommandObject) -> None:
    uid = _uid_from(message)
    if getattr(getattr(message, 'chat', None), 'type', 'private') != 'private' or not await is_admin(uid):
        return  # hidden: silently ignore
    raw_args = (command.args or "").strip()
    parts = raw_args.split(maxsplit=1)
    tid_raw = parts[0].lstrip("#") if parts else ""
    reply_text = parts[1].strip() if len(parts) == 2 else ""
    if not tid_raw.isdigit() or not reply_text:
        await message.answer(
            step_card(
                "ℹ️",
                "راهنمای دستور پاسخ",
                [
                    "◈ قالب درست: <code>/reply شماره_پیگیری متن پاسخ</code>",
                    "◉ مثال: <code>/reply 12 سلام، مشکل برطرف شد.</code>",
                ],
            ),
            parse_mode="HTML",
        )
        return

    ticket = await db.ticket_get(int(tid_raw))
    if not ticket or ticket.get("status") != "open":
        await message.answer(
            step_card(emoji("error"), "پاسخ ثبت نشد", [f"تیکت <code>#{tid_raw}</code> پیدا نشد یا قبلاً پاسخ گرفته است."]),
            parse_mode="HTML",
        )
        return

    user_kb = _user_reply_kb()
    try:
        reply_card = step_card("💬", f"پاسخ پشتیبانی به درخواست #{ticket['id']}", [html.escape(reply_text)])
        sent_parts = 1
        if len(reply_card) <= 4096:
            await message.bot.send_message(
                ticket["user_id"],
                reply_card,
                reply_markup=user_kb,
                parse_mode="HTML",
            )
        else:
            from utils import limit_bypass

            chunks = limit_bypass.split_text_chunks(reply_text, max_chars=2800)
            sent_parts = len(chunks)
            for idx, ch in enumerate(chunks, 1):
                part_card = _safe_truncate(
                    step_card(
                        "💬",
                        f"پاسخ پشتیبانی به درخواست #{ticket['id']} ({idx}/{sent_parts})",
                        [html.escape(ch)],
                    ),
                    4096,
                )
                await message.bot.send_message(
                    ticket["user_id"],
                    part_card,
                    reply_markup=user_kb if idx == sent_parts else None,
                    parse_mode="HTML",
                )
        await db.ticket_answer(int(tid_raw), reply_text)
        extra = f" (در {sent_parts} بخش متوالی)" if sent_parts > 1 else ""
        await message.answer(
            step_card(
                emoji("ok"),
                f"پاسخ درخواست #{ticket['id']} ارسال شد",
                [f"◈ پاسخ برای کاربر <code>{ticket['user_id']}</code> با موفقیت ارسال گردید{extra}."],
            ),
            parse_mode="HTML",
        )
    except TelegramForbiddenError:
        await message.answer(
            step_card(
                emoji("error"),
                "کاربر ربات را مسدود کرده است",
                [
                    f"◈ تیکت <code>#{ticket['id']}</code> باز باقی ماند؛ کاربر ربات را مسدود (Block) کرده یا دسترسی پیام بسته است.",
                ],
            ),
            parse_mode="HTML",
        )
    except TelegramBadRequest as exc:
        low = str(exc).lower()
        if "chat not found" in low:
            reason = "چت این کاربر در دسترس نیست (ممکن است حساب حذف شده یا ربات استارت نشده باشد)."
        elif "deactivated" in low:
            reason = "حساب تلگرام کاربر غیرفعال یا حذف شده است."
        else:
            reason = f"خطای تلگرام: <code>{html.escape(str(exc)[:140])}</code>"
        await message.answer(
            step_card(
                emoji("error"),
                "ارسال به کاربر ممکن نشد",
                [f"◈ تیکت <code>#{ticket['id']}</code> باز باقی ماند؛ تحویل ناموفق بود: {reason}"],
            ),
            parse_mode="HTML",
        )
    except Exception as exc:
        low = str(exc).lower()
        if "blocked" in low or "forbidden" in low:
            title = "کاربر ربات را مسدود کرده است"
            detail = (
                f"◈ پاسخ درخواست <code>#{ticket['id']}</code> باز باقی ماند؛ کاربر ربات را مسدود (Block) کرده است."
            )
        elif "deactivated" in low:
            title = "حساب کاربر غیرفعال است"
            detail = f"◈ پاسخ درخواست <code>#{ticket['id']}</code> ذخیره شد، اما حساب تلگرام کاربر غیرفعال شده است."
        elif "chat not found" in low:
            title = "چت کاربر پیدا نشد"
            detail = f"◈ پاسخ درخواست <code>#{ticket['id']}</code> ذخیره شد، اما چت کاربر در دسترس نیست."
        else:
            title = "ارسال به کاربر ممکن نشد"
            detail = (
                f"◈ تیکت باز باقی ماند؛ پیام به کاربر نرسید: "
                f"<code>{html.escape(str(exc)[:140])}</code>"
            )
        await message.answer(step_card(emoji("error"), title, [detail]), parse_mode="HTML")


@router.callback_query(F.data == "sp:home")
async def cb_home(call: CallbackQuery, state: FSMContext | None = None) -> None:
    await call.answer()
    prev_state = await state.get_state() if state is not None else None
    await _set_state_safe(state, SupportSG.home)
    open_count = await service.get_open_count(_uid_from(call))
    if call.message:
        if prev_state == SupportSG.compose.state:
            await call.message.answer("↩️ منوی اصلی بازیابی شد.", reply_markup=main_menu())
        await safe_edit_text(
            call.message,
            _home_text(open_count),
            reply_markup=home_kb(open_count),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "sp:faq")
async def cb_faq(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            step_card("❓", "راهنمای سریع چنته", ["◈ پاسخ پرسش‌های پرتکرار را از فهرست زیر انتخاب کنید."], "پرسش مورد نظر:"),
            reply_markup=faq_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("sp:faq:"))
async def cb_faq_item(call: CallbackQuery) -> None:
    try:
        idx = int(call.data.split(":", 2)[2])
        q, a = service.FAQ[idx]
    except (ValueError, IndexError):
        await call.answer("این پرسش وجود ندارد.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            f"❓  <b>{html.escape(q)}</b>\n\n" + glass_box([html.escape(a)]),
            reply_markup=faq_kb(active_idx=idx),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "sp:new")
async def cb_new(call: CallbackQuery, state: FSMContext) -> None:
    uid = _uid_from(call)
    open_count = await service.get_open_count(uid)
    if open_count >= service.MAX_OPEN_TICKETS:
        await call.answer(
            f"شما {open_count}/{service.MAX_OPEN_TICKETS} تیکت باز دارید؛ لطفاً تا پاسخ مدیر منتظر بمانید.",
            show_alert=True,
        )
        return
    await call.answer()
    await _set_state_safe(state, SupportSG.compose)
    quota_line = service.format_quota_summary(open_count)
    if call.message:
        await call.message.answer(
            step_card(
                "✉️",
                "ارسال پیام به پشتیبانی",
                [
                    f"◈ مشکل یا پیشنهاد خود را در یک پیام بنویسید ({service.MIN_MESSAGE_LEN} تا {service.MAX_MESSAGE_LEN} حرف).",
                    "📎 می‌توانید اسکرین‌شات (عکس) یا فایل/سند (تا ۲۰ مگابایت) را نیز <b>همراه با توضیح (کپشن)</b> ارسال کنید.",
                    f"◉ {quota_line}",
                ],
                "پیام، اسکرین‌شات یا فایل خود را بفرستید:",
            ),
            reply_markup=grid([], placeholder="پیام، اسکرین‌شات یا فایل با توضیح ارسال کنید…"),
            parse_mode="HTML",
        )


@router.message(SupportSG.compose, F.text, ~F.text.in_(MENU_TEXTS), ~F.text.startswith("/"))
async def receive_ticket(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    err = service.validate_message(text)
    if err:
        await message.answer(
            step_card(emoji("error"), "پیام نامعتبر است", [f"◈ {err}"]),
            parse_mode="HTML",
        )
        return
    user = message.from_user
    uid = _uid_from(message)
    username = user.username if user else None
    stored_text = service.format_stored_ticket(text)
    status, ticket_id = await service.submit_ticket(uid, username, stored_text)
    if status == "limit":
        await _show_limit_reached(message, state)
        return
    delivered = await _notify_admin_text(message.bot, ticket_id, uid, username, text)
    await _finish_ticket_submission(message, state, uid, ticket_id, delivered=delivered)


@router.message(SupportSG.compose, F.photo)
async def receive_ticket_photo(message: Message, state: FSMContext) -> None:
    caption = (message.caption or "").strip()
    err = service.validate_attachment_caption(caption, kind_label="اسکرین‌شات")
    if err:
        await message.answer(
            step_card(emoji("error"), "توضیح اسکرین‌شات نامعتبر است", [f"◈ {err}"]),
            parse_mode="HTML",
        )
        return
    if not message.photo:
        await message.answer(
            step_card(emoji("error"), "تصویر خوانده نشد", ["◈ لطفاً اسکرین‌شات را دوباره ارسال کنید."]),
            parse_mode="HTML",
        )
        return
    user = message.from_user
    uid = _uid_from(message)
    username = user.username if user else None
    stored_text = service.format_stored_ticket(caption, attachment_tag="اسکرین‌شات ضمیمه")
    status, ticket_id = await service.submit_ticket(uid, username, stored_text)
    if status == "limit":
        await _show_limit_reached(message, state)
        return
    delivered, media_delivered = await _notify_admin_media(
        message.bot,
        ticket_id,
        uid,
        username,
        caption,
        media_kind="photo",
        file_id=message.photo[-1].file_id,
        attachment_label="اسکرین‌شات ضمیمه",
    )
    await _finish_ticket_submission(
        message,
        state,
        uid,
        ticket_id,
        delivered=delivered,
        media_delivered=media_delivered,
        attachment_kind="photo",
    )


@router.message(SupportSG.compose, F.document)
async def receive_ticket_document(message: Message, state: FSMContext) -> None:
    doc = message.document
    if not doc:
        await message.answer(
            step_card(emoji("error"), "فایل خوانده نشد", ["◈ لطفاً فایل را دوباره ارسال کنید."]),
            parse_mode="HTML",
        )
        return
    size_err = service.validate_document_size(getattr(doc, "file_size", 0))
    if size_err:
        await message.answer(
            step_card(emoji("error"), "حجم فایل زیاد است", [f"◈ {size_err}"]),
            parse_mode="HTML",
        )
        return
    caption = (message.caption or "").strip()
    err = service.validate_attachment_caption(caption, kind_label="فایل")
    if err:
        await message.answer(
            step_card(emoji("error"), "توضیح فایل نامعتبر است", [f"◈ {err}"]),
            parse_mode="HTML",
        )
        return
    user = message.from_user
    uid = _uid_from(message)
    username = user.username if user else None
    fname = (getattr(doc, "file_name", None) or "").strip()
    stored_text = service.format_stored_ticket(caption, attachment_tag="فایل ضمیمه", file_name=fname or None)
    status, ticket_id = await service.submit_ticket(uid, username, stored_text)
    if status == "limit":
        await _show_limit_reached(message, state)
        return
    attach_label = f"فایل ضمیمه ({fname})" if fname else "فایل ضمیمه"
    delivered, media_delivered = await _notify_admin_media(
        message.bot,
        ticket_id,
        uid,
        username,
        caption,
        media_kind="document",
        file_id=doc.file_id,
        attachment_label=attach_label,
    )
    await _finish_ticket_submission(
        message,
        state,
        uid,
        ticket_id,
        delivered=delivered,
        media_delivered=media_delivered,
        attachment_kind="document",
    )


@router.message(SupportSG.compose, ~F.text.in_(MENU_TEXTS))
async def invalid_compose(message: Message) -> None:
    await message.answer(
        step_card(
            emoji("error"),
            "فرمت ارسالی پشتیبانی نمی‌شود",
            [
                "◈ برای ثبت درخواست پشتیبانی یکی از این سه روش را ارسال کنید:",
                "  ▸ پیام متنی (۵ تا ۱۵۰۰ حرف)",
                "  ▸ اسکرین‌شات (عکس) همراه با توضیح در کپشن",
                "  ▸ فایل یا سند (مثل اسکرین‌شات اصلی/گزارش خطا تا ۲۰ مگابایت) همراه با توضیح در کپشن",
            ],
        ),
        parse_mode="HTML",
    )


@router.message(SupportSG.home, ~F.text.in_(MENU_TEXTS))
async def home_fallback(message: Message, state: FSMContext) -> None:
    raw = (getattr(message, "text", None) or "").strip()
    if raw.startswith("/"):
        return
    if "http://" in raw.lower() or "https://" in raw.lower():
        from core.handlers import idle_fallback

        await clear_state(state)
        await idle_fallback(message, state)
        return
    open_count = await service.get_open_count(_uid_from(message))
    await message.answer(
        step_card(
            emoji("support"),
            "بخش پشتیبانی چنته",
            [
                "◈ برای ارسال پیام جدید به پشتیبانی، ابتدا روی دکمه «✉️ ارسال پیام به پشتیبانی» بزنید.",
                f"◉ {service.format_quota_summary(open_count)}",
            ],
            "گزینه مورد نظر را انتخاب کنید:",
        ),
        reply_markup=home_kb(open_count),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "sp:mine")
async def cb_mine(call: CallbackQuery) -> None:
    await call.answer()
    uid = _uid_from(call)
    tickets = await db.ticket_list(uid)
    open_count = await service.get_open_count(uid)
    quota_line = service.format_quota_summary(open_count)
    kb = mine_kb(has_quota=open_count < service.MAX_OPEN_TICKETS)

    if not tickets:
        body = [
            "◈ هنوز درخواستی ثبت نکرده‌اید.",
            f"◉ {quota_line}",
        ]
    else:
        body = [f"◉ {quota_line}", ""]
        for idx, t in enumerate(tickets):
            status_badge = service.STATUS_LABELS.get(t["status"], t["status"])
            created = str(t.get("created_at") or "").strip()[:16]
            date_suffix = f" · <code>{html.escape(created)}</code>" if created else ""
            raw_msg = (t["message"] or "").strip()
            msg_preview = raw_msg[:240].rstrip() + ("…" if len(raw_msg) > 240 else "")
            entry = f"<b>#{t['id']}</b>  {status_badge}{date_suffix}\n◈ {html.escape(msg_preview)}"
            if t["answer"]:
                raw_ans = (t["answer"] or "").strip()
                ans_preview = raw_ans[:400].rstrip() + ("…" if len(raw_ans) > 400 else "")
                entry += f"\n↳ <b>پاسخ پشتیبانی:</b> {html.escape(ans_preview)}"
            body.append(entry)
            if idx < len(tickets) - 1:
                body.append("")

    full_msg = step_card("📋", "درخواست‌های من", body)
    if call.message:
        if len(full_msg) > 4096:
            from utils import limit_bypass

            plain = service.format_tickets_plain(tickets)
            await limit_bypass.send_long_text_sequenced(
                call.message,
                plain,
                title="درخواست‌های پشتیبانی من",
            )
            await call.message.answer(
                step_card("📋", "پایان فهرست درخواست‌ها", [f"◉ {quota_line}"]),
                reply_markup=kb,
                parse_mode="HTML",
            )
            return
        await safe_edit_text(
            call.message,
            full_msg,
            reply_markup=kb,
            parse_mode="HTML",
        )

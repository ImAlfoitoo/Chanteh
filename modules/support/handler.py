"""Support sub-agent: contact card, FAQ, ticket submission/tracking and admin `/reply` — all with real backends."""
from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import settings
from core.emoji_helper import emoji
from core.handlers import clear_state, is_admin, register_back
from core.keyboards import BTN_SUPPORT, MENU_TEXTS, grid, main_menu
from database import db
from modules.support import service
from utils.bot_ui import glass_box, safe_edit_text, step_card, tool_card

log = logging.getLogger("chanteh.support")
router = Router(name="support")
LABEL = BTN_SUPPORT


class SupportSG(StatesGroup):
    compose = State()


def home_kb() -> InlineKeyboardMarkup:
    """Neutral inline actions (strict color rule: no color outside Back/Home)."""
    rows = [
        [
            InlineKeyboardButton(text="✉️ ارسال پیام به پشتیبانی", callback_data="sp:new"),
            InlineKeyboardButton(text="📋 درخواست‌های من", callback_data="sp:mine"),
        ],
        [InlineKeyboardButton(text="❓ راهنمای سریع", callback_data="sp:faq")],
    ]
    contact = service.support_contact().lstrip("@")
    if contact:
        rows.append([InlineKeyboardButton(text="💬 گفت‌وگو در تلگرام", url=f"https://t.me/{contact}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def faq_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=q, callback_data=f"sp:faq:{i}")] for i, (q, _) in enumerate(service.FAQ)]
    rows.append([InlineKeyboardButton(text="↩️ بازگشت به پشتیبانی", callback_data="sp:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _home_text() -> str:
    contact = html.escape(service.support_contact() or "هنوز تنظیم نشده")
    return tool_card(
        emoji("support"),
        "پشتیبانی چنته",
        "ثبت گزارش خطا، ارسال پیشنهاد و درخواست قابلیت جدید با پیگیری مستقیم در ربات.",
        [
            "ثبت تیکت واقعی در پایگاه داده و دریافت پاسخ مدیر به‌صورت مستقیم در همین چت",
            f"دسترسی به لیست درخواست‌های قبلی، راهنمای سریع و آیدی مستقیم: {contact}",
        ],
        "پیام‌های پشتیبانی بدون فایل‌های سنگین ارسال شوند تا سریع‌تر بررسی گردند.",
        "یکی از گزینه‌های شیشه‌ای زیر را انتخاب کنید:",
    )


async def _show_home(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await message.answer(_home_text(), reply_markup=home_kb(), parse_mode="HTML")


register_back(SupportSG.compose, _show_home)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_home(message, state)


@router.callback_query(F.data == "sp:home")
async def cb_home(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await safe_edit_text(call.message, _home_text(), reply_markup=home_kb(), parse_mode="HTML")


@router.callback_query(F.data == "sp:faq")
async def cb_faq(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            step_card("❓", "راهنمای سریع", ["◈ پاسخ پرسش‌های پرتکرار را انتخاب کنید."], "پرسش مورد نظر:"),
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
            reply_markup=faq_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "sp:new")
async def cb_new(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(SupportSG.compose)
    if call.message:
        await call.message.answer(
            step_card(
                "✉️",
                "ارسال پیام به پشتیبانی",
                [
                    f"◈ مشکل یا پیشنهاد خود را در یک پیام بنویسید ({service.MIN_MESSAGE_LEN} تا {service.MAX_MESSAGE_LEN} حرف).",
                    "◉ اگر مربوط به یک ابزار است، نام آن را هم بنویسید.",
                ],
                "پیام خود را بفرستید:",
            ),
            reply_markup=grid([]),
            parse_mode="HTML",
        )


@router.message(SupportSG.compose, F.text, ~F.text.in_(MENU_TEXTS))
async def receive_ticket(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    err = service.validate_message(text)
    if err:
        await message.answer(f"{emoji('error')} {err}", parse_mode="HTML")
        return
    user = message.from_user
    uid = user.id if user else 0
    status, ticket_id = await service.submit_ticket(uid, user.username if user else None, text)
    if status == "limit":
        await message.answer(
            f"{emoji('error')} شما {service.MAX_OPEN_TICKETS} درخواست بدون پاسخ دارید؛ لطفاً تا پاسخ مدیر منتظر بمانید.",
            reply_markup=main_menu(),
            parse_mode="HTML",
        )
        await clear_state(state)
        return
    delivered = False
    if settings.admin_id:
        try:
            await message.bot.send_message(
                settings.admin_id,
                service.admin_ticket_text(ticket_id, uid, user.username if user else None, text),
                parse_mode="HTML",
            )
            delivered = True
        except Exception as exc:
            log.warning("support: admin notify failed for ticket %s: %s", ticket_id, exc)
    await clear_state(state)
    note = "◉ مدیر مطلع شد و پاسخ را همین‌جا دریافت می‌کنید." if delivered else "◉ درخواست ذخیره شد و در اولین فرصت بررسی می‌شود."
    await message.answer(
        f"{emoji('ok')}  <b>درخواست شما ثبت شد</b>\n\n"
        + glass_box([f"◈ <b>شماره پیگیری:</b> <code>#{ticket_id}</code>", note]),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(SupportSG.compose, F.photo)
async def receive_ticket_photo(message: Message, state: FSMContext) -> None:
    caption = (message.caption or "").strip()
    if len(caption) < service.MIN_MESSAGE_LEN:
        await message.answer(
            f"{emoji('error')} لطفاً همراه اسکرین‌شات، توضیحی حداقل {service.MIN_MESSAGE_LEN} کاراکتری در کپشن بنویسید.",
            parse_mode="HTML",
        )
        return
    user = message.from_user
    uid = user.id if user else 0
    stored_text = f"[اسکرین‌شات ضمیمه] {caption[:service.MAX_MESSAGE_LEN - 25]}"
    status, ticket_id = await service.submit_ticket(uid, user.username if user else None, stored_text)
    if status == "limit":
        await message.answer(
            f"{emoji('error')} شما {service.MAX_OPEN_TICKETS} درخواست بدون پاسخ دارید؛ لطفاً تا پاسخ مدیر منتظر بمانید.",
            reply_markup=main_menu(),
            parse_mode="HTML",
        )
        await clear_state(state)
        return
    delivered = False
    if settings.admin_id:
        try:
            await message.bot.send_photo(
                settings.admin_id,
                message.photo[-1].file_id,
                caption=service.admin_ticket_text(ticket_id, uid, user.username if user else None, caption)[:1024],
                parse_mode="HTML",
            )
            delivered = True
        except Exception as exc:
            log.warning("support: admin photo notify failed for ticket %s: %s", ticket_id, exc)
    await clear_state(state)
    note = "◉ مدیر به همراه اسکرین‌شات مطلع شد و پاسخ را همین‌جا دریافت می‌کنید." if delivered else "◉ درخواست ذخیره شد و در اولین فرصت بررسی می‌شود."
    await message.answer(
        f"{emoji('ok')} <b>درخواست شما ثبت شد</b>\n\n"
        + glass_box([f"◈ <b>شماره پیگیری:</b> <code>#{ticket_id}</code>", note]),
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(SupportSG.compose, ~F.text.in_(MENU_TEXTS))
async def invalid_compose(message: Message) -> None:
    await message.answer(f"{emoji('error')} لطفاً پیام خود را به‌صورت متن یا اسکرین‌شات دارای توضیح ارسال کنید.", parse_mode="HTML")


@router.callback_query(F.data == "sp:mine")
async def cb_mine(call: CallbackQuery) -> None:
    await call.answer()
    uid = call.from_user.id if call.from_user else 0
    tickets = await db.ticket_list(uid)
    if not tickets:
        body = ["◈ هنوز درخواستی ثبت نکرده‌اید."]
    else:
        body = []
        for t in tickets:
            status = service.STATUS_LABELS.get(t["status"], t["status"])
            line = f"<b>#{t['id']}</b> ({status}): {html.escape(t['message'][:80])}"
            if t["answer"]:
                line += f"\n   ↳ {html.escape(t['answer'][:200])}"
            body.append(line)
    full_msg = "📋 <b>درخواست‌های من</b>\n\n" + glass_box(body)
    back_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="↩️ بازگشت به پشتیبانی", callback_data="sp:home")]]
    )
    if call.message:
        if len(full_msg) > 4096:
            from utils import limit_bypass

            plain = "\n\n".join(f"#{t['id']} ({t['status']}): {t['message']}" + (f"\nپاسخ: {t['answer']}" if t["answer"] else "") for t in tickets)
            await limit_bypass.send_long_text_sequenced(call.message, plain, title="درخواست‌های پشتیبانی من")
            await call.message.answer("↩️ بازگشت:", reply_markup=back_kb)
            return
        await safe_edit_text(
            call.message,
            full_msg,
            reply_markup=back_kb,
            parse_mode="HTML",
        )


@router.message(Command("reply"))
async def admin_reply(message: Message, command: CommandObject) -> None:
    uid = message.from_user.id if message.from_user else 0
    if not uid or not (is_admin(uid) or (settings.admin_id != 0 and uid == settings.admin_id)):
        return  # hidden: silently ignore
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdigit():
        await message.answer("قالب درست: <code>/reply شماره_پیگیری متن پاسخ</code>", parse_mode="HTML")
        return
    ticket = await db.ticket_answer(int(parts[0]), parts[1])
    if not ticket:
        await message.answer(f"{emoji('error')} درخواستی با این شماره پیدا نشد.", parse_mode="HTML")
        return
    try:
        await message.bot.send_message(
            ticket["user_id"],
            f"💬  <b>پاسخ پشتیبانی به درخواست #{ticket['id']}</b>\n\n" + glass_box([html.escape(parts[1])]),
            parse_mode="HTML",
        )
        await message.answer(f"{emoji('ok')} پاسخ برای کاربر ارسال شد.", parse_mode="HTML")
    except Exception as exc:
        await message.answer(f"{emoji('error')} پاسخ ذخیره شد اما ارسال به کاربر ممکن نشد: {html.escape(str(exc)[:120])}", parse_mode="HTML")

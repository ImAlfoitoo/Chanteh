"""Interactive UI Prototype for «🎁 هدیه» (pure in-memory state, zero DB writes, zero external gateways).

Strict invariants:
  - Entry ReplyKeyboard has ONLY 3 buttons (`🎟️ کد هدیه`, `💬 اس‌ام‌اس`, `📞 تماس سخنگو`) + colored Back/Home.
  - Every inline button has style=None and callback_data <= 64 UTF-8 bytes.
  - CopyTextButton built strictly via utils.bot_ui.safe_copy_btn().
  - Non-nested <blockquote> glass cards with bidi_safe() and Chanteh signature on every generated output.
"""
from __future__ import annotations

import base64
import html
import io

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from core.handlers import back as core_back, clear_state, register_back
from core.keyboards import BTN_GIFT, MENU_TEXTS, nav_row
from modules.gift import service
from utils.bot_ui import bidi_safe, safe_copy_btn, safe_edit_text, step_card, tool_card
from utils.tg_files import with_signature

router = Router(name="gift")
LABEL = BTN_GIFT

BTN_CODE = "🎟️ کد هدیه"
BTN_SMS = "💬 اس‌ام‌اس"
BTN_VOICE = "📞 تماس سخنگو"
_GIFT_MENU_BTNS = frozenset({BTN_CODE, BTN_SMS, BTN_VOICE})


class GiftSG(StatesGroup):
    menu = State()
    redeem_code = State()
    simple_content = State()
    tpl_recipient = State()
    tpl_message = State()
    tpl_photo = State()
    sms_phone = State()
    sms_custom = State()
    voice_phone = State()
    voice_custom = State()


def gift_menu_kb() -> ReplyKeyboardMarkup:
    """Entry ReplyKeyboard: ONLY the 3 gift options + colored Back/Home."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_CODE)],
            [KeyboardButton(text=BTN_SMS), KeyboardButton(text=BTN_VOICE)],
            nav_row(include_prev=True),
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="یکی از ۳ بخش هدیه را انتخاب کنید…",
    )


def _uid_from(obj: Message | CallbackQuery) -> int:
    user = getattr(obj, "from_user", None)
    return int(user.id) if user else 0


# ---------- Inline Keyboard Builders (Strictly Neutral style=None) ----------


def _code_hub_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📥 ثبت کد هدیه", callback_data="gf:code:redeem"),
                InlineKeyboardButton(text="✨ ساخت کد هدیه", callback_data="gf:code:create"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")],
        ]
    )


def _create_mode_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💌 پیام و عکس ساده", callback_data="gf:create:simple")],
            [InlineKeyboardButton(text="🌐 قالب آماده (مینی‌سایت اختصاصی)", callback_data="gf:create:tpl")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:code:menu")],
        ]
    )


def _theme_picker_kb() -> InlineKeyboardMarkup:
    items = list(service.TEMPLATE_THEMES.values())
    rows = [
        [InlineKeyboardButton(text=th.label, callback_data=f"gf:tpl:th:{th.key}") for th in items[i : i + 2]]
        for i in range(0, len(items), 2)
    ]
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:code:create")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _created_gift_kb(code: str, share_text: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    copy_row: list[InlineKeyboardButton] = []
    btn_code = safe_copy_btn("📋 کپی کد هدیه", code)
    if btn_code:
        copy_row.append(btn_code)
    btn_msg = safe_copy_btn("📨 کپی پیام اشتراک", share_text)
    if btn_msg:
        copy_row.append(btn_msg)
    if copy_row:
        rows.append(copy_row)
    rows.append([InlineKeyboardButton(text="🎟️ تست باز کردن همین کد", callback_data=f"gf:redeem:{code}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:code:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _sms_templates_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=lbl, callback_data=f"gf:sms:tpl:{k}")]
        for k, (lbl, _) in service.SMS_TEMPLATES.items()
    ]
    rows.append([InlineKeyboardButton(text="✍️ نوشتن متن دلخواه", callback_data="gf:sms:tpl:custom")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _sms_preview_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ ارسال نمایشی پیامک", callback_data="gf:sms:send"),
                InlineKeyboardButton(text="✏️ تغییر متن", callback_data="gf:sms:edit"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")],
        ]
    )


def _voice_narrators_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=lbl, callback_data=f"gf:vc:tone:{k}")]
        for k, (lbl, _) in service.VOICE_NARRATORS.items()
    ]
    rows.append([InlineKeyboardButton(text="🗣️ متن دلخواه با گوینده", callback_data="gf:vc:tone:custom")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _voice_preview_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📞 برقراری تماس نمایشی", callback_data="gf:vc:call"),
                InlineKeyboardButton(text="✏️ تغییر متن", callback_data="gf:vc:edit"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")],
        ]
    )


# ---------- Card Renderers ----------


def _entry_card_html() -> str:
    return with_signature(
        tool_card(
            "🎁",
            "هدیه و سورپرایز چنته",
            "بخش تعاملی پیش‌نمایش برای ساخت و باز کردن کدهای هدیه، ساخت مینی‌سایت اختصاصی (.html)، ارسال اس‌ام‌اس خجالتی و تماس سخنگو.",
            [
                "<b>کد هدیه:</b> ساخت کد اختصاصی با پیام/عکس یا قالب مینی‌سایت انیمیشن‌دار + تست کدهای آماده",
                "<b>اس‌ام‌اس:</b> پیش‌نمایش پیامک با قالب‌های آماده و امضای چنته",
                "<b>تماس سخنگو:</b> انتخاب گوینده با لحن دلخواه و پیش‌نمایش متن تماس",
            ],
            "تمامی امکانات این بخش به‌صورت نمایشی و بدون درگاه پیامک/تماس خارجی اجرا می‌شوند.",
            "یکی از ۳ گزینه زیر را انتخاب کنید:",
        )
    )


def _code_hub_html() -> str:
    return with_signature(
        step_card(
            "🎟️",
            "بخش کد هدیه (Redeem & Create)",
            [
                "◈ می‌توانید یک کد هدیه را باز کنید یا کد جدیدی برای دوستانتان بسازید.",
                "◉ کدهای آماده تستی: <code>MAMAD</code> و <code>ALAKI</code>",
            ],
            "یکی از گزینه‌های زیر را انتخاب کنید:",
        )
    )


def _opened_gift_html(rec: service.GiftRecord) -> str:
    mode_fa = "🌐 مینی‌سایت اختصاصی" if rec.mode == "template" else "💌 بسته پیام و عکس"
    return with_signature(
        step_card(
            "🎁",
            "🎁 بسته هدیه باز شد!",
            [
                f"🏷️ <b>کد هدیه:</b> <code>{html.escape(rec.code)}</code>  |  {mode_fa}",
                f"👤 <b>گیرنده:</b> {html.escape(rec.recipient)}",
                "",
                f"💬 {html.escape(rec.message)}",
                "",
                f"✨ {bidi_safe(service.CHANTEH_SIGNATURE)}",
            ],
        )
    )


async def _deliver_opened_gift(target: Message, rec: service.GiftRecord) -> None:
    caption = _opened_gift_html(rec)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت به کد هدیه", callback_data="gf:code:menu")]]
    )
    if rec.photo_file_id:
        await target.answer_photo(rec.photo_file_id, caption=caption[:1020], reply_markup=kb, parse_mode="HTML")
    else:
        await target.answer(caption, reply_markup=kb, parse_mode="HTML")
    if rec.html_content:
        html_file = BufferedInputFile(rec.html_content.encode("utf-8"), filename=f"chanteh_gift_{rec.code.lower()}.html")
        await target.answer_document(
            html_file,
            caption=with_signature(
                f"🌐 <b>مینی‌سایت هدیه ({html.escape(rec.code)})</b>\n"
                f"◈ فایل HTML را باز کنید تا انیمیشن اختصاصی اجرا شود.\n"
                f"✨ {bidi_safe(service.CHANTEH_HTML_FOOTER)}"
            ),
            parse_mode="HTML",
        )


async def _finalize_template_gift(target: Message, state: FSMContext, uid: int, *, photo_fid: str | None = None, photo_data_uri: str | None = None) -> None:
    data = await state.get_data()
    theme_key = str(data.get("gf_theme") or "bday")
    recipient = str(data.get("gf_recipient") or "ممد کله‌پوک")
    msg_txt = str(data.get("gf_message") or service.TEMPLATE_THEMES[theme_key].default_headline)
    rec = service.create_template_gift(
        uid,
        theme_key,
        recipient,
        msg_txt,
        photo_file_id=photo_fid,
        photo_data_uri=photo_data_uri,
    )
    await state.set_state(GiftSG.menu)

    share_txt = (
        f"🎁 برای {rec.recipient} یه مینی‌سایت هدیه تو چنته ساختم!\n"
        f"کد هدیه: {rec.code}\n"
        f"{service.CHANTEH_SIGNATURE}"
    )
    html_file = BufferedInputFile(rec.html_content.encode("utf-8"), filename=f"chanteh_gift_{rec.code.lower()}.html")
    await target.answer_document(
        html_file,
        caption=with_signature(
            step_card(
                "🌐",
                f"مینی‌سایت اختصاصی و کد {rec.code} آماده شد!",
                [
                    f"🎨 <b>تم:</b> {service.TEMPLATE_THEMES.get(theme_key, service.TEMPLATE_THEMES['bday']).label}",
                    f"👤 <b>گیرنده:</b> {html.escape(rec.recipient)}",
                    f"🎟️ <b>کد هدیه:</b> <code>{html.escape(rec.code)}</code>",
                    "",
                    f"✨ {bidi_safe(service.CHANTEH_HTML_FOOTER)}",
                ],
                "فایل HTML بالا را باز کنید یا کد هدیه را کپی و تست کنید:",
            )
        )[:1020],
        reply_markup=_created_gift_kb(rec.code, share_txt),
        parse_mode="HTML",
    )


async def _show_sms_preview(target: Message, state: FSMContext, *, edit: bool = False) -> None:
    data = await state.get_data()
    phone = str(data.get("gf_sms_phone") or "09120000000")
    full_body = str(data.get("gf_sms_body") or "")
    card = with_signature(
        step_card(
            "💬",
            "پیش‌نمایش اس‌ام‌اس خجالتی / ناشناس",
            [
                f"📱 <b>شماره گیرنده:</b> <code>{html.escape(phone)}</code>",
                "",
                f"📝 <b>متن نهایی پیامک:</b>\n<code>{html.escape(full_body)}</code>",
            ],
            "در صورت تأیید روی «ارسال نمایشی پیامک» بزنید:",
        )
    )
    if edit:
        await safe_edit_text(target, card, reply_markup=_sms_preview_kb(), parse_mode="HTML")
    else:
        await target.answer(card, reply_markup=_sms_preview_kb(), parse_mode="HTML")


async def _show_voice_preview(target: Message, state: FSMContext, *, edit: bool = False) -> None:
    data = await state.get_data()
    phone = str(data.get("gf_voice_phone") or "09120000000")
    narrator_lbl = str(data.get("gf_voice_narrator") or "🎙️ گوینده شاد")
    script = str(data.get("gf_voice_script") or "")
    card = with_signature(
        step_card(
            "📞",
            "پیش‌نمایش تماس سخنگو",
            [
                f"📱 <b>شماره گیرنده:</b> <code>{html.escape(phone)}</code>",
                f"🎙️ <b>گوینده:</b> {html.escape(narrator_lbl)}",
                "",
                f"🗣️ <b>متن گفتار:</b>\n{html.escape(script)}",
            ],
            "برای شبیه‌سازی تماس روی دکمه زیر بزنید:",
        )
    )
    if edit:
        await safe_edit_text(target, card, reply_markup=_voice_preview_kb(), parse_mode="HTML")
    else:
        await target.answer(card, reply_markup=_voice_preview_kb(), parse_mode="HTML")


# ---------- Entry & Reply Handlers ----------


async def _show_menu(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(GiftSG.menu)
    await message.answer(_entry_card_html(), reply_markup=gift_menu_kb(), parse_mode="HTML")


register_back(GiftSG.menu, core_back)
for _st in (
    GiftSG.redeem_code,
    GiftSG.simple_content,
    GiftSG.tpl_recipient,
    GiftSG.tpl_message,
    GiftSG.tpl_photo,
    GiftSG.sms_phone,
    GiftSG.sms_custom,
    GiftSG.voice_phone,
    GiftSG.voice_custom,
):
    register_back(_st, _show_menu)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_menu(message, state)


@router.message(StateFilter(*GiftSG.__all_states__), F.text == BTN_CODE)
async def pick_gift_code(message: Message, state: FSMContext) -> None:
    await state.set_state(GiftSG.menu)
    await message.answer(_code_hub_html(), reply_markup=_code_hub_kb(), parse_mode="HTML")


@router.message(StateFilter(*GiftSG.__all_states__), F.text == BTN_SMS)
async def pick_sms_flow(message: Message, state: FSMContext) -> None:
    await state.set_state(GiftSG.sms_phone)
    await message.answer(
        with_signature(
            step_card(
                "💬",
                "اس‌ام‌اس خجالتی / ناشناس (گام ۱ از ۳)",
                [
                    "◈ شماره موبایل گیرنده را با فرمت <code>09xxxxxxxxx</code> ارسال کنید.",
                    "◉ مثال تستی الکی: <code>09120000000</code>",
                ],
                "شماره موبایل گیرنده را بنویسید:",
            )
        ),
        reply_markup=gift_menu_kb(),
        parse_mode="HTML",
    )


@router.message(StateFilter(*GiftSG.__all_states__), F.text == BTN_VOICE)
async def pick_voice_flow(message: Message, state: FSMContext) -> None:
    await state.set_state(GiftSG.voice_phone)
    await message.answer(
        with_signature(
            step_card(
                "📞",
                "تماس سخنگو با گوینده (گام ۱ از ۳)",
                [
                    "◈ شماره موبایل گیرنده را با فرمت <code>09xxxxxxxxx</code> وارد کنید.",
                    "◉ مثال تستی: <code>09120000000</code>",
                ],
                "شماره موبایل گیرنده را بنویسید:",
            )
        ),
        reply_markup=gift_menu_kb(),
        parse_mode="HTML",
    )


# ---------- FSM Text / Photo Handlers ----------


@router.message(GiftSG.redeem_code, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def receive_redeem_code(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    rec = service.lookup_gift(raw)
    if not rec:
        await message.answer(
            with_signature(
                step_card(
                    "⚠️",
                    "کد هدیه پیدا نشد",
                    [
                        f"◈ کد <code>{html.escape(raw[:24])}</code> معتبر نیست یا ثبت نشده است.",
                        "◉ می‌توانید کدهای آماده تستی <code>MAMAD</code> یا <code>ALAKI</code> را امتحان کنید.",
                    ],
                    "دوباره یک کد معتبر بنویسید:",
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت به کد هدیه", callback_data="gf:code:menu")]]
            ),
            parse_mode="HTML",
        )
        return
    await state.set_state(GiftSG.menu)
    await _deliver_opened_gift(message, rec)


@router.message(GiftSG.simple_content, F.photo | (F.text & ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS)))
async def receive_simple_gift_content(message: Message, state: FSMContext) -> None:
    uid = _uid_from(message)
    photo_fid = message.photo[-1].file_id if message.photo else None
    text_body = (message.caption if message.photo else message.text) or ""
    if not text_body.strip() and not photo_fid:
        await message.answer("⚠️ لطفاً متن هدیه یا یک عکس همراه با متن بفرستید.", parse_mode="HTML")
        return
    rec = service.create_simple_gift(uid, text_body or "یه عکس سورپرایزی از طرف رفیقِ باحالت!", photo_file_id=photo_fid)
    await state.set_state(GiftSG.menu)
    share_txt = f"🎁 یه کد هدیه تو چنته برات ساختم!\nکد: {rec.code}\n{service.CHANTEH_SIGNATURE}"
    await message.answer(
        with_signature(
            step_card(
                "✨",
                f"کد هدیه {rec.code} ساخته شد!",
                [
                    f"🎟️ <b>کد اختصاصی:</b> <code>{html.escape(rec.code)}</code>",
                    f"💬 <b>پیام:</b> {html.escape(rec.message)}",
                    "",
                    f"📨 <b>متن آماده اشتراک:</b>\n<code>{html.escape(share_txt)}</code>",
                ],
                "کد را کپی کنید یا همین الان تست باز کردن را بزنید:",
            )
        ),
        reply_markup=_created_gift_kb(rec.code, share_txt),
        parse_mode="HTML",
    )


@router.message(GiftSG.tpl_recipient, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def receive_tpl_recipient(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()[:60]
    if not name:
        await message.answer("⚠️ لطفاً نام گیرنده را وارد کنید.", parse_mode="HTML")
        return
    await state.update_data(gf_recipient=name)
    await state.set_state(GiftSG.tpl_message)
    await message.answer(
        with_signature(
            step_card(
                "✍️",
                "گام ۳: پیام داخل مینی‌سایت",
                [
                    f"👤 <b>گیرنده:</b> {html.escape(name)}",
                    "◉ متن تبریک، دلجویی یا حرف نگفته را بنویسید (مثال: <code>چنگیزِ بی‌تعارف گفت کیک رو نصف کن!</code>).",
                ],
                "متن پیام را ارسال کنید:",
            )
        ),
        parse_mode="HTML",
    )


@router.message(GiftSG.tpl_message, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def receive_tpl_message(message: Message, state: FSMContext) -> None:
    msg = (message.text or "").strip()[:600]
    if not msg:
        await message.answer("⚠️ لطفاً متن پیام را وارد کنید.", parse_mode="HTML")
        return
    await state.update_data(gf_message=msg)
    await state.set_state(GiftSG.tpl_photo)
    await message.answer(
        with_signature(
            step_card(
                "🖼️",
                "گام ۴: عکس اختیاری مینی‌سایت",
                [
                    "◈ یک عکس بفرستید تا داخل کارت مینی‌سایت نمایش داده شود یا دکمه رد شدن را بزنید.",
                ],
                "عکس بفرستید یا رد شوید:",
            )
        ),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⏭️ رد شدن از عکس", callback_data="gf:tpl:skip_photo")]]
        ),
        parse_mode="HTML",
    )


@router.message(GiftSG.tpl_photo, F.photo)
async def receive_tpl_photo(message: Message, state: FSMContext) -> None:
    uid = _uid_from(message)
    photo = message.photo[-1]
    data_uri: str | None = None
    try:
        buf = io.BytesIO()
        await message.bot.download(photo, destination=buf)
        raw_bytes = buf.getvalue()
        if raw_bytes and len(raw_bytes) <= 2_500_000:
            data_uri = "data:image/jpeg;base64," + base64.b64encode(raw_bytes).decode("ascii")
    except Exception:
        data_uri = None
    await _finalize_template_gift(message, state, uid, photo_fid=photo.file_id, photo_data_uri=data_uri)


@router.message(GiftSG.tpl_photo, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def remind_tpl_photo(message: Message) -> None:
    await message.answer(
        "⚠️ لطفاً یک عکس بفرستید یا دکمه «⏭️ رد شدن از عکس» را بزنید.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⏭️ رد شدن از عکس", callback_data="gf:tpl:skip_photo")]]
        ),
        parse_mode="HTML",
    )


@router.message(GiftSG.sms_phone, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def receive_sms_phone(message: Message, state: FSMContext) -> None:
    phone = service.normalize_iran_mobile(message.text or "")
    if not phone:
        await message.answer(
            "⚠️ لطفاً یک شماره موبایل معتبر با فرمت <code>09xxxxxxxxx</code> بنویسید (مثال تستی: <code>09120000000</code>).",
            parse_mode="HTML",
        )
        return
    await state.update_data(gf_sms_phone=phone)
    await state.set_state(GiftSG.menu)
    await message.answer(
        with_signature(
            step_card(
                "💬",
                "گام ۲: انتخاب مناسبت یا قالب پیامک",
                [f"📱 <b>شماره تأییدشده:</b> <code>{html.escape(phone)}</code>"],
                "قالب پیامک را انتخاب کنید یا متن دلخواه بنویسید:",
            )
        ),
        reply_markup=_sms_templates_kb(),
        parse_mode="HTML",
    )


@router.message(GiftSG.sms_custom, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def receive_sms_custom(message: Message, state: FSMContext) -> None:
    txt = (message.text or "").strip()
    if not txt:
        await message.answer("⚠️ لطفاً متن پیامک را بنویسید.", parse_mode="HTML")
        return
    await state.update_data(gf_sms_body=service.build_sms_body(txt))
    await state.set_state(GiftSG.menu)
    await _show_sms_preview(message, state, edit=False)


@router.message(GiftSG.voice_phone, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def receive_voice_phone(message: Message, state: FSMContext) -> None:
    phone = service.normalize_iran_mobile(message.text or "")
    if not phone:
        await message.answer(
            "⚠️ لطفاً یک شماره موبایل معتبر با فرمت <code>09xxxxxxxxx</code> بنویسید (مثال تستی: <code>09120000000</code>).",
            parse_mode="HTML",
        )
        return
    await state.update_data(gf_voice_phone=phone)
    await state.set_state(GiftSG.menu)
    await message.answer(
        with_signature(
            step_card(
                "📞",
                "گام ۲: انتخاب گوینده و لحن تماس",
                [f"📱 <b>شماره تأییدشده:</b> <code>{html.escape(phone)}</code>"],
                "گوینده مورد نظر را انتخاب کنید:",
            )
        ),
        reply_markup=_voice_narrators_kb(),
        parse_mode="HTML",
    )


@router.message(GiftSG.voice_custom, F.text, ~F.text.in_(MENU_TEXTS | _GIFT_MENU_BTNS))
async def receive_voice_custom(message: Message, state: FSMContext) -> None:
    txt = (message.text or "").strip()
    if not txt:
        await message.answer("⚠️ لطفاً متن گفتار تماس را بنویسید.", parse_mode="HTML")
        return
    await state.update_data(
        gf_voice_narrator="🗣️ متن دلخواه با گوینده",
        gf_voice_script=service.build_voice_script(txt),
    )
    await state.set_state(GiftSG.menu)
    await _show_voice_preview(message, state, edit=False)


# ---------- Inline Callbacks (100% Bound, Zero Hollow Callbacks) ----------


@router.callback_query(F.data == "gf:home")
async def cb_gift_home(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.menu)
    if call.message:
        await safe_edit_text(call.message, _entry_card_html(), reply_markup=_code_hub_kb(), parse_mode="HTML")


@router.callback_query(F.data == "gf:code:menu")
async def cb_code_menu(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.menu)
    if call.message:
        await safe_edit_text(call.message, _code_hub_html(), reply_markup=_code_hub_kb(), parse_mode="HTML")


@router.callback_query(F.data == "gf:code:redeem")
async def cb_code_redeem_prompt(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.redeem_code)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📥",
                    "ثبت و باز کردن کد هدیه",
                    [
                        "◈ کد هدیه‌ای که دریافت کرده‌اید را در چت بنویسید.",
                        "◉ کدهای آماده برای تست فوری: <code>MAMAD</code> و <code>ALAKI</code>",
                    ],
                    "کد هدیه را ارسال کنید:",
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:code:menu")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("gf:redeem:"))
async def cb_redeem_direct(call: CallbackQuery, state: FSMContext) -> None:
    code = call.data.split(":", 2)[2]
    rec = service.lookup_gift(code)
    if not rec:
        await call.answer("این کد هدیه پیدا نشد.", show_alert=True)
        return
    await call.answer("بسته هدیه باز شد 🎁")
    await state.set_state(GiftSG.menu)
    if call.message:
        await _deliver_opened_gift(call.message, rec)


@router.callback_query(F.data == "gf:code:create")
async def cb_code_create(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.menu)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "✨",
                    "ساخت کد هدیه جدید",
                    [
                        "◈ <b>پیام و عکس ساده:</b> پیام یا عکس می‌فرستید و کد قابل اشتراک می‌گیرید.",
                        "◈ <b>قالب آماده (مینی‌سایت):</b> یک صفحه وب تعاملی و انیمیشن‌دار با فرمت <code>.html</code> ساخته می‌شود.",
                    ],
                    "نوع ساخت کد هدیه را انتخاب کنید:",
                )
            ),
            reply_markup=_create_mode_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "gf:create:simple")
async def cb_create_simple(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.simple_content)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "💌",
                    "ساخت کد هدیه ساده",
                    [
                        "◈ یک متن تبریک/سورپرایز یا یک عکس به‌همراه کپشن ارسال کنید.",
                        "◉ مثال: <code>اصغرِ سبیل‌طلا گفته امروز روز توئه!</code>",
                    ],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:code:create")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "gf:create:tpl")
async def cb_create_template(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.menu)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "🌐",
                    "گام ۱: انتخاب تم مینی‌سایت هدیه",
                    ["◈ موضوع و حال‌وهوای صفحه اختصاصی هدیه را انتخاب کنید:"],
                )
            ),
            reply_markup=_theme_picker_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("gf:tpl:th:"))
async def cb_tpl_pick_theme(call: CallbackQuery, state: FSMContext) -> None:
    theme_key = call.data.split(":", 3)[3]
    th = service.TEMPLATE_THEMES.get(theme_key)
    if not th:
        await call.answer("تم نامعتبر است.", show_alert=True)
        return
    await state.update_data(gf_theme=theme_key)
    await state.set_state(GiftSG.tpl_recipient)
    await call.answer(f"تم {th.label} انتخاب شد")
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "👤",
                    "گام ۲: نام گیرنده هدیه",
                    [
                        f"🎨 <b>تم انتخابی:</b> {th.label}",
                        "◉ نام یا لقب بامزه گیرنده را بنویسید (مثال: <code>ممد کله‌پوک</code> یا <code>قلیِ بی‌اعصاب</code>).",
                    ],
                    "نام گیرنده را ارسال کنید:",
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:create:tpl")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "gf:tpl:skip_photo")
async def cb_tpl_skip_photo(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("مینی‌سایت در حال آماده‌سازی است…")
    if call.message:
        await _finalize_template_gift(call.message, state, _uid_from(call))


@router.callback_query(F.data.startswith("gf:sms:tpl:"))
async def cb_sms_template(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 3)[3]
    if key == "custom":
        await call.answer()
        await state.set_state(GiftSG.sms_custom)
        if call.message:
            await safe_edit_text(
                call.message,
                with_signature(
                    step_card(
                        "✍️",
                        "نوشتن متن دلخواه اس‌ام‌اس",
                        ["◈ متن پیامک خود را بنویسید (امضای چنته به‌صورت خودکار در پایان اضافه می‌شود)."],
                    )
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")]]
                ),
                parse_mode="HTML",
            )
        return
    tpl = service.SMS_TEMPLATES.get(key)
    if not tpl:
        await call.answer("قالب پیدا نشد.", show_alert=True)
        return
    await call.answer()
    await state.update_data(gf_sms_body=service.build_sms_body(tpl[1]))
    await state.set_state(GiftSG.menu)
    if call.message:
        await _show_sms_preview(call.message, state, edit=True)


@router.callback_query(F.data == "gf:sms:edit")
async def cb_sms_edit(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.sms_custom)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(step_card("✏️", "ویرایش متن پیامک", ["◈ متن جدید پیامک را در چت بنویسید:"])),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "gf:sms:send")
async def cb_sms_send(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    phone = str(data.get("gf_sms_phone") or "09120000000")
    body = str(data.get("gf_sms_body") or service.build_sms_body("سلام رفیق!"))
    await call.answer("پیامک نمایشی ارسال شد ✅")
    await state.set_state(GiftSG.menu)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "✅",
                    "وضعیت ارسال پیامک",
                    [
                        "◈ ✅ پیامک نمایشی با موفقیت ثبت و ارسال شد.",
                        f"📱 <b>گیرنده:</b> <code>{html.escape(phone)}</code>",
                        f"📝 <b>متن:</b>\n<code>{html.escape(body)}</code>",
                    ],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("gf:vc:tone:"))
async def cb_voice_tone(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 3)[3]
    if key == "custom":
        await call.answer()
        await state.set_state(GiftSG.voice_custom)
        if call.message:
            await safe_edit_text(
                call.message,
                with_signature(
                    step_card(
                        "🗣️",
                        "متن دلخواه برای تماس سخنگو",
                        [
                            "◈ متنی که گوینده باید بخواند را بنویسید.",
                            f"◉ جمله «{service.CHANTEH_VOICE_SIGNATURE}» در پایان گفتار اضافه می‌شود.",
                        ],
                    )
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")]]
                ),
                parse_mode="HTML",
            )
        return
    narr = service.VOICE_NARRATORS.get(key)
    if not narr:
        await call.answer("گوینده پیدا نشد.", show_alert=True)
        return
    await call.answer()
    await state.update_data(
        gf_voice_narrator=narr[0],
        gf_voice_script=service.build_voice_script(narr[1]),
    )
    await state.set_state(GiftSG.menu)
    if call.message:
        await _show_voice_preview(call.message, state, edit=True)


@router.callback_query(F.data == "gf:vc:edit")
async def cb_voice_edit(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(GiftSG.voice_custom)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(step_card("✏️", "ویرایش متن تماس سخنگو", ["◈ متن جدید گفتار تماس را ارسال کنید:"])),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "gf:vc:call")
async def cb_voice_call(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    phone = str(data.get("gf_voice_phone") or "09120000000")
    narr = str(data.get("gf_voice_narrator") or "🎙️ گوینده شاد")
    script = str(data.get("gf_voice_script") or service.build_voice_script("سلام!"))
    await call.answer("تماس نمایشی برقرار و تکمیل شد 📞")
    await state.set_state(GiftSG.menu)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📞",
                    "تماس نمایشی با موفقیت انجام شد",
                    [
                        f"📱 <b>مقصد:</b> <code>{html.escape(phone)}</code>  |  <b>وضعیت:</b> <code>پاسخ داده شد (نمونه)</code>",
                        f"🎙️ <b>گوینده:</b> {html.escape(narr)}",
                        "",
                        f"🗣️ <b>متن پخش‌شده:</b>\n{html.escape(script)}",
                    ],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="gf:home")]]
            ),
            parse_mode="HTML",
        )

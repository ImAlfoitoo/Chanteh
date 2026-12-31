"""Crypto & Live Market handler: Live Prices (Page 1: Market Overview + Metals + Gainers + 10 coins; Page 2: 14 coins; Page 3: 10 coins = 34 coins total).

Strict color rule: ONLY Back (blue) and Home (red) carry color.
"""
from __future__ import annotations

import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
)

from core.emoji_helper import emoji
from core.handlers import back as core_back, clear_state, register_back
from core.keyboards import BTN_CRYPTO, MENU_TEXTS, PRICES_URL, nav_row, site_button
from modules.crypto import chart_renderer, service
from utils.bot_ui import safe_edit_text, step_card, tool_card
from utils.job_queue import progress, run_blocking
from utils.queue_manager import get_manager
from utils.tg_files import cleanup, new_workdir, send_path, with_signature

log = logging.getLogger("chanteh.crypto")
router = Router(name="crypto")
LABEL = BTN_CRYPTO
_RENDER_TIMEOUT_SEC = 20.0


def _uid(event) -> int:
    return getattr(getattr(event, "from_user", None), "id", 0)

# Only implemented actions are offered.
BTN_STATUS = "📈 وضعیت بازار"
BTN_PRICES = "📊 قیمت لحظه‌ای"
BTN_CALCULATOR = "🧮 حسابگر فوری"
_MAIN_CRYPTO_BTNS = {BTN_STATUS, BTN_PRICES, BTN_CALCULATOR}

# 34-coin 3-page layout: Page 1 = 10 coins (+ Overview/Metals/Gainers), Page 2 = 14 coins (clean), Page 3 = 10 coins (clean)
PAGE_NEXT = "▶️ صفحه بعد"
PAGE_PREV = "◀️ صفحه قبل"
_PAGE_BTNS = {PAGE_NEXT, PAGE_PREV}
_PAGE_SLICES: tuple[tuple[int, int], ...] = ((0, 10), (10, 24), (24, 34))
TOTAL_COIN_PAGES = len(_PAGE_SLICES)


class CryptoSG(StatesGroup):
    menu = State()
    prices = State()


def crypto_main_kb() -> ReplyKeyboardMarkup:
    """Strict color rule: neutral buttons, ONLY Home (red) has color."""
    return ReplyKeyboardMarkup(
        keyboard=[
            nav_row(include_prev=True),
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="گزینه مورد نظر یا تبدیل مثل 100 دلار به تومان…",
    )


def _page_bounds(page: int) -> tuple[int, int]:
    page = max(0, min(page, TOTAL_COIN_PAGES - 1))
    return _PAGE_SLICES[page]


def prices_kb(page: int = 0) -> ReplyKeyboardMarkup:
    """Compatibility navigation for old clients; coin choices are neutral inline controls."""
    return crypto_main_kb()


def stock_inline_kb(symbol: str) -> InlineKeyboardMarkup:
    """Neutral inline actions for US stocks (no crypto-only chart button)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 بروزرسانی لحظه‌ای", callback_data=f"cr:ref:{symbol}"),
                InlineKeyboardButton(text="💱 تبدیل به تومان/دلار", callback_data=f"cr:conv:{symbol}"),
            ],
            [InlineKeyboardButton(text="🌐 نمای کلی بازار", callback_data="cr:all")],
        ]
    )


def _retry_coin_kb(symbol: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 تلاش مجدد", callback_data=f"cr:ref:{symbol}"),
                InlineKeyboardButton(text="🌐 نمای کلی بازار", callback_data="cr:all"),
            ]
        ]
    )


def _retry_overview_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 تلاش مجدد", callback_data="cr:all:force"),
                InlineKeyboardButton(text="🥇 طلا، مس و نقره", callback_data="cr:metals"),
            ]
        ]
    )


def _retry_gainers_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 تلاش مجدد", callback_data="cr:gainers:force"),
                InlineKeyboardButton(text="🌐 نمای کلی بازار", callback_data="cr:all"),
            ]
        ]
    )


def _retry_chart_kb(symbol: str, days: int = 7) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 تلاش مجدد", callback_data=f"cr:chart:{symbol}:{days}:force"),
                InlineKeyboardButton(text="🪙 قیمت لحظه‌ای", callback_data=f"cr:ref:{symbol}"),
            ]
        ]
    )


def _retry_convert_kb(symbol: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 تلاش مجدد", callback_data=f"cr:conv:{symbol}"),
                InlineKeyboardButton(text="🌐 نمای کلی بازار", callback_data="cr:all"),
            ]
        ]
    )


def _quick_market_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🌐 نمای کلی بازار", callback_data="cr:all"),
                InlineKeyboardButton(text="🥇 طلا، مس و نقره", callback_data="cr:metals"),
            ]
        ]
    )


_BOLD_SECTION_PREFIXES = (
    "🌍 بازارهای جهانی",
    "🇮🇷 بازار ایران",
    "🏆 بهترین‌ها (بیشترین رشد):",
    "📉 بدترین‌ها (بیشترین افت):",
)


def _card_from_plain(raw_text: str, *, default_icon: str = "📊", default_title: str = "بازار زنده") -> str:
    """Convert plain-text service summary into a clean BiDi-safe glass card."""
    lines = (raw_text or "").splitlines()
    if not lines:
        return step_card(default_icon, default_title, [])
    first = lines[0].strip()
    parts = first.split(" ", 1)
    if len(parts) == 2 and len(parts[0]) <= 3:
        icon, title = parts[0], parts[1].strip()
    else:
        icon, title = default_icon, first or default_title
    body: list[str] = []
    for ln in lines[1:]:
        esc = html.escape(ln)
        if esc.startswith("📊 تغییرات: "):
            esc = "📊 <b>تغییرات:</b> <code>" + esc[len("📊 تغییرات: ") :] + "</code>"
        elif esc.strip() in _BOLD_SECTION_PREFIXES:
            esc = f"<b>{esc}</b>"
        body.append(esc)
    while body and not body[0].strip():
        body.pop(0)
    return step_card(icon, html.escape(title), body)


def quote_inline_kb(symbol: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🔄 بروزرسانی لحظه‌ای", callback_data=f"cr:ref:{symbol}"),
            InlineKeyboardButton(text="📊 نمودار تصویری", callback_data=f"cr:chart:{symbol}"),
        ],
        [
            InlineKeyboardButton(text="💱 تبدیل به تومان/دلار", callback_data=f"cr:conv:{symbol}"),
            InlineKeyboardButton(text="🌐 نمای کلی بازار", callback_data="cr:all"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chart_inline_kb(symbol: str, active_days: int = 7) -> InlineKeyboardMarkup:
    """Neutral inline timeframe selector & quick actions for crypto chart cards."""
    tfs = ((1, "۲۴ ساعت"), (7, "۷ روز"), (30, "۳۰ روز"), (365, "یک سال"))
    tf_row = [
        InlineKeyboardButton(
            text=f"● {lbl}" if d == active_days else lbl,
            callback_data=f"cr:chart:{symbol}:{d}",
        )
        for d, lbl in tfs
    ]
    act_row = [
        InlineKeyboardButton(text="🔄 بروزرسانی", callback_data=f"cr:chart:{symbol}:{active_days}:force"),
        InlineKeyboardButton(text="💱 تبدیل", callback_data=f"cr:conv:{symbol}"),
        InlineKeyboardButton(text="🌐 بازار", callback_data="cr:all"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[tf_row, act_row])


def overview_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 بروزرسانی بازار", callback_data="cr:all:force"),
                InlineKeyboardButton(text="📈 پیشرفت و افت", callback_data="cr:gainers"),
            ],
            [InlineKeyboardButton(text="🥇 طلا، مس و نقره", callback_data="cr:metals"),
             InlineKeyboardButton(text=BTN_CALCULATOR, callback_data="cr:calc")],
        ]
    )


def metals_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔄 بروزرسانی طلا، مس و نقره", callback_data="cr:metals:force")]]
    )


def market_miniapp_button(*, private: bool = True) -> InlineKeyboardButton:
    return site_button("📱 بازار و حسابگر", PRICES_URL, private=private)


@router.callback_query(F.data == "cr:miniapp")
async def cb_miniapp_help(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await call.message.answer(
            step_card("📱", "بازار و حسابگر", [
                "برای دیدن بازار در سایت، «بازار و حسابگر» را بزنید.",
                "برای تبدیل، مثلاً <code>100 دلار به تومان</code> بفرستید؛ مبلغ تبدیل‌شده را دریافت می‌کنید.",
            ], "برای دیدن قیمت‌ها، «قیمت لحظه‌ای» را بزنید."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=BTN_PRICES, callback_data="cr:prices"),
                market_miniapp_button(private=getattr(getattr(call.message, "chat", None), "type", None) == "private"),
            ]]), parse_mode="HTML",
        )


async def _show_menu(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(CryptoSG.menu)
    private = getattr(getattr(message, "chat", None), "type", None) == "private"
    rows = [
        [market_miniapp_button(private=private)],
        [InlineKeyboardButton(text=BTN_STATUS, callback_data="cr:status")],
        [InlineKeyboardButton(text=BTN_PRICES, callback_data="cr:prices")],
        [InlineKeyboardButton(text=BTN_CALCULATOR, callback_data="cr:calc")],
    ]
    await message.answer(
        tool_card(
            emoji("crypto"),
            "ارز دیجیتال",
            "قیمت دلار، تتر، طلا، سکه و ارزهای دیجیتال را ببینید و مبلغتان را تبدیل کنید.",
            [
                "<b>وضعیت بازار:</b> روند کلی، ترس و طمع و نرخ‌های روزمره",
                "<b>قیمت لحظه‌ای:</b> رمزارزها، طلا و فلزات با نمایش دلار یا تومان",
                "<b>حسابگر فوری:</b> تبدیل مبلغ با آخرین نرخ معتبر بازار",
            ],
            "هنگام تأخیر منبع، زمان آخرین نرخ را بررسی کنید. قیمت‌ها توصیهٔ مالی نیستند.",
            "برای دیدن نمودارها در سایت، «بازار و حسابگر» را بزنید.",
            send_now="در همین چت یکی از سه بخش را انتخاب کنید یا عبارت تبدیل بفرستید",
            example="<code>BTC</code> یا <code>100 دلار به تومان</code>",
            output="کارت قیمت، وضعیت بازار یا مبلغ تبدیل‌شده در همین چت",
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )
    if private:
        await message.answer("از دکمه‌های پایین برای بازگشت یا منوی اصلی استفاده کنید.", reply_markup=crypto_main_kb())


async def _show_prices(message: Message, state: FSMContext, page: int = 0, unit: str | None = None, *, edit=False) -> None:
    page = max(0, min(page, TOTAL_COIN_PAGES - 1))
    data = await state.get_data()
    unit = unit or data.get("crypto_unit") or "USD"
    unit = unit if unit in ("USD", "IRR") else "USD"
    await state.update_data(crypto_page=page, crypto_unit=unit)
    await state.set_state(CryptoSG.prices)
    start, end = _page_bounds(page)
    end_n = min(len(service.COINS), end)
    text = step_card("📊", f"قیمت لحظه‌ای (صفحه {page + 1} از {TOTAL_COIN_PAGES})", [
        f"◉ نمایش ارزهای {start + 1} تا {end_n} از {len(service.COINS)} رمزارز.",
        f"◉ قیمت اصلی هر ارز به {'دلار' if unit == 'USD' else 'تومان'} نمایش داده می‌شود.",
    ], "یک ارز انتخاب کنید یا نماد آن را بنویسید، مثلاً BTC.")
    send = message.edit_text if edit and hasattr(message, "edit_text") else message.answer
    try:
        await send(text, reply_markup=_prices_inline_kb(page, unit), parse_mode="HTML")
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def _prices_inline_kb(page: int, unit: str = "USD") -> InlineKeyboardMarkup:
    start, end = _page_bounds(page)
    buttons = [InlineKeyboardButton(text=label, callback_data=f"cr:quote:{symbol}")
               for label, symbol in list(service.COIN_BUTTONS.items())[start:end]]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.insert(0, [
        InlineKeyboardButton(text="● دلار" if unit == "USD" else "دلار", callback_data=f"cr:unit:USD:{page}"),
        InlineKeyboardButton(text="● تومان" if unit == "IRR" else "تومان", callback_data=f"cr:unit:IRR:{page}"),
    ])
    if page == 0:
        rows.insert(1, [
            InlineKeyboardButton(text="🥇 طلا و فلزات", callback_data="cr:metals"),
            InlineKeyboardButton(text=BTN_STATUS, callback_data="cr:status"),
        ])
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text=PAGE_PREV, callback_data=f"cr:page:{page - 1}"))
    if page < TOTAL_COIN_PAGES - 1:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT, callback_data=f"cr:page:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("cr:page:"))
async def cb_prices_page(call: CallbackQuery, state: FSMContext) -> None:
    raw = (call.data or "").rsplit(":", 1)[-1]
    await call.answer()
    if call.message:
        await _show_prices(call.message, state, int(raw) if raw.isdecimal() else 0, edit=True)


@router.callback_query(F.data.startswith("cr:unit:"))
async def cb_price_unit(call: CallbackQuery, state: FSMContext) -> None:
    parts = (call.data or "").split(":")
    unit = parts[2] if len(parts) > 2 else "USD"
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
    await call.answer("واحد قیمت تغییر کرد")
    if call.message:
        await _show_prices(call.message, state, page, unit, edit=True)


register_back(CryptoSG.menu, core_back)
register_back(CryptoSG.prices, _show_menu)


async def _calculator_card(message: Message) -> None:
    await message.answer(step_card("🧮", "حسابگر فوری", [
        "مبلغ و دو واحد را بفرستید؛ معادل آن با آخرین نرخ اعلام‌شده حساب می‌شود.",
        "<code>100 دلار به تومان</code> · <code>2 BTC به ETH</code>",
        "<code>5 گرم طلا به تتر</code> · <code>100 تتر به گرم طلا</code>",
    ], "عبارت تبدیل را همین‌جا بفرستید:"), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="۱۰۰ دلار به تومان", callback_data="cr:calc:usd"),
         InlineKeyboardButton(text="۱ گرم طلا به تتر", callback_data="cr:calc:gold")],
        [InlineKeyboardButton(text="۱ بیت‌کوین به اتریوم", callback_data="cr:calc:coins")],
    ]), parse_mode="HTML")


async def _send_market_overview_text(target_msg: Message, *, force: bool = False, uid: int | None = None) -> None:
    """Fast text-first market status; image rendering remains optional."""
    async with progress(target_msg, uid or _uid(target_msg), "وضعیت بازار") as status:
        await status.advance(2)
        quotes, snap, mood = await asyncio.gather(
            service.get_market_overview(force=force),
            service.get_metals_and_gold(force=force),
            service.get_market_mood(force=force),
        )
        if quotes:
            await status.advance(3)
            await target_msg.answer(
                with_signature(_card_from_plain(
                    service.format_overview(quotes, dollar_toman=snap.dollar_toman, mood=mood, snap=snap),
                    default_icon="🌐", default_title="وضعیت بازار زنده",
                )), reply_markup=overview_inline_kb(), parse_mode="HTML",
            )
            return
        await target_msg.answer(
            step_card(emoji("error"), "وضعیت بازار در دسترس نیست", [
                "◈ منابع عمومی بازار فعلاً پاسخ کامل ندادند؛ عدد ساختگی نمایش داده نمی‌شود.",
                "◉ کمی بعد دوباره تلاش کنید.",
            ]),
            reply_markup=_retry_overview_kb(), parse_mode="HTML",
        )
        return


async def _send_coin_quote_text(target_msg: Message, symbol: str, *, uid: int = 0, unit: str = "USD") -> None:
    async with progress(target_msg, uid or _uid(target_msg), f"قیمت {html.escape(symbol)}") as status:
        await status.advance(2)
        q = await service.get_quote(symbol)
        if q:
            await status.advance(3)
            await target_msg.answer(
                with_signature(_card_from_plain(service.format_quote(q, unit=unit), default_icon="🪙", default_title=f"{q.name_fa} ({q.symbol})")),
                reply_markup=quote_inline_kb(q.symbol), parse_mode="HTML",
            )
            return
        await target_msg.answer(
            step_card(emoji("error"), f"قیمت {html.escape(symbol)} در دسترس نیست", [
                "◈ منابع بازار فعلاً قیمت معتبری اعلام نکرده‌اند.",
                "◉ کمی بعد دوباره تلاش کنید.",
            ]),
            reply_markup=_retry_coin_kb(symbol), parse_mode="HTML",
        )
        return


@router.callback_query(F.data == "cr:status")
async def cb_market_status(call: CallbackQuery) -> None:
    await call.answer("در حال دریافت وضعیت بازار…")
    if call.message:
        await _send_market_overview_text(call.message, uid=_uid(call))


@router.callback_query(F.data.startswith("cr:quote:"))
async def cb_text_quote(call: CallbackQuery, state: FSMContext | None = None) -> None:
    symbol = (call.data or "").split(":", 2)[-1].strip().upper()
    if not symbol or len(symbol) > 10 or not symbol.isascii() or not symbol.isalnum():
        await call.answer("نماد نامعتبر است.", show_alert=True)
        return
    await call.answer("در حال دریافت قیمت…")
    if call.message:
        unit = (await state.get_data()).get("crypto_unit", "USD") if state else "USD"
        await _send_coin_quote_text(call.message, symbol, uid=_uid(call), unit=unit)


@router.callback_query(F.data == "cr:calc")
async def cb_calculator(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await _calculator_card(call.message)


@router.callback_query(F.data.startswith("cr:calc:"))
async def cb_calculator_example(call: CallbackQuery) -> None:
    await call.answer("در حال محاسبه…")
    query = {"usd": "100 دلار به تومان", "gold": "1 گرم طلا به تتر", "coins": "1 BTC به ETH"}.get((call.data or "").split(":")[-1])
    if query and call.message:
        await _handle_live_conversion(call.message, query, uid=_uid(call))


@router.message(CryptoSG.menu, F.text == BTN_CALCULATOR)
async def pick_calculator(message: Message) -> None:
    await _calculator_card(message)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_menu(message, state)


# ---------- 1. Main Crypto Menu ----------


@router.message(CryptoSG.menu, F.text == BTN_STATUS)
async def pick_market_status(message: Message) -> None:
    await _send_market_overview_text(message)


@router.message(CryptoSG.menu, F.text == BTN_PRICES)
async def pick_prices_menu(message: Message, state: FSMContext) -> None:
    await _show_prices(message, state, page=0)


@router.message(CryptoSG.menu, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS | _MAIN_CRYPTO_BTNS))
async def invalid_crypto_menu(message: Message, state: FSMContext | None = None) -> None:
    raw_txt = (message.text or "").strip()
    if service.parse_conversion_query(raw_txt):
        await _handle_live_conversion(message, raw_txt)
        return
    if state and raw_txt and (service.resolve_unit_token(raw_txt) or raw_txt.upper().lstrip("$") in service.COINS):
        await lookup_custom_symbol(message, state)
        return
    await message.answer(
        step_card(
            emoji("error"),
            "ورودی نامعتبر در منوی ارز دیجیتال",
            [
                "◈ لطفاً یکی از گزینه‌های منوی پایین را انتخاب کنید.",
                "◉ یا یک عبارت تبدیل زنده بفرستید؛ مثال:",
                "  ▸ <code>100 دلار به تومان</code>",
                "  ▸ <code>2 BTC به تومان</code>",
                "  ▸ <code>5 گرم طلا به تومان</code>",
            ],
        ),
        reply_markup=crypto_main_kb(),
        parse_mode="HTML",
    )


async def _handle_live_conversion(message: Message, query_text: str, *, uid: int = 0) -> None:
    async with progress(message, uid or _uid(message), "تبدیل مبلغ با نرخ روز") as status:
        await status.advance(2)
        res = await service.convert_value(query_text)
        if not res:
            await message.answer(
                step_card(
                    emoji("error"),
                    "نرخ زنده در دسترس نیست",
                    [
                        "◈ دریافت نرخ زنده برای این تبدیل موقتاً ممکن نشد یا نماد واردشده در صرافی‌ها یافت نشد (عدد ساختگی نمایش داده نمی‌شود).",
                        "",
                        "◉ نمونه‌های معتبر: <code>100 دلار به تومان</code> · <code>2 BTC به تومان</code> · <code>5 گرم طلا</code>",
                    ],
                ),
                reply_markup=_quick_market_kb(),
                parse_mode="HTML",
            )
            return
        await status.advance(3)
        await message.answer(
            with_signature(_card_from_plain(service.format_conversion(res), default_icon="💱", default_title="نتیجه تبدیل لحظه‌ای")),
            reply_markup=overview_inline_kb(),
            parse_mode="HTML",
        )


# ---------- 2. Live Prices (34 Coins + Market Overview + Metals + Gainers) ----------


@router.message(CryptoSG.prices, F.text.in_(_PAGE_BTNS))
async def paginate_coins(message: Message, state: FSMContext) -> None:
    cur = int((await state.get_data()).get("crypto_page", 0))
    nxt = cur + 1 if message.text == PAGE_NEXT else cur - 1
    await _show_prices(message, state, page=nxt)


async def _image_history(symbol: str, source: str = "") -> tuple[list[float], str] | None:
    """A missing/slow history never prevents the current price card from being sent."""
    try:
        return await asyncio.wait_for(service.fetch_coin_history(symbol, days=7, source=source), timeout=6)
    except Exception:
        return None


async def _send_market_overview_with_image(target_msg: Message, uid: int, *, force: bool = False) -> None:
    async with progress(target_msg, uid, "نمای کلی بازار") as status:
        await status.advance(2)
        await _render_market_overview(target_msg, uid, status, force)


async def _render_market_overview(target_msg, uid, status, force):
    quotes, snap, mood = await asyncio.gather(
        service.get_market_overview(force=force),
        service.get_metals_and_gold(force=force),
        service.get_market_mood(force=force),
    )
    lead = next((q for q in quotes if q.symbol == "BTC"), None)
    history = await _image_history("BTC", lead.source) if lead else None
    if history and lead and history[1] != lead.source:
        history = None
    if not quotes:
        await target_msg.answer(
            step_card(
                emoji("error"),
                "دریافت قیمت‌های بازار ممکن نشد",
                [
                    "◈ صرافی‌ها و منابع عمومی بازار موقتاً پاسخ ندادند (عدد ساختگی نمایش داده نمی‌شود).",
                    "◉ لحظاتی بعد روی «🔄 تلاش مجدد» بزنید یا بخش طلا و ارز را بررسی کنید.",
                ],
            ),
            reply_markup=_retry_overview_kb(),
            parse_mode="HTML",
        )
        return

    text_body = with_signature(
        _card_from_plain(
            service.format_overview(quotes, dollar_toman=snap.dollar_toman, mood=mood, snap=snap),
            default_icon="🌐",
            default_title="نمای کلی بازار زنده",
        )
    )
    wd = new_workdir(uid)
    try:
        img_path = await asyncio.wait_for(
            get_manager().run(
                run_blocking,
                chart_renderer.render_market_overview_image,
                quotes,
                snap,
                mood,
                wd / "market_overview.png",
                points=history[0] if history and any(q.symbol == "BTC" for q in quotes) else None,
                history_source=history[1] if history and any(q.symbol == "BTC" for q in quotes) else "",
                user_id=uid,
            ),
            timeout=_RENDER_TIMEOUT_SEC,
        )
        await status.advance(3)
        if len(text_body) <= 1020:
            await send_path(
                target_msg,
                img_path,
                display_name="market_overview.png",
                caption=text_body,
                kind="photo",
                sign=False,
                reply_markup=overview_inline_kb(),
            )
        else:
            await send_path(target_msg, img_path, display_name="market_overview.png", kind="photo", sign=False)
            await target_msg.answer(text_body, reply_markup=overview_inline_kb(), parse_mode="HTML")
        return
    except Exception as exc:
        log.warning("overview image fallback to text: %s", exc)
    finally:
        cleanup(wd)
    await status.advance(3)
    await target_msg.answer(text_body, reply_markup=overview_inline_kb(), parse_mode="HTML")


async def _send_coin_quote_with_image(target_msg: Message, uid: int, q: service.CoinQuote, *, status=None, unit="USD") -> None:
    card = _card_from_plain(service.format_quote(q, unit=unit), default_icon="🪙", default_title=f"{q.name_fa} ({q.symbol})")
    caption = with_signature(card)
    kb = quote_inline_kb(q.symbol)
    wd = new_workdir(uid)
    try:
        history = await _image_history(q.symbol, q.source)
        if history and history[1] != q.source:
            history = None
        img_path = await asyncio.wait_for(
            get_manager().run(
                run_blocking,
                chart_renderer.render_coin_quote_image,
                q,
                wd / f"{q.symbol.lower()}_quote.png",
                points=history[0] if history else None,
                history_source=history[1] if history else "",
                user_id=uid,
            ),
            timeout=_RENDER_TIMEOUT_SEC,
        )
        if status:
            await status.advance(3)
        if len(caption) <= 1024:
            await send_path(
                target_msg,
                img_path,
                display_name=f"{q.symbol.lower()}_quote.png",
                caption=caption,
                kind="photo",
                sign=False,
                reply_markup=kb,
            )
        else:
            await send_path(target_msg, img_path, display_name=f"{q.symbol.lower()}_quote.png", kind="photo", sign=False)
            await target_msg.answer(caption, reply_markup=kb, parse_mode="HTML")
        return
    except Exception as exc:
        log.warning("coin quote image fallback to text: %s", exc)
    finally:
        cleanup(wd)
    if status:
        await status.advance(3)
    await target_msg.answer(caption, reply_markup=kb, parse_mode="HTML")


async def _send_stock_card(target_msg: Message, symbol: str, *, edit_in_place: bool = False, status=None) -> None:
    st = await service.get_stock_quote(symbol, force=True)
    if not st:
        err_card = step_card(
            emoji("error"),
            "دریافت قیمت سهام ممکن نشد",
            [
                f"◈ قیمت زنده سهام <code>{html.escape(symbol)}</code> موقتاً از Yahoo Finance دریافت نشد.",
                "◉ لطفاً لحظاتی بعد دوباره تلاش کنید.",
            ],
        )
        await target_msg.answer(err_card, reply_markup=_retry_coin_kb(symbol), parse_mode="HTML")
        return
    price, chg, src = st
    name_fa, ico = service.STOCKS[symbol]
    st_lines = [f"💵 <b>قیمت لحظه‌ای:</b> <b>{service.format_usd(price)}</b>"]
    if chg is not None:
        st_lines.append(f"📊 <b>تغییر روزانه:</b> <code>{service._fmt_pct(chg)}</code>")
    st_lines.append(f"📡 <b>منبع:</b> <code>{html.escape(src)}</code>")
    text = with_signature(step_card(ico, f"{html.escape(name_fa)} ({html.escape(symbol)})", st_lines))
    if status:
        await status.advance(3)
    if edit_in_place:
        await safe_edit_text(target_msg, text, reply_markup=stock_inline_kb(symbol), parse_mode="HTML")
    else:
        await target_msg.answer(text, reply_markup=stock_inline_kb(symbol), parse_mode="HTML")


@router.message(CryptoSG.prices, F.text == service.BTN_ALL)
async def show_overview(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    await _send_market_overview_with_image(message, uid)


@router.message(CryptoSG.prices, F.text == service.BTN_METALS)
async def show_metals(message: Message) -> None:
    await _metals(message, _uid(message))


async def _metals(message, uid, *, force=False):
    async with progress(message, uid, "قیمت طلا، مس و نقره") as status:
        await status.advance(2)
        snap = await service.get_metals_and_gold(force=force)
        await status.advance(3)
        text = with_signature(_card_from_plain(service.format_metals(snap), default_icon="🥇", default_title="قیمت لحظه‌ای طلا، مس و نقره"))
        if force:
            await safe_edit_text(message, text, reply_markup=metals_inline_kb(), parse_mode="HTML")
        else:
            await message.answer(text, reply_markup=metals_inline_kb(), parse_mode="HTML")


@router.message(CryptoSG.prices, F.text == service.BTN_GAINERS)
async def show_gainers(message: Message) -> None:
    await _gainers(message, _uid(message))


async def _gainers(message, uid, *, force=False):
    async with progress(message, uid, "بیشترین رشد و افت در ۲۴ ساعت") as status:
        await status.advance(2)
        quotes = await service.get_market_overview(force=force)
        has_movers = any(q.change_24h is not None and q.symbol != "USDT" for q in quotes)
        if has_movers:
            await status.advance(3)
        await message.answer(
            with_signature(_card_from_plain(service.format_gainers(quotes), default_icon="📈", default_title="پیشرفت و افت ۲۴ ساعته")),
            reply_markup=overview_inline_kb() if has_movers else _retry_gainers_kb(),
            parse_mode="HTML",
        )


@router.message(CryptoSG.prices, F.text.in_(set(service.COIN_BUTTONS)))
async def pick_coin(message: Message, state: FSMContext | None = None) -> None:
    symbol = service.COIN_BUTTONS[message.text]
    uid = message.from_user.id if message.from_user else 0
    async with progress(message, uid, f"قیمت {symbol}") as status:
        await status.advance(2)
        q = await service.get_quote(symbol)
        if not q:
            await message.answer(
                step_card(
                    emoji("error"),
                    f"دریافت قیمت {html.escape(symbol)} ممکن نشد",
                    [
                        f"◈ صرافی‌ها موقتاً برای <code>{html.escape(symbol)}</code> پاسخ ندادند (عدد ساختگی نمایش داده نمی‌شود).",
                        "◉ لحظاتی بعد روی «🔄 تلاش مجدد» بزنید.",
                    ],
                ),
                reply_markup=_retry_coin_kb(symbol),
                parse_mode="HTML",
            )
            return
        unit = (await state.get_data()).get("crypto_unit", "USD") if state else "USD"
        await _send_coin_quote_with_image(message, uid, q, status=status, unit=unit)


@router.message(CryptoSG.prices, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS | _PAGE_BTNS))
async def lookup_custom_symbol(message: Message, state: FSMContext) -> None:
    raw_orig = (message.text or "").strip()
    if service.parse_conversion_query(raw_orig):
        await _handle_live_conversion(message, raw_orig)
        return

    uid = message.from_user.id if message.from_user else 0
    resolved = service.resolve_unit_token(raw_orig)
    if resolved and resolved[0] in service.COINS:
        raw = resolved[0]
    elif resolved and resolved[0] in service.STOCKS:
        raw = resolved[0]
    elif resolved and resolved[0] in service._METALS_UNIT_CODES:
        await show_metals(message)
        return
    else:
        raw = raw_orig.upper().lstrip("$")
        if not raw or not (2 <= len(raw) <= 10) or not (raw.isascii() and raw.isalnum()):
            page = int((await state.get_data()).get("crypto_page", 0))
            await message.answer(
                step_card(
                    emoji("error"),
                    "نماد یا عبارت معتبر نیست",
                    [
                        "◈ یکی از ارزهای کیبورد را انتخاب کنید یا نماد انگلیسی معتبر بفرستید؛ مثال:",
                        "  ▸ رمزارز: <code>BTC</code> · <code>SUI</code> · <code>TON</code> (یا نام فارسی مثل «بیت‌کوین»)",
                        "  ▸ سهام آمریکا: <code>AAPL</code> · <code>NVDA</code> · <code>TSLA</code>",
                        "  ▸ تبدیل زنده: <code>2 BTC به تومان</code> · <code>100 دلار به تومان</code>",
                    ],
                ),
                reply_markup=_prices_inline_kb(page),
                parse_mode="HTML",
            )
            return

    async with progress(message, uid, f"قیمت {html.escape(raw)}") as status:
        await status.advance(2)
        if raw in service.STOCKS:
            await _send_stock_card(message, raw, status=status)
            return
        q = await service.get_quote(raw)
        if not q:
            await message.answer(
                step_card(
                    emoji("error"),
                    f"نماد {html.escape(raw)} یافت نشد",
                    [
                        f"◈ دارایی با نماد <code>{html.escape(raw)}</code> در صرافی‌های عمومی پیدا نشد یا منبع موقتاً در دسترس نیست.",
                        "◉ املای نماد را بررسی کنید (مثلاً <code>BTC</code>، <code>ETH</code>، <code>AAPL</code>) یا دوباره تلاش کنید.",
                    ],
                ),
                reply_markup=_retry_coin_kb(raw),
                parse_mode="HTML",
            )
            return
        unit = (await state.get_data()).get("crypto_unit", "USD")
        await _send_coin_quote_with_image(message, uid, q, status=status, unit=unit)


# ---------- 3. Inline Callbacks (Prices / Refresh Quote / Overview / Metals / Gainers / Charts / Convert) ----------


@router.callback_query(F.data == "cr:prices")
async def cb_open_prices(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await _show_prices(call.message, state, page=0)


@router.callback_query(F.data.startswith("cr:ref:"))
async def cb_refresh_coin(call: CallbackQuery, state: FSMContext | None = None) -> None:
    symbol = call.data.split(":", 2)[2].strip().upper()
    if not symbol or len(symbol) > 10 or not (symbol.isascii() and symbol.isalnum()):
        await call.answer("نماد نامعتبر است.", show_alert=True)
        return
    uid = call.from_user.id if call.from_user else 0
    await call.answer(f"در حال بروزرسانی {symbol}…")
    if not call.message:
        return
    async with progress(call.message, uid, f"به‌روزرسانی {html.escape(symbol)}") as status:
        await status.advance(2)
        if symbol in service.STOCKS:
            await _send_stock_card(call.message, symbol, edit_in_place=True, status=status)
            return
        q = await service.get_quote(symbol, force=True)
        if not q:
            await call.message.answer(
                step_card(
                    emoji("error"),
                    f"بروزرسانی {html.escape(symbol)} ممکن نشد",
                    [
                        f"◈ دریافت نرخ جدید برای <code>{html.escape(symbol)}</code> موقتاً ناموفق بود.",
                        "◉ لحظاتی بعد دوباره روی «🔄 تلاش مجدد» بزنید.",
                    ],
                ),
                reply_markup=_retry_coin_kb(symbol),
                parse_mode="HTML",
            )
            return
        unit = (await state.get_data()).get("crypto_unit", "USD") if state else "USD"
        await _send_coin_quote_with_image(call.message, uid, q, status=status, unit=unit)


@router.callback_query(F.data.startswith("cr:all"))
async def cb_overview(call: CallbackQuery) -> None:
    force = call.data.endswith(":force")
    uid = call.from_user.id if call.from_user else 0
    await call.answer("در حال دریافت بازار و ساخت تصویر زنده…")
    if not call.message:
        return
    await _send_market_overview_with_image(call.message, uid, force=force)


@router.callback_query(F.data.startswith("cr:gainers"))
async def cb_gainers(call: CallbackQuery) -> None:
    force = call.data.endswith(":force")
    await call.answer("در حال دریافت پیشرفت و افت…")
    if not call.message:
        return
    await _gainers(call.message, _uid(call), force=force)


@router.callback_query(F.data.startswith("cr:metals"))
async def cb_metals(call: CallbackQuery) -> None:
    force = call.data.endswith(":force")
    await call.answer("در حال دریافت طلا، مس و نقره…")
    if not call.message:
        return
    await _metals(call.message, _uid(call), force=force)


@router.callback_query(F.data.startswith("cr:chart:"))
async def cb_coin_chart(call: CallbackQuery) -> None:
    parts = call.data.split(":", 4)
    symbol = parts[2].strip().upper() if len(parts) >= 3 else ""
    if not symbol or len(symbol) > 10 or not (symbol.isascii() and symbol.isalnum()):
        await call.answer("نماد نامعتبر است.", show_alert=True)
        return
    days = 7
    if len(parts) >= 4 and parts[3].isdigit():
        parsed_d = int(parts[3])
        if parsed_d in (1, 7, 30, 365):
            days = parsed_d
    force = len(parts) >= 5 and parts[4] == "force"
    tf_fa = {1: "۲۴ ساعته", 7: "۷ روزه", 30: "۳۰ روزه", 365: "بلندمدت"}.get(days, f"{days} روزه")
    uid = call.from_user.id if call.from_user else 0
    await call.answer(f"در حال ساخت نمودار {tf_fa} {symbol}…")
    if not call.message:
        return

    async with progress(call.message, uid, f"نمودار {tf_fa} {html.escape(symbol)}") as status:
        await status.advance(2)
        await _send_chart(call, uid, status, symbol, days, tf_fa, force)


async def _send_chart(call, uid, status, symbol, days, tf_fa, force):
    wd = None
    try:
        # Refresh prices first, then pin history to that exchange throughout this card.
        try:
            quote = await service.get_quote(symbol, force=force)
        except Exception:
            quote = None
        try:
            hist = await service.fetch_coin_history(symbol, days=days, force=force, source=quote.source if quote else "")
        except Exception:
            hist = None
        if not hist or len(hist[0]) < 2 or (quote and hist[1] != quote.source):
            await call.message.answer(
                step_card(
                    emoji("error"),
                    f"دریافت نمودار {html.escape(symbol)} ممکن نشد",
                    [
                        f"◈ دریافت تاریخچه واقعی نمودار <code>{html.escape(symbol)}</code> موقتاً ممکن نشد (داده ساختگی تولید نمی‌شود).",
                        "◉ لحظاتی بعد دوباره تلاش کنید یا بازه زمانی دیگری را امتحان کنید.",
                    ],
                ),
                reply_markup=_retry_chart_kb(symbol, days),
                parse_mode="HTML",
            )
            return

        points, src_name = hist
        q_obj = quote if isinstance(quote, service.CoinQuote) else None
        if q_obj and q_obj.source != src_name:
            q_obj = None
        toman_rate = q_obj.toman_per_usd if q_obj else None
        pct = ((points[-1] - points[0]) / points[0] * 100.0) if points[0] > 0 else 0.0
        current = q_obj.price_usd if q_obj else points[-1]
        price_label = "قیمت فعلی" if q_obj else "آخرین نقطه نمودار"
        cap_lines = [
            f"💵 <b>{price_label}:</b> <b>{service.format_usd(current)}</b>",
            f"📊 <b>تغییر در بازه نمودار:</b> <code>{service._fmt_pct(pct)}</code>",
        ]
        if toman_rate:
            cap_lines.append(f"🇮🇷 <b>معادل تومانی:</b> <code>{service.format_toman(current * toman_rate)}</code>")
        cap_lines.extend(
            [
                f"↕️ <b>کمینه / بیشینه بازه:</b> <code>{service.format_usd(min(points))}</code> تا <code>{service.format_usd(max(points))}</code>",
                f"📡 <b>منبع زنده:</b> <code>{html.escape(src_name)}</code>",
            ]
        )
        cap = with_signature(
            step_card("📈", f"نمودار {tf_fa} {html.escape(symbol)}", cap_lines),
            max_len=1024,
        )

        wd = new_workdir(uid)
        try:
            img_path = await asyncio.wait_for(
                get_manager().run(
                    run_blocking,
                    chart_renderer.render_coin_history_chart_image,
                    symbol,
                    points,
                    src_name,
                    wd / f"{symbol.lower()}_{days}d.png",
                    toman_per_usd=toman_rate,
                    days=days,
                    name_fa=q_obj.name_fa if q_obj else None,
                    low_24h=q_obj.low_24h if q_obj else None,
                    high_24h=q_obj.high_24h if q_obj else None,
                    volume_24h=q_obj.volume_24h if q_obj else None,
                    change_24h=q_obj.change_24h if q_obj else None,
                    price_usd=q_obj.price_usd if q_obj else None,
                    fetched_at=q_obj.fetched_at if q_obj else "",
                    quote_source=q_obj.source if q_obj else "",
                    user_id=uid,
                ),
                timeout=_RENDER_TIMEOUT_SEC,
            )
            await status.advance(3)
            await send_path(
                call.message,
                img_path,
                display_name=f"{symbol.lower()}_{days}d.png",
                caption=cap,
                kind="photo",
                sign=False,
                reply_markup=chart_inline_kb(symbol, active_days=days),
            )
        except Exception as exc:
            log.warning("crypto %sd chart render failed (%s): %s", days, symbol, exc)
            await status.advance(3)
            await call.message.answer(
                cap,
                reply_markup=_retry_chart_kb(symbol, days),
                parse_mode="HTML",
            )
    finally:
        cleanup(wd)


@router.callback_query(F.data.startswith("cr:conv:"))
async def cb_coin_convert(call: CallbackQuery) -> None:
    symbol = call.data.split(":", 2)[2].strip().upper()
    if not symbol or len(symbol) > 10 or not (symbol.isascii() and symbol.isalnum()):
        await call.answer("نماد نامعتبر است.", show_alert=True)
        return
    await call.answer(f"در حال تبدیل لحظه‌ای ۱ {symbol}…")
    if not call.message:
        return
    async with progress(call.message, _uid(call), f"تبدیل {html.escape(symbol)}") as status:
        await status.advance(2)
        if symbol in service.COINS:
            label = f"{service.COINS[symbol][0]} ({symbol})"
        elif symbol in service.STOCKS:
            label = service.STOCKS[symbol][0]
        else:
            label = symbol
        summary = await service.convert_to_all_summary(1.0, symbol, label)
        if not summary:
            await call.message.answer(
                step_card(
                    emoji("error"),
                    "دریافت نرخ زنده ممکن نشد",
                    [
                        f"◈ تبدیل لحظه‌ای <code>{html.escape(symbol)}</code> موقتاً در دسترس نیست (عدد ساختگی نمایش داده نمی‌شود).",
                        "◉ لحظاتی بعد دوباره تلاش کنید.",
                    ],
                ),
                reply_markup=_retry_convert_kb(symbol),
                parse_mode="HTML",
            )
            return
        await status.advance(3)
        await call.message.answer(
            with_signature(
                _card_from_plain(summary, default_icon="🌐", default_title="تبدیل جامع لحظه‌ای")
                + "\n\n💡 <i>برای تبدیل هر مقدار دلخواه بنویسید:</i> <code>2 BTC به تومان</code>"
            ),
            reply_markup=stock_inline_kb(symbol) if symbol in service.STOCKS else quote_inline_kb(symbol),
            parse_mode="HTML",
        )

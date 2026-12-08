"""Crypto & Live Market handler: Live Prices (Page 1: Market Overview + Metals + Gainers + 10 coins; Page 2: 14 coins; Page 3: 10 coins = 34 coins total).

Strict color rule: ONLY Back (blue) and Home (red) carry color. Convert ("تبدیل") removed per spec.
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
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from core.emoji_helper import emoji
from core.handlers import back as core_back, clear_state, register_back
from core.keyboards import BTN_BACK, BTN_CRYPTO, MENU_TEXTS, nav_row
from modules.crypto import chart_renderer, service
from utils.bot_ui import safe_delete, safe_edit_text, step_card, tool_card
from utils.tg_files import cleanup, new_workdir, with_signature

log = logging.getLogger("chanteh.crypto")
router = Router(name="crypto")
LABEL = BTN_CRYPTO

# Clean 3-option menu ("تبدیل" removed for now)
BTN_PRICES = "📊 قیمت لحظه‌ای"
BTN_BUY_CRYPTO = "🛒 خرید ارز دیجیتال"
BTN_SUBSCRIPTION = "⭐ خرید اشتراک"
_MAIN_CRYPTO_BTNS = {BTN_PRICES, BTN_BUY_CRYPTO, BTN_SUBSCRIPTION}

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
            [KeyboardButton(text=BTN_PRICES)],
            [KeyboardButton(text=BTN_BUY_CRYPTO), KeyboardButton(text=BTN_SUBSCRIPTION)],
            nav_row(include_prev=False),
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="گزینه مورد نظر یا تبدیل مثل 100 دلار به تومان…",
    )


def _page_bounds(page: int) -> tuple[int, int]:
    page = max(0, min(page, TOTAL_COIN_PAGES - 1))
    return _PAGE_SLICES[page]


def prices_kb(page: int = 0) -> ReplyKeyboardMarkup:
    """Page 1 keeps Overview + Metals + Gainers + 10 coins; Page 2+ removes them and adds 4 extra coins (14 on Page 2)."""
    all_btns = list(service.COIN_BUTTONS)
    page = max(0, min(page, TOTAL_COIN_PAGES - 1))
    start, end = _page_bounds(page)
    chunk = all_btns[start:end]
    rows: list[list[KeyboardButton]] = []
    if page == 0:
        rows.append([KeyboardButton(text=service.BTN_ALL)])
        rows.append([KeyboardButton(text=service.BTN_METALS), KeyboardButton(text=service.BTN_GAINERS)])
    rows.extend([[KeyboardButton(text=t) for t in chunk[i : i + 2]] for i in range(0, len(chunk), 2)])
    nav_page: list[KeyboardButton] = []
    if page > 0:
        nav_page.append(KeyboardButton(text=PAGE_PREV))
    if page < TOTAL_COIN_PAGES - 1:
        nav_page.append(KeyboardButton(text=PAGE_NEXT))
    if nav_page:
        rows.append(nav_page)
    rows.append(nav_row(include_prev=True))
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="انتخاب ارز، جست‌وجوی نماد (BTC) یا تبدیل…",
    )


def quote_inline_kb(symbol: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🔄 بروزرسانی لحظه‌ای", callback_data=f"cr:ref:{symbol}"),
            InlineKeyboardButton(text="📈 نمودار ۷ روزه", callback_data=f"cr:chart:{symbol}"),
        ],
        [
            InlineKeyboardButton(text="💱 تبدیل به تومان/دلار", callback_data=f"cr:conv:{symbol}"),
            InlineKeyboardButton(text="🌐 نمای کلی بازار", callback_data="cr:all"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chart_inline_kb(symbol: str, active_days: int = 7) -> InlineKeyboardMarkup:
    """Neutral inline timeframe selector & quick actions for crypto chart cards."""
    tfs = ((1, "24h"), (7, "۷ روز"), (30, "۳۰ روز"), (365, "همه"))
    tf_row = [
        InlineKeyboardButton(
            text=f"● {lbl}" if d == active_days else lbl,
            callback_data=f"cr:chart:{symbol}:{d}",
        )
        for d, lbl in tfs
    ]
    act_row = [
        InlineKeyboardButton(text="🔄 بروزرسانی", callback_data=f"cr:chart:{symbol}:{active_days}"),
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
            [InlineKeyboardButton(text="🥇 طلا، مس و نقره", callback_data="cr:metals")],
        ]
    )


def metals_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔄 بروزرسانی طلا، مس و نقره", callback_data="cr:metals:force")]]
    )


async def _show_menu(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(CryptoSG.menu)
    await message.answer(
        tool_card(
            emoji("crypto"),
            "ارز دیجیتال و بازار زنده",
            "مشاهده قیمت لحظه‌ای ۳۴ رمزارز برتر با کارت تصویری شیشه‌ای، نمای کلی بازار، طلا، مس و نقره (جهانی و ایران) و پیشرفت و افت.",
            [
                "<b>قیمت لحظه‌ای:</b> ۳۴ رمزارز برتر در ۳ صفحه منظم + جست‌وجوی آزاد هر نماد",
                "<b>نمای کلی بازار:</b> کارت تصویری شیشه‌ای به‌همراه شاخص ترس و طمع، دامیننس و فلزات",
                "<b>طلا، مس و نقره:</b> نرخ زنده بازارهای جهانی و بازار ایران",
            ],
            "همه نرخ‌ها صرفاً زنده و رایگان هستند و مشاوره مالی محسوب نمی‌شوند؛ در صورت قطعی منبع، عدد ساختگی نمایش داده نمی‌شود.",
            "گزینه مورد نظر را انتخاب کنید:",
        ),
        reply_markup=crypto_main_kb(),
        parse_mode="HTML",
    )


async def _show_prices(message: Message, state: FSMContext, page: int = 0) -> None:
    page = max(0, min(page, TOTAL_COIN_PAGES - 1))
    await state.update_data(crypto_page=page)
    await state.set_state(CryptoSG.prices)
    start, end = _page_bounds(page)
    end_n = min(len(service.COINS), end)
    extra = (
        "◈ نمای کلی بازار، طلا، مس و نقره و پیشرفت و افت در همین صفحه قرار دارند."
        if page == 0
        else "◈ این صفحه به‌صورت اختصاصی به لیست رمزارزها اختصاص دارد."
    )
    await message.answer(
        step_card(
            "📊",
            f"قیمت لحظه‌ای (صفحه {page + 1} از {TOTAL_COIN_PAGES})",
            [
                f"◉ نمایش ارزهای {start + 1} تا {end_n} از {len(service.COINS)} رمزارز برتر.",
                "",
                extra,
            ],
            "ارز مورد نظر را انتخاب کنید یا نماد دلخواه را تایپ کنید:",
        ),
        reply_markup=prices_kb(page),
        parse_mode="HTML",
    )


register_back(CryptoSG.menu, core_back)
register_back(CryptoSG.prices, _show_menu)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_menu(message, state)


# ---------- 1. Main Crypto Menu ----------


@router.message(CryptoSG.menu, F.text == BTN_PRICES)
async def pick_prices_menu(message: Message, state: FSMContext) -> None:
    await _show_prices(message, state, page=0)


@router.message(CryptoSG.menu, F.text == BTN_BUY_CRYPTO)
async def pick_buy_crypto(message: Message) -> None:
    await message.answer(
        step_card(
            "🛒",
            "خرید ارز دیجیتال",
            [
                "⏳ این بخش به‌زودی فعال می‌شود.",
                "",
                "◉ فعلاً می‌توانید از «📊 قیمت لحظه‌ای» به‌صورت کاملاً رایگان استفاده کنید.",
            ],
        ),
        reply_markup=crypto_main_kb(),
        parse_mode="HTML",
    )


@router.message(CryptoSG.menu, F.text == BTN_SUBSCRIPTION)
async def pick_subscription(message: Message) -> None:
    await message.answer(
        step_card(
            "⭐",
            "خرید اشتراک",
            [
                "⏳ این بخش به‌زودی فعال می‌شود.",
                "",
                "◉ هم‌اکنون تمام ابزارها و امکانات چنته کاملاً رایگان هستند.",
            ],
        ),
        reply_markup=crypto_main_kb(),
        parse_mode="HTML",
    )


@router.message(CryptoSG.menu, ~F.text.in_(MENU_TEXTS | _MAIN_CRYPTO_BTNS))
async def invalid_crypto_menu(message: Message) -> None:
    raw_txt = (message.text or "").strip()
    if service.parse_conversion_query(raw_txt):
        await _handle_live_conversion(message, raw_txt)
        return
    await message.answer(
        f"{emoji('error')} لطفاً یکی از گزینه‌های منو را انتخاب کنید (یا عبارت تبدیل مثل <code>100 دلار به تومان</code> بفرستید).",
        reply_markup=crypto_main_kb(),
        parse_mode="HTML",
    )


async def _handle_live_conversion(message: Message, query_text: str) -> None:
    status = await message.answer(f"{emoji('wait')} در حال محاسبه تبدیل زنده از منابع بازار…", parse_mode="HTML")
    try:
        res = await service.convert_value(query_text)
        if not res:
            await message.answer(
                f"{emoji('error')} دریافت نرخ زنده برای این تبدیل موقتاً ممکن نشد (هیچ عدد ساختگی نمایش داده نمی‌شود).",
                parse_mode="HTML",
            )
            return
        from utils.bot_ui import glass_box

        await message.answer(
            with_signature(glass_box([service.format_conversion(res)])),
            reply_markup=overview_inline_kb(),
            parse_mode="HTML",
        )
    finally:
        await safe_delete(status)


# ---------- 2. Live Prices (34 Coins + Market Overview + Metals + Gainers) ----------


@router.message(CryptoSG.prices, F.text.in_(_PAGE_BTNS))
async def paginate_coins(message: Message, state: FSMContext) -> None:
    cur = int((await state.get_data()).get("crypto_page", 0))
    nxt = cur + 1 if message.text == PAGE_NEXT else cur - 1
    await _show_prices(message, state, page=nxt)


async def _send_market_overview_with_image(target_msg: Message, uid: int, *, force: bool = False) -> None:
    quotes, snap, mood = await asyncio.gather(
        service.get_market_overview(force=force),
        service.get_metals_and_gold(force=force),
        service.get_market_mood(force=force),
    )
    if not quotes:
        await target_msg.answer(
            f"{emoji('error')}  دریافت قیمت‌های زنده بازار موقتاً ممکن نشد. لحظاتی بعد دوباره تلاش کنید.",
            parse_mode="HTML",
        )
        return

    text_body = with_signature(
        service.format_overview(quotes, dollar_toman=snap.dollar_toman, mood=mood, snap=snap)
    )
    wd = new_workdir(uid)
    try:
        img_path = await asyncio.to_thread(
            chart_renderer.render_market_overview_image,
            quotes,
            snap,
            mood,
            wd / "market_overview.png",
        )
        photo = FSInputFile(str(img_path))
        if len(text_body) <= 1020:
            await target_msg.answer_photo(
                photo, caption=text_body, reply_markup=overview_inline_kb(), parse_mode="HTML",
            )
        else:
            await target_msg.answer_photo(photo)
            await target_msg.answer(text_body, reply_markup=overview_inline_kb(), parse_mode="HTML")
        return
    except Exception as exc:
        log.warning("overview image fallback to text: %s", exc)
    finally:
        cleanup(wd)
    await target_msg.answer(text_body, reply_markup=overview_inline_kb(), parse_mode="HTML")


async def _send_coin_quote_with_image(target_msg: Message, uid: int, q: service.CoinQuote) -> None:
    caption = with_signature(service.format_quote(q))
    kb = quote_inline_kb(q.symbol)
    wd = new_workdir(uid)
    try:
        img_path = await asyncio.to_thread(
            chart_renderer.render_coin_quote_image,
            q,
            wd / f"{q.symbol.lower()}_quote.png",
        )
        await target_msg.answer_photo(
            FSInputFile(str(img_path)),
            caption=caption[:1020],
            reply_markup=kb,
            parse_mode="HTML",
        )
        return
    except Exception as exc:
        log.warning("coin quote image fallback to text: %s", exc)
    finally:
        cleanup(wd)
    await target_msg.answer(caption, reply_markup=kb, parse_mode="HTML")


@router.message(CryptoSG.prices, F.text == service.BTN_ALL)
async def show_overview(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    status = await message.answer(
        f"{emoji('wait')}  در حال دریافت نمای کلی بازار و ساخت تصویر زنده…",
        parse_mode="HTML",
    )
    try:
        await _send_market_overview_with_image(message, uid, force=False)
    finally:
        await safe_delete(status)


@router.message(CryptoSG.prices, F.text == service.BTN_METALS)
async def show_metals(message: Message) -> None:
    status = await message.answer(
        f"{emoji('wait')}  در حال دریافت قیمت زنده طلا، مس و نقره (جهانی و ایران)…",
        parse_mode="HTML",
    )
    try:
        snap = await service.get_metals_and_gold()
        await message.answer(
            with_signature(service.format_metals(snap)),
            reply_markup=metals_inline_kb(),
            parse_mode="HTML",
        )
    finally:
        await safe_delete(status)


@router.message(CryptoSG.prices, F.text == service.BTN_GAINERS)
async def show_gainers(message: Message) -> None:
    status = await message.answer(
        f"{emoji('wait')}  در حال بررسی بهترین‌ها و بدترین‌های ۲۴ ساعته…",
        parse_mode="HTML",
    )
    try:
        quotes = await service.get_market_overview()
        await message.answer(
            with_signature(service.format_gainers(quotes)),
            reply_markup=overview_inline_kb(),
            parse_mode="HTML",
        )
    finally:
        await safe_delete(status)


@router.message(CryptoSG.prices, F.text.in_(set(service.COIN_BUTTONS)))
async def pick_coin(message: Message) -> None:
    symbol = service.COIN_BUTTONS[message.text]
    uid = message.from_user.id if message.from_user else 0
    status = await message.answer(f"{emoji('wait')}  در حال دریافت قیمت لحظه‌ای <b>{symbol}</b>…", parse_mode="HTML")
    try:
        q = await service.get_quote(symbol)
        if not q:
            await message.answer(
                f"{emoji('error')}  دریافت قیمت زنده <b>{symbol}</b> موقتاً ممکن نشد. لحظاتی بعد دوباره امتحان کنید.",
                parse_mode="HTML",
            )
            return
        await _send_coin_quote_with_image(message, uid, q)
    finally:
        await safe_delete(status)


@router.message(CryptoSG.prices, F.text, ~F.text.in_(MENU_TEXTS | _PAGE_BTNS))
async def lookup_custom_symbol(message: Message, state: FSMContext) -> None:
    raw_orig = (message.text or "").strip()
    if service.parse_conversion_query(raw_orig):
        await _handle_live_conversion(message, raw_orig)
        return
    raw = raw_orig.upper().lstrip("$")
    uid = message.from_user.id if message.from_user else 0
    if not raw or len(raw) > 10 or not raw.isalnum():
        page = int((await state.get_data()).get("crypto_page", 0))
        await message.answer(
            f"{emoji('error')} لطفاً یکی از ارزهای کیبورد را انتخاب کنید، نماد معتبر (مثل <code>BTC</code>، <code>SUI</code> یا <code>AAPL</code>) یا عبارت تبدیل (مثل <code>2 BTC به تومان</code>) بفرستید.",
            reply_markup=prices_kb(page),
            parse_mode="HTML",
        )
        return
    status = await message.answer(f"{emoji('wait')}  در حال جست‌وجوی قیمت زنده <b>{html.escape(raw)}</b>…", parse_mode="HTML")
    try:
        if raw in service.STOCKS:
            st = await service.get_stock_quote(raw, force=True)
            if not st:
                await message.answer(f"{emoji('error')}  دریافت قیمت سهام <code>{html.escape(raw)}</code> موقتاً ممکن نشد.", parse_mode="HTML")
                return
            price, chg, src = st
            name_fa, ico = service.STOCKS[raw]
            chg_txt = f"\n📊 تغییر روزانه: <code>{service._fmt_pct(chg)}</code>" if chg is not None else ""
            await message.answer(
                with_signature(
                    f"{ico} <b>{html.escape(name_fa)} ({raw})</b>\n"
                    f"💵 قیمت لحظه‌ای: <b>{service.format_usd(price)}</b>{chg_txt}\n"
                    f"📡 <code>منبع: {html.escape(src)}</code>"
                ),
                reply_markup=quote_inline_kb(raw),
                parse_mode="HTML",
            )
            return
        q = await service.get_quote(raw)
        if not q:
            await message.answer(
                f"{emoji('error')}  دارایی با نماد <code>{html.escape(raw)}</code> پیدا نشد یا منبع موقتاً در دسترس نیست.",
                parse_mode="HTML",
            )
            return
        await _send_coin_quote_with_image(message, uid, q)
    finally:
        await safe_delete(status)


# ---------- 3. Inline Callbacks (Refresh Quote / Overview / Metals / Gainers) ----------


@router.callback_query(F.data.startswith("cr:ref:"))
async def cb_refresh_coin(call: CallbackQuery) -> None:
    symbol = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    await call.answer("در حال بروزرسانی…")
    if symbol in service.STOCKS:
        st = await service.get_stock_quote(symbol, force=True)
        if not st:
            if call.message:
                await call.message.answer(f"{emoji('error')}  بروزرسانی قیمت <b>{html.escape(symbol)}</b> موقتاً ممکن نشد.", parse_mode="HTML")
            return
        price, chg, src = st
        name_fa, ico = service.STOCKS[symbol]
        chg_txt = f"\n📊 تغییر روزانه: <code>{service._fmt_pct(chg)}</code>" if chg is not None else ""
        if call.message:
            await safe_edit_text(
                call.message,
                with_signature(f"{ico} <b>{html.escape(name_fa)} ({symbol})</b>\n💵 قیمت لحظه‌ای: <b>{service.format_usd(price)}</b>{chg_txt}\n📡 <code>منبع: {html.escape(src)}</code>"),
                reply_markup=quote_inline_kb(symbol),
                parse_mode="HTML",
            )
        return
    q = await service.get_quote(symbol, force=True)
    if not q:
        if call.message:
            await call.message.answer(f"{emoji('error')}  بروزرسانی قیمت زنده <b>{html.escape(symbol)}</b> موقتاً ممکن نشد.", parse_mode="HTML")
        return
    if call.message:
        await _send_coin_quote_with_image(call.message, uid, q)


@router.callback_query(F.data.startswith("cr:all"))
async def cb_overview(call: CallbackQuery) -> None:
    force = call.data.endswith(":force")
    uid = call.from_user.id if call.from_user else 0
    await call.answer("در حال دریافت بازار و ساخت تصویر زنده…")
    if call.message:
        await _send_market_overview_with_image(call.message, uid, force=force)


@router.callback_query(F.data == "cr:gainers")
async def cb_gainers(call: CallbackQuery) -> None:
    await call.answer("در حال دریافت پیشرفت و افت…")
    quotes = await service.get_market_overview()
    if call.message:
        await call.message.answer(
            with_signature(service.format_gainers(quotes)),
            reply_markup=overview_inline_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("cr:metals"))
async def cb_metals(call: CallbackQuery) -> None:
    force = call.data.endswith(":force")
    await call.answer("در حال دریافت طلا، مس و نقره…")
    snap = await service.get_metals_and_gold(force=force)
    txt = with_signature(service.format_metals(snap))
    if force and call.message:
        await safe_edit_text(call.message, txt, reply_markup=metals_inline_kb(), parse_mode="HTML")
    elif call.message:
        await call.message.answer(txt, reply_markup=metals_inline_kb(), parse_mode="HTML")


@router.callback_query(F.data.startswith("cr:chart:"))
async def cb_coin_chart(call: CallbackQuery) -> None:
    parts = call.data.split(":", 3)
    symbol = parts[2].upper()
    days = 7
    if len(parts) == 4 and parts[3].isdigit():
        parsed_d = int(parts[3])
        if parsed_d in (1, 7, 30, 365):
            days = parsed_d
    tf_fa = {1: "۲۴ ساعته", 7: "۷ روزه", 30: "۳۰ روزه", 365: "بلندمدت"}.get(days, f"{days} روزه")
    uid = call.from_user.id if call.from_user else 0
    await call.answer(f"در حال ساخت نمودار {tf_fa} {symbol}…")
    if not call.message:
        return
    hist, quote = await asyncio.gather(
        service.fetch_coin_history(symbol, days=days),
        service.get_quote(symbol),
        return_exceptions=True,
    )
    if isinstance(hist, Exception) or not hist:
        await call.message.answer(
            f"{emoji('error')} دریافت تاریخچه واقعی نمودار <b>{html.escape(symbol)}</b> موقتاً ممکن نشد (داده ساختگی تولید نمی‌شود).",
            parse_mode="HTML",
        )
        return
    points, src_name = hist
    q_obj = quote if isinstance(quote, service.CoinQuote) else None
    toman_rate = (q_obj.toman_per_usd if q_obj and q_obj.toman_per_usd else await service.fetch_usdt_toman())
    wd = new_workdir(uid)
    try:
        img_path = await asyncio.to_thread(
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
        )
        pct = ((points[-1] - points[0]) / points[0] * 100.0) if points[0] > 0 else 0.0
        cap = with_signature(
            f"📈 <b>نمودار {tf_fa} {html.escape(symbol)}</b>\n"
            f"💵 قیمت فعلی: <b>{service.format_usd(points[-1])}</b> ({service._fmt_pct(pct)})\n"
            f"↕️ کمینه / بیشینه بازه: <code>{service.format_usd(min(points))}</code> تا <code>{service.format_usd(max(points))}</code>\n"
            f"📡 <code>منبع زنده: {html.escape(src_name)}</code>",
            max_len=1024,
        )
        await call.message.answer_photo(
            FSInputFile(str(img_path)),
            caption=cap,
            reply_markup=chart_inline_kb(symbol, active_days=days),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("crypto %sd chart render failed (%s): %s", days, symbol, exc)
        await call.message.answer(
            f"{emoji('error')} ساخت تصویر نمودار <b>{html.escape(symbol)}</b> موقتاً ناموفق بود.",
            parse_mode="HTML",
        )
    finally:
        cleanup(wd)


@router.callback_query(F.data.startswith("cr:conv:"))
async def cb_coin_convert(call: CallbackQuery) -> None:
    symbol = call.data.split(":", 2)[2].upper()
    await call.answer(f"در حال تبدیل لحظه‌ای ۱ {symbol}…")
    if not call.message:
        return
    label = f"{service.COINS[symbol][0]} ({symbol})" if symbol in service.COINS else symbol
    summary = await service.convert_to_all_summary(1.0, symbol, label)
    if not summary:
        await call.message.answer(
            f"{emoji('error')} دریافت نرخ زنده برای تبدیل <b>{html.escape(symbol)}</b> موقتاً ممکن نشد.",
            parse_mode="HTML",
        )
        return
    from utils.bot_ui import glass_box

    await call.message.answer(
        with_signature(
            glass_box([summary])
            + "\n\n💡 <i>برای تبدیل هر مقدار دلخواه کافی است بنویسید:</i> <code>2 BTC به تومان</code>"
        ),
        reply_markup=quote_inline_kb(symbol),
        parse_mode="HTML",
    )

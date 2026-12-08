"""Interactive UI Prototype for «🎬 فیلم و سریال» (pure in-memory state, zero DB writes, zero scraping).

Strict invariants:
  - Entry ReplyKeyboard has ONLY the 4 requested buttons + nav_row (Back=primary, Home=danger).
  - Every inline button has style=None and callback_data <= 64 UTF-8 bytes.
  - Non-nested <blockquote> glass cards with bidi_safe() isolation.
"""
from __future__ import annotations

import html
import math

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from core.handlers import back as core_back, clear_state, register_back
from core.keyboards import BTN_MOVIES, MENU_TEXTS, nav_row
from modules.movies import service
from utils.bot_ui import bidi_safe, safe_edit_text, step_card, tool_card
from utils.tg_files import with_signature

router = Router(name="movies")
LABEL = BTN_MOVIES

BTN_SEARCH = "🔍 جستجو"
BTN_REQUEST = "➕ درخواست افزودن به آرشیو"
BTN_FOLLOW = "🔔 دنبال کردن"
BTN_WATCHED = "👁️ فیلم و سریال‌هایی که دیدم"
_MOVIE_MENU_BTNS = frozenset({BTN_SEARCH, BTN_REQUEST, BTN_FOLLOW, BTN_WATCHED})

_EPISODES_PER_PAGE = 12
_QUALITIES = ("480p", "720p", "1080p")


class MoviesSG(StatesGroup):
    menu = State()
    search = State()
    request = State()


def movies_menu_kb() -> ReplyKeyboardMarkup:
    """Entry ReplyKeyboard: ONLY the 4 movie/series actions + colored Back/Home."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SEARCH), KeyboardButton(text=BTN_REQUEST)],
            [KeyboardButton(text=BTN_FOLLOW), KeyboardButton(text=BTN_WATCHED)],
            nav_row(include_prev=True),
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="یکی از ۴ بخش فیلم و سریال را انتخاب کنید…",
    )


def _uid_from(obj: Message | CallbackQuery) -> int:
    user = getattr(obj, "from_user", None)
    return int(user.id) if user else 0


# ---------- Inline Keyboard Builders (Strictly Neutral style=None) ----------


def _search_results_kb(items: list[service.TitleItem]) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"🎬 {it.title_fa} ({it.title_en}) · {it.kind}",
                callback_data=f"mv:t:{it.slug}",
            )
        ]
        for it in items
    ]
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _title_detail_kb(item: service.TitleItem, *, following: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if item.is_movie:
        rows.append([InlineKeyboardButton(text="🎬 نسخه کامل فیلم", callback_data=f"mv:e:{item.slug}:0:0")])
    else:
        season_btns = [
            InlineKeyboardButton(text=f"📁 فصل {idx}", callback_data=f"mv:s:{item.slug}:{idx}:1")
            for idx in range(1, len(item.seasons) + 1)
        ]
        for i in range(0, len(season_btns), 2):
            rows.append(season_btns[i : i + 2])

    follow_lbl = "🔕 لغو دنبال کردن" if following else "🔔 دنبال کردن این اثر"
    rows.append(
        [
            InlineKeyboardButton(text="🎬 تریلر", callback_data=f"mv:tr:{item.slug}:0"),
            InlineKeyboardButton(text=follow_lbl, callback_data=f"mv:f:{item.slug}"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _trailer_kb(slug: str, season: int) -> InlineKeyboardMarkup:
    back_cb = f"mv:s:{slug}:{season}:1" if season > 0 else f"mv:t:{slug}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data=back_cb)]]
    )


def _season_episodes_kb(item: service.TitleItem, season: int, page: int) -> InlineKeyboardMarkup:
    total_eps = item.seasons[season - 1]
    total_pages = max(1, math.ceil(total_eps / _EPISODES_PER_PAGE))
    page = max(1, min(page, total_pages))
    start_ep = (page - 1) * _EPISODES_PER_PAGE + 1
    end_ep = min(total_eps, start_ep + _EPISODES_PER_PAGE - 1)

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="🎬 تریلر این فصل", callback_data=f"mv:tr:{item.slug}:{season}")]
    ]
    ep_btns = [
        InlineKeyboardButton(text=f"قسمت {ep}", callback_data=f"mv:e:{item.slug}:{season}:{ep}")
        for ep in range(start_ep, end_ep + 1)
    ]
    for i in range(0, len(ep_btns), 3):
        rows.append(ep_btns[i : i + 3])

    if total_pages > 1:
        pag_row: list[InlineKeyboardButton] = []
        if page > 1:
            pag_row.append(InlineKeyboardButton(text="◀️ صفحه قبل", callback_data=f"mv:s:{item.slug}:{season}:{page - 1}"))
        if page < total_pages:
            pag_row.append(InlineKeyboardButton(text="▶️ صفحه بعد", callback_data=f"mv:s:{item.slug}:{season}:{page + 1}"))
        if pag_row:
            rows.append(pag_row)

    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"mv:t:{item.slug}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _quality_kb(slug: str, season: int, ep: int) -> InlineKeyboardMarkup:
    back_cb = f"mv:s:{slug}:{season}:1" if season > 0 else f"mv:t:{slug}"
    rows = [
        [InlineKeyboardButton(text=f"📺 کیفیت {q}", callback_data=f"mv:q:{slug}:{season}:{ep}:{q}")]
        for q in _QUALITIES
    ]
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _delivery_preview_kb(slug: str, season: int, ep: int) -> InlineKeyboardMarkup:
    back_cb = f"mv:e:{slug}:{season}:{ep}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👁️ فیلم و سریال‌هایی که دیدم", callback_data="mv:wh"),
                InlineKeyboardButton(text="🔙 بازگشت", callback_data=back_cb),
            ]
        ]
    )


def _follow_list_kb(items: list[service.TitleItem]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"🔔 {it.title_fa} ({it.title_en})", callback_data=f"mv:fi:{it.slug}")]
        for it in items
    ]
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _follow_item_kb(slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📂 مشاهده اثر", callback_data=f"mv:t:{slug}")],
            [InlineKeyboardButton(text="🔕 حذف از لیست دنبال کردن", callback_data=f"mv:uf:{slug}")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:fl")],
        ]
    )


def _watch_list_kb(entries: list[service.WatchEntry]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for entry in entries:
        loc = f"فصل {entry.season} قسمت {entry.episode}" if entry.season > 0 else "نسخه کامل"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👁️ {entry.title_fa} · {loc} [{entry.quality}]",
                    callback_data=f"mv:wi:{entry.slug}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _watch_item_kb(entry: service.WatchEntry) -> InlineKeyboardMarkup:
    jump_cb = f"mv:s:{entry.slug}:{entry.season}:1" if entry.season > 0 else f"mv:e:{entry.slug}:0:0"
    jump_lbl = f"▶️ ادامه از فصل {entry.season}" if entry.season > 0 else "▶️ انتخاب کیفیت فیلم"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📂 صفحه اصلی اثر", callback_data=f"mv:t:{entry.slug}"),
                InlineKeyboardButton(text=jump_lbl, callback_data=jump_cb),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:wh")],
        ]
    )


# ---------- Card Renderers ----------


def _entry_card_html() -> str:
    return with_signature(
        tool_card(
            "🎬",
            "جستجو در فیلم، سریال و انیمه",
            "بخش تعاملی پیش‌نمایش برای جستجوی آثار، مرور فصل‌ها و قسمت‌ها، مشاهده تریلر، پیگیری انتشار و تاریخچه تماشا.",
            [
                "<b>جستجو:</b> دسترسی سریع به فیلم‌ها، سریال‌ها و انیمه‌ها با انتخاب فصل، قسمت و کیفیت",
                "<b>درخواست افزودن به آرشیو:</b> ثبت فوری عنوان دلخواه شما",
                "<b>دنبال کردن و آرشیو دیده‌شده‌ها:</b> مدیریت اعلان قسمت‌های جدید و بازگشت سریع به آثار قبلی",
            ],
            "این بخش فعلاً در حالت پیش‌نمایش رابط کاربری قرار دارد (بدون دانلود واقعی یا تغییر پایگاه داده).",
            "یکی از ۴ گزینه زیر را از منو انتخاب کنید:",
        )
    )


def _title_card_html(item: service.TitleItem, *, following: bool) -> str:
    seasons_info = "نسخه سینمایی کامل" if item.is_movie else f"{len(item.seasons)} فصل ({sum(item.seasons)} قسمت)"
    follow_state = "🔔 در لیست دنبال کردن شماست" if following else "○ دنبال نشده"
    return with_signature(
        step_card(
            "🎬",
            f"{html.escape(item.title_fa)} ({html.escape(item.title_en)})",
            [
                f"◈ <b>نوع اثر:</b> {html.escape(item.kind)}  |  <b>سال:</b> <code>{html.escape(item.year)}</code>  |  <b>امتیاز:</b> <code>{html.escape(item.rating)}</code>",
                f"◉ <b>ژانر:</b> {html.escape(item.genres)}",
                f"📁 <b>وضعیت آرشیو:</b> {seasons_info}  |  {follow_state}",
                "",
                f"📝 {html.escape(item.synopsis)}",
            ],
            "فصل، تریلر یا وضعیت دنبال کردن را انتخاب کنید:",
        )
    )


def _follow_list_html(items: list[service.TitleItem]) -> str:
    if not items:
        return with_signature(
            step_card(
                "🔔",
                "دنبال کردن آثار (Follow Tracker)",
                [
                    "◈ با دنبال کردن هر انیمه، سریال یا فیلم در حال انتشار، به محض افزوده شدن قسمت یا نسخه جدید به شما اطلاع‌رسانی می‌شود.",
                    "",
                    "○ در حال حاضر لیستی فعال ندارید؛ از بخش «🔍 جستجو» یک اثر را دنبال کنید.",
                ],
            )
        )
    return with_signature(
        step_card(
            "🔔",
            "دنبال کردن آثار (Follow Tracker)",
            [
                "◈ آثار دنبال‌شده هنگام انتشار قسمت یا نسخه جدید به‌صورت خودکار اطلاع‌رسانی می‌شوند.",
                f"◉ تعداد آثار فعال در لیست شما: <code>{len(items)}</code>",
            ],
            "برای مشاهده وضعیت یا مدیریت اعلان روی هر اثر کلیک کنید:",
        )
    )


def _watch_list_html(entries: list[service.WatchEntry]) -> str:
    if not entries:
        return with_signature(
            step_card(
                "👁️",
                "فیلم و سریال‌هایی که دیدم",
                [
                    "◈ آثاری که نسخه یا کیفیت آن‌ها را از ربات دریافت کنید به‌صورت خودکار اینجا ثبت می‌شوند.",
                    "",
                    "○ هنوز موردی ثبت نشده است؛ از بخش «🔍 جستجو» یک قسمت یا فیلم را باز کنید.",
                ],
            )
        )
    return with_signature(
        step_card(
            "👁️",
            "فیلم و سریال‌هایی که دیدم",
            [
                "◈ مرور سریع فیلم‌ها، سریال‌ها و انیمه‌هایی که قبلاً انتخاب یا دریافت کرده‌اید.",
                f"◉ تعداد موارد ثبت‌شده: <code>{len(entries)}</code>",
            ],
            "برای بازگشت سریع به فصل‌ها یا قسمت‌ها روی هر مورد کلیک کنید:",
        )
    )


# ---------- Entry & Reply Handlers ----------


async def _show_menu(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(MoviesSG.menu)
    await message.answer(_entry_card_html(), reply_markup=movies_menu_kb(), parse_mode="HTML")


register_back(MoviesSG.menu, core_back)
register_back(MoviesSG.search, _show_menu)
register_back(MoviesSG.request, _show_menu)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_menu(message, state)


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_SEARCH)
async def pick_search(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.search)
    await message.answer(
        with_signature(
            step_card(
                "🔍",
                "جستجوی فیلم، سریال و انیمه",
                [
                    "◈ نام فیلم، سریال یا انیمه مورد نظر خود را به فارسی یا انگلیسی بنویسید.",
                    "◉ مثال: <code>اتک آن تایتان</code>، <code>Attack on Titan</code> یا <code>Interstellar</code>",
                ],
                "عنوان مورد نظر را تایپ و ارسال کنید:",
            )
        ),
        reply_markup=movies_menu_kb(),
        parse_mode="HTML",
    )


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_REQUEST)
async def pick_request_archive(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.request)
    await message.answer(
        with_signature(
            step_card(
                "➕",
                "درخواست افزودن به آرشیو",
                [
                    "◈ اگر فیلم، سریال یا انیمه خاصی در آرشیو نبود، نام آن را بنویسید تا در صف بررسی و افزودن ثبت شود.",
                ],
                "نام اثر درخواستی را ارسال کنید:",
            )
        ),
        reply_markup=movies_menu_kb(),
        parse_mode="HTML",
    )


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_FOLLOW)
async def pick_follow_tracker(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.menu)
    items = service.get_followed(_uid_from(message))
    await message.answer(_follow_list_html(items), reply_markup=_follow_list_kb(items), parse_mode="HTML")


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_WATCHED)
async def pick_watch_history(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.menu)
    entries = service.get_watch_history(_uid_from(message))
    await message.answer(_watch_list_html(entries), reply_markup=_watch_list_kb(entries), parse_mode="HTML")


@router.message(MoviesSG.search, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def receive_search_query(message: Message) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer("⚠️ لطفاً نام یک فیلم، سریال یا انیمه را وارد کنید.", parse_mode="HTML")
        return
    hits = service.search_catalog(query)
    await message.answer(
        with_signature(
            step_card(
                "🔎",
                f"نتایج جستجو برای «{html.escape(query[:50])}»",
                [
                    f"◈ <code>{len(hits)}</code> نتیجه تعاملی پیدا شد.",
                    "◉ روی هر عنوان کلیک کنید تا فصل‌ها، تریلر و گزینه‌های کیفیت باز شوند.",
                ],
                "یک عنوان را انتخاب کنید:",
            )
        ),
        reply_markup=_search_results_kb(hits),
        parse_mode="HTML",
    )


@router.message(MoviesSG.request, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def receive_archive_request(message: Message, state: FSMContext) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer("⚠️ لطفاً نام اثر درخواستی را بنویسید.", parse_mode="HTML")
        return
    req = service.add_archive_request(_uid_from(message), query)
    await state.set_state(MoviesSG.menu)
    await message.answer(
        with_signature(
            step_card(
                "✅",
                "ثبت درخواست آرشیو",
                [
                    f"🎬 <b>عنوان:</b> {html.escape(req.query)}",
                    f"🕒 <b>زمان ثبت:</b> {html.escape(req.created_at)}",
                    "",
                    "◉ ✅ درخواست شما ثبت شد و به محض افزوده شدن به آرشیو اطلاع‌رسانی می‌شود.",
                ],
                "می‌توانید درخواست دیگری ثبت کنید یا به منوی بخش برگردید:",
            )
        ),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="➕ ثبت درخواست دیگر", callback_data="mv:req:again"),
                    InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
                ]
            ]
        ),
        parse_mode="HTML",
    )


@router.message(MoviesSG.menu, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def quick_search_from_menu(message: Message) -> None:
    """Allow typing a movie/anime name directly from the Movies menu as a seamless shortcut."""
    await receive_search_query(message)


# ---------- Inline Callbacks (100% Bound, Zero Hollow Callbacks) ----------


@router.callback_query(F.data == "mv:home")
async def cb_movies_home(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(MoviesSG.menu)
    if call.message:
        await safe_edit_text(
            call.message,
            _entry_card_html(),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔔 لیست دنبال کردن", callback_data="mv:fl"), InlineKeyboardButton(text="👁️ دیده‌شده‌ها", callback_data="mv:wh")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "mv:req:again")
async def cb_request_again(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("نام اثر جدید را ارسال کنید.")
    await state.set_state(MoviesSG.request)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "➕",
                    "درخواست جدید افزودن به آرشیو",
                    ["◈ نام فیلم، سریال یا انیمه بعدی را در چت بنویسید."],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:t:"))
async def cb_title_detail(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = service.get_title(slug)
    if not item:
        await call.answer("این عنوان در کاتالوگ پیدا نشد.", show_alert=True)
        return
    await call.answer()
    following = service.is_following(_uid_from(call), slug)
    if call.message:
        await safe_edit_text(
            call.message,
            _title_card_html(item, following=following),
            reply_markup=_title_detail_kb(item, following=following),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:f:"))
async def cb_toggle_follow(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = service.get_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    now_following = service.toggle_follow(_uid_from(call), slug)
    await call.answer("به لیست دنبال کردن اضافه شد 🔔" if now_following else "از لیست دنبال کردن حذف شد 🔕")
    if call.message:
        await safe_edit_text(
            call.message,
            _title_card_html(item, following=now_following),
            reply_markup=_title_detail_kb(item, following=now_following),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:tr:"))
async def cb_trailer_preview(call: CallbackQuery) -> None:
    parts = call.data.split(":", 3)
    slug = parts[2]
    season = int(parts[3]) if len(parts) == 4 and parts[3].isdigit() else 0
    item = service.get_title(slug)
    if not item:
        await call.answer("تریلر در دسترس نیست.", show_alert=True)
        return
    await call.answer("پیش‌نمایش تریلر آماده شد 🎬")
    scope_fa = f"فصل {season}" if season > 0 else "معرفی کلی اثر"
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "🎬",
                    f"تریلر {html.escape(item.title_fa)} — {scope_fa}",
                    [
                        f"◈ <b>عنوان انگلیسی:</b> {bidi_safe(html.escape(item.title_en))}",
                        f"⏱ <b>مدت تریلر:</b> <code>{html.escape(item.trailer_duration)}</code>  |  <b>کیفیت:</b> <code>1080p Preview</code>",
                        "",
                        f"📝 {html.escape(item.trailer_summary)}",
                        "○ حالت پیش‌نمایش: پخش ویدیو در نسخه سرور با فایل واقعی فعال می‌شود.",
                    ],
                )
            ),
            reply_markup=_trailer_kb(slug, season),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:s:"))
async def cb_season_episodes(call: CallbackQuery) -> None:
    parts = call.data.split(":", 4)
    slug = parts[2]
    season = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 1
    page = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 1
    item = service.get_title(slug)
    if not item or season < 1 or season > len(item.seasons):
        await call.answer("فصل مورد نظر پیدا نشد.", show_alert=True)
        return
    await call.answer()
    total_eps = item.seasons[season - 1]
    total_pages = max(1, math.ceil(total_eps / _EPISODES_PER_PAGE))
    page = max(1, min(page, total_pages))
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📁",
                    f"{html.escape(item.title_fa)} — فصل {season}",
                    [
                        f"◈ <b>تعداد قسمت‌های فصل {season}:</b> <code>{total_eps}</code> قسمت",
                        f"📄 <b>صفحه:</b> <code>{page}</code> از <code>{total_pages}</code>",
                    ],
                    "قسمت مورد نظر را انتخاب کنید یا تریلر این فصل را ببینید:",
                )
            ),
            reply_markup=_season_episodes_kb(item, season, page),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:e:"))
async def cb_episode_qualities(call: CallbackQuery) -> None:
    parts = call.data.split(":", 4)
    slug = parts[2]
    season = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
    ep = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0
    item = service.get_title(slug)
    if not item:
        await call.answer("این مورد پیدا نشد.", show_alert=True)
        return
    await call.answer()
    ep_title = "نسخه کامل فیلم" if season == 0 else f"فصل {season}، قسمت {ep}"
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "🎞️",
                    f"{html.escape(item.title_fa)} — {ep_title}",
                    [
                        f"◈ <b>اثر:</b> {bidi_safe(html.escape(item.title_en))}",
                        f"◉ <b>وضعیت زیرنویس:</b> فارسی چسبیده + نسخه اصلی",
                    ],
                    "کیفیت مورد نظر را انتخاب کنید:",
                )
            ),
            reply_markup=_quality_kb(slug, season, ep),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:q:"))
async def cb_quality_delivery_preview(call: CallbackQuery) -> None:
    parts = call.data.split(":", 5)
    if len(parts) < 6:
        await call.answer("پارامتر کیفیت نامعتبر است.", show_alert=True)
        return
    slug = parts[2]
    season = int(parts[3]) if parts[3].isdigit() else 0
    ep = int(parts[4]) if parts[4].isdigit() else 0
    qual = parts[5]
    item = service.get_title(slug)
    if not item or qual not in _QUALITIES:
        await call.answer("کیفیت انتخاب‌شده معتبر نیست.", show_alert=True)
        return
    uid = _uid_from(call)
    service.record_watch(uid, slug, season, ep, qual)
    await call.answer(f"نسخه نمایشی [{qual}] آماده شد ✅")
    loc_fa = "نسخه کامل" if season == 0 else f"فصل {season}، قسمت {ep}"
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📥",
                    f"آماده‌سازی نسخه نمایشی: {html.escape(item.title_fa)} — {loc_fa} [{qual}]",
                    [
                        f"◈ <b>کیفیت انتخابی:</b> <code>{html.escape(qual)}</code>",
                        "◉ ✅ این مورد در لیست «👁️ فیلم و سریال‌هایی که دیدم» ثبت شد.",
                        "○ حالت پیش‌نمایش UI: فایل ویدیویی واقعی در این مرحله روی سرور ارسال می‌شود.",
                    ],
                )
            ),
            reply_markup=_delivery_preview_kb(slug, season, ep),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "mv:fl")
async def cb_follow_list(call: CallbackQuery) -> None:
    await call.answer()
    items = service.get_followed(_uid_from(call))
    if call.message:
        await safe_edit_text(
            call.message,
            _follow_list_html(items),
            reply_markup=_follow_list_kb(items),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:fi:"))
async def cb_follow_item(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = service.get_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "🔔",
                    f"{html.escape(item.title_fa)} ({html.escape(item.title_en)})",
                    [
                        "◈ <b>وضعیت:</b> 🔔 اطلاع‌رسانی قسمت جدید: فعال",
                        f"◉ <b>یادداشت انتشار:</b> {html.escape(item.next_episode_note)}",
                    ],
                    "می‌توانید وارد صفحه اثر شوید یا آن را از لیست حذف کنید:",
                )
            ),
            reply_markup=_follow_item_kb(slug),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:uf:"))
async def cb_unfollow_item(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    service.unfollow(uid, slug)
    await call.answer("از لیست دنبال کردن حذف شد 🔕")
    items = service.get_followed(uid)
    if call.message:
        await safe_edit_text(
            call.message,
            _follow_list_html(items),
            reply_markup=_follow_list_kb(items),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "mv:wh")
async def cb_watch_list(call: CallbackQuery) -> None:
    await call.answer()
    entries = service.get_watch_history(_uid_from(call))
    if call.message:
        await safe_edit_text(
            call.message,
            _watch_list_html(entries),
            reply_markup=_watch_list_kb(entries),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("mv:wi:"))
async def cb_watch_item(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    entries = service.get_watch_history(_uid_from(call))
    entry = next((e for e in entries if e.slug == slug), None)
    if not entry:
        await call.answer("این مورد در تاریخچه شما نیست.", show_alert=True)
        return
    await call.answer()
    loc = "نسخه کامل فیلم" if entry.season == 0 else f"فصل {entry.season}، قسمت {entry.episode}"
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "👁️",
                    f"{html.escape(entry.title_fa)} ({html.escape(entry.title_en)})",
                    [
                        f"◈ <b>آخرین مشاهده:</b> {loc} [<code>{html.escape(entry.quality)}</code>]",
                        f"🕒 <b>زمان ثبت:</b> {html.escape(entry.watched_at)}",
                    ],
                    "برای بازگشت سریع به فصل‌ها یا انتخاب کیفیت ادامه دهید:",
                )
            ),
            reply_markup=_watch_item_kb(entry),
            parse_mode="HTML",
        )

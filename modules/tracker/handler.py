"""Frontend-only Interactive UI Prototype for «🔔 رصدگر هوشمند» (pure in-memory, zero DB writes, zero scraping).

Strict invariants:
  - Entry ReplyKeyboard has ONLY 3 buttons (`➕ افزودن منبع جدید`, `🔍 جستجو در پیام‌ها و منابع`, `⚙️ مدیریت منابع`) + colored Back/Home.
  - Every inline button has style=None and callback_data <= 64 UTF-8 bytes.
  - No tr:lang: or tr:re: callbacks (reserved for translator).
  - CopyTextButton built strictly via utils.bot_ui.safe_copy_btn().
  - Non-nested <blockquote> glass cards with bidi_safe() and CAPTURE_SIGNATURE on every captured post.
"""
from __future__ import annotations

import html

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
from core.keyboards import BTN_TRACKER, MENU_TEXTS, nav_row
from modules.tracker import service
from utils.bot_ui import bidi_safe, safe_copy_btn, safe_edit_text, step_card, tool_card
from utils.tg_files import with_signature

router = Router(name="tracker")
LABEL = BTN_TRACKER

BTN_ADD = "➕ افزودن منبع جدید"
BTN_SEARCH = "🔍 جستجو در پیام‌ها و منابع"
BTN_MANAGE = "⚙️ مدیریت منابع"
_TRACKER_MENU_BTNS = frozenset({BTN_ADD, BTN_SEARCH, BTN_MANAGE})


class TrackerSG(StatesGroup):
    menu = State()
    add_handle = State()
    search_query = State()
    kw_include = State()
    kw_exclude = State()


def tracker_menu_kb() -> ReplyKeyboardMarkup:
    """Entry ReplyKeyboard: ONLY the 3 tracker buttons + colored Back/Home."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ADD)],
            [KeyboardButton(text=BTN_SEARCH), KeyboardButton(text=BTN_MANAGE)],
            nav_row(include_prev=True),
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="یکی از ۳ بخش رصدگر هوشمند را انتخاب کنید…",
    )


def _uid_from(obj: Message | CallbackQuery) -> int:
    user = getattr(obj, "from_user", None)
    return int(user.id) if user else 0


# ---------- Inline Keyboard Builders (Strictly Neutral style=None) ----------


def _add_hub_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 ثبت لینک یا آیدی دلخواه", callback_data="tr:add:custom")],
            [InlineKeyboardButton(text="📦 منابع آماده (پیشنهادی)", callback_data="tr:add:curated")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:home")],
        ]
    )


def _platforms_kb() -> InlineKeyboardMarkup:
    items = [(k, ico, lbl) for k, (ico, lbl, _) in service.PLATFORMS.items()]
    rows = [
        [InlineKeyboardButton(text=f"{ico} {lbl}", callback_data=f"tr:plat:{k}") for k, ico, lbl in items[i : i + 2]]
        for i in range(0, len(items), 2)
    ]
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:add:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _curated_categories_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=cat_lbl, callback_data=f"tr:cat:{cat_key}")]
        for cat_key, (cat_lbl, _) in service.CURATED_SOURCES.items()
    ]
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:add:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _curated_items_kb(cat_key: str) -> InlineKeyboardMarkup:
    cat = service.CURATED_SOURCES.get(cat_key)
    rows: list[list[InlineKeyboardButton]] = []
    if cat:
        for idx, (plat, name, handle, _) in enumerate(cat[1]):
            ico = service.PLATFORMS.get(plat, ("🌐", "", False))[0]
            rows.append([InlineKeyboardButton(text=f"{ico} {name} ({handle})", callback_data=f"tr:cur:{cat_key}:{idx}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:add:curated")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _added_source_kb(src_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎯 تنظیم فیلتر کلمات", callback_data=f"tr:kw:{src_id}"),
                InlineKeyboardButton(text="📡 شبیه‌سازی دریافت پیام جدید", callback_data=f"tr:sim:{src_id}"),
            ],
            [
                InlineKeyboardButton(text="⚙️ مدیریت منابع", callback_data="tr:mgr"),
                InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:home"),
            ],
        ]
    )


def _search_chips_kb() -> InlineKeyboardMarkup:
    chips = [
        InlineKeyboardButton(text=f"🔎 {kw}", callback_data=f"tr:q:{idx}")
        for idx, kw in enumerate(service.QUICK_SEARCH_CHIPS)
    ]
    rows = [chips[i : i + 2] for i in range(0, len(chips), 2)]
    rows.append([InlineKeyboardButton(text="📡 مرور همه پیام‌های شکارشده", callback_data="tr:feed")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_results_kb(sources: list[service.TrackedSource], messages: list[service.CapturedMessage]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for msg in messages[:6]:
        ico = service.PLATFORMS.get(msg.platform, ("🌐", "", False))[0]
        rows.append([InlineKeyboardButton(text=f"{ico} {msg.title}", callback_data=f"tr:msg:{msg.id}")])
    for src in sources[:4]:
        ico = service.PLATFORMS.get(src.platform, ("🌐", "", False))[0]
        st_ico = "🟢" if src.active else "⏸️"
        rows.append([InlineKeyboardButton(text=f"⚙️ {st_ico} {ico} {src.name}", callback_data=f"tr:src:{src.id}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _captured_msg_kb(msg: service.CapturedMessage) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if msg.has_media:
        rows.append([InlineKeyboardButton(text="📥 دانلود فایل/ویدیو با چنته", callback_data=f"tr:dl:{msg.id}")])
    rows.append(
        [
            InlineKeyboardButton(text="📤 اشتراک‌گذاری تمیز", callback_data=f"tr:share:{msg.id}"),
            InlineKeyboardButton(text="🔗 مشاهده در منبع", url=msg.post_url),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="📡 همه پیام‌ها", callback_data="tr:feed"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _manage_list_kb(sources: list[service.TrackedSource]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for src in sources:
        ico = service.PLATFORMS.get(src.platform, ("🌐", "", False))[0]
        badge = "🟢 فعال" if src.active else "⏸️ متوقف‌شده"
        rows.append([InlineKeyboardButton(text=f"{badge} · {ico} {src.name}", callback_data=f"tr:src:{src.id}")])
    rows.append([InlineKeyboardButton(text="➕ افزودن منبع جدید", callback_data="tr:add:menu")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _source_control_kb(src: service.TrackedSource) -> InlineKeyboardMarkup:
    tog_lbl = "⏸️ توقف موقت" if src.active else "▶️ فعال‌سازی مجدد"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=tog_lbl, callback_data=f"tr:tog:{src.id}"),
                InlineKeyboardButton(text="🎯 فیلتر کلمات کلیدی", callback_data=f"tr:kw:{src.id}"),
            ],
            [
                InlineKeyboardButton(text="📡 تست دریافت پیام از این منبع", callback_data=f"tr:sim:{src.id}"),
                InlineKeyboardButton(text="🗑️ حذف منبع", callback_data=f"tr:del:{src.id}"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:mgr")],
        ]
    )


def _keyword_menu_kb(src_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ شکار فقط با کلمه خاص", callback_data=f"tr:kwinc:{src_id}")],
            [InlineKeyboardButton(text="🚫 حذف پست‌های حاوی کلمه", callback_data=f"tr:kwexc:{src_id}")],
            [InlineKeyboardButton(text="🧹 پاک کردن فیلترها", callback_data=f"tr:kwclr:{src_id}")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"tr:src:{src_id}")],
        ]
    )


# ---------- Card Renderers ----------


def _entry_card_html() -> str:
    return with_signature(
        tool_card(
            "🔔",
            "رصدگر هوشمند چنته",
            "بخش پیش‌نمایش تعاملی برای رصد کانال‌ها، صفحات اجتماعی و سایت‌ها، فیلتر کلمات کلیدی و دریافت پیام‌های تمیز بدون تبلیغ.",
            [
                "<b>افزودن منبع جدید:</b> ثبت آیدی/لینک در ۷ پلتفرم یا انتخاب سریع از منابع آماده",
                "<b>جستجو در پیام‌ها و منابع:</b> یافتن فوری خبرها، تخفیف‌ها و منابع ثبت‌شده",
                "<b>مدیریت و فیلتر هوشمند:</b> توقف/فعال‌سازی، فیلتر کلمات، دانلود و اشتراک‌گذاری تمیز",
            ],
            "این بخش به‌صورت پیش‌نمایش رابط کاربری (Frontend-Only) و با داده‌های نمونه اجرا می‌شود.",
            "یکی از ۳ گزینه زیر را انتخاب کنید:",
        )
    )


def _captured_msg_html(msg: service.CapturedMessage) -> str:
    ico, plat_lbl, _ = service.PLATFORMS.get(msg.platform, ("🌐", "وب", False))
    return with_signature(
        step_card(
            ico,
            msg.title,
            [
                f"📌 <b>منبع:</b> {html.escape(msg.source_name)} ({plat_lbl})  |  🕒 <code>{html.escape(msg.captured_at)}</code>",
                "",
                f"📝 {html.escape(msg.clean_body)}",
                "",
                bidi_safe(service.CAPTURE_SIGNATURE),
            ],
            "اقدام مورد نظر روی این پیام را انتخاب کنید:",
        )
    )


def _source_control_html(src: service.TrackedSource) -> str:
    ico, plat_lbl, _ = service.PLATFORMS.get(src.platform, ("🌐", "وب", False))
    status = "🟢 فعال" if src.active else "⏸️ متوقف‌شده"
    inc = "، ".join(src.include_keywords) if src.include_keywords else "همه پست‌ها"
    exc = "، ".join(src.exclude_keywords) if src.exclude_keywords else "ندارد"
    return with_signature(
        step_card(
            ico,
            f"پنل کنترل منبع: {html.escape(src.name)}",
            [
                f"◈ <b>پلتفرم:</b> {plat_lbl}  |  <b>وضعیت:</b> {status}",
                f"🔗 <b>نشانی/آیدی:</b> <code>{html.escape(src.handle_or_url)}</code>",
                f"✅ <b>فیلتر شکار:</b> {html.escape(inc)}",
                f"🚫 <b>کلمات حذفی:</b> {html.escape(exc)}",
                f"📊 <b>تعداد پیام شکارشده:</b> <code>{src.captured_count}</code>",
            ],
            "تنظیمات این منبع را مدیریت کنید:",
        )
    )


def _manage_list_html(sources: list[service.TrackedSource]) -> str:
    if not sources:
        return with_signature(
            step_card(
                "⚙️",
                "مدیریت منابع رصد",
                ["○ هنوز منبعی در لیست شما ثبت نشده است؛ از «➕ افزودن منبع جدید» شروع کنید."],
            )
        )
    active_cnt = sum(1 for s in sources if s.active)
    return with_signature(
        step_card(
            "⚙️",
            "مدیریت منابع رصد",
            [
                f"◈ <b>تعداد کل منابع:</b> <code>{len(sources)}</code>  |  <b>فعال:</b> <code>{active_cnt}</code>",
                "◉ روی هر منبع کلیک کنید تا توقف/فعال‌سازی، فیلتر کلمات یا تست دریافت پیام باز شود.",
            ],
            "یک منبع را انتخاب کنید:",
        )
    )


# ---------- Entry & Reply Handlers ----------


async def _show_menu(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(TrackerSG.menu)
    await message.answer(_entry_card_html(), reply_markup=tracker_menu_kb(), parse_mode="HTML")


register_back(TrackerSG.menu, core_back)
for _st in (TrackerSG.add_handle, TrackerSG.search_query, TrackerSG.kw_include, TrackerSG.kw_exclude):
    register_back(_st, _show_menu)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_menu(message, state)


@router.message(StateFilter(*TrackerSG.__all_states__), F.text == BTN_ADD)
async def pick_add_source(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.menu)
    await message.answer(
        with_signature(
            step_card(
                "➕",
                "افزودن منبع جدید به رصدگر",
                [
                    "◈ می‌توانید لینک/آیدی دلخواه خودتان را ثبت کنید یا از منابع آماده پیشنهادی انتخاب کنید.",
                ],
                "روش افزودن منبع را انتخاب کنید:",
            )
        ),
        reply_markup=_add_hub_kb(),
        parse_mode="HTML",
    )


@router.message(StateFilter(*TrackerSG.__all_states__), F.text == BTN_SEARCH)
async def pick_search(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.search_query)
    await message.answer(
        with_signature(
            step_card(
                "🔍",
                "جستجو در پیام‌ها و منابع",
                [
                    "◈ کلمه کلیدی مورد نظر (مثل <code>تخفیف</code>، <code>بیت‌کوین</code> یا نام منبع) را بنویسید یا از گزینه‌های سریع زیر استفاده کنید.",
                ],
                "عبارت جستجو را ارسال کنید یا روی یک برچسب بزنید:",
            )
        ),
        reply_markup=_search_chips_kb(),
        parse_mode="HTML",
    )


@router.message(StateFilter(*TrackerSG.__all_states__), F.text == BTN_MANAGE)
async def pick_manage(message: Message, state: FSMContext) -> None:
    await state.set_state(TrackerSG.menu)
    sources = service.list_sources(_uid_from(message))
    await message.answer(_manage_list_html(sources), reply_markup=_manage_list_kb(sources), parse_mode="HTML")


# ---------- FSM Text Input Handlers ----------


@router.message(TrackerSG.add_handle, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_custom_handle(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if len(raw) < 2:
        await message.answer("⚠️ لطفاً آیدی یا لینک معتبر وارد کنید.", parse_mode="HTML")
        return
    data = await state.get_data()
    plat = str(data.get("tr_platform") or "telegram")
    src = service.add_source(_uid_from(message), plat, raw)
    await state.set_state(TrackerSG.menu)
    ico, plat_lbl, _ = service.PLATFORMS.get(src.platform, ("🌐", "وب", False))
    await message.answer(
        with_signature(
            step_card(
                "✅",
                "منبع جدید به لیست رصد اضافه شد",
                [
                    f"{ico} <b>پلتفرم:</b> {plat_lbl}  |  <b>وضعیت:</b> 🟢 فعال",
                    f"🏷️ <b>نام:</b> {html.escape(src.name)}",
                    f"🔗 <b>نشانی:</b> <code>{html.escape(src.handle_or_url)}</code>",
                    "",
                    "◉ می‌توانید همین الان فیلتر کلمات کلیدی را تنظیم کنید یا دریافت یک پیام نمونه را شبیه‌سازی کنید.",
                ],
            )
        ),
        reply_markup=_added_source_kb(src.id),
        parse_mode="HTML",
    )


async def _reply_search_results(target: Message, uid: int, query: str, *, edit: bool = False) -> None:
    sources, msgs = service.search_all(uid, query)
    card = with_signature(
        step_card(
            "🔎",
            f"نتایج جستجو برای «{html.escape(query[:40])}»",
            [
                f"◈ <b>پیام‌های شکارشده مطابق:</b> <code>{len(msgs)}</code>",
                f"◉ <b>منابع مطابق:</b> <code>{len(sources)}</code>",
            ],
            "روی هر پیام یا منبع بزنید تا باز شود:" if (msgs or sources) else "موردی پیدا نشد؛ عبارت دیگری امتحان کنید:",
        )
    )
    kb = _search_results_kb(sources, msgs)
    if edit:
        await safe_edit_text(target, card, reply_markup=kb, parse_mode="HTML")
    else:
        await target.answer(card, reply_markup=kb, parse_mode="HTML")


@router.message(TrackerSG.search_query, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_search_query(message: Message, state: FSMContext) -> None:
    query = (message.text or "").strip()
    await state.set_state(TrackerSG.menu)
    await _reply_search_results(message, _uid_from(message), query, edit=False)


@router.message(TrackerSG.kw_include, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_include_kw(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    src_id = str(data.get("tr_src_id") or "")
    src = service.set_include_keywords(_uid_from(message), src_id, message.text or "")
    await state.set_state(TrackerSG.menu)
    if not src:
        await message.answer("⚠️ منبع مورد نظر پیدا نشد.", parse_mode="HTML")
        return
    await message.answer(_source_control_html(src), reply_markup=_source_control_kb(src), parse_mode="HTML")


@router.message(TrackerSG.kw_exclude, F.text, ~F.text.in_(MENU_TEXTS | _TRACKER_MENU_BTNS))
async def receive_exclude_kw(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    src_id = str(data.get("tr_src_id") or "")
    src = service.set_exclude_keywords(_uid_from(message), src_id, message.text or "")
    await state.set_state(TrackerSG.menu)
    if not src:
        await message.answer("⚠️ منبع مورد نظر پیدا نشد.", parse_mode="HTML")
        return
    await message.answer(_source_control_html(src), reply_markup=_source_control_kb(src), parse_mode="HTML")


# ---------- Inline Callbacks (100% Bound, Zero Hollow Callbacks) ----------


@router.callback_query(F.data == "tr:home")
async def cb_tracker_home(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(TrackerSG.menu)
    if call.message:
        await safe_edit_text(
            call.message,
            _entry_card_html(),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="➕ افزودن منبع", callback_data="tr:add:menu"),
                        InlineKeyboardButton(text="📡 پیام‌های شکارشده", callback_data="tr:feed"),
                    ],
                    [InlineKeyboardButton(text="⚙️ مدیریت منابع", callback_data="tr:mgr")],
                ]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "tr:add:menu")
async def cb_add_menu(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(TrackerSG.menu)
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "➕",
                    "افزودن منبع جدید به رصدگر",
                    ["◈ می‌توانید لینک/آیدی دلخواه ثبت کنید یا از دسته‌بندی منابع آماده بردارید."],
                    "روش افزودن را انتخاب کنید:",
                )
            ),
            reply_markup=_add_hub_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "tr:add:custom")
async def cb_add_custom(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "🔗",
                    "انتخاب پلتفرم منبع",
                    ["◈ پلتفرم مورد نظر را از بین شبکه‌های اجتماعی، تلگرام یا وب انتخاب کنید:"],
                )
            ),
            reply_markup=_platforms_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:plat:"))
async def cb_pick_platform(call: CallbackQuery, state: FSMContext) -> None:
    plat = call.data.split(":", 2)[2]
    info = service.PLATFORMS.get(plat)
    if not info:
        await call.answer("پلتفرم نامعتبر است.", show_alert=True)
        return
    ico, lbl, _ = info
    await state.update_data(tr_platform=plat)
    await state.set_state(TrackerSG.add_handle)
    await call.answer(f"پلتفرم {lbl} انتخاب شد")
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    ico,
                    f"ثبت منبع در {lbl}",
                    [
                        "◈ آیدی (مثل <code>@example</code>) یا لینک کامل صفحه/کانال را در چت بنویسید.",
                    ],
                    "لینک یا آیدی را ارسال کنید:",
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="tr:add:custom")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "tr:add:curated")
async def cb_add_curated(call: CallbackQuery) -> None:
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📦",
                    "منابع آماده پیشنهادی",
                    ["◈ یک دسته‌بندی موضوعی را انتخاب کنید تا با یک کلیک به لیست رصد اضافه شود:"],
                )
            ),
            reply_markup=_curated_categories_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:cat:"))
async def cb_curated_category(call: CallbackQuery) -> None:
    cat_key = call.data.split(":", 2)[2]
    cat = service.CURATED_SOURCES.get(cat_key)
    if not cat:
        await call.answer("دسته پیدا نشد.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📦",
                    cat[0],
                    ["◈ روی هر منبع بزنید تا بلافاصله به لیست رصد شما اضافه شود:"],
                )
            ),
            reply_markup=_curated_items_kb(cat_key),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:cur:"))
async def cb_curated_add_item(call: CallbackQuery) -> None:
    parts = call.data.split(":", 3)
    if len(parts) < 4 or not parts[3].isdigit():
        await call.answer("منبع نامعتبر است.", show_alert=True)
        return
    res = service.add_curated_source(_uid_from(call), parts[2], int(parts[3]))
    if not res:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    src, added = res
    await call.answer("✅ به لیست رصد اضافه شد" if added else "قبلاً در لیست شما بوده است")
    if call.message:
        ico = service.PLATFORMS.get(src.platform, ("🌐", "", False))[0]
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "✅",
                    "منبع آماده به لیست رصد اضافه شد",
                    [
                        f"{ico} <b>نام:</b> {html.escape(src.name)}",
                        f"🔗 <b>آیدی:</b> <code>{html.escape(src.handle_or_url)}</code>",
                    ],
                )
            ),
            reply_markup=_added_source_kb(src.id),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "tr:mgr")
async def cb_manage_list(call: CallbackQuery) -> None:
    await call.answer()
    sources = service.list_sources(_uid_from(call))
    if call.message:
        await safe_edit_text(
            call.message,
            _manage_list_html(sources),
            reply_markup=_manage_list_kb(sources),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:src:"))
async def cb_source_panel(call: CallbackQuery) -> None:
    src_id = call.data.split(":", 2)[2]
    src = service.get_source(_uid_from(call), src_id)
    if not src:
        await call.answer("این منبع حذف شده یا پیدا نشد.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            _source_control_html(src),
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:tog:"))
async def cb_toggle_source(call: CallbackQuery) -> None:
    src_id = call.data.split(":", 2)[2]
    src = service.toggle_source(_uid_from(call), src_id)
    if not src:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer("فعال شد 🟢" if src.active else "متوقف شد ⏸️")
    if call.message:
        await safe_edit_text(
            call.message,
            _source_control_html(src),
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:kw:"))
async def cb_keyword_menu(call: CallbackQuery) -> None:
    src_id = call.data.split(":", 2)[2]
    src = service.get_source(_uid_from(call), src_id)
    if not src:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer()
    inc = "، ".join(src.include_keywords) if src.include_keywords else "همه پست‌ها"
    exc = "، ".join(src.exclude_keywords) if src.exclude_keywords else "ندارد"
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "🎯",
                    f"فیلتر کلمات کلیدی: {html.escape(src.name)}",
                    [
                        f"✅ <b>فقط شکار با کلمات:</b> {html.escape(inc)}",
                        f"🚫 <b>حذف پست‌های حاوی:</b> {html.escape(exc)}",
                    ],
                    "نوع فیلتر مورد نظر را انتخاب کنید:",
                )
            ),
            reply_markup=_keyword_menu_kb(src.id),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:kwinc:"))
async def cb_kw_include_prompt(call: CallbackQuery, state: FSMContext) -> None:
    src_id = call.data.split(":", 2)[2]
    await state.update_data(tr_src_id=src_id)
    await state.set_state(TrackerSG.kw_include)
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "✅",
                    "تنظیم کلمات کلیدی ضروری (Include)",
                    ["◈ کلماتی که فقط در صورت وجود آن‌ها پیام شکار شود را با ویرگول بنویسید (مثال: <code>تخفیف، قسمت جدید</code>)."],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"tr:kw:{src_id}")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:kwexc:"))
async def cb_kw_exclude_prompt(call: CallbackQuery, state: FSMContext) -> None:
    src_id = call.data.split(":", 2)[2]
    await state.update_data(tr_src_id=src_id)
    await state.set_state(TrackerSG.kw_exclude)
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "🚫",
                    "تنظیم کلمات حذفی (Exclude)",
                    ["◈ کلماتی که پست‌های حاوی آن‌ها باید نادیده گرفته شوند را بنویسید (مثال: <code>تبلیغات، رزرو</code>)."],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"tr:kw:{src_id}")]]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:kwclr:"))
async def cb_kw_clear(call: CallbackQuery) -> None:
    src_id = call.data.split(":", 2)[2]
    src = service.clear_keywords(_uid_from(call), src_id)
    if not src:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer("همه فیلترها پاک شدند 🧹")
    if call.message:
        await safe_edit_text(
            call.message,
            _source_control_html(src),
            reply_markup=_source_control_kb(src),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:del:"))
async def cb_delete_source(call: CallbackQuery) -> None:
    src_id = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    service.delete_source(uid, src_id)
    await call.answer("منبع حذف شد 🗑️")
    sources = service.list_sources(uid)
    if call.message:
        await safe_edit_text(
            call.message,
            _manage_list_html(sources),
            reply_markup=_manage_list_kb(sources),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:sim:"))
async def cb_simulate_capture(call: CallbackQuery) -> None:
    src_id = call.data.split(":", 2)[2]
    msg = service.simulate_capture(_uid_from(call), src_id)
    if not msg:
        await call.answer("منبع پیدا نشد.", show_alert=True)
        return
    await call.answer("پیام جدید شکار شد 📡")
    if call.message:
        await safe_edit_text(
            call.message,
            _captured_msg_html(msg),
            reply_markup=_captured_msg_kb(msg),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "tr:feed")
async def cb_feed_list(call: CallbackQuery) -> None:
    await call.answer()
    msgs = service.list_messages(_uid_from(call))
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📡",
                    "پیام‌های شکارشده اخیر",
                    [f"◈ <code>{len(msgs)}</code> پیام تمیز و بدون تبلیغ آماده مشاهده است."],
                    "روی هر پیام بزنید تا کارت کامل و دکمه‌های دانلود/اشتراک باز شود:",
                )
            ),
            reply_markup=_search_results_kb([], msgs),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:q:"))
async def cb_quick_search_chip(call: CallbackQuery, state: FSMContext) -> None:
    idx_str = call.data.split(":", 2)[2]
    if not idx_str.isdigit() or int(idx_str) >= len(service.QUICK_SEARCH_CHIPS):
        await call.answer()
        return
    query = service.QUICK_SEARCH_CHIPS[int(idx_str)]
    await call.answer(f"جستجوی «{query}»…")
    await state.set_state(TrackerSG.menu)
    if call.message:
        await _reply_search_results(call.message, _uid_from(call), query, edit=True)


@router.callback_query(F.data.startswith("tr:msg:"))
async def cb_view_message(call: CallbackQuery) -> None:
    msg_id = call.data.split(":", 2)[2]
    msg = service.get_message(_uid_from(call), msg_id)
    if not msg:
        await call.answer("پیام پیدا نشد.", show_alert=True)
        return
    await call.answer()
    if call.message:
        await safe_edit_text(
            call.message,
            _captured_msg_html(msg),
            reply_markup=_captured_msg_kb(msg),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:dl:"))
async def cb_download_handoff(call: CallbackQuery) -> None:
    msg_id = call.data.split(":", 2)[2]
    msg = service.get_message(_uid_from(call), msg_id)
    if not msg:
        await call.answer("پیام پیدا نشد.", show_alert=True)
        return
    await call.answer("آماده انتقال به دانلودر چنته 📥")
    ico, plat_lbl, _ = service.PLATFORMS.get(msg.platform, ("🌐", "وب", False))
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📥",
                    "پیش‌نمایش دانلود با دانلودر چنته",
                    [
                        f"{ico} <b>پلتفرم:</b> {plat_lbl}  |  <b>منبع:</b> {html.escape(msg.source_name)}",
                        f"🔗 <b>لینک پست:</b> <code>{html.escape(msg.post_url)}</code>",
                        "",
                        "◉ در حالت پیش‌نمایش UI، لینک مستقیماً برای دریافت ویدیو/فایل به بخش «⬇️ دانلودر» متصل می‌شود.",
                    ],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="⬇️ باز کردن بخش دانلودر", callback_data="ctx:goto:downloader"),
                        InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"tr:msg:{msg.id}"),
                    ]
                ]
            ),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("tr:share:"))
async def cb_clean_share(call: CallbackQuery) -> None:
    msg_id = call.data.split(":", 2)[2]
    msg = service.get_message(_uid_from(call), msg_id)
    if not msg:
        await call.answer("پیام پیدا نشد.", show_alert=True)
        return
    await call.answer("متن تمیز آماده اشتراک‌گذاری شد 📤")
    clean_txt = service.format_clean_share_text(msg)
    rows: list[list[InlineKeyboardButton]] = []
    cbtn = safe_copy_btn("📋 کپی متن تمیز", clean_txt)
    if cbtn:
        rows.append([cbtn])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"tr:msg:{msg.id}")])
    if call.message:
        await safe_edit_text(
            call.message,
            with_signature(
                step_card(
                    "📤",
                    "اشتراک‌گذاری تمیز (بدون تبلیغات منبع)",
                    [
                        f"<code>{html.escape(clean_txt)}</code>",
                    ],
                    "متن بالا را با یک کلیک کپی یا فوروارد کنید:",
                )
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode="HTML",
        )

"""Official Trailers & Metadata Hub for «🎬 فیلم و سریال».

Strict invariants:
  - Zero pirated/download providers and zero censorship version gate.
  - ReplyKeyboard only holds Back/Home; all actions live inline with style=None and callback_data <= 64 UTF-8 bytes.
  - Non-nested <blockquote> glass cards with bidi_safe() isolation.
  - All user state (catalog cache, votes, watched checkmarks, follows, now-watching, requests) persisted in SQLite WAL.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import math
from contextvars import ContextVar
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup

from core.config import settings
from core.handlers import clear_state, register_back
from core.keyboards import BTN_MOVIES, MENU_TEXTS, grid
from database import db
from modules.movies import catalog, runtime, service, trailers
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    safe_edit_text,
    step_card,
    ui_preview_notice_html,
)
from utils.job_queue import Job, cache_sent, run_job
from utils.queue_manager import PreviewModeIdle
from utils.tg_files import send_path, with_signature

log = logging.getLogger("chanteh.movies")

router = Router(name="movies")
LABEL = BTN_MOVIES

BTN_SEARCH = "🔍 جستجو"
BTN_REQUEST = "➕ درخواست افزودن به آرشیو"
BTN_FOLLOW = "🔔 دنبال کردن"
BTN_WATCHED = "👁️ فیلم و سریال‌هایی که دیدم"
BTN_WATCHING = "📺 در حال تماشا"
_MOVIE_MENU_BTNS = frozenset({BTN_SEARCH, BTN_REQUEST, BTN_FOLLOW, BTN_WATCHED, BTN_WATCHING})

_EPISODES_PER_PAGE = 12
_TRENDING_PER_PAGE = 8
_EXPIRED = "این انتخاب دیگر معتبر نیست. صفحهٔ اثر را دوباره باز کنید."
_ACTIVE_VIEWS: dict[tuple[int, int], tuple[str, object]] = {}
_VIEW: ContextVar[tuple | None] = ContextVar("movies_view", default=None)
_SUGGESTION_CACHE: dict[str, str] = {}

_GENRE_BTN_LABELS: dict[str, str] = {
    "action": "💥 اکشن",
    "drama": "🎭 درام",
    "scifi": "🚀 علمی‌تخیلی",
    "comedy": "😂 کمدی",
    "crime": "🕵️ جنایی",
    "thriller": "⚡ هیجان‌انگیز",
    "horror": "👻 ترسناک",
    "fantasy": "🐉 فانتزی",
    "romance": "❤️ عاشقانه",
    "animation": "🎨 انیمیشن",
}
_KIND_CODE_MAP: dict[str, tuple[str | None, str]] = {
    "all": (None, "همه"),
    "m": ("فیلم", "فیلم"),
    "s": ("سریال", "سریال"),
    "a": ("انیمه", "انیمه"),
}
_RATINGS = {str(n): f"{service.to_fa_digits(n)} به بالا" for n in range(5, 10)}
_ANIME = {"short": "۱ تا ۱۲ قسمت", "medium": "۱۳ تا ۲۶ قسمت", "long": "۲۷ قسمت یا بیشتر", "multi": "چندفصلی"}
_RUNTIME = {"short": "تا ۳۰ دقیقه", "medium": "۳۱ تا ۶۰ دقیقه", "long": "بیش از ۶۰ دقیقه"}
_STATUS = {"ongoing": "در حال پخش", "finished": "پایان‌یافته"}
_CHOICE_PANELS = {
    "ratings": ("r", "min_rating", _RATINGS),
    "anime": ("a", "anime_attr", _ANIME),
    "runtime": ("runtime", "runtime", _RUNTIME),
    "status": ("status", "status", _STATUS),
}


@router.callback_query.middleware()
async def _latest_view(handler, event: CallbackQuery, data: dict):
    msg = event.message
    key = (getattr(getattr(msg, "chat", None), "id", None), getattr(msg, "message_id", None))
    if not all(isinstance(n, int) for n in key) or (event.data or "").startswith("mv:rq:"):
        return await handler(event, data)
    marker = (event.data, object())
    if key in _ACTIVE_VIEWS and _ACTIVE_VIEWS[key][0] == event.data:
        await event.answer("این درخواست در حال انجام است.")
        return
    _ACTIVE_VIEWS[key] = marker
    token = _VIEW.set((key, marker))
    try:
        return await handler(event, data)
    finally:
        if _ACTIVE_VIEWS.get(key) is marker:
            _ACTIVE_VIEWS.pop(key)
        _VIEW.reset(token)


def _current_view() -> bool:
    view = _VIEW.get()
    return view is None or _ACTIVE_VIEWS.get(view[0]) is view[1]


class MoviesSG(StatesGroup):
    menu = State()
    search = State()
    filter_title = State()
    request = State()


def movies_menu_kb() -> ReplyKeyboardMarkup:
    return grid([], placeholder="نام فیلم، سریال یا انیمه را بنویسید…")


def _uid_from(obj: Message | CallbackQuery) -> int:
    user = getattr(obj, "from_user", None)
    return int(user.id) if user else 0


def _display_title(title_fa: str, title_en: str) -> str:
    fa = (title_fa or "").strip()
    en = (title_en or "").strip()
    if not en or en.lower() == fa.lower():
        return fa or en or "بدون عنوان"
    if not fa:
        return en
    return f"{fa} ({en})"


def _short_plot(plot: str, max_len: int) -> str:
    clean = " ".join((plot or "").split())
    if len(clean) <= max_len:
        return clean
    cut = clean[: max_len - 1].rsplit(" ", 1)[0].rstrip("،.؛: ")
    return (cut or clean[: max_len - 1]) + "…"


def _episode_back(slug: str, season: int, episode: int) -> str:
    if not season:
        return f"mv:t:{slug}"
    page = (episode - 1) // _EPISODES_PER_PAGE + 1
    return f"mv:s:{slug}:{season}:{page}"


def _eras() -> dict[str, str]:
    year = datetime.now(timezone.utc).year
    return {
        "1888-2009": "کلاسیک • ۱۸۸۸ تا ۲۰۰۹",
        "2010-2020": "۲۰۱۰ تا ۲۰۲۰",
        f"2021-{year}": f"جدید • ۲۰۲۱ تا {service.to_fa_digits(year)}",
    }


def _kind_icon(kind: str) -> str:
    if kind == "سریال":
        return "📺"
    if kind == "انیمه":
        return "🎌"
    return "🎬"


async def _browse_filters(_uid: int, state: FSMContext | None = None) -> dict:
    data = await state.get_data() if state is not None else {}
    return dict(data.get("movie_filters") or {})


async def _load_title(slug: str) -> service.TitleItem | None:
    cached = await db.movie_cache_get(slug)
    if not cached:
        pool = [*service._SEARCH_MEMORY.values(), *service._TRENDING_SWR_POOL.get("items", [])]
        item = next((it for it in pool if it.slug == slug), None)
        if item is None:
            item = next((it for it in catalog.curated_titles() if it.slug == slug), None)
        if item:
            await db.movie_cache_upsert(item.to_cache_dict())
        return item
    return service.TitleItem.from_cache_dict(cached)


async def _selection(call: CallbackQuery, parts: list[str]) -> tuple[service.TitleItem, int, int] | None:
    if call.message and len(parts) >= 5 and all(n.isdecimal() for n in parts[3:5]):
        item = await _load_title(parts[2])
        season, episode = int(parts[3]), int(parts[4])
        if item and service.valid_selection(item, season, episode) and _current_view():
            return item, season, episode
    await call.answer(_EXPIRED, show_alert=True)
    return None


async def _edit_card_or_send(
    msg: Message | None,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    prefer_caption: bool = False,
) -> None:
    del prefer_caption
    if msg is None or not _current_view():
        return
    if getattr(msg, "photo", None):
        if len(text) <= 1024 and hasattr(msg, "edit_caption"):
            try:
                await msg.edit_caption(caption=text, reply_markup=reply_markup, parse_mode="HTML")
                return
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return
        await msg.answer(text, reply_markup=reply_markup, parse_mode="HTML")
        return
    await safe_edit_text(msg, text, reply_markup=reply_markup, parse_mode="HTML")


async def _notify_admin_request(message: Message | None, uid: int, query: str, req_id: int) -> None:
    if not settings.admin_id or message is None:
        return
    bot = getattr(message, "bot", None)
    send_fn = getattr(bot, "send_message", None)
    if not send_fn:
        return
    from core.admin_auth import admin_ids

    user = getattr(message, "from_user", None)
    uname = f"@{user.username}" if user and getattr(user, "username", None) else f"ID:{uid}"
    card = step_card(
        "🎬",
        f"درخواست جدید آرشیو (#{req_id})",
        [
            f"👤 <b>کاربر:</b> {html.escape(uname)} (<code>{uid}</code>)",
            f"🎞️ <b>عنوان درخواستی:</b> {html.escape(query)}",
        ],
    )
    for recipient in await admin_ids():
        try:
            await send_fn(recipient, card, parse_mode="HTML")
        except Exception as exc:
            log.debug("Archive notification failed: %s", type(exc).__name__)


# ---------- Keyboards (100% Neutral Inline, <= 64 UTF-8 bytes) ----------


def _format_result_button_label(item: service.TitleItem, *, completed: bool = False) -> str:
    icon = _kind_icon(item.kind)
    yr_raw = (item.year or "").strip()
    yr_short = yr_raw[:4] if yr_raw and yr_raw[:4].isdigit() else yr_raw
    yr_part = f" ({yr_short})" if yr_short else ""
    rat_part = f" ⭐{item.imdb_rating.split('/')[0]}" if item.imdb_rating else ""
    done_part = " ✅" if completed else ""
    suffix = f"{yr_part}{rat_part}{done_part}"
    fa = (item.title_fa or "").strip()
    en = (item.title_en or "").strip()
    if fa and en and fa.lower() != en.lower():
        combined = f"{fa} · {en}"
        base_title = combined if len(f"{icon} {combined}{suffix}") <= 58 else fa
    else:
        base_title = fa or en or "بدون عنوان"
    max_title = max(12, 62 - len(icon) - 1 - len(suffix))
    if len(base_title) > max_title:
        base_title = base_title[: max_title - 1].rstrip(" ·-") + "…"
    return f"{icon} {base_title}{suffix}"


def _search_discover_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔥 محبوب‌ها و ترندها", callback_data="mv:trend"),
                InlineKeyboardButton(text="🔍 جستجوی نام", callback_data="mv:search"),
            ],
            [
                InlineKeyboardButton(text="🎬 فیلم‌ها", callback_data="mv:flt:k:m"),
                InlineKeyboardButton(text="📺 سریال‌ها", callback_data="mv:flt:k:s"),
                InlineKeyboardButton(text="🎌 انیمه‌ها", callback_data="mv:flt:k:a"),
            ],
            [InlineKeyboardButton(text="🎛 جستجوی پیشرفته و فیلترها", callback_data="mv:flt:menu")],
            [
                InlineKeyboardButton(text="📺 در حال تماشا", callback_data="mv:watching"),
                InlineKeyboardButton(text="📚 کتابخانه من", callback_data="mv:library"),
            ],
            [InlineKeyboardButton(text="➕ درخواست افزودن عنوان", callback_data="mv:req:again")],
        ]
    )


def _filter_menu_kb(filters: dict | None = None, *, panel: str = "main") -> InlineKeyboardMarkup:
    filters = filters or {}
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=("✓ " if filters.get("kind") == kind else "") + label,
                callback_data=f"mv:flt:type:{code}",
            )
            for code, (kind, label) in _KIND_CODE_MAP.items()
        ],
    ]
    genre_btns = [
        InlineKeyboardButton(text=_GENRE_BTN_LABELS.get(code, fa), callback_data=f"mv:flt:g:{code}")
        for code, fa in service.GENRE_FILTER_CODES
    ]
    if panel == "genres":
        rows = [[InlineKeyboardButton(text="همه ژانرها", callback_data="mv:flt:g:all")]]
        for i in range(0, len(genre_btns), 2):
            rows.append(genre_btns[i : i + 2])
    elif panel == "years":
        def year_button(code: str, label: str) -> InlineKeyboardButton:
            mark = "✓ " if (filters.get("year_spec") or "all") == code else ""
            return InlineKeyboardButton(text=mark + label, callback_data=f"mv:flt:y:{code}")

        eras = _eras()
        rows = [[year_button("all", "همه سال‌ها")]]
        rows.extend([year_button(code, label)] for code, label in eras.items())
        years = [year_button(code, label) for code, label in service.YEAR_FILTER_SPECS if code not in eras]
        rows.extend(years[i : i + 3] for i in range(0, len(years), 3))
    elif panel in _CHOICE_PANELS:
        key, field, options = _CHOICE_PANELS[panel]
        choices = [
            InlineKeyboardButton(
                text=("✓ " if str(filters.get(field)) == code else "") + label,
                callback_data=f"mv:flt:{key}:{code}",
            )
            for code, label in options.items()
        ]
        rows = [choices[i : i + 2] for i in range(0, len(choices), 2)]
        rows.append([InlineKeyboardButton(text="بدون محدودیت", callback_data=f"mv:flt:{key}:all")])
    else:
        title_row = [InlineKeyboardButton(text="✏️ نام اثر (اختیاری)", callback_data="mv:flt:title")]
        if filters.get("title"):
            title_row.append(InlineKeyboardButton(text="حذف نام", callback_data="mv:flt:untitle"))
        rows.insert(0, title_row)
        rows.append([
            InlineKeyboardButton(text="🎭 انتخاب ژانر", callback_data="mv:flt:genres"),
            InlineKeyboardButton(text="📅 سال، دهه یا دوره", callback_data="mv:flt:years"),
        ])
        rows.append([
            InlineKeyboardButton(text="⭐ حداقل امتیاز", callback_data="mv:flt:ratings"),
            InlineKeyboardButton(text="🎌 ویژگی‌های انیمه", callback_data="mv:flt:anime"),
        ])
        rows.append([
            InlineKeyboardButton(text="⏱ مدت زمان", callback_data="mv:flt:runtime"),
            InlineKeyboardButton(text="📡 وضعیت پخش", callback_data="mv:flt:status"),
        ])
    rows.append([
        InlineKeyboardButton(text="✅ نمایش نتایج", callback_data="mv:flt:apply"),
        InlineKeyboardButton(text="🧹 پاک‌کردن فیلترها", callback_data="mv:flt:clear"),
    ])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:flt:menu" if panel != "main" else "mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _trending_results_kb(
    items: list[tuple[service.TitleItem, bool]],
    *,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=_format_result_button_label(it, completed=done), callback_data=f"mv:t:{it.slug}")] for it, done in items]
    if extra_rows:
        rows.extend(extra_rows)
    rows.append([
        InlineKeyboardButton(text="🎛 تغییر فیلترها", callback_data="mv:flt:menu"),
        InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_results_kb(items: list[tuple[service.TitleItem, bool]]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=_format_result_button_label(it, completed=done), callback_data=f"mv:t:{it.slug}")] for it, done in items]
    rows.append([
        InlineKeyboardButton(text="🔥 محبوب‌ها و ترندها", callback_data="mv:trend"),
        InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _title_detail_kb(
    item: service.TitleItem,
    *,
    following: bool,
    watched_set: set[tuple[int, int]],
    likes: int,
    dislikes: int,
    user_vote: int,
    currently_watching: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="🎬 تماشای تریلر رسمی", callback_data=f"mv:tr:{item.slug}:0")]
    ]
    if item.is_movie:
        movie_done = service.is_episode_watched(watched_set, 0, 0)
        rows.append([InlineKeyboardButton(
            text="↩️ حذف تیک دیده‌شده" if movie_done else "✅ دیدم",
            callback_data=f"mv:wt:{item.slug}:0:0",
        )])
    else:
        if watched_set:
            nxt = service.next_unwatched_episode(watched_set, item.seasons)
            if nxt is not None:
                ns, ne = nxt
                rows.append([InlineKeyboardButton(
                    text=f"▶️ ادامه تماشا (فصل {service.to_fa_digits(ns)} قسمت {service.to_fa_digits(ne)})",
                    callback_data=f"mv:e:{item.slug}:{ns}:{ne}",
                )])
        season_btns: list[InlineKeyboardButton] = []
        for idx in range(1, len(item.seasons) + 1):
            if item.seasons[idx - 1] <= 0:
                continue
            w_cnt, total_cnt = service.season_progress(watched_set, item.seasons, idx)
            if service.is_season_complete(watched_set, item.seasons, idx):
                s_lbl = f"📁 فصل {idx} ✅"
            elif w_cnt > 0:
                s_lbl = f"📁 فصل {idx} ({w_cnt}/{total_cnt})"
            else:
                s_lbl = f"📁 فصل {idx}"
            season_btns.append(InlineKeyboardButton(text=service.to_fa_digits(s_lbl), callback_data=f"mv:s:{item.slug}:{idx}:1"))
        for i in range(0, len(season_btns), 2):
            rows.append(season_btns[i : i + 2])
        if not season_btns:
            rows.append([InlineKeyboardButton(text="🔄 بررسی دوبارهٔ فصل‌ها", callback_data=f"mv:reload:{item.slug}")])
            rows.append([InlineKeyboardButton(text=BTN_REQUEST, callback_data=f"mv:rq:{item.slug}")])

    rows.append([InlineKeyboardButton(
        text="✅ در حال تماشا (حذف)" if currently_watching else "📺 افزودن به در حال تماشا",
        callback_data=f"mv:now:{item.slug}",
    )])
    rows.append([
        InlineKeyboardButton(
            text=f"👍 پسندیدم ✓ ({likes})" if user_vote == 1 else f"👍 پسندیدم ({likes})",
            callback_data=f"mv:lk:{item.slug}",
        ),
        InlineKeyboardButton(
            text=f"👎 نپسندیدم ✓ ({dislikes})" if user_vote == -1 else f"👎 نپسندیدم ({dislikes})",
            callback_data=f"mv:dk:{item.slug}",
        ),
    ])
    if item.is_movie or any(item.seasons):
        rows.append([InlineKeyboardButton(text="🔄 به‌روزرسانی اطلاعات", callback_data=f"mv:reload:{item.slug}")])
    rows.append([
        InlineKeyboardButton(text="🔕 لغو دنبال کردن" if following else "🔔 دنبال کردن", callback_data=f"mv:f:{item.slug}"),
        InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:results"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _season_episodes_kb(
    item: service.TitleItem,
    season: int,
    page: int,
    watched_set: set[tuple[int, int]],
) -> InlineKeyboardMarkup:
    total_eps = item.seasons[season - 1]
    total_pages = max(1, math.ceil(total_eps / _EPISODES_PER_PAGE))
    page = max(1, min(page, total_pages))
    start_ep = (page - 1) * _EPISODES_PER_PAGE + 1
    end_ep = min(total_eps, start_ep + _EPISODES_PER_PAGE - 1)

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="🎬 تریلر فصل", callback_data=f"mv:tr:{item.slug}:{season}")]
    ]
    ep_btns: list[InlineKeyboardButton] = []
    for ep in range(start_ep, end_ep + 1):
        done = service.is_episode_watched(watched_set, season, ep)
        num_fa = service.to_fa_digits(ep)
        ep_btns.append(InlineKeyboardButton(text=f"قسمت {num_fa} ✅" if done else f"قسمت {num_fa}", callback_data=f"mv:e:{item.slug}:{season}:{ep}"))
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

    season_done = service.is_season_complete(watched_set, item.seasons, season)
    rows.append([InlineKeyboardButton(
        text="↩️ حذف تیک کل فصل" if season_done else "✅ علامت‌گذاری کل فصل",
        callback_data=f"mv:ms:{item.slug}:{season}:{page}",
    )])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت به اثر", callback_data=f"mv:t:{item.slug}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _episode_card_kb(item: service.TitleItem, season: int, ep: int, *, watched: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎬 پیش‌نمایش / تریلر قسمت", callback_data=f"mv:tr:{item.slug}:{season}:{ep}")],
            [InlineKeyboardButton(
                text="↩️ حذف تیک دیده‌شده" if watched else "✅ دیدم",
                callback_data=f"mv:wt:{item.slug}:{season}:{ep}",
            )],
            [InlineKeyboardButton(text="🔙 بازگشت به فصل", callback_data=_episode_back(item.slug, season, ep))],
        ]
    )


def _follow_list_kb(items: list[tuple[dict, bool]]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"🔔 {_display_title(row['title_fa'], row['title_en'])}{' ✅' if done else ''}"[:64],
            callback_data=f"mv:fi:{row['slug']}",
        )]
        for row, done in items
    ]
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _follow_item_kb(slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📂 مشاهده اثر", callback_data=f"mv:t:{slug}")],
        [InlineKeyboardButton(text="🔕 حذف از لیست دنبال کردن", callback_data=f"mv:uf:{slug}")],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:fl")],
    ])


def _watch_list_kb(entries: list[tuple[dict, bool]]) -> InlineKeyboardMarkup:
    rows = []
    for entry, done in entries:
        loc = f"فصل {entry['season']} قسمت {entry['episode']}" if entry["season"] > 0 else "فیلم کامل"
        rows.append([InlineKeyboardButton(text=f"👁️ {entry['title_fa']} · {loc}{' ✅' if done else ''}"[:64], callback_data=f"mv:wi:{entry['slug']}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _watch_item_kb(entry: dict, *, next_ep: tuple[int, int] | None = None) -> InlineKeyboardMarkup:
    slug = entry["slug"]
    season = int(entry.get("season") or 0)
    if next_ep is not None:
        ns, ne = next_ep
        jump_cb, jump_lbl = f"mv:e:{slug}:{ns}:{ne}", f"▶️ ادامه (فصل {ns} قسمت {ne})"
    else:
        jump_cb = f"mv:s:{slug}:{season}:1" if season > 0 else f"mv:tr:{slug}:0"
        jump_lbl = f"▶️ ادامه از فصل {season}" if season > 0 else "🎬 تماشای تریلر رسمی"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📂 صفحه اصلی اثر", callback_data=f"mv:t:{slug}"), InlineKeyboardButton(text=jump_lbl[:32], callback_data=jump_cb)],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:wh")],
    ])


def _now_watching_loc(row: dict) -> str:
    if row.get("media_type") == "فیلم" or not row.get("season"):
        return "فیلم سینمایی"
    return f"فصل {row['season']} قسمت {row['episode']}"


def _now_watching_list_kb(rows: list[dict]) -> InlineKeyboardMarkup:
    btns = [[InlineKeyboardButton(text=f"📺 {row['title']} · {_now_watching_loc(row)}"[:64], callback_data=f"mv:nwi:{row['id']}")] for row in rows]
    btns.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=btns)


def _now_watching_item_kb(row: dict) -> InlineKeyboardMarkup:
    slug = row["item_key"]
    season = int(row.get("season") or 0)
    episode = int(row.get("episode") or 0)
    jump_cb = f"mv:e:{slug}:{season}:{episode}" if season > 0 else f"mv:tr:{slug}:0"
    jump_lbl = "▶️ ادامه تماشا" if season > 0 else "🎬 تریلر رسمی"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📂 صفحه اصلی اثر", callback_data=f"mv:t:{slug}"), InlineKeyboardButton(text=jump_lbl, callback_data=jump_cb)],
        [InlineKeyboardButton(text="🗑️ حذف از در حال تماشا", callback_data=f"mv:nwrm:{row['id']}")],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:watching")],
    ])


# ---------- Glass Card Renderers ----------


def _entry_card_html() -> str:
    return with_signature(
        step_card(
            "🎬",
            "مرکز تریلرهای رسمی فیلم و سریال",
            [
                "<b>کاربرد:</b> جستجو، مشخصات کامل و تماشای تریلرهای رسمی فیلم، سریال و انیمه (همراه با تریلر هر فصل)",
                "<b>الان چه بفرستید:</b> نام اثر به فارسی، انگلیسی یا فینگلیش",
                "<b>مثال:</b> بریکینگ بد یا <code>Interstellar</code>",
                "<b>خروجی:</b> کارت مشخصات، پوستر، خلاصه فارسی و ویدیوی تریلر رسمی قابل پخش در تلگرام",
                "<b>محدودیت:</b> فقط تریلرهای رسمی و عمومی (تا ۴۸ مگابایت، کیفیت مناسب تلگرام)",
                "<b>منبع داده:</b> فهرست رسمی فیلم، سریال و انیمه همراه با تریلرهای تأییدشده",
            ],
            "برای شروع نام فیلم، سریال یا انیمه را بفرستید:",
        )
    )


def _title_card_html(
    item: service.TitleItem,
    *,
    following: bool,
    watched_set: set[tuple[int, int]],
    likes: int,
    dislikes: int,
    compact_for_photo: bool = False,
) -> str:
    done_suffix = " ✅" if service.is_title_complete(watched_set, item.seasons) else ""
    heading = f"{html.escape(_display_title(item.title_fa, item.title_en))}{done_suffix}"
    meta_parts = [f"<b>نوع:</b> {html.escape(item.kind)}"]
    if item.year:
        meta_parts.append(f"<b>سال:</b> <code>{html.escape(item.year)}</code>")
    if item.imdb_rating:
        meta_parts.append(f"⭐ <b>امتیاز:</b> <code>{html.escape(item.imdb_rating)}</code>")
    lines: list[str] = ["◈ " + "  |  ".join(meta_parts)]
    extra_meta = []
    if item.runtime_minutes:
        extra_meta.append(f"⏱ {service.to_fa_digits(item.runtime_minutes)} دقیقه")
    if item.status in _STATUS:
        extra_meta.append(f"📡 {_STATUS[item.status]}")
    if extra_meta:
        lines.append("  |  ".join(extra_meta))
    if item.genres:
        lines.append(f"◉ <b>ژانر:</b> {html.escape(item.genres)}")

    if item.is_movie:
        archive_info = "فیلم سینمایی"
        prompt = "برای پخش تریلر رسمی این فیلم، دکمهٔ «تماشای تریلر رسمی» را بزنید:"
    else:
        total_eps = sum(item.seasons)
        watched_eps = sum(service.season_progress(watched_set, item.seasons, s)[0] for s in range(1, len(item.seasons) + 1))
        archive_info = f"{sum(n > 0 for n in item.seasons)} فصل ({total_eps} قسمت)"
        prompt = "برای تماشای تریلر فصل یا علامت‌گذاری قسمت‌ها، فصل را انتخاب کنید:"
        if watched_eps > 0:
            archive_info += f" · دیده‌شده: {watched_eps}/{total_eps}"
        if not total_eps:
            archive_info = "فهرست فصل‌ها هنوز در دسترس نیست."
            prompt = "تریلر رسمی اثر را تماشا کنید یا «بررسی دوبارهٔ فصل‌ها» را بزنید:"

    status_bits = [f"📁 {archive_info}"]
    if following:
        status_bits.append("🔔 دنبال‌شده")
    lines.append("  |  ".join(status_bits))

    plot_text = _short_plot(item.plot_fa, 240 if compact_for_photo else 480)
    if plot_text:
        lines.append("")
        lines.append(f"📝 <b>خلاصه داستان:</b> {html.escape(plot_text)}")

    lines.append("")
    lines.append(f"💬 <b>امتیاز کاربران:</b> 👍 <code>{likes}</code>  |  👎 <code>{dislikes}</code>")
    return bidi_safe(step_card("🎬", heading, lines, prompt))


def _follow_list_html(items: list[tuple[dict, bool]]) -> str:
    if not items:
        return with_signature(step_card("🔔", "آثار دنبال‌شده شما", [
            "◈ هر فیلم، سریال یا انیمه‌ای را که دنبال کنید در حساب شما ذخیره می‌شود.",
            "",
            "○ در حال حاضر لیستی فعال ندارید؛ از بخش «🔍 جستجو» یک اثر را دنبال کنید.",
        ]))
    return with_signature(step_card("🔔", "آثار دنبال‌شده شما", [
        "◈ آثار دنبال‌شده شما (آثار تکمیل‌شده با نشان ✅ مشخص شده‌اند).",
        f"◉ تعداد آثار فعال در لیست شما: <code>{len(items)}</code>",
    ], "برای مشاهده جزئیات و تریلرها روی هر اثر بزنید:"))


def _watch_list_html(entries: list[tuple[dict, bool]]) -> str:
    if not entries:
        return with_signature(step_card("👁️", "فیلم و سریال‌هایی که دیدم", [
            "◈ هر فیلم یا قسمتی که تیک دیده‌شده بزنید، اینجا به‌صورت دائمی ثبت می‌شود.",
            "",
            "○ هنوز موردی ثبت نشده است؛ از بخش «🔍 جستجو» یک اثر را انتخاب کنید.",
        ]))
    return with_signature(step_card("👁️", "فیلم و سریال‌هایی که دیدم", [
        "◈ تاریخچه تماشا و پیشرفت شما (آثار کاملاً دیده‌شده با ✅ مشخص شده‌اند).",
        f"◉ تعداد آثار ثبت‌شده: <code>{len(entries)}</code>",
    ], "برای ادامه یا بازگشت به صفحه اثر روی هر مورد بزنید:"))


def _now_watching_list_html(rows: list[dict]) -> str:
    if not rows:
        return with_signature(step_card("📺", "در حال تماشای من", [
            "◈ آثاری که از صفحه آن‌ها «📺 افزودن به در حال تماشا» را بزنید، اینجا ذخیره می‌شوند.",
            "",
            "○ هنوز اثری در این لیست نیست؛ از بخش «🔍 جستجو» یک اثر را انتخاب کنید.",
        ]))
    return with_signature(step_card("📺", "در حال تماشای من", [
        "◈ آثار ذخیره‌شده شما برای پیگیری سریع و تماشای تریلرها.",
        f"◉ تعداد آثار در لیست شما: <code>{len(rows)}</code>",
    ], "برای مشاهده هر اثر روی آن کلیک کنید:"))


def _filter_summary(filters: dict) -> list[str]:
    bits = []
    if kind := filters.get("kind"):
        bits.append(f"نوع: {kind}")
    if genre := filters.get("genre"):
        bits.append(f"ژانر: {dict(service.GENRE_FILTER_CODES).get(genre, genre)}")
    if spec := filters.get("year_spec"):
        bits.append(f"سال: {_eras().get(spec) or service.year_spec_label(spec)}")
    elif filters.get("min_year"):
        bits.append(f"از سال: {filters['min_year']}")
    if rating := filters.get("min_rating"):
        bits.append(f"امتیاز: {_RATINGS[str(rating)]}")
    if rt := filters.get("runtime"):
        bits.append(f"مدت: {_RUNTIME[rt]}")
    if status := filters.get("status"):
        bits.append(f"وضعیت پخش: {_STATUS[status]}")
    if anime := filters.get("anime_attr"):
        bits.append(f"انیمه: {_ANIME[anime]}")
    return ["  |  ".join(bits[i : i + 2]) for i in range(0, len(bits), 2)]


def _filter_card(filters: dict) -> str:
    title = filters.get("title")
    lines = [f"نام اثر: {html.escape(title)}" if title else "بدون نام • جستجو در محبوب‌ها و ترندها"]
    lines.extend(_filter_summary(filters) or ["همه فیلم‌ها، سریال‌ها و انیمه‌ها • بدون محدودیت"])
    prompt = "برای جستجو فقط با فیلترها، «حذف نام» را بزنید." if title else "نام اثر اختیاری است. فیلترها را انتخاب کنید و «نمایش نتایج» را بزنید."
    return with_signature(step_card("🎛", "جستجوی پیشرفته و فیلترها", lines, prompt))


def _dedupe_watch_history(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        s = r.get("slug") or ""
        if s and s not in seen:
            seen.add(s)
            out.append(r)
    return out


async def _load_follow_view(uid: int) -> list[tuple[dict, bool]]:
    follows = await db.movie_list_follows(uid)
    out: list[tuple[dict, bool]] = []
    for row in follows:
        wset = await db.movie_watched_set(uid, row["slug"])
        out.append((row, service.is_title_complete(wset, row.get("seasons") or ())))
    return out


async def _load_watch_view(uid: int) -> list[tuple[dict, bool]]:
    unique = _dedupe_watch_history(await db.movie_watch_history(uid, limit=60))[:20]
    out: list[tuple[dict, bool]] = []
    for row in unique:
        wset = await db.movie_watched_set(uid, row["slug"])
        out.append((row, service.is_title_complete(wset, row.get("seasons") or ())))
    return out


# ---------- Entry & Search ----------


async def _show_menu(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(MoviesSG.menu)
    await message.answer("🎬 فیلم و سریال", reply_markup=movies_menu_kb())
    await message.answer(_entry_card_html(), reply_markup=_search_discover_kb(), parse_mode="HTML")


from core.handlers import back as core_back

register_back(MoviesSG.menu, core_back)
register_back(MoviesSG.search, _show_menu)
register_back(MoviesSG.filter_title, _show_menu)
register_back(MoviesSG.request, _show_menu)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_menu(message, state)


async def _search_menu_kb(uid: int) -> InlineKeyboardMarkup:
    recent = await db.movie_search_list(uid)
    rows = [[InlineKeyboardButton(text="🕘 " + bidi_safe(row["query"][:55]), callback_data=f"mv:rh:{row['id']}")] for row in recent]
    if recent:
        rows.append([InlineKeyboardButton(text="🗑 پاک کردن تاریخچه", callback_data="mv:rh:clear")])
    rows.append([
        InlineKeyboardButton(text="جستجوی پیشرفته و فیلترها", callback_data="mv:flt:menu"),
        InlineKeyboardButton(text="محبوب‌ها و ترندها", callback_data="mv:trend"),
    ])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_intro(has_history: bool) -> str:
    return with_signature(step_card("🔍", "جستجوی نام فیلم، سریال یا انیمه", [
        "نام اثر را فارسی، انگلیسی یا فینگلیش بفرستید.",
        "مثال: <code>Interstellar</code> یا <code>بریکینگ بد</code>",
        "🕘 آخرین جستجوها: برای تکرار، نام ذخیره‌شده را بزنید." if has_history else "هنوز جستجویی ذخیره نشده است.",
    ]))


async def _show_search(message: Message, uid: int, state: FSMContext) -> None:
    await state.set_state(MoviesSG.search)
    await state.update_data(movie_filters={}, movie_snapshot=None)
    kb = await _search_menu_kb(uid)
    has_history = kb.inline_keyboard[0][0].callback_data.startswith("mv:rh:")
    await message.answer(_search_intro(has_history), reply_markup=kb, parse_mode="HTML")


def _suggestion_token(target: str) -> str:
    token = hashlib.sha1(target.encode("utf-8")).hexdigest()[:10]
    _SUGGESTION_CACHE[token] = target
    if len(_SUGGESTION_CACHE) > 256:
        for old_key in list(_SUGGESTION_CACHE)[:64]:
            _SUGGESTION_CACHE.pop(old_key, None)
    return token


def _suggestion_kb(query: str, *, limit: int = 6) -> InlineKeyboardMarkup | None:
    try:
        suggestions = service.suggest_search_queries(query, limit=limit)
    except Exception:
        return None
    rows: list[list[InlineKeyboardButton]] = []
    for label, target in suggestions:
        cb = f"mv:t:{target.split(':', 1)[1]}" if target.startswith("slug:") else f"mv:sg:{_suggestion_token(target)}"
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=cb)])
        if len(rows) >= limit:
            break
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _perform_search(status: Message, uid: int, query: str, *, state: FSMContext | None = None) -> None:
    try:
        await db.movie_search_save(uid, query)
        hits = await asyncio.wait_for(service.search_titles(query, limit=6), timeout=6)
    except Exception as exc:
        await _edit_card_or_send(
            status,
            format_error_reply("⚠️", "خطا در جستجو", exc),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔍 جستجوی دوباره", callback_data="mv:search")]]),
        )
        return

    if not hits:
        suggestion_kb = _suggestion_kb(query)
        rows: list[list[InlineKeyboardButton]] = []
        if service.parse_pro_search_query(query).is_pure_filter:
            hint_lines = ["○ با این ترکیب فیلتر چیزی پیدا نشد.", "◉ یکی از فیلترها را بردارید تا نتایج بیشتری ببینید:"]
            rows.append([
                InlineKeyboardButton(text="🎛️ تغییر فیلترها", callback_data="mv:flt:menu"),
                InlineKeyboardButton(text="🔥 همه ترندها", callback_data="mv:trend"),
            ])
        else:
            hint_lines = ["◈ با املای انگلیسی دقیق‌تر امتحان کنید.", "◉ چند پیشنهاد برای شروع سریع:"]
        if suggestion_kb:
            rows.extend(suggestion_kb.inline_keyboard)
        rows.append([
            InlineKeyboardButton(text="➕ ثبت درخواست افزودن", callback_data="mv:req:again"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
        ])
        await _edit_card_or_send(
            status,
            with_signature(step_card("🔎", f"نتیجه‌ای برای «{html.escape(query[:50])}» پیدا نشد", hint_lines)),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return

    enriched_rows: list[tuple[service.TitleItem, bool]] = []
    for it in hits:
        await db.movie_cache_upsert(it.to_cache_dict())
        cached_now = await db.movie_cache_get(it.slug)
        eff_item = service.TitleItem.from_cache_dict(cached_now) if cached_now else it
        wset = await db.movie_watched_set(uid, eff_item.slug)
        enriched_rows.append((eff_item, service.is_title_complete(wset, eff_item.seasons)))

    result_kb = _search_results_kb(enriched_rows)
    suggestion_kb = _suggestion_kb(query)
    if suggestion_kb:
        result_kb.inline_keyboard = (
            result_kb.inline_keyboard[:-1]
            + suggestion_kb.inline_keyboard
            + result_kb.inline_keyboard[-1:]
        )

    text = with_signature(step_card("🔎", f"نتایج جستجو برای «{html.escape(query[:50])}»", [
        f"◈ <code>{len(enriched_rows)}</code> نتیجه پیدا شد — روی اثر دلخواه بزنید تا مشخصات و تریلر رسمی آن باز شود:",
    ]))
    if state is not None and _current_view():
        await state.update_data(movie_return_search=(text, result_kb.model_dump(exclude_none=True)), movie_return_page=None)
    await _edit_card_or_send(status, text, reply_markup=result_kb)


async def _begin_search(message: Message, uid: int, query: str, state: FSMContext | None = None, *, new_message: bool = False) -> None:
    if state is not None:
        await state.set_state(MoviesSG.search)
    status = message
    if new_message:
        status = await message.answer(
            step_card("🔎", "در حال جستجو…", [f"◈ در حال جستجوی «{html.escape(query[:60])}»…"]),
            parse_mode="HTML",
        )
    await _perform_search(status, uid, query, state=state)


# ---------- Reply Buttons ----------


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_SEARCH)
async def pick_search(message: Message, state: FSMContext) -> None:
    await _show_search(message, _uid_from(message), state)


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_REQUEST)
async def pick_request_archive(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.request)
    reqs = await db.movie_list_requests(_uid_from(message), limit=5)
    lines = ["◈ نام فیلم، سریال یا انیمه‌ای را که می‌خواهید بررسی شود بنویسید."]
    if reqs:
        lines.extend(["", "📋 <b>آخرین درخواست‌های ثبت‌شده شما:</b>", *(f"  ▸ {html.escape(r['query'])}" for r in reqs[:3])])
    await message.answer(
        with_signature(step_card("➕", "درخواست افزودن عنوان", lines, "نام اثر درخواستی را ارسال کنید:")),
        reply_markup=movies_menu_kb(),
        parse_mode="HTML",
    )


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_FOLLOW)
async def pick_follow_tracker(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.menu)
    items = await _load_follow_view(_uid_from(message))
    await message.answer(_follow_list_html(items), reply_markup=_follow_list_kb(items), parse_mode="HTML")


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_WATCHED)
async def pick_watch_history(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.menu)
    entries = await _load_watch_view(_uid_from(message))
    await message.answer(_watch_list_html(entries), reply_markup=_watch_list_kb(entries), parse_mode="HTML")


@router.message(MoviesSG.search, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
@router.message(MoviesSG.menu, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def receive_search_query(message: Message, state: FSMContext | None = None) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer(step_card("⚠️", "عنوانی وارد نشده است", ["◈ لطفاً نام یک فیلم، سریال یا انیمه را وارد کنید."]), parse_mode="HTML")
        return
    await _begin_search(message, _uid_from(message), query[:100], state, new_message=True)


@router.message(MoviesSG.filter_title, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def receive_filter_title(message: Message, state: FSMContext) -> None:
    title = " ".join((message.text or "").split())
    if not 1 <= len(title) <= 100:
        await message.answer(step_card("🔍", "نام اثر", ["نامی بین ۱ تا ۱۰۰ نویسه بفرستید."]), parse_mode="HTML")
        return
    filters = await _browse_filters(_uid_from(message), state)
    filters["title"] = title
    await state.update_data(movie_filters=filters, movie_snapshot=None)
    await state.set_state(MoviesSG.menu)
    await message.answer(_filter_card(filters), reply_markup=_filter_menu_kb(filters), parse_mode="HTML")


@router.message(MoviesSG.request, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def receive_archive_request(message: Message, state: FSMContext) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer(step_card("⚠️", "عنوانی وارد نشده است", ["◈ لطفاً نام اثر درخواستی را بنویسید."]), parse_mode="HTML")
        return
    uid = _uid_from(message)
    req_id = await db.movie_add_request(uid, query)
    await _notify_admin_request(message, uid, query, req_id)
    await state.set_state(MoviesSG.menu)
    await message.answer(
        with_signature(step_card("✅", "درخواست ثبت شد", [
            f"🎬 <b>عنوان:</b> {html.escape(query[:120])}",
            f"🔖 <b>شماره پیگیری:</b> <code>#{req_id}</code>",
        ], "می‌توانید درخواست دیگری ثبت کنید یا به منوی بخش برگردید:")),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="➕ ثبت درخواست دیگر", callback_data="mv:req:again"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
        ]]),
        parse_mode="HTML",
    )


# ---------- Renderers ----------


async def _render_title_card(msg: Message | None, uid: int, item: service.TitleItem, *, send_poster_if_new: bool = False) -> None:
    if msg is None or not _current_view():
        return
    following, watching, watched_set, votes = await asyncio.gather(
        db.movie_is_following(uid, item.slug),
        db.movie_watching_get(uid, item_key=item.slug),
        db.movie_watched_set(uid, item.slug),
        db.movie_vote_counts(item.slug, user_id=uid),
    )
    likes, dislikes, user_vote = votes
    if not _current_view():
        return
    kb = _title_detail_kb(
        item,
        following=following,
        watched_set=watched_set,
        likes=likes,
        dislikes=dislikes,
        user_vote=user_vote,
        currently_watching=watching is not None,
    )
    is_photo = bool(getattr(msg, "photo", None))
    if send_poster_if_new and item.poster_url and not is_photo and hasattr(msg, "answer_photo"):
        photo_card = with_signature(
            _title_card_html(item, following=following, watched_set=watched_set, likes=likes, dislikes=dislikes, compact_for_photo=True),
            max_len=1024,
        )
        try:
            await msg.answer_photo(item.poster_url, caption=photo_card, reply_markup=kb, parse_mode="HTML")
            return
        except Exception as exc:
            log.debug("movies poster photo send fallback (%s): %s", item.slug, exc)

    card_html = with_signature(
        _title_card_html(item, following=following, watched_set=watched_set, likes=likes, dislikes=dislikes, compact_for_photo=is_photo),
        max_len=1024 if is_photo else None,
    )
    await _edit_card_or_send(msg, card_html, reply_markup=kb, prefer_caption=is_photo)


async def _render_season_view(msg: Message | None, uid: int, item: service.TitleItem, season: int, page: int) -> None:
    if msg is None or not service.valid_selection(item, season, 1):
        return
    total_eps = item.seasons[season - 1]
    total_pages = max(1, math.ceil(total_eps / _EPISODES_PER_PAGE))
    page = max(1, min(page, total_pages))
    watched_set = await db.movie_watched_set(uid, item.slug)
    w_cnt, _ = service.season_progress(watched_set, item.seasons, season)
    done_badge = " ✅" if service.is_season_complete(watched_set, item.seasons, season) else ""
    card = with_signature(step_card(
        "📁",
        f"{html.escape(item.title_fa or item.title_en)} — فصل {service.to_fa_digits(season)}{done_badge}",
        [
            f"◈ <b>تعداد قسمت‌ها:</b> <code>{total_eps}</code> قسمت  |  <b>دیده‌شده:</b> <code>{w_cnt}/{total_eps}</code>",
            f"📄 <b>صفحه:</b> <code>{page}</code> از <code>{total_pages}</code>",
        ],
        "تریلر فصل را تماشا کنید یا روی قسمت موردنظر بزنید:",
    ))
    await _edit_card_or_send(msg, card, reply_markup=_season_episodes_kb(item, season, page, watched_set))


async def _render_episode_card(msg: Message | None, uid: int, item: service.TitleItem, season: int, ep: int) -> None:
    if msg is None or not service.valid_selection(item, season, ep):
        return
    watched_set = await db.movie_watched_set(uid, item.slug)
    watched = service.is_episode_watched(watched_set, season, ep)
    ep_title = f"فصل {service.to_fa_digits(season)}، قسمت {service.to_fa_digits(ep)}"
    card = with_signature(step_card(
        "🎞️",
        f"{html.escape(item.title_fa or item.title_en)} — {ep_title}{' ✅' if watched else ''}",
        [
            f"◈ <b>عنوان:</b> {html.escape(_display_title(item.title_fa, item.title_en))}",
            f"👁️ <b>وضعیت تماشا:</b> {'دیده‌شده ✅' if watched else 'دیده نشده'}",
        ],
        "پیش‌نمایش یا تریلر این قسمت را ببینید یا وضعیت تماشا را ثبت کنید:",
    ))
    await _edit_card_or_send(msg, bidi_safe(card), reply_markup=_episode_card_kb(item, season, ep, watched=watched))


async def _render_trending_list(
    msg: Message | None,
    uid: int,
    *,
    kind: str | None = None,
    genre: str | None = None,
    min_year: int | None = None,
    year_spec: str | None = None,
    min_rating: int | None = None,
    anime_attr: str | None = None,
    runtime: str | None = None,
    status: str | None = None,
    title: str = "",
    page: int = 1,
    heading_suffix: str = "",
    state: FSMContext | None = None,
) -> None:
    if msg is None:
        return
    page = max(1, int(page))
    options = {
        "kind": kind, "genre": genre, "min_year": min_year, "year_spec": year_spec,
        "min_rating": min_rating, "anime_attr": anime_attr, "runtime": runtime, "status": status,
    }
    criteria = {k: v for k, v in options.items() if v is not None}
    filters = {**criteria, "title": title}
    heading = f"نتایج «{html.escape(title)}»" if title else f"محبوب‌ها و ترندها{heading_suffix}"
    try:
        state_data = await state.get_data() if state is not None else {}
        snapshot = state_data.get("movie_snapshot") or {}
        if snapshot.get("filters") == filters:
            if "slugs" in snapshot:
                loaded = await asyncio.gather(*(_load_title(s) for s in snapshot["slugs"]))
                pool = [it for it in loaded if it is not None]
            else:
                pool = [service.TitleItem.from_cache_dict(it) for it in snapshot.get("items", [])]
        elif title:
            await db.movie_search_save(uid, title)
            try:
                hits = await asyncio.wait_for(service.search_titles(title, limit=60), timeout=6)
            except TimeoutError:
                hits = []
            hits = service.supplement_title_hits(hits, title)
            pool = service.filter_titles(hits, **criteria, include_unknown_versions=True)
            service._remember_titles(pool)
            if state is not None:
                await state.update_data(movie_snapshot={"filters": filters, "slugs": [it.slug for it in pool]})
        else:
            pool, _ = await service.fetch_trending_page(**criteria, page=1, per_page=240)
            service._remember_titles(pool)
            if state is not None:
                await state.update_data(movie_snapshot={"filters": filters, "slugs": [it.slug for it in pool]})
    except Exception as exc:
        await _edit_card_or_send(msg, format_error_reply("⚠️", "خطا در دریافت نتیجه‌ها", exc), reply_markup=_filter_menu_kb(filters))
        return

    start = (page - 1) * _TRENDING_PER_PAGE
    fetched = pool[start : start + _TRENDING_PER_PAGE + 1]
    has_next = len(fetched) > _TRENDING_PER_PAGE
    items = fetched[:_TRENDING_PER_PAGE]
    if items and state is not None and _current_view():
        await state.update_data(movie_return_search=None, movie_return_page=page)

    summary = _filter_summary(criteria)
    if not items:
        await _edit_card_or_send(
            msg,
            with_signature(step_card("🔥", heading, [
                "اثری با این مشخصات پیدا نشد.",
                *summary,
                "نام را کوتاه‌تر کنید یا یکی از فیلترها را بردارید." if title else "فیلترها را تغییر دهید یا همه ترندها را ببینید.",
            ])),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎭 تغییر فیلتر", callback_data="mv:flt:menu"), InlineKeyboardButton(text="🔥 همه ترندها", callback_data="mv:trend")],
                [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")],
            ]),
        )
        return

    enriched_rows: list[tuple[service.TitleItem, bool]] = []
    for it in items:
        await db.movie_cache_upsert(it.to_cache_dict())
        cached_now = await db.movie_cache_get(it.slug)
        eff_item = service.TitleItem.from_cache_dict(cached_now) if cached_now else it
        wset = await db.movie_watched_set(uid, eff_item.slug)
        enriched_rows.append((eff_item, service.is_title_complete(wset, eff_item.seasons)))

    pag_row: list[InlineKeyboardButton] = []
    if page > 1:
        pag_row.append(InlineKeyboardButton(text="◀️ صفحه قبل", callback_data=f"mv:tr:{page - 1}"))
    if has_next:
        pag_row.append(InlineKeyboardButton(text="▶️ صفحه بعد", callback_data=f"mv:tr:{page + 1}"))
    split_row = [
        InlineKeyboardButton(text="🎬 فیلم‌ها", callback_data="mv:flt:k:m"),
        InlineKeyboardButton(text="📺 سریال‌ها", callback_data="mv:flt:k:s"),
        InlineKeyboardButton(text="🎌 انیمه‌ها", callback_data="mv:flt:k:a"),
    ]
    extra = [split_row]
    if pag_row:
        extra.append(pag_row)
    extra.append([InlineKeyboardButton(text="🔄 دریافت فهرست تازه", callback_data="mv:refresh")])

    lines = [
        f"📄 صفحه <code>{page}</code> از <code>{math.ceil(len(pool) / _TRENDING_PER_PAGE)}</code> • {service.to_fa_digits(len(pool))} عنوان",
        *summary,
        "⭐ امتیاز اثر  |  ✅ قبلاً دیده‌اید",
    ]
    await _edit_card_or_send(
        msg,
        with_signature(step_card("🔥", heading, lines, "برای دیدن مشخصات و تریلر رسمی، نام اثر را بزنید:")),
        reply_markup=_trending_results_kb(enriched_rows, extra_rows=extra),
    )


# ---------- Inline Callbacks (100% Bound, Zero Hollow Callbacks) ----------


@router.callback_query(F.data == "mv:home")
async def cb_movies_home(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(MoviesSG.menu)
    await state.update_data(movie_filters={}, movie_snapshot=None)
    await _edit_card_or_send(call.message, _entry_card_html(), reply_markup=_search_discover_kb())


@router.callback_query(F.data == "mv:library")
async def cb_library(call: CallbackQuery) -> None:
    await call.answer()
    await _edit_card_or_send(call.message, with_signature(step_card("📚", "کتابخانه من", [
        "کدام فهرست را می‌خواهید ببینید؟",
    ])), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="دیده‌شده‌ها", callback_data="mv:wh"), InlineKeyboardButton(text="دنبال‌شده‌ها", callback_data="mv:fl")],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")],
    ]))


@router.callback_query(F.data.in_({"mv:search", "mv:recent"}))
async def cb_search_start(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    if call.message:
        await _show_search(call.message, _uid_from(call), state)


@router.callback_query(F.data == "mv:rh:clear")
async def cb_clear_search_history(call: CallbackQuery, state: FSMContext) -> None:
    uid = _uid_from(call)
    await db.movie_search_clear(uid)
    await call.answer("تاریخچه پاک شد.")
    await state.set_state(MoviesSG.search)
    await state.update_data(movie_filters={}, movie_snapshot=None)
    await _edit_card_or_send(call.message, _search_intro(False), reply_markup=await _search_menu_kb(uid))


@router.callback_query(F.data.startswith("mv:rh:"))
async def cb_recent_search(call: CallbackQuery, state: FSMContext) -> None:
    raw = (call.data or "").rsplit(":", 1)[-1]
    query = await db.movie_search_get(_uid_from(call), int(raw)) if raw.isdigit() else None
    if not query:
        await call.answer("این جستجو دیگر در تاریخچهٔ شما نیست؛ نام اثر را بنویسید.", show_alert=True)
        return
    await call.answer("در حال جستجو…")
    if call.message:
        await state.set_state(MoviesSG.search)
        await state.update_data(movie_filters={}, movie_snapshot=None)
        await _perform_search(call.message, _uid_from(call), query, state=state)


@router.callback_query(F.data.startswith("mv:sg:"))
async def cb_search_suggestion(call: CallbackQuery, state: FSMContext | None = None) -> None:
    token = (call.data or "").split(":", 2)[2] if (call.data or "").count(":") >= 2 else ""
    query = _SUGGESTION_CACHE.get(token, "")
    if not query:
        await call.answer("این پیشنهاد منقضی شده است؛ لطفاً نام اثر را دوباره بنویسید.", show_alert=True)
        return
    await call.answer("در حال جستجو…")
    if call.message:
        await _begin_search(call.message, _uid_from(call), query, state)


@router.callback_query(F.data == "mv:results")
async def cb_return_results(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    data = await state.get_data()
    uid = _uid_from(call)
    if data.get("movie_return_page") and data.get("movie_snapshot"):
        await _render_trending_list(call.message, uid, **data["movie_snapshot"]["filters"], page=data["movie_return_page"], state=state)
    elif data.get("movie_return_search"):
        text, raw_kb = data["movie_return_search"]
        kb = InlineKeyboardMarkup.model_validate(raw_kb) if isinstance(raw_kb, dict) else raw_kb
        await _edit_card_or_send(call.message, text, reply_markup=kb)
    else:
        await _edit_card_or_send(call.message, _entry_card_html(), reply_markup=_search_discover_kb())


@router.callback_query(F.data == "mv:trend")
async def cb_trending(call: CallbackQuery, state: FSMContext | None = None) -> None:
    await call.answer("در حال دریافت محبوب‌ها و ترندها…")
    uid = _uid_from(call)
    if state is not None:
        await state.set_state(MoviesSG.menu)
        await state.update_data(movie_filters={}, movie_snapshot=None)
    await _render_trending_list(call.message, uid, **(await _browse_filters(uid, state)), state=state)


@router.callback_query(F.data.regexp(r"^mv:tr:\d+$"))
async def cb_trending_page(call: CallbackQuery, state: FSMContext | None = None) -> None:
    parts = call.data.split(":")
    page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
    await call.answer(f"صفحه {page}")
    uid = _uid_from(call)
    await _render_trending_list(call.message, uid, **(await _browse_filters(uid, state)), page=page, state=state)


@router.callback_query(F.data == "mv:refresh")
async def cb_refresh_trending(call: CallbackQuery, state: FSMContext) -> None:
    service._trigger_background_trending_refresh()
    await state.update_data(movie_snapshot=None)
    await call.answer("فهرست موجود باز شد؛ عنوان‌های تازه در پس‌زمینه دریافت می‌شوند.")
    uid = _uid_from(call)
    await _render_trending_list(call.message, uid, **(await _browse_filters(uid, state)), state=state)


@router.callback_query(F.data.startswith("mv:flt:"))
async def cb_filter(call: CallbackQuery, state: FSMContext | None = None) -> None:
    parts = call.data.split(":")
    action = parts[2] if len(parts) >= 3 else "menu"
    uid = _uid_from(call)
    filters = await _browse_filters(uid, state)
    val = parts[3] if len(parts) >= 4 else ""
    panels = {"genres", "years", *_CHOICE_PANELS}
    if action == "title" and state is not None:
        await call.answer()
        await state.set_state(MoviesSG.filter_title)
        await _edit_card_or_send(call.message, step_card("🔍", "نام اثر", [
            "نام فارسی یا انگلیسی اثر را بفرستید. فیلترهای دیگر حفظ می‌شوند.",
        ]), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:flt:menu")]]))
        return
    if action == "untitle":
        filters.pop("title", None)
    elif action in ("k", "type") and val in _KIND_CODE_MAP:
        if action == "k":
            filters = {}
        filters["kind"] = _KIND_CODE_MAP[val][0]
        if val != "a":
            filters.pop("anime_attr", None)
    elif action == "r" and (val == "all" or val in _RATINGS):
        filters["min_rating"] = None if val == "all" else int(val)
    elif action == "a" and (val == "all" or val in _ANIME):
        if val == "all":
            filters.pop("anime_attr", None)
        else:
            filters.update(kind="انیمه", anime_attr=val)
    elif action == "g" and (val == "all" or val in dict(service.GENRE_FILTER_CODES)):
        filters["genre"] = None if val == "all" else val
    elif action == "y" and (val == "all" or val in _eras() or val in dict(service.YEAR_FILTER_SPECS) or val.isdigit()):
        filters["year_spec"] = None if val == "all" else (f"e{val}" if val.isdigit() else val)
    elif action in ("runtime", "status") and val:
        if val == "all":
            filters.pop(action, None)
        elif val in _CHOICE_PANELS[action][2]:
            filters[action] = val
        else:
            await call.answer("یکی از گزینه‌های همین صفحه را انتخاب کنید.")
            return
    elif action == "clear":
        filters = {}
    elif action not in panels and action not in ("menu", "apply"):
        await call.answer("گزینه را دوباره از دکمه‌های همین صفحه انتخاب کنید.")
        return
    if state is not None:
        await state.set_state(MoviesSG.menu)
        await state.update_data(movie_filters=filters, movie_snapshot=None)
    if action in ("apply", "k"):
        await call.answer("فیلترها اعمال شدند")
        await _render_trending_list(call.message, uid, **filters, state=state)
        return
    await call.answer()
    panel = action if action in panels and not val else "main"
    await _edit_card_or_send(call.message, _filter_card(filters), reply_markup=_filter_menu_kb(filters, panel=panel))


@router.callback_query(F.data == "mv:req:again")
async def cb_request_again(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("نام اثر جدید را ارسال کنید.")
    await state.set_state(MoviesSG.request)
    await _edit_card_or_send(
        call.message,
        with_signature(step_card("➕", "درخواست افزودن عنوان", ["◈ نام فیلم، سریال یا انیمه را در چت بنویسید."])),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")]]),
    )


@router.callback_query(F.data.startswith("mv:rq:"))
async def cb_quick_request(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    q = _display_title(item.title_fa, item.title_en) if item else slug
    uid = _uid_from(call)
    req_id = await db.movie_add_request(uid, q)
    await _notify_admin_request(call.message, uid, q, req_id)
    await call.answer(f"درخواست #{req_id} ثبت شد ✅", show_alert=True)


@router.callback_query(F.data.startswith("mv:t:"))
async def cb_title_detail(call: CallbackQuery) -> None:
    await call.answer("در حال بارگذاری اطلاعات اثر…")
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await _edit_card_or_send(
            call.message,
            step_card("⚠️", "این عنوان پیدا نشد", ["◈ لطفاً نام اثر را دوباره جستجو کنید."]),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")]]),
        )
        return
    if not item.plot_fa or (item.kind in ("سریال", "انیمه") and not item.seasons) or not item.trailer_yt_id:
        runtime.start_enrichment(item)
    await _render_title_card(call.message, _uid_from(call), item, send_poster_if_new=True)


@router.callback_query(F.data.startswith("mv:reload:"))
async def cb_reload_title(call: CallbackQuery) -> None:
    await call.answer("در حال به‌روزرسانی اطلاعات…")
    slug = (call.data or "").split(":", 2)[2]
    item = await _load_title(slug)
    if item:
        task = runtime.start_enrichment(item, force=True)
        if task is not None:
            try:
                refreshed = await asyncio.wait_for(asyncio.shield(task), timeout=4.5)
                if refreshed is not None:
                    item = refreshed
            except Exception:
                pass
        await _render_title_card(call.message, _uid_from(call), item, send_poster_if_new=True)


@router.callback_query(F.data.startswith("mv:lk:"))
async def cb_vote_like(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    uid = _uid_from(call)
    _, _, new_vote = await db.movie_vote_toggle(uid, slug, 1)
    await call.answer("رأی مثبت ثبت شد 👍" if new_vote == 1 else "رأی مثبت برداشته شد")
    await _render_title_card(call.message, uid, item, send_poster_if_new=False)


@router.callback_query(F.data.startswith("mv:dk:"))
async def cb_vote_dislike(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    uid = _uid_from(call)
    _, _, new_vote = await db.movie_vote_toggle(uid, slug, -1)
    await call.answer("رأی منفی ثبت شد 👎" if new_vote == -1 else "رأی منفی برداشته شد")
    await _render_title_card(call.message, uid, item, send_poster_if_new=False)


@router.callback_query(F.data.startswith("mv:f:"))
async def cb_toggle_follow(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    uid = _uid_from(call)
    now_following = await db.movie_follow_toggle(uid, slug, title_fa=item.title_fa, title_en=item.title_en, kind=item.kind)
    await call.answer("به لیست دنبال کردن اضافه شد 🔔" if now_following else "از لیست دنبال کردن حذف شد 🔕")
    await _render_title_card(call.message, uid, item, send_poster_if_new=False)


@router.callback_query(F.data.startswith("mv:s:"))
async def cb_season_episodes(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    if len(parts) != 5 or not all(n.isdecimal() for n in parts[3:5]):
        await call.answer(_EXPIRED, show_alert=True)
        return
    season, page = map(int, parts[3:5])
    item = await _load_title(parts[2])
    if (not item or not service.valid_selection(item, season, 1) or not _current_view()
            or not 1 <= page <= math.ceil(item.seasons[season - 1] / _EPISODES_PER_PAGE)):
        await call.answer(_EXPIRED, show_alert=True)
        return
    await call.answer()
    await _render_season_view(call.message, _uid_from(call), item, season, page)


@router.callback_query(F.data.startswith("mv:ms:"))
async def cb_mark_season_watched(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    if len(parts) not in (4, 5) or not all(n.isdecimal() for n in parts[3:]):
        await call.answer(_EXPIRED, show_alert=True)
        return
    slug, season = parts[2], int(parts[3])
    page = int(parts[4]) if len(parts) == 5 else 1
    item = await _load_title(slug)
    if not item or not service.valid_selection(item, season, 1) or not _current_view():
        await call.answer("فصل مورد نظر پیدا نشد.", show_alert=True)
        return
    uid = _uid_from(call)
    watched_set = await db.movie_watched_set(uid, slug)
    total_eps = item.seasons[season - 1]
    already_complete = service.is_season_complete(watched_set, item.seasons, season)
    await db.movie_set_season_watched(uid, slug, season, total_eps, not already_complete)
    await call.answer(
        f"تیک دیده‌شده کل فصل {season} برداشته شد"
        if already_complete
        else f"تمام {total_eps} قسمت فصل {season} دیده‌شده ثبت شد ✅"
    )
    await _render_season_view(call.message, uid, item, season, page)


@router.callback_query(F.data.startswith("mv:e:"))
async def cb_episode_card(call: CallbackQuery) -> None:
    selection = await _selection(call, call.data.split(":"))
    if not selection:
        return
    item, season, ep = selection
    await call.answer()
    await _render_episode_card(call.message, _uid_from(call), item, season, ep)


@router.callback_query(F.data.startswith("mv:wt:"))
async def cb_toggle_watched(call: CallbackQuery) -> None:
    selection = await _selection(call, call.data.split(":", 4))
    if not selection:
        return
    item, season, ep = selection
    uid = _uid_from(call)
    now_watched = await db.movie_toggle_watched(uid, item.slug, season, ep)
    await call.answer("به عنوان دیده‌شده ثبت شد ✅" if now_watched else "تیک دیده‌شده برداشته شد")
    if item.is_movie:
        await _render_title_card(call.message, uid, item, send_poster_if_new=False)
    else:
        await _render_episode_card(call.message, uid, item, season, ep)


@router.callback_query(F.data.startswith("mv:tr:"))
async def cb_trailer(call: CallbackQuery) -> None:
    parts = (call.data or "").split(":")
    if len(parts) not in (4, 5) or not all(x.isdecimal() for x in parts[3:]) or call.message is None:
        await call.answer(_EXPIRED, show_alert=True)
        return
    item = await _load_title(parts[2])
    season = int(parts[3])
    episode = int(parts[4]) if len(parts) == 5 else 0
    if (item is None or (len(parts) == 5 and not episode)
            or ((season or episode) and not service.valid_selection(item, season, episode or 1))):
        await call.answer(_EXPIRED, show_alert=True)
        return
    await call.answer("در حال پیدا کردن تریلر رسمی…")
    back = (
        f"mv:e:{item.slug}:{season}:{episode}"
        if episode
        else (f"mv:s:{item.slug}:{season}:1" if season else f"mv:t:{item.slug}")
    )
    retry = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تلاش دوباره", callback_data=call.data)],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data=back)],
    ])
    label = f"تریلر فصل {service.to_fa_digits(season)}" if season else "تریلر رسمی"
    if episode:
        label += f" قسمت {service.to_fa_digits(episode)}"
    base_caption = bidi_safe(f"🎬 <b>{html.escape(item.title_fa or item.title_en)}</b> — {label}")
    cache_id = f"trailer:{item.slug}:{season}" + (f":{episode}" if episode else "")
    key = db.file_cache_key(cache_id, "mp4-720p")

    async def deliver(job: Job) -> None:
        job.stage(2)
        result = await trailers.fetch_trailer(
            item,
            job.workdir,
            season=season,
            on_processing=lambda: job.stage(2),
            episode=episode,
        )
        caption = base_caption
        await job.advance(3)
        fid, kind = await send_path(
            job.message,
            result.path,
            display_name=f"{item.slug}_trailer.mp4",
            caption=caption,
            kind="video",
            allow_split=False,
        )
        await cache_sent(key, fid, kind)

    try:
        await run_job(call.message, _uid_from(call), label, deliver, cache_key=key, caption=base_caption)
    except PreviewModeIdle:
        await call.message.answer(ui_preview_notice_html(), parse_mode="HTML")
    except Exception as exc:
        log.warning("Movie trailer delivery failed (%s, season %s): %s", item.slug, season, exc)
        text = f"{label} در دسترس نیست."
        if isinstance(exc, trailers.TrailerUnavailable) and exc.watch_url:
            retry.inline_keyboard.insert(0, [InlineKeyboardButton(text="🎬 مشاهده تریلر", url=exc.watch_url)])
            text = f"{label} پیدا شد، اما دریافت مستقیم ویدیو ممکن نشد. می‌توانید آن را از دکمه زیر ببینید."
        await call.message.answer(
            step_card("🎬", "تریلر دریافت نشد", [text], "کمی بعد «تلاش دوباره» را بزنید یا به صفحهٔ اثر برگردید."),
            reply_markup=retry,
            parse_mode="HTML",
        )


@router.callback_query(F.data == "mv:fl")
async def cb_follow_list(call: CallbackQuery) -> None:
    await call.answer()
    items = await _load_follow_view(_uid_from(call))
    await _edit_card_or_send(call.message, _follow_list_html(items), reply_markup=_follow_list_kb(items))


@router.callback_query(F.data.startswith("mv:fi:"))
async def cb_follow_item(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    row = next((f for f in await db.movie_list_follows(uid) if f["slug"] == slug), None)
    if not row:
        await call.answer("این عنوان در لیست دنبال کردن شما نیست.", show_alert=True)
        return
    await call.answer()
    done = service.is_title_complete(await db.movie_watched_set(uid, slug), row.get("seasons") or ())
    await _edit_card_or_send(
        call.message,
        step_card("🔔", f"{html.escape(_display_title(row['title_fa'], row['title_en']))}{' ✅' if done else ''}", [
            f"◈ <b>نوع اثر:</b> {html.escape(row.get('kind') or 'سریال')}",
            f"◉ <b>وضعیت تماشا:</b> {'تکمیل‌شده ✅' if done else 'در حال پیگیری'}",
        ], "می‌توانید وارد صفحه اثر شوید یا آن را از لیست حذف کنید:"),
        reply_markup=_follow_item_kb(slug),
    )


@router.callback_query(F.data.startswith("mv:uf:"))
async def cb_unfollow_item(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    if await db.movie_is_following(uid, slug):
        await db.movie_follow_toggle(uid, slug)
    await call.answer("از لیست دنبال کردن حذف شد 🔕")
    items = await _load_follow_view(uid)
    await _edit_card_or_send(call.message, _follow_list_html(items), reply_markup=_follow_list_kb(items))


@router.callback_query(F.data == "mv:wh")
async def cb_watch_list(call: CallbackQuery) -> None:
    await call.answer()
    entries = await _load_watch_view(_uid_from(call))
    await _edit_card_or_send(call.message, _watch_list_html(entries), reply_markup=_watch_list_kb(entries))


@router.callback_query(F.data.startswith("mv:wi:"))
async def cb_watch_item(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    match = next(((e, done) for e, done in await _load_watch_view(uid) if e["slug"] == slug), None)
    if not match:
        await call.answer("این مورد در تاریخچه شما نیست.", show_alert=True)
        return
    entry, done = match
    await call.answer()
    loc = "فیلم سینمایی" if entry["season"] == 0 else f"فصل {entry['season']}، قسمت {entry['episode']}"
    next_ep = service.next_unwatched_episode(await db.movie_watched_set(uid, slug), entry["seasons"]) if entry.get("seasons") else None
    await _edit_card_or_send(
        call.message,
        with_signature(step_card("👁️", f"{html.escape(_display_title(entry['title_fa'], entry['title_en']))}{' ✅' if done else ''}", [
            f"◈ <b>آخرین مشاهده:</b> {loc}",
            f"🕒 <b>زمان ثبت:</b> <code>{html.escape(entry.get('watched_at') or '')}</code>",
            f"◉ <b>وضعیت کل اثر:</b> {'کاملاً دیده‌شده ✅' if done else 'در حال تماشا'}",
        ], "برای ادامه یا تماشای تریلر رسمی انتخاب کنید:")),
        reply_markup=_watch_item_kb(entry, next_ep=next_ep),
    )


@router.callback_query(F.data.startswith("mv:now:"))
async def cb_toggle_now_watching(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    uid = _uid_from(call)
    existing = await db.movie_watching_get(uid, item_key=slug)
    if existing:
        await db.movie_watching_remove(uid, int(existing["id"]))
        await call.answer("از لیست «در حال تماشا» حذف شد 📺")
    else:
        season, episode = 0, 0
        if not item.is_movie:
            nxt = service.next_unwatched_episode(await db.movie_watched_set(uid, slug), item.seasons) if item.seasons else None
            season, episode = nxt if nxt else (1, 1)
        await db.movie_watching_add(uid, slug, _display_title(item.title_fa, item.title_en), item.kind, season=season, episode=episode)
        await call.answer("به لیست «در حال تماشا» اضافه شد 📺")
    await _render_title_card(call.message, uid, item, send_poster_if_new=False)


@router.callback_query(F.data == "mv:watching")
async def cb_now_watching_list(call: CallbackQuery) -> None:
    await call.answer()
    rows = await db.movie_watching_list(_uid_from(call))
    await _edit_card_or_send(call.message, _now_watching_list_html(rows), reply_markup=_now_watching_list_kb(rows))


@router.callback_query(F.data.startswith("mv:nwi:"))
async def cb_now_watching_item(call: CallbackQuery) -> None:
    try:
        entry_id = int(call.data.split(":", 2)[2])
    except (IndexError, ValueError):
        await call.answer("شناسه این اثر نامعتبر است.", show_alert=True)
        return
    row = await db.movie_watching_get(_uid_from(call), entry_id=entry_id)
    if not row:
        await call.answer("این مورد در لیست در حال تماشا نیست.", show_alert=True)
        return
    await call.answer()
    await _edit_card_or_send(
        call.message,
        with_signature(step_card("📺", html.escape(row["title"]), [
            f"◈ <b>نوع اثر:</b> {html.escape(row.get('media_type') or '')}",
            f"◉ <b>موقعیت ذخیره‌شده:</b> {_now_watching_loc(row)}",
            f"🕒 <b>آخرین بروزرسانی:</b> <code>{html.escape(row.get('updated_at') or '')}</code>",
        ], "وارد صفحه اثر شوید یا آن را از لیست حذف کنید:")),
        reply_markup=_now_watching_item_kb(row),
    )


@router.callback_query(F.data.startswith("mv:nwrm:"))
async def cb_now_watching_remove(call: CallbackQuery) -> None:
    uid = _uid_from(call)
    try:
        entry_id = int(call.data.split(":", 2)[2])
    except (IndexError, ValueError):
        await call.answer("شناسه این اثر نامعتبر است.", show_alert=True)
        return
    removed = await db.movie_watching_remove(uid, entry_id)
    await call.answer("از لیست در حال تماشا حذف شد 📺" if removed else "این مورد پیدا نشد.", show_alert=not removed)
    rows = await db.movie_watching_list(uid)
    await _edit_card_or_send(call.message, _now_watching_list_html(rows), reply_markup=_now_watching_list_kb(rows))

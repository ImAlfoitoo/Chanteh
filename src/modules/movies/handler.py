"""Beginner Persian discovery and Telegram delivery for «🎬 فیلم و سریال».

Strict invariants:
  - ReplyKeyboard only holds Back/Home; actions and explicit version choice are inline.
  - Every inline button has style=None and callback_data <= 64 UTF-8 bytes.
  - Non-nested <blockquote> glass cards with bidi_safe() isolation.
  - All CopyTextButton usages go strictly through utils.bot_ui.safe_copy_btn().
  - All user state (catalog cache, community votes, watched checkmarks, follows, requests) persisted in SQLite WAL.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import math
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
)

from core.config import settings
from core.handlers import back as core_back, clear_state, register_back
from core.keyboards import BTN_MOVIES, MENU_TEXTS, grid
from database import db
from modules.movies import catalog, providers, ranking, runtime, service, trailers
from utils import limit_bypass
from utils.bot_ui import (
    format_error_reply,
    bidi_safe,
    get_ctx_payload,
    job_workdir,
    register_ctx_payload,
    safe_copy_btn,
    safe_edit_text,
    step_card,
    ui_preview_notice_html,
)
from utils.job_queue import Job, cache_sent, progress, run_job
from utils.queue_manager import PreviewModeIdle, run_limited
from utils.tg_files import human_size, send_path, with_signature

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
_EXPIRED = "این انتخاب دیگر معتبر نیست. صفحهٔ اثر را دوباره باز کنید."
_ACTIVE_VIEWS: dict[tuple[int, int], tuple[str, object]] = {}
_VIEW: ContextVar[tuple | None] = ContextVar("movies_view", default=None)


@router.callback_query.middleware()
async def _latest_view(handler, event: CallbackQuery, data: dict):
    """A slow lookup must never overwrite a newer screen on the same Telegram message."""
    msg = event.message
    key = (getattr(getattr(msg, 'chat', None), 'id', None), getattr(msg, 'message_id', None))
    if not all(isinstance(n, int) for n in key) or (event.data or '').startswith(('mv:rt:', 'mv:rq:')):
        return await handler(event, data)
    marker = (event.data, object())
    if key in _ACTIVE_VIEWS and _ACTIVE_VIEWS[key][0] == event.data:
        await event.answer('این درخواست در حال انجام است.')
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
    """Contextual actions are inline; the persistent keyboard only navigates."""
    return grid([], placeholder="نام فیلم را بنویسید یا دکمه‌ای را بزنید…")


async def _version_mode(uid: int) -> str:
    value = await db.pref_get(uid, "movie_version")
    return value if value in (service.CENSORSHIP_UNCENSORED, service.CENSORSHIP_CENSORED) else ""


def _version_line(mode: str) -> str:
    badge = service.censorship_badge_label(mode)
    return f"<b>نسخه درخواستی:</b> {badge}" if badge else "<b>اول نوع نسخه را انتخاب کنید:</b> بدون سانسور یا با سانسور."


def _version_row(mode: str = "", *, prefix: str = "mv:ver") -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(
        text=("✓ " if mode == value else "") + label, callback_data=f"{prefix}:{code}",
    ) for code, value, label in (
        ("u", service.CENSORSHIP_UNCENSORED, "🔓 نسخه بدون سانسور"),
        ("c", service.CENSORSHIP_CENSORED, "🛡️ نسخه با سانسور"),
    )]


def _version_code(mode: str) -> str:
    return {service.CENSORSHIP_UNCENSORED: 'u', service.CENSORSHIP_CENSORED: 'c'}.get(mode, '')


def _episode_back(slug: str, season: int, episode: int) -> str:
    if not season:
        return f"mv:t:{slug}"
    page = (episode - 1) // _EPISODES_PER_PAGE + 1
    return f"mv:s:{slug}:{season}:{page}"


async def _selection(call: CallbackQuery, parts: list[str]) -> tuple[service.TitleItem, int, int] | None:
    """Never coerce invalid coordinates into a movie or a different season."""
    if call.message and len(parts) >= 5 and all(n.isdecimal() for n in parts[3:5]):
        item = await _load_title(parts[2])
        season, episode = int(parts[3]), int(parts[4])
        if item and service.valid_selection(item, season, episode) and _current_view():
            return item, season, episode
    await call.answer(_EXPIRED, show_alert=True)
    return None


async def _browse_filters(uid: int, state: FSMContext | None = None) -> dict:
    data = await state.get_data() if state is not None else {}
    filters = dict(data.get("movie_filters") or {})
    if "censorship" not in filters:
        filters["censorship"] = await _version_mode(uid) or None
    return filters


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


async def _load_title(slug: str) -> service.TitleItem | None:
    cached = await db.movie_cache_get(slug)
    if not cached:
        pool = [*service._SEARCH_MEMORY.values(), *service._TRENDING_SWR_POOL.get("items", [])]
        item = next((item for item in pool if item.slug == slug), None)
        if item is None:
            item = next((item for item in catalog.curated_titles() if item.slug == slug), None)
        if item:
            await db.movie_cache_upsert(item.to_cache_dict())
        return item
    return service.TitleItem.from_cache_dict(cached)


async def _edit_card_or_send(
    msg: Message | None,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    prefer_caption: bool = False,
) -> None:
    """Safely update either a text card or a poster photo message without Telegram API edit errors."""
    if msg is None or not _current_view():
        return
    is_photo = bool(getattr(msg, "photo", None))
    if is_photo:
        if len(text) <= 1024 and hasattr(msg, "edit_caption"):
            try:
                await msg.edit_caption(caption=text, reply_markup=reply_markup, parse_mode="HTML")
                return
            except Exception as exc:
                if 'message is not modified' in str(exc).lower():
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
            await send_fn(recipient, card, parse_mode='HTML')
        except Exception as exc:
            log.debug('Archive notification failed: %s', type(exc).__name__)


# ---------- Inline Keyboard Builders (Strictly Neutral style=None, callback_data <= 64 bytes) ----------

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

_CENSORSHIP_CODE_MAP: dict[str, tuple[str, str]] = {
    "a": ("all", "همه"),
    "u": (service.CENSORSHIP_UNCENSORED, "🔓 بدون سانسور"),
    "c": (service.CENSORSHIP_CENSORED, "🛡️ با سانسور"),
}


def _kind_icon(kind: str) -> str:
    if kind == "سریال":
        return "📺"
    if kind == "انیمه":
        return "🎌"
    return "🎬"


def _format_result_button_label(item: service.TitleItem, *, completed: bool = False) -> str:
    """Build a crisp, scannable button label: `{icon} {title} ({year}) ⭐{imdb} ✅` without clipping badges."""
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
                InlineKeyboardButton(text="محبوب‌ها و ترندها", callback_data="mv:trend"),
                InlineKeyboardButton(text="جستجوی نام", callback_data="mv:search"),
            ],
            [
                InlineKeyboardButton(text="فیلم‌های ترند", callback_data="mv:flt:k:m"),
                InlineKeyboardButton(text="سریال‌های ترند", callback_data="mv:flt:k:s"),
                InlineKeyboardButton(text="انیمه‌های ترند", callback_data="mv:flt:k:a"),
            ],
            [InlineKeyboardButton(text="جستجوی پیشرفته و فیلترها", callback_data="mv:flt:menu")],
            [InlineKeyboardButton(text="در حال تماشا", callback_data="mv:watching"),
             InlineKeyboardButton(text="دیده‌شده‌ها و دنبال‌شده‌ها", callback_data="mv:library")],
            [InlineKeyboardButton(text="افزودن به آرشیو", callback_data="mv:req:again")],
        ]
    )


@router.callback_query(F.data == "mv:library")
async def cb_library(call: CallbackQuery) -> None:
    await call.answer()
    await _edit_card_or_send(call.message, with_signature(step_card("🎬", "فهرست‌های من", [
        "کدام فهرست را می‌خواهید ببینید؟"])), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="دیده‌شده‌ها", callback_data="mv:wh"),
         InlineKeyboardButton(text="دنبال‌شده‌ها", callback_data="mv:fl")],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")],
    ]))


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


def _eras() -> dict[str, str]:
    year = datetime.now(timezone.utc).year
    return {"1888-2009": "کلاسیک • ۱۸۸۸ تا ۲۰۰۹", "2010-2020": "۲۰۱۰ تا ۲۰۲۰",
            f"2021-{year}": f"جدید • ۲۰۲۱ تا {service.to_fa_digits(year)}"}


def _filter_menu_kb(filters: dict | None = None, *, panel: str = "main") -> InlineKeyboardMarkup:
    filters = filters or {}
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text=("✓ " if filters.get("kind") == kind else "") + label,
                                 callback_data=f"mv:flt:type:{code}")
            for code, (kind, label) in _KIND_CODE_MAP.items()
        ],
        _version_row(filters.get("censorship") or "", prefix="mv:flt:c"),
    ]
    genre_btns = [
        InlineKeyboardButton(text=_GENRE_BTN_LABELS.get(code, fa), callback_data=f"mv:flt:g:{code}")
        for code, fa in service.GENRE_FILTER_CODES
    ]
    if panel == "genres":
        rows = [[InlineKeyboardButton(text="همه ژانرها", callback_data="mv:flt:g:all")]]
        for i in range(0, len(genre_btns), 2):
            rows.append(genre_btns[i:i + 2])
    elif panel == "years":
        def year_button(code: str, label: str) -> InlineKeyboardButton:
            mark = "✓ " if (filters.get("year_spec") or "all") == code else ""
            return InlineKeyboardButton(text=mark + label, callback_data=f"mv:flt:y:{code}")

        eras = _eras()
        rows = [[year_button("all", "همه سال‌ها")]]
        rows.extend([year_button(code, label)] for code, label in eras.items())
        years = [year_button(code, label) for code, label in service.YEAR_FILTER_SPECS if code not in eras]
        rows.extend(years[i:i + 3] for i in range(0, len(years), 3))
    elif panel in _CHOICE_PANELS:
        key, field, options = _CHOICE_PANELS[panel]
        choices = [InlineKeyboardButton(text=("✓ " if str(filters.get(field)) == code else "") + label,
                                        callback_data=f"mv:flt:{key}:{code}")
                   for code, label in options.items()]
        rows = [choices[i:i + 2] for i in range(0, len(choices), 2)]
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
        rows.append([InlineKeyboardButton(text="⭐ حداقل امتیاز", callback_data="mv:flt:ratings"),
                     InlineKeyboardButton(text="🎌 ویژگی‌های انیمه", callback_data="mv:flt:anime")])
        rows.append([InlineKeyboardButton(text="⏱ مدت زمان", callback_data="mv:flt:runtime"),
                     InlineKeyboardButton(text="📡 وضعیت پخش", callback_data="mv:flt:status")])
    rows.append(
        [
            InlineKeyboardButton(text="✅ نمایش نتایج", callback_data="mv:flt:apply"),
            InlineKeyboardButton(text="🧹 پاک‌کردن فیلترها", callback_data="mv:flt:clear"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:flt:menu" if panel != "main" else "mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _trending_results_kb(
    items: list[tuple[service.TitleItem, bool]],
    *,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for it, completed in items:
        lbl = _format_result_button_label(it, completed=completed)
        rows.append([InlineKeyboardButton(text=lbl, callback_data=f"mv:t:{it.slug}")])
    if extra_rows:
        rows.extend(extra_rows)
    rows.append(
        [
            InlineKeyboardButton(text="🎛 تغییر فیلترها", callback_data="mv:flt:menu"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_results_kb(items: list[tuple[service.TitleItem, bool]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for it, completed in items:
        lbl = _format_result_button_label(it, completed=completed)
        rows.append([InlineKeyboardButton(text=lbl, callback_data=f"mv:t:{it.slug}")])
    rows.append(
        [
            InlineKeyboardButton(text="🔥 محبوب‌ها و ترندها", callback_data="mv:trend"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _slot_rows(item, mode, available, season=0, episode=0, scores=None, *, offer_auto=True):
    """Only a playable movie or episode can request the matching sources."""
    if not service.valid_selection(item, season, episode):
        return []
    target = f'{item.slug}:{season}:{episode}'
    rows = []
    if episode:
        rows.append([InlineKeyboardButton(text='🎬 تریلر قسمت', callback_data=f'mv:tr:{target}')])
    code = _version_code(mode)
    if not code:
        if item.is_movie and offer_auto:
            rows.append([InlineKeyboardButton(text='📥 دریافت از بهترین منبع', callback_data=f'mv:auto:{target}:a')])
        return rows
    dub_keys = ranking.rank_provider_keys(
        [k for k in ranking.DUB_BASE if k in available and available[k] and providers.eligible(item, k)],
        stats=scores, item=item, mode=mode,
    )
    if offer_auto:
        rows.append([InlineKeyboardButton(text='📥 دریافت از بهترین منبع', callback_data=f'mv:auto:{target}:{code}')])
    for key in dub_keys:
        label = '🎙 دیدن با دوبله تهران دابشو' if key == 'tehran_dubshow' else '🎙 دیدن با دوبله سورن'
        rows.append([InlineKeyboardButton(text=label, callback_data=f'mv:link:{target}:{key}:{code}')])
    return rows


def _title_detail_kb(
    item: service.TitleItem,
    *,
    following: bool,
    watched_set: set[tuple[int, int]],
    likes: int,
    dislikes: int,
    user_vote: int,
    censorship_mode: str = "",
    currently_watching: bool = False,
    available=(),
    provider_scores=None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    rows.append([InlineKeyboardButton(text="🎬 تریلر", callback_data=f"mv:tr:{item.slug}:0")])
    if item.is_movie:
        rows.append(_version_row(censorship_mode, prefix=f"mv:tv:{item.slug}"))
        rows.extend(_slot_rows(item, censorship_mode, available, scores=provider_scores))
        movie_done = service.is_episode_watched(watched_set, 0, 0)
        toggle_lbl = "↩️ حذف تیک دیده‌شده" if movie_done else "✅ دیدم"
        rows.append(
            [
                InlineKeyboardButton(text=toggle_lbl, callback_data=f"mv:wt:{item.slug}:0:0"),
            ]
        )
    else:
        # 1-tap Continue Watching (next unwatched episode) when the user has already started watching
        if watched_set:
            nxt = service.next_unwatched_episode(watched_set, item.seasons)
            if nxt is not None:
                ns, ne = nxt
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"▶️ ادامه تماشا (فصل {ns} قسمت {ne})",
                            callback_data=f"mv:e:{item.slug}:{ns}:{ne}",
                        )
                    ]
                )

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
        callback_data=f"mv:now:{item.slug}")])
    like_lbl = f"👍 پسندیدم ✓ ({likes})" if user_vote == 1 else f"👍 پسندیدم ({likes})"
    dislike_lbl = f"👎 نپسندیدم ✓ ({dislikes})" if user_vote == -1 else f"👎 نپسندیدم ({dislikes})"
    rows.append(
        [
            InlineKeyboardButton(text=like_lbl, callback_data=f"mv:lk:{item.slug}"),
            InlineKeyboardButton(text=dislike_lbl, callback_data=f"mv:dk:{item.slug}"),
        ]
    )

    follow_lbl = "🔕 لغو دنبال کردن" if following else "🔔 دنبال کردن"
    if item.is_movie or any(item.seasons):
        rows.append([InlineKeyboardButton(text="🔄 به‌روزرسانی اطلاعات", callback_data=f"mv:reload:{item.slug}")])
    rows.append(
        [
            InlineKeyboardButton(text=follow_lbl, callback_data=f"mv:f:{item.slug}"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:results"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _season_episodes_kb(
    item: service.TitleItem,
    season: int,
    page: int,
    watched_set: set[tuple[int, int]],
    censorship_mode: str = "",
) -> InlineKeyboardMarkup:
    total_eps = item.seasons[season - 1]
    total_pages = max(1, math.ceil(total_eps / _EPISODES_PER_PAGE))
    page = max(1, min(page, total_pages))
    start_ep = (page - 1) * _EPISODES_PER_PAGE + 1
    end_ep = min(total_eps, start_ep + _EPISODES_PER_PAGE - 1)

    rows = [
        [InlineKeyboardButton(text="🎬 تریلر فصل", callback_data=f"mv:tr:{item.slug}:{season}")],
        _version_row(censorship_mode, prefix=f"mv:sv:{item.slug}:{season}:{page}"),
    ]
    ep_btns: list[InlineKeyboardButton] = []
    for ep in range(start_ep, end_ep + 1):
        done = service.is_episode_watched(watched_set, season, ep)
        ep_num_fa = service.to_fa_digits(ep)
        lbl = f"قسمت {ep_num_fa} ✅" if done else f"قسمت {ep_num_fa}"
        code = _version_code(censorship_mode) or 'a'
        ep_btns.append(InlineKeyboardButton(text=lbl, callback_data=f"mv:e:{item.slug}:{season}:{ep}:{code}"))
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
    mark_all_lbl = "↩️ حذف تیک کل فصل" if season_done else "✅ علامت‌گذاری کل فصل"
    rows.append([InlineKeyboardButton(text=mark_all_lbl, callback_data=f"mv:ms:{item.slug}:{season}:{page}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت به اثر", callback_data=f"mv:t:{item.slug}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _episode_delivery_kb(
    item: service.TitleItem,
    season: int,
    ep: int,
    *,
    sources: list[service.MediaSource],
    selected_idx: int,
    watched: bool,
    censorship_mode: str = "",
    options: list[list[InlineKeyboardButton]] | None = None,
    total_portals: int = 1,
    source_offset: int = 0,
    offer_request: bool = False,
) -> InlineKeyboardMarkup:
    back_cb = _episode_back(item.slug, season, ep)
    rows = list(options or [])
    c_code = _version_code(censorship_mode)
    if item.is_movie:
        rows.insert(0, [InlineKeyboardButton(text="🎬 تریلر", callback_data=f"mv:tr:{item.slug}:0")])
    if item.is_movie or not c_code:
        rows.insert(1, _version_row(censorship_mode, prefix=f"mv:cf:{item.slug}:{season}:{ep}"))

    if sources:
        # Quality selector rows showing quality, dub/sub icon, and approximate file size
        selected_src = sources[selected_idx]
        sel_q = selected_src.quality
        by_q: list[tuple[str, service.MediaSource]] = []
        seen_q: set[str] = set()
        for s in sources:
            q = s.quality
            if q and q not in seen_q:
                seen_q.add(q)
                by_q.append((q, s))

        q_btns: list[InlineKeyboardButton] = []
        for q, rep_src in by_q[:4]:
            a_ic = "🎙️" if rep_src.audio_tag == service.AUDIO_DUB else ("📝" if rep_src.audio_tag == service.AUDIO_SUB else "🔊")
            sz = service.format_approx_size(rep_src.size_bytes, rep_src.size_label)
            prefix = "▸" if q == sel_q else "📺"
            q_lbl = f"{prefix} {q} · {a_ic} · {sz}" if sz else f"{prefix} {q} · {a_ic}"
            q_cb = f"mv:q:{item.slug}:{season}:{ep}:{_source_token(rep_src)}:{c_code}"
            q_btns.append(InlineKeyboardButton(text=q_lbl[:32], callback_data=q_cb))
        cols = 2 if any(len(b.text) > 16 for b in q_btns) else 4
        for i in range(0, len(q_btns), cols):
            rows.append(q_btns[i : i + cols])

        # Optional alternative source — shown ONLY as a simple request button, never a mirror dump.
        if total_portals > 1:
            next_off = (source_offset + 1) % max(1, total_portals)
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🔄 تغییر منبع",
                        callback_data=f"mv:src:{item.slug}:{season}:{ep}:{next_off}:{c_code}",
                    )
                ]
            )

        deliver_idx = _source_token(selected_src)
        # Strictly inside Telegram: ONLY the 2 clean delivery buttons
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎬 پخش ویدیو",
                    callback_data=f"mv:pv:{item.slug}:{season}:{ep}:{deliver_idx}",
                ),
                InlineKeyboardButton(
                    text="📁 فایل دانلود",
                    callback_data=f"mv:pf:{item.slug}:{season}:{ep}:{deliver_idx}",
                ),
            ]
        )
    elif offer_request:
        rows.append([InlineKeyboardButton(text="➕ درخواست افزودن به آرشیو", callback_data=f"mv:rq:{item.slug}")])

    watch_toggle_lbl = "↩️ حذف تیک دیده‌شده" if watched else "✅ علامت‌گذاری به عنوان دیده‌شده"
    rows.append([InlineKeyboardButton(text=watch_toggle_lbl, callback_data=f"mv:wt:{item.slug}:{season}:{ep}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _delivery_retry_kb(
    slug: str,
    season: int,
    ep: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="📺 انتخاب کیفیت یا منبع دیگر", callback_data=f"mv:e:{slug}:{season}:{ep}")],
    ]
    rows.append(
        [
            InlineKeyboardButton(text="👁️ دیده‌شده‌ها", callback_data="mv:wh"),
            InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"mv:e:{slug}:{season}:{ep}"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _source_token(source: service.MediaSource) -> str:
    return hashlib.sha256(f"{source.url}|{source.quality}|{source.effective_censorship}".encode()).hexdigest()[:10]


def _feedback_kb(token: str, user_vote: int = 0) -> InlineKeyboardMarkup:
    """Compact post-delivery rating row + one-tap source switch (both callbacks carry the ctx token)."""
    up = "👍 عالی بود ✓" if user_vote == 1 else "👍 عالی بود"
    down = "👎 ضعیف بود ✓" if user_vote == -1 else "👎 ضعیف بود"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=up, callback_data=f"mv:rt:{token}:p"),
            InlineKeyboardButton(text=down, callback_data=f"mv:rt:{token}:n"),
        ],
        [InlineKeyboardButton(text="🔄 تغییر منبع", callback_data=f"mv:alt:{token}")],
    ])


async def _send_feedback(
    message: Message | None,
    uid: int,
    *,
    slug: str,
    season: int,
    episode: int,
    provider_key: str,
    c_code: str,
    portal_name: str = "",
) -> None:
    """Ask how the delivered file/dub was; the answer self-ranks providers in SQLite."""
    if message is None or not provider_key:
        return
    token = register_ctx_payload(uid, {
        "slug": slug, "season": season, "episode": episode,
        "provider": provider_key, "c_code": c_code, "portal_name": portal_name,
    })
    try:
        await message.answer(
            step_card("⭐", "کیفیت این نسخه چطور بود؟", ["◈ نظرتان در رتبه‌بندی خودکار منابع اثر می‌گذارد؛ برای نسخهٔ دیگر «تغییر منبع» را بزنید."]),
            reply_markup=_feedback_kb(token),
            parse_mode="HTML",
        )
    except Exception:
        log.debug("movie feedback prompt failed", exc_info=True)


def _follow_list_kb(items: list[tuple[dict, bool]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for row, completed in items:
        mark = " ✅" if completed else ""
        lbl = f"🔔 {_display_title(row['title_fa'], row['title_en'])}{mark}"
        rows.append([InlineKeyboardButton(text=lbl[:64], callback_data=f"mv:fi:{row['slug']}")])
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


def _watch_list_kb(entries: list[tuple[dict, bool]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for entry, completed in entries:
        mark = " ✅" if completed else ""
        loc = f"فصل {entry['season']} قسمت {entry['episode']}" if entry["season"] > 0 else "نسخه کامل"
        q_part = f" [{entry['quality']}]" if entry.get("quality") else ""
        lbl = f"👁️ {entry['title_fa']} · {loc}{q_part}{mark}"
        rows.append([InlineKeyboardButton(text=lbl[:64], callback_data=f"mv:wi:{entry['slug']}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _watch_item_kb(entry: dict, *, next_ep: tuple[int, int] | None = None) -> InlineKeyboardMarkup:
    slug = entry["slug"]
    season = int(entry.get("season") or 0)
    if next_ep is not None:
        ns, ne = next_ep
        jump_cb = f"mv:e:{slug}:{ns}:{ne}"
        jump_lbl = f"▶️ ادامه (فصل {ns} قسمت {ne})"
    else:
        jump_cb = f"mv:s:{slug}:{season}:1" if season > 0 else f"mv:e:{slug}:0:0"
        jump_lbl = f"▶️ ادامه از فصل {season}" if season > 0 else "▶️ تماشا / دانلود فیلم"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📂 صفحه اصلی اثر", callback_data=f"mv:t:{slug}"),
                InlineKeyboardButton(text=jump_lbl[:32], callback_data=jump_cb),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:wh")],
        ]
    )


def _now_watching_loc(row: dict) -> str:
    if row.get("media_type") == "فیلم" or not row.get("season"):
        return "نسخه کامل فیلم"
    return f"فصل {row['season']} قسمت {row['episode']}"


def _now_watching_list_html(rows: list[dict]) -> str:
    if not rows:
        return with_signature(
            step_card(
                "📺",
                "در حال تماشای من",
                [
                    "◈ آثاری که از صفحه آن‌ها «📺 افزودن به در حال تماشا» را بزنید، اینجا ذخیره می‌شوند.",
                    "",
                    "○ هنوز اثری در این لیست نیست؛ از بخش «🔍 جستجو» یک اثر را انتخاب کنید.",
                ],
            )
        )
    return with_signature(
        step_card(
            "📺",
            "در حال تماشای من",
            [
                "◈ آثار ذخیره‌شده شما برای ادامه تماشا در یک جا.",
                f"◉ تعداد آثار در لیست شما: <code>{len(rows)}</code>",
            ],
            "برای ادامه تماشا یا مدیریت هر اثر روی آن کلیک کنید:",
        )
    )


def _now_watching_list_kb(rows: list[dict]) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    for row in rows:
        lbl = f"📺 {row['title']} · {_now_watching_loc(row)}"
        buttons.append([InlineKeyboardButton(text=lbl[:64], callback_data=f"mv:nwi:{row['id']}")])
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _now_watching_item_kb(row: dict) -> InlineKeyboardMarkup:
    slug = row["item_key"]
    season = int(row.get("season") or 0)
    episode = int(row.get("episode") or 0)
    jump_cb = f"mv:e:{slug}:{season}:{episode}" if season > 0 else f"mv:e:{slug}:0:0"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📂 صفحه اصلی اثر", callback_data=f"mv:t:{slug}"),
                InlineKeyboardButton(text="▶️ ادامه تماشا", callback_data=jump_cb),
            ],
            [InlineKeyboardButton(text="🗑️ حذف از در حال تماشا", callback_data=f"mv:nwrm:{row['id']}")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:watching")],
        ]
    )


# ---------- Glass Card Renderers ----------


def _entry_card_html() -> str:
    return with_signature(step_card("🎬", "فیلم و سریال", [
        "<b>کاربرد:</b> پیدا کردن فیلم، سریال و انیمه",
        "<b>الان چه بفرستید:</b> نام اثر به فارسی یا انگلیسی",
        "<b>مثال:</b> بریکینگ بد یا <code>Interstellar</code>",
        "<b>خروجی:</b> مشخصات اثر، تریلر و نسخه‌های موجود",
        "<b>محدودیت دریافت:</b> تا ۵۰۰ مگابایت در تلگرام",
    ], "برای شروع نام اثر را بفرستید."))


def _title_card_html(
    item: service.TitleItem,
    *,
    following: bool,
    watched_set: set[tuple[int, int]],
    likes: int,
    dislikes: int,
    compact_for_photo: bool = False,
    censorship_mode: str = "",
    available=(),
) -> str:
    completed = service.is_title_complete(watched_set, item.seasons)
    done_suffix = " ✅" if completed else ""
    heading = f"{html.escape(_display_title(item.title_fa, item.title_en))}{done_suffix}"

    meta_parts = [f"<b>نوع:</b> {html.escape(item.kind)}"]
    if item.year:
        meta_parts.append(f"<b>سال:</b> <code>{html.escape(item.year)}</code>")
    if item.imdb_rating:
        meta_parts.append(f"⭐ <b>امتیاز:</b> <code>{html.escape(item.imdb_rating)}</code>")

    lines: list[str] = ["◈ " + "  |  ".join(meta_parts)]
    if item.genres:
        lines.append(f"◉ <b>ژانر:</b> {html.escape(item.genres)}")

    if item.is_movie:
        archive_info = "نسخه سینمایی"
        lines.append(_version_line(censorship_mode))
        prompt = ("برای بررسی فایل این نسخه، دکمهٔ دریافت را بزنید." if censorship_mode else
                  "نسخهٔ دلخواه را انتخاب کنید.")
    else:
        total_eps = sum(item.seasons)
        watched_eps = sum(service.season_progress(watched_set, item.seasons, s)[0] for s in range(1, len(item.seasons) + 1))
        archive_info = f"{sum(n > 0 for n in item.seasons)} فصل ({total_eps} قسمت)"
        prompt = "برای دیدن تریلر فصل و فهرست قسمت‌ها، فصل را انتخاب کنید."
        if watched_eps > 0:
            archive_info += f" · دیده‌شده: {watched_eps}/{total_eps}"
        if not total_eps:
            archive_info = "فهرست فصل‌ها هنوز در دسترس نیست."
            prompt = "کمی بعد «بررسی دوبارهٔ فصل‌ها» را بزنید."

    status_bits = [f"📁 {archive_info}"]
    if not item.is_movie and any(src.audio_tag == service.AUDIO_DUB and src.is_direct_media
                                 and service.valid_selection(item, src.season, src.episode) for src in item.sources):
        status_bits.append("🎙️ دوبله فارسی برای برخی قسمت‌ها")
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
        return with_signature(
            step_card(
                "🔔",
                "آثار دنبال‌شده شما",
                [
                    "◈ هر فیلم، سریال یا انیمه‌ای را که دنبال کنید به‌صورت دائمی در حساب شما ذخیره می‌شود.",
                    "",
                    "○ در حال حاضر لیستی فعال ندارید؛ از بخش «🔍 جستجو» یک اثر را دنبال کنید.",
                ],
            )
        )
    return with_signature(
        step_card(
            "🔔",
            "آثار دنبال‌شده شما",
            [
                "◈ آثار دنبال‌شده شما (آثار تکمیل‌شده با نشان ✅ مشخص شده‌اند).",
                f"◉ تعداد آثار فعال در لیست شما: <code>{len(items)}</code>",
            ],
            "برای مشاهده وضعیت یا مدیریت اعلان روی هر اثر کلیک کنید:",
        )
    )


def _watch_list_html(entries: list[tuple[dict, bool]]) -> str:
    if not entries:
        return with_signature(
            step_card(
                "👁️",
                "فیلم و سریال‌هایی که دیدم",
                [
                    "◈ هر فیلم یا قسمتی که دریافت کنید یا تیک دیده‌شده بزنید، اینجا به‌صورت دائمی ثبت می‌شود.",
                    "",
                    "○ هنوز موردی ثبت نشده است؛ از بخش «🔍 جستجو» یک اثر را انتخاب کنید.",
                ],
            )
        )
    return with_signature(
        step_card(
            "👁️",
            "فیلم و سریال‌هایی که دیدم",
            [
                "◈ تاریخچه تماشا و پیشرفت شما (آثار کاملاً دیده‌شده با ✅ مشخص شده‌اند).",
                f"◉ تعداد آثار ثبت‌شده: <code>{len(entries)}</code>",
            ],
            "برای ادامه یا بازگشت به صفحه اثر روی هر مورد کلیک کنید:",
        )
    )


def _dedupe_watch_history(rows: list[dict]) -> list[dict]:
    """Keep the most recent watch entry per unique `slug` while preserving newest-first order."""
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
        done = service.is_title_complete(wset, row.get("seasons") or ())
        out.append((row, done))
    return out


async def _load_watch_view(uid: int) -> list[tuple[dict, bool]]:
    raw = await db.movie_watch_history(uid, limit=60)
    unique = _dedupe_watch_history(raw)[:20]
    out: list[tuple[dict, bool]] = []
    for row in unique:
        wset = await db.movie_watched_set(uid, row["slug"])
        done = service.is_title_complete(wset, row.get("seasons") or ())
        out.append((row, done))
    return out


# ---------- Entry & Reply Handlers ----------


async def _show_menu(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(MoviesSG.menu)
    await message.answer("🎬 فیلم و سریال", reply_markup=movies_menu_kb())
    await message.answer(_entry_card_html(), reply_markup=_search_discover_kb(), parse_mode="HTML")


register_back(MoviesSG.menu, core_back)
register_back(MoviesSG.search, _show_menu)
register_back(MoviesSG.filter_title, _show_menu)
register_back(MoviesSG.request, _show_menu)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_menu(message, state)


async def _search_menu_kb(uid: int) -> InlineKeyboardMarkup:
    recent = await db.movie_search_list(uid)
    rows = [[InlineKeyboardButton(text="🕘 " + bidi_safe(row["query"][:55]), callback_data=f"mv:rh:{row['id']}")]
            for row in recent]
    if recent:
        rows.append([InlineKeyboardButton(text="🗑 پاک کردن تاریخچه", callback_data="mv:rh:clear")])
    rows.append([InlineKeyboardButton(text="جستجوی پیشرفته و فیلترها", callback_data="mv:flt:menu"),
                 InlineKeyboardButton(text="محبوب‌ها و ترندها", callback_data="mv:trend")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_intro(has_history: bool) -> str:
    return with_signature(step_card("🔍", "جستجوی نام", [
        "نام اثر را فارسی، انگلیسی یا فینگلیش بفرستید.",
        "مثال: <code>Interstellar</code> یا <code>بریکینگ بد</code>",
        "🕘 آخرین جستجوها: برای تکرار، نام ذخیره‌شده را بزنید." if has_history else "هنوز جستجویی ذخیره نشده است.",
    ]))


async def _show_search(message: Message, uid: int, state: FSMContext) -> None:
    await state.set_state(MoviesSG.search)
    await state.update_data(movie_filters={}, movie_snapshot=None, pending_movie_query=None)
    kb = await _search_menu_kb(uid)
    has_history = kb.inline_keyboard[0][0].callback_data.startswith("mv:rh:")
    await message.answer(_search_intro(has_history), reply_markup=kb, parse_mode="HTML")


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_SEARCH)
async def pick_search(message: Message, state: FSMContext) -> None:
    await _show_search(message, _uid_from(message), state)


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
    await state.update_data(movie_filters={}, movie_snapshot=None, pending_movie_query=None)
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
        await state.update_data(movie_filters={}, movie_snapshot=None, pending_movie_query=None)
        await _perform_search(call.message, _uid_from(call), query, state=state)


@router.callback_query(F.data.startswith("mv:ver:"))
async def cb_choose_version(call: CallbackQuery, state: FSMContext) -> None:
    code = (call.data or "").rsplit(":", 1)[-1]
    if code not in ("u", "c"):
        await call.answer("یکی از دو نسخه را انتخاب کنید.")
        return
    mode, label = _CENSORSHIP_CODE_MAP[code]
    uid = _uid_from(call)
    await db.pref_set(uid, "movie_version", mode)
    data = await state.get_data()
    await state.update_data(movie_snapshot=None, pending_movie_query=None)
    await state.set_state(MoviesSG.search)
    await call.answer(label)
    if data.get("pending_movie_query") and call.message:
        await _perform_search(call.message, uid, data["pending_movie_query"], state=state)
    else:
        await _edit_card_or_send(call.message, _entry_card_html(), reply_markup=_search_discover_kb())


@router.message(StateFilter(MoviesSG.menu, MoviesSG.search, MoviesSG.request), F.text == BTN_REQUEST)
async def pick_request_archive(message: Message, state: FSMContext) -> None:
    await state.set_state(MoviesSG.request)
    reqs = await db.movie_list_requests(_uid_from(message), limit=5)
    lines = [
        "◈ اگر فیلم، سریال یا انیمه‌ای را پیدا نکردید یا نسخه دوبله/زیرنویس آن را می‌خواهید، نام آن را ارسال کنید.",
    ]
    if reqs:
        lines.append("")
        lines.append("📋 <b>آخرین درخواست‌های ثبت‌شده شما:</b>")
        for r in reqs[:3]:
            lines.append(f"  ▸ {html.escape(r['query'])}")
    await message.answer(
        with_signature(step_card("➕", "درخواست افزودن به آرشیو", lines, "نام اثر درخواستی را ارسال کنید:")),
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


_SUGGESTION_CACHE: dict[str, str] = {}


def _suggestion_token(target: str) -> str:
    """Store a suggested search target behind a short callback token (<=64-byte callback_data)."""
    token = hashlib.sha1(target.encode("utf-8")).hexdigest()[:10]
    _SUGGESTION_CACHE[token] = target
    if len(_SUGGESTION_CACHE) > 256:
        for old_key in list(_SUGGESTION_CACHE)[:64]:
            _SUGGESTION_CACHE.pop(old_key, None)
    return token


def _suggestion_kb(query: str, *, limit: int = 6) -> InlineKeyboardMarkup | None:
    """Build friendly tap-to-search suggestions (Persian/English/Finglish aware, live-pool based)."""
    try:
        suggestions = service.suggest_search_queries(query, limit=limit)
    except Exception:  # noqa: BLE001 - suggestions are a nicety, never block search
        return None
    rows: list[list[InlineKeyboardButton]] = []
    for label, target in suggestions:
        if target.startswith("slug:"):
            slug = target.split(":", 1)[1]
            cb = f"mv:t:{slug}"
        else:
            cb = f"mv:sg:{_suggestion_token(target)}"
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=cb)])
        if len(rows) >= limit:
            break
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _perform_search(status: Message, uid: int, query: str, *, state: FSMContext | None = None) -> None:
    """Run a real live search and render a clean, beginner-friendly result list."""
    try:
        await db.movie_search_save(uid, query)
        mode = await _version_mode(uid)
        hits = await asyncio.wait_for(service.search_titles(query, limit=6, censorship=mode or ""), timeout=6)
    except Exception as exc:
        await _edit_card_or_send(
            status,
            format_error_reply("⚠️", "خطا در جستجو", exc),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔍 جستجوی دوباره", callback_data="mv:search")]]),
        )
        return

    if not hits:
        suggestion_kb = _suggestion_kb(query)
        rows: list[list[InlineKeyboardButton]] = []
        filter_plan = service.parse_pro_search_query(query)
        if filter_plan.is_pure_filter:
            hint_lines = [
                "○ با این ترکیب فیلتر در منابع زنده فعلی چیزی پیدا نشد.",
                "◉ یکی از فیلترها (سال، ژانر یا سانسور) را بردارید تا نتایج بیشتری ببینید:",
            ]
            rows.append(
                [
                    InlineKeyboardButton(text="🎛️ تغییر فیلترها", callback_data="mv:flt:menu"),
                    InlineKeyboardButton(text="🔥 همه ترندها", callback_data="mv:trend"),
                ]
            )
        else:
            hint_lines = [
                "◈ با املای انگلیسی دقیق‌تر امتحان کنید یا عنوان را به‌عنوان درخواست آرشیو ثبت نمایید.",
                "◉ چند پیشنهاد برای شروع سریع در پایین آمده است:",
            ]
        if suggestion_kb:
            rows.extend(suggestion_kb.inline_keyboard)
        if mode:
            hint_lines.insert(0, _version_line(mode))
        rows.append(
            [
                InlineKeyboardButton(text="➕ ثبت درخواست آرشیو", callback_data="mv:req:again"),
                InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home"),
            ]
        )
        await _edit_card_or_send(
            status,
            with_signature(
                step_card(
                    "🔎",
                    f"نتیجه‌ای برای «{html.escape(query[:50])}» پیدا نشد",
                    hint_lines,
                )
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return

    enriched_rows: list[tuple[service.TitleItem, bool]] = []
    for it in hits:
        await db.movie_cache_upsert(it.to_cache_dict())
        cached_now = await db.movie_cache_get(it.slug)
        eff_item = service.TitleItem.from_cache_dict(cached_now) if cached_now else it
        wset = await db.movie_watched_set(uid, eff_item.slug)
        done = service.is_title_complete(wset, eff_item.seasons)
        enriched_rows.append((eff_item, done))

    result_kb = _search_results_kb(enriched_rows)
    suggestion_kb = _suggestion_kb(query)
    if suggestion_kb:
        result_kb.inline_keyboard = suggestion_kb.inline_keyboard + result_kb.inline_keyboard

    text = with_signature(step_card("🔎", f"نتایج جستجو برای «{html.escape(query[:50])}»", [
        _version_line(mode) if mode else "برای بررسی نسخه‌های موجود، یک عنوان را انتخاب کنید.",
        f"◈ <code>{len(enriched_rows)}</code> نتیجه پیدا شد — روی اثر دلخواه بزنید:",
    ]))
    if state is not None and _current_view():
        await state.update_data(movie_return_search=(text, result_kb), movie_return_page=None)
    await _edit_card_or_send(status, text, reply_markup=result_kb)


@router.message(MoviesSG.search, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def receive_search_query(message: Message, state: FSMContext | None = None) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer(
            step_card("⚠️", "عنوانی وارد نشده است", ["◈ لطفاً نام یک فیلم، سریال یا انیمه را وارد کنید."]),
            parse_mode="HTML",
        )
        return

    uid = _uid_from(message)
    await _begin_search(message, uid, query[:100], state, new_message=True)


async def _begin_search(message: Message, uid: int, query: str, state: FSMContext | None = None,
                        *, new_message: bool = False) -> None:
    if state is not None:
        await state.set_state(MoviesSG.search)
    plan = service.parse_pro_search_query(query)
    if plan.censorship:
        await db.pref_set(uid, "movie_version", plan.censorship)
    if not await _version_mode(uid):
        if state is not None:
            await state.update_data(pending_movie_query=query)
        await db.movie_search_save(uid, query)
        await message.answer(step_card("🎬", "نسخه دلخواهتان را انتخاب کنید", [
            f"برای جستجوی «{html.escape(query[:60])}» ابتدا بگویید کدام نسخه را می‌خواهید.",
            "نتیجه‌ها و فایل دریافت‌شده مطابق همین انتخاب خواهند بود.",
        ], "«🔓 بدون سانسور» یا «🛡️ با سانسور» را بزنید:"),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[_version_row()]), parse_mode="HTML")
        return
    status = message
    if new_message:
        status = await message.answer(step_card("🔎", "در حال جستجو…", [
            f"◈ جستجوی «{html.escape(query[:60])}» در آرشیو فیلم و سریال…"]), parse_mode="HTML")
    await _perform_search(status, uid, query, state=state)


@router.callback_query(F.data.startswith("mv:sg:"))
async def cb_search_suggestion(call: CallbackQuery, state: FSMContext | None = None) -> None:
    token = (call.data or "").split(":", 2)[2] if (call.data or "").count(":") >= 2 else ""
    query = _SUGGESTION_CACHE.get(token, "")
    if not query:
        await call.answer("این پیشنهاد منقضی شده است؛ لطفاً نام اثر را دوباره بنویسید.", show_alert=True)
        return
    await call.answer("در حال جستجو…")
    if call.message is None:
        return
    await _begin_search(call.message, _uid_from(call), query, state)



@router.message(MoviesSG.request, F.text, ~F.text.in_(MENU_TEXTS | _MOVIE_MENU_BTNS))
async def receive_archive_request(message: Message, state: FSMContext) -> None:
    query = (message.text or "").strip()
    if not query:
        await message.answer(
            step_card("⚠️", "عنوانی وارد نشده است", ["◈ لطفاً نام اثر درخواستی را بنویسید."]),
            parse_mode="HTML",
        )
        return
    uid = _uid_from(message)
    req_id = await db.movie_add_request(uid, query)
    await _notify_admin_request(message, uid, query, req_id)
    await state.set_state(MoviesSG.menu)
    await message.answer(
        with_signature(
            step_card(
                "✅",
                "درخواست آرشیو ثبت شد",
                [
                    f"🎬 <b>عنوان:</b> {html.escape(query[:120])}",
                    f"🔖 <b>شماره پیگیری:</b> <code>#{req_id}</code>",
                    "",
                    "◉ درخواست شما ثبت شد؛ مدیریت آن را بررسی می‌کند.",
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
async def quick_search_from_menu(message: Message, state: FSMContext | None = None) -> None:
    """Allow typing a movie/series/anime name directly from the Movies menu as a seamless shortcut."""
    await receive_search_query(message, state)


# ---------- Helper to Render / Refresh Title Detail Card ----------


async def _render_title_card(
    msg: Message | None,
    uid: int,
    item: service.TitleItem,
    *,
    send_poster_if_new: bool = False,
) -> None:
    if msg is None or not _current_view():
        return
    following, watching, watched_set, votes = await asyncio.gather(
        db.movie_is_following(uid, item.slug), db.movie_watching_get(uid, item_key=item.slug),
        db.movie_watched_set(uid, item.slug), db.movie_vote_counts(item.slug, user_id=uid),
    )
    likes, dislikes, user_vote = votes
    currently_watching = watching is not None
    censorship_mode = await _version_mode(uid) if item.is_movie else ""
    available = await ranking.matching_dubs(item, 0, 0, censorship_mode) if item.is_movie else {}
    provider_scores = await db.provider_rating_stats() if available else {}
    if not _current_view():
        return
    kb = _title_detail_kb(
        item,
        available=available,
        provider_scores=provider_scores,
        following=following,
        watched_set=watched_set,
        likes=likes,
        dislikes=dislikes,
        user_vote=user_vote,
        censorship_mode=censorship_mode,
        currently_watching=currently_watching,
    )

    is_photo_msg = bool(getattr(msg, "photo", None))
    if send_poster_if_new and item.poster_url and not is_photo_msg and hasattr(msg, "answer_photo"):
        photo_card = with_signature(
            _title_card_html(
                item,
                following=following,
                watched_set=watched_set,
                likes=likes,
                dislikes=dislikes,
                compact_for_photo=True,
                available=available,
                censorship_mode=censorship_mode,
            ),
            max_len=1024,
        )
        try:
            await msg.answer_photo(
                item.poster_url,
                caption=photo_card,
                reply_markup=kb,
                parse_mode="HTML",
            )
            return
        except Exception as exc:
            log.debug("movies poster photo send fallback (%s): %s", item.slug, exc)

    card_html = with_signature(
        _title_card_html(
            item,
            following=following,
            watched_set=watched_set,
            likes=likes,
            dislikes=dislikes,
            compact_for_photo=is_photo_msg,
            available=available,
            censorship_mode=censorship_mode,
        ),
        max_len=1024 if is_photo_msg else None,
    )
    await _edit_card_or_send(msg, card_html, reply_markup=kb, prefer_caption=is_photo_msg)


async def _render_season_view(msg: Message | None, uid: int, item: service.TitleItem, season: int, page: int,
                              *, mode: str | None = None) -> None:
    if msg is None or not service.valid_selection(item, season, 1):
        return
    total_eps = item.seasons[season - 1]
    total_pages = max(1, math.ceil(total_eps / _EPISODES_PER_PAGE))
    page = max(1, min(page, total_pages))
    if mode is None:
        mode = await _version_mode(uid)
    watched_set = await db.movie_watched_set(uid, item.slug)
    w_cnt, _ = service.season_progress(watched_set, item.seasons, season)
    done_badge = " ✅" if service.is_season_complete(watched_set, item.seasons, season) else ""
    card = with_signature(
        step_card(
            "📁",
            f"{html.escape(item.title_fa or item.title_en)} — فصل {service.to_fa_digits(season)}{done_badge}",
            [
                _version_line(mode),
                f"◈ <b>تعداد قسمت‌ها:</b> <code>{total_eps}</code> قسمت  |  <b>دیده‌شده:</b> <code>{w_cnt}/{total_eps}</code>",
                f"📄 <b>صفحه:</b> <code>{page}</code> از <code>{total_pages}</code>",
            ],
            "برای تغییر نسخه، یکی از دو گزینه را بزنید. سپس قسمت را انتخاب کنید." if mode else "نسخهٔ دلخواه را انتخاب کنید.",
        )
    )
    kb = _season_episodes_kb(item, season, page, watched_set, mode)
    await _edit_card_or_send(msg, card, reply_markup=kb, prefer_caption=False)


async def _render_episode_delivery_view(
    msg: Message | None,
    uid: int,
    item: service.TitleItem,
    season: int,
    ep: int,
    *,
    preferred_quality: str = "",
    censorship_mode: str = "",
    source_offset: int = 0,
    exclude_portal: str = "",
    selected_token: str = "",
    checked: bool = False,
) -> None:
    if msg is None:
        return
    censorship_mode = censorship_mode if censorship_mode in (service.CENSORSHIP_UNCENSORED, service.CENSORSHIP_CENSORED) else await _version_mode(uid)
    if not service.valid_selection(item, season, ep):
        return
    available = await ranking.matching_dubs(item, season, ep, censorship_mode) if not checked else {}
    provider_scores = await db.provider_rating_stats() if available or item.sources else {}
    options = _slot_rows(item, censorship_mode, available, season, ep, scores=provider_scores, offer_auto=not checked)
    if not censorship_mode:
        await _edit_card_or_send(msg, step_card("🎬", "کدام نسخه را می‌خواهید؟", [
            "برای دریافت فایل، نسخهٔ دلخواه را انتخاب کنید. این انتخاب قابل تغییر است.",
        ], "یکی از دو دکمه زیر را بزنید:"), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            _version_row(prefix=f"mv:cf:{item.slug}:{season}:{ep}"),
            *options,
            [InlineKeyboardButton(text='🔙 بازگشت', callback_data=_episode_back(item.slug, season, ep))],
        ]))
        return
    all_sources = service.select_episode_sources(item, season, ep)
    filtered_sources = service.filter_sources_by_censorship(all_sources, censorship_mode)
    base_sources = [source for source in filtered_sources if source.is_direct_media]
    # Beginner-first: pick ONE best portal automatically (self-ranked by user ratings);
    # alternatives stay behind `🔄 تغییر منبع`.
    portal_name, portal_sources, active_offset, total_portals, _matched = service.select_best_portal_group(
        base_sources,
        censorship_pref="all",
        source_offset=source_offset,
        provider_scores=ranking.net_scores(provider_scores),
        exclude_portal=exclude_portal,
    )
    sources = portal_sources
    if selected_token:
        selected = next((s for s in base_sources if _source_token(s) == selected_token), None)
        if selected is None:
            await msg.answer("این کیفیت دیگر در دسترس نیست. دوباره «دریافت از بهترین منبع» را بزنید.")
            return
        portal_name = service.portal_display_name(selected.mirror or selected.page_url or selected.url)
        sources = [s for s in base_sources if service.portal_display_name(s.mirror or s.page_url or s.url) == portal_name]

    selected_idx = 0
    if selected_token:
        selected_idx = sources.index(selected)
    elif sources and preferred_quality:
        q_norm = service.normalize_quality(preferred_quality)
        for idx, s in enumerate(sources):
            if s.quality == q_norm:
                selected_idx = idx
                break

    watched_set = await db.movie_watched_set(uid, item.slug)
    watched = service.is_episode_watched(watched_set, season, ep)
    ep_title = "نسخه کامل فیلم" if season == 0 else f"فصل {season}، قسمت {ep}"
    watched_lbl = " ✅" if watched else ""

    lines: list[str] = [
        _version_line(censorship_mode),
        f"◈ <b>عنوان:</b> {html.escape(_display_title(item.title_fa, item.title_en))}",
        f"👁️ <b>وضعیت تماشا:</b> {'دیده‌شده ✅' if watched else 'دیده نشده'}",
    ]

    if sources:
        sel = sources[selected_idx]
        audio_badge = service.audio_badge_label(sel.audio_tag)
        cens_badge = service.censorship_badge_label(sel.effective_censorship)
        sz_lbl = service.format_approx_size(sel.size_bytes, sel.size_label)
        badge_bits = [b for b in (cens_badge, audio_badge) if b]
        meta_bits = [f"<b>کیفیت:</b> <code>{html.escape(sel.quality or 'اعلام نشده')}</code>"]
        if sz_lbl:
            meta_bits.append(f"<b>حجم تقریبی:</b> <code>{html.escape(sz_lbl)}</code>")
        portal_display = portal_name or service.portal_display_name(sel.mirror or sel.page_url)
        if portal_display:
            meta_bits.append(f"<b>منبع:</b> {html.escape(portal_display)}")
        if badge_bits:
            lines.append("  |  ".join(badge_bits))
        lines.append("◉ " + "  |  ".join(meta_bits))
        lines.append("")
        lines.append("◉ روش دریافت در تلگرام را انتخاب کنید (تا ۵۰۰ مگابایت ارسال مستقیم):")
        prompt = "«🎬 پخش ویدیو» یا «📁 فایل دانلود» را انتخاب کنید:"
    else:
        lines.append("")
        if checked:
            lines.append("منبع دیگری برای همین نسخه پیدا نشد." if exclude_portal else "فایل قابل دریافت برای نسخهٔ انتخابی پیدا نشد.")
            prompt = "درخواست آرشیو ثبت کنید یا برای تغییر نسخه برگردید."
        else:
            lines.append("در فهرست فعلی فایل قابل دریافت برای این نسخه پیدا نشد.")
            prompt = "برای بررسی منابع به‌روز، «دریافت از بهترین منبع» را بزنید."

    card = with_signature(step_card("🎞️", f"{html.escape(item.title_fa)} — {ep_title}{watched_lbl}", lines, prompt))
    kb = _episode_delivery_kb(
        item,
        season,
        ep,
        sources=sources,
        selected_idx=selected_idx,
        watched=watched,
        censorship_mode=censorship_mode,
        total_portals=total_portals,
        source_offset=active_offset,
        options=options,
        offer_request=not sources,
    )
    await _edit_card_or_send(msg, bidi_safe(card), reply_markup=kb, prefer_caption=False)


# ---------- Inline Callbacks (100% Bound, Zero Hollow Callbacks) ----------


@router.callback_query(F.data == "mv:home")
async def cb_movies_home(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(MoviesSG.menu)
    await state.update_data(movie_filters={}, movie_snapshot=None, pending_movie_query=None)
    await _edit_card_or_send(call.message, _entry_card_html(), reply_markup=_search_discover_kb())


_TRENDING_PER_PAGE = 8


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
    if runtime := filters.get("runtime"):
        bits.append(f"مدت: {_RUNTIME[runtime]}")
    if status := filters.get("status"):
        bits.append(f"وضعیت پخش: {_STATUS[status]}")
    if anime := filters.get("anime_attr"):
        bits.append(f"انیمه: {_ANIME[anime]}")
    if filters.get("censorship"):
        bits.append(_version_line(filters["censorship"]))
    return ["  |  ".join(bits[i:i + 2]) for i in range(0, len(bits), 2)]


async def _render_trending_list(
    msg: Message | None,
    uid: int,
    *,
    kind: str | None = None,
    genre: str | None = None,
    min_year: int | None = None,
    censorship: str | None = None,
    heading_suffix: str = "",
    page: int = 1,
    year_spec: str | None = None,
    min_rating: int | None = None,
    anime_attr: str | None = None,
    runtime: str | None = None,
    status: str | None = None,
    title: str = "",
    state: FSMContext | None = None,
) -> None:
    if msg is None:
        return
    page = max(1, int(page))
    try:
        options = {"kind": kind, "genre": genre, "min_year": min_year, "year_spec": year_spec,
                   "censorship": censorship, "min_rating": min_rating, "anime_attr": anime_attr,
                   "runtime": runtime, "status": status}
        criteria = {key: value for key, value in options.items() if value is not None}
        filters = {**criteria, "title": title}
        heading = f"نتایج «{html.escape(title)}»" if title else f"محبوب‌ها و ترندها{heading_suffix}"
        state_data = await state.get_data() if state is not None else {}
        snapshot = state_data.get("movie_snapshot") or {}
        if snapshot.get("filters") == filters:
            pool = [service.TitleItem.from_cache_dict(item) for item in snapshot["items"]]
        else:
            if title:
                await db.movie_search_save(uid, title)
                version = {"censorship": censorship} if censorship else {}
                try:
                    hits = await asyncio.wait_for(service.search_titles(title, limit=60, **version), timeout=6)
                except TimeoutError:
                    hits = []
                hits = service.supplement_title_hits(hits, title)
                pool = service.filter_titles(hits, **criteria, include_unknown_versions=True)
            else:
                pool, _total = await service.fetch_trending_page(**criteria, page=1, per_page=240)
            if state is not None:
                await state.update_data(movie_snapshot={"filters": filters, "items": [item.to_cache_dict() for item in pool]})
        start = (page - 1) * _TRENDING_PER_PAGE
        fetched = pool[start:start + _TRENDING_PER_PAGE + 1]
    except Exception as exc:
        await _edit_card_or_send(msg, format_error_reply("⚠️", "خطا در دریافت نتیجه‌ها", exc),
                                 reply_markup=_filter_menu_kb(filters), prefer_caption=False)
        return

    has_next = len(fetched) > _TRENDING_PER_PAGE
    items = fetched[:_TRENDING_PER_PAGE]
    if items and state is not None and _current_view():
        await state.update_data(movie_return_search=None, movie_return_page=page)

    summary = _filter_summary(criteria)
    if not items:
        await _edit_card_or_send(
            msg,
            with_signature(
                step_card(
                    "🔥",
                    heading,
                    [
                        "اثری با این مشخصات پیدا نشد.",
                        *summary,
                        "نام را کوتاه‌تر کنید یا یکی از فیلترها را بردارید." if title else "فیلترها را تغییر دهید یا همه ترندها را ببینید.",
                    ],
                )
            ),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🎭 تغییر فیلتر", callback_data="mv:flt:menu"),
                        InlineKeyboardButton(text="🔥 همه ترندها", callback_data="mv:trend"),
                    ],
                    [InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")],
                ]
            ),
            prefer_caption=False,
        )
        return

    enriched_rows: list[tuple[service.TitleItem, bool]] = []
    for it in items:
        await db.movie_cache_upsert(it.to_cache_dict())
        cached_now = await db.movie_cache_get(it.slug)
        eff_item = service.TitleItem.from_cache_dict(cached_now) if cached_now else it
        wset = await db.movie_watched_set(uid, eff_item.slug)
        done = service.is_title_complete(wset, eff_item.seasons)
        enriched_rows.append((eff_item, done))

    lines = [
        f"📄 صفحه <code>{page}</code> از <code>{math.ceil(len(pool) / _TRENDING_PER_PAGE)}</code> • {service.to_fa_digits(len(pool))} عنوان",
        *summary,
        "⭐ امتیاز اثر  |  ✅ قبلاً دیده‌اید",
    ]

    pag_row: list[InlineKeyboardButton] = []
    if page > 1:
        pag_row.append(InlineKeyboardButton(text="◀️ صفحه قبل", callback_data=f"mv:tr:{page - 1}"))
    if has_next:
        pag_row.append(InlineKeyboardButton(text="▶️ صفحه بعد", callback_data=f"mv:tr:{page + 1}"))
    # Quick split into Movies / Series / Anime (explicit and one tap away)
    split_row = [
        InlineKeyboardButton(text="🎬 فیلم‌های ترند", callback_data="mv:flt:k:m"),
        InlineKeyboardButton(text="📺 سریال‌های ترند", callback_data="mv:flt:k:s"),
        InlineKeyboardButton(text="🎌 انیمه‌های ترند", callback_data="mv:flt:k:a"),
    ]

    await _edit_card_or_send(
        msg,
        with_signature(
            step_card(
                "🔥",
                heading,
                lines,
                "برای دیدن مشخصات، تریلر و نسخه‌های موجود، نام اثر را بزنید.",
            )
        ),
        reply_markup=_trending_results_kb(enriched_rows, extra_rows=[_version_row(censorship or ""), split_row]
                                         + ([pag_row] if pag_row else [])
                                         + [[InlineKeyboardButton(text="🔄 دریافت فهرست تازه", callback_data="mv:refresh")]]),
        prefer_caption=False,
    )


@router.callback_query(F.data == "mv:results")
async def cb_return_results(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    data = await state.get_data()
    uid = _uid_from(call)
    if data.get("movie_return_page") and data.get("movie_snapshot"):
        filters = data["movie_snapshot"]["filters"]
        await _render_trending_list(call.message, uid, **filters, page=data["movie_return_page"], state=state)
    elif data.get("movie_return_search"):
        text, kb = data["movie_return_search"]
        await _edit_card_or_send(call.message, text, reply_markup=kb)
    else:
        await _edit_card_or_send(call.message, _entry_card_html(), reply_markup=_search_discover_kb())


@router.callback_query(F.data == "mv:trend")
async def cb_trending(call: CallbackQuery, state: FSMContext | None = None) -> None:
    await call.answer("در حال دریافت محبوب‌ها و ترندها…")
    uid = _uid_from(call)
    if state is not None:
        await state.set_state(MoviesSG.menu)
        await state.update_data(movie_filters={}, movie_snapshot=None, pending_movie_query=None)
    filters = await _browse_filters(uid, state)
    await _render_trending_list(call.message, uid, **filters, state=state)


@router.callback_query(F.data.regexp(r"^mv:tr:\d+$"))
async def cb_trending_page(call: CallbackQuery, state: FSMContext | None = None) -> None:
    parts = call.data.split(":")
    page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
    await call.answer(f"صفحه {page}")
    uid = _uid_from(call)
    await _render_trending_list(call.message, uid, **await _browse_filters(uid, state), page=page, state=state)


@router.callback_query(F.data == "mv:refresh")
async def cb_refresh_trending(call: CallbackQuery, state: FSMContext) -> None:
    service._trigger_background_trending_refresh()
    await state.update_data(movie_snapshot=None)
    await call.answer("فهرست موجود باز شد؛ عنوان‌های تازه در پس‌زمینه دریافت می‌شوند.")
    uid = _uid_from(call)
    await _render_trending_list(call.message, uid, **await _browse_filters(uid, state), state=state)


def _filter_card(filters: dict) -> str:
    title = filters.get("title")
    lines = [f"نام اثر: {html.escape(title)}" if title else "بدون نام • جستجو در محبوب‌ها و ترندها"]
    lines.extend(_filter_summary(filters) or ["همه فیلم‌ها، سریال‌ها و انیمه‌ها • بدون محدودیت"])
    prompt = ("برای جستجو فقط با فیلترها، «حذف نام» را بزنید." if title else
              "نام اثر اختیاری است. فیلترها را انتخاب کنید و «نمایش نتایج» را بزنید.")
    return with_signature(step_card("🎛", "جستجوی پیشرفته و فیلترها", lines,
                                    prompt))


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
            "نام فارسی یا انگلیسی اثر را بفرستید. فیلترهای دیگر حفظ می‌شوند."]),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:flt:menu")]]))
        return
    if action == "untitle":
        filters.pop("title", None)
    elif action in ("k", "type") and val in _KIND_CODE_MAP:
        if action == "k":
            filters = {"censorship": filters["censorship"]}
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
    elif action == "c" and val in ("u", "c"):
        filters["censorship"] = _CENSORSHIP_CODE_MAP[val][0]
        await db.pref_set(uid, "movie_version", filters["censorship"])
    elif action == "clear":
        filters = {"censorship": await _version_mode(uid) or None}
    elif action not in panels and action not in ("menu", "apply"):
        await call.answer("گزینه را دوباره از دکمه‌های همین صفحه انتخاب کنید.")
        return
    if state is not None:
        await state.set_state(MoviesSG.menu)
        await state.update_data(movie_filters=filters, movie_snapshot=None, pending_movie_query=None)
    if action in ("apply", "k"):
        await call.answer("فیلترها اعمال شدند")
        await _render_trending_list(call.message, uid, **filters, state=state)
        return
    await call.answer()
    panel = action if action in panels and not val else "main"
    await _edit_card_or_send(call.message, _filter_card(filters),
                             reply_markup=_filter_menu_kb(filters, panel=panel), prefer_caption=False)


@router.callback_query(F.data == "mv:req:again")
async def cb_request_again(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("نام اثر جدید را ارسال کنید.")
    await state.set_state(MoviesSG.request)
    await _edit_card_or_send(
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
        prefer_caption=False,
    )


@router.callback_query(F.data.startswith("mv:rq:"))
async def cb_quick_request(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    q = _display_title(item.title_fa, item.title_en) if item else slug
    uid = _uid_from(call)
    req_id = await db.movie_add_request(uid, q)
    await _notify_admin_request(call.message, uid, q, req_id)
    await call.answer(f"درخواست آرشیو #{req_id} ثبت شد ✅", show_alert=True)


@router.callback_query(F.data.startswith("mv:t:"))
async def cb_title_detail(call: CallbackQuery) -> None:
    await call.answer("در حال بارگذاری اطلاعات اثر…")
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await _edit_card_or_send(
            call.message,
            step_card("⚠️", "این عنوان در حافظه پیدا نشد", ["◈ لطفاً نام اثر را دوباره جستجو کنید."]),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="mv:home")]]
            ),
            prefer_caption=False,
        )
        return

    # Show the screen immediately; portal/metadata work only updates the cache in the background.
    needs_enrich = (
        not item.plot_fa
        or (item.kind in ("سریال", "انیمه") and not item.seasons)
        or not any(s.is_direct_media for s in item.sources)
    )
    if needs_enrich:
        runtime.start_enrichment(item, await _version_mode(_uid_from(call)))

    await _render_title_card(call.message, _uid_from(call), item)


@router.callback_query(F.data.startswith("mv:tv:"))
async def cb_title_version(call: CallbackQuery) -> None:
    parts = (call.data or "").split(":")
    if len(parts) != 4 or parts[3] not in ("u", "c"):
        await call.answer("یکی از دو نسخه را انتخاب کنید.")
        return
    item = await _load_title(parts[2])
    if not item or not item.is_movie or not _current_view():
        await call.answer(_EXPIRED, show_alert=True)
        return
    mode, label = _CENSORSHIP_CODE_MAP[parts[3]]
    await db.pref_set(_uid_from(call), "movie_version", mode)
    await call.answer(label)
    await _render_title_card(call.message, _uid_from(call), item)


@router.callback_query(F.data.startswith("mv:reload:"))
async def cb_reload_title(call: CallbackQuery) -> None:
    await call.answer("اطلاعات موجود باز می‌شود؛ نسخه‌های تازه در پس‌زمینه بررسی می‌شوند.")
    item = await _load_title((call.data or "").split(":", 2)[2])
    if item:
        runtime.start_enrichment(item, await _version_mode(_uid_from(call)))
        await _render_title_card(call.message, _uid_from(call), item)


@router.callback_query(F.data.startswith("mv:lk:"))
async def cb_vote_like(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    uid = _uid_from(call)
    _, _, new_vote = await db.movie_vote_toggle(uid, slug, 1)
    await call.answer("رأی مثبت شما ثبت شد 👍" if new_vote == 1 else "رأی مثبت شما برداشته شد")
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
    await call.answer("رأی منفی شما ثبت شد 👎" if new_vote == -1 else "رأی منفی شما برداشته شد")
    await _render_title_card(call.message, uid, item, send_poster_if_new=False)


@router.callback_query(F.data.startswith("mv:f:"))
async def cb_toggle_follow(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    item = await _load_title(slug)
    if not item:
        await call.answer("این عنوان پیدا نشد.", show_alert=True)
        return
    uid = _uid_from(call)
    now_following = await db.movie_follow_toggle(
        uid,
        slug,
        title_fa=item.title_fa,
        title_en=item.title_en,
        kind=item.kind,
    )
    await call.answer("به لیست دنبال کردن اضافه شد 🔔" if now_following else "از لیست دنبال کردن حذف شد 🔕")
    await _render_title_card(call.message, uid, item, send_poster_if_new=False)


@router.callback_query(F.data.startswith("mv:s:"))
@router.callback_query(F.data.startswith("mv:sv:"))
async def cb_season_episodes(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    switch = parts[1] == "sv"
    if (len(parts) != (6 if switch else 5) or not all(n.isdecimal() for n in parts[3:5])
            or (switch and parts[5] not in ("u", "c"))):
        await call.answer(_EXPIRED, show_alert=True)
        return
    season, page = map(int, parts[3:5])
    item = await _load_title(parts[2])
    if (not item or not service.valid_selection(item, season, 1) or not _current_view()
            or not 1 <= page <= math.ceil(item.seasons[season - 1] / _EPISODES_PER_PAGE)):
        await call.answer(_EXPIRED, show_alert=True)
        return
    uid = _uid_from(call)
    mode = None
    if switch:
        mode, label = _CENSORSHIP_CODE_MAP[parts[5]]
        await db.pref_set(uid, "movie_version", mode)
        await call.answer(label)
    else:
        await call.answer()
    await _render_season_view(call.message, uid, item, season, page, mode=mode)


@router.callback_query(F.data.startswith("mv:ms:"))
async def cb_mark_season_watched(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    if len(parts) not in (4, 5) or not all(n.isdecimal() for n in parts[3:]):
        await call.answer(_EXPIRED, show_alert=True)
        return
    slug = parts[2]
    season = int(parts[3])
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
    if already_complete:
        await call.answer(f"تیک دیده‌شده کل فصل {season} برداشته شد")
    else:
        await call.answer(f"تمام {total_eps} قسمت فصل {season} دیده‌شده ثبت شد ✅")
    await _render_season_view(call.message, uid, item, season, page)


@router.callback_query(F.data.startswith("mv:e:"))
async def cb_episode_delivery(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    if len(parts) not in (5, 6) or (len(parts) == 6 and parts[5] not in _CENSORSHIP_CODE_MAP):
        await call.answer(_EXPIRED, show_alert=True)
        return
    selection = await _selection(call, parts)
    if not selection:
        return
    item, season, ep = selection
    uid = _uid_from(call)
    mode = await _version_mode(uid)
    if season and (not mode or (len(parts) == 6 and parts[5] != _version_code(mode))):
        await call.answer("ابتدا نسخهٔ دلخواهتان را انتخاب کنید.")
        await _render_season_view(call.message, uid, item, season, (ep - 1) // _EPISODES_PER_PAGE + 1, mode=mode)
        return
    await call.answer()
    if season and len(parts) == 6:
        available, watched = await asyncio.gather(ranking.matching_dubs(item, season, ep, mode),
                                                   db.movie_watched_set(uid, item.slug))
        scores = await db.provider_rating_stats() if available else {}
        kb = _episode_delivery_kb(item, season, ep, sources=[], selected_idx=0, watched=(season, ep) in watched,
                                  censorship_mode=mode, options=_slot_rows(item, mode, available, season, ep, scores))
        await _edit_card_or_send(call.message, step_card('🎞️', html.escape(item.title_fa or item.title_en), [
            f'فصل {service.to_fa_digits(season)}، قسمت {service.to_fa_digits(ep)}', _version_line(mode),
        ], 'برای بررسی فایل این قسمت، «دریافت از بهترین منبع» را بزنید.'), reply_markup=kb)
        return
    await _render_episode_delivery_view(call.message, uid, item, season, ep, censorship_mode=mode)


@router.callback_query(F.data.startswith("mv:src:"))
async def cb_change_source(call: CallbackQuery) -> None:
    parts = call.data.split(":", 6)
    if len(parts) < 6:
        await call.answer("منبع انتخابی معتبر نیست.", show_alert=True)
        return
    selection = await _selection(call, parts)
    if not selection:
        return
    item, season, ep = selection
    offset = int(parts[5]) if parts[5].isdecimal() else 0
    c_code = parts[6] if len(parts) >= 7 else "a"
    cens_mode, _ = _CENSORSHIP_CODE_MAP.get(c_code, ("all", "همه"))
    await call.answer("بررسی منبع بعدی…")
    await _render_episode_delivery_view(
        call.message,
        _uid_from(call),
        item,
        season,
        ep,
        censorship_mode=cens_mode,
        source_offset=offset,
    )


@router.callback_query(F.data.startswith("mv:cf:"))
async def cb_filter_censorship(call: CallbackQuery) -> None:
    parts = call.data.split(":", 5)
    if len(parts) < 6:
        await call.answer("فیلتر انتخابی معتبر نیست.", show_alert=True)
        return
    selection = await _selection(call, parts)
    if not selection:
        return
    item, season, ep = selection
    c_code = parts[5]
    if c_code not in ("u", "c"):
        await call.answer("بدون سانسور یا با سانسور را انتخاب کنید.")
        return
    cens_mode, c_lbl = _CENSORSHIP_CODE_MAP.get(c_code, ("all", "همه"))
    await db.pref_set(_uid_from(call), "movie_version", cens_mode)
    await call.answer(f"فیلتر: {c_lbl}")
    await _render_episode_delivery_view(
        call.message,
        _uid_from(call),
        item,
        season,
        ep,
        censorship_mode=cens_mode,
    )


@router.callback_query(F.data.startswith("mv:q:"))
async def cb_select_quality(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    if len(parts) < 6:
        await call.answer("پارامتر کیفیت نامعتبر است.", show_alert=True)
        return
    selection = await _selection(call, parts)
    if not selection:
        return
    item, season, ep = selection
    qual = parts[5]
    c_code = parts[6] if len(parts) >= 7 else "a"
    source_offset = int(parts[7]) if len(parts) >= 8 and parts[7].isdigit() else 0
    cens_mode, _ = _CENSORSHIP_CODE_MAP.get(c_code, ("all", "همه"))
    token = qual if len(qual) == 10 else ""
    await call.answer("کیفیت انتخاب شد")
    await _render_episode_delivery_view(
        call.message,
        _uid_from(call),
        item,
        season,
        ep,
        preferred_quality=qual if not token else "",
        selected_token=token,
        censorship_mode=cens_mode,
        source_offset=source_offset,
    )


@router.callback_query(F.data.startswith("mv:wt:"))
async def cb_toggle_watched(call: CallbackQuery) -> None:
    selection = await _selection(call, call.data.split(":", 4))
    if not selection:
        return
    item, season, ep = selection
    slug = item.slug
    uid = _uid_from(call)
    now_watched = await db.movie_toggle_watched(uid, slug, season, ep)
    await call.answer("به عنوان دیده‌شده ثبت شد ✅" if now_watched else "تیک دیده‌شده برداشته شد")
    # If triggered on movie title card photo, refresh title card; otherwise refresh delivery view
    if item.is_movie:
        await _render_title_card(call.message, uid, item, send_poster_if_new=False)
    else:
        await _render_episode_delivery_view(call.message, uid, item, season, ep)


async def _send_smallest(call, item, season, episode, key, files, mode):
    uid = _uid_from(call)
    limit = limit_bypass.get_max_bypass_bytes()
    async with job_workdir(call.message, 'دریافت فایل', user_id=uid) as (workdir, card):
        for attempt in range(2):
            if attempt:
                files = ranking.matching_releases(key, item, season, episode, mode,
                                                   await providers.verified(key, item, season, episode))
            if not files or files[0].size_bytes > limit:
                return False
            src = files[0]
            ext = 'mkv' if src.url.partition('?')[0].lower().endswith('.mkv') else 'mp4'
            name = f'{item.slug}_S{season:02d}E{episode:02d}.{ext}' if season else f'{item.slug}.{ext}'
            path, size, status = await run_limited(service.probe_and_download_media, src.url, workdir,
                max_bytes=limit, filename_hint=name, referer=src.page_url, user_id=uid)
            if status == 'ok' and path and path.is_file() and size == src.size_bytes and _current_view():
                await card.advance(3)
                await send_path(call.message, path, display_name=name, kind='document', allow_split=True,
                                caption=bidi_safe(html.escape(item.title_fa or item.title_en)))
                await db.movie_mark_watched(uid, item.slug, season, episode, quality=src.quality)
                await _send_feedback(
                    call.message, uid, slug=item.slug, season=season, episode=episode, provider_key=key,
                    c_code=_version_code(mode),
                    portal_name=providers.SLOTS[key].label,
                )
                return True
    return False


async def _render_provider_choice(call: CallbackQuery, item, season: int, episode: int, key: str, rows_in=()) -> None:
    """Show only the delivery choices for the auto-selected provider (never a site picker)."""
    slot = providers.SLOTS[key]
    back = f'mv:e:{item.slug}:{season}:{episode}' if season else f'mv:t:{item.slug}'
    if not service.valid_selection(item, season, episode):
        return
    text = 'روش دریافت را انتخاب کنید.'
    target = f'{item.slug}:{season}:{episode}:{key}:{_version_code(slot.mode)}'
    rows = [
        [InlineKeyboardButton(text='📥 دانلود مستقیم', callback_data=f'mv:link:{target}')],
        [InlineKeyboardButton(text='📦 ارسال کم‌حجم‌ترین فایل', callback_data=f'mv:small:{target}')],
    ]
    rows.append([InlineKeyboardButton(text='🔙 بازگشت', callback_data=back)])
    title = html.escape(item.title_fa or item.title_en)
    if episode:
        title += f' — فصل {season} قسمت {episode}'
    await _edit_card_or_send(call.message, bidi_safe(step_card('🎞️', slot.label, [title, text])),
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), prefer_caption=True)


@router.callback_query(F.data.startswith('mv:auto:'))
async def cb_auto_provider(call: CallbackQuery) -> None:
    """«دریافت از بهترین منبع»: race eligible providers, deliver the winner; legacy view as fallback."""
    parts = (call.data or '').split(':')
    if len(parts) != 6 or not all(n.isdecimal() for n in parts[3:5]) or parts[5] not in _CENSORSHIP_CODE_MAP:
        await call.answer('گزینه معتبر نیست.', show_alert=True)
        return
    selection = await _selection(call, parts)
    if not selection:
        return
    item, season, episode = selection
    if parts[5] == 'a':
        if not item.is_movie:
            await call.answer(_EXPIRED, show_alert=True)
            return
        await call.answer('ابتدا نسخهٔ با سانسور یا بدون سانسور را انتخاب کنید.', show_alert=True)
        return
    mode = _CENSORSHIP_CODE_MAP[parts[5]][0]
    uid = _uid_from(call)
    current = await _version_mode(uid)
    if current != mode and (current or season):
        await call.answer("نسخه تغییر کرده است. دوباره نسخهٔ دلخواه را انتخاب کنید.", show_alert=True)
        return
    await call.answer()
    await _find_provider(call, uid, item, season, episode, mode)


async def _find_provider(call, uid, item, season, episode, mode, *, previous=None):
    async with progress(call.message, uid, "بررسی منابع این نسخه") as status:
        await status.advance(2)
        stats = await db.provider_rating_stats()
        exclude = (previous['provider'],) if previous else ()
        choice = await ranking.race_auto_provider(item, season, episode, mode, stats=stats, exclude=exclude)
        if not _current_view():
            return
        if choice and choice.rows:
            await status.advance(3)
            if choice.key in ranking.PUBLIC_PORTALS:
                await _public_links(call, uid, item, season, episode, choice)
                return
            await _render_provider_choice(call, item, season, episode, choice.key, choice.rows)
            return
        def candidates(title):
            return service.filter_sources_by_censorship(service.select_episode_sources(title, season, episode), mode)

        if not candidates(item) and not previous:
            # Reuse the title's in-flight refresh when the user gets here before it finishes.
            task = runtime.start_enrichment(item, mode)
            if task:
                try:
                    item = await asyncio.wait_for(asyncio.shield(task), 6)
                except TimeoutError:
                    pass
            else:
                item = await _load_title(item.slug) or item
        if not _current_view():
            return
        if candidates(item):
            await status.advance(3)
        await _render_episode_delivery_view(call.message, uid, item, season, episode, censorship_mode=mode,
                                            exclude_portal=(previous or {}).get('portal_name', ''), checked=True)


async def _public_links(call, uid, item, season, episode, choice):
    """Deliver verified URLs directly. Signed URLs are kept out of SQLite."""
    label = service.portal_display_name(ranking.PUBLIC_PORTALS[choice.key])
    title = html.escape(item.title_fa or item.title_en)
    if season:
        title += f" — فصل {service.to_fa_digits(season)}، قسمت {service.to_fa_digits(episode)}"
    buttons = [[InlineKeyboardButton(text=f"📥 {r.quality or 'دانلود'} · {human_size(r.size_bytes)}", url=r.url)]
               for r in sorted(choice.rows, key=lambda r: r.size_bytes)]
    token = register_ctx_payload(uid, {"slug": item.slug, "season": season, "episode": episode,
                                      "provider": choice.key, "portal_name": label, "c_code": "c"})
    buttons.extend(_feedback_kb(token).inline_keyboard)
    back = f"mv:e:{item.slug}:{season}:{episode}" if season else f"mv:t:{item.slug}"
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=back)])
    await _edit_card_or_send(call.message, step_card("🎬", title, [
        _version_line(service.CENSORSHIP_CENSORED), f"منبع: {html.escape(label)}",
    ], "برای دانلود، کیفیت دلخواه را انتخاب کنید."), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith('mv:rt:'))
async def cb_provider_rate(call: CallbackQuery) -> None:
    """Toggle 👍/👎 for the delivered provider; stats self-rank future auto-selection."""
    parts = (call.data or '').split(':')
    if len(parts) != 4 or parts[3] not in ('p', 'n'):
        await call.answer('این امتیاز منقضی شده است.', show_alert=True)
        return
    token = parts[2]
    uid = _uid_from(call)
    payload = get_ctx_payload(token, uid)
    if not payload or not payload.get('slug') or not payload.get('provider'):
        await call.answer('این امتیاز منقضی شده است. دوباره فایل را دریافت کنید.', show_alert=True)
        return
    _pos, _neg, user_vote = await db.provider_vote_toggle(
        uid, str(payload.get("provider") or ""), str(payload.get("slug") or ""),
        1 if parts[3] == 'p' else -1,
    )
    await call.answer(
        'امتیاز شما برداشته شد.' if user_vote == 0 else ('ممنون! ثبت شد 👍' if user_vote == 1 else 'ممنون! ثبت شد 👎')
    )
    if call.message is not None:
        try:
            # Keep the verified download links, refresh and Back rows when the vote changes.
            updated = _feedback_kb(token, user_vote)
            original = getattr(call.message, 'reply_markup', None)
            if isinstance(original, InlineKeyboardMarkup):
                original_rows = original.inline_keyboard
                updated = InlineKeyboardMarkup(inline_keyboard=[
                    updated.inline_keyboard[0] if any((button.callback_data or '').startswith(f'mv:rt:{token}:')
                                                      for button in row) else row for row in original_rows
                ])
            await call.message.edit_reply_markup(reply_markup=updated)
        except Exception:
            pass


@router.callback_query(F.data.startswith('mv:alt:'))
async def cb_change_provider(call: CallbackQuery) -> None:
    """«🔄 تغییر منبع» after delivery: race the next-ranked provider, else next legacy portal."""
    parts = (call.data or '').split(':')
    if len(parts) != 3:
        await call.answer('این گزینه منقضی شده است.', show_alert=True)
        return
    uid = _uid_from(call)
    payload = get_ctx_payload(parts[2], uid)
    if not payload or not payload.get('provider') or payload.get('c_code') not in ('u', 'c'):
        await call.answer('این گزینه منقضی شده است. دوباره فایل را دریافت کنید.', show_alert=True)
        return
    item = await _load_title(str(payload.get("slug") or ""))
    season = int(payload.get("season") or 0)
    episode = int(payload.get("episode") or 0)
    if not item or not service.valid_selection(item, season, episode):
        await call.answer(_EXPIRED, show_alert=True)
        return
    mode = service.CENSORSHIP_UNCENSORED if payload.get("c_code") == "u" else service.CENSORSHIP_CENSORED
    await call.answer('بررسی منبع بعدی…')
    await _find_provider(call, uid, item, season, episode, mode, previous=payload)


@router.callback_query(F.data.startswith('mv:api:'))
@router.callback_query(F.data.startswith('mv:link:'))
@router.callback_query(F.data.startswith('mv:small:'))
async def cb_provider(call: CallbackQuery) -> None:
    parts = (call.data or '').split(':')
    if len(parts) not in (6, 7) or (len(parts) == 7 and parts[6] not in ('u', 'c')):
        await call.answer(_EXPIRED, show_alert=True)
        return
    selection = await _selection(call, parts)
    if not selection:
        return
    item, season, episode = selection
    action, key = parts[1], parts[5]
    if not providers.eligible(item, key):
        await call.answer(_EXPIRED, show_alert=True)
        return
    uid = _uid_from(call)
    slot = providers.SLOTS[key]
    mode = _CENSORSHIP_CODE_MAP[parts[6]][0] if len(parts) == 7 else slot.mode
    if not mode or (slot.mode and mode != slot.mode):
        await call.answer(_EXPIRED, show_alert=True)
        return
    if action != 'api' and (await _version_mode(uid) or mode) != mode:
        await call.answer('نسخهٔ انتخابی تغییر کرده است. صفحهٔ اثر را دوباره باز کنید.', show_alert=True)
        return
    await call.answer()
    async with progress(call.message, uid, 'بررسی فایل انتخابی') as status:
        await status.advance(2)
        await _provider_result(call, item, season, episode, key, mode, action, status)


async def _provider_result(call, item, season, episode, key, mode, action, status):
    slug = item.slug
    slot = providers.SLOTS[key]
    target = f'{slug}:{season}:{episode}:{key}:{_version_code(mode)}'
    rows = []
    back = f'mv:e:{slug}:{season}:{episode}' if season else f'mv:t:{slug}'
    text = 'فایل قابل دریافت موجود نیست.'
    try:
        if slot.adapter.resolve is None:
            text = 'اتصال به این منبع تنظیم نشده است. فایل قابل دریافت موجود نیست.'
        else:
            if action == 'api':
                if ranking.matching_releases(key, item, season, episode, mode, await providers.lookup(key, item, season, episode)):
                    await status.advance(3)
                    text = 'روش دریافت را انتخاب کنید.'
                    rows = [[InlineKeyboardButton(text='📥 دانلود مستقیم', callback_data=f'mv:link:{target}')],
                            [InlineKeyboardButton(text='📦 ارسال کم‌حجم‌ترین فایل', callback_data=f'mv:small:{target}')]]
            else:
                files = ranking.matching_releases(key, item, season, episode, mode,
                                                   await providers.verified(key, item, season, episode))
                if not _current_view():
                    return
                back = f'mv:api:{target}'
                if files and action == 'small':
                    if await _send_smallest(call, item, season, episode, key, files, mode):
                        return
                    text = 'ارسال فایل ممکن نشد. دانلود مستقیم را امتحان کنید.'
                elif files:
                    await status.advance(3)
                    text = 'برای دریافت پیوند تازه، «تازه‌سازی» را بزنید.'
                    rows = [[InlineKeyboardButton(text=f'📥 {r.quality} · {human_size(r.size_bytes)}', url=r.url)] for r in files]
                    _fb_tok = register_ctx_payload(_uid_from(call), {
                        "slug": item.slug, "season": season, "episode": episode, "provider": key,
                        "c_code": _version_code(mode),
                        "portal_name": slot.label,
                    })
                    rows.extend(_feedback_kb(_fb_tok).inline_keyboard)
                rows.append([InlineKeyboardButton(text='🔄 تازه‌سازی', callback_data=call.data)])
    except PreviewModeIdle:
        text = ui_preview_notice_html()
    except Exception as exc:
        log.warning('Movie provider %s: %s', key, type(exc).__name__)
        text = 'دریافت از این منبع کامل نشد.'
        rows.append([InlineKeyboardButton(text='🔄 تلاش دوباره', callback_data=call.data)])
    rows.append([InlineKeyboardButton(text='🔙 بازگشت', callback_data=back)])
    title = html.escape(item.title_fa or item.title_en)
    if episode:
        title += f' — فصل {season} قسمت {episode}'
    await _edit_card_or_send(call.message, bidi_safe(step_card('🎞️', slot.label, [title, text])),
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), prefer_caption=True)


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
    await call.answer("در حال پیدا کردن تریلر…")
    back = (f"mv:e:{item.slug}:{season}:{episode}" if episode else
            f"mv:s:{item.slug}:{season}:1" if season else f"mv:t:{item.slug}")
    retry = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تلاش دوباره", callback_data=call.data)],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data=back)],
    ])
    label = f"تریلر فصل {service.to_fa_digits(season)}" if season else "تریلر"
    if episode:
        label += f' قسمت {service.to_fa_digits(episode)}'
    caption = bidi_safe(f"🎬 <b>{html.escape(item.title_fa or item.title_en)}</b> — {label}")
    cache_id = f'trailer:{item.slug}:{season}' + (f':{episode}' if episode else '')
    key = db.file_cache_key(cache_id, "mp4-720p")

    async def deliver(job: Job) -> None:
        job.stage(2)
        result = await trailers.fetch_trailer(item, job.workdir, season=season,
                                              on_processing=lambda: job.stage(2), episode=episode)
        await job.advance(3)
        fid, kind = await send_path(job.message, result.path, display_name=f"{item.slug}_trailer.mp4",
                                    caption=caption, kind="video", allow_split=False)
        await cache_sent(key, fid, kind)

    try:
        await run_job(call.message, _uid_from(call), label, deliver, cache_key=key, caption=caption)
    except PreviewModeIdle:
        await call.message.answer(ui_preview_notice_html(), parse_mode="HTML")
    except Exception as exc:
        log.warning("Movie trailer delivery failed (%s, season %s): %s", item.slug, season, exc)
        text = f'{label} در دسترس نیست.'
        if isinstance(exc, trailers.TrailerUnavailable) and exc.watch_url:
            retry.inline_keyboard.insert(0, [InlineKeyboardButton(text='🎬 مشاهده در یوتیوب', url=exc.watch_url)])
            text = f'{label} پیدا شد، اما دریافت فایل ممکن نشد. می‌توانید آن را در یوتیوب ببینید.'
        await call.message.answer(step_card("🎬", "تریلر دریافت نشد", [text],
                                            "کمی بعد «تلاش دوباره» را بزنید یا به صفحهٔ اثر برگردید."),
                                  reply_markup=retry, parse_mode="HTML")


async def _deliver_media(call: CallbackQuery, *, kind: str) -> None:
    """Shared real delivery handler for `🎬 پخش ویدیو` (`mv:pv:`) and `📁 فایل دانلود` (`mv:pf:`)."""
    parts = call.data.split(":", 5)
    if len(parts) < 6:
        await call.answer(_EXPIRED, show_alert=True)
        return
    selection = await _selection(call, parts)
    if not selection:
        return
    item, season, ep = selection
    slug = item.slug
    source_id = parts[5]
    await call.answer("در حال آماده‌سازی نسخه انتخابی…")
    sources = service.select_episode_sources(item, season, ep)
    src = next((source for source in sources if _source_token(source) == source_id), None)
    # Accept old keyboards only when their version still matches the user's explicit preference.
    if src is None and source_id.isdecimal() and len(source_id) <= 4 and int(source_id) < len(sources):
        src = sources[int(source_id)]
    uid = _uid_from(call)
    mode = await _version_mode(uid)
    if src is None or not src.is_direct_media or not mode or src.effective_censorship != mode:
        if call.message:
            await _render_episode_delivery_view(call.message, uid, item, season, ep)
        return
    max_bytes = limit_bypass.get_max_bypass_bytes()
    loc_fa = "نسخه کامل" if season == 0 else f"فصل {season} قسمت {ep}"
    q_lbl = src.quality or "اعلام نشده"
    audio_badge = service.audio_badge_label(src.audio_tag)
    cens_badge = service.censorship_badge_label(src.effective_censorship)
    cens_part = f" · {cens_badge}" if cens_badge else ""
    portal_name = service.portal_display_name(src.mirror or src.page_url)
    portal_part = f" · 🌐 {html.escape(portal_name)}" if portal_name else ""
    ext = ".mkv" if src.url.lower().split("?")[0].endswith(".mkv") else ".mp4"
    base_name = item.title_en or item.title_fa or slug
    fname = f"{base_name}_S{season:02d}E{ep:02d}_{q_lbl}{ext}" if season > 0 else f"{base_name}_{q_lbl}{ext}"

    # Oversized releases are resolved without downloading or silently changing the user's choice.
    if src.size_bytes and src.size_bytes > max_bytes:
        await _offer_delivery_fallback(call, item, src, season, ep, max_bytes=max_bytes)
        return

    if call.message is None:
        return

    mode_fa = "پخش ویدیو" if kind == "video" else "فایل دانلود"
    wait_html = f"{mode_fa} · {html.escape(item.title_fa or item.title_en)} — {loc_fa}"
    try:
        async with job_workdir(call.message, wait_html, user_id=uid) as (workdir, _status):
            path, size_bytes, dl_status = await run_limited(
                service.probe_and_download_media,
                src.url,
                workdir,
                max_bytes=max_bytes,
                filename_hint=fname,
                referer=src.page_url,
                user_id=uid,
            )
            if dl_status in ('html_page', 'error'):
                renewed = await service.refresh_release(item, src)
                if renewed:
                    path, size_bytes, dl_status = await run_limited(
                        service.probe_and_download_media, renewed.url, workdir, max_bytes=max_bytes,
                        filename_hint=fname, referer=renewed.page_url, user_id=uid)
                    if dl_status in ('ok', 'too_large'):
                        item = replace(item, sources=tuple(renewed if s == src else s for s in item.sources))
                        await db.movie_cache_upsert(item.to_cache_dict())
                        src = renewed
            if not _current_view():
                return
            if dl_status == "ok" and path is not None and path.is_file():
                cap = (
                    f"🎬 <b>{html.escape(item.title_fa)}</b> — {loc_fa}\n"
                    f"📺 <code>{html.escape(q_lbl)}</code> · {audio_badge}{cens_part}{portal_part} · <code>{human_size(size_bytes)}</code>"
                )
                await _status.advance(3)
                await send_path(
                    call.message,
                    path,
                    display_name=fname,
                    caption=cap,
                    kind=kind,
                    sign=True,
                    allow_split=True,
                )
                await db.movie_mark_watched(uid, slug, season, ep, quality=src.quality)
                await _send_feedback(
                    call.message, uid, slug=slug, season=season, episode=ep,
                    provider_key=service.provider_key_for_source(src),
                    c_code="u" if mode == service.CENSORSHIP_UNCENSORED else "c",
                    portal_name=portal_name,
                )
                return

            if dl_status == "too_large":
                await _offer_delivery_fallback(call, item, src, season, ep, max_bytes=max_bytes)
                return

            if dl_status == "html_page":
                await call.message.answer(
                    with_signature(
                        step_card(
                            "📦",
                            "دریافت این نسخه کامل نشد",
                            [
                                "◈ این منبع فایل قابل ارسال در تلگرام را تحویل نداد.",
                                f"📺 <b>نسخه:</b> <code>{html.escape(q_lbl)}</code> · {audio_badge}{cens_part}",
                                "◉ یک کیفیت پایین‌تر یا منبع دیگر را امتحان کنید.",
                            ],
                            "«انتخاب کیفیت یا منبع دیگر» را بزنید:",
                        )
                    ),
                    reply_markup=_delivery_retry_kb(slug, season, ep),
                    parse_mode="HTML",
                )
                return

            await call.message.answer(
                with_signature(
                    step_card(
                        "⚠️",
                        "خطا در دریافت فایل از سرور منبع",
                        [
                            "◈ سرور منبع در حال حاضر پاسخ نداد یا لینک منقضی شده است.",
                            "◉ کیفیت یا منبع دیگری را انتخاب کنید و دوباره دکمه دریافت را بزنید.",
                        ],
                    )
                ),
                reply_markup=_delivery_retry_kb(slug, season, ep),
                parse_mode="HTML",
            )
    except PreviewModeIdle:
        await call.message.answer(ui_preview_notice_html(), parse_mode="HTML")
    except Exception as exc:
        await call.message.answer(
            format_error_reply("⚠️", "خطا در ارسال ویدیو/فایل", exc, context="download"),
            reply_markup=_delivery_retry_kb(slug, season, ep),
            parse_mode="HTML",
        )


async def _offer_delivery_fallback(
    call: CallbackQuery, item: service.TitleItem, selected: service.MediaSource,
    season: int, ep: int, *, max_bytes: int,
) -> None:
    if call.message is None:
        return
    async with progress(call.message, _uid_from(call), "بررسی حجم فایل و نسخه‌های کم‌حجم‌تر") as card:
        await card.advance(2)
        await _show_fallback(call, item, selected, season, ep, max_bytes, card)


async def _show_fallback(call, item, selected, season, ep, max_bytes, card):
    source, status = await service.resolve_delivery_fallback(item, selected, max_bytes=max_bytes)
    retry = _delivery_retry_kb(item.slug, season, ep)
    if source is None:
        await call.message.answer(with_signature(step_card("⚠️", "لینک دانلود قابل بررسی نبود", [
            "منبع در حال حاضر فایل و حجم دقیق آن را تحویل نمی‌دهد؛ لینک تأییدشده‌ای برای این نسخه ندارم.",
        ], "«انتخاب کیفیت یا منبع دیگر» را بزنید:")), reply_markup=retry, parse_mode="HTML")
        return
    # Cache the actual byte count, including cases where the portal's estimate was wrong.
    updated = replace(item, sources=tuple(source if s.url == source.url else s for s in item.sources))
    await db.movie_cache_upsert(updated.to_cache_dict())
    service._remember_titles([updated])
    await card.advance(3)
    location = "نسخه کامل فیلم" if season == 0 else f"فصل {season}، قسمت {ep}"
    lines = [
        f"🎬 <b>عنوان:</b> {html.escape(item.title_fa or item.title_en)} — {location}",
        f"📺 <b>کیفیت:</b> <code>{html.escape(source.quality or 'اعلام نشده')}</code> · "
        f"{service.audio_badge_label(source.audio_tag)} · {service.censorship_badge_label(source.effective_censorship)}",
        f"📦 <b>حجم دقیق:</b> <code>{source.size_bytes:,}</code> بایت ({human_size(source.size_bytes)})",
    ]
    if status == "smaller":
        lines.append("این فایل در محدودهٔ ارسال چنته است؛ نسخهٔ با سانسور یا بدون سانسور و زبان صدا حفظ شده است.")
        token = _source_token(source)
        rows = [[
            InlineKeyboardButton(text=f"🎬 پخش {source.quality or 'این فایل'}", callback_data=f"mv:pv:{item.slug}:{season}:{ep}:{token}"),
            InlineKeyboardButton(text="📁 دریافت فایل", callback_data=f"mv:pf:{item.slug}:{season}:{ep}:{token}"),
        ], *retry.inline_keyboard[:1]]
        title = "فایل قابل ارسال پیدا شد"
        prompt = "«دریافت فایل» را بزنید:"
    else:
        lines.append("کیفیت ۴۸۰ یا ۷۲۰ با همین نسخه و زبان صدا زیر سقف ارسال پیدا نشد؛ این لینک، خودِ فایل است و حجم آن بررسی شد.")
        rows = [[InlineKeyboardButton(text="⬇️ دانلود مستقیم فایل", url=source.url)]]
        copy = safe_copy_btn("📋 کپی لینک دانلود", source.url)
        if copy:
            rows.append([copy])
        rows.extend(retry.inline_keyboard[:1])
        title = "دانلود مستقیم این نسخه"
        prompt = "«دانلود مستقیم فایل» را بزنید:"
    await call.message.answer(with_signature(step_card("📦", title, lines, prompt)),
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


@router.callback_query(F.data.startswith("mv:pv:"))
async def cb_deliver_video(call: CallbackQuery) -> None:
    await _deliver_media(call, kind="video")


@router.callback_query(F.data.startswith("mv:pf:"))
async def cb_deliver_file(call: CallbackQuery) -> None:
    await _deliver_media(call, kind="document")


@router.callback_query(F.data == "mv:fl")
async def cb_follow_list(call: CallbackQuery) -> None:
    await call.answer()
    items = await _load_follow_view(_uid_from(call))
    await _edit_card_or_send(call.message, _follow_list_html(items), reply_markup=_follow_list_kb(items))


@router.callback_query(F.data.startswith("mv:fi:"))
async def cb_follow_item(call: CallbackQuery) -> None:
    slug = call.data.split(":", 2)[2]
    uid = _uid_from(call)
    follows = await db.movie_list_follows(uid)
    row = next((f for f in follows if f["slug"] == slug), None)
    if not row:
        await call.answer("این عنوان در لیست دنبال کردن شما نیست.", show_alert=True)
        return
    await call.answer()
    wset = await db.movie_watched_set(uid, slug)
    done = service.is_title_complete(wset, row.get("seasons") or ())
    mark = " ✅" if done else ""
    await _edit_card_or_send(
        call.message,
        step_card(
            "🔔",
            f"{html.escape(_display_title(row['title_fa'], row['title_en']))}{mark}",
            [
                f"◈ <b>نوع اثر:</b> {html.escape(row.get('kind') or 'سریال')}",
                f"◉ <b>وضعیت تماشا:</b> {'تکمیل‌شده ✅' if done else 'در حال پیگیری'}",
            ],
            "می‌توانید وارد صفحه اثر شوید یا آن را از لیست حذف کنید:",
        ),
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
    entries = await _load_watch_view(uid)
    match = next(((e, done) for e, done in entries if e["slug"] == slug), None)
    if not match:
        await call.answer("این مورد در تاریخچه شما نیست.", show_alert=True)
        return
    entry, done = match
    await call.answer()
    mark = " ✅" if done else ""
    loc = "نسخه کامل فیلم" if entry["season"] == 0 else f"فصل {entry['season']}، قسمت {entry['episode']}"
    q_text = f" [<code>{html.escape(entry['quality'])}</code>]" if entry.get("quality") else ""
    next_ep: tuple[int, int] | None = None
    if entry.get("seasons"):
        wset = await db.movie_watched_set(uid, slug)
        next_ep = service.next_unwatched_episode(wset, entry["seasons"])
    await _edit_card_or_send(
        call.message,
        with_signature(
            step_card(
                "👁️",
                f"{html.escape(_display_title(entry['title_fa'], entry['title_en']))}{mark}",
                [
                    f"◈ <b>آخرین مشاهده:</b> {loc}{q_text}",
                    f"🕒 <b>زمان ثبت:</b> <code>{html.escape(entry.get('watched_at') or '')}</code>",
                    f"◉ <b>وضعیت کل اثر:</b> {'کاملاً دیده‌شده ✅' if done else 'در حال تماشا'}",
                ],
                "برای بازگشت سریع به فصل‌ها یا دریافت فایل ادامه دهید:",
            )
        ),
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
            watched_set = await db.movie_watched_set(uid, slug)
            nxt = service.next_unwatched_episode(watched_set, item.seasons) if item.seasons else None
            season, episode = nxt if nxt else (1, 1)
        await db.movie_watching_add(
            uid,
            slug,
            _display_title(item.title_fa, item.title_en),
            item.kind,
            season=season,
            episode=episode,
        )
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
        with_signature(
            step_card(
                "📺",
                f"{html.escape(row['title'])}",
                [
                    f"◈ <b>نوع اثر:</b> {html.escape(row.get('media_type') or '')}",
                    f"◉ <b>موقعیت ذخیره‌شده:</b> {_now_watching_loc(row)}",
                    f"🕒 <b>آخرین بروزرسانی:</b> <code>{html.escape(row.get('updated_at') or '')}</code>",
                ],
                "برای ادامه تماشا وارد صفحه اثر شوید یا آن را از لیست حذف کنید:",
            )
        ),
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

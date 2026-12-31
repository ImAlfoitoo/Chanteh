"""Music Finder handler: paginated picker, direct music link resolver, lyrics/.lrc, 30s preview & per-card tokens."""
from __future__ import annotations

import asyncio
import html
import logging
import re
from pathlib import Path

import aiohttp
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import ToolMissing, settings
from core.emoji_helper import emoji
from core.handlers import cleanup_state_workdir, clear_state
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from database import db
from modules.downloader import service as dl_service
from modules.file_fetcher import service as ff_service
from modules.music_finder import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    glass_box,
    job_workdir,
    output_actions_kb,
    register_ctx_payload,
    step_card,
    tool_card,
)
from utils.cache import UserTokenStore
from utils.http import http_session
from utils.job_queue import progress, run_blocking
from utils.queue_manager import run_limited
from utils.tg_files import (
    FileTooBig,
    MEDIA_FILTER,
    PHOTO_LIMIT,
    cleanup,
    human_size,
    new_workdir,
    save_incoming,
    send_cached,
    send_path,
    with_signature,
)

log = logging.getLogger("chanteh.music_finder")
router = Router(name="music_finder")
LABEL = TOOL_LABELS["music_finder"]
_INFLIGHT_DL: set[tuple[int, str]] = set()
_PAGE_SIZE = 5
_PREVIEW_MAX_BYTES = 10 * 1024 * 1024

_TRACK_STORE: UserTokenStore[dict] = UserTokenStore(ttl_seconds=1800.0, max_size=400, token_nbytes=6)
_SEARCH_STORE: UserTokenStore[dict] = UserTokenStore(ttl_seconds=1800.0, max_size=200, token_nbytes=6)

_REMIX_PREFIX_RE = re.compile(r"^(?:ریمیکس|remix)\s+", re.I)
_AI_PREFIX_RE = re.compile(r"^(?:هوش\s*مصنوعی|گوش\s*مصنوعی|ai\s*cover|ai\s*audio|ai)\s+", re.I)
_IMAGE_DOC_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


class MusicSG(StatesGroup):
    waiting = State()


def _register_track_entry(
    uid: int,
    info: dict,
    query: str,
    *,
    preferred_url: str = "",
    has_local_src: bool = False,
    dsp_src: str | None = None,
    dsp_name: str | None = None,
    workdir: str | None = None,
) -> str:
    return _TRACK_STORE.register(
        uid,
        {
            "info": dict(info),
            "query": query,
            "preferred_url": preferred_url,
            "has_local_src": has_local_src,
            "dsp_src": dsp_src,
            "dsp_name": dsp_name,
            "workdir": workdir,
        },
    )


def _track_token_kb(
    tok: str,
    *,
    has_preview: bool = False,
    has_local_src: bool = False,
    actions: InlineKeyboardMarkup | None = None,
) -> InlineKeyboardMarkup:
    """Neutral per-card tokenized inline keyboard (older cards never collide)."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🎵 دریافت MP3", callback_data=f"mf:t:dl:{tok}"),
            InlineKeyboardButton(text="📝 متن آهنگ", callback_data=f"mf:t:lyr:{tok}"),
        ],
    ]
    row2: list[InlineKeyboardButton] = []
    if has_preview:
        row2.append(InlineKeyboardButton(text="▶️ پیش‌شنیدن ۳۰ ثانیه", callback_data=f"mf:t:prev:{tok}"))
    row2.append(InlineKeyboardButton(text="🎬 موزیک ویدیو", callback_data=f"mf:t:vid:{tok}"))
    rows.append(row2)
    rows.append([
        InlineKeyboardButton(text="🎛 ریمیکس", callback_data=f"mf:t:rmx:{tok}"),
        InlineKeyboardButton(text="🤖 نسخه AI", callback_data=f"mf:t:ai:{tok}"),
    ])
    if has_local_src:
        rows.append([InlineKeyboardButton(text="🎚 افکت صوتی محلی", callback_data="mf:local")])
    if actions:
        rows.extend(actions.inline_keyboard)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _track_inline_kb(
    *,
    actions: InlineKeyboardMarkup | None = None,
    has_local_src: bool = False,
    tok: str | None = None,
    has_preview: bool = False,
    compact_card: bool = False,
) -> InlineKeyboardMarkup:
    """Neutral inline actions for track cards (legacy callback aliases preserved when tok is None or on legacy flows)."""
    if compact_card and tok:
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(text="🎵 دریافت MP3", callback_data="mf:dl"),
                InlineKeyboardButton(text="📝 متن آهنگ", callback_data=f"mf:t:lyr:{tok}"),
            ]
        ]
        if has_preview:
            rows.append([InlineKeyboardButton(text="▶️ پیش‌شنیدن ۳۰ ثانیه", callback_data=f"mf:t:prev:{tok}")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    rows = [
        [
            InlineKeyboardButton(text="🎵 دریافت MP3", callback_data="mf:dl"),
            InlineKeyboardButton(text="🎬 موزیک ویدیو", callback_data="mf:vid"),
        ],
        [
            InlineKeyboardButton(text="🎛 ریمیکس", callback_data="mf:remix"),
            InlineKeyboardButton(text="🤖 نسخه AI", callback_data="mf:ai"),
        ],
    ]
    if tok:
        extra_row = [InlineKeyboardButton(text="📝 متن آهنگ", callback_data=f"mf:t:lyr:{tok}")]
        if has_preview:
            extra_row.append(InlineKeyboardButton(text="▶️ پیش‌شنیدن ۳۰ ثانیه", callback_data=f"mf:t:prev:{tok}"))
        rows.append(extra_row)
    if has_local_src:
        rows.append([InlineKeyboardButton(text="🎚 افکت صوتی محلی", callback_data="mf:local")])
    if actions:
        rows.extend(actions.inline_keyboard)
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Backward-compatible alias for legacy callers/tests
_dl_kb = _track_inline_kb


def _local_dsp_kb(mode: str = "remix") -> InlineKeyboardMarkup:
    table = service.REMIX_PRESETS if mode == "remix" else service.AI_AUDIO_PRESETS
    rows = [
        [InlineKeyboardButton(text=f"▸ {label}", callback_data=f"mf:dsp:{mode}:{key}")]
        for key, (label, _) in table.items()
    ]
    other_mode = "ai" if mode == "remix" else "remix"
    other_label = "🎚 نمایش افکت‌های صوتی" if mode == "remix" else "🎛 نمایش سبک‌های ریمیکس محلی"
    rows.append([InlineKeyboardButton(text=other_label, callback_data=f"mf:dsp_tab:{other_mode}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _fa_digits(value: str | int) -> str:
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _render_search_picker(query: str, tracks: list[dict], page: int, tok: str) -> tuple[str, InlineKeyboardMarkup]:
    total = len(tracks)
    pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * _PAGE_SIZE
    slice_tracks = tracks[start : start + _PAGE_SIZE]

    lines = [f"◈ جست‌وجو: <b>{html.escape(query)}</b> ({_fa_digits(total)} نتیجه)", ""]
    rows: list[list[InlineKeyboardButton]] = []
    for offset, tr in enumerate(slice_tracks):
        idx = start + offset
        title = str(tr.get("title") or "بدون عنوان").strip()
        artist = str(tr.get("artist") or "نامشخص").strip()
        dur = service.format_duration(tr.get("duration_sec"))
        dur_txt = f" ({dur})" if dur else ""
        lines.append(f"{_fa_digits(idx + 1)}. 🎵 <b>{html.escape(title)}</b> — {html.escape(artist)}{html.escape(dur_txt)}")
        btn_label = f"{idx + 1}. {title} — {artist}{dur_txt}"
        if len(btn_label) > 48:
            btn_label = btn_label[:47].rstrip() + "…"
        rows.append([InlineKeyboardButton(text=btn_label, callback_data=f"mf:pick:{tok}:{idx}")])

    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️ قبلی", callback_data=f"mf:page:{tok}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"صفحه {_fa_digits(page + 1)}/{_fa_digits(pages)}", callback_data="mf:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️ بعدی", callback_data=f"mf:page:{tok}:{page + 1}"))
        rows.append(nav)

    text = with_signature(step_card("🔎", "نتایج جست‌وجوی آهنگ", lines, "یک آهنگ را انتخاب کنید:"))
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(MusicSG.waiting)
    await state.update_data(last_query="", last_sc_url="", last_info=None, dsp_src=None, dsp_name=None)
    await message.answer(
        tool_card(
            emoji("music"),
            "پیدا کردن نام و فایل آهنگ",
            "یک تکه آهنگ بفرستید تا نام آهنگ و خواننده پیدا شود؛ یا نام، بخشی از شعر و لینک آهنگ را ارسال کنید.",
            [
                "<b>جست‌وجوی سریع فارسی و انگلیسی:</b> نمایش فهرست نتایج با مدت زمان، کاورآرت، پیش‌شنیدن ۳۰ ثانیه و دریافت MP3 با تگ‌های کامل",
                "<b>متن آهنگ و فایل هماهنگ:</b> دریافت متن کامل آهنگ و فایل LRC هماهنگ با زمان پخش در صورت وجود",
                "<b>شناسایی دقیق و ضدنویز:</b> تشخیص سریع از ویس، صوت، ویدیو و اسکرین‌شات به همراه گزینه‌های موزیک ویدیو، ریمیکس و نسخه AI",
            ],
            "هر فایل تا ۲۰ مگابایت.",
            "برای تشخیص بهتر، بخشی را بفرستید که آهنگ واضح‌تر شنیده می‌شود.",
            send_now="ویس، فایل صوتی، ویدیو، اسکرین‌شات، لینک یا نام/بخشی از متن آهنگ را ارسال کنید",
            example="مرغ سحر شجریان",
            output="فهرست نتایج، مشخصات کامل، متن آهنگ و فایل صوتی MP3 با کاورآرت",
        ),
        reply_markup=grid([], placeholder="ویس، صوت، ویدیو، لینک یا نام آهنگ را ارسال کنید…"),
        parse_mode="HTML",
    )


def _format_track_card(info: dict, *, badge: str = "") -> str:
    """Render recognized/found track metadata into a BiDi-safe glass card (Telegram UI layer)."""
    mode = info.get("mode") or ""
    if badge:
        parts = badge.split(" ", 1)
        icon, title = (parts[0], parts[1]) if len(parts) == 2 else ("🎵", badge)
    elif mode == "remix":
        icon, title = "🎛", "ریمیکس پیدا‌شده"
    elif mode == "ai":
        icon, title = "🤖", "نسخه هوش مصنوعی"
    else:
        icon, title = "🎵", "آهنگ شناسایی‌شده"

    meta_lines = [
        f"◈ <b>عنوان:</b> {html.escape(str(info.get('title') or ''))}",
        f"◉ <b>خواننده / سازنده:</b> {html.escape(str(info.get('artist') or 'نامشخص'))}",
    ]
    if info.get("album"):
        meta_lines.append(f"○ <b>آلبوم:</b> {html.escape(str(info['album']))}")
    if info.get("year"):
        meta_lines.append(f"○ <b>سال انتشار:</b> {html.escape(str(info['year']))}")
    dur_fmt = service.format_duration(info.get("duration_sec"))
    if dur_fmt:
        meta_lines.append(f"○ <b>مدت زمان:</b> {dur_fmt}")
    if info.get("genre"):
        meta_lines.append(f"○ <b>سبک:</b> {html.escape(str(info['genre']))}")
    if info.get("match_note"):
        meta_lines.append(f"○ <b>روش تشخیص:</b> {html.escape(str(info['match_note']))}")

    ordered, sh_url = service.ordered_track_links(info)
    source_lines: list[str] = []
    if ordered:
        link_chips = [
            f'{service.PLATFORM_META[key][0]} <a href="{html.escape(raw_url, quote=True)}">{service.PLATFORM_META[key][1]}</a>'
            for key, raw_url in ordered.items()
        ]
        source_lines.append("🔗 <b>منبع و لینک‌ها:</b> " + " | ".join(link_chips))
    elif sh_url:
        plat_name = html.escape(info.get("source_platform") or ("سرویس شناسایی آهنگ" if "shazam.com" in sh_url.lower() else "لینک منبع"))
        source_lines.append(f'🔗 <b>منبع:</b> <a href="{html.escape(sh_url, quote=True)}">{plat_name}</a>')
    else:
        source_lines.append("🔗 <b>منبع:</b> جست‌وجوی آزاد وب")

    return step_card(icon, title, meta_lines + [""] + source_lines)


def _source_caption_line(info: dict) -> str:
    links = info.get("links") or {}
    for key in service.PLATFORM_PRIORITY:
        u = links.get(key)
        if u:
            _, name = service.PLATFORM_META[key]
            return bidi_safe(f'🔗 منبع: <a href="{html.escape(u, quote=True)}">{name}</a>')
    raw_url = (info.get("source_url") or info.get("shazam_url") or "").strip()
    if raw_url:
        plat = html.escape(info.get("source_platform") or "منبع اصلی")
        return bidi_safe(f'🔗 منبع: <a href="{html.escape(raw_url, quote=True)}">{plat}</a>')
    return "🔗 منبع: جست‌وجوی آزاد وب"


def _track_caption(meta: dict) -> str | None:
    if not meta.get("title"):
        return None
    artist = f" — {html.escape(str(meta['artist']))}" if meta.get("artist") else ""
    return step_card("🎵", f"{html.escape(str(meta['title']))}{artist}", [_source_caption_line(meta)])


def _best_preferred_url(info: dict) -> str:
    links = info.get("links") or {}
    src_url = (info.get("source_url") or "").strip()
    vid = (info.get("video_id") or "").strip()
    if vid:
        return src_url if ("music.youtube.com" in src_url or "youtu" in src_url) else f"https://music.youtube.com/watch?v={vid}"
    return (links.get("soundcloud") or src_url or links.get("youtube_music") or "").strip()


async def _fetch_and_send_audio(
    target_msg: Message,
    uid: int,
    query: str,
    *,
    preferred_url: str | None = None,
    info: dict | None = None,
    cover_path: Path | None = None,
    code: str = "mp3",
    kind: str = "audio",
    label: str = "فایل صوتی کامل (MP3)",
    has_local_src: bool = False,
    tok: str | None = None,
    tokenized_actions: bool = False,
    status=None,
) -> bool:
    """Download, tag with real ID3 cover art (for MP3), and send audio/video with neutral Inline options."""
    if status is None:
        async with progress(target_msg, uid, f"دریافت {label}") as card:
            return await _fetch_and_send_audio(
                target_msg,
                uid,
                query,
                preferred_url=preferred_url,
                info=info,
                cover_path=cover_path,
                code=code,
                kind=kind,
                label=label,
                has_local_src=has_local_src,
                tok=tok,
                tokenized_actions=tokenized_actions,
                status=card,
            )
        return False

    meta = info if isinstance(info, dict) else {}
    cache_key = service.canonical_track_cache_key(
        code,
        video_id=str(meta.get("video_id") or ""),
        artist=str(meta.get("artist") or ""),
        title=str(meta.get("title") or ""),
        query=query,
    )
    cap = _track_caption(meta)
    has_preview = bool(meta.get("preview_url"))

    def _build_post_kb(actions_kb: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
        if tokenized_actions and tok:
            return _track_token_kb(tok, has_preview=has_preview, has_local_src=has_local_src, actions=actions_kb)
        return _track_inline_kb(actions=actions_kb, has_local_src=has_local_src, tok=tok, has_preview=has_preview)

    cached = await db.cache_get(cache_key)
    if cached:
        fid, _, ftype = cached.partition("|")
        try:
            await status.advance(2)
            await status.advance(3)
            await send_cached(target_msg, fid, ftype or kind, caption=cap)
        except Exception as exc:
            if not any(word in str(exc).lower() for word in ("wrong file", "file_id_invalid", "file reference", "file_reference", "invalid file")):
                raise
            await db.cache_delete(cache_key)
        else:
            name = f"{query}.mp4" if kind == "video" else f"{query}.mp3"
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype or kind, "file_id": fid, "file_name": name})
            actions = output_actions_kb(ftype or kind, name, source="music_finder", token=ctx_tok)
            await target_msg.answer(
                "✨ <b>گزینه‌های بیشتر برای این آهنگ:</b>",
                reply_markup=_build_post_kb(actions),
                parse_mode="HTML",
            )
            return True

    workdir = new_workdir(uid)
    try:
        try:
            files = await run_limited(
                dl_service.download_query,
                query,
                workdir,
                code,
                preferred_url=preferred_url if code == "mp3" else None,
                user_id=uid,
                status_msg=status,
            )
        except TypeError:
            files = await run_limited(dl_service.download_query, query, workdir, code, user_id=uid, status_msg=status)
        if not files:
            raise RuntimeError("no output")

        deliver_path = files[0]
        tg_thumb: Path | None = None
        if kind == "audio" and code == "mp3":
            deliver_path, tg_thumb = await service.ensure_mp3_with_cover(
                deliver_path,
                workdir / "tagged",
                info=meta,
                cover_path=cover_path if (cover_path and cover_path.is_file()) else None,
            )

        send_kwargs: dict = {"kind": kind, "caption": cap}
        if kind == "audio":
            if tg_thumb is not None:
                send_kwargs["thumbnail"] = tg_thumb
            if meta.get("title"):
                send_kwargs["title"] = str(meta["title"])
            if meta.get("artist"):
                send_kwargs["performer"] = str(meta["artist"])
            if meta.get("duration_sec"):
                send_kwargs["duration"] = int(round(float(meta["duration_sec"])))

        await status.advance(3)
        fid, ftype = await send_path(target_msg, deliver_path, display_name=deliver_path.name, **send_kwargs)
        if fid:
            await db.cache_put(cache_key, f"{fid}|{ftype}", ftype)
        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": deliver_path.name}) if fid else None
        actions = output_actions_kb(ftype or kind, deliver_path.name, source="music_finder", token=ctx_tok)
        await target_msg.answer(
            "✨ <b>گزینه‌های بیشتر برای این آهنگ:</b>",
            reply_markup=_build_post_kb(actions),
            parse_mode="HTML",
        )
        return True
    except asyncio.TimeoutError:
        err_kb = _track_token_kb(tok, has_preview=has_preview, has_local_src=has_local_src) if (tokenized_actions and tok) else _track_inline_kb(has_local_src=has_local_src, tok=tok, has_preview=has_preview)
        await target_msg.answer(
            step_card(
                emoji("error"),
                "زمان دریافت به پایان رسید",
                [f"◈ زمان دریافت {label} بیش از حد طولانی شد؛ مشخصات و لینک‌های منبع بالا آماده هستند."],
            ),
            reply_markup=err_kb,
            parse_mode="HTML",
        )
        return False
    except FileTooBig as exc:
        await target_msg.answer(
            step_card(
                emoji("error"),
                "حجم فایل بیش از سقف مجاز است",
                [f"◈ حجم {label} ({human_size(exc.args[0])}) بیشتر از سقف مجاز است."],
            ),
            parse_mode="HTML",
        )
        return False
    except Exception as exc:
        log.warning("music %s download failed (%s): %s", code, query, exc)
        hint = dl_service.friendly_error(exc)
        if hint:
            await target_msg.answer(
                step_card(emoji("error"), "دریافت فایل صوتی ممکن نشد", [f"◈ {hint}"]),
                parse_mode="HTML",
            )
        else:
            err_kb = _track_token_kb(tok, has_preview=has_preview, has_local_src=has_local_src) if (tokenized_actions and tok) else _track_inline_kb(has_local_src=has_local_src, tok=tok, has_preview=has_preview)
            await target_msg.answer(
                step_card(
                    emoji("error"),
                    "دریافت فایل در این لحظه ممکن نشد",
                    [f"◈ منبع شناسایی شد، اما دریافت {label} در این لحظه ممکن نشد."],
                ),
                reply_markup=err_kb,
                parse_mode="HTML",
            )
        return False
    finally:
        cleanup(workdir)


async def _send_track_result(
    message: Message,
    state: FSMContext,
    info: dict,
    workdir: Path,
    *,
    auto_send_audio: bool = True,
    badge: str = "",
    has_local_src: bool = False,
    tokenized_card: bool = False,
    uid: int | None = None,
    status=None,
) -> None:
    uid = uid if uid is not None else (message.from_user.id if message.from_user else 0)

    async def details():
        return await asyncio.gather(
            service.enrich_links(info),
            service.fetch_cover(info.get("cover_url", ""), workdir),
            return_exceptions=True,
        )

    enriched, cover = await run_limited(details, user_id=uid)
    if isinstance(enriched, dict):
        info = enriched
    if not isinstance(cover, Path):
        cover = None
    query = f"{info.get('artist', '')} - {info['title']}".strip(" -")
    preferred_url = _best_preferred_url(info)
    await state.update_data(
        last_query=query,
        last_sc_url=preferred_url,
        last_info=info,
    )
    tok = _register_track_entry(uid, info, query, preferred_url=preferred_url, has_local_src=has_local_src)
    has_preview = bool(info.get("preview_url"))

    formatted = _format_track_card(info, badge=badge)
    caption = with_signature(formatted, max_len=1024)
    if status and not auto_send_audio:
        await status.advance(3)

    if tokenized_card:
        card_kb = _track_token_kb(tok, has_preview=has_preview, has_local_src=has_local_src)
    elif auto_send_audio:
        card_kb = _track_inline_kb(has_local_src=has_local_src, tok=tok, has_preview=has_preview, compact_card=True)
    else:
        card_kb = _track_inline_kb(has_local_src=has_local_src, tok=tok, has_preview=has_preview, compact_card=False)

    sent_card = False
    if cover and cover.is_file() and 0 < cover.stat().st_size <= PHOTO_LIMIT:
        try:
            await message.answer_photo(FSInputFile(cover), caption=caption, reply_markup=card_kb, parse_mode="HTML")
            sent_card = True
        except Exception as exc:
            log.info("cover photo send fallback: %s", exc)
    if not sent_card:
        await message.answer(
            with_signature(formatted),
            reply_markup=card_kb,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    if auto_send_audio and query:
        await _fetch_and_send_audio(
            message,
            uid,
            query,
            preferred_url=preferred_url or None,
            info=info,
            cover_path=cover,
            code="mp3",
            kind="audio",
            label="فایل صوتی کامل (MP3 با کاورآرت)",
            has_local_src=has_local_src,
            tok=tok,
            tokenized_actions=tokenized_card,
            status=status,
        )


async def _handle_variant_query(
    message: Message,
    state: FSMContext,
    query: str,
    mode: str,
    *,
    uid: int | None = None,
    tokenized_card: bool = False,
) -> None:
    """Search a real online Remix or AI Cover/Version and send verified source and tagged MP3."""
    label_fa = "ریمیکس" if mode == "remix" else "نسخه هوش مصنوعی"
    uid = uid if uid is not None else (message.from_user.id if message.from_user else 0)
    async with job_workdir(message, f"جست‌وجوی {label_fa}", user_id=uid) as (workdir, status):
        try:
            info = await run_limited(service.search_variant, query, mode=mode, user_id=uid)
            if not info:
                await message.answer(
                    step_card(
                        emoji("error"),
                        f"{label_fa} معتبری پیدا نشد",
                        [
                            f"◈ منبعی برای «<b>{html.escape(query)}</b>» پیدا نشد.",
                            "◉ می‌توانید نام دقیق‌تر آهنگ را بنویسید یا فایل صوتی را بفرستید تا افکت محلی اعمال شود.",
                        ],
                    ),
                    parse_mode="HTML",
                )
                return
            badge = "🎛 ریمیکس پیدا‌شده" if mode == "remix" else "🤖 نسخه هوش مصنوعی پیدا‌شده"
            await _send_track_result(
                message,
                state,
                info,
                workdir,
                badge=badge,
                tokenized_card=tokenized_card,
                uid=uid,
                status=status,
            )
        except Exception as exc:
            log.warning("music variant search failed (%s/%s): %s", mode, query, exc)
            await message.answer(format_error_reply(emoji("error"), f"جست‌وجوی {label_fa} ناموفق بود", exc), parse_mode="HTML")


@router.message(MusicSG.waiting, MEDIA_FILTER)
async def handle_media(message: Message, state: FSMContext) -> None:
    if getattr(message, "sticker", None):
        await message.answer(
            f"{emoji('error')} لطفاً فایل صوتی، ویس، ویدیو، ویدیو مسیج یا اسکرین‌شات آهنگ بفرستید.",
            parse_mode="HTML",
        )
        return
    uid = message.from_user.id if message.from_user else 0
    is_image_doc = bool(message.document) and any(
        (message.document.file_name or "").lower().endswith(ext) for ext in _IMAGE_DOC_EXTS
    )
    if message.photo or is_image_doc:
        async with job_workdir(message, "شناسایی آهنگ از تصویر") as (workdir, status):
            try:
                src = await save_incoming(message.bot, message, workdir / "img")
                query = await run_limited(run_blocking, service.extract_song_query_from_image, src, user_id=uid)
                if not query:
                    await message.answer(
                        f"{emoji('error')} متن یا نام آهنگ خوانایی در تصویر شناسایی نشد. تصویر واضح‌تر یا فایل صوتی بفرستید.",
                        parse_mode="HTML",
                    )
                    return
                info = await run_limited(service.search_by_text, query, user_id=uid)
                if info and info.get("title"):
                    await _send_track_result(message, state, info, workdir, status=status)
                    return
                await state.update_data(last_query=query, last_sc_url="", last_info=None)
                await message.answer(
                    with_signature(
                        step_card(
                            "🔎",
                            "متن از تصویر استخراج شد",
                            [f"◈ «<b>{html.escape(query)}</b>»"],
                        )
                    ),
                    parse_mode="HTML",
                )
                await _fetch_and_send_audio(message, uid, query, label="فایل صوتی (MP3)", status=status)
            except FileTooBig:
                await message.answer(
                    step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم فایل ورودی 20 MB است."]),
                    parse_mode="HTML",
                )
            except ToolMissing:
                await message.answer(
                    step_card(emoji("error"), "خواندن این فایل فعلاً ممکن نیست", ["یک فایل صوتی یا ویدیوی کوتاه‌تر بفرستید یا کمی بعد دوباره تلاش کنید."]),
                    parse_mode="HTML",
                )
            except Exception as exc:
                log.warning("music image search failed: %s", exc)
                await message.answer(format_error_reply(emoji("error"), "جست‌وجوی آهنگ از تصویر ناموفق بود", exc), parse_mode="HTML")
        return

    await cleanup_state_workdir(state)
    async with progress(message, uid, "شناسایی آهنگ از صدا") as status:
        await _recognize_media(message, state, uid, status)


async def _recognize_media(message, state, uid, status):
    workdir = new_workdir(uid)
    keep_workdir = False
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
        info = await run_limited(service.recognize, src, workdir / "rec", user_id=uid, status_msg=status)
        if not info:
            await state.update_data(workdir=str(workdir), dsp_src=str(src), dsp_name=src.name)
            keep_workdir = True
            await message.answer(
                step_card(
                    "🔎",
                    "آهنگ با این قطعه شناسایی نشد",
                    [
                        "◈ بخش واضح‌تری از آهنگ (حداقل ۵ ثانیه از قسمت اصلی یا خواننده) بفرستید یا نام/بخشی از متن آهنگ را تایپ کنید.",
                        "◉ برای تغییر سرعت، زیر و بمی یا افزودن افکت به همین فایل، دکمهٔ زیر را بزنید.",
                    ],
                    "قطعه واضح‌تر بفرستید یا افکت محلی را انتخاب کنید:",
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🎚 اعمال ریمیکس / افکت محلی روی همین فایل", callback_data="mf:local")]]
                ),
                parse_mode="HTML",
            )
            return

        await state.update_data(workdir=str(workdir), dsp_src=str(src), dsp_name=src.name)
        keep_workdir = True
        await _send_track_result(message, state, info, workdir / "res", has_local_src=True, status=status)
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حداکثر حجم فایل ورودی 20 MB است."]),
            parse_mode="HTML",
        )
    except ToolMissing:
        await message.answer(
            step_card(emoji("error"), "پیدا کردن آهنگ فعلاً ممکن نیست", ["نام آهنگ یا بخشی از شعر را بنویسید، یا کمی بعد فایل را دوباره بفرستید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("music recognition failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "خطا در شناسایی آهنگ", exc), parse_mode="HTML")
    finally:
        if not keep_workdir:
            cleanup(workdir)


@router.message(MusicSG.waiting, F.text, ~F.text.in_(MENU_TEXTS))
async def handle_text_or_link(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if len(raw) < 2:
        await message.answer(f"{emoji('error')} نام یا متن آهنگ، لینک یا فایل صوتی/ویدیویی بفرستید.", parse_mode="HTML")
        return

    uid = message.from_user.id if message.from_user else 0
    await cleanup_state_workdir(state)

    if _REMIX_PREFIX_RE.match(raw):
        cleaned = _REMIX_PREFIX_RE.sub("", raw).strip()
        if cleaned:
            await _handle_variant_query(message, state, cleaned, "remix", uid=uid, tokenized_card=True)
            return
    if _AI_PREFIX_RE.match(raw):
        cleaned = _AI_PREFIX_RE.sub("", raw).strip()
        if cleaned:
            await _handle_variant_query(message, state, cleaned, "ai", uid=uid, tokenized_card=True)
            return

    url = dl_service.extract_url(raw)
    if url:
        music_plat = service.classify_music_url(url)
        async with job_workdir(message, "شناسایی آهنگ از لینک", user_id=uid) as (workdir, status):
            try:
                # Direct HTTP music link resolution (NO double-download, NO Shazam!)
                if music_plat and music_plat != "shazam":
                    resolved = await run_limited(service.resolve_music_link, url, user_id=uid)
                    if resolved and resolved.get("title"):
                        await _send_track_result(
                            message,
                            state,
                            resolved,
                            workdir,
                            auto_send_audio=False,
                            tokenized_card=True,
                            uid=uid,
                            status=status,
                        )
                        return
                    if music_plat in ("spotify", "apple_music", "deezer"):
                        await message.answer(
                            step_card(
                                emoji("error"),
                                "خواندن اطلاعات این لینک ممکن نشد",
                                ["◈ لینک موسیقی در دسترس نبود؛ می‌توانید نام آهنگ و خواننده را مستقیم بنویسید."],
                            ),
                            parse_mode="HTML",
                        )
                        return

                # Social / video / unknown links -> download & Shazam
                platform = dl_service.detect_platform(url)
                if platform:
                    files = await run_limited(dl_service.download, url, platform, "mp3", workdir / "dl", user_id=uid)
                else:
                    fpath = await run_limited(ff_service.download_file, url, workdir / "dl", user_id=uid)
                    files = [fpath]
                if not files:
                    raise RuntimeError("empty audio")
                info = await run_limited(service.recognize, files[0], workdir / "rec", user_id=uid)
                if not info:
                    await status.advance(3)
                    await message.answer(
                        f"{emoji('error')} آهنگی از صدای این لینک شناسایی نشد، اما فایل صوتی استخراج‌شده برای شما ارسال می‌شود.",
                        parse_mode="HTML",
                    )
                    await send_path(
                        message,
                        files[0],
                        kind="audio",
                        caption=step_card("🎵", "فایل صوتی استخراج‌شده", [f"🔗 <b>منبع:</b> <code>{html.escape(url)}</code>"]),
                    )
                    return
                await _send_track_result(message, state, info, workdir, uid=uid, status=status)
            except FileTooBig as exc:
                await message.answer(
                    step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", [f"◈ حجم فایل ({human_size(exc.args[0])}) بیشتر از سقف مجاز سرور است."]),
                    parse_mode="HTML",
                )
            except Exception as exc:
                log.warning("music link recognition failed (%s): %s", url, exc)
                await message.answer(format_error_reply(emoji("error"), "شناسایی آهنگ از لینک ناموفق بود", exc), parse_mode="HTML")
        return

    # Plain text / song name / lyrics search -> paginated glass picker card (multiple hits) or direct card (1 hit)
    async with job_workdir(message, "جست‌وجوی آهنگ", user_id=uid) as (workdir, status):
        try:
            # Preserve legacy behavior if a caller monkeypatched service.search_by_text directly
            if service.search_by_text is not service._DEFAULT_SEARCH_BY_TEXT:
                info = await run_limited(service.search_by_text, raw, user_id=uid)
                if info and info.get("title"):
                    await _send_track_result(message, state, info, workdir, uid=uid, status=status)
                    return
                await state.update_data(last_query=raw, last_sc_url="", last_info=None)
                await _fetch_and_send_audio(message, uid, raw, label="فایل صوتی (MP3)", status=status)
                return

            tracks = await run_limited(service.search_tracks, raw, 10, user_id=uid)
            if not tracks:
                await message.answer(
                    step_card(
                        emoji("error"),
                        "نتیجه‌ای برای این جست‌وجو پیدا نشد",
                        [
                            f"◈ آهنگی برای «<b>{html.escape(raw)}</b>» یافت نشد.",
                            "◉ نام خواننده و آهنگ را دقیق‌تر بنویسید یا یک فایل صوتی/لینک بفرستید.",
                        ],
                    ),
                    parse_mode="HTML",
                )
                return
            if len(tracks) == 1:
                await _send_track_result(
                    message,
                    state,
                    tracks[0],
                    workdir,
                    auto_send_audio=False,
                    tokenized_card=True,
                    uid=uid,
                    status=status,
                )
                return
            await status.advance(3)
            tok = _SEARCH_STORE.register(uid, {"query": raw, "tracks": tracks})
            text, kb = _render_search_picker(raw, tracks, 0, tok)
            await message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        except Exception as exc:
            log.warning("music text search failed (%s): %s", raw, exc)
            await message.answer(format_error_reply(emoji("error"), "جست‌وجوی آهنگ ناموفق بود", exc), parse_mode="HTML")


@router.message(MusicSG.waiting, ~F.text.in_(MENU_TEXTS))
async def invalid_music_input(message: Message) -> None:
    await message.answer(
        f"{emoji('music')} لطفاً فایل صوتی، ویس، ویدیو، اسکرین‌شات، لینک یا نام آهنگ بفرستید.",
        parse_mode="HTML",
    )


# ---------- Picker Pagination & Per-Card Tokenized Track Actions ----------


@router.callback_query(F.data == "mf:noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer()


@router.callback_query(F.data.startswith("mf:page:"))
async def cb_search_page(call: CallbackQuery) -> None:
    parts = (call.data or "").split(":")
    tok = parts[2] if len(parts) > 2 else ""
    try:
        page = int(parts[3]) if len(parts) > 3 else 0
    except ValueError:
        page = 0
    uid = call.from_user.id if call.from_user else 0
    entry = _SEARCH_STORE.get(tok, uid)
    if not entry:
        await call.answer("فهرست جست‌وجو منقضی شده؛ دوباره نام آهنگ را ارسال کنید.", show_alert=True)
        return
    await call.answer()
    text, kb = _render_search_picker(entry["query"], entry["tracks"], page, tok)
    if call.message:
        try:
            await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        except Exception:
            await call.message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


@router.callback_query(F.data.startswith("mf:pick:"))
async def cb_pick_track(call: CallbackQuery, state: FSMContext) -> None:
    parts = (call.data or "").split(":")
    tok = parts[2] if len(parts) > 2 else ""
    try:
        idx = int(parts[3]) if len(parts) > 3 else -1
    except ValueError:
        idx = -1
    uid = call.from_user.id if call.from_user else 0
    entry = _SEARCH_STORE.get(tok, uid)
    if not entry or not (0 <= idx < len(entry["tracks"])):
        await call.answer("این نتیجه منقضی شده؛ دوباره نام آهنگ را بفرستید.", show_alert=True)
        return
    await call.answer()
    if not call.message:
        return
    track = entry["tracks"][idx]
    async with job_workdir(call.message, "آماده‌سازی مشخصات آهنگ", user_id=uid) as (workdir, status):
        await _send_track_result(
            call.message,
            state,
            track,
            workdir,
            auto_send_audio=False,
            tokenized_card=True,
            uid=uid,
            status=status,
        )


async def _run_track_download(
    call: CallbackQuery,
    entry: dict,
    *,
    code: str,
    kind: str,
    label: str,
    tok: str | None = None,
    tokenized_actions: bool = False,
) -> None:
    query = entry.get("query") or ""
    info = entry.get("info")
    preferred_url = entry.get("preferred_url") or None
    has_local = bool(entry.get("has_local_src"))
    if not query or not call.message:
        await call.answer("اطلاعات آهنگ منقضی شده است؛ دوباره فایل یا نام آهنگ را بفرستید.", show_alert=True)
        return

    uid = call.from_user.id if call.from_user else 0
    inflight_key = (uid, f"{code}:{query.lower()}")
    if inflight_key in _INFLIGHT_DL:
        await call.answer("در حال دانلود است، کمی صبر کنید…")
        return
    _INFLIGHT_DL.add(inflight_key)
    try:
        await call.answer()
        await _fetch_and_send_audio(
            call.message,
            uid,
            query,
            preferred_url=preferred_url if code == "mp3" else None,
            info=info if isinstance(info, dict) else None,
            code=code,
            kind=kind,
            label=label,
            has_local_src=has_local,
            tok=tok,
            tokenized_actions=tokenized_actions,
        )
    finally:
        _INFLIGHT_DL.discard(inflight_key)


@router.callback_query(F.data.startswith("mf:t:"))
async def cb_tokenized_track_action(call: CallbackQuery, state: FSMContext) -> None:
    parts = (call.data or "").split(":")
    action = parts[2] if len(parts) > 2 else ""
    tok = parts[3] if len(parts) > 3 else ""
    uid = call.from_user.id if call.from_user else 0
    entry = _TRACK_STORE.get(tok, uid)
    if not entry:
        await call.answer("اطلاعات این کارت منقضی شده؛ دوباره آهنگ را جست‌وجو کنید.", show_alert=True)
        return
    if not call.message:
        await call.answer()
        return

    info = entry.get("info") or {}
    if action == "dl":
        await _run_track_download(call, entry, code="mp3", kind="audio", label="نسخه کامل MP3 (با کاورآرت)", tok=tok, tokenized_actions=True)
    elif action == "vid":
        await _run_track_download(call, entry, code="720", kind="video", label="موزیک ویدیو (MP4)", tok=tok, tokenized_actions=True)
    elif action == "rmx":
        await call.answer("در حال یافتن ریمیکس…")
        await _handle_variant_query(call.message, state, entry["query"], "remix", uid=uid, tokenized_card=True)
    elif action == "ai":
        await call.answer("در حال یافتن نسخه هوش مصنوعی…")
        await _handle_variant_query(call.message, state, entry["query"], "ai", uid=uid, tokenized_card=True)
    elif action == "lyr":
        await call.answer("در حال جست‌وجوی متن آهنگ…")
        await _send_lyrics_for_entry(call.message, uid, tok, info)
    elif action == "prev":
        await _send_preview_for_entry(call, uid, info)
    else:
        await call.answer()


async def _send_lyrics_for_entry(message: Message, uid: int, tok: str, info: dict) -> None:
    title = str(info.get("title") or "").strip()
    artist = str(info.get("artist") or "").strip()
    dur = int(round(float(info.get("duration_sec") or 0)))
    lyr = await run_limited(service.fetch_lyrics, title, artist, dur, user_id=uid)
    if not lyr or not (lyr.get("plain") or lyr.get("synced")):
        await message.answer(
            step_card("📝", "متن آهنگ پیدا نشد", [f"◈ متاسفانه متنی برای «<b>{html.escape(title)}</b>» یافت نشد."]),
            parse_mode="HTML",
        )
        return

    # Save synced LRC into token entry for instant download button
    if lyr.get("synced"):
        cur = _TRACK_STORE.get(tok, uid)
        if cur is not None:
            cur["synced_lrc"] = lyr["synced"]
            cur["lrc_name"] = f"{artist} - {title}".strip(" -") or "lyrics"

    plain_text = (lyr.get("plain") or "").strip()
    if not plain_text and lyr.get("synced"):
        plain_text = re.sub(r"^\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]\s*", "", lyr["synced"], flags=re.M).strip()

    lrc_kb = None
    if lyr.get("synced"):
        lrc_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="📥 دریافت فایل هماهنگ (LRC)", callback_data=f"mf:lrc:{tok}")]]
        )

    header = f"📝 <b>{html.escape(title)}</b>" + (f" — {html.escape(artist)}" if artist else "")
    if len(plain_text) > 3500:
        wd = new_workdir(uid)
        try:
            safe_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", f"{artist} - {title}".strip(" -") or "lyrics")[:80]
            txt_path = wd / f"{safe_stem}.txt"
            await asyncio.to_thread(txt_path.write_text, plain_text, encoding="utf-8")
            await send_path(message, txt_path, kind="document", caption=header, reply_markup=lrc_kb)
        finally:
            cleanup(wd)
        return

    escaped_lines = [html.escape(ln) for ln in plain_text.splitlines()]
    body = with_signature(f"{header}\n\n{glass_box(escaped_lines, expandable=True)}")
    await message.answer(body, reply_markup=lrc_kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("mf:lrc:"))
async def cb_send_synced_lrc(call: CallbackQuery) -> None:
    tok = (call.data or "").split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    entry = _TRACK_STORE.get(tok, uid)
    synced = (entry or {}).get("synced_lrc") or ""
    if not synced or not call.message:
        await call.answer("فایل LRC منقضی شده یا در دسترس نیست.", show_alert=True)
        return
    await call.answer()
    wd = new_workdir(uid)
    try:
        base_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(entry.get("lrc_name") or "lyrics")).strip(" ._-")[:80] or "lyrics"
        lrc_path = wd / f"{base_name}.lrc"
        await asyncio.to_thread(lrc_path.write_text, synced, encoding="utf-8")
        await send_path(call.message, lrc_path, kind="document", caption=f"⏱ <b>فایل متن هماهنگ:</b> {html.escape(base_name)}")
    finally:
        cleanup(wd)


async def _send_preview_for_entry(call: CallbackQuery, uid: int, info: dict) -> None:
    preview_url = (info.get("preview_url") or "").strip()
    if not preview_url:
        await call.answer("پیش‌شنیدن ۳۰ ثانیه‌ای برای این آهنگ موجود نیست.", show_alert=True)
        return
    await call.answer("در حال ارسال پیش‌شنیدن ۳۰ ثانیه…")
    wd = new_workdir(uid)
    try:
        timeout = aiohttp.ClientTimeout(total=12, connect=4)
        async with http_session(preview_url, settings.proxy_url, timeout=timeout) as (s, req_proxy):
            async with s.get(preview_url, proxy=req_proxy) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                data = await r.content.read(_PREVIEW_MAX_BYTES + 1)
                if not data or len(data) > _PREVIEW_MAX_BYTES:
                    raise RuntimeError("invalid preview size")
        ext = ".m4a" if ".m4a" in preview_url.lower() else ".mp3"
        prev_path = wd / f"preview{ext}"
        await asyncio.to_thread(prev_path.write_bytes, data)
        title = str(info.get("title") or "Preview")
        artist = str(info.get("artist") or "")
        await send_path(
            call.message,
            prev_path,
            display_name=f"{artist} - {title} (Preview){ext}".strip(" -"),
            kind="audio",
            title=f"{title} (پیش‌شنیدن)",
            performer=artist or None,
            duration=30,
            caption=step_card("▶️", f"پیش‌شنیدن ۳۰ ثانیه‌ای: {html.escape(title)}", [_source_caption_line(info)]),
        )
    except Exception as exc:
        log.warning("music preview failed: %s", exc)
        if call.message:
            await call.message.answer(
                step_card(emoji("error"), "ارسال پیش‌شنیدن ممکن نشد", ["◈ می‌توانید مستقیماً گزینه «دریافت MP3» را بزنید."]),
                parse_mode="HTML",
            )
    finally:
        cleanup(wd)


# ---------- Legacy Callback Aliases (preserve all existing flows & tests) ----------


async def _download_recognized(call: CallbackQuery, state: FSMContext, code: str, kind: str, label: str) -> None:
    data = await state.get_data()
    query = data.get("last_query")
    sc_url = data.get("last_sc_url") or ""
    info = data.get("last_info")
    has_local = bool(data.get("dsp_src") and Path(data["dsp_src"]).exists())
    if not query:
        await call.answer("اطلاعات آهنگ منقضی شده است؛ دوباره فایل یا نام آهنگ را بفرستید.", show_alert=True)
        return
    entry = {"query": query, "preferred_url": sc_url, "info": info, "has_local_src": has_local}
    await _run_track_download(call, entry, code=code, kind=kind, label=label)


@router.callback_query(F.data == "mf:dl")
async def download_full_mp3(call: CallbackQuery, state: FSMContext) -> None:
    await _download_recognized(call, state, code="mp3", kind="audio", label="نسخه کامل MP3 (با کاورآرت)")


@router.callback_query(F.data == "mf:vid")
async def download_music_video(call: CallbackQuery, state: FSMContext) -> None:
    await _download_recognized(call, state, code="720", kind="video", label="موزیک ویدیو (MP4)")


@router.callback_query(F.data == "mf:remix")
async def find_remix_for_last(call: CallbackQuery, state: FSMContext) -> None:
    query = (await state.get_data()).get("last_query")
    if not query:
        await call.answer("ابتدا آهنگی را ارسال یا جست‌وجو کنید.", show_alert=True)
        return
    await call.answer("در حال یافتن ریمیکس…")
    if call.message:
        await _handle_variant_query(call.message, state, query, "remix", uid=call.from_user.id)


@router.callback_query(F.data == "mf:ai")
async def find_ai_for_last(call: CallbackQuery, state: FSMContext) -> None:
    query = (await state.get_data()).get("last_query")
    if not query:
        await call.answer("ابتدا آهنگی را ارسال یا جست‌وجو کنید.", show_alert=True)
        return
    await call.answer("در حال یافتن نسخه هوش مصنوعی…")
    if call.message:
        await _handle_variant_query(call.message, state, query, "ai", uid=call.from_user.id)


@router.callback_query(F.data == "mf:local")
async def open_local_dsp_menu(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    src_str = data.get("dsp_src")
    orig_name = data.get("dsp_name") or "audio"
    if not src_str or not Path(src_str).exists():
        await call.answer("فایل موقت منقضی شده؛ دوباره فایل را ارسال کنید.", show_alert=True)
        return
    await call.answer()
    if not call.message:
        return
    await call.message.answer(
        step_card(
            "🎚",
            "ساخت ریمیکس یا افکت صوتی محلی",
            [f"◈ فایل فعال: <code>{html.escape(orig_name)}</code>", "◉ یکی از سبک‌های زیر را انتخاب کنید:"],
            "سبک پردازش صوتی را بزنید:",
        ),
        reply_markup=_local_dsp_kb("remix"),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("mf:dsp_tab:"))
async def switch_local_dsp_tab(call: CallbackQuery) -> None:
    mode = call.data.split(":", 2)[2]
    if mode not in ("remix", "ai"):
        await call.answer()
        return
    await call.answer()
    if call.message:
        try:
            await call.message.edit_reply_markup(reply_markup=_local_dsp_kb(mode))
        except Exception:
            pass


@router.callback_query(F.data.startswith("mf:dsp:"))
async def run_local_dsp_variant(call: CallbackQuery, state: FSMContext) -> None:
    parts = call.data.split(":", 3)
    mode = parts[2] if len(parts) > 2 else "remix"
    preset = parts[3] if len(parts) > 3 else "slowed"
    data = await state.get_data()
    src_str = data.get("dsp_src")
    wd_str = data.get("workdir")
    orig_name = data.get("dsp_name") or "audio"
    if not src_str or not wd_str or not Path(src_str).exists():
        await call.answer("فایل موقت منقضی شده؛ دوباره فایل را ارسال کنید.", show_alert=True)
        return
    await call.answer("در حال پردازش صوت…")
    if not call.message:
        return
    uid = call.from_user.id if call.from_user else 0
    async with job_workdir(call.message, "ساخت خروجی صوتی", user_id=uid) as (out_dir, status):
        await _process_dsp(call, uid, status, src_str, out_dir, preset, mode, orig_name)


async def _process_dsp(call, uid, status, src_str, out_dir, preset, mode, orig_name):
    try:
        out, preset_label = await run_limited(
            service.transform_audio_local, Path(src_str), out_dir, preset, mode=mode, user_id=uid, status_msg=status
        )
        icon = "🎛" if mode == "remix" else "🤖"
        title = "ریمیکس محلی" if mode == "remix" else "افکت صوتی"
        cap = step_card(
            icon,
            f"{title}: {html.escape(preset_label)}",
            [f"🔗 <b>منبع:</b> فایل ارسالی شما (<code>{html.escape(orig_name)}</code>) — پردازش محلی چنته"],
        )
        await status.advance(3)
        fid, ftype = await send_path(call.message, out, kind="audio", caption=cap)
        if fid:
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
            await call.message.answer(
                "✨ <b>اقدام پیشنهادی:</b>",
                reply_markup=output_actions_kb(ftype, out.name, source="music_finder", token=ctx_tok),
                parse_mode="HTML",
            )
    except FileTooBig:
        await call.message.answer(
            step_card(
                emoji("error"),
                "حجم خروجی بیش از سقف مجاز است",
                [f"◈ حجم فایل خروجی از سقف مجاز ارسال ({settings.limit_bypass_max_file_mb} MB) بیشتر شد."],
            ),
            parse_mode="HTML",
        )
    except ToolMissing:
        await call.message.answer(
            step_card(emoji("error"), "ساخت نسخه جدید صدا فعلاً ممکن نیست", ["گزینه دیگری را امتحان کنید یا کمی بعد فایل را دوباره بفرستید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("music local dsp failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت خروجی صوتی ناموفق بود", exc), parse_mode="HTML")

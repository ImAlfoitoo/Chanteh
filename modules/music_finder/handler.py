"""Music Finder handler (Rebuilt): zero-confusion direct intake -> noise-cleaned recognition -> full MP3 with embedded cover art & ID3 + Inline video/remix/AI options."""
from __future__ import annotations

import asyncio
import html
import logging
import re
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import ToolMissing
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

_REMIX_PREFIX_RE = re.compile(r"^(?:ریمیکس|remix)\s+", re.I)
_AI_PREFIX_RE = re.compile(r"^(?:هوش\s*مصنوعی|گوش\s*مصنوعی|ai\s*cover|ai\s*audio|ai)\s+", re.I)
_IMAGE_DOC_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


class MusicSG(StatesGroup):
    waiting = State()


def _track_inline_kb(*, actions: InlineKeyboardMarkup | None = None, has_local_src: bool = False) -> InlineKeyboardMarkup:
    """100% neutral Inline actions attached directly to the track result (no Reply mode clutter)."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🎵 دانلود مجدد MP3", callback_data="mf:dl"),
            InlineKeyboardButton(text="🎬 موزیک ویدیو (MP4)", callback_data="mf:vid"),
        ],
        [
            InlineKeyboardButton(text="🎛 دریافت ریمیکس", callback_data="mf:remix"),
            InlineKeyboardButton(text="🤖 نسخه هوش مصنوعی", callback_data="mf:ai"),
        ],
    ]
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


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(MusicSG.waiting)
    await state.update_data(last_query="", last_sc_url="", last_info=None, dsp_src=None, dsp_name=None)
    # Zero pre-menus: Reply keyboard carries ONLY Back (blue) & Home (red)!
    await message.answer(
        tool_card(
            emoji("music"),
            "پیدا کردن نام و فایل آهنگ",
            "یک تکه آهنگ بفرستید تا نام آهنگ و خواننده پیدا شود؛ با نام یا بخشی از شعر هم می‌توانید جستجو کنید.",
            [
                "<b>شناسایی دقیق و ضدنویز:</b> استخراج خودکار صدا، حذف نویز پس‌زمینه و تشخیص دقیق نام آهنگ و خواننده",
                "<b>تحویل فایل MP3 واقعی با کاورآرت:</b> ارسال فایل صوتی کامل همراه با کاور اصلی، تگ‌های ID3 و لینک منابع رسمی (SoundCloud / Apple Music / Spotify)",
                "<b>گزینه‌های شیشه‌ای آنی:</b> دریافت موزیک ویدیو (MP4)، ریمیکس، نسخه هوش مصنوعی یا لینک اشتراکی با یک لمس",
            ],
            "هر فایل تا ۲۰ مگابایت.",
            "برای تشخیص بهتر، بخشی را بفرستید که آهنگ واضح‌تر شنیده می‌شود.",
            send_now="ویس، فایل صوتی، ویدیو، اسکرین‌شات، لینک یا نام/بخشی از متن آهنگ را ارسال کنید",
            example="مرغ سحر شجریان",
            output="نام آهنگ و خواننده؛ اگر فایل عمومی پیدا شود، دکمه دریافت آهنگ هم نمایش داده می‌شود",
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
    status=None,
) -> bool:
    """Download, tag with real ID3 cover art (for MP3), and send audio/video with neutral Inline options."""
    if status is None:
        async with progress(target_msg, uid, f"دریافت {label}") as card:
            return await _fetch_and_send_audio(target_msg, uid, query, preferred_url=preferred_url, info=info,
                                               cover_path=cover_path, code=code, kind=kind, label=label,
                                               has_local_src=has_local_src, status=card)
        return False
    cache_key = f"mf2:{code}:{query.lower()}"
    cached = await db.cache_get(cache_key)
    if cached:
        fid, _, ftype = cached.partition("|")
        try:
            await status.advance(2)
            await status.advance(3)
            await send_cached(target_msg, fid, ftype or kind)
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
                reply_markup=_track_inline_kb(actions=actions, has_local_src=has_local_src),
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
        meta = info if isinstance(info, dict) else {}
        if kind == "audio" and code == "mp3":
            deliver_path, tg_thumb = await service.ensure_mp3_with_cover(
                deliver_path,
                workdir / "tagged",
                info=meta,
                cover_path=cover_path if (cover_path and cover_path.is_file()) else None,
            )

        cap = None
        if meta.get("title"):
            artist = f" — {html.escape(meta['artist'])}" if meta.get("artist") else ""
            cap = step_card("🎵", f"{html.escape(meta['title'])}{artist}", [_source_caption_line(meta)])

        send_kwargs: dict = {"kind": kind, "caption": cap}
        if kind == "audio":
            if tg_thumb is not None:
                send_kwargs["thumbnail"] = tg_thumb
            if meta.get("title"):
                send_kwargs["title"] = meta["title"]
            if meta.get("artist"):
                send_kwargs["performer"] = meta["artist"]

        await status.advance(3)
        fid, ftype = await send_path(target_msg, deliver_path, display_name=deliver_path.name, **send_kwargs)
        if fid:
            await db.cache_put(cache_key, f"{fid}|{ftype}", ftype)
        ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": deliver_path.name}) if fid else None
        actions = output_actions_kb(ftype or kind, deliver_path.name, source="music_finder", token=ctx_tok)
        await target_msg.answer(
            "✨ <b>گزینه‌های بیشتر برای این آهنگ:</b>",
            reply_markup=_track_inline_kb(actions=actions, has_local_src=has_local_src),
            parse_mode="HTML",
        )
        return True
    except asyncio.TimeoutError:
        await target_msg.answer(
            step_card(
                emoji("error"),
                "زمان دریافت به پایان رسید",
                [f"◈ زمان دریافت {label} بیش از حد طولانی شد؛ مشخصات و لینک‌های منبع بالا آماده هستند."],
            ),
            reply_markup=_track_inline_kb(has_local_src=has_local_src),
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
            await target_msg.answer(
                step_card(
                    emoji("error"),
                    "دریافت فایل در این لحظه ممکن نشد",
                    [f"◈ منبع شناسایی شد، اما دریافت {label} در این لحظه ممکن نشد."],
                ),
                reply_markup=_track_inline_kb(has_local_src=has_local_src),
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
    uid: int | None = None,
    status=None,
) -> None:
    uid = uid if uid is not None else (message.from_user.id if message.from_user else 0)

    async def details():
        return await asyncio.gather(service.enrich_links(info), service.fetch_cover(info.get("cover_url", ""), workdir),
                                    return_exceptions=True)

    enriched, cover = await run_limited(details, user_id=uid)
    if isinstance(enriched, dict):
        info = enriched
    if not isinstance(cover, Path):
        cover = None
    query = f"{info.get('artist', '')} - {info['title']}".strip(" -")
    links = info.get("links") or {}
    preferred_url = links.get("soundcloud") or info.get("source_url") or ""
    await state.update_data(
        last_query=query,
        last_sc_url=preferred_url,
        last_info=info,
    )
    formatted = _format_track_card(info, badge=badge)
    caption = with_signature(formatted, max_len=1024)
    if status and not auto_send_audio:
        await status.advance(3)
    sent_card = False
    card_kb = _track_inline_kb(has_local_src=has_local_src)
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
            status=status,
        )


async def _handle_variant_query(message: Message, state: FSMContext, query: str, mode: str, *, uid=None) -> None:
    """Search a real online Remix or AI Cover/Version and send BOTH verified source and tagged MP3."""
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
            await _send_track_result(message, state, info, workdir, badge=badge, uid=uid, status=status)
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
            except ToolMissing as exc:
                await message.answer(
                    step_card(emoji("error"), "خواندن این فایل فعلاً ممکن نیست", ["یک فایل صوتی یا ویدیوی کوتاه‌تر بفرستید یا کمی بعد دوباره تلاش کنید."]),
                    parse_mode="HTML",
                )
            except Exception as exc:
                log.warning("music image search failed: %s", exc)
                await message.answer(format_error_reply(emoji("error"), "جست‌وجوی آهنگ از تصویر ناموفق بود", exc), parse_mode="HTML")
        return

    # Universal Audio / Voice / Video / Video Note / Clip direct recognition pipeline!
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
            # Keep local file briefly so user can still apply local audio effects if desired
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
    except ToolMissing as exc:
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

    if _REMIX_PREFIX_RE.match(raw):
        cleaned = _REMIX_PREFIX_RE.sub("", raw).strip()
        if cleaned:
            await _handle_variant_query(message, state, cleaned, "remix")
            return
    if _AI_PREFIX_RE.match(raw):
        cleaned = _AI_PREFIX_RE.sub("", raw).strip()
        if cleaned:
            await _handle_variant_query(message, state, cleaned, "ai")
            return

    url = dl_service.extract_url(raw)
    if url:
        platform = dl_service.detect_platform(url)
        async with job_workdir(message, "شناسایی آهنگ از لینک") as (workdir, status):
            try:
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
                await _send_track_result(message, state, info, workdir, status=status)
            except FileTooBig as exc:
                await message.answer(
                    step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", [f"◈ حجم فایل ({human_size(exc.args[0])}) بیشتر از سقف مجاز سرور است."]),
                    parse_mode="HTML",
                )
            except Exception as exc:
                log.warning("music link recognition failed (%s): %s", url, exc)
                await message.answer(format_error_reply(emoji("error"), "شناسایی آهنگ از لینک ناموفق بود", exc), parse_mode="HTML")
        return

    # Plain text / song name / lyrics web-wide search + automatic tagged MP3 delivery
    async with job_workdir(message, "جست‌وجوی آهنگ") as (workdir, status):
        try:
            info = await run_limited(service.search_by_text, raw, user_id=uid)
            if info and info.get("title"):
                await _send_track_result(message, state, info, workdir, status=status)
                return
            await state.update_data(last_query=raw, last_sc_url="", last_info=None)
            await _fetch_and_send_audio(message, uid, raw, label="فایل صوتی (MP3)", status=status)
        except Exception as exc:
            log.warning("music text search failed (%s): %s", raw, exc)
            await message.answer(format_error_reply(emoji("error"), "جست‌وجوی آهنگ ناموفق بود", exc), parse_mode="HTML")


@router.message(MusicSG.waiting, ~F.text.in_(MENU_TEXTS))
async def invalid_music_input(message: Message) -> None:
    await message.answer(
        f"{emoji('music')} لطفاً فایل صوتی، ویس، ویدیو، اسکرین‌شات، لینک یا نام آهنگ بفرستید.",
        parse_mode="HTML",
    )


async def _download_recognized(call: CallbackQuery, state: FSMContext, code: str, kind: str, label: str) -> None:
    data = await state.get_data()
    query = data.get("last_query")
    sc_url = data.get("last_sc_url") or None
    info = data.get("last_info")
    has_local = bool(data.get("dsp_src") and Path(data["dsp_src"]).exists())
    if not query:
        await call.answer("اطلاعات آهنگ منقضی شده است؛ دوباره فایل یا نام آهنگ را بفرستید.", show_alert=True)
        return
    if not call.message:
        await call.answer()
        return

    inflight_key = (call.from_user.id, f"{code}:{query.lower()}")
    if inflight_key in _INFLIGHT_DL:
        await call.answer("در حال دانلود است، کمی صبر کنید…")
        return
    _INFLIGHT_DL.add(inflight_key)
    try:
        await call.answer()
        uid = call.from_user.id if call.from_user else 0
        await _fetch_and_send_audio(
            call.message,
            uid,
            query,
            preferred_url=sc_url if code == "mp3" else None,
            info=info if isinstance(info, dict) else None,
            code=code,
            kind=kind,
            label=label,
            has_local_src=has_local,
        )
    finally:
        _INFLIGHT_DL.discard(inflight_key)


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
            step_card(emoji("error"), "حجم خروجی بیش از سقف مجاز است", ["◈ حجم فایل خروجی از سقف مجاز ارسال (۵۰۰MB) بیشتر شد."]),
            parse_mode="HTML",
        )
    except ToolMissing as exc:
        await call.message.answer(
            step_card(emoji("error"), "ساخت نسخه جدید صدا فعلاً ممکن نیست", ["گزینه دیگری را امتحان کنید یا کمی بعد فایل را دوباره بفرستید."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("music local dsp failed: %s", exc)
        await call.message.answer(format_error_reply(emoji("error"), "ساخت خروجی صوتی ناموفق بود", exc), parse_mode="HTML")

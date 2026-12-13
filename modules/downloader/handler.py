"""Downloader sub-agent: paste a link -> auto-detect platform/media type -> tailored inline menu -> real download.

UX contract
* Reply keyboard = navigation only (Back / Home). Every contextual action is an inline button inside the message.
* No platform picker: the link itself decides the menu (Instagram reel vs post, Pinterest image vs video,
  Apple Music track/album, YouTube, SoundCloud, direct media/file URLs ...).
* Large outputs (> 49 MB) go through Limit Bypass (chunking + timed auto-delete) via `send_path`.
"""
from __future__ import annotations

import asyncio
import html
import inspect
import logging
import time
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.emoji_helper import emoji
from core.handlers import cleanup_state_workdir, clear_state
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from database import db
from modules.downloader import resolver, service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    register_ctx_payload,
    related_actions_kb,
    safe_clear_markup,
    safe_delete,
    safe_edit_text,
    step_card,
    tool_card,
)
from utils.queue_manager import run_limited
from utils.tg_files import FileTooBig, cleanup, human_size, new_workdir, send_cached, send_path

log = logging.getLogger("chanteh.downloader")
router = Router(name="downloader")
LABEL = TOOL_LABELS["downloader"]

KIND_LABELS = {
    "video": "ویدیو",
    "post": "پست (ویدیو یا عکس)",
    "image": "عکس",
    "audio": "فایل صوتی",
    "track": "آهنگ",
    "album": "آلبوم",
    "direct": "فایل مستقیم",
    "web": "صفحه وب",
    "unknown": "نامشخص (هر دو حالت آماده است)",
}


class DownloaderSG(StatesGroup):
    link = State()


# ---------- keyboards (all neutral) ----------


def menu_kb(tok: str, info: resolver.LinkInfo) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=resolver.ACTION_LABELS[a], callback_data=f"dl:a:{tok}:{a}")] for a in resolver.actions_for(info)]
    for i, t in enumerate(info.tracks[:8]):
        label = f"{i + 1}. {(t.get('title') or 'آهنگ')[:40]}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"dl:t:{tok}:{i}")])
    rows.append([InlineKeyboardButton(text="✖️ بستن", callback_data=f"dl:x:{tok}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def selector_kb(tok: str, options: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data=f"dl:g:{tok}:{code}")] for label, code in options]
    rows.append([InlineKeyboardButton(text="↩️ بازگشت به گزینه‌ها", callback_data=f"dl:m:{tok}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _mixed_media_kb(n_vid: int, n_photo: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=f"🎬 فقط ویدیو ({n_vid})", callback_data="dl:pick:video"),
                InlineKeyboardButton(text=f"🖼 فقط عکس ({n_photo})", callback_data="dl:pick:photo"),
            ],
            [
                InlineKeyboardButton(text=f"📦 همه ({n_vid + n_photo})", callback_data="dl:pick:all"),
                InlineKeyboardButton(text="❌ انصراف", callback_data="dl:pick:cancel"),
            ],
        ]
    )


# ---------- text builders ----------


def _fmt_dur(sec: int) -> str:
    sec = max(0, int(sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def info_card(info: resolver.LinkInfo) -> str:
    lines = [
        f"◈ <b>پلتفرم:</b> {html.escape(info.platform_name)}",
        f"◉ <b>نوع محتوا:</b> {html.escape(KIND_LABELS.get(info.kind, info.kind))}",
    ]
    if info.title:
        lines.append(f"○ <b>عنوان:</b> {html.escape(info.title[:120])}")
    if info.author:
        lines.append(f"○ <b>سازنده:</b> {html.escape(info.author[:80])}")
    if info.album:
        lines.append(f"○ <b>آلبوم:</b> {html.escape(info.album[:80])}")
    if info.duration:
        lines.append(f"○ <b>مدت:</b> {_fmt_dur(info.duration)}")
    if info.size:
        lines.append(f"○ <b>حجم:</b> {human_size(info.size)}")
    if info.is_live:
        lines.append("⚠️ این لینک پخش زنده است و پس از پایان لایو قابل دانلود می‌شود.")
    if info.note == "metadata_unavailable":
        lines.append("ℹ️ اطلاعات تکمیلی در دسترس نبود؛ دانلود با گزینه‌های زیر انجام می‌شود.")
    if info.kind == "web":
        lines.append("ℹ️ این لینک فایل مستقیم نیست؛ برای فایل‌های برنامه از «دریافت فایل» استفاده کنید.")
    return step_card("🔎", "لینک شناسایی شد", lines, "عملیات مورد نظر را انتخاب کنید:")


async def _edit_any(msg, text: str, kb: InlineKeyboardMarkup | None) -> None:
    """Edit a text or photo-caption message safely."""
    try:
        if getattr(msg, "photo", None):
            cap = text
            if len(cap) > 1024:
                from utils.tg_files import _safe_truncate

                cap = _safe_truncate(cap, 1020) + "…"
            await msg.edit_caption(caption=cap, reply_markup=kb, parse_mode="HTML")
        else:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


def _short_caption(path: Path) -> str | None:
    title = path.stem.strip()
    if not title or len(title) < 2:
        return None
    if len(title) > 120:
        title = title[:119].rstrip() + "…"
    return html.escape(title)


async def _safe_edit(msg, text: str) -> None:
    await safe_edit_text(msg, text, parse_mode="HTML")


def _supported_kwargs(func, **kwargs) -> dict:
    """Keep only kwargs `func` accepts (lets tests/fakes with older signatures keep working)."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


# ---------- entry ----------


async def _show_prompt(message: Message, state: FSMContext) -> None:
    await state.set_state(DownloaderSG.link)
    await message.answer(
        tool_card(
            emoji("download"),
            "دریافت عکس، ویدیو و آهنگ از لینک",
            "عکس یا ویدیوی یک پست عمومی را از اینترنت بگیرید و در همین تلگرام ذخیره کنید.",
            [
                "<b>تشخیص خودکار:</b> Instagram، Pinterest، YouTube، TikTok، X، Threads، Reddit، Facebook، Snapchat، SoundCloud، Spotify، Apple Music و لینک مستقیم فایل",
                "<b>گزینه‌های هوشمند:</b> ویدیو با انتخاب کیفیت، عکس، فایل صوتی MP3 و پیدا کردن آهنگ ویدیوها",
                "<b>فایل‌های حجیم:</b> خروجی بزرگ‌تر از ۴۹MB خودکار بخش‌بندی و به‌ترتیب ارسال می‌شود",
            ],
            "پست خصوصی، پخش زنده و محتوای قفل‌شده قابل دریافت نیست.",
            "لینک مورد نظر را بفرستید:",
            breadcrumb="🏠 منو › 🧰 ابزارها › ⬇️ دانلودر",
            send_now="فقط لینک عمومی ویدیو، عکس، آهنگ یا پست را مستقیم در چت بفرستید",
            example="<code>https://youtube.com/...</code> یا <code>https://instagram.com/reel/...</code>",
            output="فایل ویدیو، عکس یا MP3 با انتخاب کیفیت و بخش‌بندی خودکار تا 500 MB",
        ),
        reply_markup=grid([], placeholder="لینک رسانه یا فایل (https://...) را ارسال کنید…"),
        parse_mode="HTML",
    )


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_prompt(message, state)


@router.message(DownloaderSG.link, F.text, ~F.text.in_(MENU_TEXTS))
async def handle_link(message: Message, state: FSMContext) -> None:
    url = service.extract_url(message.text or "")
    if not url:
        await message.answer(
            step_card(emoji("error"), "لینک معتبر پیدا نشد", ["◈ لطفاً لینک کامل (شروع‌شده با https://) را ارسال کنید."]),
            parse_mode="HTML",
        )
        return
    uid = message.from_user.id if message.from_user else 0
    status = await message.answer(f"{emoji('wait')} در حال شناسایی لینک…", parse_mode="HTML")
    try:
        info = await resolver.analyze(url)
    except Exception as exc:  # resolver is fail-soft, this is the last safety net
        log.warning("analyze failed %s: %s", url, exc)
        platform = service.detect_platform(url)
        info = resolver.LinkInfo(url, platform or "web", "video" if platform else "web", note="metadata_unavailable")
    finally:
        await safe_delete(status)
    tok = resolver.register_link(uid, info)
    kb = menu_kb(tok, info)
    card = info_card(info)
    if info.thumb and len(card) <= 1024:
        try:
            await message.answer_photo(info.thumb, caption=card, reply_markup=kb, parse_mode="HTML")
            return
        except Exception:
            pass
    await message.answer(card, reply_markup=kb, parse_mode="HTML")


@router.message(DownloaderSG.link, ~F.text.in_(MENU_TEXTS))
async def invalid_link_media(message: Message) -> None:
    await message.answer(
        f"{emoji('link')} لطفاً فقط لینک متنی بفرستید (برای خروج «بازگشت» را بزنید).",
        parse_mode="HTML",
    )


# ---------- menu callbacks ----------


async def _expired(call: CallbackQuery) -> None:
    await call.answer("این لینک منقضی شده؛ دوباره آن را بفرستید.", show_alert=True)


@router.callback_query(F.data.startswith("dl:a:"))
async def cb_action(call: CallbackQuery, state: FSMContext) -> None:
    _, _, tok, action = call.data.split(":", 3)
    uid = call.from_user.id if call.from_user else 0
    info = resolver.get_link(tok, uid)
    if not info:
        await _expired(call)
        return
    if action in resolver.SELECTOR_ACTIONS:
        await call.answer()
        title = {
            "music": "پیدا کردن و دانلود موزیک",
            "audio": "انتخاب کیفیت فایل صوتی",
        }.get(action, "کیفیت و فرمت خروجی")
        hint = {
            "music": "◈ صدای ویدیو تحلیل می‌شود و آهنگ پس‌زمینه با کیفیت دلخواه پیدا و ارسال می‌گردد.",
            "audio": "◈ کیفیت فایل صوتی خروجی را انتخاب کنید.",
        }.get(action, "◈ اگر حجم از ۴۹MB بیشتر شود، فایل خودکار بخش‌بندی و ارسال می‌شود.")
        await _edit_any(
            call.message,
            step_card("🎚", title, [hint], "یکی از گزینه‌ها را انتخاب کنید:"),
            selector_kb(tok, resolver.SELECTOR_ACTIONS[action]),
        )
        return
    code = resolver.DIRECT_CODES.get(action)
    if not code:
        await call.answer("این گزینه معتبر نیست.", show_alert=True)
        return
    from core.config import settings

    if code == "info" or not getattr(settings, "ui_preview_mode", False):
        await call.answer("در حال انجام…")
    await _execute(call.message, state, uid, info, code)


@router.callback_query(F.data.startswith("dl:g:"))
async def cb_go(call: CallbackQuery, state: FSMContext) -> None:
    from core.config import settings

    _, _, tok, code = call.data.split(":", 3)
    uid = call.from_user.id if call.from_user else 0
    info = resolver.get_link(tok, uid)
    if not info:
        await _expired(call)
        return
    if not getattr(settings, "ui_preview_mode", False):
        await call.answer("در حال انجام…")
        await safe_clear_markup(call)
    await _execute(call.message, state, uid, info, code)


@router.callback_query(F.data.startswith("dl:m:"))
async def cb_back_to_menu(call: CallbackQuery) -> None:
    tok = call.data.split(":", 2)[2]
    uid = call.from_user.id if call.from_user else 0
    info = resolver.get_link(tok, uid)
    if not info:
        await _expired(call)
        return
    await call.answer()
    await _edit_any(call.message, info_card(info), menu_kb(tok, info))


@router.callback_query(F.data.startswith("dl:x:"))
async def cb_close(call: CallbackQuery) -> None:
    await call.answer("بسته شد")
    await safe_delete(call.message)


@router.callback_query(F.data.startswith("dl:t:"))
async def cb_album_track(call: CallbackQuery, state: FSMContext) -> None:
    from core.config import settings
    from utils.queue_manager import PreviewModeIdle

    _, _, tok, idx = call.data.split(":", 3)
    uid = call.from_user.id if call.from_user else 0
    info = resolver.get_link(tok, uid)
    if not info:
        await _expired(call)
        return
    try:
        track = info.tracks[int(idx)]
    except (ValueError, IndexError):
        await call.answer("این آهنگ پیدا نشد.", show_alert=True)
        return
    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    await call.answer("در حال انجام…")
    await _run_audio_search(call.message, uid, resolver.search_query(info, track), track.get("title") or "track")


# ---------- execution ----------


async def _execute(message: Message, state: FSMContext, uid: int, info: resolver.LinkInfo, code: str) -> None:
    from core.config import settings
    from utils.queue_manager import PreviewModeIdle

    if code == "info":
        await _send_info(message, info)
        return
    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    if code == "preview":
        await _send_preview(message, uid, info)
    elif code == "file":
        await _run_direct_file(message, uid, info)
    elif code == "image":
        await _run_image(message, uid, info)
    elif code == "find_music":
        await _execute_find_music_bridge(message, state, info.url, info.platform, uid)
    elif code in service.AUDIO_CODES and info.platform in ("applemusic", "spotify") and info.title:
        await _run_audio_search(message, uid, resolver.search_query(info), info.title, code=code)
    else:
        await db.pref_set(uid, "downloader", f"{info.platform}|{code}")
        await _process_url(message, state, info.url, info.platform, code, uid=uid)


async def _send_info(message: Message, info: resolver.LinkInfo) -> None:
    lines = []
    if info.title:
        lines.append(f"◈ <b>نام:</b> {html.escape(info.title[:160])}")
    if info.author:
        lines.append(f"◉ <b>هنرمند:</b> {html.escape(info.author[:100])}")
    if info.album:
        lines.append(f"○ <b>آلبوم:</b> {html.escape(info.album[:100])}")
    if info.duration:
        lines.append(f"○ <b>مدت:</b> {_fmt_dur(info.duration)}")
    lines.append(f"○ <b>منبع:</b> {html.escape(info.platform_name)}")
    card = step_card("ℹ️", "اطلاعات آهنگ", lines)
    if info.thumb and len(card) <= 1024:
        try:
            await message.answer_photo(info.thumb, caption=card, parse_mode="HTML")
            return
        except Exception:
            pass
    await message.answer(card, parse_mode="HTML")


async def _send_preview(message: Message, uid: int, info: resolver.LinkInfo) -> None:
    if not info.preview_url:
        await message.answer(f"{emoji('error')} نسخه پیش‌شنیدن برای این آهنگ موجود نیست.", parse_mode="HTML")
        return
    status = await message.answer(f"{emoji('wait')} در حال دریافت پیش‌شنیدن…", parse_mode="HTML")
    workdir = new_workdir(uid)
    try:
        dest = workdir / f"{resolver.safe_stem(info.title or 'preview')}_preview.m4a"
        await run_limited(resolver.download_binary, info.preview_url, dest, user_id=uid, status_msg=status)
        await send_path(message, dest, display_name=dest.name, kind="audio", caption="▶️ پیش‌شنیدن رسمی ۳۰ ثانیه‌ای (Apple Music)")
    except Exception as exc:
        log.warning("apple preview failed: %s", exc)
        await message.answer(f"{emoji('error')} دریافت پیش‌شنیدن ناموفق بود.", parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


async def _run_direct_file(message: Message, uid: int, info: resolver.LinkInfo) -> None:
    from modules.file_fetcher import service as ff_service

    status = await message.answer(f"{emoji('wait')} در حال دانلود فایل…", parse_mode="HTML")
    workdir = new_workdir(uid)
    try:
        path = await run_limited(ff_service.download_file, info.url, workdir, user_id=uid, status_msg=status)
        fid, ftype = await send_path(message, path, display_name=path.name, kind=service.file_kind(path))
        if fid:
            tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": path.name})
            await message.answer(
                "✨ <b>اقدام پیشنهادی:</b>",
                reply_markup=related_actions_kb([
                    ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{tok}"),
                    ("✨ بهبود کیفیت", "ctx:goto:quality"),
                    ("⚡ بهینه‌سازی وب", "ctx:goto:web_optimizer"),
                ]),
                parse_mode="HTML",
            )
    except ValueError as exc:
        await message.answer(
            step_card(emoji("error"), "حجم فایل زیاد است", ["کیفیت پایین‌تر یا فایل کوچک‌تری را انتخاب کنید و دوباره لینک را بفرستید."]),
            parse_mode="HTML",
        )
    except FileTooBig as exc:
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", [f"◈ حجم فایل ({human_size(exc.args[0])}) بیش از سقف مجاز است."]),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("direct file failed %s: %s", info.url, exc)
        await message.answer(format_error_reply(emoji("error"), "دانلود ناموفق بود", exc, context="download"), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


async def _run_image(message: Message, uid: int, info: resolver.LinkInfo) -> None:
    status = await message.answer(f"{emoji('wait')} در حال دریافت عکس…", parse_mode="HTML")
    workdir = new_workdir(uid)
    try:
        files: list[Path] = []
        if info.media_url:
            ext = Path(info.media_url.split("?")[0]).suffix.lower()
            ext = ext if ext in (".jpg", ".jpeg", ".png", ".webp", ".gif") else ".jpg"
            dest = workdir / f"{resolver.safe_stem(info.title or 'pin')}{ext}"
            try:
                files = [await run_limited(resolver.download_binary, info.media_url, dest, user_id=uid, status_msg=status)]
            except Exception as exc:
                log.info("direct image fetch failed (%s); trying gallery-dl", exc)
        if not files:
            files = await run_limited(service._download_gallery_fallback, info.url, workdir, user_id=uid, status_msg=status)
        if not files:
            raise RuntimeError("no image found")
        from utils import limit_bypass

        if len(files) > limit_bypass.get_item_threshold():
            await limit_bypass.deliver_files_sequenced(
                message,
                files,
                title=info.title or "گالری تصاویر",
                kind_fn=lambda p: "document" if p.suffix.lower() == ".gif" else "photo",
                delete_after_send=True,
            )
        else:
            for f in files:
                await send_path(message, f, display_name=f.name, kind="document" if f.suffix.lower() == ".gif" else "photo")
    except Exception as exc:
        log.warning("image download failed %s: %s", info.url, exc)
        await message.answer(f"{emoji('error')} عکس این لینک دریافت نشد؛ ممکن است خصوصی یا محدود باشد.", parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


async def _run_audio_search(message: Message, uid: int, query: str, name: str, *, code: str = "mp3") -> None:
    """Find the best matching audio track on YouTube/SoundCloud and send it as MP3."""
    status = await message.answer(f"{emoji('wait')} در حال پیدا کردن و دانلود آهنگ…", parse_mode="HTML")
    workdir = new_workdir(uid)
    try:
        files = await run_limited(service.download_query, query, workdir, code, user_id=uid, status_msg=status)
        if not files:
            raise RuntimeError("no audio found")
        fid, ftype = await send_path(message, files[0], display_name=files[0].name, kind="audio", caption=_short_caption(files[0]))
        if fid:
            tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": files[0].name})
            await message.answer(
                "✨ <b>اقدام پیشنهادی:</b>",
                reply_markup=related_actions_kb([
                    ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{tok}"),
                    ("✨ بهبود کیفیت", "ctx:goto:quality"),
                    ("⚡ بهینه‌سازی وب", "ctx:goto:web_optimizer"),
                    ("🎙 تبدیل به متن", "ctx:goto:voice_to_text"),
                ]),
                parse_mode="HTML",
            )
    except FileTooBig as exc:
        await message.answer(f"{emoji('error')} حجم فایل ({human_size(exc.args[0])}) بیش از سقف مجاز است.", parse_mode="HTML")
    except Exception as exc:
        log.warning("audio search failed (%s): %s", query, exc)
        hint = service.friendly_error(exc)
        await message.answer(f"{emoji('error')} {hint or 'پیدا کردن آهنگ ناموفق بود.'}", parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


async def _execute_find_music_bridge(message: Message, state: FSMContext, url: str, platform: str, uid: int) -> None:
    """Bridge Downloader -> Music Finder: extract audio from a social video and identify its background song."""
    from modules.music_finder import handler as mf_h, service as mf_s

    status = await message.answer(f"{emoji('wait')} در حال استخراج صدا از ویدیو و شناسایی آهنگ پس‌زمینه…", parse_mode="HTML")
    workdir = new_workdir(uid)
    try:
        files = await run_limited(
            service.download, url, platform, "mp3", workdir / "dl", user_id=uid, status_msg=status,
            **_supported_kwargs(service.download, big=True),
        )
        if not files:
            raise RuntimeError("empty audio")
        info = await run_limited(mf_s.recognize, files[0], workdir / "rec", user_id=uid, status_msg=status)
        if not info:
            await message.answer(
                f"{emoji('error')} آهنگی از صدای این ویدیو شناسایی نشد (ممکن است گفتار ساده یا ریمیکس ناشناخته باشد).",
                parse_mode="HTML",
            )
            return
        await mf_h._send_track_result(message, state, info, workdir)
    except FileTooBig as exc:
        await message.answer(f"{emoji('error')} حجم فایل ({human_size(exc.args[0])}) بیش از سقف مجاز است.", parse_mode="HTML")
    except Exception as exc:
        log.warning("downloader find_music bridge failed (%s): %s", url, exc)
        hint = service.friendly_error(exc)
        if hint:
            await message.answer(step_card(emoji("error"), "شناسایی آهنگ ویدیو ناموفق بود", [f"◈ {hint}"]), parse_mode="HTML")
        else:
            await message.answer(format_error_reply(emoji("error"), "شناسایی آهنگ ویدیو ناموفق بود", exc, context="download"), parse_mode="HTML")
    finally:
        cleanup(workdir)
        await safe_delete(status)


async def _process_url(message: Message, state: FSMContext, url: str, platform: str, code: str, *, uid: int | None = None) -> None:
    from core.config import settings
    from utils.queue_manager import PreviewModeIdle

    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    uid = uid if uid is not None else (message.from_user.id if message.from_user else 0)
    if code == "find_music":
        await _execute_find_music_bridge(message, state, url, platform, uid)
        return

    key = service.cache_key(platform, code, url)
    cached = await db.cache_get(key)
    if cached:
        fid, _, ftype = cached.partition("|")
        try:
            await send_cached(message, fid, ftype or "document")
            return
        except Exception:
            log.info("stale cache entry dropped: %s", key)
            await db.cache_delete(key)

    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, pending_files=[])

    status = await message.answer(f"{emoji('wait')} در حال بررسی و دانلود…", parse_mode="HTML")
    workdir = new_workdir(uid)
    keep_workdir = False
    loop = asyncio.get_running_loop()
    last_edit = [0.0]

    def _on_progress(done: int, total: int) -> None:
        now = time.monotonic()
        if now - last_edit[0] < 4.0 or not hasattr(status, "edit_text"):
            return
        last_edit[0] = now
        if total > 0:
            pct = min(99, int(done * 100 / total))
            txt = bidi_safe(f"{emoji('wait')} در حال دانلود… {pct}% ({human_size(done)} / {human_size(total)})")
        else:
            txt = bidi_safe(f"{emoji('wait')} در حال دانلود… ({human_size(done)})")
        asyncio.run_coroutine_threadsafe(_safe_edit(status, txt), loop)

    try:
        kwargs = _supported_kwargs(service.download, on_progress=_on_progress, big=True)
        files = await run_limited(service.download, url, platform, code, workdir, user_id=uid, status_msg=status, **kwargs)
        if not files:
            raise RuntimeError("no output")

        videos = [f for f in files if service.file_kind(f) == "video"]
        photos = [f for f in files if service.file_kind(f) == "photo"]
        if code not in service.AUDIO_CODES and videos and photos:
            keep_workdir = True
            await state.update_data(workdir=str(workdir), pending_files=[str(f) for f in files])
            await message.answer(
                step_card(
                    "📦",
                    "آلبوم ترکیبی شناسایی شد",
                    [f"◈ این پست شامل <b>{len(videos)} ویدیو</b> و <b>{len(photos)} عکس</b> است."],
                    "کدام موارد ارسال شوند؟",
                ),
                reply_markup=_mixed_media_kb(len(videos), len(photos)),
                parse_mode="HTML",
            )
            return

        last_fid, last_ftype, last_name = "", "document", ""
        from utils import limit_bypass

        if len(files) > limit_bypass.get_item_threshold():
            await limit_bypass.deliver_files_sequenced(
                message,
                files,
                title=f"دانلود ({len(files)} فایل)",
                kind_fn=service.file_kind,
                caption_fn=lambda f, idx, tot: f"📥 فایل {idx} از {tot}\n{_short_caption(f) or ''}".strip(),
                delete_after_send=True,
            )
        else:
            for f in files:
                kind = service.file_kind(f)
                try:
                    fid, ftype = await send_path(message, f, kind=kind, caption=_short_caption(f))
                    last_fid, last_ftype, last_name = fid, ftype, f.name
                    if len(files) == 1 and fid:
                        await db.cache_put(key, f"{fid}|{ftype}", ftype)
                except FileTooBig as exc:
                    await message.answer(
                        f"{emoji('error')} حجم فایل ({human_size(exc.args[0])}) بیش از سقف مجاز سرور است. کیفیت پایین‌تر را امتحان کنید.",
                        parse_mode="HTML",
                    )
        if last_fid and len(files) == 1:
            ctx_tok = register_ctx_payload(uid, {"item_type": last_ftype, "file_id": last_fid, "file_name": last_name})
            next_btns = [
                ("🔗 ساخت لینک اشتراکی", f"ctx:mklink:{ctx_tok}"),
                ("✨ بهبود کیفیت", "ctx:goto:quality"),
                ("⚡ بهینه‌سازی وب", "ctx:goto:web_optimizer"),
            ]
            if last_ftype == "video":
                next_btns.append(("🎞 تغییر کیفیت ویدیو", "ctx:goto:video_quality"))
            elif last_ftype == "audio":
                next_btns.append(("🎙 تبدیل به متن", "ctx:goto:voice_to_text"))
            await message.answer(
                "✨ <b>اقدام پیشنهادی:</b>",
                reply_markup=related_actions_kb(next_btns),
                parse_mode="HTML",
            )
    except asyncio.TimeoutError:
        await message.answer(
            step_card(
                emoji("error"),
                "زمان دانلود به پایان رسید",
                ["◈ لطفاً کیفیت پایین‌تر (مثل 480p) یا لینک کوتاه‌تری امتحان کنید."],
            ),
            parse_mode="HTML",
        )
    except FileTooBig as exc:
        await message.answer(
            step_card(
                emoji("error"),
                "حجم فایل بیش از سقف سرور است",
                [f"◈ حجم فایل ({human_size(exc.args[0])}) از سقف مجاز سرور بیشتر است. کیفیت پایین‌تر را امتحان کنید."],
            ),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.warning("download failed %s: %s", url, exc)
        hint = service.friendly_error(exc)
        if hint:
            await message.answer(step_card(emoji("error"), "دانلود ناموفق بود", [f"◈ {hint}"]), parse_mode="HTML")
        else:
            await message.answer(format_error_reply(emoji("error"), "دانلود ناموفق بود", exc, context="download"), parse_mode="HTML")
    finally:
        if not keep_workdir:
            cleanup(workdir)
        await safe_delete(status)


@router.callback_query(F.data.startswith("dl:pick:"))
async def pick_mixed_media(call: CallbackQuery, state: FSMContext) -> None:
    choice = call.data.split(":")[2]
    data = await state.get_data()
    pending = [Path(p) for p in data.get("pending_files", [])]
    workdir = data.get("workdir")
    await state.update_data(pending_files=[], workdir=None)
    if not pending:
        await call.answer("این درخواست قبلاً انجام یا لغو شده است.")
        await safe_clear_markup(call)
        if workdir:
            cleanup(workdir)
        return
    if choice == "cancel":
        await call.answer("لغو شد")
        await safe_clear_markup(call)
        if call.message:
            await safe_edit_text(
                call.message,
                step_card("❌", "ارسال آلبوم لغو شد", ["◈ فایل‌های موقت پاک‌سازی شدند."]),
                parse_mode="HTML",
            )
        if workdir:
            cleanup(workdir)
        return
    await call.answer("در حال ارسال…")
    await safe_clear_markup(call)
    if not call.message:
        if workdir:
            cleanup(workdir)
        return
    try:
        from utils import limit_bypass

        selected = [f for f in pending if f.exists() and (choice == "all" or service.file_kind(f) == choice)]
        if len(selected) > limit_bypass.get_item_threshold():
            await limit_bypass.deliver_files_sequenced(
                call.message,
                selected,
                title=f"دانلود ({len(selected)} فایل)",
                kind_fn=service.file_kind,
                caption_fn=lambda f, idx, tot: f"📥 فایل {idx} از {tot}\n{_short_caption(f) or ''}".strip(),
                delete_after_send=True,
            )
        else:
            for f in selected:
                kind = service.file_kind(f)
                try:
                    await send_path(call.message, f, kind=kind, caption=_short_caption(f))
                except FileTooBig as exc:
                    await call.message.answer(
                        step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", [f"◈ حجم فایل ({human_size(exc.args[0])}) بیش از سقف مجاز است."]),
                        parse_mode="HTML",
                    )
    finally:
        if workdir:
            cleanup(workdir)

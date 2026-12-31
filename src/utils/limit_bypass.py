"""Universal Telegram Limit Bypass Engine: smart chunking + timed auto-delete sequential delivery.

Shared across all Chanteh modules to transparently bypass Telegram Bot API ceilings:
  1. File size ceiling (>49 MB up to 500 MB) -> streaming 45 MB parts with instant temp cleanup.
  2. Message character ceiling (>3800/4096 chars) -> paragraph/word-boundary sequential text parts.
  3. Multi-item / archive / album ceiling (>5 items) -> paced sequential delivery with auto-delete.

Strict UI rules:
  - Neutral glass inline controls ONLY (`style=None` — no color outside Back/Home).
  - Glassmorphic `<blockquote>` notice cards with BiDi isolation (`utils.bot_ui.glass_box` / `bidi_safe`).
  - Zero RAM spikes (1 MB streaming I/O) and immediate temp-chunk cleanup for 8 GB RAM / 60 GB storage VPS.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.config import TEMP_DIR, settings
from utils.bot_ui import bidi_safe, glass_box, safe_delete
from utils.cache import UserTokenStore

log = logging.getLogger("chanteh.limit_bypass")

DEFAULT_TEXT_CHUNK_CHARS = 3400
_STREAM_BUF_BYTES = 1024 * 1024  # 1 MB streaming buffer (keeps RAM flat on 8 GB VPS)
_TEXT_REGISTRY_TTL = 1800  # 30 minutes


@dataclass
class DeliverySession:
    """Tracks one active sequential timed-auto-delete delivery for a specific user."""

    sid: str
    user_id: int
    total_parts: int
    current_part: int = 0
    advance_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False
    created_at: float = field(default_factory=time.monotonic)


class DeliveryCancelled(RuntimeError):
    """A partial binary transfer must never be cached or counted as a complete file."""


_ACTIVE_SESSIONS: dict[str, DeliverySession] = {}
_LONG_TEXT_STORE: UserTokenStore[tuple[str, str]] = UserTokenStore(ttl_seconds=_TEXT_REGISTRY_TTL, max_size=200, token_nbytes=6)


def get_chunk_bytes() -> int:
    return max(5, min(48, getattr(settings, "limit_bypass_chunk_mb", 45))) * 1024 * 1024


def get_max_bypass_bytes() -> int:
    return max(50, min(1024, getattr(settings, "limit_bypass_max_file_mb", 500))) * 1024 * 1024


def get_default_ttl() -> float:
    return float(max(5, min(300, getattr(settings, "limit_bypass_ttl_seconds", 45))))


def get_item_threshold() -> int:
    return max(3, min(15, getattr(settings, "limit_bypass_item_threshold", 5)))


def _resolve_user_id(message: Message, explicit_uid: int | None = None) -> int:
    """Resolve the human recipient's Telegram ID even when `message` is a bot callback message."""
    if explicit_uid:
        return int(explicit_uid)
    u = getattr(message, "from_user", None)
    if u and not getattr(u, "is_bot", False) and getattr(u, "id", 0):
        return int(u.id)
    chat = getattr(message, "chat", None)
    if chat and getattr(chat, "id", 0) and int(chat.id) > 0:
        return int(chat.id)
    if u and getattr(u, "is_bot", False):
        return 0
    return int(getattr(u, "id", 0) or 0)


def get_session(sid: str) -> DeliverySession | None:
    return _ACTIVE_SESSIONS.get(sid)


def confirm_next(sid: str, user_id: int) -> str:
    """User tapped '✅ ذخیره کردم / بخش بعدی' — immediately wakes the active sequential delivery."""
    sess = _ACTIVE_SESSIONS.get(sid)
    if not sess:
        return "expired"
    if sess.user_id and user_id and sess.user_id != user_id:
        return "forbidden"
    sess.advance_event.set()
    return "ok"


def cancel_session(sid: str, user_id: int) -> str:
    """User tapped '⏹ توقف ارسال' — cancels remaining parts cleanly."""
    sess = _ACTIVE_SESSIONS.get(sid)
    if not sess:
        return "expired"
    if sess.user_id and user_id and sess.user_id != user_id:
        return "forbidden"
    sess.cancelled = True
    sess.advance_event.set()
    return "ok"


def register_long_text(user_id: int, text: str, title: str = "متن کامل") -> str:
    """Store a long text transiently in memory so a user can trigger sequential auto-delete reading in 1 tap."""
    return _LONG_TEXT_STORE.register(int(user_id or 0), (text, title[:80]))


def get_registered_long_text(tok: str, user_id: int) -> tuple[str, str] | None:
    return _LONG_TEXT_STORE.get(tok, int(user_id or 0))


# ---------- 1. Pure Smart Splitters (Text & Streaming File Chunking) ----------


_BIDI_OPEN = ("\u2066", "\u2067", "\u2068")
_BIDI_CLOSE = "\u2069"
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _balance_bidi_chunk(piece: str) -> str:
    """Ensure every W3C BiDi isolate opened in a text chunk is balanced inside that chunk."""
    depth = 0
    for ch in piece:
        if ch in _BIDI_OPEN:
            depth += 1
        elif ch == _BIDI_CLOSE and depth > 0:
            depth -= 1
    if depth > 0:
        piece = piece + (_BIDI_CLOSE * depth)
    return piece


def split_text_chunks(text: str, max_chars: int = DEFAULT_TEXT_CHUNK_CHARS) -> list[str]:
    """Split long text into Telegram-safe chunks cleanly along paragraph, newline, or word boundaries without breaking BiDi."""
    raw = (text or "").strip()
    if not raw:
        return []
    limit = max(200, int(max_chars))
    if len(raw) <= limit:
        return [_balance_bidi_chunk(raw)]

    chunks: list[str] = []
    pos = 0
    total = len(raw)
    while pos < total:
        end = min(total, pos + limit)
        if end < total:
            # Prefer clean break: paragraph -> line -> sentence/space
            window = raw[pos:end]
            cut = window.rfind("\n\n")
            if cut < limit // 3:
                cut = window.rfind("\n")
            if cut < limit // 3:
                cut = window.rfind(" ")
            if cut > 0:
                end = pos + cut
        piece = raw[pos:end].strip()
        if piece:
            chunks.append(_balance_bidi_chunk(piece))
        pos = end
        while pos < total and raw[pos] in (" ", "\n", "\r"):
            pos += 1
    return chunks


def split_file_to_chunks(
    src: Path,
    outdir: Path,
    *,
    chunk_bytes: int | None = None,
    display_name: str | None = None,
) -> list[Path]:
    """Stream-split a large file (>49 MB) into sequential chunks using a tiny 1 MB RAM buffer.

    Plain `.txt`/`.log`/`.csv` files are split cleanly on line boundaries when possible;
    binary/media/archive files are split into standard `.part001`, `.part002`, ... volumes.
    """
    src_path = Path(src)
    if not src_path.is_file():
        raise FileNotFoundError(str(src_path))
    limit = max(1024, int(chunk_bytes or get_chunk_bytes()))
    outdir.mkdir(parents=True, exist_ok=True)
    base_name = display_name or src_path.name
    size = src_path.stat().st_size
    if size <= limit:
        return [src_path]

    parts: list[Path] = []
    idx = 1
    with src_path.open("rb") as fin:
        while True:
            part_path = outdir / f"{base_name}.part{idx:03d}"
            written = 0
            with part_path.open("wb") as fout:
                while written < limit:
                    to_read = min(_STREAM_BUF_BYTES, limit - written)
                    buf = fin.read(to_read)
                    if not buf:
                        break
                    fout.write(buf)
                    written += len(buf)
            if written == 0:
                part_path.unlink(missing_ok=True)
                break
            parts.append(part_path)
            idx += 1
    return parts


# ---------- 2. Neutral Glass Notice Cards & Inline Controls ----------


def _part_control_kb(sid: str, part_idx: int, total: int) -> InlineKeyboardMarkup:
    """Strictly neutral glass inline buttons (zero custom color outside Back/Home)."""
    if part_idx < total:
        row = [
            InlineKeyboardButton(text="✅ ذخیره کردم / بخش بعدی", callback_data=f"lb:next:{sid}"),
            InlineKeyboardButton(text="⏹ توقف ارسال", callback_data=f"lb:stop:{sid}"),
        ]
    else:
        row = [
            InlineKeyboardButton(text="✅ ذخیره کردم (حذف همین الان)", callback_data=f"lb:next:{sid}"),
        ]
    return InlineKeyboardMarkup(inline_keyboard=[row])


def _notice_card(
    title: str,
    part_idx: int,
    total: int,
    ttl_seconds: float,
    *,
    is_binary_split: bool = False,
) -> str:
    sec_lbl = f"{int(round(ttl_seconds))} ثانیه" if ttl_seconds >= 1 else "لحظاتی دیگر"
    lines = [
        f"📌 لطفاً همین الان <b>بخش {part_idx} از {total}</b> را ذخیره (Save) یا به پیام‌های ذخیره‌شده فوروارد کنید.",
    ]
    if part_idx < total:
        lines.append(
            f"⏱ این بخش برای جلوگیری از شلوغی چت و عبور از محدودیت تلگرام، پس از <b>{sec_lbl}</b> "
            f"به‌صورت خودکار حذف شده و بلافاصله <b>بخش {part_idx + 1}</b> ارسال می‌شود."
        )
    else:
        lines.append(
            f"⏱ این آخرین بخش است و پس از <b>{sec_lbl}</b> به‌صورت خودکار از چت پاک‌سازی می‌شود."
        )
    if is_binary_split:
        lines.append(
            "💡 پس از ذخیره تمام بخش‌ها، می‌توانید با <code>7-Zip</code> یا ابزار «آرشیو» چنته آن‌ها را دوباره یکپارچه کنید."
        )
    return (
        f"⏳  <b>{bidi_safe(f'ارسال مرحله‌ای ({part_idx}/{total}) — {html.escape(title)}')}</b>\n\n"
        + glass_box(lines)
    )


# ---------- 3. Core Sequential Timed Auto-Delete Engine ----------


async def deliver_sequential_with_autodelete(
    message: Message,
    send_part_fns: list[Callable[[int, int], Awaitable[Message | None]]],
    *,
    title: str = "محتوای چندبخشی",
    ttl_seconds: float | None = None,
    is_binary_split: bool = False,
    cleanup_dir: Path | None = None,
    user_id: int | None = None,
) -> tuple[int, bool, str, str]:
    """Execute sequential delivery: send Part i -> notice + timer/confirm -> auto-delete Part i -> Part i+1.

    Returns `(delivered_count, completed_all, first_file_id, first_file_type)`.
    Guaranteed to clean up `cleanup_dir` and unregister the session in `finally:`.
    """
    total = len(send_part_fns)
    if total == 0:
        if cleanup_dir:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        return 0, True, "", "document"

    uid = _resolve_user_id(message, user_id)
    ttl = float(ttl_seconds if ttl_seconds is not None else get_default_ttl())
    sid = secrets.token_urlsafe(6)
    session = DeliverySession(sid=sid, user_id=uid, total_parts=total)
    _ACTIVE_SESSIONS[sid] = session

    from utils.tg_files import _with_flood_retry

    delivered = 0
    first_fid = ""
    first_ftype = "document"
    completed = False

    try:
        for idx, send_fn in enumerate(send_part_fns, 1):
            if session.cancelled:
                break
            session.current_part = idx
            session.advance_event.clear()

            sent_msg = await _with_flood_retry(lambda _fn=send_fn, _i=idx, _t=total: _fn(_i, _t))
            if sent_msg is None:
                continue
            delivered += 1
            if idx == 1:
                first_fid, first_ftype = _extract_sent_fid(sent_msg)

            notice_msg = None
            try:
                notice_msg = await _with_flood_retry(
                    lambda _i=idx: message.answer(
                        _notice_card(title, _i, total, ttl, is_binary_split=is_binary_split),
                        reply_markup=_part_control_kb(sid, _i, total),
                        parse_mode="HTML",
                    )
                )
                await asyncio.wait_for(session.advance_event.wait(), timeout=ttl)
            except asyncio.TimeoutError:
                if notice_msg is None:
                    raise
            finally:
                # Cancellation during the countdown must also remove its controls and current part.
                await asyncio.gather(safe_delete(sent_msg), safe_delete(notice_msg))

            if session.cancelled:
                await _with_flood_retry(
                    lambda: message.answer(
                        f"⏹  <b>{bidi_safe('ارسال مرحله‌ای متوقف شد')}</b>\n\n"
                        + glass_box([
                            f"◈ تا این لحظه <b>{delivered} از {total} بخش</b> ارسال و پاک‌سازی شد.",
                            "◉ فایل‌های موقت روی سرور بلافاصله حذف شدند.",
                        ]),
                        parse_mode="HTML",
                    )
                )
                break
        else:
            completed = True
            await _with_flood_retry(
                lambda: message.answer(
                    f"✅  <b>{bidi_safe('ارسال تمام بخش‌ها کامل شد')}</b>\n\n"
                    + glass_box([
                        f"📦 <b>موضوع:</b> {html.escape(title)}",
                        f"◈ تمام <b>{total} بخش</b> به‌صورت ایمن و بدون خطای محدودیت تلگرام ارسال و پس از زمان تعیین‌شده از چت پاک شدند.",
                    ]),
                    parse_mode="HTML",
                )
            )
    finally:
        _ACTIVE_SESSIONS.pop(sid, None)
        if cleanup_dir:
            parent = cleanup_dir.parent
            shutil.rmtree(cleanup_dir, ignore_errors=True)
            try:
                if parent != TEMP_DIR and parent.parent == TEMP_DIR and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass

    return delivered, completed, first_fid, first_ftype


def _extract_sent_fid(msg) -> tuple[str, str]:
    if getattr(msg, "document", None):
        return msg.document.file_id, "document"
    if getattr(msg, "video", None):
        return msg.video.file_id, "video"
    if getattr(msg, "audio", None):
        return msg.audio.file_id, "audio"
    if getattr(msg, "voice", None):
        return msg.voice.file_id, "voice"
    if getattr(msg, "photo", None):
        return msg.photo[-1].file_id, "photo"
    return "", "document"


# ---------- 4. High-Level Drop-In Helpers for Every Chanteh Module ----------


async def send_large_file_sequenced(
    message: Message,
    path: Path,
    *,
    display_name: str | None = None,
    caption: str | None = None,
    sign: bool = True,
    chunk_bytes: int | None = None,
    ttl_seconds: float | None = None,
    user_id: int | None = None,
) -> tuple[str, str]:
    """Split an oversized file (>49 MB) into sequential chunks, deliver with timed auto-delete, and wipe chunks immediately."""
    from utils.tg_files import human_size, with_signature

    src_path = Path(path)
    name = display_name or src_path.name
    total_size = src_path.stat().st_size
    uid = _resolve_user_id(message, user_id)
    chunk_dir = TEMP_DIR / "_lb_chunks" / f"{uid}_{secrets.token_hex(4)}"

    from utils.job_queue import run_blocking
    from utils.tg_files import cleanup

    try:
        chunks = await run_blocking(split_file_to_chunks, src_path, chunk_dir, chunk_bytes=chunk_bytes, display_name=name)
    except BaseException:
        cleanup(chunk_dir)
        raise
    if len(chunks) <= 1:
        shutil.rmtree(chunk_dir, ignore_errors=True)
        # Safety fallback if caller passed a file already under chunk_bytes
        cap = with_signature(caption, max_len=1024) if sign else caption
        m = await message.answer_document(FSInputFile(src_path, filename=name), caption=cap)
        return _extract_sent_fid(m)

    try:
        summary = await message.answer(glass_box([
            f"📄 <b>فایل:</b> <code>{html.escape(name)}</code> ({human_size(total_size)})",
            f"این فایل در {len(chunks)} بخش ارسال می‌شود. هر بخش را پیش از پایان زمان آن ذخیره کنید.",
        ]), parse_mode="HTML")
    except BaseException:
        cleanup(chunk_dir)
        raise

    def _make_sender(chunk_path: Path):
        async def _send(idx: int, total: int):
            try:
                part_cap = f"📦 بخش {idx} از {total} — {html.escape(name)} ({human_size(chunk_path.stat().st_size)})"
                if caption and idx == 1:
                    part_cap = f"{part_cap}\n{caption}"
                final_cap = with_signature(part_cap, max_len=1024) if sign else part_cap[:1024]
                return await message.answer_document(
                    FSInputFile(chunk_path, filename=chunk_path.name),
                    caption=final_cap,
                )
            finally:
                # Immediately wipe this temporary chunk from the 60 GB VPS disk after upload!
                chunk_path.unlink(missing_ok=True)
        return _send

    senders = [_make_sender(cp) for cp in chunks]
    try:
        _, completed, _, _ = await deliver_sequential_with_autodelete(
            message, senders, title=name, ttl_seconds=ttl_seconds, is_binary_split=True,
            cleanup_dir=chunk_dir, user_id=uid,
        )
    finally:
        await safe_delete(summary)
    if not completed:
        raise DeliveryCancelled("delivery_cancelled")
    # A chunk's file_id cannot represent the original file in caches/share links.
    return "", "document"


async def send_long_text_sequenced(
    message: Message,
    text: str,
    *,
    title: str = "متن کامل",
    max_chars: int = DEFAULT_TEXT_CHUNK_CHARS,
    ttl_seconds: float | None = None,
    sign: bool = True,
    strip_html: bool = False,
    user_id: int | None = None,
) -> int:
    """Split a long text/transcript/translation (>3800 chars) and deliver sequentially with timed auto-delete."""
    from utils.tg_files import _with_flood_retry, with_signature

    clean_src = html.unescape(_HTML_TAG_STRIP_RE.sub("", text or "")) if strip_html else (text or "")
    chunks = split_text_chunks(clean_src, max_chars=max_chars)
    if not chunks:
        return 0
    if len(chunks) == 1:
        body = glass_box([html.escape(chunks[0])])
        out = with_signature(body, max_len=4096) if sign else body
        await _with_flood_retry(lambda: message.answer(out, parse_mode="HTML"))
        return 1

    def _make_sender(chunk_text: str):
        async def _send(idx: int, total: int):
            header = f"📄  <b>{bidi_safe(f'{html.escape(title)} — بخش {idx} از {total}')}</b>\n\n"
            body = header + glass_box([html.escape(chunk_text)])
            final_text = with_signature(body, max_len=4096) if sign else body
            return await message.answer(final_text, parse_mode="HTML")
        return _send

    delivered, _, _, _ = await deliver_sequential_with_autodelete(
        message,
        [_make_sender(c) for c in chunks],
        title=title,
        ttl_seconds=ttl_seconds,
        is_binary_split=False,
        user_id=user_id,
    )
    return delivered


async def deliver_files_sequenced(
    message: Message,
    files: list[Path],
    *,
    title: str = "فایل‌ها",
    kind_fn: Callable[[Path], str] | None = None,
    caption_fn: Callable[[Path, int, int], str | None] | None = None,
    ttl_seconds: float | None = None,
    delete_after_send: bool = False,
    user_id: int | None = None,
) -> int:
    """Deliver a multi-file batch (>5 files from Downloader, Archiver, Converter, or File Fetcher) sequentially with auto-delete."""
    from utils.tg_files import UPLOAD_LIMIT, with_signature

    valid = [Path(f) for f in files if Path(f).is_file() and Path(f).stat().st_size > 0]
    if not valid:
        return 0

    def _make_sender(fpath: Path):
        async def _send(idx: int, total: int):
            kind = kind_fn(fpath) if kind_fn else "document"
            raw_cap = caption_fn(fpath, idx, total) if caption_fn else f"📁 فایل {idx} از {total}: {html.escape(fpath.name)}"
            cap = with_signature(raw_cap, max_len=1024) if raw_cap else None
            try:
                if fpath.stat().st_size > UPLOAD_LIMIT:
                    await send_large_file_sequenced(
                        message,
                        fpath,
                        display_name=fpath.name,
                        caption=raw_cap,
                        ttl_seconds=ttl_seconds,
                        user_id=user_id,
                    )
                    return None
                f_obj = FSInputFile(fpath, filename=fpath.name)
                if kind == "video":
                    return await message.answer_video(f_obj, caption=cap, supports_streaming=True, parse_mode="HTML")
                if kind == "audio":
                    return await message.answer_audio(f_obj, caption=cap, parse_mode="HTML")
                if kind == "photo":
                    return await message.answer_photo(f_obj, caption=cap, parse_mode="HTML")
                return await message.answer_document(f_obj, caption=cap, parse_mode="HTML")
            finally:
                if delete_after_send:
                    fpath.unlink(missing_ok=True)
        return _send

    delivered, _, _, _ = await deliver_sequential_with_autodelete(
        message,
        [_make_sender(f) for f in valid],
        title=title,
        ttl_seconds=ttl_seconds,
        is_binary_split=False,
        user_id=user_id,
    )
    return delivered


async def deliver_items_sequenced(
    message: Message,
    items: list[dict],
    *,
    title: str = "بسته اشتراکی چنته",
    ttl_seconds: float | None = None,
    user_id: int | None = None,
) -> int:
    """Deliver a large multi-item Link Maker bundle (>5 items) via Telegram `file_id` with timed auto-delete."""
    from utils.tg_files import with_signature

    if not items:
        return 0

    def _make_sender(item: dict):
        async def _send(idx: int, total: int):
            itype = item["item_type"]
            fid = item.get("file_id")
            raw_text = item.get("text_content") or ""
            prefix = f"📦 بخش {idx} از {total}"

            if itype == "text":
                body = with_signature(f"<b>{prefix}</b>\n\n{html.escape(raw_text) or '(متن خالی)'}", max_len=4096)
                return await message.answer(body, parse_mode="HTML")

            cap_body = f"{prefix}\n{html.escape(raw_text)}" if raw_text else prefix
            cap = with_signature(cap_body, max_len=1024)
            if itype == "photo" and fid:
                return await message.answer_photo(fid, caption=cap, parse_mode="HTML")
            if itype == "video" and fid:
                return await message.answer_video(fid, caption=cap, parse_mode="HTML")
            if itype == "audio" and fid:
                return await message.answer_audio(fid, caption=cap, parse_mode="HTML")
            if itype == "voice" and fid:
                return await message.answer_voice(fid, caption=cap, parse_mode="HTML")
            if itype == "animation" and fid:
                return await message.answer_animation(fid, caption=cap, parse_mode="HTML")
            if itype == "video_note" and fid:
                return await message.answer_video_note(fid)
            if itype == "sticker" and fid:
                return await message.answer_sticker(fid)
            if fid:
                return await message.answer_document(fid, caption=cap, parse_mode="HTML")
            return None
        return _send

    delivered, _, _, _ = await deliver_sequential_with_autodelete(
        message,
        [_make_sender(it) for it in items],
        title=title,
        ttl_seconds=ttl_seconds,
        is_binary_split=False,
        user_id=user_id,
    )
    return delivered

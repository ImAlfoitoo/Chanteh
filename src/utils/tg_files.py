"""Helpers to receive/send Telegram files with exact filenames, FloodWait retry, and temp workdirs."""
from __future__ import annotations

import asyncio
import re
import shutil
import uuid
from pathlib import Path

from aiogram import F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import FSInputFile, Message

from core.config import BOT_SIGNATURE, TEMP_DIR
from utils.file_utils import DOWNLOAD_LIMIT, PHOTO_LIMIT, UPLOAD_LIMIT, FileTooBig, safe_name

MEDIA_FILTER = F.document | F.photo | F.video | F.audio | F.voice | F.animation | F.video_note | F.sticker


def new_workdir(user_id: int | str, base: Path = TEMP_DIR) -> Path:
    d = base / str(user_id) / uuid.uuid4().hex[:12]
    d.mkdir(parents=True, exist_ok=True)
    return d


def cleanup(path: Path | str | None) -> None:
    if not path:
        return
    p = Path(path)
    parent = p.parent
    shutil.rmtree(p, ignore_errors=True)
    # Also prune empty temp/<uid> parent directory immediately so temp/ stays 100% clean
    try:
        if parent != TEMP_DIR and parent.parent == TEMP_DIR and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def incoming_info(message: Message) -> tuple[object, str, int] | None:
    """(file object, original filename, size) of any media in the message."""
    if message.document:
        d = message.document
        return d, d.file_name or f"{d.file_unique_id}", d.file_size or 0
    if message.photo:
        p = message.photo[-1]
        return p, f"{p.file_unique_id}.jpg", p.file_size or 0
    if message.video:
        v = message.video
        return v, v.file_name or f"{v.file_unique_id}.mp4", v.file_size or 0
    if message.audio:
        a = message.audio
        return a, a.file_name or f"{a.file_unique_id}.mp3", a.file_size or 0
    if message.voice:
        v = message.voice
        return v, f"{v.file_unique_id}.ogg", v.file_size or 0
    if message.animation:
        a = message.animation
        return a, a.file_name or f"{a.file_unique_id}.mp4", a.file_size or 0
    if message.video_note:
        v = message.video_note
        return v, f"{v.file_unique_id}.mp4", v.file_size or 0
    if getattr(message, "sticker", None):
        s = message.sticker
        if getattr(s, "is_animated", False):
            ext = ".tgs"
        elif getattr(s, "is_video", False):
            ext = ".webm"
        else:
            ext = ".webp"
        return s, f"sticker_{s.file_unique_id}{ext}", s.file_size or 0
    return None


async def save_incoming(bot, message: Message, dest: Path) -> Path:
    from core.config import settings
    from utils.queue_manager import PreviewModeIdle

    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    info = incoming_info(message)
    if info is None:
        raise ValueError("no media")
    obj, name, size = info
    if size > DOWNLOAD_LIMIT:
        raise FileTooBig(size)
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / safe_name(name)
    if target.exists():
        target = dest / f"{uuid.uuid4().hex[:6]}_{target.name}"
    try:
        await bot.download(obj, destination=target)
    except Exception as exc:
        if "file is too big" in str(exc).lower():
            raise FileTooBig(size or DOWNLOAD_LIMIT + 1) from exc
        raise
    if target.exists() and target.stat().st_size > DOWNLOAD_LIMIT:
        actual = target.stat().st_size
        target.unlink(missing_ok=True)
        raise FileTooBig(actual)
    return target


_HTML_TAG_RE = re.compile(r"<(/?)(b|i|u|s|code|pre|blockquote|a)(?:\s[^>]*)?>", re.I)


def _safe_truncate(text: str, keep: int) -> str:
    """Truncate HTML text strictly within `keep` chars without cutting tags/entities or leaving unclosed tags."""
    if len(text) <= keep:
        return text
    if keep <= 0:
        return ""
    cut = text[:keep]
    last_open = cut.rfind("<")
    if last_open > cut.rfind(">"):
        cut = cut[:last_open]
    last_amp = cut.rfind("&")
    if last_amp > cut.rfind(";"):
        cut = cut[:last_amp]
    cut = cut.rstrip()

    # Track unclosed Telegram HTML formatting tags and close them in LIFO order
    stack: list[str] = []
    for m in _HTML_TAG_RE.finditer(cut):
        is_close, tag = bool(m.group(1)), m.group(2).lower()
        if not is_close:
            stack.append(tag)
        elif stack:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx] == tag:
                    del stack[idx]
                    break
    if not stack:
        return cut
    closing = "".join(f"</{t}>" for t in reversed(stack))
    if len(cut) + len(closing) <= keep:
        return cut + closing
    # Trim further to make room for closing tags, then recompute tags cleanly
    budget = max(0, keep - len(closing))
    return _safe_truncate(text, budget) if budget < keep else cut[:budget]


def with_signature(text: str | None = None, max_len: int | None = None) -> str:
    """Append the clean Chanteh bot signature footer to outgoing results."""
    body = (text or "").rstrip()
    if not body:
        return BOT_SIGNATURE
    if BOT_SIGNATURE in body:
        return _safe_truncate(body, max_len) if max_len and len(body) > max_len else body
    sep = "\n\n"
    if max_len and len(body) + len(sep) + len(BOT_SIGNATURE) > max_len:
        keep = max(0, max_len - len(sep) - len(BOT_SIGNATURE) - 1)
        body = _safe_truncate(body, keep) + "…"
    return f"{body}{sep}{BOT_SIGNATURE}"


async def _with_flood_retry(call_fn, max_retries: int = 2):
    """Execute a Telegram Bot API call with bounded automatic backoff on FloodWait (429)."""
    for attempt in range(max_retries + 1):
        try:
            return await call_fn()
        except TelegramRetryAfter as exc:
            if attempt >= max_retries:
                raise
            wait = min(max(0.5, float(getattr(exc, "retry_after", 2)) + 0.5), 30.0)
            await asyncio.sleep(wait)


async def send_chat_action(message: Message, action: str = "upload_document") -> None:
    """Emit a Telegram chat action indicator safely (best-effort, never raises)."""
    bot = getattr(message, "bot", None)
    chat = getattr(message, "chat", None)
    fn = getattr(bot, "send_chat_action", None)
    if fn and chat is not None and getattr(chat, "id", None) is not None:
        try:
            await fn(chat.id, action)
        except Exception:
            pass


_KIND_TO_ACTION = {
    "video": "upload_video",
    "voice": "upload_voice",
    "audio": "upload_audio",
    "photo": "upload_photo",
    "document": "upload_document",
}


async def send_path(message: Message, path: Path, display_name: str | None = None,
                    caption: str | None = None, kind: str = "document", sign: bool = True,
                    reply_markup=None, allow_split: bool = True,
                    thumbnail: Path | None = None, title: str | None = None,
                    performer: str | None = None, duration: int | None = None) -> tuple[str, str]:
    """Send a local file with FloodWait retry, chat action, optional audio metadata/duration/cover thumbnail, and Limit Bypass (>49 MB)."""
    size = path.stat().st_size
    if size == 0:
        raise ValueError("empty_file")
    if size > UPLOAD_LIMIT:
        from utils import limit_bypass

        if allow_split and size <= limit_bypass.get_max_bypass_bytes():
            return await limit_bypass.send_large_file_sequenced(
                message,
                path,
                display_name=display_name,
                caption=caption,
                sign=sign,
            )
        raise FileTooBig(size)
    cap = with_signature(caption, max_len=1024) if sign else caption
    f = FSInputFile(path, filename=display_name or path.name)
    extra: dict = {"reply_markup": reply_markup} if reply_markup is not None else {}
    await send_chat_action(message, _KIND_TO_ACTION.get(kind, "upload_document"))
    if kind == "sticker":
        m = await _with_flood_retry(lambda: message.answer_sticker(f, **extra))
        return m.sticker.file_id, "sticker"
    if kind == "animation":
        m = await _with_flood_retry(lambda: message.answer_animation(f, caption=cap, **extra))
        return m.animation.file_id, "animation"
    if kind == "video":
        vid_extra = dict(extra)
        if thumbnail is not None and thumbnail.is_file():
            vid_extra["thumbnail"] = FSInputFile(thumbnail, filename=thumbnail.name)
        m = await _with_flood_retry(lambda: message.answer_video(f, caption=cap, supports_streaming=True, **vid_extra))
        return m.video.file_id, "video"
    if kind == "voice":
        answer_voice = getattr(message, "answer_voice", None)
        if answer_voice:
            try:
                m = await _with_flood_retry(lambda: answer_voice(f, caption=cap, **extra))
                return m.voice.file_id, "voice"
            except TelegramRetryAfter:
                raise
            except Exception:
                pass
        m = await _with_flood_retry(lambda: message.answer_audio(f, caption=cap, **extra))
        return m.audio.file_id, "audio"
    if kind == "audio":
        aud_extra = dict(extra)
        if thumbnail is not None and thumbnail.is_file():
            aud_extra["thumbnail"] = FSInputFile(thumbnail, filename=thumbnail.name)
        if title:
            aud_extra["title"] = title[:120]
        if performer:
            aud_extra["performer"] = performer[:120]
        resolved_dur = duration
        if resolved_dur is None and path.is_file():
            from utils.media_probe import probe_media

            minfo = probe_media(path)
            if minfo and minfo.duration > 0:
                resolved_dur = int(round(minfo.duration))
        if resolved_dur is not None and int(round(resolved_dur)) > 0:
            aud_extra["duration"] = int(round(resolved_dur))
        m = await _with_flood_retry(lambda: message.answer_audio(f, caption=cap, **aud_extra))
        return m.audio.file_id, "audio"
    if kind == "photo" and size <= PHOTO_LIMIT:
        try:
            m = await _with_flood_retry(lambda: message.answer_photo(f, caption=cap, **extra))
            return m.photo[-1].file_id, "photo"
        except TelegramRetryAfter:
            raise
        except Exception:
            # Fall back to document if Telegram rejects image dimensions/aspect ratio
            pass
    m = await _with_flood_retry(lambda: message.answer_document(f, caption=cap, **extra))
    return m.document.file_id, "document"


async def send_cached(message: Message, file_id: str, file_type: str,
                      caption: str | None = None, sign: bool = True,
                      reply_markup=None) -> None:
    cap = with_signature(caption, max_len=1024) if sign else caption
    extra: dict = {"reply_markup": reply_markup} if reply_markup is not None else {}
    if file_type == "sticker":
        await _with_flood_retry(lambda: message.answer_sticker(file_id, **extra))
        return
    if file_type == "animation":
        await _with_flood_retry(lambda: message.answer_animation(file_id, caption=cap, **extra))
        return
    method = {"video": "answer_video", "audio": "answer_audio", "voice": "answer_voice", "photo": "answer_photo"}.get(file_type, "answer_document")
    await _with_flood_retry(lambda: getattr(message, method)(file_id, caption=cap, **extra))


def human_size(n: int) -> str:
    x = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if x < 1024 or unit == "GB":
            return f"{x:.1f} {unit}" if unit != "B" else f"{int(x)} B"
        x /= 1024
    return f"{n} B"

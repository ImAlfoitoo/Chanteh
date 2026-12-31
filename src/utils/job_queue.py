"""One cancellable Telegram card per request, with optional FIFO admission."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar, copy_context
import html
import logging
import os
from pathlib import Path
import secrets
import subprocess
import threading
from typing import TYPE_CHECKING, AsyncIterator, Awaitable, Callable, TypeVar

from core import config
from database import db
from utils.proc import CommandError, _nice_child, kill_proc_tree
from utils.queue_manager import (
    PreviewModeIdle, QueueManager, QueueProgress, get_manager, reset_active_status_context, set_active_status_context,
)

if TYPE_CHECKING:
    from aiogram.types import CallbackQuery, Message

log = logging.getLogger("chanteh.jobs")
T = TypeVar("T")
MAX_CONCURRENT_JOBS = config.settings.max_concurrent_jobs
MAX_SUBPROCESS_SECONDS = 600
EDIT_INTERVAL = 1.5
_STATUS_TIMEOUT = 2.0
_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_STAGES = ("۱/۳ دریافت", "۲/۳ پردازش", "۳/۳ ارسال")
_STAGE_BARS = ("▰▱▱", "▰▰▱", "▰▰▰")
_NOTICES = ("درخواست شما دریافت شد.", "در حال پردازش درخواست شما…", "آماده‌سازی و ارسال نتیجه…")
_current: ContextVar[Job | None] = ContextVar("heavy_job", default=None)


def in_job() -> bool:
    return _current.get() is not None


def checkpoint() -> None:
    """Also usable inside CPU loops, since asyncio.to_thread copies the context."""
    job = _current.get()
    if job and job.cancelled.is_set():
        raise asyncio.CancelledError


async def run_blocking(func: Callable[..., T], *args, **kwargs) -> T:
    """Do not release a slot or remove a workdir while a thread can still write to it."""
    checkpoint()
    worker = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        job = _current.get()
        if job and job.task is asyncio.current_task():
            job.cancelled.set()
        await asyncio.gather(worker, return_exceptions=True)
        raise


async def run_cmd(args: list[str], timeout: float = MAX_SUBPROCESS_SECONDS, cwd: str | Path | None = None,
                  *, on_line: Callable[[str], None] | None = None) -> tuple[int, str, str]:
    """Bound CLI runtime and reap the entire tree on timeout or cancellation."""
    if config.settings.ui_preview_mode:
        raise PreviewModeIdle("ui_preview_mode_active")
    checkpoint()
    priority = ({"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS} if os.name == "nt"
                else {"start_new_session": True, "preexec_fn": _nice_child})
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *map(str, args), cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **priority,
    ))

    async def read_lines() -> None:
        async for line in proc.stdout:
            if on_line:
                on_line(line.decode(errors="replace").strip())

    async def communicate() -> tuple[bytes, bytes]:
        if not on_line:
            return await proc.communicate()
        _, err, _ = await asyncio.gather(read_lines(), proc.stderr.read(), proc.wait())
        return b"", err

    io = None
    try:
        proc = await asyncio.shield(spawn)
        io = asyncio.create_task(communicate())
        async with asyncio.timeout(min(timeout, MAX_SUBPROCESS_SECONDS)):
            out, err = await asyncio.shield(io)
    except BaseException as exc:
        # Cancellation may arrive between OS process creation and receiving the handle.
        proc = await spawn
        if proc.returncode is None:
            await asyncio.to_thread(kill_proc_tree, proc.pid)
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        if io is not None:
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.gather(io, return_exceptions=True)), timeout=5)
            except (TimeoutError, OSError, asyncio.CancelledError):
                pass
            try:
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5)
            except (TimeoutError, OSError, asyncio.CancelledError):
                pass
        else:
            try:
                await asyncio.wait_for(asyncio.shield(proc.communicate()), timeout=5)
            except (TimeoutError, OSError, asyncio.CancelledError):
                pass
        if isinstance(exc, TimeoutError):
            raise CommandError(args, -1, "timeout") from exc
        raise
    stdout, stderr = out.decode(errors="replace"), err.decode(errors="replace")
    if proc.returncode:
        raise CommandError(args, proc.returncode, stderr or stdout)
    return 0, stdout, stderr


class Job(QueueProgress):
    def __init__(self, message: Message, user_id: int | str, title: str, workdir: Path | None = None,
                 *, status_msg: Message | None = None):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        self.message, self.user_id = message, user_id
        self.title = html.escape(html.unescape(title), quote=False)
        self.token = secrets.token_urlsafe(9)
        self.cancelled = threading.Event()
        self._user_cancelled = False
        self._closed = False
        self.task: asyncio.Task | None = None
        self._workdir = workdir
        self._loop = asyncio.get_running_loop()
        # FIFO notifications may run in another user's context (group/topic ownership).
        self._context = copy_context()
        self._status = status_msg
        self._started = status_msg is not None
        self._text = ""
        self._stage_text = ""
        self._last_detail = -float("inf")
        self._pending: deque[str] = deque()
        self._publisher: asyncio.Task | None = None
        self._stage = 0
        self.waited = False
        self.after_release: Callable[[], Awaitable] | None = None
        self._buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ لغو", callback_data=f"job:cancel:{self.token}", style=None),
        ]])

    @property
    def workdir(self) -> Path:
        from utils.tg_files import new_workdir

        if self._workdir is None:
            self._workdir = new_workdir(self.user_id)
        return self._workdir

    def retain_workdir(self) -> None:
        """Transfer a completed input/album to the FSM for a later user choice."""
        self._workdir = None

    @property
    def delete(self):
        """Keep the original Message.delete available to legacy job_workdir callers."""
        return self._status.delete

    async def queued(self, position: int) -> None:
        from utils.bot_ui import glass_box

        self.waited = True
        number = str(position).translate(_DIGITS)
        step = max(1, self._stage)
        self._update(glass_box([f"<b>{_STAGES[step - 1]}</b> · {self.title}",
                                f"⏳ در صف پردازش — نفر {number}"]), waiting=True)

    async def admitted(self) -> None:
        """A run_limited pipeline may be admitted several times on one card."""
        if self._stage < 2:
            await self.advance(2)
        elif self._stage_text != self._text:
            self._update(self._stage_text)
            await self._flush()

    def stage(self, number: int, detail: str = "") -> None:
        """Non-blocking transition for synchronous service callbacks on the event loop."""
        from utils.bot_ui import step_card

        if self._closed or number < self._stage or not 1 <= number <= len(_STAGES):
            return
        checkpoint()
        if number == self._stage:
            if not detail or self._loop.time() - self._last_detail < EDIT_INTERVAL:
                return
        self._last_detail = self._loop.time() if detail else -float("inf")
        self._stage = number
        lines = [f"<b>{_STAGES[number - 1]}</b>  {_STAGE_BARS[number - 1]}", _NOTICES[number - 1]]
        if detail:
            lines.append(detail)
        self._update(step_card("⏳", self.title, lines))

    async def advance(self, number: int, detail: str = "") -> None:
        """Order the stage edit before the operation, especially before actual delivery."""
        self.stage(number, detail)
        await self._flush()
        checkpoint()

    async def edit_text(self, text: str, *, parse_mode: str | None = None, **kwargs) -> None:
        """Legacy byte/detail updates retain the glass step and its cancel button."""
        if (self._closed or self.cancelled.is_set() or self._stage not in (1, 2)
                or self._text != self._stage_text):
            return
        await self.advance(self._stage, text if parse_mode == "HTML" else html.escape(text))

    def download_progress(self, done: int, total: int) -> None:
        """Accept byte updates from a download worker without editing Telegram off-loop."""
        if not self._closed and self._stage == 1 and not self.cancelled.is_set():
            self._loop.call_soon_threadsafe(self._download_detail, done, total)

    def _download_detail(self, done: int, total: int) -> None:
        from utils.tg_files import human_size

        if self._stage == 1 and not self.cancelled.is_set() and self._stage_text == self._text:
            detail = human_size(done)
            if total > 0:
                detail += f" از {human_size(total)} ({min(99, done * 100 // total)}٪)"
            self.stage(1, detail)

    def _update(self, text: str, *, waiting: bool = False) -> None:
        if self._closed or self.cancelled.is_set() or self._text == text:
            return
        if not waiting:
            self._stage_text = text
        self._text = text
        self._pending.append(text)
        if self._publisher is None or self._publisher.done():
            self._publisher = asyncio.create_task(self._publish(), context=self._context.copy())

    async def _flush(self) -> None:
        if self._publisher:
            # Even if the request is cancelled, obtain the in-flight Message so close can delete it.
            await asyncio.shield(self._publisher)

    async def _publish(self) -> None:
        # Stage boundaries are never throttled or overwritten by a faster stage.
        while self._pending:
            text = self._pending.popleft()
            try:
                async with asyncio.timeout(_STATUS_TIMEOUT):
                    if not self._started:
                        self._started = True
                        self._status = await self.message.answer(text, reply_markup=self._buttons, parse_mode="HTML")
                    elif self._status is not None:
                        await self._status.edit_text(text, reply_markup=self._buttons, parse_mode="HTML")
            except Exception:
                log.debug("Could not publish job status")

    async def close(self) -> None:
        from utils.bot_ui import glass_box, safe_edit_text
        from utils.tg_files import cleanup

        if self._closed:
            return
        self._closed = True
        self._stage = 0
        cleanup(self._workdir)
        if self.cancelled.is_set():
            self._pending.clear()
        await self._flush()
        if self._status is None:
            return
        if self._user_cancelled:
            await safe_edit_text(self._status, glass_box(["❌ درخواست شما لغو شد."]),
                                 reply_markup=None, parse_mode="HTML")
        try:
            await self.delete()
        except Exception:
            # A worker may have reported its own error or asked for confirmation.
            # A normal return is never proof that Telegram delivered the result.
            if not self._user_cancelled:
                await safe_edit_text(self._status, glass_box(["این درخواست دیگر فعال نیست."]),
                                     reply_markup=None, parse_mode="HTML")


class JobQueue:
    def __init__(self, limit: int = MAX_CONCURRENT_JOBS, *, fifo: QueueManager | None = None):
        self.limit = max(1, limit)
        # Reuse Chanteh's FIFO tickets, rate caps and live health counters.
        self.fifo = fifo or QueueManager(self.limit)
        self.fifo.limit = self.limit
        self._slots = asyncio.Semaphore(self.limit)
        self._users: dict[int, Job] = {}
        self._cards: dict[str, Job] = {}

    def cancel(self, user_id: int, token: str) -> bool:
        job = self._cards.get(token) or self._users.get(user_id)
        if (not job or job.user_id != user_id or job.token != token or not job.task
                or job.task.done() or job.task.cancelling() or job.cancelled.is_set()):
            return False
        job._user_cancelled = True
        job.cancelled.set()
        job.task.cancel()
        return True

    def cancel_active(self, user_id: int, chat_id: int, thread_id: int | None) -> int:
        """Cancel the sender's jobs in this conversation only, including FIFO waiters."""
        return sum(self.cancel(user_id, job.token) for job in (*self._users.values(), *self._cards.values())
                   if job.user_id == user_id and getattr(getattr(job.message, 'chat', None), 'id', None) == chat_id
                   and getattr(job.message, 'message_thread_id', None) == thread_id)

    async def run(self, message: Message, user_id: int, title: str, worker: Callable[..., Awaitable[T]],
                  *args, stage: int = 1, workdir: Path | None = None,
                  cache_key: str = "", caption: str | None = None, legacy_key: str = "",
                  job_class: type[Job] = Job,
                  on_cache_hit: Callable[[str, str], Awaitable[None]] | None = None) -> T | None:
        from utils.bot_ui import glass_box
        from utils.tg_files import cleanup

        # Reserve synchronously before the first await, including the wait in FIFO.
        if user_id in self._users:
            if workdir and workdir != self._users[user_id]._workdir:
                cleanup(workdir)
            await message.answer(glass_box([
                "⏳ یک درخواست شما در صف یا در حال انجام است.",
                "لطفاً تا پایان آن صبر کنید یا با دکمهٔ «❌ لغو» متوقفش کنید.",
            ]), parse_mode="HTML")
            return None
        job = job_class(message, user_id, title, workdir)
        self._users[user_id] = job

        async def execute() -> T | None:
            async with self._slots:
                if job.waited and cache_key and await _send_hit(message, cache_key, caption, legacy_key, on_cache_hit):
                    return None
                if stage == 2 and not job.waited:
                    job.stage(1)
                await job.advance(stage)
                return await worker(job, *args)

        async def dispatch() -> T | None:
            if config.settings.ui_preview_mode:
                raise PreviewModeIdle("ui_preview_mode_active")
            if cache_key and await _send_hit(message, cache_key, caption, legacy_key, on_cache_hit):
                return None
            ctx = _current.set(job)
            try:
                result = await self.fifo.run(execute, user_id=user_id, on_queued=job.queued)
                # A handoff may acquire its own FIFO ticket (e.g. Music Finder).
                if job.after_release:
                    status_ctx = set_active_status_context(job, "")
                    try:
                        await job.after_release()
                    finally:
                        reset_active_status_context(status_ctx)
                return result
            finally:
                _current.reset(ctx)

        try:
            job.task = asyncio.create_task(dispatch())
            return await job.task
        except asyncio.CancelledError:
            if not job._user_cancelled or asyncio.current_task().cancelling():
                raise
            return None
        finally:
            self._users.pop(user_id, None)
            await job.close()


_queue: JobQueue | None = None


def get_queue() -> JobQueue:
    global _queue
    manager = get_manager()
    if _queue is None or _queue.fifo is not manager:
        _queue = JobQueue(fifo=manager)
    return _queue


async def run_job(*args, **kwargs):
    return await get_queue().run(*args, **kwargs)


@asynccontextmanager
async def progress(message: Message, uid: int | str, title: str, *,
                   status_msg: Message | None = None) -> AsyncIterator[Job]:
    """Own one cancellable status through delivery, without taking an extra FIFO slot.

    Step 1 starts on entry. run_limited advances to 2 on admission, or use
    ``await status.advance(2)`` before standalone processing. Call
    ``await status.advance(3)`` before sending and await delivery inside the block.
    A user cancel exits the outer block. Other exceptions propagate after cleanup.
    Pass status_msg to adopt an already-sent status instead of posting a new one.
    """
    active = _current.get()
    if active and not active._closed and active.user_id == uid:
        # A nested delivery (e.g. Music Finder) shares its caller's lifecycle.
        yield active
        return

    queue = get_queue()
    job = Job(message, uid, title, status_msg=status_msg)
    task = job.task = asyncio.current_task()
    ctx = _current.set(job)
    status_ctx = set_active_status_context(job, "")
    try:
        await job.advance(1)
        queue._cards[job.token] = job
        try:
            yield job
        except asyncio.CancelledError:
            if not job._user_cancelled or task.cancelling() > 1:
                raise
        finally:
            queue._cards.pop(job.token, None)
            if job._user_cancelled:
                # We cancelled the handler task itself, not a separate dispatch task.
                task.uncancel()
    finally:
        reset_active_status_context(status_ctx)
        _current.reset(ctx)
        await job.close()


async def cancel_job(call: CallbackQuery) -> None:
    accepted = get_queue().cancel(call.from_user.id, call.data.split(":", 2)[-1])
    await call.answer("در حال لغو درخواست…" if accepted else "این درخواست فعال نیست یا متعلق به شما نیست.")


async def send_path(message: Message, path: Path, **kwargs) -> tuple[str, str]:
    """Keep oversized parts inside the job even if cancelled before delivery begins."""
    from utils import tg_files

    checkpoint()
    if not in_job() or path.stat().st_size <= tg_files.UPLOAD_LIMIT:
        return await tg_files.send_path(message, path, **kwargs)
    name = kwargs.get("display_name") or path.name
    await deliver_files(message, [path], title=name, display_name=name, caption=kwargs.get("caption"))
    return "", "document"  # No individual part represents the original file.


async def deliver_files(message: Message, files: list[Path], *, title: str, kind_fn=None,
                        caption_fn=None, display_name: str = "", caption: str | None = None) -> None:
    from utils import limit_bypass, tg_files
    from utils.bot_ui import step_card

    job = _current.get()
    prepared = []
    parts = {}
    for path in files:
        size = path.stat().st_size
        if size <= tg_files.UPLOAD_LIMIT:
            prepared.append(path)
            continue
        if size > limit_bypass.get_max_bypass_bytes():
            raise tg_files.FileTooBig(size)
        name = Path(display_name or path.name).name
        # The shared splitter writes in a thread. Join it before closing the job,
        # including cancellation before the first part has a delivery session.
        chunks = await run_blocking(limit_bypass.split_file_to_chunks, path,
                                    job.workdir / f"parts_{len(prepared)}", display_name=name)
        await message.answer(step_card("📦", "ارسال فایل در چند بخش", [
            f"<code>{html.escape(name)}</code> ({tg_files.human_size(size)}) — {len(chunks)} بخش",
            "همهٔ بخش‌ها را به‌ترتیب ذخیره کنید و با ابزار «آرشیو» چنته یا 7-Zip به هم وصل کنید.",
        ]), parse_mode="HTML")
        for i, chunk in enumerate(chunks, 1):
            label = f"📦 بخش {i} از {len(chunks)} — {html.escape(name)}"
            parts[chunk] = f"{label}\n{caption}" if caption and i == 1 else label
        prepared.extend(chunks)

    def part_caption(path, index, total):
        if path in parts:
            return parts[path]
        return caption_fn(path, index, total) if caption_fn else f"📁 فایل {index} از {total}: {html.escape(path.name)}"

    sent = await limit_bypass.deliver_files_sequenced(
        message, prepared, title=title, delete_after_send=True,
        kind_fn=lambda p: "document" if p in parts or not kind_fn else kind_fn(p),
        caption_fn=part_caption,
    )
    if sent < len(prepared):
        raise limit_bypass.DeliveryCancelled("delivery_cancelled")


async def _send_hit(message: Message, key: str, caption: str | None, legacy_key: str = "",
                    on_cache_hit: Callable[[str, str], Awaitable[None]] | None = None) -> bool:
    from utils.tg_files import send_cached

    try:
        cached = await db.get_cached_file(key)
        if not cached and legacy_key:
            key = legacy_key
            cached = await db.get_cached_file(key)
    except Exception:
        log.warning("File cache read failed", exc_info=True)
        return False
    if not cached:
        return False
    try:
        await send_cached(message, *cached, caption=caption)
    except Exception as exc:
        if not any(s in str(exc).lower() for s in ("wrong file", "file_id_invalid", "file reference", "file_reference", "invalid file")):
            raise
        await db.cache_delete(key)
        return False
    if on_cache_hit:
        await on_cache_hit(*cached)
    return True


async def cache_sent(key: str, file_id: str, kind: str, *, packed: bool = False) -> None:
    """Only a successful single-file upload has a reusable Telegram ID."""
    checkpoint()
    if not file_id:
        return
    try:
        await db.cache_put(key, f"{file_id}|{kind}" if packed else file_id, kind)
    except Exception:
        log.warning("File cache write failed", exc_info=True)

"""One FIFO ticket and one cancellable Telegram card per heavy request."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar, copy_context
import html
import logging
import os
from pathlib import Path
import secrets
import subprocess
import threading
from typing import TYPE_CHECKING, Awaitable, Callable, TypeVar

from core import config
from database import db
from utils.proc import CommandError, _nice_child, kill_proc_tree
from utils.queue_manager import PreviewModeIdle, QueueManager, get_manager

if TYPE_CHECKING:
    from aiogram.types import CallbackQuery, Message

log = logging.getLogger("chanteh.jobs")
T = TypeVar("T")
try:
    MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS") or 3))
except ValueError:
    MAX_CONCURRENT_JOBS = 3
MAX_SUBPROCESS_SECONDS = 600
EDIT_INTERVAL = 1.5
_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_STAGES = ("۱/۳ دریافت", "۲/۳ پردازش", "۳/۳ ارسال")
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
        if job:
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
                else {"preexec_fn": _nice_child})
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
            await asyncio.gather(io, return_exceptions=True)
            await proc.wait()
        else:
            await proc.communicate()
        if isinstance(exc, TimeoutError):
            raise CommandError(args, -1, "timeout") from exc
        raise
    stdout, stderr = out.decode(errors="replace"), err.decode(errors="replace")
    if proc.returncode:
        raise CommandError(args, proc.returncode, stderr or stdout)
    return 0, stdout, stderr


class Job:
    def __init__(self, message: Message, user_id: int, title: str, workdir: Path | None = None):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        self.message, self.user_id, self.title = message, user_id, title
        self.token = secrets.token_urlsafe(9)
        self.cancelled = threading.Event()
        self.task: asyncio.Task | None = None
        self._workdir = workdir
        self._loop = asyncio.get_running_loop()
        # FIFO notifications may run in another user's context (group/topic ownership).
        self._context = copy_context()
        self._status = None
        self._text = ""
        self._last_edit = 0.0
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

    async def queued(self, position: int) -> None:
        from utils.bot_ui import glass_box

        self.waited = True
        number = str(position).translate(_DIGITS)
        self._update(glass_box([f"⏳ در صف پردازش — نفر {number}", self.title]))

    def stage(self, number: int, detail: str = "") -> None:
        from utils.bot_ui import step_card

        checkpoint()
        self._stage = number
        steps = " ← ".join(f"<b>{s}</b>" if i == number else s for i, s in enumerate(_STAGES, 1))
        self._update(step_card("⏳", self.title, [steps, detail] if detail else [steps]))

    def download_progress(self, done: int, total: int) -> None:
        """Accept byte updates from a download worker without editing Telegram off-loop."""
        if not self.cancelled.is_set():
            self._loop.call_soon_threadsafe(self._download_detail, done, total)

    def _download_detail(self, done: int, total: int) -> None:
        from utils.tg_files import human_size

        if self._stage == 1 and not self.cancelled.is_set():
            detail = human_size(done)
            if total > 0:
                detail += f" از {human_size(total)} ({min(100, done * 100 // total)}٪)"
            self.stage(1, detail)

    def _update(self, text: str) -> None:
        if self._text == text:
            return
        self._text = text
        if self._publisher is None or self._publisher.done():
            self._publisher = asyncio.create_task(self._publish(), context=self._context.copy())

    async def _publish(self) -> None:
        from utils.bot_ui import safe_edit_text

        # Coalesce rapid position/byte changes. Never delay the work to show a frame.
        sent = ""
        while self._text != sent:
            delay = self._last_edit + EDIT_INTERVAL - self._loop.time() if self._last_edit else 0
            if delay > 0:
                await asyncio.sleep(delay)
            sent = self._text
            try:
                if self._status is None:
                    self._status = await self.message.answer(sent, reply_markup=self._buttons, parse_mode="HTML")
                else:
                    await safe_edit_text(self._status, sent, reply_markup=self._buttons, parse_mode="HTML")
            except Exception:
                log.debug("Could not publish job status", exc_info=True)
            self._last_edit = self._loop.time()

    async def close(self) -> None:
        from utils.bot_ui import glass_box, safe_delete, safe_edit_text
        from utils.tg_files import cleanup

        self._stage = 0
        cleanup(self._workdir)
        if self._publisher:
            self._publisher.cancel()
            await asyncio.gather(self._publisher, return_exceptions=True)
        if self.cancelled.is_set() and self._status:
            await safe_edit_text(self._status, glass_box(["❌ درخواست شما لغو شد."]),
                                 reply_markup=None, parse_mode="HTML")
        else:
            await safe_delete(self._status)


class JobQueue:
    def __init__(self, limit: int = MAX_CONCURRENT_JOBS, *, fifo: QueueManager | None = None):
        self.limit = max(1, limit)
        # Reuse Chanteh's FIFO tickets, rate caps and live health counters.
        self.fifo = fifo or QueueManager(self.limit)
        self.fifo.limit = self.limit
        self._slots = asyncio.Semaphore(self.limit)
        self._users: dict[int, Job] = {}

    def cancel(self, user_id: int, token: str) -> bool:
        job = self._users.get(user_id)
        if not job or job.token != token or not job.task or job.task.done() or job.cancelled.is_set():
            return False
        job.cancelled.set()
        job.task.cancel()
        return True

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
                job.stage(stage)
                if job._status is None and job._publisher is not None:
                    await asyncio.wait({job._publisher}, timeout=2)
                checkpoint()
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
                    await job.after_release()
                return result
            finally:
                _current.reset(ctx)

        try:
            job.task = asyncio.create_task(dispatch())
            return await job.task
        except asyncio.CancelledError:
            if not job.cancelled.is_set() or asyncio.current_task().cancelling():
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

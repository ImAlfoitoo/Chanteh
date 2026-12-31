"""CPU-safe concurrency limiter with per-user fair queueing, anti-spam cap, and live queue-position feedback."""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
import time
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_ACTIVE_STATUS_CTX: ContextVar[tuple[object, str] | None] = ContextVar("chanteh_active_status_ctx", default=None)


def _to_fa_int(value: int) -> str:
    return str(max(1, int(value))).translate(_FA_DIGITS)


def format_queue_position_text(position: int) -> str:
    """Return beginner-friendly Persian queue badge, e.g. `در صف پردازش هستید — نفر ۲`."""
    return f"در صف پردازش هستید — نفر {_to_fa_int(position)}"


def format_queue_card_html(position: int) -> str:
    """Build a BiDi-safe glass card informing a waiting user of their live queue position."""
    headline = format_queue_position_text(position)
    return (
        f"⏳  <b>{headline}</b>\n\n"
        "<blockquote>"
        "◈ هم‌اکنون سرور مشغول پردازش درخواست‌های قبلی است و فایل شما در نوبت قرار گرفت.\n"
        "◉ نیازی به ارسال دوباره نیست؛ به‌محض رسیدن نوبت، کار شما خودکار شروع می‌شود."
        "</blockquote>"
    )


def set_active_status_context(status_msg: object, original_wait_html: str):
    """Bind the active Telegram status message in a ContextVar so `run_limited` updates queue position automatically."""
    return _ACTIVE_STATUS_CTX.set((status_msg, original_wait_html))


def reset_active_status_context(token) -> None:
    try:
        _ACTIVE_STATUS_CTX.reset(token)
    except Exception:
        pass


class QueueProgress(ABC):
    """A single request can wait for the FIFO more than once on the same card."""

    @abstractmethod
    async def queued(self, position: int) -> None: ...

    @abstractmethod
    async def admitted(self) -> None: ...


class UserQueueFullError(RuntimeError):
    """Raised when one user tries to stack too many concurrent heavy jobs or exceeds the per-minute burst cap."""

    def __init__(self, reason: str = "queue_full", *, max_pending: int = 3) -> None:
        super().__init__(reason)
        self.reason = reason
        self.max_pending = max_pending


async def _safe_edit_status(msg: object | None, html_text: str) -> None:
    if msg is None or not html_text:
        return
    edit_fn = getattr(msg, "edit_text", None)
    if not callable(edit_fn):
        return
    try:
        await edit_fn(html_text, parse_mode="HTML")
    except Exception:
        pass


@dataclass(eq=False)
class _Ticket:
    number: int
    user_id: int | str | None
    ready: asyncio.Future
    status: object | None
    resume_html: str
    on_queued: Callable[[int], Awaitable[None]] | None
    position: int = 0
    admitted: bool = False


class QueueManager:
    def __init__(
        self,
        limit: int = 2,
        *,
        max_per_user_pending: int = 3,
        max_per_user_per_minute: int = 12,
        max_waiting: int = 200,
    ) -> None:
        self.limit = max(1, int(limit))
        self.max_waiting = max(1, int(max_waiting))
        self.max_per_user_pending = max(1, int(max_per_user_pending))
        self.max_per_user_per_minute = max(2, int(max_per_user_per_minute))
        self._active_users: set[int | str] = set()
        self._user_pending: dict[int | str, int] = {}
        self._user_recent_ts: dict[int | str, deque[float]] = {}
        self._rate_charged: dict[tuple[int | str, int], float] = {}
        self._wait_tickets: list[int] = []
        self._tickets: list[_Ticket] = []
        self._notice_task: asyncio.Task | None = None
        self._notices_dirty = False
        self._ticket_seq = 0
        self.active_jobs = 0
        self.waiting_jobs = 0

    def _check_and_reserve_user_slot(self, user_id: int | str, request_key: int | None = None) -> None:
        pending = self._user_pending.get(user_id, 0)
        if pending >= self.max_per_user_pending:
            raise UserQueueFullError("per_user_pending_exceeded", max_pending=self.max_per_user_pending)

        now = time.monotonic()
        dq = self._user_recent_ts.get(user_id)
        if dq is None:
            if len(self._user_recent_ts) > 3000:
                self._user_recent_ts = {
                    key: stamps for key, stamps in self._user_recent_ts.items()
                    if stamps and now - stamps[-1] < 60.0
                }
            dq = deque()
            self._user_recent_ts[user_id] = dq
        while dq and (now - dq[0]) > 60.0:
            dq.popleft()
        key = (user_id, request_key) if request_key is not None else None
        # Download -> recognition -> cover -> export is one user request, not four spam attempts.
        already_charged = key is not None and now - self._rate_charged.get(key, -1000) < 60.0
        if not already_charged:
            if len(dq) >= self.max_per_user_per_minute:
                raise UserQueueFullError("per_user_rate_exceeded", max_pending=self.max_per_user_pending)
            dq.append(now)
            if key is not None:
                self._rate_charged[key] = now
                if len(self._rate_charged) > 5000:
                    self._rate_charged = {k: stamp for k, stamp in self._rate_charged.items() if now-stamp < 60.0}
        self._user_pending[user_id] = pending + 1

    def _release_user_slot(self, user_id: int | str) -> None:
        rem = self._user_pending.get(user_id, 0) - 1
        if rem <= 0:
            self._user_pending.pop(user_id, None)
        else:
            self._user_pending[user_id] = rem

    def queue_position(self, ticket_id: int) -> int:
        """Return 1-based FIFO queue position for `ticket_id` (or `0` if no longer waiting)."""
        try:
            return self._wait_tickets.index(ticket_id) + 1
        except ValueError:
            return 0

    async def run(
        self,
        func: Callable[..., Awaitable[T]],
        *args,
        user_id: int | str | None = None,
        status_msg: object | None = None,
        on_queued: Callable[[int], Awaitable[None]] | None = None,
        **kwargs,
    ) -> T:
        if len(self._tickets) >= self.max_waiting:
            raise UserQueueFullError("global_queue_full")
        ctx_pair = _ACTIVE_STATUS_CTX.get()
        effective_status = status_msg if status_msg is not None else (ctx_pair[0] if ctx_pair else None)
        if user_id is not None:
            self._check_and_reserve_user_slot(user_id, id(effective_status) if effective_status is not None else None)
        self._ticket_seq += 1
        ticket = _Ticket(
            self._ticket_seq, user_id, asyncio.get_running_loop().create_future(),
            effective_status,
            ctx_pair[1] if ctx_pair else "", on_queued,
        )
        self._tickets.append(ticket)
        self._dispatch()
        try:
            self._request_notices()
            await ticket.ready
            if isinstance(ticket.status, QueueProgress):
                # The card serializes its own queue edits with stage transitions.
                await ticket.status.admitted()
                if func is asyncio.to_thread:
                    from utils.job_queue import run_blocking

                    return await run_blocking(*args, **kwargs)
            elif ticket.position and ticket.status is not None:
                # Finish any in-flight queue edit before the "started" message.
                if self._notice_task is not None:
                    await asyncio.shield(self._notice_task)
                await _safe_edit_status(ticket.status, ticket.resume_html or (
                    "⚙️ <b>نوبت شما رسید — در حال پردازش…</b>\n"
                    "<blockquote>فایل شما در حال آماده‌شدن است؛ نیازی به ارسال دوباره نیست.</blockquote>"
                ))
            return await func(*args, **kwargs)
        finally:
            if ticket.admitted:
                self.active_jobs -= 1
                if user_id is not None:
                    self._active_users.discard(user_id)
            elif ticket in self._tickets:
                self._tickets.remove(ticket)
            if user_id is not None:
                self._release_user_slot(user_id)
            self._dispatch()
            self._request_notices()

    def _dispatch(self) -> None:
        """Oldest eligible ticket first; a user's extra jobs never occupy another worker."""
        while self.active_jobs < self.limit:
            ticket = next((t for t in self._tickets if not t.ready.cancelled()
                           and (t.user_id is None or t.user_id not in self._active_users)), None)
            if ticket is None:
                break
            self._tickets.remove(ticket)
            ticket.admitted = True
            self.active_jobs += 1
            if ticket.user_id is not None:
                self._active_users.add(ticket.user_id)
            ticket.ready.set_result(None)
        self.waiting_jobs = len(self._tickets)
        self._wait_tickets = [t.number for t in self._tickets]

    def _request_notices(self) -> None:
        self._notices_dirty = True
        if self._notice_task is None or self._notice_task.done():
            self._notice_task = asyncio.create_task(self._notify_positions())

    async def _notify_positions(self) -> None:
        # Coalesce position changes. Telegram calls cannot hold up admission or worker release.
        while self._notices_dirty:
            self._notices_dirty = False
            changes = [(pos, ticket) for pos, ticket in enumerate(list(self._tickets), 1)
                       if pos != ticket.position]

            async def notify(position: int, ticket: _Ticket) -> None:
                if ticket.admitted or ticket.ready.cancelled():
                    return
                ticket.position = position
                try:
                    async with asyncio.timeout(1.0):
                        if ticket.on_queued is not None:
                            await ticket.on_queued(position)
                        if isinstance(ticket.status, QueueProgress):
                            if not ticket.admitted and not ticket.ready.cancelled():
                                await ticket.status.queued(position)
                        else:
                            await _safe_edit_status(ticket.status, format_queue_card_html(position))
                except Exception:
                    pass

            await asyncio.gather(*(notify(pos, ticket) for pos, ticket in changes))


_manager: QueueManager | None = None


def get_manager() -> QueueManager:
    global _manager
    if _manager is None:
        from core.config import settings

        _manager = QueueManager(settings.max_concurrent_jobs)
    return _manager


class PreviewModeIdle(BaseException):
    """Raised when UI_PREVIEW_MODE=1 is active so local PC stays free of heavy background inference."""


async def run_limited(
    func: Callable[..., Awaitable[T]],
    *args,
    user_id: int | str | None = None,
    status_msg: object | None = None,
    on_queued: Callable[[int], Awaitable[None]] | None = None,
    **kwargs,
) -> T:
    from core.config import settings

    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    return await get_manager().run(
        func,
        *args,
        user_id=user_id,
        status_msg=status_msg,
        on_queued=on_queued,
        **kwargs,
    )

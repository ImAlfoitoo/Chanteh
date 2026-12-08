"""CPU-safe concurrency limiter with optional per-user fair queueing for heavy jobs."""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")


class QueueManager:
    def __init__(self, limit: int = 2) -> None:
        self._sem = asyncio.Semaphore(max(1, limit))
        self.limit = max(1, limit)
        self._user_locks: dict[int | str, asyncio.Lock] = {}
        self.active_jobs = 0
        self.waiting_jobs = 0

    def _get_user_lock(self, user_id: int | str) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            if len(self._user_locks) > 2000:
                # Prune idle locks only
                self._user_locks = {k: v for k, v in self._user_locks.items() if v.locked()}
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    async def run(self, func: Callable[..., Awaitable[T]], *args, user_id: int | str | None = None, **kwargs) -> T:
        if user_id is not None:
            ulock = self._get_user_lock(user_id)
            async with ulock:
                return await self._run_global(func, *args, **kwargs)
        return await self._run_global(func, *args, **kwargs)

    async def _run_global(self, func: Callable[..., Awaitable[T]], *args, **kwargs) -> T:
        self.waiting_jobs += 1
        acquired = False
        try:
            async with self._sem:
                self.waiting_jobs -= 1
                acquired = True
                self.active_jobs += 1
                try:
                    return await func(*args, **kwargs)
                finally:
                    self.active_jobs -= 1
        except BaseException:
            if not acquired:
                self.waiting_jobs = max(0, self.waiting_jobs - 1)
            raise


_manager: QueueManager | None = None


def get_manager() -> QueueManager:
    global _manager
    if _manager is None:
        from core.config import settings
        _manager = QueueManager(settings.max_concurrent_jobs)
    return _manager


class PreviewModeIdle(BaseException):
    """Raised when UI_PREVIEW_MODE=1 is active so local PC stays free of heavy background inference."""


async def run_limited(func: Callable[..., Awaitable[T]], *args, user_id: int | str | None = None, **kwargs) -> T:
    from core.config import settings

    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    return await get_manager().run(func, *args, user_id=user_id, **kwargs)

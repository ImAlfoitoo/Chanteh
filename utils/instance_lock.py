"""Cross-platform single-instance lock preventing duplicate Telegram polling (409 Conflict)."""
from __future__ import annotations

import os
from pathlib import Path

from filelock import FileLock, Timeout

from core.config import LOG_DIR


class DuplicateInstanceError(RuntimeError):
    """Raised when another Chanteh polling instance is already active."""


class InstanceLock:
    """Process-level lock backed by filelock + PID inspection (Windows & Linux)."""

    def __init__(self, lock_path: Path | str | None = None) -> None:
        self.lock_path = Path(lock_path) if lock_path else (LOG_DIR / "chanteh.lock")
        self.pid_path = self.lock_path.with_suffix(".pid")
        self._lock = FileLock(str(self.lock_path))
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._lock.acquire(timeout=0)
        except Timeout as exc:
            other_pid = self.read_pid()
            raise DuplicateInstanceError(
                f"Another Chanteh instance is already running (pid={other_pid or 'unknown'})."
            ) from exc
        self._acquired = True
        try:
            self.pid_path.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass

    def read_pid(self) -> int | None:
        try:
            txt = self.pid_path.read_text(encoding="utf-8").strip()
            return int(txt) if txt.isdigit() else None
        except OSError:
            return None

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        try:
            if self.pid_path.exists():
                cur = self.read_pid()
                if cur in (None, os.getpid()):
                    self.pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            self._lock.release()
        except Exception:
            pass
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, *args) -> None:
        self.release()

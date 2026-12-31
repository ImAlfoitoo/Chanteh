"""Shared bounded thread-safe TTL caches and user-scoped callback token stores (8 GB VPS RAM-safe)."""
from __future__ import annotations

import secrets
import threading
import time
from typing import Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


class TTLCache(Generic[K, V]):
    """Lightweight monotonic TTL cache with bounded capacity and automatic stale eviction."""

    def __init__(self, ttl_seconds: float, max_size: int = 512) -> None:
        self.ttl_seconds = max(0.01, float(ttl_seconds))
        self.max_size = max(8, int(max_size))
        self._data: dict[K, tuple[float, V]] = {}
        self._lock = threading.Lock()

    def get(self, key: K, *, ttl: float | None = None) -> V | None:
        limit = self.ttl_seconds if ttl is None else max(0.0, float(ttl))
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            ts, val = entry
            if (now - ts) > limit:
                self._data.pop(key, None)
                return None
            return val

    def set(self, key: K, value: V) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._data) >= self.max_size and key not in self._data:
                self._prune_unlocked(now)
                if len(self._data) >= self.max_size:
                    # Evict oldest entry so memory stays strictly bounded
                    oldest = min(self._data.items(), key=lambda kv: kv[1][0])[0]
                    self._data.pop(oldest, None)
            self._data[key] = (now, value)

    def pop(self, key: K, default: V | None = None) -> V | None:
        with self._lock:
            entry = self._data.pop(key, None)
            return entry[1] if entry is not None else default

    def prune(self) -> int:
        now = time.monotonic()
        with self._lock:
            return self._prune_unlocked(now)

    def _prune_unlocked(self, now: float) -> int:
        stale = [k for k, (ts, _) in self._data.items() if (now - ts) > self.ttl_seconds]
        for k in stale:
            self._data.pop(k, None)
        return len(stale)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


class UserTokenStore(Generic[V]):
    """Bounded user-owned ephemeral token registry for Telegram callback_data (<= 64 bytes)."""

    def __init__(self, ttl_seconds: float = 1800.0, max_size: int = 300, token_nbytes: int = 6) -> None:
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.max_size = max(16, int(max_size))
        self.token_nbytes = max(4, min(16, int(token_nbytes)))
        self._store: dict[str, tuple[float, int, V]] = {}
        self._lock = threading.Lock()

    def register(self, user_id: int, value: V) -> str:
        now = time.monotonic()
        with self._lock:
            if len(self._store) >= self.max_size:
                self._prune_unlocked(now)
                if len(self._store) >= self.max_size:
                    oldest = min(self._store.items(), key=lambda kv: kv[1][0])[0]
                    self._store.pop(oldest, None)
            tok = secrets.token_urlsafe(self.token_nbytes)
            self._store[tok] = (now, int(user_id or 0), value)
            return tok

    def get(self, token: str, user_id: int) -> V | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(token)
            if entry is None:
                return None
            ts, uid, val = entry
            if (now - ts) > self.ttl_seconds:
                self._store.pop(token, None)
                return None
            if uid and user_id and uid != int(user_id):
                return None
            return val

    def pop(self, token: str, user_id: int) -> V | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(token)
            if entry is None:
                return None
            ts, uid, val = entry
            if (now - ts) > self.ttl_seconds:
                self._store.pop(token, None)
                return None
            if uid and user_id and uid != int(user_id):
                return None
            self._store.pop(token, None)
            return val

    def _prune_unlocked(self, now: float) -> int:
        stale = [k for k, (ts, _, _) in self._store.items() if (now - ts) > self.ttl_seconds]
        for k in stale:
            self._store.pop(k, None)
        return len(stale)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

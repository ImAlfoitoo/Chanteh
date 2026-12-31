"""Centralized idle-timeout & memory-pressure AI model lifecycle manager for 6 GB RAM CPU-only Linux VPS.

Tracks last-used timestamps and active-inference refcounts for Whisper, TinyASR, ONNX Super-Resolution,
RapidOCR, CTranslate2, and sherpa-onnx Noise Cancelling sessions so models are mutually excluded when idle
and never evicted mid-inference under idle timeouts or memory pressure (gc.collect + glibc malloc_trim).
"""
from __future__ import annotations

import contextlib
import ctypes
import gc
import logging
import sys
import threading
import time
from typing import Callable, Iterator

log = logging.getLogger("chanteh.model_lifecycle")


def _trim_process_memory() -> None:
    """Collect Python garbage and return freed heap pages to the OS on Linux glibc."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def _read_memory_usage() -> tuple[float, float]:
    """Return `(process_rss_mb, system_memory_percent)` via psutil."""
    import psutil

    rss_mb = psutil.Process().memory_info().rss / (1024 * 1024)
    sys_pct = float(psutil.virtual_memory().percent)
    return rss_mb, sys_pct


class ModelLifecycleManager:
    """Thread-safe registry managing idle and memory-pressure eviction of heavy local AI models."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._unloaders: dict[str, Callable[[], bool | None]] = {}
        self._last_used: dict[str, float] = {}
        self._in_use: dict[str, int] = {}

    def register(self, name: str, unloader: Callable[[], bool | None]) -> None:
        with self._lock:
            self._unloaders[name] = unloader

    def touch(self, name: str, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._last_used[name] = ts

    def mark_unloaded(self, name: str) -> None:
        with self._lock:
            self._last_used.pop(name, None)

    @contextlib.contextmanager
    def use_model(self, name: str) -> Iterator[None]:
        """Hold an active-inference refcount so eviction & unload_all defer this model until done."""
        with self._lock:
            self._in_use[name] = self._in_use.get(name, 0) + 1
            self._last_used[name] = time.monotonic()
        try:
            yield
        finally:
            with self._lock:
                remaining = self._in_use.get(name, 1) - 1
                if remaining <= 0:
                    self._in_use.pop(name, None)
                else:
                    self._in_use[name] = remaining
                if name in self._last_used:
                    self._last_used[name] = time.monotonic()

    def is_in_use(self, name: str) -> bool:
        with self._lock:
            return self._in_use.get(name, 0) > 0

    def _run_unloader(self, name: str, unloader: Callable[[], bool | None]) -> bool:
        if self.is_in_use(name):
            log.debug("Deferring unload for busy model %s", name)
            return False
        try:
            res = unloader()
            return res is not False
        except Exception as exc:
            log.warning("Unload failed for model %s: %s", name, exc)
            return False
        finally:
            if not self.is_in_use(name):
                self.mark_unloaded(name)

    def evict_others(self, keep: str) -> int:
        """Unload all other idle registered models except `keep` (and any currently executing inference)."""
        with self._lock:
            candidates = [
                (name, unloader)
                for name, unloader in self._unloaders.items()
                if name != keep and self._in_use.get(name, 0) <= 0
            ]

        evicted: list[str] = []
        for name, unloader in candidates:
            if self._run_unloader(name, unloader):
                evicted.append(name)

        if evicted:
            _trim_process_memory()
            log.info("Evicted other AI model(s) before loading %s: %s", keep, ", ".join(evicted))
        return len(evicted)

    def evict_if_memory_pressure(
        self,
        rss_mb_limit: float = 2800.0,
        sys_pct_limit: float = 80.0,
    ) -> int:
        """Evict oldest-used idle loaded models until process RSS & system RAM % drop below thresholds."""
        try:
            rss_mb, sys_pct = _read_memory_usage()
        except Exception as exc:
            log.debug("Memory pressure check skipped: %s", exc)
            return 0

        if rss_mb < rss_mb_limit and sys_pct < sys_pct_limit:
            return 0

        evicted: list[str] = []
        while rss_mb >= rss_mb_limit or sys_pct >= sys_pct_limit:
            with self._lock:
                loaded = [
                    (ts, name, self._unloaders[name])
                    for name, ts in self._last_used.items()
                    if name in self._unloaders and self._in_use.get(name, 0) <= 0
                ]
            if not loaded:
                break
            loaded.sort(key=lambda item: item[0])
            _, name, unloader = loaded[0]
            if self._run_unloader(name, unloader):
                evicted.append(name)
                _trim_process_memory()
            try:
                rss_mb, sys_pct = _read_memory_usage()
            except Exception:
                break

        if evicted:
            log.warning(
                "Memory-pressure eviction unloaded %d model(s) (%s); RSS=%.1f MB, sys=%.1f%%",
                len(evicted),
                ", ".join(evicted),
                rss_mb,
                sys_pct,
            )
        return len(evicted)

    def unload_idle(self, max_idle_seconds: float | None = None, *, now: float | None = None) -> list[str]:
        """Unload any registered idle model that has been inactive longer than `max_idle_seconds`."""
        if max_idle_seconds is None:
            from core.config import settings

            max_idle_seconds = float(getattr(settings, "model_idle_timeout_seconds", 600))
        cutoff = max(1.0, float(max_idle_seconds))
        cur = time.monotonic() if now is None else float(now)

        candidates: list[tuple[str, Callable[[], bool | None]]] = []
        with self._lock:
            for name, last_ts in list(self._last_used.items()):
                if (cur - last_ts) >= cutoff and name in self._unloaders and self._in_use.get(name, 0) <= 0:
                    candidates.append((name, self._unloaders[name]))

        evicted: list[str] = []
        for name, unloader in candidates:
            if self._run_unloader(name, unloader):
                evicted.append(name)

        if evicted:
            _trim_process_memory()
            log.info("Auto-unloaded idle AI model(s) to reclaim VPS RAM: %s", ", ".join(evicted))
        return evicted

    def unload_all(self) -> list[str]:
        """Force-unload all idle registered models cleanly (skipping any actively executing inference)."""
        with self._lock:
            items = [
                (name, unloader)
                for name, unloader in self._unloaders.items()
                if self._in_use.get(name, 0) <= 0
            ]
        evicted: list[str] = []
        for name, unloader in items:
            try:
                res = unloader()
                if res is not False:
                    evicted.append(name)
            except Exception as exc:
                log.warning("Unload failed for model %s: %s", name, exc)
            finally:
                if not self.is_in_use(name):
                    self.mark_unloaded(name)
        if evicted:
            _trim_process_memory()
        return evicted

    def active_models(self) -> list[str]:
        with self._lock:
            return sorted(self._last_used)


model_lifecycle = ModelLifecycleManager()

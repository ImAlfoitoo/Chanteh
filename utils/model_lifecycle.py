"""Centralized idle-timeout AI model lifecycle manager for 8 GB RAM CPU-only Linux VPS.

Tracks last-used timestamps for Whisper, ONNX Super-Resolution, and sherpa-onnx Noise Cancelling
sessions so idle models are automatically evicted with gc.collect(), keeping idle RAM near baseline
and active peak RAM comfortably under 1.5-2 GB.
"""
from __future__ import annotations

import gc
import logging
import threading
import time
from typing import Callable

log = logging.getLogger("chanteh.model_lifecycle")


class ModelLifecycleManager:
    """Thread-safe registry managing idle eviction of heavy local AI models."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._unloaders: dict[str, Callable[[], bool | None]] = {}
        self._last_used: dict[str, float] = {}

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

    def unload_idle(self, max_idle_seconds: float | None = None, *, now: float | None = None) -> list[str]:
        """Unload any registered model that has been idle longer than `max_idle_seconds`."""
        if max_idle_seconds is None:
            from core.config import settings

            max_idle_seconds = float(getattr(settings, "model_idle_timeout_seconds", 900))
        cutoff = max(1.0, float(max_idle_seconds))
        cur = time.monotonic() if now is None else float(now)

        candidates: list[tuple[str, Callable[[], bool | None]]] = []
        with self._lock:
            for name, last_ts in list(self._last_used.items()):
                if (cur - last_ts) >= cutoff and name in self._unloaders:
                    candidates.append((name, self._unloaders[name]))

        evicted: list[str] = []
        for name, unloader in candidates:
            try:
                res = unloader()
                if res is not False:
                    evicted.append(name)
            except Exception as exc:
                log.warning("Idle unload failed for model %s: %s", name, exc)
            finally:
                self.mark_unloaded(name)

        if evicted:
            gc.collect()
            log.info("Auto-unloaded idle AI model(s) to reclaim VPS RAM: %s", ", ".join(evicted))
        return evicted

    def unload_all(self) -> list[str]:
        """Force-unload all registered models cleanly (shutdown / memory pressure)."""
        with self._lock:
            items = list(self._unloaders.items())
            self._last_used.clear()
        evicted: list[str] = []
        for name, unloader in items:
            try:
                res = unloader()
                if res is not False:
                    evicted.append(name)
            except Exception as exc:
                log.warning("Unload failed for model %s: %s", name, exc)
        if evicted:
            gc.collect()
        return evicted

    def active_models(self) -> list[str]:
        with self._lock:
            return sorted(self._last_used)


model_lifecycle = ModelLifecycleManager()

"""Smart SSD protection & TTL janitor for ./temp, ./logs, idle AI models, and SQLite file_cache."""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

from core.config import BASE_DIR, LOG_DIR, TEMP_DIR, settings

log = logging.getLogger("chanteh.temp")

_PROTECTED_LOG_NAMES = frozenset({".gitkeep", "chanteh.log", "chanteh.lock", "chanteh.pid"})


def _latest_mtime(path: Path) -> float:
    """Return the most recent modification time of `path` and its contents."""
    latest = path.stat().st_mtime
    if path.is_dir():
        for child in path.rglob("*"):
            try:
                latest = max(latest, child.stat().st_mtime)
            except OSError:
                continue
    return latest


def _entry_size(path: Path) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    if path.is_dir():
        for child in path.rglob("*"):
            if child.is_file():
                try:
                    total += child.stat().st_size
                except OSError:
                    continue
    return total


def _remove_entry(path: Path) -> bool:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        return not path.exists()
    except OSError:
        log.warning("could not remove %s", path)
        return False


def clean_once(directory: Path = TEMP_DIR, max_age: int = 3600) -> int:
    """Delete temp files/workdirs older than `max_age` seconds while keeping `.gitkeep` intact."""
    removed = 0
    if not directory.exists():
        return 0
    cutoff = time.time() - max_age
    for p in list(directory.iterdir()):
        if p.name == ".gitkeep":
            continue
        try:
            if p.is_file():
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            elif p.is_dir():
                # User folders contain per-job workdirs: temp/<user_id>/<job_id>/
                for sub in list(p.iterdir()):
                    try:
                        if _latest_mtime(sub) < cutoff:
                            if _remove_entry(sub):
                                removed += 1
                    except OSError:
                        log.warning("could not remove %s", sub)
                if not any(p.iterdir()):
                    p.rmdir()
        except OSError:
            log.warning("could not remove %s", p)
    return removed


def enforce_disk_watermark(
    directory: Path = TEMP_DIR,
    *,
    max_temp_mb: int | None = None,
    max_disk_percent: float | None = None,
    min_free_gb: float | None = None,
    disk_probe_path: Path = BASE_DIR,
) -> tuple[int, int]:
    """Prune oldest temp workdirs/files first whenever temp size or disk usage crosses safe watermarks.

    Returns `(removed_count, reclaimed_bytes)`. Never removes `.gitkeep`, DB, models, or ClamAV DB.
    """
    if not directory.exists():
        return 0, 0

    temp_cap_bytes = max(
        1,
        int(max_temp_mb if max_temp_mb is not None else getattr(settings, "storage_max_temp_mb", 2048)),
    ) * 1024 * 1024
    pct_cap = float(max_disk_percent if max_disk_percent is not None else getattr(settings, "storage_max_disk_percent", 80.0))
    free_floor_bytes = max(
        0.0,
        float(min_free_gb if min_free_gb is not None else getattr(settings, "storage_min_free_gb", 10.0)),
    ) * (1024**3)

    # Collect evictable leaf job workdirs or top-level files (oldest mtime first)
    candidates: list[tuple[float, int, Path]] = []
    temp_total = 0
    for p in list(directory.iterdir()):
        if p.name == ".gitkeep":
            continue
        try:
            if p.is_file():
                sz = _entry_size(p)
                temp_total += sz
                candidates.append((p.stat().st_mtime, sz, p))
            elif p.is_dir():
                subs = list(p.iterdir())
                if not subs:
                    p.rmdir()
                    continue
                for sub in subs:
                    sz = _entry_size(sub)
                    temp_total += sz
                    candidates.append((_latest_mtime(sub), sz, sub))
        except OSError:
            continue

    def _disk_under_pressure(extra_reclaimed: int) -> bool:
        if (temp_total - extra_reclaimed) > temp_cap_bytes:
            return True
        try:
            usage = shutil.disk_usage(disk_probe_path)
            used_pct = (max(0, usage.used - extra_reclaimed) / max(1, usage.total)) * 100.0
            eff_free = usage.free + extra_reclaimed
            return used_pct >= pct_cap or eff_free < free_floor_bytes
        except OSError:
            return False

    if not candidates or not _disk_under_pressure(0):
        return 0, 0

    candidates.sort(key=lambda item: item[0])  # oldest first
    removed = 0
    reclaimed = 0
    for _, sz, target in candidates:
        if not _disk_under_pressure(reclaimed):
            break
        parent = target.parent
        if _remove_entry(target):
            removed += 1
            reclaimed += sz
            try:
                if parent != directory and parent.parent == directory and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass

    if removed:
        log.warning(
            "SSD watermark janitor pruned %d oldest temp item(s), reclaimed %.2f MB",
            removed,
            reclaimed / (1024 * 1024),
        )
    return removed, reclaimed


def clean_stale_logs(logs_dir: Path = LOG_DIR, max_age_days: int = 14) -> int:
    """Remove old rotated/stray log files older than `max_age_days`, keeping active logs & locks intact."""
    if not logs_dir.exists():
        return 0
    cutoff = time.time() - max(1, int(max_age_days)) * 86400
    removed = 0
    for p in list(logs_dir.iterdir()):
        if p.name in _PROTECTED_LOG_NAMES or not p.is_file():
            continue
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


async def cleaner_loop(directory: Path = TEMP_DIR, max_age: int = 3600, interval: int = 300) -> None:
    from database import db
    from utils.model_lifecycle import model_lifecycle

    mem_interval = min(60, max(1, int(interval)))
    disk_interval = max(1, int(interval))
    last_disk_sweep = 0.0
    cycle = 0
    while True:
        try:
            await asyncio.to_thread(model_lifecycle.evict_if_memory_pressure)
            now = time.monotonic()
            if cycle == 0 or (now - last_disk_sweep) >= disk_interval:
                await asyncio.to_thread(clean_once, directory, max_age)
                await asyncio.to_thread(enforce_disk_watermark, directory)
                await asyncio.to_thread(model_lifecycle.unload_idle)
                if cycle % 6 == 0:
                    await asyncio.to_thread(clean_stale_logs, LOG_DIR, 14)
                    pruned = await db.prune_file_cache(
                        max_age_days=getattr(settings, "file_cache_ttl_days", 30),
                        max_rows=getattr(settings, "file_cache_max_rows", 20000),
                    )
                    if pruned:
                        log.info("Pruned %d expired/overflow file_cache DB row(s)", pruned)
                last_disk_sweep = now
                cycle += 1
        except Exception:
            log.exception("temp cleaner / SSD janitor / idle model sweep failed")
        await asyncio.sleep(mem_interval)

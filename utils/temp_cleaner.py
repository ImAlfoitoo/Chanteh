"""Deletes stale files and workdirs in ./temp (async-friendly)."""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

from core.config import TEMP_DIR

log = logging.getLogger("chanteh.temp")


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


def clean_once(directory: Path = TEMP_DIR, max_age: int = 3600) -> int:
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
                            if sub.is_dir():
                                shutil.rmtree(sub, ignore_errors=True)
                            else:
                                sub.unlink(missing_ok=True)
                            removed += 1
                    except OSError:
                        log.warning("could not remove %s", sub)
                # Remove user dir itself if now empty and stale (or completely empty)
                if not any(p.iterdir()):
                    p.rmdir()
        except OSError:
            log.warning("could not remove %s", p)
    return removed


async def cleaner_loop(directory: Path = TEMP_DIR, max_age: int = 3600, interval: int = 600) -> None:
    from utils.model_lifecycle import model_lifecycle

    while True:
        try:
            await asyncio.to_thread(clean_once, directory, max_age)
            await asyncio.to_thread(model_lifecycle.unload_idle)
        except Exception:
            log.exception("temp cleaner / idle model sweep failed")
        await asyncio.sleep(interval)

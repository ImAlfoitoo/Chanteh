"""Persistence and lifecycle for movie caches; keeps the provider service independent of SQLite/UI."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from database import db
from modules.movies import service

log = logging.getLogger("chanteh.movies.runtime")
_ENRICHING: dict[tuple[str, str], asyncio.Task] = {}
_ENRICHED_AT: dict[tuple[str, str], float] = {}


def start_enrichment(item: service.TitleItem, censorship: str = "") -> asyncio.Task | None:
    key = (item.slug, censorship)
    active = _ENRICHING.get(key)
    if active is not None and not active.done():
        return active
    if time.monotonic() - _ENRICHED_AT.get(key, 0.0) < 45:
        return None
    # Bound fan-out under promotion traffic as well as coalescing repeated taps.
    if len(_ENRICHING) >= 12:
        return None

    async def enrich():
        try:
            enriched = await service.enrich_title(item, censorship=censorship)
            await db.movie_cache_upsert(enriched.to_cache_dict())
            service._remember_titles([enriched])
            _ENRICHED_AT[key] = time.monotonic()
            if len(_ENRICHED_AT) > 1000:
                cutoff = time.monotonic() - 60
                for old_key in list(_ENRICHED_AT):
                    if _ENRICHED_AT[old_key] < cutoff:
                        _ENRICHED_AT.pop(old_key, None)
            return enriched
        except Exception as exc:
            log.debug("Title refresh unavailable for %s: %s", item.slug, type(exc).__name__)
            return item
        finally:
            _ENRICHING.pop(key, None)

    task = asyncio.create_task(enrich())
    _ENRICHING[key] = task
    return task


async def restore_trending() -> int:
    raw = await db.setting_get("movies_trending_snapshot", "")
    try:
        snapshot = json.loads(raw)
        if not isinstance(snapshot, dict) or time.time() - float(snapshot["saved_at"]) > 86400:
            return 0
        items = [service.TitleItem.from_cache_dict(row) for row in snapshot["items"][:240]]
    except (ValueError, TypeError, KeyError):
        return 0
    service._TRENDING_SWR_POOL.update(items=items, updated_at=0.0)
    service._remember_titles(items)
    return len(items)


async def trending_warmer_loop(*, interval_s: float = 900.0, startup_delay_s: float = 10.0) -> None:
    await restore_trending()
    try:
        # Let Telegram establish polling first; the restored snapshot remains immediately usable.
        await asyncio.sleep(max(0.0, startup_delay_s))
        while True:
            try:
                count = await service.warm_trending_once(race_deadline_s=8.0, background=True)
                if count:
                    # Discovery snapshots need metadata + page hints, not thousands of media links.
                    entries = []
                    for item in service._TRENDING_SWR_POOL.get("items", []):
                        entry = item.to_cache_dict()
                        entry["sources"] = entry["sources"][:8]
                        entries.append(entry)
                    payload = {"saved_at": time.time(), "items": entries}
                    await db.setting_set("movies_trending_snapshot", json.dumps(payload, ensure_ascii=False), max_len=2_000_000)
            except Exception as exc:
                log.debug("Trending refresh unavailable: %s", type(exc).__name__)
            await asyncio.sleep(max(120.0, interval_s))
    finally:
        tasks = [*_ENRICHING.values()]
        if service._TRENDING_REFRESH_TASK is not None:
            tasks.append(service._TRENDING_REFRESH_TASK)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

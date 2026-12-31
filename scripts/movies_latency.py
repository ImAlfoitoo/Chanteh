"""Live provider measurements; never writes to the production database or sends Telegram messages."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from modules.movies import service
from utils.http import close_http_pools


async def measure() -> dict:
    rows = []
    for kind in ("فیلم", "سریال", "انیمه"):
        task = service._TRENDING_REFRESH_TASK
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        service.clear_http_cache()
        service._TRENDING_SWR_POOL.update(items=[], updated_at=0.0)
        for phase in ("cold", "warm"):
            start = time.perf_counter()
            items, total = await service.fetch_trending_page(kind=kind)
            rows.append({"operation": "trending", "kind": kind, "phase": phase,
                         "ms": round((time.perf_counter() - start) * 1000, 3),
                         "count": len(items), "total": total})
    for query in ("Interstellar", "میان‌ستاره‌ای", "interstelar", "فیلم اکشن 2025 بدون سانسور"):
        start = time.perf_counter()
        items = await service.search_titles(query)
        rows.append({"operation": "search", "query": query,
                     "ms": round((time.perf_counter() - start) * 1000, 3), "count": len(items),
                     "titles": [item.title_en or item.title_fa for item in items]})
    started = time.perf_counter()
    count = await service.warm_trending_once(race_deadline_s=3.0)
    rows.append({"operation": "background_warm", "ms": round((time.perf_counter()-started)*1000, 3), "count": count})
    for kind in ("فیلم", "سریال", "انیمه"):
        started = time.perf_counter()
        page1, total = await service.fetch_trending_page(kind=kind)
        page2, _ = await service.fetch_trending_page(kind=kind, page=2)
        rows.append({"operation": "warmed_trending", "kind": kind,
                     "ms": round((time.perf_counter()-started)*1000, 3), "total": total,
                     "page1_count": len(page1), "page2_count": len(page2),
                     "overlap": len({item.slug for item in page1} & {item.slug for item in page2})})
    for mode in ("uncensored", "censored"):
        started = time.perf_counter()
        hits = await service.search_titles("Interstellar", censorship=mode)
        enriched = await service.enrich_title(hits[0], censorship=mode) if hits else None
        portal, sources, _, count, matched = service.select_best_portal_group(
            enriched.sources if enriched else [], censorship_pref=mode)
        direct = [source for source in sources if source.is_direct_media]
        rows.append({"operation": "live_source_selection", "mode": mode,
                     "ms": round((time.perf_counter()-started)*1000, 3), "portal": portal,
                     "matching": matched, "portals_available": count, "direct_files": len(direct),
                     "opposite_version_count": sum(source.effective_censorship != mode for source in sources)})
    if service._TRENDING_REFRESH_TASK is not None:
        service._TRENDING_REFRESH_TASK.cancel()
        await asyncio.gather(service._TRENDING_REFRESH_TASK, return_exceptions=True)
    await close_http_pools()
    return {"measurements": rows, "scope": "live providers; service calls, excluding Telegram transport"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = asyncio.run(measure())
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)

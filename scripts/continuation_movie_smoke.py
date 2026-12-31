"""Focused real movie metadata & official trailer candidate checks; isolated DB, no Telegram sends."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


async def run(output: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="chanteh_movie_recheck_") as temporary:
        os.environ["DB_PATH"] = str(Path(temporary) / "audit.db")
        os.environ["TEMP_DIR"] = str(Path(temporary) / "jobs")
        from database import db
        from modules.movies import service as movies, trailers
        from utils.http import close_http_pools

        db.set_path(Path(temporary) / "audit.db")
        await db.init_db()
        report = {
            "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "database": "isolated temporary SQLite",
            "telegram_transport": "none",
            "checks": [],
        }

        def save():
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        async def check(name, job, timeout=35):
            started = time.perf_counter()
            try:
                result = await asyncio.wait_for(job(), timeout)
                row = {"name": name, "status": "pass", "result": result}
            except Exception as exc:
                row = {
                    "name": name,
                    "status": "fail",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                }
            row.update(ms=round((time.perf_counter() - started) * 1000, 3), provider_failures=movies.provider_failures())
            report["checks"].append(row)
            save()
            print(json.dumps(row, ensure_ascii=True), flush=True)

        async def search_trending():
            movies.clear_http_cache()
            count = await movies.warm_trending_once(race_deadline_s=3)
            hits = await movies.search_titles("Interstellar")
            assert count and any(item.title_en == "Interstellar" for item in hits)
            return {"trending": count, "titles": [item.title_en for item in hits]}

        async def trailer_sources():
            hits = await movies.search_titles("Interstellar")
            selected = next((it for it in hits if it.title_en == "Interstellar"), hits[0])
            enriched = await movies.enrich_title(selected)
            candidates = await trailers.resolve_trailer_links(enriched)
            return [{"provider": c.provider, "url": c.url, "direct": c.direct_url} for c in candidates]

        async def anime():
            hits = await movies.fetch_kitsu_anime("Naruto")
            assert hits and all("انیمه" in item.genres for item in hits)
            return [{"title": item.title_en, "kind": item.kind} for item in hits]

        try:
            await check("movies_search_and_trending", search_trending)
            await check("movies_official_trailer_candidates", trailer_sources)
            await check("movies_anime_kitsu", anime, 10)
        finally:
            await close_http_pools()
            save()
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    results = asyncio.run(run(parser.parse_args().output))
    failed = sum(row["status"] == "fail" for row in results["checks"])
    print(f"MOVIE_RECHECK checks={len(results['checks'])} passed={len(results['checks']) - failed} failed={failed}", flush=True)
    sys.exit(1 if failed else 0)

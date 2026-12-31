"""Focused real movie rechecks after provider timeout/cache fixes; isolated DB, no Telegram sends."""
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
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


async def run(output: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="chanteh_movie_recheck_") as temporary:
        os.environ["DB_PATH"] = str(Path(temporary) / "audit.db")
        os.environ["TEMP_DIR"] = str(Path(temporary) / "jobs")
        from database import db
        from modules.movies import handler, service as movies
        from utils.file_utils import get_max_bypass_bytes
        from utils.http import close_http_pools

        db.set_path(Path(temporary) / "audit.db")
        await db.init_db()
        report = {"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "database": "isolated temporary SQLite", "telegram_transport": "captured locally; no Telegram sends",
                  "checks": []}

        def save():
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        async def check(name, job, timeout=35):
            started = time.perf_counter()
            try:
                result = await asyncio.wait_for(job(), timeout)
                row = {"name": name, "status": "pass", "result": result}
            except Exception as exc:
                row = {"name": name, "status": "fail", "error_type": type(exc).__name__,
                       "error": str(exc), "traceback": traceback.format_exc()}
            row.update(ms=round((time.perf_counter() - started) * 1000, 3), provider_failures=movies.provider_failures())
            report["checks"].append(row)
            save()
            print(json.dumps(row, ensure_ascii=True), flush=True)

        async def search_trending():
            movies.clear_http_cache()
            count = await movies.warm_trending_once(race_deadline_s=3)
            hits = await movies.search_titles("Interstellar")
            assert count and any(item.title_en == "Interstellar" for item in hits), {"trending": count, "hits": len(hits)}
            return {"trending": count, "titles": [item.title_en for item in hits]}

        resolved = {}

        async def release(mode):
            hits = await movies.search_titles("Interstellar", censorship=mode)
            assert hits, "No real movie metadata"
            selected = next((item for item in hits if item.title_en == "Interstellar"), hits[0])
            item = await movies.enrich_title(selected, censorship=mode, include_sizes=True)
            sources = [source for source in movies.filter_sources_by_censorship(item.sources, mode) if source.is_direct_media]
            verified = await asyncio.gather(*(movies.verify_media_source(source, timeout_s=6) for source in sources[:6]))
            verified = [source for source in verified if source is not None]
            details = {"version": mode, "title": item.title_en, "parsed_media": len(sources),
                       "verified_sources": [source.to_dict() for source in verified]}
            assert verified, details
            assert all(source.effective_censorship == mode for source in verified)
            resolved[mode] = (item, verified[0])
            return details

        async def anime():
            hits = await movies.fetch_kitsu_anime("Naruto")
            assert hits and all("انیمه" in item.genres for item in hits), "Kitsu returned no real anime metadata"
            return [{"title": item.title_en, "kind": item.kind} for item in hits]

        async def fallback_card():
            assert "censored" in resolved, "Censored source verification failed; no verified fallback card can be claimed"
            item, source = resolved["censored"]
            assert source.size_bytes > get_max_bypass_bytes(), "The real selected file does not exercise the oversized path"
            answers = []

            async def answer(text, **kwargs):
                markup = kwargs.get("reply_markup")
                answers.append({"text": text, "reply_markup": markup.model_dump(exclude_none=True) if markup else None})

            await handler._offer_delivery_fallback(SimpleNamespace(message=SimpleNamespace(answer=answer)),
                                                   item, source, 0, 0, max_bytes=get_max_bypass_bytes())
            last = answers[-1]
            buttons = [button for row in (last["reply_markup"] or {}).get("inline_keyboard", []) for button in row]
            assert any(button.get("url") == source.url for button in buttons), last
            assert f"{source.size_bytes:,}" in last["text"] and source.quality in last["text"], last
            assert not await db.movie_watched_set(900001, item.slug)
            return {"exact_bytes": source.size_bytes, "quality": source.quality, "version": "censored", "answers": answers}

        try:
            await check("movies_search_and_trending", search_trending)
            await check("movies_censored_verified_media", lambda: release("censored"))
            await check("movies_uncensored_verified_media", lambda: release("uncensored"))
            await check("movies_anime_kitsu", anime, 10)
            await check("movies_real_oversized_fallback_card_captured_transport", fallback_card, 15)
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

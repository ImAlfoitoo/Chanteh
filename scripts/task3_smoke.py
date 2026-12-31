"""Live Task 3 verification: local HTTP, fetched image data and movie title identity.

Uses only an isolated temporary database. No Telegram messages or movie downloads.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

import aiohttp
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


async def run(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    report = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "database": "isolated temporary SQLite", "telegram": "no messages sent", "checks": []}

    async def check(name, job):
        start = time.perf_counter()
        try:
            result = await asyncio.wait_for(job(), 45)
            row = {"name": name, "status": "pass", "result": result}
        except Exception as exc:
            row = {"name": name, "status": "fail", "error_type": type(exc).__name__, "error": str(exc)}
        row["ms"] = round((time.perf_counter() - start) * 1000, 1)
        report["checks"].append(row)
        print(json.dumps(row, ensure_ascii=True), flush=True)

    with tempfile.TemporaryDirectory(prefix="chanteh_task3_") as isolated:
        os.environ["DB_PATH"] = str(Path(isolated) / "checks.db")
        os.environ["TEMP_DIR"] = str(Path(isolated) / "jobs")
        from database import db
        from modules.crypto import chart_renderer, service as crypto
        from modules.movies import service as movies
        from utils.http import close_http_pools

        db.set_path(Path(isolated) / "checks.db")
        await db.init_db()
        payloads = {}
        origin = "http://127.0.0.1:" + os.getenv("PORT", "7860")

        async def http():
            results = {}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                for path in ("/health", "/miniapp", "/api/market"):
                    async with session.get(origin + path) as response:
                        body = await response.text() if path == "/miniapp" else await response.json()
                        assert response.status == 200, (path, response.status)
                        results[path] = {"http": response.status, "content_type": response.content_type}
                        if path == "/health":
                            assert body["status"] == "ok", body
                            results[path]["status"] = body["status"]
                        elif path == "/miniapp":
                            assert 'lang="fa" dir="rtl"' in body
                        else:
                            assert body["status"] in ("ok", "partial") and body["coins"]
                            assert {q["code"] for q in body["everyday"]} == {"USD", "USDT", "GOLD18", "EMAMI"}
                            payloads["market"] = body
                            results[path].update(status=body["status"], coins=len(body["coins"]), everyday=len(body["everyday"]),
                                                 stale_quotes=sum(q["stale"] for q in body["coins"] + body["everyday"]))
                async with session.get(origin + "/api/market/history?symbol=BTC&days=7") as response:
                    history = await response.json()
                    assert response.status == 200 and history["status"] == "ok"
                    payloads["history"] = history
            (output / "market.json").write_text(json.dumps(payloads["market"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (output / "history.json").write_text(json.dumps(payloads["history"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return results

        async def images():
            data, history = payloads["market"], payloads["history"]
            assert history["currency"] == "USD", "Cannot label a USDT history as USD"
            quotes = [crypto.CoinQuote(
                symbol=row["code"], name_fa=row["name"], price_usd=row["price_usd"], change_24h=row["change_24h"],
                toman_per_usd=row["price_toman"] / row["price_usd"] if row["price_toman"] else None,
                source=row["source"], fetched_at=row["fetched_at"],
            ) for row in data["coins"]]
            q = next(row for row in quotes if row.symbol == "BTC")
            points = [p[1] for p in history["points"]]
            # Both the existing chat fetch path and the redesigned image renderer are exercised.
            chat_history = await crypto.fetch_coin_history("BTC", days=7, force=True)
            assert chat_history and len(chat_history[0]) >= 2
            snap = await crypto.get_metals_and_gold(force=True)
            mood = await crypto.get_market_mood(force=True)
            paths = [chart_renderer.render_coin_history_chart_image(
                "BTC", points, history["source"], output / "btc_history.png", toman_per_usd=q.toman_per_usd,
                change_24h=q.change_24h, price_usd=q.price_usd, fetched_at=q.fetched_at, quote_source=q.source),
                chart_renderer.render_coin_quote_image(q, output / "btc_quote.png", points=points, history_source=history["source"]),
                chart_renderer.render_market_overview_image(quotes, snap, mood, output / "market_overview.png",
                                                          points=points, history_source=history["source"])]
            files = []
            for path in paths:
                with Image.open(path) as image:
                    image.verify()
                with Image.open(path) as image:
                    files.append({"file": path.name, "size": list(image.size), "bytes": path.stat().st_size,
                                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
            return {"quote": asdict(q), "chart_source": history["source"], "chart_currency": history["currency"],
                    "chart_points": len(points), "history_first": history["points"][0], "history_last": history["points"][-1],
                    "chat_history_source": chat_history[1], "chat_history_points": len(chat_history[0]), "files": files}

        async def movie_identity():
            movies.clear_http_cache()
            hits = await movies.search_titles("Interstellar")
            selected = next((item for item in hits if item.title_en == "Interstellar" and item.imdb_id == "tt0816692"), None)
            assert selected is not None, {"search_titles": [item.title_en for item in hits]}
            details = {}
            mismatches = []
            total_sources = 0
            for mode in ("censored", "uncensored"):
                item = await movies.enrich_title(selected, censorship=mode)
                assert item.imdb_id == "tt0816692" and item.title_en == "Interstellar" and item.year == "2014"
                assert not item.seasons and item.kind == "فیلم"
                rejected = [asdict(source) for source in item.sources if not movies._source_matches_title(source, item)
                            or "gundam" in json.dumps(asdict(source), ensure_ascii=False).lower()]
                mismatches.extend(rejected)
                total_sources += len(item.sources)
                details[mode] = {"title": item.title_en, "year": item.year, "imdb_id": item.imdb_id, "kind": item.kind,
                                 "sources": [asdict(source) for source in item.sources]}
            gundam = await movies.fetch_kitsu_anime("Gundam")
            assert gundam, "The live Gundam metadata feed was unavailable"
            wrongly_matched = [item.title_en for item in gundam if movies._matches_title(selected, asdict(item))]
            assert not mismatches and not wrongly_matched
            assert total_sources > 0, "No live release identities were available to inspect"
            return {"query": "Interstellar", "search_titles": [item.title_en for item in hits],
                    "selected": details, "gundam_live_titles": [item.title_en for item in gundam],
                    "interstellar_gundam_mismatches": len(mismatches) + len(wrongly_matched),
                    "provider_failures": movies.provider_failures()}

        try:
            await check("http_endpoints", http)
            await check("crypto_live_chart_generation", images)
            await check("movies_live_identity", movie_identity)
        finally:
            await close_http_pools()
    report["passed"] = sum(row["status"] == "pass" for row in report["checks"])
    report["failed"] = len(report["checks"]) - report["passed"]
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"TASK3_SMOKE checks={len(report['checks'])} passed={report['passed']} failed={report['failed']}", flush=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("docs/verification/task3"))
    report = asyncio.run(run(parser.parse_args().output))
    raise SystemExit(1 if report["failed"] else 0)

"""Real HTTP Mini App smoke check, with no Telegram sends or production DB writes."""
from __future__ import annotations

import asyncio
import json
import os
import time

import aiohttp


async def verify() -> dict:
    origin = f"http://127.0.0.1:{os.getenv('PORT', '7860')}"
    report: dict = {"origin": origin, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35)) as session:
        async def get(path: str, *, html: bool = False):
            started = time.perf_counter()
            async with session.get(origin + path) as response:
                body = await response.text() if html else await response.json()
                assert response.status == 200, (path, response.status)
                assert ("text/html" if html else "application/json") in response.content_type, (path, response.content_type)
                return body, {"http": response.status, "type": response.content_type, "ms": round((time.perf_counter() - started) * 1000, 1)}

        (html, report["miniapp"]), (market, report["market"]) = await asyncio.gather(get("/miniapp", html=True), get("/api/market"))
        assert 'lang="fa" dir="rtl"' in html and '/miniapp/assets/app.js' in html
        report["assets"] = {}
        for asset in ("app.js", "api.js", "ui.js", "styles.css", "market/index.js", "market/market.css", "market/chart.js", "market/converter.js", "fonts/Vazirmatn.woff2"):
            async with session.get(origin + "/miniapp/assets/" + asset) as response:
                body = await response.read()
                assert response.status == 200 and body, (asset, response.status)
                report["assets"][asset] = {"http": response.status, "bytes": len(body)}
        everyday = {q["code"]: q for q in market["everyday"]}
        assert set(everyday) == {"USD", "USDT", "GOLD18", "EMAMI"}, list(everyday)
        assert all(q["price"] > 0 and q["source"] and q["fetched_at"] for q in everyday.values())
        assert {q["code"] for q in market["coins"]} >= {"BTC", "ETH", "USDT", "SOL"}
        assert all(q["price_usd"] > 0 and q["price_irr"] > 0 and q["price_irr"] == q["price_toman"] * 10 for q in market["coins"])
        report["market"].update({"status": market["status"], "coins": len(market["coins"]), "everyday": everyday,
                                 "coin_sources": sorted({q["source"] for q in market["coins"]}), "sentiment": market["sentiment"]})
        cached, report["cached_market"] = await get("/api/market")
        assert cached["fetched_at"] == market["fetched_at"]
        report["cached_market"]["age_seconds"] = cached["cache_age_seconds"]
        history, report["history"] = await get("/api/market/history?symbol=BTC&days=7")
        assert history["status"] == "ok" and len(history["points"]) >= 2
        assert all(t > 0 and p > 0 for t, p in history["points"])
        report["history"].update({"source": history["source"], "currency": history["currency"], "points": len(history["points"]),
                                  "first": history["points"][0], "last": history["points"][-1]})
        async with session.get(origin + "/api/market/history?symbol=INVALID&days=7") as response:
            assert response.status == 400
            report["invalid_history_http"] = response.status
    report["result"] = "PASS"
    return report


if __name__ == "__main__":
    print(json.dumps(asyncio.run(verify()), ensure_ascii=False, indent=2))

"""Read-only live feed diagnostics. Never displays credentials or writes bot data."""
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


async def main():
    async def probe(url):
        start = time.perf_counter()
        result = await service._fetch_json(url, timeout_s=3)
        count = len(result.get("metas", result.get("data", []))) if isinstance(result, dict) else len(result or [])
        return {"url": url, "ms": round((time.perf_counter()-start)*1000, 3), "count": count}
    rows = await asyncio.gather(*(probe(url) for url in (
        "https://v3-cinemeta.strem.io/catalog/movie/top.json",
        "https://v3-cinemeta.strem.io/catalog/series/top.json",
        "https://api.jikan.moe/v4/seasons/now",
        "https://api.tvmaze.com/schedule",
    )))
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    await close_http_pools()


if __name__ == "__main__":
    asyncio.run(main())

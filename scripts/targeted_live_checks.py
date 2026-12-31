"""Focused live diagnostics after the first audit; no Telegram sends or production writes."""
from __future__ import annotations
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


async def main():
    from modules.file_fetcher.catalog import search_software
    from modules.downloader.resolver import download_binary
    from utils.http import close_http_pools, http_session
    from core.config import settings
    rows = []
    try:
        with tempfile.TemporaryDirectory(prefix="chanteh_speech_") as temporary:
            root = Path(temporary)
            url = "https://raw.githubusercontent.com/openai/whisper/main/tests/jfk.flac"
            try:
                path = await download_binary(url, root / "jfk.flac", max_bytes=2000000)
                from modules.voice_to_text import service
                result = await service.transcribe_rich(path, root / "voice", "en")
                service.unload_model()
                rows.append({"check": "actual_speech", "url": url, "bytes": path.stat().st_size, "result": result})
            except Exception as exc:
                rows.append({"check": "actual_speech", "error_type": type(exc).__name__, "error": str(exc), "traceback": traceback.format_exc()})
        try:
            from modules.movies import service as movie_service, trailers

            sample_item = movie_service.TitleItem(
                slug="tt0816692",
                imdb_id="tt0816692",
                title_en="Interstellar",
                title_fa="میان‌ستاره‌ای",
                kind="فیلم",
                year="2014",
            )
            cands = await trailers.resolve_trailer_links(sample_item)
            rows.append({
                "check": "official_trailers_hub",
                "imdb_id": sample_item.imdb_id,
                "count": len(cands),
                "providers": sorted({c.provider for c in cands}),
            })
        except Exception as exc:
            rows.append({"check": "official_trailers_hub", "error_type": type(exc).__name__, "error": str(exc)})
        for query in ("Godot 4.3 Linux x64", "F-Droid Android", "Mindustry 146 Windows x64"):
            try:
                rows.append({"check": "catalog", "result": await search_software(query)})
            except Exception as exc:
                rows.append({"check": "catalog", "query": query, "error_type": type(exc).__name__, "error": str(exc)})
    finally:
        await close_http_pools()
    path = Path("docs/verification/targeted-live.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(rows, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

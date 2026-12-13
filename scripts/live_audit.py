"""Reproducible real-container audit. Test inputs and UI transport are explicitly isolated.

Backend jobs run actual local CLIs/models and HTTP services; Telegram UI capture is
an in-process transport check, never evidence of a real user's Telegram clicks.
No test writes touch the production database. JSON keeps every failure verbatim.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def audit(output: Path, *, providers_only: bool = False) -> dict:
    with tempfile.TemporaryDirectory(prefix="chanteh_live_audit_") as temporary:
        root = Path(temporary)
        os.environ["DB_PATH"] = str(root / "audit.db")
        os.environ["TEMP_DIR"] = str(root / "jobs")
        os.environ["UI_PREVIEW_MODE"] = "0"
        from core.config import settings, tool
        from database import db
        from utils.http import close_http_pools, http_session

        db.set_path(root / "audit.db")
        await db.init_db()
        report = {
            "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "platform": platform.platform(), "python": sys.version.split()[0],
            "database": "isolated temporary SQLite; no production test writes",
            "telegram_transport": "captured locally; no real Telegram UI clicks asserted",
            "checks": [], "providers": [],
            "optional_models": {name: (ROOT / "models/sr" / name).is_file()
                                for name in ("GFPGANv1.4.onnx", "realesr-general-x4v3.onnx")},
        }

        def save():
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")

        async def check(name, job, timeout=90):
            started = time.perf_counter()
            try:
                value = await asyncio.wait_for(job(), timeout)
                row = {"name": name, "status": "pass", "result": value}
            except Exception as exc:
                row = {"name": name, "status": "fail", "error_type": type(exc).__name__,
                       "error": str(exc), "traceback": traceback.format_exc()}
            row["ms"] = round((time.perf_counter() - started) * 1000, 3)
            report["checks"].append(row)
            save()
            print(json.dumps(row, ensure_ascii=True, default=str), flush=True)

        async def probe(name, url):
            import aiohttp
            from modules.movies.service import _is_blocked_html
            started = time.perf_counter()
            row = {"name": name, "url": url}
            try:
                async with http_session(url, settings.proxy_url, timeout=aiohttp.ClientTimeout(total=15, connect=6),
                                        headers={"User-Agent": "ChantehAudit/1.0"}) as (session, proxy):
                    async with session.get(url, proxy=proxy, allow_redirects=True) as response:
                        body = await response.content.read(120000)
                        text = body.decode("utf-8", "replace")
                        row.update(status=response.status, final_url=str(response.url),
                                   content_type=response.headers.get("Content-Type", ""),
                                   content_length=response.headers.get("Content-Length"),
                                   blocked_page=_is_blocked_html(text) if "html" in response.headers.get("Content-Type", "") else False)
                        if response.status >= 400:
                            row["error_body"] = text[:240]
            except Exception as exc:
                row.update(error_type=type(exc).__name__, error=str(exc))
            row["ms"] = round((time.perf_counter() - started) * 1000, 3)
            return row

        from modules.movies import service as movies
        urls = [(p["key"], p["base_url"]) for p in movies.PORTAL_REGISTRY]
        urls += [
            ("tvmaze", "https://api.tvmaze.com/search/shows?q=Sherlock"),
            ("imdb", "https://v3.sg.media-imdb.com/suggestion/i/Interstellar.json"),
            ("jikan", "https://api.jikan.moe/v4/anime?q=Naruto&limit=1"),
            ("cinemeta", "https://v3-cinemeta.strem.io/catalog/movie/top.json"),
            ("wikipedia-fa", "https://fa.wikipedia.org/w/api.php?action=query&format=json&titles=Interstellar"),
            ("github", "https://api.github.com/repos/godotengine/godot/releases/tags/4.3-stable"),
            ("gitlab", "https://gitlab.com/api/v4/projects/inkscape%2Finkscape/releases"),
            ("fdroid-search-existing", "https://search.f-droid.org/api/search_apps?q=Termux"),
            ("fdroid-package", "https://f-droid.org/api/v1/packages/com.termux"),
            ("homebrew-cask", "https://formulae.brew.sh/api/cask/vlc.json"),
            ("videolan", "https://download.videolan.org/pub/videolan/vlc/3.0.21/"),
            ("sourceforge", "https://sourceforge.net/projects/sevenzip/best_release.json"),
            ("itunes", "https://itunes.apple.com/search?term=Imagine+John+Lennon&media=music&limit=1"),
            ("deezer", "https://api.deezer.com/search/track?q=Imagine&limit=1"),
            ("telegram-api", "https://api.telegram.org/"),
            ("youtube-oembed", "https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v=jNQXAC9IVRw&format=json"),
            ("tracker-rss", "https://blog.python.org/feeds/posts/default?alt=rss"),
            ("kitsu", "https://kitsu.io/api/edge/trending/anime?limit=10"),
            ("tracker-telegram", "https://t.me/s/telegram"),
            ("nobitex", "https://apiv2.nobitex.ir/market/stats?srcCurrency=usdt&dstCurrency=rls"),
            ("binance", "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT"),
            ("okx", "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT"),
            ("kucoin", "https://api.kucoin.com/api/v1/market/stats?symbol=BTC-USDT"),
            ("kraken", "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"),
            ("coingecko", "https://api.coingecko.com/api/v3/ping"),
            ("tgju", "https://call5.tgju.org/ajax.json"),
        ]
        # Bound concurrency so external probes do not overwhelm the 4 CPU bot.
        semaphore = asyncio.Semaphore(5)
        async def guarded_probe(name, url):
            async with semaphore:
                return await probe(name, url)
        report["providers"] = await asyncio.gather(*(guarded_probe(*pair) for pair in urls))
        report["default_movie_portals"] = list(movies.get_persian_mirrors())
        report["disabled_default_movie_portals"] = dict(movies.DISABLED_DEFAULT_PORTALS)
        save()
        for row in report["providers"]:
            print(json.dumps(row, ensure_ascii=True), flush=True)
        if providers_only:
            await close_http_pools()
            return report

        from core.sections import all_module_names
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey

        class Capture:
            def __init__(self):
                self.texts = []
                self.markups = []
                self.from_user = SimpleNamespace(id=900001)
                self.chat = SimpleNamespace(id=900001)
                self.text = ""
                self.photo = None
                self.caption = None

            async def answer(self, text, **kwargs):
                self.texts.append(text)
                self.markups.append(kwargs.get("reply_markup"))
                return self

            async def edit_text(self, text, **kwargs):
                return await self.answer(text, **kwargs)

            async def delete(self):
                return True

        async def entries():
            storage = MemoryStorage()
            rows = []
            handlers = [h for name in all_module_names()
                        for h in importlib.import_module(f"modules.{name}.handler").router.callback_query.handlers]
            from core.handlers import router as core_router
            handlers.extend(core_router.callback_query.handlers)
            try:
                for index, name in enumerate(all_module_names()):
                    message = Capture()
                    context = FSMContext(storage, StorageKey(bot_id=1, chat_id=900001, user_id=900001 + index))
                    await importlib.import_module(f"modules.{name}.handler").open_tool(message, context)
                    assert any("کاربرد:" in text and "خروجی:" in text for text in message.texts), name
                    callbacks = []
                    for markup in message.markups:
                        for row in getattr(markup, "inline_keyboard", ()):
                            for button in row:
                                assert button.style is None, (name, button.text)
                                if button.callback_data:
                                    assert len(button.callback_data.encode()) <= 64
                                    matched = False
                                    for registered in handlers:
                                        passes, _ = await registered.check(SimpleNamespace(data=button.callback_data), raw_state=await context.get_state())
                                        if passes:
                                            matched = True
                                            break
                                    assert matched, f"Unbound callback in {name}: {button.callback_data}"
                                    callbacks.append(button.callback_data)
                        for row in getattr(markup, "keyboard", ()):
                            for button in row:
                                assert button.text in ("🔙 بازگشت", "🏠 منوی اصلی"), (name, button.text)
                    rows.append({"module": name, "messages": len(message.texts), "callbacks": callbacks,
                                 "state": await context.get_state()})
                assert len(rows) == 19, len(rows)
                return rows
            finally:
                await storage.close()
        await check("all_19_entry_handlers_captured_transport", entries)

        from PIL import Image, ImageDraw
        image = root / "input.png"
        im = Image.new("RGB", (96, 64), "navy")
        ImageDraw.Draw(im).rectangle((10, 10, 80, 50), fill="orange")
        im.save(image)
        textfile = root / "input.txt"
        textfile.write_text("Chanteh live audit\n" * 500, encoding="utf-8")
        audio = root / "input.wav"
        import numpy as np
        rng = np.random.default_rng(42)
        t = np.arange(48000 * 3) / 48000
        data = np.clip(.25 * np.sin(2 * np.pi * 330 * t) + .03 * rng.standard_normal(t.size), -.99, .99)
        with wave.open(str(audio), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(48000)
            stream.writeframes((data * 32767).astype(np.int16).tobytes())
        video = root / "input.mp4"
        subprocess.run([tool("ffmpeg"), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=blue:s=160x120:d=1",
                        "-i", str(audio), "-c:v", "libx264", "-c:a", "aac", "-shortest", str(video)], check=True, timeout=30)

        async def converter():
            from modules.converter import service
            paths = await service.convert("pdf", image, root / "converter")
            assert paths and all(p.is_file() and p.stat().st_size for p in paths)
            return [{"name": p.name, "bytes": p.stat().st_size} for p in paths]

        async def archiver():
            from modules.archiver import service
            archive = await service.make_archive([textfile], root / "packed.zip", "zip")
            paths = await service.extract(archive, root / "unpacked")
            assert any(p.read_bytes() == textfile.read_bytes() for p in paths)
            return {"archive_bytes": archive.stat().st_size, "restored_files": len(paths)}

        async def qr():
            from modules.qrcode_tool import service
            output_path = service.generate_qr("Chanteh real container audit", root / "qr")
            decoded = service.decode_qr(output_path)
            assert "Chanteh real container audit" in decoded
            return {"decoded": decoded}

        async def optimize():
            from modules.web_optimizer import service
            result = await service.optimize_single(image, root / "web")
            assert result.out_path.is_file()
            return {"bytes": result.new_bytes, "format": result.effective_format}

        async def image_quality():
            from modules.image_quality import service
            output_path, info = await service.change_quality(image, root / "image", "enhance")
            assert (info.width, info.height) == (192, 128), (info.width, info.height, info.engine)
            service.unload_models()
            return {"bytes": output_path.stat().st_size, "engine": info.engine, "dimensions": [info.width, info.height]}

        async def video_quality():
            from modules.video_quality import service
            output_path, info = await service.change_quality(video, root / "video", "240")
            assert output_path.stat().st_size and info.height == 240
            return {"bytes": output_path.stat().st_size, "dimensions": [info.width, info.height]}

        async def audio_quality():
            from modules.audio_quality import service
            output_path, info = await service.enhance_audio(audio, root / "audio")
            assert output_path.stat().st_size > 0
            return {"bytes": output_path.stat().st_size, "fallback": info.used_fallback}

        async def noise():
            from modules.noise_cancelling import service
            result = await service.cancel_noise(audio, root / "noise", "natural")
            assert result.output_path.is_file()
            service.unload_models()
            return {"engine": result.engine, "bytes": result.output_path.stat().st_size}

        async def voice():
            # Real inference on declared synthetic audio checks runtime, not speech accuracy.
            from modules.voice_to_text import service
            try:
                result = await service.transcribe_rich(audio, root / "voice", "en")
                assert result["text"] == "", f"Non-speech generated invented text: {result['text']}"
                from modules.downloader.resolver import download_binary
                speech_url = "https://raw.githubusercontent.com/openai/whisper/main/tests/jfk.flac"
                sample_attempts = []
                import aiohttp
                for attempt in range(2):
                    try:
                        speech = await download_binary(speech_url, root / "spoken.flac", max_bytes=2_000_000)
                        sample_attempts.append({"attempt": attempt + 1, "status": "complete", "bytes": speech.stat().st_size})
                        break
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        sample_attempts.append({"attempt": attempt + 1, "status": "failed", "error_type": type(exc).__name__, "error": str(exc)})
                        print(json.dumps({"check": "voice_sample_download_attempt", **sample_attempts[-1]}, ensure_ascii=True), flush=True)
                        if attempt == 1:
                            raise
                spoken = await service.transcribe_rich(speech, root / "spoken", "en")
                assert "ask" in spoken["text"].lower() and "country" in spoken["text"].lower(), spoken
                return {"non_speech_result": result, "real_speech_url": speech_url, "speech_bytes": speech.stat().st_size,
                        "sample_download_attempts": sample_attempts, "speech_result": spoken,
                        "scope": "real CPU inference; generated tone is explicitly non-speech"}
            finally:
                service.unload_model()

        async def translate():
            from modules.translator import service
            result = await service.translate_text("Hello, how are you?", "fa")
            assert result and result != "Hello, how are you?"
            return {"translation": result}

        async def links():
            from modules.link_maker import service
            token, url = await service.create_link(900001, [{"item_type": "text", "text_content": "audit input"}], title="Audit")
            status, restored = await service.resolve_link_for_delivery(token)
            assert status == "ok" and restored
            return {"created": url, "resolved": status, "database": "isolated"}

        async def support():
            from modules.support import service
            result = await service.submit_ticket(900001, "audit", "Isolated live audit ticket")
            assert result[0] == "ok" and result[1] > 0
            return {"result": result, "database": "isolated"}

        async def crypto():
            from modules.crypto import service
            result = await service.get_quote("BTC", force=True)
            assert result and result.price_usd > 0, "All BTC live sources returned no usable quote"
            return {"usd": result.price_usd, "source": result.source, "toman_rate": result.toman_per_usd}

        async def crypto_chart_metals():
            from modules.crypto import chart_renderer, service
            history = await service.fetch_coin_history("BTC", days=7, force=True)
            assert history and len(history[0]) > 1, "No real historical price points available"
            chart = chart_renderer.render_coin_history_chart_image("BTC", history[0], history[1], root / "btc.png")
            metals = await service.get_metals_and_gold(force=True)
            assert metals.items, "No usable live metals quotes"
            return {"chart_bytes": chart.stat().st_size, "chart_points": len(history[0]),
                    "chart_source": history[1], "metals": list(metals.items)}

        async def music():
            from modules.music_finder import service
            result = await service.search_by_text("Imagine John Lennon")
            assert result and result.get("title"), "Live song search returned no result"
            return {"title": result["title"], "artist": result.get("artist"), "links": result.get("links")}

        async def tracker():
            from modules.tracker import service
            title, posts = await service.fetch_rss_feed("https://blog.python.org/feeds/posts/default?alt=rss")
            assert posts, "RSS fetched but zero entries were parsed"
            return {"title": title, "posts": len(posts)}

        async def movie():
            movies.clear_http_cache()
            count = await movies.warm_trending_once(race_deadline_s=3)
            result = await movies.search_titles("Interstellar")
            assert result, f"Live metadata search empty; trending count={count}"
            assert count > 0, "All real trending providers unavailable"
            return {"trending": count, "search_titles": [item.title_en or item.title_fa for item in result],
                    "provider_failures": movies.provider_failures()}

        async def movie_release(mode):
            result = await movies.search_titles("Interstellar", censorship=mode)
            assert result, f"No real movie metadata for {mode}"
            title = next((item for item in result if item.title_en == "Interstellar"), result[0])
            enriched = await movies.enrich_title(title, censorship=mode, include_sizes=True)
            sources = [source for source in movies.filter_sources_by_censorship(enriched.sources, mode) if source.is_direct_media]
            verified = await asyncio.gather(*(movies.verify_media_source(source, timeout_s=6) for source in sources[:6]))
            verified = [source for source in verified if source is not None]
            details = {"requested_version": mode, "title": enriched.title_en,
                       "parsed_sources": len(sources), "verified_sources": [source.to_dict() for source in verified],
                       "provider_failures": movies.provider_failures(), "telegram_movie_transfer": "not asserted"}
            assert verified, details
            from utils.file_utils import get_max_bypass_bytes
            selected = verified[0]
            if selected.size_bytes > get_max_bypass_bytes():
                fallback, fallback_status = await movies.resolve_delivery_fallback(enriched, selected, max_bytes=get_max_bypass_bytes())
                assert fallback is not None, details
                details["delivery_fallback"] = {"status": fallback_status, "source": fallback.to_dict()}
            return details

        async def anime():
            result = await movies.fetch_kitsu_anime("Naruto")
            assert result and all("انیمه" in item.genres for item in result), "Kitsu returned no anime metadata"
            return {"titles": [{"title": item.title_en, "kind": item.kind} for item in result],
                    "provider": "Kitsu", "scope": "real anime metadata, including series and animated films"}

        async def wikipedia():
            start = time.perf_counter()
            first = await movies.fetch_wikipedia_fa("Interstellar")
            first_ms = round((time.perf_counter() - start) * 1000, 3)
            start = time.perf_counter()
            repeat = await movies.fetch_wikipedia_fa("Interstellar")
            assert repeat == first
            return {"metadata": first, "first_ms": first_ms, "cached_ms": round((time.perf_counter() - start) * 1000, 3),
                    "upstream_available": bool(first[0]), "fallback": "existing portal/IMDb/TVMaze/Kitsu metadata remains usable",
                    "provider_failures": movies.provider_failures()}

        async def social_downloader():
            from modules.downloader import service
            url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
            paths = await service.download(url, "youtube", "360", root / "youtube")
            assert paths and all(path.is_file() and path.stat().st_size for path in paths)
            return {"url": url, "files": [{"name": path.name, "bytes": path.stat().st_size} for path in paths]}

        async def file_splitting():
            import hashlib
            from utils import limit_bypass
            from utils.tg_files import send_path
            source = root / "large-binary.zip"
            with source.open("wb") as stream:
                for _ in range(51):
                    stream.write(b"CHNTEH01" * (1024 * 1024 // 8))
            parts = limit_bypass.split_file_to_chunks(source, root / "parts")
            digest = hashlib.sha256()
            for part in parts:
                with part.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
            with source.open("rb") as stream:
                original_hash = hashlib.file_digest(stream, "sha256").hexdigest()
            assert digest.hexdigest() == original_hash and len(parts) == 2
            for part in parts:
                part.unlink()
            class Transport:
                def __init__(self):
                    self.from_user = SimpleNamespace(id=999, is_bot=True)
                    self.chat = SimpleNamespace(id=900001)
                    self.sent_bytes = 0
                    self.parts = 0
                async def answer(self, text, **kwargs):
                    for session_id, session in list(limit_bypass._ACTIVE_SESSIONS.items()):
                        assert session.user_id == 900001
                        limit_bypass.confirm_next(session_id, 900001)
                    return SimpleNamespace(delete=self.delete)
                async def answer_document(self, document, **kwargs):
                    self.sent_bytes += Path(document.path).stat().st_size
                    self.parts += 1
                    return SimpleNamespace(document=SimpleNamespace(file_id="captured-part"), delete=self.delete)
                async def delete(self):
                    return True
            transport = Transport()
            file_id, _ = await send_path(transport, source)
            assert not file_id and transport.sent_bytes == source.stat().st_size and transport.parts == 2
            assert not limit_bypass._ACTIVE_SESSIONS
            return {"bytes": source.stat().st_size, "parts": transport.parts, "reassembled_sha256": original_hash,
                    "ownership": "human chat ID from bot callback", "transport": "captured; no Telegram upload asserted"}

        async def telegram_read_only():
            from aiogram import Bot
            from main import build_session
            async with Bot(settings.bot_token, session=build_session()) as bot:
                identity = await bot.get_me()
            return {"username": identity.username, "operation": "getMe only; no messages or test database writes"}

        async def fetch():
            from modules.file_fetcher import catalog
            from modules.file_fetcher import service
            result = await catalog.search_software("7zip 24.09 Windows x64")
            assert result["items"], result["issues"]
            item = result["items"][0]
            path = await service.download_file(item["url"], root / "fetch")
            actual_hash = await service.verify_download(path, item)
            from utils import clam
            status, detail = await clam.scan_file(path)
            assert status == "clean", f"ClamAV {status}: {detail}"
            return {"item": item, "download_bytes": path.stat().st_size, "sha256": actual_hash, "scan": status,
                    "issues": result["issues"], "telegram_delivery": "not asserted"}

        async def software_platforms():
            from modules.file_fetcher import catalog
            rows = []
            for query in ("Godot 4.3 Windows x64", "VLC 3.0.21 macOS arm64", "Termux 0.118.0 Android", "Godot 4.3 Linux x64", "Mindustry 146 Windows x64", "F-Droid 2.0.3 Android"):
                result = await catalog.search_software(query)
                assert result["items"], {"query": query, "issues": result["issues"]}
                rows.append({"query": query, "item": result["items"][0], "issues": result["issues"]})
            missing = await catalog.search_software("Godot 0.0.0 Windows")
            assert not missing["items"], "Missing version must never fall back to newest release"
            return {"matched": rows, "unavailable_exact_version": missing}

        async def game_download():
            from modules.file_fetcher import catalog, service
            from utils import clam
            result = await catalog.search_software("Mindustry 146 Windows x64")
            assert result["items"], result
            item = result["items"][0]
            path = await service.download_file(item["url"], root / "game")
            try:
                digest = await service.verify_download(path, item)
                scan, detail = await clam.scan_file(path)
                assert scan == "clean", {"scan": scan, "detail": detail}
                return {"query": result["query"], "item": item, "download_bytes": path.stat().st_size,
                        "sha256": digest, "publisher_checksum_available": bool(item.get("sha256")),
                        "scan": scan, "telegram_delivery": "not asserted", "issues": result["issues"]}
            finally:
                path.unlink(missing_ok=True)

        async def downloader():
            from modules.downloader import resolver
            path = await resolver.download_binary("https://raw.githubusercontent.com/python/cpython/v3.12.0/LICENSE", root / "download-license.txt")
            assert path.stat().st_size > 1000
            return {"download_bytes": path.stat().st_size, "scope": "direct download; social network extraction separately limited"}

        async def quality():
            from modules.quality import handler, service
            from modules.image_quality import handler as image_handler
            storage = MemoryStorage()
            context = FSMContext(storage, StorageKey(bot_id=1, chat_id=900001, user_id=900001))
            message = Capture()
            await handler.open_tool(message, context)
            await handler.choose_photo(message, context)
            state = await context.get_state()
            assert state == image_handler.ImageQualitySG.waiting_image.state
            await storage.close()
            return {"state": state, "scope": "real handler/state routing with captured transport"}

        try:
            for name, job, timeout in (
                ("converter", converter, 60), ("archiver", archiver, 60), ("qrcode_tool", qr, 30),
                ("web_optimizer", optimize, 30), ("image_quality", image_quality, 90),
                ("video_quality", video_quality, 60), ("audio_quality", audio_quality, 60),
                ("noise_cancelling", noise, 90), ("voice_to_text", voice, 180),
                ("translator", translate, 50), ("link_maker", links, 20), ("support", support, 20),
                ("crypto", crypto, 40), ("music_finder", music, 50), ("tracker", tracker, 30),
                ("movies", movie, 30),
                ("movies_censored_verified_media", lambda: movie_release("censored"), 45),
                ("movies_uncensored_verified_media", lambda: movie_release("uncensored"), 45),
                ("movies_anime_kitsu", anime, 15), ("movies_wikipedia_cache", wikipedia, 10),
                ("file_fetcher", fetch, 120), ("downloader", downloader, 30),
                ("quality", quality, 20), ("version_specific_platform_lookup", software_platforms, 180),
                ("version_specific_game_download_and_scan", game_download, 180),
                ("crypto_real_history_chart_and_metals", crypto_chart_metals, 60),
                ("youtube_real_video_download", social_downloader, 210),
                ("telegram_bot_api_identity", telegram_read_only, 30),
                ("large_file_lossless_split_and_delivery_handler", file_splitting, 30),
            ):
                await check(name, job, timeout)
        finally:
            await close_http_pools()
            save()
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--providers-only", action="store_true")
    args = parser.parse_args()
    results = asyncio.run(audit(args.output, providers_only=args.providers_only))
    failed = sum(row["status"] == "fail" for row in results["checks"])
    print(f"LIVE_AUDIT checks={len(results['checks'])} passed={len(results['checks'])-failed} failed={failed}", flush=True)
    sys.exit(1 if failed else 0)

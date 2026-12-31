"""Chanteh entry point."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from pathlib import Path
import socket
import sys

_SRC_DIR = str(Path(__file__).resolve().parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

if sys.platform != "win32":
    try:
        import uvloop

        uvloop.install()
        _UVLOOP_ACTIVE = True
    except Exception:
        _UVLOOP_ACTIVE = False
else:
    _UVLOOP_ACTIVE = False

try:
    import orjson as _orjson

    def _fast_json_dumps(obj: object) -> str:
        return _orjson.dumps(obj).decode("utf-8")

    _fast_json_loads = _orjson.loads
    _ORJSON_ACTIVE = True
except Exception:
    _fast_json_dumps = json.dumps
    _fast_json_loads = json.loads
    _ORJSON_ACTIVE = False

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.strategy import FSMStrategy

from core.config import TEMP_DIR, TOOLS, apply_environment, settings
from core.handlers import router as core_router
from core.middlewares import AccessAndThrottleMiddleware, ErrorMiddleware, UserTrackingMiddleware
from core.sections import all_module_names
from database import db
from utils.instance_lock import DuplicateInstanceError, InstanceLock
from utils.logger import setup_logging
from utils.temp_cleaner import clean_once, cleaner_loop
from utils.typography import TidyOutgoingMiddleware


def build_dispatcher() -> Dispatcher:
    from core.group_support import GroupInteractionMiddleware
    dp = Dispatcher(storage=MemoryStorage(), fsm_strategy=FSMStrategy.USER_IN_TOPIC)
    dp.update.outer_middleware(ErrorMiddleware())
    dp.message.outer_middleware(GroupInteractionMiddleware())
    dp.callback_query.outer_middleware(GroupInteractionMiddleware())
    access_mw = AccessAndThrottleMiddleware()
    dp.message.outer_middleware(access_mw)
    dp.callback_query.outer_middleware(access_mw)
    dp.message.outer_middleware(UserTrackingMiddleware())
    dp.callback_query.outer_middleware(UserTrackingMiddleware())
    module_names = all_module_names()
    routers = [core_router] + [importlib.import_module(f"modules.{n}.handler").router for n in module_names]
    for r in routers:
        r._parent_router = None  # allow rebuilding the dispatcher (tests / restarts)
        dp.include_router(r)
    return dp


def build_session() -> AiohttpSession:
    """Telegram session; honours optional PROXY_URL, uses IPv4-first Keep-Alive pooling + orjson, and tidies outgoing text."""
    kwargs: dict = {
        "timeout": 600,
        "limit": 64,
        "json_loads": _fast_json_loads,
        "json_dumps": _fast_json_dumps,
    }
    if settings.proxy_url:
        kwargs["proxy"] = settings.proxy_url
    session = AiohttpSession(**kwargs)
    if not settings.proxy_url and isinstance(getattr(session, "_connector_init", None), dict):
        session._connector_init.setdefault("family", socket.AF_INET)
        session._connector_init.setdefault("ttl_dns_cache", 300)
        session._connector_init.setdefault("keepalive_timeout", 60)
    session.middleware(TidyOutgoingMiddleware())
    from core.group_support import GroupOutgoingMiddleware
    session.middleware(GroupOutgoingMiddleware())
    return session


async def _health_handler(_request: web.Request) -> web.Response:
    from engines.registry import engine_inventory
    from utils.queue_manager import get_manager
    try:
        async with asyncio.timeout(1.0):
            db_ready = await db._scalar("SELECT 1") == 1
    except Exception:
        db_ready = False
    queue = get_manager()
    inv = engine_inventory()
    return web.json_response(
        {
            "status": "ok" if db_ready else "degraded",
            "service": "chanteh-hub",
            "db": "turso" if db.is_turso_enabled() else "sqlite",
            "ui_preview_mode": settings.ui_preview_mode,
            "uvloop": _UVLOOP_ACTIVE,
            "orjson": _ORJSON_ACTIVE,
            "engines": {
                "translate_offline_pairs": inv["translation"]["offline_pairs"],
                "rapidocr": inv["ocr"]["rapidocr_ready"],
                "whisper_models": inv["stt"]["staged_models"],
                "tinyasr_ready": inv["tinyasr"]["ready"],
                "tinyasr_models": inv["tinyasr"].get("models_available", []),
                "tinyasr_fa_pack": inv["tinyasr"].get("fa_pack_ready", False),
                "tinyasr_en_fa_pack": inv["tinyasr"].get("en_fa_pack_ready", False),
                "yt_dlp": inv["downloader"]["yt_dlp_version"],
            },
            "queue": {"active": queue.active_jobs, "waiting": queue.waiting_jobs, "limit": queue.limit},
        }, status=200 if db_ready else 503,
    )


async def start_health_server(port: int, host: str = "0.0.0.0") -> tuple[web.AppRunner, int]:
    """Serve readiness and the modular Mini App on the existing HTTP listener."""
    from miniapp.routes import register_miniapp

    app = web.Application()
    app.router.add_get("/", _health_handler)
    app.router.add_get("/health", _health_handler)
    register_miniapp(app)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    bound_port = int(site._server.sockets[0].getsockname()[1]) if site._server and site._server.sockets else port
    return runner, bound_port


async def main() -> None:
    log = setup_logging()
    if not settings.bot_token:
        raise SystemExit("BOT_TOKEN is not set. Fill it in .env first.")
    lock = InstanceLock()
    try:
        lock.acquire()
    except DuplicateInstanceError as exc:
        log.error("%s", exc)
        raise SystemExit(str(exc)) from exc
    apply_environment()
    for name, path in TOOLS.items():
        log.info("tool %-9s %s", name, path or "MISSING")
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    cleaned_boot = clean_once(TEMP_DIR, max_age=300)
    if cleaned_boot:
        log.info("Startup temp sweep removed %d stale item(s)", cleaned_boot)

    await db.init_db()
    log.info("Database backend: %s", "turso" if db.is_turso_enabled() else "sqlite")
    port = settings.port or int(os.getenv("PORT") or 0)
    health_runner: web.AppRunner | None = None
    if port > 0:
        health_runner, bound_port = await start_health_server(port)
        log.info("HTTP server listening on 0.0.0.0:%d (/health, /miniapp, /api/market)", bound_port)

    bot = Bot(settings.bot_token, session=build_session(), default=DefaultBotProperties(parse_mode="HTML"))
    dp = build_dispatcher()
    cleaner = (
        None
        if settings.ui_preview_mode
        else asyncio.create_task(cleaner_loop(max_age=settings.temp_max_age_seconds, interval=300))
    )
    backup_task = None
    movies_warmer = None
    if not settings.ui_preview_mode:
        from modules.movies import runtime as movies_runtime
        from utils.db_backup import backup_loop

        backup_task = asyncio.create_task(backup_loop(bot, interval_hours=24.0))
        movies_warmer = asyncio.create_task(movies_runtime.trending_warmer_loop())
    log.info("Chanteh starting (proxy=%s, ui_preview_mode=%s)", "configured" if settings.proxy_url else "none", settings.ui_preview_mode)
    try:
        backoff = 3
        while True:
            try:
                await dp.start_polling(bot)
                break
            except TelegramNetworkError as exc:
                log.warning("Telegram startup network hiccup (%s); retrying in %ss...", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
    finally:
        for bg_task in (cleaner, backup_task, movies_warmer):
            if bg_task is not None:
                bg_task.cancel()
                await asyncio.gather(bg_task, return_exceptions=True)
        if health_runner is not None:
            await health_runner.cleanup()
        from utils.http import close_http_pools
        from utils.model_lifecycle import model_lifecycle

        model_lifecycle.unload_all()
        await close_http_pools()
        await bot.session.close()
        lock.release()


if __name__ == "__main__":
    asyncio.run(main())

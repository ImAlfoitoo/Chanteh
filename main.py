"""Chanteh entry point."""
from __future__ import annotations

import asyncio
import importlib
import os

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.memory import MemoryStorage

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
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(ErrorMiddleware())
    access_mw = AccessAndThrottleMiddleware()
    dp.message.outer_middleware(access_mw)
    dp.callback_query.outer_middleware(access_mw)
    dp.message.outer_middleware(UserTrackingMiddleware())
    module_names = all_module_names()
    routers = [core_router] + [importlib.import_module(f"modules.{n}.handler").router for n in module_names]
    for r in routers:
        r._parent_router = None  # allow rebuilding the dispatcher (tests / restarts)
        dp.include_router(r)
    return dp


def build_session() -> AiohttpSession:
    """Telegram session; honours optional PROXY_URL (http/https/socks5) and tidies every outgoing text."""
    kwargs = {"timeout": 600}
    if settings.proxy_url:
        kwargs["proxy"] = settings.proxy_url
    session = AiohttpSession(**kwargs)
    session.middleware(TidyOutgoingMiddleware())
    return session


async def _health_handler(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "ok",
            "service": "chanteh-hub",
            "db": "turso" if db.is_turso_enabled() else "sqlite",
            "ui_preview_mode": settings.ui_preview_mode,
        }
    )


async def start_health_server(port: int, host: str = "0.0.0.0") -> tuple[web.AppRunner, int]:
    """Bind an async HTTP /health endpoint on $PORT for Render/PaaS readiness & keepalive pings."""
    app = web.Application()
    app.router.add_get("/", _health_handler)
    app.router.add_get("/health", _health_handler)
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

    port = settings.port or int(os.getenv("PORT") or 0)
    health_runner: web.AppRunner | None = None
    if port > 0:
        health_runner, bound_port = await start_health_server(port)
        log.info("Health server listening on 0.0.0.0:%d (/health)", bound_port)

    await db.init_db()
    log.info("Database backend: %s", "turso" if db.is_turso_enabled() else "sqlite")
    bot = Bot(settings.bot_token, session=build_session(), default=DefaultBotProperties(parse_mode="HTML"))
    dp = build_dispatcher()
    cleaner = (
        None
        if settings.ui_preview_mode
        else asyncio.create_task(cleaner_loop(max_age=settings.temp_max_age_seconds, interval=300))
    )
    log.info("Chanteh starting (proxy=%s, ui_preview_mode=%s)", settings.proxy_url or "none", settings.ui_preview_mode)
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
        if cleaner is not None:
            cleaner.cancel()
            await asyncio.gather(cleaner, return_exceptions=True)
        if health_runner is not None:
            await health_runner.cleanup()
        from utils.model_lifecycle import model_lifecycle

        model_lifecycle.unload_all()
        await bot.session.close()
        lock.release()


if __name__ == "__main__":
    asyncio.run(main())

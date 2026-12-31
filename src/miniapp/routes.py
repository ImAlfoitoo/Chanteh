"""Shared static shell and section registration (Market + Interactive Tools & Deploy Hub)."""
from pathlib import Path

from aiohttp import web

from miniapp.tools_api import register_tools_routes
from modules.crypto.market import register_market_routes

STATIC_DIR = Path(__file__).resolve().parent / "static"


async def index(_request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / "index.html", headers={
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' https://telegram.org; "
            # Telegram's SDK appends an empty style element inside embedded Web Apps.
            # Permit only that exact empty content; substantive inline CSS stays blocked.
            "style-src 'self' 'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU='; "
            "font-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
        ),
    })


def register_miniapp(app: web.Application) -> None:
    app.router.add_get("/miniapp", index)
    app.router.add_get("/miniapp/", index)
    app.router.add_static("/miniapp/assets/", STATIC_DIR, show_index=False)
    register_market_routes(app)
    register_tools_routes(app)

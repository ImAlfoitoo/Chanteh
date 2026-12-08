"""Section sub-agents: every main-menu section owns an isolated pipeline of modules (handler + service each).

A "sub-agent" here is an independent module pipeline (its own FSM states, inline menus and backend service)
so no section ever shares a generic/broken menu with another one:

* tools   -> one module per tool (downloader, file_fetcher, converter, archiver, quality hub + 3 sub-tools,
             music_finder, qrcode_tool, voice_to_text, translator, link_maker, noise_cancelling)
* crypto  -> `crypto` (live prices, metals, gainers, 34 coins)
* support -> `support` (tickets stored in SQLite, admin replies, FAQ)
* movies  -> `movies` (interactive UI prototype: search, seasons, trailers, follow tracker, watch history)
* gift    -> `gift` (interactive UI prototype: gift codes, HTML mini-site templates, SMS & voice greeting)
* tracker -> `tracker` (frontend-only UI prototype: smart multi-platform source tracker & feed)
"""
from __future__ import annotations

from dataclasses import dataclass

from core.keyboards import BTN_CRYPTO, BTN_GIFT, BTN_MOVIES, BTN_SUPPORT, BTN_TOOLS, BTN_TRACKER, EXTRA_MODULE_ROUTERS, TOOL_LABELS


@dataclass(frozen=True)
class SectionAgent:
    key: str
    entry_button: str
    modules: tuple[str, ...]
    summary: str


_TOOL_SUBMODULES = tuple(m for m in EXTRA_MODULE_ROUTERS if m not in ("crypto", "support", "movies", "gift", "tracker"))

SECTIONS: tuple[SectionAgent, ...] = (
    SectionAgent("tools", BTN_TOOLS, tuple(TOOL_LABELS) + _TOOL_SUBMODULES, "ابزارهای رسانه، فایل و متن"),
    SectionAgent("crypto", BTN_CRYPTO, ("crypto",), "قیمت لحظه‌ای ارز دیجیتال، فلزات و بازار"),
    SectionAgent("support", BTN_SUPPORT, ("support",), "ثبت و پیگیری درخواست پشتیبانی"),
    SectionAgent("movies", BTN_MOVIES, ("movies",), "جستجو، دنبال کردن و آرشیو فیلم، سریال و انیمه"),
    SectionAgent("gift", BTN_GIFT, ("gift",), "ساخت و ثبت کد هدیه، مینی‌سایت اختصاصی، اس‌ام‌اس و تماس سخنگو"),
    SectionAgent("tracker", BTN_TRACKER, ("tracker",), "رصد هوشمند شبکه‌های اجتماعی، تلگرام و وب‌سایت‌ها"),
)


def all_module_names() -> list[str]:
    """Every module that must be mounted on the dispatcher (stable order, no duplicates)."""
    seen: list[str] = []
    for section in SECTIONS:
        for name in section.modules:
            if name not in seen:
                seen.append(name)
    return seen

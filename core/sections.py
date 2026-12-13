"""Section sub-agents: every main-menu section owns an isolated pipeline of modules (handler + service each).

A "sub-agent" here is an independent module pipeline (its own FSM states, inline menus and backend service)
so no section ever shares a generic/broken menu with another one:

* tools   -> one module per tool (downloader, file_fetcher, converter, archiver, quality hub + 3 sub-tools,
             music_finder, qrcode_tool, voice_to_text, translator, link_maker, noise_cancelling)
* crypto  -> `crypto` (live prices, metals, gainers, 34 coins)
* support -> `support` (tickets stored in SQLite, admin replies, FAQ)
 * movies  -> `movies` (live discovery, combined filters, version choice, seasons and Telegram delivery)
* tracker -> `tracker` (live SQLite WAL + FTS5 source tracker: t.me/s/, RSS/Atom, websites, public TG search & alerts)
"""
from __future__ import annotations

from dataclasses import dataclass

from core.keyboards import BTN_CRYPTO, BTN_MOVIES, BTN_SUPPORT, BTN_TOOLS, BTN_TRACKER, EXTRA_MODULE_ROUTERS, TOOL_LABELS


@dataclass(frozen=True)
class SectionAgent:
    key: str
    entry_button: str
    modules: tuple[str, ...]
    summary: str


_TOOL_SUBMODULES = tuple(m for m in EXTRA_MODULE_ROUTERS if m not in ("crypto", "support", "movies", "tracker"))

SECTIONS: tuple[SectionAgent, ...] = (
    SectionAgent("tools", BTN_TOOLS, tuple(TOOL_LABELS) + _TOOL_SUBMODULES, "ابزارهای رسانه، فایل و متن"),
    SectionAgent("crypto", BTN_CRYPTO, ("crypto",), "قیمت لحظه‌ای ارز دیجیتال، فلزات و بازار"),
    SectionAgent("support", BTN_SUPPORT, ("support",), "ثبت و پیگیری درخواست پشتیبانی"),
    SectionAgent("movies", BTN_MOVIES, ("movies",), "جستجو، دنبال کردن و آرشیو فیلم، سریال و انیمه"),
    SectionAgent("tracker", BTN_TRACKER, ("tracker",), "رصد هوشمند کانال‌های تلگرام، فیدهای RSS و وب‌سایت‌ها با جستجوی دقیق"),
)


def all_module_names() -> list[str]:
    """Every module that must be mounted on the dispatcher (stable order, no duplicates)."""
    seen: list[str] = []
    for section in SECTIONS:
        for name in section.modules:
            if name not in seen:
                seen.append(name)
    return seen

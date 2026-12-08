"""Persian reply keyboards — strict color rule: color ONLY on Home (danger) and Back (primary)."""
from __future__ import annotations

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

BTN_TOOLS = "🧰 ابزارها"
BTN_CRYPTO = "💎 ارز دیجیتال / Crypto"
BTN_SUPPORT = "💬 پشتیبانی"
BTN_MOVIES = "🎬 فیلم و سریال"
BTN_GIFT = "🎁 هدیه"
BTN_TRACKER = "🔔 رصدگر هوشمند"
BTN_CHANNEL = BTN_TRACKER  # backwards-compatible alias for legacy imports
BTN_BACK = "🏠 منوی اصلی"  # back to main menu (red)
BTN_PREV = "🔙 بازگشت"  # back one step (blue)

COMING_SOON_MAIN_BTNS: frozenset[str] = frozenset()

# module key -> button label (order = menu order, 2 columns x 5 exact balanced rows, 10 unique leading emojis)
TOOL_LABELS: dict[str, str] = {
    "downloader": "⬇️ دانلودر / Downloader",
    "file_fetcher": "📦 دریافت فایل / File Fetcher",
    "converter": "🔄 تبدیل فرمت / Converter",
    "archiver": "🗜 آرشیو و فشرده‌سازی / Archive",
    "quality": "✨ کیفیت / Quality",
    "music_finder": "🎧 موزیک‌یاب / Music Finder",
    "qrcode_tool": "🔳 QR Code",
    "voice_to_text": "🎙 صوت به متن",
    "translator": "🌐 ترجمه هوشمند / Translator",
    "link_maker": "🔗 لینکسازی / Link Maker",
}

# Sub-tools & main-menu feature modules mounted alongside TOOL_LABELS
EXTRA_MODULE_ROUTERS: tuple[str, ...] = (
    "web_optimizer",
    "image_quality",
    "video_quality",
    "audio_quality",
    "noise_cancelling",
    "crypto",
    "support",
    "movies",
    "gift",
    "tracker",
)

# texts that must always reach the core/menu handlers, never be eaten as user input
MENU_TEXTS: frozenset[str] = frozenset(
    {BTN_TOOLS, BTN_SUPPORT, BTN_CRYPTO, BTN_MOVIES, BTN_GIFT, BTN_TRACKER, BTN_BACK, BTN_PREV, *COMING_SOON_MAIN_BTNS, *TOOL_LABELS.values()}
)


def _btn(t: str, style: str | None = None) -> KeyboardButton:
    if style:
        return KeyboardButton(text=t, style=style)
    return KeyboardButton(text=t)


def nav_row(*, include_prev: bool = True) -> list[KeyboardButton]:
    """Standard colored navigation row: ONLY Back (primary/blue) and Home (danger/red) are colored."""
    if include_prev:
        return [_btn(BTN_PREV, style="primary"), _btn(BTN_BACK, style="danger")]
    return [_btn(BTN_BACK, style="danger")]


def grid(
    labels: list[str],
    cols: int = 2,
    nav: bool = True,
    *,
    placeholder: str | None = None,
) -> ReplyKeyboardMarkup:
    """Clean neutral reply keyboard grid; ONLY Back and Home navigation buttons carry color."""
    rows = [[_btn(t) for t in labels[i:i + cols]] for i in range(0, len(labels), cols)]
    if nav:
        rows.append(nav_row(include_prev=True))
    hint = (placeholder or ("گزینه مورد نظر را انتخاب کنید…" if labels else "فایل، متن یا لینک خود را ارسال کنید…"))[:64]
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder=hint,
    )


def main_menu() -> ReplyKeyboardMarkup:
    """6-button main menu (3x2 balanced grid, all neutral — strict color rule: color ONLY on Back/Home)."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [_btn(BTN_TOOLS), _btn(BTN_CRYPTO)],
            [_btn(BTN_SUPPORT), _btn(BTN_MOVIES)],
            [_btn(BTN_GIFT), _btn(BTN_TRACKER)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="انتخاب بخش از منو یا ارسال مستقیم لینک…",
    )


def tools_menu() -> ReplyKeyboardMarkup:
    labels = list(TOOL_LABELS.values())
    rows = [[_btn(t) for t in labels[i:i + 2]] for i in range(0, len(labels), 2)]
    rows.append(nav_row(include_prev=False))
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="ابزار مورد نظر را انتخاب کنید…",
    )

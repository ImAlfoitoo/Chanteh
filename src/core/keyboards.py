"""Persian reply keyboards — strict color rule: color ONLY on Home (danger) and Back (primary)."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, KeyboardButton, ReplyKeyboardMarkup, WebAppInfo

SITE_URL = "https://chanteh.pages.dev/"
PRICES_URL = "https://chanteh-prices.pages.dev/"


def site_button(text: str, url: str, *, private: bool) -> InlineKeyboardButton:
    if private:
        return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))
    return InlineKeyboardButton(text=text, url=url)


BTN_TOOLS = "🧰 ابزارها"
BTN_CRYPTO = "💎 ارز دیجیتال / Crypto"
BTN_SUPPORT = "💬 پشتیبانی"
BTN_MOVIES = "🎬 فیلم و سریال"
BTN_BACK = "🏠 منوی اصلی"  # back to main menu (red)
BTN_PREV = "🔙 بازگشت"  # back one step (blue)

COMING_SOON_MAIN_BTNS: frozenset[str] = frozenset()

# module key -> button label (order = menu order, 2 columns, unique leading emojis)
TOOL_LABELS: dict[str, str] = {
    "downloader": "⬇️ دانلود عکس و ویدیو",
    "file_fetcher": "📦 دریافت فایل از لینک",
    "converter": "🔄 تبدیل نوع فایل",
    "archiver": "🗜 کاهش حجم و فایل فشرده",
    "quality": "✨ بهبود عکس، صدا و ویدیو",
    "music_finder": "🎧 پیدا کردن آهنگ",
    "qrcode_tool": "🔳 ساخت و خواندن کد QR",
    "voice_to_text": "🎙 تبدیل متن",
    "translator": "🌐 ترجمه متن و فایل",
    "link_maker": "🔗 ساخت لینک و اشتراک‌گذاری",
}

NESTED_LABELS = {
    "sticker_maker": "🎭 ساخت استیکر",
    "website_host": "🌍 میزبانی وب‌سایت",
}

# Sub-tools & main-menu feature modules mounted alongside TOOL_LABELS
EXTRA_MODULE_ROUTERS: tuple[str, ...] = (
    *NESTED_LABELS,
    "web_optimizer",
    "image_quality",
    "video_quality",
    "audio_quality",
    "noise_cancelling",
    "crypto",
    "support",
    "movies",
)

# texts that must always reach the core/menu handlers, never be eaten as user input
MENU_TEXTS: frozenset[str] = frozenset(
    {BTN_TOOLS, BTN_SUPPORT, BTN_CRYPTO, BTN_MOVIES, BTN_BACK, BTN_PREV, *COMING_SOON_MAIN_BTNS,
     *TOOL_LABELS.values(), *NESTED_LABELS.values()}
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


def inline_nav_row() -> list[InlineKeyboardButton]:
    """The only colored inline navigation controls used by group pages."""
    return [
        InlineKeyboardButton(text=BTN_PREV, callback_data="gc:back", style="primary"),
        InlineKeyboardButton(text=BTN_BACK, callback_data="gc:home", style="danger"),
    ]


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
    """4-button main menu in a balanced 2x2 grid; all buttons are neutral."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [_btn(BTN_TOOLS), _btn(BTN_CRYPTO)],
            [_btn(BTN_SUPPORT), _btn(BTN_MOVIES)],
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

"""Minimal Telegram market images, rendered locally with Pillow and NumPy.

Charts connect only supplied observations. Missing history, changes and currency
rates remain explicitly unavailable; no synthetic candles or assumed prices.
"""
from __future__ import annotations

import math
from pathlib import Path
import re
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter

if TYPE_CHECKING:
    from modules.crypto.service import CoinQuote, MarketMood, MetalsSnapshot

_FONT_PERSIAN_BOLD = (
    r"C:\Windows\Fonts\tahomabd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)
_FONT_PERSIAN_REG = (
    r"C:\Windows\Fonts\tahoma.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
_FONT_DISPLAY_BOLD = (r"C:\Windows\Fonts\segoeuib.ttf", *_FONT_PERSIAN_BOLD)
_FONT_DISPLAY_REG = (r"C:\Windows\Fonts\segoeui.ttf", *_FONT_PERSIAN_REG)
_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _load_font(size: int, bold: bool = False, *, persian: bool = False):
    key = (f"{'fa' if persian else 'en'}_{'b' if bold else 'r'}", size)
    if key not in _FONT_CACHE:
        paths = (_FONT_PERSIAN_BOLD if bold else _FONT_PERSIAN_REG) if persian else (_FONT_DISPLAY_BOLD if bold else _FONT_DISPLAY_REG)
        for path in paths:
            if Path(path).is_file():
                # Shaping below supplies visual-order glyphs; BASIC avoids shaping twice on Linux.
                _FONT_CACHE[key] = ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.BASIC)
                break
        else:
            _FONT_CACHE[key] = ImageFont.load_default(size=size)
    return _FONT_CACHE[key]


# Keep contextual Persian shaping independent of platform-specific text libraries.
_PERSIAN_DIGITS_MAP = str.maketrans("0123456789%", "۰۱۲۳۴۵۶۷۸۹٪")
_ARABIC_FORMS = {
    "ء": ("\uFE80", None, None, None), "آ": ("\uFE81", "\uFE82", None, None),
    "أ": ("\uFE83", "\uFE84", None, None), "ؤ": ("\uFE85", "\uFE86", None, None),
    "إ": ("\uFE87", "\uFE88", None, None), "ئ": ("\uFE89", "\uFE8A", "\uFE8B", "\uFE8C"),
    "ا": ("\uFE8D", "\uFE8E", None, None), "ب": ("\uFE8F", "\uFE90", "\uFE91", "\uFE92"),
    "ة": ("\uFE93", "\uFE94", None, None), "ت": ("\uFE95", "\uFE96", "\uFE97", "\uFE98"),
    "ث": ("\uFE99", "\uFE9A", "\uFE9B", "\uFE9C"), "ج": ("\uFE9D", "\uFE9E", "\uFE9F", "\uFEA0"),
    "ح": ("\uFEA1", "\uFEA2", "\uFEA3", "\uFEA4"), "خ": ("\uFEA5", "\uFEA6", "\uFEA7", "\uFEA8"),
    "د": ("\uFEA9", "\uFEAA", None, None), "ذ": ("\uFEAB", "\uFEAC", None, None),
    "ر": ("\uFEAD", "\uFEAE", None, None), "ز": ("\uFEAF", "\uFEB0", None, None),
    "س": ("\uFEB1", "\uFEB2", "\uFEB3", "\uFEB4"), "ش": ("\uFEB5", "\uFEB6", "\uFEB7", "\uFEB8"),
    "ص": ("\uFEB9", "\uFEBA", "\uFEBB", "\uFEBC"), "ض": ("\uFEBD", "\uFEBE", "\uFEBF", "\uFEC0"),
    "ط": ("\uFEC1", "\uFEC2", "\uFEC3", "\uFEC4"), "ظ": ("\uFEC5", "\uFEC6", "\uFEC7", "\uFEC8"),
    "ع": ("\uFEC9", "\uFECA", "\uFECB", "\uFECC"), "غ": ("\uFECD", "\uFECE", "\uFECF", "\uFED0"),
    "ف": ("\uFED1", "\uFED2", "\uFED3", "\uFED4"), "ق": ("\uFED5", "\uFED6", "\uFED7", "\uFED8"),
    "ك": ("\uFED9", "\uFEDA", "\uFEDB", "\uFEDC"), "ل": ("\uFEDD", "\uFEDE", "\uFEDF", "\uFEE0"),
    "م": ("\uFEE1", "\uFEE2", "\uFEE3", "\uFEE4"), "ن": ("\uFEE5", "\uFEE6", "\uFEE7", "\uFEE8"),
    "ه": ("\uFEE9", "\uFEEA", "\uFEEB", "\uFEEC"), "و": ("\uFEED", "\uFEEE", None, None),
    "ى": ("\uFEEF", "\uFEF0", None, None), "ي": ("\uFEF1", "\uFEF2", "\uFEF3", "\uFEF4"),
    "پ": ("\uFB56", "\uFB57", "\uFB58", "\uFB59"), "چ": ("\uFB7A", "\uFB7B", "\uFB7C", "\uFB7D"),
    "ژ": ("\uFB8A", "\uFB8B", None, None), "ک": ("\uFB8E", "\uFB8F", "\uFB90", "\uFB91"),
    "گ": ("\uFB92", "\uFB93", "\uFB94", "\uFB95"), "ۀ": ("\uFBA4", "\uFBA5", None, None),
    "ی": ("\uFBFC", "\uFBFD", "\uFBFE", "\uFBFF"),
}
_LAM_ALEF_LIGATURES = {"آ": ("\uFEF5", "\uFEF6"), "أ": ("\uFEF7", "\uFEF8"), "إ": ("\uFEF9", "\uFEFA"), "ا": ("\uFEFB", "\uFEFC")}
_DIACRITICS = frozenset(chr(c) for c in range(0x064B, 0x0660)) | {"\u0670", "\u0640"}
_MIRROR_CHARS = {"(": ")", ")": "(", "[": "]", "]": "[", "{": "}", "}": "{", "<": ">", ">": "<"}
_PERSIAN_LETTER_RE = re.compile(r"[\u0621-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06C0\u06CC\u200C]")
_HAS_PERSIAN_LETTER_RE = _PERSIAN_LETTER_RE
_LTR_CORE = r"[+\-$€£₿]?[A-Za-z0-9\u06F0-\u06F9]+(?:[.,:/\-\u066b\u066c][A-Za-z0-9\u06F0-\u06F9]+)*[%٪]?"
_LTR_PAREN = rf"\(\s*{_LTR_CORE}(?:[ \t]+(?:&[ \t]+)?{_LTR_CORE})*\s*\)"
_LTR_MULTI = rf"(?:{_LTR_PAREN}|{_LTR_CORE})(?:[ \t]+(?:[&]\s+)?(?:{_LTR_PAREN}|{_LTR_CORE}))*"
_TOKEN_SPLIT_RE = re.compile(r"([\u0621-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06C0\u06CC\u200C]+" + rf"|{_LTR_MULTI})")


def _to_persian_digits(text: str) -> str:
    return (text or "").translate(_PERSIAN_DIGITS_MAP)


def _shape_persian_run(text: str) -> str:
    cleaned = [ch for ch in text if ch not in _DIACRITICS]
    out = []
    i = 0
    while i < len(cleaned):
        ch = cleaned[i]
        if ch == "\u200c":
            i += 1
            continue
        if ch not in _ARABIC_FORMS:
            out.append(_MIRROR_CHARS.get(ch, ch))
            i += 1
            continue
        prev = cleaned[i - 1] if i else ""
        next_ch = cleaned[i + 1] if i + 1 < len(cleaned) else ""
        prev_joins = prev in _ARABIC_FORMS and _ARABIC_FORMS[prev][2] is not None
        if ch == "ل" and next_ch in _LAM_ALEF_LIGATURES:
            out.append(_LAM_ALEF_LIGATURES[next_ch][int(prev_joins)])
            i += 2
            continue
        isolated, final, initial, medial = _ARABIC_FORMS[ch]
        next_joins = next_ch in _ARABIC_FORMS
        out.append(medial if prev_joins and next_joins and medial else final if prev_joins and final else initial if next_joins and initial else isolated)
        i += 1
    return "".join(out)


def _bidi_visual(text: str, *, rtl_base: bool = True) -> str:
    if not text or not _HAS_PERSIAN_LETTER_RE.search(text):
        return text
    runs = []
    for part in filter(None, _TOKEN_SPLIT_RE.split(text)):
        if _HAS_PERSIAN_LETTER_RE.search(part):
            runs.append(("rtl", _shape_persian_run(part)[::-1]))
        elif re.search(r"[A-Za-z0-9\u06F0-\u06F9]", part):
            lead, trail = len(part) - len(part.lstrip(" \t")), len(part) - len(part.rstrip(" \t"))
            if lead:
                runs.append(("sep", part[:lead]))
            if part.strip():
                runs.append(("ltr", part.strip(" \t")))
            if trail:
                runs.append(("sep", part[len(part) - trail:]))
        else:
            runs.append(("sep", part))
    merged = []
    for kind, value in runs:
        if kind == "sep" and rtl_base:
            value = "".join(_MIRROR_CHARS.get(ch, ch) for ch in value)[::-1]
            if merged and merged[-1][0] == "rtl":
                merged[-1] = ("rtl", value + merged[-1][1])
            else:
                merged.append(("rtl", value))
        elif kind == "rtl" and merged and merged[-1][0] == "rtl":
            merged[-1] = ("rtl", value + merged[-1][1])
        elif kind == "ltr" and merged and merged[-1][0] == "ltr":
            merged[-1] = ("ltr", merged[-1][1] + value)
        else:
            merged.append((kind, value))
    if rtl_base:
        merged.reverse()
    return "".join(value for _, value in merged)


BG = (9, 27, 23)
TEXT = (243, 250, 239)
MUTED = (181, 206, 197)
GREEN = (56, 217, 150)
LIGHT_GREEN = (184, 238, 163)
YELLOW = GOLD = (245, 204, 69)
LEMON = (241, 247, 155)
RED = (237, 73, 100)
SKY = (113, 207, 255)
LINE = (46, 79, 67)


def _valid(value: float | None) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _clean_points(points: list[float] | None) -> list[float]:
    return [float(value) for value in (points or []) if _valid(value)]


def _fmt_usd_compact(price: float) -> str:
    if not _valid(price):
        return "—"
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:,.4f}".rstrip("0").rstrip(".")
    # Significant digits keep even very small real prices from rounding to $0.
    return "$" + f"{price:.6g}"


def _fmt_pct(value: float | None) -> str:
    return f"{value:+.2f}%" if value is not None and math.isfinite(value) else "—"


def _fmt_toman_fa(value: float | None) -> str:
    if not _valid(value):
        return "نرخ تومان در دسترس نیست"
    result = f"{value:,.0f}" if value >= 1 else f"{value:.6g}"
    return _to_persian_digits(result.replace(",", "٬")) + " تومان"


def _text(draw, xy, text, size, *, fill=TEXT, bold=False, right=False, width=None):
    persian = bool(_PERSIAN_LETTER_RE.search(text)) or bool(re.search("[۰-۹]", text))
    visual = _bidi_visual(text)
    font = _load_font(size, bold, persian=persian)
    if width:
        while draw.textlength(visual, font=font) > width and size > 10:
            size -= 1
            font = _load_font(size, bold, persian=persian)
    x, y = xy
    # Position by actual glyph bounds for consistent cross-platform spacing.
    bbox = draw.textbbox((0, 0), visual, font=font)
    x -= draw.textlength(visual, font=font) if right else 0
    draw.text((x - bbox[0], y - bbox[1]), visual, fill=fill, font=font)


def _backdrop(width: int, height: int) -> Image.Image:
    image = Image.new("RGB", (width, height), BG)
    glow = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(glow)
    draw.ellipse((width * .4, -height * .4, width * 1.5, height * .55), fill=(*GREEN, 48))
    draw.ellipse((-width * .5, height * .25, width * .65, height * 1.1), fill=(*SKY, 30))
    draw.ellipse((width * .65, height * .6, width * 1.3, height * 1.3), fill=(*YELLOW, 22))
    glow = glow.filter(ImageFilter.GaussianBlur(max(18, width // 14)))
    image.paste(glow, (0, 0), glow)
    return image


def _panel(image, box, radius=24):
    layer = Image.new("RGBA", image.size)
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle(box, radius=radius, fill=(19, 45, 36, 170), outline=(*LIGHT_GREEN, 50), width=1)
    x0, y0, x1, _ = box
    draw.line((x0 + radius, y0 + 1, x1 - radius, y0 + 1), fill=(*LEMON, 95), width=1)
    image.paste(layer, (0, 0), layer)


def _badge(draw, x: int, y: int, value: float | None, *, size: int = 18, label: str = "24h"):
    known = value is not None and math.isfinite(value)
    color = LIGHT_GREEN if known and value > 0 else (255, 133, 152) if known and value < 0 else MUTED
    background = (28, 57, 49) if known and value > 0 else (61, 35, 45) if known and value < 0 else (34, 46, 55)
    text = f"{label}  {_fmt_pct(value)}"
    font = _load_font(size, True)
    width = int(draw.textlength(text, font=font)) + 26
    draw.rounded_rectangle((x, y, x + width, y + size + 22), radius=12, fill=background)
    _text(draw, (x + 13, y + 10), text, size, bold=True, fill=color)


def _plot(image: Image.Image, box: tuple[int, int, int, int], points: list[float], *, line_width=3, grid=True):
    """Straight segments between real observations; no spline, extrapolation or artificial extrema."""
    draw = ImageDraw.Draw(image)
    x0, y0, x1, y1 = box
    if len(points) < 2:
        msg = "تاریخچه در دسترس نیست"
        font = _load_font(34, True)
        tw = draw.textlength(msg, font=font)
        _text(draw, ((x0 + x1) / 2 + tw / 2, (y0 + y1) / 2 - 18), msg, 34, right=True, fill=MUTED, width=x1 - x0)
        return
    if grid:
        for fraction in (0, .5, 1):
            y = round(y0 + fraction * (y1 - y0))
            draw.line((x0, y, x1, y), fill=(39, 54, 63), width=1)
    low, high = min(points), max(points)
    span = high - low
    coords = [(x0 + index / (len(points) - 1) * (x1 - x0),
               y1 - 12 - (value - low) / span * (y1 - y0 - 24) if span else (y0 + y1) / 2)
              for index, value in enumerate(points)]
    color = GREEN if points[-1] >= points[0] else RED
    # Bounded plot-local gradient; keep text and the rest of the image untouched.
    width, height = x1 - x0 + 1, y1 - y0 + 1
    mask = Image.new("L", (width, height))
    polygon = [(x - x0, y - y0) for x, y in coords] + [(width - 1, height), (0, height)]
    ImageDraw.Draw(mask).polygon(polygon, fill=255)
    fade = np.linspace(46, 0, height, dtype=np.uint8)[:, None]
    alpha = (np.asarray(mask, dtype=np.uint16) * fade / 255).astype(np.uint8)
    layer = Image.new("RGBA", (width, height), (*color, 0))
    layer.putalpha(Image.fromarray(alpha))
    image.paste(layer, (x0, y0), layer)
    draw = ImageDraw.Draw(image)
    draw.line(coords, fill=color, width=line_width, joint="curve")
    x, y = coords[-1]
    draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=color, outline=TEXT, width=1)


def _save(image: Image.Image, path: Path, size: tuple[int, int] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if size:
        image = image.resize(size, Image.Resampling.LANCZOS)
    image.convert("RGB").save(path, "PNG", optimize=True)
    return path


def render_coin_history_chart_image(
    symbol: str, points: list[float], source: str, out_path: Path, *,
    toman_per_usd: float | None = None, days: int = 7, name_fa: str | None = None,
    low_24h: float | None = None, high_24h: float | None = None,
    volume_24h: float | None = None, change_24h: float | None = None,
    price_usd: float | None = None, fetched_at: str = "", quote_source: str = "",
) -> Path:
    """Portrait 480×920 card: price, actual 24h change, one chart and two range values."""
    points = _clean_points(points)
    if len(points) < 2:
        raise ValueError("insufficient_history_points")
    from modules.crypto.service import COINS

    symbol = (symbol or "COIN").strip().upper()
    name_fa = name_fa or (COINS[symbol][0] if symbol in COINS else symbol)
    period = "۲۴ ساعت" if days <= 1 else f"{_to_persian_digits(str(days))} روز"
    price = price_usd if _valid(price_usd) else points[-1]
    image = _backdrop(960, 1840)
    _panel(image, (40, 40, 920, 1748), radius=44)
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size, **kwargs):
        if "width" in kwargs:
            kwargs["width"] *= 2
        _text(draw, (x * 2, y * 2), value, size * 2, **kwargs)

    text(432, 43, "چنته / بازار", 16, fill=LIGHT_GREEN, right=True)
    text(48, 105, symbol, 31, bold=True, width=160)
    text(432, 114, name_fa, 21, right=True, width=208)
    text(432, 166, "قیمت به دلار آمریکا", 14, fill=MUTED, right=True)
    text(48, 197, _fmt_usd_compact(price), 44, bold=True, width=384)
    toman = price * toman_per_usd if _valid(toman_per_usd) else None
    text(432, 258, _fmt_toman_fa(toman), 21, right=True, fill=LEMON, width=384)
    _badge(draw, 96, 594, change_24h, size=34)
    text(432, 311, "تغییر ۲۴ ساعت", 14, fill=MUTED, right=True)
    draw.line((96, 700, 864, 700), fill=LINE, width=2)
    text(432, 373, f"روند {period}", 18, right=True, bold=True, fill=SKY)
    period_change = (points[-1] / points[0] - 1) * 100
    text(48, 376, _fmt_pct(period_change), 15, fill=GREEN if period_change >= 0 else RED)
    _plot(image, (96, 844, 864, 1324), points, line_width=5)
    draw = ImageDraw.Draw(image)
    text(48, 679, "آغاز بازه", 12, fill=MUTED)
    text(432, 679, "آخرین نقطه", 12, fill=MUTED, right=True)
    draw.line((96, 1430, 864, 1430), fill=LINE, width=2)
    text(432, 738, "کمترین قیمت بازه", 13, right=True, fill=MUTED)
    text(432, 765, _fmt_usd_compact(min(points)), 21, bold=True, right=True, width=175)
    text(48, 738, "بیشترین قیمت بازه", 13, fill=MUTED)
    text(48, 765, _fmt_usd_compact(max(points)), 21, bold=True, width=175)
    text(432, 821, f"نمودار: {source}", 12, fill=MUTED, right=True, width=384)
    if fetched_at:
        text(432, 844, f"دریافت قیمت: {quote_source or source} · {fetched_at}", 11, fill=MUTED, right=True, width=384)
    else:
        text(432, 844, f"{_to_persian_digits(str(len(points)))} نقطه واقعی", 12, fill=MUTED, right=True)
    return _save(image, out_path, (480, 920))


def render_coin_quote_image(q: CoinQuote, out_path: Path, *, points: list[float] | None = None,
                            history_source: str = "") -> Path:
    """920×430 quote with a real seven-day sparkline when history is available."""
    image = _backdrop(1840, 860)
    _panel(image, (36, 36, 1804, 824), radius=44)
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size, **kwargs):
        if "width" in kwargs:
            kwargs["width"] *= 2
        _text(draw, (x * 2, y * 2), value, size * 2, **kwargs)

    text(52, 46, q.symbol, 27, bold=True)
    text(868, 50, q.name_fa, 23, right=True, bold=True, width=490)
    text(52, 113, _fmt_usd_compact(q.price_usd), 48, bold=True, width=510)
    toman = q.price_usd * q.toman_per_usd if _valid(q.toman_per_usd) else None
    text(52, 181, _fmt_toman_fa(toman), 25, fill=GOLD, width=510)
    _badge(draw, 1280, 234, q.change_24h, size=38)
    clean = _clean_points(points)
    _plot(image, (108, 482, 1732, 672), clean, line_width=5, grid=False)
    draw = ImageDraw.Draw(image)
    text(868, 353, "روند ۷ روز" if len(clean) >= 2 else "", 15, fill=MUTED, right=True)
    footer = f"قیمت: {q.source or 'زمان منبع اعلام نشده'}"
    if q.fetched_at:
        footer += f" · دریافت {q.fetched_at}"
    if history_source and clean:
        footer += f"  /  نمودار: {history_source}"
    text(52, 384, footer, 14, fill=MUTED, width=816)
    return _save(image, out_path, (920, 430))


def render_market_overview_image(quotes: list[CoinQuote], snap: MetalsSnapshot | None,
                                 mood: MarketMood | None, out_path: Path, *,
                                 points: list[float] | None = None, history_source: str = "") -> Path:
    """1280×900 overview with one hero chart, four Iran prices and four coin rows."""
    image = _backdrop(1280, 900)
    _panel(image, (24, 24, 1256, 876), radius=28)
    draw = ImageDraw.Draw(image)
    _text(draw, (1218, 54), "چنته / نمای بازار", 30, right=True, bold=True)
    top = [q for q in quotes if q.symbol != "USDT"]
    lead = next((q for q in top if q.symbol == "BTC"), top[0] if top else None)
    if lead:
        _text(draw, (64, 117), f"{lead.symbol} / USD", 20, fill=MUTED)
        _text(draw, (64, 157), _fmt_usd_compact(lead.price_usd), 54, bold=True, width=500)
        toman = lead.price_usd * lead.toman_per_usd if _valid(lead.toman_per_usd) else None
        _text(draw, (64, 228), _fmt_toman_fa(toman), 25, fill=GOLD, width=560)
        _badge(draw, 64, 278, lead.change_24h, size=20)
    else:
        _text(draw, (64, 166), "قیمت دریافت نشد", 32, fill=MUTED)
    _plot(image, (668, 140, 1216, 304), _clean_points(points), line_width=3)
    draw = ImageDraw.Draw(image)
    _text(draw, (1218, 328), f"روند ۷ روز · {history_source}" if history_source else "تاریخچه دریافت نشده", 17, fill=MUTED, right=True)
    draw.line((64, 377, 1216, 377), fill=LINE)

    items = snap.items if snap else {}
    usd = items.get("USD_IRT")
    iran = (("دلار آزاد", snap.dollar_toman if snap else None, usd),
            ("تتر", snap.usdt_toman if snap else None, None),
            ("طلای ۱۸ عیار / گرم", items["GOLD18"].price if "GOLD18" in items else None, items.get("GOLD18")),
            ("سکه امامی", items["SEKEE"].price if "SEKEE" in items else None, items.get("SEKEE")))
    # Two columns stay legible at Telegram's ~400px mobile display width.
    for index, (name, value, item) in enumerate(iran):
        row, col = divmod(index, 2)
        x = 1218 - col * 594
        y = 404 + row * 103
        _text(draw, (x, y), name, 24, fill=MUTED, right=True)
        _text(draw, (x, y + 34), _fmt_toman_fa(value), 33, right=True, bold=True, width=548)
        if item and item.timestamp:
            _text(draw, (x, y + 72), f"اعلام: {item.timestamp}", 14, right=True, fill=MUTED, width=548)
    draw.line((64, 626, 1216, 626), fill=LINE)
    _text(draw, (1218, 648), "ارزهای پرکاربرد", 21, bold=True, right=True)
    for index, q in enumerate(top[:4]):
        row, col = divmod(index, 2)
        x = 64 + col * 594
        y = 695 + row * 64
        _text(draw, (x, y), q.symbol, 23, bold=True)
        _text(draw, (x + 112, y + 1), _fmt_usd_compact(q.price_usd), 24, width=245)
        _badge(draw, x + 370, y - 5, q.change_24h, size=17)
    stamp = quotes[0].fetched_at if quotes and quotes[0].fetched_at else snap.fetched_at if snap else ""
    footer = f"دریافت قیمت‌ها: {stamp}" if stamp else "زمان دریافت اعلام نشده"
    if mood and mood.fng_value is not None:
        footer += f"  ·  ترس و طمع: {_to_persian_digits(str(mood.fng_value))} از ۱۰۰"
    _text(draw, (1218, 836), footer, 16, fill=MUTED, right=True, width=1152)
    return _save(image, out_path)

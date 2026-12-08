"""Local zero-API Cyber-Glassmorphic Pillow + NumPy renderer for Crypto Charts (480x920 portrait), Live Coin Cards, and Market Overview.

Zero heavy dependencies (uses Pillow + NumPy only — no matplotlib/scipy RAM overhead).
Zero fabricated data points; includes built-in Persian letter shaping & BiDi visual ordering.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

if TYPE_CHECKING:
    from modules.crypto.service import CoinQuote, MarketMood, MetalsSnapshot

# ---------- Font Discovery (Persian-capable + crisp Latin/Numeric display) ----------

_FONT_PERSIAN_BOLD = (
    r"C:\Windows\Fonts\tahomabd.ttf",
    r"C:\Windows\Fonts\tahoma.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)
_FONT_PERSIAN_REG = (
    r"C:\Windows\Fonts\tahoma.ttf",
    r"C:\Windows\Fonts\tahomabd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
_FONT_DISPLAY_BOLD = (
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\tahomabd.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)
_FONT_DISPLAY_REG = (
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\tahoma.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _load_font(
    size: int,
    bold: bool = False,
    *,
    persian: bool = False,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (f"{'fa' if persian else 'en'}_{'b' if bold else 'r'}", size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    if persian:
        cands = _FONT_PERSIAN_BOLD if bold else _FONT_PERSIAN_REG
    else:
        cands = _FONT_DISPLAY_BOLD if bold else _FONT_DISPLAY_REG
    for path in cands:
        if Path(path).is_file():
            try:
                font = ImageFont.truetype(path, size)
                _FONT_CACHE[key] = font
                return font
            except Exception:
                continue
    font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


# ---------- Zero-Dependency Persian Shaping, Digits & BiDi Ordering ----------

_PERSIAN_DIGITS_MAP = str.maketrans("0123456789%", "۰۱۲۳۴۵۶۷۸۹٪")

# (isolated, final, initial, medial) — None if form does not exist (right-joining only)
_ARABIC_FORMS: dict[str, tuple[str, str | None, str | None, str | None]] = {
    "\u0621": ("\uFE80", None, None, None),  # ء
    "\u0622": ("\uFE81", "\uFE82", None, None),  # آ
    "\u0623": ("\uFE83", "\uFE84", None, None),  # أ
    "\u0624": ("\uFE85", "\uFE86", None, None),  # ؤ
    "\u0625": ("\uFE87", "\uFE88", None, None),  # إ
    "\u0626": ("\uFE89", "\uFE8A", "\uFE8B", "\uFE8C"),  # ئ
    "\u0627": ("\uFE8D", "\uFE8E", None, None),  # ا
    "\u0628": ("\uFE8F", "\uFE90", "\uFE91", "\uFE92"),  # ب
    "\u0629": ("\uFE93", "\uFE94", None, None),  # ة
    "\u062A": ("\uFE95", "\uFE96", "\uFE97", "\uFE98"),  # ت
    "\u062B": ("\uFE99", "\uFE9A", "\uFE9B", "\uFE9C"),  # ث
    "\u062C": ("\uFE9D", "\uFE9E", "\uFE9F", "\uFEA0"),  # ج
    "\u062D": ("\uFEA1", "\uFEA2", "\uFEA3", "\uFEA4"),  # ح
    "\u062E": ("\uFEA5", "\uFEA6", "\uFEA7", "\uFEA8"),  # خ
    "\u062F": ("\uFEA9", "\uFEAA", None, None),  # د
    "\u0630": ("\uFEAB", "\uFEAC", None, None),  # ذ
    "\u0631": ("\uFEAD", "\uFEAE", None, None),  # ر
    "\u0632": ("\uFEAF", "\uFEB0", None, None),  # ز
    "\u0633": ("\uFEB1", "\uFEB2", "\uFEB3", "\uFEB4"),  # س
    "\u0634": ("\uFEB5", "\uFEB6", "\uFEB7", "\uFEB8"),  # ش
    "\u0635": ("\uFEB9", "\uFEBA", "\uFEBB", "\uFEBC"),  # ص
    "\u0636": ("\uFEBD", "\uFEBE", "\uFEBF", "\uFEC0"),  # ض
    "\u0637": ("\uFEC1", "\uFEC2", "\uFEC3", "\uFEC4"),  # ط
    "\u0638": ("\uFEC5", "\uFEC6", "\uFEC7", "\uFEC8"),  # ظ
    "\u0639": ("\uFEC9", "\uFECA", "\uFECB", "\uFECC"),  # ع
    "\u063A": ("\uFECD", "\uFECE", "\uFECF", "\uFED0"),  # غ
    "\u0641": ("\uFED1", "\uFED2", "\uFED3", "\uFED4"),  # ف
    "\u0642": ("\uFED5", "\uFED6", "\uFED7", "\uFED8"),  # ق
    "\u0643": ("\uFED9", "\uFEDA", "\uFEDB", "\uFEDC"),  # ك
    "\u0644": ("\uFEDD", "\uFEDE", "\uFEDF", "\uFEE0"),  # ل
    "\u0645": ("\uFEE1", "\uFEE2", "\uFEE3", "\uFEE4"),  # م
    "\u0646": ("\uFEE5", "\uFEE6", "\uFEE7", "\uFEE8"),  # ن
    "\u0647": ("\uFEE9", "\uFEEA", "\uFEEB", "\uFEEC"),  # ه
    "\u0648": ("\uFEED", "\uFEEE", None, None),  # و
    "\u0649": ("\uFEEF", "\uFEF0", None, None),  # ى
    "\u064A": ("\uFEF1", "\uFEF2", "\uFEF3", "\uFEF4"),  # ي
    "\u067E": ("\uFB56", "\uFB57", "\uFB58", "\uFB59"),  # پ
    "\u0686": ("\uFB7A", "\uFB7B", "\uFB7C", "\uFB7D"),  # چ
    "\u0698": ("\uFB8A", "\uFB8B", None, None),  # ژ
    "\u06A9": ("\uFB8E", "\uFB8F", "\uFB90", "\uFB91"),  # ک
    "\u06AF": ("\uFB92", "\uFB93", "\uFB94", "\uFB95"),  # گ
    "\u06C0": ("\uFBA4", "\uFBA5", None, None),  # ۀ
    "\u06CC": ("\uFBFC", "\uFBFD", "\uFBFE", "\uFBFF"),  # ی
}

_LAM_ALEF_LIGATURES: dict[str, tuple[str, str]] = {
    "\u0622": ("\uFEF5", "\uFEF6"),  # لآ
    "\u0623": ("\uFEF7", "\uFEF8"),  # لأ
    "\u0625": ("\uFEF9", "\uFEFA"),  # لإ
    "\u0627": ("\uFEFB", "\uFEFC"),  # لا
}

_DIACRITICS = frozenset(chr(c) for c in range(0x064B, 0x0660)) | {"\u0670", "\u0640"}
_MIRROR_CHARS = {"(": ")", ")": "(", "[": "]", "]": "[", "{": "}", "}": "{", "<": ">", ">": "<"}


def _to_persian_digits(text: str) -> str:
    return (text or "").translate(_PERSIAN_DIGITS_MAP)


def _shape_persian_run(text: str) -> str:
    """Shape Arabic/Persian letters to contextual Unicode presentation forms (logical order)."""
    # Strip diacritics/tatweel for clean glyph joining; keep ZWNJ as explicit non-joiner
    cleaned = [ch for ch in text if ch not in _DIACRITICS]
    out: list[str] = []
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if ch == "\u200C":
            i += 1
            continue
        if ch not in _ARABIC_FORMS:
            out.append(_MIRROR_CHARS.get(ch, ch))
            i += 1
            continue

        # Check Lam-Alef ligature
        if ch == "\u0644" and i + 1 < n and cleaned[i + 1] in _LAM_ALEF_LIGATURES:
            prev_ch = cleaned[i - 1] if i > 0 else ""
            prev_joins_left = prev_ch in _ARABIC_FORMS and _ARABIC_FORMS[prev_ch][2] is not None
            iso_lig, fin_lig = _LAM_ALEF_LIGATURES[cleaned[i + 1]]
            out.append(fin_lig if prev_joins_left else iso_lig)
            i += 2
            continue

        prev_ch = cleaned[i - 1] if i > 0 else ""
        next_ch = cleaned[i + 1] if i + 1 < n else ""
        prev_joins_left = prev_ch in _ARABIC_FORMS and _ARABIC_FORMS[prev_ch][2] is not None
        next_joins_right = next_ch in _ARABIC_FORMS
        iso_f, fin_f, ini_f, med_f = _ARABIC_FORMS[ch]

        if prev_joins_left and next_joins_right and med_f is not None:
            out.append(med_f)
        elif prev_joins_left and fin_f is not None:
            out.append(fin_f)
        elif next_joins_right and ini_f is not None:
            out.append(ini_f)
        else:
            out.append(iso_f)
        i += 1
    return "".join(out)


_PERSIAN_LETTER_RE = re.compile(r"[\u0621-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06C0\u06CC\u200C]")
_HAS_PERSIAN_LETTER_RE = _PERSIAN_LETTER_RE
# Match genuine LTR runs (Latin words, numbers with optional leading currency/sign and trailing %, internal : . , / -)
# without swallowing standalone RTL punctuation like ": " or " / " or " - "
_LTR_CORE = r"[+\-$€£₿]?[A-Za-z0-9\u06F0-\u06F9]+(?:[.,:/\-][A-Za-z0-9\u06F0-\u06F9]+)*[%٪]?"
_LTR_PAREN = rf"\(\s*{_LTR_CORE}(?:[ \t]+(?:&[ \t]+)?{_LTR_CORE})*\s*\)"
_LTR_MULTI = rf"(?:{_LTR_PAREN}|{_LTR_CORE})(?:[ \t]+(?:[&]\s+)?(?:{_LTR_PAREN}|{_LTR_CORE}))*"
_TOKEN_SPLIT_RE = re.compile(
    r"("
    r"[\u0621-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06C0\u06CC\u200C]+"
    rf"|{_LTR_MULTI}"
    r")"
)


def _bidi_visual(text: str, *, rtl_base: bool = True) -> str:
    """Convert logical Persian/English mixed text into visual left-to-right string for Pillow."""
    if not text:
        return ""
    if not _HAS_PERSIAN_LETTER_RE.search(text):
        return text

    parts = [p for p in _TOKEN_SPLIT_RE.split(text) if p]
    runs: list[tuple[str, str]] = []  # ("rtl" | "ltr" | "sep", text)
    for part in parts:
        if _HAS_PERSIAN_LETTER_RE.search(part):
            shaped = _shape_persian_run(part)
            runs.append(("rtl", shaped[::-1]))
        elif re.search(r"[A-Za-z0-9\u06F0-\u06F9]", part):
            # Trim leading/trailing spaces into sep so spacing around RTL words stays balanced
            lead = len(part) - len(part.lstrip(" \t"))
            trail = len(part) - len(part.rstrip(" \t"))
            core = part.strip(" \t")
            if lead:
                runs.append(("sep", part[:lead]))
            if core:
                runs.append(("ltr", core))
            if trail:
                runs.append(("sep", part[len(part) - trail :]))
        else:
            runs.append(("sep", part))

    # Merge consecutive RTL+sep+RTL runs so Persian words flow smoothly right-to-left
    merged: list[tuple[str, str]] = []
    for kind, val in runs:
        if kind == "sep" and rtl_base:
            mirrored = "".join(_MIRROR_CHARS.get(c, c) for c in val)[::-1]
            if merged and merged[-1][0] == "rtl":
                merged[-1] = ("rtl", mirrored + merged[-1][1])
            else:
                merged.append(("rtl", mirrored))
        elif kind == "rtl" and merged and merged[-1][0] == "rtl":
            merged[-1] = ("rtl", val + merged[-1][1])
        elif kind == "ltr" and merged and merged[-1][0] == "ltr":
            merged[-1] = ("ltr", merged[-1][1] + val)
        else:
            merged.append((kind, val))

    if rtl_base:
        merged.reverse()
    return "".join(val for _, val in merged)


# ---------- Coin Metadata & Value Formatters ----------

_COIN_EN_NAMES: dict[str, str] = {
    "BTC": "Bitcoin",
    "ETH": "Ethereum",
    "USDT": "Tether",
    "TON": "Toncoin",
    "SOL": "Solana",
    "BNB": "BNB",
    "XRP": "Ripple",
    "TRX": "TRON",
    "DOGE": "Dogecoin",
    "ADA": "Cardano",
    "AVAX": "Avalanche",
    "LINK": "Chainlink",
    "DOT": "Polkadot",
    "POL": "Polygon",
    "LTC": "Litecoin",
    "BCH": "Bitcoin Cash",
    "SHIB": "Shiba Inu",
    "UNI": "Uniswap",
    "ATOM": "Cosmos",
    "NEAR": "NEAR",
    "AAVE": "Aave",
    "INJ": "Injective",
    "RENDER": "Render",
    "FET": "Fetch.ai",
    "SUI": "Sui",
    "APT": "Aptos",
    "ARB": "Arbitrum",
    "OP": "Optimism",
    "XLM": "Stellar",
    "ETC": "Ethereum Classic",
    "ICP": "Internet Computer",
    "FIL": "Filecoin",
    "HBAR": "Hedera",
    "PEPE": "Pepe",
}

_COIN_BADGE_STYLES: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], str]] = {
    "BTC": ((255, 184, 28), (217, 119, 6), "₿"),
    "ETH": ((129, 140, 248), (79, 70, 229), "Ξ"),
    "USDT": ((52, 211, 153), (5, 150, 105), "₮"),
    "TON": ((56, 189, 248), (2, 132, 199), "◈"),
    "SOL": ((192, 132, 252), (45, 212, 191), "◎"),
    "BNB": ((250, 204, 21), (202, 138, 4), "◆"),
    "XRP": ((148, 163, 184), (71, 85, 105), "✕"),
    "TRX": ((251, 113, 133), (225, 29, 72), "▲"),
    "DOGE": ((251, 191, 36), (180, 83, 9), "Ð"),
}

_WEEKDAYS_FA = ("شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه")


def _fmt_usd_compact(price: float) -> str:
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:,.3f}".rstrip("0").rstrip(".")
    if price >= 0.01:
        return f"${price:.4f}".rstrip("0").rstrip(".")
    return f"${price:.7f}".rstrip("0").rstrip(".")


def _fmt_big_usd(val: float | None) -> str:
    if not val:
        return "N/A"
    if val >= 1e12:
        return f"${val / 1e12:.2f}T"
    if val >= 1e9:
        return f"${val / 1e9:.2f}B"
    if val >= 1e6:
        return f"${val / 1e6:.1f}M"
    return f"${val:,.0f}"


def _fmt_pct(v: float | None) -> str:
    if v is None:
        return "--"
    sign = "+" if v >= 0 else ""
    return f"{sign}{v:.1f}%"


def _fmt_toman_ascii(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{int(round(val)):,} T"


def _fmt_toman_fa(val: float | None) -> str:
    if val is None:
        return ""
    return _to_persian_digits(f"{int(round(val)):,}") + " تومان"


# ---------- Pure-NumPy Monotone Cubic Hermite Spline (Zero Overshoot) ----------


def _smooth_spline(points: list[float], target_n: int = 260) -> np.ndarray:
    """Fritsch-Carlson monotone cubic Hermite spline interpolation in pure NumPy."""
    y = np.asarray(points, dtype=np.float64)
    n = len(y)
    if n < 2:
        return y
    if n == 2:
        return np.linspace(y[0], y[1], target_n)

    x = np.arange(n, dtype=np.float64)
    h = np.diff(x)
    delta = np.diff(y) / np.where(h == 0, 1.0, h)

    m = np.zeros(n, dtype=np.float64)
    m[0] = delta[0]
    m[-1] = delta[-1]
    for i in range(1, n - 1):
        if delta[i - 1] * delta[i] <= 0:
            m[i] = 0.0
        else:
            m[i] = 0.5 * (delta[i - 1] + delta[i])

    # Enforce strict monotonicity to avoid overshoot outside real peaks/troughs
    for i in range(n - 1):
        if delta[i] == 0:
            m[i] = 0.0
            m[i + 1] = 0.0
        else:
            a = m[i] / delta[i]
            b = m[i + 1] / delta[i]
            s = a * a + b * b
            if s > 9.0:
                tau = 3.0 / np.sqrt(s)
                m[i] = tau * a * delta[i]
                m[i + 1] = tau * b * delta[i]

    xq = np.linspace(0.0, float(n - 1), target_n)
    idx = np.clip(np.searchsorted(x, xq, side="right") - 1, 0, n - 2)
    t = xq - x[idx]
    h_i = h[idx]
    s = t / h_i
    s2 = s * s
    s3 = s2 * s
    h00 = 2 * s3 - 3 * s2 + 1
    h10 = s3 - 2 * s2 + s
    h01 = -2 * s3 + 3 * s2
    h11 = s3 - s2
    yq = h00 * y[idx] + h10 * h_i * m[idx] + h01 * y[idx + 1] + h11 * h_i * m[idx + 1]
    return yq


# ---------- Cyber-Glass Backdrop & Vector Primitives ----------


def _make_cyber_backdrop(w: int, h: int, *, scale: int = 1) -> Image.Image:
    """Pitch-dark (#0A0B0D) cyber canvas with technical grid, HUD corner brackets, and ambient amber/cyan glows."""
    base = Image.new("RGBA", (w, h), (10, 11, 13, 255))

    # Ambient glows (warm amber left, electric cyber cyan right)
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-int(w * 0.30), int(h * 0.08), int(w * 0.55), int(h * 0.52)), fill=(255, 145, 0, 34))
    gd.ellipse((int(w * 0.45), int(h * 0.04), int(w * 1.25), int(h * 0.48)), fill=(0, 229, 255, 42))
    gd.ellipse((int(w * 0.10), int(h * 0.42), int(w * 0.90), int(h * 0.86)), fill=(37, 99, 235, 30))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=65 * scale))
    canvas = Image.alpha_composite(base, glow)

    # Subtle cyber technical grid + '+' intersections + outer coordinate ticks
    grid = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    dr = ImageDraw.Draw(grid)
    step = 28 * scale
    for x in range(step // 2, w, step):
        dr.line((x, 0, x, h), fill=(0, 240, 255, 11), width=max(1, scale // 2))
    for y in range(step // 2, h, step):
        dr.line((0, y, w, y), fill=(148, 163, 184, 11), width=max(1, scale // 2))
    tick = 3 * scale
    for x in range(step // 2, w, step * 2):
        for y in range(step // 2, h, step * 2):
            dr.line((x - tick, y, x + tick, y), fill=(0, 240, 255, 24), width=max(1, scale // 2))
            dr.line((x, y - tick, x, y + tick), fill=(0, 240, 255, 24), width=max(1, scale // 2))

    # Faint HUD corner brackets & edge ruler ticks
    m = 10 * scale
    arm = 16 * scale
    lw = max(1, scale)
    hud_col = (0, 240, 255, 72)
    for (cx, cy, dx, dy) in (
        (m, m, 1, 1),
        (w - m, m, -1, 1),
        (m, h - m, 1, -1),
        (w - m, h - m, -1, -1),
    ):
        dr.line((cx, cy, cx + dx * arm, cy), fill=hud_col, width=lw)
        dr.line((cx, cy, cx, cy + dy * arm), fill=hud_col, width=lw)
    for y in range(80 * scale, h - 60 * scale, 48 * scale):
        dr.line((4 * scale, y, 10 * scale, y), fill=(148, 163, 184, 52), width=max(1, scale // 2))
        dr.line((w - 10 * scale, y, w - 4 * scale, y), fill=(0, 240, 255, 52), width=max(1, scale // 2))

    return Image.alpha_composite(canvas, grid)


def _make_glass_backdrop(w: int, h: int) -> Image.Image:
    """Harmonized cyber-glass backdrop for Market Overview & Coin Quote cards."""
    return _make_cyber_backdrop(w, h, scale=1)


def _glass_panel(
    canvas: Image.Image,
    xy: tuple[int, int, int, int],
    radius: int = 16,
    fill: tuple[int, int, int, int] = (22, 26, 36, 206),
    border: tuple[int, int, int, int] = (0, 229, 255, 86),
    top_shine: tuple[int, int, int, int] = (255, 255, 255, 42),
    border_width: int = 1,
) -> Image.Image:
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    x0, y0, x1, y1 = xy
    od.rounded_rectangle(xy, radius=radius, fill=fill, outline=border, width=border_width)
    if x1 - x0 > radius * 2 + 8:
        od.line((x0 + radius, y0 + 1, x1 - radius, y0 + 1), fill=top_shine, width=1)
    return Image.alpha_composite(canvas, overlay)


def _draw_gradient_glass_card(
    canvas: Image.Image,
    xy: tuple[int, int, int, int],
    radius: int,
    *,
    scale: int = 2,
) -> Image.Image:
    """Frosted dark glass card (#1E222D -> #121318) with neomorphic shadow and amber-to-cyan outer glow border."""
    x0, y0, x1, y1 = xy
    w, h = canvas.size

    # 1. Neomorphic drop shadow
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle(
        (x0 + 2 * scale, y0 + 8 * scale, x1 + 2 * scale, y1 + 12 * scale),
        radius=radius,
        fill=(0, 0, 0, 175),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=14 * scale))
    canvas = Image.alpha_composite(canvas, shadow)

    # 2. Vertical frosted gradient fill (#1E222D -> #121318) clipped to rounded card
    cw, ch = x1 - x0, y1 - y0
    t_y = np.linspace(0.0, 1.0, ch, dtype=np.float32)[:, None]
    r_ch = (30 * (1.0 - t_y) + 18 * t_y).astype(np.uint8)
    g_ch = (34 * (1.0 - t_y) + 19 * t_y).astype(np.uint8)
    b_ch = (45 * (1.0 - t_y) + 24 * t_y).astype(np.uint8)
    a_ch = np.full((ch, 1), 232, dtype=np.uint8)
    grad_arr = np.broadcast_to(np.stack([r_ch, g_ch, b_ch, a_ch], axis=-1), (ch, cw, 4)).copy()
    grad_img = Image.fromarray(grad_arr, mode="RGBA")

    card_mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(card_mask).rounded_rectangle((0, 0, cw - 1, ch - 1), radius=radius, fill=255)
    card_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    card_layer.paste(grad_img, (x0, y0), card_mask)
    canvas = Image.alpha_composite(canvas, card_layer)

    # 3. 2px outer edge glow gradient (Amber #FFB300 on left -> Electric Cyan #00F0FF on right)
    bw = max(2, 2 * scale)
    border_mask = Image.new("L", (cw, ch), 0)
    bmd = ImageDraw.Draw(border_mask)
    bmd.rounded_rectangle((0, 0, cw - 1, ch - 1), radius=radius, outline=255, width=bw)

    t_x = np.linspace(0.0, 1.0, cw, dtype=np.float32)[None, :]
    br = (255 * (1.0 - t_x) + 0 * t_x).astype(np.uint8)
    bg = (179 * (1.0 - t_x) + 240 * t_x).astype(np.uint8)
    bb = (0 * (1.0 - t_x) + 255 * t_x).astype(np.uint8)
    ba = np.full((1, cw), 235, dtype=np.uint8)
    b_arr = np.broadcast_to(np.stack([br, bg, bb, ba], axis=-1), (ch, cw, 4)).copy()
    b_img = Image.fromarray(b_arr, mode="RGBA")
    b_img.putalpha(border_mask)

    rim_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    rim_layer.paste(b_img, (x0, y0))
    rim_glow = rim_layer.filter(ImageFilter.GaussianBlur(radius=6 * scale))
    canvas = Image.alpha_composite(canvas, rim_glow)
    canvas = Image.alpha_composite(canvas, rim_layer)

    # Soft inner top glass sheen
    shine = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(shine).line(
        (x0 + radius, y0 + bw + 1, x1 - radius, y0 + bw + 1),
        fill=(255, 255, 255, 48),
        width=max(1, scale // 2),
    )
    return Image.alpha_composite(canvas, shine)


def _draw_coin_medallion(
    canvas: Image.Image,
    cx: int,
    cy: int,
    r: int,
    symbol: str,
    *,
    scale: int = 2,
) -> Image.Image:
    """Render a luminous metallic coin emblem badge (e.g., gold BTC coin with ₿)."""
    c1, c2, glyph = _COIN_BADGE_STYLES.get(
        symbol.upper(),
        ((0, 229, 255), (37, 99, 235), symbol[:2].upper()),
    )
    ov = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    # Outer halo
    od.ellipse((cx - r - 4 * scale, cy - r - 4 * scale, cx + r + 4 * scale, cy + r + 4 * scale), fill=(*c1, 70))
    ov = ov.filter(ImageFilter.GaussianBlur(radius=4 * scale))
    canvas = Image.alpha_composite(canvas, ov)

    dr = ImageDraw.Draw(canvas)
    dr.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*c2, 255), outline=(*c1, 255), width=2 * scale)
    inner_r = int(r * 0.80)
    dr.ellipse((cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r), fill=(*c1, 245))
    f_size = int(r * (1.15 if len(glyph) == 1 else 0.78))
    f_glyph = _load_font(f_size, bold=True, persian=False)
    bbox = dr.textbbox((0, 0), glyph, font=f_glyph)
    gw, gh = bbox[2] - bbox[0], bbox[3] - bbox[1]
    dr.text((cx - gw / 2 - bbox[0], cy - gh / 2 - bbox[1]), glyph, fill=(14, 17, 24, 255), font=f_glyph)
    return canvas


def _draw_glow_text(
    canvas: Image.Image,
    pos: tuple[float, float],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
    glow_color: tuple[int, int, int, int],
    *,
    glow_radius: int = 5,
) -> Image.Image:
    glow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).text(pos, text, fill=glow_color, font=font)
    glow = glow.filter(ImageFilter.GaussianBlur(radius=glow_radius))
    canvas = Image.alpha_composite(canvas, glow)
    ImageDraw.Draw(canvas).text(pos, text, fill=fill, font=font)
    return canvas


def _text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> float:
    return float(draw.textlength(text, font=font))


# ---------- Public Chart Renderers ----------


def render_coin_history_chart_image(
    symbol: str,
    points: list[float],
    source: str,
    out_path: Path,
    *,
    toman_per_usd: float | None = None,
    days: int = 7,
    name_fa: str | None = None,
    low_24h: float | None = None,
    high_24h: float | None = None,
    volume_24h: float | None = None,
    change_24h: float | None = None,
) -> Path:
    """Render a 480x920 high-DPI Cyber-Glassmorphic Portrait Crypto Chart PNG strictly from real points."""
    if not points or len(points) < 2:
        raise ValueError("insufficient_history_points")

    W_OUT, H_OUT = 480, 920
    S = 2  # 2x supersampling -> 960x1840 downsampled cleanly to 480x920
    W, H = W_OUT * S, H_OUT * S

    CYAN = (0, 240, 255, 255)
    CYAN_SOFT = (125, 245, 255, 255)
    AMBER = (255, 179, 0, 255)
    EMERALD = (0, 230, 118, 255)
    CRIMSON = (255, 82, 82, 255)
    TEXT = (244, 248, 255, 255)
    SILVER = (203, 213, 225, 255)
    MUTED = (140, 155, 182, 255)

    sym = (symbol or "COIN").strip().upper()
    en_name = _COIN_EN_NAMES.get(sym, sym)
    if not name_fa:
        try:
            from modules.crypto.service import COINS

            name_fa = COINS[sym][0] if sym in COINS else sym
        except Exception:
            name_fa = sym

    first_p, last_p = float(points[0]), float(points[-1])
    lo_p, hi_p = float(min(points)), float(max(points))
    pct_period = ((last_p - first_p) / first_p * 100.0) if first_p > 0 else 0.0
    trend_pct = change_24h if (days == 1 and change_24h is not None) else pct_period
    is_up = trend_pct >= 0
    trend_col = EMERALD if is_up else CRIMSON

    # 1. Pitch-Dark Cyber Canvas
    canvas = _make_cyber_backdrop(W, H, scale=S)

    # 2. Top Branding Header (y = 14..86 in 1x)
    f_brand = _load_font(20 * S, bold=True, persian=True)
    f_sub_brand = _load_font(10 * S, bold=False, persian=True)
    dr = ImageDraw.Draw(canvas)

    brand_vis = _bidi_visual("چنته | Chanteh", rtl_base=True)
    bw = _text_w(dr, brand_vis, f_brand)
    badge_d = 14 * S
    total_brand_w = bw + badge_d + 8 * S
    bx = (W - total_brand_w) / 2
    by = 18 * S
    canvas = _draw_glow_text(
        canvas,
        (bx, by),
        brand_vis,
        f_brand,
        fill=CYAN,
        glow_color=(0, 229, 255, 130),
        glow_radius=4 * S,
    )
    # Verified cyber cyan badge next to brand
    dr = ImageDraw.Draw(canvas)
    vx = int(bx + bw + 8 * S + badge_d / 2)
    vy = int(by + 12 * S)
    vr = 7 * S
    dr.ellipse((vx - vr, vy - vr, vx + vr, vy + vr), fill=CYAN)
    dr.line((vx - 3 * S, vy, vx - 1 * S, vy + 3 * S, vx + 4 * S, vy - 3 * S), fill=(10, 11, 13, 255), width=max(2, S))

    sub_vis = _bidi_visual("ارز دیجیتال و بازار لحظه‌ای (Crypto & Market)", rtl_base=True)
    sw = _text_w(dr, sub_vis, f_sub_brand)
    dr.text(((W - sw) / 2, 50 * S), sub_vis, fill=SILVER, font=f_sub_brand)
    dr.line((44 * S, 76 * S, W - 44 * S, 76 * S), fill=(0, 240, 255, 48), width=S)

    # 3. Main Interactive Glassmorphic Card (x=18..462, y=90..820 in 1x)
    cx0, cy0, cx1, cy1 = 18 * S, 90 * S, 462 * S, 820 * S
    canvas = _draw_gradient_glass_card(canvas, (cx0, cy0, cx1, cy1), radius=24 * S, scale=S)

    # 4. Asset Header + Coin Medallion + Timeframe Selector Pills
    canvas = _draw_coin_medallion(canvas, 56 * S, 130 * S, 20 * S, sym, scale=S)
    dr = ImageDraw.Draw(canvas)
    f_asset = _load_font(15 * S, bold=True, persian=True)
    f_src = _load_font(10 * S, bold=False, persian=True)

    asset_vis = _bidi_visual(f"{en_name} ({sym}) / {name_fa}", rtl_base=False)
    dr.text((86 * S, 114 * S), asset_vis, fill=TEXT, font=f_asset)
    src_vis = _bidi_visual(f"منبع زنده: {source}  ·  بازه {days} روزه", rtl_base=True)
    dr.text((86 * S, 136 * S), src_vis, fill=MUTED, font=f_src)

    # Glowing timeframe selector pills: [24h] [7d] [30d] [All]
    active_key = "24h" if days <= 1 else ("7d" if days <= 7 else ("30d" if days <= 30 else "all"))
    pills = (
        ("24h", "24h", False),
        ("7d", "۷ روز / 7d", True),
        ("30d", "۳۰ روز", True),
        ("all", "همه", True),
    )
    f_pill = _load_font(10 * S, bold=True, persian=True)
    pill_y0, pill_y1 = 166 * S, 194 * S
    pill_gap = 7 * S
    px = cx0 + 18 * S
    avail_w = (cx1 - cx0) - 36 * S - pill_gap * (len(pills) - 1)
    pill_widths = [int(avail_w * 0.21), int(avail_w * 0.34), int(avail_w * 0.25), int(avail_w * 0.20)]
    for (p_key, p_lbl, is_fa), pw in zip(pills, pill_widths):
        is_active = p_key == active_key
        p_rect = (px, pill_y0, px + pw, pill_y1)
        if is_active:
            glow_p = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(glow_p).rounded_rectangle(p_rect, radius=13 * S, fill=(0, 240, 255, 65))
            glow_p = glow_p.filter(ImageFilter.GaussianBlur(radius=4 * S))
            canvas = Image.alpha_composite(canvas, glow_p)
            dr = ImageDraw.Draw(canvas)
            dr.rounded_rectangle(p_rect, radius=13 * S, fill=(0, 62, 82, 220), outline=CYAN, width=int(1.5 * S))
            # Small glowing circular tracking node
            nx, ny = px + 11 * S, (pill_y0 + pill_y1) // 2
            dr.ellipse((nx - 3 * S, ny - 3 * S, nx + 3 * S, ny + 3 * S), fill=CYAN)
            lbl_vis = _bidi_visual(p_lbl, rtl_base=is_fa)
            lw = _text_w(dr, lbl_vis, f_pill)
            dr.text((px + 14 * S + (pw - 18 * S - lw) / 2, pill_y0 + 7 * S), lbl_vis, fill=CYAN_SOFT, font=f_pill)
        else:
            dr.rounded_rectangle(p_rect, radius=13 * S, fill=(20, 24, 34, 200), outline=(71, 85, 105, 110), width=S)
            lbl_vis = _bidi_visual(p_lbl, rtl_base=is_fa)
            lw = _text_w(dr, lbl_vis, f_pill)
            dr.text((px + (pw - lw) / 2, pill_y0 + 7 * S), lbl_vis, fill=MUTED, font=f_pill)
        px += pw + pill_gap

    # 5. Neon Pricing Hero (y = 208..302 in 1x)
    f_price = _load_font(32 * S, bold=True, persian=False)
    f_trend = _load_font(13 * S, bold=True, persian=True)
    f_toman = _load_font(13 * S, bold=False, persian=True)

    usd_str = _fmt_usd_compact(last_p)
    canvas = _draw_glow_text(
        canvas,
        (cx0 + 18 * S, 208 * S),
        usd_str,
        f_price,
        fill=TEXT,
        glow_color=(0, 229, 255, 85),
        glow_radius=5 * S,
    )
    dr = ImageDraw.Draw(canvas)

    # Trend pill badge (emerald green or crimson) with crisp vector arrow (no Unicode box fallback)
    pct_vis = _to_persian_digits(_fmt_pct(trend_pct))
    arrow_w = 14 * S
    tr_w = _text_w(dr, pct_vis, f_trend) + arrow_w + 22 * S
    tr_x0, tr_y0, tr_x1, tr_y1 = cx1 - 18 * S - tr_w, 214 * S, cx1 - 18 * S, 242 * S
    tr_bg = (6, 78, 59, 205) if is_up else (92, 24, 38, 205)
    dr.rounded_rectangle((tr_x0, tr_y0, tr_x1, tr_y1), radius=11 * S, fill=tr_bg, outline=trend_col, width=S)
    ax0 = int(tr_x0 + 10 * S)
    ay_mid = int((tr_y0 + tr_y1) / 2)
    if is_up:
        dr.line((ax0, ay_mid + 4 * S, ax0 + 9 * S, ay_mid - 4 * S), fill=trend_col, width=2 * S)
        dr.line((ax0 + 3 * S, ay_mid - 4 * S, ax0 + 9 * S, ay_mid - 4 * S, ax0 + 9 * S, ay_mid + 2 * S), fill=trend_col, width=2 * S)
    else:
        dr.line((ax0, ay_mid - 4 * S, ax0 + 9 * S, ay_mid + 4 * S), fill=trend_col, width=2 * S)
        dr.line((ax0 + 3 * S, ay_mid + 4 * S, ax0 + 9 * S, ay_mid + 4 * S, ax0 + 9 * S, ay_mid - 2 * S), fill=trend_col, width=2 * S)
    dr.text((tr_x0 + 10 * S + arrow_w, tr_y0 + 5 * S), pct_vis, fill=trend_col, font=f_trend)

    # Silver local Toman pricing
    if toman_per_usd and toman_per_usd > 0:
        tm_vis = _bidi_visual(_fmt_toman_fa(last_p * toman_per_usd), rtl_base=True)
    else:
        tm_vis = _bidi_visual(f"{_to_persian_digits(str(len(points)))} کندل واقعی · {source}", rtl_base=True)
    dr.text((cx0 + 18 * S, 256 * S), tm_vis, fill=SILVER, font=f_toman)

    # 6. Fluorescent Spline Graph & Translucent Under-Fill (x=34..446, y=292..588 in 1x)
    px0, py0, px1, py1 = 34 * S, 292 * S, 446 * S, 588 * S
    canvas = _glass_panel(
        canvas,
        (px0, py0, px1, py1),
        radius=18 * S,
        fill=(11, 14, 21, 232),
        border=(56, 189, 248, 72),
        top_shine=(255, 255, 255, 24),
        border_width=S,
    )

    gx0, gy0, gx1, gy1 = px0 + 16 * S, py0 + 36 * S, px1 - 16 * S, py1 - 36 * S
    plot_w = gx1 - gx0
    plot_h = gy1 - gy0

    # Dotted horizontal & vertical grids inside plot box
    grid_ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grid_ov)
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gy = int(gy0 + frac * plot_h)
        for dx in range(gx0, gx1, 8 * S):
            gd.line((dx, gy, min(dx + 3 * S, gx1), gy), fill=(148, 163, 184, 34), width=max(1, S // 2))
    n_vgrid = 7
    for k in range(n_vgrid):
        vx_g = int(gx0 + (k / (n_vgrid - 1)) * plot_w)
        for dy in range(gy0, gy1, 8 * S):
            gd.line((vx_g, dy, vx_g, min(dy + 3 * S, gy1)), fill=(148, 163, 184, 26), width=max(1, S // 2))
    canvas = Image.alpha_composite(canvas, grid_ov)

    # Smooth spline coordinates (zero artificial overshoot)
    smooth_y = _smooth_spline(points, target_n=max(220, plot_w // 2))
    span = (hi_p - lo_p) if (hi_p > lo_p) else max(1e-8, last_p * 0.01)
    # Give 10% headroom & footroom inside plot area for clean peak node clearance
    top_pad_y = gy0 + int(plot_h * 0.12)
    bot_pad_y = gy1 - int(plot_h * 0.08)
    usable_h = max(20 * S, bot_pad_y - top_pad_y)

    xs = np.linspace(gx0, gx1, len(smooth_y))
    ys = bot_pad_y - ((smooth_y - lo_p) / span) * usable_h
    coords = [(float(x), float(y)) for x, y in zip(xs, ys)]

    # Shaded translucent gradient under-fill (40% indigo-blue at peak -> 0% at bottom)
    sub_w = plot_w + 1
    sub_h = (gy1 - py0) + 1
    fill_arr = np.zeros((sub_h, sub_w, 4), dtype=np.uint8)
    curve_y_cols = np.interp(np.arange(gx0, gx1 + 1, dtype=np.float64), xs, ys) - py0
    y_grid = np.arange(sub_h, dtype=np.float32)[:, None]
    y_curve_row = curve_y_cols[None, :]
    denom = np.maximum(1.0, (gy1 - py0) - y_curve_row)
    rel = np.clip(1.0 - (y_grid - y_curve_row) / denom, 0.0, 1.0)
    mask_below = y_grid >= y_curve_row

    # Horizontal amber-to-indigo/cyan subtle tint + vertical alpha fade from 102 (~40%) to 0
    tx_plot = np.linspace(0.0, 1.0, sub_w, dtype=np.float32)[None, :]
    fill_r = (79 * (1.0 - tx_plot) + 0 * tx_plot)
    fill_g = (70 * (1.0 - tx_plot) + 185 * tx_plot)
    fill_b = (229 * (1.0 - tx_plot) + 255 * tx_plot)
    fill_a = np.where(mask_below, (rel ** 1.25) * 108.0, 0.0)
    fill_arr[..., 0] = np.broadcast_to(fill_r, (sub_h, sub_w)).astype(np.uint8)
    fill_arr[..., 1] = np.broadcast_to(fill_g, (sub_h, sub_w)).astype(np.uint8)
    fill_arr[..., 2] = np.broadcast_to(fill_b, (sub_h, sub_w)).astype(np.uint8)
    fill_arr[..., 3] = fill_a.astype(np.uint8)
    fill_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    fill_layer.paste(Image.fromarray(fill_arr, mode="RGBA"), (gx0, py0))
    canvas = Image.alpha_composite(canvas, fill_layer)

    # Fluorescent spline curve transitioning from Amber (#FFB300) on left to Neon Cyan (#00E5FF) on right
    curve_mask_thick = Image.new("L", (W, H), 0)
    curve_mask_core = Image.new("L", (W, H), 0)
    ImageDraw.Draw(curve_mask_thick).line(coords, fill=255, width=4 * S, joint="curve")
    ImageDraw.Draw(curve_mask_core).line(coords, fill=255, width=2 * S, joint="curve")

    # Build horizontal amber -> cyan color ramp across full canvas width
    t_curve = np.clip((np.arange(W, dtype=np.float32) - gx0) / max(1.0, float(plot_w)), 0.0, 1.0)
    # Amber (255,179,0) -> Cyan (0,229,255) with smooth midpoint transition
    t_smooth = np.power(t_curve, 0.65)[None, :]
    cr = np.broadcast_to((255 * (1.0 - t_smooth) + 0 * t_smooth).astype(np.uint8), (H, W))
    cg = np.broadcast_to((179 * (1.0 - t_smooth) + 229 * t_smooth).astype(np.uint8), (H, W))
    cb = np.broadcast_to((0 * (1.0 - t_smooth) + 255 * t_smooth).astype(np.uint8), (H, W))

    curve_colored = Image.fromarray(np.stack([cr, cg, cb, np.array(curve_mask_thick)], axis=-1), mode="RGBA")
    halo_wide = curve_colored.filter(ImageFilter.GaussianBlur(radius=9 * S))
    halo_tight = curve_colored.filter(ImageFilter.GaussianBlur(radius=3 * S))
    canvas = Image.alpha_composite(canvas, halo_wide)
    canvas = Image.alpha_composite(canvas, halo_tight)
    canvas = Image.alpha_composite(canvas, curve_colored)

    # Bright inner core highlight for crisp neon legibility
    core_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(core_layer).line(coords, fill=(225, 252, 255, 195), width=max(1, S), joint="curve")
    canvas = Image.alpha_composite(canvas, core_layer)

    # Dynamic Peak Tracker Node, Vertical Dashed Drop Line & Amber-Border Floating Box
    peak_idx = int(np.argmax(smooth_y))
    peak_x = int(round(xs[peak_idx]))
    peak_y = int(round(ys[peak_idx]))

    tracker_ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    td = ImageDraw.Draw(tracker_ov)
    for dy in range(peak_y + 8 * S, gy1, 7 * S):
        td.line((peak_x, dy, peak_x, min(dy + 4 * S, gy1)), fill=(255, 210, 110, 170), width=max(1, S))
    # Peak node halo
    td.ellipse((peak_x - 14 * S, peak_y - 14 * S, peak_x + 14 * S, peak_y + 14 * S), fill=(0, 240, 255, 100))
    tracker_ov = tracker_ov.filter(ImageFilter.GaussianBlur(radius=4 * S))
    canvas = Image.alpha_composite(canvas, tracker_ov)

    dr = ImageDraw.Draw(canvas)
    dr.ellipse((peak_x - 7 * S, peak_y - 7 * S, peak_x + 7 * S, peak_y + 7 * S), fill=(255, 255, 255, 255), outline=AMBER, width=2 * S)
    dr.ellipse((peak_x - 3 * S, peak_y - 3 * S, peak_x + 3 * S, peak_y + 3 * S), fill=CYAN)

    # Floating Metadata Box with Amber-Glow Border (#FFB300 -> #1A1A1F)
    f_box_title = _load_font(10 * S, bold=True, persian=True)
    f_box_sub = _load_font(9 * S, bold=False, persian=True)
    peak_usd = _fmt_usd_compact(hi_p)
    box_line1 = _bidi_visual(f"اوج قیمت: {peak_usd}", rtl_base=True)
    now_hhmm = _to_persian_digits(datetime.now().strftime("%H:%M"))
    box_line2 = _bidi_visual(f"امروز - {now_hhmm}", rtl_base=True)

    bw_box = int(max(_text_w(dr, box_line1, f_box_title), _text_w(dr, box_line2, f_box_sub)) + 24 * S)
    bh_box = 42 * S
    # Position cleanly left or right of peak_x without clipping plot edges
    if peak_x + 14 * S + bw_box <= px1 - 8 * S:
        bx0 = peak_x + 12 * S
    else:
        bx0 = max(px0 + 8 * S, peak_x - 12 * S - bw_box)
    by0 = max(py0 + 8 * S, min(peak_y - bh_box // 2, gy1 - bh_box - 10 * S))
    bx1, by1 = bx0 + bw_box, by0 + bh_box

    # Amber-glow floating callout box
    box_glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(box_glow).rounded_rectangle((bx0, by0, bx1, by1), radius=10 * S, outline=AMBER, width=2 * S)
    box_glow = box_glow.filter(ImageFilter.GaussianBlur(radius=4 * S))
    canvas = Image.alpha_composite(canvas, box_glow)

    dr = ImageDraw.Draw(canvas)
    dr.rounded_rectangle((bx0, by0, bx1, by1), radius=10 * S, fill=(22, 23, 29, 238), outline=AMBER, width=int(1.4 * S))
    dr.text((bx0 + 11 * S, by0 + 6 * S), box_line1, fill=(255, 224, 130, 255), font=f_box_title)
    dr.text((bx0 + 11 * S, by0 + 23 * S), box_line2, fill=SILVER, font=f_box_sub)

    # Subtle Y-axis min/max tags on top-left & bottom-left inside plot
    f_axis = _load_font(9 * S, bold=False, persian=True)
    dr.text((px0 + 14 * S, py0 + 10 * S), _fmt_usd_compact(hi_p), fill=(148, 163, 184, 210), font=f_axis)
    dr.text((px0 + 14 * S, gy1 - 14 * S), _fmt_usd_compact(lo_p), fill=(148, 163, 184, 185), font=f_axis)

    # X-axis Persian-RTL Weekday Labels (or timeframe ticks for 24h/30d/all)
    if days <= 1:
        x_labels = ("۰۰:۰۰", "۰۶:۰۰", "۱۲:۰۰", "۱۸:۰۰", "۲۴:۰۰")
    elif days <= 7:
        x_labels = _WEEKDAYS_FA
    elif days <= 30:
        x_labels = ("هفته ۱", "هفته ۲", "هفته ۳", "هفته ۴", "امروز")
    else:
        x_labels = ("آغاز", "۳ ماه", "۶ ماه", "۹ ماه", "اکنون")

    f_x = _load_font(9 * S, bold=False, persian=True)
    n_xl = len(x_labels)
    for idx_lbl, lbl in enumerate(x_labels):
        vis_lbl = _bidi_visual(lbl, rtl_base=True)
        lw = _text_w(dr, vis_lbl, f_x)
        lx = gx0 + (idx_lbl / max(1, n_xl - 1)) * plot_w - lw / 2
        lx = max(px0 + 8 * S, min(px1 - 8 * S - lw, lx))
        dr.text((lx, py1 - 24 * S), vis_lbl, fill=MUTED if idx_lbl < n_xl - 1 else CYAN_SOFT, font=f_x)

    # 7. Bottom High-Density Data Widgets (y = 602..804 in 1x)
    low_val = float(low_24h) if low_24h else lo_p
    high_val = float(high_24h) if high_24h else hi_p
    card_gap = 10 * S
    half_w = ((cx1 - cx0) - 36 * S - card_gap) // 2
    wy0, wy1 = 602 * S, 692 * S
    wx_left0, wx_left1 = cx0 + 18 * S, cx0 + 18 * S + half_w
    wx_right0, wx_right1 = wx_left1 + card_gap, cx1 - 18 * S

    canvas = _glass_panel(canvas, (wx_left0, wy0, wx_left1, wy1), radius=14 * S, fill=(14, 18, 28, 224), border=(56, 189, 248, 72))
    canvas = _glass_panel(canvas, (wx_right0, wy0, wx_right1, wy1), radius=14 * S, fill=(14, 18, 28, 224), border=(255, 179, 0, 76))
    dr = ImageDraw.Draw(canvas)

    f_w_lbl = _load_font(10 * S, bold=False, persian=True)
    f_w_val = _load_font(15 * S, bold=True, persian=False)

    # Left mini-card: کمترین ۲۴ساعت + miniature bar chart
    lbl_low_vis = _bidi_visual("کمترین ۲۴ساعت", rtl_base=True)
    dr.text((wx_left0 + 12 * S, wy0 + 10 * S), lbl_low_vis, fill=MUTED, font=f_w_lbl)
    dr.text((wx_left0 + 12 * S, wy0 + 30 * S), _fmt_usd_compact(low_val), fill=CYAN_SOFT, font=f_w_val)
    # Miniature bars (derived from real tail points)
    sample_bars = points[-7:] if len(points) >= 7 else points
    b_lo, b_hi = min(sample_bars), max(sample_bars)
    b_span = (b_hi - b_lo) if b_hi > b_lo else 1.0
    for bi, bv in enumerate(sample_bars):
        norm = 0.25 + 0.75 * ((bv - b_lo) / b_span)
        bh = int(18 * S * norm)
        bx_b = wx_left0 + 12 * S + bi * 11 * S
        by_b1 = wy1 - 10 * S
        dr.rounded_rectangle((bx_b, by_b1 - bh, bx_b + 6 * S, by_b1), radius=2 * S, fill=(0, 229, 255, 195))

    # Right mini-card: بیشترین ۲۴ساعت + miniature bar chart
    lbl_high_vis = _bidi_visual("بیشترین ۲۴ساعت", rtl_base=True)
    dr.text((wx_right0 + 12 * S, wy0 + 10 * S), lbl_high_vis, fill=MUTED, font=f_w_lbl)
    dr.text((wx_right0 + 12 * S, wy0 + 30 * S), _fmt_usd_compact(high_val), fill=(255, 224, 130, 255), font=f_w_val)
    for bi, bv in enumerate(sample_bars):
        norm = 0.25 + 0.75 * ((bv - b_lo) / b_span)
        bh = int(18 * S * norm)
        bx_b = wx_right0 + 12 * S + bi * 11 * S
        by_b1 = wy1 - 10 * S
        b_col = AMBER if bv == b_hi else (245, 158, 11, 165)
        dr.rounded_rectangle((bx_b, by_b1 - bh, bx_b + 6 * S, by_b1), radius=2 * S, fill=b_col)

    # Wide cyber momentum & stats card (y = 704..804 in 1x)
    my0, my1 = 704 * S, 804 * S
    canvas = _glass_panel(
        canvas,
        (cx0 + 18 * S, my0, cx1 - 18 * S, my1),
        radius=15 * S,
        fill=(14, 18, 28, 226),
        border=(0, 240, 255, 82),
    )
    dr = ImageDraw.Draw(canvas)

    period_fa = "۲۴ ساعته" if days <= 1 else ("۷ روزه" if days <= 7 else ("۳۰ روزه" if days <= 30 else "کلی"))
    growth_str = f"رشد {period_fa}: {_to_persian_digits(_fmt_pct(pct_period))}"
    growth_vis = _bidi_visual(growth_str, rtl_base=True)
    f_mom = _load_font(12 * S, bold=True, persian=True)
    dr.text((cx0 + 30 * S, my0 + 12 * S), growth_vis, fill=EMERALD if pct_period >= 0 else CRIMSON, font=f_mom)

    if volume_24h:
        vol_vis = _bidi_visual(f"حجم ۲۴ساعت: {_fmt_big_usd(volume_24h)}", rtl_base=True)
    else:
        vol_vis = _bidi_visual(f"{_to_persian_digits(str(len(points)))} کندل  ·  {source}", rtl_base=True)
    vw = _text_w(dr, vol_vis, f_w_lbl)
    dr.text((cx1 - 30 * S - vw, my0 + 14 * S), vol_vis, fill=SILVER, font=f_w_lbl)

    # 3-row segmented cyber progress bars (reference image 3 style)
    range_pos = (last_p - lo_p) / span if span > 0 else 0.5
    mom_norm = min(1.0, max(0.15, abs(pct_period) / 15.0))
    vol_norm = min(1.0, max(0.25, len(points) / 48.0))
    bar_rows = (
        ("موقعیت بازه", range_pos, CYAN),
        ("مومنتوم روند", mom_norm, EMERALD if pct_period >= 0 else CRIMSON),
        ("عمق داده", vol_norm, AMBER),
    )
    f_seg_lbl = _load_font(9 * S, bold=False, persian=True)
    n_segs = 12
    seg_w = 15 * S
    seg_h = 8 * S
    seg_gap = 4 * S
    seg_x_start = cx0 + 30 * S
    for r_idx, (r_lbl, ratio, seg_col) in enumerate(bar_rows):
        ry = my0 + 40 * S + r_idx * 18 * S
        active_segs = max(1, min(n_segs, int(round(ratio * n_segs))))
        for si in range(n_segs):
            sx0 = seg_x_start + si * (seg_w + seg_gap)
            col = seg_col if si < active_segs else (42, 48, 64, 190)
            dr.rounded_rectangle((sx0, ry, sx0 + seg_w, ry + seg_h), radius=3 * S, fill=col)
        rl_vis = _bidi_visual(r_lbl, rtl_base=True)
        rw = _text_w(dr, rl_vis, f_seg_lbl)
        dr.text((cx1 - 30 * S - rw, ry - 2 * S), rl_vis, fill=MUTED, font=f_seg_lbl)

    # 8. Bottom Translucent Footer Action Cards: [بازگشت] & [منوی اصلی] (y = 836..896 in 1x)
    fy0, fy1 = 836 * S, 894 * S
    btn_gap = 12 * S
    btn_w = ((cx1 - cx0) - btn_gap) // 2
    b_left = (cx0, fy0, cx0 + btn_w, fy1)
    b_right = (cx0 + btn_w + btn_gap, fy0, cx1, fy1)

    # Left card: Back (Primary Cyber Blue)
    canvas = _glass_panel(
        canvas,
        b_left,
        radius=16 * S,
        fill=(18, 44, 78, 218),
        border=(56, 189, 248, 175),
        top_shine=(186, 230, 253, 80),
        border_width=int(1.5 * S),
    )
    # Right card: Main Menu (Danger Crimson)
    canvas = _glass_panel(
        canvas,
        b_right,
        radius=16 * S,
        fill=(72, 20, 34, 218),
        border=(248, 113, 113, 175),
        top_shine=(254, 202, 202, 80),
        border_width=int(1.5 * S),
    )
    dr = ImageDraw.Draw(canvas)
    f_btn = _load_font(14 * S, bold=True, persian=True)

    # Draw crisp vector Back arrow + "بازگشت"
    back_vis = _bidi_visual("بازگشت", rtl_base=True)
    bw_txt = _text_w(dr, back_vis, f_btn)
    b_cx = (b_left[0] + b_left[2]) / 2
    b_cy = (fy0 + fy1) / 2
    ax = int(b_cx - bw_txt / 2 - 12 * S)
    ay = int(b_cy)
    dr.line((ax + 9 * S, ay, ax - 3 * S, ay), fill=(125, 211, 252, 255), width=2 * S)
    dr.line((ax + 2 * S, ay - 5 * S, ax - 4 * S, ay, ax + 2 * S, ay + 5 * S), fill=(125, 211, 252, 255), width=2 * S)
    dr.text((ax + 16 * S, b_cy - 10 * S), back_vis, fill=(224, 242, 254, 255), font=f_btn)

    # Draw crisp vector Home icon + "منوی اصلی"
    home_vis = _bidi_visual("منوی اصلی", rtl_base=True)
    hw_txt = _text_w(dr, home_vis, f_btn)
    h_cx = (b_right[0] + b_right[2]) / 2
    hx = int(h_cx - hw_txt / 2 - 12 * S)
    hy = int(b_cy)
    dr.polygon([(hx - 7 * S, hy - 1 * S), (hx, hy - 7 * S), (hx + 7 * S, hy - 1 * S)], outline=(254, 202, 202, 255), width=int(1.6 * S))
    dr.rectangle((hx - 5 * S, hy - 1 * S, hx + 5 * S, hy + 6 * S), outline=(254, 202, 202, 255), width=int(1.6 * S))
    dr.text((hx + 14 * S, b_cy - 10 * S), home_vis, fill=(254, 226, 226, 255), font=f_btn)

    # Downsample 2x -> 480x920 LANCZOS high-DPI PNG
    final_img = canvas.convert("RGB").resize((W_OUT, H_OUT), Image.Resampling.LANCZOS)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    final_img.save(out_path, "PNG", optimize=True, dpi=(192, 192))
    return out_path


def render_market_overview_image(
    quotes: list[CoinQuote],
    snap: MetalsSnapshot | None,
    mood: MarketMood | None,
    out_path: Path,
) -> Path:
    """Render a crisp 1280x900 cyber-glass Market Overview PNG (Gold/Copper/Silver Global & Iran + Best->Worst + Top Coins)."""
    W, H = 1280, 900
    TEXT = (245, 249, 255, 255)
    MUTED = (165, 184, 212, 255)
    GREEN = (0, 230, 118, 255)
    GREEN_BG = (12, 72, 52, 215)
    RED = (255, 82, 82, 255)
    RED_BG = (92, 24, 38, 215)
    GOLD = (255, 193, 7, 255)
    BLUE = (96, 165, 250, 255)
    CYAN = (0, 240, 255, 255)

    canvas = _make_glass_backdrop(W, H)

    f_title = _load_font(28, bold=True)
    f_sub = _load_font(15, bold=False)
    f_sec = _load_font(17, bold=True)
    f_sym = _load_font(18, bold=True)
    f_price = _load_font(20, bold=True)
    f_badge = _load_font(14, bold=True)
    f_small = _load_font(13, bold=False)

    # Header Glass Band
    canvas = _glass_panel(canvas, (24, 20, W - 24, 112), radius=18, fill=(18, 22, 32, 212), border=(0, 240, 255, 115))

    # Section 1: Gold, Copper, Silver — Global Markets & Iran Market
    y_met = 128
    mc_gap = 14
    mc_w = (W - 48 - mc_gap * 2) // 3
    mc_h = 88
    for idx in range(6):
        row, col = divmod(idx, 3)
        x0 = 24 + col * (mc_w + mc_gap)
        y0 = y_met + 28 + row * (mc_h + mc_gap)
        b_col = (255, 179, 0, 112) if row == 0 else (0, 229, 255, 102)
        canvas = _glass_panel(canvas, (x0, y0, x0 + mc_w, y0 + mc_h), radius=15, border=b_col)

    # Section 2: Top 10 Crypto Cards (2 rows x 5 cols)
    y_cr = 362
    top_coins = [q for q in quotes if q.symbol != "USDT"][:10]
    gap = 14
    card_w = (W - 48 - gap * 4) // 5
    card_h = 112
    for idx in range(len(top_coins)):
        row, col = divmod(idx, 5)
        x0 = 24 + col * (card_w + gap)
        y0 = y_cr + 28 + row * (card_h + gap)
        canvas = _glass_panel(canvas, (x0, y0, x0 + card_w, y0 + card_h), radius=15)

    # Section 3: Best Performers FIRST, Worst Performers AFTER
    y_mov = 644
    mov_y0 = y_mov + 28
    half_w = (W - 48 - 16) // 2
    canvas = _glass_panel(
        canvas, (24, mov_y0, 24 + half_w, mov_y0 + 196), radius=16,
        fill=(14, 34, 38, 198), border=(0, 230, 118, 128), border_width=2,
    )
    canvas = _glass_panel(
        canvas, (24 + half_w + 16, mov_y0, W - 24, mov_y0 + 196), radius=16,
        fill=(40, 18, 30, 198), border=(255, 82, 82, 128), border_width=2,
    )

    draw = ImageDraw.Draw(canvas)

    # Header Content
    draw.text((46, 33), "CHANTEH  |  LIVE MARKET OVERVIEW", fill=CYAN, font=f_title)
    ts = quotes[0].fetched_at if quotes and quotes[0].fetched_at else (snap.fetched_at if snap else "")
    draw.text((46, 73), f"Tracked: {len(quotes)} Coins  |  Global & Iran Live Feeds  |  Updated {ts}", fill=MUTED, font=f_sub)

    rx = W - 46
    if mood and mood.btc_dominance is not None:
        dom_txt = f"BTC Dom: {mood.btc_dominance:.1f}%"
        if mood.total_mcap_usd:
            dom_txt += f"  |  MCap: {_fmt_big_usd(mood.total_mcap_usd)}"
        bw = int(draw.textlength(dom_txt, font=f_badge)) + 26
        draw.rounded_rectangle((rx - bw, 31, rx, 61), radius=10, fill=(16, 40, 68, 224), outline=BLUE, width=1)
        draw.text((rx - bw + 13, 38), dom_txt, fill=CYAN, font=f_badge)

    if mood and mood.fng_value is not None:
        v = mood.fng_value
        lbl = mood.fng_label or ""
        f_col = RED if v < 35 else (GOLD if v < 60 else GREEN)
        f_bg = RED_BG if v < 35 else ((74, 58, 20, 214) if v < 60 else GREEN_BG)
        fng_txt = f"Fear & Greed: {v}/100 ({lbl})"
        bw = int(draw.textlength(fng_txt, font=f_badge)) + 26
        draw.rounded_rectangle((rx - bw, 68, rx, 98), radius=10, fill=f_bg, outline=f_col, width=1)
        draw.text((rx - bw + 13, 75), fng_txt, fill=f_col, font=f_badge)

    # Section 1 Content
    draw.text((28, y_met), "GOLD · COPPER · SILVER   (ROW 1: GLOBAL MARKETS   |   ROW 2: IRAN MARKET)", fill=GOLD, font=f_sec)
    items = snap.items if snap else {}
    metal_cards = [
        ("Global Gold Ounce (XAU)", _fmt_usd_compact(items["XAU"].price) if "XAU" in items else "N/A", items["XAU"].change_pct if "XAU" in items else None),
        ("Global Copper (HG / lb)", f"{_fmt_usd_compact(items['COPPER'].price)}/lb" if "COPPER" in items else "N/A", None),
        ("Global Silver Ounce (XAG)", _fmt_usd_compact(items["XAG"].price) if "XAG" in items else "N/A", items["XAG"].change_pct if "XAG" in items else None),
        ("Iran Gold 18K (1g)", _fmt_toman_ascii(items["GOLD18"].price) if "GOLD18" in items else "N/A", items["GOLD18"].change_pct if "GOLD18" in items else None),
        ("Iran Emami Coin", _fmt_toman_ascii(items["SEKEE"].price) if "SEKEE" in items else "N/A", items["SEKEE"].change_pct if "SEKEE" in items else None),
        ("Iran USD / USDT", f"{_fmt_toman_ascii(snap.dollar_toman)} | {_fmt_toman_ascii(snap.usdt_toman)}" if snap else "N/A", items["USD_IRT"].change_pct if "USD_IRT" in items else None),
    ]
    for idx, (label, val_str, chg) in enumerate(metal_cards):
        row, col = divmod(idx, 3)
        x0 = 24 + col * (mc_w + mc_gap)
        y0 = y_met + 28 + row * (mc_h + mc_gap)
        x1 = x0 + mc_w
        draw.text((x0 + 16, y0 + 12), label, fill=MUTED, font=f_sub)
        if chg is not None and chg != 0:
            c_col = GREEN if chg >= 0 else RED
            pt = _fmt_pct(chg)
            draw.text((x1 - int(draw.textlength(pt, font=f_badge)) - 14, y0 + 12), pt, fill=c_col, font=f_badge)
        draw.text((x0 + 16, y0 + 44), val_str, fill=GOLD if idx < 5 else TEXT, font=f_price if idx != 5 else f_sym)

    # Section 2 Content
    draw.text((28, y_cr), "TOP CRYPTOCURRENCIES (USD · 24H · 7D · 30D)", fill=CYAN, font=f_sec)
    for idx, q in enumerate(top_coins):
        row, col = divmod(idx, 5)
        x0 = 24 + col * (card_w + gap)
        y0 = y_cr + 28 + row * (card_h + gap)
        x1 = x0 + card_w
        draw.text((x0 + 14, y0 + 12), q.symbol, fill=TEXT, font=f_sym)
        c24 = q.change_24h
        p_col = GREEN if (c24 is not None and c24 >= 0) else (RED if c24 is not None else MUTED)
        p_bg = GREEN_BG if (c24 is not None and c24 >= 0) else (RED_BG if c24 is not None else (34, 48, 72, 200))
        p_txt = _fmt_pct(c24)
        pw = int(draw.textlength(p_txt, font=f_badge)) + 16
        draw.rounded_rectangle((x1 - pw - 12, y0 + 11, x1 - 12, y0 + 35), radius=8, fill=p_bg)
        draw.text((x1 - pw - 4, y0 + 15), p_txt, fill=p_col, font=f_badge)
        draw.text((x0 + 14, y0 + 45), _fmt_usd_compact(q.price_usd), fill=TEXT, font=f_price)
        sub_parts = []
        if q.change_7d is not None:
            sub_parts.append(f"7d: {_fmt_pct(q.change_7d)}")
        if q.change_30d is not None:
            sub_parts.append(f"30d: {_fmt_pct(q.change_30d)}")
        if not sub_parts and q.source:
            sub_parts.append(q.source)
        draw.text((x0 + 14, y0 + 80), "  |  ".join(sub_parts), fill=MUTED, font=f_small)

    # Section 3 Content
    draw.text((28, y_mov), "24H MOVERS ACROSS COINS   (BEST FIRST  ->  WORST AFTER)", fill=CYAN, font=f_sec)
    draw.text((42, mov_y0 + 14), "BEST PERFORMERS (24H)", fill=GREEN, font=f_badge)
    draw.text((42 + half_w + 16, mov_y0 + 14), "WORST PERFORMERS (24H)", fill=RED, font=f_badge)

    with_chg = [q for q in quotes if q.change_24h is not None and q.symbol != "USDT"]
    gainers = sorted(with_chg, key=lambda x: x.change_24h or 0, reverse=True)[:5]
    losers = sorted(with_chg, key=lambda x: x.change_24h or 0)[:5]
    for i, g in enumerate(gainers):
        gy = mov_y0 + 46 + i * 28
        draw.text((42, gy), f"{i + 1}. {g.symbol:<6}  {_fmt_usd_compact(g.price_usd)}", fill=TEXT, font=f_sub)
        pt = _fmt_pct(g.change_24h)
        draw.text((24 + half_w - int(draw.textlength(pt, font=f_badge)) - 18, gy), pt, fill=GREEN, font=f_badge)
    for i, lo in enumerate(losers):
        ly = mov_y0 + 46 + i * 28
        lx = 42 + half_w + 16
        draw.text((lx, ly), f"{i + 1}. {lo.symbol:<6}  {_fmt_usd_compact(lo.price_usd)}", fill=TEXT, font=f_sub)
        pt = _fmt_pct(lo.change_24h)
        draw.text((W - 42 - int(draw.textlength(pt, font=f_badge)), ly), pt, fill=RED, font=f_badge)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out_path, "PNG", optimize=True)
    return out_path


def render_coin_quote_image(q: CoinQuote, out_path: Path) -> Path:
    """Render a crisp 920x430 cyber-glass Live Price Card PNG for an individual coin (zero watermarks)."""
    W, H = 920, 430
    TEXT = (245, 249, 255, 255)
    MUTED = (165, 184, 212, 255)
    GREEN = (0, 230, 118, 255)
    GREEN_BG = (12, 72, 52, 215)
    RED = (255, 82, 82, 255)
    RED_BG = (92, 24, 38, 215)
    GOLD = (255, 193, 7, 255)
    CYAN = (0, 240, 255, 255)

    canvas = _make_glass_backdrop(W, H)
    canvas = _draw_gradient_glass_card(canvas, (22, 20, W - 22, H - 20), radius=22, scale=1)
    canvas = _glass_panel(canvas, (46, 206, 444, 304), radius=14, fill=(14, 18, 28, 215), border=(0, 229, 255, 80))
    canvas = _glass_panel(canvas, (466, 206, W - 46, 304), radius=14, fill=(14, 18, 28, 215), border=(255, 179, 0, 80))
    canvas = _draw_coin_medallion(canvas, 76, 70, 24, q.symbol, scale=1)

    draw = ImageDraw.Draw(canvas)
    f_sym = _load_font(32, bold=True)
    f_price = _load_font(44, bold=True)
    f_sub = _load_font(17, bold=False)
    f_lbl = _load_font(14, bold=False)
    f_val = _load_font(20, bold=True)
    f_badge = _load_font(15, bold=True)

    en_name = _COIN_EN_NAMES.get(q.symbol.upper(), q.symbol)
    draw.text((114, 50), f"{en_name} ({q.symbol}) / USD", fill=TEXT, font=f_sym)
    meta = f"{q.source or 'Live'}  |  {q.fetched_at}"
    draw.text((W - 48 - int(draw.textlength(meta, font=f_sub)), 58), meta, fill=MUTED, font=f_sub)

    draw.text((48, 108), _fmt_usd_compact(q.price_usd), fill=TEXT, font=f_price)
    if q.toman_per_usd:
        tm_txt = f"Iran: {_fmt_toman_ascii(q.price_usd * q.toman_per_usd)}"
        draw.text((48, 166), tm_txt, fill=GOLD, font=f_sub)

    px = W - 48
    for lbl, val in reversed((("24H", q.change_24h), ("7D", q.change_7d), ("30D", q.change_30d))):
        if val is None:
            continue
        col = GREEN if val >= 0 else RED
        bg = GREEN_BG if val >= 0 else RED_BG
        txt = f"{lbl}: {_fmt_pct(val)}"
        tw = int(draw.textlength(txt, font=f_badge)) + 24
        draw.rounded_rectangle((px - tw, 120, px, 154), radius=10, fill=bg, outline=col, width=1)
        draw.text((px - tw + 12, 128), txt, fill=col, font=f_badge)
        px -= tw + 10

    draw.text((64, 220), "24H PRICE RANGE", fill=CYAN, font=f_lbl)
    if q.low_24h and q.high_24h and q.high_24h > q.low_24h:
        draw.text((64, 246), f"{_fmt_usd_compact(q.low_24h)}  —  {_fmt_usd_compact(q.high_24h)}", fill=TEXT, font=f_val)
        bar_x0, bar_x1, bar_y = 64, 424, 284
        draw.rounded_rectangle((bar_x0, bar_y, bar_x1, bar_y + 8), radius=4, fill=(40, 52, 74, 255))
        ratio = max(0.0, min(1.0, (q.price_usd - q.low_24h) / (q.high_24h - q.low_24h)))
        knob_x = int(bar_x0 + ratio * (bar_x1 - bar_x0))
        draw.rounded_rectangle((bar_x0, bar_y, max(bar_x0 + 8, knob_x), bar_y + 8), radius=4, fill=CYAN)
        draw.ellipse((knob_x - 6, bar_y - 2, knob_x + 6, bar_y + 10), fill=TEXT)
    else:
        draw.text((64, 252), "Live Spot Quote", fill=MUTED, font=f_val)

    draw.text((484, 220), "MARKET CAP  /  24H VOLUME", fill=GOLD, font=f_lbl)
    draw.text((484, 252), f"{_fmt_big_usd(q.market_cap)}   |   {_fmt_big_usd(q.volume_24h)}", fill=TEXT, font=f_val)

    draw.text((48, H - 56), "Chanteh  |  Real-Time Public Market Data  ·  Zero Paid APIs", fill=MUTED, font=f_lbl)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out_path, "PNG", optimize=True)
    return out_path

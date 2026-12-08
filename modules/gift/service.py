"""Pure in-memory interactive gift codes, HTML mini-site templates, SMS & voice-call preview service.

Strictly UI-agnostic (no aiogram/bot_ui/database imports). Zero paid APIs or external gateways.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import html
import re
import secrets

CHANTEH_SIGNATURE = "ارسال‌شده با ربات چنته | @ChantehTools_bot"
CHANTEH_HTML_FOOTER = "✨ ساخته شده با ربات چنته — @ChantehTools_bot"
CHANTEH_VOICE_SIGNATURE = "این پیام از طرف ربات چنته برای شما ارسال شد."


@dataclass(frozen=True)
class TemplateTheme:
    key: str
    label: str
    badge: str
    accent_from: str
    accent_to: str
    default_headline: str


@dataclass(frozen=True)
class GiftRecord:
    code: str
    creator_id: int
    mode: str  # "simple" | "template"
    recipient: str
    message: str
    theme_key: str = ""
    photo_file_id: str | None = None
    html_content: str = ""
    created_at: str = ""


TEMPLATE_THEMES: dict[str, TemplateTheme] = {
    "bday": TemplateTheme(
        key="bday",
        label="🎂 تولد",
        badge="جشن تولد اختصاصی",
        accent_from="#ff9f1c",
        accent_to="#00e5ff",
        default_headline="تولدت هزار بار مبارک باشه!",
    ),
    "peace": TemplateTheme(
        key="peace",
        label="🕊️ آشتی‌کنان",
        badge="پیام صلح و دلجویی",
        accent_from="#38bdf8",
        accent_to="#34d399",
        default_headline="بیا قهرو بذاریم کنار، دلم برات تنگ شده!",
    ),
    "secret": TemplateTheme(
        key="secret",
        label="💌 حرف نگفته",
        badge="اعتراف محرمانه و صمیمی",
        accent_from="#f472b6",
        accent_to="#818cf8",
        default_headline="یه حرفی بود که همیشه می‌خواستم بهت بگم…",
    ),
    "win": TemplateTheme(
        key="win",
        label="🏆 تبریک موفقیت",
        badge="افتخار و موفقیت درخشان",
        accent_from="#fbbf24",
        accent_to="#22d3ee",
        default_headline="دمت گرم! این موفقیت واقعاً حقت بود!",
    ),
}

SMS_TEMPLATES: dict[str, tuple[str, str]] = {
    "bday": (
        "🎂 تبریک تولد صمیمی",
        "سلام رفیقِ بامرام! تولدت کلی مبارک باشه؛ امیدوارم امسال فقط خبرهای خفن و خنده‌های از ته دل برات ردیف بشه (کیکِ ما یادت نره!).",
    ),
    "peace": (
        "🕊️ آشتی‌کنان و دلجویی",
        "سلام! راستش بدون تو خیلی حوصله‌سربره؛ قهر بسه دیگه، بیا آشتی کنیم و مثل قدیم یه چایی بزنیم به بدن!",
    ),
    "secret": (
        "💌 حرف نگفته / ناشناس",
        "یه پیام ناشناس ولی صددرصد واقعی: بودنت حالِ اطرافیانت رو خیلی خوب می‌کنه، حتی اگه هیچ‌وقت به روت نیارن!",
    ),
}

VOICE_NARRATORS: dict[str, tuple[str, str]] = {
    "happy": (
        "🎙️ گوینده شاد و پرانرژی (تولد)",
        "سلام و درودِ پرانرژی! وقتِ جشن و سورپرایزه؛ یه رفیقِ باحال برات آرزو کرده همیشه لبت خندون و دلت شاد بمونه!",
    ),
    "warm": (
        "🎙️ گوینده صمیمی و احساسی",
        "سلام دوست عزیز؛ یکی که خیلی براش مهمی خواست با این تماس یادت بیاره چقدر حضورِت ارزشمنده و همیشه به یادته.",
    ),
    "mystery": (
        "🎙️ گوینده مرموز و ناشناس",
        "سلام… این یه تماسِ محرمانه‌ست از طرفِ یه فرستنده مرموز که گفته خیلی وقته می‌خواست بگه دمت گرم و هواتو داره!",
    ),
}

_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_SAFE_CODE_RE = re.compile(r"^[A-Z0-9\-]{3,24}$")


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def normalize_iran_mobile(raw: str) -> str | None:
    """Normalize Persian/Arabic digits and validate `09xxxxxxxxx` format."""
    cleaned = re.sub(r"[\s\-().]", "", (raw or "").translate(_PERSIAN_DIGITS))
    if cleaned.startswith("+98"):
        cleaned = "0" + cleaned[3:]
    elif cleaned.startswith("0098"):
        cleaned = "0" + cleaned[4:]
    if re.fullmatch(r"09\d{9}", cleaned):
        return cleaned
    return None


def build_sms_body(raw_text: str) -> str:
    body = (raw_text or "").strip()
    if CHANTEH_SIGNATURE in body:
        return body
    return f"{body}\n— {CHANTEH_SIGNATURE}"


def build_voice_script(raw_text: str) -> str:
    body = (raw_text or "").strip()
    if CHANTEH_VOICE_SIGNATURE in body:
        return body
    return f"{body}\n\n«{CHANTEH_VOICE_SIGNATURE}»"


def render_minisite_html(
    theme_key: str,
    recipient: str,
    message: str,
    *,
    photo_data_uri: str | None = None,
) -> str:
    """Generate a standalone, self-contained RTL Persian animated frosted-glass HTML mini-site."""
    th = TEMPLATE_THEMES.get(theme_key) or TEMPLATE_THEMES["bday"]
    safe_rec = html.escape((recipient or "دوست عزیز").strip())
    safe_msg = html.escape((message or th.default_headline).strip()).replace("\n", "<br>")
    safe_badge = html.escape(th.badge)
    safe_head = html.escape(th.default_headline)
    safe_footer = html.escape(CHANTEH_HTML_FOOTER)

    photo_block = ""
    if photo_data_uri and photo_data_uri.startswith("data:image/"):
        photo_block = (
            f'<div class="photo-wrap"><img src="{html.escape(photo_data_uri, quote=True)}" '
            f'alt="هدیه تصویری"></div>'
        )

    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{safe_badge} — {safe_rec}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    min-height: 100vh;
    font-family: Tahoma, Vazirmatn, "Segoe UI", sans-serif;
    background: radial-gradient(circle at 18% 20%, {th.accent_from}33, transparent 45%),
                radial-gradient(circle at 82% 78%, {th.accent_to}33, transparent 45%),
                #0a0b0d;
    color: #f4f8ff;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 20px;
    overflow-x: hidden;
  }}
  canvas#fx {{ position: fixed; inset: 0; pointer-events: none; z-index: 5; }}
  .card {{
    position: relative;
    z-index: 10;
    width: 100%;
    max-width: 460px;
    background: linear-gradient(160deg, rgba(30, 34, 45, 0.88), rgba(18, 19, 24, 0.94));
    border: 1.5px solid rgba(255, 255, 255, 0.14);
    border-radius: 26px;
    padding: 28px 24px;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65), 0 0 36px {th.accent_to}26;
    backdrop-filter: blur(18px);
    text-align: center;
  }}
  .badge {{
    display: inline-block;
    padding: 6px 14px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: bold;
    background: linear-gradient(90deg, {th.accent_from}30, {th.accent_to}30);
    border: 1px solid {th.accent_to}88;
    color: #e0f7ff;
    margin-bottom: 16px;
  }}
  .gift-btn {{
    display: inline-flex;
    flex-direction: column;
    align-items: center;
    gap: 10px;
    margin: 18px auto;
    padding: 22px 28px;
    border-radius: 22px;
    border: 1px solid {th.accent_from}88;
    background: rgba(255, 255, 255, 0.05);
    color: #fff;
    cursor: pointer;
    font-size: 16px;
    font-weight: bold;
    transition: transform .25s ease, box-shadow .25s ease;
  }}
  .gift-btn:hover {{ transform: translateY(-3px) scale(1.03); box-shadow: 0 0 26px {th.accent_from}55; }}
  .gift-icon {{ font-size: 54px; animation: float 2.2s ease-in-out infinite; }}
  @keyframes float {{ 0%, 100% {{ transform: translateY(0); }} 50% {{ transform: translateY(-8px); }} }}
  .reveal {{ display: none; animation: fadeIn .6s ease forwards; }}
  .reveal.open {{ display: block; }}
  @keyframes fadeIn {{ from {{ opacity: 0; transform: translateY(10px); }} to {{ opacity: 1; transform: translateY(0); }} }}
  h1 {{ font-size: 22px; margin-bottom: 8px; color: #fff; }}
  .sub {{ font-size: 13px; color: #94a3b8; margin-bottom: 18px; }}
  .msg-box {{
    text-align: right;
    line-height: 1.9;
    font-size: 15px;
    background: rgba(10, 12, 18, 0.65);
    border-right: 3px solid {th.accent_to};
    border-radius: 14px;
    padding: 16px 18px;
    margin: 16px 0;
    color: #e2e8f0;
  }}
  .photo-wrap {{ margin: 14px 0; border-radius: 16px; overflow: hidden; border: 1px solid rgba(255,255,255,.14); }}
  .photo-wrap img {{ width: 100%; display: block; max-height: 280px; object-fit: cover; }}
  footer {{
    margin-top: 22px;
    padding-top: 14px;
    border-top: 1px dashed rgba(255, 255, 255, 0.14);
    font-size: 12px;
    color: #7dd3fc;
    letter-spacing: .2px;
  }}
</style>
</head>
<body>
<canvas id="fx"></canvas>
<main class="card">
  <div class="badge">{safe_badge}</div>
  <h1>برای {safe_rec}</h1>
  <p class="sub">{safe_head}</p>

  <button id="openBtn" class="gift-btn" onclick="openGift()">
    <span class="gift-icon">🎁</span>
    <span>برای باز کردن هدیه کلیک کن</span>
  </button>

  <section id="content" class="reveal">
    {photo_block}
    <div class="msg-box">{safe_msg}</div>
  </section>

  <footer>{safe_footer}</footer>
</main>
<script>
function openGift() {{
  document.getElementById('openBtn').style.display = 'none';
  document.getElementById('content').classList.add('open');
  burst();
}}
function burst() {{
  const c = document.getElementById('fx'), ctx = c.getContext('2d');
  c.width = innerWidth; c.height = innerHeight;
  const cols = ['{th.accent_from}', '{th.accent_to}', '#ffffff', '#00e676', '#f472b6'];
  const pts = Array.from({{length: 75}}, () => ({{
    x: c.width / 2, y: c.height / 2,
    vx: (Math.random() - .5) * 11, vy: (Math.random() - .7) * 11,
    r: 3 + Math.random() * 4, col: cols[Math.floor(Math.random() * cols.length)], a: 1
  }}));
  function tick() {{
    ctx.clearRect(0, 0, c.width, c.height);
    let alive = false;
    for (const p of pts) {{
      p.x += p.vx; p.y += p.vy; p.vy += 0.18; p.a -= 0.012;
      if (p.a > 0) {{
        alive = true; ctx.globalAlpha = p.a; ctx.fillStyle = p.col;
        ctx.beginPath(); ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2); ctx.fill();
      }}
    }}
    if (alive) requestAnimationFrame(tick);
  }}
  tick();
}}
</script>
</body>
</html>
"""


def _build_seed_gifts() -> dict[str, GiftRecord]:
    alaki_html = render_minisite_html(
        "bday",
        "قلیِ بی‌اعصاب",
        "کد تستیِ الکی فعال شد! اصغرِ سبیل‌طلا گفته امسال دیگه بهونه نیار و کیک رو نصف کن!",
    )
    return {
        "MAMAD": GiftRecord(
            code="MAMAD",
            creator_id=0,
            mode="simple",
            recipient="ممد کله‌پوک",
            message="تبریک! این هدیه تستی از طرف چنگیزِ بی‌تعارف برای ممد کله‌پوک ارسال شده — لبخند یادت نره رفیق!",
            created_at="پیش‌فرض آزمایشی",
        ),
        "ALAKI": GiftRecord(
            code="ALAKI",
            creator_id=0,
            mode="template",
            recipient="قلیِ بی‌اعصاب",
            message="کد تستیِ الکی فعال شد! اصغرِ سبیل‌طلا گفته امسال دیگه بهونه نیار و کیک رو نصف کن!",
            theme_key="bday",
            html_content=alaki_html,
            created_at="پیش‌فرض آزمایشی",
        ),
    }


_GIFTS: dict[str, GiftRecord] = _build_seed_gifts()


def reset_dynamic_gifts() -> None:
    """Restore only pre-seeded demo codes (`MAMAD`, `ALAKI`) — useful for deterministic tests."""
    _GIFTS.clear()
    _GIFTS.update(_build_seed_gifts())


def _gen_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(20):
        suffix = "".join(secrets.choice(alphabet) for _ in range(4))
        code = f"GIFT-{suffix}"
        if code not in _GIFTS:
            return code
    return f"GIFT-{secrets.token_hex(3).upper()}"


def lookup_gift(raw_code: str) -> GiftRecord | None:
    clean = (raw_code or "").strip().upper()
    if not _SAFE_CODE_RE.match(clean):
        return None
    return _GIFTS.get(clean)


def create_simple_gift(
    creator_id: int,
    message: str,
    *,
    photo_file_id: str | None = None,
    recipient: str = "دوستِ باحال",
) -> GiftRecord:
    if len(_GIFTS) > 500:
        reset_dynamic_gifts()
    code = _gen_code()
    rec = GiftRecord(
        code=code,
        creator_id=creator_id,
        mode="simple",
        recipient=(recipient or "دوستِ باحال").strip()[:60],
        message=(message or "یک سورپرایز الکی ولی صمیمی برای تو!").strip()[:600],
        photo_file_id=photo_file_id,
        created_at=_now_str(),
    )
    _GIFTS[code] = rec
    return rec


def create_template_gift(
    creator_id: int,
    theme_key: str,
    recipient: str,
    message: str,
    *,
    photo_file_id: str | None = None,
    photo_data_uri: str | None = None,
) -> GiftRecord:
    if len(_GIFTS) > 500:
        reset_dynamic_gifts()
    code = _gen_code()
    html_doc = render_minisite_html(
        theme_key,
        recipient,
        message,
        photo_data_uri=photo_data_uri,
    )
    rec = GiftRecord(
        code=code,
        creator_id=creator_id,
        mode="template",
        recipient=(recipient or "ممد کله‌پوک").strip()[:60],
        message=(message or "").strip()[:600],
        theme_key=theme_key,
        photo_file_id=photo_file_id,
        html_content=html_doc,
        created_at=_now_str(),
    )
    _GIFTS[code] = rec
    return rec

"""Pure in-memory interactive source tracker, CURATED_SOURCES, keyword filters, and sample captured feed.

Strictly UI-agnostic (no aiogram/bot_ui/database imports). Zero live scraping, RSS fetchers, or external APIs.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import re

CAPTURE_SIGNATURE = "📡 شکارشده توسط رصدگر هوشمند چنته | @ChantehTools_bot"

# platform_key -> (icon, label_fa, is_media_downloadable)
PLATFORMS: dict[str, tuple[str, str, bool]] = {
    "instagram": ("📸", "اینستاگرام", True),
    "x": ("𝕏", "توییتر / X", True),
    "youtube": ("▶️", "یوتیوب", True),
    "tiktok": ("🎵", "تیک‌تاک", True),
    "aparat": ("🎬", "آپارات", True),
    "telegram": ("📢", "کانال تلگرام", False),
    "web": ("🌐", "سایت و وبلاگ", False),
}

QUICK_SEARCH_CHIPS: tuple[str, ...] = ("تخفیف", "بیت‌کوین", "هوش مصنوعی", "قسمت جدید")

# Easily editable curated preset sources for the project owner:
# category_key -> (category_label_fa, list of (platform_key, display_name, handle_or_url, default_include_kw))
CURATED_SOURCES: dict[str, tuple[str, list[tuple[str, str, str, tuple[str, ...]]]]] = {
    "news": (
        "📰 اخبار فوری و فناوری",
        [
            ("telegram", "زومیت · فناوری", "@zoomit_ir", ("هوش مصنوعی",)),
            ("web", "دیجیاتو", "https://digiato.com", ()),
            ("x", "تک‌خبر فوری", "@TechRadarSample", ("هوش مصنوعی",)),
        ],
    ),
    "crypto": (
        "💰 ارز دیجیتال و اقتصاد",
        [
            ("telegram", "نبض کریپتو", "@CryptoPulseSample", ("بیت‌کوین",)),
            ("x", "تحلیل بازار BTC", "@WhaleWatchSample", ("بیت‌کوین",)),
            ("instagram", "سیگنال اقتصاد", "@EconomyDigestSample", ("تخفیف",)),
        ],
    ),
    "cinema": (
        "🎬 سینما، سریال و انیمه",
        [
            ("telegram", "انیمه نیوز فارسی", "@AnimeUpdateSample", ("قسمت جدید",)),
            ("youtube", "تریلر فیلم و سریال", "youtube.com/@TrailersSample", ("قسمت جدید",)),
            ("aparat", "نقد و بررسی سینما", "aparat.com/CinemaSample", ()),
        ],
    ),
    "sports": (
        "⚽ ورزش",
        [
            ("telegram", "فوتبال لحظه‌ای", "@FootballLiveSample", ()),
            ("instagram", "خلاصه بازی‌ها", "@SportsClipSample", ()),
            ("tiktok", "هایلایت ورزشی", "@GoalReelSample", ()),
        ],
    ),
}


@dataclass(frozen=True)
class TrackedSource:
    id: str
    platform: str
    name: str
    handle_or_url: str
    active: bool = True
    include_keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    captured_count: int = 0


@dataclass(frozen=True)
class CapturedMessage:
    id: str
    source_id: str
    platform: str
    source_name: str
    title: str
    clean_body: str
    post_url: str
    captured_at: str
    has_media: bool


_USER_SOURCES: dict[int, list[TrackedSource]] = {}
_USER_MESSAGES: dict[int, list[CapturedMessage]] = {}
_SEQ_COUNTER = 100

_NORM_MAP = str.maketrans({"ي": "ی", "ك": "ک", "ة": "ه", "\u200c": " "})


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower().translate(_NORM_MAP))


def _now_time() -> str:
    return datetime.now().strftime("امروز · %H:%M")


def _next_id(prefix: str) -> str:
    global _SEQ_COUNTER
    _SEQ_COUNTER += 1
    return f"{prefix}{_SEQ_COUNTER}"


def reset_user_state(user_id: int) -> None:
    """Clear in-memory tracker state for `user_id` (deterministic tests)."""
    _USER_SOURCES.pop(user_id, None)
    _USER_MESSAGES.pop(user_id, None)


def _seed_user(user_id: int) -> None:
    if user_id in _USER_SOURCES:
        return
    if len(_USER_SOURCES) > 2000:
        _USER_SOURCES.clear()
        _USER_MESSAGES.clear()

    sources = [
        TrackedSource("s1", "instagram", "کد تخفیف و فروشگاه", "@TakhfifShopSample", True, ("تخفیف",), ("تبلیغات",), 4),
        TrackedSource("s2", "x", "رصدگر هوش مصنوعی", "@AIDailySample", True, ("هوش مصنوعی",), (), 3),
        TrackedSource("s3", "youtube", "کانال انیمه و تریلر", "youtube.com/@AnimeTrailers", True, ("قسمت جدید",), (), 2),
        TrackedSource("s4", "telegram", "نبض بیت‌کوین", "@BTCAlertSample", True, ("بیت‌کوین",), ("رزرو",), 5),
        TrackedSource("s5", "web", "وبلاگ فناوری ایران", "https://techblog.example.com", False, (), (), 1),
    ]
    messages = [
        CapturedMessage(
            "m1",
            "s1",
            "instagram",
            "کد تخفیف و فروشگاه",
            "جشنواره تخفیف ویژه آخر هفته",
            "کد تخفیف ۵۰ درصدی خرید کتاب و لوازم دیجیتال تا پایان امشب فعال شد.",
            "https://instagram.com/p/sample-discount-1",
            "امروز · ۱۱:۲۰",
            True,
        ),
        CapturedMessage(
            "m2",
            "s2",
            "x",
            "رصدگر هوش مصنوعی",
            "معرفی مدل جدید هوش مصنوعی متن‌باز",
            "نسخه سبک جدید هوش مصنوعی با سرعت ۲ برابر و مصرف حافظه نصف روی کارت‌های اقتصادی منتشر شد.",
            "https://x.com/AIDailySample/status/1002",
            "امروز · ۱۰:۴۵",
            True,
        ),
        CapturedMessage(
            "m3",
            "s3",
            "youtube",
            "کانال انیمه و تریلر",
            "تریلر قسمت جدید فصل پایانی",
            "پیش‌نمایش رسمی قسمت جدید با زیرنویس فارسی و کیفیت 1080p منتشر شد.",
            "https://youtube.com/watch?v=sample003",
            "دیروز · ۲۲:۱۰",
            True,
        ),
        CapturedMessage(
            "m4",
            "s4",
            "telegram",
            "نبض بیت‌کوین",
            "جهش ناگهانی بیت‌کوین در بازار جهانی",
            "قیمت بیت‌کوین با عبور از مقاومت هفتگی توجه معامله‌گران را به خود جلب کرد.",
            "https://t.me/BTCAlertSample/404",
            "دیروز · ۱۸:۳۰",
            False,
        ),
        CapturedMessage(
            "m5",
            "s5",
            "web",
            "وبلاگ فناوری ایران",
            "راهنمای امنیت سرور و هوش مصنوعی محلی",
            "نکات کلیدی برای کاهش مصرف رم هنگام اجرای مدل‌های محلی روی سرورهای ۸ گیگابایتی.",
            "https://techblog.example.com/posts/local-ai",
            "۲ روز پیش",
            False,
        ),
    ]
    _USER_SOURCES[user_id] = sources
    _USER_MESSAGES[user_id] = messages


def list_sources(user_id: int) -> list[TrackedSource]:
    _seed_user(user_id)
    return list(_USER_SOURCES[user_id])


def get_source(user_id: int, src_id: str) -> TrackedSource | None:
    _seed_user(user_id)
    return next((s for s in _USER_SOURCES[user_id] if s.id == src_id), None)


def _replace_source(user_id: int, updated: TrackedSource) -> None:
    lst = _USER_SOURCES[user_id]
    for i, item in enumerate(lst):
        if item.id == updated.id:
            lst[i] = updated
            return


def _derive_name(platform: str, handle_or_url: str) -> str:
    clean = (handle_or_url or "").strip().rstrip("/")
    if "/" in clean:
        tail = clean.split("/")[-1].strip()
        if tail:
            return tail[:32]
    return clean.lstrip("@")[:32] or PLATFORMS.get(platform, ("🌐", "منبع", False))[1]


def add_source(
    user_id: int,
    platform: str,
    handle_or_url: str,
    *,
    name: str | None = None,
    include_keywords: tuple[str, ...] = (),
) -> TrackedSource:
    """Register a tracked source in memory (no instant 3-post fetch)."""
    _seed_user(user_id)
    clean_handle = re.sub(r"\s+", " ", (handle_or_url or "").strip())[:90]
    src = TrackedSource(
        id=_next_id("s"),
        platform=platform if platform in PLATFORMS else "web",
        name=(name or _derive_name(platform, clean_handle))[:40],
        handle_or_url=clean_handle,
        active=True,
        include_keywords=include_keywords,
        exclude_keywords=(),
        captured_count=0,
    )
    _USER_SOURCES[user_id].insert(0, src)
    return src


def add_curated_source(user_id: int, cat_key: str, index: int) -> tuple[TrackedSource, bool] | None:
    cat = CURATED_SOURCES.get(cat_key)
    if not cat or index < 0 or index >= len(cat[1]):
        return None
    plat, name, handle, kws = cat[1][index]
    _seed_user(user_id)
    existing = next((s for s in _USER_SOURCES[user_id] if _norm(s.handle_or_url) == _norm(handle)), None)
    if existing:
        return existing, False
    return add_source(user_id, plat, handle, name=name, include_keywords=kws), True


def toggle_source(user_id: int, src_id: str) -> TrackedSource | None:
    src = get_source(user_id, src_id)
    if not src:
        return None
    updated = replace(src, active=not src.active)
    _replace_source(user_id, updated)
    return updated


def _parse_keywords(raw: str) -> tuple[str, ...]:
    parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"[,،\n]+", raw or "")]
    return tuple(dict.fromkeys(p[:30] for p in parts if p))[:8]


def set_include_keywords(user_id: int, src_id: str, raw: str) -> TrackedSource | None:
    src = get_source(user_id, src_id)
    if not src:
        return None
    updated = replace(src, include_keywords=_parse_keywords(raw))
    _replace_source(user_id, updated)
    return updated


def set_exclude_keywords(user_id: int, src_id: str, raw: str) -> TrackedSource | None:
    src = get_source(user_id, src_id)
    if not src:
        return None
    updated = replace(src, exclude_keywords=_parse_keywords(raw))
    _replace_source(user_id, updated)
    return updated


def clear_keywords(user_id: int, src_id: str) -> TrackedSource | None:
    src = get_source(user_id, src_id)
    if not src:
        return None
    updated = replace(src, include_keywords=(), exclude_keywords=())
    _replace_source(user_id, updated)
    return updated


def delete_source(user_id: int, src_id: str) -> bool:
    _seed_user(user_id)
    before = len(_USER_SOURCES[user_id])
    _USER_SOURCES[user_id] = [s for s in _USER_SOURCES[user_id] if s.id != src_id]
    return len(_USER_SOURCES[user_id]) < before


def list_messages(user_id: int) -> list[CapturedMessage]:
    _seed_user(user_id)
    return list(_USER_MESSAGES[user_id])


def get_message(user_id: int, msg_id: str) -> CapturedMessage | None:
    _seed_user(user_id)
    return next((m for m in _USER_MESSAGES[user_id] if m.id == msg_id), None)


def _sample_url(platform: str, handle_or_url: str, msg_id: str) -> str:
    h = handle_or_url.strip()
    if h.startswith(("http://", "https://")):
        return h
    slug = h.lstrip("@") or "sample"
    base_map = {
        "instagram": f"https://instagram.com/{slug}",
        "x": f"https://x.com/{slug}",
        "youtube": f"https://youtube.com/@{slug}",
        "tiktok": f"https://tiktok.com/@{slug}",
        "aparat": f"https://aparat.com/{slug}",
        "telegram": f"https://t.me/{slug}",
    }
    return f"{base_map.get(platform, 'https://example.com/' + slug)}?post={msg_id}"


def simulate_capture(user_id: int, src_id: str) -> CapturedMessage | None:
    """Create a clean, ad-stripped simulated captured message for `src_id`."""
    src = get_source(user_id, src_id)
    if not src:
        return None
    _, plat_label, has_media = PLATFORMS.get(src.platform, ("🌐", "وب", False))
    msg_id = _next_id("m")
    kw_note = f" (مطابق فیلتر: {'، '.join(src.include_keywords)})" if src.include_keywords else ""
    kw_tag = f"#{src.include_keywords[0].replace(' ', '_')}" if src.include_keywords else "#فوری"
    clean_body = (
        f"پست جدید از {src.name} در {plat_label}{kw_note} بدون بنرهای تبلیغاتی و لینک‌های مزاحم شکار شد. "
        f"برچسب: {kw_tag}"
    )
    msg = CapturedMessage(
        id=msg_id,
        source_id=src.id,
        platform=src.platform,
        source_name=src.name,
        title=f"گزارش زنده از {src.name}",
        clean_body=clean_body,
        post_url=_sample_url(src.platform, src.handle_or_url, msg_id),
        captured_at=_now_time(),
        has_media=has_media,
    )
    _USER_MESSAGES[user_id].insert(0, msg)
    del _USER_MESSAGES[user_id][30:]
    _replace_source(user_id, replace(src, captured_count=src.captured_count + 1))
    return msg


def search_all(user_id: int, query: str) -> tuple[list[TrackedSource], list[CapturedMessage]]:
    """Search across both tracked sources and captured messages."""
    _seed_user(user_id)
    nq = _norm(query)
    if not nq:
        return [], list(_USER_MESSAGES[user_id])
    matched_sources = [
        s
        for s in _USER_SOURCES[user_id]
        if nq in _norm(" ".join((s.name, s.handle_or_url, " ".join(s.include_keywords))))
    ]
    matched_msgs = [
        m
        for m in _USER_MESSAGES[user_id]
        if nq in _norm(" ".join((m.title, m.clean_body, m.source_name, m.platform)))
    ]
    return matched_sources, matched_msgs


def format_clean_share_text(msg: CapturedMessage) -> str:
    ico, plat_lbl, _ = PLATFORMS.get(msg.platform, ("🌐", "وب", False))
    return (
        f"{ico} {msg.title}\n"
        f"منبع: {msg.source_name} ({plat_lbl})\n\n"
        f"{msg.clean_body}\n\n"
        f"{CAPTURE_SIGNATURE}"
    )

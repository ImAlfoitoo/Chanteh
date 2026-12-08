"""Pure in-memory interactive catalog, follow_tracker, watch_history, and archive requests for «🎬 فیلم و سریال».

Strictly UI-agnostic (no aiogram/bot_ui/database imports). Zero external scraping, API calls, or downloads.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import re


@dataclass(frozen=True)
class TitleItem:
    slug: str
    title_en: str
    title_fa: str
    kind: str  # "انیمه" | "سریال" | "فیلم"
    year: str
    rating: str
    genres: str
    seasons: tuple[int, ...]  # episode count per season; empty tuple for standalone movies
    synopsis: str
    trailer_duration: str
    trailer_summary: str
    next_episode_note: str
    aliases: tuple[str, ...] = ()

    @property
    def is_movie(self) -> bool:
        return len(self.seasons) == 0


@dataclass(frozen=True)
class WatchEntry:
    slug: str
    title_fa: str
    title_en: str
    season: int
    episode: int
    quality: str
    watched_at: str


@dataclass(frozen=True)
class ArchiveRequest:
    query: str
    created_at: str


CATALOG: dict[str, TitleItem] = {
    "aot": TitleItem(
        slug="aot",
        title_en="Attack on Titan",
        title_fa="اتک آن تایتان",
        kind="انیمه",
        year="2013–2023",
        rating="9.1/10",
        genres="اکشن · دارک فانتزی · درام",
        seasons=(16, 12, 22, 28),
        synopsis="در دنیایی که انسان‌ها برای بقا پشت دیوارهای غول‌پیکر پناه گرفته‌اند، ارن یگر پس از سقوط دیوار ماریا سوگند می‌خورد تایتان‌ها را نابود کند.",
        trailer_duration="02:18",
        trailer_summary="پیش‌نمایش رسمی با کیفیت Full HD و زیرنویس فارسی چسبیده.",
        next_episode_note="تمامی ۴ فصل + قسمت‌های ویژه با زیرنویس فارسی آماده نمایش است",
        aliases=("attack on titan", "aot", "shingeki no kyojin", "اتک", "اتک آن تایتان", "حمله به تایتان"),
    ),
    "solo": TitleItem(
        slug="solo",
        title_en="Solo Leveling",
        title_fa="سولو لولینگ",
        kind="انیمه",
        year="2024–2025",
        rating="8.6/10",
        genres="اکشن · فانتزی · ماجراجویی",
        seasons=(12, 13),
        synopsis="ضعیف‌ترین شکارچی رده E پس از یک دانجن مرگبار به سیستم ارتقای سطح مخفی دست پیدا می‌کند و مسیر قدرت را تنها طی می‌کند.",
        trailer_duration="01:54",
        trailer_summary="تریلر رسمی نبرد سایه‌ها با زیرنویس فارسی.",
        next_episode_note="قسمت جدید فصل دوم جمعه‌ها اطلاع‌رسانی می‌شود",
        aliases=("solo leveling", "سولو لولینگ", "تک‌رو"),
    ),
    "bb": TitleItem(
        slug="bb",
        title_en="Breaking Bad",
        title_fa="بریکینگ بد",
        kind="سریال",
        year="2008–2013",
        rating="9.5/10",
        genres="جنایی · درام · هیجان‌انگیز",
        seasons=(7, 13, 13, 13, 16),
        synopsis="معلم شیمی دبیرستان پس از تشخیص بیماری سخت، برای تأمین آینده خانواده‌اش وارد دنیای خطرناک تولید و توزیع مواد می‌شود.",
        trailer_duration="02:05",
        trailer_summary="مرور صحنه‌های شاخص سریال با دوبله و زیرنویس.",
        next_episode_note="آرشیو کامل ۵ فصل با کیفیت‌های 480p تا 1080p",
        aliases=("breaking bad", "بریکینگ بد", "افسارگسیخته"),
    ),
    "stranger": TitleItem(
        slug="stranger",
        title_en="Stranger Things",
        title_fa="چیزهای عجیب",
        kind="سریال",
        year="2016–2025",
        rating="8.7/10",
        genres="علمی‌تخیلی · معمایی · ترسناک",
        seasons=(8, 9, 8, 9),
        synopsis="ناپدید شدن مرموز یک پسر در شهر کوچک هاوکینز، راز آزمایشگاه‌های مخفی و دنیای وارونه را آشکار می‌کند.",
        trailer_duration="02:32",
        trailer_summary="تیزر رسمی فصل جدید با زیرنویس فارسی.",
        next_episode_note="اعلان انتشار فصل پنجم فعال است",
        aliases=("stranger things", "چیزهای عجیب"),
    ),
    "interstellar": TitleItem(
        slug="interstellar",
        title_en="Interstellar",
        title_fa="میان‌ستاره‌ای",
        kind="فیلم",
        year="2014",
        rating="8.7/10",
        genres="علمی‌تخیلی · درام · ماجراجویی",
        seasons=(),
        synopsis="گروهی از فضانوردان برای یافتن خانه جدیدی برای بشریت، از طریق یک کرم‌چاله به کهکشانی دوردست سفر می‌کنند.",
        trailer_duration="02:29",
        trailer_summary="تریلر سینمایی IMAX با زیرنویس فارسی.",
        next_episode_note="نسخه کامل سینمایی با زیرنویس و دوبله فارسی",
        aliases=("interstellar", "میان‌ستاره‌ای", "میان ستاره ای"),
    ),
    "inception": TitleItem(
        slug="inception",
        title_en="Inception",
        title_fa="تلقین",
        kind="فیلم",
        year="2010",
        rating="8.8/10",
        genres="اکشن · علمی‌تخیلی · معمایی",
        seasons=(),
        synopsis="سارقی متخصص در نفوذ به رویاهای ناخودآگاه، مأموریتی برعکس برای کاشتن یک ایده در ذهن یک مدیرعامل می‌پذیرد.",
        trailer_duration="02:14",
        trailer_summary="پیش‌نمایش رسمی فیلم به کارگردانی کریستوفر نولان.",
        next_episode_note="نسخه کامل BluRay آماده انتخاب کیفیت",
        aliases=("inception", "تلقین"),
    ),
    "dune2": TitleItem(
        slug="dune2",
        title_en="Dune: Part Two",
        title_fa="تل‌ماسه: بخش دوم",
        kind="فیلم",
        year="2024",
        rating="8.5/10",
        genres="علمی‌تخیلی · اکشن · حماسی",
        seasons=(),
        synopsis="پل آتریدیز در کنار فرمن‌ها و چانی مسیر انتقام و سرنوشت سیاره آراکیس را دنبال می‌کند.",
        trailer_duration="02:41",
        trailer_summary="تریلر حماسی آراکیس با کیفیت Full HD.",
        next_episode_note="نسخه کامل ۴۸۰/۷۲۰/۱۰۸۰ آماده نمایش",
        aliases=("dune", "dune 2", "تل‌ماسه", "تل ماسه", "دیون"),
    ),
}

_DEFAULT_FOLLOW_SLUGS = ("aot", "solo", "stranger")
_DEFAULT_WATCH_SEED = (
    ("aot", 1, 1, "1080p", "امروز · ۱۲:۱۰"),
    ("interstellar", 0, 0, "1080p", "دیروز · ۲۱:۴۵"),
    ("bb", 1, 1, "720p", "۳ روز پیش"),
)

# Pure in-memory prototype stores (keyed by user_id, zero database writes)
_DYNAMIC_TITLES: dict[str, TitleItem] = {}
_FOLLOW_STORE: dict[int, list[str]] = {}
_WATCH_STORE: dict[int, list[WatchEntry]] = {}
_REQUEST_STORE: dict[int, list[ArchiveRequest]] = {}

_NORM_MAP = str.maketrans({"ي": "ی", "ك": "ک", "ة": "ه", "\u200c": " "})


def _norm(text: str) -> str:
    cleaned = (text or "").strip().lower().translate(_NORM_MAP)
    return re.sub(r"\s+", " ", cleaned)


def _now_label() -> str:
    return datetime.now().strftime("امروز · %H:%M")


def reset_user_state(user_id: int) -> None:
    """Clear in-memory prototype state for `user_id` (primarily for deterministic tests)."""
    _FOLLOW_STORE.pop(user_id, None)
    _WATCH_STORE.pop(user_id, None)
    _REQUEST_STORE.pop(user_id, None)


def get_title(slug: str) -> TitleItem | None:
    return CATALOG.get(slug) or _DYNAMIC_TITLES.get(slug)


def _ensure_dynamic_title(query: str) -> TitleItem:
    clean = re.sub(r"\s+", " ", (query or "").strip())[:60] or "اثر درخواستی"
    digest = hashlib.sha1(_norm(clean).encode("utf-8")).hexdigest()[:8]
    slug = f"q_{digest}"
    if slug not in _DYNAMIC_TITLES:
        if len(_DYNAMIC_TITLES) > 400:
            _DYNAMIC_TITLES.clear()
        is_ascii = bool(re.fullmatch(r"[A-Za-z0-9\s:.\-'!?]+", clean))
        _DYNAMIC_TITLES[slug] = TitleItem(
            slug=slug,
            title_en=clean if is_ascii else f"{clean} (Sample)",
            title_fa=clean,
            kind="سریال / انیمه",
            year="2025",
            rating="8.4/10",
            genres="درام · اکشن · پیشنهادی",
            seasons=(12, 12),
            synopsis=f"کارت پیش‌نمایش تعاملی برای «{clean}» جهت تست کامل جریان فصل‌ها، تریلر، قسمت‌ها و انتخاب کیفیت.",
            trailer_duration="01:45",
            trailer_summary=f"پیش‌نمایش نمایشی برای «{clean}» با زیرنویس فارسی.",
            next_episode_note="اعلان قسمت‌های جدید در حالت پیش‌نمایش فعال است",
        )
    return _DYNAMIC_TITLES[slug]


def search_catalog(query: str) -> list[TitleItem]:
    """Return clickable matches for any query; always includes Attack on Titan / اتک آن تایتان."""
    nq = _norm(query)
    hits: list[TitleItem] = []
    if nq:
        for item in CATALOG.values():
            haystack = _norm(" ".join((item.title_en, item.title_fa, item.kind, *item.aliases)))
            if nq in haystack or any(tok in haystack for tok in nq.split() if len(tok) >= 2):
                hits.append(item)

    if not hits and nq:
        hits.append(_ensure_dynamic_title(query))

    if all(item.slug != "aot" for item in hits):
        hits.insert(0, CATALOG["aot"])

    for fallback_slug in ("solo", "interstellar", "bb"):
        if len(hits) >= 4:
            break
        cand = CATALOG[fallback_slug]
        if all(x.slug != cand.slug for x in hits):
            hits.append(cand)
    return hits[:5]


def _ensure_follow_list(user_id: int) -> list[str]:
    if user_id not in _FOLLOW_STORE:
        if len(_FOLLOW_STORE) > 2000:
            _FOLLOW_STORE.clear()
        _FOLLOW_STORE[user_id] = list(_DEFAULT_FOLLOW_SLUGS)
    return _FOLLOW_STORE[user_id]


def get_followed(user_id: int) -> list[TitleItem]:
    slugs = _ensure_follow_list(user_id)
    return [item for slug in slugs if (item := get_title(slug)) is not None]


def is_following(user_id: int, slug: str) -> bool:
    return slug in _ensure_follow_list(user_id)


def toggle_follow(user_id: int, slug: str) -> bool:
    """Toggle `slug` in user's in-memory follow_tracker; returns new follow state."""
    lst = _ensure_follow_list(user_id)
    if slug in lst:
        lst.remove(slug)
        return False
    lst.insert(0, slug)
    return True


def unfollow(user_id: int, slug: str) -> bool:
    lst = _ensure_follow_list(user_id)
    if slug in lst:
        lst.remove(slug)
        return True
    return False


def _ensure_watch_list(user_id: int) -> list[WatchEntry]:
    if user_id not in _WATCH_STORE:
        if len(_WATCH_STORE) > 2000:
            _WATCH_STORE.clear()
        seeded: list[WatchEntry] = []
        for slug, season, ep, qual, ts in _DEFAULT_WATCH_SEED:
            item = get_title(slug)
            if item:
                seeded.append(
                    WatchEntry(
                        slug=slug,
                        title_fa=item.title_fa,
                        title_en=item.title_en,
                        season=season,
                        episode=ep,
                        quality=qual,
                        watched_at=ts,
                    )
                )
        _WATCH_STORE[user_id] = seeded
    return _WATCH_STORE[user_id]


def get_watch_history(user_id: int) -> list[WatchEntry]:
    return list(_ensure_watch_list(user_id))


def record_watch(user_id: int, slug: str, season: int, episode: int, quality: str) -> WatchEntry:
    """Record or move `slug` to top of user's in-memory watch_history."""
    item = get_title(slug)
    title_fa = item.title_fa if item else slug
    title_en = item.title_en if item else slug
    lst = _ensure_watch_list(user_id)
    lst[:] = [entry for entry in lst if entry.slug != slug]
    entry = WatchEntry(
        slug=slug,
        title_fa=title_fa,
        title_en=title_en,
        season=season,
        episode=episode,
        quality=quality,
        watched_at=_now_label(),
    )
    lst.insert(0, entry)
    del lst[20:]
    return entry


def add_archive_request(user_id: int, query: str) -> ArchiveRequest:
    if user_id not in _REQUEST_STORE:
        if len(_REQUEST_STORE) > 2000:
            _REQUEST_STORE.clear()
        _REQUEST_STORE[user_id] = []
    req = ArchiveRequest(query=(query or "").strip()[:120], created_at=_now_label())
    _REQUEST_STORE[user_id].insert(0, req)
    del _REQUEST_STORE[user_id][20:]
    return req


def get_archive_requests(user_id: int) -> list[ArchiveRequest]:
    return list(_REQUEST_STORE.get(user_id, []))

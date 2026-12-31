"""Support sub-agent service: tickets in SQLite, quota tracking, validation, and FAQ content (100% UI-agnostic)."""
from __future__ import annotations

import asyncio

from core.config import settings
from database import db

_SUBMIT_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}

NAME = "support"
MAX_OPEN_TICKETS = 5
MIN_MESSAGE_LEN = 5
MAX_MESSAGE_LEN = 1500
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # 20 MB lightweight support attachment ceiling

STATUS_LABELS: dict[str, str] = {
    "open": "🟡 در انتظار پاسخ",
    "answered": "🟢 پاسخ داده شد",
}

FAQ: list[tuple[str, str]] = [
    (
        "حداکثر حجم فایل ارسالی و دریافتی چقدر است؟",
        "فایل‌هایی که شما می‌فرستید تا ۲۰ مگابایت پشتیبانی می‌شوند. اما خروجی‌ها و دانلودهای بزرگ‌تر از ۴۹ مگابایت (تا سقف ۵۰۰ مگابایت) به‌صورت خودکار به بخش‌های کوچک‌تر تقسیم و به‌ترتیب ارسال می‌شوند تا بدون خطا ذخیره کنید.",
    ),
    (
        "چطور از دانلودر خودکار استفاده کنم؟",
        "می‌توانید وارد «🧰 ابزارها ← ⬇️ دانلودر» شوید یا حتی مستقیماً از منوی اصلی لینک را بفرستید. دانلودر هوشمند چنته پلتفرم (اینستاگرام، یوتیوب، تیک‌تاک، پینترست، اسپاتیفای، اپل‌موزیک، ساندکلود و لینک مستقیم) و نوع محتوا را خودکار تشخیص می‌دهد و گزینه‌های دقیق همان لینک را نمایش می‌دهد.",
    ),
    (
        "منوی اصلی چنته چه بخش‌هایی دارد؟",
        "منوی اصلی چنته ۴ بخش دارد: «🧰 ابزارها» (ابزارهای فایل و متن)، «💎 ارز دیجیتال»، «💬 پشتیبانی» و «🎬 فیلم و سریال». هر بخش را انتخاب کنید تا راهنمای ساده همان بخش نمایش داده شود.",
    ),
    (
        "چرا یک لینک دانلود نشد؟",
        "پست‌های خصوصی، صفحات نیازمند ورود به حساب، پخش زنده و ویدیوهای دارای قفل حفاظتی قابل دانلود نیستند. لطفاً لینک عمومی و کامل بفرستید؛ برای فایل‌های مستقیم یا لینک‌های ابری بخش «📦 دریافت فایل» بهترین انتخاب است.",
    ),
    (
        "لینک اشتراکی چنته چیست؟",
        "در «🔗 لینکسازی» هر فایل یا متن را بدون اشغال فضای سرور به یک لینک اختصاصی تلگرامی تبدیل می‌کنید تا هر کسی آن را باز کرد، محتوا را مستقیم داخل چنته دریافت کند. هر زمان بخواهید می‌توانید لینک را غیرفعال یا حذف کنید.",
    ),
    (
        "اطلاعات و فایل‌های من ذخیره می‌شود؟",
        "فایل‌های موقت بلافاصله پس از پردازش و تحویل از سرور پاک می‌شوند. فقط اطلاعات سبک مثل شناسه تلگرام فایل برای لینک‌های اشتراکی و تیکت‌های پشتیبانی شما در پایگاه داده نگه‌داری می‌شوند.",
    ),
]


def validate_message(text: str) -> str | None:
    """Return a friendly Persian error string, or None when the support message is acceptable."""
    clean = (text or "").strip()
    if not clean:
        return f"متن پیام خالی است؛ لطفاً مشکل یا پیشنهاد خود را حداقل در {MIN_MESSAGE_LEN} حرف توضیح دهید."
    if len(clean) < MIN_MESSAGE_LEN:
        return f"پیام کوتاه است ({len(clean)} حرف)؛ لطفاً حداقل {MIN_MESSAGE_LEN} حرف بنویسید تا دقیق‌تر راهنمایی کنیم."
    if len(clean) > MAX_MESSAGE_LEN:
        return (
            f"پیام از حد مجاز طولانی‌تر است ({len(clean)} از {MAX_MESSAGE_LEN} حرف)؛ "
            "لطفاً متن را خلاصه‌تر کرده و دوباره ارسال کنید."
        )
    return None


def validate_attachment_caption(caption: str | None, *, kind_label: str = "اسکرین‌شات") -> str | None:
    """Validate caption attached to a photo or document support ticket."""
    clean = (caption or "").strip()
    if not clean:
        return (
            f"توضیحی همراه {kind_label} ننوشته‌اید؛ لطفاً همین {kind_label} را همراه با حداقل "
            f"{MIN_MESSAGE_LEN} حرف توضیح (کپشن) دوباره ارسال کنید."
        )
    return validate_message(clean)


def validate_document_size(file_size: int | None) -> str | None:
    """Ensure uploaded support documents stay lightweight for fast review."""
    size = int(file_size or 0)
    if size > MAX_DOCUMENT_BYTES:
        mb = size / (1024 * 1024)
        max_mb = MAX_DOCUMENT_BYTES // (1024 * 1024)
        return (
            f"حجم فایل ارسالی ({mb:.1f} مگابایت) بیشتر از سقف {max_mb} مگابایت برای پشتیبانی است؛ "
            "لطفاً اسکرین‌شات یا فایل سبک‌تری ارسال کنید."
        )
    return None


def format_stored_ticket(
    text: str,
    *,
    attachment_tag: str | None = None,
    file_name: str | None = None,
) -> str:
    """Build the normalized ticket string stored in SQLite (preserving MAX_MESSAGE_LEN)."""
    clean = (text or "").strip()
    if not attachment_tag:
        return clean[:MAX_MESSAGE_LEN]
    if file_name:
        safe_fname = " ".join(file_name.replace("\n", " ").split())[:60]
        prefix = f"[{attachment_tag}: {safe_fname}] "
    else:
        prefix = f"[{attachment_tag}] "
    budget = max(1, MAX_MESSAGE_LEN - len(prefix))
    return f"{prefix}{clean[:budget]}"


def format_quota_summary(open_count: int) -> str:
    """Format a concise Persian summary of the user's open-ticket quota (e.g. `2/5`)."""
    used = max(0, int(open_count))
    remaining = max(0, MAX_OPEN_TICKETS - used)
    if used == 0:
        return f"تیکت‌های باز شما: {used}/{MAX_OPEN_TICKETS} ({remaining} سهمیه آزاد)"
    if remaining > 0:
        return f"تیکت‌های باز شما: {used}/{MAX_OPEN_TICKETS} ({remaining} سهمیه باقی‌مانده)"
    return f"تیکت‌های باز شما: {used}/{MAX_OPEN_TICKETS} (سهمیه تکمیل است؛ تا پاسخ مدیر منتظر بمانید)"


def format_tickets_plain(tickets: list[dict]) -> str:
    """Format full ticket history as clean plain text for Limit Bypass sequenced delivery."""
    blocks: list[str] = []
    for t in tickets:
        status = STATUS_LABELS.get(t.get("status", "open"), str(t.get("status", "")))
        created = str(t.get("created_at") or "").strip()[:16]
        header = f"تیکت #{t['id']} — {status}" + (f" ({created})" if created else "")
        lines = [header, f"پیام شما: {t.get('message', '')}"]
        if t.get("answer"):
            lines.append(f"پاسخ پشتیبانی: {t['answer']}")
        blocks.append("\n".join(lines))
    return "\n\n──────────\n\n".join(blocks)


async def get_open_count(user_id: int) -> int:
    """Return the number of currently open support tickets for `user_id`."""
    if not user_id:
        return 0
    try:
        return await db.ticket_count_open(user_id)
    except Exception:
        return 0


async def submit_ticket(user_id: int, username: str | None, text: str) -> tuple[str, int]:
    """Create a ticket atomically per user. Returns `('ok', id)` or `('limit', 0)` when open quota is full."""
    key = (id(asyncio.get_running_loop()), int(user_id))
    lock = _SUBMIT_LOCKS.get(key)
    if lock is None:
        if len(_SUBMIT_LOCKS) > 2000:
            for stale_k in [k for k, l in _SUBMIT_LOCKS.items() if not l.locked()]:
                _SUBMIT_LOCKS.pop(stale_k, None)
        lock = asyncio.Lock()
        _SUBMIT_LOCKS[key] = lock
    async with lock:
        if await db.ticket_count_open(user_id) >= MAX_OPEN_TICKETS:
            return "limit", 0
        return "ok", await db.ticket_create(user_id, username, text)


def support_contact() -> str:
    return (settings.support_username or "").strip()

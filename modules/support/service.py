"""Support sub-agent service: tickets in SQLite, rate limiting, admin notification text and FAQ content."""
from __future__ import annotations

import html

from core.config import settings
from database import db

NAME = "support"
MAX_OPEN_TICKETS = 5
MIN_MESSAGE_LEN = 5
MAX_MESSAGE_LEN = 1500

STATUS_LABELS = {"open": "در انتظار پاسخ", "answered": "پاسخ داده شد"}

FAQ: list[tuple[str, str]] = [
    ("سقف حجم فایل چقدر است؟", "فایل‌های ورودی تا ۲۰ مگابایت و خروجی‌های بزرگ‌تر از ۴۹ مگابایت (تا ۵۰۰ مگابایت) به‌صورت خودکار بخش‌بندی می‌شوند. هر بخش را ذخیره کنید؛ بعد از چند ثانیه حذف و بخش بعدی ارسال می‌شود."),
    ("چطور از دانلودر استفاده کنم؟", "وارد «ابزارها ← دانلودر» شوید و فقط لینک را بفرستید. چنته پلتفرم و نوع محتوا را خودکار تشخیص می‌دهد و گزینه‌های مناسب همان لینک را نشان می‌دهد."),
    ("چرا یک لینک دانلود نشد؟", "پست‌های خصوصی، محتوای نیازمند ورود به حساب، پخش زنده و ویدیوهای دارای قفل DRM قابل دانلود نیستند. لینک عمومی و کامل بفرستید."),
    ("لینک اشتراکی چنته چیست؟", "در «لینکسازی» هر فایل یا متن را به یک لینک اختصاصی تبدیل می‌کنید که هر کس باز کند، محتوا را مستقیم داخل چنته دریافت می‌کند."),
    ("اطلاعات من ذخیره می‌شود؟", "فایل‌های موقت پس از پردازش پاک می‌شوند. فقط شناسه تلگرام فایل برای لینک‌ها و پاسخ‌های سریع در پایگاه‌داده نگه‌داری می‌شود."),
]


def validate_message(text: str) -> str | None:
    """Return a Persian error string, or None when the support message is acceptable."""
    clean = (text or "").strip()
    if len(clean) < MIN_MESSAGE_LEN:
        return f"پیام خیلی کوتاه است؛ حداقل {MIN_MESSAGE_LEN} حرف بنویسید."
    if len(clean) > MAX_MESSAGE_LEN:
        return f"پیام خیلی طولانی است؛ حداکثر {MAX_MESSAGE_LEN} حرف مجاز است."
    return None


async def submit_ticket(user_id: int, username: str | None, text: str) -> tuple[str, int]:
    """Create a ticket. Returns `('ok', id)` or `('limit', 0)` when the user has too many open tickets."""
    if await db.ticket_count_open(user_id) >= MAX_OPEN_TICKETS:
        return "limit", 0
    return "ok", await db.ticket_create(user_id, username, text)


def admin_ticket_text(ticket_id: int, user_id: int, username: str | None, text: str) -> str:
    uname = f"@{html.escape(username)}" if username else "بدون نام کاربری"
    return (
        f"📩 <b>درخواست پشتیبانی #{ticket_id}</b>\n"
        f"کاربر: <code>{user_id}</code> ({uname})\n\n"
        f"{html.escape(text)}\n\n"
        f"پاسخ: <code>/reply {ticket_id} متن پاسخ</code>"
    )


def support_contact() -> str:
    return settings.support_username or ""

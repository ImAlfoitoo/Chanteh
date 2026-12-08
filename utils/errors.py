"""Pure, UI-agnostic Persian friendly error classifier shared by services and handlers."""
from __future__ import annotations


def friendly_error(exc: Exception, context: str = "") -> str:
    """Map common network / media / API exceptions into clear, honest Persian feedback."""
    low = str(exc).lower()
    if "ui_preview_mode_active" in low:
        return "حالت پیش‌نمایش رابط کاربری (UI Preview) فعال است؛ پردازش‌های سنگین روی این سیستم غیرفعال نگه داشته شده‌اند."
    if "404" in low or "not found" in low or "unavailable" in low or "removed" in low:
        return "محتوا یا لینک مورد نظر پیدا نشد یا حذف شده است."
    if (
        "403" in low
        or "401" in low
        or "forbidden" in low
        or "private" in low
        or "login required" in low
        or "sign in" in low
        or "cookies" in low
    ):
        return "این محتوا خصوصی است یا نیاز به ورود به حساب دارد و به‌صورت عمومی در دسترس نیست."
    if (
        "timeout" in low
        or "timed out" in low
        or "cannot connect" in low
        or "proxy" in low
        or "dns" in low
        or "connection" in low
    ):
        return "ارتباط با سرور مقصد برقرار نشد یا زمان درخواست تمام شد. لحظاتی بعد دوباره تلاش کنید."
    if "quota" in low or "too many requests" in low or "429" in low or "mymemory" in low:
        return "سرویس موقتاً محدود شده است (Rate Limit). لطفاً چند دقیقه بعد دوباره تلاش کنید."
    if "empty audio" in low or "does not contain any stream" in low or "matches no streams" in low:
        return "فایل ارسال‌شده دارای جریان صوتی قابل پردازش نیست."
    if "larger than max-filesize" in low or "file is larger" in low:
        return "حجم فایل از سقف مجاز تلگرام (50MB) بیشتر است. کیفیت پایین‌تر را امتحان کنید."
    if context == "download" and ("unsupported url" in low or "no video formats" in low or "no output" in low):
        return "رسانه‌ی قابل دانلودی در این لینک پیدا نشد (ممکن است پست خصوصی یا محدود باشد)."
    return ""

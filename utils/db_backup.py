"""Safe online SQLite WAL backup (`sqlite3.Connection.backup`) + compressed ZIP delivery to Admin every 24h."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
from pathlib import Path
import sqlite3
import zipfile

from aiogram.types import FSInputFile

from core.config import settings
from database import db
from utils.bot_ui import step_card
from utils.tg_files import cleanup, human_size, new_workdir

log = logging.getLogger("chanteh.db_backup")
_BACKUP_LOCK = asyncio.Lock()


def _build_backup_zip_sync(src_db_path: Path, out_dir: Path) -> tuple[Path, int, int]:
    """Snapshot `src_db_path` safely via SQLite's online `backup()` API and compress into `.zip`.

    Returns `(zip_path, raw_db_bytes, zip_bytes)`.
    """
    src = Path(src_db_path)
    if not src.is_file():
        raise FileNotFoundError(f"SQLite DB not found: {src}")

    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    snap_db = out_dir / f"chanteh_{stamp}.db"
    zip_path = out_dir / f"chanteh_backup_{stamp}.zip"

    src_conn = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
    dst_conn = sqlite3.connect(str(snap_db), timeout=30.0)
    try:
        src_conn.backup(dst_conn, pages=256, sleep=0.01)
        dst_conn.commit()
        if dst_conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("backup_integrity_check_failed")
    finally:
        dst_conn.close()
        src_conn.close()

    raw_bytes = snap_db.stat().st_size
    try:
        with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.write(snap_db, arcname="chanteh.db")
    finally:
        snap_db.unlink(missing_ok=True)

    zip_bytes = zip_path.stat().st_size
    return zip_path, raw_bytes, zip_bytes


async def create_sqlite_backup_zip(
    db_path: Path | None = None,
    out_dir: Path | None = None,
) -> tuple[Path, int, int]:
    """Create a compressed online SQLite backup `.zip` without blocking the asyncio event loop."""
    target_db = Path(db_path) if db_path is not None else Path(db._path)
    target_dir = Path(out_dir) if out_dir is not None else new_workdir("db_backup")
    task = asyncio.create_task(asyncio.to_thread(_build_backup_zip_sync, target_db, target_dir))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # The SQLite worker must finish before its directory can be cleaned on shutdown.
        await task
        raise


def _target_admin_ids() -> list[int]:
    ids: list[int] = []
    for aid in getattr(settings, "admin_ids", ()) or ():
        if int(aid) > 0 and int(aid) not in ids:
            ids.append(int(aid))
    primary = int(getattr(settings, "admin_id", 0) or 0)
    if primary > 0 and primary not in ids:
        ids.insert(0, primary)
    return ids


async def send_backup_to_admin(
    bot,
    *,
    reason: str = "بکاپ خودکار ۲۴ ساعته",
    db_path: Path | None = None,
) -> tuple[bool, str]:
    if _BACKUP_LOCK.locked():
        return False, "یک نسخه پشتیبان در حال آماده‌شدن است؛ منتظر دریافت همان فایل بمانید."
    async with _BACKUP_LOCK:
        return await _send_backup_to_admin(bot, reason=reason, db_path=db_path)


async def _send_backup_to_admin(bot, *, reason: str, db_path: Path | None = None) -> tuple[bool, str]:
    """Generate a live compressed SQLite backup and send it to configured `ADMIN_ID` / `ADMIN_IDS`."""
    admins = _target_admin_ids()
    if not admins:
        return False, "شناسه مدیر (ADMIN_ID) در تنظیمات ثبت نشده است."
    if bot is None or not hasattr(bot, "send_document"):
        return False, "اتصال ربات برای ارسال فایل بکاپ در دسترس نیست."
    if db.is_turso_enabled() and db_path is None:
        return False, "دیتابیس در حالت ابری (Turso) است و فایل محلی SQLite فعال نیست."

    workdir = new_workdir("db_backup")
    try:
        zip_path, raw_bytes, zip_bytes = await create_sqlite_backup_zip(db_path=db_path, out_dir=workdir)
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        caption = step_card(
            "💾",
            "نسخه پشتیبان دیتابیس چنته",
            [
                f"◈ <b>نوع بکاپ:</b> {html.escape(reason)}",
                f"🕒 <b>زمان تهیه:</b> <code>{now_utc}</code>",
                f"📦 <b>حجم فشرده:</b> <code>{human_size(zip_bytes)}</code> (اصلی: <code>{human_size(raw_bytes)}</code>)",
                "◉ این فایل شامل نسخه سازگار داده‌ها در زمان پشتیبان‌گیری است؛ آن را در جای امن ذخیره کنید.",
            ],
        )

        delivered = 0
        last_err = ""
        for aid in admins:
            try:
                await bot.send_document(
                    chat_id=aid,
                    document=FSInputFile(zip_path, filename=zip_path.name),
                    caption=caption,
                    parse_mode="HTML",
                )
                delivered += 1
            except Exception as exc:
                last_err = str(exc)
                log.warning("DB backup send failed for admin %s: %s", aid, exc)

        if delivered > 0:
            await db.setting_set("last_db_backup_at", now_utc)
            await db.setting_set("last_db_backup_epoch", str(datetime.now(timezone.utc).timestamp()))
            return True, f"فایل بکاپ ({human_size(zip_bytes)}) با موفقیت برای {delivered} مدیر ارسال شد."
        return False, f"ارسال فایل بکاپ ناموفق بود: {last_err[:120]}"
    except Exception as exc:
        log.exception("SQLite online backup failed")
        return False, f"خطا در ساخت بکاپ دیتابیس: {str(exc)[:120]}"
    finally:
        cleanup(workdir)


async def backup_loop(bot, *, interval_hours: float = 24.0) -> None:
    """Background loop that sends a compressed online SQLite backup to `ADMIN_ID` every 24 hours."""
    sleep_seconds = max(60.0, float(interval_hours) * 3600.0)
    anchor = await db.setting_get("db_backup_schedule_started_at", "")
    if not anchor:
        anchor = str(datetime.now(timezone.utc).timestamp())
        await db.setting_set("db_backup_schedule_started_at", anchor)
    while True:
        last = await db.setting_get("last_db_backup_epoch", anchor)
        delay = backup_delay_seconds(last, interval_seconds=sleep_seconds)
        await asyncio.sleep(delay)
        try:
            ok, msg = await send_backup_to_admin(bot, reason="بکاپ خودکار ۲۴ ساعته")
            if ok:
                log.info("Scheduled 24h DB backup delivered: %s", msg)
            else:
                log.warning("Scheduled 24h DB backup skipped/failed: %s", msg)
                await asyncio.sleep(min(300.0, sleep_seconds))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Unexpected error in 24h DB backup loop")
            await asyncio.sleep(min(300.0, sleep_seconds))


def backup_delay_seconds(last_success: str, *, interval_seconds: float = 86400, now: float | None = None) -> float:
    """Persisted timestamps keep the 24-hour schedule intact across container restarts."""
    current = datetime.now(timezone.utc).timestamp() if now is None else now
    try:
        last = float(last_success)
    except (ValueError, TypeError):
        return 0.0
    return max(0.0, min(interval_seconds, last + interval_seconds - current))

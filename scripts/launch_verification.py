"""Measured live-container checks; referral/queue mutations use an isolated SQLite database."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from database import db
from modules.movies import service
from utils.db_backup import create_sqlite_backup_zip
from utils.queue_manager import QueueManager


async def verify(*, send_backup: bool = False) -> dict:
    results = {}
    original_path, original_force = db._path, db._force_local
    with tempfile.TemporaryDirectory(prefix="chanteh_launch_") as temporary:
        root = Path(temporary)
        # Safe online snapshot of the actual running WAL database, without test writes.
        start = time.perf_counter()
        backup, raw_bytes, zip_bytes = await create_sqlite_backup_zip(original_path, root / "backup")
        with zipfile.ZipFile(backup) as zipped:
            zipped.extract("chanteh.db", root / "restored")
        with sqlite3.connect(root / "restored/chanteh.db") as restored:
            integrity = restored.execute("PRAGMA integrity_check").fetchone()[0]
            users = restored.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        results["production_backup"] = {
            "ms": round((time.perf_counter()-start)*1000, 3), "raw_bytes": raw_bytes,
            "zip_bytes": zip_bytes, "integrity": integrity, "users_in_snapshot": users,
        }
        db.set_path(root / "isolated.db")
        try:
            await db.init_db()
            start = time.perf_counter()
            await db.upsert_user(100, "inviter", "Inviter")
            await db.upsert_user(200, "invited", "Invited")
            attributed = await asyncio.gather(*(db.register_referral(100, 200) for _ in range(12)))
            stats = await db.get_referral_stats(100)
            results["isolated_referral"] = {
                "ms": round((time.perf_counter()-start)*1000, 3), "concurrent_attempts": 12,
                "credited": sum(attributed), "counter": stats["referral_count"],
            }
        finally:
            db._path, db._force_local = original_path, original_force

    # This is a deterministic source-selection check, not proof that these fixture URLs are live.
    start = time.perf_counter()
    sources = [service.MediaSource(
        url=f"https://dl.{portal}/test-{quality}.mp4", quality=quality, mirror=portal,
        censorship=mode, audio_tag=service.AUDIO_DUB,
    ) for portal, mode, qualities in (
        ("zarfilm.com", "uncensored", ("720p",)),
        ("digimoviez.com", "uncensored", ("480p", "720p", "1080p")),
        ("uptvs.com", "censored", ("720p", "1080p")),
    ) for quality in qualities]
    chosen = {}
    for mode in ("uncensored", "censored"):
        portal, group, _, count, matched = service.select_best_portal_group(sources, censorship_pref=mode)
        assert matched and all(source.effective_censorship == mode for source in group)
        chosen[mode] = {"portal": portal, "visible_portals": 1, "alternatives": count-1, "qualities": [s.quality for s in group]}
    results["source_selection_fixture"] = {"ms": round((time.perf_counter()-start)*1000, 3), "modes": chosen}

    start = time.perf_counter()
    queue = QueueManager(1)
    gate, started = asyncio.Event(), asyncio.Event()
    positions = {"second": [], "third": []}
    async def occupy():
        started.set()
        await gate.wait()
    async def noop(): return True
    async def notice_second(position): positions["second"].append(position)
    async def notice_third(position): positions["third"].append(position)
    first = asyncio.create_task(queue.run(occupy, user_id=1))
    await started.wait()
    second = asyncio.create_task(queue.run(noop, user_id=2, on_queued=notice_second))
    third = asyncio.create_task(queue.run(noop, user_id=3, on_queued=notice_third))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await queue._notice_task
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)
    await queue._notice_task
    gate.set()
    await asyncio.gather(first, third)
    results["isolated_queue"] = {"ms": round((time.perf_counter()-start)*1000, 3), "positions": positions,
                                 "active_after": queue.active_jobs, "waiting_after": queue.waiting_jobs}
    assert integrity == "ok" and sum(attributed) == stats["referral_count"] == 1
    assert positions == {"second": [1], "third": [2, 1]}
    if send_backup:
        from aiogram import Bot
        from core.config import settings
        from main import build_session
        from utils.db_backup import send_backup_to_admin
        bot = Bot(settings.bot_token, session=build_session())
        try:
            start = time.perf_counter()
            ok, summary = await send_backup_to_admin(bot, reason="بررسی پیش از انتشار — بکاپ فوری")
            results["telegram_backup_delivery"] = {"ok": ok, "summary": summary,
                                                    "ms": round((time.perf_counter()-start)*1000, 3)}
        finally:
            await bot.session.close()
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--send-backup", action="store_true", help="Send an actual production backup to configured ADMIN_ID")
    args = parser.parse_args()
    result = asyncio.run(verify(send_backup=args.send_backup))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)

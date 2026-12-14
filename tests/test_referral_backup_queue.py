"""Real end-to-end tests for referral counters, online SQLite backup delivery, and fair queue UX."""
from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import handlers as core_h
from database import db
from utils import db_backup
from utils.queue_manager import format_queue_card_html, format_queue_position_text


@pytest.fixture
async def isolated_db(tmp_path):
    orig_path = db._path
    orig_force = db._force_local
    db.set_path(tmp_path / "test_ref_backup.db")
    await db.init_db()
    try:
        yield tmp_path
    finally:
        db._path = orig_path
        db._force_local = orig_force


@pytest.mark.asyncio
async def test_referral_registration_counters_and_share_card(isolated_db):
    inviter, invitee = 41001, 41002
    await db.upsert_user(inviter, "inviter", "Inviter")
    await db.upsert_user(invitee, "invitee", "Invitee")

    # Self-referral and unknown inviter are rejected.
    assert await db.register_referral(inviter, inviter) is False
    assert await db.register_referral(999999, invitee) is False

    # A real fresh invitee is attributed exactly once.
    assert await db.register_referral(inviter, invitee) is True
    assert await db.register_referral(inviter, invitee) is False
    assert await db.count_referrals() == 1

    stats = await db.get_referral_stats(inviter)
    assert stats["referral_count"] == 1
    assert stats["referred_by"] == 0
    assert [row["user_id"] for row in stats["recent_invitees"]] == [invitee]

    # Share link is stable and points at the bot with the ref_<uid> payload.
    assert core_h.build_referral_link(inviter, "ChantehTools_bot") == (
        "https://t.me/ChantehTools_bot?start=ref_41001"
    )

    text, kb = await core_h._build_referral_view(inviter)
    assert "لینک اختصاصی شما" in text and "41001" in text
    assert any(
        getattr(btn, "copy_text", None) is not None for row in kb.inline_keyboard for btn in row
    )


@pytest.mark.asyncio
async def test_official_channel_config_is_admin_editable(isolated_db):
    cfg = await db.set_official_channel("@chanteh_official", force_join=True)
    assert cfg["channel"] == "@chanteh_official"
    assert cfg["url"] == "https://t.me/chanteh_official"
    assert cfg["force_join"] is True

    cfg = await db.set_official_channel("https://t.me/chanteh_backup", force_join=False)
    assert cfg["force_join"] is False and "chanteh_backup" in cfg["url"]

    cleared = await db.set_official_channel("", force_join=False)
    assert cleared == {"channel": "", "url": "", "force_join": False, "enabled": True}


@pytest.mark.asyncio
async def test_online_sqlite_backup_zip_is_consistent_and_restorable(isolated_db, tmp_path):
    await db.upsert_user(42001, "backup_user", "Backup User")
    await db.setting_set("backup_probe", "persisted-value")

    zip_path, raw_bytes, zip_bytes = await db_backup.create_sqlite_backup_zip(
        db_path=tmp_path / "test_ref_backup.db",
        out_dir=tmp_path / "backup_out",
    )
    assert zip_path.is_file() and raw_bytes > 0 and zip_bytes > 0

    extract_dir = tmp_path / "extract"
    extract_dir.mkdir()
    with zipfile.ZipFile(zip_path) as zf:
        assert "chanteh.db" in zf.namelist()
        zf.extract("chanteh.db", extract_dir)

    with sqlite3.connect(extract_dir / "chanteh.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE user_id=42001").fetchone()[0] == 1
        assert conn.execute(
            "SELECT value FROM bot_settings WHERE key='backup_probe'"
        ).fetchone()[0] == "persisted-value"


@pytest.mark.asyncio
async def test_backup_delivery_to_primary_admin_sets_timestamp(isolated_db, tmp_path, monkeypatch):
    await db.upsert_user(43001, "admin_probe", "Admin Probe")
    monkeypatch.setattr(
        db_backup,
        "settings",
        SimpleNamespace(admin_id=999, admin_ids=(999, 888)),
    )
    monkeypatch.setattr(db, "is_turso_enabled", lambda: False)

    seen: dict[str, object] = {}

    async def fake_send_document(*, chat_id, document, caption, parse_mode):
        assert chat_id == 999
        path = Path(document.path)
        seen["chat_id"] = chat_id
        seen["exists"] = path.is_file()
        seen["caption"] = caption
        with zipfile.ZipFile(path) as zf:
            seen["names"] = zf.namelist()

    bot = SimpleNamespace(send_document=fake_send_document)
    ok, msg = await db_backup.send_backup_to_admin(bot, reason="تست بکاپ فوری")
    assert ok is True and "1" in msg
    assert seen["chat_id"] == 999 and seen["exists"] is True
    assert "chanteh.db" in seen["names"]
    assert "تست بکاپ فوری" in seen["caption"]
    assert (await db.setting_get("last_db_backup_at", "")).strip()


@pytest.mark.asyncio
async def test_backup_refuses_when_no_admin_configured(isolated_db, monkeypatch):
    monkeypatch.setattr(db_backup, "settings", SimpleNamespace(admin_id=0, admin_ids=()))
    bot = SimpleNamespace(send_document=AsyncMock())
    ok, msg = await db_backup.send_backup_to_admin(bot)
    assert ok is False and "ADMIN_ID" in msg


def test_queue_position_text_is_clear_persian():
    first = format_queue_position_text(1)
    third = format_queue_position_text(3)
    assert "نفر ۱" in first and "صف" in first
    assert "نفر ۳" in third
    card = format_queue_card_html(2)
    assert "صف" in card and "نفر ۲" in card

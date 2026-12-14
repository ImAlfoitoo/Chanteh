"""Session 1: downloader preferred quality + cache TTL, selective ZIP extraction safety."""
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database import db
from modules.archiver import handler as archive_ui, service as archive
from modules.downloader import handler as dl, resolver


async def _fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "session1.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()


def _pref_call(uid, token, action):
    msg = SimpleNamespace(edit_text=AsyncMock(), edit_caption=AsyncMock(), photo=None)
    return SimpleNamespace(
        from_user=SimpleNamespace(id=uid), answer=AsyncMock(), message=msg,
        data=f"dl:pref:{token}:{action}",
    ), msg


async def test_preferred_quality_set_change_clear_and_invalid(tmp_path, monkeypatch):
    await _fresh_db(tmp_path, monkeypatch)
    info = resolver.LinkInfo("https://youtu.be/test", "youtube", "video")
    token = resolver.register_link(9101, info)

    # Set 720p, then change to 480p: menu must surface the one-tap preferred shortcut first.
    call, msg = _pref_call(9101, token, "720")
    await dl.cb_preference(call)
    assert await db.pref_get(9101, dl.QUALITY_PREF) == "720"
    kb = msg.edit_text.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == f"dl:g:{token}:720"
    assert "⭐" in kb.inline_keyboard[0][0].text

    call.data = f"dl:pref:{token}:480"
    await dl.cb_preference(call)
    assert await db.pref_get(9101, dl.QUALITY_PREF) == "480"

    # Invalid code never overwrites the saved preference.
    call.data = f"dl:pref:{token}:999"
    await dl.cb_preference(call)
    assert await db.pref_get(9101, dl.QUALITY_PREF) == "480"

    # Per-user isolation, then clear.
    assert await db.pref_get(9102, dl.QUALITY_PREF) is None
    call.data = f"dl:pref:{token}:clear"
    await dl.cb_preference(call)
    assert await db.pref_get(9101, dl.QUALITY_PREF) is None
    kb = msg.edit_text.await_args.kwargs["reply_markup"]
    assert all("dl:g:" not in btn.callback_data for row in kb.inline_keyboard for btn in row)


def test_preferred_menu_only_for_video_actions():
    video = resolver.LinkInfo("https://youtu.be/x", "youtube", "video")
    kb = dl.menu_kb("toktoktokt", video, preferred="720")
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "dl:g:toktoktokt:720" in callbacks
    assert "dl:pref:toktoktokt:menu" in callbacks
    assert all(len(c.encode("utf-8")) <= 64 for c in callbacks)

    image = resolver.LinkInfo("https://pinterest.example/pin", "pinterest", "image")
    kb = dl.menu_kb("toktoktokt", image, preferred="720")
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert not any(c.startswith("dl:pref:") for c in callbacks)


async def test_cache_ttl_prune_uses_settings_default(tmp_path, monkeypatch):
    await _fresh_db(tmp_path, monkeypatch)
    await db.cache_put("ten_days", "aaa", "video")
    await db.cache_put("three_days", "bbb", "video")
    await db.cache_put("fresh", "ccc", "video")
    async with db._connect() as conn:
        await conn.execute("UPDATE file_cache SET created_at=datetime('now','-10 days') WHERE cache_key='ten_days'")
        await conn.execute("UPDATE file_cache SET created_at=datetime('now','-3 days') WHERE cache_key='three_days'")
        await conn.commit()

    # Settings-driven default: TTL of 7 days prunes only the 10-day-old row.
    import core.config as config

    monkeypatch.setattr(config, "settings", SimpleNamespace(file_cache_ttl_days=7, file_cache_max_rows=20000))
    assert await db.prune_file_cache() == 1
    assert await db.get_cached_file("ten_days") is None
    assert await db.get_cached_file("three_days") == ("bbb", "video")
    assert await db.get_cached_file("fresh") == ("ccc", "video")

    # Explicit argument still wins over settings.
    assert await db.prune_file_cache(max_age_days=2) == 1
    assert await db.get_cached_file("three_days") is None


def test_zip_zero_byte_entry_is_listed_and_extractable(tmp_path):
    src = tmp_path / "mixed.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("empty.txt", "")
        z.writestr("full.txt", "data")
        z.writestr("folder/", "")
    names = [i.filename for i in archive.zip_members(src)]
    assert names == ["empty.txt", "full.txt"]


async def test_zip_trailing_dot_or_space_entry_rejected(tmp_path):
    src = tmp_path / "trailing.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("evil.txt.", "bad")
    with pytest.raises(archive.Unsupported):
        archive.zip_members(src)


async def test_zip_invalid_selection_extracts_nothing(tmp_path):
    src = tmp_path / "ok.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("a.txt", "a")
    with pytest.raises(archive.Unsupported):
        await archive.extract_selected(src, tmp_path / "out", [5])
    assert not (tmp_path / "out").exists()


def test_zip_keyboard_pagination_bounds_and_callback_size():
    names = [f"{i}. file-{i}.txt" for i in range(20)]
    first = archive_ui._zip_keyboard("0123456789ab", names, [], 0)
    flat_first = [b for row in first.inline_keyboard for b in row]
    # 8 entries on page 0, no "previous" button.
    assert flat_first[0].callback_data == "ar:zip:0123456789ab:0"
    assert not any(b.callback_data.endswith(":p-1") or ":p0" == b.callback_data[-2:] for b in flat_first)
    assert any(b.callback_data == "ar:zip:0123456789ab:p1" for b in flat_first)

    last = archive_ui._zip_keyboard("0123456789ab", names, [19], 2)
    flat_last = [b for row in last.inline_keyboard for b in row]
    assert any(b.callback_data == "ar:zip:0123456789ab:p1" for b in flat_last)
    assert not any(b.callback_data == "ar:zip:0123456789ab:p3" for b in flat_last)
    assert flat_last[3].text.startswith("✅")  # index 19 selected on page 2

    for kb in (first, last):
        for row in kb.inline_keyboard:
            for btn in row:
                assert len(btn.callback_data.encode("utf-8")) <= 64

"""Lightweight unit tests for the Universal Telegram Limit Bypass Engine (chunking, timed auto-delete, callbacks, temp wipe)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import handlers as core_h
from database import db
from modules.link_maker import service as lm_s
from utils import limit_bypass, tg_files

pytestmark = pytest.mark.asyncio


def _make_sent_msg(kind: str = "text", fid: str = "FID_1"):
    msg = SimpleNamespace(
        delete=AsyncMock(),
        edit_text=AsyncMock(),
        document=SimpleNamespace(file_id=fid) if kind == "document" else None,
        photo=[SimpleNamespace(file_id=fid)] if kind == "photo" else None,
        video=SimpleNamespace(file_id=fid) if kind == "video" else None,
        audio=SimpleNamespace(file_id=fid) if kind == "audio" else None,
        voice=SimpleNamespace(file_id=fid) if kind == "voice" else None,
    )
    return msg


def _sim_message(uid: int = 300):
    sent_log: list[tuple[str, SimpleNamespace, tuple, dict]] = []

    def _recorder(kind: str):
        async def _fn(*args, **kwargs):
            m = _make_sent_msg(kind=kind, fid=f"{kind.upper()}_{len(sent_log) + 1}")
            sent_log.append((kind, m, args, kwargs))
            return m
        return AsyncMock(side_effect=_fn)

    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(),
        answer=_recorder("text"),
        answer_document=_recorder("document"),
        answer_photo=_recorder("photo"),
        answer_video=_recorder("video"),
        answer_audio=_recorder("audio"),
        answer_voice=_recorder("voice"),
        _sent_log=sent_log,
    )
    return msg


def _assert_neutral_inline(markup) -> None:
    if not markup:
        return
    for row in markup.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected button color on {btn.text!r}: {btn.style}"


async def test_file_chunking_lossless_reassembly_and_text_chunking(tmp_path: Path):
    # Binary streaming split -> lossless byte-for-byte reassembly
    raw = bytes(range(256)) * 100  # 25,600 bytes
    src = tmp_path / "archive.7z"
    src.write_bytes(raw)

    parts = limit_bypass.split_file_to_chunks(src, tmp_path / "parts", chunk_bytes=10_000)
    assert len(parts) == 3
    assert [p.name for p in parts] == ["archive.7z.part001", "archive.7z.part002", "archive.7z.part003"]
    assert b"".join(p.read_bytes() for p in parts) == raw

    # Smart Persian/English text splitting on paragraph/word boundaries
    para = "سلام چنته! این یک پاراگراف نمونه برای آزمایش بخش‌بندی هوشمند متن طولانی است. " * 25
    long_text = "\n\n".join([para] * 6)
    chunks = limit_bypass.split_text_chunks(long_text, max_chars=2000)
    assert len(chunks) >= 3
    assert all(len(c) <= 2000 for c in chunks)
    # Reconstructed words match without mid-word corruption
    assert " ".join(chunks).split() == long_text.split()


async def test_universal_send_path_auto_splits_autodeletes_and_wipes_temp(tmp_path: Path, monkeypatch):
    # Use tiny 20 KB synthetic file & lowered test thresholds so local PC does zero heavy work
    payload = b"CHANTEH_PART_DATA_" * 1200  # ~21.6 KB
    big_file = tmp_path / "video_hd.mp4"
    big_file.write_bytes(payload)

    chunk_root = tmp_path / "lb_temp"
    monkeypatch.setattr(limit_bypass, "TEMP_DIR", chunk_root)
    monkeypatch.setattr(tg_files, "UPLOAD_LIMIT", 8_000)
    monkeypatch.setattr(limit_bypass, "get_chunk_bytes", lambda: 8_000)
    monkeypatch.setattr(limit_bypass, "get_max_bypass_bytes", lambda: 100_000)
    monkeypatch.setattr(limit_bypass, "get_default_ttl", lambda: 0.03)

    msg = _sim_message(uid=401)
    fid, ftype = await tg_files.send_path(msg, big_file, display_name="video_hd.mp4", caption="ویدیو تست")
    assert fid == "" and ftype == "document"  # never cache part 1 as the complete file

    # 3 document chunks sent sequentially, each auto-deleted after timer expiry!
    doc_entries = [e for e in msg._sent_log if e[0] == "document"]
    assert len(doc_entries) == 3
    for idx, (_, doc_msg, _, kwargs) in enumerate(doc_entries, 1):
        assert f"بخش {idx} از 3" in kwargs["caption"]
        assert doc_msg.delete.await_count == 1

    # Notice cards have glassmorphic <blockquote> and strictly neutral inline buttons, and were auto-deleted!
    notice_entries = [e for e in msg._sent_log if e[0] == "text" and "ارسال مرحله‌ای" in e[2][0]]
    assert len(notice_entries) == 3
    for _, n_msg, args, kwargs in notice_entries:
        assert "<blockquote>" in args[0] and "</blockquote>" in args[0]
        _assert_neutral_inline(kwargs.get("reply_markup"))
        assert n_msg.delete.await_count == 1

    # Final completion card sent & ZERO temp chunk files remain on disk!
    assert any("ارسال تمام بخش‌ها کامل شد" in e[2][0] for e in msg._sent_log if e[0] == "text")
    remaining = [p for p in chunk_root.rglob("*") if p.is_file()] if chunk_root.exists() else []
    assert remaining == []
    assert not limit_bypass._ACTIVE_SESSIONS


async def test_interactive_confirm_next_ownership_guard_and_stop_callback(monkeypatch):
    msg = _sim_message(uid=502)
    long_text = "\n\n".join([f"بند شماره {i} " + ("متن آزمایشی فارسی " * 60) for i in range(1, 5)])

    # Start delivery with long 15s TTL; confirm Part 1 immediately via lb:next, then stop on Part 2 via lb:stop!
    task = asyncio.create_task(
        limit_bypass.send_long_text_sequenced(msg, long_text, title="متن آزمایشی", max_chars=1200, ttl_seconds=15.0)
    )

    # Wait briefly for Part 1 session to appear
    for _ in range(50):
        if limit_bypass._ACTIVE_SESSIONS:
            break
        await asyncio.sleep(0.01)
    assert len(limit_bypass._ACTIVE_SESSIONS) == 1
    sid = next(iter(limit_bypass._ACTIVE_SESSIONS))

    # Another user MUST NOT be able to advance or stop user 502's session
    intruder_call = SimpleNamespace(
        data=f"lb:next:{sid}",
        from_user=SimpleNamespace(id=999),
        answer=AsyncMock(),
    )
    await core_h.cb_limit_bypass_next(intruder_call)
    assert intruder_call.answer.await_args.kwargs.get("show_alert") is True

    # Owner confirms Part 1 -> immediately advances to Part 2 without waiting 15s!
    owner_next = SimpleNamespace(
        data=f"lb:next:{sid}",
        from_user=SimpleNamespace(id=502),
        answer=AsyncMock(),
    )
    await core_h.cb_limit_bypass_next(owner_next)

    for _ in range(50):
        sess = limit_bypass.get_session(sid)
        if sess and sess.current_part >= 2:
            break
        await asyncio.sleep(0.01)
    assert limit_bypass.get_session(sid).current_part == 2

    # Owner stops delivery on Part 2 -> cancels cleanly and cleans up session
    owner_stop = SimpleNamespace(
        data=f"lb:stop:{sid}",
        from_user=SimpleNamespace(id=502),
        answer=AsyncMock(),
    )
    await core_h.cb_limit_bypass_stop(owner_stop)

    delivered = await asyncio.wait_for(task, timeout=2.0)
    assert delivered == 2
    assert not limit_bypass._ACTIVE_SESSIONS
    assert any("ارسال مرحله‌ای متوقف شد" in e[2][0] for e in msg._sent_log if e[0] == "text")


async def test_link_maker_large_bundle_and_registered_long_text_callback(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "lb_lm.db")
    await db.init_db()
    monkeypatch.setattr(limit_bypass, "get_default_ttl", lambda: 0.02)
    monkeypatch.setattr(limit_bypass, "get_item_threshold", lambda: 3)

    # 5-item bundle (> threshold 3) automatically routes through deliver_items_sequenced with timed auto-delete!
    items = [
        {"item_type": "photo", "file_id": f"TG_PH_{i}", "text_content": f"عکس {i}", "file_name": None}
        for i in range(1, 6)
    ]
    token, _ = await lm_s.create_link(600, items, title="آلبوم بزرگ")
    visitor = _sim_message(uid=601)
    from modules.link_maker import handler as lm_h

    res = await lm_h.deliver_link(visitor, token)
    assert res == "ok"

    photo_entries = [e for e in visitor._sent_log if e[0] == "photo"]
    assert len(photo_entries) == 5
    assert all(p_msg.delete.await_count == 1 for _, p_msg, _, _ in photo_entries)

    # Registered long text callback (lb:txt:<tok>) delivers chunks sequentially via core handler
    tok = limit_bypass.register_long_text(601, ("پاراگراف فارسی " * 400), title="ترجمه بلند")
    txt_msg = _sim_message(uid=601)
    call = SimpleNamespace(
        data=f"lb:txt:{tok}",
        from_user=SimpleNamespace(id=601),
        message=txt_msg,
        answer=AsyncMock(),
    )
    await core_h.cb_limit_bypass_long_text(call)
    assert any("ارسال تمام بخش‌ها کامل شد" in e[2][0] for e in txt_msg._sent_log if e[0] == "text")

"""Tests for HTML-safe caption truncation, BiDi-safe chunking, SSD watermark janitor, and DB cache pruning."""
from __future__ import annotations

import os
import time

import pytest

from database import db
from modules.downloader import service as dl_service
from utils import limit_bypass
from utils.temp_cleaner import clean_stale_logs, enforce_disk_watermark
from utils.tg_files import _safe_truncate, with_signature


def test_safe_truncate_closes_open_html_tags():
    raw = "<b>عنوان</b>\n<blockquote><code>" + ("سلام دنیا " * 200) + "</code></blockquote>"
    cut = _safe_truncate(raw, 180)
    assert len(cut) <= 180
    assert cut.count("<blockquote>") == cut.count("</blockquote>")
    assert cut.count("<code>") == cut.count("</code>")
    assert cut.count("<b>") == cut.count("</b>")

    signed = with_signature(raw, max_len=1024)
    assert len(signed) <= 1024
    assert signed.count("<blockquote>") == signed.count("</blockquote>")


def test_split_text_chunks_balances_bidi_isolates():
    body = ("\u2066sample-file-name-12345.mp4\u2069 " + "متن فارسی طولانی " * 10 + "\n") * 40
    chunks = limit_bypass.split_text_chunks(body, max_chars=400)
    assert len(chunks) >= 2
    for ch in chunks:
        opens = ch.count("\u2066") + ch.count("\u2067") + ch.count("\u2068")
        closes = ch.count("\u2069")
        assert opens == closes


def test_enforce_disk_watermark_prunes_oldest_first_and_keeps_gitkeep(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    gitkeep = temp / ".gitkeep"
    gitkeep.write_text("", encoding="utf-8")

    # Create 3 job dirs (~1 MB each) with distinct mtimes (oldest -> newest)
    payload = b"x" * (1024 * 1024)
    now = time.time()
    dirs = []
    for idx, age in enumerate((300, 200, 100), 1):
        d = temp / "1001" / f"job_{idx}"
        d.mkdir(parents=True)
        f = d / "blob.bin"
        f.write_bytes(payload)
        os.utime(f, (now - age, now - age))
        os.utime(d, (now - age, now - age))
        dirs.append(d)

    # Cap temp at 1 MB -> oldest 2 job dirs must be pruned, newest kept
    removed, reclaimed = enforce_disk_watermark(
        temp,
        max_temp_mb=1,
        max_disk_percent=99.9,
        min_free_gb=0.0,
        disk_probe_path=tmp_path,
    )
    assert removed == 2
    assert reclaimed >= 2 * 1024 * 1024
    assert gitkeep.exists()
    assert not dirs[0].exists()
    assert not dirs[1].exists()
    assert dirs[2].exists()


def test_clean_stale_logs_protects_active_files(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    keep_names = (".gitkeep", "chanteh.log", "chanteh.lock", "chanteh.pid")
    old_ts = time.time() - 20 * 86400
    for name in keep_names:
        p = logs / name
        p.write_text("active", encoding="utf-8")
        os.utime(p, (old_ts, old_ts))

    stale = logs / "chanteh.log.2025-01-01"
    stale.write_text("old rotated log", encoding="utf-8")
    os.utime(stale, (old_ts, old_ts))

    removed = clean_stale_logs(logs, max_age_days=14)
    assert removed == 1
    assert not stale.exists()
    for name in keep_names:
        assert (logs / name).exists()


@pytest.mark.asyncio
async def test_db_prune_file_cache(tmp_path):
    db.set_path(tmp_path / "cache_prune.db")
    await db.init_db()
    for i in range(120):
        await db.cache_put(f"key_{i}", f"fid_{i}", "document")
    # Force max_rows=100 -> should prune 20 oldest rows
    pruned = await db.prune_file_cache(max_age_days=30, max_rows=100)
    assert pruned == 20
    assert await db.count_cache() == 100


def test_downloader_streaming_dedupe(tmp_path):
    a = tmp_path / "a.bin"
    b = tmp_path / "b.bin"
    c = tmp_path / "c.bin"
    a.write_bytes(b"hello world" * 100)
    b.write_bytes(b"hello world" * 100)
    c.write_bytes(b"different" * 100)
    res = dl_service._dedupe_files([a, b, c])
    assert res == [a, c]

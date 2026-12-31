"""Chanteh v1 — Part 2 Backend Hardening, Staged Deploy & Symbolic Preview Tests."""
from __future__ import annotations

import ast
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message, Update

from core.config import BASE_DIR, SRC_DIR
from core.middlewares import ErrorMiddleware
from core.sections import all_module_names
from database import db
from modules.image_quality import service as iq_s
from modules.noise_cancelling import service as nc_s
from modules.voice_to_text import service as vt_s
from utils import cache, http, model_lifecycle, proc, queue_manager, tg_files


async def test_1_sqlite_per_connection_pragmas_and_cascade(tmp_path: Path):
    test_db = tmp_path / "pragmas.db"
    db.set_path(test_db)
    await db.init_db()

    # Open a brand-new connection via db._connect() and verify ALL 4 PRAGMAs are enforced
    async with db._connect() as conn:
        jm = (await (await conn.execute("PRAGMA journal_mode")).fetchone())[0]
        fk = (await (await conn.execute("PRAGMA foreign_keys")).fetchone())[0]
        bt = (await (await conn.execute("PRAGMA busy_timeout")).fetchone())[0]
        sy = (await (await conn.execute("PRAGMA synchronous")).fetchone())[0]
        assert str(jm).lower() == "wal"
        assert int(fk) == 1
        assert int(bt) == 5000
        assert int(sy) == 1  # 1 == NORMAL

    # Verify ON DELETE CASCADE works automatically without manual pragma calls
    await db.link_create(
        "lm_casctest1",
        creator_id=42,
        title="Cascade Test",
        items=[{"item_type": "text", "text_content": "hello"}],
    )
    async with db._connect() as conn:
        await conn.execute("DELETE FROM shared_links WHERE token=?", ("lm_casctest1",))
        await conn.commit()
        rem = (await (await conn.execute("SELECT COUNT(*) FROM shared_link_items WHERE token=?", ("lm_casctest1",))).fetchone())[0]
        assert int(rem) == 0


def test_2_all_20_module_services_strictly_ui_agnostic():
    modules_root = SRC_DIR / "modules"
    names = all_module_names()
    assert len(names) == 20 and {"sticker_maker", "website_host"} <= set(names)
    assert "gift" not in names

    for mod_name in names:
        svc_path = modules_root / mod_name / "service.py"
        assert svc_path.is_file(), f"Missing {svc_path}"
        tree = ast.parse(svc_path.read_text(encoding="utf-8"), filename=str(svc_path))
        forbidden: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("aiogram") or "bot_ui" in alias.name or "keyboards" in alias.name:
                        forbidden.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("aiogram") or "bot_ui" in mod or "keyboards" in mod:
                    forbidden.append(f"{mod}: {[a.name for a in node.names]}")
        assert forbidden == [], f"UI coupling found in {svc_path}: {forbidden}"


def test_3_shared_ssrf_url_validators_and_bounded_ttl_caches():
    # Shared SSRF validator
    assert http.is_public_http_url("https://example.org/file.zip", require_tld=True) is True
    assert http.normalize_public_url("t.me/ChantehTools_bot") == "https://t.me/ChantehTools_bot"
    for bad in (
        "http://127.0.0.1:8080/secret",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/",
        "http://[::1]:8000/",
        "https://user:pass@example.com/",
        "http://printer.local/status",
        "ftp://example.com/file.zip",
        "javascript:alert(1)",
    ):
        assert http.is_public_http_url(bad) is False, bad
        assert http.normalize_public_url(bad) is None, bad

    # TTLCache bounded eviction & expiration
    tc: cache.TTLCache[str, int] = cache.TTLCache(ttl_seconds=0.05, max_size=8)
    for i in range(12):
        tc.set(f"k{i}", i)
    assert len(tc) <= 8
    assert tc.get("k11") == 11
    time.sleep(0.07)
    assert tc.get("k11") is None

    # UserTokenStore user-ownership isolation & pop semantics
    uts: cache.UserTokenStore[str] = cache.UserTokenStore(ttl_seconds=5.0, max_size=16)
    tok = uts.register(777, "payload-A")
    assert uts.get(tok, 888) is None  # wrong user blocked
    assert uts.get(tok, 777) == "payload-A"
    assert uts.pop(tok, 777) == "payload-A"
    assert uts.get(tok, 777) is None


def test_4_idle_ai_model_unloading_and_clean_temp_parent_pruning(tmp_path: Path, monkeypatch):
    mgr = model_lifecycle.model_lifecycle

    # Simulate resident sessions across Whisper, Image SR, and Noise Cancelling
    monkeypatch.setattr(vt_s, "_model", object())
    iq_s._ORT_SESSIONS["dummy_sr"] = object()
    nc_s._DENOISER_CACHE[("dummy_dn", 0.0)] = object()

    t0 = 1000.0
    mgr.touch("whisper", now=t0)
    mgr.touch("image_sr", now=t0 + 500.0)
    mgr.touch("noise_denoise", now=t0)

    assert vt_s.is_model_loaded() and iq_s.is_model_loaded() and nc_s.is_model_loaded()

    # At t0 + 950s (cutoff 900s): whisper & noise_denoise evict, while recently-used image_sr stays resident!
    evicted = mgr.unload_idle(max_idle_seconds=900.0, now=t0 + 950.0)
    assert set(evicted) == {"whisper", "noise_denoise"}
    assert not vt_s.is_model_loaded()
    assert not nc_s.is_model_loaded()
    assert iq_s.is_model_loaded()

    # unload_all() clears remaining resident session(s)
    mgr.unload_all()
    assert not iq_s.is_model_loaded()
    assert mgr.active_models() == []

    # Verify new_workdir + cleanup prunes empty temp/<uid> parent directory
    fake_temp = tmp_path / "temp_root"
    wd = tg_files.new_workdir(999123, base=fake_temp)
    (wd / "sample.bin").write_bytes(b"123")
    monkeypatch.setattr(tg_files, "TEMP_DIR", fake_temp)
    tg_files.cleanup(wd)
    assert list(fake_temp.iterdir()) == []


def test_5_staged_linux_vps_deploy_bundle_verified():
    deploy_dir = BASE_DIR / "deploy"
    svc = deploy_dir / "chanteh.service"
    sh = deploy_dir / "setup_vps.sh"
    chk = deploy_dir / "VPS_DEPLOY_CHECKLIST.md"
    assert svc.is_file() and sh.is_file() and chk.is_file()

    svc_txt = svc.read_text(encoding="utf-8")
    for expected in (
        "UI_PREVIEW_MODE=0",
        "WHISPER_MODEL=small",
        "MAX_CONCURRENT_JOBS=1",
        "MemoryHigh=4200M",
        "MemoryMax=4900M",
        "CPUQuota=360%",
        "PORT=7860",
        "PYTHONPATH=/opt/chanteh/src:/opt/chanteh",
        "TESSDATA_DIR=/usr/share/tesseract-ocr/5/tessdata",
        "Restart=always",
    ):
        assert expected in svc_txt, expected

    sh_raw = sh.read_bytes()
    assert b"\r\n" not in sh_raw, "setup_vps.sh must use Unix LF line endings!"
    sh_txt = sh_raw.decode("utf-8")
    for pkg in ("ffmpeg", "7zip", "libreoffice", "tesseract-ocr", "clamav", "nodejs", "fonts-noto-core", "build_tinyasr.py"):
        assert pkg in sh_txt, pkg


async def test_6_symbolic_ui_preview_mode_blocks_heavy_jobs_and_renders_glass_notice(monkeypatch):
    from core import config

    # xdist may schedule this after an inference test, independently of test_4.
    # Start unloaded so this test measures whether preview mode loads a model.
    model_lifecycle.model_lifecycle.unload_all()
    monkeypatch.setattr(config, "settings", SimpleNamespace(**{**config.settings.__dict__, "ui_preview_mode": True}))

    # Heavy helpers immediately raise PreviewModeIdle without executing local CLI/AI workloads
    with pytest.raises(queue_manager.PreviewModeIdle):
        await queue_manager.run_limited(AsyncMock(), user_id=1)
    with pytest.raises(queue_manager.PreviewModeIdle):
        await proc.run_cmd(["ffmpeg", "-version"])

    # ErrorMiddleware catches PreviewModeIdle and sends the BiDi-safe glass preview notice cleanly
    mw = ErrorMiddleware()
    ans = AsyncMock()
    fake_event = SimpleNamespace(answer=ans, from_user=SimpleNamespace(id=55, is_bot=False))

    async def _heavy_handler(ev, data):
        raise queue_manager.PreviewModeIdle("ui_preview_mode_active")

    res = await mw(_heavy_handler, fake_event, {})
    assert res is None
    assert ans.await_count == 1
    notice_html = ans.await_args.args[0]
    assert "<blockquote>" in notice_html and "نمایش آزمایشی" in notice_html
    assert not vt_s.is_model_loaded() and not iq_s.is_model_loaded() and not nc_s.is_model_loaded()

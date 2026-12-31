"""Unit tests for 4 GB RAM / 2 vCPU AWS Lightsail optimizations, native image optimizers, bug fixes, and Wikidata trailers."""
from __future__ import annotations

import asyncio
import io
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from PIL import Image, ImageDraw

from core import config
from database import db
from modules.converter import service as conv_s
from modules.movies import service as movie_s, trailers
from modules.web_optimizer import service as web_s
from utils import clam, http as http_u, model_lifecycle as ml_mod


def test_config_4gb_defaults_float_guard_and_env_threads(monkeypatch):
    for key in (
        "MAX_CONCURRENT_JOBS",
        "MODEL_IDLE_TIMEOUT_SECONDS",
        "AI_CPU_THREADS",
        "FFMPEG_THREADS",
        "WHISPER_MODEL",
        "STORAGE_MAX_TEMP_MB",
        "STORAGE_MAX_DISK_PERCENT",
        "STORAGE_MIN_FREE_GB",
    ):
        monkeypatch.delenv(key, raising=False)

    s = config.load_settings()
    expected_ai = config._default_ai_cpu_threads()
    expected_ff = config._default_ffmpeg_threads()
    assert s.whisper_model == "small"
    assert s.ai_cpu_threads == expected_ai
    assert s.ffmpeg_threads == expected_ff
    assert s.model_idle_timeout_seconds == 600
    assert s.max_concurrent_jobs == 1
    assert s.storage_max_temp_mb == 4096
    assert s.storage_max_disk_percent == 80.0
    assert s.storage_min_free_gb == 12.0

    # Bad float values must fall back cleanly instead of crashing startup
    monkeypatch.setenv("STORAGE_MAX_DISK_PERCENT", "not-a-float")
    monkeypatch.setenv("STORAGE_MIN_FREE_GB", "bad")
    monkeypatch.setenv("WHISPER_MODEL", "base")
    monkeypatch.setenv("AI_CPU_THREADS", "3")
    monkeypatch.setenv("MAX_CONCURRENT_JOBS", "2")
    monkeypatch.setenv("MODEL_IDLE_TIMEOUT_SECONDS", "300")
    s_ov = config.load_settings()
    assert s_ov.storage_max_disk_percent == 80.0
    assert s_ov.storage_min_free_gb == 12.0
    assert s_ov.whisper_model == "base"
    assert s_ov.ai_cpu_threads == 3
    assert s_ov.max_concurrent_jobs == 2
    assert s_ov.model_idle_timeout_seconds == 300

    for env_key in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "RAYON_NUM_THREADS",
        "OMP_WAIT_POLICY",
        "KMP_BLOCKTIME",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setattr(config, "settings", s)
    config.apply_environment()
    assert os.environ["OMP_NUM_THREADS"] == str(expected_ai)
    assert os.environ["OPENBLAS_NUM_THREADS"] == str(expected_ai)
    assert os.environ["MKL_NUM_THREADS"] == str(expected_ai)
    assert os.environ["NUMEXPR_NUM_THREADS"] == str(expected_ai)
    assert os.environ["RAYON_NUM_THREADS"] == str(expected_ai)
    assert os.environ["OMP_WAIT_POLICY"] == "PASSIVE"
    assert os.environ["KMP_BLOCKTIME"] == "0"


def test_model_lifecycle_evict_others_and_memory_pressure(monkeypatch):
    mgr = ml_mod.ModelLifecycleManager()
    order: list[str] = []
    loaded = {"a": True, "b": True, "c": True}

    for name in ("a", "b", "c"):
        def _make_unloader(k: str):
            def _unload() -> bool:
                if not loaded[k]:
                    return False
                loaded[k] = False
                order.append(k)
                return True
            return _unload

        mgr.register(name, _make_unloader(name))

    mgr.touch("a", now=10.0)
    mgr.touch("b", now=20.0)
    mgr.touch("c", now=30.0)

    evicted_count = mgr.evict_others("b")
    assert evicted_count == 2
    assert loaded == {"a": False, "b": True, "c": False}
    assert mgr.active_models() == ["b"]

    # Reload a & c with explicit LRU order and simulate RAM pressure dropping after 2 evictions
    loaded["a"] = loaded["c"] = True
    mgr.touch("a", now=1.0)
    mgr.touch("c", now=2.0)
    mgr.touch("b", now=3.0)
    order.clear()

    readings = iter([(1650.0, 60.0), (1500.0, 60.0), (900.0, 55.0)])
    monkeypatch.setattr(ml_mod, "_read_memory_usage", lambda: next(readings))
    evicted_pressure = mgr.evict_if_memory_pressure(rss_mb_limit=1400.0, sys_pct_limit=80.0)
    assert evicted_pressure == 2
    assert order == ["a", "c"]
    assert mgr.active_models() == ["b"]


@pytest.mark.asyncio
async def test_clam_serializes_unloads_models_and_caps_limits(tmp_path: Path, monkeypatch):
    f1 = tmp_path / "a.bin"
    f2 = tmp_path / "b.bin"
    f1.write_bytes(b"hello")
    f2.write_bytes(b"world")

    monkeypatch.setitem(config.TOOLS, "clamscan", "clamscan")
    monkeypatch.setattr(clam, "ensure_db", AsyncMock(return_value=True))

    unload_calls = 0
    monkeypatch.setattr(clam.model_lifecycle, "unload_all", lambda: (nonlocal_inc(), [])[1])

    def nonlocal_inc():
        nonlocal unload_calls
        unload_calls += 1

    active = 0
    max_active = 0
    seen_args: list[list[str]] = []

    async def fake_run_cmd(args, timeout=600, ok_codes=(0,)):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        seen_args.append(list(args))
        await asyncio.sleep(0.05)
        active -= 1
        return 0, "", ""

    monkeypatch.setattr(clam, "run_cmd", fake_run_cmd)
    res1, res2 = await asyncio.gather(clam.scan_file(f1, tmp_path), clam.scan_file(f2, tmp_path))
    assert res1 == ("clean", "") and res2 == ("clean", "")
    assert max_active == 1
    assert unload_calls == 2
    assert seen_args and "--max-filesize=100M" in seen_args[0] and "--max-scansize=250M" in seen_args[0]


def test_web_optimizer_oxipng_and_mozjpeg_real_savings(tmp_path: Path):
    # Synthetic rich PNG (gradient + crisp shapes)
    yy, xx = np.mgrid[0:512, 0:512]
    arr = np.stack([(xx * 255 // 512), (yy * 255 // 512), ((xx ^ yy) & 255)], axis=-1).astype(np.uint8)
    src_png = tmp_path / "sample.png"
    im = Image.fromarray(arr)
    ImageDraw.Draw(im).rectangle((40, 40, 220, 220), fill=(250, 250, 250), outline=(10, 20, 30), width=4)
    im.save(src_png, "PNG")

    raw_png = src_png.read_bytes()
    opt_png_bytes = web_s._optimize_png_bytes(raw_png)
    assert opt_png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(opt_png_bytes) < len(raw_png)

    out_png_dir = tmp_path / "out_p"
    out_png_dir.mkdir()
    out_png, note_png, _, _, fmt_png = web_s._optimize_image_blocking(src_png, out_png_dir, preset="png", max_width=0)
    assert fmt_png == "png" and out_png.is_file() and "PNG" in note_png
    assert out_png.stat().st_size <= len(raw_png)

    # Synthetic JPEG with Pillow baseline vs mozjpeg lossless optimization
    src_jpg = tmp_path / "sample.jpg"
    im.save(src_jpg, "JPEG", quality=85)
    raw_jpg = src_jpg.read_bytes()
    opt_jpg_bytes = web_s._optimize_jpeg_bytes(raw_jpg)
    assert opt_jpg_bytes[:2] == b"\xff\xd8"
    assert len(opt_jpg_bytes) <= len(raw_jpg)

    out_jpg_dir = tmp_path / "out_j"
    out_jpg_dir.mkdir()
    out_jpg, note_jpg, _, _, fmt_jpg = web_s._optimize_image_blocking(src_jpg, out_jpg_dir, preset="jpeg", max_width=0, quality=78)
    assert fmt_jpg == "jpeg" and out_jpg.is_file() and ("JPEG" in note_jpg or "MozJPEG" in note_jpg)
    with Image.open(out_jpg) as chk:
        assert chk.size == (512, 512)


def test_converter_ocr_raises_toolmissing_not_nameerror(tmp_path: Path, monkeypatch):
    from engines import ocr_rapid

    img = tmp_path / "blank.png"
    Image.new("RGB", (64, 64), "white").save(img)

    monkeypatch.setitem(conv_s.TOOLS, "tesseract", None)
    monkeypatch.setattr(ocr_rapid, "is_available", lambda: False)
    with pytest.raises(conv_s.ToolMissing):
        conv_s.ocr_image_to_text(img)


def test_wikidata_trailer_parsing_and_fallback():
    payload = {
        "results": {
            "bindings": [
                {"yt": {"value": "bad_id"}, "vimeo": {"value": "notnum"}},
                {"yt": {"value": "abcDEF12345"}},
                {"yt": {"value": "zSWdZVtXT7E"}, "role": {"value": "http://www.wikidata.org/entity/Q622550"}},
                {"yt": {"value": "zSWdZVtXT7E"}},  # duplicate
                {"vimeo": {"value": "123456789"}},
            ]
        }
    }
    cands = trailers.parse_wikidata_trailer_rows(payload, "Interstellar")
    assert [c.url for c in cands] == [
        "https://www.youtube.com/watch?v=zSWdZVtXT7E",
        "https://www.youtube.com/watch?v=abcDEF12345",
        "https://vimeo.com/123456789",
    ]
    assert cands[0].provider == "Wikidata / YouTube"
    assert cands[2].provider == "Wikidata / Vimeo"


@pytest.mark.asyncio
async def test_wikidata_trailer_silent_fallback_and_sql_pragmas(tmp_path: Path, monkeypatch):
    item = movie_s.TitleItem(slug="tt0816692", imdb_id="tt0816692", title_en="Interstellar", title_fa="", kind="فیلم", year="2014")
    monkeypatch.setattr(movie_s, "_fetch_json", AsyncMock(side_effect=RuntimeError("offline")))
    assert await trailers._wikidata_trailer(item, 0, 0) == []

    # Invalid season / IMDb ID short-circuits without network call
    assert await trailers._wikidata_trailer(item, 1, 0) == []

    orig_path, orig_force = db._path, db._force_local
    db.set_path(tmp_path / "pragmas.db")
    try:
        await db.init_db()
        async with db._connect() as conn:
            jm = (await (await conn.execute("PRAGMA journal_mode")).fetchone())[0]
            cs = (await (await conn.execute("PRAGMA cache_size")).fetchone())[0]
            mm = (await (await conn.execute("PRAGMA mmap_size")).fetchone())[0]
            ts = (await (await conn.execute("PRAGMA temp_store")).fetchone())[0]
        assert str(jm).lower() == "wal"
        assert int(cs) == -4000
        assert int(mm) == 0
        assert int(ts) == 2
    finally:
        db._path, db._force_local = orig_path, orig_force


def test_http_single_shot_bridge_and_sites_sw_and_clean_scripts(monkeypatch):
    called: list[tuple[str, str]] = []

    async def fake_single_shot(text: str, target: str, proxy_url: str | None) -> str:
        called.append((text, target))
        return "سلام"

    monkeypatch.setattr(http_u, "_google_translate_single_shot", fake_single_shot)
    assert http_u.google_translate_via_socks_sync("hello", "fa", None) == "سلام"
    assert called == [("hello", "fa")]

    sw_text = (config.BASE_DIR / "sites" / "miniapp" / "sw.js").read_text(encoding="utf-8")
    assert "chanteh-market-v3" in sw_text
    assert "/tools/tools.css" in sw_text
    assert "/tools/index.js" in sw_text

    for rel in ("scripts/launch_verification.py", "scripts/targeted_live_checks.py"):
        txt = (config.BASE_DIR / rel).read_text(encoding="utf-8").lower()
        for stale in ("zarfilm.com", "digimoviez.com", "uptvs.com", "cdn.irdanlod.top", "cdn.uptvs.com", "select_best_portal_group"):
            assert stale not in txt, f"{stale} found in {rel}"

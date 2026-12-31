"""Targeted regression tests for the 2026 P0/P1/P2 audit fixes."""
from __future__ import annotations

import io
import json
import sys
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config
from database import db
from miniapp import tools_api
from modules.converter import service as conv_s
from modules.crypto import market as cr_market, trader as cr_trader
from modules.downloader import resolver as dl_r, service as dl_s
from modules.file_fetcher import service as ff_s
from modules.movies import runtime as mv_rt, service as mv_s, trailers as mv_tr
from modules.support import service as sp_s
from modules.web_optimizer import service as wo_s
from modules.website_host import cloudflare as wh_cf, handler as wh_h, service as wh_s
from utils import clam, http as http_u, limit_bypass as lb


# ---------- 1. SSRF redirect blocking ----------


@pytest.mark.asyncio
async def test_fetch_public_url_blocks_metadata_and_loopback_redirects(monkeypatch):
    # Direct metadata & loopback URLs must be rejected immediately.
    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:7860/health",
        "http://localhost/secret",
    ):
        with pytest.raises(http_u.UnsafeURLError):
            async with http_u.fetch_public_url(blocked):
                pytest.fail(f"Should have blocked {blocked}")

    # Redirect hop from a public URL to 169.254.169.254 must be blocked!
    class _FakeResp:
        def __init__(self, status, headers):
            self.status = status
            self.headers = headers
            self.url = "https://public.example.com/start"

        async def release(self):
            return None

        def close(self):
            return None

    class _FakeSession:
        async def request(self, method, url, **kwargs):
            assert kwargs.get("allow_redirects") is False
            return _FakeResp(302, {"Location": "http://169.254.169.254/computeMetadata/v1/"})

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _fake_http_session(url, proxy_url=None, **kwargs):
        yield _FakeSession(), None

    monkeypatch.setattr(http_u, "http_session", _fake_http_session)
    monkeypatch.setattr(
        http_u,
        "is_public_http_url",
        lambda url, **kw: "169.254.169.254" not in url and "127.0.0.1" not in url,
    )
    with pytest.raises(http_u.UnsafeURLError):
        async with http_u.fetch_public_url("https://public.example.com/start"):
            pytest.fail("Redirect to metadata endpoint must be rejected")


def test_file_fetcher_find_os_links_drops_private_ips():
    html = (
        '<a href="http://169.254.169.254/evil.exe">meta</a>'
        '<a href="http://127.0.0.1:8000/local.exe">local</a>'
        '<a href="https://downloads.example.org/app-1.0.exe">good</a>'
    )
    links = ff_s.find_os_links(html, "https://downloads.example.org/", "windows")
    assert links == ["https://downloads.example.org/app-1.0.exe"]


# ---------- 2. Downloader mp3_mid, preferred_url, Spotify artist, concurrent fragments ----------


@pytest.mark.asyncio
async def test_downloader_mp3_mid_and_preferred_url_and_fragments(tmp_path: Path, monkeypatch):
    opts = dl_s._ydl_options(tmp_path, "mp3_mid")
    assert opts["concurrent_fragment_downloads"] == 4
    assert opts["postprocessors"][0]["preferredquality"] == "128"

    # preferred_url that is a direct YouTube/SoundCloud track goes FIRST
    seen_targets: list[str] = []

    async def _fake_dl(target, workdir, code, on_progress=None, extra_opts=None, big=False, **kw):
        seen_targets.append(target)
        out = workdir / "song.mp3"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"mp3")
        return [out]

    monkeypatch.setattr(dl_s, "download_with_ytdlp", _fake_dl)
    pref = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    res = await dl_s.download_query("test song", tmp_path, "mp3_mid", preferred_url=pref)
    assert res and seen_targets == [pref]

    # Spotify meta parser extracts artist from og:description or title fallback
    q = dl_s.parse_music_meta("spotify", "Blinding Lights - song and lyrics by The Weeknd | Spotify", "")
    assert "The Weeknd" in q and "Blinding Lights" in q


@pytest.mark.asyncio
async def test_downloader_instagram_mp3_mid_skips_gallery_photo_fallback(tmp_path: Path, monkeypatch):
    called_gallery = False

    async def _fake_yt(*a, **kw):
        return []

    async def _fake_emb(*a, **kw):
        return []

    async def _fake_gal(*a, **kw):
        nonlocal called_gallery
        called_gallery = True
        return [tmp_path / "photo.jpg"]

    async def _fake_insta(*a, **kw):
        return []

    monkeypatch.setattr(dl_s, "download_with_ytdlp", _fake_yt)
    monkeypatch.setattr(dl_s, "_download_instagram_embed_fallback", _fake_emb)
    monkeypatch.setattr(dl_s, "_download_gallery_fallback", _fake_gal)
    monkeypatch.setattr(dl_s, "_download_instaloader_fallback", _fake_insta)

    await dl_s.download("https://www.instagram.com/p/AbCdEf123/", "instagram", "mp3_mid", tmp_path)
    assert called_gallery is False


# ---------- 3. Converter ocr_pdf WebP + EXIF rotation + soffice infilter ----------


def test_converter_ocr_pdf_supports_webp_and_exif_rotation(tmp_path: Path, monkeypatch):
    import pymupdf

    webp = tmp_path / "scan.webp"
    Image.new("RGBA", (64, 48), (255, 255, 255, 180)).save(webp, "WEBP")

    # EXIF-rotated JPEG (tag 274 = 6 -> 90deg clockwise)
    jpg = tmp_path / "rot.jpg"
    im = Image.new("RGB", (80, 40), (255, 255, 255))
    exif = im.getexif()
    exif[274] = 6
    im.save(jpg, "JPEG", exif=exif.tobytes())

    captured_sizes: list[tuple[int, int]] = []

    def _fake_pdfocr(self, language="eng", tessdata=""):
        captured_sizes.append((self.width, self.height))
        with pymupdf.open() as d:
            d.new_page(width=self.width, height=self.height)
            return d.tobytes()

    monkeypatch.setattr(pymupdf.Pixmap, "pdfocr_tobytes", _fake_pdfocr)
    out_w = conv_s._searchable_pdf(webp, tmp_path / "scan_out.pdf")
    out_j = conv_s._searchable_pdf(jpg, tmp_path / "rot_out.pdf")
    assert out_w.is_file() and out_j.is_file()
    # WebP decoded properly and EXIF orientation transposed (80x40 -> 40x80)
    assert captured_sizes == [(64, 48), (40, 80)]


@pytest.mark.asyncio
async def test_converter_soffice_pdf_to_pptx_uses_infilter_and_escapes_brackets(tmp_path: Path, monkeypatch):
    src = tmp_path / "slides [v1].pdf"
    src.write_bytes(b"%PDF-1.4")
    outdir = tmp_path / "out"
    outdir.mkdir()
    captured_cmds: list[list[str]] = []

    async def _fake_run_cmd(cmd, **kw):
        captured_cmds.append(list(cmd))
        (outdir / "slides [v1].pptx").write_bytes(b"PK")
        return 0, "", ""

    monkeypatch.setattr(conv_s, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(conv_s, "tool", lambda name: f"/usr/bin/{name}")
    outs = await conv_s.convert("pptx", src, outdir)
    assert outs == [outdir / "slides [v1].pptx"]
    assert "--infilter=impress_pdf_import" in captured_cmds[0]


# ---------- 4. Website Host ZIP bomb + private chat guard + Worker escHtml ----------


def test_website_host_prepare_bundle_blocks_zip_bomb(tmp_path: Path):
    bomb_zip = tmp_path / "bomb.zip"
    payload = b"A" * (wh_s.MAX_FILE + 1024)
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.html", payload)
    # Tamper header file_size in central directory / local header wouldn't bypass streaming cap;
    # confirm normal oversized entry raises HostingError cleanly.
    with pytest.raises(wh_s.HostingError):
        wh_s.prepare_bundle(bomb_zip)


@pytest.mark.asyncio
async def test_website_host_blocks_cf_tokens_in_group_chat():
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=-100999, user_id=42))
    await state.set_state(wh_h.HostingSG.cf_pages_creds)
    msg = SimpleNamespace(
        text="a" * 32 + "\n" + "t" * 30,
        chat=SimpleNamespace(type="supergroup", id=-100999),
        from_user=SimpleNamespace(id=42),
        delete=AsyncMock(),
        answer=AsyncMock(),
    )
    await wh_h.receive_cf_pages_creds(msg, state)
    msg.delete.assert_awaited_once()
    assert not wh_h._cf_store_get(42)
    assert not (await state.get_data()).get("cf_api_token")


def test_website_host_worker_templates_escape_html_and_safe_equal():
    for tpl_name, tpl in wh_cf.BOT_TEMPLATES.items():
        script = tpl["script"]
        assert "function escHtml" in script, tpl_name
        assert "function safeEqual" in script, tpl_name
        assert "&amp;" in script and "&lt;" in script and "&gt;" in script
    with pytest.raises(wh_cf.CloudflareError):
        wh_cf.validate_worker_script('addEventListener("fetch", e => e.respondWith(new Response("hi")))')


# ---------- 5. sites/prices has ZERO fabricated prices or synthetic charts ----------


def test_sites_prices_has_no_fabricated_prices_or_synthetic_series():
    data_js = (ROOT / "sites/prices/assets/data.js").read_text(encoding="utf-8")
    for forbidden in ("103450", "96240.52", "3467.85", "function sample()", "function series("):
        assert forbidden not in data_js, f"Fabricated data still in data.js: {forbidden}"
    assert "usdtRate" in data_js

    worker_js = (ROOT / "sites/prices/_worker.js").read_text(encoding="utf-8")
    assert "status: 'unavailable'" in worker_js
    assert "parseChange" in worker_js

    main_html = (ROOT / "sites/main/index.html").read_text(encoding="utf-8")
    assert "نسخهٔ با سانسور یا بدون سانسور" not in main_html
    assert "تریلر رسمی" in main_html


# ---------- 6. Movies search merge & trailer bot-check fallback ----------


@pytest.mark.asyncio
async def test_movies_search_merges_online_instead_of_short_circuiting_on_local(monkeypatch):
    local_it = mv_s.TitleItem(slug="tt0001", imdb_id="tt0001", title_en="Dark Shadows", title_fa="", kind="فیلم", year="2012")
    online_it = mv_s.TitleItem(slug="tt5753856", imdb_id="tt5753856", title_en="Dark", title_fa="تاریک", kind="سریال", year="2017")
    monkeypatch.setattr(mv_s, "_local_search_matches", lambda q, limit=18: [local_it])

    async def _fake_imdb(q):
        return [online_it]

    async def _fake_tvm(q):
        return []

    monkeypatch.setattr(mv_s, "fetch_imdb_suggestions", _fake_imdb)
    monkeypatch.setattr(mv_s, "fetch_tvmaze_search", _fake_tvm)
    mv_s.clear_http_cache()
    hits = await mv_s.search_titles("Dark", limit=6)
    slugs = [h.slug for h in hits]
    assert "tt5753856" in slugs and "tt0001" in slugs


@pytest.mark.asyncio
async def test_movies_trailers_continues_past_youtube_bot_check(tmp_path: Path, monkeypatch):
    item = mv_s.TitleItem(slug="tt1234567", imdb_id="tt1234567", title_en="Test Movie", title_fa="", kind="فیلم", year="2024")
    c_yt = mv_tr.TrailerCandidate("https://www.youtube.com/watch?v=abcdefghijk", "Test Movie", "Cinemeta / IMDb")
    c_itunes = mv_tr.TrailerCandidate("https://audio-ssl.itunes.apple.com/trailer.mp4", "Test Movie", "Apple iTunes Official", direct_url=True)

    async def _fake_links(*a, **kw):
        return [c_yt, c_itunes]

    async def _fake_dl(cand, dest):
        if "youtube.com" in cand.url:
            raise RuntimeError("Sign in to confirm you're not a bot")
        p = dest / "source.mp4"
        p.write_bytes(b"video")
        return p

    async def _fake_mp4(src, out):
        out.write_bytes(b"mp4")
        return mv_tr.TrailerFile(out, "", 720, 60.0)

    monkeypatch.setattr(mv_tr, "resolve_trailer_links", _fake_links)
    monkeypatch.setattr(mv_tr, "_download", _fake_dl)
    monkeypatch.setattr(mv_tr, "_telegram_mp4", _fake_mp4)
    monkeypatch.setattr(mv_tr, "settings", replace(config.settings, ui_preview_mode=False))

    res = await mv_tr.fetch_trailer(item, tmp_path)
    assert res.provider == "Apple iTunes Official"


def test_movies_matches_trailer_accepts_s1_without_literal_season_1():
    item = mv_s.TitleItem(slug="tt5753856", imdb_id="tt5753856", title_en="Dark", title_fa="تاریک", kind="سریال", year="2017", seasons=(10, 8))
    assert mv_tr.matches_trailer(item, "Dark Official Trailer", season=1) is True
    assert mv_tr.matches_trailer(item, "Dark Season 2 Official Trailer", season=1) is False


# ---------- 7. Mini App rate limiting, version stripping & ClamAV >100MB skip ----------


@pytest.mark.asyncio
async def test_miniapp_tools_api_rate_limit_and_sanitized_engines(monkeypatch):
    tools_api._RATE_BUCKETS.clear()
    tools_api._CATALOG_CACHE = None
    monkeypatch.setattr(
        tools_api,
        "engine_inventory",
        lambda: {"ocr": {"tesseract_ready": True, "rapidocr_version": "1.2.3"}, "downloader": {"ready": True, "yt_dlp_version": "2026.01.01"}},
    )
    app = web.Application()
    tools_api.register_tools_routes(app)
    try:
        async with TestClient(TestServer(app)) as client:
            r = await client.get("/api/tools/catalog")
            assert r.status == 200
            body = await r.json()
            dumped = json.dumps(body["engines"])
            assert "1.2.3" not in dumped and "2026.01.01" not in dumped

            # Exhaust QR rate limit cleanly
            monkeypatch.setattr(tools_api.qr_service, "generate_qr", lambda text, tmp, filename="qr.png": (Path(tmp) / filename).write_bytes(b"PNG") and (Path(tmp) / filename))
            last_status = 0
            for _ in range(tools_api._RATE_MAX_QR + 1):
                resp = await client.post("/api/tools/qr", json={"text": "https://example.com"})
                last_status = resp.status
            assert last_status == 429
    finally:
        tools_api._CATALOG_CACHE = None
        tools_api._RATE_BUCKETS.clear()


@pytest.mark.asyncio
async def test_clam_skips_files_over_100mb_gracefully(tmp_path: Path, monkeypatch):
    big = tmp_path / "installer.exe"
    with big.open("wb") as fh:
        fh.seek(101 * 1024 * 1024)
        fh.write(b"\x00")
    monkeypatch.setattr(clam, "TOOLS", {"clamscan": "/usr/bin/clamscan"})

    async def _ready(_db_dir):
        return True

    monkeypatch.setattr(clam, "ensure_db", _ready)
    status, _ = await clam.scan_file(big, db_dir=tmp_path)
    assert status == "skipped"


# ---------- 8. limit_bypass group user_id, None message skip & 4096 cap ----------


@pytest.mark.asyncio
async def test_limit_bypass_skips_notice_when_sender_returns_none():
    answers = []

    class _Msg:
        chat = SimpleNamespace(id=-100123)
        from_user = SimpleNamespace(id=999, is_bot=True)

        async def answer(self, text, **kw):
            answers.append(text)
            return SimpleNamespace(delete=AsyncMock())

    async def _noop(idx, total):
        return None

    delivered, completed, _, _ = await lb.deliver_sequential_with_autodelete(
        _Msg(), [_noop], title="test", ttl_seconds=0.05, user_id=42
    )
    assert delivered == 0 and completed is True
    # Only the final completion card should appear — NO phantom countdown card!
    assert len(answers) == 1


# ---------- 9. Web optimizer safe minifiers & deduplicated snippet filenames ----------


def test_web_optimizer_minifiers_preserve_regex_url_inline_and_deduped_snippets(tmp_path: Path):
    js = 'const u = "https://example.com/a"; const re = /foo\\/bar\\//g; // comment\n'
    m_js = wo_s._minify_js(js)
    assert "https://example.com/a" in m_js and "/foo\\/bar\\//g" in m_js and "comment" not in m_js

    html_in = '<style media="screen">.a { width: calc(100% - 10px); content: "a: b"; }</style><p><a>Hi</a> <b>there</b></p>'
    m_html = wo_s._minify_html(html_in)
    assert 'media="screen"' in m_html and "calc(100% - 10px)" in m_html and "</a> <b>" in m_html

    f1 = tmp_path / "a.webp"
    f2 = tmp_path / "sub" / "a.webp"
    f2.parent.mkdir()
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")
    r1 = wo_s.WebOptResult(f1, 10, 5, 5, 50.0, "", new_dims=(100, 100), html_snippet=wo_s.build_responsive_img_snippet("a.webp", 100, 100))
    r2 = wo_s.WebOptResult(f2, 10, 5, 5, 50.0, "", new_dims=(100, 100), html_snippet=wo_s.build_responsive_img_snippet("a.webp", 100, 100))
    bundle = wo_s._pack_bundle_blocking([r1, r2], tmp_path / "bundle.zip")
    with zipfile.ZipFile(bundle) as zf:
        snips = zf.read("img_snippets.html").decode("utf-8")
    assert "/assets/a.webp" in snips and "/assets/a_2.webp" in snips


# ---------- 10. Crypto negative TTL & Support jargon check ----------


@pytest.mark.asyncio
async def test_crypto_market_negative_ttl():
    feed = cr_market.MarketFeed()
    calls = 0

    async def _fail_load():
        nonlocal calls
        calls += 1
        return {"coins": [], "source": ""}

    res1 = await feed.cached("crypto", _fail_load, ttl=90)
    assert res1["coins"] == [] and calls == 1
    # Simulate 7 seconds elapsed — negative TTL (6s) must have expired!
    old_ts, val = feed.cache["crypto"]
    feed.cache["crypto"] = (old_ts - 7.0, val)
    await feed.cached("crypto", _fail_load, ttl=90)
    assert calls == 2


def test_support_faq_has_no_dev_jargon():
    text = " ".join(f"{q} {a}" for q, a in sp_s.FAQ)
    assert "Limit Bypass" not in text and "DRM" not in text

"""Comprehensive tests for Chanteh v2 upgrades:
- orjson fast JSON runtime & /health engine reporting
- engines/ package (offline CTranslate2 INT8 en<->fa, local open-weight/Cocoon proxy, RapidOCR ONNX, registry)
- zero FutureWarning on PDF->DOCX conversion
- upgraded movie providers (ZarinFilm direct IMDb route + multi-mirror, Tehran DubShow & Soren studio-gated UpTVs fallback)
- expanded Persian RTL Mini App routes (/api/tools/catalog, /translate, /qr, /deploy-guide) with strict CSP intact
- Cloudflare Pages & Cloudflare Workers 24/7 Telegram Bot deployers + ephemeral token security
- clean reorganized src/ and web/ modular folder architecture
"""
from __future__ import annotations

import base64
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import warnings

import aiohttp
from aiohttp import web
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from PIL import Image, ImageDraw
import pytest

import main
from core import config
from database import db
from engines import ocr_rapid, registry, translation_ct2
from modules.converter import service as conv_s
from modules.movies import service as mv_s, trailers as mv_t
from modules.qrcode_tool import service as qr_s
from modules.translator import service as tr_s
from modules.website_host import cloudflare as cf, handler as wh_h


def test_reorganized_layout_and_orjson_active():
    assert main._ORJSON_ACTIVE is True
    assert (config.BASE_DIR / "src" / "core" / "config.py").is_file()
    assert (config.BASE_DIR / "src" / "engines" / "registry.py").is_file()
    assert (config.BASE_DIR / "src" / "modules" / "translator" / "service.py").is_file()
    assert (config.BASE_DIR / "src" / "miniapp" / "tools_api.py").is_file()
    assert (config.BASE_DIR / "src" / "utils" / "bot_ui.py").is_file()
    assert (config.BASE_DIR / "sites" / "main" / "index.html").is_file()
    assert (config.BASE_DIR / "sites" / "prices" / "index.html").is_file()
    assert (config.BASE_DIR / "sites" / "miniapp" / "index.html").is_file()
    assert not (config.BASE_DIR / "web").exists()
    assert config.EMOJI_FILE.is_file()


def test_engine_inventory_reports_real_runtimes_without_secrets():
    inv = registry.engine_inventory()
    assert inv["json"]["ready"] is True and inv["json"]["engine"] == "orjson"
    assert inv["translation"]["offline_ready"] is True
    assert set(inv["translation"]["offline_pairs"]) >= {"en_fa", "fa_en"}
    assert inv["ocr"]["rapidocr_ready"] is True
    assert inv["stt"]["ready"] is True
    assert inv["downloader"]["ready"] is True
    lines = registry.format_engine_summary_fa()
    assert len(lines) == 4 and any("CTranslate2" in ln for ln in lines)


def test_offline_ctranslate2_en_fa_and_fa_en_and_fallback(monkeypatch):
    en_out = translation_ct2.translate_offline("Hello world! Good morning.", "en", "fa")
    assert en_out and any("\u0600" <= ch <= "\u06FF" for ch in en_out)

    fa_out = translation_ct2.translate_offline("سلام دنیا! صبح بخیر.", "fa", "en")
    assert fa_out and any("a" <= ch.lower() <= "z" for ch in fa_out)

    # Verify modules.translator.service falls back to Tier 4 CTranslate2 when all online tiers fail
    import deep_translator

    class BrokenGoogle:
        def __init__(self, *a, **kw):
            pass

        def translate(self, _text):
            raise RuntimeError("network down")

    tr_s.clear_cache()
    monkeypatch.setattr(deep_translator, "GoogleTranslator", BrokenGoogle)
    monkeypatch.setattr(tr_s, "_gtx_translate_blocking", lambda *a, **kw: None)
    monkeypatch.setattr(tr_s, "_lingva_translate_blocking", lambda *a, **kw: None)
    out = tr_s._translate_text_blocking("Open source software is free.", "fa")
    assert out and any("\u0600" <= ch <= "\u06FF" for ch in out)
    assert tr_s.last_engine_used("Open source software is free.", "fa") == "CTranslate2 Offline"


@pytest.mark.asyncio
async def test_local_open_weight_ai_translate_client(monkeypatch):
    captured = {}

    async def chat_endpoint(request: web.Request):
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = await request.json()
        return web.json_response({
            "choices": [{"message": {"content": "سلام از مدل متن‌باز محلی"}}]
        })

    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat_endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        monkeypatch.setattr(
            translation_ct2,
            "settings",
            replace(
                config.settings,
                local_ai_translate_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                local_ai_translate_model="translategemma:4b",
                local_ai_translate_token="local-ephemeral-tok",
            ),
        )
        import asyncio

        res = await asyncio.to_thread(translation_ct2.translate_local_open_ai, "Hello local model", "fa")
        assert res == "سلام از مدل متن‌باز محلی"
        assert captured["auth"] == "Bearer local-ephemeral-tok"
        assert captured["body"]["model"] == "translategemma:4b"
    finally:
        await runner.cleanup()


def test_rapidocr_and_zero_fitz_futurewarning_on_pdf_to_word(tmp_path: Path):
    # 1. RapidOCR ONNX on a crisp synthetic PNG
    img_path = tmp_path / "ocr_sample.png"
    im = Image.new("RGB", (460, 120), "white")
    ImageDraw.Draw(im).text((24, 42), "Chanteh 2026 RapidOCR", fill="black")
    im.save(img_path)
    text, conf = ocr_rapid.extract_text(img_path, min_score=0.4)
    assert "Chanteh" in text and conf > 0.5

    # 2. PDF -> DOCX produces zero fitz FutureWarning
    import pymupdf

    pdf_path = tmp_path / "doc.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "Chanteh clean pymupdf test")
        doc.save(str(pdf_path))

    out_docx = tmp_path / "doc.docx"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        conv_s._pdf_to_word(pdf_path, out_docx)
    fitz_warns = [w for w in caught if issubclass(w.category, FutureWarning) and "fitz" in str(w.message).lower()]
    assert out_docx.is_file() and out_docx.stat().st_size > 0
    assert fitz_warns == []


@pytest.mark.asyncio
async def test_download_providers_completely_removed_and_trailers_hub_active(monkeypatch):
    movies_dir = config.BASE_DIR / "src" / "modules" / "movies"
    assert not (movies_dir / "providers").exists()
    assert not (movies_dir / "ranking.py").exists()
    forbidden = (
        "zarinfilm", "zarfilm", "zardfilm", "digimoviez", "aniplus", "animateart",
        "uptvs", "doostihaa", "film2movie", "film2media", "filmomy", "hexdownload",
        "hexdl", "film2serial", "filimo", "filmnet", "sheida", "sheyda", "sorenvhs",
        "tehrandubshow", "delfanmovie",
    )
    for py_file in movies_dir.glob("*.py"):
        low = py_file.read_text(encoding="utf-8").lower()
        assert not any(tok in low for tok in forbidden), f"Unexpected portal ref in {py_file.name}"

    movie = mv_s.TitleItem("tt_1375666", "Inception", "تلقین", year="2010", kind="فیلم", imdb_id="tt1375666")
    anime = mv_s.TitleItem("mal_52991", "Frieren", "فریرن", year="2023", kind="انیمه", genres="انیمه")

    async def fake_json(url, **_kw):
        if "cinemeta" in url:
            return {"meta": {"trailers": [{"source": "YoHD9XEInc0"}]}}
        if "itunes.apple.com" in url:
            return {"results": [{"trackName": "Inception", "releaseDate": "2010-07-16", "previewUrl": "https://video-ssl.itunes.apple.com/in.m4v"}]}
        if "api.jikan.moe" in url:
            return {"data": {"mal_id": 52991, "title": "Frieren", "year": 2023, "trailer": {"youtube_id": "Iwr1aLEDpe4"}}}
        return None

    monkeypatch.setattr(mv_s, "_fetch_json", fake_json)
    monkeypatch.setattr(mv_s, "_fetch_html", AsyncMock(return_value=""))
    movie_cands = await mv_t.resolve_trailer_links(movie)
    assert any(c.provider == "Cinemeta / IMDb" for c in movie_cands)
    assert any(c.provider == "Apple iTunes Official" and c.direct_url for c in movie_cands)

    anime_cands = await mv_t.resolve_trailer_links(anime)
    assert any(c.provider == "Jikan / MyAnimeList" for c in anime_cands)


@pytest.mark.asyncio
async def test_expanded_miniapp_tools_api_and_strict_csp(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "miniapp_v2.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    runner, port = await main.start_health_server(0, "127.0.0.1")
    base = f"http://127.0.0.1:{port}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/health") as r:
                health = await r.json()
                assert r.status == 200 and health["orjson"] is True
                assert "en_fa" in health["engines"]["translate_offline_pairs"]

            async with session.get(f"{base}/miniapp") as r:
                html_txt = await r.text()
                policy = r.headers["Content-Security-Policy"]
                assert r.status == 200 and 'pane-tools' in html_txt and 'pane-deploy' in html_txt
                assert "unsafe-inline" not in policy and "unsafe-eval" not in policy

            async with session.get(f"{base}/miniapp/assets/tools/index.js") as r:
                assert r.status == 200
            async with session.get(f"{base}/miniapp/assets/tools/tools.css") as r:
                assert r.status == 200

            async with session.get(f"{base}/api/tools/catalog") as r:
                cat = await r.json()
                assert r.status == 200 and cat["ok"] is True
                total_tools = sum(len(g["items"]) for g in cat["categories"])
                assert total_tools == 20 and cat["engines"]["json"]["ready"] is True

            async with session.post(
                f"{base}/api/tools/translate",
                json={"text": "Hello world!", "target": "fa", "offline_only": True},
            ) as r:
                tr_data = await r.json()
                assert r.status == 200 and tr_data["ok"] is True
                assert tr_data["engine"] == "مترجم آفلاین"
                assert any("\u0600" <= ch <= "\u06FF" for ch in tr_data["translated"])

            async with session.post(f"{base}/api/tools/qr", json={"text": "https://chanteh.pages.dev"}) as r:
                qr_data = await r.json()
                assert r.status == 200 and qr_data["data_url"].startswith("data:image/png;base64,")
                png_bytes = base64.b64decode(qr_data["data_url"].split(",", 1)[1])
                qr_file = tmp_path / "miniapp_qr.png"
                qr_file.write_bytes(png_bytes)
                assert qr_s.decode_qr(qr_file) == ["https://chanteh.pages.dev"]

            async with session.get(f"{base}/api/tools/deploy-guide") as r:
                guide = await r.json()
                assert r.status == 200 and guide["ok"] is True
                by_id = {p["id"]: p for p in guide["platforms"]}
                assert by_id["cloudflare_workers"]["supports_bots"] is True
                assert by_id["github_pages"]["supports_bots"] is False
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_cloudflare_pages_and_worker_bot_deployers_and_token_hygiene(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "cf_deploy.db")
    monkeypatch.setattr(db, "_force_local", True)
    monkeypatch.setattr(cf, "settings", replace(config.settings, proxy_url=""))
    await db.init_db()

    acct_id = "a" * 32
    cf_token = "cf_secret_ephemeral_token_1234567890"
    bot_token = "123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPPqq"
    assert cf_token not in repr(cf.CloudflareConfig(token=cf_token, account_id=acct_id))

    upload_jwt = "cf_upload_jwt_ephemeral_token"
    events: dict = {
        "pages_created": False,
        "pages_upload_token": False,
        "pages_assets_uploaded": [],
        "pages_hashes_upserted": [],
        "worker_meta": None,
        "subdomain_enabled": False,
        "webhook": None,
    }

    async def cf_api(request: web.Request):
        p = request.path
        if p in ("/pages/assets/upload", "/pages/assets/upsert-hashes"):
            assert request.headers.get("Authorization") == f"Bearer {upload_jwt}"
            if p == "/pages/assets/upload" and request.method == "POST":
                payload = await request.json()
                assert isinstance(payload, list) and payload and payload[0]["base64"] is True
                assert payload[0]["metadata"]["contentType"] == "text/html"
                events["pages_assets_uploaded"] = payload
                return web.json_response({"success": True, "result": {}})
            if p == "/pages/assets/upsert-hashes" and request.method == "POST":
                payload = await request.json()
                events["pages_hashes_upserted"] = payload.get("hashes") or []
                return web.json_response({"success": True, "result": {}})
        assert request.headers.get("Authorization") == f"Bearer {cf_token}"
        if p == f"/accounts/{acct_id}/pages/projects/demo-site" and request.method == "GET":
            return web.json_response({"success": False, "errors": [{"message": "not found"}]}, status=404)
        if p == f"/accounts/{acct_id}/pages/projects" and request.method == "POST":
            events["pages_created"] = True
            return web.json_response({"success": True, "result": {"name": "demo-site"}}, status=201)
        if p == f"/accounts/{acct_id}/pages/projects/demo-site/upload-token" and request.method == "GET":
            events["pages_upload_token"] = True
            return web.json_response({"success": True, "result": {"jwt": upload_jwt}})
        if p == f"/accounts/{acct_id}/pages/projects/demo-site/deployments" and request.method == "POST":
            reader = await request.multipart()
            fields = {}
            while (part := await reader.next()) is not None:
                fields[part.name] = await part.read()
            manifest = json.loads(fields["manifest"].decode())
            assert "/index.html" in manifest
            return web.json_response({
                "success": True,
                "result": {"id": "dep123", "url": "https://demo-site.pages.dev"},
            })
        if p == f"/accounts/{acct_id}/workers/subdomain" and request.method == "GET":
            return web.json_response({"success": True, "result": {"subdomain": "myteam"}})
        if p == f"/accounts/{acct_id}/workers/scripts/my-tg-bot" and request.method == "PUT":
            reader = await request.multipart()
            while (part := await reader.next()) is not None:
                if part.name == "metadata":
                    events["worker_meta"] = json.loads((await part.read()).decode())
                elif part.name == "worker.mjs":
                    script = (await part.read()).decode()
                    assert bot_token not in script  # secret must NEVER be hardcoded in script
            return web.json_response({"success": True, "result": {"id": "my-tg-bot"}})
        if p == f"/accounts/{acct_id}/workers/scripts/my-tg-bot/subdomain" and request.method == "POST":
            events["subdomain_enabled"] = True
            return web.json_response({"success": True, "result": {"enabled": True}})
        raise AssertionError((request.method, p))

    async def tg_api(request: web.Request):
        assert request.path == f"/bot{bot_token}/setWebhook"
        events["webhook"] = await request.json()
        return web.json_response({"ok": True, "result": True})

    app = web.Application()
    app.router.add_route("*", "/bot{rest:.*}", tg_api)
    app.router.add_route("*", "/{rest:.*}", cf_api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    origin = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    try:
        cfg = cf.CloudflareConfig(token=cf_token, account_id=acct_id)

        # 1. Cloudflare Pages static bundle deploy
        pages = cf.CloudflarePagesDeployer(cfg)
        pages.api_origin = origin
        p_res = await pages.publish(77, {"index.html": b"<h1>Hi</h1>"}, project_name="demo-site", title="Demo")
        assert events["pages_created"] is True
        assert events["pages_upload_token"] is True
        assert len(events["pages_assets_uploaded"]) == 1
        assert events["pages_hashes_upserted"] == [events["pages_assets_uploaded"][0]["key"]]
        assert p_res.live_url == "https://demo-site.pages.dev"

        # 2. Cloudflare Workers 24/7 Telegram Bot deploy + automatic webhook setup
        worker = cf.CloudflareWorkerBotDeployer(cfg)
        worker.api_origin = origin
        worker.telegram_api_origin = origin
        w_res = await worker.deploy_bot(
            77,
            "my-tg-bot",
            cf.BOT_TEMPLATES["welcome"]["script"],
            bot_token,
            bot_title="ربات تست",
            template_id="welcome",
        )
        assert w_res.worker_url == "https://my-tg-bot.myteam.workers.dev"
        assert w_res.webhook_set is True and events["subdomain_enabled"] is True
        bindings = {b["name"]: b for b in events["worker_meta"]["bindings"]}
        assert bindings["BOT_TOKEN"]["type"] == "secret_text"
        assert bindings["WEBHOOK_SECRET"]["type"] == "secret_text"
        assert events["webhook"]["url"] == "https://my-tg-bot.myteam.workers.dev/webhook"
        assert events["webhook"]["secret_token"] == bindings["WEBHOOK_SECRET"]["text"]

        # 3. Verify SQLite stored ONLY non-secret metadata — zero tokens persisted!
        rows = await db.hosted_site_list(77)
        dumped = json.dumps(rows, ensure_ascii=False)
        assert len(rows) == 2
        assert cf_token not in dumped and bot_token not in dumped

        # 4. Verify handler deletes user's token message and wipes ephemeral FSM data
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=77, user_id=77))
        await state.set_state(wh_h.HostingSG.cf_worker_creds)
        await state.update_data(cf_template="welcome")
        msg = SimpleNamespace(
            text=f"{acct_id}\n{cf_token}\n{bot_token}\nmy-tg-bot\nربات من",
            from_user=SimpleNamespace(id=77),
            answer=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())),
            delete=AsyncMock(),
        )
        orig_cls = cf.CloudflareWorkerBotDeployer

        def patched_deployer(c):
            inst = orig_cls(c)
            inst.api_origin = origin
            inst.telegram_api_origin = origin
            return inst

        monkeypatch.setattr(cf, "CloudflareWorkerBotDeployer", patched_deployer)
        await wh_h.receive_cf_worker_creds(msg, state)
        msg.delete.assert_awaited_once()
        fsm_data = await state.get_data()
        assert not fsm_data.get("cf_api_token") and not fsm_data.get("cf_account_id")
    finally:
        await runner.cleanup()

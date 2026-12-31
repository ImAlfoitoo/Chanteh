"""Comprehensive tests for Chanteh V3 upgrades:
1. Link Maker (single item, multi-item bundle, SQLite zero-disk delivery, disable/re-enable, permanent delete, ownership guard, QR export)
2. Voice-to-Text + Voice-to-Audio (MP3/M4A/WAV/FLAC conversion, timestamped export, contextual translate/link buttons, pre-action cancel)
3. Converter & Archiver PDF Merge + PDF Compress (real multi-PDF merge, real multi-stage PDF compression, Archiver dedicated PDF Compress)
4. Smart Content-Aware QR Code Reader (plain text, website URL + title preview, direct video URL & platform video URL auto-fetch + fallback)
5. Downloader Platform-Specific Options, Direct Link Auto-Detect & Music Finder Bridge
6. All 3 UX Helpers (Quick Repeat, Pre-Action Summary & Cancel, Contextual Related Tool Suggestions) + UI/UX Inspector checks across all 11 tools
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from core import handlers as core_h, keyboards
from core.config import BOT_SIGNATURE, tool
from database import db
from modules.archiver import handler as arch_h, service as arch_s
from modules.converter import handler as conv_h, service as conv_s
from modules.downloader import handler as dl_h, service as dl_s
from modules.image_quality import handler as iq_h, service as iq_s
from modules.link_maker import handler as lm_h, service as lm_s
from modules.music_finder import handler as mf_h, service as mf_s
from modules.qrcode_tool import handler as qr_h, service as qr_s
from modules.translator import handler as tr_h
from modules.video_quality import handler as vq_h, service as vq_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from utils import bot_ui


class SimState:
    def __init__(self, state=None, data=None):
        self._state = state.state if hasattr(state, "state") else state
        self.data = dict(data or {})

    async def get_state(self):
        return self._state

    async def set_state(self, s):
        self._state = s.state if hasattr(s, "state") else s

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kw):
        self.data.update(kw)

    async def clear(self):
        self._state = None
        self.data.clear()


def sim_msg(text="", uid=501, doc_name=None):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    doc = SimpleNamespace(file_id="FID_DOC", file_name=doc_name, file_size=512, file_unique_id=f"D{uid}") if doc_name else None
    return SimpleNamespace(
        text=text,
        caption=None,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(download=AsyncMock(), send_chat_action=AsyncMock()),
        document=doc,
        photo=None,
        video=None,
        audio=None,
        voice=None,
        animation=None,
        video_note=None,
        sticker=None,
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="FID_PHO")])),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="FID_VID"))),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="FID_AUD"))),
        answer_voice=AsyncMock(return_value=SimpleNamespace(voice=SimpleNamespace(file_id="FID_VOI"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="FID_DOC"))),
        answer_animation=AsyncMock(return_value=SimpleNamespace(animation=SimpleNamespace(file_id="FID_ANI"))),
        answer_video_note=AsyncMock(return_value=SimpleNamespace(video_note=SimpleNamespace(file_id="FID_VN"))),
        answer_sticker=AsyncMock(return_value=SimpleNamespace(sticker=SimpleNamespace(file_id="FID_STK"))),
    )


def _ffmpeg(*args: str) -> None:
    subprocess.run([tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


def _make_sample_pdf(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (900, 900)) -> Path:
    im = Image.new("RGB", size, color)
    d = ImageDraw.Draw(im)
    d.rectangle((40, 40, size[0] - 40, size[1] - 40), outline=(255, 255, 255), width=8)
    im.save(path, "PDF", resolution=150)
    return path


# ---------------------------------------------------------------------------
# 1. Link Maker: Single, Bundle, Deep-Link Delivery, Disable/Delete & Ownership
# ---------------------------------------------------------------------------


async def test_link_maker_single_bundle_delivery_and_creator_controls(tmp_path: Path):
    db.set_path(tmp_path / "lm.db")
    await db.init_db()

    # Open Link Maker -> verify structured guide
    st = SimState()
    m_open = sim_msg(lm_h.LABEL, uid=10)
    await lm_h.open_tool(m_open, st)
    txt = m_open.answer.await_args_list[0].args[0]
    assert "کاربرد" in txt and "الان چه بفرستید" in txt and "خروجی" in txt and "محدودیت" in txt

    # Persona 1: Single-item video link
    await lm_h.pick_single(sim_msg(lm_h.BTN_SINGLE, uid=10), st)
    m_vid = sim_msg(uid=10)
    m_vid.video = SimpleNamespace(file_id="TG_VID_999", file_name="demo.mp4")
    m_vid.caption = "ویدیوی آموزشی"
    await lm_h.receive_single_item(m_vid, st)
    card = m_vid.answer.await_args.args[0]
    assert "https://t.me/ChantehTools_bot?start=lm_" in card
    token1 = card.split("?start=")[1].split("<")[0].strip()

    # Anyone opens /start lm_<token1> -> receives video via file_id (zero disk)
    m_visitor = sim_msg(f"/start {token1}", uid=99)
    await core_h.cmd_start(m_visitor, SimState())
    assert m_visitor.answer_video.await_count == 1
    assert m_visitor.answer_video.await_args.args[0] == "TG_VID_999"
    assert (await db.link_get(token1))["views"] == 1

    # Persona 2: Multi-item bundle (text + photo + doc)
    await lm_h.pick_bundle(sim_msg(lm_h.BTN_BUNDLE, uid=10), st)
    await lm_h.receive_bundle_item(sim_msg("توضیح بسته", uid=10), st)
    m_ph = sim_msg(uid=10)
    m_ph.photo = [SimpleNamespace(file_id="TG_PHO_1")]
    await lm_h.receive_bundle_item(m_ph, st)
    await lm_h.receive_bundle_item(sim_msg(uid=10, doc_name="notes.pdf"), st)
    m_done = sim_msg(lm_h.BTN_DONE_BUNDLE, uid=10)
    await lm_h.finish_bundle(m_done, st)
    token2 = m_done.answer.await_args.args[0].split("?start=")[1].split("<")[0].strip()

    m_v2 = sim_msg(f"/start {token2}", uid=88)
    await core_h.cmd_start(m_v2, SimState())
    assert m_v2.answer_photo.await_count == 1 and m_v2.answer_document.await_count == 1

    # Persona 5: Non-owner cannot disable or delete creator's link
    bad_call = SimpleNamespace(
        data=f"lm:del:{token1}",
        from_user=SimpleNamespace(id=999),
        message=sim_msg(uid=999),
        answer=AsyncMock(),
    )
    await lm_h.cb_delete_link(bad_call)
    assert await db.link_get(token1) is not None

    # Persona 3: Creator disables link -> visitor sees polite disabled message, ZERO leak
    tog_call = SimpleNamespace(
        data=f"lm:tog:{token1}",
        from_user=SimpleNamespace(id=10),
        message=sim_msg("لینک اشتراکی شما", uid=10),
        answer=AsyncMock(),
    )
    await lm_h.cb_toggle_link(tog_call)
    m_blocked = sim_msg(f"/start {token1}", uid=77)
    await core_h.cmd_start(m_blocked, SimState())
    assert m_blocked.answer_video.await_count == 0
    assert "غیرفعال" in m_blocked.answer.await_args.args[0]

    # Persona 4: Creator permanently deletes link -> visitor sees deleted message
    del_call = SimpleNamespace(
        data=f"lm:del:{token1}",
        from_user=SimpleNamespace(id=10),
        message=sim_msg("لینک اشتراکی شما", uid=10),
        answer=AsyncMock(),
    )
    await lm_h.cb_delete_link(del_call)
    assert await db.link_get(token1) is None
    m_gone = sim_msg(f"/start {token1}", uid=77)
    await core_h.cmd_start(m_gone, SimState())
    assert "حذف" in m_gone.answer.await_args.args[0]


# ---------------------------------------------------------------------------
# 2. Voice-to-Text + Voice-to-Audio + Timestamps + Pre-Action Cancel
# ---------------------------------------------------------------------------


async def test_voice_to_audio_and_timestamps_and_cancel(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "vt.db")
    await db.init_db()

    # Real voice (OGG/Opus) -> MP3 & M4A playable audio files
    ogg_src = tmp_path / "note.ogg"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "libopus", str(ogg_src))
    mp3_out, dur_mp3 = await vt_s.convert_voice_to_audio(ogg_src, tmp_path / "a1", "mp3")
    m4a_out, dur_m4a = await vt_s.convert_voice_to_audio(ogg_src, tmp_path / "a2", "m4a")
    assert mp3_out.suffix == ".mp3" and mp3_out.stat().st_size > 1000 and dur_mp3 > 0
    assert m4a_out.suffix == ".m4a" and m4a_out.stat().st_size > 1000 and dur_m4a > 0

    # Timestamped segment formatting
    segs = [SimpleNamespace(start=0.0, end=2.4, text="سلام چنته"), SimpleNamespace(start=3.1, end=5.8, text="حالت چطوره")]
    ts = vt_s.format_timestamped_segments(segs, persian=True)
    assert "[00:00 - 00:02]" in ts and "[00:03 - 00:06]" in ts

    # Handler flow for Voice-to-Audio + Quick Repeat clean label (no 'audio:' prefix leak!)
    st = SimState()
    await vt_h.open_tool(sim_msg(vt_h.LABEL, uid=20), st)
    await vt_h.pick_voice_to_audio(sim_msg(vt_h.MODE_VOICE_AUDIO, uid=20), st)
    assert await st.get_state() == vt_h.VoiceSG.audio_fmt.state
    await vt_h.choose_audio_fmt(sim_msg(vt_s.AFMT_MP3, uid=20), st)
    assert await st.get_state() == vt_h.VoiceSG.audio_media.state

    # Re-opening shows clean nav-only Reply keyboard + Inline language controls (NO removed Quick Repeat button)
    m_re = sim_msg(vt_h.LABEL, uid=20)
    await vt_h.open_tool(m_re, st)
    reply_call = m_re.answer.await_args_list[0]
    inline_call = m_re.answer.await_args_list[-1]
    kb_texts = [b.text for row in reply_call.kwargs["reply_markup"].keyboard for b in row]
    inl_texts = [b.text for row in inline_call.kwargs["reply_markup"].inline_keyboard for b in row]
    assert all("انجام دوباره" not in t for t in kb_texts + inl_texts)

    # Pre-Action Cancel on heavy voice file cleans workdir immediately
    big_dir = tmp_path / "heavy_wd"
    big_dir.mkdir()
    big_f = big_dir / "big.ogg"
    big_f.write_bytes(b"0" * 16)
    tok = bot_ui.register_pending_job(20, {"src": str(big_f), "workdir": str(big_dir), "language": "fa"})
    cancel_call = SimpleNamespace(
        data=f"vtpj:no:{tok}",
        from_user=SimpleNamespace(id=20),
        message=sim_msg(uid=20),
        answer=AsyncMock(),
    )
    await vt_h.handle_voice_pending(cancel_call, st)
    assert not big_dir.exists()


# ---------------------------------------------------------------------------
# 3. Converter & Archiver: PDF Merge + PDF Compress
# ---------------------------------------------------------------------------


async def test_pdf_merge_and_compress_in_converter_and_archiver(tmp_path: Path):
    p1 = _make_sample_pdf(tmp_path / "a.pdf", (20, 90, 180))
    p2 = _make_sample_pdf(tmp_path / "b.pdf", (200, 120, 40))

    # Merge 2 PDFs -> 2 pages in exact order
    merged = await conv_s.merge_pdfs([p1, p2], tmp_path / "merged.pdf")
    assert merged.exists() and conv_s.pdf_page_count(merged) == 2

    # Compress PDF (via Converter & via Archiver dedicated pdf_compress)
    comp_out, orig_sz, new_sz = await conv_s.compress_pdf(merged, tmp_path / "comp.pdf")
    assert comp_out.exists() and new_sz <= orig_sz and conv_s.pdf_page_count(comp_out) == 2

    arch_out = await arch_s.compress(merged, tmp_path / "arch_comp")
    assert arch_out.exists() and arch_out.suffix == ".pdf" and arch_out.stat().st_size <= orig_sz
    assert not hasattr(arch_h, "A_PDF_COMPRESS")
    assert arch_h.A_COMPRESS in arch_h.ACTIONS


# ---------------------------------------------------------------------------
# 4. Smart Content-Aware QR Code Reader (Text / Web URL / Video URL)
# ---------------------------------------------------------------------------


async def test_smart_qr_reader_classification_and_video_auto_fetch(tmp_path: Path, monkeypatch):
    assert qr_s.classify_qr_payload("سلام دنیا")[0] == "plain_text"
    assert qr_s.classify_qr_payload("https://example.org/docs")[0] == "web_url"
    kind_dir, meta_dir = qr_s.classify_qr_payload("https://cdn.example.org/demo.mp4")
    assert kind_dir == "video_url" and meta_dir["mode"] == "direct"
    kind_yt, meta_yt = qr_s.classify_qr_payload("https://youtu.be/dQw4w9WgXcQ")
    assert kind_yt == "video_url" and meta_yt["platform"] == "youtube"

    # Website URL QR -> neat clickable link + page title preview + open button
    web_qr = qr_s.generate_qr("https://example.org", tmp_path, filename="web.png")
    monkeypatch.setattr(qr_h, "save_incoming", AsyncMock(return_value=web_qr))
    monkeypatch.setattr(qr_s, "fetch_page_title", AsyncMock(return_value="Example Website"))
    m_web = sim_msg(uid=30)
    m_web.photo = [SimpleNamespace(file_id="P", file_unique_id="P", file_size=200)]
    await qr_h.read_qr(m_web, SimState(qr_h.QRSG.wait_image))
    web_txt = m_web.answer.await_args.args[0]
    assert "Example Website" in web_txt and "https://example.org" in web_txt

    # Platform Video URL QR -> auto-fetches & sends video cleanly
    vid_qr = qr_s.generate_qr("https://youtu.be/dQw4w9WgXcQ", tmp_path, filename="vid.png")
    fake_mp4 = tmp_path / "fetched.mp4"
    fake_mp4.write_bytes(b"MP4BYTES")
    monkeypatch.setattr(qr_h, "save_incoming", AsyncMock(return_value=vid_qr))
    monkeypatch.setattr(dl_s, "download", AsyncMock(return_value=[fake_mp4]))
    m_vid = sim_msg(uid=30)
    m_vid.photo = [SimpleNamespace(file_id="P2", file_unique_id="P2", file_size=200)]
    await qr_h.read_qr(m_vid, SimState(qr_h.QRSG.wait_image))
    assert m_vid.answer_video.await_count == 1


# ---------------------------------------------------------------------------
# 5. Downloader Platform-Specific Options, Direct Link & Music Finder Bridge
# ---------------------------------------------------------------------------


async def test_downloader_direct_link_and_music_finder_bridge(tmp_path: Path, monkeypatch):
    from modules.downloader import resolver

    db.set_path(tmp_path / "dl.db")
    await db.init_db()

    # Pasting an Instagram Reel directly shows custom Instagram inline actions!
    monkeypatch.setattr(
        resolver,
        "analyze",
        AsyncMock(return_value=resolver.LinkInfo("https://www.instagram.com/reel/ABC123/", "instagram", "video")),
    )
    st = SimState(dl_h.DownloaderSG.link)
    m_paste = sim_msg("https://www.instagram.com/reel/ABC123/", uid=40)
    await dl_h.handle_link(m_paste, st)
    ikb = m_paste.answer.await_args_list[-1].kwargs["reply_markup"]
    btn_labels = [b.text for row in ikb.inline_keyboard for b in row]
    assert any("دانلود ویدیو" in t for t in btn_labels) and any("موزیک" in t for t in btn_labels)
    tok = ikb.inline_keyboard[0][0].callback_data.split(":")[2]

    # Choosing 'find_music' executes the Music Finder bridge immediately!
    fake_mp3 = tmp_path / "reel.mp3"
    fake_mp3.write_bytes(b"MP3")
    monkeypatch.setattr(dl_s, "download", AsyncMock(return_value=[fake_mp3]))
    monkeypatch.setattr(mf_s, "recognize", AsyncMock(return_value={"title": "Starboy", "artist": "The Weeknd"}))
    monkeypatch.setattr(mf_s, "enrich_links", AsyncMock(return_value={
        "title": "Starboy",
        "artist": "The Weeknd",
        "links": {"soundcloud": "https://soundcloud.com/theweeknd/starboy"},
    }))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))

    m_fm = sim_msg(uid=40)
    call_fm = SimpleNamespace(data=f"dl:g:{tok}:find_music", from_user=SimpleNamespace(id=40), message=m_fm, answer=AsyncMock())
    await dl_h.cb_go(call_fm, st)
    all_replies = "\n".join(call.args[0] for call in m_fm.answer.await_args_list if call.args)
    assert "Starboy" in all_replies and "SoundCloud" in all_replies


# ---------------------------------------------------------------------------
# 6. Contextual Bridge (1-tap Link Maker from Delivered Output) & UI/UX Guard
# ---------------------------------------------------------------------------


async def test_contextual_mklink_bridge_and_all_11_tools_guides(tmp_path: Path):
    db.set_path(tmp_path / "ctx.db")
    await db.init_db()

    # Contextual 'ctx:mklink:<tok>' turns delivered file_id into live shareable link in 1 tap!
    tok = bot_ui.register_ctx_payload(55, {"item_type": "document", "file_id": "TG_DOC_77", "file_name": "report.pdf"})
    call = SimpleNamespace(
        data=f"ctx:mklink:{tok}",
        from_user=SimpleNamespace(id=55),
        message=sim_msg(uid=55),
        answer=AsyncMock(),
    )
    await core_h.cb_ctx_make_link(call)
    card_txt = call.message.answer.await_args.args[0]
    assert "https://t.me/ChantehTools_bot?start=lm_" in card_txt and "report.pdf" in card_txt

    # Every single tool under «ابزارها» (10 tools) + all sub-tools & main-menu Crypto show structured Persian guides
    import importlib

    assert len(keyboards.TOOL_LABELS) == 10
    all_mods = list(keyboards.TOOL_LABELS) + list(keyboards.EXTRA_MODULE_ROUTERS)
    for tool_key in all_mods:
        mod = importlib.import_module(f"modules.{tool_key}.handler")
        m = sim_msg(getattr(mod, "LABEL", tool_key), uid=60)
        await mod.open_tool(m, SimState())
        combined = "\n".join(c.args[0] for c in m.answer.await_args_list if c.args)
        assert "کاربرد" in combined and "الان چه بفرستید" in combined and "خروجی" in combined and "محدودیت" in combined, tool_key


# ---------------------------------------------------------------------------
# 8. Unified Quality Hub (Photo + Video + Audio Enhancement) & Main-Menu Crypto
# ---------------------------------------------------------------------------


async def test_unified_quality_hub_and_real_audio_enhancement(tmp_path: Path, monkeypatch):
    from modules.audio_quality import handler as aq_h, service as aq_s
    from modules.quality import handler as q_h, service as q_s

    db.set_path(tmp_path / "aq.db")
    await db.init_db()

    # 1. Unified Quality Hub routes cleanly to Photo, Video, and Audio + 1-step-back returns to Hub!
    st = SimState()
    await q_h.open_tool(sim_msg(q_h.LABEL, uid=90), st)
    assert await st.get_state() == q_h.QualitySG.hub.state

    await q_h.choose_photo(sim_msg(q_s.BTN_PHOTO, uid=90), st)
    assert await st.get_state() == iq_h.ImageQualitySG.waiting_image.state
    await core_h.prev_menu(sim_msg(keyboards.BTN_PREV, uid=90), st)
    assert await st.get_state() == q_h.QualitySG.hub.state

    await q_h.choose_video(sim_msg(q_s.BTN_VIDEO, uid=90), st)
    assert await st.get_state() == vq_h.VideoQualitySG.waiting_video.state
    await core_h.prev_menu(sim_msg(keyboards.BTN_PREV, uid=90), st)
    assert await st.get_state() == q_h.QualitySG.hub.state

    await q_h.choose_audio(sim_msg(q_s.BTN_AUDIO, uid=90), st)
    assert await st.get_state() == aq_h.AudioQualitySG.waiting_audio.state
    await core_h.prev_menu(sim_msg(keyboards.BTN_PREV, uid=90), st)
    assert await st.get_state() == q_h.QualitySG.hub.state

    # 2. Real FFmpeg Audio Enhancement across all 4 DSP presets (studio, denoise, loud, music)
    noisy = tmp_path / "voice_low.wav"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-af", "volume=-18dB", str(noisy))
    for preset in ("studio", "denoise", "loud", "music"):
        out_mp3, summary = await aq_s.enhance_audio(noisy, tmp_path / f"aq_{preset}", preset)
        assert out_mp3.exists() and out_mp3.suffix == ".mp3" and out_mp3.stat().st_size > 2000
        assert summary.duration > 1.5 and summary.preset == preset

    # 3. Full Audio Quality Telegram handler flow + Back cleans workdir
    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / "voice.wav"
        dst.write_bytes(noisy.read_bytes())
        return dst

    monkeypatch.setattr(aq_h, "save_incoming", fake_save)
    await q_h.choose_audio(sim_msg(q_s.BTN_AUDIO, uid=90), st)
    m_aud = sim_msg(uid=90)
    m_aud.voice = SimpleNamespace(file_id="V_HQ", file_unique_id="VHQ", file_size=5000)
    await aq_h.receive_audio(m_aud, st)
    assert await st.get_state() == aq_h.AudioQualitySG.choose_quality.state
    wd = Path(st.data["workdir"])
    assert wd.exists()

    m_pick = sim_msg(aq_s.Q_STUDIO, uid=90)
    await aq_h.apply_quality(m_pick, st)
    assert m_pick.answer_audio.await_count == 1
    assert BOT_SIGNATURE in m_pick.answer_audio.await_args.kwargs["caption"]

    # Step back from choose_quality -> waiting_audio (cleans workdir) -> hub
    await core_h.prev_menu(sim_msg(keyboards.BTN_PREV, uid=90), st)
    assert await st.get_state() == aq_h.AudioQualitySG.waiting_audio.state and not wd.exists()
    await core_h.prev_menu(sim_msg(keyboards.BTN_PREV, uid=90), st)
    assert await st.get_state() == q_h.QualitySG.hub.state


async def test_main_menu_crypto_prices_fallback_cache_and_navigation(monkeypatch):
    from modules.crypto import handler as cr_h, service as cr_s

    cr_s.clear_cache()

    # 4-button Main Menu (balanced 2x2 grid; Crypto on main menu, NOT inside TOOL_LABELS)
    mm = keyboards.main_menu().keyboard
    assert [b.text for b in mm[0]] == [keyboards.BTN_TOOLS, keyboards.BTN_CRYPTO]
    assert [b.text for b in mm[1]] == [keyboards.BTN_SUPPORT, keyboards.BTN_MOVIES]
    assert len(mm) == 2
    assert keyboards.BTN_CRYPTO not in keyboards.TOOL_LABELS.values()

    # 34 curated coins: Page 1 = Overview/Metals/Gainers + 10 coins, Page 2 = 14 coins (NO Overview/Metals/Gainers), Page 3 = 10 coins
    assert len(cr_s.COINS) == 34
    p0_texts = [b.text for row in cr_h._prices_inline_kb(0).inline_keyboard for b in row]
    p1_texts = [b.text for row in cr_h._prices_inline_kb(1).inline_keyboard for b in row]
    p2_texts = [b.text for row in cr_h._prices_inline_kb(2).inline_keyboard for b in row]
    assert cr_h.PAGE_NEXT in p0_texts and cr_s.SYMBOL_TO_BUTTON["BTC"] in p0_texts
    assert cr_h.PAGE_PREV in p1_texts and cr_h.PAGE_NEXT in p1_texts
    for extra_sym in ("AAVE", "INJ", "RENDER", "FET"):
        assert cr_s.SYMBOL_TO_BUTTON[extra_sym] in p1_texts
    assert cr_s.BTN_ALL not in p2_texts and cr_h.PAGE_PREV in p2_texts and cr_s.SYMBOL_TO_BUTTON["PEPE"] in p2_texts

    # A complete feed outage must never assume a fixed USDT peg.
    from modules.crypto import market
    monkeypatch.setattr(market, "request_json", AsyncMock(return_value=None))
    assert await cr_s.get_quote("USDT") is None

    # OKX owns the complete snapshot; TTL cache prevents another market request.
    cr_s.clear_cache()
    okx_calls = 0

    async def request(url, params=None):
        nonlocal okx_calls
        if "tickers" in url:
            okx_calls += 1
            return {"data": [{"instId": "BTC-USDT", "last": "61500.5", "open24h": str(61500.5 / 1.0325)},
                             {"instId": "USDT-USD", "last": "1", "open24h": "1"}]}
        if "nobitex" in url:
            return {"lastTradePrice": "950000"}
        return None
    monkeypatch.setattr(market, "request_json", request)

    q1 = await cr_s.get_quote("BTC")
    q2 = await cr_s.get_quote("BTC")
    assert q1 is not None and q1.source == "OKX" and q1.price_usd == 61500.5 and q1.toman_per_usd == 95000.0
    assert okx_calls == 1 and q2 == q1  # second call hit 45s TTL cache!

    # Handler flow: open -> clean 3-option menu (NO alerts/watchlist/reminders/DCA/convert) -> Prices -> 3 pages -> Pick BTC -> Back
    assert not hasattr(cr_h, "BTN_ALERTS")
    assert not hasattr(cr_h, "BTN_WATCHLIST")
    assert not hasattr(cr_h, "BTN_DCA")
    assert not hasattr(cr_h, "BTN_CONVERT")
    assert not (Path("modules/crypto/alerts.py")).exists()

    st = SimState()
    m_open = sim_msg(keyboards.BTN_CRYPTO, uid=95)
    await cr_h.open_tool(m_open, st)
    assert await st.get_state() == cr_h.CryptoSG.menu.state
    menu_markup = m_open.answer.await_args_list[0].kwargs["reply_markup"]
    site, *flows = [b for row in menu_markup.inline_keyboard for b in row]
    assert site.url == "https://chanteh-prices.pages.dev/" and site.callback_data is None
    assert [b.text for b in flows] == [cr_h.BTN_STATUS, cr_h.BTN_PRICES, cr_h.BTN_CALCULATOR]
    assert [b.callback_data for b in flows] == ["cr:status", "cr:prices", "cr:calc"]
    assert all(b.style is None for row in menu_markup.inline_keyboard for b in row)

    # No display-only purchasing or subscription stubs remain.
    assert not hasattr(cr_h, "pick_buy_crypto")
    assert not hasattr(cr_h, "pick_subscription")

    # Prices submenu + pagination + actual rolling 24h; absent period data stays absent.
    await cr_h.pick_prices_menu(sim_msg(cr_h.BTN_PRICES, uid=95), st)
    assert await st.get_state() == cr_h.CryptoSG.prices.state
    await cr_h.paginate_coins(sim_msg(cr_h.PAGE_NEXT, uid=95), st)
    assert st.data["crypto_page"] == 1
    await cr_h.paginate_coins(sim_msg(cr_h.PAGE_NEXT, uid=95), st)
    assert st.data["crypto_page"] == 2

    m_btc = sim_msg(cr_s.SYMBOL_TO_BUTTON["BTC"], uid=95)
    await cr_h.pick_coin(m_btc)
    assert m_btc.answer_photo.await_count == 1
    btc_cap = m_btc.answer_photo.await_args.kwargs["caption"]
    assert "$61,500.50" in btc_cap and "+3.25%" in btc_cap and BOT_SIGNATURE in btc_cap
    assert "7d:" not in btc_cap and "30d:" not in btc_cap

    # 1 step back returns to Crypto menu, second back returns to Main Menu
    await core_h.prev_menu(sim_msg(keyboards.BTN_PREV, uid=95), st)
    assert await st.get_state() == cr_h.CryptoSG.menu.state
    m_back = sim_msg(keyboards.BTN_BACK, uid=95)
    await core_h.back(m_back, st)
    assert await st.get_state() is None and "منوی اصلی" in m_back.answer.await_args.args[0]


async def test_crypto_frozen_metals_gainers_glass_images_and_converter(tmp_path: Path, monkeypatch):
    from modules.crypto import chart_renderer, handler as cr_h, service as cr_s

    cr_s.clear_cache()

    # 1. Honest empty-feed metals behavior (never fabricates prices)
    monkeypatch.setattr(cr_s, "_fetch_tgju_live", AsyncMock(return_value={}))
    monkeypatch.setattr(cr_s, "_fetch_gold_api_spot", AsyncMock(return_value=None))
    monkeypatch.setattr(cr_s, "_fetch_yahoo_commodity", AsyncMock(return_value=None))
    monkeypatch.setattr(cr_s, "fetch_usdt_toman", AsyncMock(return_value=None))
    empty_snap = await cr_s.get_metals_and_gold(force=True)
    assert empty_snap.items == {}
    assert "موقتاً ممکن نشد" in cr_s.format_metals(empty_snap)

    # 2. Live Gold/Copper/Silver structured into بازارهای جهانی FIRST and بازار ایران AFTER
    sample_tgju = {
        "geram18": {"p": "110,000,000", "dp": "1.25", "dt": "high", "ts": "2026-11-26 15:00:00"},
        "geram24": {"p": "146,600,000", "dp": "1.1", "dt": "high", "ts": "2026-11-26 15:00:00"},
        "mesghal": {"p": "476,500,000", "dp": "0.8", "dt": "high", "ts": "2026-11-26 15:00:00"},
        "sekee": {"p": "1,180,000,000", "dp": "0.5", "dt": "low", "ts": "2026-11-26 15:00:00"},
        "silver_999": {"p": "1,850,000", "dp": "0.3", "dt": "high", "ts": "2026-11-26 15:00:00"},
        "price_dollar_rl": {"p": "1,120,000", "dp": "0.2", "dt": "high", "ts": "2026-11-26 15:00:00"},
    }
    monkeypatch.setattr(cr_s, "_fetch_tgju_live", AsyncMock(return_value=sample_tgju))

    async def fake_gold_api(sym: str):
        return {"XAU": (4120.5, "2026-11-26 15:00:00"), "XAG": (52.4, "2026-11-26 15:00:00"), "HG": (5.12, "2026-11-26 15:00:00")}.get(sym)

    monkeypatch.setattr(cr_s, "_fetch_gold_api_spot", fake_gold_api)
    monkeypatch.setattr(cr_s, "fetch_usdt_toman", AsyncMock(return_value=113000.0))

    snap = await cr_s.get_metals_and_gold(force=True)
    m_txt = cr_s.format_metals(snap)
    assert "بازارهای جهانی" in m_txt and "بازار ایران" in m_txt
    assert m_txt.index("بازارهای جهانی") < m_txt.index("بازار ایران")
    assert m_txt.index("انس جهانی طلا") < m_txt.index("مس جهانی") < m_txt.index("انس جهانی نقره")

    # 3. پیشرفت و افت strictly ordered: بهترین‌ها FIRST, بدترین‌ها AFTER
    sample_quotes = [
        cr_s.CoinQuote("BTC", "بیت‌کوین", 60500.0, 2.4, -3.1, -12.0, high_24h=61200.0, low_24h=59100.0, market_cap=1.2e12, volume_24h=2.5e10, source="CoinGecko", toman_per_usd=113000.0, fetched_at="22:00:00"),
        cr_s.CoinQuote("ETH", "اتریوم", 1700.0, -3.8, -4.0, -20.0, source="CoinGecko", toman_per_usd=113000.0, fetched_at="22:00:00"),
        cr_s.CoinQuote("TON", "تون‌کوین", 0.95, 5.2, 1.4, -8.5, source="CoinGecko", toman_per_usd=113000.0, fetched_at="22:00:00"),
    ]
    g_txt = cr_s.format_gainers(sample_quotes)
    assert "بهترین‌ها" in g_txt and "بدترین‌ها" in g_txt and g_txt.index("بهترین‌ها") < g_txt.index("بدترین‌ها")

    # 4. Glassmorphism Overview PNG (1280x900) + Individual Live Coin Quote PNG (920x430)
    sample_mood = cr_s.MarketMood(fng_value=24, fng_label="Fear", btc_dominance=57.9, eth_dominance=10.1, total_mcap_usd=2.11e12, mcap_change_24h=1.4)
    ov_img = chart_renderer.render_market_overview_image(sample_quotes, snap, sample_mood, tmp_path / "ov.png")
    q_img = chart_renderer.render_coin_quote_image(sample_quotes[0], tmp_path / "btc.png")
    assert ov_img.is_file()
    with Image.open(ov_img) as ov_im:
        assert ov_im.size == (1280, 900)
    assert q_img.is_file()
    with Image.open(q_img) as q_im:
        assert q_im.size == (920, 430)

    monkeypatch.setattr(cr_s, "get_market_overview", AsyncMock(return_value=sample_quotes))
    monkeypatch.setattr(cr_s, "get_metals_and_gold", AsyncMock(return_value=snap))
    monkeypatch.setattr(cr_s, "get_market_mood", AsyncMock(return_value=sample_mood))
    m_ov = sim_msg(cr_s.BTN_ALL, uid=130)
    await cr_h.show_overview(m_ov)
    assert m_ov.answer_photo.await_count == 1

    # 5. Strict color rule: ONLY Home (danger) and Back (primary) carry color; everything else is neutral
    mm = keyboards.main_menu().keyboard
    assert all(b.style is None for r in mm for b in r)
    cm = cr_h.crypto_main_kb().keyboard
    assert all(b.style is None for r in cm[:-1] for b in r)
    assert cm[-1][0].text == keyboards.BTN_PREV and cm[-1][0].style == "primary"
    assert cm[-1][1].text == keyboards.BTN_BACK and cm[-1][1].style == "danger"
    p1_rows = cr_h.prices_kb(1).keyboard
    assert all(b.style is None for r in p1_rows[:-1] for b in r)
    assert p1_rows[-1][0].text == keyboards.BTN_PREV and p1_rows[-1][0].style == "primary"
    assert p1_rows[-1][1].text == keyboards.BTN_BACK and p1_rows[-1][1].style == "danger"


# ---------------------------------------------------------------------------
# 7. Wide AB Download Manager Button + Multi-Engine Downloader Fallbacks + V3 Bug Fixes
# ---------------------------------------------------------------------------


async def test_file_fetcher_wide_abdm_button_and_github_link():
    from modules.file_fetcher import handler as ff_h

    hub_kb = ff_h.hub_inline_kb("windows", False)
    rows = hub_kb.inline_keyboard
    assert len(rows[-2]) == 1 and "ویروس‌یابی" in rows[-2][0].text
    assert len(rows[-1]) == 1 and rows[-1][0].text == ff_h.BTN_ABDM

    m = sim_msg(uid=70)
    m.edit_text = AsyncMock()
    call = SimpleNamespace(data="ff:abdm", from_user=SimpleNamespace(id=70), message=m, answer=AsyncMock())
    await ff_h.cb_open_abdm(call)
    txt = m.edit_text.await_args.args[0]
    ikb = m.edit_text.await_args.kwargs["reply_markup"]
    assert ff_h.ABDM_URL in txt
    assert any(b.url == ff_h.ABDM_URL for r in ikb.inline_keyboard for b in r)


async def test_downloader_mirror_normalization_oss_fallbacks_and_ssrf_guard(tmp_path: Path, monkeypatch):
    # 1. Mirror domain normalization for yt-dlp
    assert dl_s.normalize_download_url("https://vxtwitter.com/u/status/123") == "https://x.com/u/status/123"
    assert dl_s.normalize_download_url("https://fxtwitter.com/u/status/123") == "https://x.com/u/status/123"
    assert dl_s.normalize_download_url("https://ddinstagram.com/reel/abc/") == "https://instagram.com/reel/abc/"

    # 2. Expanded Persian friendly errors
    assert "محدودیت سنی" in dl_s.friendly_error(RuntimeError("Sign in to confirm your age"))
    assert "جغرافیایی" in dl_s.friendly_error(RuntimeError("Video is not available in your country"))
    assert "پخش زنده" in dl_s.friendly_error(RuntimeError("This live event will begin in 5 minutes"))

    # 3. YouTube pytubefix fallback triggers cleanly when yt-dlp fails
    fake_yt = tmp_path / "pt_clip.mp4"
    fake_yt.write_bytes(b"MP4")
    monkeypatch.setattr(dl_s, "_download_blocking", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("403 Forbidden")))
    monkeypatch.setattr(dl_s, "_download_pytubefix_fallback", AsyncMock(return_value=[fake_yt]))
    outs = await dl_s.download("https://youtu.be/dQw4w9WgXcQ", "youtube", "720", tmp_path / "w_yt")
    assert outs == [fake_yt]

    # 4. X / Twitter fxtwitter fallback triggers cleanly when yt-dlp fails
    fake_tw = tmp_path / "tw_clip.mp4"
    fake_tw.write_bytes(b"MP4")
    monkeypatch.setattr(dl_s, "_download_fxtwitter_fallback", AsyncMock(return_value=[fake_tw]))
    outs_tw = await dl_s.download("https://fxtwitter.com/user/status/999", "twitter", "720", tmp_path / "w_tw")
    assert outs_tw == [fake_tw]

    # 5. SSRF guard on QR public URL helper
    assert qr_s.is_public_http_url("https://example.com/video.mp4") is True
    assert qr_s.is_public_http_url("http://127.0.0.1:8080/secret.mp4") is False
    assert qr_s.is_public_http_url("http://192.168.1.1/admin") is False
    assert qr_s.is_public_http_url("http://localhost/test") is False

    # 6. Link Maker 'لینک‌های من' live-edits message in place on toggle/delete
    db.set_path(tmp_path / "lm_edit.db")
    await db.init_db()
    tok, _ = await lm_s.create_link(80, [{"item_type": "text", "text_content": "hello"}])
    list_msg = sim_msg("📋 لینک‌های شما (1 مورد اخیر):", uid=80)
    list_msg.edit_text = AsyncMock()
    tog = SimpleNamespace(data=f"lm:tog:{tok}", from_user=SimpleNamespace(id=80), message=list_msg, answer=AsyncMock())
    await lm_h.cb_toggle_link(tog)
    assert list_msg.edit_text.await_count == 1
    assert "🔒" in list_msg.edit_text.await_args.args[0]


async def test_from_scratch_glass_ui_selective_colors_and_clean_emojis(tmp_path: Path, monkeypatch):
    """Verify strict Back/Home-only color rule, Quick Repeat removal, BiDi/glass cards, Instagram, Music Remix/AI & Voice link transcription."""
    from modules.archiver import handler as arch_h
    from modules.audio_quality import handler as aq_h
    from modules.converter import handler as conv_h
    from modules.crypto import handler as cr_h
    from modules.file_fetcher import handler as ff_h
    from modules.image_quality import handler as iq_h
    from modules.music_finder import handler as mf_h, service as mf_s
    from modules.qrcode_tool import handler as qr_h
    from modules.quality import handler as q_h
    from modules.translator import handler as tr_h
    from modules.video_quality import handler as vq_h
    from modules.voice_to_text import handler as vt_h, service as vt_s
    from utils import bot_ui

    db.set_path(tmp_path / "ui_check.db")
    await db.init_db()

    # 1. Quick Repeat ("انجام دوباره") completely removed
    assert not hasattr(bot_ui, "repeat_button")
    assert not hasattr(bot_ui, "is_repeat_button")

    # 2. Strict color rule: ONLY Home (danger) and Back (primary) carry color everywhere
    mm = keyboards.main_menu().keyboard
    assert all(b.style is None for r in mm for b in r)
    assert mm[0][0].text.startswith("🧰 ") and mm[0][1].text.startswith("💎 ") and mm[1][0].text.startswith("💬 ")

    tm = keyboards.tools_menu().keyboard
    assert all(b.style is None for r in tm[:-1] for b in r)
    assert tm[-1][0].text == keyboards.BTN_BACK and tm[-1][0].style == "danger"

    ff_inline = ff_h.hub_inline_kb("windows", True)
    assert all(b.style is None for r in ff_inline.inline_keyboard for b in r)

    cv_kb = conv_h.targets_page_kb(0).keyboard
    assert all(b.style is None for r in cv_kb[:-1] for b in r)
    assert cv_kb[-1][0].style == "primary" and cv_kb[-1][1].style == "danger"

    for ikb in (
        bot_ui.pre_action_kb("t"),
        bot_ui.related_actions_kb([("A", "cb:a"), ("B", "cb:b")]),
        lm_h.link_card_kb("lm_1", "https://t.me/ChantehTools_bot?start=lm_1"),
        mf_h._dl_kb(),
        ff_h.abdm_inline_kb(),
        ff_h._confirm_kb(),
        cr_h.overview_inline_kb(),
        cr_h.quote_inline_kb("BTC"),
    ):
        assert all(b.style is None for row in ikb.inline_keyboard for b in row)

    # 3. Every tool open_tool renders a balanced BiDi-safe frosted-glass <blockquote> card with proper punctuation
    all_handlers = [dl_h, ff_h, conv_h, arch_h, q_h, iq_h, vq_h, aq_h, mf_h, qr_h, vt_h, tr_h, lm_h, cr_h]
    for mod_h in all_handlers:
        m = sim_msg(mod_h.LABEL, uid=300)
        st = SimState()
        await mod_h.open_tool(m, st)
        first_txt = next(item.args[0] for item in m.answer.await_args_list if "<blockquote>" in item.args[0])
        assert "<blockquote>" in first_txt and "</blockquote>" in first_txt
        assert first_txt.count("<blockquote>") == first_txt.count("</blockquote>")
        assert "• 💡" not in first_txt and "• 🖼" not in first_txt and "• 🎞" not in first_txt

    # BiDi isolation wraps Latin runs inside Persian prose cleanly
    isolated = bot_ui.bidi_safe("تبدیل به MP3 سریع")
    assert "\u2066MP3\u2069" in isolated
    assert bot_ui.ensure_period("متن نمونه").endswith(".")

    # 4. Auto-detect Downloader handles Instagram URLs directly with zero upfront picker
    from modules.downloader import resolver

    monkeypatch.setattr(
        resolver,
        "analyze",
        AsyncMock(return_value=resolver.LinkInfo("https://www.instagram.com/reel/ig99/", "instagram", "video")),
    )
    st_ig = SimState(dl_h.DownloaderSG.link)
    m_ig = sim_msg("https://www.instagram.com/reel/ig99/", uid=302)
    await dl_h.handle_link(m_ig, st_ig)
    assert "Instagram" in m_ig.answer.await_args_list[-1].args[0]

    # 5. Music Finder: auto-sends BOTH source attribution AND actual MP3 + Remix & AI Audio local DSP
    tone = tmp_path / "tone.wav"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ar", "44100", "-ac", "2", str(tone))
    remix_mp3, r_lbl = await mf_s.transform_audio_local(tone, tmp_path / "rmx", "slowed", mode="remix")
    ai_mp3, a_lbl = await mf_s.transform_audio_local(tone, tmp_path / "ai", "karaoke", mode="ai")
    assert remix_mp3.is_file() and remix_mp3.stat().st_size > 1000 and "Slowed" in r_lbl
    assert ai_mp3.is_file() and ai_mp3.stat().st_size > 1000 and "کاهش صدای خواننده" in a_lbl and "AI" not in a_lbl

    # Auto-send audio on track identification
    monkeypatch.setattr(mf_s, "search_by_text", AsyncMock(return_value={
        "title": "Test Song", "artist": "Tester", "links": {"soundcloud": "https://soundcloud.com/a/b"}
    }))
    monkeypatch.setattr(mf_s, "enrich_links", AsyncMock(side_effect=lambda info: info))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))
    monkeypatch.setattr(dl_s, "download_query", AsyncMock(return_value=[remix_mp3]))
    m_mf = sim_msg("Test Song", uid=304)
    await mf_h.handle_text_or_link(m_mf, SimState(mf_h.MusicSG.waiting))
    assert m_mf.answer_audio.await_count == 1  # actual audio file sent automatically!
    assert any("soundcloud.com/a/b" in c.args[0] for c in m_mf.answer.await_args_list)

    # 6. Speech-to-Text: local Whisper snapshot detection + link transcription flow
    assert vt_s._find_local_whisper_snapshot("small") is not None
    monkeypatch.setattr(vt_s, "download_audio_from_link", AsyncMock(return_value=tone))
    monkeypatch.setattr(vt_s, "transcribe_detailed", AsyncMock(return_value=("سلام دنیا.", "fa", "[00:00 - 00:02] سلام دنیا.", 2.0)))
    m_vt = sim_msg("https://youtu.be/dQw4w9WgXcQ", uid=305)
    st_vt = SimState(vt_h.VoiceSG.media, {"language": "fa"})
    await vt_h.handle_link_or_invalid_media(m_vt, st_vt)
    assert any("سلام دنیا." in c.args[0] and "منبع لینک" in c.args[0] for c in m_vt.answer.await_args_list)

    # 7. QR byte limit text matches service.MAX_QR_BYTES (2500)
    m_qr = sim_msg(qr_h.LABEL, uid=301)
    await qr_h.open_tool(m_qr, SimState())
    assert str(qr_s.MAX_QR_BYTES) in m_qr.answer.await_args_list[0].args[0]
    assert "۱۸۰۰" not in m_qr.answer.await_args.args[0]

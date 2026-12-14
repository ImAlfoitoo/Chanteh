"""Automated lightweight tests for the Critical Overhaul:
  - Phase 1: Dedicated Section Sub-Agents (`tools`, `crypto`, `support`) + real SQLite Support Tickets & Admin `/reply`
  - UI/UX & Typography: `tidy_text` emoji spacing, anti-spam, `TidyOutgoingMiddleware`, Inline/Reply separation, strict Back/Home colors
  - Phase 2.1: Zero-Confusion Auto-Detect Downloader (Instagram video/image + music selector, Pinterest image/video, Apple Music/Spotify/SoundCloud audio, direct files + Limit Bypass)
  - Phase 2.2: Overhauled File Fetcher (Inline dashboard, cloud/PixelDrain/MediaFire resolvers, large file Limit Bypass with bot-callback user_id binding)
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import handlers as core_h, keyboards, sections
from database import db
from modules.downloader import handler as dl_h, resolver as dl_r, service as dl_s
from modules.file_fetcher import handler as ff_h, service as ff_s
from modules.support import handler as sp_h, service as sp_s
from utils import limit_bypass, tg_files, typography

pytestmark = pytest.mark.asyncio


class SimState:
    def __init__(self, initial=None, data: dict | None = None):
        self._state = initial.state if hasattr(initial, "state") else initial
        self.data: dict = dict(data or {})

    async def get_state(self):
        return self._state

    async def set_state(self, st):
        self._state = st.state if hasattr(st, "state") else st

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kw):
        self.data.update(kw)

    async def clear(self):
        self._state = None
        self.data.clear()


def _sim_msg(text: str | None = None, uid: int = 801, *, is_bot: bool = False, chat_id: int | None = None):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock(), edit_caption=AsyncMock())
    bot_mock = SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock())
    return SimpleNamespace(
        text=text,
        caption=None,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}", is_bot=is_bot),
        chat=SimpleNamespace(id=chat_id if chat_id is not None else uid),
        bot=bot_mock,
        photo=None,
        document=None,
        video=None,
        audio=None,
        voice=None,
        animation=None,
        video_note=None,
        sticker=None,
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO_FID")], delete=AsyncMock())),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID_FID"), delete=AsyncMock())),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD_FID"), delete=AsyncMock())),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC_FID"), delete=AsyncMock())),
        edit_text=AsyncMock(),
        edit_caption=AsyncMock(),
        edit_reply_markup=AsyncMock(),
        delete=AsyncMock(),
    )


def _assert_strict_reply_colors(reply_markup) -> None:
    if not reply_markup or not getattr(reply_markup, "keyboard", None):
        return
    for row in reply_markup.keyboard:
        for btn in row:
            if btn.text == keyboards.BTN_PREV:
                assert btn.style == "primary"
            elif btn.text == keyboards.BTN_BACK:
                assert btn.style == "danger"
            else:
                assert btn.style is None, f"Unexpected color on reply button {btn.text!r}: {btn.style}"


def _assert_neutral_inline(inline_markup) -> None:
    assert inline_markup is not None
    for row in inline_markup.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected color on inline button {btn.text!r}: {btn.style}"
            if btn.callback_data:
                assert len(btn.callback_data.encode("utf-8")) <= 64


async def test_typography_clean_emoji_spacing_no_spam_and_outgoing_middleware():
    # Collapses decorative emoji spam and enforces clean single space before/after Persian & English words
    assert typography.tidy_text("🔥🔥🔥سلام") == "🔥 سلام"
    assert typography.tidy_text("دانلود🎬ویدیو") == "دانلود 🎬 ویدیو"
    assert typography.tidy_text("✅Ready") == "✅ Ready"
    # Preserves HTML tags & custom emoji wrappers untouched
    html_sample = '<tg-emoji emoji-id="123">🧰</tg-emoji>ابزارها و <b>📦فایل</b>'
    tidied = typography.tidy_text(html_sample)
    assert '<tg-emoji emoji-id="123">🧰</tg-emoji> ابزارها' in tidied
    assert "<b>📦 فایل</b>" in tidied

    # Outgoing request middleware tidies both text and caption automatically
    mw = typography.TidyOutgoingMiddleware()
    method = SimpleNamespace(text="🎬دانلود", caption="📥فایل")
    await mw(AsyncMock(return_value="ok"), None, method)
    assert method.text == "🎬 دانلود" and method.caption == "📥 فایل"


async def test_section_subagents_and_support_real_sqlite_ticket_pipeline(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "support.db")
    await db.init_db()

    # Verify isolated section registry
    sec_keys = [s.key for s in sections.SECTIONS]
    assert sec_keys == ["tools", "crypto", "support", "movies", "tracker"]
    mods = sections.all_module_names()
    assert "support" in mods and "crypto" in mods and "movies" in mods and "tracker" in mods and "downloader" in mods and "file_fetcher" in mods and "gift" not in mods

    monkeypatch.setattr(sp_h, "settings", SimpleNamespace(admin_id=9000, support_username="@ChantehAdmin"))
    from dataclasses import replace
    from core import config
    monkeypatch.setattr(config, 'settings', replace(config.settings, admin_id=9000, admin_ids=(9000,)))
    monkeypatch.setattr(sp_s, "settings", SimpleNamespace(admin_id=9000, support_username="@ChantehAdmin"))

    # 1. Open Support -> verify neutral inline buttons + FAQ flow
    st = SimState()
    m_open = _sim_msg(keyboards.BTN_SUPPORT, uid=810)
    await sp_h.open_tool(m_open, st)
    _assert_neutral_inline(m_open.answer.await_args.kwargs["reply_markup"])

    faq_msg = _sim_msg(uid=810)
    await sp_h.cb_faq(SimpleNamespace(data="sp:faq", from_user=SimpleNamespace(id=810), message=faq_msg, answer=AsyncMock()))
    _assert_neutral_inline(faq_msg.edit_text.await_args.kwargs["reply_markup"])
    await sp_h.cb_faq_item(SimpleNamespace(data="sp:faq:1", from_user=SimpleNamespace(id=810), message=faq_msg, answer=AsyncMock()))
    assert "دانلودر" in faq_msg.edit_text.await_args.args[0]

    # 2. Submit real ticket -> persisted in SQLite + admin notified -> admin replies via /reply -> user receives answer!
    new_msg = _sim_msg(uid=810)
    await sp_h.cb_new(SimpleNamespace(data="sp:new", from_user=SimpleNamespace(id=810), message=new_msg, answer=AsyncMock()), st)
    assert await st.get_state() == sp_h.SupportSG.compose.state

    t_msg = _sim_msg("سلام، لطفاً قابلیت بوکمارک لینک‌ها را هم اضافه کنید.", uid=810)
    await sp_h.receive_ticket(t_msg, st)
    assert t_msg.bot.send_message.await_count == 1
    assert "#1" in t_msg.answer.await_args.args[0]

    admin_m = _sim_msg(uid=9000)
    await sp_h.admin_reply(admin_m, SimpleNamespace(args="1 سپاس از پیشنهاد شما، در نقشه راه ثبت شد."))
    assert admin_m.bot.send_message.await_count == 1
    saved = await db.ticket_get(1)
    assert saved["status"] == "answered" and "نقشه راه" in saved["answer"]

    mine_msg = _sim_msg(uid=810)
    await sp_h.cb_mine(SimpleNamespace(data="sp:mine", from_user=SimpleNamespace(id=810), message=mine_msg, answer=AsyncMock()))
    assert "پاسخ داده شد" in mine_msg.edit_text.await_args.args[0]


async def test_autodetect_downloader_instagram_pinterest_applemusic_and_selectors(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "dl_overhaul.db")
    await db.init_db()

    # Opening Downloader shows NO upfront platform picker; Reply keyboard has ONLY navigation
    st = SimState()
    m_open = _sim_msg(dl_h.LABEL, uid=820)
    await dl_h.open_tool(m_open, st)
    assert await st.get_state() == dl_h.DownloaderSG.link.state
    rk = m_open.answer.await_args.kwargs["reply_markup"]
    _assert_strict_reply_colors(rk)
    assert len(rk.keyboard) == 1  # ONLY Back/Home navigation row!

    # --- A. Instagram Reel: probe_instagram detects video -> offers 'دانلود ویدیو' + 'پیدا کردن و دانلود موزیک' ---
    ig_embed_html = '<html><head><meta property="og:title" content="Summer Reel"/></head><body>"video_url":"https://cdn.ig/v.mp4"</body></html>'
    monkeypatch.setattr(dl_r, "_get_text", AsyncMock(return_value=("https://www.instagram.com/reel/R1/", ig_embed_html)))
    ig_info = await dl_r.analyze("https://www.instagram.com/reel/R1/")
    assert ig_info.platform == "instagram" and ig_info.kind == "video" and ig_info.title == "Summer Reel"
    assert dl_r.actions_for(ig_info) == ["video", "music"]

    m_ig = _sim_msg("https://www.instagram.com/reel/R1/", uid=820)
    await dl_h.handle_link(m_ig, st)
    ig_kb = m_ig.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(ig_kb)
    tok = ig_kb.inline_keyboard[0][0].callback_data.split(":")[2]

    # Clicking 'دانلود ویدیو' opens quality/format selector (1080p / 720p / 480p / فایل صوتی MP3)
    sel_msg = _sim_msg(uid=820)
    await dl_h.cb_action(SimpleNamespace(data=f"dl:a:{tok}:video", from_user=SimpleNamespace(id=820), message=sel_msg, answer=AsyncMock()), st)
    vid_sel_kb = sel_msg.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(vid_sel_kb)
    vid_codes = [b.callback_data.split(":")[-1] for r in vid_sel_kb.inline_keyboard[:-1] for b in r]
    assert vid_codes == ["1080", "720", "480", "mp3"]

    # Clicking 'پیدا کردن و دانلود موزیک' opens music quality/mode selector
    await dl_h.cb_action(SimpleNamespace(data=f"dl:a:{tok}:music", from_user=SimpleNamespace(id=820), message=sel_msg, answer=AsyncMock()), st)
    mus_sel_kb = sel_msg.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(mus_sel_kb)
    mus_codes = [b.callback_data.split(":")[-1] for r in mus_sel_kb.inline_keyboard[:-1] for b in r]
    assert "find_music" in mus_codes and "mp3" in mus_codes and "mp3_mid" in mus_codes

    # --- B. Pinterest: distinguishes Image Pin vs Video Pin ---
    pin_img_html = '<html><head><meta property="og:title" content="Poster"/><meta property="og:image" content="https://i.pinimg.com/736x/ab/cd.jpg"/></head></html>'
    monkeypatch.setattr(dl_r, "_get_text", AsyncMock(return_value=("https://www.pinterest.com/pin/1/", pin_img_html)))
    p_img = await dl_r.analyze("https://www.pinterest.com/pin/1/")
    assert p_img.kind == "image" and "/originals/" in p_img.media_url
    assert dl_r.actions_for(p_img) == ["image"]

    pin_vid_html = '<html><head><meta property="og:video" content="https://v1.pinimg.com/videos/mc/720p/12.mp4"/></head></html>'
    monkeypatch.setattr(dl_r, "_get_text", AsyncMock(return_value=("https://www.pinterest.com/pin/2/", pin_vid_html)))
    p_vid = await dl_r.analyze("https://www.pinterest.com/pin/2/")
    assert p_vid.kind == "video" and dl_r.actions_for(p_vid) == ["video"]

    # Execute real Pinterest image download action
    async def fake_dl_bin(u, dest: Path, **kw):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\x89PNG\r\n\x1a\nDATA")
        return dest

    monkeypatch.setattr(dl_r, "download_binary", fake_dl_bin)
    pin_tok = dl_r.register_link(820, p_img)
    pin_out_msg = _sim_msg(uid=820)
    await dl_h.cb_action(SimpleNamespace(data=f"dl:a:{pin_tok}:image", from_user=SimpleNamespace(id=820), message=pin_out_msg, answer=AsyncMock()), st)
    assert pin_out_msg.answer_photo.await_count == 1

    # --- C. Apple Music: audio-tailored options ONLY (audio quality selector + 30s preview + track info; ZERO video buttons!) ---
    itunes_json = {
        "results": [{
            "wrapperType": "track",
            "trackName": "Blinding Lights",
            "artistName": "The Weeknd",
            "collectionName": "After Hours",
            "trackTimeMillis": 200000,
            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/100x100bb.jpg",
            "previewUrl": "https://audio-ssl.itunes.apple.com/preview.m4a",
        }]
    }
    monkeypatch.setattr(dl_r, "_get_json", AsyncMock(return_value=itunes_json))
    am_info = await dl_r.analyze("https://music.apple.com/us/album/after-hours/1499378108?i=1499378607")
    am_actions = dl_r.actions_for(am_info)
    assert am_actions == ["audio", "preview", "info"]
    assert "video" not in am_actions and "post" not in am_actions
    assert "600x600bb" in am_info.thumb

    am_tok = dl_r.register_link(820, am_info)
    am_msg = _sim_msg(uid=820)
    await dl_h.cb_action(SimpleNamespace(data=f"dl:a:{am_tok}:info", from_user=SimpleNamespace(id=820), message=am_msg, answer=AsyncMock()), st)
    assert am_msg.answer_photo.await_count == 1 or "Blinding Lights" in am_msg.answer.await_args.args[0]

    # Clicking 'audio' opens audio quality selector -> selecting mp3_mid runs download_query!
    await dl_h.cb_action(SimpleNamespace(data=f"dl:a:{am_tok}:audio", from_user=SimpleNamespace(id=820), message=am_msg, answer=AsyncMock()), st)
    aud_sel_kb = am_msg.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(aud_sel_kb)

    fake_song = tmp_path / "Blinding_Lights.mp3"
    fake_song.write_bytes(b"MP3BYTES")
    monkeypatch.setattr(dl_s, "download_query", AsyncMock(return_value=[fake_song]))
    dl_audio_msg = _sim_msg(uid=820)
    await dl_h.cb_go(SimpleNamespace(data=f"dl:g:{am_tok}:mp3_mid", from_user=SimpleNamespace(id=820), message=dl_audio_msg, answer=AsyncMock()), st)
    assert dl_audio_msg.answer_audio.await_count == 1


async def test_overhauled_file_fetcher_inline_separation_limit_bypass_and_idle_routing(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "ff_overhaul.db")
    await db.init_db()

    # PixelDrain + cloud URL normalization
    assert ff_s.normalize_url("https://pixeldrain.com/u/abcXYZ") == "https://pixeldrain.com/api/file/abcXYZ?download"

    # 1. Opening File Fetcher uses clean Reply nav ONLY + neutral Inline dashboard
    st = SimState()
    m_open = _sim_msg(ff_h.LABEL, uid=830)
    await ff_h.open_tool(m_open, st)
    assert await st.get_state() == ff_h.FetchSG.input.state
    first_rk = m_open.answer.await_args_list[0].kwargs["reply_markup"]
    _assert_strict_reply_colors(first_rk)
    assert len(first_rk.keyboard) == 1  # ONLY Back/Home row in Reply keyboard!
    second_ikb = m_open.answer.await_args_list[1].kwargs["reply_markup"]
    _assert_neutral_inline(second_ikb)

    # 2. Inline OS switch & ClamAV toggle work live
    dash_msg = _sim_msg(uid=830)
    await ff_h.cb_pick_os(SimpleNamespace(data="ff:os:android", from_user=SimpleNamespace(id=830), message=dash_msg, answer=AsyncMock()), st)
    assert st.data["os"] == "android"
    await ff_h.cb_toggle_scan(SimpleNamespace(data="ff:scan", from_user=SimpleNamespace(id=830), message=dash_msg, answer=AsyncMock()), st)
    assert st.data["scan"] is True
    await ff_h.cb_toggle_scan(SimpleNamespace(data="ff:scan", from_user=SimpleNamespace(id=830), message=dash_msg, answer=AsyncMock()), st)
    assert st.data["scan"] is False

    # 3. Direct large file download from callback message (`is_bot=True` on call.message) routes via Limit Bypass & binds human chat_id!
    monkeypatch.setattr(ff_s, "plan_from_url", AsyncMock(return_value=[{"url": "https://cdn.example.org/manual.pdf", "name": "manual.pdf", "size": 25_000}]))
    m_url = _sim_msg("https://cdn.example.org/manual.pdf", uid=830)
    await ff_h.handle_input(m_url, st)
    assert len(st.data["plan"]) == 1
    _assert_neutral_inline(m_url.answer.await_args_list[-1].kwargs["reply_markup"])

    async def fake_dl_large(url, dest: Path, **kw):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "manual.pdf"
        p.write_bytes(b"PDF_CHUNK_" * 2200)  # 22 KB
        return p

    chunk_root = tmp_path / "ff_chunks"
    monkeypatch.setattr(ff_s, "download_file", fake_dl_large)
    monkeypatch.setattr(limit_bypass, "TEMP_DIR", chunk_root)
    monkeypatch.setattr(tg_files, "UPLOAD_LIMIT", 9_000)
    monkeypatch.setattr(limit_bypass, "get_chunk_bytes", lambda: 9_000)
    monkeypatch.setattr(limit_bypass, "get_max_bypass_bytes", lambda: 100_000)
    monkeypatch.setattr(limit_bypass, "get_default_ttl", lambda: 0.02)

    # Simulate realistic Telegram callback where call.message is sent by the bot (`is_bot=True`, `uid=999999`) inside user 830's private chat!
    bot_cb_msg = _sim_msg(uid=999999, is_bot=True, chat_id=830)
    assert limit_bypass._resolve_user_id(bot_cb_msg) == 830
    await ff_h.go(SimpleNamespace(data="ff:go", from_user=SimpleNamespace(id=830), message=bot_cb_msg, answer=AsyncMock()), st)
    assert bot_cb_msg.answer_document.await_count == 3  # 3 chunks delivered & auto-deleted cleanly!
    remaining = [p for p in chunk_root.rglob("*") if p.is_file()] if chunk_root.exists() else []
    assert remaining == []

    # 4. Smart idle URL auto-routing from Main Menu (`StateFilter(None)`)
    monkeypatch.setattr(dl_r, "analyze", AsyncMock(return_value=dl_r.LinkInfo("https://youtu.be/dQw4w9WgXcQ", "youtube", "video", title="YT")))
    idle_st = SimState()
    idle_yt = _sim_msg("https://youtu.be/dQw4w9WgXcQ", uid=830)
    await core_h.idle_fallback(idle_yt, idle_st)
    assert await idle_st.get_state() == dl_h.DownloaderSG.link.state
    assert "YouTube" in idle_yt.answer.await_args_list[-1].args[0]


async def test_downloader_and_file_fetcher_interactive_ui_preview_mode(tmp_path: Path, monkeypatch):
    """In UI_PREVIEW_MODE=1, URL detection & Inline menus stay 100% interactive while heavy downloads stop cleanly."""
    from dataclasses import replace
    from core import config as core_cfg
    from utils.queue_manager import PreviewModeIdle

    db.set_path(tmp_path / "preview_mode.db")
    await db.init_db()

    preview_settings = replace(core_cfg.settings, ui_preview_mode=True)
    monkeypatch.setattr(core_cfg, "settings", preview_settings)

    # 1. YouTube oEmbed works fast in UI_PREVIEW_MODE=1 without calling yt-dlp
    yt_oembed = {
        "title": "Chanteh UI Demo",
        "author_name": "Chanteh Dev",
        "thumbnail_url": "https://i.ytimg.com/vi/abc123/hqdefault.jpg",
    }
    monkeypatch.setattr(dl_r, "_get_json", AsyncMock(return_value=yt_oembed))
    monkeypatch.setattr(dl_r, "_probe_ytdlp_blocking", lambda u: (_ for _ in ()).throw(AssertionError("yt-dlp must not run in UI_PREVIEW_MODE=1")))
    yt_info = await dl_r.analyze("https://www.youtube.com/watch?v=abc123")
    assert yt_info.platform == "youtube" and yt_info.title == "Chanteh UI Demo"
    assert yt_info.author == "Chanteh Dev" and yt_info.thumb.startswith("https://")
    assert dl_r.actions_for(yt_info) == ["video", "audio", "music"]

    # 2. TikTok oEmbed works fast & keyless
    tt_oembed = {
        "title": "Cool Clip",
        "author_name": "@creator",
        "thumbnail_url": "https://p16-sign.tiktokcdn.com/thumb.jpg",
    }
    monkeypatch.setattr(dl_r, "_get_json", AsyncMock(return_value=tt_oembed))
    tt_info = await dl_r.analyze("https://www.tiktok.com/@creator/video/123456")
    assert tt_info.platform == "tiktok" and tt_info.title == "Cool Clip" and tt_info.author == "@creator"
    assert dl_r.actions_for(tt_info) == ["video", "audio", "music"]

    # 3. Downloader Inline menus stay interactive, info works, final download raises PreviewModeIdle without clearing markup
    st = SimState(dl_h.DownloaderSG.link)
    tok = dl_r.register_link(840, yt_info)
    sel_msg = _sim_msg(uid=840)
    await dl_h.cb_action(SimpleNamespace(data=f"dl:a:{tok}:video", from_user=SimpleNamespace(id=840), message=sel_msg, answer=AsyncMock()), st)
    _assert_neutral_inline(sel_msg.edit_text.await_args.kwargs["reply_markup"])

    # Back to menu works cleanly
    await dl_h.cb_back_to_menu(SimpleNamespace(data=f"dl:m:{tok}", from_user=SimpleNamespace(id=840), message=sel_msg, answer=AsyncMock()))
    _assert_neutral_inline(sel_msg.edit_text.await_args.kwargs["reply_markup"])

    # Clicking final download raises PreviewModeIdle WITHOUT clearing reply markup
    go_call = SimpleNamespace(data=f"dl:g:{tok}:720", from_user=SimpleNamespace(id=840), message=sel_msg, answer=AsyncMock())
    with pytest.raises(PreviewModeIdle):
        await dl_h.cb_go(go_call, st)
    assert sel_msg.edit_reply_markup.await_count == 0
    assert go_call.answer.await_count == 0

    # Apple Music track info still renders in preview mode, while album track download raises PreviewModeIdle cleanly
    am_info = dl_r.LinkInfo(
        "https://music.apple.com/us/album/x/1",
        "apple_music",
        "album",
        title="Album X",
        author="Artist Y",
        tracks=[{"title": "Track 1", "artist": "Artist Y"}],
    )
    am_tok = dl_r.register_link(840, am_info)
    info_msg = _sim_msg(uid=840)
    await dl_h.cb_action(SimpleNamespace(data=f"dl:a:{am_tok}:info", from_user=SimpleNamespace(id=840), message=info_msg, answer=AsyncMock()), st)
    assert "Album X" in info_msg.answer.await_args.args[0]

    with pytest.raises(PreviewModeIdle):
        await dl_h.cb_album_track(SimpleNamespace(data=f"dl:t:{am_tok}:0", from_user=SimpleNamespace(id=840), message=info_msg, answer=AsyncMock()), st)

    # 4. File Fetcher shows plan interactively, and ff:go / upload scan raise PreviewModeIdle cleanly without wiping plan
    ff_st = SimState(ff_h.FetchSG.input)
    monkeypatch.setattr(ff_s, "plan_from_url", AsyncMock(return_value=[{"url": "https://cdn.example.org/app.zip", "name": "app.zip", "size": 5_000_000}]))
    m_ff = _sim_msg("https://cdn.example.org/app.zip", uid=840)
    await ff_h.handle_input(m_ff, ff_st)
    assert len(ff_st.data["plan"]) == 1
    _assert_neutral_inline(m_ff.answer.await_args_list[-1].kwargs["reply_markup"])

    ff_go_msg = _sim_msg(uid=840)
    with pytest.raises(PreviewModeIdle):
        await ff_h.go(SimpleNamespace(data="ff:go", from_user=SimpleNamespace(id=840), message=ff_go_msg, answer=AsyncMock()), ff_st)
    assert len(ff_st.data["plan"]) == 1  # plan preserved so user can inspect buttons again
    assert ff_go_msg.edit_reply_markup.await_count == 0

    with pytest.raises(PreviewModeIdle):
        await ff_h.handle_upload_scan(_sim_msg(uid=840), ff_st)

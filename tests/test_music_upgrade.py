"""Comprehensive tests for the Music section overhaul (search picker, lyrics, direct links, parallel Shazam, core wiring, invariants)."""
from __future__ import annotations

import asyncio
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.filters import CommandObject
from aiogram.types import InlineKeyboardMarkup
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from core import config, handlers as core_h
from core.keyboards import BTN_BACK, BTN_PREV
from database import db
from modules.music_finder import handler as mf_h, service as mf_s
from utils import tg_files


class _SimState:
    def __init__(self, state: str | None = None, data: dict | None = None):
        self._state = state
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


def _sim_msg(text: str = "", uid: int = 101, chat_type: str = "private"):
    m = SimpleNamespace(
        text=text,
        caption=None,
        entities=None,
        message_id=10,
        from_user=SimpleNamespace(id=uid, is_bot=False, first_name="Test", username="tester"),
        chat=SimpleNamespace(id=uid, type=chat_type),
        bot=SimpleNamespace(send_chat_action=AsyncMock(), download=AsyncMock()),
        reply_to_message=None,
        photo=None,
        document=None,
        video=None,
        audio=None,
        voice=None,
        animation=None,
        video_note=None,
        sticker=None,
    )
    m.answer = AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock(), message_id=99))
    m.answer_photo = AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PH_1")], message_id=100))
    m.answer_audio = AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AU_1"), message_id=101))
    m.answer_video = AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VD_1"), message_id=102))
    m.answer_document = AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DC_1"), message_id=103))
    m.edit_text = AsyncMock()
    def _copy(update=None):
        cp = SimpleNamespace(**{**m.__dict__, **(update or {})})
        cp.as_ = lambda _bot, _self=cp: _self
        return cp

    m.model_copy = _copy
    m.as_ = lambda _bot: m
    return m


def _assert_neutral_inline(kb: InlineKeyboardMarkup) -> None:
    for row in kb.inline_keyboard:
        for btn in row:
            assert getattr(btn, "style", None) is None, f"inline button must be neutral: {btn}"
            if btn.callback_data is not None:
                raw_len = len(btn.callback_data.encode("utf-8"))
                assert raw_len <= 64, f"callback_data > 64B ({raw_len}): {btn.callback_data}"


def _assert_no_nested_blockquote(html_text: str) -> None:
    depth = 0
    for m in re.finditer(r"<(/?)blockquote\b[^>]*>", html_text, re.I):
        if m.group(1):
            depth -= 1
            assert depth >= 0, f"unbalanced </blockquote> in: {html_text}"
        else:
            depth += 1
            assert depth == 1, f"nested <blockquote> in: {html_text}"
    assert depth == 0, f"unclosed <blockquote> in: {html_text}"


def _make_wav(path: Path, dur: float = 2.0) -> Path:
    subprocess.run(
        [config.tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={dur}", "-ar", "44100", "-ac", "2", str(path)],
        check=True,
    )
    return path


class _FakeResp:
    def __init__(self, status: int = 200, json_data=None, text_data: str = "", raw_bytes: bytes = b"", url: str = "", headers=None):
        self.status = status
        self._json = json_data
        self._text = text_data
        self._raw = raw_bytes
        self.url = url
        self.headers = headers or {}
        self.content = SimpleNamespace(read=AsyncMock(return_value=raw_bytes))

    async def json(self, content_type=None):
        return self._json

    async def text(self, errors="ignore"):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeSessionCtx:
    def __init__(self, router_fn):
        self._router = router_fn

    def get(self, url, **kw):
        return self._router("GET", url, **kw)

    def post(self, url, **kw):
        return self._router("POST", url, **kw)

    async def __aenter__(self):
        return self, None

    async def __aexit__(self, *a):
        return False


def test_persian_query_normalization_and_canonical_cache_keys():
    # Arabic Yeh/Kaf normalization + Persian artist/title expansion
    p1, r1 = mf_s.normalize_music_query("مرغ سحر شجريان")
    assert "شجریان" in p1 and "ي" not in p1
    assert "Morgh-e Sahar" in r1 and "Shajarian" in r1

    p2, r2 = mf_s.normalize_music_query("شادمهر تقدیر")
    assert p2 == "شادمهر تقدیر"
    assert "Shadmehr Aghili" in r2 and "Taghdir" in r2

    # Persian, Finglish & YTM video_id canonical keys
    k_fa = mf_s.canonical_track_cache_key("mp3", query="شادمهر تقدیر")
    k_en = mf_s.canonical_track_cache_key("mp3", artist="Shadmehr Aghili", title="Taghdir")
    k_ytm = mf_s.canonical_track_cache_key("mp3", video_id="Ydjm5Y4IS5I", artist="Shadmehr", title="Taghdir")
    assert k_fa == k_en
    assert k_ytm == "mf3:mp3:ytm:Ydjm5Y4IS5I"
    assert mf_s.format_duration(285) == "4:45"
    assert mf_s.format_duration(3725) == "1:02:05"


def test_classify_music_urls_extended():
    assert mf_s.classify_music_url("https://soundcloud.com/artist/song") == "soundcloud"
    assert mf_s.classify_music_url("https://music.apple.com/us/album/x/1?i=2") == "apple_music"
    assert mf_s.classify_music_url("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b") == "spotify"
    assert mf_s.classify_music_url("https://spoti.fi/abc123") == "spotify"
    assert mf_s.classify_music_url("https://www.deezer.com/track/123456") == "deezer"
    assert mf_s.classify_music_url("https://music.youtube.com/watch?v=Ydjm5Y4IS5I") == "youtube_music"
    assert mf_s.classify_music_url("https://youtu.be/Ydjm5Y4IS5I") == "youtube_music"
    assert mf_s.classify_music_url("https://www.youtube.com/shorts/abcdef12345") is None
    assert mf_s.classify_music_url("https://www.instagram.com/reel/abc/") is None


async def test_multi_source_ranked_search_merges_and_paginates(tmp_path, monkeypatch):
    db.set_path(tmp_path / "m.db")
    await db.init_db()

    ytm_songs = [
        {
            "title": "Taghdir", "artist": "Shadmehr Aghili", "album": "Taghdir", "year": "",
            "duration_sec": 285, "cover_url": "https://yt3.googleusercontent.com/abc=w600-h600-l90-rj",
            "video_id": "Ydjm5Y4IS5I", "source_url": "https://music.youtube.com/watch?v=Ydjm5Y4IS5I",
            "source_platform": "YouTube Music", "links": {"youtube_music": "https://music.youtube.com/watch?v=Ydjm5Y4IS5I"},
            "_source": "ytm_song",
        },
        *[
            {
                "title": f"Track {i}", "artist": "Shadmehr Aghili", "album": "", "year": "",
                "duration_sec": 200 + i, "cover_url": "", "video_id": f"VID_{i:06d}",
                "source_url": f"https://music.youtube.com/watch?v=VID_{i:06d}",
                "source_platform": "YouTube Music", "links": {"youtube_music": f"https://music.youtube.com/watch?v=VID_{i:06d}"},
                "_source": "ytm_song",
            }
            for i in range(2, 8)
        ],
    ]
    itunes_hits = [
        {
            "title": "Taghdir", "artist": "Shadmehr Aghili", "album": "Taghdir Studio", "year": "2009",
            "genre": "Pop", "duration_sec": 284, "preview_url": "https://audio-ssl.itunes.apple.com/prev.m4a",
            "cover_url": "https://is1-ssl.mzstatic.com/600x600bb.jpg",
            "links": {"apple_music": "https://music.apple.com/us/album/taghdir/1"},
            "_source": "itunes",
        },
    ]
    deezer_hits = [
        {
            "title": "Taghdir", "artist": "Shadmehr Aghili", "album": "Taghdir Studio", "year": "",
            "duration_sec": 285, "preview_url": "https://cdns-preview.dzcdn.net/prev.mp3",
            "cover_url": "https://e-cdns-images.dzcdn.net/xl.jpg",
            "links": {"deezer": "https://www.deezer.com/track/999"},
            "_source": "deezer",
        },
    ]
    monkeypatch.setattr(mf_s, "_search_ytmusic", AsyncMock(return_value=ytm_songs))
    monkeypatch.setattr(mf_s, "_search_itunes_many", AsyncMock(return_value=itunes_hits))
    monkeypatch.setattr(mf_s, "_search_deezer_many", AsyncMock(return_value=deezer_hits))

    hits = await mf_s.search_tracks("شادمهر تقدیر", limit=10)
    assert len(hits) == 7
    top = hits[0]
    assert top["title"] == "Taghdir"
    assert top["video_id"] == "Ydjm5Y4IS5I"
    assert top["year"] == "2009" and top["genre"] == "Pop"
    assert top["preview_url"] and "apple_music" in top["links"] and "deezer" in top["links"] and "youtube_music" in top["links"]

    # Text search renders paginated glass picker (5/page) with neutral inline buttons <= 64B
    st = _SimState(mf_h.MusicSG.waiting)
    m = _sim_msg("شادمهر تقدیر", uid=202)
    await mf_h.handle_text_or_link(m, st)
    picker_call = m.answer.await_args
    picker_text = picker_call.args[0]
    picker_kb = picker_call.kwargs["reply_markup"]
    _assert_no_nested_blockquote(picker_text)
    _assert_neutral_inline(picker_kb)
    assert "4:45" in picker_text and "نتایج جست‌وجوی آهنگ" in picker_text

    # Pagination page 2 works and keeps user isolation
    page_btn = [b for r in picker_kb.inline_keyboard for b in r if (b.callback_data or "").startswith("mf:page:")][0]
    call_p2 = SimpleNamespace(data=page_btn.callback_data, from_user=SimpleNamespace(id=202), message=_sim_msg(uid=202), answer=AsyncMock())
    await mf_h.cb_search_page(call_p2)
    p2_text = call_p2.message.edit_text.await_args.args[0]
    assert "۶." in p2_text
    _assert_neutral_inline(call_p2.message.edit_text.await_args.kwargs["reply_markup"])

    # Picking track #1 creates a tokenized card that NEVER collides with newer searches
    pick_btn = picker_kb.inline_keyboard[0][0]
    monkeypatch.setattr(mf_s, "enrich_links", AsyncMock(side_effect=lambda info: info))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))
    call_pick1 = SimpleNamespace(data=pick_btn.callback_data, from_user=SimpleNamespace(id=202), message=_sim_msg(uid=202), answer=AsyncMock())
    await mf_h.cb_pick_track(call_pick1, st)
    card_kb1 = call_pick1.message.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(card_kb1)
    card_cbs = [b.callback_data for r in card_kb1.inline_keyboard for b in r]
    assert any(cb.startswith("mf:t:dl:") for cb in card_cbs)
    assert any(cb.startswith("mf:t:lyr:") for cb in card_cbs)
    assert any(cb.startswith("mf:t:prev:") for cb in card_cbs)
    assert "دانلود مجدد" not in " ".join(b.text for r in card_kb1.inline_keyboard for b in r)

    # Simulate a second search overwriting state['last_query']; old card's token still downloads Taghdir!
    await st.update_data(last_query="Other Artist - Other Song")
    tok1_dl_cb = [cb for cb in card_cbs if cb.startswith("mf:t:dl:")][0]
    dl_seen = []
    async def fake_fetch(msg, uid, query, **kw):
        dl_seen.append((query, kw.get("preferred_url")))
        return True
    monkeypatch.setattr(mf_h, "_fetch_and_send_audio", fake_fetch)
    call_dl1 = SimpleNamespace(data=tok1_dl_cb, from_user=SimpleNamespace(id=202), message=_sim_msg(uid=202), answer=AsyncMock())
    await mf_h.cb_tokenized_track_action(call_dl1, st)
    assert dl_seen == [("Shadmehr Aghili - Taghdir", "https://music.youtube.com/watch?v=Ydjm5Y4IS5I")]


async def test_ytsearch_fallback_only_when_fewer_than_two_hits(monkeypatch):
    monkeypatch.setattr(mf_s, "_search_ytmusic", AsyncMock(return_value=[]))
    monkeypatch.setattr(mf_s, "_search_itunes_many", AsyncMock(return_value=[]))
    monkeypatch.setattr(mf_s, "_search_deezer_many", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        mf_s,
        "_ytsearch_flat_blocking",
        lambda q, lim=5: [
            {"title": "Morgh-e Sahar", "artist": "Shajarian", "duration_sec": 273, "video_id": "3Q16DE_YQSQ", "source_url": "https://music.youtube.com/watch?v=3Q16DE_YQSQ", "links": {"youtube_music": "https://music.youtube.com/watch?v=3Q16DE_YQSQ"}, "_source": "yt_flat"},
            {"title": "Morgh-e Sahar Live", "artist": "Shajarian", "duration_sec": 300, "video_id": "LIVE1234567", "source_url": "https://music.youtube.com/watch?v=LIVE1234567", "links": {"youtube_music": "https://music.youtube.com/watch?v=LIVE1234567"}, "_source": "yt_flat"},
        ],
    )
    hits = await mf_s.search_tracks("مرغ سحر شجریان")
    assert len(hits) == 2 and hits[0]["title"] == "Morgh-e Sahar"


async def test_lrclib_lyrics_and_synced_lrc_callback(monkeypatch):
    synced_lrc = "[00:01.00] Line one\n[00:05.00] Line two"
    plain_lyr = "Line one\nLine two"

    def route(method, url, **kw):
        if "lrclib.net/api/get" in url:
            return _FakeResp(404)
        return _FakeResp(200, json_data=[
            {"trackName": "Taghdir", "artistName": "Shadmehr Aghili", "duration": 282, "plainLyrics": plain_lyr, "syncedLyrics": synced_lrc},
            {"trackName": "Taghdir", "artistName": "Shadmehr Aghili", "duration": 400, "plainLyrics": "Wrong", "syncedLyrics": ""},
        ])

    monkeypatch.setattr(mf_s, "http_session", lambda *a, **kw: _FakeSessionCtx(route))
    lyr = await mf_s.fetch_lyrics("تقدیر", "شادمهر", duration=281)
    assert lyr and lyr["plain"] == plain_lyr and lyr["synced"] == synced_lrc

    tok = mf_h._register_track_entry(303, {"title": "Taghdir", "artist": "Shadmehr Aghili", "duration_sec": 281}, "Shadmehr Aghili - Taghdir")
    m = _sim_msg(uid=303)
    call_lyr = SimpleNamespace(data=f"mf:t:lyr:{tok}", from_user=SimpleNamespace(id=303), message=m, answer=AsyncMock())
    await mf_h.cb_tokenized_track_action(call_lyr, _SimState())
    body = m.answer.await_args.args[0]
    _assert_no_nested_blockquote(body)
    assert "<blockquote expandable>" in body and "Line one" in body
    lrc_kb = m.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(lrc_kb)
    assert lrc_kb.inline_keyboard[0][0].callback_data == f"mf:lrc:{tok}"

    # Download .lrc file callback
    m_lrc = _sim_msg(uid=303)
    call_lrc = SimpleNamespace(data=f"mf:lrc:{tok}", from_user=SimpleNamespace(id=303), message=m_lrc, answer=AsyncMock())
    await mf_h.cb_send_synced_lrc(call_lrc)
    assert m_lrc.answer_document.await_count == 1
    doc_arg = m_lrc.answer_document.await_args.kwargs.get("document") or m_lrc.answer_document.await_args.args[0]
    assert doc_arg.filename.endswith(".lrc")


async def test_direct_music_link_resolver_skips_download_and_shazam(tmp_path, monkeypatch):
    spotify_html = (
        '<html><head>'
        '<meta property="og:title" content="Blinding Lights">'
        '<meta property="og:description" content="The Weeknd · Song · 2020">'
        '<meta property="og:image" content="https://i.scdn.co/image/cover">'
        '</head></html>'
    )

    def route(method, url, **kw):
        if "open.spotify.com/track/" in url:
            return _FakeResp(200, text_data=spotify_html, url=url)
        if "itunes.apple.com/lookup" in url:
            return _FakeResp(200, json_data={"results": [{"trackName": "Halo", "artistName": "Beyonce", "collectionName": "I Am", "releaseDate": "2008-11-12", "trackTimeMillis": 261000, "previewUrl": "https://p/h.m4a", "artworkUrl100": "https://img/100x100bb.jpg", "trackViewUrl": "https://music.apple.com/us/album/halo/1"}]})
        if "api.deezer.com/track/555" in url:
            return _FakeResp(200, json_data={"title": "Starboy", "artist": {"name": "The Weeknd"}, "album": {"title": "Starboy", "cover_xl": "https://dz/xl.jpg"}, "duration": 230, "preview": "https://dz/p.mp3", "link": "https://www.deezer.com/track/555", "release_date": "2016-09-22"})
        if "soundcloud.com/oembed" in url:
            return _FakeResp(200, json_data={"title": "Night Call by Kavinsky", "author_name": "Kavinsky", "thumbnail_url": "https://sc/t.jpg"})
        if "youtube.com/oembed" in url:
            return _FakeResp(200, json_data={"title": "Taghdir", "author_name": "Shadmehr Aghili - Topic", "thumbnail_url": "https://yt/t.jpg"})
        return _FakeResp(404)

    monkeypatch.setattr(mf_s, "http_session", lambda *a, **kw: _FakeSessionCtx(route))
    monkeypatch.setattr(mf_s, "search_tracks", AsyncMock(return_value=[{
        "title": "Blinding Lights", "artist": "The Weeknd", "video_id": "4NRXx6U8ABQ",
        "source_url": "https://music.youtube.com/watch?v=4NRXx6U8ABQ", "preview_url": "https://prev/bl.mp3",
        "links": {"youtube_music": "https://music.youtube.com/watch?v=4NRXx6U8ABQ"},
    }]))

    sp = await mf_s.resolve_music_link("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b")
    assert sp and sp["title"] == "Blinding Lights" and sp["artist"] == "The Weeknd" and sp["year"] == "2020" and sp["video_id"] == "4NRXx6U8ABQ"

    am = await mf_s.resolve_music_link("https://music.apple.com/us/album/halo/296013627?i=296013630")
    assert am and am["artist"] == "Beyonce" and am["preview_url"]

    dz = await mf_s.resolve_music_link("https://www.deezer.com/track/555")
    assert dz and dz["title"] == "Starboy" and dz["artist"] == "The Weeknd"

    sc = await mf_s.resolve_music_link("https://soundcloud.com/kavinsky/night-call")
    assert sc and sc["title"] == "Night Call" and sc["source_url"] == "https://soundcloud.com/kavinsky/night-call"

    yt = await mf_s.resolve_music_link("https://music.youtube.com/watch?v=Ydjm5Y4IS5I")
    assert yt and yt["artist"] == "Shadmehr Aghili" and yt["video_id"] == "Ydjm5Y4IS5I"

    # Handler must NOT call dl_service.download, ff_service.download_file, or service.recognize on Spotify/Deezer links!
    dl_spy = AsyncMock()
    ff_spy = AsyncMock()
    sh_spy = AsyncMock()
    monkeypatch.setattr(mf_h.dl_service, "download", dl_spy)
    monkeypatch.setattr(mf_h.ff_service, "download_file", ff_spy)
    monkeypatch.setattr(mf_s, "recognize", sh_spy)
    monkeypatch.setattr(mf_s, "enrich_links", AsyncMock(side_effect=lambda info: info))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))

    m = _sim_msg("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b", uid=404)
    await mf_h.handle_text_or_link(m, _SimState(mf_h.MusicSG.waiting))
    assert dl_spy.await_count == 0 and ff_spy.await_count == 0 and sh_spy.await_count == 0
    assert "The Weeknd" in m.answer.await_args.args[0]
    _assert_neutral_inline(m.answer.await_args.kwargs["reply_markup"])


async def test_send_path_duration_send_cached_caption_and_id3_tags(tmp_path):
    from mutagen.id3 import ID3

    wav = _make_wav(tmp_path / "tone.wav", dur=2.1)
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (640, 640), (30, 80, 140)).save(cover, "JPEG")
    info = {
        "title": "Nava", "artist": "Chanteh", "album": "Single", "year": "2026",
        "genre": "Persian Pop", "lyrics_plain": "شعر نمونه\nبیت دوم",
    }
    mp3, thumb = await mf_s.ensure_mp3_with_cover(wav, tmp_path / "out", info=info, cover_path=cover)
    tags = ID3(str(mp3))
    assert str(tags["TCON"]) == "Persian Pop"
    assert any(k.startswith("USLT") and "شعر نمونه" in str(tags[k]) for k in tags.keys())
    assert thumb is not None and thumb.exists()

    m = _sim_msg(uid=505)
    await tg_files.send_path(m, mp3, kind="audio", title="Nava", performer="Chanteh", caption="test cap")
    assert m.answer_audio.await_args.kwargs.get("duration") == 2

    kb = InlineKeyboardMarkup(inline_keyboard=[[mf_h.InlineKeyboardButton(text="X", callback_data="x:1")]])
    m2 = _sim_msg(uid=505)
    await tg_files.send_cached(m2, "FID_99", "audio", caption="kept cap", reply_markup=kb)
    assert "kept cap" in m2.answer_audio.await_args.kwargs["caption"]
    assert m2.answer_audio.await_args.kwargs["reply_markup"] is kb


async def test_shazam_parallel_max_skew_and_tinyasr_lyrics_fallback(tmp_path, monkeypatch):
    wav = _make_wav(tmp_path / "long_clip.wav", dur=30.0)
    seen_skews: list[tuple[str, float | None]] = []

    class SkewShazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def recognize(self, path, proxy=None, max_skew=None):
            name = Path(path).name
            seen_skews.append((name, max_skew))
            if "slowdown" in name:
                return {"track": {"title": "NightcoreHit", "subtitle": "DJ", "url": "https://shazam.com/t/1"}}
            return {}

    monkeypatch.setattr(mf_s, "_create_shazam", lambda _p: (SkewShazam(), None))
    monkeypatch.setattr(mf_s, "_try_gtcrn_sample", AsyncMock(return_value=None))
    res = await mf_s.recognize(wav, tmp_path / "rec1")
    assert res and res["title"] == "NightcoreHit"
    assert "GTCRN" not in res["match_note"] and "Chromaprint" not in res["match_note"]
    assert any(name == "sample.wav" and skew == 0.005 for name, skew in seen_skews)
    assert any(name == "sample_slowdown.wav" and skew is None for name, skew in seen_skews)

    # Lyrics fallback uses transcribe_rich() (works with TinyASR too!)
    from modules.voice_to_text import service as vt_s
    monkeypatch.setattr(vt_s, "transcribe_rich", AsyncMock(return_value={"text": "سلام به خورشید زیبا در صبح روشن", "language": "fa"}))
    monkeypatch.setattr(mf_s, "search_by_text", AsyncMock(return_value={"title": "Sobh", "artist": "Artist"}))
    short = _make_wav(tmp_path / "short.wav", dur=5.0)
    lyr_res = await mf_s._lyrics_whisper_fallback(short, tmp_path / "rec_lyr")
    assert lyr_res and lyr_res["title"] == "Sobh" and lyr_res["match_note"] == "تشخیص از متن خوانده‌شده"


def test_screenshot_ocr_strips_player_chrome(monkeypatch):
    from modules.converter import service as conv_s
    monkeypatch.setattr(
        conv_s,
        "ocr_image_to_text",
        lambda _p: "9:41  100% 5G\nSpotify\nPlaying from Favorites\nBlinding Lights\nThe Weeknd\nLyrics\nUp Next",
    )
    assert mf_s.extract_song_query_from_image(Path("dummy.png")) == "Blinding Lights The Weeknd"


async def test_core_music_command_quick_actions_help_and_ctx_goto(tmp_path, monkeypatch):
    db.set_path(tmp_path / "core.db")
    await db.init_db()

    # /music <query> forwards query directly to music_finder.handle_text_or_link
    called = []
    with monkeypatch.context() as mp:
        mp.setattr(mf_h, "open_tool", AsyncMock())
        mp.setattr(mf_h, "handle_text_or_link", AsyncMock(side_effect=lambda msg, st: called.append(msg.text)))
        st = _SimState()
        m = _sim_msg("/music شادمهر تقدیر", uid=707)
        await core_h.cmd_feature(m, st, CommandObject(command="music", args="شادمهر تقدیر"))
        assert called == ["شادمهر تقدیر"]

        # ch آهنگ <query> forwards args instead of dropping them
        m_ch = _sim_msg("ch آهنگ مرغ سحر شجریان", uid=707)
        await core_h._run_quick_query(m_ch, st, "آهنگ مرغ سحر شجریان")
        assert called[-1] == "مرغ سحر شجریان"

        # Quick action markup includes neutral Music button
        qm = core_h._quick_action_markup("تقدیر", 707)
        _assert_neutral_inline(qm)
        assert any("ch:act:" in (b.callback_data or "") and b.callback_data.endswith(":music") for r in qm.inline_keyboard for b in r)

        # /help reflects Official Trailers Hub (no stale episode download copy)
        m_help = _sim_msg("/help", uid=707)
        await core_h.cmd_help(m_help, st)
        help_txt = m_help.answer.await_args.args[0]
        assert "تریلر" in help_txt and "دریافت از بهترین منبع" not in help_txt

        # cb_ctx_goto_tool sets from_user to clicking user in private chat
        seen_from = []
        mp.setattr(mf_h, "open_tool", AsyncMock(side_effect=lambda msg, _st: seen_from.append(msg.from_user.id)))
        bot_msg = _sim_msg("", uid=999999, chat_type="private")
        call = SimpleNamespace(data="ctx:goto:music_finder", from_user=SimpleNamespace(id=707, is_bot=False), message=bot_msg, bot=SimpleNamespace(), answer=AsyncMock())
        await core_h.cb_ctx_goto_tool(call, st)
        assert seen_from == [707]

        # /music reply-to-voice routes to handle_media
        media_called = []
        mp.setattr(mf_h, "handle_media", AsyncMock(side_effect=lambda msg, _st: media_called.append(bool(msg.voice))))
        m_rep = _sim_msg("/music", uid=707)
        m_rep.reply_to_message = SimpleNamespace(voice=SimpleNamespace(file_unique_id="V_REP"), text=None, caption=None)
        await core_h.cmd_feature(m_rep, st, CommandObject(command="music", args=""))
        assert media_called == [True]

    # Local DSP FileTooBig displays settings.limit_bypass_max_file_mb (not hardcoded 500)
    monkeypatch.setattr(mf_s, "transform_audio_local", AsyncMock(side_effect=tg_files.FileTooBig(600 * 1024 * 1024)))
    monkeypatch.setattr(mf_h, "settings", SimpleNamespace(**{**config.settings.__dict__, "limit_bypass_max_file_mb": 350}))
    m_dsp = _sim_msg(uid=707)
    call_dsp = SimpleNamespace(from_user=SimpleNamespace(id=707), message=m_dsp, answer=AsyncMock())
    status_dummy = SimpleNamespace(advance=AsyncMock())
    await mf_h._process_dsp(call_dsp, 707, status_dummy, str(tmp_path / "x.wav"), tmp_path / "out", "slowed", "remix", "x.wav")
    dsp_err = m_dsp.answer.await_args.args[0]
    assert "350" in dsp_err and "MB" in dsp_err and "500" not in dsp_err and "۵۰۰" not in dsp_err

    # Text search cleans up stale workdir from prior voice recognition
    stale_wd = tmp_path / "stale_music_wd"
    stale_wd.mkdir()
    (stale_wd / "old.wav").write_bytes(b"OLD")
    st_clean = _SimState(mf_h.MusicSG.waiting, {"workdir": str(stale_wd), "dsp_src": str(stale_wd / "old.wav")})
    monkeypatch.setattr(mf_s, "search_tracks", AsyncMock(return_value=[]))
    await mf_h.handle_text_or_link(_sim_msg("zzz unknown song", uid=707), st_clean)
    assert not stale_wd.exists()

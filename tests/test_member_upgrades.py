"""Simulated-member & edge-case tests for upgraded Chanteh flows (all 8 existing modules + core)."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from PIL import Image, ImageOps

from core import config, handlers as core_h
from core.keyboards import BTN_BACK, BTN_PREV, TOOL_LABELS
from core.middlewares import ErrorMiddleware
from database import db
from modules.archiver import handler as arch_h, service as arch_s
from modules.converter import handler as conv_h, service as conv_s
from modules.downloader import handler as dl_h, service as dl_s
from modules.file_fetcher import handler as ff_h, service as ff_s
from modules.music_finder import handler as mf_h, service as mf_s
from modules.qrcode_tool import handler as qr_h, service as qr_s
from modules.translator import handler as tr_h, service as tr_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from utils import http as http_u, temp_cleaner, tg_files


def ffmpeg(*args):
    subprocess.run([config.tool("ffmpeg"), "-y", "-loglevel", "error", *args], check=True)


@pytest.fixture
async def tmpdb(tmp_path):
    db.set_path(tmp_path / "upg.db")
    await db.init_db()


class SimState:
    """Minimal FSMContext mock that tracks current state string and data."""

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


def sim_msg(text="", uid=101, doc_name=None):
    status = SimpleNamespace(delete=AsyncMock())
    doc = SimpleNamespace(file_name=doc_name, file_size=100, file_unique_id="D9") if doc_name else None
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=uid, username="member", full_name="Member"),
        bot=SimpleNamespace(download=AsyncMock()),
        document=doc,
        photo=None, video=None, audio=None, voice=None, animation=None, video_note=None,
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO")])),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD"))),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC"))),
    )


# ---------------- utils: http, temp_cleaner, tg_files, middleware ----------------

async def test_http_proxy_helpers():
    assert http_u.is_local_url("http://127.0.0.1:8080/f")
    assert http_u.is_local_url("http://localhost/test")
    assert not http_u.is_local_url("https://api.telegram.org")
    assert http_u.is_socks_proxy("socks5://127.0.0.1:2080")
    assert not http_u.is_socks_proxy("http://127.0.0.1:8080")
    assert http_u.build_connector("http://127.0.0.1:8080") is None
    conn = http_u.build_connector("socks5://127.0.0.1:2080")
    assert conn is not None
    await conn.close()


def test_temp_cleaner_removes_stale_nested_workdirs(tmp_path):
    (tmp_path / ".gitkeep").write_text("")
    stale_job = tmp_path / "42" / "job_old"
    stale_job.mkdir(parents=True)
    stale_file = stale_job / "in.bin"
    stale_file.write_bytes(b"123")
    old_t = time.time() - 7200
    os.utime(stale_file, (old_t, old_t))
    os.utime(stale_job, (old_t, old_t))

    fresh_job = tmp_path / "99" / "job_new"
    fresh_job.mkdir(parents=True)
    (fresh_job / "cur.bin").write_bytes(b"abc")

    removed = temp_cleaner.clean_once(tmp_path, max_age=3600)
    assert removed == 1
    assert not stale_job.exists()
    assert not (tmp_path / "42").exists()  # empty parent user dir cleaned
    assert fresh_job.exists()
    assert (tmp_path / ".gitkeep").exists()


async def test_tg_files_safety_and_photo_fallback(tmp_path):
    assert tg_files.safe_name("CON.txt") == "_CON.txt"
    long_name = "a" * 200 + ".docx"
    safe = tg_files.safe_name(long_name)
    assert len(safe) <= 140 and safe.endswith(".docx")

    # HTML-safe truncation must not leave an unclosed '<'
    truncated = tg_files.with_signature("<b>" + "x" * 980 + "<code>abc</code>", max_len=1024)
    assert len(truncated) <= 1024
    assert truncated.count("<") == truncated.count(">")

    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    m = sim_msg()
    with pytest.raises(ValueError, match="empty_file"):
        await tg_files.send_path(m, empty)

    img = tmp_path / "pic.png"
    img.write_bytes(b"PNGDATA")
    m.answer_photo = AsyncMock(side_effect=RuntimeError("PHOTO_INVALID_DIMENSIONS"))
    fid, ftype = await tg_files.send_path(m, img, kind="photo")
    assert fid == "DOC" and ftype == "document"


async def test_error_middleware_notifies_callback_query():
    mw = ErrorMiddleware()
    cb = SimpleNamespace(answer=AsyncMock())
    upd = SimpleNamespace(message=None, callback_query=cb)

    async def boom(event, data):
        raise RuntimeError("boom")

    # Patch isinstance check by subclassing Update? Simpler: test Update with model_construct
    real_upd = Update.model_construct(update_id=1, message=None, callback_query=cb)
    res = await mw(boom, real_upd, {})
    assert res is None
    cb.answer.assert_awaited_once()
    assert cb.answer.await_args.kwargs.get("show_alert") is True


# ---------------- step-back navigation & workdir cleanup ----------------

async def test_step_back_and_workdir_cleanup(tmp_path):
    # Ensure all routers/back handlers are imported
    st = SimState()

    # Auto-Detect Downloader: open -> enters link state directly -> Back returns to tools menu
    m = sim_msg(TOOL_LABELS["downloader"])
    await dl_h.open_tool(m, st)
    assert await st.get_state() == dl_h.DownloaderSG.link.state

    await core_h.prev_menu(sim_msg(BTN_PREV), st)
    assert await st.get_state() is None

    # Archiver workdir cleaned on Back and Main Menu
    wd = tmp_path / "arch_work"
    wd.mkdir()
    (wd / "a.txt").write_text("hi")
    st2 = SimState(arch_h.ArchSG.collect, {"action": "zip", "workdir": str(wd), "files": [str(wd / "a.txt")]})
    await core_h.prev_menu(sim_msg(BTN_PREV), st2)
    assert not wd.exists()
    assert await st2.get_state() == arch_h.ArchSG.action.state

    wd2 = tmp_path / "arch_work2"
    wd2.mkdir()
    st3 = SimState(arch_h.ArchSG.collect, {"action": "zip", "workdir": str(wd2)})
    await core_h.back(sim_msg(BTN_BACK), st3)
    assert not wd2.exists() and await st3.get_state() is None


# ---------------- downloader upgrades ----------------

async def test_downloader_regional_domains_friendly_errors_and_stale_cache(tmpdb, monkeypatch):
    assert dl_s.detect_platform("https://uk.pinterest.com/pin/123/") == "pinterest"
    assert dl_s.detect_platform("https://www.pinterest.de/pin/123/") == "pinterest"
    assert dl_s.detect_platform("https://notpinterest.com/x") is None
    assert dl_s.detect_platform("https://snd.sc/abc") == "soundcloud"
    assert "خصوصی" in dl_s.friendly_error(RuntimeError("Private video. Sign in if you've been granted access"))

    # Auto-detect Instagram link directly -> shows Instagram tailored inline menu
    from modules.downloader import resolver

    monkeypatch.setattr(resolver, "analyze", AsyncMock(return_value=resolver.LinkInfo("https://www.instagram.com/reel/abc/", "instagram", "video")))
    m_ig = sim_msg("https://www.instagram.com/reel/abc/")
    await dl_h.handle_link(m_ig, SimState(dl_h.DownloaderSG.link))
    reply = m_ig.answer.await_args_list[-1].args[0]
    assert "Instagram" in reply

    # Stale cache entry is automatically deleted and re-downloaded
    url = "https://youtu.be/dQw4w9WgXcQ"
    key = dl_s.cache_key("youtube", "720", url)
    await db.cache_put(key, "EXPIRED_FID|video", "video")

    async def fake_download(u, p, c, workdir, **kw):
        workdir.mkdir(parents=True, exist_ok=True)
        f = workdir / "ok.mp4"
        f.write_bytes(b"12345")
        return [f]

    monkeypatch.setattr(dl_h.service, "download", fake_download)
    m_retry = sim_msg(url)
    # First answer_video fails (stale file_id), second succeeds (fresh upload)
    m_retry.answer_video = AsyncMock(side_effect=[
        RuntimeError("Bad Request: wrong file identifier"),
        SimpleNamespace(video=SimpleNamespace(file_id="NEW_VID")),
    ])
    await dl_h._process_url(m_retry, SimState(dl_h.DownloaderSG.link), url, "youtube", "720")
    assert m_retry.answer_video.await_count == 2
    assert await db.cache_get(key) == "NEW_VID|video"


# ---------------- file_fetcher upgrades ----------------

async def test_file_fetcher_double_tap_guard_and_input_kb(tmp_path, monkeypatch):
    # Inline hub_inline_kb contains OS selector, ClamAV scan toggle, and ABDM
    ikb_texts = [b.text for row in ff_h.hub_inline_kb("windows", False).inline_keyboard for b in row]
    assert any("Windows" in t for t in ikb_texts) and ff_h.SCAN_OFF in ikb_texts

    downloads = []

    async def fake_dl(url, workdir, **kw):
        downloads.append(url)
        workdir.mkdir(parents=True, exist_ok=True)
        p = workdir / "app.exe"
        p.write_bytes(b"EXE")
        return p

    monkeypatch.setattr(ff_s, "download_file", fake_dl)
    st = SimState(ff_h.FetchSG.input, {"plan": [{"url": "https://x.com/app.exe", "name": "app.exe", "size": 3}], "scan": False})
    call_msg = sim_msg()
    call_msg.edit_reply_markup = AsyncMock()
    call = SimpleNamespace(data="ff:go", from_user=SimpleNamespace(id=5), message=call_msg, answer=AsyncMock())

    await ff_h.go(call, st)
    await ff_h.go(call, st)  # rapid second tap must not re-download
    assert len(downloads) == 1
    assert call_msg.answer_document.await_count == 1


# ---------------- converter upgrades ----------------

async def test_converter_rgba_white_bg_and_mp4_reencode(tmp_path):
    # Transparent RGBA PNG -> JPEG must have white background (255,255,255), not black (0,0,0)
    png = tmp_path / "alpha.png"
    Image.new("RGBA", (64, 64), (0, 0, 0, 0)).save(png)
    jpg = (await conv_s.convert("image", png, tmp_path / "o"))[0]
    with Image.open(jpg) as out_im:
        assert out_im.getpixel((10, 10)) == (255, 255, 255)

    assert conv_s.output_kind(Path("a.mp3")) == "audio"
    assert conv_s.output_kind(Path("a.mp4")) == "video"
    assert conv_s.output_kind(Path("a.pdf")) == "document"

    # Re-encoding an existing MP4 works cleanly
    mp4 = tmp_path / "in.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4))
    reenc = (await conv_s.convert("video", mp4, tmp_path / "o2"))[0]
    assert reenc.suffix == ".mp4" and reenc.stat().st_size > 0


# ---------------- archiver upgrades ----------------

async def test_archiver_encrypted_and_same_stem_merge(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "secret.txt").write_text("top secret")
    enc = tmp_path / "locked.7z"
    subprocess.run([config.tool("7z"), "a", "-t7z", "-p1234", str(enc), str(src / "secret.txt")], check=True, stdout=subprocess.DEVNULL)

    with pytest.raises(arch_s.EncryptedArchive):
        await arch_s.extract(enc, tmp_path / "ex")

    # Merging two archives with identical stem ("dup.zip" & "dup.7z") keeps BOTH files
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    (d1 / "one.txt").write_text("1")
    (d2 / "two.txt").write_text("2")
    a1 = await arch_s.make_archive([d1 / "one.txt"], tmp_path / "in" / "dup", "zip")
    a2 = await arch_s.make_archive([d2 / "two.txt"], tmp_path / "in" / "dup", "7z")
    merged = await arch_s.merge_or_convert([a1, a2], tmp_path / "mw", "zip", "out")
    extracted = await arch_s.extract(merged, tmp_path / "chk")
    assert sorted(p.name for p in extracted) == ["one.txt", "two.txt"]


# ---------------- music_finder upgrades ----------------

async def test_music_finder_two_pass_recognition(tmp_path, monkeypatch):
    # 25s clip: pass 1 (0..15s) returns no match, pass 2 (20..25s) matches!
    clip = tmp_path / "long.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=25", str(clip))

    seen_files = []

    class TwoPassShazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def recognize(self, path, proxy=None):
            seen_files.append(Path(path).name)
            if len(seen_files) == 1:
                return {"matches": []}
            return {"track": {"title": "ChorusHit", "subtitle": "Band", "sections": []}}

    import shazamio
    monkeypatch.setattr(shazamio, "Shazam", TwoPassShazam)
    monkeypatch.setattr(mf_s, "settings", SimpleNamespace(proxy_url=""))
    res = await mf_s.recognize(clip, tmp_path / "rec")
    assert len(seen_files) == 2 and seen_files[0] == "sample.wav"
    assert res and res["title"] == "ChorusHit"


# ---------------- qrcode_tool upgrades ----------------

async def test_qr_inverted_dark_mode_and_oversized_payload(tmp_path):
    # Dark-mode inverted QR (white on black) must decode accurately
    png = qr_s.generate_qr("DARK-MODE-QR", tmp_path, "orig.png")
    inv = tmp_path / "inverted.png"
    with Image.open(png) as im:
        ImageOps.invert(im.convert("RGB")).save(inv)
    assert "DARK-MODE-QR" in qr_s.decode_qr(inv)

    # Oversized text gives clear Persian message in handler
    m = sim_msg("آ" * 2000)  # 4000 UTF-8 bytes > MAX_QR_BYTES
    await qr_h.make_qr(m, SimState(qr_h.QRSG.wait_text))
    assert "طولانی" in m.answer.await_args.args[0]


# ---------------- voice_to_text & translator upgrades ----------------

async def test_voice_html_overflow_falls_back_to_txt(tmp_path, monkeypatch):
    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "v.ogg"
        p.write_bytes(b"x")
        return p

    monkeypatch.setattr(vt_h, "save_incoming", fake_save)
    # 1000 '<' chars become 4000 '&lt;' chars after html.escape -> exceeds 4096 with header + signature!
    monkeypatch.setattr(vt_s, "transcribe", AsyncMock(return_value=("<" * 1050, "fa")))
    m = sim_msg()
    m.voice = SimpleNamespace(file_unique_id="V9", file_size=50)
    await vt_h.handle_media(m, SimState(vt_h.VoiceSG.media, {"language": "fa"}))
    assert m.answer_document.await_count == 1
    assert "فارسی" in m.answer_document.await_args.kwargs["caption"]


async def test_translator_socks_fallback_and_empty_file(tmp_path, monkeypatch):
    import deep_translator

    class SocksErrGoogle:
        def __init__(self, **kw):
            pass

        def translate(self, text):
            raise RuntimeError("Missing dependencies for SOCKS support.")

    monkeypatch.setattr(tr_s, "settings", SimpleNamespace(proxy_url="socks5://127.0.0.1:2080"))
    monkeypatch.setattr(deep_translator, "GoogleTranslator", SocksErrGoogle)
    monkeypatch.setattr(tr_s, "google_translate_via_socks_sync", lambda chunk, tgt, p: f"SOCKS:{tgt}:{chunk}")
    assert await tr_s.translate_text("hello", "fa") == "SOCKS:fa:hello"

    # Empty .txt file reports cleanly
    empty_txt = tmp_path / "blank.txt"
    empty_txt.write_text("   \n  ", encoding="utf-8")
    with pytest.raises(ValueError, match="empty_file"):
        await tr_s.translate_file(empty_txt, tmp_path / "o", "fa")


# ---------------- iterative cycle: voice completeness, explicit media options, translator integrity ----------------

def test_voice_completeness_recovers_clipped_sentences_and_preserves_pauses(tmp_path, monkeypatch):
    # Create a 12-second silent/tone WAV so _wav_duration == 12.0s
    wav = tmp_path / "long.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-ar", "16000", "-ac", "1", str(wav))

    seen_kwargs = []

    class ClippingModel:
        def transcribe(self, path, language=None, vad_filter=False, vad_parameters=None, condition_on_previous_text=True):
            seen_kwargs.append((vad_filter, vad_parameters, condition_on_previous_text))
            if vad_filter:
                # Simulates VAD clipping the last 2 sentences (stops at 3.0s of 12.0s)
                return [SimpleNamespace(text="جمله اول.", start=0.0, end=3.0)], SimpleNamespace(language="fa", duration=12.0)
            # Full pass recovers all 3 sentences including pause break (>=1.2s)
            return [
                SimpleNamespace(text="جمله اول.", start=0.0, end=3.0),
                SimpleNamespace(text="جمله دوم ادامه دارد.", start=3.4, end=7.0),
                SimpleNamespace(text="جمله سوم کامل است.", start=8.5, end=11.8),
            ], SimpleNamespace(language="fa", duration=12.0)

    monkeypatch.setattr(vt_s, "get_model", lambda: ClippingModel())
    text, lang = vt_s._transcribe_blocking(wav, "fa")
    assert lang == "fa"
    assert "جمله اول." in text and "جمله دوم ادامه دارد." in text and "جمله سوم کامل است." in text
    assert "\nجمله سوم کامل است." in text  # 1.5s pause preserved as newline
    assert seen_kwargs[0][2] is False  # condition_on_previous_text=False passed
    assert seen_kwargs[0][1] == vt_s.GENTLE_VAD_PARAMS
    assert vt_s._looks_repetitive(" ".join(["سلام دنیا"] * 6))
    assert not vt_s._looks_repetitive("جمله اول است. جمله دوم هم کاملاً متفاوت است.")


async def test_downloader_strict_output_filtering_and_music_video_option(tmpdb, tmp_path, monkeypatch):
    # Audio-only request must NEVER return unsolicited video/thumbnails
    d = tmp_path / "dl"
    d.mkdir()
    (d / "clip.mp3").write_bytes(b"MP3")
    (d / "clip.jpg").write_bytes(b"THUMB")
    (d / "clip.mp4").write_bytes(b"VID")
    (d / "clip.info.json").write_text("{}")
    assert [p.name for p in dl_s._filter_requested_outputs(list(d.iterdir()), "mp3")] == ["clip.mp3"]

    # Video request drops same-stem thumbnail & sidecar JSON
    d2 = tmp_path / "dl2"
    d2.mkdir()
    (d2 / "reel.mp4").write_bytes(b"MP4")
    (d2 / "reel.webp").write_bytes(b"THUMB")
    (d2 / "reel.part").write_bytes(b"PART")
    assert [p.name for p in dl_s._filter_requested_outputs(list(d2.iterdir()), "720")] == ["reel.mp4"]

    # Music finder exposes explicit user-chosen MP3, Music Video, Remix & AI buttons
    kb = mf_h._dl_kb().inline_keyboard
    callbacks = [btn.callback_data for row in kb for btn in row]
    assert callbacks == ["mf:dl", "mf:vid", "mf:remix", "mf:ai"]

    seen_calls = []

    async def fake_dl_query(query, workdir, code="mp3"):
        seen_calls.append((query, code))
        workdir.mkdir(parents=True, exist_ok=True)
        out = workdir / ("mv.mp4" if code != "mp3" else "song.mp3")
        out.write_bytes(b"DATA")
        return [out]

    monkeypatch.setattr(mf_h.dl_service, "download_query", fake_dl_query)
    st = SimState(mf_h.MusicSG.waiting, {"last_query": "Artist - Hit"})
    cmsg = sim_msg()
    call = SimpleNamespace(data="mf:vid", from_user=SimpleNamespace(id=7), message=cmsg, answer=AsyncMock())
    await mf_h.download_music_video(call, st)
    assert seen_calls == [("Artist - Hit", "720")]
    assert cmsg.answer_video.await_count == 1
    assert cmsg.answer_audio.await_count == 0  # never sends unsolicited audio


def test_translator_persian_chunking_paragraphs_and_merged_docx_cells(tmp_path, monkeypatch):
    from docx import Document

    # Persian question-mark split keeps '؟' attached to chunk 1, never leading chunk 2
    s = "این یک جمله آزمایشی فارسی است؟ " * 8
    chunks = tr_s.chunk_text(s, limit=90)
    assert len(chunks) >= 2
    assert chunks[0].endswith("؟")
    assert not chunks[1].startswith("؟")

    # Multi-paragraph layout preserved & merged table cell translated only once
    calls = []

    def fake_chunk(c, tgt):
        calls.append(c)
        return f"T:{c}"

    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", fake_chunk)
    multi = tr_s._translate_text_blocking("پاراگراف اول.\n\nپاراگراف دوم.", "en")
    assert multi == "T:پاراگراف اول.\n\nT:پاراگراف دوم."

    calls.clear()
    src = tmp_path / "merged.docx"
    doc = Document()
    tbl = doc.add_table(rows=1, cols=2)
    merged_cell = tbl.cell(0, 0).merge(tbl.cell(0, 1))
    merged_cell.text = "Shared cell"
    doc.save(src)

    out = tr_s._translate_docx_blocking(src, tmp_path / "out.docx", "fa")
    assert calls == ["Shared cell"]  # translated exactly once despite merged span
    assert Document(out).tables[0].cell(0, 0).text == "T:Shared cell"


# ---------------- cycle 2: optional .txt export, multi-image PDF, mixed carousel picker, QR Wi-Fi ----------------

async def test_voice_optional_txt_export_button_on_demand(tmp_path, monkeypatch):
    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "meeting.ogg"
        p.write_bytes(b"O")
        return p

    monkeypatch.setattr(vt_h, "save_incoming", fake_save)
    monkeypatch.setattr(vt_s, "transcribe", AsyncMock(return_value=("جمله اول کامل. جمله دوم کامل.", "fa")))

    st = SimState(vt_h.VoiceSG.media, {"language": "fa"})
    m = sim_msg()
    m.voice = SimpleNamespace(file_unique_id="V10", file_size=50)
    await vt_h.handle_media(m, st)
    # Short transcript sends chat message with optional export button — NO unsolicited .txt file
    assert m.answer_document.await_count == 0
    kb = m.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert kb[0][0].callback_data == "vt:txt"

    # Clicking the explicit button exports the full .txt file on demand
    cmsg = sim_msg()
    call = SimpleNamespace(data="vt:txt", from_user=SimpleNamespace(id=101), message=cmsg, answer=AsyncMock())
    await vt_h.export_transcript_txt(call, st)
    assert cmsg.answer_document.await_count == 1
    assert "کلمه" in cmsg.answer_document.await_args.kwargs["caption"]


async def test_converter_multi_image_to_single_pdf_and_back_cleanup(tmp_path, monkeypatch):
    # Direct service test: 2 images -> 1 two-page PDF
    i1, i2 = tmp_path / "p1.png", tmp_path / "p2.png"
    Image.new("RGBA", (120, 80), (255, 0, 0, 128)).save(i1)
    Image.new("RGB", (120, 80), "blue").save(i2)
    pdf = await conv_s.images_to_pdf([i1, i2], tmp_path / "combined.pdf")
    assert pdf.read_bytes().startswith(b"%PDF")
    assert conv_s.pdf_page_count(pdf) == 2

    # Simulated member flow: send 2 photos -> press DONE_PDF -> receives 1 PDF & cleans workdir
    saved = iter([i1, i2])

    async def fake_save(bot, msg, dest):
        src = next(saved)
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / src.name
        dst.write_bytes(src.read_bytes())
        return dst

    monkeypatch.setattr(conv_h, "save_incoming", fake_save)
    st = SimState(conv_h.ConvertSG.file, {"target": "pdf", "pdf_images": [], "workdir": None})
    for idx in (1, 2):
        pm = sim_msg()
        pm.photo = [SimpleNamespace(file_unique_id=f"P{idx}", file_size=50)]
        await conv_h.handle_file(pm, st)
    assert len(st.data["pdf_images"]) == 2
    wd = Path(st.data["workdir"])
    assert wd.exists()

    done_msg = sim_msg(conv_h.DONE_PDF)
    await conv_h.finish_images_pdf(done_msg, st)
    assert done_msg.answer_document.await_count == 1
    assert "2 تصویر" in done_msg.answer_document.await_args.kwargs["caption"]
    assert not wd.exists()
    assert st.data["pdf_images"] == []


async def test_downloader_mixed_carousel_explicit_choice_no_unsolicited_sends(tmpdb, tmp_path, monkeypatch):
    async def fake_download(url, platform, code, workdir):
        workdir.mkdir(parents=True, exist_ok=True)
        v = workdir / "post_1.mp4"
        p1 = workdir / "post_2.jpg"
        p2 = workdir / "post_3.jpg"
        v.write_bytes(b"VIDDATA")
        p1.write_bytes(b"IMG1")
        p2.write_bytes(b"IMG2")
        return [v, p1, p2]

    monkeypatch.setattr(dl_h.service, "download", fake_download)
    st = SimState(dl_h.DownloaderSG.link, {"platform": "instagram", "code": "1080"})
    m = sim_msg("https://www.instagram.com/p/mixed123/")
    await dl_h._process_url(m, st, "https://www.instagram.com/p/mixed123/", "instagram", "1080")

    # Must NOT send unsolicited files; asks user explicitly
    assert m.answer_video.await_count == 0
    assert m.answer_photo.await_count == 0
    prompt_call = m.answer.await_args
    cbs = [b.callback_data for row in prompt_call.kwargs["reply_markup"].inline_keyboard for b in row]
    assert cbs == ["dl:pick:video", "dl:pick:photo", "dl:pick:all", "dl:pick:cancel"]
    wd = Path(st.data["workdir"])
    assert wd.exists()

    # User chooses ONLY video -> 1 video sent, 0 photos sent, workdir cleaned, double-tap ignored
    cmsg = sim_msg()
    cmsg.edit_reply_markup = AsyncMock()
    call = SimpleNamespace(data="dl:pick:video", from_user=SimpleNamespace(id=101), message=cmsg, answer=AsyncMock())
    await dl_h.pick_mixed_media(call, st)
    assert cmsg.answer_video.await_count == 1
    assert cmsg.answer_photo.await_count == 0
    assert not wd.exists()

    await dl_h.pick_mixed_media(call, st)  # second tap ignored
    assert cmsg.answer_video.await_count == 1


def test_qr_wifi_formatting_and_translator_friendly_errors():
    formatted = qr_h._format_qr_item("WIFI:T:WPA;S:ChantehNet;P:Secret123;;")
    assert "ChantehNet" in formatted and "Secret123" in formatted and "WPA" in formatted
    assert "ChantehNet" in qr_h._format_qr_item("ChantehNet")
    assert "ارتباط" in tr_h._friendly_translate_error(RuntimeError("Connection timed out via proxy"))
    assert "چند دقیقه بعد" in tr_h._friendly_translate_error(RuntimeError("MyMemory quota/empty response"))


# ---------------- cycle 3: speed guards, stickers/30+ formats, naming & emojis ----------------

def test_downloader_speed_options_and_early_size_abort():
    opts = dl_s._ydl_options(Path("x"), "720")
    assert opts["concurrent_fragment_downloads"] == 4
    assert opts["socket_timeout"] <= 20
    assert opts["retries"] <= 2
    assert opts["max_filesize"] == dl_s.MAX_VIDEO_BYTES
    assert "filesize<=45M" in dl_s.format_selector("720")
    assert "filesize<=50M" in dl_s.format_selector("mp3")

    # Early progress hook aborts immediately on oversized 167MB stream instead of wasting minutes
    hook = dl_s._make_progress_hook("720")
    with pytest.raises(tg_files.FileTooBig):
        hook({"status": "downloading", "downloaded_bytes": 2 * 1024 * 1024, "total_bytes_estimate": 167 * 1024 * 1024})
    # Does NOT abort small files
    hook({"status": "downloading", "downloaded_bytes": 2 * 1024 * 1024, "total_bytes": 15 * 1024 * 1024})


async def test_converter_stickers_rich_formats_and_subfmt_navigation(tmp_path):
    # Rich input coverage (>35 extensions across 8 kinds)
    total_exts = sum(len(v) for v in conv_s.EXT_KIND.values())
    assert total_exts >= 35
    assert conv_s.kind_of("sticker.webp") == "image"
    assert conv_s.kind_of("readme.md") == "text"
    assert conv_s.kind_of("note.ogg") == "audio"

    # incoming_info handles Telegram static and video stickers
    m_st = sim_msg()
    m_st.sticker = SimpleNamespace(file_unique_id="S1", file_size=500, is_animated=False, is_video=False)
    assert tg_files.incoming_info(m_st)[1] == "sticker_S1.webp"
    m_vst = sim_msg()
    m_vst.sticker = SimpleNamespace(file_unique_id="S2", file_size=900, is_animated=False, is_video=True)
    assert tg_files.incoming_info(m_vst)[1] == "sticker_S2.webm"

    # Image -> Telegram Sticker (512px WEBP) & WEBP
    src_img = tmp_path / "logo.png"
    Image.new("RGBA", (800, 400), (10, 120, 200, 200)).save(src_img)
    st_out = (await conv_s.convert("image", src_img, tmp_path / "o1", subfmt="sticker"))[0]
    assert st_out.suffix == ".webp"
    with Image.open(st_out) as im:
        assert max(im.size) == 512

    # Audio -> OGG / WAV / M4A
    wav_in = tmp_path / "tone.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(wav_in))
    ogg_out = (await conv_s.convert("mp3", wav_in, tmp_path / "o2", subfmt="ogg"))[0]
    m4a_out = (await conv_s.convert("mp3", wav_in, tmp_path / "o2", subfmt="m4a"))[0]
    assert ogg_out.suffix == ".ogg" and ogg_out.stat().st_size > 0
    assert m4a_out.suffix == ".m4a" and m4a_out.stat().st_size > 0

    # Flat direct format selection + pagination + step-back: target (p0 -> p1 -> p0) -> file -> back -> target
    st = SimState()
    await conv_h.open_tool(sim_msg(conv_h.LABEL), st)
    assert await st.get_state() == conv_h.ConvertSG.target.state and st.data.get("page") == 0
    await conv_h.paginate_targets(sim_msg(conv_h.PAGE_NEXT), st)
    assert st.data.get("page") == 1
    await conv_h.paginate_targets(sim_msg(conv_h.PAGE_PREV), st)
    assert st.data.get("page") == 0
    await conv_h.choose_target(sim_msg(conv_s.TARGETS["sticker"]), st)
    assert await st.get_state() == conv_h.ConvertSG.file.state and st.data["target"] == "sticker"
    await core_h.prev_menu(sim_msg(BTN_PREV), st)
    assert await st.get_state() == conv_h.ConvertSG.target.state


def test_naming_bilingual_slash_and_varied_emojis():
    labels = list(TOOL_LABELS.values())
    assert len(labels) == 10
    # First token of every tool button is a distinct emoji (no repetition)
    first_emojis = [lbl.split()[0] for lbl in labels]
    assert len(set(first_emojis)) == len(labels)
    assert TOOL_LABELS["voice_to_text"] == "🎙 تبدیل متن"
    assert "دانلود عکس و ویدیو" in TOOL_LABELS["downloader"] and "پیدا کردن آهنگ" in TOOL_LABELS["music_finder"]
    assert "MP3 /" in dl_s.Q_MP3
    # Shazam link rendered cleanly in music_finder format_info
    txt = mf_s.format_info({"title": "Song", "artist": "Art", "album": "", "year": "", "shazam_url": "https://shazam.com/t/1"})
    assert "shazam.com/t/1" in txt


async def test_archiver_decluttered_labels_merge_guard_and_targz(tmp_path):
    import tarfile

    # Clean Persian labels with unique non-repetitive emojis across archiver actions
    assert "کاهش حجم" in TOOL_LABELS["archiver"] and "فشرده" in TOOL_LABELS["archiver"]
    action_emojis = [lbl.split()[0] for lbl in arch_h.ACTIONS]
    assert len(set(action_emojis)) == len(arch_h.ACTIONS) and len(arch_h.ACTIONS) == 7
    assert all(len(lbl.split()) >= 2 for lbl in arch_h.ACTIONS)

    # Compound .tar.gz unwraps inner .tar automatically
    src_f = tmp_path / "hello.txt"
    src_f.write_text("from targz", encoding="utf-8")
    tgz = tmp_path / "backup.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(src_f, arcname="hello.txt")
    assert arch_s._clean_stem(tgz) == "backup"
    got = await arch_s.extract(tgz, tmp_path / "ex_tgz")
    assert [p.name for p in got] == ["hello.txt"] and got[0].read_text(encoding="utf-8") == "from targz"

    # Merge flow requires at least 2 archives; 2 archives succeed with summary caption
    a1 = await arch_s.make_archive([src_f], tmp_path / "m" / "one", "zip")
    st = SimState(arch_h.ArchSG.collect, {"action": "merge", "fmt": "zip", "files": [str(a1)], "workdir": str(tmp_path / "mw")})
    m_one = sim_msg(arch_h.DONE)
    await arch_h.finish(m_one, st)
    assert "حداقل ۲" in m_one.answer.await_args.args[0]
    assert m_one.answer_document.await_count == 0

    m_done = sim_msg(arch_h.DONE)
    st.data["files"].append(str(tgz))
    await arch_h.finish(m_done, st)
    assert m_done.answer_document.await_count == 1
    assert "2 آرشیو" in m_done.answer_document.await_args.kwargs["caption"]


async def test_edge_cases_stickers_dash_filename_and_friendly_errors(tmp_path, monkeypatch):
    # Voice-to-text & Music Finder reject stickers immediately without running FFmpeg
    m_st = sim_msg()
    m_st.sticker = SimpleNamespace(file_unique_id="ST", file_size=200, is_animated=False, is_video=False)
    await vt_h.handle_media(m_st, SimState(vt_h.VoiceSG.media, {"language": "fa"}))
    assert "ویس" in m_st.answer.await_args.args[0]

    m_st2 = sim_msg()
    m_st2.sticker = SimpleNamespace(file_unique_id="ST2", file_size=200, is_animated=False, is_video=False)
    await mf_h.handle_media(m_st2, SimState(mf_h.MusicSG.waiting))
    assert "صوتی" in m_st2.answer.await_args.args[0]

    # Archiver 7z handles filenames starting with '-' safely (no CLI flag injection)
    dash_file = tmp_path / "-report.txt"
    dash_file.write_text("dash safe", encoding="utf-8")
    out7z = await arch_s.make_archive([dash_file], tmp_path / "out" / "dash", "7z")
    extracted = await arch_s.extract(out7z, tmp_path / "ex_dash")
    assert [p.name for p in extracted] == ["-report.txt"]

    # File fetcher friendly Persian error messages
    assert "404" in ff_h._friendly_fetch_error(RuntimeError("404 Not Found"))
    assert "مسدود" in ff_h._friendly_fetch_error(RuntimeError("403 Forbidden"))
    assert "ارتباط" in ff_h._friendly_fetch_error(RuntimeError("Connection timed out"))

    # Cross-platform tool detection includes POSIX names (libreoffice, 7zz)
    assert "libreoffice" in config._TOOL_SPECS["soffice"][0]
    assert "7zz" in config._TOOL_SPECS["7z"][0]

    # Corrupt image in converter produces clear Persian error (no raw PIL traceback)
    bad_img = tmp_path / "corrupt.png"
    bad_img.write_bytes(b"NOT_A_REAL_PNG")

    async def fake_save(bot, msg, dest):
        return bad_img

    monkeypatch.setattr(conv_h, "save_incoming", fake_save)
    m_bad = sim_msg(doc_name="corrupt.png")
    await conv_h.handle_file(m_bad, SimState(conv_h.ConvertSG.file, {"target": "jpg"}))
    assert "تصویر معتبر" in m_bad.answer.await_args.args[0]


# ---------------- cycle 5: bot_ui helpers, photo fallback, music text/link, English terms ----------------

async def test_bot_ui_helpers_and_english_tech_terms(tmp_path):
    from utils import bot_ui

    # Natural English terms kept cleanly (no forced awkward Persian translations)
    assert list(ff_s.OS_LABELS.values()) == ["Windows", "Android", "iOS", "Linux", "macOS"]
    assert "ساخت و خواندن کد QR" in TOOL_LABELS["qrcode_tool"]
    assert conv_s.TARGETS["gif"] == "🎞 GIF"

    # extract_og_images finds both og:image and twitter:image deduplicated
    page = '<meta property="og:image" content="/pic1.jpg"><meta name="twitter:image" content="https://cdn.x/pic2.png">'
    assert bot_ui.extract_og_images(page, "https://site.com/p") == ["https://site.com/pic1.jpg", "https://cdn.x/pic2.png"]

    # job_workdir cleans workdir & deletes status even if body raises
    m = sim_msg()
    created = []
    with pytest.raises(RuntimeError):
        async with bot_ui.job_workdir(m, "⏳ wait") as (wd, st_msg):
            created.append((wd, st_msg))
            (wd / "tmp.bin").write_bytes(b"123")
            raise RuntimeError("boom")
    wd, st_msg = created[0]
    assert not wd.exists()
    st_msg.delete.assert_awaited_once()


async def test_downloader_photo_post_falls_back_to_gallery(tmp_path, monkeypatch):
    def fail_no_video(target, workdir, code):
        raise RuntimeError("ERROR: [Instagram] There is no video in this post")

    async def fake_gallery(url, workdir):
        p = workdir / "photo_1.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"JPGDATA")
        return [p]

    monkeypatch.setattr(dl_s, "_download_blocking", fail_no_video)
    monkeypatch.setattr(dl_s, "_download_gallery_fallback", fake_gallery)
    files = await dl_s.download("https://www.instagram.com/p/photo123/", "instagram", "1080", tmp_path / "w")
    assert [f.name for f in files] == ["photo_1.jpg"]


async def test_music_finder_text_and_social_link_recognition(tmp_path, monkeypatch):
    monkeypatch.setattr(mf_s, "enrich_links", AsyncMock(side_effect=lambda info: info))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))
    # 1. Text/song name search returns real metadata + explicit MP3/MP4 buttons
    monkeypatch.setattr(mf_s, "search_by_text", AsyncMock(return_value={
        "title": "Blinding Lights", "artist": "The Weeknd", "album": "After Hours",
        "year": "2020", "cover_url": "", "shazam_url": "https://music.apple.com/t/1",
    }))
    monkeypatch.setattr(mf_h, "_fetch_and_send_audio", AsyncMock(return_value=True))
    st = SimState(mf_h.MusicSG.waiting)
    m_txt = sim_msg("Blinding Lights")
    await mf_h.handle_text_or_link(m_txt, st)
    assert st.data["last_query"] == "The Weeknd - Blinding Lights"
    assert any(
        c.kwargs.get("reply_markup") and c.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "mf:dl"
        for c in m_txt.answer.await_args_list
    )

    # 2. Social media link extracts audio then recognizes via Shazam
    async def fake_dl(url, platform, code, workdir):
        workdir.mkdir(parents=True, exist_ok=True)
        f = workdir / "reel.mp3"
        f.write_bytes(b"MP3")
        return [f]

    monkeypatch.setattr(mf_h.dl_service, "download", fake_dl)
    monkeypatch.setattr(mf_s, "recognize", AsyncMock(return_value={
        "title": "ReelSong", "artist": "DJ", "album": "", "year": "", "cover_url": "", "shazam_url": "",
    }))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))
    m_link = sim_msg("https://www.instagram.com/reel/xyz/")
    await mf_h.handle_text_or_link(m_link, st)
    assert st.data["last_query"] == "DJ - ReelSong"


async def test_converter_voice_bubble_translator_docx_headers_and_voice_pdf_reject(tmp_path, monkeypatch):
    from docx import Document

    # 1. Converter .ogg -> Telegram voice bubble
    assert conv_s.output_kind(Path("note.ogg")) == "voice"
    ogg = tmp_path / "note.ogg"
    ogg.write_bytes(b"OGGDATA")
    m_v = sim_msg()
    m_v.answer_voice = AsyncMock(return_value=SimpleNamespace(voice=SimpleNamespace(file_id="VOI")))
    fid, ftype = await tg_files.send_path(m_v, ogg, kind="voice")
    assert fid == "VOI" and ftype == "voice" and m_v.answer_voice.await_count == 1

    # 2. Translator translates docx header & rejects blank docx honestly
    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", lambda c, t: f"[{t}]{c}")
    hdr_doc = tmp_path / "hdr.docx"
    d = Document()
    d.sections[0].header.paragraphs[0].text = "Doc Header"
    d.add_paragraph("Body line")
    d.save(hdr_doc)
    out_hdr = await tr_s.translate_file(hdr_doc, tmp_path / "o", "fa")
    d_out = Document(out_hdr)
    assert d_out.sections[0].header.paragraphs[0].text == "[fa]Doc Header"
    assert d_out.paragraphs[0].text == "[fa]Body line"

    blank_doc = tmp_path / "blank.docx"
    Document().save(blank_doc)
    with pytest.raises(ValueError, match="empty_file"):
        await tr_s.translate_file(blank_doc, tmp_path / "o", "fa")

    # 3. Audio-to-Text rejects .pdf document immediately (no wasted download/FFmpeg)
    m_pdf = sim_msg(doc_name="book.pdf")
    await vt_h.handle_media(m_pdf, SimState(vt_h.VoiceSG.media, {"language": "fa"}))
    assert ".pdf" in m_pdf.answer.await_args.args[0]
    assert m_pdf.bot.download.await_count == 0

    # 4. QR Wi-Fi uses natural English 'Wi-Fi' & decodes rotated QR cleanly
    assert "Wi-Fi" in qr_h._format_qr_item("WIFI:T:WPA;S:Lab;P:1234;;")
    q_path = qr_s.generate_qr("https://t.me/ChantehTools_bot", tmp_path, "q.png")
    rot_path = tmp_path / "q_rot.png"
    with Image.open(q_path) as qim:
        qim.rotate(18, expand=True, fillcolor="white").save(rot_path)
    assert "https://t.me/ChantehTools_bot" in qr_s.decode_qr(rot_path)








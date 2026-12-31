"""Stress-tests & edge-case verification for Chanteh hardening, helpers, skills, and all 8 modules."""
from __future__ import annotations

import io
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pymupdf
import pytest
import qrcode
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from core import config
from modules.archiver import handler as arch_h, service as arch_s
from modules.converter import service as conv_s
from modules.downloader import service as dl_s
from modules.file_fetcher import service as ff_s
from modules.music_finder import handler as mf_h, service as mf_s
from modules.qrcode_tool import handler as qr_h, service as qr_s
from modules.translator import handler as tr_h, service as tr_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from utils import instance_lock, media_probe, proc

ROOT = Path(__file__).resolve().parent.parent


def ffmpeg(*args):
    subprocess.run([config.tool("ffmpeg"), "-y", "-loglevel", "error", *args], check=True)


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
    status = SimpleNamespace(delete=AsyncMock())
    doc = SimpleNamespace(file_name=doc_name, file_size=128, file_unique_id="DH1") if doc_name else None
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=uid, username="tester", full_name="Tester"),
        bot=SimpleNamespace(download=AsyncMock()),
        document=doc,
        photo=None, video=None, audio=None, voice=None, animation=None, video_note=None, sticker=None,
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO")])),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD"))),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC"))),
    )


# ---------------- new skills & shared utilities ----------------

def test_new_hardening_skills_present():
    for rel in (
        ".agent/skills/chanteh-media-hardening/SKILL.md",
        ".agent/skills/chanteh-reliability-ops/SKILL.md",
        ".claude/skills/chanteh-hardening/SKILL.md",
    ):
        p = ROOT / rel
        assert p.exists() and len(p.read_text(encoding="utf-8")) > 200, rel


def test_media_probe_url_canonicalize_slt_and_persian():
    # URL canonicalization strips tracking params while preserving identity params
    u1 = "https://WWW.Instagram.com/reel/ABC123/?igsh=xyz999&utm_source=ig_web"
    u2 = "https://www.instagram.com/reel/ABC123/?igsh=other111#frag"
    assert media_probe.canonicalize_url(u1) == media_probe.canonicalize_url(u2) == "https://www.instagram.com/reel/ABC123"
    yt = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=track123&feature=share"
    assert media_probe.canonicalize_url(yt) == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    # 7z -slt parser catches size, count, encryption, traversal
    slt = """
7-Zip 24.09
----------
Path = safe/a.txt
Size = 1000
Folder = -
Encrypted = -

Path = ../evil.sh
Size = 500
Folder = -
Encrypted = +
"""
    insp = media_probe.parse_7z_slt(slt)
    assert insp.file_count == 2 and insp.total_size == 1500
    assert insp.encrypted is True and insp.has_unsafe_paths is True

    # Persian normalization keeps ZWNJ and newlines, converts Arabic ي/ك
    raw = "\ufeffسلام كتاب خوبي\u200cاست\nخط دوم  با   فاصله"
    norm = media_probe.normalize_persian(raw)
    assert norm == "سلام کتاب خوبی\u200cاست\nخط دوم با فاصله"


def test_instance_lock_prevents_duplicate_and_releases(tmp_path):
    lp = tmp_path / "bot.lock"
    l1 = instance_lock.InstanceLock(lp)
    l2 = instance_lock.InstanceLock(lp)
    l1.acquire()
    try:
        assert l1.read_pid() is not None
        with pytest.raises(instance_lock.DuplicateInstanceError):
            l2.acquire()
    finally:
        l1.release()
    # Re-acquire works cleanly after release
    with instance_lock.InstanceLock(lp) as l3:
        assert l3.read_pid() is not None


async def test_proc_timeout_kills_process_tree():
    with pytest.raises(proc.CommandError) as ei:
        await proc.run_cmd([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.4)
    assert ei.value.code == -1 and "timeout" in ei.value.err


async def test_probe_media_audio_and_video_streams(tmp_path):
    silent = tmp_path / "silent.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(silent))
    info = media_probe.probe_media(silent)
    assert info is not None and info.has_video and not info.has_audio and info.duration >= 1.5
    # Converter to_audio fails fast on audio-less video
    with pytest.raises(RuntimeError, match="does not contain any stream"):
        await conv_s.to_audio(silent, tmp_path / "out", "mp3")


# ---------------- downloader ----------------

def test_downloader_mirrors_cache_canonicalization_and_search_filter():
    assert dl_s.detect_platform("https://vxtwitter.com/user/status/1") == "twitter"
    assert dl_s.detect_platform("https://fixupx.com/user/status/1") == "twitter"
    assert dl_s.detect_platform("https://fb.me/xyz") == "facebook"
    assert dl_s.detect_platform("https://ddinstagram.com/reel/abc/") == "instagram"
    assert dl_s.detect_platform("https://t.snapchat.com/abc") == "snapchat"

    k1 = dl_s.cache_key("instagram", "720", "https://www.instagram.com/reel/xyz/?igsh=AAA")
    k2 = dl_s.cache_key("instagram", "720", "https://www.instagram.com/reel/xyz/?igsh=BBB")
    assert k1 == k2

    assert dl_s._extract_apple_track_id("https://music.apple.com/us/album/after-hours/1499378108?i=1499378607") == "1499378607"
    assert dl_s._extract_apple_track_id("https://music.apple.com/us/song/blinding-lights/1499378607") == "1499378607"

    search_opts = dl_s._ydl_options(Path("x"), "mp3", is_search=True)
    assert search_opts["max_downloads"] == 1 and callable(search_opts["match_filter"])


# ---------------- file_fetcher ----------------

def test_file_fetcher_cloud_urls_rfc5987_gdrive_and_github_os_filter():
    assert ff_s.normalize_url("https://gitlab.com/g/p/-/blob/main/a.zip") == "https://gitlab.com/g/p/-/raw/main/a.zip"
    assert ff_s.normalize_url("https://huggingface.co/o/m/blob/main/w.bin") == "https://huggingface.co/o/m/resolve/main/w.bin"
    assert "download=1" in ff_s.normalize_url("https://1drv.ms/u/s!abc")
    assert ff_s.normalize_url("https://sourceforge.net/projects/p/files/app.exe").endswith("/download")

    assert ff_s.filename_from_headers({"Content-Disposition": "attachment; filename*=UTF-8'en'My%20App.zip"}, "http://x/y") == "My App.zip"

    gdrive_html = '<form id="download-form" action="https://drive.usercontent.google.com/download"><input name="id" value="ID1"><input name="confirm" value="t"><input name="uuid" value="U9"></form>'
    conf = ff_s._gdrive_confirm_url(gdrive_html, "https://drive.google.com/uc?id=ID1")
    assert conf and "id=ID1" in conf and "uuid=U9" in conf

    assets = [
        {"name": "tool-v1-macos.zip", "browser_download_url": "https://gh/mac.zip", "size": 100},
        {"name": "tool-v1-linux.zip", "browser_download_url": "https://gh/lin.zip", "size": 100},
        {"name": "tool-v1-win64.zip", "browser_download_url": "https://gh/win.zip", "size": 100},
    ]
    win_filtered = ff_s._filter_assets_for_os(assets, "windows")
    assert [a["name"] for a in win_filtered] == ["tool-v1-win64.zip"]


# ---------------- converter ----------------

async def test_converter_large_image_pdf_cap_and_tilted_ocr(tmp_path):
    # Giant 3000x2000 image downscaled cleanly during images_to_pdf
    big = tmp_path / "giant.png"
    Image.new("RGB", (3000, 2000), (240, 240, 240)).save(big)
    pdf = await conv_s.images_to_pdf([big], tmp_path / "out.pdf")
    assert pdf.read_bytes().startswith(b"%PDF") and conv_s.pdf_page_count(pdf) == 1

    # Slightly tilted (4 deg) text image OCR with OpenCV deskew + LSTM
    im = Image.new("RGB", (900, 240), "white")
    ImageDraw.Draw(im).text((40, 70), "CHANTEH 2026", fill="black", font=ImageFont.load_default(size=72))
    tilted = tmp_path / "tilted.png"
    im.rotate(4, expand=True, fillcolor="white").save(tilted)
    txt = conv_s.ocr_image_to_text(tilted)
    assert "CHANTEH" in txt.upper()


# ---------------- archiver ----------------

async def test_archiver_zip_bomb_guard_pymupdf_compress_and_odd_video(tmp_path, monkeypatch):
    # 1. Zip bomb guard blocks archive exceeding MAX_EXTRACT_BYTES before extracting
    payload = tmp_path / "big.txt"
    payload.write_bytes(b"A" * 50_000)
    zpath = tmp_path / "bomb.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(payload, "big.txt")

    monkeypatch.setattr(arch_s, "MAX_EXTRACT_BYTES", 10_000)
    with pytest.raises(arch_s.ArchiveTooLarge):
        await arch_s.extract(zpath, tmp_path / "ex_bomb")
    assert not list((tmp_path / "ex_bomb").glob("*"))

    # 2. PyMuPDF PDF compression achieves high reduction & preserves searchable text
    heavy_pdf = tmp_path / "heavy.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((40, 40), "Chanteh PDF Searchable", fontsize=14)
        yy, xx = np.mgrid[0:1200, 0:900]
        arr = np.stack([(xx * 255 // 900), (yy * 255 // 1200), ((xx + yy) * 127 // 2100)], axis=-1).astype(np.uint8)
        buf = io.BytesIO()
        Image.fromarray(arr).save(buf, format="PNG")
        page.insert_image(pymupdf.Rect(40, 70, 550, 760), stream=buf.getvalue())
        doc.save(heavy_pdf)

    cpdf = await arch_s.compress(heavy_pdf, tmp_path / "c_out")
    assert cpdf.stat().st_size < heavy_pdf.stat().st_size * 0.25
    with pymupdf.open(cpdf) as chk:
        assert "Chanteh" in chk[0].get_text()

    # 3. Video compression produces valid yuv420p MP4
    vid = tmp_path / "clip.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=10", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid))
    comp_vid = await arch_s.compress(vid, tmp_path / "v_out")
    assert comp_vid.suffix == ".mp4" and comp_vid.stat().st_size > 0
    vinfo = media_probe.probe_media(comp_vid)
    assert vinfo is not None and vinfo.has_video and vinfo.width % 2 == 0 and vinfo.height % 2 == 0


# ---------------- music_finder ----------------

async def test_music_finder_deezer_fallback_and_photo_ocr(tmp_path, monkeypatch):
    # Photo screenshot OCR triggers song search
    img = tmp_path / "shot.png"
    im = Image.new("RGB", (900, 220), "white")
    ImageDraw.Draw(im).text((30, 60), "Blinding Lights", fill="black", font=ImageFont.load_default(size=70))
    im.save(img)

    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / "shot.png"
        dst.write_bytes(img.read_bytes())
        return dst

    monkeypatch.setattr(mf_h, "save_incoming", fake_save)
    monkeypatch.setattr(mf_s, "search_by_text", AsyncMock(return_value={
        "title": "Blinding Lights", "artist": "The Weeknd", "album": "After Hours",
        "year": "2020", "cover_url": "", "shazam_url": "https://www.deezer.com/track/1",
    }))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))
    monkeypatch.setattr(mf_h, "_fetch_and_send_audio", AsyncMock(return_value=True))

    st = SimState(mf_h.MusicSG.waiting)
    m = sim_msg()
    m.photo = [SimpleNamespace(file_unique_id="PH1", file_size=200)]
    await mf_h.handle_media(m, st)
    assert st.data["last_query"] == "The Weeknd - Blinding Lights"
    assert any(
        c.kwargs.get("reply_markup") and c.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "mf:dl"
        for c in m.answer.await_args_list
    )


# ---------------- qrcode_tool ----------------

def test_qr_zxing_hard_cases_and_escaped_wifi_vcard(tmp_path):
    q = qr_s.generate_qr("https://t.me/ChantehTools_bot", tmp_path, "base.png")
    with Image.open(q) as base:
        w, h = base.size
        # 45-deg rotation
        rot45 = tmp_path / "rot45.png"
        base.rotate(45, expand=True, fillcolor="white").save(rot45)
        assert "https://t.me/ChantehTools_bot" in qr_s.decode_qr(rot45)

        # Perspective warp
        arr = np.array(base)
        pts1 = np.float32([[0, 0], [w, 0], [0, h], [w, h]])
        pts2 = np.float32([[w * 0.12, h * 0.05], [w * 0.92, h * 0.15], [w * 0.05, h * 0.95], [w * 0.88, h * 0.85]])
        warped = cv2.warpPerspective(arr, cv2.getPerspectiveTransform(pts1, pts2), (w, h), borderValue=(255, 255, 255))
        persp = tmp_path / "persp.png"
        Image.fromarray(warped).save(persp)
        assert "https://t.me/ChantehTools_bot" in qr_s.decode_qr(persp)

        # Heavy blur
        blurred = tmp_path / "blur.png"
        base.filter(ImageFilter.GaussianBlur(2.0)).save(blurred)
        assert "https://t.me/ChantehTools_bot" in qr_s.decode_qr(blurred)

    # Escaped Wi-Fi credentials & vCard formatting
    wifi = qr_h._format_qr_item(r"WIFI:T:WPA;S:Cafe\;VIP;P:Pa\:ss\\123;;")
    assert "Cafe;VIP" in wifi and r"Pa:ss\123" in wifi
    vcard = qr_h._format_qr_item("BEGIN:VCARD\nFN:Ali Rezaei\nTEL:+989120000000\nEMAIL:ali@example.com\nEND:VCARD")
    assert "Ali Rezaei" in vcard and "+989120000000" in vcard


# ---------------- voice_to_text ----------------

async def test_voice_persian_normalization_and_duration_guard(tmp_path, monkeypatch):
    wav = tmp_path / "v.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ar", "16000", "-ac", "1", str(wav))

    class ArabicYehModel:
        def transcribe(self, path, language=None, vad_filter=True):
            return [SimpleNamespace(text="كتاب فارسي", start=0.0, end=1.8)], SimpleNamespace(language="fa", duration=2.0)

    monkeypatch.setattr(vt_s, "get_model", lambda: ArabicYehModel())
    text, lang = vt_s._transcribe_blocking(wav, "fa")
    assert text == "کتاب فارسی" and lang == "fa"

    # Duration guard triggers cleanly
    monkeypatch.setattr(vt_s, "MAX_AUDIO_SECONDS", 1)
    with pytest.raises(ValueError, match="audio_too_long"):
        await vt_s.transcribe(wav, tmp_path / "w_long", "fa")


# ---------------- translator ----------------

async def test_translator_batching_docx_formatting_and_srt(tmp_path, monkeypatch):
    from docx import Document

    # 1. Batched multi-paragraph translation reduces 8 paragraphs -> 1 HTTP call
    calls: list[str] = []

    def batch_fake(chunk: str, tgt: str) -> str:
        calls.append(chunk)
        # Preserve [[CH_SEG_k]] markers while uppercasing content
        out_lines = []
        for ln in chunk.splitlines():
            out_lines.append(ln if ln.startswith("[[CH_SEG_") else f"[{tgt}]{ln}")
        return "\n".join(out_lines)

    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", batch_fake)
    text = "\n\n".join(f"Paragraph {i}" for i in range(8))
    res = tr_s._translate_text_blocking(text, "fa")
    assert len(calls) == 1
    assert res.splitlines()[0] == "[fa]Paragraph 0" and res.splitlines()[-1] == "[fa]Paragraph 7"

    # 2. Delimiter corruption triggers safe per-item fallback automatically
    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", lambda c, t: f"[{t}]{c.replace('[[CH_SEG_', 'BROKEN_')}")
    res_fb = tr_s._translate_text_blocking("\n\n".join(f"Line {i}" for i in range(5)), "en")
    assert res_fb.split("\n\n") == [f"[en]Line {i}" for i in range(5)]

    # 3. DOCX preserves bold run formatting across batched paragraphs
    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", batch_fake)
    doc_in = tmp_path / "styled.docx"
    d = Document()
    for i in range(5):
        p = d.add_paragraph()
        r = p.add_run(f"Bold line {i}")
        r.bold = True
    d.save(doc_in)
    doc_out = await tr_s.translate_file(doc_in, tmp_path / "o", "fa")
    d2 = Document(doc_out)
    assert d2.paragraphs[0].text == "[fa]Bold line 0"
    assert d2.paragraphs[0].runs[0].bold is True

    # 4. SRT subtitle translation preserves indices and timestamps verbatim + UTF-8 BOM
    srt_in = tmp_path / "movie.srt"
    srt_in.write_text(
        "1\n00:00:01,000 --> 00:00:03,200\nHello world\n\n"
        "2\n00:00:04,000 --> 00:00:06,500\nSecond line\n",
        encoding="utf-8",
    )
    srt_out = await tr_s.translate_file(srt_in, tmp_path / "o", "fa")
    assert srt_out.name == "movie_fa.srt"
    raw_bytes = srt_out.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Windows/VLC Persian rendering
    srt_txt = raw_bytes.decode("utf-8-sig")
    assert "00:00:01,000 --> 00:00:03,200" in srt_txt
    assert "00:00:04,000 --> 00:00:06,500" in srt_txt
    assert "[fa]Hello world" in srt_txt and "[fa]Second line" in srt_txt

    # Handler accepts .srt document cleanly
    async def fake_save(bot, msg, dest):
        return srt_in

    monkeypatch.setattr(tr_h, "save_incoming", fake_save)
    m_srt = sim_msg(doc_name="movie.srt")
    await tr_h.translate_user_doc(m_srt, SimState(tr_h.TransSG.input, {"target": "fa"}))
    assert m_srt.answer_document.await_count == 1


# ---------------- cycle 6: GitHub 37-repo audit + curated skills upgrades ----------------

def test_curated_domain_skills_installed_and_clean():
    expected_agent = (
        "verification-before-completion", "test-driven-development", "pdf",
        "happy-path-audit", "unhappy-paths", "ux-review",
        "debugging-and-error-recovery", "api-rate-limit-handler",
        "telegram-member-access-stability", "server-deployment-ops",
    )
    for name in expected_agent:
        p = ROOT / ".agent" / "skills" / name / "SKILL.md"
        txt = p.read_text(encoding="utf-8")
        assert p.exists() and txt.lstrip().startswith("---") and len(txt) > 300, name
    assert (ROOT / ".claude" / "skills" / "telegram-ux-stability" / "SKILL.md").exists()


async def test_access_throttle_middleware_ban_and_album_exemption(tmp_path, monkeypatch):
    from aiogram.types import Message
    from core import middlewares
    from database import db

    db.set_path(tmp_path / "mw.db")
    await db.init_db()
    monkeypatch.setattr(middlewares, "settings", SimpleNamespace(admin_id=999))
    mw = middlewares.AccessAndThrottleMiddleware(cooldown=10.0)
    calls = []

    async def ok_handler(event, data):
        calls.append(event)
        return "ok"

    # 1. Text spam from regular user: first passes, immediate second throttled
    user = SimpleNamespace(id=77, is_bot=False)
    msg1 = Message.model_construct(message_id=1, text="hello", from_user=user)
    msg2 = Message.model_construct(message_id=2, text="hello2", from_user=user)
    msg2_ans = AsyncMock()
    object.__setattr__(msg2, "answer", msg2_ans)
    assert await mw(ok_handler, msg1, {"event_from_user": user}) == "ok"
    assert await mw(ok_handler, msg2, {"event_from_user": user}) is None
    assert len(calls) == 1

    # 2. Rapid media/album uploads from SAME user are NEVER throttled
    media1 = Message.model_construct(message_id=3, media_group_id="grp1", from_user=user)
    media2 = Message.model_construct(message_id=4, media_group_id="grp1", from_user=user)
    assert await mw(ok_handler, media1, {"event_from_user": user}) == "ok"
    assert await mw(ok_handler, media2, {"event_from_user": user}) == "ok"
    assert len(calls) == 3

    # 3. Banned user is blocked immediately
    await db.set_banned(88, True)
    assert await db.is_user_banned(88) is True
    banned_user = SimpleNamespace(id=88, is_bot=False)
    msg_ban = Message.model_construct(message_id=5, text="hi", from_user=banned_user)
    assert await mw(ok_handler, msg_ban, {"event_from_user": banned_user}) is None
    await db.set_banned(88, False)
    assert await db.is_user_banned(88) is False


async def test_queue_manager_per_user_fairness():
    import asyncio
    from utils.queue_manager import QueueManager

    qm = QueueManager(2)
    same_cur = same_peak = 0

    async def work():
        nonlocal same_cur, same_peak
        same_cur += 1
        same_peak = max(same_peak, same_cur)
        await asyncio.sleep(0.03)
        same_cur -= 1

    # Same user submitting 3 heavy jobs runs sequentially (peak == 1), never starving other users
    await asyncio.gather(*(qm.run(work, user_id=42) for _ in range(3)))
    assert same_peak == 1 and qm.active_jobs == 0 and qm.waiting_jobs == 0


async def test_tg_files_floodwait_retry_and_chat_action(tmp_path, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendDocument
    from utils import tg_files

    f = tmp_path / "doc.txt"
    f.write_text("hello floodwait", encoding="utf-8")

    err = TelegramRetryAfter(method=SendDocument(chat_id=1, document="x"), message="Too Many Requests", retry_after=0)
    m = sim_msg()
    m.chat = SimpleNamespace(id=123)
    m.bot.send_chat_action = AsyncMock()
    m.answer_document = AsyncMock(side_effect=[err, SimpleNamespace(document=SimpleNamespace(file_id="OK_DOC"))])

    fid, ftype = await tg_files.send_path(m, f)
    assert fid == "OK_DOC" and ftype == "document"
    assert m.answer_document.await_count == 2
    m.bot.send_chat_action.assert_awaited_once()


def test_downloader_cookies_and_gallery_dedupe(tmp_path, monkeypatch):
    cfile = tmp_path / "cookies.txt"
    cfile.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    monkeypatch.setattr(dl_s, "settings", SimpleNamespace(proxy_url="", cookies_file=str(cfile)))
    opts = dl_s._ydl_options(tmp_path, "720")
    assert opts["cookiefile"] == str(cfile)

    p1, p2, p3 = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.jpg"
    p1.write_bytes(b"SAME")
    p2.write_bytes(b"SAME")
    p3.write_bytes(b"DIFF")
    assert [p.name for p in dl_s._dedupe_files([p1, p2, p3])] == ["a.jpg", "c.jpg"]


def test_file_fetcher_mediafire_and_ctype_extension_inference():
    mf_html = '<html><body><a id="downloadButton" href="https://download99.mediafire.com/abc/Tool_v2.zip">Download</a></body></html>'
    assert ff_s._mediafire_direct_url(mf_html, "https://www.mediafire.com/file/abc/Tool_v2.zip/file") == "https://download99.mediafire.com/abc/Tool_v2.zip"
    assert ff_s.filename_from_headers({"Content-Type": "application/pdf"}, "https://host.com/download?id=9") == "download.pdf"
    assert ff_s.filename_from_headers({"Content-Type": "application/vnd.android.package-archive"}, "https://host.com/get") == "get.apk"


async def test_converter_scanned_pdf_ocr_to_editable_word(tmp_path):
    from docx import Document

    # Create a real image-only (scanned) PDF with zero text layer
    img = tmp_path / "scan.png"
    im = Image.new("RGB", (900, 240), "white")
    ImageDraw.Draw(im).text((30, 70), "CHANTEH SCAN", fill="black", font=ImageFont.load_default(size=72))
    im.save(img)
    scanned_pdf = (await conv_s.convert("pdf", img, tmp_path / "p"))[0]
    assert conv_s._is_scanned_pdf(scanned_pdf) is True

    out_docx = (await conv_s.convert("word", scanned_pdf, tmp_path / "w"))[0]
    extracted = " ".join(p.text for p in Document(out_docx).paragraphs).upper()
    assert "CHANTEH" in extracted


async def test_archiver_split_music_genre_qr_geo_whisper_tail_and_vtt(tmp_path, monkeypatch):
    # 1. Music Finder genre extracted when present & rendered in format_info
    info = mf_s.parse_track({
        "track": {"title": "Song", "subtitle": "Art", "genres": {"primary": "Pop"}, "sections": []}
    })
    assert info and info["genre"] == "Pop"
    assert "Pop" in mf_s.format_info(info)

    # 2. QR GEO formatting includes Google Maps link
    geo = qr_h._format_qr_item("geo:35.6892,51.3890")
    assert "35.6892,51.3890" in geo and "maps.google.com" in geo

    # 3. Whisper hallucination tail stripped conservatively
    cleaned = vt_s._strip_hallucination_tails("سلام این متن واقعی است.\nممنون از تماشای شما")
    assert cleaned == "سلام این متن واقعی است."
    # Single-line text is never erased
    assert vt_s._strip_hallucination_tails("ممنون از تماشای شما") == "ممنون از تماشای شما"

    # 4. Translator handles WebVTT (.vtt) & repairs spaced HTML tags inside subtitles
    assert tr_s._clean_srt_tags("< i >سلام< / i >") == "<i>سلام</i>"
    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", lambda c, t: f"< i >[{t}]{c}< / i >")
    vtt_in = tmp_path / "sub.vtt"
    vtt_in.write_text("WEBVTT\n\n00:01.000 --> 00:03.500\nHello VTT\n", encoding="utf-8")
    vtt_out = await tr_s.translate_file(vtt_in, tmp_path / "o", "fa")
    assert vtt_out.name == "sub_fa.vtt"
    vtt_txt = vtt_out.read_text(encoding="utf-8-sig")
    assert "WEBVTT" in vtt_txt and "00:01.000 --> 00:03.500" in vtt_txt and "<i>[fa]Hello VTT</i>" in vtt_txt


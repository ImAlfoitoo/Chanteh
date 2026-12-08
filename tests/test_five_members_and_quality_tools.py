"""Real end-to-end tests simulating 5 distinct Chanteh members + new Image/Video Quality tools + Pass 1-3 bugfixes."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from aiogram.types import CallbackQuery, Message
from PIL import Image, ImageDraw, ImageFont

from core import config, handlers as core_h, keyboards, middlewares
from database import db
from modules.archiver import handler as arch_h, service as arch_s
from modules.converter import handler as conv_h, service as conv_s
from modules.downloader import handler as dl_h, service as dl_s
from modules.file_fetcher import handler as ff_h, service as ff_s
from modules.image_quality import handler as iq_h, service as iq_s
from modules.music_finder import handler as mf_h, service as mf_s
from modules.qrcode_tool import handler as qr_h, service as qr_s
from modules.translator import handler as tr_h, service as tr_s
from modules.video_quality import handler as vq_h, service as vq_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from utils import clam, media_probe
from utils.queue_manager import QueueManager


def ffmpeg(*args):
    subprocess.run([config.tool("ffmpeg"), "-y", "-loglevel", "error", *args], check=True)


class MemberState:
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


def member_msg(text="", uid=1001, doc_name=None):
    status = SimpleNamespace(delete=AsyncMock())
    doc = SimpleNamespace(file_name=doc_name, file_size=256, file_unique_id=f"D{uid}") if doc_name else None
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=uid, username=f"m{uid}", full_name=f"Member {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(download=AsyncMock(), send_chat_action=AsyncMock()),
        document=doc,
        photo=None, video=None, audio=None, voice=None, animation=None, video_note=None, sticker=None,
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO")])),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD"))),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC"))),
    )


def make_detailed_photo(path: Path, width: int = 2000, height: int = 1400) -> Path:
    rng = np.random.default_rng(7)
    yy, xx = np.mgrid[0:height, 0:width]
    base = np.stack([
        (xx * 255 // width),
        (yy * 255 // height),
        ((xx + yy) * 180 // (width + height)),
    ], axis=-1).astype(np.int16)
    noise = rng.integers(-25, 25, size=base.shape)
    arr = np.clip(base + noise, 0, 255).astype(np.uint8)
    Image.fromarray(arr).save(path, format="PNG")
    return path


# ==================== MEMBER 1: Downloader User ====================

async def test_member1_downloader_end_to_end_and_stale_state(tmp_path, monkeypatch):
    db.set_path(tmp_path / "m1.db")
    await db.init_db()

    st = MemberState()
    await dl_h.open_tool(member_msg(keyboards.TOOL_LABELS["downloader"], uid=101), st)
    assert await st.get_state() == dl_h.DownloaderSG.link.state

    # Expired callback token gives a polite alert instead of KeyError
    expired_call = SimpleNamespace(data="dl:g:expired:720", from_user=SimpleNamespace(id=101), message=member_msg(uid=101), answer=AsyncMock())
    await dl_h.cb_go(expired_call, st)
    assert expired_call.answer.await_args.kwargs.get("show_alert") is True

    # Full auto-detect flow -> canonical cache hit on second link with tracking param
    dl_calls = []

    async def fake_dl(url, platform, code, workdir, on_progress=None, **kw):
        dl_calls.append(url)
        workdir.mkdir(parents=True, exist_ok=True)
        out = workdir / "video.mp4"
        out.write_bytes(b"MP4DATA")
        return [out]

    monkeypatch.setattr(dl_h.service, "download", fake_dl)
    m1 = member_msg(uid=101)
    await dl_h._process_url(m1, st, "https://www.youtube.com/watch?v=abc123XYZ&si=trackA", "youtube", "720", uid=101)
    m2 = member_msg(uid=101)
    await dl_h._process_url(m2, st, "https://www.youtube.com/watch?v=abc123XYZ&si=trackB&feature=share", "youtube", "720", uid=101)
    assert len(dl_calls) == 1  # second request hit canonical cache!
    assert m1.answer_video.await_count == 1 and m2.answer_video.await_count == 1


# ==================== MEMBER 2: File Fetcher + ClamAV User ====================

async def test_member2_file_fetcher_and_clam_concurrency(tmp_path, monkeypatch):
    # Serialized ClamAV ensure_db: 3 concurrent scans run freshclam AT MOST once
    calls = 0

    async def fake_run(args, **kw):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        raise RuntimeError("offline mirror")

    monkeypatch.setattr(clam, "run_cmd", fake_run)
    monkeypatch.setattr(clam, "_update_attempted", False)
    monkeypatch.setattr(clam, "_last_update_ts", 0.0)
    monkeypatch.setattr(clam, "_update_lock", None)

    res = await asyncio.gather(*(clam.ensure_db(tmp_path / "empty_clam") for _ in range(3)))
    assert res == [False, False, False] and calls == 1

    # File fetcher stale state without 'os' defaults cleanly instead of KeyError
    st = MemberState(ff_h.FetchSG.input, {"mode": "link"})
    monkeypatch.setattr(ff_s, "plan_from_url", AsyncMock(return_value=[{"url": "https://x/a.exe", "name": "a.exe", "size": 10}]))
    m = member_msg("https://x/a.exe", uid=202)
    await ff_h.handle_input(m, st)
    assert "a.exe" in m.answer.await_args_list[-1].args[0]


# ==================== MEMBER 3: Converter, Archiver, Image Quality & Video Quality ====================

async def test_member3_concurrent_album_race_fixes_in_converter_and_archiver(tmp_path, monkeypatch):
    # 1. Converter: 4 concurrent photos sent as album must ALL be collected into ONE workdir!
    src_imgs = []
    for i in range(4):
        p = tmp_path / f"p{i}.png"
        Image.new("RGB", (120, 90), (i * 50, 100, 200)).save(p)
        src_imgs.append(p)

    it = iter(src_imgs)

    async def slow_save(bot, msg, dest):
        src = next(it)
        await asyncio.sleep(0.02)
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / src.name
        dst.write_bytes(src.read_bytes())
        return dst

    monkeypatch.setattr(conv_h, "save_incoming", slow_save)
    st = MemberState(conv_h.ConvertSG.file, {"target": "pdf", "pdf_images": [], "workdir": None})
    msgs = []
    for i in range(4):
        m = member_msg(uid=303)
        m.photo = [SimpleNamespace(file_unique_id=f"ALB{i}", file_size=100)]
        msgs.append(m)
    await asyncio.gather(*(conv_h.handle_file(m, st) for m in msgs))
    assert len(st.data["pdf_images"]) == 4
    wd = Path(st.data["workdir"])
    assert wd.exists()

    # Double-tapping DONE_PDF simultaneously must produce ONLY 1 PDF and clean workdir cleanly
    d1, d2 = member_msg(conv_h.DONE_PDF, uid=303), member_msg(conv_h.DONE_PDF, uid=303)
    await asyncio.gather(conv_h.finish_images_pdf(d1, st), conv_h.finish_images_pdf(d2, st))
    assert d1.answer_document.await_count + d2.answer_document.await_count == 1
    assert not wd.exists()

    # 2. Archiver: 3 concurrent files sent for ZIP must ALL be archived into ONE ZIP!
    a_files = []
    for i in range(3):
        f = tmp_path / f"f{i}.txt"
        f.write_text(f"data-{i}", encoding="utf-8")
        a_files.append(f)
    it2 = iter(a_files)

    async def slow_save_arch(bot, msg, dest):
        src = next(it2)
        await asyncio.sleep(0.02)
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / src.name
        dst.write_bytes(src.read_bytes())
        return dst

    monkeypatch.setattr(arch_h, "save_incoming", slow_save_arch)
    st_a = MemberState(arch_h.ArchSG.collect, {"action": "zip", "fmt": "zip", "files": [], "workdir": None})
    amsgs = [member_msg(uid=304, doc_name=f"f{i}.txt") for i in range(3)]
    await asyncio.gather(*(arch_h.receive_file(m, st_a) for m in amsgs))
    assert len(st_a.data["files"]) == 3
    awd = Path(st_a.data["workdir"])

    ad1, ad2 = member_msg(arch_h.DONE, uid=304), member_msg(arch_h.DONE, uid=304)
    await asyncio.gather(arch_h.finish(ad1, st_a), arch_h.finish(ad2, st_a))
    assert ad1.answer_document.await_count + ad2.answer_document.await_count == 1
    assert not awd.exists()


async def test_member3_new_image_quality_changer_end_to_end(tmp_path, monkeypatch):
    # Real 2000x1400 detailed image processed across ALL 5 quality tiers
    src = make_detailed_photo(tmp_path / "photo.png", 2000, 1400)
    results = {}
    for preset in ("high", "medium", "low", "compact", "enhance"):
        out, info = await iq_s.change_quality(src, tmp_path / f"out_{preset}", preset)
        assert out.exists() and out.stat().st_size > 0
        results[preset] = (out, info)

    # Dimensions obey tier ceilings & enhance upscales smoothly up to 3200px
    assert results["high"][1].width == 2000 and results["high"][1].height == 1400
    assert max(results["medium"][1].width, results["medium"][1].height) <= 1600
    assert max(results["low"][1].width, results["low"][1].height) <= 1080
    assert max(results["compact"][1].width, results["compact"][1].height) <= 720
    assert max(results["enhance"][1].width, results["enhance"][1].height) >= 3200
    # Monotonic compression across quality tiers
    assert results["compact"][1].size_bytes < results["low"][1].size_bytes < results["medium"][1].size_bytes < results["high"][1].size_bytes

    # Full Telegram handler flow: open -> send image -> pick Low -> pick High -> Back cleans workdir
    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / "photo.png"
        dst.write_bytes(src.read_bytes())
        return dst

    monkeypatch.setattr(iq_h, "save_incoming", fake_save)
    st = MemberState()
    await iq_h.open_tool(member_msg(iq_h.LABEL, uid=305), st)
    assert await st.get_state() == iq_h.ImageQualitySG.waiting_image.state

    m_img = member_msg(uid=305)
    m_img.photo = [SimpleNamespace(file_unique_id="IQ1", file_size=5000)]
    await iq_h.receive_image(m_img, st)
    assert await st.get_state() == iq_h.ImageQualitySG.choose_quality.state
    wd = Path(st.data["workdir"])
    assert wd.exists()

    m_low = member_msg(iq_s.Q_LOW, uid=305)
    await iq_h.apply_quality(m_low, st)
    assert m_low.answer_document.await_count == 1
    assert config.BOT_SIGNATURE in m_low.answer_document.await_args.kwargs["caption"]

    # Step back cleans workdir and returns to waiting_image
    await core_h.prev_menu(member_msg(keyboards.BTN_PREV, uid=305), st)
    assert await st.get_state() == iq_h.ImageQualitySG.waiting_image.state
    assert not wd.exists()


async def test_member3_new_video_quality_changer_landscape_and_portrait(tmp_path, monkeypatch):
    # 1. Real landscape 1280x720 MP4 with audio -> re-encode to 480p and 240p
    land = tmp_path / "land.mp4"
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=duration=2:size=1280x720:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(land),
    )
    out480, sum480 = await vq_s.change_quality(land, tmp_path / "o480", "480")
    out240, sum240 = await vq_s.change_quality(land, tmp_path / "o240", "240")
    assert sum480.height == 480 and sum480.width % 2 == 0 and sum480.has_audio
    assert sum240.height == 240 and sum240.width % 2 == 0 and sum240.size_bytes < sum480.size_bytes

    # 2. Real portrait/vertical 720x1280 mobile video -> 480p must scale short side to 480x854 (NOT 270x480!)
    port = tmp_path / "reel.mp4"
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=duration=1:size=720x1280:rate=10",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(port),
    )
    out_p, sum_p = await vq_s.change_quality(port, tmp_path / "op", "480")
    assert sum_p.width == 480 and sum_p.height > 800 and not sum_p.has_audio

    # 3. Full Telegram handler flow + Back cleans workdir
    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / "land.mp4"
        dst.write_bytes(land.read_bytes())
        return dst

    monkeypatch.setattr(vq_h, "save_incoming", fake_save)
    st = MemberState()
    await vq_h.open_tool(member_msg(vq_h.LABEL, uid=306), st)
    assert await st.get_state() == vq_h.VideoQualitySG.waiting_video.state

    m_vid = member_msg(uid=306)
    m_vid.video = SimpleNamespace(file_name="land.mp4", file_size=50000, file_unique_id="VQ1")
    await vq_h.receive_video(m_vid, st)
    assert await st.get_state() == vq_h.VideoQualitySG.choose_quality.state
    wd = Path(st.data["workdir"])
    assert wd.exists()

    m_360 = member_msg(vq_s.Q_360, uid=306)
    await vq_h.apply_quality(m_360, st)
    assert m_360.answer_video.await_count == 1
    assert "360p" in m_360.answer_video.await_args.kwargs["caption"]
    assert config.BOT_SIGNATURE in m_360.answer_video.await_args.kwargs["caption"]

    await core_h.prev_menu(member_msg(keyboards.BTN_PREV, uid=306), st)
    assert await st.get_state() == vq_h.VideoQualitySG.waiting_video.state
    assert not wd.exists()


# ==================== MEMBER 4: Music Finder / QR / Voice-to-Text ====================

async def test_member4_music_cover_fallback_and_image_doc_ocr(tmp_path, monkeypatch):
    # 1. Corrupt cover photo send falls back gracefully to text result with MP3/MP4 buttons
    bad_cover = tmp_path / "bad.jpg"
    bad_cover.write_bytes(b"NOT_JPEG")
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=bad_cover))
    m = member_msg(uid=404)
    m.answer_photo = AsyncMock(side_effect=RuntimeError("PHOTO_INVALID_DIMENSIONS"))
    st = MemberState(mf_h.MusicSG.waiting)
    await mf_h._send_track_result(
        m, st,
        {"title": "Hit", "artist": "Singer", "album": "", "year": "2024", "cover_url": "http://x/c.jpg", "shazam_url": ""},
        tmp_path,
        auto_send_audio=False,
    )
    assert m.answer.await_count == 1
    assert m.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "mf:dl"

    # 2. Image sent as Document (.png) routes to OCR search instead of crashing FFmpeg
    img = tmp_path / "title.png"
    im = Image.new("RGB", (900, 220), "white")
    ImageDraw.Draw(im).text((30, 60), "Chavoshi", fill="black", font=ImageFont.load_default(size=72))
    im.save(img)

    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / "title.png"
        dst.write_bytes(img.read_bytes())
        return dst

    monkeypatch.setattr(mf_h, "save_incoming", fake_save)
    monkeypatch.setattr(mf_s, "search_by_text", AsyncMock(return_value={
        "title": "Lebase No", "artist": "Mohsen Chavoshi", "album": "", "year": "", "cover_url": "", "shazam_url": "",
    }))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=None))
    m_doc = member_msg(uid=404, doc_name="title.png")
    await mf_h.handle_media(m_doc, st)
    assert st.data["last_query"] == "Mohsen Chavoshi - Lebase No"


# ==================== MEMBER 5: Translator, Queue Accounting & Middleware Fixes ====================

async def test_member5_queue_accounting_and_middleware_callback_nav(tmp_path, monkeypatch):
    # 1. QueueManager waiting_jobs never goes negative when a running job raises while another waits!
    qm = QueueManager(1)
    started = asyncio.Event()

    async def failing_job():
        started.set()
        await asyncio.sleep(0.04)
        raise RuntimeError("boom")

    async def ok_job():
        await asyncio.sleep(0.01)
        return "done"

    t1 = asyncio.create_task(qm.run(failing_job))
    await started.wait()
    t2 = asyncio.create_task(qm.run(ok_job))
    await asyncio.sleep(0.01)
    assert qm.waiting_jobs == 1 and qm.active_jobs == 1

    with pytest.raises(RuntimeError, match="boom"):
        await t1
    assert await t2 == "done"
    assert qm.waiting_jobs == 0 and qm.active_jobs == 0

    # 2. AccessAndThrottleMiddleware never throttles MENU_TEXTS navigation AND blocks banned CallbackQuery
    db.set_path(tmp_path / "m5.db")
    await db.init_db()
    monkeypatch.setattr(middlewares, "settings", SimpleNamespace(admin_id=999))
    mw = middlewares.AccessAndThrottleMiddleware(cooldown=10.0)
    passed = []

    async def ok(ev, data):
        passed.append(ev)
        return "ok"

    u = SimpleNamespace(id=505, is_bot=False)
    nav1 = Message.model_construct(message_id=1, text=keyboards.BTN_TOOLS, from_user=u)
    nav2 = Message.model_construct(message_id=2, text=keyboards.TOOL_LABELS["quality"], from_user=u)
    nav3 = Message.model_construct(message_id=3, text=keyboards.BTN_CRYPTO, from_user=u)
    assert await mw(ok, nav1, {"event_from_user": u}) == "ok"
    assert await mw(ok, nav2, {"event_from_user": u}) == "ok"
    assert await mw(ok, nav3, {"event_from_user": u}) == "ok"
    assert len(passed) == 3

    # Banned user blocked even on CallbackQuery
    await db.set_banned(606, True)
    bu = SimpleNamespace(id=606, is_bot=False)
    cb = CallbackQuery.model_construct(id="cb1", from_user=bu, chat_instance="ci", data="mf:dl")
    assert await mw(ok, cb, {"event_from_user": bu}) is None


async def test_member4_whisper_pyav19_wav_float32_loader(tmp_path):
    """Ensure 16kHz mono WAV loads directly to float32 numpy array (immune to PyAV 19 metadata_errors removal)."""
    wav = tmp_path / "tone.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-ar", "16000", "-ac", "1", str(wav))
    arr = vt_s._load_wav_float32(wav)
    assert isinstance(arr, np.ndarray) and arr.dtype == np.float32 and 15000 <= len(arr) <= 17000
    assert float(np.max(np.abs(arr))) <= 1.0


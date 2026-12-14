"""Comprehensive real tests for the major Chanteh upgrade:
- Flat 31-format Converter (pagination, ordering, real multi-format conversions)
- Web-wide Music Finder (SoundCloud -> Apple Music -> Spotify priority links + direct MP3 button)
- Local ONNX Neural Super-Resolution (SPAN + ESPCN) + automatic OpenCV fallback
- RTX-VSR-inspired FFmpeg Video Enhancement (deblock + hqdn3d + Lanczos + FidelityFX CAS + eq)
- Clear structured Persian Guide / Capabilities / Limitations on all 10 tools
- Bot Signature & zero visual watermark guard
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from core.config import BOT_SIGNATURE, SR_DIR, tool
from modules.archiver import handler as arch_h
from modules.converter import handler as conv_h, service as conv_s
from modules.downloader import handler as dl_h
from modules.file_fetcher import handler as ff_h
from modules.image_quality import handler as iq_h, service as iq_s
from modules.music_finder import handler as mf_h, service as mf_s
from modules.qrcode_tool import handler as qr_h
from modules.translator import handler as tr_h
from modules.video_quality import handler as vq_h, service as vq_s
from modules.voice_to_text import handler as vt_h


class SimState:
    def __init__(self):
        self.state = None
        self.data = {}

    async def set_state(self, s):
        self.state = s.state if hasattr(s, "state") else s

    async def get_state(self):
        return self.state

    async def update_data(self, **kw):
        self.data.update(kw)

    async def get_data(self):
        return dict(self.data)

    async def clear(self):
        self.state = None
        self.data = {}


def make_msg(text="", user_id=777):
    replies: list[dict] = []

    async def _answer(t, **kw):
        replies.append({"text": t, "kw": kw})
        return SimpleNamespace(delete=lambda: None, edit_text=lambda *a, **k: None)

    async def _answer_photo(*a, **kw):
        replies.append({"photo": True, "text": kw.get("caption", ""), "kw": kw})

    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=user_id, username="tester", full_name="Tester"),
        chat=SimpleNamespace(id=user_id),
        bot=SimpleNamespace(),
        replies=replies,
        answer=_answer,
        answer_photo=_answer_photo,
    )


def _ffmpeg(*args: str) -> None:
    subprocess.run([tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


# ---------------------------------------------------------------------------
# 1. Flat 31-Format Converter
# ---------------------------------------------------------------------------


def test_converter_flat_31_formats_order_and_pagination():
    keys = list(conv_s.TARGETS.keys())
    assert len(keys) == 34 and {'video_sticker', 'ocr_pdf'} <= set(keys)
    assert "pdf_compress" not in keys  # Compression moved exclusively to Archiver -> Smart Compression
    # Top page must expose the highest-demand individual formats directly (including GIF in top 4 + PDF merge!)
    page0 = keys[: conv_h.PER_PAGE]
    assert keys.index("gif") < 4
    for must_have in ("pdf", "docx", "mp3", "mp4", "gif", "png", "jpg", "ogg", "webp", "sticker", "pdf_merge", "wav"):
        assert must_have in page0
    assert conv_h.total_pages() == 3
    # Every target has a unique label and clear Persian guidance
    assert len(set(conv_s.TARGETS.values())) == len(keys)
    for k in keys:
        assert conv_s.target_hint(k)


async def test_converter_direct_typing_shortcut_md_docx_and_pdf_html(tmp_path: Path):
    from docx import Document

    # 1. Direct format typing shortcut on ConvertSG.target (no need to paginate!)
    st = SimState()
    await conv_h.open_tool(make_msg(conv_h.LABEL), st)
    await conv_h.invalid_target(make_msg(".FLAC"), st)
    assert await st.get_state() == conv_h.ConvertSG.file.state and st.data["target"] == "flac"

    # 2. Native Markdown -> RTL-aware DOCX (headings + bullet + bold without raw '#' markers)
    md_src = tmp_path / "guide.md"
    md_src.write_text("# عنوان چنته\n\n- مورد **مهم** اول\n\nپاراگراف معمولی با `code`.", encoding="utf-8")
    docx_out = (await conv_s.convert("docx", md_src, tmp_path / "md2docx"))[0]
    d = Document(docx_out)
    full_txt = "\n".join(p.text for p in d.paragraphs)
    assert "عنوان چنته" in full_txt and "مورد مهم اول" in full_txt and "#" not in full_txt and "**" not in full_txt

    # 3. Structured PDF -> HTML via PyMuPDF
    pdf_out = (await conv_s.convert("pdf", docx_out, tmp_path / "to_pdf"))[0]
    html_out = (await conv_s.convert("html", pdf_out, tmp_path / "pdf2html"))[0]
    html_txt = html_out.read_text(encoding="utf-8")
    assert "<section" in html_txt and html_out.stat().st_size > 100

    # 4. Transparent PNG -> AVIF preserves alpha channel
    alpha_png = tmp_path / "alpha.png"
    Image.new("RGBA", (64, 64), (20, 140, 220, 128)).save(alpha_png)
    avif_out = (await conv_s.convert("avif", alpha_png, tmp_path / "to_avif"))[0]
    with Image.open(avif_out) as im_a:
        assert "A" in im_a.mode


def test_resource_limits_health_and_qr_wifi_shorthand(tmp_path: Path):
    from core.config import settings
    from modules.archiver import service as arch_s
    from modules.qrcode_tool import service as qr_s
    from modules.voice_to_text import service as vt_s
    from utils.sys_health import collect_health, format_health_html

    # Sensible local CPU/RAM/disk ceilings
    assert 1 <= settings.ffmpeg_threads <= 8
    assert settings.temp_max_age_seconds <= 1800
    assert vq_s.MAX_ENHANCE_VIDEO_SECONDS == 180
    assert vq_s.MAX_VIDEO_SECONDS == 600
    assert vt_s.MAX_AUDIO_SECONDS == 1200
    assert arch_s.MAX_EXTRACT_BYTES == 250 * 1024 * 1024
    assert conv_s.MAX_MEDIA_SECONDS == 900

    # System health snapshot for /admin
    snap = collect_health()
    assert snap.job_limit >= 1 and snap.sr_models >= 2
    health_html = format_health_html(snap)
    assert "CPU" in health_html and "RAM" in health_html and "FFmpeg" in health_html

    # Effortless Wi-Fi QR shorthand -> standard ZXing WIFI payload -> roundtrip decode
    assert qr_s.normalize_qr_input("wifi: MyHome / Secret123") == "WIFI:T:WPA;S:MyHome;P:Secret123;;"
    assert qr_s.normalize_qr_input("وای‌فای: CafeNet / ") == "WIFI:T:nopass;S:CafeNet;P:;;"
    assert qr_s.normalize_qr_input("https://example.com") == "https://example.com"
    qr_png = qr_s.generate_qr("wifi: ChantehNet / Pass2026", tmp_path)
    decoded = qr_s.decode_qr(qr_png)
    assert decoded and decoded[0] == "WIFI:T:WPA;S:ChantehNet;P:Pass2026;;"


async def test_converter_new_real_formats(tmp_path: Path):
    # Image -> BMP, TIFF, ICO, AVIF, SVG, PDF
    src_img = tmp_path / "sample.png"
    im = Image.new("RGB", (180, 120), (30, 80, 160))
    ImageDraw.Draw(im).rectangle((20, 20, 160, 100), fill=(240, 200, 40))
    im.save(src_img)

    for fmt, ext in (("bmp", ".bmp"), ("tiff", ".tiff"), ("ico", ".ico"), ("avif", ".avif"), ("svg", ".svg")):
        outs = await conv_s.convert(fmt, src_img, tmp_path / f"img_{fmt}")
        assert len(outs) == 1 and outs[0].suffix == ext and outs[0].stat().st_size > 0

    # Text -> DOCX, PDF, HTML, MD, TXT
    src_txt = tmp_path / "note.txt"
    src_txt.write_text("Hello Chanteh\nSecond line for testing.", encoding="utf-8")
    docx_out = (await conv_s.convert("docx", src_txt, tmp_path / "to_docx"))[0]
    assert docx_out.suffix == ".docx" and docx_out.stat().st_size > 0
    html_out = (await conv_s.convert("html", docx_out, tmp_path / "to_html"))[0]
    assert html_out.suffix == ".html" and "Chanteh" in html_out.read_text(encoding="utf-8")
    md_out = (await conv_s.convert("md", docx_out, tmp_path / "to_md"))[0]
    assert md_out.suffix == ".md" and "Chanteh" in md_out.read_text(encoding="utf-8")

    # PDF -> MD (via pymupdf4llm) & PDF -> SVG (via PyMuPDF)
    pdf_out = (await conv_s.convert("pdf", docx_out, tmp_path / "to_pdf"))[0]
    assert pdf_out.read_bytes().startswith(b"%PDF")
    pdf_md = (await conv_s.convert("md", pdf_out, tmp_path / "pdf_md"))[0]
    assert pdf_md.suffix == ".md" and "Chanteh" in pdf_md.read_text(encoding="utf-8")
    pdf_svgs = await conv_s.convert("svg", pdf_out, tmp_path / "pdf_svg")
    assert pdf_svgs and pdf_svgs[0].suffix == ".svg" and "<svg" in pdf_svgs[0].read_text(encoding="utf-8")

    # Audio -> FLAC, AAC, OPUS, WAV
    wav = tmp_path / "tone.wav"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(wav))
    for afmt, aext in (("flac", ".flac"), ("aac", ".aac"), ("opus", ".opus"), ("wav", ".wav")):
        aout = (await conv_s.convert(afmt, wav, tmp_path / f"aud_{afmt}"))[0]
        assert aout.suffix == aext and aout.stat().st_size > 0

    # Video -> MKV, MOV, AVI, WEBM
    vid = tmp_path / "clip.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(vid),
    )
    for vfmt, vext in (("mkv", ".mkv"), ("mov", ".mov"), ("avi", ".avi"), ("webm", ".webm")):
        vout = (await conv_s.convert(vfmt, vid, tmp_path / f"vid_{vfmt}"))[0]
        assert vout.suffix == vext and vout.stat().st_size > 0


# ---------------------------------------------------------------------------
# 2. Web-Wide Music Finder Priority Links & Direct MP3 Button
# ---------------------------------------------------------------------------


def test_music_finder_url_classification_and_priority_order():
    assert mf_s.classify_music_url("https://soundcloud.com/artist-name/great-song") == "soundcloud"
    assert mf_s.classify_music_url("https://soundcloud.com/tags/persian") is None  # not a track
    assert mf_s.classify_music_url("https://music.apple.com/us/album/song/123?i=456") == "apple_music"
    assert mf_s.classify_music_url("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT") == "spotify"
    assert mf_s.classify_music_url("https://www.shazam.com/track/12345/demo") == "shazam"

    info = {
        "title": "Blinding Lights",
        "artist": "The Weeknd",
        "album": "After Hours",
        "year": "2020",
        "shazam_url": "https://www.shazam.com/track/999/blinding-lights",
        "links": {
            "spotify": "https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b",
            "apple_music": "https://music.apple.com/us/album/blinding-lights/1499378108",
            "soundcloud": "https://soundcloud.com/theweeknd/blinding-lights",
        },
    }
    rendered = mf_s.format_info(info)
    i_sc = rendered.index("SoundCloud")
    i_am = rendered.index("Apple Music")
    i_sp = rendered.index("Spotify")
    i_sh = rendered.index("Shazam")
    assert i_sc < i_am < i_sp < i_sh


async def test_music_finder_handler_shows_links_and_direct_mp3_button(monkeypatch, tmp_path: Path):
    async def fake_enrich(info: dict, timeout: float = 9.0):
        out = dict(info)
        out["links"] = {
            "soundcloud": "https://soundcloud.com/demo/track",
            "apple_music": "https://music.apple.com/us/album/demo/1",
            "spotify": "https://open.spotify.com/track/abc123",
        }
        return out

    async def fake_cover(url, wd):
        return None

    monkeypatch.setattr(mf_s, "enrich_links", fake_enrich)
    monkeypatch.setattr(mf_s, "fetch_cover", fake_cover)

    msg = make_msg()
    st = SimState()
    await mf_h._send_track_result(msg, st, {"title": "Demo", "artist": "Singer"}, tmp_path, auto_send_audio=False)
    assert len(msg.replies) == 1
    reply = msg.replies[0]
    assert reply["text"].index("SoundCloud") < reply["text"].index("Apple Music") < reply["text"].index("Spotify")
    kb = reply["kw"]["reply_markup"]
    cb_datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "mf:dl" in cb_datas and "mf:vid" in cb_datas and "mf:remix" in cb_datas and "mf:ai" in cb_datas
    assert st.data["last_sc_url"] == "https://soundcloud.com/demo/track"


# ---------------------------------------------------------------------------
# 3. Local ONNX Neural Super-Resolution (SPAN + ESPCN) & OpenCV Fallback
# ---------------------------------------------------------------------------


async def test_image_quality_real_onnx_neural_sr_and_fallback(tmp_path: Path, monkeypatch):
    assert (SR_DIR / iq_s.SPAN_MODEL_NAME).is_file()
    assert (SR_DIR / iq_s.ESPCN_MODEL_NAME).is_file()

    src = tmp_path / "small_photo.jpg"
    im = Image.new("RGB", (180, 120), (40, 90, 140))
    d = ImageDraw.Draw(im)
    d.rectangle((20, 20, 160, 100), outline=(255, 220, 60), width=4)
    d.line((20, 20, 160, 100), fill=(255, 255, 255), width=3)
    im.save(src, "JPEG", quality=60)

    out, info = await iq_s.change_quality(src, tmp_path / "sr_out", "enhance")
    assert out.exists() and out.stat().st_size > 0
    assert info.width == 360 and info.height == 240
    assert "AI Neural" in info.engine and any(k in info.engine for k in ("Real-ESRGAN", "SPAN"))

    # Automatic fallback when models directory has no ONNX weights
    monkeypatch.setattr(iq_s, "SR_DIR", tmp_path / "no_models")
    out_fb, info_fb = await iq_s.change_quality(src, tmp_path / "fb_out", "enhance")
    assert out_fb.exists() and info_fb.width == 360 and info_fb.height == 240
    assert info_fb.engine == "OpenCV Clarity"


# ---------------------------------------------------------------------------
# 4. RTX-VSR-Inspired FFmpeg Video Enhancement
# ---------------------------------------------------------------------------


async def test_video_quality_rtx_style_enhance(tmp_path: Path):
    src = tmp_path / "lowres.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=duration=1:size=320x180:rate=12",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src),
    )
    out, summary = await vq_s.change_quality(src, tmp_path / "vq_out", "enhance_720")
    assert out.exists() and out.stat().st_size > 0
    assert out.name.endswith("_enhanced_720p.mp4")
    assert summary.height == 720 and summary.width == 1280 and summary.enhanced is True


# ---------------------------------------------------------------------------
# 5. Structured Persian Guide / Capabilities / Limitations on ALL 10 Tools
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mod_h",
    [dl_h, ff_h, conv_h, arch_h, iq_h, vq_h, mf_h, qr_h, vt_h, tr_h],
)
async def test_every_tool_shows_clear_guide_capabilities_and_limits(mod_h):
    msg = make_msg(mod_h.LABEL)
    st = SimState()
    await mod_h.open_tool(msg, st)
    combined = "\n".join(r["text"] for r in msg.replies)
    assert "کاربرد" in combined
    assert "الان چه بفرستید" in combined and "خروجی" in combined
    assert "محدودیت" in combined


# ---------------------------------------------------------------------------
# 6. Bot Signature & Zero Visual Watermark Guard
# ---------------------------------------------------------------------------


def test_bot_signature_and_no_visual_watermarks():
    assert BOT_SIGNATURE == "📥 @ChantehTools_bot"
    iq_src = Path(iq_s.__file__).read_text(encoding="utf-8")
    vq_src = Path(vq_s.__file__).read_text(encoding="utf-8")
    assert "drawtext" not in vq_src
    assert "دریافت شده از ربات چنته" not in iq_src and "دریافت شده از ربات چنته" not in vq_src

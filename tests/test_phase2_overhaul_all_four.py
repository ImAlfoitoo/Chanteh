"""Lightweight automated verification for Phase 2 Overhaul:
1. Format Converter (compression completely removed).
2. Archiver Universal Smart Compression (all file types incl. PDF, Image, Office DOCX, Archives, General + deleted A_PDF_COMPRESS + Chanteh download link).
3. Dedicated Web Optimizer sub-agent (Core Web Vitals: WebP/AVIF/JPEG/PNG, responsive resize, HTML/CSS/JS/SVG/JSON minification, batch bundle, speed metrics).
4. Rebuilt Music Finder (zero pre-menu UX, GTCRN + ShazamIO pipeline, real MP3 ID3 tags + cover art, neutral Inline video/remix/AI options).
5. Fixed & Hardened Speech-to-Text (Inline language selector, voice/video_note intake, .txt / .srt / .docx / .pdf exports, limit_bypass long text).
6. Strict UI Color Rule & Dispatcher mounting verification.
"""
from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from core import handlers as core_h
from core import keyboards
from core.config import tool
from core.sections import all_module_names
from database import db
from modules.archiver import handler as arch_h, service as arch_s
from modules.converter import handler as conv_h, service as conv_s
from modules.music_finder import handler as mf_h, service as mf_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from modules.web_optimizer import handler as web_h, service as web_s


class SimState:
    def __init__(self, state: str | None = None, data: dict | None = None):
        self._state = state
        self._data: dict = dict(data or {})

    async def set_state(self, state):
        self._state = getattr(state, "state", state)

    async def get_state(self):
        return self._state

    async def update_data(self, **kw):
        self._data.update(kw)

    async def get_data(self):
        return dict(self._data)

    async def clear(self):
        self._state = None
        self._data.clear()


def _sim_msg(text: str = "", uid: int = 801):
    m = SimpleNamespace()
    m.text = text
    m.caption = None
    m.from_user = SimpleNamespace(id=uid, username=f"u{uid}", first_name="Test", is_bot=False)
    m.chat = SimpleNamespace(id=uid)
    m.bot = SimpleNamespace(
        download=AsyncMock(),
        send_chat_action=AsyncMock(),
        get_me=AsyncMock(return_value=SimpleNamespace(username="ChantehTools_bot")),
    )
    m.document = m.photo = m.video = m.audio = m.voice = m.animation = m.video_note = m.sticker = None
    m.answer = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock(), message_id=101))
    m.edit_text = AsyncMock()
    m.edit_reply_markup = AsyncMock()
    m.answer_document = AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC_FID"), message_id=102))
    m.answer_photo = AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO_FID")], message_id=103))
    m.answer_video = AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID_FID"), message_id=104))
    m.answer_audio = AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD_FID"), message_id=105))
    m.answer_voice = AsyncMock(return_value=SimpleNamespace(voice=SimpleNamespace(file_id="VOI_FID"), message_id=106))
    return m


def _assert_strict_reply_colors(markup):
    for row in markup.keyboard:
        for btn in row:
            if btn.text == keyboards.BTN_BACK:
                assert btn.style == "danger", f"Home must be red/danger, got {btn.style}"
            elif btn.text == keyboards.BTN_PREV:
                assert btn.style == "primary", f"Back must be blue/primary, got {btn.style}"
            else:
                assert btn.style is None, f"Unexpected color on reply button {btn.text!r}: {btn.style}"


def _assert_neutral_inline(markup):
    for row in markup.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected color on inline button {btn.text!r}: {btn.style}"


def _make_rich_image(path: Path, size: tuple[int, int] = (1400, 900), mode: str = "RGB") -> Path:
    im = Image.new(mode, size, (30, 65, 130, 220) if mode == "RGBA" else (30, 65, 130))
    draw = ImageDraw.Draw(im)
    for x in range(0, size[0], 40):
        draw.rectangle((x, 20, x + 22, size[1] - 20), fill=(210, 120, (x * 3) % 255))
    im.save(path)
    return path


def _make_sample_pdf(path: Path) -> Path:
    img = path.with_suffix(".png")
    _make_rich_image(img, (1000, 700))
    with Image.open(img) as im:
        im.save(path, "PDF", resolution=150)
    img.unlink(missing_ok=True)
    return path


def _make_photo_image(path: Path, size: tuple[int, int] = (1200, 800)) -> Path:
    """Create a realistic high-entropy photographic gradient+texture image (heavy as PNG, shrinks well!)."""
    import numpy as np

    rng = np.random.default_rng(42)
    h, w = size[1], size[0]
    y = np.linspace(20, 230, h, dtype=np.float32)[:, None]
    x = np.linspace(30, 220, w, dtype=np.float32)[None, :]
    r = np.clip(y + rng.normal(0, 12, (h, w)), 0, 255).astype(np.uint8)
    g = np.clip(x + rng.normal(0, 12, (h, w)), 0, 255).astype(np.uint8)
    b = np.clip(0.5 * (x + y) + rng.normal(0, 12, (h, w)), 0, 255).astype(np.uint8)
    Image.fromarray(np.stack([r, g, b], axis=-1), mode="RGB").save(path)
    return path


def _make_docx_with_embedded_image(path: Path, tmp_dir: Path) -> Path:
    from docx import Document
    from docx.shared import Inches

    img = _make_photo_image(tmp_dir / "embed.png", (1000, 700))
    doc = Document()
    doc.add_paragraph("گزارش آزمایشی چنته برای فشرده‌سازی سند Word")
    doc.add_picture(str(img), width=Inches(4))
    doc.save(str(path))
    return path


def _ffmpeg_make_wav(path: Path, dur: float = 1.5) -> Path:
    subprocess.run(
        [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}", str(path)],
        check=True,
    )
    return path


def _ffmpeg_make_silent_mp4(path: Path, dur: float = 1.0) -> Path:
    subprocess.run(
        [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c=blue:s=320x240:d={dur}", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    return path


# ---------------------------------------------------------------------------
# 1. Converter: Compression Completely Removed
# ---------------------------------------------------------------------------

async def test_1_converter_has_zero_compression_targets(tmp_path: Path):
    assert "pdf_compress" not in conv_s.TARGETS
    assert all("کاهش حجم" not in label for label in conv_s.TARGETS.values())
    assert len(conv_s.TARGETS) == 34 and {'video_sticker', 'ocr_pdf'} <= conv_s.TARGETS.keys()
    assert conv_h.total_pages() == 3

    # Calling convert("pdf_compress", ...) must raise Unsupported
    pdf = _make_sample_pdf(tmp_path / "doc.pdf")
    with pytest.raises(conv_s.Unsupported):
        await conv_s.convert("pdf_compress", pdf, tmp_path / "out")

    # Opening Converter displays pure format targets + strict reply colors
    st = SimState()
    m = _sim_msg(conv_h.LABEL, uid=801)
    await conv_h.open_tool(m, st)
    txt = m.answer.await_args.args[0]
    assert "کاهش حجم PDF" not in txt
    assert "<blockquote>" in txt and "</blockquote>" in txt
    _assert_strict_reply_colors(m.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m.answer.await_args.kwargs["reply_markup"])


# ---------------------------------------------------------------------------
# 2. Archiver: Universal Smart Compression & Deleted A_PDF_COMPRESS
# ---------------------------------------------------------------------------

async def test_2_archiver_universal_smart_compression_and_deep_link(tmp_path: Path, monkeypatch):
    from docx import Document

    db.set_path(tmp_path / "smart_comp.db")
    await db.init_db()

    # Dedicated PDF compression button & action are completely deleted
    assert not hasattr(arch_h, "A_PDF_COMPRESS")
    assert "pdf_compress" not in arch_h.ACTIONS.values()

    # A1. Photographic PNG smart compression -> shrinks dramatically via Progressive JPEG!
    photo_png = _make_photo_image(tmp_path / "photo.png", (1200, 800))
    img_out, img_note = await arch_s.smart_compress(photo_png, tmp_path / "c_img", level="strong")
    assert img_out.exists() and img_out.stat().st_size < photo_png.stat().st_size * 0.25 and img_note

    # A2. Flat graphic PNG -> NEVER bloated by JPEG, stays compact PNG <= original!
    flat_png = _make_rich_image(tmp_path / "ui_chart.png", (1600, 1000))
    flat_out, _ = await arch_s.smart_compress(flat_png, tmp_path / "c_flat", level="strong")
    assert flat_out.exists() and flat_out.stat().st_size <= flat_png.stat().st_size

    # B. Transparent PNG preserves alpha
    alpha_png = _make_rich_image(tmp_path / "logo.png", (800, 600), mode="RGBA")
    alpha_out, _ = await arch_s.smart_compress(alpha_png, tmp_path / "c_alpha")
    assert alpha_out.suffix == ".png"
    with Image.open(alpha_out) as im_a:
        assert "A" in im_a.mode or "transparency" in im_a.info

    # C. PDF smart compression (still valid PDF, never bloated)
    pdf = _make_sample_pdf(tmp_path / "slides.pdf")
    pdf_out, _ = await arch_s.smart_compress(pdf, tmp_path / "c_pdf", level="strong")
    assert pdf_out.suffix == ".pdf" and pdf_out.stat().st_size <= pdf.stat().st_size
    assert conv_s.pdf_page_count(pdf_out) == 1

    # D. Office DOCX smart compression (shrinks embedded PNG inside word/media/ & keeps valid .docx!)
    docx_src = _make_docx_with_embedded_image(tmp_path / "report.docx", tmp_path)
    docx_out, docx_note = await arch_s.smart_compress(docx_src, tmp_path / "c_docx", level="strong")
    assert docx_out.suffix == ".docx" and docx_out.stat().st_size < docx_src.stat().st_size
    assert "تصویر داخلی" in docx_note or "DOCX" in docx_note
    reopened = Document(str(docx_out))
    assert any("چنته" in p.text for p in reopened.paragraphs)

    # E. General text/data file -> compact archive
    log_file = tmp_path / "server.log"
    log_file.write_text(("INFO request handled cleanly\n" * 400), encoding="utf-8")
    gen_out, _ = await arch_s.smart_compress(log_file, tmp_path / "c_gen", level="balanced")
    assert gen_out.suffix in (".zip", ".7z") and gen_out.stat().st_size < log_file.stat().st_size

    # F. End-to-End Handler: Inline menu -> Smart Compress -> direct file + 1-tap Chanteh download link
    st = SimState()
    m_open = _sim_msg(arch_h.LABEL, uid=802)
    await arch_h.open_tool(m_open, st)
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m_open.answer.await_args_list[-1].kwargs["reply_markup"])

    cb_comp = SimpleNamespace(data="ar:act:compress", from_user=SimpleNamespace(id=802), message=_sim_msg(uid=802), answer=AsyncMock())
    await arch_h.cb_choose_action(cb_comp, st)
    assert await st.get_state() == arch_h.ArchSG.collect.state
    _assert_neutral_inline(cb_comp.message.answer.await_args.kwargs["reply_markup"])

    async def fake_save(bot, msg, dest: Path):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "report.docx"
        p.write_bytes(docx_src.read_bytes())
        return p

    monkeypatch.setattr(arch_h, "save_incoming", fake_save)
    m_doc = _sim_msg(uid=802)
    m_doc.document = SimpleNamespace(file_id="IN_DOCX", file_name="report.docx", file_size=docx_src.stat().st_size)
    await arch_h.receive_file(m_doc, st)

    assert m_doc.answer_document.await_count == 1
    card_kb = m_doc.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(card_kb)
    mklink_cb = next(b.callback_data for r in card_kb.inline_keyboard for b in r if (b.callback_data or "").startswith("ctx:mklink:"))
    link_msg = _sim_msg(uid=802)
    await core_h.cb_ctx_make_link(SimpleNamespace(data=mklink_cb, from_user=SimpleNamespace(id=802), message=link_msg, answer=AsyncMock()))
    assert "https://t.me/ChantehTools_bot?start=lm_" in link_msg.answer.await_args.args[0]


# ---------------------------------------------------------------------------
# 3. Dedicated Web Optimizer Sub-Agent (Core Web Vitals)
# ---------------------------------------------------------------------------

async def test_3_dedicated_web_optimizer_single_batch_minifiers_and_metrics(tmp_path: Path, monkeypatch):
    assert "web_optimizer" in keyboards.EXTRA_MODULE_ROUTERS
    assert "web_optimizer" in all_module_names()

    # A. Image optimization: WebP, AVIF, Progressive JPEG, PNG + responsive width resize
    hero = _make_rich_image(tmp_path / "hero.png", (1920, 1080))
    r_webp = await web_s.optimize_single(hero, tmp_path / "w1", preset="webp", max_width=768)
    assert r_webp.out_path.suffix == ".webp"
    assert r_webp.new_dims == (768, 432)
    assert r_webp.saved_pct > 50.0 and r_webp.speedup_x > 2.0
    assert r_webp.load_3g_after_ms < r_webp.load_3g_before_ms
    assert 'loading="lazy"' in r_webp.html_snippet and 'width="768"' in r_webp.html_snippet

    r_avif = await web_s.optimize_single(hero, tmp_path / "w2", preset="avif", max_width=1280)
    assert r_avif.out_path.suffix in (".avif", ".webp") and r_avif.new_dims == (1280, 720)

    r_jpg = await web_s.optimize_single(hero, tmp_path / "w3", preset="jpeg", max_width=400)
    assert r_jpg.out_path.suffix == ".jpg" and r_jpg.new_dims[0] == 400

    # B. Code Minifiers (HTML preserving <pre>, CSS, JS preserving https:// strings, SVG preserving viewBox, JSON)
    html_src = tmp_path / "index.html"
    html_src.write_text(
        "<!-- strip me -->\n<style> body { margin: 0; } </style>\n<pre>  keep   spaces  </pre>\n<div>   Hi   </div>\n",
        encoding="utf-8",
    )
    r_html = await web_s.optimize_single(html_src, tmp_path / "w_html")
    html_min = r_html.out_path.read_text(encoding="utf-8")
    assert "strip me" not in html_min and "body{margin:0}" in html_min and "  keep   spaces  " in html_min

    js_src = tmp_path / "app.js"
    js_src.write_text(
        '/* block comment */\n// line comment\nconst api = "https://cdn.example.com/v1"; // trailing comment\nconsole.log(api);\n',
        encoding="utf-8",
    )
    r_js = await web_s.optimize_single(js_src, tmp_path / "w_js")
    js_min = r_js.out_path.read_text(encoding="utf-8")
    assert "block comment" not in js_min and "line comment" not in js_min and 'https://cdn.example.com/v1' in js_min

    svg_src = tmp_path / "icon.svg"
    svg_src.write_text(
        '<!-- editor --><svg viewBox="0 0 24 24" inkscape:version="1.2"><metadata>junk</metadata>  <path d="M0 0h24v24H0z"/>  </svg>',
        encoding="utf-8",
    )
    r_svg = await web_s.optimize_single(svg_src, tmp_path / "w_svg")
    svg_min = r_svg.out_path.read_text(encoding="utf-8")
    assert "metadata" not in svg_min and "inkscape" not in svg_min and 'viewBox="0 0 24 24"' in svg_min

    # C. Batch optimization -> web_optimized_bundle.zip + img_snippets.html
    css_src = tmp_path / "main.css"
    css_src.write_text("/* c */ .card { padding: 12px;  border: 0; }\n", encoding="utf-8")
    bundle, results, metrics = await web_s.optimize_batch([hero, css_src, js_src], tmp_path / "batch_out", preset="webp", max_width=768)
    assert bundle.exists() and len(results) == 3 and metrics["saved_pct"] > 0
    with zipfile.ZipFile(bundle, "r") as zf:
        names = set(zf.namelist())
        assert "img_snippets.html" in names
        assert any(n.endswith(".webp") for n in names)
        assert any(n.endswith(".min.css") for n in names)

    # D. Handler Inline Controls (format, width, batch toggle) all strictly neutral
    st = SimState()
    m_open = _sim_msg(uid=803)
    await web_h.open_tool(m_open, st)
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m_open.answer.await_args_list[-1].kwargs["reply_markup"])

    c_fmt = SimpleNamespace(data="wo:fmt:avif", from_user=SimpleNamespace(id=803), message=_sim_msg(uid=803), answer=AsyncMock())
    await web_h.cb_set_format(c_fmt, st)
    assert (await st.get_data())["wo_preset"] == "avif"

    c_w = SimpleNamespace(data="wo:w:768", from_user=SimpleNamespace(id=803), message=_sim_msg(uid=803), answer=AsyncMock())
    await web_h.cb_set_width(c_w, st)
    assert (await st.get_data())["wo_width"] == 768


# ---------------------------------------------------------------------------
# 4. Rebuilt Music Finder (Zero Pre-Menu UX + Real MP3 Cover Art & ID3 Tags)
# ---------------------------------------------------------------------------

async def test_4_rebuilt_music_finder_seamless_ux_and_id3_cover_art(tmp_path: Path, monkeypatch):
    from mutagen.id3 import ID3

    db.set_path(tmp_path / "mf.db")
    await db.init_db()

    # A. Zero confusing pre-menus: open_tool uses Back/Home-only Reply keyboard
    st = SimState()
    m_open = _sim_msg(mf_h.LABEL, uid=804)
    await mf_h.open_tool(m_open, st)
    assert await st.get_state() == mf_h.MusicSG.waiting.state
    kb = m_open.answer.await_args.kwargs["reply_markup"]
    _assert_strict_reply_colors(kb)
    assert len(kb.keyboard) == 1  # ONLY the navigation row (Back + Home)!

    # B. Real MP3 conversion + mutagen ID3v2.3 tags + APIC cover art + <=320px Telegram thumbnail
    raw_wav = _ffmpeg_make_wav(tmp_path / "clip.wav", dur=1.2)
    cover_img = _make_rich_image(tmp_path / "cover.jpg", (800, 800))
    meta = {
        "title": "Nava",
        "artist": "Chanteh Band",
        "album": "Test Album",
        "year": "2026",
        "links": {"soundcloud": "https://soundcloud.com/chanteh/nava"},
    }
    mp3_path, tg_thumb = await mf_s.ensure_mp3_with_cover(raw_wav, tmp_path / "tagged", info=meta, cover_path=cover_img)
    assert mp3_path.suffix == ".mp3" and mp3_path.stat().st_size > 2000
    assert tg_thumb is not None and tg_thumb.exists()
    with Image.open(tg_thumb) as th:
        assert max(th.size) <= 320

    tags = ID3(str(mp3_path))
    assert str(tags["TIT2"]) == "Nava"
    assert str(tags["TPE1"]) == "Chanteh Band"
    assert str(tags["TALB"]) == "Test Album"
    assert any(k.startswith("APIC") for k in tags.keys())

    # C. End-to-End Voice Note -> Recognition -> Cover Card + Real Tagged MP3 + Neutral Inline Video/Remix/AI
    async def fake_save(bot, msg, dest: Path):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "voice.wav"
        p.write_bytes(raw_wav.read_bytes())
        return p

    monkeypatch.setattr(mf_h, "save_incoming", fake_save)
    monkeypatch.setattr(mf_s, "recognize", AsyncMock(return_value=dict(meta)))
    monkeypatch.setattr(mf_s, "enrich_links", AsyncMock(side_effect=lambda i: i))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=cover_img))
    monkeypatch.setattr(mf_h.dl_service, "download_query", AsyncMock(return_value=[mp3_path]))

    m_voice = _sim_msg(uid=804)
    m_voice.voice = SimpleNamespace(file_id="VOICE_1", file_unique_id="V1", file_size=4000)
    await mf_h.handle_media(m_voice, st)

    assert m_voice.answer_photo.await_count == 1
    assert m_voice.answer_audio.await_count == 1
    aud_kwargs = m_voice.answer_audio.await_args.kwargs
    assert aud_kwargs.get("title") == "Nava" and aud_kwargs.get("performer") == "Chanteh Band"
    assert aud_kwargs.get("thumbnail") is not None

    # Neutral Inline action bar must include Music Video (MP4), Remix, AI, and Share Link
    action_kb = m_voice.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(action_kb)
    cbs = {b.callback_data for r in action_kb.inline_keyboard for b in r}
    assert {"mf:vid", "mf:dl", "mf:remix", "mf:ai"}.issubset(cbs)
    assert any((cb or "").startswith("ctx:mklink:") for cb in cbs)


# ---------------------------------------------------------------------------
# 5. Fixed & Hardened Speech-to-Text (.txt / .srt / .docx / .pdf + limit_bypass)
# ---------------------------------------------------------------------------

async def test_5_voice_to_text_exports_video_note_and_limit_bypass(tmp_path: Path, monkeypatch):
    from docx import Document
    import pymupdf as fitz

    # A. Clean Inline language controls + Back/Home-only Reply keyboard on entry
    st = SimState()
    m_open = _sim_msg(vt_h.LABEL, uid=805)
    await vt_h.open_tool(m_open, st)
    assert await st.get_state() == vt_h.VoiceSG.media.state
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    inl_kb = m_open.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(inl_kb)
    assert any(b.callback_data == "vt:lang:fa" for r in inl_kb.inline_keyboard for b in r)

    # B. Real SubRip .srt, Persian RTL .docx, and compact UTF-8 .pdf exporters
    segs = [
        SimpleNamespace(start=0.0, end=2.45, text="سلام چنته!"),
        SimpleNamespace(start=3.1, end=6.2, text="آزمایش زیرنویس و خروجی فارسی و English 2026."),
    ]
    srt = vt_s.format_srt_segments(segs, persian=True)
    assert "00:00:00,000 --> 00:00:02,450" in srt and "00:00:03,100 --> 00:00:06,200" in srt

    sample_text = "سلام چنته!\nاین یک آزمایش واقعی برای خروجی Word و PDF به زبان فارسی و English است."
    docx_p = vt_s.export_docx(sample_text, tmp_path / "tr.docx", lang_label="فارسی (fa)")
    assert docx_p.exists() and docx_p.stat().st_size > 5000
    d = Document(str(docx_p))
    assert any("سلام چنته" in p.text for p in d.paragraphs)
    # Confirm native OOXML RTL <w:bidi/> flag is written
    assert any(p._p.find(".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}bidi") is not None for p in d.paragraphs)

    pdf_p = vt_s.export_pdf(sample_text, tmp_path / "tr.pdf", lang_label="فارسی (fa)")
    assert pdf_p.exists() and pdf_p.read_bytes().startswith(b"%PDF")
    with fitz.open(str(pdf_p)) as pdf_doc:
        assert len(pdf_doc) >= 1
        assert len(pdf_doc[0].get_text("text").strip()) > 10

    # C. Muted video (no audio track) fails cleanly with no_audio_stream instead of raw FFmpeg error
    silent_mp4 = _ffmpeg_make_silent_mp4(tmp_path / "silent.mp4")
    with pytest.raises(ValueError, match="no_audio_stream"):
        await vt_s.transcribe_rich(silent_mp4, tmp_path / "wd_silent")

    # D. End-to-End video_note transcription -> all 5 Inline exports (chat, .txt, .srt, .docx, .pdf) work!
    wav_sample = _ffmpeg_make_wav(tmp_path / "vnote.wav", dur=1.0)

    async def fake_save_vn(bot, msg, dest: Path):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "vnote.mp4"
        p.write_bytes(wav_sample.read_bytes())
        return p

    monkeypatch.setattr(vt_h, "save_incoming", fake_save_vn)
    monkeypatch.setattr(
        vt_s,
        "transcribe_rich",
        AsyncMock(return_value={"text": sample_text, "language": "fa", "ts_text": "[00:00 - 00:02] سلام چنته!", "srt_text": srt, "duration": 6.2}),
    )

    m_vn = _sim_msg(uid=805)
    m_vn.video_note = SimpleNamespace(file_id="VN_1", file_unique_id="VN1", file_size=3000)
    await vt_h.handle_media(m_vn, st)
    tr_kb = m_vn.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(tr_kb)
    tr_cbs = {b.callback_data for r in tr_kb.inline_keyboard for b in r}
    assert {"vt:chat", "vt:txt", "vt:srt", "vt:docx", "vt:pdf"}.issubset(tr_cbs)

    # Trigger each document export callback (.txt, .srt, .docx, .pdf) and verify real file delivery!
    for cb_data, fn in (
        ("vt:txt", vt_h.export_transcript_txt),
        ("vt:srt", vt_h.export_transcript_srt),
        ("vt:docx", vt_h.export_transcript_docx),
        ("vt:pdf", vt_h.export_transcript_pdf),
    ):
        call_msg = _sim_msg(uid=805)
        await fn(SimpleNamespace(data=cb_data, from_user=SimpleNamespace(id=805), message=call_msg, answer=AsyncMock()), st)
        assert call_msg.answer_document.await_count == 1, f"{cb_data} did not deliver document"

    # E. Long transcript (> 4200 chars) routes through limit_bypass + offers full export bar!
    long_text = ("این یک متن طولانی آزمایشی برای تست عبور از محدودیت تلگرام است. " * 90).strip()
    monkeypatch.setattr(
        vt_s,
        "transcribe_rich",
        AsyncMock(return_value={"text": long_text, "language": "fa", "ts_text": "", "srt_text": srt, "duration": 180.0}),
    )
    m_long = _sim_msg(uid=805)
    m_long.voice = SimpleNamespace(file_id="V_LONG", file_unique_id="VL1", file_size=5000)
    await vt_h.handle_media(m_long, st)
    assert m_long.answer_document.await_count == 1  # Auto .txt sent immediately
    long_kb = m_long.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(long_kb)
    long_cbs = [b.callback_data for r in long_kb.inline_keyboard for b in r]
    assert any((cb or "").startswith("lb:txt:") for cb in long_cbs)
    assert {"vt:txt", "vt:srt", "vt:docx", "vt:pdf"}.issubset(set(long_cbs))


# ---------------------------------------------------------------------------
# 6. Dispatcher Mount Integrity
# ---------------------------------------------------------------------------

def test_6_dispatcher_mounts_all_modules_including_web_optimizer():
    import main

    dp = main.build_dispatcher()
    mounted = {r.name for r in dp.sub_routers}
    for req in ("converter", "archiver", "web_optimizer", "music_finder", "voice_to_text", "downloader", "file_fetcher", "support"):
        assert req in mounted, f"Router {req!r} missing from Dispatcher!"

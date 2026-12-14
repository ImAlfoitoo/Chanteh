import asyncio
import wave
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pymupdf
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from modules.converter import service as converter
from modules.image_quality import service as images
from modules.noise_cancelling import service as noise
from modules.voice_to_text import service as voice


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "input.wav"
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        out.writeframes((np.sin(np.arange(64073) * .08) * 5000).astype("<i2").tobytes())
    return path


async def test_persian_fast_path_multipart_and_real_segment_times(clip, tmp_path, monkeypatch):
    received = {}

    async def transcribe(request):
        form = await request.post()
        received.update(model=form["model"], language=form["language"], auth=request.headers["Authorization"],
                        audio=form["file"].file.read(4), fmt=form["response_format"])
        return web.json_response({"segments": [
            {"start": 0.2, "end": 1.25, "text": "سلام, خوبي?"},
            {"start": 2.6, "end": 3.9, "text": "كتاب من"},
        ]})

    app = web.Application()
    app.router.add_post("/stt", transcribe)
    monkeypatch.setattr(voice, "settings", replace(voice.settings, groq_api_key="test-key", proxy_url=""))
    monkeypatch.setattr(voice, "get_model", lambda: pytest.fail("Unexpected local inference"))
    async with TestServer(app) as server:
        monkeypatch.setattr(voice, "_GROQ_URL", str(server.make_url("/stt")))
        result = await voice.transcribe_rich(clip, tmp_path / "prep", "fa")
    assert received == dict(model="whisper-large-v3-turbo", language="fa", auth="Bearer test-key",
                            audio=b"RIFF", fmt="verbose_json")
    assert result["text"] == "سلام، خوبی؟\nکتاب من."
    assert "00:00:00,200 --> 00:00:01,250\nسلام، خوبی؟" in result["srt_text"]
    assert "کتاب من." in result["ts_text"]


@pytest.mark.parametrize("failure", ["quota", "invalid", "timeout", "offline", "auto", "oversize"])
async def test_provider_fallback_reuses_prepared_wav(clip, tmp_path, monkeypatch, failure):
    key = "" if failure == "offline" else "fake"
    lang = None if failure == "auto" else "fa"
    monkeypatch.setattr(voice, "settings", replace(voice.settings, groq_api_key=key, proxy_url=""))
    prepare = AsyncMock(return_value=clip)
    monkeypatch.setattr(voice, "_prepare_and_validate", prepare)
    if failure == "oversize":
        monkeypatch.setattr(voice, "_GROQ_MAX_BYTES", clip.stat().st_size)
    if failure == "timeout":
        monkeypatch.setattr(voice, "_FAST_PATH_SECONDS", 0.05)
    response = AsyncMock()
    response.status = 429 if failure == "quota" else 200
    response.json.return_value = {"segments": [{"text": "سلام", "start": 1, "end": 0}]}
    if failure == "timeout":
        response.json.side_effect = asyncio.Event().wait
    session = Mock()
    session.post.return_value = AsyncMock()
    session.post.return_value.__aenter__.return_value = response
    transport = AsyncMock()
    transport.__aenter__.return_value = (session, None)
    monkeypatch.setattr(voice, "http_session", Mock(return_value=transport))
    model = Mock(spec=["transcribe"])
    model.transcribe.return_value = ([SimpleNamespace(start=0., end=3.8, text="پاسخ محلي")],
                                     SimpleNamespace(language="fa", duration_after_vad=3.9))
    monkeypatch.setattr(voice, "get_model", lambda: model)
    text, detected = await voice.transcribe(clip, tmp_path, lang)
    assert text == "پاسخ محلی" and detected == "fa"
    prepare.assert_awaited_once()
    model.transcribe.assert_called_once_with(str(clip), language=lang, vad_filter=True)
    assert session.post.call_count == int(failure in {"quota", "invalid", "timeout"})


def test_gtcrn_preserves_partial_frames_and_resets_between_jobs(clip, tmp_path):
    clean = tmp_path / "out.wav"
    assert noise.denoise_wav_gtcrn_fast(clip, clean)
    with wave.open(str(clean)) as output:
        assert output.getnframes() == 64073 and output.getframerate() == 16000
    with wave.open(str(clip), "wb") as silent:
        silent.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        silent.writeframes(bytes(16000 * 2))
    assert noise.denoise_wav_gtcrn_fast(clip, clean)
    with wave.open(str(clean)) as output:
        assert not any(output.readframes(16000))


async def test_oriented_jpeg_and_album_passthrough(tmp_path):
    plain, rotated = tmp_path / "a.jpg", tmp_path / "b.jpg"
    Image.new("RGB", (320, 160), "red").save(plain)
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (3200, 1600), "blue").save(rotated, exif=exif)
    assert images.inspect_image(rotated).width == 1600
    _, info = await images.change_quality(rotated, tmp_path, "compact")
    assert (info.width, info.height) == (360, 720)
    pdf = await converter.images_to_pdf([plain, rotated], tmp_path / "album.pdf")
    with pymupdf.open(pdf) as doc:
        assert doc.xref_stream_raw(doc[0].get_images()[0][0]) == plain.read_bytes()
        assert doc[1].get_images()[0][2:4] == (1200, 2400)
        assert doc[1].rect.height > doc[1].rect.width


async def test_native_text_pdf_and_webp(tmp_path, monkeypatch):
    monkeypatch.setattr(converter, "_soffice", AsyncMock(side_effect=AssertionError("unexpected office process")))
    src = tmp_path / "input.txt"
    src.write_text("<literal> & text\nسلام دنیا\n" * 40, encoding="utf-8")
    pdf, = await converter.convert("pdf", src, tmp_path)
    with pymupdf.open(pdf) as doc:
        assert len(doc) > 1 and "<literal> & text" in doc[0].get_text()
    pages = await converter.convert("webp", pdf, tmp_path)
    with Image.open(pages[0]) as im:
        assert im.format == "WEBP" and im.height > im.width

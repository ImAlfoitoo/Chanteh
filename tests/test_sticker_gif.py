"""Real Pillow/FFmpeg outputs and native Telegram delivery contracts."""
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from core.config import tool
from modules.converter import handler, service
from utils.media_probe import probe_media
from utils.tg_files import send_path


@pytest.mark.asyncio
async def test_static_sticker_is_exact_square_transparent_and_bounded(tmp_path):
    src = tmp_path / "portrait.png"
    Image.new("RGBA", (240, 600), (180, 70, 20, 255)).save(src)
    out, = await service.convert("sticker", src, tmp_path / "out")
    with Image.open(out) as image:
        assert image.format == "WEBP" and image.size == (512, 512)
        assert image.convert("RGBA").getpixel((0, 0))[3] == 0
        assert not image.is_animated
    assert 0 < out.stat().st_size <= 256 * 1024
    assert service.output_kind(out) == "sticker"


@pytest.mark.asyncio
async def test_video_sticker_is_vp9_silent_under_three_seconds_and_256kb(tmp_path):
    src = tmp_path / "clip.mp4"
    subprocess.run([tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=duration=4:size=360x240:rate=30", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)], check=True)
    out, = await service.convert("video_sticker", src, tmp_path / "out")
    info = probe_media(out)
    assert info.video_codec == "vp9" and not info.has_audio and 0 < info.duration <= 3
    assert (info.width, info.height) == (512, 512) and out.stat().st_size <= 256 * 1024
    import av
    with av.open(str(out)) as container:
        assert float(container.streams.video[0].average_rate) <= 30
    assert service.output_kind(out) == "sticker"


@pytest.mark.asyncio
async def test_gif_from_still_and_video_retains_real_frames(tmp_path):
    src = tmp_path / "still.png"
    Image.new("RGB", (120, 80), (80, 130, 240)).save(src)
    out, = await service.convert("gif", src, tmp_path / "out")
    with Image.open(out) as image:
        assert image.format == "GIF" and image.width == 480
    assert service.output_kind(out) == "animation"
    animated = tmp_path / "original.gif"
    frames = [Image.new("RGB", (32, 32), color) for color in ("red", "green", "blue")]
    frames[0].save(animated, save_all=True, append_images=frames[1:], duration=150, loop=0)
    out, = await service.convert("gif", animated, tmp_path / "again")
    with Image.open(out) as image:
        assert image.n_frames > 1


@pytest.mark.asyncio
async def test_native_sticker_sends_no_caption_and_gif_sends_animation(tmp_path):
    file = tmp_path / "x.webp"
    file.write_bytes(b"encoded fixture")
    message = SimpleNamespace(answer_sticker=AsyncMock(return_value=SimpleNamespace(sticker=SimpleNamespace(file_id="s"))),
                              answer_animation=AsyncMock(return_value=SimpleNamespace(animation=SimpleNamespace(file_id="g"))))
    assert await send_path(message, file, kind="sticker", caption="not supported") == ("s", "sticker")
    assert "caption" not in message.answer_sticker.await_args.kwargs
    assert await send_path(message, file, kind="animation") == ("g", "animation")


def test_video_sticker_target_is_visible_and_all_actions_neutral():
    offered = [button for page in range(handler.total_pages()) for row in handler.targets_inline_kb(page).inline_keyboard for button in row]
    assert any(button.callback_data == "cv:target:video_sticker" for button in offered)
    assert all(button.style is None for button in offered)

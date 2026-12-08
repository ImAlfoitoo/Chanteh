"""Unified Quality Hub metadata: brings Photo, Video, and Audio enhancement together."""
from __future__ import annotations

NAME = "quality"

BTN_PHOTO = "🖼 افزایش کیفیت عکس / Photo"
BTN_VIDEO = "🎞 افزایش کیفیت ویدیو / Video"
BTN_AUDIO = "🔊 افزایش کیفیت صوت / Audio"
BTN_NOISE = "🔇 نویز کنسلینگ / Noise Cancelling"

SUBTOOLS: dict[str, str] = {
    BTN_PHOTO: "image_quality",
    BTN_VIDEO: "video_quality",
    BTN_AUDIO: "audio_quality",
    BTN_NOISE: "noise_cancelling",
}

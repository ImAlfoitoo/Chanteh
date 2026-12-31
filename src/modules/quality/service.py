"""Unified Quality Hub metadata: brings Photo, Video, and Audio enhancement together."""
from __future__ import annotations

NAME = "quality"

BTN_PHOTO = "🖼 واضح‌تر کردن عکس"
BTN_VIDEO = "🎞 بهبود تصویر ویدیو"
BTN_AUDIO = "🔊 واضح‌تر کردن صدا"
BTN_NOISE = "🔇 حذف صدای مزاحم"

SUBTOOLS: dict[str, str] = {
    BTN_PHOTO: "image_quality",
    BTN_VIDEO: "video_quality",
    BTN_AUDIO: "audio_quality",
    BTN_NOISE: "noise_cancelling",
}

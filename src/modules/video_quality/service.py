"""Video Quality Changer: RTX-VSR-inspired enhancement + 1080p/720p/480p/360p/240p re-encoding via FFmpeg."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core.config import settings, tool
from utils.media_probe import MediaInfo, probe_media
from utils.job_queue import run_blocking, run_cmd
from utils.proc import CommandError

NAME = "video_quality"
NOTE_LABEL = '⭕ پیام ویدیویی گرد (۶۰ ثانیهٔ اول)'

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".3gp", ".wmv", ".m4v", ".ts", ".mpeg", ".mpg"}

Q_ENHANCE_1080 = "✨ بهبود تصویر 1080p"
Q_ENHANCE_720 = "🌟 بهبود تصویر 720p"
Q_1080 = "🎬 1080p / Full HD"
Q_720 = "📺 720p / HD"
Q_480 = "📱 480p / متوسط"
Q_360 = "⚡ 360p / کم‌حجم"
Q_240 = "🪶 240p / خیلی کم‌حجم"

# label -> code
PRESETS: dict[str, str] = {
    Q_ENHANCE_1080: "enhance_1080",
    Q_ENHANCE_720: "enhance_720",
    Q_1080: "1080",
    Q_720: "720",
    Q_480: "480",
    Q_360: "360",
    Q_240: "240",
}
PRESET_LABELS: dict[str, str] = {v: k for k, v in PRESETS.items()}

# code -> (target_short_side_px, crf, audio_bitrate, is_enhance)
QUALITY_SPECS: dict[str, tuple[int, int, str, bool]] = {
    "enhance_1080": (1080, 22, "128k", True),
    "enhance_720": (720, 22, "128k", True),
    "1080": (1080, 22, "128k", False),
    "720": (720, 24, "128k", False),
    "480": (480, 26, "96k", False),
    "360": (360, 28, "96k", False),
    "240": (240, 31, "64k", False),
}

_ENHANCE_AUDIO_FILTER = "highpass=f=80,afftdn=nf=-28:nr=10:tn=1,loudnorm=I=-16:TP=-1.5:LRA=11"

MAX_VIDEO_SECONDS = 600  # 10-minute smooth local CPU safety ceiling
MAX_ENHANCE_VIDEO_SECONDS = 180  # 3-minute ceiling for CPU-intensive RTX-style AI Enhance


@dataclass(frozen=True)
class VideoSummary:
    width: int
    height: int
    duration: float
    has_audio: bool
    size_bytes: int
    enhanced: bool = False


def is_supported_video(path: Path | str) -> bool:
    return Path(path).suffix.lower() in VIDEO_EXTS


def inspect_video(src: Path, enhanced: bool = False) -> VideoSummary:
    """Probe video resolution, duration, and audio stream in-process via PyAV."""
    info: MediaInfo | None = probe_media(src)
    if info is None or not info.has_video:
        raise ValueError("not_video")
    return VideoSummary(
        width=info.width,
        height=info.height,
        duration=info.duration,
        has_audio=info.has_audio,
        size_bytes=src.stat().st_size,
        enhanced=enhanced,
    )


def build_scale_filter(width: int, height: int, target_short: int) -> str:
    """Compute orientation-aware FFmpeg scale filter preserving aspect ratio & even H.264 dims.

    For landscape (w >= h), target controls height (e.g. 1280x720 for 720p).
    For portrait/vertical mobile videos (h > w), target controls width (e.g. 720x1280 for 720p).
    """
    if width > 0 and height > width:
        return f"scale={target_short}:-2:flags=lanczos,scale=trunc(iw/2)*2:trunc(ih/2)*2"
    return f"scale=-2:{target_short}:flags=lanczos,scale=trunc(iw/2)*2:trunc(ih/2)*2"


def build_enhance_filter(width: int, height: int, target_short: int) -> str:
    """RTX-VSR-inspired FFmpeg enhancement chain: deblock + temporal denoise + Lanczos upscale + FidelityFX CAS + micro-contrast."""
    if width > 0 and height > width:
        scale_part = f"scale={target_short}:-2:flags=lanczos+accurate_rnd+full_chroma_int"
    else:
        scale_part = f"scale=-2:{target_short}:flags=lanczos+accurate_rnd+full_chroma_int"
    return (
        f"deblock=filter=weak:block=4,"
        f"hqdn3d=2.0:2.0:4:4,"
        f"{scale_part},"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2,"
        f"cas=strength=0.38,"
        f"eq=contrast=1.04:saturation=1.05"
    )


async def change_quality(src: Path, outdir: Path, code: str) -> tuple[Path, VideoSummary]:
    """Re-encode `src` into mobile-safe H.264/AAC MP4 (standard tier or RTX-style AI Enhance + audio clarity)."""
    if code == 'note':
        outdir.mkdir(parents=True, exist_ok=True)
        out = outdir / 'video_note.mp4'
        await run_cmd([
            tool('ffmpeg'), '-y', '-loglevel', 'error', '-i', str(src), '-t', '59.9',
            '-map', '0:v:0', '-map', '0:a:0?', '-sn', '-vf',
            "crop='min(iw,ih)':'min(iw,ih)',scale=640:640,setsar=1,fps=30",
            '-c:v', 'libx264', '-threads', str(settings.ffmpeg_threads), '-preset', 'veryfast',
            '-pix_fmt', 'yuv420p', '-crf', '23', '-maxrate', '1300k', '-bufsize', '2600k',
            '-c:a', 'aac', '-b:a', '96k', '-movflags', '+faststart', str(out),
        ], timeout=240)
        return out, await run_blocking(inspect_video, out)
    if code not in QUALITY_SPECS:
        raise ValueError(f"unsupported_quality:{code}")
    summary = await run_blocking(inspect_video, src)
    target_short, crf, audio_br, is_enhance = QUALITY_SPECS[code]
    if is_enhance and summary.duration > MAX_ENHANCE_VIDEO_SECONDS:
        raise ValueError(f"enhance_too_long:{int(summary.duration)}")
    if summary.duration > MAX_VIDEO_SECONDS:
        raise ValueError(f"video_too_long:{int(summary.duration)}")

    outdir.mkdir(parents=True, exist_ok=True)
    suffix = f"enhanced_{target_short}p" if is_enhance else f"{code}p"
    out = outdir / f"{src.stem}_{suffix}.mp4"
    scale_vf = build_scale_filter(summary.width, summary.height, target_short)
    vf = build_enhance_filter(summary.width, summary.height, target_short) if is_enhance else scale_vf

    def _build_args(video_filter: str, *, with_enhance_audio: bool, preset: str) -> list[str]:
        cmd = [
            tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
            "-threads", str(settings.ffmpeg_threads),
            "-i", str(src),
            "-map", "0:v:0", "-sn",
            "-vf", video_filter,
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p",
        ]
        if summary.has_audio:
            cmd += ["-map", "0:a:0"]
            if with_enhance_audio:
                cmd += ["-af", _ENHANCE_AUDIO_FILTER]
            cmd += ["-c:a", "aac", "-b:a", audio_br]
        else:
            cmd += ["-an"]
        cmd += ["-movflags", "+faststart", str(out)]
        return cmd

    try:
        await run_cmd(_build_args(vf, with_enhance_audio=is_enhance, preset="veryfast"), timeout=600)
    except CommandError:
        if not is_enhance:
            raise
        # Graceful fallback if FFmpeg build lacks deblock/cas or audio filter errors on unusual codecs.
        await run_cmd(_build_args(scale_vf, with_enhance_audio=False, preset="veryfast"), timeout=600)
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("empty_output")
    out_summary = await run_blocking(inspect_video, out, is_enhance)
    return out, out_summary

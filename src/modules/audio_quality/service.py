"""Audio Quality Enhancement: clean, denoise, de-mud, brighten, and 2-pass EBU R128 level audio/voice via free local FFmpeg."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from core.config import settings, tool
from utils.media_probe import MediaInfo, probe_media
from utils.job_queue import run_blocking, run_cmd
from utils.proc import CommandError

NAME = "audio_quality"
SPEEDS = {f'speed_{rate}': rate for rate in (0.75, 1.25, 1.5, 2.0)}

AUDIO_EXTS = {".mp3", ".ogg", ".oga", ".opus", ".wav", ".m4a", ".flac", ".aac", ".wma", ".amr", ".aiff"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".3gp"}
SUPPORTED_EXTS = AUDIO_EXTS | VIDEO_EXTS

Q_STUDIO = "✨ گفتار واضح (پیشنهادی)"
Q_DENOISE = "🔇 حذف نویز قوی"
Q_LOUD = "🔊 بلندتر کردن صدا"
Q_MUSIC = "🎵 شفاف‌تر کردن موسیقی"

PRESETS: dict[str, str] = {
    Q_STUDIO: "studio",
    Q_DENOISE: "denoise",
    Q_LOUD: "loud",
    Q_MUSIC: "music",
}
PRESET_LABELS: dict[str, str] = {v: k for k, v in PRESETS.items()}

# code -> (pre_filter_chain, target_I, target_TP, target_LRA, channels, bitrate_kbps, description)
# Pre-filters run BEFORE 2-pass linear EBU R128 loudnorm in both passes (per ffmpeg.org & slhck/ffmpeg-normalize)
PRESET_SPECS: dict[str, tuple[str, float, float, float, int, str, str]] = {
    "studio": (
        "highpass=f=85,lowpass=f=14000,afftdn=nf=-28:nr=12:tn=1,"
        "equalizer=f=220:t=q:w=1.2:g=-3.5,equalizer=f=3200:t=q:w=1.1:g=3.0,"
        "acompressor=threshold=-20dB:ratio=3:attack=10:release=120:makeup=2",
        -16.0, -1.5, 11.0, 1, "192k",
        "حذف بم آزاردهنده + کاهش نویز + افزایش وضوح کلام + تراز دو-مرحله‌ای استاندارد",
    ),
    "denoise": (
        "highpass=f=100,lowpass=f=12000,afftdn=nf=-28:nr=18:tn=1,"
        "equalizer=f=250:t=q:w=1.3:g=-4,equalizer=f=2800:t=q:w=1.2:g=2.5,"
        "acompressor=threshold=-22dB:ratio=2.5:attack=12:release=140:makeup=2",
        -16.0, -1.5, 11.0, 1, "192k",
        "حذف قوی نویز پس‌زمینه (باد، فن، محیط شلوغ) + تراز هوشمند صدای ضعیف",
    ),
    "loud": (
        "highpass=f=75,afftdn=nf=-30:nr=10:tn=1,"
        "equalizer=f=200:t=q:w=1.2:g=-2,equalizer=f=3500:t=q:w=1.0:g=2.5,"
        "acompressor=threshold=-24dB:ratio=3.5:attack=8:release=100:makeup=3",
        -14.0, -1.0, 9.0, 1, "192k",
        "تقویت هوشمند صداهای ضعیف و دور بدون اعوجاج (Clipping)",
    ),
    "music": (
        "highpass=f=30,equalizer=f=240:t=q:w=1.2:g=-2,equalizer=f=10000:t=q:w=0.9:g=2.0",
        -14.0, -1.5, 11.0, 2, "256k",
        "شفاف‌سازی و تراز حرفه‌ای دو-مرحله‌ای موسیقی با حفظ کامل استریو و بیس",
    ),
}

_FALLBACK_FILTER = "highpass=f=80,dynaudnorm=f=150:g=11:p=0.9"
_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.S)
MAX_AUDIO_SECONDS = 900  # 15-minute smooth local CPU ceiling


@dataclass(frozen=True)
class AudioSummary:
    duration: float
    size_bytes: int
    preset: str
    used_fallback: bool = False


def is_supported_audio(path: Path | str) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_EXTS


def inspect_audio(src: Path, preset: str = "", used_fallback: bool = False) -> AudioSummary:
    info: MediaInfo | None = probe_media(src)
    if info is None or not info.has_audio:
        raise ValueError("not_audio")
    return AudioSummary(
        duration=info.duration,
        size_bytes=src.stat().st_size,
        preset=preset,
        used_fallback=used_fallback,
    )


def _parse_loudnorm_stats(stderr_text: str) -> dict[str, float] | None:
    m = _LOUDNORM_JSON_RE.search(stderr_text or "")
    if not m:
        return None
    try:
        raw = json.loads(m.group(0))
        stats = {
            "measured_I": float(raw["input_i"]),
            "measured_TP": float(raw["input_tp"]),
            "measured_LRA": float(raw["input_lra"]),
            "measured_thresh": float(raw["input_thresh"]),
            "offset": float(raw["target_offset"]),
        }
        # Reject -inf / non-finite measurements (pure digital silence)
        if not all(-99.0 <= v <= 99.0 for v in stats.values()):
            return None
        return stats
    except (ValueError, KeyError, TypeError):
        return None


async def enhance_audio(src: Path, outdir: Path, preset: str = "studio") -> tuple[Path, AudioSummary]:
    """Enhance voice/audio clarity, denoise, and apply 2-pass linear EBU R128 loudnorm via FFmpeg."""
    if preset not in PRESET_SPECS and preset not in SPEEDS:
        raise ValueError(f"unsupported_preset:{preset}")
    summary = await run_blocking(inspect_audio, src)
    if summary.duration > MAX_AUDIO_SECONDS:
        raise ValueError(f"audio_too_long:{int(summary.duration)}")

    if preset in SPEEDS:
        outdir.mkdir(parents=True, exist_ok=True)
        result = outdir / f'{src.stem}_{preset}.mp3'
        threads = str(getattr(settings, "ffmpeg_threads", 2))
        await run_cmd([tool('ffmpeg'), '-y', '-loglevel', 'error', '-threads', threads, '-i', str(src), '-map', '0:a:0',
                       '-af', f'atempo={SPEEDS[preset]}', '-c:a', 'libmp3lame', '-b:a', '160k', str(result)], timeout=300)
        return result, await run_blocking(inspect_audio, result, preset)

    pre_af, target_i, target_tp, target_lra, channels, bitrate, _ = PRESET_SPECS[preset]
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / f"{src.stem}_{preset}_hq.mp3"
    threads = str(getattr(settings, "ffmpeg_threads", 2))
    base = [tool("ffmpeg"), "-y", "-hide_banner", "-threads", threads, "-i", str(src), "-vn", "-sn"]

    used_fallback = False
    try:
        # Pass 1: measure exact loudness AFTER denoising/EQ (so Pass 2 applies clean linear gain without pumping noise)
        pass1_af = f"{pre_af},loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json"
        _, _, p1_err = await run_cmd(
            [*base, "-af", pass1_af, "-f", "null", "-"],
            timeout=180,
        )
        stats = _parse_loudnorm_stats(p1_err)
        if stats:
            pass2_af = (
                f"{pre_af},loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}"
                f":measured_I={stats['measured_I']:.2f}:measured_TP={stats['measured_TP']:.2f}"
                f":measured_LRA={stats['measured_LRA']:.2f}:measured_thresh={stats['measured_thresh']:.2f}"
                f":offset={stats['offset']:.2f}:linear=true"
            )
        else:
            pass2_af = f"{pre_af},loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}"

        await run_cmd(
            [
                *base, "-loglevel", "error", "-af", pass2_af,
                "-ac", str(channels), "-ar", "44100", "-codec:a", "libmp3lame", "-b:a", bitrate, str(out),
            ],
            timeout=300,
        )
    except CommandError:
        used_fallback = True
        await run_cmd(
            [
                *base, "-loglevel", "error", "-af", _FALLBACK_FILTER,
                "-ac", str(channels), "-ar", "44100", "-codec:a", "libmp3lame", "-b:a", bitrate, str(out),
            ],
            timeout=300,
        )

    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("empty_output")
    out_sum = await run_blocking(inspect_audio, out, preset, used_fallback)
    return out, out_sum

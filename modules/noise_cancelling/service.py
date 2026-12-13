"""Professional Neural Noise Cancelling service powered by sherpa-onnx (DPDFNet2 48kHz HR, DPDFNet8, GTCRN).

100% free local open-source speech enhancement preserving natural vocal timbre on voice, audio, and video files.
"""
from __future__ import annotations

import asyncio
import gc
import logging
import os
import threading
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from core.config import DENOISE_DIR, settings, tool
from utils.media_probe import MediaInfo, probe_media
from utils.model_lifecycle import model_lifecycle
from utils.proc import CommandError, run_cmd

log = logging.getLogger("chanteh.noise_cancelling")
NAME = "noise_cancelling"

AUDIO_EXTS = {".mp3", ".ogg", ".oga", ".opus", ".wav", ".m4a", ".flac", ".aac", ".wma", ".amr", ".aiff"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".3gp"}
SUPPORTED_EXTS = AUDIO_EXTS | VIDEO_EXTS
MAX_MEDIA_SECONDS = 1200  # 20 minutes

NC_FAST = "⚡ پاک‌سازی سریع"
NC_NATURAL = "🌿 حفظ صدای طبیعی (پیشنهادی)"
NC_STRONG = "🔇 حذف نویز قوی"
NC_EXTREME = "🛡 پاک‌سازی محیط خیلی شلوغ"

PRESETS: dict[str, str] = {
    NC_FAST: "fast",
    NC_NATURAL: "natural",
    NC_STRONG: "strong",
    NC_EXTREME: "extreme",
}
PRESET_LABELS: dict[str, str] = {v: k for k, v in PRESETS.items()}

DPDF_48K_NAME = "dpdfnet2_48khz_hr.onnx"
DPDF_8_NAME = "dpdfnet8.onnx"
GTCRN_NAME = "gtcrn_simple.onnx"

# level -> (model_filename, sample_rate, attenuation_limit_db, dry_blend, description)
LEVEL_SPECS: dict[str, tuple[str, int, float, float, str]] = {
    "fast": (
        GTCRN_NAME, 16000, 0.0, 0.0,
        "پاک‌سازی سریع، مناسب ویس‌های روزمره",
    ),
    "natural": (
        DPDF_48K_NAME, 48000, 18.0, 0.12,
        "کاهش ملایم صدای مزاحم با حفظ صدای طبیعی گوینده",
    ),
    "strong": (
        DPDF_48K_NAME, 48000, 0.0, 0.0,
        "کاهش قوی صدای باد، فن، کولر و خش‌خش میکروفون",
    ),
    "extreme": (
        DPDF_8_NAME, 16000, 0.0, 0.0,
        "پاک‌سازی بیشتر برای خیابان و کافه؛ ممکن است کمی از صدای گوینده هم تغییر کند",
    ),
}

_DENOISER_LOCK = threading.Lock()
_DENOISER_CACHE: dict[tuple[str, float], object] = {}


def is_model_loaded() -> bool:
    return bool(_DENOISER_CACHE)


def unload_models() -> bool:
    """Release resident sherpa-onnx speech denoiser session(s) cleanly to reclaim VPS RAM."""
    evicted = False
    with _DENOISER_LOCK:
        if _DENOISER_CACHE:
            _DENOISER_CACHE.clear()
            evicted = True
            gc.collect()
    model_lifecycle.mark_unloaded("noise_denoise")
    return evicted


model_lifecycle.register("noise_denoise", unload_models)


@dataclass(frozen=True)
class NoiseCancelResult:
    output_path: Path
    is_video: bool
    duration: float
    size_bytes: int
    engine: str
    level: str
    noise_reduction_db: float = 0.0


def is_supported_media(path: Path | str) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_EXTS


def is_video_file(path: Path | str) -> bool:
    return Path(path).suffix.lower() in VIDEO_EXTS


def inspect_media(src: Path) -> MediaInfo:
    info = probe_media(src)
    if info is None or not info.has_audio:
        raise ValueError("no_audio_stream")
    return info


def _get_denoiser(model_path: Path, *, is_gtcrn: bool = False, attenuation_limit_db: float = 0.0):
    """Lazily load a single RAM-bounded sherpa-onnx OfflineSpeechDenoiser (max 1 model resident for 8 GB VPS)."""
    key = (str(model_path.resolve()), round(float(attenuation_limit_db), 1))
    with _DENOISER_LOCK:
        dn = _DENOISER_CACHE.get(key)
        if dn is not None:
            model_lifecycle.touch("noise_denoise")
            return dn
        if not model_path.is_file():
            return None
        # Evict any previous denoiser session before loading a new one to keep RAM < 200 MB
        if _DENOISER_CACHE:
            _DENOISER_CACHE.clear()
            gc.collect()
        import sherpa_onnx

        threads = max(1, min(4, getattr(settings, "ai_cpu_threads", 2)))
        if is_gtcrn:
            m_cfg = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                gtcrn=sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=str(model_path)),
                num_threads=min(2, threads),
                provider="cpu",
            )
        else:
            d_kwargs: dict = {"model": str(model_path)}
            if attenuation_limit_db > 0:
                d_kwargs["attenuation_limit_db"] = float(attenuation_limit_db)
            m_cfg = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                dpdfnet=sherpa_onnx.OfflineSpeechDenoiserDpdfNetModelConfig(**d_kwargs),
                num_threads=threads,
                provider="cpu",
            )
        dn = sherpa_onnx.OfflineSpeechDenoiser(sherpa_onnx.OfflineSpeechDenoiserConfig(model=m_cfg))
        _DENOISER_CACHE[key] = dn
        model_lifecycle.touch("noise_denoise")
        return dn


def denoise_wav_gtcrn_fast(in_wav: Path, out_wav: Path) -> bool:
    """Ultra-light 16kHz GTCRN speech denoiser (523 KB ONNX, RTF ~0.07, <40 MB RAM) for STT pre-cleaning."""
    gt_path = DENOISE_DIR / GTCRN_NAME
    if not gt_path.is_file():
        return False
    try:
        samples, sr = _read_wav_mono_f32(in_wav)
        if samples.size == 0 or sr != 16000:
            return False
        dn = _get_denoiser(gt_path, is_gtcrn=True)
        if dn is None:
            return False
        chunk_len = sr * 30
        if len(samples) <= chunk_len:
            res = dn(samples, sr)
            wet = np.asarray(res.samples, dtype=np.float32)
            out_sr = int(res.sample_rate)
        else:
            pieces: list[np.ndarray] = []
            out_sr = sr
            for pos in range(0, len(samples), chunk_len):
                res = dn(samples[pos : pos + chunk_len], sr)
                out_sr = int(res.sample_rate)
                pieces.append(np.asarray(res.samples, dtype=np.float32))
            wet = np.concatenate(pieces) if pieces else samples
        _write_wav_mono_f32(out_wav, wet, out_sr)
        return out_wav.is_file() and out_wav.stat().st_size > 44
    except Exception as exc:
        log.debug("GTCRN fast pre-clean skipped: %s", exc)
        return False


def _read_wav_mono_f32(wav_path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(wav_path), "rb") as w:
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    if not raw:
        return np.zeros(0, dtype=np.float32), sr
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0, sr


def _write_wav_mono_f32(wav_path: Path, samples: np.ndarray, sr: int) -> None:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _estimate_noise_floor_reduction(before: np.ndarray, after: np.ndarray, sr: int) -> float:
    """Estimate real noise-floor attenuation (dB) using lowest-energy 100ms frames (10th percentile)."""
    frame = max(1, int(sr * 0.1))
    n = min(len(before), len(after)) // frame
    if n < 3:
        return 0.0
    b_rms = np.sqrt(np.mean(before[: n * frame].reshape(n, frame) ** 2, axis=1) + 1e-10)
    a_rms = np.sqrt(np.mean(after[: n * frame].reshape(n, frame) ** 2, axis=1) + 1e-10)
    b_floor = float(np.percentile(b_rms, 15))
    a_floor = float(np.percentile(a_rms, 15))
    if b_floor <= 1e-6 or a_floor <= 1e-7:
        return 0.0
    delta_db = 20.0 * float(np.log10(b_floor / a_floor))
    return round(max(0.0, min(45.0, delta_db)), 1)


def _run_neural_denoise_blocking(in_wav: Path, out_wav: Path, level: str) -> tuple[str, float]:
    """Run local sherpa-onnx neural speech enhancement in smooth 30s overlapping chunks."""
    model_name, target_sr, atten_db, dry_blend, _ = LEVEL_SPECS[level]
    samples, sr = _read_wav_mono_f32(in_wav)
    if samples.size == 0:
        raise RuntimeError("empty_audio")

    # Select best available local neural model with graceful fallback chain
    is_primary_gtcrn = model_name == GTCRN_NAME
    primary_label = (
        "GTCRN Ultra-Light Neural"
        if is_primary_gtcrn
        else ("DPDFNet2 48kHz HR" if model_name == DPDF_48K_NAME else "DPDFNet8 Deep")
    )
    candidates: list[tuple[Path, bool, float, str]] = [
        (DENOISE_DIR / model_name, is_primary_gtcrn, atten_db, primary_label),
        (DENOISE_DIR / GTCRN_NAME, True, 0.0, "GTCRN Ultra-Light Neural"),
        (DENOISE_DIR / DPDF_48K_NAME, False, atten_db, "DPDFNet2 48kHz HR"),
    ]
    dn = None
    engine = ""
    for mpath, is_gt, att, label in candidates:
        if mpath.is_file():
            try:
                dn = _get_denoiser(mpath, is_gtcrn=is_gt, attenuation_limit_db=att)
                if dn is not None:
                    engine = label
                    break
            except Exception as exc:
                log.warning("sherpa-onnx denoiser init failed (%s): %s", mpath.name, exc)
                continue

    if dn is None:
        raise RuntimeError("no_neural_model_available")

    # Process in 30-second overlapping chunks with 0.25s linear crossfade for bounded memory
    chunk_len = sr * 30
    overlap = max(256, int(sr * 0.25))
    if len(samples) <= chunk_len:
        res = dn(samples, sr)
        wet = np.asarray(res.samples, dtype=np.float32)
        out_sr = int(res.sample_rate)
    else:
        pieces: list[np.ndarray] = []
        out_sr = sr
        step = chunk_len - overlap
        pos = 0
        while pos < len(samples):
            seg = samples[pos : pos + chunk_len]
            res = dn(seg, sr)
            out_sr = int(res.sample_rate)
            chunk_out = np.asarray(res.samples, dtype=np.float32)
            if not pieces:
                pieces.append(chunk_out)
            else:
                ov = min(int(out_sr * 0.25), len(pieces[-1]) // 2, len(chunk_out) // 2)
                if ov > 0:
                    fade = np.linspace(0.0, 1.0, ov, dtype=np.float32)
                    pieces[-1][-ov:] = pieces[-1][-ov:] * (1.0 - fade) + chunk_out[:ov] * fade
                    pieces.append(chunk_out[ov:])
                else:
                    pieces.append(chunk_out)
            pos += step
        wet = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)

    # Align length for dry/wet blend and noise-floor telemetry
    n_min = min(len(samples), len(wet))
    if dry_blend > 0.0 and out_sr == sr and n_min > 0:
        blended = wet[:n_min] * (1.0 - dry_blend) + samples[:n_min] * dry_blend
    else:
        blended = wet

    nr_db = _estimate_noise_floor_reduction(samples[:n_min], blended[:n_min], out_sr) if (out_sr == sr and n_min > 0) else 0.0
    _write_wav_mono_f32(out_wav, blended, out_sr)
    gc.collect()
    return engine, nr_db


async def cancel_noise(
    src: Path,
    outdir: Path,
    level: str = "natural",
    *,
    keep_video: bool = True,
) -> NoiseCancelResult:
    """Remove background noise from voice/audio/video using local DPDFNet neural models + EBU R128 polish."""
    if level not in LEVEL_SPECS:
        raise ValueError(f"unsupported_level:{level}")
    info = await asyncio.to_thread(inspect_media, src)
    if info.duration > MAX_MEDIA_SECONDS:
        raise ValueError(f"media_too_long:{int(info.duration)}")

    outdir.mkdir(parents=True, exist_ok=True)
    _, target_sr, _, _, _ = LEVEL_SPECS[level]
    threads = str(getattr(settings, "ffmpeg_threads", 2))
    raw_wav = outdir / "in_mono.wav"
    clean_wav = outdir / "clean_mono.wav"

    # Step 1-3 wrapped in finally so intermediate uncompressed WAVs are always deleted promptly
    try:
        # Step 1: Extract clean mono PCM WAV at exact model sample rate with gentle rumble high-pass
        pre_hp = "highpass=f=65" if level == "natural" else "highpass=f=85"
        await run_cmd(
            [
                tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", threads,
                "-i", str(src), "-vn", "-sn", "-af", pre_hp,
                "-ac", "1", "-ar", str(target_sr), "-c:a", "pcm_s16le", str(raw_wav),
            ],
            timeout=180,
        )

        # Step 2: Run neural DPDFNet / GTCRN speech enhancement (fallback cleanly to FFmpeg afftdn)
        nr_db = 0.0
        try:
            engine, nr_db = await asyncio.to_thread(_run_neural_denoise_blocking, raw_wav, clean_wav, level)
        except Exception as exc:
            log.warning("Neural noise cancelling fallback to FFmpeg afftdn: %s", exc)
            engine = "FFmpeg Spectral (afftdn)"
            nr = 14 if level == "natural" else (20 if level == "strong" else 28)
            await run_cmd(
                [
                    tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", threads,
                    "-i", str(raw_wav), "-af", f"afftdn=nf=-28:nr={nr}:tn=1",
                    "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(clean_wav),
                ],
                timeout=180,
            )

        # Step 3: Mastering polish (gentle presence + EBU R128 loudness normalization) & encode / lossless video re-mux
        post_af = (
            "equalizer=f=3200:t=q:w=1.2:g=1.5,loudnorm=I=-16:TP=-1.5:LRA=11"
            if level != "natural"
            else "loudnorm=I=-16:TP=-1.5:LRA=11"
        )
        src_is_video = keep_video and info.has_video and is_video_file(src)

        if src_is_video:
            out_path = outdir / f"{src.stem}_denoised.mp4"
            try:
                # Losslessly copy original video stream (-c:v copy) and replace ONLY audio with denoised track!
                await run_cmd(
                    [
                        tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", threads,
                        "-i", str(src), "-i", str(clean_wav),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "copy", "-af", post_af, "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                        "-movflags", "+faststart", "-shortest", str(out_path),
                    ],
                    timeout=300,
                )
            except CommandError:
                # If source container codec wasn't MP4-compatible for stream copy, fall back to clean H.264 re-encode
                await run_cmd(
                    [
                        tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", threads,
                        "-i", str(src), "-i", str(clean_wav),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p",
                        "-af", post_af, "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                        "-movflags", "+faststart", "-shortest", str(out_path),
                    ],
                    timeout=360,
                )
        else:
            out_path = outdir / f"{src.stem}_clean.mp3"
            await run_cmd(
                [
                    tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", threads,
                    "-i", str(clean_wav), "-af", post_af,
                    "-ac", "1", "-ar", "48000", "-codec:a", "libmp3lame", "-b:a", "192k", str(out_path),
                ],
                timeout=180,
            )
    finally:
        raw_wav.unlink(missing_ok=True)
        clean_wav.unlink(missing_ok=True)

    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("empty_output")
    out_info = await asyncio.to_thread(probe_media, out_path)
    return NoiseCancelResult(
        output_path=out_path,
        is_video=src_is_video,
        duration=out_info.duration if out_info else info.duration,
        size_bytes=out_path.stat().st_size,
        engine=engine,
        level=level,
        noise_reduction_db=nr_db,
    )

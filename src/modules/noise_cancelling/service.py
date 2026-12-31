"""Professional Neural Noise Cancelling service powered by sherpa-onnx (DPDFNet2 48kHz HR, DPDFNet8, GTCRN).

100% free local open-source speech enhancement preserving natural vocal timbre on voice, audio, and video files.
"""
from __future__ import annotations

import gc
import logging
import threading
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from core.config import DENOISE_DIR, settings, tool
from utils.media_probe import MediaInfo, probe_media
from utils.model_lifecycle import model_lifecycle
from utils.job_queue import checkpoint, run_blocking, run_cmd
from utils.proc import CommandError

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
    """Allow the idle sweep to skip a stream that is still in use."""
    if not _DENOISER_LOCK.acquire(blocking=False):
        return False
    try:
        if not _DENOISER_CACHE:
            return False
        _DENOISER_CACHE.clear()
        model_lifecycle.mark_unloaded("noise_denoise")
        gc.collect()
        return True
    finally:
        _DENOISER_LOCK.release()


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


def _get_denoiser(model_path: Path, attenuation_limit_db: float):
    """Caller owns the lock until the stateful local stream has been reset."""
    key = (str(model_path.resolve()), attenuation_limit_db)
    if key in _DENOISER_CACHE:
        return _DENOISER_CACHE[key]
    if not model_path.is_file():
        raise FileNotFoundError(model_path.name)
    # Skip evicting other models for the tiny 535 KB GTCRN pre-cleaner.
    if model_path.name != GTCRN_NAME:
        model_lifecycle.evict_others("noise_denoise")
    import sherpa_onnx

    _DENOISER_CACHE.clear()
    threads = max(1, min(4, getattr(settings, "ai_cpu_threads", 4)))
    if model_path.name == GTCRN_NAME:
        model = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
            gtcrn=sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=str(model_path)),
            num_threads=min(2, threads), provider="cpu",
        )
    else:
        model = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
            dpdfnet=sherpa_onnx.OfflineSpeechDenoiserDpdfNetModelConfig(
                model=str(model_path), attenuation_limit_db=attenuation_limit_db,
            ),
            num_threads=threads, provider="cpu",
        )
    dn = sherpa_onnx.OnlineSpeechDenoiser(sherpa_onnx.OnlineSpeechDenoiserConfig(model=model))
    _DENOISER_CACHE[key] = dn
    return dn


def denoise_wav_gtcrn_fast(in_wav: Path, out_wav: Path) -> bool:
    """Use the local 16 kHz GTCRN weights for speech pre-cleaning."""
    if not (DENOISE_DIR / GTCRN_NAME).is_file():
        return False
    try:
        _run_neural_denoise_blocking(in_wav, out_wav, "fast")
        return True
    except Exception as exc:
        log.debug("GTCRN fast pre-clean skipped: %s", exc)
        return False


def _stream_wav(source: wave.Wave_read, target: wave.Wave_write, dn, dry_blend: float) -> float:
    """Keep only two seconds of PCM, model latency and 100 ms noise-floor measurements."""
    sr = source.getframerate()
    if source.getnchannels() != 1 or source.getsampwidth() != 2 or sr != dn.sample_rate:
        raise ValueError("incompatible_denoiser_pcm")
    target.setparams(source.getparams())
    frame = sr // 10
    total_expected = source.getnframes()
    written = 0
    before, after = [], []
    pending = np.empty(0, dtype=np.float32)
    while True:
        checkpoint()
        raw = source.readframes(2 * sr)
        if raw:
            samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            pending = np.concatenate((pending, samples))
            result = dn.run(samples, sr)
        else:
            result = dn.flush()
        wet = np.asarray(result.samples, dtype=np.float32).copy()
        # Align wet & dry lengths safely to prevent broadcast errors on STFT flush tail padding.
        common = min(wet.size, pending.size)
        dry, pending = pending[:common], pending[common:]
        if dry_blend and common > 0:
            wet[:common] = wet[:common] * (1.0 - dry_blend) + dry * dry_blend
        n = (common // frame) * frame
        if n:
            for signal, levels in ((dry, before), (wet[:common], after)):
                levels.extend(np.sqrt(np.mean(signal[:n].reshape(-1, frame) ** 2, axis=1) + 1e-10))
        if total_expected > 0:
            remaining = max(0, total_expected - written)
            out_chunk = wet[:remaining]
        else:
            out_chunk = wet
        if out_chunk.size:
            target.writeframesraw((np.clip(out_chunk, -1, 1) * 32767).astype("<i2").tobytes())
            written += int(out_chunk.size)
        if not raw:
            break
    if target.getnframes() == 0 or (total_expected > 0 and target.getnframes() < int(total_expected * 0.90)):
        raise RuntimeError("incomplete_denoise")
    if len(before) < 3:
        return 0.0
    delta_db = 20 * np.log10(np.percentile(before, 15) / np.percentile(after, 15))
    return round(float(np.clip(delta_db, 0, 45)), 1)


def _run_neural_denoise_blocking(in_wav: Path, out_wav: Path, level: str) -> tuple[str, float]:
    model_name, _, atten_db, dry_blend, _ = LEVEL_SPECS[level]
    if model_name == DPDF_8_NAME and not (DENOISE_DIR / model_name).is_file():
        model_name = GTCRN_NAME  # Both models accept 16 kHz mono input.
    label = {GTCRN_NAME: "GTCRN Ultra-Light Neural", DPDF_48K_NAME: "DPDFNet2 48kHz HR",
             DPDF_8_NAME: "DPDFNet8 Deep"}[model_name]
    with _DENOISER_LOCK:
        dn = _get_denoiser(DENOISE_DIR / model_name, atten_db)
        with model_lifecycle.use_model("noise_denoise"):
            try:
                with wave.open(str(in_wav), "rb") as source, wave.open(str(out_wav), "wb") as target:
                    return label, _stream_wav(source, target, dn, dry_blend)
            finally:
                dn.reset()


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
    info = await run_blocking(inspect_media, src)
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

        # Step 2: stream local neural inference, with a model-free fallback.
        nr_db = 0.0
        try:
            engine, nr_db = await run_blocking(_run_neural_denoise_blocking, raw_wav, clean_wav, level)
        except Exception as exc:
            log.warning("Neural noise cancelling fallback to FFmpeg afftdn: %s", exc)
            engine = "FFmpeg Spectral (afftdn)"
            nr = {"fast": 10, "natural": 14, "strong": 20, "extreme": 28}[level]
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
    out_info = await run_blocking(probe_media, out_path)
    return NoiseCancelResult(
        output_path=out_path,
        is_video=src_is_video,
        duration=out_info.duration if out_info else info.duration,
        size_bytes=out_path.stat().st_size,
        engine=engine,
        level=level,
        noise_reduction_db=nr_db,
    )

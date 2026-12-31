"""Unified open-source engine inventory & live runtime health summary (zero secrets, zero network)."""
from __future__ import annotations

import importlib.metadata
import importlib.util
from typing import Any

from core.config import DENOISE_DIR, SR_DIR, TESSDATA_DIR, TOOLS, WHISPER_DIR, settings
from engines import ocr_rapid, stt_tinyasr, translation_ct2


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _whisper_snapshots() -> list[str]:
    found: list[str] = []
    if not WHISPER_DIR.is_dir():
        return found
    for model_name in ("tiny", "base", "small", "medium"):
        direct = WHISPER_DIR / model_name
        if (direct / "model.bin").is_file():
            found.append(model_name)
            continue
        snaps = WHISPER_DIR / f"models--Systran--faster-whisper-{model_name}" / "snapshots"
        if snaps.is_dir() and any((s / "model.bin").is_file() for s in snaps.iterdir()):
            found.append(model_name)
    return found


def engine_inventory() -> dict[str, dict[str, Any]]:
    """Return safe, live metadata about all free/open-source runtimes installed in Chanteh."""
    ct2_pairs = translation_ct2.available_pairs()
    local_ai_configured = bool((getattr(settings, "local_ai_translate_url", "") or "").strip())
    local_ai_model = (getattr(settings, "local_ai_translate_model", "") or "translategemma:4b").strip()
    tinyasr_status = stt_tinyasr.get_status()
    whisper_snaps = _whisper_snapshots()
    tess_langs = sorted(p.stem for p in TESSDATA_DIR.glob("*.traineddata")) if TESSDATA_DIR.is_dir() else []
    denoise_files = sorted(p.name for p in DENOISE_DIR.glob("*.onnx")) if DENOISE_DIR.is_dir() else []
    sr_files = sorted(p.name for p in SR_DIR.glob("*.onnx")) if SR_DIR.is_dir() else []

    return {
        "json": {
            "engine": "orjson" if importlib.util.find_spec("orjson") else "stdlib-json",
            "version": _pkg_version("orjson"),
            "ready": importlib.util.find_spec("orjson") is not None,
        },
        "translation": {
            "offline_engine": "CTranslate2 INT8 + SentencePiece",
            "ctranslate2_version": _pkg_version("ctranslate2"),
            "sentencepiece_version": _pkg_version("sentencepiece"),
            "offline_pairs": ct2_pairs,
            "offline_ready": bool(ct2_pairs),
            "local_open_ai_configured": local_ai_configured,
            "local_open_ai_model": local_ai_model if local_ai_configured else None,
        },
        "ocr": {
            "primary": "Tesseract LSTM",
            "tesseract_ready": bool(TOOLS.get("tesseract")),
            "tesseract_langs": tess_langs,
            "secondary": "RapidOCR ONNX",
            "rapidocr_version": _pkg_version("rapidocr-onnxruntime"),
            "rapidocr_ready": ocr_rapid.is_available(),
        },
        "stt": {
            "engine": "TinyASR (dual-pack) + faster-whisper INT8 + Silero VAD",
            "version": _pkg_version("faster-whisper"),
            "staged_models": whisper_snaps,
            "ready": bool(whisper_snaps) or bool(tinyasr_status["ready"]),
            "tinyasr_onnx_ready": bool(tinyasr_status["ready"]),
            "tinyasr_models": list(tinyasr_status.get("models_available") or []),
            "tinyasr_fa_pack": bool(tinyasr_status.get("fa_pack_ready")),
            "tinyasr_en_fa_pack": bool(tinyasr_status.get("en_fa_pack_ready")),
        },
        "tinyasr": tinyasr_status,
        "denoise": {
            "engine": "sherpa-onnx GTCRN / DPDFNet",
            "version": _pkg_version("sherpa-onnx"),
            "models": denoise_files,
            "ready": bool(denoise_files) and importlib.util.find_spec("sherpa_onnx") is not None,
        },
        "super_resolution": {
            "engine": "ONNX Runtime (Real-ESRGAN x4v3 / SPAN / ESPCN)",
            "version": _pkg_version("onnxruntime"),
            "models": sr_files,
            "ready": bool(sr_files) and importlib.util.find_spec("onnxruntime") is not None,
        },
        "downloader": {
            "engine": "yt-dlp + FFmpeg",
            "yt_dlp_version": _pkg_version("yt-dlp"),
            "ffmpeg_ready": bool(TOOLS.get("ffmpeg")),
            "ready": bool(_pkg_version("yt-dlp")) and bool(TOOLS.get("ffmpeg")),
        },
    }


def format_engine_summary_fa() -> list[str]:
    """Concise Persian status bullets suitable for Telegram glass cards."""
    inv = engine_inventory()
    tr = inv["translation"]
    ocr = inv["ocr"]
    stt = inv["stt"]
    dl = inv["downloader"]
    pairs_lbl = "، ".join(p.replace("_", "→") for p in tr["offline_pairs"]) or "آفلاین نصب نشده"
    tiny_models = stt.get("tinyasr_models") or []
    tiny_lbl = f" + TinyASR ({', '.join(tiny_models)})" if stt.get("tinyasr_onnx_ready") and tiny_models else ""
    return [
        f"◈ <b>موتور ترجمه:</b> CTranslate2 INT8 ({pairs_lbl}) + زنجیره آزاد آنلاین",
        f"◈ <b>OCR ترکیبی:</b> Tesseract ({'+'.join(ocr['tesseract_langs']) or '—'}) + RapidOCR ONNX ({'فعال' if ocr['rapidocr_ready'] else 'غیرفعال'})",
        f"◈ <b>گفتار به متن:</b> faster-whisper INT8 ({', '.join(stt['staged_models']) or '—'}){tiny_lbl}",
        f"◈ <b>دانلودر و سرعت:</b> yt-dlp {dl['yt_dlp_version'] or '—'} · orjson {'فعال' if inv['json']['ready'] else 'غیرفعال'}",
    ]

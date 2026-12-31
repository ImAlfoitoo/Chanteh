"""Lightweight ONNX Runtime OCR adapter using RapidOCR (zero PyTorch/PaddlePaddle bloat)."""
from __future__ import annotations

import gc
import importlib.util
import logging
import threading
from pathlib import Path
from typing import Any

from utils.model_lifecycle import model_lifecycle

log = logging.getLogger("chanteh.engines.ocr_rapid")

_lock = threading.RLock()
_engine: Any = None


def is_available() -> bool:
    return importlib.util.find_spec("rapidocr_onnxruntime") is not None


def unload_model() -> bool:
    """Release RapidOCR ONNX sessions when idle."""
    global _engine
    if not _lock.acquire(blocking=False):
        return False
    try:
        if _engine is None:
            return False
        _engine = None
        model_lifecycle.mark_unloaded("rapidocr")
        gc.collect()
        return True
    finally:
        _lock.release()


model_lifecycle.register("rapidocr", unload_model)


def _get_engine():
    global _engine
    with _lock:
        if _engine is None:
            model_lifecycle.evict_others("rapidocr")
            from rapidocr_onnxruntime import RapidOCR
            from core.config import settings

            threads = max(1, min(4, getattr(settings, "ai_cpu_threads", 4)))
            _engine = RapidOCR(intra_op_num_threads=threads, inter_op_num_threads=1)
        model_lifecycle.touch("rapidocr")
        return _engine


def extract_text(image_or_path: Path | str | Any, *, min_score: float = 0.5) -> tuple[str, float]:
    """Run ONNX OCR and return ``(multiline_text, mean_confidence)``."""
    if not is_available():
        return "", 0.0
    try:
        import numpy as np
        from PIL import Image

        if isinstance(image_or_path, (Path, str)):
            with Image.open(image_or_path) as im:
                arr = np.array(im.convert("RGB"))
        elif isinstance(image_or_path, Image.Image):
            arr = np.array(image_or_path.convert("RGB"))
        else:
            arr = image_or_path

        with model_lifecycle.use_model("rapidocr"):
            engine = _get_engine()
            result, _elapse = engine(arr)
            model_lifecycle.touch("rapidocr")
        if not result:
            return "", 0.0
        lines: list[str] = []
        scores: list[float] = []
        for item in result:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            text = str(item[1] or "").strip()
            try:
                score = float(item[2])
            except (TypeError, ValueError):
                score = 0.0
            if text and score >= min_score:
                lines.append(text)
                scores.append(score)
        avg = (sum(scores) / len(scores)) if scores else 0.0
        return "\n".join(lines).strip(), avg
    except Exception as exc:
        log.debug("RapidOCR extraction skipped: %s", exc)
        return "", 0.0

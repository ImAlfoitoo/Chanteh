"""Isolated AI, OCR, and media engine adapters for Chanteh (100% free & open-source).

All heavy runtimes are lazy-loaded and registered with ``utils.model_lifecycle`` so idle
RAM returns to baseline on 8-16 GB machines without blocking startup.
"""
from __future__ import annotations

from engines.ocr_rapid import extract_text as rapidocr_extract_text, is_available as rapidocr_available
from engines.registry import engine_inventory, format_engine_summary_fa
from engines.translation_ct2 import (
    available_pairs as ct2_available_pairs,
    is_available as ct2_available,
    translate_local_open_ai,
    translate_offline as translate_offline_ct2,
)

__all__ = [
    "ct2_available",
    "ct2_available_pairs",
    "engine_inventory",
    "format_engine_summary_fa",
    "rapidocr_available",
    "rapidocr_extract_text",
    "translate_local_open_ai",
    "translate_offline_ct2",
]

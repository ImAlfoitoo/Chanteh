"""Offline CTranslate2 + SentencePiece neural translation (en<->fa) & optional self-hosted open-weight AI client.

Zero PyTorch bloat: runs quantized OpenNMT/Argos CTranslate2 models directly on CPU via
``ctranslate2`` + ``sentencepiece``, plus optional local Ollama / llama.cpp / Telegram Cocoon
self-hosted proxy endpoints configured by the operator.
"""
from __future__ import annotations

import gc
import importlib.util
import logging
import re
import threading
from pathlib import Path
from typing import Any

from core.config import MODELS_DIR, settings
from utils.model_lifecycle import model_lifecycle

log = logging.getLogger("chanteh.engines.translation")

TRANSLATE_DIR = MODELS_DIR / "translate"
_SUPPORTED_PAIRS = ("en_fa", "fa_en")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?؟؛])\s+")

_lock = threading.RLock()
_loaded: dict[str, tuple[Any, Any]] = {}  # pair -> (ctranslate2.Translator, spm.SentencePieceProcessor)

_LANG_NAMES_EN = {
    "fa": "Persian (Farsi)",
    "en": "English",
    "ar": "Arabic",
    "tr": "Turkish",
    "de": "German",
    "fr": "French",
    "ru": "Russian",
    "es": "Spanish",
}


def _find_pair_paths(pair: str) -> tuple[Path, Path] | None:
    """Locate ``(model_dir, sentencepiece_model)`` inside ``models/translate/<pair>``."""
    base = TRANSLATE_DIR / pair
    if not base.is_dir():
        return None
    for model_bin in base.rglob("model.bin"):
        model_dir = model_bin.parent
        candidates = (
            model_dir.parent / "sentencepiece.model",
            model_dir / "sentencepiece.model",
            base / "sentencepiece.model",
        )
        for sp_path in candidates:
            if sp_path.is_file():
                return model_dir, sp_path
    return None


def available_pairs() -> list[str]:
    """Return offline CTranslate2 language pairs currently staged on disk."""
    if not (importlib.util.find_spec("ctranslate2") and importlib.util.find_spec("sentencepiece")):
        return []
    return [pair for pair in _SUPPORTED_PAIRS if _find_pair_paths(pair) is not None]


def is_available(src: str = "en", dst: str = "fa") -> bool:
    pair = f"{src}_{dst}"
    return pair in available_pairs()


def unload_models() -> bool:
    """Evict loaded CTranslate2 translators from RAM when idle."""
    if not _lock.acquire(blocking=False):
        return False
    try:
        if not _loaded:
            return False
        _loaded.clear()
        model_lifecycle.mark_unloaded("translate_ct2")
        gc.collect()
        return True
    finally:
        _lock.release()


model_lifecycle.register("translate_ct2", unload_models)


def _get_pair_engine(pair: str) -> tuple[Any, Any] | None:
    paths = _find_pair_paths(pair)
    if paths is None:
        return None
    with _lock:
        cached = _loaded.get(pair)
        if cached is not None:
            model_lifecycle.touch("translate_ct2")
            return cached
        model_lifecycle.evict_others("translate_ct2")
        import ctranslate2
        import sentencepiece as spm

        model_dir, sp_path = paths
        threads = max(1, min(2, getattr(settings, "ai_cpu_threads", 2)))
        translator = ctranslate2.Translator(
            str(model_dir),
            device="cpu",
            compute_type="int8",
            intra_threads=threads,
            inter_threads=1,
        )
        sp = spm.SentencePieceProcessor(model_file=str(sp_path))
        _loaded[pair] = (translator, sp)
        model_lifecycle.touch("translate_ct2")
        return translator, sp


def _split_sentences(line: str, max_chars: int = 380) -> list[str]:
    line = line.strip()
    if not line:
        return []
    if len(line) <= max_chars:
        return [line]
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(line) if p.strip()]
    out: list[str] = []
    for part in parts:
        while len(part) > max_chars:
            cut = part.rfind(" ", 0, max_chars)
            if cut < max_chars // 3:
                cut = max_chars
            out.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            out.append(part)
    return out


def translate_offline(text: str, src: str, dst: str, *, beam_size: int = 2) -> str | None:
    """Translate ``text`` offline on CPU using CTranslate2 INT8 + SentencePiece (``en<->fa``)."""
    clean = (text or "").strip()
    if not clean:
        return None
    pair = f"{src}_{dst}"
    if pair not in _SUPPORTED_PAIRS:
        return None
    try:
        engine = _get_pair_engine(pair)
        if engine is None:
            return None
        translator, sp = engine
        out_lines: list[str] = []
        for raw_line in clean.splitlines():
            if not raw_line.strip():
                out_lines.append("")
                continue
            segments = _split_sentences(raw_line)
            if not segments:
                continue
            token_batches = [sp.encode(seg, out_type=str) for seg in segments]
            results = translator.translate_batch(
                token_batches,
                beam_size=max(1, min(4, beam_size)),
                max_decoding_length=256,
            )
            decoded = [sp.decode(res.hypotheses[0]).strip() for res in results if res.hypotheses]
            out_lines.append(" ".join(d for d in decoded if d))
        model_lifecycle.touch("translate_ct2")
        joined = "\n".join(out_lines).strip()
        return joined or None
    except Exception as exc:
        log.warning("Offline CTranslate2 translation (%s) failed: %s", pair, exc)
        return None


def translate_local_open_ai(text: str, target: str) -> str | None:
    """Optional Tier-0 self-hosted open-weight translator (Ollama / llama.cpp / Telegram Cocoon proxy).

    Enabled ONLY when the operator explicitly sets ``LOCAL_AI_TRANSLATE_URL`` in ``.env``.
    Works with lightweight open-weight models such as TranslateGemma-4B or HY-MT1.5-1.8B.
    """
    endpoint = (getattr(settings, "local_ai_translate_url", "") or "").strip()
    if not endpoint or not endpoint.startswith(("http://", "https://")):
        return None
    model_name = (getattr(settings, "local_ai_translate_model", "") or "translategemma:4b").strip()
    token = (getattr(settings, "local_ai_translate_token", "") or "").strip()
    target_name = _LANG_NAMES_EN.get(target, target)

    import requests

    headers = {"Content-Type": "application/json", "User-Agent": "Chanteh-OpenTranslate/2.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    payload = {
        "model": model_name,
        "temperature": 0.1,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    f"Translate the user's text faithfully into natural {target_name}. "
                    "Preserve line breaks, numbers, code markers, and formatting. "
                    "Output ONLY the translation with no notes or explanations."
                ),
            },
            {"role": "user", "content": text},
        ],
    }
    try:
        from urllib.parse import urlparse

        host = (urlparse(endpoint).hostname or "").lower()
        sess = requests.Session()
        if host in ("127.0.0.1", "localhost", "::1"):
            sess.trust_env = False
        try:
            resp = sess.post(endpoint, json=payload, headers=headers, timeout=20)
        finally:
            sess.close()
        if resp.status_code != 200:
            return None
        data = resp.json()
        # Standard chat-completions shape (Ollama /v1/chat/completions, llama.cpp, Cocoon proxy)
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") or {}
            content = (msg.get("content") or "").strip()
            if content:
                return content
        # Native Ollama /api/chat fallback shape
        msg = data.get("message")
        if isinstance(msg, dict):
            content = (msg.get("content") or "").strip()
            if content:
                return content
    except Exception as exc:
        log.debug("Local open-weight AI translate endpoint unavailable: %s", exc)
    return None

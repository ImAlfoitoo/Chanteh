"""Smart text & document (.txt / .docx / .pdf / .srt / .vtt) translator with auto-detect and 6-tier zero-paid fallback chain (incl. offline CTranslate2 neural en<->fa & optional local open-weight AI / Cocoon)."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from urllib.parse import quote

from core.config import settings
from utils.cache import TTLCache
from utils.http import google_translate_via_socks_sync, is_socks_proxy
from utils.job_queue import checkpoint

_TRANSLATE_CACHE: TTLCache[tuple[str, str], str] = TTLCache(ttl_seconds=600.0, max_size=256)
_LAST_ENGINE_BY_KEY: TTLCache[tuple[str, str], str] = TTLCache(ttl_seconds=600.0, max_size=256)


def clear_cache() -> None:
    _TRANSLATE_CACHE.clear()
    _LAST_ENGINE_BY_KEY.clear()

NAME = "translator"

AUTO_TARGET = "auto"
AUTO_LABEL = "🤖 خودکار (فارسی ↔ انگلیسی)"

LANGUAGES: dict[str, str] = {
    "fa": "🇮🇷 فارسی",
    "en": "🇬🇧 انگلیسی",
    "ar": "🇸🇦 عربی",
    "tr": "🇹🇷 ترکی",
    "de": "🇩🇪 آلمانی",
    "fr": "🇫🇷 فرانسوی",
    "ru": "🇷🇺 روسی",
    "es": "🇪🇸 اسپانیایی",
}
MYMEMORY_CODES = {
    "fa": "fa-IR", "en": "en-GB", "ar": "ar-SA", "tr": "tr-TR",
    "de": "de-DE", "fr": "fr-FR", "ru": "ru-RU", "es": "es-ES",
}
RTL_TARGETS = {"fa", "ar"}
SUPPORTED_DOC_EXTS = (".txt", ".docx", ".pdf", ".srt", ".vtt")

_PERSIAN_SPECIFIC_RE = re.compile(r"[پچژگکی]")
_ARABIC_SPECIFIC_RE = re.compile(r"[ةؤإأىكي]")
_ARABIC_SCRIPT_RE = re.compile(r"[\u0600-\u06FF]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_LATIN_NON_EN_HINT_RE = re.compile(r"[éèêëàâçôùûüäößñ¿¡ğışİĞŞ]", re.I)
_LINGVA_HOSTS = ("https://lingva.ml", "https://lingva.lunar.icu")
_LINGVA_COOLDOWN: dict[str, float] = {}
_LINGVA_COOLDOWN_SECONDS = 120.0


def detect_source_language(text: str) -> str:
    """Fast zero-API script-based language detector returning canonical code (`fa`/`ar`/`ru`/`en`)."""
    sample = (text or "")[:1200]
    ar_hits = len(_ARABIC_SCRIPT_RE.findall(sample))
    if ar_hits >= 2:
        fa_hits = len(_PERSIAN_SPECIFIC_RE.findall(sample))
        ar_spec_hits = len(_ARABIC_SPECIFIC_RE.findall(sample))
        if ar_spec_hits > fa_hits:
            return "ar"
        if fa_hits > 0:
            return "fa"
        return "fa"
    if len(_CYRILLIC_RE.findall(sample)) >= 3:
        return "ru"
    return "en"


def resolve_target_language(text: str, target: str) -> str:
    """Resolve `'auto'` into `'en'` for Persian/Arabic inputs and `'fa'` for everything else."""
    if target and target != AUTO_TARGET and target in LANGUAGES:
        return target
    src = detect_source_language(text)
    return "en" if src in ("fa", "ar") else "fa"


def _proxies() -> dict[str, str] | None:
    if not settings.proxy_url:
        return None
    return {"http": settings.proxy_url, "https": settings.proxy_url}


def chunk_text(text: str, limit: int = 4500) -> list[str]:
    """Split text cleanly on paragraph / Persian & Latin sentence boundaries without losing punctuation."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        window = text[:limit]
        cut = -1
        for sep, keep_len in (("\n\n", 0), ("\n", 0), (". ", 1), ("؟ ", 1), ("! ", 1), ("؛ ", 1), ("، ", 1)):
            pos = window.rfind(sep)
            if pos >= limit // 3:
                cut = pos + keep_len
                break
        if cut < limit // 3:
            sp = window.rfind(" ")
            cut = sp if sp >= limit // 3 else limit
        part = text[:cut].strip()
        if part:
            chunks.append(part)
        text = text[cut:].strip()
    return chunks


def _gtx_translate_blocking(chunk: str, target: str, proxies: dict[str, str] | None) -> str | None:
    """Keyless Google Translate GTX endpoint fallback (highly resilient across Windows & Linux VPS)."""
    import requests

    url = "https://translate.googleapis.com/translate_a/single"
    params = {"client": "gtx", "sl": "auto", "tl": target, "dt": "t", "q": chunk}
    headers = {"User-Agent": "Mozilla/5.0"}
    for prx in ((proxies, None) if proxies else (None,)):
        try:
            r = requests.get(url, params=params, headers=headers, proxies=prx, timeout=12)
            if r.status_code != 200:
                continue
            data = r.json()
            if isinstance(data, list) and data and isinstance(data[0], list):
                joined = "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0])
                if joined.strip():
                    return joined.strip()
        except Exception:
            continue
    return None


def _lingva_translate_blocking(chunk: str, target: str, proxies: dict[str, str] | None) -> str | None:
    """Free open-source Lingva Translate public JSON API fallback with dead-host cooldown."""
    import requests

    if len(chunk) > 1800:
        return None
    enc = quote(chunk, safe="")
    headers = {"User-Agent": "Mozilla/5.0"}
    now = time.monotonic()
    for host in _LINGVA_HOSTS:
        if _LINGVA_COOLDOWN.get(host, 0.0) > now:
            continue
        url = f"{host}/api/v1/auto/{target}/{enc}"
        host_ok = False
        for prx in ((proxies, None) if proxies else (None,)):
            try:
                r = requests.get(url, headers=headers, proxies=prx, timeout=8)
                if r.status_code != 200:
                    continue
                data = r.json()
                tr = (data.get("translation") or "").strip()
                if tr:
                    _LINGVA_COOLDOWN.pop(host, None)
                    return tr
            except Exception:
                continue
        if not host_ok:
            _LINGVA_COOLDOWN[host] = now + _LINGVA_COOLDOWN_SECONDS
    return None


def _mymemory_translate_sub(sub: str, src_guess: str, tgt: str, proxies: dict[str, str] | None) -> str:
    from deep_translator import MyMemoryTranslator

    try:
        out = MyMemoryTranslator(source=src_guess, target=tgt, proxies=proxies).translate(sub)
    except Exception:
        if proxies is None:
            raise
        out = MyMemoryTranslator(source=src_guess, target=tgt, proxies=None).translate(sub)
    if not out or "MYMEMORY WARNING:" in out.upper():
        raise RuntimeError("MyMemory quota/empty response")
    return out


def _ct2_translate_blocking(chunk: str, target: str) -> str | None:
    """Offline CTranslate2 INT8 + SentencePiece neural translation.

    When optional NLLB-200 CT2 INT8 is staged, supports all 8 Chanteh languages.
    Otherwise gates Argos ``en<->fa`` strictly to confirmed English/Persian inputs.
    """
    from engines import translation_ct2

    src = detect_source_language(chunk)
    if translation_ct2.is_nllb_available():
        if src not in LANGUAGES or target not in LANGUAGES or src == target:
            return None
        return translation_ct2.translate_offline(chunk, src, target)

    if (src, target) not in (("en", "fa"), ("fa", "en")):
        return None
    if src == "en":
        # Avoid routing accented European languages (fr/de/es/tr) into English->Persian Argos model.
        sample = chunk[:400]
        if len(_LATIN_NON_EN_HINT_RE.findall(sample)) >= 2:
            return None
    return translation_ct2.translate_offline(chunk, src, target)


def _translate_chunk_with_engine(chunk: str, target: str) -> tuple[str, str]:
    from deep_translator import GoogleTranslator
    from engines import translation_ct2

    # Tier 0 (optional): Self-hosted open-weight AI (local Ollama TranslateGemma/HY-MT or Telegram Cocoon proxy)
    local_ai = translation_ct2.translate_local_open_ai(chunk, target)
    if local_ai:
        return local_ai, "Open-Weight AI"

    proxies = _proxies()
    # Tier 1: deep-translator GoogleTranslator (proxy -> SOCKS -> direct)
    try:
        out = GoogleTranslator(source="auto", target=target, proxies=proxies).translate(chunk)
        if out is not None and out.strip():
            return out, "Google Neural"
    except Exception as exc:
        if is_socks_proxy(settings.proxy_url) and "socks" in str(exc).lower():
            try:
                out = google_translate_via_socks_sync(chunk, target, settings.proxy_url)
                if out:
                    return out, "Google Neural"
            except Exception:
                pass
        if proxies is not None:
            try:
                out = GoogleTranslator(source="auto", target=target, proxies=None).translate(chunk)
                if out is not None and out.strip():
                    return out, "Google Neural"
            except Exception:
                pass

    # Tier 2: Direct keyless Google GTX endpoint
    gtx = _gtx_translate_blocking(chunk, target, proxies)
    if gtx:
        return gtx, "Google GTX"

    # Tier 3: Open-source Lingva public endpoint
    lingva = _lingva_translate_blocking(chunk, target, proxies)
    if lingva:
        return lingva, "Lingva"

    # Tier 4: Offline local CTranslate2 INT8 neural NMT (en <-> fa, zero network needed!)
    ct2 = _ct2_translate_blocking(chunk, target)
    if ct2:
        return ct2, "CTranslate2 Offline"

    # Tier 5: MyMemory (<=450 chars per call, explicit source code; never drop a sentence)
    src_guess = "fa-IR" if _ARABIC_SCRIPT_RE.search(chunk) else "en-GB"
    tgt = MYMEMORY_CODES.get(target, target)
    if src_guess == tgt:
        src_guess = "en-GB" if tgt != "en-GB" else "fa-IR"
    sub_chunks = chunk_text(chunk, limit=450)
    parts = [_mymemory_translate_sub(sub, src_guess, tgt, proxies) for sub in sub_chunks]
    return " ".join(parts).strip(), "MyMemory"


def _translate_chunk_blocking(chunk: str, target: str) -> str:
    translated, engine = _translate_chunk_with_engine(chunk, target)
    _LAST_ENGINE_BY_KEY.set((target, chunk[:120]), engine)
    return translated


def translate_offline_only(text: str, target: str = AUTO_TARGET) -> tuple[str | None, str]:
    """Direct offline-only CTranslate2 neural translation (en <-> fa) without touching the network."""
    clean = (text or "").strip()
    if not clean:
        return None, "en"
    eff = resolve_target_language(clean, target)
    return _ct2_translate_blocking(clean, eff), eff


def last_engine_used(text: str, target: str) -> str:
    """Return the engine label used for a recent translation (best-effort)."""
    clean = (text or "").strip()
    if not clean:
        return "Multi-Tier"
    eff = resolve_target_language(clean, target)
    first_chunk = chunk_text(clean.split("\n\n", 1)[0], limit=4500)
    key = (eff, (first_chunk[0] if first_chunk else clean)[:120])
    return _LAST_ENGINE_BY_KEY.get(key) or "Multi-Tier"


_BATCH_MARKER_RE = re.compile(r"\s*\[\[\s*CH_SEG_(\d+)\s*\]\]\s*")


def _translate_items_batched(items: list[str], target: str, max_batch_chars: int = 3800) -> list[str]:
    """Translate multiple paragraphs/cues in minimal batched HTTP calls with safe per-item fallback."""
    if not items:
        return []
    if len(items) <= 3:
        return [_translate_text_single(it, target) for it in items]

    results: list[str] = [""] * len(items)
    idx = 0
    while idx < len(items):
        checkpoint()
        batch_indices: list[int] = []
        batch_parts: list[str] = []
        cur_len = 0
        while idx < len(items):
            txt = items[idx]
            if "\n\n" in txt or len(txt) > max_batch_chars // 2:
                if not batch_indices:
                    results[idx] = _translate_text_single(txt, target)
                    idx += 1
                break
            marker = f"\n[[CH_SEG_{len(batch_indices)}]]\n" if batch_indices else ""
            add_len = len(marker) + len(txt)
            if batch_indices and cur_len + add_len > max_batch_chars:
                break
            batch_indices.append(idx)
            batch_parts.append(marker + txt)
            cur_len += add_len
            idx += 1

        if not batch_indices:
            continue
        if len(batch_indices) == 1:
            i0 = batch_indices[0]
            results[i0] = _translate_text_single(items[i0], target)
            continue

        joined = "".join(batch_parts)
        translated = _translate_chunk_blocking(joined, target)
        expected = list(range(1, len(batch_indices)))
        found = _BATCH_MARKER_RE.findall(translated)
        try:
            found_nums = [int(x) for x in found]
        except ValueError:
            found_nums = []
        if found_nums == expected:
            split_parts = _BATCH_MARKER_RE.split(translated)
            extracted = [split_parts[k * 2].strip() for k in range(len(batch_indices))]
            if all(extracted):
                for orig_i, val in zip(batch_indices, extracted):
                    results[orig_i] = val
                continue
        for orig_i in batch_indices:
            results[orig_i] = _translate_text_single(items[orig_i], target)
    return results


def _translate_text_single(text: str, target: str, *, use_cache: bool = False) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    if use_cache and len(text) <= 800:
        cached = _TRANSLATE_CACHE.get((target, text))
        if cached is not None:
            return cached
    chunks = chunk_text(text, limit=4500)
    translated_chunks: list[str] = []
    for c in chunks:
        checkpoint()
        translated_chunks.append(_translate_chunk_blocking(c, target))
    out = (" " if "\n" not in text else "\n").join(translated_chunks)
    if use_cache and out and len(text) <= 800:
        _TRANSLATE_CACHE.set((target, text), out)
    return out


def _translate_text_blocking(text: str, target: str, *, use_cache: bool = False) -> str:
    """Translate text preserving paragraph breaks and batching long multi-paragraph documents."""
    text = (text or "").strip()
    if not text:
        return ""
    eff_target = resolve_target_language(text, target)
    if "\n\n" not in text:
        return _translate_text_single(text, eff_target, use_cache=use_cache)
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    out_paras = _translate_items_batched(paragraphs, eff_target)
    return "\n\n".join(out_paras)


async def translate_text(text: str, target: str, *, use_cache: bool = False) -> str:
    return await asyncio.to_thread(_translate_text_blocking, text, target, use_cache=use_cache)


async def translate_text_auto(text: str, target: str = AUTO_TARGET) -> tuple[str, str]:
    """Translate text with optional `'auto'` target resolution, returning `(translated, effective_target_code)`."""
    eff = resolve_target_language(text, target)
    out = await translate_text(text, eff)
    return out, eff


def _read_txt(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _translate_docx_blocking(src: Path, out: Path, target: str) -> Path:
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    doc = Document(str(src))
    paras_to_translate: list = []

    def _collect(para) -> None:
        if para.text.strip():
            paras_to_translate.append(para)

    for para in doc.paragraphs:
        _collect(para)
    seen_cells: set[int] = set()
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                cid = id(cell._tc)
                if cid in seen_cells:
                    continue
                seen_cells.add(cid)
                for para in cell.paragraphs:
                    _collect(para)
    seen_hf: set[int] = set()
    for section in doc.sections:
        for hf in (section.header, section.footer):
            if hf is None or id(hf._element) in seen_hf:
                continue
            seen_hf.add(id(hf._element))
            for para in hf.paragraphs:
                _collect(para)
    if not paras_to_translate:
        raise ValueError("empty_file")

    texts = [p.text.strip() for p in paras_to_translate]
    eff_target = resolve_target_language("\n".join(texts[:8]), target)

    def _set_text(para, translated: str) -> None:
        if para.runs:
            para.runs[0].text = translated
            for extra_run in para.runs[1:]:
                extra_run.text = ""
        else:
            para.text = translated
        ppr = para._p.get_or_add_pPr()
        existing_bidi = ppr.find(qn("w:bidi"))
        if eff_target in RTL_TARGETS:
            if existing_bidi is None:
                ppr.append(OxmlElement("w:bidi"))
            para.alignment = 2
        else:
            if existing_bidi is not None:
                ppr.remove(existing_bidi)
            if para.alignment == 2:
                para.alignment = 0

    translated_texts = _translate_items_batched(texts, eff_target)
    for para, tr_text in zip(paras_to_translate, translated_texts):
        _set_text(para, tr_text)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out))
    return out


def _extract_pdf_paragraphs(src: Path) -> list[str]:
    """Extract readable paragraphs from a PDF (with automatic Tesseract OCR fallback for scanned PDFs)."""
    import pymupdf as fitz

    paras: list[str] = []
    with fitz.open(str(src)) as doc:
        for page in doc:
            raw = (page.get_text("text") or "").strip()
            if raw:
                for block in re.split(r"\n{2,}", raw):
                    clean = " ".join(ln.strip() for ln in block.splitlines() if ln.strip())
                    if clean:
                        paras.append(clean)
    if paras:
        return paras

    # Scanned PDF fallback via local Tesseract OCR
    tmp_txt = src.with_name(f"{src.stem}_ocr_tmp.txt")
    try:
        from modules.converter import service as conv_s

        conv_s._pdf_to_txt(src, tmp_txt)
        if tmp_txt.is_file():
            raw_ocr = tmp_txt.read_text(encoding="utf-8", errors="replace").strip()
            if raw_ocr:
                return [p.strip() for p in re.split(r"\n{2,}", raw_ocr) if p.strip()]
    except Exception:
        pass
    finally:
        tmp_txt.unlink(missing_ok=True)
    return []


def _translate_pdf_blocking(src: Path, out: Path, target: str) -> tuple[Path, str]:
    """Extract text from PDF (including scanned OCR fallback), translate cleanly, and render a selectable UTF-8 RTL/LTR PDF."""
    from modules.voice_to_text import service as vt_s

    paras = _extract_pdf_paragraphs(src)
    if not paras:
        raise ValueError("empty_file")
    eff_target = resolve_target_language("\n".join(paras[:8]), target)
    translated_paras = _translate_items_batched(paras, eff_target)
    full_text = "\n\n".join(p for p in translated_paras if p.strip())
    if not full_text:
        raise ValueError("empty_file")
    lang_label = LANGUAGES.get(eff_target, eff_target)
    title = f"ترجمه سند {src.stem}" if eff_target in RTL_TARGETS else f"Translated Document — {src.stem}"
    vt_s.export_pdf(
        full_text,
        out,
        title=title,
        lang_label=lang_label,
        is_persian=(eff_target in RTL_TARGETS),
    )
    return out, eff_target


_SRT_TIME_RE = re.compile(r"^(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}")
_SRT_TAG_SPACE_RE = re.compile(r"<\s*(/?)\s*([biu]|font[^>]*)\s*>", re.I)


def _clean_srt_tags(text: str) -> str:
    """Repair spacing Google Translate sometimes inserts inside subtitle HTML tags like `< / i >`."""
    return _SRT_TAG_SPACE_RE.sub(r"<\1\2>", text)


def translate_srt_content(content: str, target: str) -> str:
    """Translate SRT/WebVTT subtitle text while strictly preserving cue indices and timestamps."""
    blocks = re.split(r"\r?\n\r?\n+", content.strip())
    parsed: list[tuple[list[str], str]] = []
    texts: list[str] = []
    for block in blocks:
        lines = [ln.rstrip("\r") for ln in block.splitlines()]
        if not lines:
            continue
        time_idx = next((i for i, ln in enumerate(lines) if _SRT_TIME_RE.match(ln.strip())), None)
        if time_idx is None:
            parsed.append((lines, ""))
            continue
        header = lines[: time_idx + 1]
        body = "\n".join(lines[time_idx + 1 :]).strip()
        parsed.append((header, body))
        if body:
            texts.append(body)
    if not texts:
        raise ValueError("empty_file")
    eff_target = resolve_target_language("\n".join(texts[:8]), target)
    translated = [_clean_srt_tags(t) for t in _translate_items_batched(texts, eff_target)]
    tr_iter = iter(translated)
    out_blocks: list[str] = []
    for header, body in parsed:
        if body:
            out_blocks.append("\n".join(header + [next(tr_iter)]))
        else:
            out_blocks.append("\n".join(header))
    return "\n\n".join(out_blocks) + "\n"


async def translate_file(src: Path, outdir: Path, target: str) -> Path:
    """Translate a .txt, .docx, .pdf, or .srt/.vtt file and return the output file path."""
    outdir.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lower()
    if ext == ".txt":
        content = await asyncio.to_thread(_read_txt, src)
        if not content.strip():
            raise ValueError("empty_file")
        eff = resolve_target_language(content, target)
        translated = await translate_text(content, eff)
        out = outdir / f"{src.stem}_{eff}.txt"
        await asyncio.to_thread(out.write_text, translated, encoding="utf-8")
        return out
    if ext in (".srt", ".vtt"):
        content = await asyncio.to_thread(_read_txt, src)
        if not content.strip():
            raise ValueError("empty_file")
        eff = resolve_target_language(content, target)
        translated = await asyncio.to_thread(translate_srt_content, content, eff)
        out = outdir / f"{src.stem}_{eff}{ext}"
        await asyncio.to_thread(out.write_text, translated, encoding="utf-8-sig")
        return out
    if ext == ".docx":
        eff_suffix = "auto" if target == AUTO_TARGET else target
        out = outdir / f"{src.stem}_{eff_suffix}.docx"
        return await asyncio.to_thread(_translate_docx_blocking, src, out, target)
    if ext == ".pdf":
        eff_suffix = "auto" if target == AUTO_TARGET else target
        out = outdir / f"{src.stem}_{eff_suffix}.pdf"
        pdf_out, _ = await asyncio.to_thread(_translate_pdf_blocking, src, out, target)
        return pdf_out
    raise ValueError(f"unsupported:{ext}")

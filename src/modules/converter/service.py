"""Converter: target-first universal conversion across 31 individual formats (FFmpeg, LibreOffice, Pillow, PyMuPDF, Tesseract, pdf2docx)."""
from __future__ import annotations

import asyncio
import base64
import glob
import html as html_lib
import io
import os
import re
import shutil
from pathlib import Path

from core.config import TESSDATA_DIR, TOOLS, ToolMissing, settings, tool
from utils.media_probe import normalize_persian, probe_media
from utils.job_queue import checkpoint, run_blocking, run_cmd

NAME = "converter"
MAX_MEDIA_SECONDS = 900  # 15-minute smooth local CPU safety ceiling
MAX_MERGE_PDFS = 20

# 32 individual format-conversion targets ordered by real-world usage frequency (3 even pages: 12 + 10 + 10)
TARGETS: dict[str, str] = {
    # Page 1 — Top 12 highest-demand formats & PDF merge (GIF in top 4!)
    "pdf": "📄 PDF",
    "docx": "📝 DOCX",
    "mp3": "🎵 MP3",
    "gif": "🎞 GIF",
    "mp4": "🎬 MP4",
    "png": "🖼 PNG",
    "jpg": "📷 JPG",
    "ogg": "🎤 OGG (ویس)",
    "webp": "🌐 WEBP",
    "sticker": "🧩 Sticker",
    "pdf_merge": "📚 ادغام چند PDF",
    "wav": "🎼 WAV",
    "ocr_pdf": "🔎 PDF قابل جست‌وجو",
    # Page 2 — Popular audio & office/text formats (10 items)
    "m4a": "🎧 M4A",
    "txt": "📃 TXT",
    "xlsx": "📊 XLSX",
    "pptx": "📽 PPTX",
    "csv": "📋 CSV",
    "html": "🌍 HTML",
    "md": "📑 MD",
    "rtf": "📜 RTF",
    "flac": "💿 FLAC",
    "aac": "🔊 AAC",
    # Page 3 — Pro audio, video & specialist image formats (10 items)
    "opus": "🎙 OPUS",
    "webm": "🕸 WEBM",
    "mkv": "🎥 MKV",
    "mov": "🎬 MOV",
    "avi": "📼 AVI",
    "bmp": "🎨 BMP",
    "tiff": "🖨 TIFF",
    "ico": "🔹 ICO",
    "avif": "⚡ AVIF",
    "svg": "📐 SVG",
    "video_sticker": "🎭 استیکر ویدیویی",
}
LABEL_TO_TARGET = {v: k for k, v in TARGETS.items()}

# Kept for backward-compatible imports/tests
IMAGE_SUBFORMATS: dict[str, str] = {
    "png": TARGETS["png"],
    "jpg": TARGETS["jpg"],
    "webp": TARGETS["webp"],
    "sticker": TARGETS["sticker"],
}
LABEL_TO_IMAGE_SUB = {v: k for k, v in IMAGE_SUBFORMATS.items()}

AUDIO_SUBFORMATS: dict[str, str] = {
    "mp3": TARGETS["mp3"],
    "ogg": TARGETS["ogg"],
    "wav": TARGETS["wav"],
    "m4a": TARGETS["m4a"],
}
LABEL_TO_AUDIO_SUB = {v: k for k, v in AUDIO_SUBFORMATS.items()}

IMAGE_TARGETS = frozenset({"png", "jpg", "webp", "sticker", "bmp", "tiff", "ico", "avif", "svg"})
AUDIO_TARGETS = frozenset({"mp3", "ogg", "wav", "m4a", "flac", "aac", "opus"})
VIDEO_TARGETS = frozenset({"mp4", "webm", "mkv", "mov", "avi"})
DOC_TARGETS = frozenset({"pdf", "docx", "txt", "rtf", "html", "md", "xlsx", "csv", "pptx"})

EXT_KIND = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".ico", ".jfif", ".avif", ".heic"},
    "pdf": {".pdf"},
    "word": {".docx", ".doc", ".odt", ".rtf"},
    "text": {".txt", ".md", ".html", ".htm", ".log"},
    "sheet": {".xlsx", ".xls", ".ods", ".csv"},
    "slides": {".pptx", ".ppt", ".odp"},
    "audio": {".mp3", ".wav", ".ogg", ".oga", ".opus", ".m4a", ".flac", ".aac", ".wma", ".amr", ".aiff"},
    "video": {".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".3gp", ".wmv", ".m4v", ".ts", ".mpeg", ".mpg", ".gif"},
}

PDF_IMAGE_LIMIT = 10


class Unsupported(ValueError):
    """The input type cannot be converted to the chosen target."""


def kind_of(path: Path | str) -> str | None:
    ext = Path(path).suffix.lower()
    for kind, exts in EXT_KIND.items():
        if ext in exts:
            return kind
    return None


def target_hint(target: str) -> str:
    """Short Persian guide describing accepted inputs and limits for a chosen target format."""
    if target == 'ocr_pdf':
        languages = 'فارسی و انگلیسی' if ocr_lang() == 'fas+eng' else ('فقط فارسی' if ocr_lang() == 'fas' else 'فقط انگلیسی')
        return f'یک عکس یا PDF اسکن‌شده تا {PDF_IMAGE_LIMIT} صفحه، تشخیص متن {languages}'
    if target == "pdf":
        return "Word، Excel، PowerPoint، TXT/HTML/MD/RTF یا یک یا چند عکس و استیکر پشت‌سرهم (تا ۳۰ عکس)"
    if target == "pdf_merge":
        return f"حداقل ۲ فایل PDF (تا {MAX_MERGE_PDFS} فایل پشت‌سرهم) برای چسباندن به ترتیب ارسال در یک PDF واحد"
    if target == "docx":
        return "PDF (متنی یا اسکن‌شده با OCR)، عکس/استیکر (OCR فارسی/انگلیسی)، TXT، MD، HTML، RTF، DOC/ODT"
    if target == "txt":
        return "PDF، Word (DOCX/DOC)، عکس (OCR فارسی/انگلیسی)، HTML، MD، RTF، CSV، Excel یا PowerPoint"
    if target == "md":
        return "PDF، Word (DOCX)، HTML یا TXT"
    if target == "html":
        return "PDF، Word، Markdown (MD)، TXT، RTF، Excel یا PowerPoint"
    if target == "rtf":
        return "Word (DOCX/DOC/ODT)، TXT، HTML یا MD"
    if target == "xlsx":
        return "CSV، ODS، XLS یا فایل جدول HTML"
    if target == "csv":
        return "Excel (XLSX/XLS/ODS) یا فایل متنی جدولی"
    if target == "pptx":
        return "PPT، ODP یا PDF"
    if target == "sticker":
        return "عکس یا فریم اول ویدیو؛ استیکر ثابت شفاف ۵۱۲×۵۱۲"
    if target == "video_sticker":
        return "ویدیو، گیف یا استیکر ویدیویی؛ حداکثر ۳ ثانیه اول، بدون صدا و کمتر از ۲۵۶ کیلوبایت"
    if target == "svg":
        return "PDF (برداری تا ۱۰ صفحه) یا هر تصویر (PNG/JPG/WEBP/BMP…)"
    if target in IMAGE_TARGETS:
        return "عکس (PNG/JPG/WEBP/BMP/TIFF/ICO/AVIF)، استیکر ثابت، PDF (تا ۱۰ صفحه اول) یا ویدیو (فریم اول)"
    if target in AUDIO_TARGETS:
        return "هر فایل صوتی (MP3/WAV/OGG/M4A/FLAC/AAC/OPUS/AMR)، ویس یا ویدیو"
    if target == "gif":
        return "عکس، گیف، ویدیو یا استیکر ویدیویی؛ حداکثر ۱۰ ثانیه اول"
    if target in VIDEO_TARGETS:
        return "ویدیو، گیف یا استیکر ویدیویی (MP4/MKV/WEBM/MOV/AVI/GIF…)"
    return "فایل سازگار با فرمت انتخابی"


# ---------- Pillow / PyMuPDF / OCR (blocking, run in threads) ----------

def _to_rgb_white_bg(im):
    """Apply EXIF rotation and flatten any alpha channel onto a clean white background."""
    from PIL import Image, ImageOps

    ImageOps.exif_transpose(im, in_place=True)
    if im.mode in ("RGBA", "LA") or "transparency" in im.info:
        rgba = im if im.mode == "RGBA" else im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return im if im.mode == "RGB" else im.convert("RGB")


def _pdf_image_payload(src: Path) -> tuple[bytes, int, int]:
    """Return image bytes suitable for PyMuPDF without retaining every album page in RAM."""
    from PIL import Image

    with Image.open(src) as im:
        if (im.format == "JPEG" and im.mode in ("RGB", "L") and max(im.size) <= 2400
                and not any(k in im.info for k in ("exif", "xmp", "comment"))):
            return src.read_bytes(), im.width, im.height
        if im.mode in ("RGB", "L") and "transparency" not in im.info:
            im.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
        rgb = _to_rgb_white_bg(im)
        rgb.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        if im.format == "PNG" and src.stat().st_size < 1_000_000:
            rgb.save(buf, "PNG", compress_level=2)
        else:
            rgb.save(buf, "JPEG", quality=90)
        return buf.getvalue(), rgb.width, rgb.height


def _images_to_pdf_blocking(srcs: list[Path], out: Path) -> Path:
    import pymupdf

    if not srcs:
        raise Unsupported("no images")
    out.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open() as doc:
        for src in srcs:
            checkpoint()
            data, width, height = _pdf_image_payload(src)
            page = doc.new_page(width=max(1.0, width * 72 / 150), height=max(1.0, height * 72 / 150))
            xref = page.insert_image(page.rect, stream=data, alpha=0)
            # MuPDF leaves decoded PNG samples resident until save unless compressed here.
            if doc.xref_get_key(xref, "Filter")[0] == "null":
                doc.update_stream(xref, doc.xref_stream(xref), compress=True)
        doc.save(str(out), deflate=True)
    return out


def _image_to_pdf(src: Path, out: Path) -> Path:
    return _images_to_pdf_blocking([src], out)


async def images_to_pdf(srcs: list[Path], out: Path) -> Path:
    """Combine one or more images into a single multi-page PDF in exact order."""
    return await run_blocking(_images_to_pdf_blocking, srcs, out)


def _merge_pdfs_blocking(srcs: list[Path], out: Path) -> Path:
    """Merge 2+ PDF files in exact user order into one clean PDF (pypdf primary + PyMuPDF fallback)."""
    if len(srcs) < 2:
        raise Unsupported("need at least 2 pdfs")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        from pypdf import PdfReader, PdfWriter

        writer = PdfWriter()
        for src in srcs:
            reader = PdfReader(str(src))
            for page in reader.pages:
                checkpoint()
                writer.add_page(page)
        with open(out, "wb") as fh:
            writer.write(fh)
        if out.exists() and out.stat().st_size > 0:
            return out
    except Exception:
        pass

    import pymupdf

    merged = pymupdf.open()
    try:
        for src in srcs:
            checkpoint()
            with pymupdf.open(str(src)) as part:
                merged.insert_pdf(part)
        merged.save(str(out), garbage=4, deflate=True)
    finally:
        merged.close()
    return out


async def merge_pdfs(srcs: list[Path], out: Path) -> Path:
    """Asynchronously merge multiple PDF files in order without blocking the event loop."""
    return await run_blocking(_merge_pdfs_blocking, srcs, out)


def _find_ghostscript() -> str | None:
    for name in ("gswin64c", "gswin32c", "gs"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _compress_pdf_blocking(src: Path, out: Path) -> tuple[Path, int, int]:
    """Multi-stage free PDF compression (PyMuPDF image downsample + object streams, pypdf fallback; never inflates)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    orig_size = src.stat().st_size
    candidates: list[Path] = []

    # Stage 1: PyMuPDF rewrite_images + garbage=4 + deflate + object streams (preserves searchable text!)
    mupdf_out = out.parent / f"{out.stem}_mupdf.pdf"
    try:
        import pymupdf

        with pymupdf.open(str(src)) as doc:
            if hasattr(doc, "rewrite_images"):
                try:
                    doc.rewrite_images(dpi_threshold=140, dpi_target=100, quality=58, lossy=True)
                except Exception:
                    pass
            doc.save(str(mupdf_out), garbage=4, deflate=True, use_objstms=True)
        if mupdf_out.exists() and mupdf_out.stat().st_size > 0:
            candidates.append(mupdf_out)
    except Exception:
        pass

    # Stage 2: pypdf stream + image recompression candidate
    pypdf_out = out.parent / f"{out.stem}_pypdf.pdf"
    try:
        from pypdf import PdfReader, PdfWriter

        writer = PdfWriter(clone_from=PdfReader(str(src)))
        for page in writer.pages:
            checkpoint()
            page.compress_content_streams()
            try:
                for img in page.images:
                    img.replace(img.image, quality=55)
            except Exception:
                pass
        writer.compress_identical_objects(remove_unreferenced=True)
        with open(pypdf_out, "wb") as fh:
            writer.write(fh)
        if pypdf_out.exists() and pypdf_out.stat().st_size > 0:
            candidates.append(pypdf_out)
    except Exception:
        pass

    best = min(candidates, key=lambda p: p.stat().st_size) if candidates else None
    if best is not None and best.stat().st_size < orig_size:
        shutil.copy2(best, out)
    else:
        shutil.copy2(src, out)

    for c in (mupdf_out, pypdf_out):
        c.unlink(missing_ok=True)
    return out, orig_size, out.stat().st_size


async def compress_pdf(src: Path, out: Path) -> tuple[Path, int, int]:
    """Compress PDF using optional Ghostscript + PyMuPDF + pypdf; always returns smallest valid file."""
    out.parent.mkdir(parents=True, exist_ok=True)
    orig_size = src.stat().st_size
    gs = _find_ghostscript()
    gs_out = out.parent / f"{out.stem}_gs.pdf"
    if gs:
        try:
            await run_cmd(
                [
                    gs, "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.4",
                    "-dPDFSETTINGS=/ebook", "-dNOPAUSE", "-dQUIET", "-dBATCH",
                    f"-sOutputFile={gs_out}", str(src),
                ],
                timeout=180,
            )
        except Exception:
            gs_out.unlink(missing_ok=True)

    py_out, _, _ = await run_blocking(_compress_pdf_blocking, src, out)
    if gs_out.exists() and 0 < gs_out.stat().st_size < py_out.stat().st_size:
        await run_blocking(shutil.move, str(gs_out), str(out))
    else:
        gs_out.unlink(missing_ok=True)
    return out, orig_size, out.stat().st_size


def _save_pil_to_format(im, src_stem: str, outdir: Path, fmt: str) -> Path:
    from PIL import Image, ImageOps

    choice = fmt.lower()
    if choice in ("sticker", "ico") and im.mode in ("RGB", "L"):
        edge = 512 if choice == "sticker" else 256
        im.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    ImageOps.exif_transpose(im, in_place=True)
    if choice == "sticker":
        rgba = im.convert("RGBA")
        w, h = rgba.size
        if max(w, h) != 512:
            scale = 512 / max(w, h)
            rgba = rgba.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
        out = outdir / f"{src_stem}_sticker.webp"
        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        canvas.alpha_composite(rgba, ((512 - rgba.width) // 2, (512 - rgba.height) // 2))
        for quality in (90, 75, 60, 40, 20):
            canvas.save(out, "WEBP", quality=quality, method=3)
            if out.stat().st_size <= 256 * 1024:
                return out
        out.unlink(missing_ok=True)
        raise ValueError("حجم استیکر مناسب نشد؛ عکس ساده‌تری بفرستید.")
    if choice == "webp":
        out = outdir / f"{src_stem}.webp"
        im.save(out, "WEBP", quality=90, method=2)
        return out
    if choice == "jpg":
        out = outdir / f"{src_stem}.jpg"
        _to_rgb_white_bg(im).save(out, "JPEG", quality=92, optimize=True)
        return out
    if choice == "bmp":
        out = outdir / f"{src_stem}.bmp"
        _to_rgb_white_bg(im).save(out, "BMP")
        return out
    if choice == "tiff":
        out = outdir / f"{src_stem}.tiff"
        im.save(out, "TIFF", compression="tiff_deflate")
        return out
    if choice == "ico":
        out = outdir / f"{src_stem}.ico"
        rgba = im.convert("RGBA")
        rgba.thumbnail((256, 256), Image.Resampling.LANCZOS)
        rgba.save(out, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (32, 32), (16, 16)])
        return out
    if choice == "avif":
        out = outdir / f"{src_stem}.avif"
        has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        im.convert("RGBA" if has_alpha else "RGB").save(out, format="AVIF", quality=78)
        return out
    if choice == "svg":
        out = outdir / f"{src_stem}.svg"
        rgba = im.convert("RGBA")
        w, h = rgba.size
        buf = io.BytesIO()
        rgba.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">\n'
            f'  <image width="{w}" height="{h}" href="data:image/png;base64,{b64}"/>\n'
            f"</svg>\n"
        )
        out.write_text(svg, encoding="utf-8")
        return out
    out = outdir / f"{src_stem}.png"
    im.save(out, "PNG", optimize=True)
    return out


def _image_to_image(src: Path, outdir: Path, fmt: str | None = None) -> Path:
    from PIL import Image

    choice = (fmt or "").lower()
    if not choice:
        choice = "jpg" if src.suffix.lower() == ".png" else "png"
    with Image.open(src) as im:
        return _save_pil_to_format(im, src.stem, outdir, choice)


def pdf_page_count(src: Path) -> int:
    import pymupdf as fitz

    with fitz.open(src) as doc:
        return len(doc)


def _pdf_to_images(src: Path, outdir: Path, limit: int = PDF_IMAGE_LIMIT, fmt: str | None = None) -> list[Path]:
    import pymupdf as fitz
    from PIL import Image

    choice = (fmt or "png").lower()
    outs: list[Path] = []
    with fitz.open(src) as doc:
        for i, page in enumerate(doc):
            if i >= limit:
                break
            checkpoint()
            stem = f"{src.stem}_{i + 1}"
            if choice == "svg":
                out = outdir / f"{stem}.svg"
                out.write_text(page.get_svg_image(matrix=fitz.Identity), encoding="utf-8")
                outs.append(out)
                continue
            pix = page.get_pixmap(dpi=150)
            if choice == "png":
                out = outdir / f"{stem}.png"
                pix.save(out)
                outs.append(out)
            elif choice == "jpg":
                out = outdir / f"{stem}.jpg"
                pix.save(out, jpg_quality=92)
                outs.append(out)
            else:
                mode = "RGBA" if pix.alpha else "RGB"
                with Image.frombytes(mode, (pix.width, pix.height), pix.samples_mv) as im:
                    outs.append(_save_pil_to_format(im, stem, outdir, choice))
    return outs


def _is_scanned_pdf(src: Path, sample_pages: int = 5) -> bool:
    """Return True if a PDF contains pages with virtually no embedded selectable text (scanned)."""
    try:
        import pymupdf

        with pymupdf.open(str(src)) as doc:
            if len(doc) == 0:
                return False
            chars = 0
            for i, page in enumerate(doc):
                if i >= sample_pages:
                    break
                chars += len((page.get_text("text") or "").strip())
            return chars < 20
    except Exception:
        return False


def _scanned_pdf_to_word(src: Path, out: Path, max_pages: int = 10) -> Path:
    """OCR scanned image-only PDF pages into an editable RTL-aware Word document."""
    import pymupdf
    import pytesseract
    from docx import Document
    from docx.oxml import OxmlElement
    from PIL import Image

    os.environ["TESSDATA_PREFIX"] = str(TESSDATA_DIR)
    pytesseract.pytesseract.tesseract_cmd = tool("tesseract")
    doc_out = Document()
    any_text = False
    with pymupdf.open(str(src)) as pdf:
        for i, page in enumerate(pdf):
            if i >= max_pages:
                break
            pix = page.get_pixmap(dpi=200)
            mode = "RGBA" if pix.alpha else "RGB"
            im = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
            prep = _preprocess_ocr_image(im)
            checkpoint()
            page_text = normalize_persian(pytesseract.image_to_string(prep, lang=ocr_lang(), config="--oem 1 --psm 3", timeout=60))
            if page_text:
                any_text = True
                for line in page_text.splitlines():
                    p = doc_out.add_paragraph(line)
                    if re.search(r"[\u0600-\u06FF]", line):
                        p._p.get_or_add_pPr().append(OxmlElement("w:bidi"))
                        p.alignment = 2
            if i + 1 < min(len(pdf), max_pages):
                doc_out.add_page_break()
    if not any_text:
        doc_out.add_paragraph("(متنی در صفحات اسکن‌شده شناسایی نشد)")
    doc_out.save(out)
    return out


def _apply_rtl_if_persian(paragraph, text: str) -> None:
    from docx.oxml import OxmlElement

    if re.search(r"[\u0600-\u06FF]", text):
        paragraph._p.get_or_add_pPr().append(OxmlElement("w:bidi"))
        paragraph.alignment = 2


def _add_inline_md_runs(paragraph, line: str) -> None:
    """Render basic Markdown **bold**, *italic*, and `code` spans inside a python-docx paragraph."""
    token_re = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)")
    pos = 0
    for m in token_re.finditer(line):
        if m.start() > pos:
            paragraph.add_run(line[pos : m.start()])
        tok = m.group(0)
        if tok.startswith("**") and tok.endswith("**"):
            run = paragraph.add_run(tok[2:-2])
            run.bold = True
        elif tok.startswith("`") and tok.endswith("`"):
            run = paragraph.add_run(tok[1:-1])
            run.font.name = "Consolas"
        else:
            run = paragraph.add_run(tok[1:-1])
            run.italic = True
        pos = m.end()
    if pos < len(line):
        paragraph.add_run(line[pos:])


def _text_or_md_to_docx(src: Path, out: Path) -> Path:
    """Fast native TXT/Markdown -> RTL-aware DOCX converter (10x faster than LibreOffice, renders headings/lists/bold)."""
    from docx import Document

    content = _read_text_auto(src)
    is_md = src.suffix.lower() == ".md"
    doc = Document()
    in_code = False
    for raw_line in content.splitlines():
        line = raw_line.rstrip()
        if is_md and line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            p = doc.add_paragraph()
            run = p.add_run(raw_line)
            run.font.name = "Consolas"
            continue
        if not line.strip():
            continue
        if is_md:
            hm = re.match(r"^(#{1,4})\s+(.+)$", line)
            if hm:
                lvl = min(4, len(hm.group(1)))
                txt = hm.group(2).strip()
                p = doc.add_heading(txt, level=lvl)
                _apply_rtl_if_persian(p, txt)
                continue
            bm = re.match(r"^[-*•]\s+(.+)$", line.strip())
            if bm:
                txt = bm.group(1).strip()
                p = doc.add_paragraph(style="List Bullet")
                _add_inline_md_runs(p, txt)
                _apply_rtl_if_persian(p, txt)
                continue
            p = doc.add_paragraph()
            _add_inline_md_runs(p, line)
            _apply_rtl_if_persian(p, line)
        else:
            p = doc.add_paragraph(line)
            _apply_rtl_if_persian(p, line)
    if not doc.paragraphs:
        doc.add_paragraph("(فایل خالی است)")
    doc.save(out)
    return out


def _pdf_to_word_fallback(src: Path, out: Path) -> Path:
    """Safe RTL-aware PyMuPDF -> python-docx fallback when pdf2docx fails or yields an empty document."""
    import pymupdf
    from docx import Document

    doc = Document()
    with pymupdf.open(str(src)) as pdf:
        for i, page in enumerate(pdf):
            txt = normalize_persian((page.get_text("text") or "").strip())
            for ln in txt.splitlines():
                if ln.strip():
                    p = doc.add_paragraph(ln.strip())
                    _apply_rtl_if_persian(p, ln)
            if i + 1 < len(pdf):
                doc.add_page_break()
    if not doc.paragraphs:
        doc.add_paragraph("(متنی در PDF یافت نشد)")
    doc.save(out)
    return out


def _pdf_to_word(src: Path, out: Path) -> Path:
    if _is_scanned_pdf(src):
        try:
            return _scanned_pdf_to_word(src, out)
        except Exception:
            pass
    try:
        import warnings

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=FutureWarning, message=r".*fitz.*")
            from pdf2docx import Converter

        cv = Converter(str(src))
        try:
            cv.convert(str(out))
        finally:
            cv.close()
        if out.exists() and out.stat().st_size > 0:
            return out
    except Exception:
        pass
    return _pdf_to_word_fallback(src, out)


def _pdf_to_html(src: Path, out: Path) -> Path:
    """Convert PDF pages to structured HTML preserving layout & text flow via PyMuPDF."""
    import pymupdf

    chunks: list[str] = []
    with pymupdf.open(str(src)) as doc:
        for i, page in enumerate(doc, 1):
            body = page.get_text("html") or ""
            if body.strip():
                chunks.append(f'<section class="page" data-page="{i}">\n{body}\n</section>')
    if not chunks:
        tmp_txt = _pdf_to_txt(src, out.with_suffix(".txt"))
        try:
            return _text_to_html(tmp_txt, out)
        finally:
            tmp_txt.unlink(missing_ok=True)
    html_doc = (
        '<!doctype html>\n<html lang="fa" dir="auto">\n<head><meta charset="utf-8">'
        f"<title>{html_lib.escape(src.stem)}</title>"
        "<style>body{font-family:sans-serif;max-width:900px;margin:20px auto;padding:0 16px;}"
        ".page{margin-bottom:24px;padding-bottom:16px;border-bottom:1px solid #ddd;}</style>"
        "</head>\n<body>\n" + "\n".join(chunks) + "\n</body>\n</html>\n"
    )
    out.write_text(html_doc, encoding="utf-8")
    return out


def _pdf_to_txt(src: Path, out: Path) -> Path:
    import pymupdf

    if _is_scanned_pdf(src):
        import pytesseract
        from PIL import Image

        os.environ["TESSDATA_PREFIX"] = str(TESSDATA_DIR)
        pytesseract.pytesseract.tesseract_cmd = tool("tesseract")
        parts: list[str] = []
        with pymupdf.open(str(src)) as pdf:
            for i, page in enumerate(pdf):
                if i >= 10:
                    break
                pix = page.get_pixmap(dpi=200)
                im = Image.frombytes("RGBA" if pix.alpha else "RGB", (pix.width, pix.height), pix.samples)
                checkpoint()
                t = normalize_persian(pytesseract.image_to_string(_preprocess_ocr_image(im), lang=ocr_lang(), config="--oem 1 --psm 3", timeout=60))
                if t:
                    parts.append(t)
        out.write_text("\n\n".join(parts) or "(متنی شناسایی نشد)", encoding="utf-8-sig")
        return out

    with pymupdf.open(str(src)) as doc:
        text = "\n\n".join((p.get_text("text") or "").strip() for p in doc if (p.get_text("text") or "").strip())
    out.write_text(text or "(متنی در PDF یافت نشد)", encoding="utf-8-sig")
    return out


def _pdf_to_md(src: Path, out: Path) -> Path:
    try:
        import pymupdf4llm

        md = pymupdf4llm.to_markdown(str(src))
        if md and md.strip():
            out.write_text(md.strip() + "\n", encoding="utf-8")
            return out
    except Exception:
        pass
    tmp_txt = _pdf_to_txt(src, out.with_suffix(".txt"))
    out.write_text(tmp_txt.read_text(encoding="utf-8-sig"), encoding="utf-8")
    tmp_txt.unlink(missing_ok=True)
    return out


def _docx_to_txt(src: Path, out: Path) -> Path:
    from docx import Document

    d = Document(str(src))
    lines = [p.text for p in d.paragraphs if p.text.strip()]
    for tbl in d.tables:
        for row in tbl.rows:
            row_txt = " | ".join(c.text.strip() for c in row.cells if c.text.strip())
            if row_txt:
                lines.append(row_txt)
    out.write_text("\n".join(lines) or "(فایل خالی است)", encoding="utf-8-sig")
    return out


def _docx_to_md(src: Path, out: Path) -> Path:
    from docx import Document

    d = Document(str(src))
    lines: list[str] = []
    for p in d.paragraphs:
        txt = p.text.strip()
        if not txt:
            continue
        style = (p.style.name or "").lower() if p.style else ""
        if "heading 1" in style:
            lines.append(f"# {txt}")
        elif "heading 2" in style:
            lines.append(f"## {txt}")
        elif "heading 3" in style:
            lines.append(f"### {txt}")
        else:
            lines.append(txt)
    out.write_text("\n\n".join(lines) + "\n", encoding="utf-8")
    return out


def _read_text_auto(src: Path) -> str:
    raw = src.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _plain_text_to_pdf(src: Path, out: Path) -> Path:
    """Render literal text with MuPDF's local script fonts and RTL shaping."""
    import pymupdf

    text = _read_text_auto(src)
    paragraphs = []
    for line in text.splitlines() or [""]:
        direction = "rtl" if re.search(r"[\u0600-\u06ff]", line) else "ltr"
        # Offer break points inside long URLs/log tokens so MuPDF cannot clip the right edge.
        wrapped = re.sub(r"(\S{36})(?=\S)", r"\1" + "\u200b", line.expandtabs(4))
        paragraphs.append(f'<p dir="{direction}">{html_lib.escape(wrapped) or "&#160;"}</p>')
    css = "body{font:11pt sans-serif}p{margin:0;line-height:1.5;white-space:pre-wrap}p[dir=rtl]{text-align:right}"
    story = pymupdf.Story(html="".join(paragraphs), user_css=css)
    paper = pymupdf.paper_rect("a4")
    area = paper + (40, 40, -40, -40)
    with pymupdf.DocumentWriter(str(out), options="compress") as writer:
        story.write(writer, lambda index, filled: (paper, area, None))
    return out


def _text_to_html(src: Path, out: Path) -> Path:
    content = _read_text_auto(src)
    body = "<br>\n".join(html_lib.escape(ln) for ln in content.splitlines())
    doc = (
        "<!doctype html>\n<html lang=\"fa\" dir=\"auto\">\n<head><meta charset=\"utf-8\">"
        f"<title>{html_lib.escape(src.stem)}</title></head>\n<body>\n<p>{body}</p>\n</body>\n</html>\n"
    )
    out.write_text(doc, encoding="utf-8")
    return out


def _html_to_txt(src: Path, out: Path) -> Path:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(_read_text_auto(src), "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    out.write_text(soup.get_text("\n", strip=True) or "(متنی یافت نشد)", encoding="utf-8-sig")
    return out


def ocr_lang() -> str:
    """fas+eng when Persian data exists in ./tessdata, else whatever is available."""
    have = {p.stem for p in TESSDATA_DIR.glob("*.traineddata")}
    langs = [l for l in ("fas", "eng") if l in have]
    return "+".join(langs) or "eng"


def _searchable_pdf(src: Path, out: Path) -> Path:
    """Render one bounded RGB page at a time (or load images via Pillow w/ EXIF transpose) and add Tesseract's invisible text layer."""
    import pymupdf
    from PIL import Image
    from utils.job_queue import checkpoint

    language = ocr_lang()
    if kind_of(src) == "image":
        checkpoint()
        with Image.open(src) as im:
            rgb = _to_rgb_white_bg(im)
        if max(rgb.size) > 3200:
            rgb.thumbnail((3200, 3200), Image.Resampling.LANCZOS)
        pix = pymupdf.Pixmap(pymupdf.csRGB, rgb.width, rgb.height, rgb.tobytes(), False)
        data = pix.pdfocr_tobytes(language=language, tessdata=str(TESSDATA_DIR))
        with pymupdf.open(stream=data, filetype="pdf") as layer:
            layer.save(out, garbage=3, deflate=True)
        return out
    with pymupdf.open(src) as document, pymupdf.open() as result:
        if document.needs_pass or not 1 <= document.page_count <= PDF_IMAGE_LIMIT:
            raise Unsupported('ocr_page_limit')
        for page in document:
            checkpoint()
            rect = page.rect
            if rect.is_empty or rect.is_infinite:
                raise Unsupported('invalid_page')
            dpi = min(250, int(72 * 3200 / max(rect.width, rect.height)))
            if dpi < 1:
                raise Unsupported('oversized_page')
            pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
            data = pix.pdfocr_tobytes(language=language, tessdata=str(TESSDATA_DIR))
            with pymupdf.open(stream=data, filetype='pdf') as layer:
                result.insert_pdf(layer)
        result.save(out, garbage=3, deflate=True)
    return out


def _preprocess_ocr_image(pil_im):
    """Upscale small images, auto-invert dark-mode screenshots, gently deskew, and pad for Persian/English OCR."""
    import cv2
    import numpy as np
    from PIL import Image, ImageOps

    gray_im = _to_rgb_white_bg(pil_im).convert("L")
    if max(gray_im.size) < 1200:
        gray_im = gray_im.resize((gray_im.width * 2, gray_im.height * 2), Image.Resampling.BICUBIC)
    arr = np.array(gray_im)
    # Tesseract 4.x/5.x requires dark text on light background (tesseract-ocr.github.io/tessdoc/ImproveQuality.html)
    if float(arr.mean()) < 120.0:
        arr = cv2.bitwise_not(arr)
    arr = np.array(ImageOps.autocontrast(Image.fromarray(arr)))
    try:
        inv = cv2.bitwise_not(arr)
        _, thresh = cv2.threshold(inv, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        coords = np.column_stack(np.where(thresh > 0))
        if len(coords) > 100:
            angle = cv2.minAreaRect(coords)[-1]
            if angle < -45:
                angle = -(90 + angle)
            else:
                angle = -angle
            if 0.5 <= abs(angle) <= 12.0:
                h, w = arr.shape[:2]
                m = cv2.getRotationMatrix2D((w // 2, h // 2), angle, 1.0)
                arr = cv2.warpAffine(arr, m, (w, h), flags=cv2.INTER_CUBIC, borderValue=255)
    except Exception:
        pass
    arr = cv2.copyMakeBorder(arr, 16, 16, 16, 16, cv2.BORDER_CONSTANT, value=255)
    return Image.fromarray(arr)


def _alnum_count(text: str) -> int:
    return sum(1 for ch in (text or "") if ch.isalnum())


def ocr_image_to_text(src: Path) -> str:
    """Extract cleaned Persian + English text using hybrid Tesseract LSTM + RapidOCR ONNX."""
    from PIL import Image
    from engines import ocr_rapid

    tess_text = ""
    try:
        import pytesseract

        os.environ["TESSDATA_PREFIX"] = str(TESSDATA_DIR)
        pytesseract.pytesseract.tesseract_cmd = tool("tesseract")
        with Image.open(src) as im:
            prep = _preprocess_ocr_image(im)
            raw = pytesseract.image_to_string(prep, lang=ocr_lang(), config="--oem 1 --psm 3", timeout=60)
        tess_text = normalize_persian(raw).strip()
    except Exception:
        tess_text = ""

    # RapidOCR ONNX excels at screenshots, Latin/UI text, digits, and rotated layouts;
    # keep Tesseract primary when Persian/Arabic script is cleanly recognized.
    has_persian = bool(re.search(r"[\u0600-\u06FF]", tess_text))
    if (not tess_text or (not has_persian and _alnum_count(tess_text) < 24)) and ocr_rapid.is_available():
        rapid_text, rapid_conf = ocr_rapid.extract_text(src, min_score=0.55)
        rapid_clean = normalize_persian(rapid_text).strip()
        if rapid_clean and (
            not tess_text
            or (rapid_conf >= 0.72 and _alnum_count(rapid_clean) > _alnum_count(tess_text))
        ):
            return rapid_clean

    if not tess_text and not TOOLS.get("tesseract"):
        raise ToolMissing("tesseract")
    return tess_text


def _image_to_word(src: Path, out: Path) -> Path:
    from docx import Document
    from docx.oxml import OxmlElement

    text = ocr_image_to_text(src)
    doc = Document()
    for line in (text.strip() or "(متنی شناسایی نشد)").splitlines():
        p = doc.add_paragraph(line)
        if re.search(r"[\u0600-\u06FF]", line):
            p._p.get_or_add_pPr().append(OxmlElement("w:bidi"))
            p.alignment = 2
    doc.save(out)
    return out


def _image_to_txt(src: Path, out: Path) -> Path:
    text = ocr_image_to_text(src)
    out.write_text(text or "(متنی شناسایی نشد)", encoding="utf-8-sig")
    return out


# ---------- external tools ----------

_soffice_lock: asyncio.Lock | None = None


async def _soffice(src: Path, outdir: Path, fmt: str, *, infilter: str | None = None) -> Path:
    """LibreOffice headless convert (single instance, private profile inside ./temp)."""
    global _soffice_lock
    if _soffice_lock is None:
        _soffice_lock = asyncio.Lock()
    profile = (outdir / "_lo_profile").resolve()
    cmd = [tool("soffice"), f"-env:UserInstallation={profile.as_uri()}", "--headless", "--norestore"]
    if infilter:
        cmd.append(f"--infilter={infilter}")
    cmd.extend(["--convert-to", fmt, "--outdir", str(outdir), str(src)])
    try:
        async with _soffice_lock:
            await run_cmd(cmd, timeout=300)
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    ext = fmt.split(":")[0]
    out = outdir / f"{src.stem}.{ext}"
    if not out.exists():
        # LibreOffice sometimes picks .htm or slightly adjusted case; escape [] in stem
        matches = list(outdir.glob(f"{glob.escape(src.stem)}.*"))
        if matches:
            return matches[0]
        raise RuntimeError("LibreOffice produced no output")
    return out


async def _ffmpeg(args: list[str]) -> None:
    await run_cmd(
        [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(settings.ffmpeg_threads), *args],
        timeout=600,
    )


async def _check_media_duration(src: Path) -> None:
    info = await run_blocking(probe_media, src)
    if info is not None and info.duration > MAX_MEDIA_SECONDS:
        raise ValueError(f"media_too_long:{int(info.duration)}")


async def to_mp3(src: Path, outdir: Path) -> Path:
    out = outdir / f"{src.stem}.mp3"
    await _ffmpeg(["-i", str(src), "-vn", "-map_metadata", "0", "-codec:a", "libmp3lame", "-q:a", "2", str(out)])
    return out


async def to_audio(src: Path, outdir: Path, fmt: str = "mp3") -> Path:
    info = await run_blocking(probe_media, src)
    if info is not None and not info.has_audio:
        raise RuntimeError("Output file does not contain any stream")
    if info is not None and info.duration > MAX_MEDIA_SECONDS:
        raise ValueError(f"media_too_long:{int(info.duration)}")
    f = (fmt or "mp3").lower()
    if f == "mp3":
        return await to_mp3(src, outdir)
    if f == "ogg":
        # Telegram-native Voice Bubble profile (mono 48kHz Opus VoIP)
        out = outdir / f"{src.stem}.ogg"
        await _ffmpeg(["-i", str(src), "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "64k", "-application", "voip", str(out)])
        return out
    if f == "opus":
        out = outdir / f"{src.stem}.opus"
        await _ffmpeg(["-i", str(src), "-vn", "-map_metadata", "0", "-c:a", "libopus", "-b:a", "96k", str(out)])
        return out
    if f == "wav":
        out = outdir / f"{src.stem}.wav"
        await _ffmpeg(["-i", str(src), "-vn", "-c:a", "pcm_s16le", str(out)])
        return out
    if f == "m4a":
        out = outdir / f"{src.stem}.m4a"
        await _ffmpeg(["-i", str(src), "-vn", "-map_metadata", "0", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)])
        return out
    if f == "aac":
        out = outdir / f"{src.stem}.aac"
        await _ffmpeg(["-i", str(src), "-vn", "-c:a", "aac", "-b:a", "128k", "-f", "adts", str(out)])
        return out
    if f == "flac":
        out = outdir / f"{src.stem}.flac"
        await _ffmpeg(["-i", str(src), "-vn", "-map_metadata", "0", "-c:a", "flac", str(out)])
        return out
    raise Unsupported(f"audio->{f}")


async def to_mp4(src: Path, outdir: Path) -> Path:
    await _check_media_duration(src)
    out = outdir / f"{src.stem}.mp4"
    await _ffmpeg(["-i", str(src), "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast",
                   "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(out)])
    return out


async def to_video(src: Path, outdir: Path, fmt: str = "mp4") -> Path:
    f = (fmt or "mp4").lower()
    if f == "mp4":
        return await to_mp4(src, outdir)
    await _check_media_duration(src)
    if f == "mkv":
        out = outdir / f"{src.stem}.mkv"
        await _ffmpeg(["-i", str(src), "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast",
                       "-crf", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)])
        return out
    if f == "mov":
        out = outdir / f"{src.stem}.mov"
        await _ffmpeg(["-i", str(src), "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast",
                       "-crf", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(out)])
        return out
    if f == "webm":
        out = outdir / f"{src.stem}.webm"
        await _ffmpeg(["-i", str(src), "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libvpx", "-b:v", "1M",
                       "-deadline", "realtime", "-cpu-used", "4", "-c:a", "libopus", "-b:a", "96k", str(out)])
        return out
    if f == "avi":
        out = outdir / f"{src.stem}.avi"
        await _ffmpeg(["-i", str(src), "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "mpeg4", "-q:v", "5",
                       "-c:a", "libmp3lame", "-b:a", "128k", str(out)])
        return out
    raise Unsupported(f"video->{f}")


async def to_gif(src: Path, outdir: Path) -> Path:
    out = outdir / f"{src.stem}.gif"
    vf = (
        "fps=12,scale=480:-1:flags=lanczos,"
        "split[a][b];"
        "[a]palettegen=stats_mode=diff[p];"
        "[b][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle"
    )
    await _ffmpeg(["-t", "10", "-i", str(src), "-vf", vf, str(out)])
    return out


async def to_video_sticker(src: Path, outdir: Path) -> Path:
    """Produce a real silent VP9 sticker, then verify Telegram's physical limits."""
    out = outdir / f"{src.stem}_sticker.webm"
    for fps, bitrate, crf in ((30, 480, 34), (24, 350, 40), (20, 240, 46), (15, 150, 52)):
        await _ffmpeg([
            "-i", str(src), "-t", "2.9", "-an", "-sn", "-map_metadata", "-1",
            "-vf", f"fps={fps},scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1",
            "-c:v", "libvpx-vp9", "-b:v", f"{bitrate}k", "-crf", str(crf),
            "-deadline", "good", "-cpu-used", "4", "-row-mt", "1", "-pix_fmt", "yuv420p", str(out),
        ])
        info = await run_blocking(probe_media, out)
        if (out.stat().st_size <= 256 * 1024 and info and info.video_codec == "vp9"
                and not info.has_audio and 0 < info.duration <= 3 and (info.width, info.height) == (512, 512)):
            return out
    out.unlink(missing_ok=True)
    raise ValueError("حجم استیکر مناسب نشد؛ ویدیوی کوتاه‌تر و ساده‌تری بفرستید.")


async def video_frame(src: Path, outdir: Path, fmt: str | None = None) -> Path:
    raw_png = outdir / f"{src.stem}.png"
    await _ffmpeg(["-i", str(src), "-frames:v", "1", str(raw_png)])
    choice = (fmt or "png").lower()
    if choice != "png":
        out = await run_blocking(_image_to_image, raw_png, outdir, choice)
        raw_png.unlink(missing_ok=True)
        return out
    return raw_png


# ---------- dispatcher ----------

def _normalize_target(target: str, subfmt: str | None = None) -> tuple[str, str | None]:
    """Normalize both new flat target keys and legacy category aliases ('word'/'image'/'video')."""
    t = (target or "").lower()
    sf = (subfmt or "").lower() or None
    if t == "word":
        return "docx", None
    if t == "video":
        return sf or "mp4", None
    if t == "image":
        return sf or "image_auto", None
    if t == "mp3" and sf in AUDIO_TARGETS:
        return sf, None
    return t, sf


async def convert(target: str, src: Path, outdir: Path, subfmt: str | None = None) -> list[Path]:
    """Convert `src` into any of the 31 supported target formats (also honors legacy aliases)."""
    outdir.mkdir(parents=True, exist_ok=True)
    kind = kind_of(src)
    if kind is None:
        raise Unsupported("unknown input type")
    eff, _ = _normalize_target(target, subfmt)
    t = run_blocking
    if eff == 'ocr_pdf':
        if kind not in ('pdf', 'image'):
            raise Unsupported('ocr_input')
        return [await t(_searchable_pdf, src, outdir / f'{src.stem}_searchable.pdf')]

    # 1. PDF target (compression lives exclusively in Archiver -> Smart Compression)
    if eff == "pdf":
        if kind == "image":
            return [await t(_image_to_pdf, src, outdir / f"{src.stem}.pdf")]
        if src.suffix.lower() in (".txt", ".log"):
            return [await t(_plain_text_to_pdf, src, outdir / f"{src.stem}.pdf")]
        if kind in ("word", "text", "sheet", "slides"):
            return [await _soffice(src, outdir, "pdf")]

    # 2. DOCX (Word) target
    elif eff == "docx":
        if kind == "pdf":
            return [await t(_pdf_to_word, src, outdir / f"{src.stem}.docx")]
        if kind == "image":
            return [await t(_image_to_word, src, outdir / f"{src.stem}.docx")]
        if src.suffix.lower() in (".txt", ".md", ".log"):
            return [await t(_text_or_md_to_docx, src, outdir / f"{src.stem}.docx")]
        if kind == "text" or (kind == "word" and src.suffix.lower() != ".docx"):
            return [await _soffice(src, outdir, "docx")]

    # 3. TXT target
    elif eff == "txt":
        if kind == "pdf":
            return [await t(_pdf_to_txt, src, outdir / f"{src.stem}.txt")]
        if kind == "image":
            return [await t(_image_to_txt, src, outdir / f"{src.stem}.txt")]
        if kind == "word" and src.suffix.lower() == ".docx":
            return [await t(_docx_to_txt, src, outdir / f"{src.stem}.txt")]
        if src.suffix.lower() in (".html", ".htm"):
            return [await t(_html_to_txt, src, outdir / f"{src.stem}.txt")]
        if kind in ("word", "text", "sheet", "slides"):
            return [await _soffice(src, outdir, "txt")]

    # 4. Markdown (MD) target
    elif eff == "md":
        if kind == "pdf":
            return [await t(_pdf_to_md, src, outdir / f"{src.stem}.md")]
        if kind == "word" and src.suffix.lower() == ".docx":
            return [await t(_docx_to_md, src, outdir / f"{src.stem}.md")]
        if src.suffix.lower() in (".html", ".htm"):
            txt = await t(_html_to_txt, src, outdir / f"{src.stem}.md")
            return [txt]
        if kind == "text":
            out = outdir / f"{src.stem}.md"
            text_data = await t(_read_text_auto, src)
            await t(out.write_text, text_data, encoding="utf-8")
            return [out]

    # 5. HTML target
    elif eff == "html":
        if kind == "text":
            return [await t(_text_to_html, src, outdir / f"{src.stem}.html")]
        if kind in ("word", "sheet", "slides"):
            return [await _soffice(src, outdir, "html")]
        if kind == "pdf":
            return [await t(_pdf_to_html, src, outdir / f"{src.stem}.html")]

    # 6. RTF / XLSX / CSV / PPTX targets (LibreOffice)
    elif eff == "rtf":
        if kind in ("word", "text"):
            return [await _soffice(src, outdir, "rtf")]
    elif eff == "xlsx":
        if kind == "sheet" or src.suffix.lower() in (".html", ".htm", ".csv"):
            return [await _soffice(src, outdir, "xlsx")]
    elif eff == "csv":
        if kind == "sheet":
            return [await _soffice(src, outdir, "csv")]
    elif eff == "pptx":
        if kind == "slides":
            return [await _soffice(src, outdir, "pptx")]
        if kind == "pdf":
            return [await _soffice(src, outdir, "pptx", infilter="impress_pdf_import")]

    # 7. Individual Image targets (+ legacy 'image_auto')
    elif eff == "image_auto" or eff in IMAGE_TARGETS:
        img_fmt = None if eff == "image_auto" else eff
        if kind == "image":
            return [await t(_image_to_image, src, outdir, img_fmt)]
        if kind == "pdf":
            return await t(_pdf_to_images, src, outdir, PDF_IMAGE_LIMIT, img_fmt or "png")
        if kind == "video":
            return [await video_frame(src, outdir, img_fmt or "png")]
        if kind in ("word", "text", "sheet", "slides"):
            tmp_pdf_dir = outdir / "_tmp_pdf"
            try:
                pdf_tmp, = await convert("pdf", src, tmp_pdf_dir)
                return await t(_pdf_to_images, pdf_tmp, outdir, PDF_IMAGE_LIMIT, img_fmt or "png")
            finally:
                shutil.rmtree(tmp_pdf_dir, ignore_errors=True)

    # 8. Individual Audio targets
    elif eff in AUDIO_TARGETS:
        if kind in ("audio", "video"):
            return [await to_audio(src, outdir, eff)]

    # 9. GIF target
    elif eff == "gif":
        if kind in ("image", "video"):
            return [await to_gif(src, outdir)]

    elif eff == "video_sticker":
        if kind == "video":
            return [await to_video_sticker(src, outdir)]

    # 10. Individual Video targets
    elif eff in VIDEO_TARGETS:
        if kind == "video":
            return [await to_video(src, outdir, eff)]

    raise Unsupported(f"{kind}->{target}")


def output_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if path.stem.endswith("_sticker") and ext in (".webp", ".webm"):
        return "sticker"
    if ext == ".gif":
        return "animation"
    if ext == ".ogg":
        return "voice"
    if ext in (".mp3", ".m4a", ".wav", ".flac", ".aac", ".opus"):
        return "audio"
    if ext == ".mp4":
        return "video"
    return "document"

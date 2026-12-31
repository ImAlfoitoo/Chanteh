"""Web & Site Optimization backend (Core Web Vitals): WebP/AVIF/JPEG/PNG, responsive resize, HTML/CSS/JS/SVG/JSON minification, batch bundles, and speed metrics."""
from __future__ import annotations

import asyncio
import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from core.config import settings, tool
from utils.proc import run_cmd

NAME = "web_optimizer"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".jfif"}
WEB_CODE_EXTS = {".css", ".js", ".html", ".htm", ".svg", ".json", ".xml"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".opus", ".aac"}

# Image output formats
FMT_LABELS: dict[str, str] = {
    "webp": "WebP (پیشنهادی وب)",
    "avif": "AVIF (فوق‌سبک مدرن)",
    "jpeg": "JPEG پیشرونده (78%)",
    "png": "PNG بهینه (حفظ شفافیت)",
}

# Responsive width presets (pixels; 0 = keep original)
WIDTH_PRESETS: dict[int, str] = {
    0: "اصلی",
    1920: "1920px",
    1280: "1280px",
    768: "768px",
    400: "400px",
}

# Realistic mobile network throughput benchmarks (Lighthouse / Core Web Vitals)
_SPEED_4G_BPS = 1_500_000.0  # 1.5 MB/s (~12 Mbps 4G)
_SPEED_3G_BPS = 400_000.0    # 400 KB/s (~3.2 Mbps Slow 3G)


@dataclass(frozen=True)
class WebOptResult:
    out_path: Path
    orig_bytes: int
    new_bytes: int
    saved_bytes: int
    saved_pct: float
    note: str
    orig_dims: tuple[int, int] | None = None
    new_dims: tuple[int, int] | None = None
    load_4g_before_ms: int = 0
    load_4g_after_ms: int = 0
    load_3g_before_ms: int = 0
    load_3g_after_ms: int = 0
    speedup_x: float = 1.0
    html_snippet: str = ""
    effective_format: str = ""


def calc_speed_metrics(orig_bytes: int, new_bytes: int) -> dict[str, float | int]:
    """Compute size reduction & Core Web Vitals transfer-time savings on 4G and Slow 3G."""
    orig = max(0, int(orig_bytes))
    new = max(0, int(new_bytes))
    saved = max(0, orig - new)
    pct = round((saved / orig) * 100.0, 1) if orig > 0 else 0.0
    t4_before = int(round((orig / _SPEED_4G_BPS) * 1000))
    t4_after = int(round((new / _SPEED_4G_BPS) * 1000))
    t3_before = int(round((orig / _SPEED_3G_BPS) * 1000))
    t3_after = int(round((new / _SPEED_3G_BPS) * 1000))
    speedup = round(orig / new, 2) if new > 0 and orig > 0 else 1.0
    return {
        "orig_bytes": orig,
        "new_bytes": new,
        "saved_bytes": saved,
        "saved_pct": pct,
        "load_4g_before_ms": t4_before,
        "load_4g_after_ms": t4_after,
        "load_3g_before_ms": t3_before,
        "load_3g_after_ms": t3_after,
        "speedup_x": speedup,
    }


def format_ms(ms: int) -> str:
    if ms >= 1000:
        return f"{ms / 1000:.2f}s"
    return f"{ms}ms"


def build_responsive_img_snippet(filename: str, width: int, height: int) -> str:
    """Return a CLS-safe, lazy-loaded HTML <img> tag ready for modern websites."""
    safe_name = filename.replace('"', "").replace("<", "").replace(">", "")
    return f'<img src="/assets/{safe_name}" width="{width}" height="{height}" loading="lazy" decoding="async" alt="">'


# ---------- Safe Web Code Minifiers (CSS / HTML / SVG / JS / JSON / XML) ----------

def _minify_css(raw: str) -> str:
    # Preserve calc() spaces around +/- while collapsing everything else cleanly
    s = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s*([{:;,>~}])\s*", r"\1", s)
    s = re.sub(r";}", "}", s)
    return s.strip()


def _minify_html(raw: str) -> str:
    """Minify HTML while protecting <pre>, <code>, <textarea>, <script>, and <style> contents."""
    protected: list[str] = []

    def _stash(match: re.Match) -> str:
        idx = len(protected)
        tag = match.group(1).lower()
        body = match.group(0)
        if tag == "style":
            inner = match.group(2)
            body = f"<style>{_minify_css(inner)}</style>"
        protected.append(body)
        return f"__CHANTEH_PROTECT_{idx}__"

    s = re.sub(
        r"<(pre|code|textarea|script|style)\b[^>]*>(.*?)</\1>",
        _stash,
        raw,
        flags=re.I | re.S,
    )
    # Remove standard HTML comments but keep IE conditional comments <!--[if ...]>
    s = re.sub(r"<!--(?!\[if).*?-->", "", s, flags=re.S)
    s = re.sub(r">\s+<", "><", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = "\n".join(ln.strip() for ln in s.splitlines() if ln.strip())
    for idx, original in enumerate(protected):
        s = s.replace(f"__CHANTEH_PROTECT_{idx}__", original)
    return s.strip()


def _minify_svg(raw: str) -> str:
    """Optimize SVG safely: strip comments, editor metadata & dead whitespace while preserving viewBox & paths."""
    s = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    s = re.sub(r"<metadata\b[^>]*>.*?</metadata>", "", s, flags=re.I | re.S)
    s = re.sub(r"\s+(?:inkscape|sodipodi):[a-zA-Z0-9_-]+=\"[^\"]*\"", "", s)
    s = re.sub(r">\s+<", "><", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return "\n".join(ln.strip() for ln in s.splitlines() if ln.strip()).strip()


def _minify_js(raw: str) -> str:
    """String-aware safe JS minifier: strips block/line comments and dead whitespace without corrupting URLs or literals."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str: str | None = None
    while i < n:
        ch = raw[i]
        nxt = raw[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        # Block comment /* ... */
        if ch == "/" and nxt == "*":
            end = raw.find("*/", i + 2)
            if end == -1:
                break
            i = end + 2
            out.append(" ")
            continue
        # Line comment // ... (safe because strings including https:// are handled above)
        if ch == "/" and nxt == "/":
            nl = raw.find("\n", i + 2)
            if nl == -1:
                break
            i = nl
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    lines = []
    for ln in cleaned.splitlines():
        st = re.sub(r"[ \t]{2,}", " ", ln.strip())
        if st:
            lines.append(st)
    return "\n".join(lines).strip()


def _minify_web_code_blocking(src: Path, out: Path) -> tuple[Path, str]:
    ext = src.suffix.lower()
    raw = src.read_text(encoding="utf-8", errors="replace")
    if ext == ".json":
        try:
            minified = json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))
            out.write_text(minified, encoding="utf-8")
            return out, "فشرده‌سازی استاندارد JSON (حذف فضاهای اضافه برای API و وب)"
        except Exception:
            pass
    if ext == ".css":
        out.write_text(_minify_css(raw), encoding="utf-8")
        return out, "فشرده‌سازی CSS (حذف کامنت‌ها و فضاهای اضافی برای Core Web Vitals)"
    if ext in (".html", ".htm"):
        out.write_text(_minify_html(raw), encoding="utf-8")
        return out, "فشرده‌سازی HTML (بهینه‌سازی تگ‌ها و استایل‌های داخلی بدون آسیب به کد)"
    if ext == ".svg":
        out.write_text(_minify_svg(raw), encoding="utf-8")
        return out, "بهینه‌سازی برداری SVG (حذف متادیتای ویرایشگر با حفظ دقیق viewBox)"
    if ext == ".js":
        out.write_text(_minify_js(raw), encoding="utf-8")
        return out, "فشرده‌سازی امن JavaScript (حذف کامنت‌ها و خطوط خالی با حفظ رشته‌ها)"
    # XML or fallback
    s = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    s = re.sub(r">\s+<", "><", s)
    out.write_text("\n".join(ln.strip() for ln in s.splitlines() if ln.strip()), encoding="utf-8")
    return out, f"فشرده‌سازی فایل {ext.lstrip('.').upper()} برای بارگذاری سریع‌تر وب"


# ---------- Image Optimization Engine ----------

def _optimize_png_bytes(data: bytes) -> bytes:
    """Losslessly recompress PNG bytes via native Rust `pyoxipng` (bounded by RAYON_NUM_THREADS)."""
    if not data:
        return data
    try:
        import oxipng

        opt = oxipng.optimize_from_memory(
            data,
            level=3,
            strip=oxipng.StripChunks.safe(),
        )
        return opt if opt and len(opt) < len(data) else data
    except Exception:
        return data


def _optimize_jpeg_bytes(data: bytes) -> bytes:
    """Losslessly optimize JPEG Huffman/progressive scans via native C `mozjpeg`."""
    if not data:
        return data
    try:
        import mozjpeg_lossless_optimization

        opt = mozjpeg_lossless_optimization.optimize(data)
        return opt if opt and len(opt) < len(data) else data
    except Exception:
        return data


def _optimize_image_blocking(
    src: Path,
    outdir: Path,
    preset: str = "webp",
    max_width: int = 1920,
    quality: int | None = None,
) -> tuple[Path, str, tuple[int, int], tuple[int, int], str]:
    """Optimize an image for Core Web Vitals: EXIF transpose + metadata strip + responsive resize + modern codec."""
    from PIL import Image, ImageOps

    fmt = (preset or "webp").lower()
    if fmt not in FMT_LABELS:
        fmt = "webp"

    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        orig_dims = (im.width, im.height)

        if max_width and max_width > 0 and im.width > max_width:
            new_h = max(1, round(im.height * (max_width / im.width)))
            im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)
        new_dims = (im.width, im.height)

        has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)

        if fmt == "avif":
            out = outdir / f"{src.stem}_web.avif"
            q = quality if quality is not None else 62
            try:
                rgb_or_rgba = im.convert("RGBA" if has_alpha else "RGB")
                rgb_or_rgba.save(out, "AVIF", quality=q)
                if out.exists() and out.stat().st_size > 0:
                    return out, f"فرمت فوق‌سبک AVIF (کیفیت {q}% + حذف EXIF)", orig_dims, new_dims, "avif"
            except Exception:
                fmt = "webp"

        if fmt == "webp":
            out = outdir / f"{src.stem}_web.webp"
            q = quality if quality is not None else 80
            rgb_or_rgba = im.convert("RGBA" if has_alpha else "RGB")
            rgb_or_rgba.save(out, "WEBP", quality=q, method=6)
            return out, f"فرمت WebP بهینه‌شده برای وب (کیفیت {q}% + حذف EXIF)", orig_dims, new_dims, "webp"

        if fmt == "png":
            out = outdir / f"{src.stem}_web.png"
            q_buf = io.BytesIO()
            l_buf = io.BytesIO()
            if has_alpha:
                im_q = im.convert("RGBA").quantize(colors=256, method=Image.Quantize.FASTOCTREE)
                im_q.save(q_buf, "PNG", optimize=True, compress_level=9)
                im.convert("RGBA").save(l_buf, "PNG", optimize=True, compress_level=9)
            else:
                im_q = im.convert("RGB").quantize(colors=256)
                im_q.save(q_buf, "PNG", optimize=True, compress_level=9)
                im.convert("RGB").save(l_buf, "PNG", optimize=True, compress_level=9)
            q_bytes = q_buf.getvalue()
            l_bytes = l_buf.getvalue()
            best_bytes = q_bytes if len(q_bytes) <= len(l_bytes) else l_bytes
            best_bytes = _optimize_png_bytes(best_bytes)
            out.write_bytes(best_bytes)
            return out, "PNG بهینه‌شده (oxipng) با حفظ شفافیت و حذف متادیتا", orig_dims, new_dims, "png"

        # Progressive web JPEG
        out = outdir / f"{src.stem}_web.jpg"
        q = quality if quality is not None else 78
        if has_alpha:
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            rgb = bg
        else:
            rgb = im.convert("RGB")
        jpg_buf = io.BytesIO()
        rgb.save(jpg_buf, "JPEG", quality=q, optimize=True, progressive=True)
        out.write_bytes(_optimize_jpeg_bytes(jpg_buf.getvalue()))
        return out, f"JPEG پیشرونده وب (MozJPEG {q}% + حذف EXIF)", orig_dims, new_dims, "jpeg"


def _zip_single_blocking(src: Path, out: Path) -> Path:
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(src, arcname=src.name)
    return out


async def optimize_single(
    src: Path,
    outdir: Path,
    *,
    preset: str = "webp",
    max_width: int = 1920,
    quality: int | None = None,
) -> WebOptResult:
    """Optimize a single image, web code file (HTML/CSS/JS/SVG/JSON/XML), PDF, video, audio, or general asset."""
    outdir.mkdir(parents=True, exist_ok=True)
    orig_bytes = src.stat().st_size
    ext = src.suffix.lower()

    orig_dims: tuple[int, int] | None = None
    new_dims: tuple[int, int] | None = None
    snippet = ""
    eff_fmt = ext.lstrip(".")

    if ext in IMAGE_EXTS:
        out, note, orig_dims, new_dims, eff_fmt = await asyncio.to_thread(
            _optimize_image_blocking, src, outdir, preset, max_width, quality
        )
        snippet = build_responsive_img_snippet(out.name, new_dims[0], new_dims[1])
    elif ext in WEB_CODE_EXTS:
        out = outdir / f"{src.stem}.min{ext}"
        out, note = await asyncio.to_thread(_minify_web_code_blocking, src, out)
    elif ext == ".pdf":
        from modules.converter import service as conv_service

        out, _, _ = await conv_service.compress_pdf(src, outdir / f"{src.stem}_web.pdf")
        note = "PDF بهینه‌شده و کم‌حجم برای دانلود سریع از وب‌سایت"
    elif ext in VIDEO_EXTS:
        out = outdir / f"{src.stem}_web.mp4"
        target_w = max_width if max_width and max_width > 0 else 1280
        ff = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(settings.ffmpeg_threads), "-i", str(src)]
        await run_cmd(
            [
                *ff,
                "-vf", f"scale='trunc(min({target_w},iw)/2)*2':-2",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart", str(out),
            ],
            timeout=900,
        )
        note = "ویدیو MP4 با FastStart (پخش فوری در مرورگر و حجم بهینه)"
        eff_fmt = "mp4"
    elif ext in AUDIO_EXTS:
        out = outdir / f"{src.stem}_web.mp3"
        ff = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(settings.ffmpeg_threads), "-i", str(src)]
        await run_cmd([*ff, "-vn", "-codec:a", "libmp3lame", "-b:a", "96k", str(out)], timeout=600)
        note = "فایل صوتی MP3 سبک (96kbps) مناسب پخش سریع در وب"
        eff_fmt = "mp3"
    else:
        out = outdir / f"{src.stem}_web.zip"
        out = await asyncio.to_thread(_zip_single_blocking, src, out)
        note = "فشرده‌سازی فایل عمومی به آرشیو ZIP بهینه برای دانلود از سایت"
        eff_fmt = "zip"

    new_bytes = out.stat().st_size
    metrics = calc_speed_metrics(orig_bytes, new_bytes)
    return WebOptResult(
        out_path=out,
        orig_bytes=int(metrics["orig_bytes"]),
        new_bytes=int(metrics["new_bytes"]),
        saved_bytes=int(metrics["saved_bytes"]),
        saved_pct=float(metrics["saved_pct"]),
        note=note,
        orig_dims=orig_dims,
        new_dims=new_dims,
        load_4g_before_ms=int(metrics["load_4g_before_ms"]),
        load_4g_after_ms=int(metrics["load_4g_after_ms"]),
        load_3g_before_ms=int(metrics["load_3g_before_ms"]),
        load_3g_after_ms=int(metrics["load_3g_after_ms"]),
        speedup_x=float(metrics["speedup_x"]),
        html_snippet=snippet,
        effective_format=eff_fmt,
    )


def _pack_bundle_blocking(results: list[WebOptResult], bundle_path: Path) -> Path:
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    used_names: dict[str, int] = {}
    snippets: list[str] = []
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for res in results:
            name = res.out_path.name
            key = name.lower()
            if key in used_names:
                used_names[key] += 1
                arc = f"{res.out_path.stem}_{used_names[key]}{res.out_path.suffix}"
            else:
                used_names[key] = 1
                arc = name
            zf.write(res.out_path, arcname=arc)
            if res.html_snippet:
                snippets.append(res.html_snippet)
        if snippets:
            manifest = (
                "<!-- Chanteh Web Optimizer — CLS-Safe Lazy Image Snippets -->\n"
                + "\n".join(snippets)
                + "\n"
            )
            zf.writestr("img_snippets.html", manifest.encode("utf-8"))
    return bundle_path


async def optimize_batch(
    files: list[Path],
    outdir: Path,
    *,
    preset: str = "webp",
    max_width: int = 1920,
) -> tuple[Path, list[WebOptResult], dict[str, float | int]]:
    """Optimize a batch of web assets and package them cleanly into `web_optimized_bundle.zip`."""
    if not files:
        raise ValueError("no files to optimize")
    items_dir = outdir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    results: list[WebOptResult] = []
    for idx, src in enumerate(files, 1):
        sub = items_dir / f"f{idx}"
        res = await optimize_single(src, sub, preset=preset, max_width=max_width)
        results.append(res)
    bundle = await asyncio.to_thread(_pack_bundle_blocking, results, outdir / "web_optimized_bundle.zip")
    total_orig = sum(r.orig_bytes for r in results)
    total_new = sum(r.new_bytes for r in results)
    metrics = calc_speed_metrics(total_orig, total_new)
    return bundle, results, metrics

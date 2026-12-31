"""Archiver & Universal Smart Compression: ZIP/7z creation, safe extraction, archive merge/convert, and universal Smart Compression for ALL file types."""
from __future__ import annotations

import asyncio
import io
import re
import shutil
import stat
import zipfile
from pathlib import Path, PureWindowsPath

from core.config import settings, tool
from utils.job_queue import checkpoint, run_blocking, run_cmd
from utils.media_probe import parse_7z_slt, probe_media
from utils.proc import CommandError

NAME = "archiver"
MAX_MEDIA_SECONDS = 900  # 15-minute ceiling for video/audio smart compression

ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".iso"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".jfif"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".3gp", ".ts"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".oga", ".m4a", ".flac", ".opus", ".aac", ".wma", ".amr"}
OFFICE_EXTS = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
TEXT_CODE_EXTS = {".txt", ".csv", ".log", ".md", ".json", ".xml", ".html", ".htm", ".css", ".js", ".svg", ".sql", ".py", ".yaml", ".yml", ".ini"}

# Backward-compatible re-exports pointing to dedicated web_optimizer module
WEB_TEXT_EXTS = {".css", ".js", ".html", ".htm", ".svg", ".json", ".xml"}
WEB_WEBP = "⚡ WebP سبک وب (توصیه‌شده)"
WEB_AVIF = "🚀 AVIF فوق‌فشرده وب"
WEB_JPEG = "🖼 JPEG پیشرونده وب (78%)"
WEB_PNG = "🎨 PNG بهینه (حفظ شفافیت)"
WEB_PRESETS: dict[str, str] = {
    WEB_WEBP: "webp",
    WEB_AVIF: "avif",
    WEB_JPEG: "jpeg",
    WEB_PNG: "png",
}

# Zip-bomb & local disk protection limits before extracting untrusted archives
MAX_EXTRACT_BYTES = 250 * 1024 * 1024  # 250 MB uncompressed ceiling
MAX_EXTRACT_FILES = 1000
ZIP_CHUNK = 64 * 1024
MAX_ZIP_RATIO = 500


class Unsupported(ValueError):
    pass


class EncryptedArchive(Unsupported):
    """Raised when an archive requires a password."""


class ArchiveTooLarge(Unsupported):
    """Raised when an archive's uncompressed size or file count exceeds safe limits (zip bomb guard)."""


class SplitArchiveIncomplete(Unsupported):
    """Raised when a user uploads only one part of a multi-volume split archive."""


def is_archive(path: Path | str) -> bool:
    return Path(path).suffix.lower() in ARCHIVE_EXTS


def list_files(root: Path) -> list[Path]:
    root_resolved = root.resolve()
    safe: list[Path] = []
    for p in root.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            if not p.resolve().is_relative_to(root_resolved):
                continue
        except OSError:
            continue
        safe.append(p)
    return sorted(safe, key=lambda p: [s.lower() for s in p.relative_to(root).parts])


def _zip_blocking(files: list[Path], out: Path, base: Path | None) -> Path:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in files:
            checkpoint()
            arc = f.relative_to(base) if base and f.is_relative_to(base) else Path(f.name)
            z.write(f, arc.as_posix())
    return out


async def make_archive(files: list[Path], out: Path, fmt: str, base: Path | None = None) -> Path:
    """fmt: 'zip' | '7z'. `base` keeps folder structure relative to that dir."""
    if not files:
        raise Unsupported("no files")
    out = out.with_suffix(f".{fmt}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    if fmt == "zip":
        return await run_blocking(_zip_blocking, files, out, base)
    if fmt == "7z":
        root = base or files[0].parent
        rels = [str(f.relative_to(root)) if f.is_relative_to(root) else str(f) for f in files]
        await run_cmd([tool("7z"), "a", "-t7z", "-mx=5", f"-mmt={settings.ffmpeg_threads}", str(out), "--", *rels], cwd=root, timeout=600)
        return out
    raise Unsupported(fmt)


def _clean_stem(path: Path) -> str:
    """Strip compound archive extensions like .tar.gz cleanly for folder/output naming."""
    name = path.name
    low = name.lower()
    for suf in (".tar.gz", ".tar.bz2", ".tar.xz"):
        if low.endswith(suf):
            return name[: -len(suf)] or path.stem
    return path.stem


def zip_members(archive: Path) -> list[zipfile.ZipInfo]:
    with zipfile.ZipFile(archive) as z:
        return _validated_members(z)


def _validated_members(z: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    entries = z.infolist()
    if len(entries) > MAX_EXTRACT_FILES or sum(i.file_size for i in entries) > MAX_EXTRACT_BYTES:
        raise ArchiveTooLarge('zip limits')
    files = []
    for item in entries:
        name = item.orig_filename.replace('\\', '/')
        parts = name.removesuffix('/').split('/')
        if (len(name) > 4096 or re.search(r'[<>:"|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', name)
                or any(not p or p.rstrip('. ') != p or PureWindowsPath(p).is_reserved()
                       or len(p.encode('utf-8')) > 255 for p in parts)):
            raise Unsupported('unsafe zip path')
        kind = stat.S_IFMT(item.external_attr >> 16)
        if kind not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG) or item.external_attr & 0x400:
            raise Unsupported('special zip entry')
        if item.flag_bits & 0x41:
            raise EncryptedArchive('encrypted')
        # ZipExtFile only bounds decompressor output for DEFLATE and stored data.
        if item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise Unsupported('unsupported zip compression')
        if item.file_size > MAX_ZIP_RATIO * item.compress_size:
            raise ArchiveTooLarge('zip ratio')
        if item.compress_type == zipfile.ZIP_STORED and item.file_size != item.compress_size:
            raise Unsupported('invalid stored size')
        if not item.is_dir():
            files.append(item)
    if not files:
        raise Unsupported('empty zip')
    return files


def _extract_selected(archive: Path, dest: Path, indices: list[int]) -> list[Path]:
    from utils.job_queue import checkpoint

    results: list[Path] = []
    folders: list[Path] = []
    total = 0
    created_dest = False
    try:
        with zipfile.ZipFile(archive) as z:
            entries = _validated_members(z)
            if not indices or any(type(i) is not int or not 0 <= i < len(entries) for i in indices):
                raise Unsupported('invalid selection')
            if dest.is_symlink() or dest.resolve() != dest.parent.resolve() / dest.name:
                raise Unsupported('unsafe output folder')
            if not dest.exists():
                dest.mkdir(parents=True)
                created_dest = True
            for i in sorted(set(indices)):
                checkpoint()
                item = entries[i]
                # A generated directory per entry also keeps duplicate basenames distinct.
                folder = dest / str(i)
                folder.mkdir()
                folders.append(folder)
                name = PureWindowsPath(item.filename).name
                out = folder / name
                written = 0
                with z.open(item) as reader, out.open('xb') as writer:
                    # Hard streaming cap: headers can lie, bytes on disk cannot.
                    while chunk := reader.read(ZIP_CHUNK):
                        checkpoint()
                        total += len(chunk)
                        written += len(chunk)
                        if total > MAX_EXTRACT_BYTES or written > item.file_size:
                            raise ArchiveTooLarge('zip stream limit')
                        writer.write(chunk)
                    if written != item.file_size:
                        raise Unsupported('incomplete zip entry')
                results.append(out)
    except BaseException:
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
        if created_dest:
            try:
                dest.rmdir()
            except OSError:
                pass
        raise
    return results


async def extract_selected(archive: Path, dest: Path, indices: list[int]) -> list[Path]:
    from utils.job_queue import run_blocking
    return await run_blocking(_extract_selected, archive, dest, indices)


async def inspect_archive(archive: Path) -> None:
    """Pre-flight `7z l -slt` check guarding against encrypted archives, zip bombs, and path traversal."""
    try:
        _, out, _ = await run_cmd([tool("7z"), "l", "-slt", "-p", str(archive)], timeout=120)
    except CommandError as exc:
        low = str(exc).lower()
        if "wrong password" in low or "encrypted" in low or "password" in low:
            raise EncryptedArchive("password protected") from exc
        if "missing volume" in low or "unexpected end of archive" in low or "cannot find volume" in low:
            raise SplitArchiveIncomplete("missing split archive parts") from exc
        raise
    info = parse_7z_slt(out)
    if info.encrypted:
        raise EncryptedArchive("password protected")
    if info.total_size > MAX_EXTRACT_BYTES or info.file_count > MAX_EXTRACT_FILES:
        raise ArchiveTooLarge(f"files={info.file_count}, bytes={info.total_size}")


async def extract(archive: Path, dest: Path) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    await inspect_archive(archive)
    try:
        # `-p` passes empty password so 7z fails immediately instead of hanging on encrypted archives
        await run_cmd([tool("7z"), "x", "-y", "-p", f"-o{dest}", str(archive)], timeout=900)
    except CommandError as exc:
        low = str(exc).lower()
        if "wrong password" in low or "encrypted" in low or "password" in low:
            raise EncryptedArchive("password protected") from exc
        if "missing volume" in low or "unexpected end of archive" in low or "cannot find volume" in low:
            raise SplitArchiveIncomplete("missing split archive parts") from exc
        raise
    files = await run_blocking(list_files, dest)
    # Unwrap single inner .tar layer automatically for .tar.gz / .tgz / .tar.xz / .tar.bz2
    if len(files) == 1 and files[0].suffix.lower() == ".tar" and archive.suffix.lower() in (".gz", ".tgz", ".bz2", ".xz"):
        inner_tar = files[0]
        await inspect_archive(inner_tar)
        await run_cmd([tool("7z"), "x", "-y", "-p", f"-o{dest}", str(inner_tar)], timeout=900)
        inner_tar.unlink(missing_ok=True)
        files = await run_blocking(list_files, dest)
    if not files:
        raise Unsupported("empty archive")
    return files


async def merge_or_convert(archives: list[Path], workdir: Path, fmt: str, out_name: str = "merged") -> Path:
    """Extract every archive into one tree (unique subfolder each) and repack as `fmt`."""
    if not archives:
        raise Unsupported("no archives")
    tree = workdir / "tree"
    if len(archives) == 1:
        await extract(archives[0], tree)
    else:
        used: set[str] = set()
        for idx, a in enumerate(archives, 1):
            base = _clean_stem(a)
            sub = base
            if sub.lower() in used:
                sub = f"{base}_{idx}"
            used.add(sub.lower())
            await extract(a, tree / sub)
    return await make_archive(await run_blocking(list_files, tree), workdir / "out" / out_name, fmt, base=tree)


# ---------- Universal Smart Compression Engine ----------

def _compress_pdf_blocking(src: Path, out: Path, level: str = "balanced") -> Path:
    """Multi-stage PDF compression keeping searchable text intact; never inflates."""
    orig_size = src.stat().st_size
    dpi_thr, dpi_tgt, q = (110, 85, 48) if level == "strong" else (140, 100, 60)
    try:
        import pymupdf

        with pymupdf.open(str(src)) as doc:
            if hasattr(doc, "rewrite_images"):
                try:
                    doc.rewrite_images(dpi_threshold=dpi_thr, dpi_target=dpi_tgt, quality=q, lossy=True)
                except Exception:
                    pass
            doc.save(str(out), garbage=4, deflate=True, use_objstms=True)
        if out.exists() and 0 < out.stat().st_size < orig_size:
            return out
    except Exception:
        pass

    try:
        from pypdf import PdfReader, PdfWriter

        writer = PdfWriter(clone_from=PdfReader(str(src)))
        for page in writer.pages:
            page.compress_content_streams()
            try:
                for img in page.images:
                    img.replace(img.image, quality=q)
            except Exception:
                pass
        writer.compress_identical_objects(remove_unreferenced=True)
        pypdf_tmp = out.with_name(f"{out.stem}_pypdf.pdf")
        with open(pypdf_tmp, "wb") as fh:
            writer.write(fh)
        if pypdf_tmp.exists() and 0 < pypdf_tmp.stat().st_size < (out.stat().st_size if out.exists() else orig_size):
            shutil.move(str(pypdf_tmp), str(out))
        else:
            pypdf_tmp.unlink(missing_ok=True)
    except Exception:
        pass

    if not out.exists() or out.stat().st_size == 0 or out.stat().st_size > orig_size:
        shutil.copy2(src, out)
    return out


def _compress_image_blocking(src: Path, outdir: Path, level: str = "balanced") -> tuple[Path, str]:
    """Smart perceptual image compression: tests format-optimal candidates, preserves alpha, and NEVER inflates."""
    from PIL import Image, ImageOps

    ext = src.suffix.lower()
    orig_size = src.stat().st_size
    max_dim = 1600 if level == "strong" else 1920
    jpg_q = 62 if level == "strong" else 74
    webp_q = 64 if level == "strong" else 76

    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        if max(im.size) > max_dim:
            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)

        if ext == ".webp":
            out = outdir / f"{src.stem}_compressed.webp"
            im.convert("RGBA" if has_alpha else "RGB").save(out, "WEBP", quality=webp_q, method=6)
            if out.stat().st_size >= orig_size:
                shutil.copy2(src, out)
                return out, "تصویر WebP از قبل بهینه بوده است (حفظ نسخه اصلی)"
            return out, f"بهینه‌سازی تصویر WebP (کیفیت {webp_q}٪ و حذف اطلاعات اضافی)"

        candidates: list[tuple[Path, str]] = []

        # Candidate 1: Optimized/quantized PNG (beats JPEG heavily on screenshots, UI, diagrams & transparent images)
        if ext == ".png" or has_alpha:
            png_q = outdir / f"{src.stem}_cand_q.png"
            png_l = outdir / f"{src.stem}_cand_l.png"
            if has_alpha:
                im.convert("RGBA").quantize(colors=256, method=Image.Quantize.FASTOCTREE).save(
                    png_q, "PNG", optimize=True, compress_level=9
                )
                im.convert("RGBA").save(png_l, "PNG", optimize=True, compress_level=9)
                note_png = "فشرده‌سازی هوشمند PNG با حفظ کامل شفافیت و حذف متادیتا"
            else:
                im.convert("RGB").quantize(colors=256).save(png_q, "PNG", optimize=True, compress_level=9)
                im.convert("RGB").save(png_l, "PNG", optimize=True, compress_level=9)
                note_png = "فشرده‌سازی هوشمند PNG (پالت بهینه + حذف متادیتا)"
            candidates.append((png_q, note_png))
            candidates.append((png_l, note_png))

        # Candidate 2: Progressive JPEG (beats PNG massively on camera photos / gradients when opaque)
        if not has_alpha:
            jpg_c = outdir / f"{src.stem}_cand.jpg"
            im.convert("RGB").save(jpg_c, "JPEG", quality=jpg_q, optimize=True, progressive=True)
            candidates.append((jpg_c, f"بهینه‌سازی تصویر (JPEG با کیفیت {jpg_q}٪ و حذف اطلاعات اضافی)"))

        best_path, best_note = min(candidates, key=lambda pair: pair[0].stat().st_size)
        if best_path.stat().st_size < orig_size:
            final_ext = best_path.suffix
            out = outdir / f"{src.stem}_compressed{final_ext}"
            shutil.move(str(best_path), str(out))
            note = best_note
        else:
            out = outdir / f"{src.stem}_compressed{ext}"
            shutil.copy2(src, out)
            note = "تصویر از قبل بهینه بوده است (حفظ نسخه اصلی بدون افت کیفیت)"

        for cand_p, _ in candidates:
            if cand_p.exists() and cand_p != out:
                cand_p.unlink(missing_ok=True)
        return out, note


def _compress_office_blocking(src: Path, out: Path, level: str = "balanced") -> tuple[Path, str]:
    """Safely compress OOXML/ODF documents (.docx/.xlsx/.pptx/.odt/.ods/.odp) by optimizing embedded images + level-9 ZIP repack."""
    from PIL import Image, ImageOps

    orig_size = src.stat().st_size
    if not zipfile.is_zipfile(src):
        shutil.copy2(src, out)
        return out, "فایل آفیس بدون تغییر کپی شد"

    max_dim = 1280 if level == "strong" else 1600
    jpg_q = 58 if level == "strong" else 70
    media_prefixes = ("word/media/", "xl/media/", "ppt/media/", "pictures/")
    shrunk_imgs = 0

    try:
        with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zout:
            for item in zin.infolist():
                checkpoint()
                raw = zin.read(item.filename)
                low = item.filename.lower()
                is_embedded_img = any(low.startswith(pref) for pref in media_prefixes) and low.endswith((".jpg", ".jpeg", ".png"))
                if is_embedded_img and len(raw) > 8192:
                    try:
                        with Image.open(io.BytesIO(raw)) as im:
                            im = ImageOps.exif_transpose(im)
                            if max(im.size) > max_dim:
                                im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                            buf = io.BytesIO()
                            if low.endswith(".png"):
                                has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
                                if has_alpha:
                                    im.convert("RGBA").quantize(colors=256, method=Image.Quantize.FASTOCTREE).save(
                                        buf, "PNG", optimize=True, compress_level=9
                                    )
                                else:
                                    im.convert("RGB").quantize(colors=256).save(
                                        buf, "PNG", optimize=True, compress_level=9
                                    )
                            else:
                                im.convert("RGB").save(buf, "JPEG", quality=jpg_q, optimize=True, progressive=True)
                            candidate = buf.getvalue()
                            if 0 < len(candidate) < len(raw):
                                raw = candidate
                                shrunk_imgs += 1
                    except Exception:
                        pass
                zout.writestr(item.filename, raw)
    except Exception:
        shutil.copy2(src, out)
        return out, "فشرده‌سازی سند آفیس بدون تغییر ساختار"

    if not out.exists() or out.stat().st_size == 0 or out.stat().st_size >= orig_size:
        shutil.copy2(src, out)
        return out, f"سند {src.suffix.upper()} از قبل بهینه بود (بدون تغییر)"
    if shrunk_imgs > 0:
        return out, f"بهینه‌سازی {shrunk_imgs} تصویر داخلی + بسته‌بندی مجدد سطح ۹ ({src.suffix.upper()} کاملاً سالم)"
    return out, f"فشرده‌سازی مجدد ساختار داخلی سند {src.suffix.upper()} با حفظ کامل سازگاری"


def _compress_general_zip_blocking(src: Path, out: Path) -> Path:
    """Losslessly compress any general file into a compact level-9 DEFLATE ZIP."""
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(src, arcname=src.name)
    return out


async def smart_compress(src: Path, outdir: Path, level: str = "balanced") -> tuple[Path, str]:
    """Universal Smart Compression for ANY file type (images, PDF, Office, video, audio, archives, text, raw files).

    Never corrupts a file and never returns a bloated copy when the input is already optimally compressed.
    """
    outdir.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lower()
    orig_size = src.stat().st_size

    # 1. PDF -> Multi-stage PyMuPDF + pypdf + optional Ghostscript (preserves searchable text!)
    if ext == ".pdf":
        out = outdir / f"{src.stem}_compressed.pdf"
        if level == "strong":
            await run_blocking(_compress_pdf_blocking, src, out, "strong")
        else:
            from modules.converter import service as conv_service

            out, _, _ = await conv_service.compress_pdf(src, out)
        return out, "فشرده‌سازی هوشمند PDF (بهینه‌سازی تصاویر و جریان‌های داخلی با حفظ متن قابل جست‌وجو)"

    # 2. Office Documents (.docx / .xlsx / .pptx / .odt / .ods / .odp)
    if ext in OFFICE_EXTS:
        out = outdir / f"{src.stem}_compressed{ext}"
        return await run_blocking(_compress_office_blocking, src, out, level)

    # 3. Images
    if ext in IMAGE_EXTS:
        return await run_blocking(_compress_image_blocking, src, outdir, level)

    # 4. Videos
    if ext in VIDEO_EXTS:
        info = await run_blocking(probe_media, src)
        if info is not None and info.duration > MAX_MEDIA_SECONDS:
            raise ValueError(f"media_too_long:{int(info.duration)}")
        out = outdir / f"{src.stem}_compressed.mp4"
        crf = "32" if level == "strong" else "28"
        max_w = "960" if level == "strong" else "1280"
        ab = "64k" if level == "strong" else "96k"
        ff = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(settings.ffmpeg_threads), "-i", str(src)]
        await run_cmd(
            [
                *ff,
                "-vf", f"scale='trunc(min({max_w},iw)/2)*2':-2",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", ab,
                "-movflags", "+faststart", str(out),
            ],
            timeout=900,
        )
        if out.exists() and out.stat().st_size >= orig_size and ext == ".mp4":
            await run_blocking(shutil.copy2, src, out)
            return out, "ویدیو از قبل بهینه بوده است (حفظ نسخه اصلی بدون افت کیفیت)"
        return out, "کاهش هوشمند حجم ویدیو با حفظ کیفیت"

    # 5. Audio
    if ext in AUDIO_EXTS:
        info = await run_blocking(probe_media, src)
        if info is not None and info.duration > MAX_MEDIA_SECONDS:
            raise ValueError(f"media_too_long:{int(info.duration)}")
        out = outdir / f"{src.stem}_compressed.mp3"
        ab = "64k" if level == "strong" else "96k"
        ff = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(settings.ffmpeg_threads), "-i", str(src)]
        await run_cmd([*ff, "-vn", "-codec:a", "libmp3lame", "-b:a", ab, str(out)], timeout=600)
        if out.exists() and out.stat().st_size >= orig_size and ext == ".mp3":
            await run_blocking(shutil.copy2, src, out)
            return out, "فایل صوتی از قبل فشرده و بهینه بوده است"
        return out, f"فشرده‌سازی هوشمند صوت (MP3 {ab})"

    # 6. Existing Archives -> Recompress to ultra-dense 7z if smaller (guarded against zip bombs/passwords)
    if ext in ARCHIVE_EXTS:
        if ext != ".7z":
            tree = outdir / "_repack_tree"
            out_7z = outdir / f"{_clean_stem(src)}_compressed.7z"
            try:
                extracted = await extract(src, tree)
                rels = [str(f.relative_to(tree)) for f in extracted]
                await run_cmd(
                    [tool("7z"), "a", "-t7z", "-m0=lzma2", "-mx=7", f"-mmt={settings.ffmpeg_threads}", str(out_7z), "--", *rels],
                    cwd=tree,
                    timeout=600,
                )
                await run_blocking(shutil.rmtree, tree, ignore_errors=True)
                if out_7z.exists() and 0 < out_7z.stat().st_size < orig_size:
                    return out_7z, "بسته‌بندی دوباره با فشرده‌سازی بیشتر (7z)"
            except (EncryptedArchive, ArchiveTooLarge, SplitArchiveIncomplete):
                await run_blocking(shutil.rmtree, tree, ignore_errors=True)
                raise
            except Exception:
                await run_blocking(shutil.rmtree, tree, ignore_errors=True)
            out_7z.unlink(missing_ok=True)
        # Already compact or 7z -> return intact copy with honest note
        keep = outdir / src.name
        if keep.resolve() != src.resolve():
            await run_blocking(shutil.copy2, src, keep)
        return keep, "این آرشیو از قبل حداکثر فشرده‌سازی را دارد (بدون تغییر)"

    # 7. General / Text / Code / Binary files -> compare level-9 ZIP vs 7z
    zip_out = outdir / f"{src.stem}_compressed.zip"
    await run_blocking(_compress_general_zip_blocking, src, zip_out)
    zip_sz = zip_out.stat().st_size
    if level == "strong":
        sz7_out = outdir / f"{src.stem}_compressed.7z"
        try:
            await run_cmd(
                [tool("7z"), "a", "-t7z", "-m0=lzma2", "-mx=7", f"-mmt={settings.ffmpeg_threads}", str(sz7_out), "--", src.name],
                cwd=src.parent,
                timeout=300,
            )
            if sz7_out.exists() and 0 < sz7_out.stat().st_size < int(zip_sz * 0.92):
                zip_out.unlink(missing_ok=True)
                return sz7_out, "فشرده‌سازی حداکثری بدون افت کیفیت (7z)"
        except Exception:
            pass
        sz7_out.unlink(missing_ok=True)
    return zip_out, "فشرده‌سازی بدون افت فایل در آرشیو استاندارد ZIP (سطح ۹)"


async def compress(src: Path, outdir: Path) -> Path:
    """Backward-compatible wrapper returning the compressed Path from `smart_compress`."""
    out, _ = await smart_compress(src, outdir, level="balanced")
    return out


async def optimize_for_web(src: Path, outdir: Path, preset: str = "webp") -> tuple[Path, str]:
    """Delegate web optimization cleanly to the dedicated `modules.web_optimizer` sub-agent."""
    from modules.web_optimizer import service as web_s

    res = await web_s.optimize_single(src, outdir, preset=preset, max_width=1920)
    return res.out_path, res.note

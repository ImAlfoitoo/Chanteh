---
name: chanteh-media-hardening
description: Production media, archive security, PDF compression, OCR, and QR decoding patterns for Chanteh (Windows & Linux, zero paid APIs).
---

# Chanteh Media, Archive & Document Hardening

Use these verified local-OSS patterns whenever editing `modules/converter`, `modules/archiver`, `modules/qrcode_tool`, `modules/voice_to_text`, or `utils/`.

## 1. QR Code Decoding (`zxing-cpp` + OpenCV fallback)
- Always run `zxingcpp.read_barcodes` FIRST on Pillow/NumPy images (5–33x faster than `cv2.QRCodeDetector` and stronger on rotated, perspective-skewed, blurred, colored, and dark-mode QR codes).
- Run a fast staged pipeline: original RGB -> autocontrast grayscale -> inverted -> padded quiet zone -> CLAHE/Otsu, falling back to `cv2.QRCodeDetector` only if `zxingcpp` returns empty.
- When parsing `WIFI:` QR payloads, unescape ZXing backslash sequences (`\;`, `\:`, `\\`) BEFORE splitting fields so passwords containing `;` or `:` are never truncated.

## 2. Archive Security (Zip Bomb + Zip Slip + Symlinks)
- Before calling `7z x`, ALWAYS run `7z l -slt <archive>` and parse with `utils.media_probe.parse_7z_slt()`.
- Abort early if:
   - The archive exceeds `MAX_EXTRACT_BYTES` or `MAX_EXTRACT_FILES` in `modules/archiver/service.py` (`ArchiveTooLarge`).
  - Archive headers report encryption (`Encrypted = +`) -> raise `EncryptedArchive`.
- For ZIP, use `zip_members` and `extract_selected` as described in `../chanteh-project/SKILL.md`. Never retry rejected ZIP files with a different extractor.
- After extraction, verify every extracted file is NOT a symlink and `file.resolve().is_relative_to(dest.resolve())`.
- For `7z a`, always place `--` before file paths so filenames starting with `-` (e.g. `-report.txt`) cannot inject CLI flags.

## 3. PDF Compression & Multi-Image PDF
- Prefer **PyMuPDF** (`pymupdf`) `doc.rewrite_images(dpi_threshold=140, dpi_target=100, quality=60, lossy=True)` followed by `doc.save(out, garbage=4, deflate=True, use_objstms=True)`.
- Keep text 100% searchable (never rasterize whole text pages). Compare output size vs original; if the compressed file is larger, copy the original so compression never bloats already-optimized PDFs.
- For multi-image -> PDF (`images_to_pdf`), downscale huge phone photos (>2400 px longest edge) before saving so 10–30 photos stay well under Telegram's 50 MB upload cap.

## 4. FFmpeg Mobile Compatibility & Fast Media Probing
- Always enforce even dimensions AND 8-bit 4:2:0 pixel format for Telegram MP4 output:
  `-vf "scale=trunc(min(1280,iw)/2)*2:-2" -c:v libx264 -pix_fmt yuv420p -movflags +faststart`
  (omitting `-pix_fmt yuv420p` makes 10-bit HDR smartphone videos play black on iOS/Android).
- Use `utils.media_probe.probe_media(path)` (powered by in-process PyAV) to check duration and audio/video stream presence before launching slow Whisper or FFmpeg jobs.

## 5. Persian OCR Preprocessing (`tesseract` + OpenCV)
- Convert via `ImageOps.exif_transpose` + white-bg flattening, upscale small images (`<900px`), deskew slight tilts (`0.5°..12°`) with `cv2.minAreaRect`, apply gentle contrast normalization, and invoke Tesseract with `--oem 1 --psm 3` (`fas+eng`, `TESSDATA_PREFIX=./tessdata`).
- Normalize Arabic forms (`ي` -> `ی`, `ك` -> `ک`) using `utils.media_probe.normalize_persian`.

## 6. Subprocess Process-Tree Safety
- `utils/proc.py` MUST terminate child process trees via `psutil` on timeout (`kill_proc_tree`) so timed-out `soffice.exe` / `ffmpeg` wrappers never leak orphaned worker processes on Windows or Linux.

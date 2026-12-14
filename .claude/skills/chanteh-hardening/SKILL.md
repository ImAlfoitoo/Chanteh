# chanteh-hardening
Compact production hardening checklist for Chanteh (see `.agent/skills/chanteh-media-hardening` and `.agent/skills/chanteh-reliability-ops` for full guides).

- **QR**: `zxing-cpp` primary + staged preprocessing + `cv2.QRCodeDetector` fallback; unescape `\;`/`\:` in `WIFI:` payloads.
- For ZIP selection and current limits follow `.agent/skills/chanteh-project/SKILL.md`. Preflight other archives with `utils.media_probe.parse_7z_slt()`.
- **PDF Compress**: `pymupdf` `rewrite_images` + `save(garbage=4, deflate=True, use_objstms=True)` (keep original if smaller).
- **FFmpeg Video**: Always even dimensions + `-pix_fmt yuv420p` + `-movflags +faststart`.
- **Single Instance**: `utils.instance_lock.InstanceLock` (`logs/chanteh.lock`) prevents Telegram `409 Conflict`.
- **Process Safety**: `utils/proc.py` kills full subprocess trees via `psutil` on timeout.
- **Translation**: Batch paragraphs/`.docx`/`.srt` with sentinel fallback; preserve `.docx` run formatting; write `.srt` as `utf-8-sig`.

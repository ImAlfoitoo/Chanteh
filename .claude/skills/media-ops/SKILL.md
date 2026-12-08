# media-ops
Async, non-blocking CLI media operations for Chanteh (zero paid APIs).

## Rule: never block the loop
```python
proc = await asyncio.create_subprocess_exec(
    "ffmpeg", "-i", src, dst,
    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
_, err = await proc.communicate()
if proc.returncode: raise RuntimeError(err.decode()[-800:])
```

## Tools & patterns
- **yt-dlp**: `yt-dlp -f "bestvideo+bestaudio/best" -o "{temp}/{uid}/%(title)s.%(ext)s" URL`; audio-only `-x --audio-format mp3`.
- **FFmpeg**: extract audio, convert, merge; `-y` to overwrite.
- **LibreOffice**: `soffice --headless --convert-to pdf --outdir {out} {in}` (first run is slow; one instance at a time).
- **Tesseract**: `tesseract img out -l fas+eng` (Persian needs `fas` traineddata).
- **7-Zip**: `7z a out.zip files...` / `7z x in.7z -o{dir}` / `7z a -t7z`.
- **ClamAV**: `clamscan --no-summary file` → exit 0 clean, 1 infected.

## Temp hygiene
- Workdir per user: `temp/<user_id>/<uuid>/`; cleanup in `try/finally` with `shutil.rmtree(..., ignore_errors=True)`.
- Enforce size/duration limits before processing; stream large files.

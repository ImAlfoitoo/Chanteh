---
name: async-media-ops
description: Run ffmpeg/soffice/tesseract/7z/clamscan asynchronously and CPU-safe in Chanteh.
---
- Use `asyncio.create_subprocess_exec(*args)` (no shell), capture stderr, enforce `asyncio.wait_for` timeout and kill on timeout.
- Wrap the job: `await run_limited(service_fn, ...)` from utils/queue_manager (semaphore, default 2).
- Write inputs/outputs to `temp/<uuid>.<ext>`; delete in `finally`. Cleaner loop removes leftovers.
- Check tool presence with `shutil.which()` and answer the user in Persian if missing.
- Telegram limits: bot download 20MB, upload 50MB; cache `file_id` in `file_cache` to avoid re-processing.
- Use `asyncio.to_thread` for blocking Python libs (qrcode, PIL).

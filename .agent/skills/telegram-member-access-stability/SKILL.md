---
name: telegram-member-access-stability
description: Production Telegram bot member management, access control, anti-flood throttling, FloodWait backoff, per-user fair concurrency, and session stability for aiogram 3.
---

# Telegram Member Access, Throttling & Stability (aiogram 3)

Distilled from 35+ production Telegram bot architectures (`aiogram-3-guide`, `tgbot_template_v3`, `telegram_downloader_bot`, `unzip-bot`, `FileConvertBot`).

## 1. Member Access & Abuse Protection
- Enforce `is_banned` early in an outer middleware before heavy handlers run; silently drop or gently reject banned accounts without touching external tools or temp storage.
- Never rate-limit admin accounts (`settings.admin_id`).
- Keep V1 policy intact (free, no force-join, no ads/VIP lockouts) while keeping database columns (`is_banned`, `is_vip`, `ads_seen`) clean and ready.

## 2. Smart Anti-Flood Throttling (Album-Safe)
- Throttle rapid duplicate text/command spam (e.g. `0.75s` sliding window per user) to prevent accidental double-sends and spam storms.
- **CRITICAL**: NEVER throttle incoming media/documents/photos or `media_group_id` albums! Users legitimately send 5–20 photos at once for multi-image PDF conversion or multiple files for ZIP/7z creation.

## 3. Per-User Fair Concurrency Queue
- Global concurrency semaphores (`MAX_CONCURRENT_JOBS=2`) protect server CPU/RAM, but without per-user fairness a single user submitting 2 heavy FFmpeg/Whisper jobs starves all other members.
- Combine a per-user `asyncio.Lock` (or semaphore=1) with the global semaphore so each user runs at most 1 heavy job at a time while other users share remaining capacity fairly.

## 4. Telegram FloodWait (`TelegramRetryAfter`) Resilience
- Multi-file deliveries (archive extraction, carousels, PDF-to-images) frequently hit Telegram HTTP 429 (`TelegramRetryAfter`).
- Wrap outgoing sends (`answer_document`, `answer_photo`, `answer_video`, `answer_audio`, `answer_voice`) with bounded retry: sleep `min(exc.retry_after + 0.5, 30.0)` up to 2 retries before surfacing an error.

## 5. UX Responsiveness & Session Hygiene
- Send `ChatAction` (`upload_document`, `upload_video`, `upload_photo`, `upload_voice`, `typing`) during uploads and heavy processing.
- Guard inline callback triggers against rapid double-taps (pop pending state or track active key before starting downloads).
- Always clean per-job temp directories in `finally` AND on step-back / main-menu navigation.

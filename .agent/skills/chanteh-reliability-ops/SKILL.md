---
name: chanteh-reliability-ops
description: Production Telegram bot reliability, single-instance polling lock, URL canonicalization, free keyless music/search APIs, batched translation, and Persian Whisper ops for Chanteh.
---

# Chanteh Reliability, Free APIs & Operations

## 1. Single-Instance Polling Lock (Prevent `409 Conflict`)
- Telegram long-polling allows strictly ONE active process per bot token.
- `main.py` acquires `utils.instance_lock.InstanceLock` (`logs/chanteh.lock`) before `start_polling()` and releases it in `finally`.
- Stale lockfiles from crashed processes are detected via `psutil.pid_exists()` and reclaimed cleanly on both Windows and Linux.

## 2. Cache Key URL Canonicalization
- Social links carry user-specific tracking params (`?igsh=`, `?si=`, `?utm_*`, `?fbclid=`, `?s=`, `?t=`).
- Always pass URLs through `utils.media_probe.canonicalize_url()` when computing `file_cache` keys so different users sharing the same post hit the cached Telegram `file_id`.
- Preserve identity query params (`v`, `i`, `list`, `id`, `index`, `p`, `story_fbid`).

## 3. Free Keyless Public Metadata APIs (Zero Paid Keys)
- **Apple Music**: Extract `?i=<track_id>` (or numeric track ID) and query `https://itunes.apple.com/lookup?id=<id>` before scraping HTML.
- **Spotify**: Try `https://open.spotify.com/oembed?url=<url>` first, falling back gracefully to HTML OG tags on SSL/network edge cases.
- **Music Search Fallback**: Query iTunes Search API first, then **Deezer Public API** (`https://api.deezer.com/search/track?q=<query>&limit=1`) for Persian/regional/indie tracks.
- **GitHub Releases**: Try `/releases/latest` first; if 404 (prerelease-only repos), fall back to `/releases?per_page=3`, and filter generic `.zip`/`.tar.gz` assets by OS keywords (`win`/`windows` vs `linux` vs `macos`/`darwin`).

## 4. Smart Batched Translation & Subtitles
- Batch multi-paragraph text and `.docx` paragraphs up to ~3800 chars per call using a unique sentinel (`<<<CH_SEP_N>>>`) with automatic per-item fallback if the provider alters delimiters.
- Preserve `.docx` first-run font/bold/italic formatting instead of wiping runs via `para.text = ...`.
- For `.srt` subtitles: parse cue blocks, keep cue numbers and `HH:MM:SS,mmm --> HH:MM:SS,mmm` timestamps untouched, batch-translate cue text, and write `utf-8-sig` (UTF-8 BOM) so Persian subtitles render cleanly in VLC/Windows players.

## 5. Persian Speech-to-Text (`faster-whisper` CPU `int8` — 8 GB RAM VPS Profile)
- Cap `cpu_threads=min(4, os.cpu_count() or 2)` and strictly keep `num_workers=1` to avoid thread contention and CTranslate2 inter-worker RAM multiplication under `MAX_CONCURRENT_JOBS=2`.
- Always use sequential `WhisperModel.transcribe(..., vad_filter=True)` (`~1.48 GB` RSS on `small` `int8`) rather than `BatchedInferencePipeline` (`~3.61 GB` RSS, `2.4x` heavier).
- Keep `GENTLE_VAD_PARAMS` + `condition_on_previous_text=False` + coverage-recovery pass + repetition detector; pass `no_speech_threshold=0.6` and `compression_ratio_threshold=2.4` when supported by the model signature.
- Normalize output with `utils.media_probe.normalize_persian()` and guard extreme durations (>60 min) before transcription.

## 6. Windows Testing & Runtime Hygiene
- On Windows, `pytest-asyncio` uses loopback sockets that block inside a network-isolated sandbox; run full `.\venv\Scripts\python.exe -m pytest -v` outside the sandbox while keeping pure syntax/unit probes sandboxed.
- Before finishing any session: clean `temp/` (keep `.gitkeep`), verify `.env` `PROXY_URL` matches active VPN/TUN mode (empty for TUN VPN), and confirm exactly ONE `main.py` bot process is running with fresh polling logs.

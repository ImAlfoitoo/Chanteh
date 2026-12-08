# Chanteh — Skills, Libraries & Internal Helpers Reference

Central reference preserved across sessions inside the isolated project root (`C:\Projects\Chanteh`).

---

## 1. Core Capabilities (10 Balanced Tools under «ابزارها» + Main-Menu «ارز دیجیتال»)

1. **Downloader (`modules/downloader`)** — 13 platforms (Instagram, YouTube, TikTok, X, Threads, Spotify, Apple Music, SoundCloud, Pinterest, Reddit…), mirror-domain normalization (`vxtwitter`/`fxtwitter`/`ddinstagram`), multi-engine free OSS fallbacks (`yt-dlp` + `curl_cffi` TLS impersonation + `mutagen` metadata + `pytubefix` + keyless `fxtwitter`/`vxtwitter` API + `instaloader` + `gallery-dl` + OG), direct link auto-detect, platform-specific options including **Music Finder bridge** (`🎧 پیدا کردن آهنگ ویدیو`), Quick Repeat, and contextual follow-up actions.
2. **File Fetcher (`modules/file_fetcher`)** — Direct/cloud URLs (Google Drive, Dropbox, GitHub Releases, GitLab, HuggingFace), OS filtering (`Windows`, `Android`, `iOS`, `Linux`), split-part ordering, optional local ClamAV scan, **wide AB Download Manager button** (`https://github.com/amir1376/ab-download-manager`), and contextual link sharing.
3. **Format Converter (`modules/converter`)** — **33 flat individual target buttons** across 3 balanced pages (`12 + 11 + 10`, with `GIF` in top 4 + **`📚 ادغام چند PDF`** + **`📉 کاهش حجم PDF`**), direct format typing shortcut, native RTL Markdown/TXT→DOCX, structured PDF→HTML, `pymupdf4llm` PDF→Markdown, OCR (`fas+eng`), Quick Repeat, Pre-Action Cancel.
4. **Archiver (`modules/archiver`)** — Create ZIP/7z, safe Extract (250MB / 1000-file zip-bomb guard), non-overwriting Merge, Convert, smart Compress, plus dedicated **`📄 کاهش حجم PDF`** button, Pre-Action Cancel, and contextual link sharing.
5. **Unified Quality Hub (`modules/quality`)** — Brings all 3 media quality engines under one clean menu button:
   - **Photo Quality (`modules/image_quality`)**: **AI Super-Res 2x** via local ONNX neural models (`models/sr/1x_SuperScale_SPAN.onnx` + `models/sr/super_resolution_espcn_x3.onnx`) with OpenCV fallback + 4 compression tiers (`High 92%` → `Compact 32%`).
   - **Video Quality (`modules/video_quality`)**: **RTX-VSR-inspired AI Enhance 1080p/720p** (3-min CPU ceiling) + `1080p`–`240p` (10-min ceiling).
   - **Audio Quality (`modules/audio_quality`)**: Free local `FFmpeg` DSP enhancement (`Studio Voice`, `Deep Denoise`, `Loud & Clear`, `Music Clarity`) fixing low volume, muddy low-end, noise, and clarity with safe fallback.
6. **Music Finder (`modules/music_finder`)** — 4-pass Shazam audio recognition + web-wide multi-source discovery (`iTunes`, `Deezer`, `SoundCloud`, `ddgs`), priority links (**SoundCloud → Apple Music → Spotify**), cover art, direct inline `MP3` / `MP4` download buttons.
7. **QR Code (`modules/qrcode_tool`)** — High-contrast PNG generation (including effortless `wifi: Name / Password` shorthand) + **Smart Content-Aware Reader** (`zxing-cpp`/OpenCV, SSRF-guarded): auto-fetches video URLs/platform links, previews website URLs with `<title>`, formats Wi-Fi/vCard/geo/text cleanly.
8. **Voice-to-Text & Voice-to-Audio (`modules/voice_to_text`)** — Local `faster-whisper` (`small`, CPU int8, gentle denoise) with plain & timestamped `[MM:SS]` `.txt` export + **Voice-to-Audio File** (`MP3 / M4A / WAV / FLAC`), Quick Repeat, Pre-Action Cancel, contextual translate/link buttons.
9. **Translator (`modules/translator`)** — 8 languages for text, `.txt`, `.docx`, `.srt`/`.vtt` preserving layout and timestamps, Quick Repeat, contextual link sharing.
10. **Link Maker (`modules/link_maker`)** — Zero-disk content-to-link maker converting single items or mixed bundles (up to 20 items: text, photo, video, voice, audio, files) into shareable `@ChantehTools_bot?start=lm_...` deep links stored in SQLite WAL with creator controls (**«لینک‌های من»**: live-refresh disable/re-enable, permanent delete, views count, 1-tap QR & share).
11. **Main-Menu Live Crypto & Market (`modules/crypto` — Finalized & Frozen)** — Directly on the `/start` main menu (`💎 ارز دیجیتال / Crypto`) with 4 clean options:
    - **📊 قیمت لحظه‌ای**: **30 curated top coins** (3 pages × 10) with live `24h/7d/30d`, 24h range, Market Cap/Volume & frosted-glass **Live Price Card PNG** (`modules/crypto/chart_renderer.py`, zero watermarks); **🌐 نمای کلی بازار** frosted-glass dashboard PNG with live Fear & Greed (`alternative.me`) & BTC Dominance (`CoinGecko /global`); **🥇 طلا، مس و نقره** organized clearly into **بازارهای جهانی** (XAU, Copper, XAG, Brent) and **بازار ایران** (Gold 18K/24K/Mesghal, Silver 999, Coins, USD/EUR/GBP/AED/TRY/USDT); and **📈 پیشرفت و افت** ordered **بهترین‌ها** first, **بدترین‌ها** after.
    - **💱 تبدیل**: Conversational & step-by-step converter between gold/grams, Rial/Toman, USD, metals, and crypto (supports natural Persian phrases & magnitude words like `1 گرم طلا دارم`, `۵۰ میلیون ریال دارم`, `2.5 گرم دارم`, plus glassy inline target selection).
    - **🛒 خرید ارز دیجیتال** & **⭐ خرید اشتراک**: Polite «به‌زودی» notices. *(Watchlist, alerts, reminders, and average buy/DCA permanently removed; section frozen.)*

---

## 2. Internal Helper Library (`utils/`)

| Module | Purpose | Used By |
|---|---|---|
| `utils/bot_ui.py` | `job_workdir`, `safe_delete/edit/clear`, centralized Persian `friendly_error`, **3 UX helpers** (Quick Repeat, Pre-Action Summary & Cancel registry, Contextual Follow-Up registry), `extract_og_images` | All 11 modules & `core/handlers.py` |
| `utils/http.py` | Proxy-aware `http_session` (HTTP/HTTPS + SOCKS4/5 via `aiohttp-socks`), localhost bypass, `google_translate_via_socks_sync` | `downloader`, `file_fetcher`, `music_finder`, `qrcode_tool`, `translator` |
| `utils/tg_files.py` | Safe Windows/POSIX `safe_name`, incoming media/sticker downloads, `send_path` (FloodWait retry + `ChatAction`), `send_cached`, HTML-safe `with_signature` (`BOT_SIGNATURE = "📥 @ChantehTools_bot"`) | All 11 modules |
| `utils/proc.py` | Non-blocking `asyncio.create_subprocess_exec` runner (`stdin=DEVNULL`, below-normal OS CPU priority, timeout + `psutil` process-tree kill) | `converter`, `archiver`, `music_finder`, `voice_to_text`, `video_quality`, `downloader`, `clam` |
| `utils/sys_health.py` | Lightweight cross-platform CPU/RAM/disk/temp/queue/model health snapshot formatted for `/admin` | `core/handlers.py` |
| `utils/media_probe.py` | In-process PyAV `probe_media`, URL tracking-param `canonicalize_url`, `parse_7z_slt` zip-bomb/traversal inspector, `normalize_persian` | `downloader`, `converter`, `archiver`, `voice_to_text`, `video_quality` |
| `utils/instance_lock.py` | Cross-platform single-instance lock (`filelock` + PID file) preventing Telegram `409 Conflict` | `main.py` |
| `utils/queue_manager.py` | Async semaphore (`MAX_CONCURRENT_JOBS`) + per-user fair locking protecting local CPU/RAM | All 11 modules |
| `utils/temp_cleaner.py` | Startup sweep + 5-min periodic cleanup of stale `temp/<user_id>/<job_id>/` directories | `main.py` |
| `utils/clam.py` | Local ClamAV (`clamscan` / `freshclam`) wrapper with graceful missing-DB handling | `file_fetcher` |
| `utils/logger.py` | Rotating UTF-8 file (`logs/chanteh.log`, 1MB × 3) + console logger | `main.py` |

---

## 3. Active Project Skills & Local MCP Servers (Strictly Inside `C:\Projects\Chanteh`)
- **`.agent/skills/` (30 curated skills across 5 domains):**
  - **Bot/Telegram/Media/Ops:** `telegram-bot-skill` (official `core.telegram.org` Bot API 10.5 spec & UX), `aiogram-fsm-emoji`, `async-media-ops`, `chanteh-media-hardening`, `chanteh-reliability-ops`, `oss-super-resolution`, `telegram-bot-builder`, `telegram-member-access-stability`, `server-deployment-ops`, `video-downloader`, `docx`, `pdf`.
  - **Vision & Research:** `agent-vision-eyes` (browser AX-tree + visual frame/OCR/contact-sheet probe `scripts/vision_probe.py`), `youtube-browser-research` (browser YouTube inspection + zero-key transcript/chapter probe `scripts/yt_inspect.py`).
  - **Programming/Testing/Debugging:** `async-python-patterns`, `python-testing-patterns`, `test-driven-development`, `verification-before-completion`, `debugging`, `systematic-debugging`, `debugging-and-error-recovery`, `api-rate-limit-handler`.
  - **UX:** `happy-path-audit`, `unhappy-paths`, `ux-review`.
  - **Product/Strategy:** `brainstorming`, `decision-navigator`, `growth-loops`, `marketing-mindset`, `startup-analyst`.
- **`.claude/skills/` (8 concise skills):** `telegram-bot-skill`, `agent-vision-eyes`, `youtube-browser-research`, `aiogram-3-fsm`, `media-ops`, `chanteh-hardening`, `telegram-ux-stability`, `systematic-debugging`.
- **Local Zero-Key MCP Servers (`.agent/plugins/chanteh-mcp-kit/mcp_config.json` & `.mcp.json`):**
  - `chanteh-workspace` (`mcp_servers/chanteh_workspace_mcp.py`): jailed workspace file reader, SQLite WAL summary, official Telegram Bot API 10.5 limits, bot PID/temp/log status.
  - `chanteh-research` (`mcp_servers/chanteh_research_mcp.py`): SSRF-guarded public webpage text fetcher, keyless GitHub repo metadata, zero-key YouTube transcript & chapters (`youtube-transcript-api` + `yt-dlp`), live crypto/gold/metals snapshot.
  - `chanteh-vision` (`mcp_servers/chanteh_vision_mcp.py`): jailed local visual/media perception ("eyes") — image resolution/sharpness/contrast/OCR metrics, 2×2 video contact-sheet extraction inside `temp/`, real before-vs-after image quality & EBU R128 audio loudness comparison.
- **Phase 1 Research Catalog:** See `docs/PHASE1_RESEARCH_CATALOG.md` (203 browser-verified Telegram docs, GitHub repos, YouTube tutorials, skills, and MCPs).

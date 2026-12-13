# چنته (Chanteh — `@ChantehTools_bot`)

Modular, 100% free & open-source Persian Telegram utility bot (`Python 3.12`, `aiogram 3.34`, `SQLite WAL`), tuned for **8 GB RAM / 60 GB storage CPU-only VPS** deployment with zero paid APIs. Run locally via `Start_Chanteh.bat` or `venv\Scripts\python.exe main.py`.

## Core Principles
1. **Portable Isolation**: All data, configs, SQLite DB, caches, offline models, and temp files resolve dynamically relative to `BASE_DIR` in `core/config.py` (with optional `.env` overrides for `MODELS_DIR`, `TESSDATA_DIR`, `CLAMDB_DIR`, `TOOLS_DIR`, and per-CLI `<TOOL>_PATH`).
2. **Zero Paid APIs**: 100% free open-source Python packages, public keyless endpoints, local CLIs (`FFmpeg`, `7-Zip`, `LibreOffice`, `Tesseract-OCR`, `ClamAV`, optional `fpcalc`), and compact offline CPU AI models (`faster-whisper`, `sherpa-onnx`, `onnxruntime`).
3. **Strict UI/UX Contract**:
   - **5-Button Main Menu (`/start`)**: `🧰 ابزارها` (Tools), `💎 ارز دیجیتال / Crypto`, `💬 پشتیبانی` (Support), `🎬 فیلم و سریال` (Movies), and `🔔 رصدگر هوشمند` (Live Smart Tracker).
   - **Strict Button Color Rule**: ONLY `🔙 بازگشت` (`style="primary"`, blue) and `🏠 منوی اصلی` (`style="danger"`, red) carry colors. Every other Reply and Inline button MUST remain neutral (`style=None`).
   - **Smart Separation**: Contextual controls live as neutral Inline buttons inside glassmorphic `<blockquote>` cards (`utils/bot_ui.py`, BiDi-isolated); Reply keyboard holds clean navigation.
   - **Outgoing Typography**: `utils/typography.TidyOutgoingMiddleware` automatically prevents emoji spam and ensures clean spacing between emojis and Persian/English words.
4. **Universal Limit-Bypass Engine (`utils/limit_bypass.py`)**: Transparently bypasses Telegram's 50 MB upload cap (up to 500 MB in 45 MB streaming parts), 4096-char message ceiling, and multi-file album floods with timed auto-delete (`LIMIT_BYPASS_TTL_SECONDS`) and zero temp residue.
5. **Local PC Preview Safety (`UI_PREVIEW_MODE=1`)**: Menus, URL platform probing, and Inline interactions work live while heavy AI inference and large transcodes/downloads pause cleanly with `PreviewModeIdle`.

## Directory Layout & Portable Storage
- `main.py` — Bot entrypoint, single-instance polling lock (`utils/instance_lock.py`), middlewares, dispatcher & temp cleaner.
- `core/` — `config.py` (portable paths & cross-platform CLI detection), `sections.py` (5 sections), `keyboards.py`, `handlers.py`, `middlewares.py`, `emoji_helper.py`, `custom_emojis.json`.
- `modules/` — 19 isolated module packages (`handler.py` for Telegram/FSM UI + `service.py` for pure testable logic):
  - **Tools (10 top-level + 5 sub-tools)**: `downloader` (auto-detect multi-platform + oEmbed), `file_fetcher` (direct/cloud/repo + ClamAV), `converter` (32 pure format targets), `archiver` (ZIP/7z/RAR + Universal Smart Compression), `web_optimizer` (Core Web Vitals image/code optimizer), `quality` hub -> `image_quality` (Real-ESRGAN/SPAN/ESPCN/YuNet ONNX), `video_quality` (FFmpeg RTX-VSR-inspired), `audio_quality` (2-pass EBU R128), `noise_cancelling` (`sherpa-onnx` DPDFNet2 48kHz / DPDFNet8 / GTCRN), `music_finder` (multi-pass Shazam + GTCRN + Whisper lyrics + mutagen ID3/cover art), `qrcode_tool`, `voice_to_text` (`faster-whisper` int8 + 5 export formats), `translator` (4-tier free fallback + PDF/DOCX/TXT/SRT), `link_maker` (deep-link file bundles + signed posts).
  - **Crypto**: `crypto` (live markets, 34 coins, precious metals, gainers, frosted-glass 7-day charts, natural currency converter).
  - **Support**: `support` (SQLite tickets, photo screenshots, FAQ, admin `/reply`).
  - **Movies**: `movies` (real metadata, explicit censorship preference, matching release sources; Kitsu anime fallback).
  - **Tracker**: `tracker` (public Telegram channels, RSS/Atom, website feed discovery and saved items).
  - **Software search**: `file_fetcher/catalog.py` resolves exact versions/platforms via GitHub Releases, F-Droid, VideoLAN archives and Homebrew publisher URLs. Every offered file needs binary HTTP validation and an exact size. Downloaded installers require virus scanning; missing publisher checksums are disclosed. Files above the configured delivery cap need a publisher SHA-256 for the verified-link fallback.
- `database/` — `db.py` (async SQLite WAL schema) & runtime `chanteh.db`.
- `utils/` — `bot_ui.py`, `limit_bypass.py`, `queue_manager.py`, `tg_files.py`, `http.py`, `proc.py`, `media_probe.py`, `clam.py`, `instance_lock.py`, `temp_cleaner.py`, `sys_health.py`, `typography.py`, `logger.py`.
- `models/` — Local offline AI models (git-ignored binaries, `.gitkeep` structure preserved):
  - `models/whisper/` — `faster-whisper` (`small` ~464 MB / `base` ~141 MB)
  - `models/denoise/` — `dpdfnet2_48khz_hr.onnx`, `dpdfnet8.onnx`, `gtcrn_simple.onnx`
  - `models/sr/` — `realesr-general-x4v3.onnx`, `1x_SuperScale_SPAN.onnx`, `super_resolution_espcn_x3.onnx`, `face_detection_yunet_2023mar.onnx`
  - `models/hf/` — HuggingFace cache (`HF_HOME`)
- `tessdata/` — Offline OCR language data (`fas.traineddata`, `eng.traineddata`).
- `temp/` & `logs/` — Ephemeral per-user workdirs and rotating logs (cleaned automatically; `.gitkeep` preserved).
- `docs/` — Reference docs (`SKILLS_AND_LIBRARIES.md`, `PHASE1_RESEARCH_CATALOG.md`, `archive/`), plus `docs/Chanteh_Documentation.pdf`.
- `tests/` — full parallel suite (`venv\Scripts\python.exe -m pip install -r requirements-dev.txt`, then `venv\Scripts\python.exe -m pytest tests -n 2 --dist loadfile -q`). Tests use isolated databases; the VPS inference suite is included and tests the installed compact face-restoration path when optional GFPGAN is absent.
- `scripts/live_audit.py` — real container CLIs/models/HTTP smoke checks, with captured UI transport explicitly identified. JSON reports keep exact upstream failures; they do not claim authenticated Telegram UI testing or uploads.
- `mcp_servers/` — Local workspace, research, and vision MCP servers (jailed dynamically to `ROOT`).

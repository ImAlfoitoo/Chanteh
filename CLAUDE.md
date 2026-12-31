# چنته (Chanteh — `@ChantehTools_bot`)

Modular, 100% free & open-source Persian Telegram utility bot (`Python 3.12`, `aiogram 3.34`, `SQLite WAL`), tuned for **8 GB RAM / 60 GB storage CPU-only VPS** deployment with zero paid APIs. Run locally via `Start_Chanteh.bat` or `venv\Scripts\python.exe main.py`.

## Core Principles
1. **Portable Isolation**: All data, configs, SQLite DB, caches, offline models, and temp files resolve dynamically relative to `BASE_DIR` (and application packages under `SRC_DIR = BASE_DIR / "src"`) in `src/core/config.py` (with optional `.env` overrides for `MODELS_DIR`, `TESSDATA_DIR`, `CLAMDB_DIR`, `TOOLS_DIR`, and per-CLI `<TOOL>_PATH`).
2. **Zero Paid APIs**: 100% free open-source Python packages (`orjson`, `ctranslate2`, `sentencepiece`, `rapidocr-onnxruntime`, `yt-dlp`), public keyless endpoints, optional self-hosted open-weight AI/Cocoon proxy, local CLIs (`FFmpeg`, `7-Zip`, `LibreOffice`, `Tesseract-OCR`, `ClamAV`, optional `fpcalc`), and compact offline CPU AI models (`faster-whisper`, `sherpa-onnx`, `onnxruntime`, `CTranslate2 INT8`).
3. **Strict UI/UX Contract**:
    - **4-Button Main Menu (`/start`)**: `🧰 ابزارها` (Tools), `💎 ارز دیجیتال / Crypto`, `💬 پشتیبانی` (Support), and `🎬 فیلم و سریال` (Movies), arranged in a balanced 2x2 grid.
   - **Strict Button Color Rule**: ONLY `🔙 بازگشت` (`style="primary"`, blue) and `🏠 منوی اصلی` (`style="danger"`, red) carry colors. Every other Reply and Inline button MUST remain neutral (`style=None`).
   - **Smart Separation**: Contextual controls live as neutral Inline buttons inside glassmorphic `<blockquote>` cards (`utils/bot_ui.py`, BiDi-isolated); Reply keyboard holds clean navigation.
   - **Outgoing Typography**: `utils/typography.TidyOutgoingMiddleware` automatically prevents emoji spam and ensures clean spacing between emojis and Persian/English words.
4. **Universal Limit-Bypass Engine (`utils/limit_bypass.py`)**: Transparently bypasses Telegram's 50 MB upload cap (up to 500 MB in 45 MB streaming parts), 4096-char message ceiling, and multi-file album floods with timed auto-delete (`LIMIT_BYPASS_TTL_SECONDS`) and zero temp residue.
5. **Local PC Preview Safety (`UI_PREVIEW_MODE=1`)**: Menus, URL platform probing, and Inline interactions work live while heavy AI inference and large transcodes/downloads pause cleanly with `PreviewModeIdle`.

## Directory Layout & Portable Storage
- `main.py` — Bot entrypoint (auto-adds `src/` to `sys.path`), `orjson` fast JSON, `/health` engine telemetry, single-instance polling lock (`src/utils/instance_lock.py`), middlewares, dispatcher & temp cleaner.
- `src/` — Cleanly isolated Python runtime packages (`pythonpath = . src` in `pytest.ini`, `PYTHONPATH=/app/src:/app` in `Dockerfile`):
  - `src/core/` — `config.py` (`BASE_DIR` + `SRC_DIR` & cross-platform CLI detection), `sections.py` (4 sections), `keyboards.py`, `handlers.py`, `admin_panel.py`, `middlewares.py`, `emoji_helper.py`, `custom_emojis.json`.
  - `src/engines/` — Isolated free/open-source AI & OCR runtimes: `translation_ct2.py` (offline `CTranslate2 INT8 + SentencePiece` `en↔fa` + optional local Ollama/Cocoon open-weight proxy), `ocr_rapid.py` (`RapidOCR ONNX`), `registry.py` (live engine readiness).
  - `src/modules/` — 20 isolated feature modules (`handler.py` for Telegram/FSM UI + `service.py` for pure testable logic), including:
    - **Tools (10 top-level + sub-tools)**: `downloader` (`yt-dlp`), `file_fetcher` (+ ClamAV), `converter` (31+ formats + hybrid Tesseract/RapidOCR + zero-warning PyMuPDF), `archiver`, `web_optimizer`, `quality` (`image_quality`, `video_quality`, `audio_quality`, `noise_cancelling`), `music_finder`, `qrcode_tool`, `voice_to_text` (`faster-whisper` int8 + Silero VAD), `translator` (6-tier free fallback incl. offline CTranslate2 neural `en↔fa`), `link_maker`, `website_host` (GitHub Pages + Cloudflare Pages + 24/7 Cloudflare Workers Telegram Bot deployer with ephemeral token handling).
    - **Crypto**: `crypto` (live markets, 34 coins, precious metals, frosted-glass 7-day charts, natural currency converter).
    - **Support**: `support` (SQLite tickets, photo screenshots, FAQ, admin `/reply`).
    - **Movies**: `movies` (Official Trailers & Metadata Hub — ZERO pirated/download scrapers; keyless IMDb, Cinemeta, Apple iTunes direct MP4 trailers, TVMaze, Jikan, AniList, Kitsu, Wikipedia FA, and verified YouTube official trailers including per-season trailers).
  - `src/miniapp/` — Mini App Python API (`routes.py`, `tools_api.py` — Market, Instant Translator + QR + 20-Tool Catalog, Cloudflare/GitHub Deploy Hub & live Engine Status under strict CSP). Static frontend lives in `sites/miniapp/`.
  - `src/utils/` — `bot_ui.py`, `job_queue.py`, `limit_bypass.py`, `queue_manager.py`, `model_lifecycle.py`, `tg_files.py`, `http.py`, `proc.py`, `media_probe.py`, `clam.py`, `instance_lock.py`, `temp_cleaner.py`, `sys_health.py`, `typography.py`, `logger.py`.
- `sites/` — ALL websites consolidated in one dedicated top-level folder (Cloudflare Pages):
  - `sites/main/` — Main landing site (`chanteh.pages.dev`)
  - `sites/prices/` — Live market & articles site + Worker (`chanteh-prices.pages.dev`)
  - `sites/miniapp/` — Expanded 3-tab Persian RTL Telegram Mini App static frontend (`chanteh-miniapp.pages.dev`, served at `/miniapp`)
- `database/` — `db.py` (async SQLite WAL schema) & runtime `chanteh.db`.
- `models/` — Local offline AI models (git-ignored binaries, `.gitkeep` structure preserved):
  - `models/translate/` — Offline `CTranslate2` neural packs (`en_fa`, `fa_en`)
  - `models/whisper/` — `faster-whisper` (`small` ~464 MB / `base` ~141 MB)
  - `models/denoise/` — `dpdfnet2_48khz_hr.onnx`, `dpdfnet8.onnx`, `gtcrn_simple.onnx`
  - `models/sr/` — `realesr-general-x4v3.onnx`, `1x_SuperScale_SPAN.onnx`, `super_resolution_espcn_x3.onnx`, `face_detection_yunet_2023mar.onnx`
  - `models/hf/` — HuggingFace cache (`HF_HOME`)
- `tessdata/` — Offline OCR language data (`fas.traineddata`, `eng.traineddata`).
- `deploy/`, `scripts/`, `tests/`, `docs/`, `mcp_servers/`, `temp/`, `logs/`, `backups/`, `.agent/`, `.claude/` — Ops, verification, MCP stdio servers, runtime data, and local skills.

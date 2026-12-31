# چنته (Chanteh — `@ChantehTools_bot`)

Modular, 100% free & open-source Persian Telegram utility bot (`Python 3.12`, `aiogram 3.34`, `SQLite WAL`), tuned for **4 GB RAM / 2 vCPU CPU-only AWS Lightsail VPS** deployment with zero paid APIs. Run locally via `Start_Chanteh.bat` or `venv\Scripts\python.exe main.py`.

## Core Principles
1. **Portable Isolation**: All data, configs, SQLite DB, caches, offline models, native shared libraries, and temp files resolve dynamically relative to `BASE_DIR` (and application packages under `SRC_DIR = BASE_DIR / "src"`) in `src/core/config.py` (with optional `.env` overrides for `MODELS_DIR`, `TESSDATA_DIR`, `CLAMDB_DIR`, `TOOLS_DIR`, `TINYASR_LIB_PATH`, and per-CLI `<TOOL>_PATH`).
2. **Zero Paid APIs & Polyglot Native Acceleration**: 100% free open-source Python packages (`orjson`, `ctranslate2`, `sentencepiece`, `rapidocr-onnxruntime`, `yt-dlp`), native Rust/C accelerators (`TelegramMessenger/TinyASR` from `dkaraush/tinyasr` @ `c2e03f26`, Apache-2.0, compiled as a Rust `cdylib` and loaded via Python `ctypes` in `src/engines/stt_tinyasr.py` with `scripts/build_tinyasr.py` and a multi-stage `Dockerfile` Rust builder, falling back automatically to `faster-whisper`; `pyoxipng` Rust lossless PNG + `mozjpeg-lossless-optimization` C lossless JPEG in `src/modules/web_optimizer/service.py`), public keyless endpoints, optional self-hosted open-weight AI/Cocoon proxy, local CLIs (`FFmpeg`, `7-Zip`, `LibreOffice`, `Tesseract-OCR`, on-demand `clamscan`, optional `fpcalc`), and compact offline CPU AI models (`TinyASR`, `faster-whisper` `base` INT8, `sherpa-onnx`, `onnxruntime`, `CTranslate2 INT8`).
3. **4 GB RAM / 2 vCPU AWS Lightsail Hardening**:
   - Bounded concurrency & CPU threads across `Dockerfile`, `docker-compose.yml` (`cpus: "2.0"`, `mem_limit: 3328m`, `memswap_limit: 5g`), `deploy/chanteh.service`, `deploy/setup_vps.sh` (2 GB swapfile, disabled `clamav-daemon`/`clamav-freshclam`), and `src/core/config.py` (`WHISPER_MODEL=base`, `AI_CPU_THREADS=2`, `FFMPEG_THREADS=2`, `MAX_CONCURRENT_JOBS=1`, `MODEL_IDLE_TIMEOUT_SECONDS=300`, `OMP/OPENBLAS/MKL/NUMEXPR/RAYON_NUM_THREADS=2`, `MALLOC_ARENA_MAX=2`, `OMP_WAIT_POLICY=PASSIVE`, `KMP_BLOCKTIME=0`).
   - Strict AI model mutual exclusion & memory-pressure reclamation in `src/utils/model_lifecycle.py` (`evict_others()` before loading any heavy engine + periodic `evict_if_memory_pressure()` with `gc.collect()` and Linux `libc.so.6` `malloc_trim(0)`).
   - On-demand `clamscan` serialized behind an `asyncio.Semaphore(1)` in `src/utils/clam.py` that calls `model_lifecycle.unload_all()` first so signature loads never stack with resident AI models.
   - Lean SQLite connections in `database/db.py` (`PRAGMA journal_mode=WAL` in `init_db()`, `PRAGMA cache_size=-4000`, `mmap_size=0`, `temp_store=MEMORY`).
4. **Strict UI/UX Contract**:
   - **4-Button Main Menu (`/start`)**: `🧰 ابزارها` (Tools), `💎 ارز دیجیتال / Crypto`, `💬 پشتیبانی` (Support), and `🎬 فیلم و سریال` (Movies), arranged in a balanced 2x2 grid.
   - **Strict Button Color Rule**: ONLY `🔙 بازگشت` (`style="primary"`, blue) and `🏠 منوی اصلی` (`style="danger"`, red) carry colors. Every other Reply and Inline button MUST remain neutral (`style=None`).
   - **Smart Separation**: Contextual controls live as neutral Inline buttons inside glassmorphic `<blockquote>` cards (`utils/bot_ui.py`, BiDi-isolated); Reply keyboard holds clean navigation.
   - **Outgoing Typography**: `utils/typography.TidyOutgoingMiddleware` automatically prevents emoji spam and ensures clean spacing between emojis and Persian/English words.
5. **Universal Limit-Bypass Engine (`utils/limit_bypass.py`)**: Transparently bypasses Telegram's 50 MB upload cap (up to 500 MB in 45 MB streaming parts), 4096-char message ceiling, and multi-file album floods with timed auto-delete (`LIMIT_BYPASS_TTL_SECONDS`) and zero temp residue.
6. **Local PC Preview Safety (`UI_PREVIEW_MODE=1`)**: Menus, URL platform probing, and Inline interactions work live while heavy AI inference and large transcodes/downloads pause cleanly with `PreviewModeIdle`.

## Directory Layout & Portable Storage
- `main.py` — Bot entrypoint (auto-adds `src/` to `sys.path`), `orjson` fast JSON, `/health` engine telemetry, single-instance polling lock (`src/utils/instance_lock.py`), middlewares, dispatcher & temp cleaner.
- `src/` — Cleanly isolated Python runtime packages (`pythonpath = . src` in `pytest.ini`, `PYTHONPATH=/app/src:/app` in `Dockerfile`):
  - `src/core/` — `config.py` (`BASE_DIR` + `SRC_DIR`, 4 GB defaults & cross-platform CLI detection), `sections.py` (4 sections), `keyboards.py`, `handlers.py`, `admin_panel.py`, `middlewares.py`, `emoji_helper.py`, `custom_emojis.json`.
  - `src/engines/` — Isolated free/open-source AI & OCR runtimes: `stt_tinyasr.py` (native Rust `TinyASR` C ABI v10 via `ctypes` + Silero VAD + TinyLID + TinyPAR), `translation_ct2.py` (offline `CTranslate2 INT8 + SentencePiece` `en↔fa` + optional local Ollama/Cocoon open-weight proxy), `ocr_rapid.py` (`RapidOCR ONNX`), `registry.py` (live engine readiness).
  - `src/modules/` — 20 isolated feature modules (`handler.py` for Telegram/FSM UI + `service.py` for pure testable logic), including:
    - **Tools (10 top-level + sub-tools)**: `downloader` (`yt-dlp`, `concurrent_fragment_downloads=2`), `file_fetcher` (+ serialized on-demand `clamscan`), `converter` (31+ formats + hybrid Tesseract/RapidOCR + zero-warning PyMuPDF), `archiver`, `web_optimizer` (`pyoxipng` Rust + `mozjpeg-lossless-optimization` C in-memory pipeline), `quality` (`image_quality`, `video_quality`, `audio_quality`, `noise_cancelling`), `music_finder`, `qrcode_tool`, `voice_to_text` (`TinyASR` primary local CPU STT with automatic `faster-whisper` `base` INT8 + Silero VAD fallback), `translator` (6-tier free fallback incl. offline CTranslate2 neural `en↔fa`), `link_maker`, `website_host` (GitHub Pages + Cloudflare Pages + 24/7 Cloudflare Workers Telegram Bot deployer with ephemeral token handling).
    - **Crypto**: `crypto` (live markets, 34 coins, precious metals, frosted-glass 7-day charts, natural currency converter).
    - **Support**: `support` (SQLite tickets, photo screenshots, FAQ, admin `/reply`).
    - **Movies**: `movies` (Official Trailers & Metadata Hub — ZERO pirated/download scrapers; keyless IMDb, Cinemeta, Apple iTunes direct MP4 trailers, TVMaze, Jikan, AniList, Kitsu, Wikipedia FA, Wikidata SPARQL `P1651`/`P4015` keyless trailer lookup, and verified YouTube official trailers including per-season trailers).
  - `src/miniapp/` — Mini App Python API (`routes.py`, `tools_api.py` — Market, Instant Translator + QR + 20-Tool Catalog, Cloudflare/GitHub Deploy Hub & live Engine Status under strict CSP). Static frontend lives in `sites/miniapp/`.
  - `src/utils/` — `bot_ui.py`, `job_queue.py`, `limit_bypass.py`, `queue_manager.py`, `model_lifecycle.py`, `tg_files.py`, `http.py`, `proc.py`, `media_probe.py`, `clam.py`, `instance_lock.py`, `temp_cleaner.py`, `sys_health.py`, `typography.py`, `logger.py`.
- `sites/` — ALL websites consolidated in one dedicated top-level folder (Cloudflare Pages):
  - `sites/main/` — Main landing site (`chanteh.pages.dev`, 23 files)
  - `sites/prices/` — Live market & articles site + Worker (`chanteh-prices.pages.dev`, 21 files)
  - `sites/miniapp/` — Expanded 3-tab Persian RTL Telegram Mini App static frontend (`chanteh-miniapp.pages.dev`, served at `/miniapp`, 23 files)
- `database/` — `db.py` (async SQLite WAL schema with `cache_size=-4000`, `mmap_size=0`) & runtime `chanteh.db`.
- `models/` — Local offline AI models (git-ignored binaries, `.gitkeep` structure preserved):
  - `models/tinyasr/` — `en-fa.tzf`, `silero_vad.onnx`, `tinylid.bin`, `tinypar.tpar` (fetched via `scripts/build_tinyasr.py`)
  - `models/translate/` — Offline `CTranslate2` neural packs (`en_fa`, `fa_en`)
  - `models/whisper/` — `faster-whisper` (`base` ~141 MB default on 4 GB VPS / optional `small` ~464 MB)
  - `models/denoise/` — `dpdfnet2_48khz_hr.onnx`, `dpdfnet8.onnx`, `gtcrn_simple.onnx`
  - `models/sr/` — `realesr-general-x4v3.onnx`, `1x_SuperScale_SPAN.onnx`, `super_resolution_espcn_x3.onnx`, `face_detection_yunet_2023mar.onnx`
  - `models/hf/` — HuggingFace cache (`HF_HOME`)
- `tools/` — Git-ignored native binaries (`tools/tinyasr/tinyasr.dll` on Windows, `/app/tools/tinyasr/libtinyasr.so` in Docker).
- `tessdata/` — Offline OCR language data (`fas.traineddata`, `eng.traineddata`).
- `deploy/`, `scripts/`, `tests/`, `docs/`, `mcp_servers/`, `temp/`, `logs/`, `backups/`, `.agent/`, `.claude/` — Ops, verification, MCP stdio servers, runtime data, and local skills.

## Verification Baseline
- `scripts/chanteh_audit.py`: **PASS** (`files=110 callbacks=240 hollow=0 paid=0 style_err=0 temp_stray=0`).
- `pytest tests -n 2 --dist loadfile -q -W default`: **656 passed, 0 failed, 0 warnings**.

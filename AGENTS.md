# Chanteh agent rules

Use `.agent/skills/chanteh-project/SKILL.md` for product details and `.agent/rules/chanteh-invariants.md` for mandatory rules. See `.agent/skills/README.md` for retired aliases and `CLAUDE.md` for the overview.

## Scope and architecture
- Change only the files and UI explicitly requested. Respect narrower allowlists. Deploy only with explicit permission.
- `@ChantehTools_bot` uses Python 3.12, aiogram 3.34.0 and SQLite WAL (`PRAGMA cache_size=-4000`, `mmap_size=0`, `temp_store=MEMORY`) tuned for a **4 GB RAM / 2 vCPU AWS Lightsail VPS**. Use only free, keyless or local open-source backends.
- Keep Telegram updates, FSM, keyboards and replies in `src/modules/<name>/handler.py`, reusable logic in `service.py`, and AI/OCR/STT engine adapters in `src/engines/`. Resolve paths from `src/core/config.py`’s `BASE_DIR` and `SRC_DIR`.
- Polyglot native engines: `TelegramMessenger/TinyASR` (`dkaraush/tinyasr` @ `c2e03f26`, Apache-2.0, Rust `cdylib` -> Python `ctypes` via `src/engines/stt_tinyasr.py` + `scripts/build_tinyasr.py` + multi-stage `Dockerfile` builder) is the primary local CPU STT with automatic fallback to `faster-whisper` (`base` INT8). `src/modules/web_optimizer/service.py` uses `pyoxipng` (Rust) and `mozjpeg-lossless-optimization` (C) in-memory.
- 4 GB RAM / 2 vCPU invariants: keep `WHISPER_MODEL=base`, `AI_CPU_THREADS=2`, `FFMPEG_THREADS=2`, `MAX_CONCURRENT_JOBS=1`, `MODEL_IDLE_TIMEOUT_SECONDS=300`, `OMP/OPENBLAS/MKL/NUMEXPR/RAYON_NUM_THREADS=2`, `MALLOC_ARENA_MAX=2` across `Dockerfile`, `docker-compose.yml`, `deploy/chanteh.service`, `deploy/setup_vps.sh`, and `src/core/config.py`. Enforce `model_lifecycle.evict_others()` before loading any heavy AI engine, periodic `evict_if_memory_pressure()` + Linux `malloc_trim(0)`, and serialized on-demand `clamscan` (`asyncio.Semaphore(1)` + `model_lifecycle.unload_all()`).

## Product map
- `/start` has four sections in a 2×2 grid. Tools has ten top-level entries. Groups use `ch` or `ch <query>`. Crypto quotes and charts require real data.
- `8b780a5` covers saved video quality and cache expiry, selective ZIP extraction, searchable OCR PDFs, and audio speed and video note presets.
- Hidden `/admin` uses owner/helper permissions. Mandatory channels and groups have separate controls from the official channel.
- Plain `/start` is always open: it welcomes every private user and shows the four-button ۲×۲ menu before any membership check. Every other private feature entry (reply button, inline callback, media/file, command and protected deep link) is gated against the current active SQLite destinations. Owners, helper admins and groups bypass this gate. `core:chkjoin` performs a live, fail-closed check, shows only remaining destinations, clears the interrupted FSM state on success and resumes the latest action once, falling back to the main menu.
- Only simultaneous checks share `(user_id, channels_version)` for up to six seconds. Edits and owner `adm:refresh` increment the SQLite version and clear the cache. Support `@username`, links, IDs and forwarded posts, one-tap toggles and removal, and atomic weekly replacements. `adm:diag` runs live checks for both roles.
- `/admin` is a single-message Persian dashboard with live user/activity/ban/admin/force-join/cache KPIs, owner-only channel/role/system controls, helper-safe diagnostics and queues, paginated user cards with ban/unban/promote/demote/direct-message actions, and preview-confirm-progress summaries for direct and broadcast messages. Every input has inline `🔙 بازگشت` and `❌ انصراف`; stale callbacks cannot mutate newer panel state.
- Movies & Series is an Official Trailers & Metadata Hub (zero download scrapers, zero censorship version gate). Keyless metadata comes from Cinemeta, IMDb, TVMaze, Jikan, AniList, Kitsu, and Wikipedia FA; official trailers (including per-season trailers and episode previews) resolve from Cinemeta, IMDb JSON-LD, Apple iTunes direct `.m4v`/`.mp4`, Jikan, AniList, Kitsu, Wikidata SPARQL (`P1651`/`P4015`), and verified official YouTube channels.
- All website frontends live under `sites/` (`sites/main/`, `sites/prices/`, `sites/miniapp/`). All Python runtime code lives under `src/`.

## UI and safety
- Use plain Persian, non-nested `<blockquote>` cards and `bidi_safe()`. Explain the purpose, input with an example, output and one next step. Preserve filters across navigation.
- Only `🔙 بازگشت` may use `style="primary"` and `🏠 منوی اصلی` may use `style="danger"`. Every other button uses `style=None`.
- Reply keyboards are for navigation and require `input_field_placeholder`. Keep actions inline and bind every `callback_data` to a handler within 64 UTF-8 bytes.
- Use `utils/job_queue.py` for one cancellable Persian card per operation. Show receipt or queue position, processing and preparation for upload. Await `advance(3)` before sending, then await delivery inside the context. Remove the temporary card on success, cancellation and errors. Scope `/cancel` to the current user, chat and topic.
- Use isolated `tmp_path` SQLite databases for tests. Never modify `database/chanteh.db`, log secrets or commit `.env`, secrets, databases, logs, compiled binaries (`*.dll`, `*.so`, `*.exe`), model weights (`models/*` except `.gitkeep`), or temporary files.
- Never run Windows `venv` Python and Docker `chanteh-bot` concurrently on one token. Never change Windows Wi-Fi or Windscribe settings.

## Verification
Before reporting implementation work, run `.\venv\Scripts\python.exe scripts/chanteh_audit.py` and targeted `pytest -q`. Report exact results. Require `hollow=0, style_err=0, paid=0, temp_stray=0` and zero paid-API references across `src/`. Current verified baseline: `chanteh_audit.py` PASS (`files=110 callbacks=240 hollow=0 paid=0 style_err=0 temp_stray=0`) and full `pytest tests -n 2 --dist loadfile -q -W default` PASS (`656 passed, 0 warnings`). The unified skill includes the full suite command.

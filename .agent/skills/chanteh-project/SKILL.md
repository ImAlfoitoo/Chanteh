---
name: chanteh-project
description: Use before Chanteh code or UI changes. Covers architecture, media upgrades, force-join, movie filters, recommendations, provider ranking, UX rules and verification. Supersedes aliases in .agent/skills/README.md.
---

# Chanteh — unified project skill

Canonical short memory: `AGENTS.md` (repo root). Hard rules: `.agent/rules/chanteh-invariants.md`.
Long-form overview: `CLAUDE.md`. External mirror: `C:\Projects\Skills\اسکیل\chanteh-project\SKILL.md`.

## Stack & layout
- `@ChantehTools_bot` lives at `github.com/ImAlfoitoo/Chanteh` on `main`. Start locally with `venv\Scripts\python.exe main.py` or `Start_Chanteh.bat`.
- Python 3.12 · aiogram 3.34.0 · SQLite WAL (Turso/Hrana dual-mode in `database/db.py`) ·
  `UI_PREVIEW_MODE=0` in deployment. 100% free/keyless backends only — never add paid API keys.
- `handler.py` = Telegram/FSM/keyboards; `service.py` = pure testable logic. Respect the split.
- Paths resolve from `BASE_DIR` (`core/config.py`). Tests use tmp-path DBs only.

## Current state (do not regress)
- `/start`: 4 buttons — `🧰 ابزارها` · `💎 ارز دیجیتال / Crypto` · `💬 پشتیبانی` · `🎬 فیلم و سریال`.
- Tools: 10 top-level in `TOOL_LABELS` (incl. `🎙 تبدیل متن` → `voice_to_text`), nested sticker +
  website-host, quality hub with image/video/audio sub-tools and noise cancelling.
- Downloader: auto-detect from the link → inline actions → identify, download and send to Telegram → output-paired
  contextual actions (two per output). Link tokens use `UserTokenStore` with a 1800s TTL.
- In groups, `ch` and `ch <query>` use inline navigation. See `core/group_support.py`.
- Crypto has three flows (market status, live prices, calculator). Providers race in parallel
  for valid quotes. Report unavailable data honestly in Persian.
- Cloudflare Pages serves `chanteh.pages.dev` from `website/`, `chanteh-prices.pages.dev` from `website_prices/` and `chanteh-miniapp.pages.dev` from `miniapp/static/`. Deploy via `scripts/deploy_cloudflare.ps1` only with explicit permission.

## Progress, ownership and speed
- Heavy jobs use `run_job` and the two-worker FIFO. Other pipelines use `async with progress(message, uid, title) as status` or `job_workdir`. Nested steps reuse the active card. The first step acknowledges receipt or queue position. `run_limited` starts step 2 on admission. For standalone work use `await status.advance(2)`. Await `advance(3)` before sending and await the actual result inside the context. Throttle repeated details only. Keep cached Telegram file IDs on the immediate path.
- Use the human requester for callbacks. Keep the cancel token on edits and clean the temporary card in every exit path. `/cancel` is scoped to the requester, chat and topic. Use `run_blocking` for local workers that may write files and join them before cleanup. Cancelled split uploads remove the active part and controls.
- File Fetcher probes up to four links concurrently, preserves order and rejects stale plan messages. Translations keep the original text behind user-scoped expiring tokens. Music metadata and cover retrieval run together. Crypto pagination edits the same card and the chosen currency determines the first displayed price.

## Movies
- `modules/movies/handler.py` opens advanced filters via `mv:flt:menu`. Combine optional title, kind, version, genre, year/decade/era, minimum rating (5–9), runtime (≤30, 31–60 or >60 minutes) and status (ongoing or finished). Anime adds 1–12, 13–26 or 27+ episodes, or multiple seasons. Preserve criteria through pagination and refresh.
- Era filters use the premiere year (1888–2009, 2010–2020 inclusive, 2021 through the current UTC year). `modules/movies/catalog.py` supplements live metadata with 84 picks. Trends and suggestions interleave recent and classic films, series and anime before the middle era. Keep the live cache separate from these picks.
- `mv:t:` shows title info and the main trailer. Series and anime show seasons at this level. `mv:s:` opens the season trailer, version switches (`mv:sv:`) and 12 episodes per page. `mv:e:` opens the exact episode with trailer and best-source controls. Standalone movies offer the version and source at title level. Preserve the episode page when switching, going back or marking a season watched. One SQL statement updates the entire season. `mv:results` returns to the search or filtered page.
- `modules/movies/trailers.py` distinguishes main, season and episode promos. In `ranking.py`, check enabled public portals on an explicit request for the censored version. Require a matching detail page, episode, mode, file signature and exact size. Do not infer availability from a web page or substitute another version. Report unavailable sources truthfully.
- Providers are auto-selected without a site-name picker.
  `📥 دریافت از بهترین منبع` (`mv:auto:`) races eligible slots via
  `modules/movies/ranking.py:race_auto_provider`. Rank matching responses by descending net votes, lowest measured lookup latency and base priority. Confirmed سورن/تهران دابشو
  dubs show `🎙 دیدن با دوبله …` alongside the best-source action. After delivery, `👍 عالی بود`/`👎 ضعیف بود`
  (`mv:rt:`) votes persist in SQLite `movie_provider_votes` (toggle per user+provider+slug);
  net rating self-ranks the race and `service.select_best_portal_group(provider_scores=…, exclude_portal=…)`,
  and `🔄 تغییر منبع` (`mv:alt:`) moves to the next-ranked provider excluding the current one.

## Hidden `/admin` and force-join
- Keep owner/helper RBAC guards on callbacks and FSM input in `core/admin_panel.py`. The official channel has its own suggested/required toggle.
- `📢 عضویت اجباری` (`adm:join`) manages up to 20 channels or groups. Add by public `@username`, negative ID + invite link, or a forwarded channel/group post. Verify bot admin access before adding or enabling (`🧪 تست دسترسی ربات` = `adm:join:check`). The official-channel force toggle likewise refuses to arm without verified bot-admin access.
- `core/middlewares.py:membership_prompt` checks active entries concurrently for ordinary private-chat users. Admins bypass the gate. Show only unverified chats and `✅ عضو شدم / بررسی مجدد` (`core:chkjoin`) for a fresh check. Clear cached membership on configuration changes.
- Plain `/start` opens the welcome and 2×2 menu freely. Gate private feature messages, media, commands, deep-link operations and callbacks. Accept `member`, `administrator`, `creator`, or `restricted` with `is_member=True`. Check all active requirements, including the enabled forced official channel. Fail closed on API errors. Exempt owners, helpers and groups.
- `core:chkjoin` checks live and resumes the last deferred event once (in memory for 10 minutes). Keep required FSM context for an interrupted input. Without a target clear the FSM and open the main menu. Ignore consumed buttons.
- SQLite `membership_snapshot()` supplies the current list and `channels_version`. All channel edits and owner `adm:refresh` bump the version and clear the cache. Only simultaneous checks share a request, keyed by user and version for at most six seconds. Weekly swaps preserve activation, verify the new chat and check the original chat identity.
- Edit one private panel message. Use inline Back/Cancel for FSM input and single-use previews for broadcasts and direct messages. `adm:diag` runs bounded checks for both roles. `adm:refresh` reloads SQLite settings, prunes expired entries and renders fresh stats. Backups, maintenance, sponsors, role changes and messaging remain owner-only.
- Dashboard KPIs include sub-admin count, active mandatory-chat count and file-cache size; user profiles offer owner-only promote/demote (`adm:role:{uid}`) alongside ban/unban.

## Four media upgrades in `8b780a5`

### 1. Downloader preferred quality and cache TTL
- Pref key `downloader_quality` in `user_prefs` (`db.pref_get/set/clear`), codes
  `1080/720/480/360` = بهترین تا 1080p / 720p / 480p / کم‌حجم 360p (`QUALITY_OPTIONS` in handler).
- UI: `⚙️ کیفیت دلخواه` (`dl:pref:<tok>:menu`) → set/change (`dl:pref:<tok>:<code>`) or
  `پاک کردن انتخاب` (`dl:pref:<tok>:clear`). Saved pref adds a first-row one-tap shortcut
  `⭐ دانلود با کیفیت دلخواه …` (`dl:g:<tok>:<code>`) on video menus only. Validate the code
  against `QUALITY_OPTIONS` before persisting; verify by re-reading the pref after write.
- `file_cache.created_at` drives expiry: `FILE_CACHE_TTL_DAYS` (default 30) enforced on read
  (`get_cached_file`, `cache_get`) and by `db.prune_file_cache(max_age_days=None, max_rows=None)`
  (defaults from settings) — called by `utils/temp_cleaner.py` cleaner loop and admin panel.

### 2. Archiver selective ZIP extraction
- Entry: `.zip` sent to «📂 باز کردن فایل فشرده» (or directly on archiver home) →
  `service.zip_members(path)` validates (≤1000 entries, ≤250MB total, ≤500× per-file ratio;
  rejects encrypted/symlink/NUL/anchor/`..`/`:`/reserved/trailing-dot-or-space names).
  Zero-byte regular files are listed; directories are not.
- UI: paginated 8/screen inline keyboard `ar:zip:<token>:<idx|pN|send|all|cancel>`;
  handler checks token, owner, state, file and 15-minute expiry under `_collect_lock(uid)`.
  Accept stored and DEFLATE entries only to bound decompression memory.
- Extraction: `service.extract_selected(archive, dest, indices)` re-validates, streams with a
  hard `MAX_EXTRACT_BYTES` cap (headers can lie), writes per-index folders so duplicate
  basenames survive, and cleans up created folders on any failure. Delivery reuses `_process`
  (sequenced limit-bypass for many files; per-file Persian errors otherwise).

### 3. Searchable PDFs
- `cv:target:ocr_pdf` converts images and scanned PDFs into searchable PDFs. `modules/converter/service.py:_searchable_pdf` adds an invisible text layer one page at a time using available Persian and English data in `tessdata/`. Respect `PDF_IMAGE_LIMIT`, password checks and the 250 dpi / 3200 pixel bounds.

### 4. Audio speed and video notes
- `modules/audio_quality/service.py:SPEEDS` supports 0.75×, 1.25×, 1.5× and 2× playback via `atempo`, producing MP3 audio.
- `vq:q:note` in `modules/video_quality` center-crops to a square, scales to 640×640 at 30 fps, retains available audio and limits the clip to 59.9 seconds. Send with `answer_video_note`.

## Non-negotiables
- Follow the user's exact file and UI scope. Never change Windows Wi-Fi or Windscribe. Never log secrets or modify `database/chanteh.db`.
- Explain purpose, input steps with an example, expected output and one next action in everyday Persian. Avoid developer jargon and nested blockquotes. Offer one best source. Explain unavailable choices and give a next step without silently relaxing filters or changing censorship mode.
- Use persistent, resized Reply keyboards with a 1–64 character `input_field_placeholder`. Keep contextual actions inline. Use `safe_copy_btn()` for 1–256 character copy text.
- Keep `MAX_CONCURRENT_JOBS=2` and one sequential ONNX session. In preview mode keep menus, probes and live crypto interactive and return `ui_preview_notice_html()` for heavy jobs.
- UI: Persian glass `<blockquote>` cards + `bidi_safe()`; ONLY `🔙 بازگشت` (primary) and
  `🏠 منوی اصلی` (danger) colored, everything else `style=None`; Reply keyboard = navigation only.
- `callback_data` ≤64 UTF-8 bytes and always handled (audit `hollow=0`); `style_err=0`, `paid=0`, `temp_stray=0`.
- Never run `venv` Python and Docker against the same token; never commit `.env`/DBs/logs/temp.

## Debug & media ops (folded from retired stub skills)
- Reproduce with a pytest calling handlers directly with fake Message/State; common pitfalls:
  blocking call in handler (use `asyncio.to_thread`/`run_limited`), handler order (FSM before
  generic), `TelegramBadRequest` on raw HTML (always `html.escape`), missing `await`.
- External CLIs (ffmpeg/7z/soffice/tesseract/clamscan): `asyncio.create_subprocess_exec`
  (no shell), capture stderr, `asyncio.wait_for` timeout, run via `run_limited` (semaphore 2);
  check `tool()` presence and answer in Persian when missing; per-user workdirs under `temp/`,
  cleaned in `finally` (cleaner loop sweeps leftovers). Bot download cap ~20MB, upload via limit-bypass.

## Verify before reporting
Run the audit and targeted tests for touched modules. Report exact results. Check section entry screens with an isolated DB and measure live feeds separately. The media tests below cover the four upgrades.
```powershell
.\venv\Scripts\python.exe scripts/chanteh_audit.py   # must PASS 0/0/0/0
.\venv\Scripts\python.exe -m pytest tests/test_media_additions.py tests/test_session1_downloader_archiver.py -q
.\venv\Scripts\python.exe -m pytest -q tests/test_bot_journeys.py tests/test_job_queue.py tests/test_movies_ui.py
.\venv\Scripts\python.exe -m pytest -q   # full suite
```

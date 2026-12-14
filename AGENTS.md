# Chanteh agent rules

Use `.agent/skills/chanteh-project/SKILL.md` for product details and `.agent/rules/chanteh-invariants.md` for mandatory rules. See `.agent/skills/README.md` for retired aliases and `CLAUDE.md` for the overview.

## Scope and architecture
- Change only the files and UI explicitly requested. Respect narrower allowlists. Deploy only with explicit permission.
- `@ChantehTools_bot` uses Python 3.12, aiogram 3.34.0 and SQLite WAL with optional Turso/Hrana. Use only free, keyless or local open-source backends.
- Keep Telegram updates, FSM, keyboards and replies in `modules/<name>/handler.py` and reusable logic in `service.py`. Resolve paths from `core/config.py`’s `BASE_DIR`.

## Product map
- `/start` has four sections in a 2×2 grid. Tools has ten top-level entries. Groups use `ch` or `ch <query>`. Crypto quotes and charts require real data.
- `8b780a5` covers saved video quality and cache expiry, selective ZIP extraction, searchable OCR PDFs, and audio speed and video note presets.
- Hidden `/admin` uses owner/helper permissions. Mandatory channels and groups have separate controls from the official channel.
- Plain `/start` is always open: it welcomes every private user and shows the four-button ۲×۲ menu before any membership check. Every other private feature entry (reply button, inline callback, media/file, command and protected deep link) is gated against the current active SQLite destinations. Owners, helper admins and groups bypass this gate. `core:chkjoin` performs a live, fail-closed check, shows only remaining destinations, clears the interrupted FSM state on success and resumes the latest action once, falling back to the main menu.
- Membership results are keyed by `(user_id, channels_version)` and expire after a short TTL; all destination CRUD, official-channel changes and `adm:refresh` increment the SQLite version and clear the cache. The owner can add by `@username`, public/ID+invite input or forwarded post, toggle, delete with confirmation, and replace a weekly sponsor atomically. `adm:diag` runs live checks for both roles. Keep panel edits, input cancellation, role guards and single-use message confirmations intact.
- `/admin` is a single-message Persian dashboard with live user/activity/ban/admin/force-join/cache KPIs, owner-only channel/role/system controls, helper-safe diagnostics and queues, paginated user cards with ban/unban/promote/demote/direct-message actions, and preview-confirm-progress summaries for direct and broadcast messages. Every input has inline `🔙 بازگشت` and `❌ انصراف`; stale callbacks cannot mutate newer panel state.
- Movies rank eligible providers by net votes, then latency, then base priority. Advanced filters cover three eras. Use the same boundaries for six-category recommendations (before 2010, 2010–2020 inclusive, 2021 through the current year).
- Series and anime titles show the main trailer and real seasons. Inside a season, show the season trailer, version switch and paginated episodes. Only a selected episode or standalone movie may offer the best source. Recheck coordinates and version before delivery. Preserve the page, filters and verified links when navigating or voting.

## UI and safety
- Use plain Persian, non-nested `<blockquote>` cards and `bidi_safe()`. Explain the purpose, input with an example, output and one next step. Preserve filters and censorship choices.
- Only `🔙 بازگشت` may use `style="primary"` and `🏠 منوی اصلی` may use `style="danger"`. Every other button uses `style=None`.
- Reply keyboards are for navigation and require `input_field_placeholder`. Keep actions inline and bind every `callback_data` to a handler within 64 UTF-8 bytes.
- Use `utils/job_queue.py` for one cancellable Persian card per operation. Show receipt or queue position, processing and preparation for upload. Await `advance(3)` before sending, then await delivery inside the context. Remove the temporary card on success, cancellation and errors. Scope `/cancel` to the current user, chat and topic.
- Use isolated `tmp_path` SQLite databases for tests. Never modify `database/chanteh.db`, log secrets or commit `.env`, secrets, databases, logs or temporary files.
- Never run Windows `venv` Python and Docker `chanteh-bot` concurrently on one token. Never change Windows Wi-Fi or Windscribe settings.

## Verification
Before reporting implementation work, run `.\venv\Scripts\python.exe scripts/chanteh_audit.py` and targeted `pytest -q`. Report exact results. Require `hollow=0, style_err=0, paid=0, temp_stray=0` and zero paid-API references in `core/`, `utils/` and `modules/`. The unified skill includes the full suite command.

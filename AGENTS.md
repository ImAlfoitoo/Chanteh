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
- Force-Join is a strict private-chat gate (middleware + `/start` handler, fail-closed on API errors; only `member`/`administrator`/`creator` pass, owners/sub-admins exempt, groups exempt): unjoined users see only still-missing channels with `✅ عضو شدم / بررسی مجدد` (`core:chkjoin`, live recheck, FSM cleared on unlock). `/admin` dashboard shows sub-admin/active-mandatory/cache KPIs; join panel has `🧪 تست دسترسی ربات`, forwarded-post channel add, verified official-channel force toggle, and owner-only promote/demote from user profiles (`adm:role:`).
- Movies rank eligible providers by net votes, then latency, then base priority. Advanced filters cover three eras. Use the same boundaries for six-category recommendations (before 2010, 2010–2020 inclusive, 2021 through the current year).

## UI and safety
- Use plain Persian, non-nested `<blockquote>` cards and `bidi_safe()`. Explain the purpose, input with an example, output and one next step. Preserve filters and censorship choices.
- Only `🔙 بازگشت` may use `style="primary"` and `🏠 منوی اصلی` may use `style="danger"`. Every other button uses `style=None`.
- Reply keyboards are for navigation and require `input_field_placeholder`. Keep actions inline and bind every `callback_data` to a handler within 64 UTF-8 bytes.
- Use isolated `tmp_path` SQLite databases for tests. Never modify `database/chanteh.db`, log secrets or commit `.env`, secrets, databases, logs or temporary files.
- Never run Windows `venv` Python and Docker `chanteh-bot` concurrently on one token. Never change Windows Wi-Fi or Windscribe settings.

## Verification
Before reporting implementation work, run `.\venv\Scripts\python.exe scripts/chanteh_audit.py` and targeted `pytest -q`. Report exact results. Require `hollow=0, style_err=0, paid=0, temp_stray=0` and zero paid-API references in `core/`, `utils/` and `modules/`. The unified skill includes the full suite command.

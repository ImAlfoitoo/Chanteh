# telegram-ux-stability
Compact UX, anti-flood, FloodWait, and deployment checklist for Chanteh (full guides in `.agent/skills/`).

- **Happy/Unhappy Paths**: Minimize clicks; handle empty/corrupt/split/oversized inputs with clear Persian guidance (`utils/bot_ui.py`).
- **Throttling & Access**: Enforce `is_banned` + text-only anti-flood cooldown (NEVER throttle media/album uploads for multi-image PDF or Archiver).
- **Fair Queue**: Per-user lock + global `MAX_CONCURRENT_JOBS` semaphore prevents one user from starving others.
- **FloodWait**: Retry `TelegramRetryAfter` automatically with bounded sleep on all outgoing media sends.
- **Verification**: Run full `pytest -v`, clean `temp/` + caches, confirm single `main.py` instance with active lockfile.

---
name: debugging
description: Debug Chanteh failures: logs, tests, async pitfalls.
---
- Logs: `logs/chanteh.log` (rotating). Errors are caught by ErrorMiddleware and logged with traceback.
- Reproduce with a pytest in tests/ calling handlers directly with fake Message/State objects; use tmp_path DB via `db.set_path`.
- Common issues: blocking call in handler (use to_thread), handler order (FSM before generic), `TelegramBadRequest` on bad HTML (escape with `html.escape`), forgot `await`.
- Run: `venv\Scripts\python -m pytest -x -q`.

---
description: Run the sub-second static & hygiene audit across all Chanteh modules, callbacks, UI colors, paid-API guards, and temp/ directory.
---

1. Run the permanent audit script using the project virtual environment:
```powershell
.\venv\Scripts\python.exe -B scripts\chanteh_audit.py
```

2. Confirm exit code `0`, `0` hollow callbacks, `0` paid-API matches, `0` button style violations, and clean `temp/` (`.gitkeep` only).

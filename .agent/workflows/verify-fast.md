---
description: Fast parallel verification workflow (sub-second audit + pytest-xdist suite + rotating log check).
---

1. Run the `<1s` static and hygiene audit:
```powershell
.\venv\Scripts\python.exe -B scripts\chanteh_audit.py
```

2. Run the parallel pytest suite (excluding VPS-only AI model integration tests):
```powershell
.\venv\Scripts\python.exe -m pytest tests --ignore=tests\test_vps_ai_upgrades.py -n auto -q
```

3. Verify `temp/` contains only `.gitkeep` and inspect the tail of `logs/chanteh.log` when checking a running instance.

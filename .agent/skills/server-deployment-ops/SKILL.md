---
name: server-deployment-ops
description: Cross-platform Windows & Linux VPS deployment, process supervision, proxy/TUN alignment, SQLite WAL maintenance, and zero-downtime restart procedures for Chanteh.
---

# Cross-Platform Server Deployment & Operations (Windows + Linux)

## 1. Single-Instance Process Hygiene
- Telegram long-polling MUST run strictly as ONE process per bot token (`utils/instance_lock.py` -> `logs/chanteh.lock` + `.pid`).
- Before restarting: terminate existing `main.py` cleanly, wait for exit, then start ONE new instance with `python -B main.py` (suppresses `__pycache__` churn on synced folders like OneDrive).

## 2. Environment & Proxy/VPN Alignment
- `.env` stays local and git-ignored; never hardcode secrets or tokens.
- **TUN VPN / Direct VPS outside Iran**: leave `PROXY_URL=` empty.
- **Local HTTP/SOCKS5 proxy**: set `PROXY_URL=socks5://127.0.0.1:PORT` or `http://127.0.0.1:PORT` (`utils/http.py` automatically bypasses proxy for localhost).
- Optional `COOKIES_FILE` (or root `cookies.txt`) enables authenticated `yt-dlp` / `gallery-dl` extraction on datacenter IPs without code changes.

## 3. Cross-Platform CLI Detection
- `core/config.py` auto-detects `ffmpeg`, `7z`/`7za`/`7zz`, `soffice`/`libreoffice`, `tesseract`, `clamscan`, `freshclam` on both Windows (`Program Files`, WinGet) and Linux (`/usr/bin`, `/usr/local/bin`, `/snap/bin`), with `.env` `*_PATH` overrides.
- Linux server bootstrap:
  ```bash
  sudo apt update && sudo apt install -y ffmpeg p7zip-full libreoffice tesseract-ocr tesseract-ocr-fas clamav
  python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
  ```

## 4. Linux `systemd` Unit Blueprint
```ini
[Unit]
Description=Chanteh Telegram Bot
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/chanteh
ExecStart=/opt/chanteh/venv/bin/python -B main.py
Restart=on-failure
RestartSec=5
KillSignal=SIGINT
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
```

## 5. Storage & Cleanup Hygiene
- Exclude `venv/`, `temp/`, `models/`, `clamdb/`, `logs/` from OneDrive or backup sync churn.
- Keep `database/chanteh.db` in SQLite WAL mode with `busy_timeout=5000`.
- Verify `temp/` contains only `.gitkeep` after maintenance runs.

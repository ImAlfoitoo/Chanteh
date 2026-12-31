# Chanteh (`@ChantehTools_bot`) — Production Linux VPS Deployment Checklist

Target profile: **Ubuntu 22.04 / 24.04 LTS or Debian 12+ (`CPU-only`, `4 GB RAM`, `2 vCPU` AWS Lightsail)**.

---

## 1. Pre-Transfer Preparation (Local Workstation)
1. Stop any local polling instance on your Windows PC (`Ctrl+C` in terminal or close `Start_Chanteh.bat`) so the VPS will never hit Telegram `409 Conflict` when starting.
2. Verify the local regression suite passes:
   ```powershell
   .\venv\Scripts\python.exe -m pytest tests --ignore=tests\test_vps_ai_upgrades.py -q
   ```

---

## 2. Upload Code & Offline Models (`~640 MB`) to `/opt/chanteh`
From your local machine, sync the project code, `models/`, and `tessdata/` (excluding local `venv/`, `.env`, `temp/`, `logs/`, and `database/chanteh.db` unless migrating existing links/users):

```bash
ssh root@YOUR_VPS_IP "mkdir -p /opt/chanteh"

rsync -avz --progress \
  --exclude 'venv/' \
  --exclude '.env' \
  --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --exclude 'temp/*' \
  --exclude 'logs/*' \
  --exclude 'database/*.db*' \
  ./ root@YOUR_VPS_IP:/opt/chanteh/
```

---

## 3. Run Idempotent VPS Provisioning Script
SSH into the VPS and run `deploy/setup_vps.sh`:

```bash
ssh root@YOUR_VPS_IP
cd /opt/chanteh
sudo bash deploy/setup_vps.sh /opt/chanteh
```

What `setup_vps.sh` configures automatically:
- Installs `ffmpeg`, `p7zip-full`, `libreoffice`, `tesseract-ocr` (`eng` + `fas`), `clamav` / `freshclam`, and `python3-venv`.
- Disables resident `clamav-daemon` / `clamav-freshclam` so ClamAV runs strictly on-demand without holding ~1.2 GB RAM, and provisions a 2 GB `/swapfile` if missing.
- Creates dedicated non-root system user `chanteh` and canonical portable folders (`database/`, `logs/`, `temp/`, `clamdb/`, `models/{whisper,tinyasr,denoise,sr,translate,hf}/`, `tools/tinyasr/`, `tessdata/`).
- Builds `/opt/chanteh/venv` with `--no-cache-dir` and installs pinned `requirements.txt` and `requirements-perf.txt`.
- Installs `/etc/systemd/system/chanteh.service` (`MemoryHigh=2800M`, `MemoryMax=3400M`, `MemorySwapMax=2G`, `CPUQuota=180%`, `Restart=always`, `UI_PREVIEW_MODE=0`, `WHISPER_MODEL=base`, `MAX_CONCURRENT_JOBS=1`).

---

## 4. Configure Production `.env`
Edit `/opt/chanteh/.env` (`chmod 600` is already enforced):

```ini
BOT_TOKEN=YOUR_BOTFATHER_TOKEN
ADMIN_ID=YOUR_NUMERIC_TELEGRAM_USER_ID
SUPPORT_USERNAME=@YourSupportHandle
PROXY_URL=
UI_PREVIEW_MODE=0
WHISPER_MODEL=base
MODEL_IDLE_TIMEOUT_SECONDS=300
MAX_CONCURRENT_JOBS=1
AI_CPU_THREADS=2
FFMPEG_THREADS=2
STORAGE_MAX_TEMP_MB=1024
STORAGE_MIN_FREE_GB=8
LIMIT_BYPASS_TTL_SECONDS=45
LIMIT_BYPASS_CHUNK_MB=45
LIMIT_BYPASS_MAX_FILE_MB=500
LIMIT_BYPASS_ITEM_THRESHOLD=5
```

---

## 5. Run Full VPS Verification (Including Neural AI Suite)
Before starting long-polling, run the full test suite (including `test_vps_ai_upgrades.py`) as the `chanteh` user:

```bash
sudo -u chanteh /opt/chanteh/venv/bin/python -m pytest /opt/chanteh/tests -q
```

---

## 6. Launch & Post-Deploy Health Checks
1. **Start and enable `chanteh.service`:**
   ```bash
   sudo systemctl enable --now chanteh
   sudo systemctl status chanteh
   ```
2. **Verify startup CLI detection & single-instance lock (`logs/chanteh.lock`):**
   ```bash
   sudo journalctl -u chanteh -n 40 --no-pager
   ```
   Confirm every CLI (`ffmpeg`, `7z`, `soffice`, `tesseract`, `clamscan`, `freshclam`) logs a resolved binary path (not `MISSING`) and `ui_preview_mode=False`.
3. **In-Telegram Smoke Check:**
   - Send `/start` to `@ChantehTools_bot` → verify the `3x2` main menu renders immediately.
   - Send `/admin` from your `ADMIN_ID` account → verify CPU, RAM (`< 200 MB` idle, `< 1.4 GB` under AI load with auto-eviction), free SSD, `temp: 0.0 KB (0 فایل)`, and `5/6` or `6/6` local tools ready.
   - Test 1 real AI flow (e.g., short voice note in «صوت به متن» or photo in «افزایش کیفیت عکس») and confirm automatic temp cleanup + `MODEL_IDLE_TIMEOUT_SECONDS=300` idle RAM reclamation.

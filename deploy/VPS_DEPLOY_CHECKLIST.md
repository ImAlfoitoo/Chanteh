# Chanteh (`@ChantehTools_bot`) — Google Cloud (`e2-custom-4-6144`) Deployment Checklist

Target profile: **Google Cloud Compute Engine `e2-custom-4-6144` (`4 vCPU`, `6 GB RAM`, `60–80 GB SSD`, `Ubuntu 24.04 LTS`, `Standard Network Tier`)**.

---

## 1. Pre-Transfer Preparation & GCP VM Networking
1. Stop any local polling instance on your workstation (`Ctrl+C` or close `Start_Chanteh.bat`) to avoid Telegram `409 Conflict` when starting on GCP.
2. Run the local regression suite before uploading:
   ```powershell
   .\venv\Scripts\python.exe -m pytest tests/test_gcp_6gb_engines.py tests/test_tinyasr_engine.py tests/test_lightsail_4gb_optimizations.py tests/test_v1_part2_backend_hardening.py tests/test_lightweight_server_and_qr_media.py -q
   ```
3. **GCP VPC Firewall & Network Tier Notes**:
   - Select **Standard Network Tier** for predictable egress pricing. Reserve a static external IP only if DNS points directly to the VM (otherwise ephemeral IP works fine with Cloudflare Tunnel).
   - Keep port **`7860` PRIVATE** (never open `tcp:7860` in GCP VPC firewall; bind to `127.0.0.1:7860`).
   - Open **`tcp:80`** and **`tcp:443`** ONLY if terminating HTTPS with **Caddy** / Nginx on the VM. If using a **Cloudflare Tunnel (`cloudflared`)**, no inbound web ports need to be opened at all!
   - Keep SSH (`tcp:22`) restricted to your IP or use IAP (`gcloud compute ssh`).

---

## 2. Upload Code, Offline Models & Upgraded `tessdata_best`
Sync the repo, `models/` (~971 MiB including TinyASR dual-pack `fa.tzf` + `en-fa.tzf`), and `tessdata/` (`tessdata_best/fas.traineddata` + `eng.traineddata`) to `/opt/chanteh`:

```bash
ssh USER@YOUR_GCP_IP "sudo mkdir -p /opt/chanteh && sudo chown USER:USER /opt/chanteh"

rsync -avz --progress \
  --exclude 'venv/' \
  --exclude '.env' \
  --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --exclude 'temp/*' \
  --exclude 'logs/*' \
  --exclude 'database/*.db*' \
  ./ USER@YOUR_GCP_IP:/opt/chanteh/
```

---

## 3. Provision Ubuntu 24.04 (systemd Bare-Metal OR Docker Compose)

### Option A — Bare-Metal `systemd` (Recommended)
```bash
cd /opt/chanteh
sudo bash deploy/setup_vps.sh /opt/chanteh
```
What `setup_vps.sh` configures:
- Installs `7zip` (or `p7zip-full`), `ffmpeg`, `libreoffice`, `tesseract-ocr` (`eng` + `fas`), `clamav` / `freshclam`, `fonts-dejavu-core`, `fonts-noto-core`, `libgl1`, `libglib2.0-0`, **`nodejs`** (for `yt-dlp` YouTube JS challenges), `git`, `build-essential`, and `python3-venv`.
- Disables resident `clamav-daemon` / `clamav-freshclam` (~1.2 GB RAM saved; on-demand `clamscan` only) and creates a **2 GB `/swapfile`**.
- Creates non-root user `chanteh` and portable folders (`database/`, `logs/`, `temp/`, `clamdb/`, `tessdata/`, `models/{whisper,tinyasr,denoise,sr,translate,hf}/`, `tools/tinyasr/`).
- Installs `requirements.txt` and `requirements-perf.txt` into `/opt/chanteh/venv`.
- Runs `scripts/build_tinyasr.py --download-models` to stage TinyASR dual-pack (`en-fa.tzf`, `fa.tzf`, `silero_vad.onnx`, `tinylid.bin`, `tinypar.tpar`) and builds `tools/tinyasr/libtinyasr.so` when `cargo` (Rust >= 1.85) is installed.
- Installs `/etc/systemd/system/chanteh.service` (`CPUQuota=360%`, `MemoryHigh=4200M`, `MemoryMax=4900M`, `MemorySwapMax=2G`, `PORT=7860`, `PYTHONPATH=/opt/chanteh/src:/opt/chanteh`, `TESSDATA_DIR=/usr/share/tesseract-ocr/5/tessdata`, `WHISPER_MODEL=small`, `AI_CPU_THREADS=4`, `FFMPEG_THREADS=3`).

> **Note:** On systemd, if `/opt/chanteh/tessdata` contains `tessdata_best/fas.traineddata`, `apply_environment()` uses it automatically; if empty, it safely falls back to `/usr/share/tesseract-ocr/5/tessdata`.

### Option B — Docker Compose
```bash
cd /opt/chanteh
python3 scripts/build_tinyasr.py --download-models --models-dir ./models/tinyasr
docker compose up -d --build
```
The Dockerfile sparse-checkouts `dkaraush/tinyasr` at pinned commit `c2e03f26`, compiles `libtinyasr.so`, installs `nodejs` + Persian Noto fonts, and applies the GCP `4.0` vCPU / `4864m` RAM (`6912m` mem+swap) limits.

---

## 4. Configure Production `.env`
Edit `/opt/chanteh/.env` (`chmod 600`):

```ini
BOT_TOKEN=YOUR_BOTFATHER_TOKEN
ADMIN_ID=YOUR_NUMERIC_TELEGRAM_USER_ID
SUPPORT_USERNAME=@YourSupportHandle
PROXY_URL=
PORT=7860
MINI_APP_URL=https://YOUR_DOMAIN/miniapp
UI_PREVIEW_MODE=0
WHISPER_MODEL=small
MODEL_IDLE_TIMEOUT_SECONDS=600
MAX_CONCURRENT_JOBS=1
AI_CPU_THREADS=4
FFMPEG_THREADS=3
STORAGE_MAX_TEMP_MB=4096
STORAGE_MIN_FREE_GB=12
LIMIT_BYPASS_TTL_SECONDS=45
LIMIT_BYPASS_CHUNK_MB=45
LIMIT_BYPASS_MAX_FILE_MB=500
LIMIT_BYPASS_ITEM_THRESHOLD=5
```

---

## 5. HTTPS for Telegram Mini App (`MINI_APP_URL`)
- **Caddy (recommended if you have a domain pointing to the GCP IP):**
  ```caddyfile
  your-domain.example {
      reverse_proxy 127.0.0.1:7860
  }
  ```
  Ensure GCP VPC firewall allows `tcp:80,443` and keeps `tcp:7860` closed.
- **Cloudflare Named Tunnel (zero open inbound ports):**
  Run `cloudflared` pointing `https://miniapp.your-domain.example` → `http://127.0.0.1:7860`, then set `MINI_APP_URL=https://miniapp.your-domain.example/miniapp`.

---

## 6. Optional: Offline 8-Language Translation (`NLLB-200 CT2 INT8`)
Chanteh runs Argos `en_fa` / `fa_en` offline out of the box (~256 MiB). To unlock offline translation across all 8 languages (`fa`, `en`, `ar`, `tr`, `de`, `fr`, `ru`, `es`) on your 60–80 GB GCP SSD, download `JustFrederik/nllb-200-distilled-600M-ct2-int8` (`model.bin`, `sentencepiece.bpe.model`, `shared_vocabulary.txt`, `config.json` — ~635 MB, `CC-BY-NC-4.0`) into `/opt/chanteh/models/translate/nllb/`. Chanteh auto-detects `sentencepiece.bpe.model` with zero extra Python packages.

---

## 7. Verify & Launch
```bash
# Run verification suite as chanteh
sudo -u chanteh /opt/chanteh/venv/bin/python -m pytest /opt/chanteh/tests/test_gcp_6gb_engines.py /opt/chanteh/tests/test_tinyasr_engine.py -q

# Start & enable service
sudo systemctl enable --now chanteh
sudo systemctl status chanteh

# Verify local /health endpoint (PORT=7860 bound privately)
curl -fsS http://127.0.0.1:7860/health | python3 -m json.tool
```
Confirm `tinyasr_ready: true`, `tinyasr_fa_pack: true`, `tinyasr_en_fa_pack: true`, and all CLI binaries resolved in `sudo journalctl -u chanteh -n 40 --no-pager`.

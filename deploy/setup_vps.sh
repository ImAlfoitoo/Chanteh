#!/usr/bin/env bash
# ==============================================================================
# Chanteh (@ChantehTools_bot) — Idempotent Ubuntu 24.04 GCP Setup Script
# Target: Google Cloud e2-custom-4-6144 (4 vCPU, 6 GB RAM, 60-80 GB SSD, Ubuntu 24.04 LTS)
# Usage:  sudo bash deploy/setup_vps.sh [/opt/chanteh]
# ==============================================================================
set -euo pipefail

APP_DIR="${1:-/opt/chanteh}"
APP_USER="${APP_USER:-chanteh}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

echo "[1/7] Installing required open-source system CLI packages (Ubuntu 24.04)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    build-essential \
    ffmpeg \
    libreoffice \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-fas \
    clamav \
    clamav-freshclam \
    fonts-dejavu-core \
    fonts-noto-core \
    libgl1 \
    libglib2.0-0 \
    nodejs \
    "${PYTHON_BIN}" \
    "${PYTHON_BIN}-venv" \
    "${PYTHON_BIN}-pip"

# Ubuntu 24.04 prefers 7zip; fall back to p7zip-full on older images.
apt-get install -y --no-install-recommends 7zip || apt-get install -y --no-install-recommends p7zip-full

# Optional Chromaprint audio fingerprinter (non-fatal if absent in minimal mirrors)
apt-get install -y --no-install-recommends libchromaprint-tools || true

# Ensure no resident ClamAV daemon consumes ~1.2 GB RAM (bot runs on-demand clamscan only)
systemctl disable --now clamav-daemon clamav-freshclam 2>/dev/null || true

# Ensure 2 GB swapfile exists for 6 GB RAM spike protection (e.g. ClamAV / LibreOffice / NLLB)
if [[ -z "$(swapon --show --noheadings 2>/dev/null || true)" && ! -f /swapfile ]]; then
    echo "  -> Creating 2 GB swapfile at /swapfile..."
    (fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none)
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "[2/7] Ensuring dedicated non-root service user '${APP_USER}'..."
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
    useradd --system --create-home --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${APP_USER}"
fi

echo "[3/7] Preparing canonical portable directories under ${APP_DIR}..."
mkdir -p \
    "${APP_DIR}/database" \
    "${APP_DIR}/logs" \
    "${APP_DIR}/temp" \
    "${APP_DIR}/tools" \
    "${APP_DIR}/tools/tinyasr" \
    "${APP_DIR}/clamdb" \
    "${APP_DIR}/tessdata" \
    "${APP_DIR}/models/whisper" \
    "${APP_DIR}/models/tinyasr" \
    "${APP_DIR}/models/denoise" \
    "${APP_DIR}/models/sr" \
    "${APP_DIR}/models/translate" \
    "${APP_DIR}/models/hf"

if [[ ! -f "${APP_DIR}/.env" && -f "${APP_DIR}/.env.example" ]]; then
    cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
    sed -i 's/^UI_PREVIEW_MODE=.*/UI_PREVIEW_MODE=0/' "${APP_DIR}/.env" || true
    echo "  -> Created ${APP_DIR}/.env from .env.example (fill BOT_TOKEN and ADMIN_ID before starting!)."
fi

echo "[4/7] Creating Python virtual environment and installing requirements..."
if [[ ! -x "${APP_DIR}/venv/bin/python" ]]; then
    "${PYTHON_BIN}" -m venv "${APP_DIR}/venv"
fi
"${APP_DIR}/venv/bin/pip" install --upgrade --no-cache-dir pip wheel
if [[ -f "${APP_DIR}/requirements.txt" ]]; then
    "${APP_DIR}/venv/bin/pip" install --no-cache-dir -r "${APP_DIR}/requirements.txt"
fi
if [[ -f "${APP_DIR}/requirements-perf.txt" ]]; then
    "${APP_DIR}/venv/bin/pip" install --no-cache-dir -r "${APP_DIR}/requirements-perf.txt"
fi

echo "[5/7] Downloading TinyASR dual-pack models (and building libtinyasr.so if cargo is present)..."
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"
if [[ -f "${APP_DIR}/scripts/build_tinyasr.py" ]]; then
    sudo -u "${APP_USER}" "${APP_DIR}/venv/bin/python" "${APP_DIR}/scripts/build_tinyasr.py" --download-models --models-dir "${APP_DIR}/models/tinyasr" || true
    if command -v cargo >/dev/null 2>&1; then
        sudo -u "${APP_USER}" "${APP_DIR}/venv/bin/python" "${APP_DIR}/scripts/build_tinyasr.py" --build --out-dir "${APP_DIR}/tools/tinyasr" || true
    else
        echo "  -> cargo not found; install Rust >= 1.85 and rerun scripts/build_tinyasr.py --build to enable native TinyASR (or copy prebuilt libtinyasr.so)."
    fi
fi

echo "[6/7] Seeding local ClamAV signature database (best-effort) and permissions..."
chmod 750 "${APP_DIR}" "${APP_DIR}/database" "${APP_DIR}/logs" "${APP_DIR}/temp"
if [[ -f "${APP_DIR}/.env" ]]; then
    chmod 600 "${APP_DIR}/.env"
fi
if command -v freshclam >/dev/null 2>&1; then
    sudo -u "${APP_USER}" freshclam --datadir="${APP_DIR}/clamdb" --quiet || true
fi

echo "[7/7] Installing systemd unit (/etc/systemd/system/chanteh.service)..."
if [[ -f "${APP_DIR}/deploy/chanteh.service" ]]; then
    sed "s|/opt/chanteh|${APP_DIR}|g" "${APP_DIR}/deploy/chanteh.service" > /etc/systemd/system/chanteh.service
    chmod 644 /etc/systemd/system/chanteh.service
    systemctl daemon-reload
fi

echo ""
echo "=============================================================================="
echo "Chanteh GCP e2-custom-4-6144 provisioning complete (service staged, NOT started)."
echo "Next steps:"
echo "  1. Edit ${APP_DIR}/.env (set BOT_TOKEN, ADMIN_ID, PORT=7860, UI_PREVIEW_MODE=0)"
echo "  2. Sync offline models (models/ + tessdata_best/fas.traineddata) into ${APP_DIR}"
echo "  3. Enable & start: sudo systemctl enable --now chanteh"
echo "  4. Tail logs:      sudo journalctl -u chanteh -f"
echo "=============================================================================="

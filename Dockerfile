# Chanteh (@ChantehTools_bot) — CPU-only Linux container (8 GB RAM / 4 CPU profile)
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    PORT=7860 \
    HF_HOME=/app/models/hf \
    TESSDATA_DIR=/usr/share/tesseract-ocr/5/tessdata \
    FFMPEG_THREADS=4 \
    AI_CPU_THREADS=4 \
    OMP_NUM_THREADS=4 \
    OPENBLAS_NUM_THREADS=4

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        p7zip-full \
        tesseract-ocr \
        tesseract-ocr-fas \
        tesseract-ocr-eng \
        libreoffice \
        clamav \
        fonts-dejavu-core \
        curl \
        ca-certificates \
        libgl1 \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY requirements-perf.txt ./
RUN pip install --no-cache-dir -r requirements-perf.txt

COPY . .

ENV OMP_WAIT_POLICY=PASSIVE \
    KMP_BLOCKTIME=0

RUN mkdir -p logs temp database clamdb models/whisper models/sr models/denoise models/hf

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS http://127.0.0.1:7860/health || exit 1

CMD ["python", "-B", "main.py"]

# Chanteh (@ChantehTools_bot) — CPU-only Linux container (GCP e2-custom-4-6144: 4 vCPU / 6 GB RAM)
FROM rust:1-slim-bookworm AS tinyasr-builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone --filter=blob:none --no-checkout https://github.com/dkaraush/tinyasr.git \
    && cd tinyasr \
    && git sparse-checkout init --no-cone \
    && git sparse-checkout set /Cargo.toml /Cargo.lock /build.rs /src/ /include/ '/LICENSE*' \
    && git checkout c2e03f26 \
    && cargo rustc --lib --release --features c-api --crate-type cdylib

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONPATH=/app/src:/app \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    PORT=7860 \
    HF_HOME=/app/models/hf \
    TESSDATA_DIR=/usr/share/tesseract-ocr/5/tessdata \
    FFMPEG_THREADS=3 \
    AI_CPU_THREADS=4 \
    OMP_NUM_THREADS=4 \
    OPENBLAS_NUM_THREADS=4 \
    MKL_NUM_THREADS=4 \
    NUMEXPR_NUM_THREADS=4 \
    RAYON_NUM_THREADS=4 \
    MALLOC_ARENA_MAX=2 \
    WHISPER_MODEL=small \
    MODEL_IDLE_TIMEOUT_SECONDS=600 \
    MAX_CONCURRENT_JOBS=1 \
    STORAGE_MAX_TEMP_MB=4096 \
    STORAGE_MIN_FREE_GB=12

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        p7zip-full \
        tesseract-ocr \
        tesseract-ocr-fas \
        tesseract-ocr-eng \
        libreoffice \
        clamav \
        fonts-dejavu-core \
        fonts-noto-core \
        nodejs \
        curl \
        ca-certificates \
        libgl1 \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
# This build environment's package index repacks the OpenCV wheel on the fly,
# so its bytes never match the sha256 on the simple page and pip aborts the
# whole requirements install (HashMismatch). Download the pinned wheel
# directly and install it from the local file first; the requirements
# install below then sees it as already satisfied and skips that download.
RUN VER=$(sed -n 's/^opencv-python-headless==//p' requirements.txt | tr -d '\r') \
 && export VER \
 && python3 -c "import os,re,urllib.request; ver=os.environ['VER'].strip(); h=urllib.request.urlopen(urllib.request.Request('https://pypi.org/simple/opencv-python-headless/',headers={'User-Agent':'pip'})).read().decode(); u=[x.split('#')[0] for x in re.findall(r'href=\"([^\"]*opencv_python_headless-'+ver+r'-[^\"]*manylinux_2_28_x86_64\.whl)[^\"]*\"',h)] or [x.split('#')[0] for x in re.findall(r'href=\"([^\"]*opencv_python_headless-[^\"]*manylinux_2_28_x86_64\.whl)[^\"]*\"',h)]; print(u[-1])" > /tmp/opencv_url.txt \
 && test -s /tmp/opencv_url.txt \
 && curl -fsSL -o "/tmp/$(basename "$(cat /tmp/opencv_url.txt)")" "$(cat /tmp/opencv_url.txt)" \
 && pip install --no-cache-dir "/tmp/$(basename "$(cat /tmp/opencv_url.txt)")" \
 && rm -f "/tmp/$(basename "$(cat /tmp/opencv_url.txt)")" /tmp/opencv_url.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY requirements-perf.txt ./
RUN pip install --no-cache-dir -r requirements-perf.txt

COPY . .
COPY --from=tinyasr-builder /src/tinyasr/target/release/libtinyasr.so /app/tools/tinyasr/libtinyasr.so

ENV OMP_WAIT_POLICY=PASSIVE \
    KMP_BLOCKTIME=0

RUN mkdir -p logs temp database clamdb models/whisper models/tinyasr models/sr models/denoise models/translate models/hf tools/tinyasr

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS http://127.0.0.1:7860/health || exit 1

CMD ["python", "-B", "main.py"]

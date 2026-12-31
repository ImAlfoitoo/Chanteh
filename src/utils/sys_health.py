"""Lightweight cross-platform system health & resource snapshot for /admin and diagnostics."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from core.config import BASE_DIR, SR_DIR, TEMP_DIR, TOOLS, settings
from utils.queue_manager import get_manager


@dataclass(frozen=True)
class HealthSnapshot:
    cpu_percent: float
    process_ram_mb: float
    system_ram_percent: float
    disk_free_gb: float
    temp_bytes: int
    temp_items: int
    active_jobs: int
    waiting_jobs: int
    job_limit: int
    tools_ready: int
    tools_total: int
    sr_models: int
    whisper_loaded: bool
    tinyasr_ready: bool = False
    tinyasr_models: tuple[str, ...] = ()


def _dir_usage(directory: Path) -> tuple[int, int]:
    if not directory.exists():
        return 0, 0
    total = 0
    count = 0
    for p in directory.rglob("*"):
        if p.name == ".gitkeep":
            continue
        if p.is_file():
            try:
                total += p.stat().st_size
                count += 1
            except OSError:
                continue
    return total, count


def collect_health() -> HealthSnapshot:
    """Gather current process/host resource usage without blocking."""
    cpu_pct = 0.0
    proc_ram_mb = 0.0
    sys_ram_pct = 0.0
    try:
        import psutil

        proc = psutil.Process(os.getpid())
        proc_ram_mb = proc.memory_info().rss / (1024 * 1024)
        sys_ram_pct = float(psutil.virtual_memory().percent)
        cpu_pct = float(psutil.cpu_percent(interval=None))
    except Exception:
        pass

    try:
        disk_free_gb = shutil.disk_usage(BASE_DIR).free / (1024**3)
    except OSError:
        disk_free_gb = 0.0

    temp_bytes, temp_items = _dir_usage(TEMP_DIR)
    qm = get_manager()
    tools_ready = sum(1 for v in TOOLS.values() if v)
    sr_models = len(list(SR_DIR.glob("*.onnx"))) if SR_DIR.exists() else 0

    whisper_loaded = False
    try:
        from modules.voice_to_text import service as vt_service

        whisper_loaded = vt_service.is_model_loaded()
    except Exception:
        pass

    tinyasr_ready = False
    tinyasr_models: tuple[str, ...] = ()
    try:
        from engines import stt_tinyasr

        ta_status = stt_tinyasr.get_status()
        tinyasr_ready = bool(ta_status.get("ready"))
        tinyasr_models = tuple(ta_status.get("models_available") or ())
    except Exception:
        pass

    return HealthSnapshot(
        cpu_percent=round(cpu_pct, 1),
        process_ram_mb=round(proc_ram_mb, 1),
        system_ram_percent=round(sys_ram_pct, 1),
        disk_free_gb=round(disk_free_gb, 1),
        temp_bytes=temp_bytes,
        temp_items=temp_items,
        active_jobs=qm.active_jobs,
        waiting_jobs=qm.waiting_jobs,
        job_limit=qm.limit,
        tools_ready=tools_ready,
        tools_total=len(TOOLS),
        sr_models=sr_models,
        whisper_loaded=whisper_loaded,
        tinyasr_ready=tinyasr_ready,
        tinyasr_models=tinyasr_models,
    )


def format_health_html(snap: HealthSnapshot | None = None) -> str:
    s = snap or collect_health()
    temp_kb = round(s.temp_bytes / 1024, 1)
    whisper_txt = "بارگذاری‌شده" if s.whisper_loaded else "آماده (در حالت انتظار)"
    tiny_txt = f"آماده ({', '.join(s.tinyasr_models)})" if s.tinyasr_ready and s.tinyasr_models else ("آماده" if s.tinyasr_ready else "غیرفعال")
    return (
        f"⚙️ <b>وضعیت سیستم:</b>\n"
        f"• CPU: <code>{s.cpu_percent}%</code> | سقف FFmpeg: <code>{settings.ffmpeg_threads} رشته</code>\n"
        f"• RAM ربات: <code>{s.process_ram_mb} MB</code> (کل سیستم: <code>{s.system_ram_percent}%</code>)\n"
        f"• فضای آزاد دیسک: <code>{s.disk_free_gb} GB</code> | پوشه temp: <code>{temp_kb} KB</code> ({s.temp_items} فایل)\n"
        f"• صف پردازش: <code>{s.active_jobs}/{s.job_limit}</code> فعال | <code>{s.waiting_jobs}</code> در انتظار\n"
        f"• ابزارهای محلی: <code>{s.tools_ready}/{s.tools_total}</code> | مدل‌های AI تصویر: <code>{s.sr_models}</code> | TinyASR: {tiny_txt} | Whisper: {whisper_txt}"
    )

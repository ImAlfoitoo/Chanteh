"""Local ClamAV wrapper. Handles a missing virus DB gracefully (tries freshclam once)."""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from pathlib import Path
from urllib.parse import urlparse

from core.config import CLAMDB_DIR, TOOLS, settings
from utils.model_lifecycle import model_lifecycle
from utils.proc import CommandError, run_cmd

log = logging.getLogger("chanteh.clam")

_update_attempted = False
_last_update_ts = 0.0
_UPDATE_RETRY_SECONDS = 3600.0
_update_lock: asyncio.Lock | None = None
_scan_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()
_scan_lock: asyncio.Semaphore | None = None


def _get_scan_lock() -> asyncio.Semaphore:
    global _scan_lock
    loop = asyncio.get_running_loop()
    sem = _scan_locks.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _scan_locks[loop] = sem
        _scan_lock = sem
    return sem


def db_ready(db_dir: Path = CLAMDB_DIR) -> bool:
    return db_dir.exists() and (any(db_dir.glob("*.cvd")) or any(db_dir.glob("*.cld")))


async def ensure_db(db_dir: Path = CLAMDB_DIR) -> bool:
    """Make sure a signature DB exists; serialize freshclam and retry at most once per hour."""
    global _update_attempted, _last_update_ts, _update_lock
    if db_ready(db_dir):
        return True
    fresh = TOOLS.get("freshclam")
    if not fresh:
        return False
    if _update_lock is None:
        _update_lock = asyncio.Lock()
    async with _update_lock:
        if db_ready(db_dir):
            return True
        now = time.monotonic()
        if _update_attempted and (_last_update_ts == 0.0 or (now - _last_update_ts) < _UPDATE_RETRY_SECONDS):
            return False
        _update_attempted = True
        _last_update_ts = now
        db_dir.mkdir(parents=True, exist_ok=True)
        conf = db_dir / "freshclam.conf"
        lines = [
            f"DatabaseDirectory {db_dir}",
            "DatabaseMirror database.clamav.net",
            "DNSDatabaseInfo current.cvd.clamav.net",
        ]
        if settings.proxy_url and settings.proxy_url.lower().startswith("http://"):
            parsed = urlparse(settings.proxy_url)
            if parsed.hostname:
                lines.append(f"HTTPProxyServer {parsed.hostname}")
                if parsed.port:
                    lines.append(f"HTTPProxyPort {parsed.port}")
        conf.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            await run_cmd([fresh, f"--config-file={conf}", f"--datadir={db_dir}"], timeout=900)
        except Exception as exc:  # network / mirror problems
            log.warning("freshclam failed: %s", exc)
        return db_ready(db_dir)


async def scan_file(path: Path, db_dir: Path = CLAMDB_DIR) -> tuple[str, str]:
    """Returns (status, detail); status in clean | infected | unavailable | skipped | error."""
    exe = TOOLS.get("clamscan")
    if not exe:
        return "unavailable", "clamscan not installed"
    if not await ensure_db(db_dir):
        return "unavailable", "virus database missing"
    max_scan_bytes = 100 * 1024 * 1024
    try:
        if path.stat().st_size > max_scan_bytes:
            return "skipped", "file exceeds 100 MB ClamAV scan ceiling"
    except OSError:
        pass
    async with _get_scan_lock():
        await asyncio.to_thread(model_lifecycle.unload_all)
        try:
            code, out, _ = await run_cmd([exe, f"--database={db_dir}", "--no-summary",
                                          "--max-filesize=100M", "--max-scansize=250M",
                                          "--alert-exceeds-max=no", str(path)],
                                         timeout=600, ok_codes=(0, 1))
        except CommandError as exc:
            return "error", str(exc)
    for line in out.strip().splitlines():
        if "FOUND" in line:
            if "Heuristics.Limits.Exceeded" in line:
                return "skipped", line.split(":", 1)[-1].strip()
            return "infected", line.split(":", 1)[-1].strip()
    if code == 1:
        return "infected", "threat detected"
    return "clean", ""

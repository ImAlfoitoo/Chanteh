"""Rotating file + console logging (UTF-8 to logs/chanteh.log, 5 MB x 3 backups)."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from core.config import LOG_DIR

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


def setup_logging(log_dir: Path = LOG_DIR, level: int = logging.INFO) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    target_dir = str(log_dir.resolve())
    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    has_file = any(getattr(h, "_chanteh_log_dir", None) == target_dir for h in root.handlers)
    if not has_file:
        fh = RotatingFileHandler(
            log_dir / "chanteh.log",
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        fh._chanteh = True  # type: ignore[attr-defined]
        fh._chanteh_log_dir = target_dir  # type: ignore[attr-defined]
        root.addHandler(fh)

    has_stream = any(getattr(h, "_chanteh_stream", False) for h in root.handlers)
    if not has_stream:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        sh._chanteh = True  # type: ignore[attr-defined]
        sh._chanteh_stream = True  # type: ignore[attr-defined]
        root.addHandler(sh)

    return logging.getLogger("chanteh")

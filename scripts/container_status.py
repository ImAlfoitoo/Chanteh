"""Capture the rebuilt container's health, resources and redacted startup logs."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from core.config import settings


def docker(*args):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if result.returncode:
        raise RuntimeError("Docker diagnostic failed: " + args[0])
    return result.stdout


def capture():
    inspected = json.loads(docker("inspect", "chanteh-bot"))[0]
    since = inspected["State"]["StartedAt"]
    proc = subprocess.run(["docker", "logs", "--since", since, "chanteh-bot"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=15)
    logs = proc.stdout + proc.stderr
    tail = subprocess.run(["docker", "logs", "--tail", "30", "chanteh-bot"], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=15)
    tail_logs = tail.stdout + tail.stderr
    for secret in (settings.bot_token, settings.proxy_url):
        if secret:
            logs = logs.replace(secret, "[REDACTED]")
            tail_logs = tail_logs.replace(secret, "[REDACTED]")
    logs = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", logs)
    tail_logs = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", tail_logs)
    errors = [line for line in logs.splitlines() if re.search(r"\bERROR\b|\bCRITICAL\b|Traceback|unhandled error", line, re.I)]
    started = time.perf_counter()
    with urlopen("http://127.0.0.1:7860/health", timeout=5) as response:
        health = json.load(response)
        health_status = response.status
    elapsed = (time.perf_counter() - started) * 1000
    statistics = json.loads(docker("stats", "--no-stream", "--format", "{{json .}}", "chanteh-bot"))
    return {"container": "chanteh-bot", "image_id": inspected["Image"], "started_at": since,
            "docker_health": inspected["State"].get("Health", {}).get("Status"),
            "health_http_status": health_status, "health_ms": round(elapsed, 3), "health": health,
            "stats": statistics, "log_errors": len(errors), "error_lines": errors, "logs": logs,
            "logs_tail_30": tail_logs,
            "polling_started": bool(re.search(r"Run polling for bot", logs)),
            "polling_conflict": bool(re.search(r"TelegramConflictError|terminated by other getUpdates", logs))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = capture()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key not in ("logs", "logs_tail_30")}, ensure_ascii=False, indent=2))

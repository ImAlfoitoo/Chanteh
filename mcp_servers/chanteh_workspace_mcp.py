"""Local zero-key Chanteh Workspace, SQLite WAL & Telegram Docs MCP Server (stdio).

Strictly jailed to the dynamically resolved Chanteh project root — never reads or writes outside it.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # mcp 2.x fallback
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore

ROOT = Path(__file__).resolve().parent.parent
mcp = FastMCP("chanteh-workspace")


def _safe_path(rel_path: str) -> Path:
    target = (ROOT / (rel_path or ".")).resolve()
    if target != ROOT and ROOT not in target.parents:
        raise ValueError(f"Access denied outside Chanteh root: {rel_path}")
    return target


@mcp.tool()
def list_workspace_files(subdir: str = ".", pattern: str = "*", max_items: int = 80) -> str:
    """List files inside the Chanteh project root (excluding venv, .git, __pycache__)."""
    base = _safe_path(subdir)
    if not base.exists():
        return json.dumps({"error": f"Not found: {subdir}"})
    skip = {"venv", ".git", "__pycache__", ".pytest_cache"}
    items: list[str] = []
    for p in sorted(base.rglob(pattern)):
        if any(part in skip for part in p.relative_to(ROOT).parts):
            continue
        if p.is_file():
            items.append(str(p.relative_to(ROOT)).replace("\\", "/"))
            if len(items) >= max_items:
                break
    return json.dumps({"root": str(ROOT), "count": len(items), "files": items}, ensure_ascii=False, indent=2)


@mcp.tool()
def read_workspace_file(rel_path: str, max_chars: int = 8000) -> str:
    """Read a UTF-8 text file strictly inside the Chanteh workspace."""
    p = _safe_path(rel_path)
    if not p.is_file():
        return f"Error: file not found: {rel_path}"
    text = p.read_text(encoding="utf-8", errors="replace")
    if len(text) > max_chars:
        return text[:max_chars] + "\n... [truncated]"
    return text


@mcp.tool()
def sqlite_summary() -> str:
    """Inspect Chanteh SQLite WAL database counts (read-only: users, shared_links, price_alerts, cache)."""
    db_file = ROOT / "database" / "chanteh.db"
    if not db_file.exists():
        return json.dumps({"exists": False, "path": str(db_file)})
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        counts = {}
        for t in tables:
            counts[t] = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        return json.dumps({"exists": True, "size_bytes": db_file.stat().st_size, "tables": counts}, ensure_ascii=False, indent=2)
    finally:
        conn.close()


@mcp.tool()
def telegram_api_limits() -> str:
    """Return verified Telegram Bot API 10.5 hard limits from the local telegram-bot-skill reference."""
    ref = ROOT / ".agent" / "skills" / "telegram-bot-skill" / "SKILL.md"
    if not ref.exists():
        return "telegram-bot-skill not found"
    return ref.read_text(encoding="utf-8")


@mcp.tool()
def bot_runtime_status() -> str:
    """Check Chanteh PID lock, temp folder cleanliness, and last 15 lines of logs/chanteh.log."""
    pid_file = ROOT / "logs" / "chanteh.pid"
    log_file = ROOT / "logs" / "chanteh.log"
    temp_dir = ROOT / "temp"
    temp_items = [p.name for p in temp_dir.iterdir()] if temp_dir.exists() else []
    tail = []
    if log_file.exists():
        tail = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
    return json.dumps(
        {
            "pid_lock": pid_file.read_text(encoding="utf-8").strip() if pid_file.exists() else None,
            "temp_entries": temp_items,
            "log_tail": tail,
        },
        ensure_ascii=False,
        indent=2,
    )


if __name__ == "__main__":
    mcp.run()

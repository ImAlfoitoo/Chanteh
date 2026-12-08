"""Async SQLite WAL + Turso (libSQL Hrana HTTP v2) dual-mode persistence layer."""
from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import socket
from typing import AsyncIterator

import aiohttp
import aiosqlite

from core.config import DB_PATH

_path: Path = DB_PATH
_force_local: bool = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id           INTEGER PRIMARY KEY,
    username          TEXT,
    full_name         TEXT,
    joined_at         TEXT DEFAULT CURRENT_TIMESTAMP,
    last_seen         TEXT DEFAULT CURRENT_TIMESTAMP,
    is_vip            INTEGER DEFAULT 0,   -- future use
    ads_seen          INTEGER DEFAULT 0,   -- future use
    is_banned         INTEGER DEFAULT 0,
    default_signature TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS file_cache (
    cache_key  TEXT PRIMARY KEY,
    file_id    TEXT NOT NULL,
    file_type  TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS shared_links (
    token        TEXT PRIMARY KEY,
    creator_id   INTEGER NOT NULL,
    title        TEXT DEFAULT '',
    description  TEXT DEFAULT '',
    external_url TEXT DEFAULT '',
    is_active    INTEGER DEFAULT 1,
    views        INTEGER DEFAULT 0,
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_shared_links_creator ON shared_links(creator_id, created_at DESC);
CREATE TABLE IF NOT EXISTS shared_link_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    token        TEXT NOT NULL REFERENCES shared_links(token) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    item_type    TEXT NOT NULL,
    file_id      TEXT,
    text_content TEXT,
    file_name    TEXT
);
CREATE INDEX IF NOT EXISTS idx_shared_link_items_token ON shared_link_items(token, position);
CREATE TABLE IF NOT EXISTS user_prefs (
    user_id    INTEGER NOT NULL,
    tool       TEXT NOT NULL,
    pref_value TEXT NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, tool)
);
CREATE TABLE IF NOT EXISTS support_tickets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    username    TEXT DEFAULT '',
    message     TEXT NOT NULL,
    status      TEXT DEFAULT 'open',
    answer      TEXT DEFAULT '',
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
    answered_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_support_user ON support_tickets(user_id, id DESC);
"""


def set_path(path: Path | str) -> None:
    """Point DB operations at a local SQLite file (disables remote Turso for tests/local overrides)."""
    global _path, _force_local
    _path = Path(path)
    _force_local = True


def use_remote(enabled: bool = True) -> None:
    """Re-enable or disable remote Turso mode (used by tests and diagnostics)."""
    global _force_local
    _force_local = not enabled


def _turso_config() -> tuple[str, str] | None:
    """Return `(pipeline_url, auth_token)` when Turso env vars are active and not overridden."""
    if _force_local:
        return None
    raw_url = (os.getenv("TURSO_DATABASE_URL") or "").strip()
    token = (os.getenv("TURSO_AUTH_TOKEN") or "").strip()
    if not raw_url or not token:
        return None
    if raw_url.startswith("libsql://"):
        base = "https://" + raw_url[len("libsql://"):]
    elif raw_url.startswith(("https://", "http://")):
        base = raw_url
    else:
        return None
    return base.rstrip("/") + "/v2/pipeline", token


def is_turso_enabled() -> bool:
    """Return True when queries route to remote Turso instead of local SQLite."""
    return _turso_config() is not None


def _encode_hrana_arg(val: object) -> dict[str, object]:
    if val is None:
        return {"type": "null"}
    if isinstance(val, bool):
        return {"type": "integer", "value": "1" if val else "0"}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    if isinstance(val, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(val)).decode("ascii")}
    return {"type": "text", "value": str(val)}


def _decode_hrana_cell(cell: dict[str, object]) -> object:
    ctype = cell.get("type")
    if ctype == "null":
        return None
    if ctype == "integer":
        return int(str(cell.get("value", "0")))
    if ctype == "float":
        return float(cell.get("value", 0.0))  # type: ignore[arg-type]
    if ctype == "blob":
        return base64.b64decode(str(cell.get("base64", "")))
    return cell.get("value")


class _TursoCursor:
    """aiosqlite-compatible async cursor backed by a Turso Hrana v2 result payload."""

    def __init__(self, rows: list[tuple[object, ...]], rowcount: int = 0, lastrowid: int | None = None) -> None:
        self._rows = rows
        self._idx = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    async def fetchone(self) -> tuple[object, ...] | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    async def fetchall(self) -> list[tuple[object, ...]]:
        if self._idx >= len(self._rows):
            return []
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest


class _TursoExecuteOp:
    """Supports both `await conn.execute(...)` and `async with conn.execute(...) as cur:`."""

    def __init__(self, conn: _TursoConnection, sql: str, params: tuple | list = ()) -> None:
        self._conn = conn
        self._sql = sql
        self._params = params

    def __await__(self):
        return self._conn._execute_single(self._sql, self._params).__await__()

    async def __aenter__(self) -> _TursoCursor:
        return await self._conn._execute_single(self._sql, self._params)

    async def __aexit__(self, *args: object) -> None:
        return None


_LOCAL_ONLY_PRAGMA_RE = re.compile(r"^\s*PRAGMA\s+(journal_mode|busy_timeout|synchronous|foreign_keys)\b", re.I)


class _TursoConnection:
    """Async SQLite-like connection talking to Turso's Hrana HTTP v2 `/v2/pipeline` API."""

    def __init__(self, pipeline_url: str, token: str) -> None:
        self._url = pipeline_url
        self._headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> _TursoConnection:
        self._session = aiohttp.ClientSession(
            headers=self._headers,
            connector=aiohttp.TCPConnector(family=socket.AF_INET),
            trust_env=True,
            timeout=aiohttp.ClientTimeout(total=30, connect=15),
        )
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _pipeline(self, stmts: list[tuple[str, tuple | list]]) -> list[_TursoCursor]:
        if not stmts:
            return []
        assert self._session is not None
        # Enforce SQLite foreign keys inside each stateless HTTP pipeline when mutating rows
        reqs: list[dict[str, object]] = [{"type": "execute", "stmt": {"sql": "PRAGMA foreign_keys=ON"}}]
        for sql, params in stmts:
            stmt: dict[str, object] = {"sql": sql}
            if params:
                stmt["args"] = [_encode_hrana_arg(p) for p in params]
            reqs.append({"type": "execute", "stmt": stmt})
        reqs.append({"type": "close"})

        async with self._session.post(self._url, json={"requests": reqs}) as resp:
            if resp.status >= 400:
                body = await resp.text()
                raise RuntimeError(f"Turso HTTP {resp.status}: {body[:200]}")
            data = await resp.json(content_type=None)

        results = data.get("results") or []
        cursors: list[_TursoCursor] = []
        # Skip index 0 (PRAGMA foreign_keys=ON) and final close entry
        for item in results[1 : 1 + len(stmts)]:
            if item.get("type") == "error":
                err = item.get("error") or {}
                raise RuntimeError(f"Turso SQL error: {err.get('message', 'unknown')}")
            res = (item.get("response") or {}).get("result") or {}
            raw_rows = res.get("rows") or []
            rows = [tuple(_decode_hrana_cell(c) for c in r) for r in raw_rows]
            rowcount = int(res.get("affected_row_count") or 0)
            raw_last = res.get("last_insert_rowid")
            lastrowid = int(raw_last) if raw_last is not None else None
            cursors.append(_TursoCursor(rows, rowcount=rowcount, lastrowid=lastrowid))
        return cursors

    async def _execute_single(self, sql: str, params: tuple | list = ()) -> _TursoCursor:
        if _LOCAL_ONLY_PRAGMA_RE.match(sql):
            return _TursoCursor([])
        cursors = await self._pipeline([(sql, params)])
        return cursors[0] if cursors else _TursoCursor([])

    def execute(self, sql: str, params: tuple | list = ()) -> _TursoExecuteOp:
        return _TursoExecuteOp(self, sql, params)

    async def executescript(self, script: str) -> None:
        cleaned = re.sub(r"--[^\n]*", "", script)
        stmts = [(s.strip(), ()) for s in cleaned.split(";") if s.strip()]
        if stmts:
            await self._pipeline(stmts)

    async def commit(self) -> None:
        return None


@asynccontextmanager
async def _connect() -> AsyncIterator[aiosqlite.Connection | _TursoConnection]:
    """Open Turso Hrana connection when configured, otherwise local SQLite WAL."""
    turso = _turso_config()
    if turso is not None:
        async with _TursoConnection(*turso) as conn:
            yield conn
        return
    async with aiosqlite.connect(_path, timeout=15.0) as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA synchronous=NORMAL")
        yield conn


async def _ensure_column(conn: aiosqlite.Connection | _TursoConnection, table: str, column: str, definition: str) -> None:
    """Safely add a new column to an existing SQLite table without losing data."""
    async with conn.execute(f"PRAGMA table_info({table})") as cur:
        cols = {row[1] for row in await cur.fetchall()}
    if column not in cols:
        await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


async def init_db() -> None:
    if not is_turso_enabled():
        _path.parent.mkdir(parents=True, exist_ok=True)
    async with _connect() as conn:
        await conn.executescript(SCHEMA)
        await _ensure_column(conn, "users", "default_signature", "TEXT DEFAULT ''")
        await _ensure_column(conn, "shared_links", "description", "TEXT DEFAULT ''")
        await _ensure_column(conn, "shared_links", "external_url", "TEXT DEFAULT ''")
        await conn.commit()


async def upsert_user(user_id: int, username: str | None, full_name: str | None) -> None:
    async with _connect() as conn:
        await conn.execute(
            """INSERT INTO users (user_id, username, full_name) VALUES (?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
               full_name=excluded.full_name, last_seen=CURRENT_TIMESTAMP""",
            (user_id, username, full_name),
        )
        await conn.commit()


async def _scalar(sql: str, args: tuple = ()) -> int:
    async with _connect() as conn:
        async with conn.execute(sql, args) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0


async def count_users() -> int:
    return await _scalar("SELECT COUNT(*) FROM users")


async def count_active_today() -> int:
    return await _scalar("SELECT COUNT(*) FROM users WHERE date(last_seen)=date('now')")


async def count_cache() -> int:
    return await _scalar("SELECT COUNT(*) FROM file_cache")


async def count_links() -> int:
    try:
        return await _scalar("SELECT COUNT(*) FROM shared_links")
    except Exception:
        return 0


async def cache_get(key: str) -> str | None:
    async with _connect() as conn:
        async with conn.execute("SELECT file_id FROM file_cache WHERE cache_key=?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def cache_put(key: str, file_id: str, file_type: str = "document") -> None:
    async with _connect() as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO file_cache (cache_key, file_id, file_type) VALUES (?, ?, ?)",
            (key, file_id, file_type),
        )
        await conn.commit()


async def cache_delete(key: str) -> None:
    async with _connect() as conn:
        await conn.execute("DELETE FROM file_cache WHERE cache_key=?", (key,))
        await conn.commit()


async def is_user_banned(user_id: int) -> bool:
    async with _connect() as conn:
        async with conn.execute("SELECT is_banned FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
            return bool(row and row[0])


async def set_banned(user_id: int, banned: bool = True) -> None:
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO users (user_id, is_banned) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET is_banned=excluded.is_banned",
            (user_id, 1 if banned else 0),
        )
        await conn.commit()


async def user_signature_get(user_id: int) -> str:
    if not user_id:
        return ""
    try:
        async with _connect() as conn:
            async with conn.execute("SELECT default_signature FROM users WHERE user_id=?", (user_id,)) as cur:
                row = await cur.fetchone()
                return (row[0] or "").strip() if row else ""
    except Exception:
        return ""


async def user_signature_set(user_id: int, signature: str) -> None:
    if not user_id:
        return
    clean = (signature or "").strip()[:160]
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO users (user_id, default_signature) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET default_signature=excluded.default_signature",
            (user_id, clean),
        )
        await conn.commit()


# ---------- Shared Links (Link Maker — zero disk storage, file_id + metadata in SQLite) ----------


async def link_create(
    token: str,
    creator_id: int,
    title: str,
    items: list[dict],
    *,
    description: str = "",
    external_url: str = "",
) -> None:
    async with _connect() as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute(
            """INSERT INTO shared_links (token, creator_id, title, description, external_url, is_active, views)
               VALUES (?, ?, ?, ?, ?, 1, 0)""",
            (token, creator_id, (title or "")[:120], (description or "")[:600], (external_url or "")[:2048]),
        )
        for pos, it in enumerate(items):
            await conn.execute(
                """INSERT INTO shared_link_items (token, position, item_type, file_id, text_content, file_name)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    token,
                    pos,
                    it["item_type"],
                    it.get("file_id"),
                    it.get("text_content"),
                    it.get("file_name"),
                ),
            )
        await conn.commit()


async def link_update_meta(
    token: str,
    creator_id: int,
    *,
    title: str | None = None,
    description: str | None = None,
) -> bool:
    fields: list[str] = []
    params: list[object] = []
    if title is not None:
        fields.append("title=?")
        params.append(title.strip()[:120])
    if description is not None:
        fields.append("description=?")
        params.append(description.strip()[:600])
    if not fields:
        return False
    params.extend([token, creator_id])
    async with _connect() as conn:
        cur = await conn.execute(
            f"UPDATE shared_links SET {', '.join(fields)} WHERE token=? AND creator_id=?",
            tuple(params),
        )
        await conn.commit()
        return cur.rowcount > 0


async def link_get(token: str) -> dict | None:
    async with _connect() as conn:
        async with conn.execute(
            "SELECT token, creator_id, title, description, external_url, is_active, views, created_at "
            "FROM shared_links WHERE token=?",
            (token,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        async with conn.execute(
            """SELECT item_type, file_id, text_content, file_name
               FROM shared_link_items WHERE token=? ORDER BY position ASC""",
            (token,),
        ) as cur:
            item_rows = await cur.fetchall()
    return {
        "token": row[0],
        "creator_id": int(row[1]),
        "title": row[2] or "",
        "description": row[3] or "",
        "external_url": row[4] or "",
        "is_active": bool(row[5]),
        "views": int(row[6] or 0),
        "created_at": row[7] or "",
        "items": [
            {
                "item_type": r[0],
                "file_id": r[1],
                "text_content": r[2],
                "file_name": r[3],
            }
            for r in item_rows
        ],
    }


async def link_list_by_creator(creator_id: int, limit: int = 15) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT l.token, l.title, l.description, l.external_url, l.is_active, l.views, l.created_at, COUNT(i.id)
               FROM shared_links l
               LEFT JOIN shared_link_items i ON i.token = l.token
               WHERE l.creator_id=?
               GROUP BY l.token
               ORDER BY l.rowid DESC
               LIMIT ?""",
            (creator_id, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [
        {
            "token": r[0],
            "title": r[1] or "",
            "description": r[2] or "",
            "external_url": r[3] or "",
            "is_active": bool(r[4]),
            "views": int(r[5] or 0),
            "created_at": r[6] or "",
            "item_count": int(r[7] or 0),
        }
        for r in rows
    ]


async def link_count_by_creator(creator_id: int) -> int:
    return await _scalar("SELECT COUNT(*) FROM shared_links WHERE creator_id=?", (creator_id,))


async def link_set_active(token: str, creator_id: int, active: bool) -> bool:
    async with _connect() as conn:
        cur = await conn.execute(
            "UPDATE shared_links SET is_active=? WHERE token=? AND creator_id=?",
            (1 if active else 0, token, creator_id),
        )
        await conn.commit()
        return cur.rowcount > 0


async def link_delete(token: str, creator_id: int) -> bool:
    async with _connect() as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        cur = await conn.execute(
            "DELETE FROM shared_links WHERE token=? AND creator_id=?",
            (token, creator_id),
        )
        await conn.commit()
        return cur.rowcount > 0


async def link_increment_views(token: str) -> None:
    async with _connect() as conn:
        await conn.execute("UPDATE shared_links SET views = views + 1 WHERE token=?", (token,))
        await conn.commit()


# ---------- Per-User Quick Repeat Preferences ----------


async def pref_set(user_id: int, tool: str, value: str) -> None:
    if not user_id:
        return
    try:
        async with _connect() as conn:
            await conn.execute(
                """INSERT INTO user_prefs (user_id, tool, pref_value, updated_at)
                   VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(user_id, tool) DO UPDATE SET
                   pref_value=excluded.pref_value, updated_at=CURRENT_TIMESTAMP""",
                (user_id, tool, value[:200]),
            )
            await conn.commit()
    except Exception:
        pass


async def pref_get(user_id: int, tool: str) -> str | None:
    if not user_id:
        return None
    try:
        async with _connect() as conn:
            async with conn.execute(
                "SELECT pref_value FROM user_prefs WHERE user_id=? AND tool=?",
                (user_id, tool),
            ) as cur:
                row = await cur.fetchone()
                return row[0] if row else None
    except Exception:
        return None




# ---------- Support Tickets (real backend for the «پشتیبانی» section) ----------


async def ticket_create(user_id: int, username: str | None, message: str) -> int:
    async with _connect() as conn:
        cur = await conn.execute(
            "INSERT INTO support_tickets (user_id, username, message) VALUES (?, ?, ?)",
            (user_id, (username or "")[:64], (message or "").strip()[:3000]),
        )
        await conn.commit()
        return int(cur.lastrowid or 0)


async def ticket_count_open(user_id: int) -> int:
    return await _scalar("SELECT COUNT(*) FROM support_tickets WHERE user_id=? AND status='open'", (user_id,))


async def ticket_list(user_id: int, limit: int = 8) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            "SELECT id, message, status, answer, created_at FROM support_tickets "
            "WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [
        {"id": int(r[0]), "message": r[1] or "", "status": r[2] or "open", "answer": r[3] or "", "created_at": r[4] or ""}
        for r in rows
    ]


async def ticket_get(ticket_id: int) -> dict | None:
    async with _connect() as conn:
        async with conn.execute(
            "SELECT id, user_id, username, message, status, answer FROM support_tickets WHERE id=?",
            (ticket_id,),
        ) as cur:
            r = await cur.fetchone()
    if not r:
        return None
    return {
        "id": int(r[0]), "user_id": int(r[1]), "username": r[2] or "", "message": r[3] or "",
        "status": r[4] or "open", "answer": r[5] or "",
    }


async def ticket_answer(ticket_id: int, answer: str) -> dict | None:
    async with _connect() as conn:
        cur = await conn.execute(
            "UPDATE support_tickets SET answer=?, status='answered', answered_at=CURRENT_TIMESTAMP WHERE id=?",
            ((answer or "").strip()[:3000], ticket_id),
        )
        await conn.commit()
        if cur.rowcount <= 0:
            return None
    return await ticket_get(ticket_id)

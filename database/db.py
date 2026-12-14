"""Async SQLite WAL + Turso (libSQL Hrana HTTP v2) dual-mode persistence layer."""
from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import hashlib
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
CREATE TABLE IF NOT EXISTS mandatory_chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL UNIQUE,
    title TEXT NOT NULL,
    invite_url TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);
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
CREATE INDEX IF NOT EXISTS idx_file_cache_created ON file_cache(created_at);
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
CREATE TABLE IF NOT EXISTS tracker_sources (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL,
    source_type      TEXT NOT NULL,
    name             TEXT NOT NULL,
    handle_or_url    TEXT NOT NULL,
    fetch_url        TEXT NOT NULL,
    is_active        INTEGER DEFAULT 1,
    alerts_enabled   INTEGER DEFAULT 1,
    include_keywords TEXT DEFAULT '[]',
    exclude_keywords TEXT DEFAULT '[]',
    last_polled_at   TEXT DEFAULT '',
    last_item_key    TEXT DEFAULT '',
    created_at       TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, fetch_url)
);
CREATE INDEX IF NOT EXISTS idx_tracker_sources_user ON tracker_sources(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_tracker_sources_poll ON tracker_sources(is_active, alerts_enabled, last_polled_at);
CREATE TABLE IF NOT EXISTS tracker_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id    INTEGER NOT NULL REFERENCES tracker_sources(id) ON DELETE CASCADE,
    user_id      INTEGER NOT NULL,
    external_key TEXT NOT NULL,
    title        TEXT NOT NULL,
    body         TEXT NOT NULL,
    norm_title   TEXT NOT NULL,
    norm_body    TEXT NOT NULL,
    post_url     TEXT NOT NULL,
    published_at TEXT DEFAULT '',
    has_media    INTEGER DEFAULT 0,
    media_json   TEXT DEFAULT '[]',
    alert_sent   INTEGER DEFAULT 0,
    fetched_at   TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_id, external_key)
);
CREATE INDEX IF NOT EXISTS idx_tracker_items_user ON tracker_items(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_tracker_items_source ON tracker_items(source_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_tracker_items_fetched ON tracker_items(fetched_at);
CREATE VIRTUAL TABLE IF NOT EXISTS tracker_items_fts USING fts5(
    item_id UNINDEXED,
    user_id UNINDEXED,
    source_id UNINDEXED,
    norm_title,
    norm_body,
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS tracker_saved (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    source_name TEXT DEFAULT '',
    title       TEXT NOT NULL,
    body        TEXT DEFAULT '',
    post_url    TEXT NOT NULL,
    media_json  TEXT DEFAULT '[]',
    saved_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, post_url)
);
CREATE INDEX IF NOT EXISTS idx_tracker_saved_user ON tracker_saved(user_id, id DESC);
CREATE TABLE IF NOT EXISTS movies_catalog_cache (
    slug         TEXT PRIMARY KEY,
    imdb_id      TEXT DEFAULT '',
    title_en     TEXT DEFAULT '',
    title_fa     TEXT DEFAULT '',
    kind         TEXT DEFAULT 'فیلم',
    year         TEXT DEFAULT '',
    imdb_rating  TEXT DEFAULT '',
    genres       TEXT DEFAULT '',
    poster_url   TEXT DEFAULT '',
    plot_fa      TEXT DEFAULT '',
    seasons_json TEXT DEFAULT '[]',
    sources_json TEXT DEFAULT '[]',
    updated_at   TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS movies_votes (
    user_id    INTEGER NOT NULL,
    slug       TEXT NOT NULL,
    vote       INTEGER NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_movies_votes_slug ON movies_votes(slug);
CREATE TABLE IF NOT EXISTS movie_provider_votes (
    user_id      INTEGER NOT NULL,
    provider_key TEXT NOT NULL,
    slug         TEXT NOT NULL DEFAULT '',
    vote         INTEGER NOT NULL,  -- +1 (عالی) / -1 (ضعیف)
    updated_at   TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, provider_key, slug)
);
CREATE INDEX IF NOT EXISTS idx_movie_provider_votes_provider ON movie_provider_votes(provider_key);
CREATE TABLE IF NOT EXISTS movies_watched (
    user_id    INTEGER NOT NULL,
    slug       TEXT NOT NULL,
    season     INTEGER NOT NULL DEFAULT 0,
    episode    INTEGER NOT NULL DEFAULT 0,
    quality    TEXT DEFAULT '',
    watched_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, slug, season, episode)
);
CREATE INDEX IF NOT EXISTS idx_movies_watched_user ON movies_watched(user_id, watched_at DESC);
CREATE TABLE IF NOT EXISTS movies_follows (
    user_id    INTEGER NOT NULL,
    slug       TEXT NOT NULL,
    title_fa   TEXT DEFAULT '',
    title_en   TEXT DEFAULT '',
    kind       TEXT DEFAULT 'سریال',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_movies_follows_user ON movies_follows(user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS movies_requests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    query      TEXT NOT NULL,
    status     TEXT DEFAULT 'open',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_movies_requests_user ON movies_requests(user_id, id DESC);
CREATE TABLE IF NOT EXISTS movie_search_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    query TEXT NOT NULL,
    query_key TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, query_key)
);
CREATE INDEX IF NOT EXISTS idx_movie_search_history_user ON movie_search_history(user_id, position DESC);
CREATE TABLE IF NOT EXISTS movie_watching (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    item_key TEXT NOT NULL,
    title TEXT NOT NULL,
    media_type TEXT NOT NULL,
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    source_url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, item_key)
);
CREATE INDEX IF NOT EXISTS idx_movie_watching_user ON movie_watching(user_id, updated_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS bot_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT DEFAULT '',
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS referrals (
    invitee_id INTEGER PRIMARY KEY,
    inviter_id INTEGER NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_referrals_inviter ON referrals(inviter_id, created_at DESC);
CREATE TABLE IF NOT EXISTS hosted_sites (
    site_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'prepared',
    commit_sha TEXT DEFAULT '',
    deployment_marker TEXT DEFAULT '',
    live_url TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_hosted_sites_owner ON hosted_sites(user_id, created_at DESC);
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
        await _ensure_column(conn, "users", "referred_by", "INTEGER DEFAULT 0")
        await _ensure_column(conn, "users", "referral_count", "INTEGER DEFAULT 0")
        await _ensure_column(conn, "shared_links", "description", "TEXT DEFAULT ''")
        await _ensure_column(conn, "shared_links", "external_url", "TEXT DEFAULT ''")
        await _ensure_column(conn, "tracker_items", "media_json", "TEXT DEFAULT '[]'")
        await _ensure_column(conn, "movies_catalog_cache", "plot_en", "TEXT DEFAULT ''")
        await _ensure_column(conn, "movies_catalog_cache", "tvmaze_id", "INTEGER DEFAULT 0")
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


async def hosted_site_create(site_id: str, user_id: int, title: str, owner: str, repo: str, branch: str) -> None:
    async with _connect() as conn:
        await conn.execute("INSERT INTO hosted_sites(site_id,user_id,title,owner,repo,branch) VALUES(?,?,?,?,?,?)",
                           (site_id, user_id, title, owner, repo, branch))
        await conn.commit()


async def hosted_site_get(user_id: int, site_id: str) -> dict | None:
    async with _connect() as conn:
        async with conn.execute("SELECT site_id,user_id,title,owner,repo,branch,status,commit_sha,deployment_marker,live_url,created_at FROM hosted_sites WHERE user_id=? AND site_id=?", (user_id, site_id)) as cur:
            row = await cur.fetchone()
    return dict(zip(("site_id","user_id","title","owner","repo","branch","status","commit_sha","deployment_marker","live_url","created_at"), row)) if row else None


async def hosted_site_list(user_id: int) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute("SELECT site_id FROM hosted_sites WHERE user_id=? ORDER BY created_at DESC", (user_id,)) as cur:
            ids = [row[0] for row in await cur.fetchall()]
    return [site for sid in ids if (site := await hosted_site_get(user_id, sid)) is not None]


async def hosted_site_update(user_id: int, site_id: str, *, status: str, commit_sha: str = "", marker: str = "", live_url: str = "") -> None:
    async with _connect() as conn:
        await conn.execute("UPDATE hosted_sites SET status=?,commit_sha=?,deployment_marker=?,live_url=? WHERE user_id=? AND site_id=?",
                           (status, commit_sha, marker, live_url, user_id, site_id))
        await conn.commit()


async def count_active_today() -> int:
    return await _scalar("SELECT COUNT(*) FROM users WHERE date(last_seen)=date('now')")


async def count_cache() -> int:
    return await _scalar("SELECT COUNT(*) FROM file_cache")


async def count_links() -> int:
    try:
        return await _scalar("SELECT COUNT(*) FROM shared_links")
    except Exception:
        return 0


def file_cache_key(source_key: str, quality: str) -> str:
    return hashlib.sha256(f"{source_key}|{quality}".encode("utf-8")).hexdigest()


def _cache_age(days: int | None = None) -> str:
    if days is None:
        from core.config import settings

        days = getattr(settings, "file_cache_ttl_days", 30)
    return f"-{max(1, int(days))} days"


async def get_cached_file(key: str) -> tuple[str, str] | None:
    """Read both typed Telegram IDs and the original downloader's `id|type` rows."""
    async with _connect() as conn:
        async with conn.execute("SELECT file_id, file_type FROM file_cache WHERE cache_key=? AND datetime(created_at)>datetime('now', ?)", (key, _cache_age())) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    file_id, _, kind = row[0].partition("|")
    return (file_id, kind or row[1] or "document") if file_id else None


async def cache_get(key: str) -> str | None:
    async with _connect() as conn:
        async with conn.execute("SELECT file_id FROM file_cache WHERE cache_key=? AND datetime(created_at)>datetime('now', ?)", (key, _cache_age())) as cur:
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


async def prune_file_cache(max_age_days: int | None = None, max_rows: int | None = None) -> int:
    """Remove expired `file_cache` entries and trim oldest rows beyond `max_rows`.

    Defaults come from settings (`FILE_CACHE_TTL_DAYS` / `FILE_CACHE_MAX_ROWS`)
    so the periodic cleaner and ad-hoc calls prune with the same policy.
    """
    if max_rows is None:
        from core.config import settings

        max_rows = getattr(settings, "file_cache_max_rows", 20000)
    limit = max(100, int(max_rows))
    removed = 0
    async with _connect() as conn:
        cur = await conn.execute(
            "DELETE FROM file_cache WHERE datetime(created_at) IS NULL OR datetime(created_at) <= datetime('now', ?)",
            (_cache_age(max_age_days),),
        )
        removed += max(0, cur.rowcount or 0)
        async with conn.execute("SELECT COUNT(*) FROM file_cache") as ccur:
            row = await ccur.fetchone()
            total = int(row[0]) if row else 0
        if total > limit:
            overflow = total - limit
            cur2 = await conn.execute(
                """DELETE FROM file_cache WHERE cache_key IN (
                       SELECT cache_key FROM file_cache ORDER BY created_at ASC LIMIT ?
                   )""",
                (overflow,),
            )
            removed += max(0, cur2.rowcount or 0)
        if removed:
            await conn.commit()
    return removed


# ---------- Movies & Series Persistence (SQLite WAL: catalog cache, votes, watched checkmarks, follows, requests) ----------


async def movie_cache_upsert(entry: dict) -> None:
    import json

    slug = str(entry.get("slug") or "").strip()[:64]
    if not slug:
        return
    seasons_json = json.dumps(list(entry.get("seasons") or []), ensure_ascii=False)
    # Never slice serialized JSON: large season catalogs otherwise become unreadable.
    sources_json = json.dumps(list(entry.get("sources") or [])[:2000], ensure_ascii=False)
    async with _connect() as conn:
        await conn.execute(
            """INSERT INTO movies_catalog_cache
               (slug, imdb_id, title_en, title_fa, kind, year, imdb_rating, genres, poster_url, plot_fa, seasons_json, sources_json, plot_en, tvmaze_id, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(slug) DO UPDATE SET
                 imdb_id=COALESCE(NULLIF(excluded.imdb_id, ''), movies_catalog_cache.imdb_id),
                 title_en=COALESCE(NULLIF(excluded.title_en, ''), movies_catalog_cache.title_en),
                 title_fa=COALESCE(NULLIF(excluded.title_fa, ''), movies_catalog_cache.title_fa),
                 kind=COALESCE(NULLIF(excluded.kind, ''), movies_catalog_cache.kind),
                 year=COALESCE(NULLIF(excluded.year, ''), movies_catalog_cache.year),
                 imdb_rating=COALESCE(NULLIF(excluded.imdb_rating, ''), movies_catalog_cache.imdb_rating),
                 genres=COALESCE(NULLIF(excluded.genres, ''), movies_catalog_cache.genres),
                 poster_url=COALESCE(NULLIF(excluded.poster_url, ''), movies_catalog_cache.poster_url),
                  plot_fa=COALESCE(NULLIF(excluded.plot_fa, ''), movies_catalog_cache.plot_fa),
                  plot_en=COALESCE(NULLIF(excluded.plot_en, ''), movies_catalog_cache.plot_en),
                  tvmaze_id=CASE WHEN excluded.tvmaze_id > 0 THEN excluded.tvmaze_id ELSE movies_catalog_cache.tvmaze_id END,
                 seasons_json=CASE WHEN excluded.seasons_json != '[]' THEN excluded.seasons_json ELSE movies_catalog_cache.seasons_json END,
                 sources_json=CASE WHEN excluded.sources_json != '[]' THEN excluded.sources_json ELSE movies_catalog_cache.sources_json END,
                 updated_at=CURRENT_TIMESTAMP""",
            (
                slug,
                str(entry.get("imdb_id") or "")[:32],
                str(entry.get("title_en") or "")[:160],
                str(entry.get("title_fa") or "")[:160],
                str(entry.get("kind") or "فیلم")[:24],
                str(entry.get("year") or "")[:24],
                str(entry.get("imdb_rating") or "")[:24],
                str(entry.get("genres") or "")[:160],
                str(entry.get("poster_url") or "")[:500],
                str(entry.get("plot_fa") or "")[:1200],
                seasons_json,
                sources_json,
                str(entry.get("plot_en") or "")[:2400],
                max(0, int(entry.get("tvmaze_id") or 0)),
            ),
        )
        await conn.commit()


async def movie_cache_get(slug: str) -> dict | None:
    import json

    async with _connect() as conn:
        async with conn.execute(
            """SELECT slug, imdb_id, title_en, title_fa, kind, year, imdb_rating, genres,
                      poster_url, plot_fa, seasons_json, sources_json, updated_at, plot_en, tvmaze_id
               FROM movies_catalog_cache WHERE slug=?""",
            (slug[:64],),
        ) as cur:
            r = await cur.fetchone()
    if not r:
        return None
    try:
        seasons = tuple(max(0, int(x)) for x in json.loads(r[10] or "[]"))
    except Exception:
        seasons = ()
    try:
        sources = json.loads(r[11] or "[]")
        if not isinstance(sources, list):
            sources = []
    except Exception:
        sources = []
    return {
        "slug": r[0],
        "imdb_id": r[1] or "",
        "title_en": r[2] or "",
        "title_fa": r[3] or "",
        "kind": r[4] or "فیلم",
        "year": r[5] or "",
        "imdb_rating": r[6] or "",
        "genres": r[7] or "",
        "poster_url": r[8] or "",
        "plot_fa": r[9] or "",
        "seasons": seasons,
        "sources": sources,
        "updated_at": r[12] or "",
        "plot_en": r[13] or "",
        "tvmaze_id": r[14] or 0,
    }


def _movie_query(query: str) -> tuple[str, str]:
    import unicodedata
    clean = " ".join(unicodedata.normalize("NFKC", query or "").split())[:100]
    key = clean.casefold().translate(str.maketrans({"ي": "ی", "ك": "ک", "\u200c": " "}))
    return clean, " ".join(key.split())


async def movie_search_save(user_id: int, query: str) -> None:
    """Keep ten recent unique queries per user, even for concurrent/same-second searches."""
    clean, key = _movie_query(query)
    if not clean:
        return
    async with _connect() as conn:
        await conn.execute(
            """INSERT INTO movie_search_history(user_id, query, query_key, position, updated_at)
               VALUES (?, ?, ?, (SELECT COALESCE(MAX(position), 0) + 1 FROM movie_search_history WHERE user_id=?),
                       strftime('%Y-%m-%dT%H:%M:%fZ','now'))
               ON CONFLICT(user_id, query_key) DO UPDATE SET query=excluded.query,
                   position=excluded.position, updated_at=excluded.updated_at""", (user_id, clean, key, user_id))
        await conn.execute(
            """DELETE FROM movie_search_history WHERE user_id=? AND id NOT IN
               (SELECT id FROM movie_search_history WHERE user_id=? ORDER BY position DESC LIMIT 10)""",
            (user_id, user_id))
        await conn.commit()


async def movie_search_list(user_id: int) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            "SELECT id, query, updated_at FROM movie_search_history WHERE user_id=? ORDER BY position DESC LIMIT 10",
            (user_id,)) as cur:
            return [dict(zip(("id", "query", "updated_at"), row)) for row in await cur.fetchall()]


async def movie_search_get(user_id: int, entry_id: int) -> str | None:
    async with _connect() as conn:
        async with conn.execute("SELECT query FROM movie_search_history WHERE user_id=? AND id=?", (user_id, entry_id)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def movie_search_clear(user_id: int) -> None:
    async with _connect() as conn:
        await conn.execute("DELETE FROM movie_search_history WHERE user_id=?", (user_id,))
        await conn.commit()


_WATCHING_FIELDS = ("id", "item_key", "title", "media_type", "season", "episode", "source_url", "updated_at")


async def movie_watching_add(user_id: int, item_key: str, title: str, media_type: str, *,
                             season: int = 0, episode: int = 0, source_url: str = "") -> None:
    """Adding an existing item updates its name without resetting its saved position."""
    if not item_key or not title.strip():
        raise ValueError("A watching item needs a key and title")
    movie = media_type == "فیلم"
    async with _connect() as conn:
        await conn.execute(
            """INSERT INTO movie_watching(user_id, item_key, title, media_type, season, episode, source_url, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
               ON CONFLICT(user_id, item_key) DO UPDATE SET title=excluded.title, media_type=excluded.media_type,
                   source_url=excluded.source_url, updated_at=excluded.updated_at""",
            (user_id, item_key[:64], title.strip()[:160], media_type[:24],
             0 if movie else max(1, season), 0 if movie else max(1, episode), source_url[:2048]))
        await conn.commit()


async def movie_watching_list(user_id: int, *, limit: int = 40, offset: int = 0) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT id, item_key, title, media_type, season, episode, source_url, updated_at
               FROM movie_watching WHERE user_id=? ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?""",
            (user_id, max(1, min(200, limit)), max(0, offset))) as cur:
            return [dict(zip(_WATCHING_FIELDS, row)) for row in await cur.fetchall()]


async def movie_watching_get(user_id: int, *, entry_id: int = 0, item_key: str = "") -> dict | None:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT id, item_key, title, media_type, season, episode, source_url, updated_at
               FROM movie_watching WHERE user_id=? AND (id=? OR (? != '' AND item_key=?)) LIMIT 1""",
            (user_id, entry_id, item_key, item_key)) as cur:
            row = await cur.fetchone()
            return dict(zip(_WATCHING_FIELDS, row)) if row else None


async def movie_watching_remove(user_id: int, entry_id: int) -> bool:
    async with _connect() as conn:
        cur = await conn.execute("DELETE FROM movie_watching WHERE user_id=? AND id=?", (user_id, entry_id))
        await conn.commit()
        return cur.rowcount > 0


async def movie_watching_next(user_id: int, entry_id: int, *, seasons: tuple[int, ...] = ()) -> dict | None:
    """Atomically advance a series bookmark; known season limits are never crossed blindly."""
    async with _connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute(
            """SELECT id, item_key, title, media_type, season, episode, source_url, updated_at
               FROM movie_watching WHERE user_id=? AND id=?""", (user_id, entry_id)) as cur:
            row = await cur.fetchone()
        if not row:
            await conn.commit()
            return None
        item = dict(zip(_WATCHING_FIELDS, row))
        season, episode = item["season"], item["episode"]
        if item["media_type"] == "فیلم":
            item["advanced"] = False
        elif seasons:
            next_position = next(((s, e) for s, count in enumerate(seasons, 1) for e in range(1, count + 1)
                                  if (s, e) > (season, episode)), None)
            item["advanced"] = next_position is not None
            if next_position:
                season, episode = next_position
        else:
            episode += 1
            item["advanced"] = True
        if item["advanced"]:
            await conn.execute(
                """UPDATE movie_watching SET season=?, episode=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                   WHERE user_id=? AND id=?""", (season, episode, user_id, entry_id))
        await conn.commit()
        return {**item, "season": season, "episode": episode}


async def movie_vote_toggle(user_id: int, slug: str, vote: int) -> tuple[int, int, int]:
    """Toggle like (+1) or dislike (-1) for `(user_id, slug)`. Returns `(likes, dislikes, user_vote)`."""
    v = 1 if int(vote) >= 0 else -1
    s = slug[:64]
    async with _connect() as conn:
        async with conn.execute("SELECT vote FROM movies_votes WHERE user_id=? AND slug=?", (user_id, s)) as cur:
            row = await cur.fetchone()
        if row and int(row[0]) == v:
            await conn.execute("DELETE FROM movies_votes WHERE user_id=? AND slug=?", (user_id, s))
            new_vote = 0
        else:
            await conn.execute(
                """INSERT INTO movies_votes (user_id, slug, vote, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(user_id, slug) DO UPDATE SET vote=excluded.vote, updated_at=CURRENT_TIMESTAMP""",
                (user_id, s, v),
            )
            new_vote = v
        await conn.commit()
    likes, dislikes, _ = await movie_vote_counts(slug, user_id=user_id)
    return likes, dislikes, new_vote


async def movie_vote_counts(slug: str, *, user_id: int = 0) -> tuple[int, int, int]:
    """Return `(likes, dislikes, user_vote)` where `user_vote` in `{-1, 0, 1}`."""
    s = slug[:64]
    async with _connect() as conn:
        async with conn.execute(
            "SELECT SUM(CASE WHEN vote=1 THEN 1 ELSE 0 END), SUM(CASE WHEN vote=-1 THEN 1 ELSE 0 END) FROM movies_votes WHERE slug=?",
            (s,),
        ) as cur:
            row = await cur.fetchone()
        likes = int(row[0] or 0) if row else 0
        dislikes = int(row[1] or 0) if row else 0
        user_vote = 0
        if user_id:
            async with conn.execute("SELECT vote FROM movies_votes WHERE user_id=? AND slug=?", (user_id, s)) as ucur:
                urow = await ucur.fetchone()
                if urow:
                    user_vote = int(urow[0])
    return likes, dislikes, user_vote


async def provider_vote_counts(provider_key: str) -> tuple[int, int]:
    """Return aggregate `(positive, negative)` votes for one movie provider key."""
    async with _connect() as conn:
        async with conn.execute(
            "SELECT SUM(CASE WHEN vote=1 THEN 1 ELSE 0 END), SUM(CASE WHEN vote=-1 THEN 1 ELSE 0 END) "
            "FROM movie_provider_votes WHERE provider_key=?",
            ((provider_key or "").strip()[:64],),
        ) as cur:
            row = await cur.fetchone()
    return (int(row[0] or 0) if row else 0, int(row[1] or 0) if row else 0)


async def provider_rating_stats() -> dict[str, tuple[int, int]]:
    """Return `{provider_key: (positive, negative)}` for every rated movie provider."""
    async with _connect() as conn:
        async with conn.execute(
            "SELECT provider_key, SUM(CASE WHEN vote=1 THEN 1 ELSE 0 END), SUM(CASE WHEN vote=-1 THEN 1 ELSE 0 END) "
            "FROM movie_provider_votes GROUP BY provider_key"
        ) as cur:
            rows = await cur.fetchall()
    return {str(r[0]): (int(r[1] or 0), int(r[2] or 0)) for r in rows}


async def provider_vote_toggle(user_id: int, provider_key: str, slug: str, vote: int) -> tuple[int, int, int]:
    """Toggle one user's provider vote (+1/-1) for a title. Returns `(pos, neg, user_vote)`."""
    uid = int(user_id or 0)
    key = (provider_key or "").strip()[:64]
    s = (slug or "")[:64]
    v = 1 if int(vote) >= 0 else -1
    if not uid or not key:
        pos, neg = await provider_vote_counts(key)
        return pos, neg, 0
    async with _connect() as conn:
        async with conn.execute(
            "SELECT vote FROM movie_provider_votes WHERE user_id=? AND provider_key=? AND slug=?",
            (uid, key, s),
        ) as cur:
            row = await cur.fetchone()
        if row and int(row[0]) == v:
            await conn.execute(
                "DELETE FROM movie_provider_votes WHERE user_id=? AND provider_key=? AND slug=?",
                (uid, key, s),
            )
            new_vote = 0
        else:
            await conn.execute(
                """INSERT INTO movie_provider_votes (user_id, provider_key, slug, vote, updated_at)
                   VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(user_id, provider_key, slug) DO UPDATE SET
                     vote=excluded.vote, updated_at=CURRENT_TIMESTAMP""",
                (uid, key, s, v),
            )
            new_vote = v
        await conn.commit()
    pos, neg = await provider_vote_counts(key)
    return pos, neg, new_vote


async def movie_mark_watched(
    user_id: int,
    slug: str,
    season: int = 0,
    episode: int = 0,
    quality: str = "",
) -> None:
    async with _connect() as conn:
        await conn.execute(
            """INSERT INTO movies_watched (user_id, slug, season, episode, quality, watched_at)
               VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(user_id, slug, season, episode) DO UPDATE SET
                 quality=CASE WHEN excluded.quality != '' THEN excluded.quality ELSE movies_watched.quality END,
                 watched_at=CURRENT_TIMESTAMP""",
            (user_id, slug[:64], max(0, int(season)), max(0, int(episode)), quality[:32]),
        )
        await conn.commit()


async def movie_unmark_watched(user_id: int, slug: str, season: int = 0, episode: int = 0) -> bool:
    async with _connect() as conn:
        cur = await conn.execute(
            "DELETE FROM movies_watched WHERE user_id=? AND slug=? AND season=? AND episode=?",
            (user_id, slug[:64], max(0, int(season)), max(0, int(episode))),
        )
        await conn.commit()
        return cur.rowcount > 0


async def movie_toggle_watched(user_id: int, slug: str, season: int = 0, episode: int = 0, quality: str = "") -> bool:
    """Toggle watched state for `(user_id, slug, season, episode)`. Returns new `is_watched` bool."""
    watched = await movie_watched_set(user_id, slug)
    key = (max(0, int(season)), max(0, int(episode)))
    if key in watched:
        await movie_unmark_watched(user_id, slug, key[0], key[1])
        return False
    await movie_mark_watched(user_id, slug, key[0], key[1], quality=quality)
    return True


async def movie_watched_set(user_id: int, slug: str) -> set[tuple[int, int]]:
    """Return set of `(season, episode)` pairs marked watched by `user_id` for `slug`."""
    async with _connect() as conn:
        async with conn.execute(
            "SELECT season, episode FROM movies_watched WHERE user_id=? AND slug=?",
            (user_id, slug[:64]),
        ) as cur:
            rows = await cur.fetchall()
    return {(int(r[0]), int(r[1])) for r in rows}


async def movie_watch_history(user_id: int, limit: int = 25) -> list[dict]:
    """Return user's watch history joined with cached title metadata (newest first)."""
    async with _connect() as conn:
        async with conn.execute(
            """SELECT w.slug, w.season, w.episode, w.quality, w.watched_at,
                      COALESCE(c.title_fa, ''), COALESCE(c.title_en, ''), COALESCE(c.kind, 'فیلم'), COALESCE(c.seasons_json, '[]')
               FROM movies_watched w
               LEFT JOIN movies_catalog_cache c ON c.slug = w.slug
               WHERE w.user_id=?
               ORDER BY w.watched_at DESC LIMIT ?""",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
    import json

    out: list[dict] = []
    for r in rows:
        try:
            seasons = tuple(int(x) for x in json.loads(r[8] or "[]") if int(x) > 0)
        except Exception:
            seasons = ()
        out.append(
            {
                "slug": r[0],
                "season": int(r[1]),
                "episode": int(r[2]),
                "quality": r[3] or "",
                "watched_at": r[4] or "",
                "title_fa": r[5] or r[0],
                "title_en": r[6] or "",
                "kind": r[7] or "فیلم",
                "seasons": seasons,
            }
        )
    return out


async def movie_follow_toggle(user_id: int, slug: str, *, title_fa: str = "", title_en: str = "", kind: str = "سریال") -> bool:
    s = slug[:64]
    async with _connect() as conn:
        async with conn.execute("SELECT 1 FROM movies_follows WHERE user_id=? AND slug=?", (user_id, s)) as cur:
            exists = await cur.fetchone() is not None
        if exists:
            await conn.execute("DELETE FROM movies_follows WHERE user_id=? AND slug=?", (user_id, s))
            await conn.commit()
            return False
        await conn.execute(
            """INSERT INTO movies_follows (user_id, slug, title_fa, title_en, kind)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, s, title_fa[:160], title_en[:160], kind[:24]),
        )
        await conn.commit()
        return True


async def movie_is_following(user_id: int, slug: str) -> bool:
    async with _connect() as conn:
        async with conn.execute("SELECT 1 FROM movies_follows WHERE user_id=? AND slug=?", (user_id, slug[:64])) as cur:
            return (await cur.fetchone()) is not None


async def movie_list_follows(user_id: int, limit: int = 40) -> list[dict]:
    import json

    async with _connect() as conn:
        async with conn.execute(
            """SELECT f.slug, COALESCE(NULLIF(c.title_fa, ''), f.title_fa), COALESCE(NULLIF(c.title_en, ''), f.title_en),
                      COALESCE(NULLIF(c.kind, ''), f.kind), COALESCE(c.seasons_json, '[]'), f.created_at
               FROM movies_follows f
               LEFT JOIN movies_catalog_cache c ON c.slug = f.slug
               WHERE f.user_id=?
               ORDER BY f.created_at DESC LIMIT ?""",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
    out: list[dict] = []
    for r in rows:
        try:
            seasons = tuple(int(x) for x in json.loads(r[4] or "[]") if int(x) > 0)
        except Exception:
            seasons = ()
        out.append(
            {
                "slug": r[0],
                "title_fa": r[1] or r[0],
                "title_en": r[2] or "",
                "kind": r[3] or "سریال",
                "seasons": seasons,
                "created_at": r[5] or "",
            }
        )
    return out


async def movie_add_request(user_id: int, query: str) -> int:
    async with _connect() as conn:
        cur = await conn.execute(
            "INSERT INTO movies_requests (user_id, query) VALUES (?, ?)",
            (user_id, (query or "").strip()[:160]),
        )
        await conn.commit()
        return int(cur.lastrowid or 0)


async def movie_list_requests(user_id: int, limit: int = 10) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            "SELECT id, query, status, created_at FROM movies_requests WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [{"id": int(r[0]), "query": r[1] or "", "status": r[2] or "open", "created_at": r[3] or ""} for r in rows]


# ---------- Admin Dashboard, Persistent Settings, Broadcast & Queues ----------


async def setting_get(key: str, default: str = "") -> str:
    try:
        async with _connect() as conn:
            async with conn.execute("SELECT value FROM bot_settings WHERE key=?", (key[:64],)) as cur:
                row = await cur.fetchone()
                return str(row[0]) if row and row[0] is not None else default
    except Exception:
        return default


async def setting_set(key: str, value: str, *, max_len: int = 200_000) -> None:
    async with _connect() as conn:
        await conn.execute(
            """INSERT INTO bot_settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP""",
            (key[:64], str(value)[: max(1, int(max_len))]),
        )
        await conn.commit()


# ---------- Referral System & Configurable Official Channel ----------


def normalize_channel_target(raw: str) -> tuple[str, str]:
    """Normalize `@handle`, `https://t.me/handle`, or `-100...|https://t.me/+hash` into `(chat_target, public_url)`."""
    s = (raw or "").strip()
    if not s:
        return "", ""
    if "|" in s:
        left, right = [p.strip() for p in s.split("|", 1)]
        target, _ = normalize_channel_target(left)
        _, url = normalize_channel_target(right)
        return target or left, url or (right if right.startswith(("https://t.me/", "http://t.me/")) else "")
    m = re.match(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z0-9_+]+)/?$", s, re.I)
    if m:
        slug = m.group(1)
        if slug.startswith("+"):
            return "", f"https://t.me/{slug}"
        return f"@{slug}", f"https://t.me/{slug}"
    if re.fullmatch(r"-100\d{5,20}", s):
        return s, ""
    handle = s.lstrip("@").strip()
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", handle):
        return f"@{handle}", f"https://t.me/{handle}"
    return "", ""


async def mandatory_chats(*, active_only: bool = False) -> list[dict]:
    sql = 'SELECT id, chat_id, title, invite_url, is_active FROM mandatory_chats'
    if active_only:
        sql += ' WHERE is_active=1'
    async with _connect() as conn:
        async with conn.execute(sql + ' ORDER BY id') as cur:
            return [dict(id=i, chat_id=cid, title=t, invite_url=url, is_active=bool(active))
                    for i, cid, t, url, active in await cur.fetchall()]


async def save_mandatory_chat(chat_id: int, title: str, invite_url: str) -> None:
    async with _connect() as conn:
        await conn.execute('''INSERT INTO mandatory_chats(chat_id,title,invite_url) VALUES(?,?,?)
            ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, invite_url=excluded.invite_url''',
            (chat_id, title, invite_url))
        await conn.commit()


async def update_mandatory_chat(row_id: int, *, active: bool | None) -> None:
    async with _connect() as conn:
        if active is None:
            await conn.execute('DELETE FROM mandatory_chats WHERE id=?', (row_id,))
        else:
            await conn.execute('UPDATE mandatory_chats SET is_active=? WHERE id=?', (int(active), row_id))
        await conn.commit()


async def get_official_channel() -> dict:
    """Return `{'channel': str, 'url': str, 'force_join': bool}` from persistent `bot_settings`."""
    ch = (await setting_get("official_channel", "")).strip()
    url = (await setting_get("official_channel_url", "")).strip()
    force_raw = (await setting_get("official_channel_force", "0")).strip().lower()
    prompt_raw = (await setting_get("official_channel_prompt", "1")).strip().lower()
    if ch and not url and ch.startswith("@"):
        url = f"https://t.me/{ch.lstrip('@')}"
    return {
        "channel": ch,
        "url": url,
        "force_join": force_raw in ("1", "true", "on", "yes"),
        "enabled": prompt_raw in ("1", "true", "on", "yes"),
    }


async def set_official_channel(raw_channel: str, *, force_join: bool | None = None) -> dict:
    """Persist official channel handle/ID & URL (or clear when empty) and optional `force_join` toggle."""
    clean = (raw_channel or "").strip()
    if not clean:
        await setting_set("official_channel", "")
        await setting_set("official_channel_url", "")
        if force_join is not None:
            await setting_set("official_channel_force", "1" if force_join else "0")
        else:
            await setting_set("official_channel_force", "0")
        return await get_official_channel()

    target, url = normalize_channel_target(clean)
    if not target and not url:
        raise ValueError("invalid_channel_format")
    await setting_set("official_channel", target)
    await setting_set("official_channel_url", url)
    if force_join is not None:
        await setting_set("official_channel_force", "1" if force_join else "0")
    return await get_official_channel()


async def register_referral(inviter_id: int, invitee_id: int) -> bool:
    """Atomically attribute `invitee_id` to `inviter_id` in SQLite WAL.

    Rejects self-referrals, non-existent inviters, duplicate referrals, and older pre-existing users
    (while allowing brand-new users whose row was upserted seconds earlier by `UserTrackingMiddleware`).
    """
    inv = int(inviter_id or 0)
    vee = int(invitee_id or 0)
    if inv <= 0 or vee <= 0 or inv == vee or max(inv, vee) > 9_223_372_036_854_775_807:
        return False
    async with _connect() as conn:
        # Reserve the writer before reading attribution. Two concurrent /start updates
        # must not both pass eligibility or upgrade a deferred read transaction.
        if isinstance(conn, aiosqlite.Connection):
            await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute("SELECT 1 FROM users WHERE user_id=?", (inv,)) as cur:
            if await cur.fetchone() is None:
                return False
        async with conn.execute("SELECT 1 FROM referrals WHERE invitee_id=?", (vee,)) as cur:
            if await cur.fetchone() is not None:
                return False
        async with conn.execute(
            """SELECT COALESCE(referred_by, 0),
                      CASE WHEN joined_at >= datetime('now', '-5 minutes') THEN 1 ELSE 0 END
               FROM users WHERE user_id=?""",
            (vee,),
        ) as cur:
            u_row = await cur.fetchone()
        if u_row is not None:
            already_ref = int(u_row[0] or 0)
            is_fresh = bool(int(u_row[1] or 0))
            if already_ref != 0 or not is_fresh:
                return False
        else:
            await conn.execute("INSERT INTO users (user_id, referred_by) VALUES (?, ?)", (vee, inv))

        ins = await conn.execute(
            "INSERT OR IGNORE INTO referrals (invitee_id, inviter_id) VALUES (?, ?)",
            (vee, inv),
        )
        if ins.rowcount <= 0:
            return False
        await conn.execute("UPDATE users SET referred_by=? WHERE user_id=?", (inv, vee))
        await conn.execute(
            "UPDATE users SET referral_count = COALESCE(referral_count, 0) + 1 WHERE user_id=?",
            (inv,),
        )
        await conn.commit()
        return True


async def count_referrals() -> int:
    try:
        return await _scalar("SELECT COUNT(*) FROM referrals")
    except Exception:
        return 0


async def get_referral_stats(user_id: int) -> dict:
    """Return `{'referral_count': int, 'referred_by': int, 'recent_invitees': list[dict]}` for `user_id`."""
    uid = int(user_id or 0)
    if uid <= 0:
        return {"referral_count": 0, "referred_by": 0, "recent_invitees": []}
    async with _connect() as conn:
        async with conn.execute(
            "SELECT COALESCE(referral_count, 0), COALESCE(referred_by, 0) FROM users WHERE user_id=?",
            (uid,),
        ) as cur:
            row = await cur.fetchone()
        ref_cnt = int(row[0] or 0) if row else 0
        ref_by = int(row[1] or 0) if row else 0
        async with conn.execute(
            """SELECT r.invitee_id, COALESCE(u.full_name, ''), COALESCE(u.username, ''), r.created_at
               FROM referrals r
               LEFT JOIN users u ON u.user_id = r.invitee_id
               WHERE r.inviter_id=?
               ORDER BY r.created_at DESC LIMIT 10""",
            (uid,),
        ) as rcur:
            inv_rows = await rcur.fetchall()
    actual_cnt = await _scalar("SELECT COUNT(*) FROM referrals WHERE inviter_id=?", (uid,))
    return {
        "referral_count": max(ref_cnt, actual_cnt),
        "referred_by": ref_by,
        "recent_invitees": [
            {
                "user_id": int(r[0]),
                "full_name": r[1] or "",
                "username": r[2] or "",
                "created_at": r[3] or "",
            }
            for r in inv_rows
        ],
    }


async def top_referrers(limit: int = 10) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT r.inviter_id, COALESCE(u.full_name, ''), COALESCE(u.username, ''), COUNT(*) AS cnt
               FROM referrals r
               LEFT JOIN users u ON u.user_id = r.inviter_id
               GROUP BY r.inviter_id
               ORDER BY cnt DESC, r.inviter_id ASC LIMIT ?""",
            (max(1, int(limit)),),
        ) as cur:
            rows = await cur.fetchall()
    return [
        {
            "user_id": int(r[0]),
            "full_name": r[1] or "",
            "username": r[2] or "",
            "referral_count": int(r[3] or 0),
        }
        for r in rows
    ]


async def is_maintenance_mode() -> bool:
    return (await setting_get("maintenance_mode", "0")).strip().lower() in ("1", "true", "on", "yes")


async def set_maintenance_mode(enabled: bool) -> bool:
    await setting_set("maintenance_mode", "1" if enabled else "0")
    return bool(enabled)


async def admin_search_users(query: str, limit: int = 12, *, banned: bool = False, offset: int = 0) -> list[dict]:
    """Use exact IDs and handles. Bare names allow substring search."""
    q = (query or "").strip()
    async with _connect() as conn:
        if not q:
            sql = """SELECT user_id, username, full_name, joined_at, last_seen, is_banned
                     FROM users WHERE (?=0 OR is_banned=1) ORDER BY last_seen DESC, user_id DESC LIMIT ? OFFSET ?"""
            args: tuple = (int(banned), limit, offset)
        elif q.isdecimal():
            if len(q) > 16:
                return []
            sql = """SELECT user_id, username, full_name, joined_at, last_seen, is_banned
                     FROM users WHERE user_id=?"""
            args = (int(q),)
        elif q.startswith('@'):
            sql = """SELECT user_id, username, full_name, joined_at, last_seen, is_banned
                     FROM users WHERE username=? COLLATE NOCASE ORDER BY last_seen DESC LIMIT ?"""
            args = (q[1:], limit)
        else:
            clean = q.lstrip("@")
            like = f"%{clean}%"
            sql = """SELECT user_id, username, full_name, joined_at, last_seen, is_banned
                     FROM users WHERE LOWER(COALESCE(username,'')) LIKE LOWER(?)
                        OR LOWER(COALESCE(full_name,'')) LIKE LOWER(?)
                     ORDER BY last_seen DESC LIMIT ?"""
            args = (like, like, limit)
        async with conn.execute(sql, args) as cur:
            rows = await cur.fetchall()
    return [
        {
            "user_id": int(r[0]),
            "username": r[1] or "",
            "full_name": r[2] or "",
            "joined_at": r[3] or "",
            "last_seen": r[4] or "",
            "is_banned": bool(r[5]),
        }
        for r in rows
    ]


async def admin_get_user_detail(user_id: int) -> dict | None:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT user_id, username, full_name, joined_at, last_seen, is_banned,
                      COALESCE(referral_count, 0), COALESCE(referred_by, 0)
               FROM users WHERE user_id=?""",
            (user_id,),
        ) as cur:
            r = await cur.fetchone()
    if not r:
        return None
    return {
        "user_id": int(r[0]),
        "username": r[1] or "",
        "full_name": r[2] or "",
        "joined_at": r[3] or "",
        "last_seen": r[4] or "",
        "is_banned": bool(r[5]),
        "referral_count": int(r[6] or 0),
        "referred_by": int(r[7] or 0),
        "links_count": await _scalar("SELECT COUNT(*) FROM shared_links WHERE creator_id=?", (user_id,)),
        "tickets_count": await _scalar("SELECT COUNT(*) FROM support_tickets WHERE user_id=?", (user_id,)),
        "tracker_sources": await _scalar("SELECT COUNT(*) FROM tracker_sources WHERE user_id=?", (user_id,)),
        "movies_watched": await _scalar("SELECT COUNT(*) FROM movies_watched WHERE user_id=?", (user_id,)),
        "movies_follows": await _scalar("SELECT COUNT(*) FROM movies_follows WHERE user_id=?", (user_id,)),
    }


async def admin_list_broadcast_targets(*, active_days: int | None = None) -> list[int]:
    async with _connect() as conn:
        if active_days is not None and active_days > 0:
            async with conn.execute(
                "SELECT user_id FROM users WHERE COALESCE(is_banned, 0)=0 AND datetime(last_seen) >= datetime('now', ?) ORDER BY last_seen DESC",
                (f"-{int(active_days)} days",),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with conn.execute(
                "SELECT user_id FROM users WHERE COALESCE(is_banned, 0)=0 ORDER BY last_seen DESC"
            ) as cur:
                rows = await cur.fetchall()
    return [int(r[0]) for r in rows]


async def admin_list_open_tickets(limit: int = 12) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT id, user_id, username, message, status, created_at
               FROM support_tickets WHERE status='open' ORDER BY id ASC LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
    return [
        {
            "id": int(r[0]),
            "user_id": int(r[1]),
            "username": r[2] or "",
            "message": r[3] or "",
            "status": r[4] or "open",
            "created_at": r[5] or "",
        }
        for r in rows
    ]


async def admin_list_open_movie_requests(limit: int = 12) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT r.id, r.user_id, COALESCE(u.username, ''), r.query, r.status, r.created_at
               FROM movies_requests r
               LEFT JOIN users u ON u.user_id = r.user_id
               WHERE r.status='open' ORDER BY r.id ASC LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
    return [
        {
            "id": int(r[0]),
            "user_id": int(r[1]),
            "username": r[2] or "",
            "query": r[3] or "",
            "status": r[4] or "open",
            "created_at": r[5] or "",
        }
        for r in rows
    ]


async def admin_resolve_movie_request(req_id: int, status: str = "done") -> dict | None:
    st = status if status in ("done", "rejected", "open") else "done"
    async with _connect() as conn:
        cur = await conn.execute("UPDATE movies_requests SET status=? WHERE id=? AND (status='open' OR ?='open')", (st, req_id, st))
        await conn.commit()
        if cur.rowcount <= 0:
            return None
        async with conn.execute(
            "SELECT id, user_id, query, status, created_at FROM movies_requests WHERE id=?",
            (req_id,),
        ) as qcur:
            r = await qcur.fetchone()
    if not r:
        return None
    return {"id": int(r[0]), "user_id": int(r[1]), "query": r[2] or "", "status": r[3] or st, "created_at": r[4] or ""}


async def admin_basic_counts() -> dict[str, int]:
    """Read the operational dashboard in one snapshot without copying user records."""
    async with _connect() as conn:
        async with conn.execute("""SELECT COUNT(*), COUNT(CASE WHEN date(last_seen)=date('now') THEN 1 END),
            (SELECT COUNT(*) FROM support_tickets WHERE status='open'),
            (SELECT COUNT(*) FROM movies_requests WHERE status='open') FROM users""") as cur:
            row = await cur.fetchone()
    return dict(zip(('users', 'active_today', 'open_tickets', 'open_movie_requests'), map(int, row)))


async def admin_broadcast_counts() -> tuple[int, int]:
    async with _connect() as conn:
        async with conn.execute("""SELECT COUNT(*),
            COUNT(CASE WHEN datetime(last_seen) >= datetime('now', '-7 days') THEN 1 END)
            FROM users WHERE COALESCE(is_banned, 0)=0""") as cur:
            all_users, active = await cur.fetchone()
    return int(all_users), int(active)


async def admin_dashboard_counts() -> dict:
    chan_info = await get_official_channel()
    return {
        **await admin_basic_counts(),
        "active_7d": await _scalar("SELECT COUNT(*) FROM users WHERE datetime(last_seen) >= datetime('now', '-7 days')"),
        "banned": await _scalar("SELECT COUNT(*) FROM users WHERE is_banned=1"),
        "referrals": await count_referrals(),
        "official_channel": chan_info["channel"] or chan_info["url"],
        "official_channel_force": chan_info["force_join"],
        "links": await _scalar("SELECT COUNT(*) FROM shared_links"),
        "file_cache": await _scalar("SELECT COUNT(*) FROM file_cache"),
        "tracker_sources": await _scalar("SELECT COUNT(*) FROM tracker_sources WHERE is_active=1"),
        "tracker_items": await _scalar("SELECT COUNT(*) FROM tracker_items"),
        "movies_cached": await _scalar("SELECT COUNT(*) FROM movies_catalog_cache"),
        "movies_watched": await _scalar("SELECT COUNT(*) FROM movies_watched"),
        "movies_votes": await _scalar("SELECT COUNT(*) FROM movies_votes"),
        "maintenance": await is_maintenance_mode(),
    }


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


async def pref_clear(user_id: int, tool: str) -> None:
    async with _connect() as conn:
        await conn.execute('DELETE FROM user_prefs WHERE user_id=? AND tool=?', (user_id, tool))
        await conn.commit()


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
            "UPDATE support_tickets SET answer=?, status='answered', answered_at=CURRENT_TIMESTAMP WHERE id=? AND status='open'",
            ((answer or "").strip()[:3000], ticket_id),
        )
        await conn.commit()
        if cur.rowcount <= 0:
            return None
    return await ticket_get(ticket_id)


# ---------- Real Smart Tracker Persistence (SQLite WAL + FTS5) ----------


def _json_kw_dump(words: list[str] | tuple[str, ...]) -> str:
    import json

    cleaned = [w.strip()[:60] for w in words if (w or "").strip()][:20]
    return json.dumps(cleaned, ensure_ascii=False)


def _json_kw_load(raw: str | None) -> tuple[str, ...]:
    import json

    if not raw:
        return ()
    try:
        vals = json.loads(raw)
        if isinstance(vals, list):
            return tuple(str(x).strip() for x in vals if str(x).strip())
    except Exception:
        pass
    return ()


def _source_row_to_dict(r) -> dict:
    return {
        "id": int(r[0]),
        "user_id": int(r[1]),
        "source_type": r[2] or "web",
        "name": r[3] or "",
        "handle_or_url": r[4] or "",
        "fetch_url": r[5] or "",
        "is_active": bool(r[6]),
        "alerts_enabled": bool(r[7]),
        "include_keywords": _json_kw_load(r[8]),
        "exclude_keywords": _json_kw_load(r[9]),
        "last_polled_at": r[10] or "",
        "last_item_key": r[11] or "",
        "created_at": r[12] or "",
        "item_count": int(r[13]) if len(r) > 13 and r[13] is not None else 0,
    }


async def tracker_add_source(
    user_id: int,
    source_type: str,
    name: str,
    handle_or_url: str,
    fetch_url: str,
    *,
    include_keywords: tuple[str, ...] = (),
    exclude_keywords: tuple[str, ...] = (),
    alerts_enabled: bool = True,
) -> tuple[dict, bool]:
    """Insert a tracker source for `user_id`. Returns `(source_dict, created_new)`."""
    async with _connect() as conn:
        async with conn.execute(
            "SELECT id FROM tracker_sources WHERE user_id=? AND fetch_url=?",
            (user_id, fetch_url),
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            src_id = int(existing[0])
            src = await tracker_get_source(user_id, src_id)
            return src or {"id": src_id}, False
        cur = await conn.execute(
            """INSERT INTO tracker_sources
               (user_id, source_type, name, handle_or_url, fetch_url, is_active, alerts_enabled, include_keywords, exclude_keywords)
               VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)""",
            (
                user_id,
                source_type[:20],
                name[:60],
                handle_or_url[:180],
                fetch_url[:400],
                1 if alerts_enabled else 0,
                _json_kw_dump(include_keywords),
                _json_kw_dump(exclude_keywords),
            ),
        )
        await conn.commit()
        new_id = int(cur.lastrowid or 0)
    src = await tracker_get_source(user_id, new_id)
    return src or {"id": new_id}, True


async def tracker_list_sources(user_id: int, limit: int = 50) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT s.id, s.user_id, s.source_type, s.name, s.handle_or_url, s.fetch_url,
                      s.is_active, s.alerts_enabled, s.include_keywords, s.exclude_keywords,
                      s.last_polled_at, s.last_item_key, s.created_at,
                      (SELECT COUNT(*) FROM tracker_items i WHERE i.source_id = s.id)
               FROM tracker_sources s
               WHERE s.user_id=?
               ORDER BY s.id DESC LIMIT ?""",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [_source_row_to_dict(r) for r in rows]


async def tracker_get_source(user_id: int, source_id: int) -> dict | None:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT s.id, s.user_id, s.source_type, s.name, s.handle_or_url, s.fetch_url,
                      s.is_active, s.alerts_enabled, s.include_keywords, s.exclude_keywords,
                      s.last_polled_at, s.last_item_key, s.created_at,
                      (SELECT COUNT(*) FROM tracker_items i WHERE i.source_id = s.id)
               FROM tracker_sources s
               WHERE s.id=? AND s.user_id=?""",
            (source_id, user_id),
        ) as cur:
            row = await cur.fetchone()
    return _source_row_to_dict(row) if row else None


async def tracker_list_due_sources(limit: int = 40) -> list[dict]:
    """Return active sources with alerts enabled, oldest-polled first."""
    async with _connect() as conn:
        async with conn.execute(
            """SELECT s.id, s.user_id, s.source_type, s.name, s.handle_or_url, s.fetch_url,
                      s.is_active, s.alerts_enabled, s.include_keywords, s.exclude_keywords,
                      s.last_polled_at, s.last_item_key, s.created_at,
                      (SELECT COUNT(*) FROM tracker_items i WHERE i.source_id = s.id)
               FROM tracker_sources s
               WHERE s.is_active=1 AND s.alerts_enabled=1 AND s.source_type != 'telegram_bot'
               ORDER BY s.last_polled_at ASC, s.id ASC LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
    return [_source_row_to_dict(r) for r in rows]


async def tracker_channel_sources(chat_id: int) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute("SELECT user_id,id FROM tracker_sources WHERE source_type='telegram_bot' AND fetch_url=? AND is_active=1",
                                (f"telegram-bot://{chat_id}",)) as cur:
            rows = await cur.fetchall()
    return [source for uid, sid in rows if (source := await tracker_get_source(uid, sid)) is not None]


async def tracker_channel_disable(chat_id: int) -> None:
    async with _connect() as conn:
        await conn.execute("UPDATE tracker_sources SET is_active=0 WHERE source_type='telegram_bot' AND fetch_url=?", (f"telegram-bot://{chat_id}",))
        await conn.commit()


async def tracker_update_source_meta(
    source_id: int,
    *,
    name: str | None = None,
    fetch_url: str | None = None,
    source_type: str | None = None,
    last_item_key: str | None = None,
    mark_polled: bool = True,
) -> None:
    sets: list[str] = []
    args: list[object] = []
    if name:
        sets.append("name=?")
        args.append(name[:60])
    if fetch_url:
        sets.append("fetch_url=?")
        args.append(fetch_url[:400])
    if source_type:
        sets.append("source_type=?")
        args.append(source_type[:20])
    if last_item_key is not None:
        sets.append("last_item_key=?")
        args.append(last_item_key[:160])
    if mark_polled:
        sets.append("last_polled_at=CURRENT_TIMESTAMP")
    if not sets:
        return
    args.append(source_id)
    async with _connect() as conn:
        await conn.execute(f"UPDATE tracker_sources SET {', '.join(sets)} WHERE id=?", tuple(args))
        await conn.commit()


async def tracker_toggle_source(user_id: int, source_id: int) -> dict | None:
    async with _connect() as conn:
        cur = await conn.execute(
            "UPDATE tracker_sources SET is_active = CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE id=? AND user_id=?",
            (source_id, user_id),
        )
        await conn.commit()
        if cur.rowcount <= 0:
            return None
    return await tracker_get_source(user_id, source_id)


async def tracker_toggle_alerts(user_id: int, source_id: int) -> dict | None:
    async with _connect() as conn:
        cur = await conn.execute(
            "UPDATE tracker_sources SET alerts_enabled = CASE WHEN alerts_enabled=1 THEN 0 ELSE 1 END WHERE id=? AND user_id=?",
            (source_id, user_id),
        )
        await conn.commit()
        if cur.rowcount <= 0:
            return None
    return await tracker_get_source(user_id, source_id)


async def tracker_set_keywords(
    user_id: int,
    source_id: int,
    *,
    include_keywords: tuple[str, ...] | None = None,
    exclude_keywords: tuple[str, ...] | None = None,
) -> dict | None:
    sets: list[str] = []
    args: list[object] = []
    if include_keywords is not None:
        sets.append("include_keywords=?")
        args.append(_json_kw_dump(include_keywords))
    if exclude_keywords is not None:
        sets.append("exclude_keywords=?")
        args.append(_json_kw_dump(exclude_keywords))
    if not sets:
        return await tracker_get_source(user_id, source_id)
    args.extend([source_id, user_id])
    async with _connect() as conn:
        cur = await conn.execute(
            f"UPDATE tracker_sources SET {', '.join(sets)} WHERE id=? AND user_id=?",
            tuple(args),
        )
        await conn.commit()
        if cur.rowcount <= 0:
            return None
    return await tracker_get_source(user_id, source_id)


async def tracker_delete_source(user_id: int, source_id: int) -> bool:
    async with _connect() as conn:
        await conn.execute("DELETE FROM tracker_items_fts WHERE user_id=? AND source_id=?", (user_id, source_id))
        cur = await conn.execute("DELETE FROM tracker_sources WHERE id=? AND user_id=?", (source_id, user_id))
        await conn.commit()
        return cur.rowcount > 0


async def tracker_upsert_items(
    user_id: int,
    source_id: int,
    items: list[dict],
    *,
    mark_alert_sent: bool = False,
) -> list[dict]:
    """Insert unseen items into `tracker_items` + `tracker_items_fts`. Returns ONLY newly inserted items."""
    if not items:
        return []
    inserted: list[dict] = []
    async with _connect() as conn:
        for it in items:
            ext_key = str(it.get("external_key") or "").strip()[:160]
            if not ext_key:
                continue
            cur = await conn.execute(
                """INSERT OR IGNORE INTO tracker_items
                   (source_id, user_id, external_key, title, body, norm_title, norm_body, post_url, published_at, has_media, media_json, alert_sent)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    source_id,
                    user_id,
                    ext_key,
                    str(it.get("title") or "")[:240],
                    str(it.get("body") or "")[:4000],
                    str(it.get("norm_title") or "")[:300],
                    str(it.get("norm_body") or "")[:4500],
                    str(it.get("post_url") or "")[:500],
                    str(it.get("published_at") or "")[:64],
                    1 if (it.get("has_media") or it.get("media")) else 0,
                    _json_media_dump(it.get("media") or it.get("media_json") or []),
                    1 if mark_alert_sent else 0,
                ),
            )
            if cur.rowcount and cur.lastrowid:
                row_id = int(cur.lastrowid)
                await conn.execute(
                    "INSERT INTO tracker_items_fts (item_id, user_id, source_id, norm_title, norm_body) VALUES (?, ?, ?, ?, ?)",
                    (
                        row_id,
                        user_id,
                        source_id,
                        str(it.get("norm_title") or "")[:300],
                        str(it.get("norm_body") or "")[:4500],
                    ),
                )
                row_dict = dict(it)
                row_dict["id"] = row_id
                row_dict["source_id"] = source_id
                row_dict["user_id"] = user_id
                inserted.append(row_dict)
        if inserted:
            await conn.commit()
    return inserted


async def tracker_edit_channel_item(user_id: int, source_id: int, item: dict) -> None:
    """Keep channel edits and the FTS row in sync without creating a duplicate alert."""
    async with _connect() as conn:
        async with conn.execute("SELECT id FROM tracker_items WHERE user_id=? AND source_id=? AND external_key=?",
                                (user_id, source_id, item["external_key"])) as cur:
            existing = await cur.fetchone()
        if existing:
            await conn.execute("UPDATE tracker_items SET title=?,body=?,norm_title=?,norm_body=?,has_media=?,media_json=? WHERE id=? AND user_id=?",
                (item["title"], item["body"], item["norm_title"], item["norm_body"], int(item["has_media"]), _json_media_dump(item["media"]), existing[0], user_id))
            await conn.execute("DELETE FROM tracker_items_fts WHERE item_id=? AND user_id=?", (existing[0], user_id))
            await conn.execute("INSERT INTO tracker_items_fts(item_id,user_id,source_id,norm_title,norm_body) VALUES(?,?,?,?,?)",
                               (existing[0], user_id, source_id, item["norm_title"], item["norm_body"]))
            await conn.commit()


async def tracker_mark_alerts_sent(item_ids: list[int]) -> None:
    if not item_ids:
        return
    placeholders = ",".join("?" for _ in item_ids)
    async with _connect() as conn:
        await conn.execute(f"UPDATE tracker_items SET alert_sent=1 WHERE id IN ({placeholders})", tuple(item_ids))
        await conn.commit()


def _json_media_dump(media: list[dict] | str | None) -> str:
    import json

    if isinstance(media, str):
        return media[:8000]
    if not media:
        return "[]"
    cleaned: list[dict] = []
    for m in media[:10]:
        if isinstance(m, dict) and m.get("type") == "telegram_post":
            try:
                chat_id, message_id = int(m["telegram_chat_id"]), int(m["telegram_message_id"])
                if chat_id < 0 and message_id > 0:
                    cleaned.append({"type": "telegram_post", "telegram_chat_id": chat_id, "telegram_message_id": message_id})
            except (KeyError, ValueError, TypeError):
                pass
            continue
        if isinstance(m, dict) and m.get("url"):
            cleaned.append(
                {
                    "type": str(m.get("type") or "photo")[:16],
                    "url": str(m.get("url") or "")[:600],
                    "name": str(m.get("name") or "")[:120],
                }
            )
    return json.dumps(cleaned, ensure_ascii=False)


def _json_media_load(raw: str | None) -> list[dict]:
    import json

    if not raw:
        return []
    try:
        vals = json.loads(raw)
        if isinstance(vals, list):
            return [v for v in vals if isinstance(v, dict) and (v.get("url") or (
                v.get("type") == "telegram_post" and isinstance(v.get("telegram_chat_id"), int)
                and isinstance(v.get("telegram_message_id"), int)))]
    except Exception:
        pass
    return []


def _item_row_to_dict(r) -> dict:
    return {
        "id": int(r[0]),
        "source_id": int(r[1]),
        "user_id": int(r[2]),
        "external_key": r[3] or "",
        "title": r[4] or "",
        "body": r[5] or "",
        "norm_title": r[6] or "",
        "norm_body": r[7] or "",
        "post_url": r[8] or "",
        "published_at": r[9] or "",
        "has_media": bool(r[10]),
        "media": _json_media_load(r[11]),
        "fetched_at": r[12] or "",
        "source_name": r[13] or "",
        "source_type": r[14] or "web",
        "bm25": float(r[15]) if len(r) > 15 and r[15] is not None else 0.0,
    }


async def tracker_get_item(user_id: int, item_id: int) -> dict | None:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT i.id, i.source_id, i.user_id, i.external_key, i.title, i.body,
                      i.norm_title, i.norm_body, i.post_url, i.published_at, i.has_media, i.media_json,
                      i.fetched_at, s.name, s.source_type
               FROM tracker_items i
               JOIN tracker_sources s ON s.id = i.source_id
               WHERE i.id=? AND i.user_id=?""",
            (item_id, user_id),
        ) as cur:
            row = await cur.fetchone()
    return _item_row_to_dict(row) if row else None


async def tracker_recent_items(user_id: int, *, source_id: int | None = None, limit: int = 15) -> list[dict]:
    async with _connect() as conn:
        if source_id is not None:
            sql = """SELECT i.id, i.source_id, i.user_id, i.external_key, i.title, i.body,
                            i.norm_title, i.norm_body, i.post_url, i.published_at, i.has_media, i.media_json,
                            i.fetched_at, s.name, s.source_type
                     FROM tracker_items i
                     JOIN tracker_sources s ON s.id = i.source_id
                     WHERE i.user_id=? AND i.source_id=?
                     ORDER BY i.id DESC LIMIT ?"""
            args = (user_id, source_id, limit)
        else:
            sql = """SELECT i.id, i.source_id, i.user_id, i.external_key, i.title, i.body,
                            i.norm_title, i.norm_body, i.post_url, i.published_at, i.has_media, i.media_json,
                            i.fetched_at, s.name, s.source_type
                     FROM tracker_items i
                     JOIN tracker_sources s ON s.id = i.source_id
                     WHERE i.user_id=?
                     ORDER BY i.id DESC LIMIT ?"""
            args = (user_id, limit)
        async with conn.execute(sql, args) as cur:
            rows = await cur.fetchall()
    return [_item_row_to_dict(r) for r in rows]


async def tracker_daily_items(user_id: int, *, source_id: int | None = None, hours: int = 24, limit: int = 20) -> list[dict]:
    """Return posts fetched within the last `hours` hours (daily channel feed)."""
    h = max(1, min(168, int(hours)))
    async with _connect() as conn:
        if source_id is not None:
            sql = """SELECT i.id, i.source_id, i.user_id, i.external_key, i.title, i.body,
                            i.norm_title, i.norm_body, i.post_url, i.published_at, i.has_media, i.media_json,
                            i.fetched_at, s.name, s.source_type
                     FROM tracker_items i
                     JOIN tracker_sources s ON s.id = i.source_id
                     WHERE i.user_id=? AND i.source_id=? AND datetime(i.fetched_at) >= datetime('now', ?)
                     ORDER BY i.id DESC LIMIT ?"""
            args = (user_id, source_id, f"-{h} hours", limit)
        else:
            sql = """SELECT i.id, i.source_id, i.user_id, i.external_key, i.title, i.body,
                            i.norm_title, i.norm_body, i.post_url, i.published_at, i.has_media, i.media_json,
                            i.fetched_at, s.name, s.source_type
                     FROM tracker_items i
                     JOIN tracker_sources s ON s.id = i.source_id
                     WHERE i.user_id=? AND datetime(i.fetched_at) >= datetime('now', ?)
                     ORDER BY i.id DESC LIMIT ?"""
            args = (user_id, f"-{h} hours", limit)
        async with conn.execute(sql, args) as cur:
            rows = await cur.fetchall()
    return [_item_row_to_dict(r) for r in rows]


async def tracker_search_fts(user_id: int, fts_match: str, *, limit: int = 25) -> list[dict]:
    """Fast BM25-ranked SQLite FTS5 search over `user_id`'s tracked posts."""
    q = (fts_match or "").strip()
    if not q:
        return []
    async with _connect() as conn:
        async with conn.execute(
            """SELECT i.id, i.source_id, i.user_id, i.external_key, i.title, i.body,
                      i.norm_title, i.norm_body, i.post_url, i.published_at, i.has_media, i.media_json,
                      i.fetched_at, s.name, s.source_type,
                      bm25(tracker_items_fts, 3.0, 1.0) AS rank_score
               FROM tracker_items_fts f
               JOIN tracker_items i ON i.id = f.item_id
               JOIN tracker_sources s ON s.id = i.source_id
               WHERE f.user_id = ? AND tracker_items_fts MATCH ?
               ORDER BY rank_score ASC, i.id DESC
               LIMIT ?""",
            (user_id, q, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [_item_row_to_dict(r) for r in rows]


async def tracker_save_post(
    user_id: int,
    *,
    source_name: str,
    title: str,
    body: str,
    post_url: str,
    media: list[dict] | None = None,
) -> tuple[int, bool]:
    """Bookmark a tracker post for `user_id`. Returns `(saved_id, created_new)`."""
    async with _connect() as conn:
        async with conn.execute(
            "SELECT id FROM tracker_saved WHERE user_id=? AND post_url=?",
            (user_id, post_url[:500]),
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            return int(existing[0]), False
        cur = await conn.execute(
            """INSERT INTO tracker_saved (user_id, source_name, title, body, post_url, media_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, source_name[:80], title[:240], body[:4000], post_url[:500], _json_media_dump(media)),
        )
        await conn.commit()
        return int(cur.lastrowid or 0), True


async def tracker_list_saved(user_id: int, limit: int = 20) -> list[dict]:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT id, source_name, title, body, post_url, media_json, saved_at
               FROM tracker_saved WHERE user_id=? ORDER BY id DESC LIMIT ?""",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [
        {
            "id": int(r[0]),
            "source_name": r[1] or "",
            "title": r[2] or "",
            "body": r[3] or "",
            "post_url": r[4] or "",
            "media": _json_media_load(r[5]),
            "has_media": bool(_json_media_load(r[5])),
            "saved_at": r[6] or "",
        }
        for r in rows
    ]


async def tracker_get_saved(user_id: int, saved_id: int) -> dict | None:
    async with _connect() as conn:
        async with conn.execute(
            """SELECT id, source_name, title, body, post_url, media_json, saved_at
               FROM tracker_saved WHERE id=? AND user_id=?""",
            (saved_id, user_id),
        ) as cur:
            r = await cur.fetchone()
    if not r:
        return None
    media = _json_media_load(r[5])
    return {
        "id": int(r[0]),
        "source_name": r[1] or "",
        "title": r[2] or "",
        "body": r[3] or "",
        "post_url": r[4] or "",
        "media": media,
        "has_media": bool(media),
        "saved_at": r[6] or "",
    }


async def tracker_delete_saved(user_id: int, saved_id: int) -> bool:
    async with _connect() as conn:
        cur = await conn.execute("DELETE FROM tracker_saved WHERE id=? AND user_id=?", (saved_id, user_id))
        await conn.commit()
        return cur.rowcount > 0


async def tracker_prune_items(max_age_days: int = 30, max_per_source: int = 250) -> int:
    """Auto-expire stale tracker items & cap items per source so SQLite stays compact."""
    days = max(1, int(max_age_days))
    cap = max(1, int(max_per_source))
    removed = 0
    async with _connect() as conn:
        async with conn.execute(
            "SELECT id FROM tracker_items WHERE datetime(fetched_at) < datetime('now', ?)",
            (f"-{days} days",),
        ) as cur:
            stale_ids = [int(r[0]) for r in await cur.fetchall()]
        if stale_ids:
            ph = ",".join("?" for _ in stale_ids)
            await conn.execute(f"DELETE FROM tracker_items_fts WHERE item_id IN ({ph})", tuple(stale_ids))
            c = await conn.execute(f"DELETE FROM tracker_items WHERE id IN ({ph})", tuple(stale_ids))
            removed += max(0, c.rowcount or 0)

        # Also enforce per-source cap (oldest first)
        async with conn.execute("SELECT source_id, COUNT(*) FROM tracker_items GROUP BY source_id HAVING COUNT(*) > ?", (cap,)) as cur:
            over_sources = await cur.fetchall()
        for src_id, total in over_sources:
            overflow = int(total) - cap
            async with conn.execute(
                "SELECT id FROM tracker_items WHERE source_id=? ORDER BY id ASC LIMIT ?",
                (int(src_id), overflow),
            ) as o_cur:
                old_ids = [int(r[0]) for r in await o_cur.fetchall()]
            if old_ids:
                ph = ",".join("?" for _ in old_ids)
                await conn.execute(f"DELETE FROM tracker_items_fts WHERE item_id IN ({ph})", tuple(old_ids))
                c2 = await conn.execute(f"DELETE FROM tracker_items WHERE id IN ({ph})", tuple(old_ids))
                removed += max(0, c2.rowcount or 0)
        if removed:
            await conn.commit()
    return removed



async def movie_cache_list_recent(limit: int = 120) -> list[dict]:
    import json

    async with _connect() as conn:
        async with conn.execute(
            """SELECT slug, imdb_id, title_en, title_fa, kind, year, imdb_rating, genres,
                      poster_url, plot_fa, seasons_json, sources_json, updated_at
               FROM movies_catalog_cache
               ORDER BY updated_at DESC LIMIT ?""",
            (max(1, int(limit)),),
        ) as cur:
            rows = await cur.fetchall()
    out: list[dict] = []
    for r in rows:
        try:
            seasons = tuple(int(x) for x in json.loads(r[10] or "[]") if int(x) > 0)
        except Exception:
            seasons = ()
        try:
            sources = json.loads(r[11] or "[]")
            if not isinstance(sources, list):
                sources = []
        except Exception:
            sources = []
        out.append(
            {
                "slug": r[0],
                "imdb_id": r[1] or "",
                "title_en": r[2] or "",
                "title_fa": r[3] or "",
                "kind": r[4] or "فیلم",
                "year": r[5] or "",
                "imdb_rating": r[6] or "",
                "genres": r[7] or "",
                "poster_url": r[8] or "",
                "plot_fa": r[9] or "",
                "seasons": seasons,
                "sources": sources,
                "updated_at": r[12] or "",
            }
        )
    return out

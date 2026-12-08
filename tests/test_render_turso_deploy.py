"""Tests for Turso Hrana HTTP v2 dual-mode DB and Render /health server."""
from __future__ import annotations

import json
import sqlite3

import aiohttp
import pytest

from database import db
import main as chanteh_main


def _make_hrana_post(sqlite_path: str):
    """Build a mock aiohttp ClientSession.post backed by an in-process SQLite file."""
    conn = sqlite3.connect(sqlite_path)
    conn.execute("PRAGMA foreign_keys=ON")

    def _decode_arg(arg: dict) -> object:
        t = arg.get("type")
        if t == "null":
            return None
        if t == "integer":
            return int(arg["value"])
        if t == "float":
            return float(arg["value"])
        if t == "text":
            return str(arg["value"])
        return arg.get("value")

    def _encode_cell(val: object) -> dict:
        if val is None:
            return {"type": "null"}
        if isinstance(val, int):
            return {"type": "integer", "value": str(val)}
        if isinstance(val, float):
            return {"type": "float", "value": val}
        return {"type": "text", "value": str(val)}

    class _FakeResponse:
        def __init__(self, status: int, body: dict) -> None:
            self.status = status
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return self._body

        async def text(self):
            return json.dumps(self._body)

    def fake_post(session, url, json=None, **kwargs):
        assert url == "https://fake-chanteh.turso.io/v2/pipeline"
        assert session.headers.get("Authorization") == "Bearer test-token"
        results = []
        for req in (json or {}).get("requests", []):
            if req.get("type") == "close":
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            stmt = req.get("stmt") or {}
            sql = stmt.get("sql", "")
            args = tuple(_decode_arg(a) for a in (stmt.get("args") or []))
            try:
                cur = conn.execute(sql, args)
                rows = [[_encode_cell(c) for c in r] for r in cur.fetchall()]
                conn.commit()
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "rows": rows,
                                "affected_row_count": max(0, cur.rowcount or 0),
                                "last_insert_rowid": str(cur.lastrowid) if cur.lastrowid else None,
                            },
                        },
                    }
                )
            except Exception as exc:
                results.append({"type": "error", "error": {"message": str(exc)}})
        return _FakeResponse(200, {"results": results})

    return fake_post, conn


@pytest.mark.asyncio
async def test_turso_hrana_dual_mode_and_local_override(tmp_path, monkeypatch):
    sim_db = str(tmp_path / "sim_turso.db")
    fake_post, raw_conn = _make_hrana_post(sim_db)
    monkeypatch.setattr(aiohttp.ClientSession, "post", fake_post)
    try:
        monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://fake-chanteh.turso.io")
        monkeypatch.setenv("TURSO_AUTH_TOKEN", "test-token")
        db.use_remote(True)
        assert db.is_turso_enabled() is True

        await db.init_db()
        await db.upsert_user(101, "tester", "Test User")
        assert await db.count_users() == 1

        await db.link_create("lm_abc123", 101, "Bundle", [{"item_type": "text", "text_content": "hello"}])
        bundle = await db.link_get("lm_abc123")
        assert bundle is not None and bundle["title"] == "Bundle" and len(bundle["items"]) == 1
        assert await db.link_delete("lm_abc123", 101) is True
        assert await db.link_get("lm_abc123") is None

        tid = await db.ticket_create(101, "tester", "Need help")
        assert tid >= 1

        # set_path must keep tests strictly local even if env vars remain present
        local_db = tmp_path / "local_only.db"
        db.set_path(local_db)
        assert db.is_turso_enabled() is False
        await db.init_db()
        assert await db.count_users() == 0
    finally:
        db.set_path(tmp_path / "cleanup.db")
        raw_conn.close()


@pytest.mark.asyncio
async def test_render_health_handler_payload():
    resp = await chanteh_main._health_handler(None)  # type: ignore[arg-type]
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["status"] == "ok"
    assert body["service"] == "chanteh-hub"
    assert body["db"] in ("sqlite", "turso")

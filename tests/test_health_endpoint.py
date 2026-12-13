"""Tests for the local HTTP /health readiness endpoint and SQLite WAL default."""
from __future__ import annotations

import json
import pytest

import main as chanteh_main
from database import db


@pytest.mark.asyncio
async def test_health_handler_sqlite_payload(tmp_path):
    db.set_path(tmp_path / "health_test.db")
    await db.init_db()
    resp = await chanteh_main._health_handler(None)  # type: ignore[arg-type]
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["status"] == "ok"
    assert body["service"] == "chanteh-hub"
    assert body["db"] == "sqlite"
    assert isinstance(body["ui_preview_mode"], bool)
    assert body["queue"]["limit"] == 2


@pytest.mark.asyncio
async def test_health_returns_503_when_database_is_unavailable(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(db, "_scalar", AsyncMock(side_effect=RuntimeError("offline")))
    response = await chanteh_main._health_handler(None)
    assert response.status == 503
    assert json.loads(response.text)["status"] == "degraded"

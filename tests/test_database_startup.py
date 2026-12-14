from __future__ import annotations

import aiosqlite

from database import db


async def test_init_db_keeps_existing_data_and_skips_tracker_schema(tmp_path, monkeypatch):
    database_path = tmp_path / "existing.db"
    async with aiosqlite.connect(database_path) as conn:
        await conn.execute("CREATE TABLE unrelated_records (value TEXT NOT NULL)")
        await conn.execute("INSERT INTO unrelated_records(value) VALUES ('preserve me')")
        await conn.commit()

    monkeypatch.setattr(db, "_path", database_path)
    monkeypatch.setattr(db, "_force_local", True)
    checked_tables: list[str] = []
    ensure_column = db._ensure_column

    async def record_ensured_table(conn, table: str, column: str, definition: str) -> None:
        checked_tables.append(table)
        await ensure_column(conn, table, column, definition)

    monkeypatch.setattr(db, "_ensure_column", record_ensured_table)
    await db.init_db()

    async with aiosqlite.connect(database_path) as conn:
        async with conn.execute("SELECT value FROM unrelated_records") as cursor:
            assert await cursor.fetchone() == ("preserve me",)
        async with conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'tracker_%'") as cursor:
            assert await cursor.fetchone() is None

    assert "tracker_items" not in checked_tables
    assert "tracker_" not in db.SCHEMA.lower()


async def test_init_db_preserves_preexisting_tracker_tables_without_migrating_them(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(database_path) as conn:
        await conn.execute("CREATE TABLE tracker_items (id INTEGER PRIMARY KEY, note TEXT NOT NULL)")
        await conn.execute("INSERT INTO tracker_items(note) VALUES ('leave untouched')")
        await conn.commit()

    monkeypatch.setattr(db, "_path", database_path)
    monkeypatch.setattr(db, "_force_local", True)
    checked_tables: list[str] = []
    ensure_column = db._ensure_column

    async def record_ensured_table(conn, table: str, column: str, definition: str) -> None:
        checked_tables.append(table)
        await ensure_column(conn, table, column, definition)

    monkeypatch.setattr(db, "_ensure_column", record_ensured_table)
    await db.init_db()

    async with aiosqlite.connect(database_path) as conn:
        async with conn.execute("SELECT note FROM tracker_items") as cursor:
            assert await cursor.fetchone() == ("leave untouched",)

    assert "tracker_items" not in checked_tables

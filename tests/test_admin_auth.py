import asyncio
from dataclasses import replace

import pytest
import pytest_asyncio

from core import admin_auth as auth, config
from database import db


@pytest_asyncio.fixture
async def admins(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "_path", tmp_path / "admins.db")
    monkeypatch.setattr(db, "_turso_config", lambda: None)
    monkeypatch.setenv("ADMIN_ID", "11")
    monkeypatch.setenv("ADMIN_IDS", "22, 11; 33\t22 0 -4 bad ² 1_2")
    monkeypatch.setattr(config, "settings", config.load_settings())
    await db.init_db()


def test_parse_user_id():
    assert auth.parse_user_id(" ۱۲۳ ") == 123
    assert auth.parse_user_id(str((1 << 52) - 1)) == (1 << 52) - 1
    for text in (None, "", "0", "-1", "+2", "1_2", "1.5", "²", "@name", str(1 << 52), "9" * 5000):
        assert auth.parse_user_id(text) is None


def test_env_requires_explicit_owner(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "22,33")
    for raw in ("", "0", "-11", "1_1", "invalid"):
        monkeypatch.setenv("ADMIN_ID", raw)
        settings = config.load_settings()
        assert settings.admin_id == 0
        assert settings.admin_ids == ()
    monkeypatch.setenv("ADMIN_ID", "11")
    monkeypatch.delenv("ADMIN_IDS")
    assert config.load_settings().admin_ids == (11,)


@pytest.mark.asyncio
async def test_env_revocation_survives_reload(admins, monkeypatch):
    assert config.settings.admin_ids == (11, 22, 33)
    assert await auth.is_admin(22) and not auth.is_owner(22)
    assert not await auth.set_sub_admin(22, True)
    assert await auth.set_sub_admin(22, False)
    monkeypatch.setattr(config, "settings", config.load_settings())
    assert not await auth.is_admin(22)
    assert await auth.admin_ids() == (11, 33)
    assert not await auth.set_sub_admin(22, False)
    assert await auth.set_sub_admin(22, True)
    assert await auth.admin_ids() == (11, 22, 33)


@pytest.mark.asyncio
async def test_concurrent_grants_and_revocations(admins):
    changes = await asyncio.gather(*(auth.set_sub_admin(uid, True) for uid in (44, 55, 44)))
    assert sum(changes) == 2
    assert await auth.is_admin(44)
    assert await auth.set_sub_admin(44, False)
    assert not await auth.is_admin(44)
    assert await auth.admin_ids() == (11, 22, 33, 55)


@pytest.mark.asyncio
async def test_owner_and_invalid_targets(admins, monkeypatch):
    assert auth.is_owner(11) and await auth.is_admin(11)
    for uid in (11, None, True, 0, -1, 1 << 52, 11.0, "22"):
        assert not await auth.set_sub_admin(uid, False)
        assert not await auth.set_sub_admin(uid, True)
    assert await auth.set_sub_admin(44, True)
    monkeypatch.setattr(config, "settings", replace(config.settings, admin_id=0))
    assert not auth.is_owner(0)
    assert await auth.admin_ids() == ()
    for uid in (11, 22, 44):
        assert not await auth.is_admin(uid)
    assert not await auth.set_sub_admin(55, True)

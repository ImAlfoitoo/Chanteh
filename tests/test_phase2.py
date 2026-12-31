import asyncio
import importlib
import json
import os
import time

import pytest

from core import emoji_helper, keyboards
from core.config import EMOJI_FILE
from database import db
from utils import queue_manager, temp_cleaner

MODULES = list(keyboards.TOOL_LABELS)


@pytest.fixture
async def tmpdb(tmp_path):
    db.set_path(tmp_path / "t.db")
    await db.init_db()
    yield


def test_emoji_fallback_and_custom():
    assert emoji_helper.emoji("x", {}) == emoji_helper.DEFAULT
    assert emoji_helper.emoji("a", {"a": {"id": "", "fallback": "🧰"}}) == "🧰"
    assert emoji_helper.emoji("a", {"a": {"id": "123", "fallback": "🧰"}}) == '<tg-emoji emoji-id="123">🧰</tg-emoji>'
    assert emoji_helper.emoji("a", {"a": {"id": "bad", "fallback": "🧰"}}) == "🧰"
    assert "tools" in json.loads(EMOJI_FILE.read_text(encoding="utf-8"))


def test_main_menu():
    kb = keyboards.main_menu()
    assert [b.text for b in kb.keyboard[0]] == [keyboards.BTN_TOOLS, keyboards.BTN_CRYPTO]
    assert [b.text for b in kb.keyboard[1]] == [keyboards.BTN_SUPPORT, keyboards.BTN_MOVIES]
    assert len(kb.keyboard) == 2


def test_tools_menu_two_columns_all_tools():
    rows = keyboards.tools_menu().keyboard
    assert all(len(r) == 2 for r in rows[:-1])
    texts = [b.text for r in rows for b in r]
    assert len(keyboards.TOOL_LABELS) == 10
    assert set(keyboards.NESTED_LABELS) == {"sticker_maker", "website_host"}
    assert set(keyboards.NESTED_LABELS.values()).isdisjoint(texts)
    assert set(keyboards.NESTED_LABELS.values()) <= keyboards.MENU_TEXTS
    assert keyboards.BTN_CRYPTO not in texts
    for label in keyboards.TOOL_LABELS.values():
        assert label in texts
    assert texts[-1] == keyboards.BTN_BACK


@pytest.mark.parametrize("name", list(keyboards.TOOL_LABELS) + list(keyboards.EXTRA_MODULE_ROUTERS))
def test_module_files_and_router(name):
    for f in ("handler.py", "service.py"):
        assert os.path.exists(os.path.join("src", "modules", name, f))
    mod = importlib.import_module(f"modules.{name}.handler")
    assert mod.router.name == name


def test_dispatcher_builds():
    import main
    dp = main.build_dispatcher()
    assert len(dp.sub_routers) == 1 + len(keyboards.TOOL_LABELS) + len(keyboards.EXTRA_MODULE_ROUTERS)


async def test_db_users_and_cache(tmpdb):
    assert await db.count_users() == 0
    await db.upsert_user(1, "a", "A")
    await db.upsert_user(1, "b", "B")
    await db.upsert_user(2, None, "C")
    assert await db.count_users() == 2
    assert await db.count_active_today() == 2
    assert await db.cache_get("k") is None
    await db.cache_put("k", "FID", "audio")
    assert await db.cache_get("k") == "FID"
    assert await db.count_cache() == 1


async def test_queue_limits_concurrency():
    qm = queue_manager.QueueManager(2)
    cur = peak = 0

    async def job():
        nonlocal cur, peak
        cur += 1
        peak = max(peak, cur)
        await asyncio.sleep(0.02)
        cur -= 1

    await asyncio.gather(*(qm.run(job) for _ in range(8)))
    assert peak == 2


def test_temp_cleaner(tmp_path):
    old, new = tmp_path / "old.bin", tmp_path / "new.bin"
    old.write_text("x")
    new.write_text("x")
    t = time.time() - 7200
    os.utime(old, (t, t))
    assert temp_cleaner.clean_once(tmp_path, 3600) == 1
    assert not old.exists() and new.exists()


async def test_admin_and_start_handlers(tmpdb, monkeypatch):
    from types import SimpleNamespace

    from core import handlers

    monkeypatch.setattr(handlers, "settings", SimpleNamespace(admin_id=42, support_username="@sup"))
    from dataclasses import replace
    from core import config
    monkeypatch.setattr(config, 'settings', replace(config.settings, admin_id=42, admin_ids=(42,)))
    assert await handlers.is_admin(42) and not await handlers.is_admin(7)
    monkeypatch.setattr(handlers, "settings", SimpleNamespace(admin_id=0, support_username=""))
    assert not await handlers.is_admin(0)

    sent = []

    class Msg:
        def __init__(self, uid):
            self.from_user = SimpleNamespace(id=uid, username="u", full_name="U")

        async def answer(self, text, **kw):
            sent.append(text)

    class State:
        cleared = False

        async def clear(self):
            self.cleared = True

    monkeypatch.setattr(handlers, "settings", SimpleNamespace(admin_id=42, support_username="@sup"))
    st = State()
    await handlers.cmd_start(Msg(5), st)
    assert st.cleared and await db.count_users() == 1
    count_before_admin = len(sent)
    await handlers.admin(Msg(7))
    assert len(sent) == count_before_admin  # non-admin gets nothing
    n = len(sent)
    await handlers.admin(Msg(42))
    assert len(sent) == n + 1 and "1" in sent[-1]
    from modules.support import handler as sp_h, service as sp_s

    monkeypatch.setattr(sp_s, "settings", SimpleNamespace(admin_id=42, support_username="@sup"))
    await sp_h.open_tool(Msg(5), State())
    assert "@sup" in sent[-1]

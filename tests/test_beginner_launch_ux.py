"""User journeys and launch guards: isolated data, slow providers, concurrency and actual WAL snapshots."""
from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.sections import all_module_names
from database import db
from modules.movies import handler as movies, runtime, service
from utils import db_backup
from utils.bot_ui import format_error_reply
from utils.queue_manager import QueueManager, UserQueueFullError


class State:
    def __init__(self):
        self.data = {}
        self.state = None

    async def clear(self):
        self.data.clear()
        self.state = None

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, value):
        self.state = value

    async def get_state(self):
        return self.state.state if self.state else None


def message(uid=500, text=""):
    return SimpleNamespace(
        text=text, photo=None, caption=None, from_user=SimpleNamespace(id=uid),
        answer=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())),
        edit_text=AsyncMock(), edit_reply_markup=AsyncMock(),
    )


def call(data, uid=500, msg=None):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), message=msg or message(uid), answer=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("parent,child", [("converter", "sticker_maker"), ("link_maker", "website_host")])
async def test_nested_tools_and_back(parent, child):
    from core import handlers, keyboards
    from modules.converter import handler as converter

    msg, state = message(), State()
    msg.chat = SimpleNamespace(type="supergroup")

    def buttons():
        rows = msg.answer.await_args.kwargs["reply_markup"].inline_keyboard
        return {b.callback_data: b.text for row in rows for b in row}

    await handlers.tools(msg, state)
    msg.answer.assert_awaited_once()
    assert buttons() == {f"gc:open:{key}": label for key, label in keyboards.TOOL_LABELS.items()}
    await handlers.cb_group_open(call(f"gc:open:{parent}", msg=msg), state)
    parent_state = await state.get_state()
    route = f"gc:open:{child}"
    assert buttons()[route] == keyboards.NESTED_LABELS[child]
    await handlers.cb_group_open(call(route, msg=msg), state)
    if child == "sticker_maker":
        assert set(buttons()) == {"cv:target:sticker", "cv:target:video_sticker", "cv:target:gif"}
        for target in ("sticker", "video_sticker", "gif"):
            await converter.cb_choose_target(call(f"cv:target:{target}", msg=msg), state)
            assert state.data["target"] == target
            await handlers.prev_menu(msg, state)
            assert state.state == converter.ConvertSG.stickers
    else:
        assert await state.get_state() == "HostingSG:upload"
    await handlers.prev_menu(msg, state)
    assert await state.get_state() == parent_state
    assert route in buttons()


@pytest.fixture
async def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "launch.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.parametrize("module", all_module_names())
async def test_all_20_entries_explain_input_output_and_next_step(module, isolated):
    msg, state = message(), State()
    await importlib.import_module(f"modules.{module}.handler").open_tool(msg, state)
    texts = [args.args[0] for args in msg.answer.await_args_list]
    intro = next(text for text in texts if "کاربرد:" in text)
    assert "الان چه بفرستید:" in intro and "خروجی:" in intro and "▸" in intro
    assert "مثال:" in intro or module in ("movies",)
    assert len(intro) < 2200
    for jargon in ("FTS5", "ONNX", "sherpa-onnx", "ClamAV", "FFmpeg", "ID3", "RTX", "فرانت‌اند"):
        assert jargon not in intro
    for args in msg.answer.await_args_list:
        markup = args.kwargs.get("reply_markup")
        if markup is None:
            continue
        for row in getattr(markup, "inline_keyboard", ()):
            for button in row:
                assert button.style is None
                assert not button.callback_data or len(button.callback_data.encode()) <= 64
        for row in getattr(markup, "keyboard", ()):
            for button in row:
                assert button.text in ("🔙 بازگشت", "🏠 منوی اصلی")


@pytest.mark.asyncio
async def test_version_is_required_and_survives_search_title_delivery(isolated, monkeypatch):
    query = "Interstellar"
    state, msg = State(), message(text=query)
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(service, "search_titles", search)
    await movies.receive_search_query(msg, state)
    search.assert_not_awaited()
    assert state.data["pending_movie_query"] == query
    assert "بدون سانسور" in msg.answer.await_args.args[0]
    choice = call("mv:ver:c")
    await movies.cb_choose_version(choice, state)
    assert await movies._version_mode(500) == service.CENSORSHIP_CENSORED
    assert search.await_args.kwargs["censorship"] == service.CENSORSHIP_CENSORED


@pytest.mark.asyncio
async def test_four_filters_and_pagination_hold_a_stable_snapshot(isolated, monkeypatch):
    await db.pref_set(500, "movie_version", service.CENSORSHIP_UNCENSORED)
    state = State()
    seed = service.TitleItem(slug="seed", title_en="Title", title_fa="عنوان", kind="فیلم", year="2025", genres="اکشن")
    pool = [replace(seed, slug=f"title_{i}", title_en=f"Title {i}") for i in range(20)]
    fetch = AsyncMock(return_value=(pool, len(pool)))
    monkeypatch.setattr(service, "fetch_trending_page", fetch)
    for cb in ("mv:flt:k:m", "mv:flt:g:action", "mv:flt:y:e2025", "mv:flt:c:u", "mv:flt:apply"):
        await movies.cb_filter(call(cb), state)
    kwargs = fetch.await_args.kwargs
    assert (kwargs["kind"], kwargs["genre"], kwargs["year_spec"], kwargs["censorship"]) == (
        "فیلم", "action", "e2025", "uncensored")
    msg1 = call("mv:tr:1")
    await movies.cb_trending_page(msg1, state)
    # A refresh cannot shift later pages in this user's existing result set.
    fetch.return_value = (list(reversed(pool)), len(pool))
    msg2 = call("mv:tr:2")
    await movies.cb_trending_page(msg2, state)
    def titles(msg):
        kb = msg.message.edit_text.await_args.kwargs["reply_markup"]
        return {b.callback_data for row in kb.inline_keyboard for b in row if (b.callback_data or "").startswith("mv:t:")}
    assert len(titles(msg1)) == len(titles(msg2)) == 8
    assert titles(msg1).isdisjoint(titles(msg2))


def test_best_portal_prefers_complete_matching_sources_and_never_crosses_version():
    source = service.MediaSource(url="https://dl.zarfilm.com/a.mp4", quality="720p", mirror="zarfilm.com", censorship="uncensored")
    better = [replace(source, url=f"https://dl.digimoviez.com/{q}.mp4", mirror="digimoviez.com", quality=q) for q in ("480p", "720p", "1080p")]
    name, sources, offset, count, matched = service.select_best_portal_group([source, *better], censorship_pref="uncensored")
    assert name == "دیجی‌موویز" and len(sources) == 3 and matched and count == 2
    assert service.select_best_portal_group([source, *better], censorship_pref="censored")[1] == []


@pytest.mark.parametrize("query, expected", [
    ("فیلم اکشن ۲۰۲۵ بدون سانسور", ("فیلم", "action", "e2025", "uncensored")),
    ("serial komedi 2024 ba sansor", ("سریال", "comedy", "e2024", "censored")),
    ("anime horror 2026 uncensored", ("انیمه", "horror", "e2026", "uncensored")),
    ("فیلم درام دهه ۱۹۹۰ با سانسور", ("فیلم", "drama", "d1990", "censored")),
])
def test_pro_search_parses_persian_english_finglish_and_combined_queries(query, expected):
    plan = service.parse_pro_search_query(query)
    assert (plan.kind, plan.genre, plan.year_spec, plan.censorship) == expected
    assert plan.is_pure_filter


@pytest.mark.asyncio
async def test_missing_requested_version_never_shows_other_delivery(isolated):
    await db.pref_set(500, "movie_version", "censored")
    title = service.TitleItem(slug="version_test", title_en="Title", title_fa="عنوان", sources=(
        service.MediaSource(url="https://dl.zarfilm.com/title.mp4", mirror="zarfilm.com", censorship="uncensored"),
    ))
    msg = message()
    await movies._render_episode_delivery_view(msg, 500, title, 0, 0)
    text = msg.edit_text.await_args.args[0]
    buttons = [b for row in msg.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert "🛡️ با سانسور" in text and "پیدا نشد" in text
    assert not any((b.callback_data or "").startswith(("mv:pv:", "mv:pf:")) for b in buttons)
    assert all(b.url is None for b in buttons)


@pytest.mark.asyncio
async def test_stale_trending_returns_immediately_and_requests_background_refresh(monkeypatch):
    title = service.TitleItem(slug="known", title_en="Known", title_fa="واقعی", kind="فیلم")
    monkeypatch.setitem(service._TRENDING_SWR_POOL, "items", [title])
    monkeypatch.setitem(service._TRENDING_SWR_POOL, "updated_at", -1000)
    calls = []
    monkeypatch.setattr(service, "_trigger_background_trending_refresh", lambda: calls.append(True))
    items, total = await asyncio.wait_for(service.fetch_trending_page(kind="فیلم", force_refresh=True, per_page=500), 0.1)
    assert title in items and len(items) == total and calls == [True]
    assert await service.fetch_trending_page(kind="فیلم", page=2, per_page=500) == ([], total)


@pytest.mark.asyncio
async def test_discovery_keeps_unknown_titles_but_delivery_stays_strict(monkeypatch):
    unknown = service.TitleItem(slug="discovery", title_en="Discovery", title_fa="کشف", kind="فیلم")
    known_opposite = replace(unknown, slug="opposite", sources=(service.MediaSource(
        url="https://dl.uptvs.com/movie.mp4", mirror="uptvs.com", censorship="censored"),))
    monkeypatch.setitem(service._TRENDING_SWR_POOL, "items", [unknown, known_opposite])
    monkeypatch.setitem(service._TRENDING_SWR_POOL, "updated_at", time.monotonic())
    items, total = await service.fetch_trending_page(kind="فیلم", censorship="uncensored", per_page=500)
    assert unknown in items and known_opposite not in items and total == len(items)
    assert service.filter_titles([unknown], censorship="uncensored") == []


@pytest.mark.asyncio
async def test_search_deadline_cancels_slow_providers_without_link_probes(monkeypatch):
    service.clear_http_cache()
    monkeypatch.setitem(service._TRENDING_SWR_POOL, "items", [])
    monkeypatch.setattr(service, "_SEARCH_MEMORY", {})
    finished = []
    async def slow(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            finished.append(True)
    for name in ("search_persian_mirrors", "fetch_imdb_suggestions", "fetch_tvmaze_search"):
        monkeypatch.setattr(service, name, slow)
    probe = AsyncMock(side_effect=AssertionError("search must not probe media"))
    monkeypatch.setattr(service, "probe_media_size", probe)
    assert await asyncio.wait_for(service.search_titles("Unique Latency Probe"), 1.95) == []
    assert len(finished) == 3
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_referrals_are_attributed_exactly_once(isolated):
    for uid in (100, 200, 300):
        await db.upsert_user(uid, None, None)
    results = await asyncio.gather(*(db.register_referral(100 if i % 2 else 200, 300) for i in range(12)))
    assert sum(results) == 1
    assert await db.count_referrals() == 1
    counts = [await db.get_referral_stats(uid) for uid in (100, 200)]
    assert sum(row["referral_count"] for row in counts) == 1


@pytest.mark.asyncio
async def test_official_channel_display_can_be_disabled_without_losing_config(isolated):
    from core import admin_panel, middlewares
    await db.set_official_channel("@chanteh_official", force_join=True)
    await db.setting_set("official_channel_prompt", "0")
    cfg = await db.get_official_channel()
    assert cfg["enabled"] is False and cfg["force_join"] is True
    assert cfg["channel"] == "@chanteh_official"
    buttons = admin_panel.channel_settings_kb(cfg)
    assert any(b.callback_data == "adm:chan:prompt" for row in buttons.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_trending_snapshot_restores_real_titles_across_restart(isolated, monkeypatch):
    title = service.TitleItem(slug="saved", title_fa="عنوان ذخیره‌شده", title_en="Saved", kind="سریال")
    await db.setting_set("movies_trending_snapshot", json.dumps({"saved_at": time.time(), "items": [title.to_cache_dict()]}))
    monkeypatch.setitem(service._TRENDING_SWR_POOL, "items", [])
    monkeypatch.setitem(service._TRENDING_SWR_POOL, "updated_at", 0)
    assert await runtime.restore_trending() == 1
    assert service._TRENDING_SWR_POOL["items"][0].slug == "saved"
    await db.setting_set("movies_trending_snapshot", json.dumps({"saved_at": time.time()-90000, "items": [title.to_cache_dict()]}))
    assert await runtime.restore_trending() == 0


@pytest.mark.asyncio
async def test_many_episode_sources_round_trip_without_truncated_json(isolated):
    title = service.TitleItem(slug="many", title_fa="قصه طولانی", title_en="Long Story", kind="سریال", seasons=(120,), sources=tuple(
        service.MediaSource(url=f"https://dl.uptvs.com/Long.Story.S01E{ep:03d}.mp4", mirror="uptvs.com", season=1, episode=ep)
        for ep in range(1, 121)
    ))
    await db.movie_cache_upsert(title.to_cache_dict())
    restored = service.TitleItem.from_cache_dict(await db.movie_cache_get(title.slug))
    assert len(restored.sources) == 120
    assert service.select_episode_sources(restored, 1, 120)


@pytest.mark.asyncio
async def test_online_backup_includes_uncheckpointed_wal(isolated):
    import zipfile
    path = isolated / "wal.db"
    with sqlite3.connect(path) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE probe(value TEXT)")
        writer.execute("INSERT INTO probe VALUES ('from-wal')")
        writer.commit()
        archive, _, _ = await db_backup.create_sqlite_backup_zip(path, isolated / "backup")
        with zipfile.ZipFile(archive) as zipped:
            zipped.extract("chanteh.db", isolated / "restore")
        with sqlite3.connect(isolated / "restore/chanteh.db") as restored:
            assert restored.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert restored.execute("SELECT value FROM probe").fetchone() == ("from-wal",)
        writer.execute("INSERT INTO probe VALUES ('still-writable')")


def test_backup_schedule_survives_restarts():
    assert db_backup.backup_delay_seconds("1000", now=1300) == 86100
    assert db_backup.backup_delay_seconds("1000", now=90000) == 0


@pytest.mark.asyncio
async def test_pipeline_stages_count_as_one_request_and_other_users_keep_a_worker():
    queue = QueueManager(2, max_per_user_per_minute=2)
    status = SimpleNamespace(edit_text=AsyncMock())
    async def stage(): return True
    for _ in range(8):
        await queue.run(stage, user_id=1, status_msg=status)
    assert len(queue._user_recent_ts[1]) == 1
    await queue.run(stage, user_id=1, status_msg=SimpleNamespace(edit_text=AsyncMock()))
    with pytest.raises(UserQueueFullError, match="per_user_rate"):
        await queue.run(stage, user_id=1)

    queue = QueueManager(2)
    gate, started, other_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def blocking():
        started.set()
        await gate.wait()
    async def other():
        other_started.set()
    first = asyncio.create_task(queue.run(blocking, user_id=10))
    await started.wait()
    duplicate = asyncio.create_task(queue.run(stage, user_id=10))
    independent = asyncio.create_task(queue.run(other, user_id=11))
    await asyncio.wait_for(other_started.wait(), 0.2)
    assert queue.active_jobs <= 2
    gate.set()
    await asyncio.gather(first, duplicate, independent)
    assert queue.active_jobs == queue.waiting_jobs == 0


@pytest.mark.asyncio
async def test_queue_live_positions_per_user_fairness_cancellation_and_caps():
    queue = QueueManager(1, max_per_user_pending=2, max_waiting=3)
    release, started = asyncio.Event(), asyncio.Event()
    order = []
    async def first():
        started.set()
        await release.wait()
    async def work(uid):
        order.append(uid)
        return uid
    active = asyncio.create_task(queue.run(first, user_id=1))
    await started.wait()
    notices2, notices3 = [], []
    async def notice2(pos): notices2.append(pos)
    async def notice3(pos): notices3.append(pos)
    second = asyncio.create_task(queue.run(work, 2, user_id=2, on_queued=notice2))
    third = asyncio.create_task(queue.run(work, 3, user_id=3, on_queued=notice3))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert queue.waiting_jobs == 2
    await queue._notice_task
    assert notices2 == [1] and notices3 == [2]
    second.cancel()
    with pytest.raises(asyncio.CancelledError): await second
    await queue._notice_task
    assert notices3 == [2, 1]
    release.set()
    await asyncio.gather(active, third)
    assert order == [3] and queue.active_jobs == queue.waiting_jobs == 0

    bounded = QueueManager(2, max_per_user_pending=1, max_per_user_per_minute=2)
    release.clear()
    started.clear()
    first_task = asyncio.create_task(bounded.run(first, user_id=9))
    await started.wait()
    with pytest.raises(UserQueueFullError):
        await bounded.run(work, 9, user_id=9)
    release.set()
    await first_task
    await bounded.run(work, 9, user_id=9)
    with pytest.raises(UserQueueFullError, match="per_user_rate"):
        await bounded.run(work, 9, user_id=9)


def test_errors_never_show_exception_details_or_secrets():
    text = format_error_reply("⚠️", "دریافت کامل نشد", RuntimeError("secret_token=abc FFmpeg traceback"))
    assert "secret" not in text and "FFmpeg" not in text and "بازگشت" in text

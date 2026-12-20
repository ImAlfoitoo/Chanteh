"""Session 1: smart auto-selected providers, conditional dub buttons, interactive rating self-ranking."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from database import db
from modules.movies import handler, providers, ranking, service
from utils.bot_ui import register_ctx_payload

MOVIE = service.TitleItem("tt_auto1", "Auto Movie", "فیلم آزمایشی", kind="فیلم")
ANIME = service.TitleItem("tt_anime1", "Some Anime", "انیمه آزمایشی", kind="انیمه", genres="انیمه")


def _src(url="https://cdn.example.org/file.mp4", **kw):
    return service.MediaSource(url, **kw)


def _buttons(rows):
    return [b for row in rows for b in row]


# ---------- slot rows: no site-name clutter ----------

def test_uncensored_rows_auto_button_no_site_names():
    available = {"zardfilm": [_src()], "zarrinfilm": [_src()]}
    rows = handler._slot_rows(MOVIE, "uncensored", available, 0, 0)
    btns = _buttons(rows)
    texts = {b.text for b in btns}
    assert texts == {"📥 دریافت از بهترین منبع"}
    assert btns[0].callback_data == "mv:auto:tt_auto1:0:0:u"
    assert all(b.style is None and len(b.callback_data.encode()) <= 64 for b in btns)


def test_censored_dub_buttons_conditional_on_availability():
    dubbed = {"soren": [_src()], "tehran_dubshow": [_src()], "filmnet": [_src()]}
    texts = {b.text for b in _buttons(handler._slot_rows(MOVIE, "censored", dubbed, 0, 0))}
    assert texts == {"📥 دریافت از بهترین منبع", "🎙 دیدن با دوبله سورن", "🎙 دیدن با دوبله تهران دابشو"}

    no_dub = {"filmnet": [_src()], "filimo": [_src()]}
    btns = _buttons(handler._slot_rows(MOVIE, "censored", no_dub, 0, 0))
    assert {b.text for b in btns} == {"📥 دریافت از بهترین منبع"}
    assert btns[0].callback_data == "mv:auto:tt_auto1:0:0:c"
    assert all("فیلیمو" not in b.text and "فیلم‌نت" not in b.text for b in btns)


def test_dub_buttons_follow_user_rating_order():
    dubbed = {"soren": [_src()], "tehran_dubshow": [_src()]}
    rows = handler._slot_rows(MOVIE, "censored", dubbed, 0, 0, scores={"tehran_dubshow": (9, 0)})
    assert [b.text for b in _buttons(rows) if b.text.startswith("🎙")] == [
        "🎙 دیدن با دوبله تهران دابشو", "🎙 دیدن با دوبله سورن",
    ]


# ---------- provider key normalization ----------

@pytest.mark.parametrize("source,key", [
    (_src(mirror="filmnet"), "filmnet"),
    (_src(mirror="https://www.filmnet.ir/x"), "filmnet"),
    (_src(mirror="filimo"), "filimo"),
    (_src(mirror="zarinfilm.com"), "zarrinfilm"),
    (_src(mirror="zardfilm.in"), "zardfilm"),
    (_src(mirror="", label="دوبله سورن"), "soren"),
    (_src(mirror="tehran_dubshow"), "tehran_dubshow"),
])
def test_provider_key_for_source(source, key):
    assert service.provider_key_for_source(source) == key


# ---------- ranking + race ----------

def test_rank_keys_rating_beats_latency_beats_base():
    keys = ["zardfilm", "zarrinfilm"]
    assert ranking.rank_provider_keys(keys, item=MOVIE) == ["zardfilm", "zarrinfilm"]
    assert ranking.rank_provider_keys(keys, item=MOVIE, latencies={"zarrinfilm": 0.01, "zardfilm": 5.0})[0] == "zarrinfilm"
    stats = {"zardfilm": (7, 1)}
    assert ranking.rank_provider_keys(keys, stats=stats, item=MOVIE, latencies={"zarrinfilm": 0.01, "zardfilm": 5.0})[0] == "zardfilm"


def test_anime_base_prioritises_aniplus():
    assert ranking.candidate_keys(ANIME, service.CENSORSHIP_UNCENSORED)[0] == "aniplus"
    assert "aniplus" not in ranking.candidate_keys(MOVIE, service.CENSORSHIP_UNCENSORED)


async def test_race_fastest_wins_then_rating_wins_then_exclude():
    async def fake(key, item, season, episode):
        if key not in ('zardfilm', 'zarrinfilm'):
            return []
        await asyncio.sleep(0.06 if key == "zardfilm" else 0.01)
        return [_src()]

    choice = await ranking.race_auto_provider(MOVIE, 0, 0, "uncensored", lookup_fn=fake)
    assert choice.key == "zarrinfilm"  # fastest, equal ratings

    choice = await ranking.race_auto_provider(MOVIE, 0, 0, "uncensored", stats={"zardfilm": (5, 0)}, lookup_fn=fake)
    assert choice.key == "zardfilm"  # higher-rated beats faster

    choice = await ranking.race_auto_provider(MOVIE, 0, 0, "uncensored", stats={"zardfilm": (5, 0)}, exclude=("zardfilm",), lookup_fn=fake)
    assert choice.key == "zarrinfilm"  # تغییر منبع: next-ranked provider


async def test_race_censored_falls_back_between_filmnet_and_filimo():
    async def fake(key, item, season, episode):
        if key == "filmnet":
            return []
        if key == "sheida":
            # Slower responder: with sheida in the censored race, two instant
            # responders would be decided by sub-millisecond timing jitter
            # instead of the filmnet -> filimo base-priority fallback.
            await asyncio.sleep(0.05)
        return [_src()]

    choice = await ranking.race_auto_provider(MOVIE, 0, 0, "censored", lookup_fn=fake)
    assert choice.key == "filimo"


# ---------- SQLite self-ranking ----------

async def test_provider_votes_toggle_and_aggregate(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "providers.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()

    assert await db.provider_vote_toggle(11, "filmnet", MOVIE.slug, 1) == (1, 0, 1)
    assert await db.provider_vote_toggle(12, "filmnet", MOVIE.slug, 1) == (2, 0, 1)
    assert await db.provider_vote_toggle(11, "filmnet", MOVIE.slug, -1) == (1, 1, -1)
    assert await db.provider_vote_toggle(11, "filmnet", MOVIE.slug, -1) == (1, 0, 0)  # toggle off
    assert await db.provider_rating_stats() == {"filmnet": (1, 0)}
    assert ranking.net_scores(await db.provider_rating_stats()) == {"filmnet": 1}


def test_select_best_portal_group_self_ranks_and_excludes():
    zarin = _src("https://cdn1.example.org/a.mp4", quality="720p", mirror="zarinfilm.com", censorship="uncensored")
    zard = _src("https://cdn2.example.org/b.mp4", quality="720p", mirror="zardfilm.in", censorship="uncensored")
    name, _rows, _off, total, _m = service.select_best_portal_group([zarin, zard], censorship_pref="uncensored")
    assert total == 2 and name == "زرین‌فیلم"

    name, _rows, _off, _t, _m = service.select_best_portal_group(
        [zarin, zard], censorship_pref="uncensored", provider_scores={"zardfilm": 4},
    )
    assert name == "زردفیلم"

    name, _rows, _off, total, _m = service.select_best_portal_group(
        [zarin, zard], censorship_pref="uncensored", exclude_portal="زرین‌فیلم",
    )
    assert name == "زردفیلم" and total == 1


# ---------- feedback keyboard + callbacks ----------

def test_feedback_kb_shape_and_size():
    kb = handler._feedback_kb("tok12345", user_vote=1)
    btns = _buttons(kb.inline_keyboard)
    assert [b.text for b in btns] == ["👍 عالی بود ✓", "👎 ضعیف بود", "🔄 تغییر منبع"]
    assert btns[0].callback_data.startswith("mv:rt:") and btns[0].callback_data.endswith(":p")
    assert btns[1].callback_data.endswith(":n")
    assert btns[2].callback_data.startswith("mv:alt:")
    assert all(len(b.callback_data.encode()) <= 64 and b.style is None for b in btns)


async def test_rate_callback_toggles_sqlite_vote(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "rate.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    token = register_ctx_payload(21, {"slug": MOVIE.slug, "season": 0, "episode": 0, "provider": "filimo", "c_code": "c"})
    msg = SimpleNamespace(edit_reply_markup=AsyncMock())
    call = SimpleNamespace(
        data=f"mv:rt:{token}:p", from_user=SimpleNamespace(id=21),
        answer=AsyncMock(), message=msg,
    )
    await handler.cb_provider_rate(call)
    assert await db.provider_rating_stats() == {"filimo": (1, 0)}
    marked = msg.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text
    assert marked == "👍 عالی بود ✓"

    await handler.cb_provider_rate(call)  # same tap toggles off
    assert await db.provider_rating_stats() == {"filimo": (0, 0)} or await db.provider_rating_stats() == {}


async def test_auto_provider_fallback_renders_delivery_view(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "auto.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    monkeypatch.setattr(handler, "_load_title", AsyncMock(return_value=MOVIE))
    monkeypatch.setattr(ranking, "race_auto_provider", AsyncMock(return_value=None))
    render = AsyncMock()
    monkeypatch.setattr(handler, "_render_episode_delivery_view", render)
    call = SimpleNamespace(
        data="mv:auto:tt_auto1:0:0:u", from_user=SimpleNamespace(id=5),
        answer=AsyncMock(), message=MagicMock(),
    )
    await handler.cb_auto_provider(call)
    render.assert_awaited_once()
    assert render.await_args.kwargs["censorship_mode"] == "uncensored"


async def test_change_provider_excludes_current_portal(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "alt.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    monkeypatch.setattr(handler, "_load_title", AsyncMock(return_value=MOVIE))
    monkeypatch.setattr(ranking, "race_auto_provider", AsyncMock(return_value=None))
    render = AsyncMock()
    monkeypatch.setattr(handler, "_render_episode_delivery_view", render)
    token = register_ctx_payload(31, {
        "slug": MOVIE.slug, "season": 0, "episode": 0, "provider": "zarrinfilm",
        "c_code": "u", "portal_name": "زرین‌فیلم",
    })
    call = SimpleNamespace(
        data=f"mv:alt:{token}", from_user=SimpleNamespace(id=31),
        answer=AsyncMock(), message=MagicMock(),
    )
    await handler.cb_change_provider(call)
    assert ranking.race_auto_provider.await_args.kwargs["exclude"] == ("zarrinfilm",)
    assert render.await_args.kwargs["exclude_portal"] == "زرین‌فیلم"
    assert render.await_args.kwargs["censorship_mode"] == "uncensored"

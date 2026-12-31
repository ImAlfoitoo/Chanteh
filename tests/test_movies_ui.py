"""Comprehensive tests for Chanteh's Official Trailers Hub (metadata, discovery, UI, trailers, tracking)."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import keyboards
from core.config import SRC_DIR
from database import db
from modules.movies import handler as mv_h, runtime as mv_rt, service as mv_s, trailers as mv_tr


class SimState:
    def __init__(self, initial=None):
        self._state = initial.state if hasattr(initial, "state") else initial
        self.data: dict = {}

    async def get_state(self):
        return self._state

    async def set_state(self, st):
        self._state = st.state if hasattr(st, "state") else st

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kw):
        self.data.update(kw)

    async def clear(self):
        self._state = None
        self.data.clear()


def sim_msg(text: str = "", uid: int = 42):
    status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=uid, username="tester", full_name="Test User"),
        chat=SimpleNamespace(id=uid, type="private"),
        photo=None,
        bot=SimpleNamespace(send_message=AsyncMock()),
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID_1"))),
        edit_text=AsyncMock(),
        edit_caption=AsyncMock(),
    )


@pytest.fixture
async def isolated_db(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "movies_hub.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    return tmp_path


def test_movies_service_ui_agnostic():
    svc_path = SRC_DIR / "modules" / "movies" / "service.py"
    tree = ast.parse(svc_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("aiogram")
                assert "database" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("aiogram")
            assert "database" not in mod and "bot_ui" not in mod and "keyboards" not in mod


async def test_movies_entry_menu_and_dispatcher_mount(isolated_db):
    import main

    dp = main.build_dispatcher()
    assert any(r.name == "movies" for r in dp.sub_routers)
    msg = sim_msg(keyboards.BTN_MOVIES)
    state = SimState()
    await mv_h.open_tool(msg, state)
    assert await state.get_state() == mv_h.MoviesSG.menu.state
    card = msg.answer.await_args_list[-1].args[0]
    kb = msg.answer.await_args_list[-1].kwargs["reply_markup"]
    assert "تریلرهای رسمی" in card and "<blockquote>" in card
    assert all(b.style is None and len(b.callback_data.encode()) <= 64 for row in kb.inline_keyboard for b in row)


async def test_search_history_scoped_and_one_tap(isolated_db, monkeypatch):
    monkeypatch.setattr(mv_s, "search_titles", AsyncMock(return_value=[]))
    msg = sim_msg("Interstellar", uid=10)
    state = SimState(mv_h.MoviesSG.search)
    await mv_h.receive_search_query(msg, state)
    rows = await db.movie_search_list(10)
    assert rows and rows[0]["query"] == "Interstellar"
    assert await db.movie_search_list(20) == []

    call = SimpleNamespace(data=f"mv:rh:{rows[0]['id']}", from_user=msg.from_user, message=msg, answer=AsyncMock())
    await mv_h.cb_recent_search(call, state)
    assert mv_s.search_titles.await_count >= 2


def test_hierarchical_watched_checkmarks_series_and_movie():
    wset: set[tuple[int, int]] = {(1, 1), (1, 2), (2, 1)}
    seasons = (2, 2)
    assert mv_s.season_progress(wset, seasons, 1) == (2, 2)
    assert mv_s.is_season_complete(wset, seasons, 1) is True
    assert mv_s.is_season_complete(wset, seasons, 2) is False
    assert mv_s.is_title_complete(wset, seasons) is False
    assert mv_s.next_unwatched_episode(wset, seasons) == (2, 2)
    wset.add((2, 2))
    assert mv_s.is_title_complete(wset, seasons) is True
    assert mv_s.next_unwatched_episode(wset, seasons) is None
    assert mv_s.is_title_complete({(0, 0)}, ()) is True


def test_real_metadata_parsers_tvmaze_imdb_cinemeta_anilist_wiki():
    tvm = mv_s.parse_tvmaze_search([{
        "show": {
            "id": 169, "name": "Breaking Bad", "externals": {"imdb": "tt0903747"},
            "genres": ["Drama", "Crime"], "premiered": "2008-01-20", "ended": "2013-09-29",
            "rating": {"average": 9.2}, "runtime": 49, "status": "Ended",
            "image": {"original": "https://static.tvmaze.com/bb.jpg"},
        }
    }])
    assert tvm and tvm[0].imdb_id == "tt0903747" and tvm[0].runtime_minutes == 49 and tvm[0].status == "finished"

    imdb = mv_s.parse_imdb_suggestions({"d": [{"id": "tt1375666", "l": "Inception", "y": 2010, "qid": "movie", "i": {"imageUrl": "https://m.media-amazon.com/x._V1_.jpg"}}]})
    assert imdb and imdb[0].poster_url.endswith("._V1_UX800_.jpg")

    cm = mv_s.parse_cinemeta_meta({"meta": {"imdbRating": "8.8", "trailers": [{"source": "YoHD9XEInc0"}], "videos": [{"season": 1, "episode": 1}, {"season": 1, "episode": 2}]}})
    assert cm["trailer_yt_id"] == "YoHD9XEInc0" and cm["seasons"] == (2,)

    al = mv_s.parse_anilist_anime({"data": {"Page": {"media": [{"id": 154587, "idMal": 52991, "title": {"english": "Frieren"}, "startDate": {"year": 2023}, "format": "TV", "episodes": 28, "averageScore": 91, "trailer": {"id": "Iwr1aLEDpe4", "site": "youtube"}}]}}})
    assert al and al[0].slug == "mal_52991" and al[0].trailer_yt_id == "Iwr1aLEDpe4"

    fa_title, fa_plot, en_title = mv_s.parse_wikipedia_fa_response({
        "query": {"pages": {"1": {"title": "میان‌ستاره‌ای (فیلم)", "extract": "یک فیلم علمی تخیلی است.", "langlinks": [{"lang": "en", "*": "Interstellar"}]}}}
    }, expected_en="Interstellar")
    assert fa_title == "میان‌ستاره‌ای" and en_title == "Interstellar" and "علمی" in fa_plot


async def test_sqlite_votes_follows_requests_and_now_watching_roundtrip(isolated_db):
    item = mv_s.TitleItem("tt_1375666", "Inception", "تلقین", year="2010", kind="فیلم", imdb_id="tt1375666")
    await db.movie_cache_upsert(item.to_cache_dict())
    assert await db.movie_vote_toggle(1, item.slug, 1) == (1, 0, 1)
    assert await db.movie_follow_toggle(1, item.slug, title_fa="تلقین", title_en="Inception", kind="فیلم") is True
    req_id = await db.movie_add_request(1, "Dune Messiah")
    assert req_id > 0

    call = SimpleNamespace(data=f"mv:now:{item.slug}", from_user=SimpleNamespace(id=1), message=sim_msg(uid=1), answer=AsyncMock())
    await mv_h.cb_toggle_now_watching(call)
    rows = await db.movie_watching_list(1)
    assert len(rows) == 1 and rows[0]["item_key"] == item.slug
    call_rm = SimpleNamespace(data=f"mv:nwrm:{rows[0]['id']}", from_user=SimpleNamespace(id=1), message=sim_msg(uid=1), answer=AsyncMock())
    await mv_h.cb_now_watching_remove(call_rm)
    assert await db.movie_watching_list(1) == []


def test_trailer_matching_rejects_sequels_reactions_and_wrong_seasons():
    show = mv_s.TitleItem("tvm_1", "Dune", "تلماسه", kind="سریال", year="2021", seasons=(6, 6))
    assert mv_tr.matches_trailer(show, "Dune Official Trailer") is True
    assert mv_tr.matches_trailer(show, "Dune Season 2 Official Trailer", season=2) is True
    assert mv_tr.matches_trailer(show, "Dune Season 1 Official Trailer", season=2) is False
    assert mv_tr.matches_trailer(show, "Dune Official Trailer Reaction") is False
    assert mv_tr.matches_trailer(show, "Dune: Part Two Official Trailer") is False


async def test_kitsu_rejects_other_installments(monkeypatch):
    item = mv_s.TitleItem("mal_1", "Attack on Titan", "حمله به تایتان", kind="انیمه", year="2013", genres="انیمه")
    monkeypatch.setattr(mv_s, "_fetch_json", AsyncMock(return_value={"data": [{"attributes": {"titles": {"en": "Attack on Titan Season 2"}, "startDate": "2017-04-01", "youtubeVideoId": "abcDEF12345"}}]}))
    assert await mv_tr._anime(item, 0, "Kitsu") == []


async def test_jikan_conflicting_mal_identity_cannot_supply_trailers(monkeypatch):
    item = mv_s.TitleItem("mal_100", "Example", "نمونه", kind="انیمه", year="2020", genres="انیمه")
    monkeypatch.setattr(mv_s, "_fetch_json", AsyncMock(return_value={"data": {"mal_id": 999, "title": "Other", "trailer": {"youtube_id": "abcDEF12345"}}}))
    assert await mv_tr._jikan(item, 0) == []


async def test_official_youtube_search_keeps_exact_anime_and_rejects_unverified(monkeypatch):
    item = mv_s.TitleItem("mal_1", "Frieren", "فریرن", kind="انیمه", year="2023", genres="انیمه")
    payload = {
        "entries": [
            {"id": "11111111111", "title": "Frieren Official Trailer", "channel": "RandomFan", "channel_is_verified": False, "duration": 90},
            {"id": "22222222222", "title": "Frieren Official Trailer", "channel": "Crunchyroll", "channel_is_verified": True, "duration": 95},
        ]
    }
    monkeypatch.setattr(mv_tr, "run_cmd", AsyncMock(return_value=(0, __import__("json").dumps(payload), "")))
    cands = await mv_tr._youtube_query(item, 0, "ytsearch5:Frieren official trailer")
    assert [c.url for c in cands] == ["https://www.youtube.com/watch?v=22222222222"]


async def test_trailer_button_sends_video_without_changing_watched_history(isolated_db, monkeypatch, tmp_path: Path):
    item = mv_s.TitleItem("tt_1375666", "Inception", "تلقین", kind="فیلم", year="2010", imdb_id="tt1375666")
    await db.movie_cache_upsert(item.to_cache_dict())
    mp4 = tmp_path / "trailer.mp4"
    mp4.write_bytes(b"fake-mp4-bytes")

    async def fake_fetch(*_a, **_kw):
        return mv_tr.TrailerFile(mp4, "Apple iTunes Official", 720, 90.0)

    send = AsyncMock(return_value=("FILE_ID_TR", "video"))
    monkeypatch.setattr(mv_tr, "fetch_trailer", fake_fetch)
    monkeypatch.setattr(mv_h, "send_path", send)
    call = SimpleNamespace(data=f"mv:tr:{item.slug}:0", from_user=SimpleNamespace(id=55), message=sim_msg(uid=55), answer=AsyncMock())
    await mv_h.cb_trailer(call)
    send.assert_awaited_once()
    assert "تلقین" in send.await_args.kwargs["caption"]
    assert "تریلر رسمی" in send.await_args.kwargs["caption"]
    assert await db.movie_watched_set(55, item.slug) == set()


async def test_startup_warmup_yields_before_network_and_cancels_cleanly(isolated_db, monkeypatch):
    called = False

    async def fake_warm(**_kw):
        nonlocal called
        called = True
        return 0

    monkeypatch.setattr(mv_s, "warm_trending_once", fake_warm)
    task = asyncio.create_task(mv_rt.trending_warmer_loop(interval_s=300.0, startup_delay_s=5.0))
    await asyncio.sleep(0.05)
    assert called is False
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

"""Comprehensive tests for «🎬 فیلم و سریال» (Gold-Standard Engine, SQLite WAL persistence, parsers, delivery & UI invariants)."""
from __future__ import annotations

import ast
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main
from core import keyboards
from database import db
from modules.movies import handler as mv_h, service as mv_s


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


def _sim_msg(text: str | None = None, uid: int = 9101, *, is_photo: bool = False):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(
        text=text,
        caption=None,
        photo=[SimpleNamespace(file_id="photo_1")] if is_photo else None,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock()),
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=status),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="vid_1"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="doc_1"))),
        edit_text=AsyncMock(),
        edit_caption=AsyncMock(),
    )


def _sim_call(data: str, uid: int = 9101, msg=None):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        message=msg or _sim_msg(uid=uid),
        answer=AsyncMock(),
    )


def _assert_strict_reply_colors(rm) -> None:
    assert rm is not None and getattr(rm, "keyboard", None)
    assert rm.input_field_placeholder and 1 <= len(rm.input_field_placeholder) <= 64
    for row in rm.keyboard:
        for btn in row:
            if btn.text == keyboards.BTN_PREV:
                assert btn.style == "primary"
            elif btn.text == keyboards.BTN_BACK:
                assert btn.style == "danger"
            else:
                assert btn.style is None, f"Unexpected reply style on {btn.text!r}: {btn.style}"


def _assert_neutral_inline(rm) -> None:
    assert rm is not None and getattr(rm, "inline_keyboard", None)
    for row in rm.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected inline style on {btn.text!r}: {btn.style}"
            if btn.callback_data:
                assert len(btn.callback_data.encode("utf-8")) <= 64


@pytest.fixture
async def isolated_db(tmp_path):
    orig_path = db._path
    orig_force = db._force_local
    db.set_path(tmp_path / "test_movies.db")
    await db.init_db()
    try:
        yield tmp_path
    finally:
        db._path = orig_path
        db._force_local = orig_force


# ---------- 1. Entry Menu & Strict UI/Architecture Invariants ----------


@pytest.mark.asyncio
async def test_movies_entry_menu_and_dispatcher_mount(isolated_db):
    dp = main.build_dispatcher()
    assert "movies" in {r.name for r in dp.sub_routers}
    assert keyboards.BTN_MOVIES not in keyboards.COMING_SOON_MAIN_BTNS

    st = SimState()
    m = _sim_msg(mv_h.LABEL, uid=9100)
    await mv_h.open_tool(m, st)
    assert await st.get_state() == mv_h.MoviesSG.menu.state

    txt = m.answer.await_args.args[0]
    assert "<blockquote>" in txt and txt.count("<blockquote>") == txt.count("</blockquote>")
    rm = m.answer.await_args_list[0].kwargs["reply_markup"]
    _assert_strict_reply_colors(rm)
    flat = [btn.text for row in rm.keyboard for btn in row]
    assert flat == [keyboards.BTN_PREV, keyboards.BTN_BACK]
    inline = m.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(inline)
    assert [b.text for row in inline.inline_keyboard for b in row] == [
        "محبوب‌ها و ترندها", "جستجوی نام", "فیلم‌های ترند", "سریال‌های ترند", "انیمه‌های ترند",
        "جستجوی پیشرفته و فیلترها", "در حال تماشا", "دیده‌شده‌ها و دنبال‌شده‌ها", "افزودن به آرشیو",
    ]
    assert "سانسور" not in txt and "آخرین جستجوها" not in txt
    library = _sim_call("mv:library")
    await mv_h.cb_library(library)
    kb = library.message.edit_text.await_args.kwargs["reply_markup"]
    assert {b.callback_data for row in kb.inline_keyboard for b in row} == {"mv:wh", "mv:fl", "mv:home"}


@pytest.mark.asyncio
async def test_search_new_message_history_scoped_and_one_tap(isolated_db, monkeypatch):
    await db.movie_search_save(9101, "Arrival")
    await db.movie_search_save(9102, "Other")
    st = SimState()
    call = _sim_call("mv:search", msg=_sim_msg(uid=999))
    await mv_h.cb_search_start(call, st)
    call.message.edit_text.assert_not_awaited()
    assert "آخرین جستجوها" in call.message.answer.await_args.args[0]
    kb = call.message.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(kb)
    assert "Arrival" in kb.inline_keyboard[0][0].text
    assert all("Other" not in b.text for row in kb.inline_keyboard for b in row)
    replay = kb.inline_keyboard[0][0].callback_data
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(mv_s, "search_titles", search)
    await mv_h.cb_recent_search(_sim_call(replay, uid=9102), st)
    search.assert_not_awaited()
    await mv_h.cb_recent_search(_sim_call(replay), st)
    assert search.await_args.args == ("Arrival",)
    await mv_h.cb_clear_search_history(_sim_call("mv:rh:clear"), st)
    assert not await db.movie_search_list(9101) and await db.movie_search_list(9102)


@pytest.mark.asyncio
async def test_advanced_filters_with_and_without_title(isolated_db, monkeypatch):
    st = SimState()
    seed = mv_s.TitleItem(slug="match", title_en="Blue", title_fa="آبی", kind="انیمه",
                          genres="اکشن", year="2025", imdb_rating="۸٫۱/۱۰", seasons=(12,))
    pool = [seed, replace(seed, slug="low", imdb_rating="7.9/10"), replace(seed, slug="unknown", imdb_rating=""),
            replace(seed, slug="long", seasons=(13,)), replace(seed, slug="old", year="2020"),
            replace(seed, slug="other", genres="درام"), replace(seed, slug="film", kind="فیلم")]
    monkeypatch.setattr(mv_s, "_TRENDING_SWR_POOL", {"items": pool, "updated_at": mv_s.time.monotonic()})
    search = AsyncMock(return_value=pool)
    monkeypatch.setattr(mv_s, "search_titles", search)
    for action in ("type:a", "g:action", "y:e2025", "r:8", "a:short"):
        await mv_h.cb_filter(_sim_call("mv:flt:" + action), st)
    for named in (False, True):
        if named:
            await mv_h.cb_filter(_sim_call("mv:flt:title"), st)
            assert await st.get_state() == mv_h.MoviesSG.filter_title.state
            msg = _sim_msg("Blue & <Red>")
            await mv_h.receive_filter_title(msg, st)
            assert "&lt;\u2066Red\u2069&gt;" in msg.answer.await_args.args[0]
        call = _sim_call("mv:flt:apply")
        await mv_h.cb_filter(call, st)
        kb = call.message.edit_text.await_args.kwargs["reply_markup"]
        assert [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data.startswith("mv:t:")] == ["mv:t:match"]
        assert search.await_count == int(named)
    assert search.await_args.args == ("Blue & <Red>",)
    await mv_h.cb_filter(_sim_call("mv:flt:untitle"), st)
    await mv_h.cb_filter(_sim_call("mv:flt:type:s"), st)
    filters = st.data["movie_filters"]
    assert "anime_attr" not in filters and "title" not in filters and filters["min_rating"] == 8


def test_movies_service_ui_agnostic_and_zero_hardcoded_catalog():
    svc_src = Path(mv_s.__file__).read_text(encoding="utf-8")
    tree = ast.parse(svc_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("aiogram", "database"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(("aiogram", "database", "utils.bot_ui", "core.keyboards"))

    # Zero hardcoded catalog or volatile in-memory user stores
    assert not hasattr(mv_s, "CATALOG")
    assert not hasattr(mv_s, "_DYNAMIC_TITLES")
    assert not hasattr(mv_s, "_FOLLOW_STORE")
    assert not hasattr(mv_s, "_WATCH_STORE")
    assert not hasattr(mv_s, "_REQUEST_STORE")


# ---------- 2. Pure Hierarchical Watched Progress Helpers ----------


def test_hierarchical_watched_checkmarks_series_and_movie():
    # Standalone movie (seasons == ())
    assert not mv_s.is_title_complete(set(), ())
    assert mv_s.is_title_complete({(0, 0)}, ())
    assert not mv_s.is_title_complete({(1, 1)}, ())

    # Multi-season series: S1 has 2 eps, S2 has 3 eps
    seasons = (2, 3)
    w: set[tuple[int, int]] = set()
    assert mv_s.season_progress(w, seasons, 1) == (0, 2)
    assert not mv_s.is_season_complete(w, seasons, 1)
    assert not mv_s.is_title_complete(w, seasons)

    # Watch S1E1 -> partial S1, not complete
    w.add((1, 1))
    assert mv_s.is_episode_watched(w, 1, 1)
    assert not mv_s.is_episode_watched(w, 1, 2)
    assert mv_s.season_progress(w, seasons, 1) == (1, 2)
    assert not mv_s.is_season_complete(w, seasons, 1)
    assert not mv_s.is_title_complete(w, seasons)

    # Watch S1E2 -> S1 complete, S2 incomplete -> title STILL incomplete!
    w.add((1, 2))
    assert mv_s.is_season_complete(w, seasons, 1)
    assert not mv_s.is_season_complete(w, seasons, 2)
    assert not mv_s.is_title_complete(w, seasons)

    # Watch S2E1, S2E2 -> S2 still 2/3 -> title incomplete
    w.update({(2, 1), (2, 2)})
    assert mv_s.season_progress(w, seasons, 2) == (2, 3)
    assert not mv_s.is_season_complete(w, seasons, 2)
    assert not mv_s.is_title_complete(w, seasons)

    # Watch S2E3 -> EVERY season complete -> title complete!
    w.add((2, 3))
    assert mv_s.is_season_complete(w, seasons, 2)
    assert mv_s.is_title_complete(w, seasons)

    # Unmark one episode -> season & title revert to incomplete
    w.remove((1, 2))
    assert not mv_s.is_season_complete(w, seasons, 1)
    assert not mv_s.is_title_complete(w, seasons)


# ---------- 3. Pure Parsers (TVMaze, IMDb Suggestion, Wikipedia FA, Persian Movie HTML) ----------


def test_real_metadata_parsers_tvmaze_imdb_wiki():
    tvm_search = [
        {
            "show": {
                "id": 169,
                "name": "Breaking Bad",
                "type": "Scripted",
                "language": "English",
                "genres": ["Drama", "Crime", "Thriller"],
                "premiered": "2008-01-20",
                "ended": "2013-09-29",
                "rating": {"average": 9.2},
                "externals": {"imdb": "tt0903747"},
                "image": {"original": "https://static.tvmaze.com/uploads/images/original_untouched/0/2400.jpg"},
                "summary": "<p>A chemistry teacher turns to making <b>meth</b>.</p>",
            }
        }
    ]
    items = mv_s.parse_tvmaze_search(tvm_search)
    assert len(items) == 1
    bb = items[0]
    assert bb.slug == "tt_0903747"
    assert bb.imdb_id == "tt0903747"
    assert bb.kind == "سریال"
    assert bb.year == "2008–2013"
    assert bb.imdb_rating == "9.2/10"
    assert "درام" in bb.genres and "جنایی" in bb.genres
    assert "<b>" not in bb.plot_en

    tvm_eps = {
        "_embedded": {
            "episodes": [
                {"season": 1, "number": 1},
                {"season": 1, "number": 2},
                {"season": 2, "number": 1},
                {"season": 2, "number": 2},
                {"season": 2, "number": 3},
                {"season": 0, "number": 1},  # special ignored
            ]
        }
    }
    assert mv_s.parse_tvmaze_show_episodes(tvm_eps) == (2, 3)

    imdb_payload = {
        "d": [
            {"id": "nm0000123", "l": "Some Actor", "q": "actor"},
            {
                "id": "tt0816692",
                "l": "Interstellar",
                "qid": "movie",
                "y": 2014,
                "s": "Matthew McConaughey, Anne Hathaway",
                "i": {"imageUrl": "https://m.media-amazon.com/images/M/abc._V1_.jpg"},
            },
            {
                "id": "tt9999999",
                "l": "Interstellar Game",
                "qid": "videoGame",
                "y": 2015,
            },
        ]
    }
    imdb_items = mv_s.parse_imdb_suggestions(imdb_payload)
    assert len(imdb_items) == 1
    assert imdb_items[0].slug == "tt_0816692"
    assert imdb_items[0].kind == "فیلم"
    assert imdb_items[0].poster_url.endswith("._V1_UX800_.jpg")

    wiki_payload = {
        "query": {
            "pages": {
                "1": {
                    "index": 1,
                    "title": "میان‌ستاره‌ای (فیلم)",
                    "extract": "میان‌ستاره‌ای یک فیلم سینمایی علمی‌تخیلی به کارگردانی کریستوفر نولان است.",
                    "langlinks": [{"lang": "en", "*": "Interstellar (film)"}],
                }
            }
        }
    }
    fa_title, fa_plot, en_title = mv_s.parse_wikipedia_fa_response(wiki_payload)
    assert fa_title == "میان‌ستاره‌ای"
    assert "کریستوفر نولان" in fa_plot
    assert en_title == "Interstellar"


def test_persian_movie_page_html_parser_prioritizes_dub_over_sub():
    sample_html = """
    <html lang="fa">
    <head>
      <meta property="og:image" content="https://cdn.uptvs.com/posters/bb.jpg" />
    </head>
    <body>
      <h1>دانلود سریال Breaking Bad با دوبله فارسی و زیرنویس چسبیده</h1>
      <div class="meta">امتیاز IMDb: 9.5/10 — <a href="https://www.imdb.com/title/tt0903747/">IMDb</a> (2008)</div>
      <p>خلاصه داستان: والتر وایت معلم شیمی دبیرستان پس از آگاهی از بیماری سخت وارد دنیای تولید مواد می‌شود.</p>

      <h3>فصل ۱ — زیرنویس فارسی چسبیده</h3>
      <ul>
        <li><a href="https://dl.uptvs.com/series/BB.S01E01.720p.SoftSub.mkv">دانلود قسمت ۱ کیفیت 720p (420 MB)</a></li>
        <li><a href="https://dl.uptvs.com/series/BB.S01E01.1080p.SoftSub.mkv">دانلود قسمت ۱ کیفیت 1080p (850 MB)</a></li>
      </ul>

      <h3>فصل 1 — دوبله فارسی</h3>
      <ul>
        <li><a href="https://dl.uptvs.com/series/BB.S01E01.720p.FarsiDub.mp4">دانلود قسمت 1 دوبله فارسی 720p (450 MB)</a></li>
        <li><a href="https://dl.uptvs.com/series/BB.S01E01.480p.FarsiDub.mp4">دانلود قسمت 1 دوبله فارسی 480p (240 MB)</a></li>
        <li><a href="https://dl.uptvs.com/series/BB.S01E01.Trailer.mp4">تریلر فصل اول</a></li>
      </ul>
    </body>
    </html>
    """
    parsed = mv_s.parse_persian_movie_page_html(sample_html, "https://www.uptvs.com/contents/breaking-bad.html")
    assert parsed["imdb_id"] == "tt0903747"
    assert parsed["imdb_rating"] == "9.5/10"
    assert parsed["poster_url"] == "https://cdn.uptvs.com/posters/bb.jpg"
    assert "والتر وایت" in parsed["plot_fa"]
    assert parsed["audio_tag"] == mv_s.AUDIO_DUB

    sources = parsed["sources"]
    # Trailer must be excluded; 4 episode links remain
    assert len(sources) == 4
    assert all("Trailer" not in s.url for s in sources)
    # Dubbed releases MUST rank strictly ahead of subtitled releases!
    assert sources[0].audio_tag == mv_s.AUDIO_DUB
    assert sources[1].audio_tag == mv_s.AUDIO_DUB
    assert sources[2].audio_tag == mv_s.AUDIO_SUB
    assert sources[3].audio_tag == mv_s.AUDIO_SUB
    assert all(s.season == 1 and s.episode == 1 for s in sources)
    assert sources[0].size_label == "450 MB" and sources[0].size_bytes > 400 * 1024 * 1024


def test_persian_search_results_html_parser():
    search_html = """
    <html><body>
      <article class="post">
        <h2><a href="/contents/interstellar-2014.html">دانلود فیلم میان ستاره ای Interstellar 2014 دوبله فارسی</a></h2>
        <img data-src="https://www.uptvs.com/img/interstellar.jpg" />
        <p>امتیاز 8.7/10 · دوبله فارسی بدون سانسور</p>
      </article>
      <a href="/tag/sci-fi/">تگ علمی تخیلی</a>
    </body></html>
    """
    hits = mv_s.parse_persian_search_results_html(search_html, "https://www.uptvs.com")
    assert len(hits) == 1
    assert hits[0]["url"] == "https://www.uptvs.com/contents/interstellar-2014.html"
    assert hits[0]["audio_tag"] == mv_s.AUDIO_DUB
    assert hits[0]["imdb_rating"] == "8.7/10"


# ---------- 4. End-to-End SQLite Votes, Hierarchical Checkmarks, Follows, History & Delivery ----------


@pytest.mark.asyncio
async def test_sqlite_votes_hierarchical_ui_checkmarks_and_persistence(isolated_db, monkeypatch):
    uid1, uid2 = 8101, 8102
    await db.pref_set(uid1, "movie_version", "censored")
    await db.pref_set(uid2, "movie_version", "censored")
    series = mv_s.TitleItem(
        slug="tt_0903747",
        imdb_id="tt0903747",
        title_en="Breaking Bad",
        title_fa="بریکینگ بد",
        kind="سریال",
        year="2008–2013",
        imdb_rating="9.5/10",
        genres="جنایی · درام",
        poster_url="https://static.tvmaze.com/bb.jpg",
        plot_fa="معلم شیمی دبیرستان وارد دنیای تولید مواد می‌شود.",
        seasons=(2, 2),
        sources=(
            mv_s.MediaSource(
                url="https://dl.uptvs.com/bb_s01e01_720p_dub.mp4",
                quality="720p",
                audio_tag=mv_s.AUDIO_DUB,
                season=1,
                episode=1,
                size_label="320 MB",
                size_bytes=320 * 1024 * 1024,
                mirror="uptvs.com",
                page_url="https://www.uptvs.com/contents/breaking-bad.html",
            ),
            mv_s.MediaSource(
                url="https://dl.uptvs.com/bb_s01e01_1080p_sub.mkv",
                quality="1080p",
                audio_tag=mv_s.AUDIO_SUB,
                season=1,
                episode=1,
                size_label="700 MB",
                size_bytes=700 * 1024 * 1024,
                mirror="uptvs.com",
                page_url="https://www.uptvs.com/contents/breaking-bad.html",
            ),
        ),
    )
    await db.movie_cache_upsert(series.to_cache_dict())

    # 1. Open Title Card -> sends poster photo with glass card + neutral inline buttons
    msg_open = _sim_msg(uid=uid1)
    await mv_h.cb_title_detail(_sim_call("mv:t:tt_0903747", uid=uid1, msg=msg_open))
    assert msg_open.edit_text.await_count == 1
    photo_cap = msg_open.edit_text.await_args.args[0]
    photo_kb = msg_open.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(photo_kb)
    assert "9.5/10" in photo_cap and "خلاصه داستان" in photo_cap and "🎙️ دوبله فارسی" in photo_cap
    assert "✅" not in photo_cap.splitlines()[0]  # Not watched yet

    # 2. Community voting persisted in SQLite across 2 users (like, switch to dislike, toggle off)
    photo_msg = _sim_msg(uid=uid1, is_photo=True)
    await mv_h.cb_vote_like(_sim_call("mv:lk:tt_0903747", uid=uid1, msg=photo_msg))
    assert await db.movie_vote_counts("tt_0903747", user_id=uid1) == (1, 0, 1)
    assert photo_msg.edit_caption.await_count == 1

    await mv_h.cb_vote_like(_sim_call("mv:lk:tt_0903747", uid=uid2, msg=_sim_msg(uid=uid2, is_photo=True)))
    assert await db.movie_vote_counts("tt_0903747", user_id=uid2) == (2, 0, 1)

    await mv_h.cb_vote_dislike(_sim_call("mv:dk:tt_0903747", uid=uid1, msg=photo_msg))
    assert await db.movie_vote_counts("tt_0903747", user_id=uid1) == (1, 1, -1)

    await mv_h.cb_vote_dislike(_sim_call("mv:dk:tt_0903747", uid=uid1, msg=photo_msg))
    assert await db.movie_vote_counts("tt_0903747", user_id=uid1) == (1, 0, 0)

    # 3. Follow title -> persisted in SQLite
    await mv_h.cb_toggle_follow(_sim_call("mv:f:tt_0903747", uid=uid1, msg=photo_msg))
    assert await db.movie_is_following(uid1, "tt_0903747")

    # 4. Mark S1E1 watched -> episode shows `قسمت ۱ ✅`, season 1 shows `(1/2)`, title NOT complete
    msg_ep = _sim_msg(uid=uid1)
    await mv_h.cb_toggle_watched(_sim_call("mv:wt:tt_0903747:1:1", uid=uid1, msg=msg_ep))
    await mv_h.cb_season_episodes(_sim_call("mv:s:tt_0903747:1:1", uid=uid1, msg=msg_ep))
    s1_kb = msg_ep.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(s1_kb)
    s1_texts = [b.text for r in s1_kb.inline_keyboard for b in r]
    assert "قسمت ۱ ✅" in s1_texts and "قسمت ۲" in s1_texts

    msg_t2 = _sim_msg(uid=uid1)
    await mv_h.cb_title_detail(_sim_call("mv:t:tt_0903747", uid=uid1, msg=msg_t2))
    t2_kb = msg_t2.edit_text.await_args.kwargs["reply_markup"]
    t2_texts = [b.text for r in t2_kb.inline_keyboard for b in r]
    assert "📁 فصل ۱ (۱/۲)" in t2_texts and "📁 فصل ۲" in t2_texts

    # 5. Mark whole Season 1 (`mv:ms:`) -> Season 1 gets `📁 فصل 1 ✅`, title still NOT complete
    await mv_h.cb_mark_season_watched(_sim_call("mv:ms:tt_0903747:1", uid=uid1, msg=msg_ep))
    msg_t3 = _sim_msg(uid=uid1)
    await mv_h.cb_title_detail(_sim_call("mv:t:tt_0903747", uid=uid1, msg=msg_t3))
    t3_cap = msg_t3.edit_text.await_args.args[0]
    t3_texts = [b.text for r in msg_t3.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in r]
    assert "📁 فصل ۱ ✅" in t3_texts
    assert "✅" not in t3_cap.splitlines()[0]

    # 6. Mark whole Season 2 -> BOTH seasons complete -> Title gets ✅ EVERYWHERE (Title, Search, Follow, Watch History)!
    await mv_h.cb_mark_season_watched(_sim_call("mv:ms:tt_0903747:2", uid=uid1, msg=msg_ep))
    msg_t4 = _sim_msg(uid=uid1)
    await mv_h.cb_title_detail(_sim_call("mv:t:tt_0903747", uid=uid1, msg=msg_t4))
    assert "✅" in msg_t4.edit_text.await_args.args[0].splitlines()[0]

    # Check Follow list shows ✅
    st = SimState()
    m_fl = _sim_msg(mv_h.BTN_FOLLOW, uid=uid1)
    await mv_h.pick_follow_tracker(m_fl, st)
    fl_kb = m_fl.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(fl_kb)
    assert any("بریکینگ بد" in b.text and "✅" in b.text for r in fl_kb.inline_keyboard for b in r)

    # Check Watch History shows ✅
    m_wh = _sim_msg(mv_h.BTN_WATCHED, uid=uid1)
    await mv_h.pick_watch_history(m_wh, st)
    wh_kb = m_wh.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(wh_kb)
    assert any("بریکینگ بد" in b.text and "✅" in b.text for r in wh_kb.inline_keyboard for b in r)

    # Check Search results also show ✅ on completed title!
    monkeypatch.setattr(mv_s, "search_titles", AsyncMock(return_value=[series]))
    m_sq = _sim_msg("Breaking Bad", uid=uid1)
    await mv_h.receive_search_query(m_sq)
    status_msg = m_sq.answer.return_value
    sr_kb = status_msg.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(sr_kb)
    assert any("بریکینگ بد" in b.text and "✅" in b.text for r in sr_kb.inline_keyboard for b in r)


@pytest.mark.asyncio
async def test_two_delivery_options_video_file_and_over_500mb_fallback(isolated_db, monkeypatch):
    uid = 8201
    await db.pref_set(uid, "movie_version", "censored")
    movie = mv_s.TitleItem(
        slug="tt_0816692",
        imdb_id="tt0816692",
        title_en="Interstellar",
        title_fa="میان‌ستاره‌ای",
        kind="فیلم",
        year="2014",
        imdb_rating="8.7/10",
        genres="علمی‌تخیلی · درام",
        poster_url="https://m.media-amazon.com/images/M/interstellar.jpg",
        plot_fa="سفر فضانوردان از طریق کرم‌چاله برای نجات بشریت.",
        seasons=(),
        sources=(
            mv_s.MediaSource(
                url="https://dl.uptvs.com/movies/Interstellar.720p.FarsiDub.mp4",
                quality="720p",
                audio_tag=mv_s.AUDIO_DUB,
                size_label="120 MB",
                size_bytes=120 * 1024 * 1024,
                mirror="uptvs.com",
                page_url="https://www.uptvs.com/contents/interstellar.html",
            ),
            mv_s.MediaSource(
                url="https://dl.uptvs.com/movies/Interstellar.1080p.FarsiDub.mkv",
                quality="1080p",
                audio_tag=mv_s.AUDIO_DUB,
                size_label="1.8 GB",
                size_bytes=int(1.8 * 1024 * 1024 * 1024),
                mirror="uptvs.com",
                page_url="https://www.uptvs.com/contents/interstellar.html",
            ),
        ),
    )
    await db.movie_cache_upsert(movie.to_cache_dict())

    # 1. Episode/Movie delivery screen shows BOTH options: Video (mv:pv:) & File (mv:pf:)
    msg_deliv = _sim_msg(uid=uid)
    await mv_h.cb_episode_delivery(_sim_call("mv:e:tt_0816692:0:0", uid=uid, msg=msg_deliv))
    dkb = msg_deliv.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(dkb)
    cbs = {b.callback_data for r in dkb.inline_keyboard for b in r if b.callback_data}
    token = mv_h._source_token(movie.sources[0])
    assert f"mv:pv:tt_0816692:0:0:{token}" in cbs
    assert f"mv:pf:tt_0816692:0:0:{token}" in cbs
    assert "mv:wt:tt_0816692:0:0" in cbs

    # 2. Option 1: Video delivery (`mv:pv:`) -> sends as kind="video" & auto-marks watched!
    async def fake_download(url, dest_dir: Path, **kw):
        f = dest_dir / "Interstellar_720p.mp4"
        f.write_bytes(b"fake-mp4-bytes")
        return f, 14, "ok"

    send_spy = AsyncMock(return_value=("vid_fid", "video"))
    monkeypatch.setattr(mv_s, "probe_and_download_media", fake_download)
    monkeypatch.setattr(mv_h, "send_path", send_spy)

    msg_v = _sim_msg(uid=uid)
    await mv_h.cb_deliver_video(_sim_call("mv:pv:tt_0816692:0:0:0", uid=uid, msg=msg_v))
    assert send_spy.await_count == 1
    assert send_spy.await_args.kwargs["kind"] == "video"
    assert (0, 0) in await db.movie_watched_set(uid, "tt_0816692")

    # 3. Option 2: File delivery (`mv:pf:`) -> sends as kind="document"!
    await db.movie_unmark_watched(uid, "tt_0816692", 0, 0)
    send_spy.reset_mock()
    msg_f = _sim_msg(uid=uid)
    await mv_h.cb_deliver_file(_sim_call("mv:pf:tt_0816692:0:0:0", uid=uid, msg=msg_f))
    assert send_spy.await_count == 1
    assert send_spy.await_args.kwargs["kind"] == "document"
    assert (0, 0) in await db.movie_watched_set(uid, "tt_0816692")

    # 4. An oversized file offers the verified smaller release and stays unwatched.
    monkeypatch.setattr(mv_s, "verify_media_source", AsyncMock(side_effect=lambda s, **kw: s))
    await db.movie_unmark_watched(uid, "tt_0816692", 0, 0)
    msg_big = _sim_msg(uid=uid)
    await mv_h.cb_deliver_file(_sim_call("mv:pf:tt_0816692:0:0:1", uid=uid, msg=msg_big))
    big_txt = msg_big.answer.await_args.args[0]
    big_kb = msg_big.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(big_kb)
    assert "فایل قابل ارسال پیدا شد" in big_txt and "720p" in big_txt
    assert "125,829,120" in big_txt
    assert all(b.url is None for row in big_kb.inline_keyboard for b in row)
    assert (0, 0) not in await db.movie_watched_set(uid, "tt_0816692")


@pytest.mark.asyncio
async def test_archive_request_persists_in_sqlite_and_graceful_mirror_fallback(isolated_db):
    uid = 8301
    await db.pref_set(uid, "movie_version", "uncensored")
    st = SimState()

    await mv_h.pick_request_archive(_sim_msg(mv_h.BTN_REQUEST, uid=uid), st)
    assert await st.get_state() == mv_h.MoviesSG.request.state

    m_req = _sim_msg("Vinland Saga", uid=uid)
    await mv_h.receive_archive_request(m_req, st)
    assert await st.get_state() == mv_h.MoviesSG.menu.state
    assert "درخواست آرشیو ثبت شد" in m_req.answer.await_args.args[0]
    _assert_neutral_inline(m_req.answer.await_args.kwargs["reply_markup"])

    reqs = await db.movie_list_requests(uid)
    assert len(reqs) == 1 and reqs[0]["query"] == "Vinland Saga"

    # Graceful degradation when a cached title has ZERO direct download links (mirror unreachable)
    no_links = mv_s.TitleItem(
        slug="tt_10233448",
        imdb_id="tt10233448",
        title_en="Vinland Saga",
        title_fa="حماسه وینلند",
        kind="انیمه",
        year="2019",
        imdb_rating="8.8/10",
        seasons=(24,),
        sources=(),
    )
    await db.movie_cache_upsert(no_links.to_cache_dict())
    msg_nl = _sim_msg(uid=uid)
    await mv_h.cb_episode_delivery(_sim_call("mv:e:tt_10233448:1:1", uid=uid, msg=msg_nl))
    nl_txt = msg_nl.edit_text.await_args.args[0]
    nl_kb = msg_nl.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(nl_kb)
    assert "فایل قابل دریافت" in nl_txt
    assert any(b.callback_data == "mv:rq:tt_10233448" for r in nl_kb.inline_keyboard for b in r)
    assert any(b.callback_data == "mv:wt:tt_10233448:1:1" for r in nl_kb.inline_keyboard for b in r)

    # Quick archive request callback (`mv:rq:`)
    call_rq = _sim_call("mv:rq:tt_10233448", uid=uid)
    await mv_h.cb_quick_request(call_rq)
    assert len(await db.movie_list_requests(uid)) == 2


@pytest.mark.asyncio
async def test_poster_fallback_quality_switch_and_follow_watch_navigation(isolated_db, monkeypatch):
    # Fixture sources simulate already-discovered releases; portal disabling is
    # covered by the dedicated policy tests, not by this delivery-UI test.
    monkeypatch.setattr(mv_s, "DISABLED_DEFAULT_PORTALS", {})
    uid = 8401
    await db.pref_set(uid, "movie_version", "censored")
    movie = mv_s.TitleItem(
        slug="tt_1375666",
        imdb_id="tt1375666",
        title_en="Inception",
        title_fa="تلقین",
        kind="فیلم",
        year="2010",
        imdb_rating="8.8/10",
        poster_url="https://broken.example.com/poster.jpg",
        plot_fa="سارق رویاها مأموریت کاشت ایده در ناخودآگاه را می‌پذیرد.",
        seasons=(),
        sources=(
            mv_s.MediaSource(
                url="https://dl.film2movie.asia/Inception.720p.Farsi.Dub.mp4",
                quality="720p",
                audio_tag=mv_s.AUDIO_DUB,
                mirror="film2movie.asia",
            ),
            mv_s.MediaSource(
                url="https://dl.film2movie.asia/Inception.1080p.Farsi.Dub.mkv",
                quality="1080p",
                audio_tag=mv_s.AUDIO_DUB,
                mirror="film2movie.asia",
            ),
        ),
    )
    await db.movie_cache_upsert(movie.to_cache_dict())

    # 1. Poster send fails -> gracefully falls back to text glass card
    msg_fail = _sim_msg(uid=uid)
    msg_fail.answer_photo = AsyncMock(side_effect=RuntimeError("bad image"))
    await mv_h.cb_title_detail(_sim_call("mv:t:tt_1375666", uid=uid, msg=msg_fail))
    assert msg_fail.edit_text.await_count == 1
    assert "تلقین" in msg_fail.edit_text.await_args.args[0]

    # 2. Switch quality to 1080p (`mv:q:`) -> updates selected release index to 1
    msg_q = _sim_msg(uid=uid)
    await mv_h.cb_select_quality(_sim_call("mv:q:tt_1375666:0:0:1080p", uid=uid, msg=msg_q))
    q_kb = msg_q.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(q_kb)
    q_cbs = {b.callback_data for r in q_kb.inline_keyboard for b in r if b.callback_data}
    token = mv_h._source_token(movie.sources[1])
    assert f"mv:pv:tt_1375666:0:0:{token}" in q_cbs and f"mv:pf:tt_1375666:0:0:{token}" in q_cbs

    # 3. Follow -> open follow item (`mv:fi:`) -> unfollow (`mv:uf:`)
    await db.movie_follow_toggle(uid, "tt_1375666", title_fa="تلقین", title_en="Inception", kind="فیلم")
    msg_fi = _sim_msg(uid=uid)
    await mv_h.cb_follow_item(_sim_call("mv:fi:tt_1375666", uid=uid, msg=msg_fi))
    assert "تلقین" in msg_fi.edit_text.await_args.args[0]
    await mv_h.cb_unfollow_item(_sim_call("mv:uf:tt_1375666", uid=uid, msg=msg_fi))
    assert not await db.movie_is_following(uid, "tt_1375666")

    # 4. Mark watched -> open watch item (`mv:wi:`) -> shows completed ✅
    await db.movie_mark_watched(uid, "tt_1375666", 0, 0, quality="1080p")
    msg_wi = _sim_msg(uid=uid)
    await mv_h.cb_watch_item(_sim_call("mv:wi:tt_1375666", uid=uid, msg=msg_wi))
    assert "✅" in msg_wi.edit_text.await_args.args[0]
    _assert_neutral_inline(msg_wi.edit_text.await_args.kwargs["reply_markup"])


# ---------- 5. ZarinFilm & ZarFilm Parsers, Multi-Source Fallback, Trending/Filters & Continue Watching ----------


def test_zarinfilm_search_and_detail_html_parsers():
    assert mv_s.portal_display_name("www.zarinfilm.com") == "زرین‌فیلم"
    assert mv_s.portal_display_name("https://zarinfilm.ir/film/tt0816692") == "زرین‌فیلم"
    assert mv_s.portal_display_name("zarfilm.com") == "زرفیلم"
    assert mv_s.portal_display_name("www.uptvs.com") == "آپ‌تی‌وی"
    assert mv_s.portal_display_name("film2movie.asia") == "فیلم‌تومووی"
    assert mv_s.build_mirror_search_url("https://www.zarinfilm.com", "interstellar") == "https://www.zarinfilm.com/search?q=interstellar"
    assert mv_s.build_mirror_search_url("https://zarfilm.com", "interstellar") == "https://zarfilm.com/?s=interstellar"

    zarin_search_html = """
    <html lang="fa"><body>
      <div class="site-search-result-grid">
        <a aria-label="نمایش جزئیات میان‌ستاره‌ای" class="imdb-card" data-imdb="tt0816692" data-kind="film" href="https://www.zarinfilm.com/film/tt0816692">
          <div class="imdb-card-image">
            <img src="https://dl.zncdn.ir/img/films/tt0816692-thumb.webp" alt="پوستر میان‌ستاره‌ای" />
            <span class="imdb-card-en" dir="ltr">Interstellar</span>
            <span class="imdb-card-year-top">2014</span>
            <div class="imdb-card-rating"><span class="rating-text">8.7</span></div>
            <span title="دوبله فارسی"></span>
          </div>
          <div class="imdb-card-meta">
            <span class="imdb-card-title imdb-card-fa">میان‌ستاره‌ای</span>
          </div>
        </a>
      </div>
    </body></html>
    """
    hits = mv_s.parse_persian_search_results_html(zarin_search_html, "https://www.zarinfilm.com")
    assert len(hits) == 1
    h = hits[0]
    assert h["url"] == "https://www.zarinfilm.com/film/tt0816692"
    assert h["imdb_id"] == "tt0816692"
    assert h["title_fa"] == "میان‌ستاره‌ای"
    assert h["title_en"] == "Interstellar"
    assert h["year"] == "2014"
    assert h["imdb_rating"] == "8.7/10"
    assert h["audio_tag"] == mv_s.AUDIO_DUB
    assert h["portal_name"] == "زرین‌فیلم"

    zarin_detail_html = """
    <html lang="fa">
    <head>
      <meta property="og:image" content="https://dl.zncdn.ir/img/films/tt0816692.webp" />
      <meta property="og:description" content="گروهی از فضانوردان از طریق کرم‌چاله فضایی برای یافتن سیاره‌ای قابل سکونت سفر می‌کنند." />
    </head>
    <body>
      <div class="film-hero-section">
        <h1>دانلود فیلم میان‌ستاره‌ای (2014)</h1>
        <span class="rating-text">8.7</span>
        <a href="https://www.zarinfilm.com/genre/sci-fi">علمی-تخیلی</a>
        <a href="https://www.zarinfilm.com/genre/drama">درام</a>
        <span aria-label="دوبله فارسی"></span>
      </div>
      <div class="site-download-panel">
        <a href="https://dl.zncdn.ir/trailer/tt0816692.mp4">تریلر</a>
        <a href="https://dl.zncdn.ir/movies/Interstellar.720p.FarsiDub.mp4">دانلود 720p دوبله فارسی (~950 MB)</a>
      </div>
    </body></html>
    """
    detail = mv_s.parse_persian_movie_page_html(zarin_detail_html, "https://www.zarinfilm.com/film/tt0816692")
    assert detail["imdb_id"] == "tt0816692"
    assert detail["imdb_rating"] == "8.7/10"
    assert detail["portal_name"] == "زرین‌فیلم"
    assert "علمی-تخیلی" in detail["genres"] and "درام" in detail["genres"]
    assert "کرم‌چاله" in detail["plot_fa"]
    assert len(detail["sources"]) == 1
    assert "trailer" not in detail["sources"][0].url
    assert detail["sources"][0].audio_tag == mv_s.AUDIO_DUB
    assert detail["sources"][0].size_label == "950 MB"


def test_zarfilm_search_and_detail_html_parsers():
    zarfilm_search_html = """
    <html lang="fa"><body>
      <article class="zf-media-card zf-card-movie zf-card-portrait" dir="rtl">
        <a aria-label="جزئیات و تماشای Interstellar" class="zf-card-link" href="https://zarfilm.com/interstellar-2014/"></a>
        <div class="zf-card-art">
          <img class="zf-card-image" src="https://zarfilm.com/wp-content/uploads/interstellar.jpg" />
          <div class="zf-card-badges">
            <span aria-label="دوبله فارسی" class="zf-card-feature" title="دوبله فارسی"></span>
            <span aria-label="زیرنویس فارسی" class="zf-card-feature" title="زیرنویس فارسی"></span>
          </div>
          <details class="zf-card-story">
            <div class="zf-card-story-panel">
              <strong class="zf-story-title">Interstellar</strong>
              <p>در حالی که قحطی به زمین چیره شده، گروهی از ستاره‌شناسان از طریق کرم‌چاله سفر می‌کنند.</p>
            </div>
          </details>
          <div class="zf-card-genre-chips"><span>درام</span><span>علمی تخیلی</span><span>ماجراجویی</span></div>
        </div>
        <div class="zf-card-body">
          <h3 class="zf-card-title"><span>Interstellar</span></h3>
        </div>
      </article>
    </body></html>
    """
    hits = mv_s.parse_persian_search_results_html(zarfilm_search_html, "https://zarfilm.com")
    assert len(hits) == 1
    h = hits[0]
    assert h["url"] == "https://zarfilm.com/interstellar-2014/"
    assert h["audio_tag"] == mv_s.AUDIO_DUB
    assert h["year"] == "2014"
    assert "علمی تخیلی" in h["genres"]
    assert "کرم‌چاله" in h["plot_fa"]
    assert h["portal_name"] == "زرفیلم"

    zarfilm_detail_html = """
    <html lang="fa">
    <head><meta property="og:image" content="https://zarfilm.com/img/interstellar.jpg" /></head>
    <body>
      <h1>دانلود فیلم Interstellar 2014</h1>
      <a href="https://www.imdb.com/title/tt0816692/">IMDb 8.7/10</a>
      <div class="plot">گروهی از فضانوردان برای نجات بشریت به سفر میان‌ستاره‌ای می‌روند.</div>
      <div class="single_dlbox">
        <div class="inner_dl_box_n_single">
          <div class="title_rows_dls"><h3>نسخه زیرنویس فارسی چسبیده</h3><span class="label_dl_row">زیرنویس</span></div>
          <div class="item_row_dl vip_row">
            <a class="dllink vip_link" href="https://zarfilm.com/pricing/">نیاز به اشتراک</a>
            <span>حجم 3.75 GB 1080p</span>
          </div>
          <div class="item_row_dl">
            <a class="dllink" href="https://dl.zarfilm.com/movies/Interstellar.720p.Sub.mkv">دانلود مستقیم</a>
            <span>حجم 1.1 GB 720p</span>
          </div>
        </div>
        <div class="inner_dl_box_n_single">
          <div class="title_rows_dls"><h3>نسخه دوبله فارسی</h3><span class="label_dl_row">دوبله</span></div>
          <div class="item_row_dl">
            <a class="dllink" href="https://dl.zarfilm.com/movies/Interstellar.720p.Dub.mp4">دانلود مستقیم</a>
            <span>حجم 1.47 GB 720p</span>
          </div>
        </div>
      </div>
    </body></html>
    """
    detail = mv_s.parse_persian_movie_page_html(zarfilm_detail_html, "https://zarfilm.com/interstellar-2014/")
    assert detail["imdb_id"] == "tt0816692"
    assert detail["portal_name"] == "زرفیلم"
    assert "میان‌ستاره‌ای" in detail["plot_fa"]
    # VIP /pricing/ link must be skipped; free dub + sub links extracted with dub first!
    assert len(detail["sources"]) == 2
    assert all("/pricing" not in s.url for s in detail["sources"])
    assert detail["sources"][0].audio_tag == mv_s.AUDIO_DUB
    assert detail["sources"][0].size_label == "1.47 GB"
    assert detail["sources"][1].audio_tag == mv_s.AUDIO_SUB
    assert detail["sources"][1].size_label == "1.1 GB"


@pytest.mark.asyncio
async def test_multi_source_fallback_ttl_cache_and_head_size_hydration(monkeypatch):
    monkeypatch.setenv('MOVIES_PERSIAN_MIRRORS', 'https://www.uptvs.com')
    # Portal probing is mocked here to exercise fallback/cache/size mechanics;
    # the live disabled-portal policy is asserted in the dedicated policy tests.
    monkeypatch.setattr(mv_s, "DISABLED_DEFAULT_PORTALS", {})
    mv_s.clear_http_cache()

    zarin_vip_html = """
    <html lang="fa"><head><meta property="og:description" content="داستان سفر فضایی انسان‌ها از طریق کرم‌چاله برای نجات زمین." /></head>
    <body>
      <div class="film-hero-section">
        <h1>دانلود فیلم میان‌ستاره‌ای (2014)</h1>
        <span class="rating-text">8.7</span>
        <span aria-label="دوبله فارسی"></span>
      </div>
      <div class="site-download-panel"><div class="download-gate">برای مشاهده لینک‌ها اشتراک تهیه کنید.</div></div>
    </body></html>
    """
    uptvs_search_html = """
    <html><body>
      <article class="post">
        <h2><a href="https://www.uptvs.com/contents/interstellar-2014.html">دانلود فیلم Interstellar 2014 دوبله فارسی</a></h2>
        <p>دوبله فارسی 8.7/10</p>
      </article>
    </body></html>
    """
    uptvs_detail_html = """
    <html><body>
      <h1>دانلود فیلم میان ستاره ای Interstellar 2014 دوبله فارسی</h1>
      <a href="https://cdn.uptvs.com/film/Interstellar_720p_FarsiDub.mp4">دانلود کیفیت 720p دوبله فارسی</a>
    </body></html>
    """

    fetch_calls: list[str] = []

    async def fake_fetch_html(url: str, **kw) -> str:
        fetch_calls.append(url)
        if "zarinfilm.com/film/tt0816692" in url:
            return zarin_vip_html
        if "uptvs.com/search" in url:
            return uptvs_search_html
        if "uptvs.com/contents/interstellar-2014.html" in url:
            return uptvs_detail_html
        return ""

    monkeypatch.setattr(mv_s, "_fetch_html", fake_fetch_html)
    monkeypatch.setattr(mv_s, "fetch_wikipedia_fa", AsyncMock(return_value=("", "", "")))
    monkeypatch.setattr(
        mv_s,
        "probe_media_size",
        AsyncMock(return_value=("~950 MB", 950 * 1024 * 1024)),
    )

    seed = mv_s.TitleItem(
        slug="tt_0816692",
        imdb_id="tt0816692",
        title_en="Interstellar",
        title_fa="میان‌ستاره‌ای",
        kind="فیلم",
        year="2014",
        sources=(
            mv_s.MediaSource(
                url="",
                audio_tag=mv_s.AUDIO_DUB,
                mirror="www.zarinfilm.com",
                page_url="https://www.zarinfilm.com/film/tt0816692",
            ),
        ),
    )

    enriched = await mv_s.enrich_title(seed, include_sizes=True)
    # Rich Persian plot from ZarinFilm + direct MP4 link automatically fetched via Uptvs fallback + HEAD size!
    assert "کرم‌چاله" in enriched.plot_fa
    direct = [s for s in enriched.sources if s.is_direct_media]
    assert len(direct) == 1
    assert direct[0].url == "https://cdn.uptvs.com/film/Interstellar_720p_FarsiDub.mp4"
    assert direct[0].audio_tag == mv_s.AUDIO_DUB
    assert direct[0].size_label == "~950 MB"
    assert direct[0].size_bytes == 950 * 1024 * 1024

    # Successful searches remain cached; empty timeout/miss responses must stay retryable.
    before = len(fetch_calls)
    hits1 = await mv_s.search_persian_mirrors("Interstellar", censorship="censored")
    after1 = len(fetch_calls)
    hits2 = await mv_s.search_persian_mirrors("Interstellar", censorship="censored")
    assert hits1 and hits1 == hits2
    assert len(fetch_calls) == after1  # Served strictly from TTL cache!
    assert after1 >= before
    mv_s.clear_http_cache()


@pytest.mark.asyncio
async def test_trending_parsers_smart_filters_and_live_fetch(monkeypatch):
    mv_s.clear_http_cache()
    tvm_shows = [
        {
            "id": 10,
            "name": "Severance",
            "type": "Scripted",
            "language": "English",
            "weight": 99,
            "genres": ["Drama", "Sci-Fi", "Thriller"],
            "premiered": "2022-02-18",
            "ended": None,
            "rating": {"average": 8.7},
            "externals": {"imdb": "tt11280740"},
            "image": {"original": "https://static.tvmaze.com/sev.jpg"},
        },
        {
            "id": 20,
            "name": "Attack on Titan",
            "type": "Animation",
            "language": "Japanese",
            "weight": 95,
            "genres": ["Action", "Anime", "Fantasy"],
            "premiered": "2013-04-07",
            "ended": "2023-11-05",
            "rating": {"average": 9.0},
            "externals": {"imdb": "tt2560140"},
            "image": {"original": "https://static.tvmaze.com/aot.jpg"},
        },
    ]
    popular = mv_s.parse_tvmaze_popular(tvm_shows)
    assert len(popular) == 2
    assert popular[0].title_en == "Severance" and popular[0].kind == "سریال"
    assert popular[1].title_en == "Attack on Titan" and popular[1].kind == "انیمه"

    portal_items = mv_s.parse_portal_latest_to_titles(
        [
            {
                "url": "https://www.zarinfilm.com/film/tt15239678",
                "title_fa": "تلماسه: بخش دو",
                "title_en": "Dune: Part Two",
                "imdb_id": "tt15239678",
                "kind": "فیلم",
                "genres": "علمی-تخیلی · ماجراجویی",
                "year": "2024",
                "imdb_rating": "8.6/10",
                "audio_tag": mv_s.AUDIO_DUB,
                "mirror": "www.zarinfilm.com",
            }
        ]
    )
    all_items = [*portal_items, *popular]

    # Genre filter handles code ("scifi"), Persian with/without ZWNJ, and English ("Sci-Fi")
    assert {i.slug for i in mv_s.filter_titles(all_items, genre="scifi")} == {"tt_15239678", "tt_11280740"}
    assert {i.slug for i in mv_s.filter_titles(all_items, genre="علمی تخیلی")} == {"tt_15239678", "tt_11280740"}
    assert {i.slug for i in mv_s.filter_titles(all_items, genre="Sci-Fi")} == {"tt_15239678", "tt_11280740"}
    # Year filter handles single year & range ("2013–2023")
    assert {i.slug for i in mv_s.filter_titles(all_items, min_year=2024)} == {"tt_15239678"}
    assert {i.slug for i in mv_s.filter_titles(all_items, min_year=2023)} == {"tt_15239678", "tt_2560140"}
    # Kind filter
    assert [i.slug for i in mv_s.filter_titles(all_items, kind="انیمه")] == ["tt_2560140"]
    assert [i.slug for i in mv_s.filter_titles(all_items, kind="فیلم")] == ["tt_15239678"]

    # Mock live trending fetch (zero hardcoded fallback!)
    monkeypatch.setattr(mv_s, "_fetch_html", AsyncMock(return_value=""))
    async def fresh_feed(url, **kwargs):
        if "/schedule" in url:
            return [{"show": row} for row in tvm_shows]
        return {}
    monkeypatch.setattr(mv_s, "_fetch_json", fresh_feed)
    monkeypatch.setitem(mv_s._TRENDING_SWR_POOL, "items", [])
    trend = await mv_s.fetch_trending_titles(genre="scifi", min_year=2020, limit=5)
    assert "Severance" in [t.title_en for t in trend]
    assert all(mv_s.filter_titles([t], genre="scifi", min_year=2020) for t in trend)
    mv_s.clear_http_cache()


@pytest.mark.asyncio
async def test_next_unwatched_episode_and_continue_watching_button(isolated_db, monkeypatch):
    # Fixture source simulates an already-discovered release; portal disabling
    # is covered by the dedicated policy tests.
    monkeypatch.setattr(mv_s, "DISABLED_DEFAULT_PORTALS", {})
    # Pure helper edge cases
    assert mv_s.next_unwatched_episode(set(), ()) is None
    assert mv_s.next_unwatched_episode(set(), (2, 3)) == (1, 1)
    assert mv_s.next_unwatched_episode({(1, 1)}, (2, 3)) == (1, 2)
    assert mv_s.next_unwatched_episode({(1, 1), (1, 2)}, (2, 3)) == (2, 1)
    assert mv_s.next_unwatched_episode({(1, 1), (1, 2), (2, 1), (2, 2), (2, 3)}, (2, 3)) is None

    uid = 8501
    await db.pref_set(uid, "movie_version", "uncensored")
    series = mv_s.TitleItem(
        slug="tt_11280740",
        imdb_id="tt11280740",
        title_en="Severance",
        title_fa="جداسازی",
        kind="سریال",
        year="2022",
        imdb_rating="8.7/10",
        genres="درام · علمی‌تخیلی",
        poster_url="https://static.tvmaze.com/sev.jpg",
        plot_fa="کارمندان یک شرکت خاطرات کاری و شخصی خود را جدا می‌کنند.",
        seasons=(2, 2),
        sources=(
            mv_s.MediaSource(
                url="https://cdn.uptvs.com/sev_s01e02_720p_dub.mp4",
                quality="720p",
                audio_tag=mv_s.AUDIO_DUB,
                season=1,
                episode=2,
                size_label="380 MB",
                size_bytes=380 * 1024 * 1024,
                mirror="www.zarinfilm.com",
                page_url="https://www.zarinfilm.com/series/tt11280740",
            ),
        ),
    )
    await db.movie_cache_upsert(series.to_cache_dict())

    # Before watching anything -> NO continue watching button yet
    m0 = _sim_msg(uid=uid)
    await mv_h.cb_title_detail(_sim_call("mv:t:tt_11280740", uid=uid, msg=m0))
    kb0 = m0.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(kb0)
    assert not any("ادامه تماشا" in b.text for r in kb0.inline_keyboard for b in r)

    # Mark S1E1 watched -> Title Card shows 1-tap `▶️ ادامه تماشا (فصل 1 قسمت 2)` -> `mv:e:tt_11280740:1:2`!
    await db.movie_mark_watched(uid, "tt_11280740", 1, 1, quality="720p")
    m1 = _sim_msg(uid=uid)
    await mv_h.cb_title_detail(_sim_call("mv:t:tt_11280740", uid=uid, msg=m1))
    kb1 = m1.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(kb1)
    cont_btns = [b for r in kb1.inline_keyboard for b in r if "ادامه تماشا" in b.text]
    assert len(cont_btns) == 1
    assert cont_btns[0].callback_data == "mv:e:tt_11280740:1:2"

    # Delivery screen for S1E2 displays portal name (زرین‌فیلم), dub badge & approx file size!
    m_del = _sim_msg(uid=uid)
    await mv_h.cb_episode_delivery(_sim_call("mv:e:tt_11280740:1:2", uid=uid, msg=m_del))
    del_txt = m_del.edit_text.await_args.args[0]
    del_kb = m_del.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(del_kb)
    assert "زرین‌فیلم" in del_txt and "🎙️ دوبله فارسی" in del_txt and "380 MB" in del_txt
    assert {"🎬 پخش ویدیو", "📁 فایل دانلود"}.issubset({b.text for row in del_kb.inline_keyboard for b in row})


@pytest.mark.asyncio
async def test_trending_and_filter_inline_ux(isolated_db, monkeypatch):
    uid = 8601
    st = SimState()

    # 1. Search screen shows Trending & Genre/Year filter buttons
    m_search = _sim_msg(mv_h.BTN_SEARCH, uid=uid)
    await mv_h.pick_search(m_search, st)
    s_kb = m_search.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(s_kb)
    s_cbs = {b.callback_data for r in s_kb.inline_keyboard for b in r if b.callback_data}
    assert "mv:trend" in s_cbs and "mv:flt:menu" in s_cbs

    # 2. Filter menu renders neutral genre/year/kind buttons all <= 64 bytes
    m_flt = _sim_msg(uid=uid)
    await mv_h.cb_filter(_sim_call("mv:flt:menu", uid=uid, msg=m_flt))
    flt_kb = m_flt.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(flt_kb)
    flt_cbs = {b.callback_data for r in flt_kb.inline_keyboard for b in r if b.callback_data}
    assert {"mv:flt:genres", "mv:flt:years", "mv:flt:type:m", "mv:flt:ratings", "mv:flt:anime", "mv:flt:title"}.issubset(flt_cbs)
    assert "mv:flt:g:scifi" in {b.callback_data for row in mv_h._filter_menu_kb(panel="genres").inline_keyboard for b in row}

    # 3. Trending & genre filter callbacks render cached live results cleanly
    dune = mv_s.TitleItem(
        slug="tt_15239678",
        imdb_id="tt15239678",
        title_en="Dune: Part Two",
        title_fa="تلماسه: بخش دو",
        kind="فیلم",
        year="2024",
        imdb_rating="8.6/10",
        genres="علمی‌تخیلی · ماجراجویی",
        sources=(
            mv_s.MediaSource(
                url="",
                audio_tag=mv_s.AUDIO_DUB,
                mirror="zarfilm.com",
                page_url="https://zarfilm.com/dune-part-two-2024/",
            ),
        ),
    )
    monkeypatch.setattr(mv_s, "fetch_trending_page", AsyncMock(return_value=([dune], 1)))

    m_tr = _sim_msg(uid=uid)
    await mv_h.cb_trending(_sim_call("mv:trend", uid=uid, msg=m_tr))
    tr_kb = m_tr.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(tr_kb)
    assert any(b.callback_data == "mv:t:tt_15239678" for r in tr_kb.inline_keyboard for b in r)
    assert await db.movie_cache_get("tt_15239678") is not None

    m_gf = _sim_msg(uid=uid)
    await mv_h.cb_filter(_sim_call("mv:flt:g:scifi", uid=uid, msg=m_gf), st)
    await mv_h.cb_filter(_sim_call("mv:flt:apply", uid=uid, msg=m_gf), st)
    gf_txt = m_gf.edit_text.await_args.args[0]
    gf_kb = m_gf.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(gf_kb)
    assert "علمی‌تخیلی" in gf_txt
    assert any(b.callback_data == "mv:t:tt_15239678" for r in gf_kb.inline_keyboard for b in r)


# ---------- 6. 9-Portal Registry, Uncensored vs Censored, New Parsers, Bot-Check & Effortless UX ----------


def test_film2movie_disabled_even_in_configured_portals(monkeypatch):
    monkeypatch.delenv("MOVIES_PERSIAN_MIRRORS", raising=False)
    assert not any("film2movie" in m for m in mv_s.get_persian_mirrors())
    monkeypatch.setenv("MOVIES_PERSIAN_MIRRORS", "https://www.film2movie.asia,https://hexdownload.co")
    # HexDownload is now disabled too (Bot Verification audit), so nothing survives.
    assert mv_s.get_persian_mirrors() == ()


@pytest.mark.asyncio
async def test_hexdownload_fetch_preserves_cookies_and_parses_search(monkeypatch):
    mv_s.clear_http_cache()
    url = "https://hexdownload.co/?s=Interstellar"
    html = '<html><body><article><h2><a href="https://hexdl.com/interstellar-2014/">دانلود فیلم Interstellar 2014</a></h2></article></body></html>'.encode()

    async def content():
        yield html

    response = SimpleNamespace(status_code=200, url="https://hexdl.com/?s=Interstellar", encoding="utf-8", aiter_content=content)
    cookie_jar = object()
    session_args = []
    requests = []

    @asynccontextmanager
    async def stream(method, request_url, **kwargs):
        requests.append((method, request_url, kwargs))
        yield response

    @asynccontextmanager
    async def session(**kwargs):
        session_args.append(kwargs)
        yield SimpleNamespace(stream=stream, cookies=cookie_jar)

    monkeypatch.setattr(mv_s, "AsyncSession", session)
    try:
        first = await mv_s._fetch_html(url, timeout_s=2)
        hits = mv_s.parse_hexdownload_search_html(first)
        assert hits[0]["url"] == "https://hexdl.com/interstellar-2014/"
        assert await mv_s._fetch_html(url, timeout_s=2) == first
        assert session_args[0]["impersonate"] == "chrome"
        assert "User-Agent" not in session_args[0]["headers"]  # Let the TLS profile supply its matching UA.
        assert session_args[1]["cookies"] is cookie_jar
        assert requests[0] == ("GET", url, {"allow_redirects": True, "max_redirects": 5})
    finally:
        mv_s.clear_http_cache()


@pytest.mark.asyncio
async def test_hexdownload_captcha_records_actual_redirect_and_stops_retries(monkeypatch):
    mv_s.clear_http_cache()
    url = "https://hexdownload.co/?s=Interstellar"

    async def content():
        yield b'<html><title>Bot Verification</title><form id="lsrecaptcha-form"></form></html>'

    @asynccontextmanager
    async def stream(*args, **kwargs):
        yield SimpleNamespace(status_code=200, url="https://hexdl.com/?s=Interstellar", encoding="utf-8", aiter_content=content)

    sessions = []

    @asynccontextmanager
    async def session(**kwargs):
        sessions.append(kwargs)
        yield SimpleNamespace(stream=stream)

    monkeypatch.setattr(mv_s, "AsyncSession", session)
    monkeypatch.setattr(mv_s, "_PROVIDER_FAILURES", {})
    try:
        assert await mv_s._fetch_html(url) == ""
        assert await mv_s._fetch_html(url) == ""
        assert len(sessions) == 1
        assert mv_s.provider_failures()["hexdownload.co"]["reason"] == (
            "HTTP 200 at https://hexdl.com/?s=Interstellar: Bot Verification; reCAPTCHA required (Chrome TLS); not usable source data"
        )
        assert mv_s._ttl_cache_get("hexdownload:cookies") is None
    finally:
        mv_s.clear_http_cache()


def test_portal_registry_censorship_badges_and_anime_priority(monkeypatch):
    monkeypatch.delenv("MOVIES_PERSIAN_MIRRORS", raising=False)
    # Live audit (2026-12-11): every uncensored portal is paywalled/gated, so
    # none enter the default rotation; the registry/adapters stay for parsers.
    assert len(mv_s.UNCENSORED_MIRRORS) == 0
    assert mv_s.CENSORED_MIRRORS == ()
    assert mv_s.DEFAULT_PERSIAN_MIRRORS == ()
    assert len(mv_s.PORTAL_REGISTRY) == 10
    assert mv_s.portal_display_name("zardfilm.in") == "زردفیلم"
    assert "https://zardfilm.in" not in mv_s.get_persian_mirrors()

    uncensored_expected = {
        "https://www.zarinfilm.com": "زرین‌فیلم",
        "https://zarfilm.com": "زرفیلم",
        "https://digimoviez.com": "دیجی‌موویز",
        "https://aniplus.my": "انی‌پلاس",
    }
    censored_expected = {
        "https://www.uptvs.com": "آپ‌تی‌وی",
        "https://www.film2movie.asia": "فیلم‌تومووی",
        "https://www.doostihaa.com": "دوستی‌ها",
        "https://hexdownload.co": "هکس‌دانلود",
        "https://hexdl.com": "هکس‌دانلود",
        "https://film2serial.ir": "فیلم‌توسریال",
    }

    for url, fa_name in uncensored_expected.items():
        assert mv_s.portal_display_name(url) == fa_name
        assert mv_s.portal_censorship(url) == mv_s.CENSORSHIP_UNCENSORED
        assert mv_s.portal_censorship(fa_name) == mv_s.CENSORSHIP_UNCENSORED

    for url, fa_name in censored_expected.items():
        assert mv_s.portal_display_name(url) == fa_name
        assert mv_s.portal_censorship(url) == mv_s.CENSORSHIP_CENSORED
        assert mv_s.portal_censorship(fa_name) == mv_s.CENSORSHIP_CENSORED

    assert mv_s.censorship_badge_label("uncensored") == "🔓 بدون سانسور"
    assert mv_s.censorship_badge_label("censored") == "🛡️ با سانسور"
    assert mv_s.censorship_badge_label("") == ""

    # Default rotation excludes every gated portal (incl. AniPlus).
    assert mv_s.get_persian_mirrors(censorship="uncensored") == ()
    assert mv_s.get_persian_mirrors(censorship="censored") == ()
    assert "https://aniplus.my" not in mv_s.get_persian_mirrors(prefer_anime=True)

    # Anime prioritization still places AniPlus first when it is configured
    # and enabled (ordering logic is independent of the live disabled policy).
    monkeypatch.setattr(mv_s, "DISABLED_DEFAULT_PORTALS", {})
    monkeypatch.setenv("MOVIES_PERSIAN_MIRRORS", "https://www.uptvs.com,https://aniplus.my")
    anime_mirrors = mv_s.get_persian_mirrors(prefer_anime=True)
    assert anime_mirrors[0] == "https://aniplus.my"
    monkeypatch.delenv("MOVIES_PERSIAN_MIRRORS", raising=False)

    assert mv_s.build_mirror_search_url("https://digimoviez.com", "interstellar") == "https://digimoviez.com/?s=interstellar"
    assert mv_s.build_mirror_search_url("https://aniplus.my", "attack") == "https://aniplus.my/search?s=attack"
    assert mv_s.build_mirror_search_url("https://film2serial.ir", "interstellar") == "https://film2serial.ir/?s=interstellar"
    assert mv_s.build_mirror_search_url("https://www.doostihaa.com", "interstellar") == "https://www.doostihaa.com/?s=interstellar"
    assert mv_s.build_mirror_search_url("https://hexdownload.co", "interstellar") == "https://hexdownload.co/?s=interstellar"


def test_digimoviez_aniplus_film2serial_parsers_and_bot_verification_skip():
    # 1. DigiMoviez search & detail (🔓 بدون سانسور)
    dm_search_html = """
    <html lang="fa"><body>
      <article class="item_def_loop">
        <div class="inner_cover"><a href="https://digimoviez.com/interstellar-2014/"><img src="https://digimoviez.com/img/interstellar.jpg" /></a></div>
        <h2 class="lato_font iranYekanReg"><a href="https://digimoviez.com/interstellar-2014/">دانلود فیلم Interstellar 2014</a></h2>
        <div class="rate_num">8.7</div>
        <div class="plot_text">گروهی از ستاره‌شناسان از طریق کرم‌چاله فضایی برای نجات زمین سفر می‌کنند.</div>
        <span title="دوبله فارسی">دوبله فارسی</span>
      </article>
    </body></html>
    """
    dm_hits = mv_s.parse_persian_search_results_html(dm_search_html, "https://digimoviez.com")
    assert len(dm_hits) == 1
    assert dm_hits[0]["portal_name"] == "دیجی‌موویز"
    assert dm_hits[0]["censorship"] == mv_s.CENSORSHIP_UNCENSORED
    assert dm_hits[0]["imdb_rating"] == "8.7/10"
    assert dm_hits[0]["audio_tag"] == mv_s.AUDIO_DUB
    assert "کرم‌چاله" in dm_hits[0]["plot_fa"]

    dm_detail_html = """
    <html lang="fa"><body>
      <h1>دانلود فیلم Interstellar 2014</h1>
      <div class="plot_text">در حالی که قحطی به زمین چیره شده، گروهی از فضانوردان به سفر میان‌ستاره‌ای می‌روند.</div>
      <div class="dllinks"><div class="boxdl_movies"><div class="boxdl_body">
        <div class="dllink_holder_ham open">
          <div class="title_dllink"><div class="right_title">نسخه دوبله فارسی (دوزبانه)</div></div>
          <div class="body_dllink_movies">
            <div class="itemdl"><a href="https://dl.digimoviez.com/movies/Interstellar.720p.FarsiDub.mp4">دانلود 720p (480 MB)</a></div>
            <div class="itemdl"><a href="https://digimoviez.com/vip/">اشتراک ویژه</a></div>
          </div>
        </div>
      </div></div></div>
    </body></html>
    """
    dm_detail = mv_s.parse_persian_movie_page_html(dm_detail_html, "https://digimoviez.com/interstellar-2014/")
    assert dm_detail["portal_name"] == "دیجی‌موویز"
    assert dm_detail["censorship"] == mv_s.CENSORSHIP_UNCENSORED
    assert len(dm_detail["sources"]) == 1
    assert dm_detail["sources"][0].url == "https://dl.digimoviez.com/movies/Interstellar.720p.FarsiDub.mp4"
    assert dm_detail["sources"][0].censorship == mv_s.CENSORSHIP_UNCENSORED
    assert dm_detail["sources"][0].audio_tag == mv_s.AUDIO_DUB

    # 2. AniPlus search & detail (🔓 بدون سانسور, anime-specialized)
    ap_search_html = """
    <html lang="fa"><body>
      <nav><a href="https://aniplus.my/anime/schedule">برنامه پخش</a></nav>
      <a class="trending-item" href="https://aniplus.my/anime/159/one-piece">
        <img alt="One Piece" src="https://aniplus.my/storage/anime/onepiece.webp" />
        <div class="trending-info">
          <span class="trending-type">نوع انیمه: سریالی</span>
          <span class="trending-score">امتیاز: 8.72</span>
          <span class="trending-title">One Piece</span>
        </div>
      </a>
    </body></html>
    """
    ap_hits = mv_s.parse_persian_search_results_html(ap_search_html, "https://aniplus.my")
    assert len(ap_hits) == 1
    assert ap_hits[0]["title_en"] == "One Piece"
    assert ap_hits[0]["kind"] == "انیمه"
    assert ap_hits[0]["imdb_rating"] == "8.7/10"
    assert ap_hits[0]["portal_name"] == "انی‌پلاس"
    assert ap_hits[0]["censorship"] == mv_s.CENSORSHIP_UNCENSORED
    assert ap_hits[0]["audio_tag"] == mv_s.AUDIO_SUB

    ap_detail_html = """
    <html lang="fa"><body>
      <h1>دانلود انیمه One Piece</h1>
      <div class="anime-synopsis">ماجراجویی لوفی و خدمه‌اش برای یافتن گنج افسانه‌ای وان پیس در دریاهای بزرگ.</div>
      <a href="https://dl.aniplus.my/onepiece/OP.S01E01.720p.SoftSub.mp4">قسمت 1 کیفیت 720p زیرنویس فارسی (180 MB)</a>
    </body></html>
    """
    ap_detail = mv_s.parse_persian_movie_page_html(ap_detail_html, "https://aniplus.my/anime/159/one-piece")
    assert ap_detail["kind"] == "انیمه"
    assert ap_detail["censorship"] == mv_s.CENSORSHIP_UNCENSORED
    assert "لوفی" in ap_detail["plot_fa"]
    assert len(ap_detail["sources"]) == 1
    assert ap_detail["sources"][0].season == 1 and ap_detail["sources"][0].episode == 1
    assert ap_detail["sources"][0].censorship == mv_s.CENSORSHIP_UNCENSORED

    # 3. Film2Serial search & detail (🛡️ با سانسور)
    f2s_search_html = """
    <html lang="fa"><body>
      <article class="post">
        <h2><a href="https://film2serial.ir/interstellar-2014/">دانلود فیلم میان ستاره ای Interstellar 2014 دوبله فارسی</a></h2>
        <p>امتیاز IMDb 8.7/10 دوبله فارسی با سانسور</p>
      </article>
    </body></html>
    """
    f2s_hits = mv_s.parse_persian_search_results_html(f2s_search_html, "https://film2serial.ir")
    assert len(f2s_hits) == 1
    assert f2s_hits[0]["portal_name"] == "فیلم‌توسریال"
    assert f2s_hits[0]["censorship"] == mv_s.CENSORSHIP_CENSORED

    f2s_detail_html = """
    <html lang="fa"><body>
      <h1>دانلود فیلم میان ستاره ای Interstellar 2014 دوبله فارسی</h1>
      <a href="https://dl.film2serial.ir/movies/Interstellar.720p.FarsiDub.mp4">دانلود 720p دوبله فارسی (420 MB)</a>
    </body></html>
    """
    f2s_detail = mv_s.parse_persian_movie_page_html(f2s_detail_html, "https://film2serial.ir/interstellar-2014/")
    assert f2s_detail["censorship"] == mv_s.CENSORSHIP_CENSORED
    assert f2s_detail["sources"][0].censorship == mv_s.CENSORSHIP_CENSORED

    # 4. Bot Verification / Cloudflare cleanly skipped (e.g. hexdl.com Bot Verification)
    hexdl_bot_html = """<!DOCTYPE html><html><head><title>Bot Verification</title>
    <script>function onSubmit(){document.getElementById('lsrecaptcha-form').submit();}</script>
    </head><body><form id="lsrecaptcha-form"></form></body></html>"""
    cf_challenge_html = "<html><head><title>Just a moment...</title></head><body><div class='cf-browser-verification'>Checking your browser before accessing</div></body></html>"
    assert mv_s._is_blocked_html(hexdl_bot_html) is True
    assert mv_s._is_blocked_html(cf_challenge_html) is True
    assert mv_s.parse_hexdownload_search_html(hexdl_bot_html, "https://hexdl.com") == []
    assert mv_s.parse_persian_search_results_html(hexdl_bot_html, "https://hexdownload.co") == []
    assert mv_s.parse_persian_movie_page_html(cf_challenge_html, "https://hexdownload.co/movie/")["sources"] == []


@pytest.mark.asyncio
async def test_censorship_filter_zero_online_watch_scannable_labels_and_clean_2_button_delivery(isolated_db, monkeypatch):
    # Fixture sources simulate already-discovered releases from each portal;
    # live portal disabling is covered by the dedicated policy tests.
    monkeypatch.setattr(mv_s, "DISABLED_DEFAULT_PORTALS", {})
    # 1. STRICT audit: ZERO "تماشای آنلاین" anywhere in modules/movies/handler.py!
    handler_src = Path(mv_h.__file__).read_text(encoding="utf-8")
    assert "تماشای آنلاین" not in handler_src

    # 2. Pure filter_sources_by_censorship helper
    src_unc = mv_s.MediaSource(
        url="https://dl.digimoviez.com/Interstellar.720p.Dub.mp4",
        quality="720p",
        audio_tag=mv_s.AUDIO_DUB,
        size_label="420 MB",
        size_bytes=420 * 1024 * 1024,
        mirror="digimoviez.com",
        page_url="https://digimoviez.com/interstellar-2014/",
        censorship=mv_s.CENSORSHIP_UNCENSORED,
    )
    src_cens = mv_s.MediaSource(
        url="https://dl.uptvs.com/Interstellar.720p.Dub.mp4",
        quality="720p",
        audio_tag=mv_s.AUDIO_DUB,
        size_label="390 MB",
        size_bytes=390 * 1024 * 1024,
        mirror="uptvs.com",
        page_url="https://www.uptvs.com/contents/interstellar.html",
        censorship=mv_s.CENSORSHIP_CENSORED,
    )
    src_big = mv_s.MediaSource(
        url="https://dl.film2serial.ir/Interstellar.1080p.Dub.mkv",
        quality="1080p",
        audio_tag=mv_s.AUDIO_DUB,
        size_label="1.5 GB",
        size_bytes=int(1.5 * 1024 * 1024 * 1024),
        mirror="film2serial.ir",
        censorship=mv_s.CENSORSHIP_CENSORED,
    )

    assert len(mv_s.filter_sources_by_censorship([src_unc, src_cens, src_big], "all")) == 3
    assert mv_s.filter_sources_by_censorship([src_unc, src_cens, src_big], "uncensored") == [src_unc]
    assert mv_s.filter_sources_by_censorship([src_unc, src_cens, src_big], "censored") == [src_cens, src_big]

    # 3. Scannable search result labels: type icon + year + IMDb + ✅
    movie = mv_s.TitleItem(
        slug="tt_0816692",
        imdb_id="tt0816692",
        title_en="Interstellar",
        title_fa="Interstellar",
        kind="فیلم",
        year="2014",
        imdb_rating="8.7/10",
        genres="علمی‌تخیلی · درام",
        plot_fa="سفر فضانوردان از طریق کرم‌چاله.",
        seasons=(),
        sources=(src_unc, src_cens, src_big),
    )
    series = mv_s.TitleItem(
        slug="tt_0903747",
        imdb_id="tt0903747",
        title_en="Breaking Bad",
        title_fa="Breaking Bad",
        kind="سریال",
        year="2008–2013",
        imdb_rating="9.2/10",
        seasons=(7,),
    )
    anime = mv_s.TitleItem(
        slug="mal_21",
        title_en="One Piece",
        title_fa="One Piece",
        kind="انیمه",
        year="1999",
        imdb_rating="8.7/10",
        seasons=(24,),
    )
    lbl_m = mv_h._format_result_button_label(movie, completed=True)
    lbl_s = mv_h._format_result_button_label(series, completed=False)
    lbl_a = mv_h._format_result_button_label(anime, completed=False)
    assert lbl_m == "🎬 Interstellar (2014) ⭐8.7 ✅"
    assert lbl_s.startswith("📺 Breaking Bad (2008)") and "⭐9.2" in lbl_s and "✅" not in lbl_s
    assert lbl_a == "🎌 One Piece (1999) ⭐8.7"

    # 4. Delivery screen: censorship filter row + ONLY the 2 clean Telegram delivery buttons (ZERO external URL buttons!)
    uid = 8701
    await db.pref_set(uid, "movie_version", "uncensored")
    await db.movie_cache_upsert(movie.to_cache_dict())
    msg_e = _sim_msg(uid=uid)
    call_e = _sim_call("mv:e:tt_0816692:0:0", uid=uid, msg=msg_e)
    await mv_h.cb_episode_delivery(call_e)
    assert call_e.answer.await_count == 1  # Immediate callback answer!

    e_txt = msg_e.edit_text.await_args.args[0]
    e_kb = msg_e.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(e_kb)
    all_btns = [b for r in e_kb.inline_keyboard for b in r]
    # Zero external URL buttons on normal delivery screen; strictly inside Telegram!
    assert all(b.url is None for b in all_btns)
    assert any("🎬 پخش ویدیو" in b.text for b in all_btns)
    assert any("📁 فایل دانلود" in b.text for b in all_btns)
    # Compact censorship filter row appears because both uncensored & censored sources exist
    cbs = {b.callback_data for b in all_btns if b.callback_data}
    assert {"mv:cf:tt_0816692:0:0:u", "mv:cf:tt_0816692:0:0:c"}.issubset(cbs)
    assert "🔓 بدون سانسور" in e_txt and "دیجی‌موویز" in e_txt

    # Switch censorship filter to 🛡️ با سانسور -> selects Uptvs censored release & updates global index!
    msg_cf = _sim_msg(uid=uid)
    call_cf = _sim_call("mv:cf:tt_0816692:0:0:c", uid=uid, msg=msg_cf)
    await mv_h.cb_filter_censorship(call_cf)
    assert call_cf.answer.await_count == 1
    cf_txt = msg_cf.edit_text.await_args.args[0]
    cf_kb = msg_cf.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(cf_kb)
    assert "🛡️ با سانسور" in cf_txt and "آپ‌تی‌وی" in cf_txt
    cf_cbs = {b.callback_data for r in cf_kb.inline_keyboard for b in r if b.callback_data}
    token = mv_h._source_token(src_cens)
    assert f"mv:pv:tt_0816692:0:0:{token}" in cf_cbs and f"mv:pf:tt_0816692:0:0:{token}" in cf_cbs

    # 5. A verified smaller file is offered explicitly before downloading; no silent version change.
    monkeypatch.setattr(mv_s, "verify_media_source", AsyncMock(side_effect=lambda s, **kw: s))
    msg_big = _sim_msg(uid=uid)
    call_big = _sim_call("mv:pf:tt_0816692:0:0:2", uid=uid, msg=msg_big)
    await mv_h.cb_deliver_file(call_big)
    assert call_big.answer.await_count == 1
    big_kb = msg_big.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(big_kb)
    big_btns = [b for r in big_kb.inline_keyboard for b in r]
    assert all(b.url is None for b in big_btns)
    assert any("کیفیت یا منبع" in b.text for b in big_btns)
    assert all("تماشای آنلاین" not in b.text for b in big_btns)

# ---------- 7. Beginner-First Trending Pagination, Search Suggestions & Single-Source Delivery ----------


@pytest.mark.asyncio
async def test_trending_pagination_split_buttons_and_filter_pages(isolated_db, monkeypatch):
    uid = 8801
    base = mv_s.TitleItem(
        slug="tt_1000000",
        imdb_id="tt1000000",
        title_en="Base Title",
        title_fa="عنوان پایه",
        kind="فیلم",
        year="2024",
        imdb_rating="8.0/10",
        sources=(),
    )
    nine_items = [
        replace(
            base,
            slug=f"tt_{1000000 + i}",
            imdb_id=f"tt{1000000 + i}",
            title_en=f"Trending {i}",
            title_fa=f"ترند {i}",
        )
        for i in range(9)
    ]
    fake_fetch = AsyncMock(return_value=(nine_items * 3, 27))
    monkeypatch.setattr(mv_s, "fetch_trending_page", fake_fetch)
    st = SimState()

    # Page 1: exactly 8 items rendered + split + next-page button
    m1 = _sim_msg(uid=uid)
    await mv_h.cb_trending(_sim_call("mv:trend", uid=uid, msg=m1), st)
    txt1 = m1.edit_text.await_args.args[0]
    kb1 = m1.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(kb1)
    cbs1 = {b.callback_data for r in kb1.inline_keyboard for b in r if b.callback_data}
    assert fake_fetch.await_args.kwargs["page"] == 1
    assert "صفحه" in txt1 and "1" in txt1
    assert {"mv:flt:k:m", "mv:flt:k:s", "mv:flt:k:a"}.issubset(cbs1)
    assert "mv:tr:2" in cbs1 and "mv:tr:0" not in cbs1
    rendered_titles = [b.callback_data for r in kb1.inline_keyboard for b in r if (b.callback_data or "").startswith("mv:t:")]
    assert len(rendered_titles) == 8

    # Page 2: offset moves by exactly 8, prev + next both available
    m2 = _sim_msg(uid=uid)
    await mv_h.cb_trending_page(_sim_call("mv:tr:2", uid=uid, msg=m2), st)
    kb2 = m2.edit_text.await_args.kwargs["reply_markup"]
    cbs2 = {b.callback_data for r in kb2.inline_keyboard for b in r if b.callback_data}
    assert fake_fetch.await_count == 1  # page 2 uses this user's stable snapshot
    assert "mv:tr:1" in cbs2 and "mv:tr:3" in cbs2

    # Filtered pagination keeps the active genre in the callback and advances offset correctly
    m3 = _sim_msg(uid=uid)
    await mv_h.cb_filter(_sim_call("mv:flt:g:scifi", uid=uid, msg=m3), st)
    await mv_h.cb_filter(_sim_call("mv:flt:apply", uid=uid, msg=m3), st)
    await mv_h.cb_trending_page(_sim_call("mv:tr:2", uid=uid, msg=m3), st)
    kb3 = m3.edit_text.await_args.kwargs["reply_markup"]
    cbs3 = {b.callback_data for r in kb3.inline_keyboard for b in r if b.callback_data}
    assert fake_fetch.await_args.kwargs["genre"] == "scifi"
    assert "mv:tr:3" in cbs3 and "mv:tr:1" in cbs3


@pytest.mark.asyncio
async def test_search_suggestions_tap_to_search_recovers_zero_results(isolated_db, monkeypatch):
    uid = 8850
    await db.pref_set(uid, "movie_version", "uncensored")
    monkeypatch.setattr(mv_s, "search_titles", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        mv_s,
        "suggest_search_queries",
        lambda raw_query="", **kw: [("💡 Interstellar", "Interstellar")],
    )

    m = _sim_msg("بین ستاره", uid=uid)
    await mv_h.receive_search_query(m)
    status = m.answer.return_value
    no_res_kb = status.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(no_res_kb)
    suggested = [
        b.callback_data
        for r in no_res_kb.inline_keyboard
        for b in r
        if (b.callback_data or "").startswith("mv:sg:")
    ]
    assert len(suggested) == 1

    dune = mv_s.TitleItem(
        slug="tt_15239678",
        imdb_id="tt15239678",
        title_en="Dune: Part Two",
        title_fa="تلماسه: بخش دو",
        kind="فیلم",
        year="2024",
        imdb_rating="8.6/10",
        sources=(),
    )
    monkeypatch.setattr(mv_s, "search_titles", AsyncMock(return_value=[dune]))
    call = _sim_call(suggested[0], uid=uid, msg=status)
    await mv_h.cb_search_suggestion(call)

    final_kb = status.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(final_kb)
    assert any(
        b.callback_data == "mv:t:tt_15239678" for r in final_kb.inline_keyboard for b in r
    )


@pytest.mark.asyncio
async def test_delivery_shows_single_best_source_and_change_source_button(isolated_db, monkeypatch):
    # Fixture sources simulate already-discovered releases from the named
    # portals; live portal disabling is covered by the dedicated policy tests.
    monkeypatch.setattr(mv_s, "DISABLED_DEFAULT_PORTALS", {})
    uid = 8860
    await db.pref_set(uid, "movie_version", "uncensored")
    movie = mv_s.TitleItem(
        slug="tt_0816693",
        imdb_id="tt0816693",
        title_en="Source Test",
        title_fa="تست منبع",
        kind="فیلم",
        year="2024",
        imdb_rating="8.1/10",
        seasons=(),
        sources=(
            mv_s.MediaSource(
                url="https://dl.uptvs.com/source_test_1080p.mp4",
                quality="1080p",
                audio_tag=mv_s.AUDIO_DUB,
                size_label="1.2 GB",
                size_bytes=int(1.2 * 1024 * 1024 * 1024),
                mirror="uptvs.com",
                page_url="https://www.uptvs.com/contents/source-test.html",
                censorship=mv_s.CENSORSHIP_CENSORED,
            ),
            mv_s.MediaSource(
                url="https://dl.zarinfilm.com/source_test_720p.mp4",
                quality="720p",
                audio_tag=mv_s.AUDIO_DUB,
                size_label="420 MB",
                size_bytes=420 * 1024 * 1024,
                mirror="zarinfilm.com",
                page_url="https://www.zarinfilm.com/film/tt0816693",
                censorship=mv_s.CENSORSHIP_UNCENSORED,
            ),
        ),
    )
    alternative = replace(movie.sources[1], mirror="digimoviez.com", url="https://dl.digimoviez.com/source_test_720p.mp4")
    movie = replace(movie, sources=(*movie.sources, alternative))
    await db.movie_cache_upsert(movie.to_cache_dict())

    m1 = _sim_msg(uid=uid)
    await mv_h.cb_episode_delivery(_sim_call("mv:e:tt_0816693:0:0", uid=uid, msg=m1))
    txt1 = m1.edit_text.await_args.args[0]
    kb1 = m1.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(kb1)
    # Single best portal is visible; the other portal is NOT dumped in the card.
    assert "زرین‌فیلم" in txt1
    assert "آپ‌تی‌وی" not in txt1
    src_btns = [
        b for r in kb1.inline_keyboard for b in r if (b.callback_data or "").startswith("mv:src:")
    ]
    assert len(src_btns) == 1
    assert src_btns[0].text.startswith("🔄 تغییر منبع")

    # On explicit request, the alternative source is shown instead.
    m2 = _sim_msg(uid=uid)
    await mv_h.cb_change_source(_sim_call(src_btns[0].callback_data, uid=uid, msg=m2))
    txt2 = m2.edit_text.await_args.args[0]
    _assert_neutral_inline(m2.edit_text.await_args.kwargs["reply_markup"])
    assert "دیجی‌موویز" in txt2 and "آپ‌تی‌وی" not in txt2
    assert "زرین‌فیلم" not in txt2


@pytest.mark.asyncio
async def test_search_falls_back_to_real_warm_pool_when_providers_are_slow(isolated_db, monkeypatch):
    warm = mv_s.TitleItem(
        slug="tt_7777777",
        imdb_id="tt7777777",
        title_en="Warmpoolia",
        title_fa="وارم‌پولیا",
        kind="فیلم",
        year="2025",
        imdb_rating="7.7/10",
        sources=(),
    )
    monkeypatch.setitem(mv_s._TRENDING_SWR_POOL, "items", [warm])
    monkeypatch.setitem(mv_s._TRENDING_SWR_POOL, "updated_at", float("inf"))

    empty = AsyncMock(return_value=[])
    monkeypatch.setattr(mv_s, "fetch_imdb_suggestions", empty)
    monkeypatch.setattr(mv_s, "fetch_tvmaze_search", empty)
    monkeypatch.setattr(mv_s, "search_persian_mirrors", empty)
    monkeypatch.setattr(mv_s, "fetch_jikan_anime", empty)

    hits = await mv_s.search_titles("Warmpoolia", limit=6)
    assert [h.imdb_id for h in hits] == ["tt7777777"]
    assert hits[0].title_fa == "وارم‌پولیا"

    # Repeat search is instant from cache and still real-data only.
    again = await mv_s.search_titles("Warmpoolia", limit=6)
    assert [h.imdb_id for h in again] == ["tt7777777"]


def test_trending_pool_merge_never_shrinks_on_partial_portal_failure():
    def _mk(imdb_id: str, title: str, kind: str) -> mv_s.TitleItem:
        return mv_s.TitleItem(
            slug=f"tt_{imdb_id[-4:]}",
            imdb_id=imdb_id,
            title_en=title,
            title_fa=title,
            kind=kind,
            year="2025",
            sources=(),
        )

    fresh = [_mk("tt0000011", "Fresh Film", "فیلم"), _mk("tt0000022", "Fresh Series", "سریال")]
    older = [_mk("tt0000022", "Fresh Series", "سریال"), _mk("tt0000033", "Old Anime", "انیمه")]

    merged = mv_s._merge_trending_pools(fresh, older)
    assert [x.imdb_id for x in merged] == ["tt0000011", "tt0000022", "tt0000033"]
    assert [x.kind for x in merged] == ["فیلم", "سریال", "انیمه"]
    assert len(mv_s.filter_titles(merged, kind="فیلم")) == 1
    assert len(mv_s.filter_titles(merged, kind="سریال")) == 1
    assert len(mv_s.filter_titles(merged, kind="انیمه")) == 1


def test_mirror_relevance_and_real_genre_inference():
    matching = {
        "title": "قاتل (فیلم اکشن ۲۰۲۴)",
        "year": "2024",
        "mirror": "www.zarinfilm.com",
        "audio_tag": "دوبله فارسی",
        "url": "https://www.zarinfilm.com/film/ghatel",
    }
    unrelated = {
        "title": "One Piece",
        "year": "",
        "mirror": "aniplus.my",
        "audio_tag": "زیرنویس فارسی",
        "url": "https://aniplus.my/anime/21",
    }
    assert mv_s._mirror_hit_matches_query(matching, "فیلم اکشن 2024") is True
    assert mv_s._mirror_hit_matches_query(unrelated, "فیلم اکشن 2024") is False
    # Anime portals must preserve the year filter instead of admitting unknown-year results.
    assert mv_s._mirror_hit_matches_query(unrelated, "انیمه 2024", prefer_anime=True) is False
    assert mv_s._mirror_hit_matches_query({**unrelated, "year": "2024"}, "انیمه 2024", prefer_anime=True) is True

    titles = mv_s.parse_portal_latest_to_titles([matching])
    assert len(titles) == 1
    assert titles[0].kind == "فیلم"
    assert titles[0].year == "2024"
    assert "اکشن" in titles[0].genres
    assert "اکشن" in mv_s.infer_genres_from_title("دانلود فیلم درام و اکشن")


@pytest.mark.asyncio
async def test_combined_filter_never_relabels_anime_as_movie(monkeypatch):
    anime_hit = {
        "title": "Dark Summoner to Dekiteiru",
        "year": "",
        "mirror": "aniplus.my",
        "audio_tag": "زیرنویس فارسی",
        "url": "https://aniplus.my/anime/7732",
    }
    real_movie = {
        "title": "قاتل (فیلم اکشن ۲۰۲۴)",
        "year": "2024",
        "mirror": "www.zarinfilm.com",
        "audio_tag": "دوبله فارسی",
        "url": "https://www.zarinfilm.com/film/ghatel",
    }
    monkeypatch.setattr(
        mv_s,
        "search_persian_mirrors",
        AsyncMock(return_value=[anime_hit, real_movie]),
    )
    monkeypatch.setattr(mv_s, "fetch_trending_page", AsyncMock(return_value=([], 0)))

    items, total = await mv_s.query_filtered_titles(
        kind="فیلم", genre="action", year_spec="e2024", censorship="uncensored", per_page=8
    )
    assert total == 1
    assert [i.title_fa for i in items] == ["قاتل (فیلم اکشن ۲۰۲۴)"]
    assert all(i.kind == "فیلم" for i in items)
    assert items[0].sources and items[0].sources[0].censorship == mv_s.CENSORSHIP_UNCENSORED


@pytest.mark.asyncio
async def test_persian_search_returns_real_wikipedia_title_when_providers_time_out(isolated_db, monkeypatch):
    monkeypatch.setattr(
        mv_s,
        "fetch_wikipedia_fa_langlink",
        AsyncMock(return_value=("میان‌ستاره‌ای", "Interstellar")),
    )
    monkeypatch.setattr(mv_s, "_translate_query_to_en", AsyncMock(return_value=""))
    empty = AsyncMock(return_value=[])
    monkeypatch.setattr(mv_s, "fetch_imdb_suggestions", empty)
    monkeypatch.setattr(mv_s, "fetch_tvmaze_search", empty)
    monkeypatch.setattr(mv_s, "search_persian_mirrors", empty)
    monkeypatch.setattr(mv_s, "fetch_jikan_anime", empty)

    hits = await mv_s.search_titles("عنوان کهکشان دور", limit=6)
    assert len(hits) == 1
    assert hits[0].title_fa == "میان‌ستاره‌ای"
    assert hits[0].title_en == "Interstellar"
    assert hits[0].sources == ()
    assert hits[0].slug


@pytest.mark.asyncio
async def test_wikipedia_langlink_falls_back_to_light_rest_search(monkeypatch):
    async def fake_fetch_json(url, **kw):
        if "rest.php/v1/search/page" in url:
            return {
                "pages": [
                    {"title": "میان‌ستاره‌ای (فیلم)", "description": "فیلمی آمریکایی از کریستوفر نولان"},
                    {"title": "میان‌ستاره‌ای", "description": "صفحه ابهام‌زدایی"},
                ]
            }
        return None

    monkeypatch.setattr(mv_s, "_fetch_json", fake_fetch_json)
    mv_s._FA_EN_TITLE_CACHE.clear()
    title_fa, en = await mv_s.fetch_wikipedia_fa_langlink("میان‌ستاره‌ای")
    assert title_fa == "میان‌ستاره‌ای"
    assert en == ""


def test_release_identity_rejects_conflicting_id_year_sequel_and_partial_title():
    movie = mv_s.TitleItem("tt_0816692", "Interstellar", "میان‌ستاره‌ای", imdb_id="tt0816692", year="2014")
    assert mv_s._matches_title(movie, {"title_en": "Interstellar", "year": "2014"})
    assert not mv_s._matches_title(movie, {"title_en": "Interstellar", "imdb_id": "tt9999999"})
    assert not mv_s._matches_title(movie, {"title_en": "Interstellar", "year": "2025"})
    assert not mv_s._matches_title(movie, {"title_en": "Interstellar: Nolan's Odyssey"})
    assert not mv_s._matches_title(movie, {"title_en": "Gundam", "imdb_id": movie.imdb_id})
    assert not mv_s._mirror_hit_matches_query({"title": "Mobile Suit Gundam", "url": "https://example.org/gundam"}, "میان ستاره ای")


def test_uptvs_card_title_uses_heading_identity_instead_of_badges_and_genres():
    page = '''<html><body><a href="/contents/download-film-the-interstellar-2014.html" title="فیلم میان ستاره ای">
      <span>دوبله فارسی 2014 8.6 /10</span><h3>فیلم میان ستاره ای</h3><span>ماجراجویی 2014</span>
      </a></body></html>'''
    hit = mv_s.parse_persian_search_results_html(page, "https://www.uptvs.com")[0]
    item = mv_s.TitleItem("tt_0816692", "Interstellar", "", imdb_id="tt0816692", year="2014")
    assert hit["title"] == "فیلم میان ستاره ای"
    assert mv_s._matches_title(item, hit)


def test_iranian_uptvs_cards_use_original_heading_names_and_ignore_marketing_slugs():
    page = '''<a title="فیلم ماهی و گربه" href="/contents/download-full-movie-hd-quality-fish-and-cat-free.html">
      <h3>فیلم ماهی و گربه</h3><span>Fish and Cat 2013</span></a>
      <a title="فیلم شیش و بش" href="/contents/download-shish-o-besh-movie-uptv.html">
      <h3>فیلم شیش و بش</h3></a>'''
    hits = mv_s.parse_persian_search_results_html(page, "https://www.uptvs.com/category/irani")
    assert [hit["title_en"] for hit in hits] == ["Fish and Cat", ""]
    assert all(hit["genres"] == "ایرانی" for hit in hits)


def test_detail_parser_ignores_related_episode_links_and_related_imdb_ids():
    page = '''<html><head><link rel="canonical" href="https://example.org/film/tt0816692"></head><body>
    <aside><a href="https://imdb.com/title/tt9999999">Gundam</a>
      <h2>Season 1</h2><a href="https://cdn.example.org/Gundam.S01E01.720p.mp4">Episode 1</a></aside>
    <article><h1>دانلود فیلم Interstellar 2014</h1>
      <a href="https://cdn.example.org/Interstellar.2014.720p.mp4">720p</a></article>
    </body></html>'''
    parsed = mv_s.parse_persian_movie_page_html(page, "https://example.org/film/tt0816692")
    assert parsed["imdb_id"] == "tt0816692"
    assert parsed["seasons"] == ()
    assert [s.url for s in parsed["sources"]] == ["https://cdn.example.org/Interstellar.2014.720p.mp4"]


@pytest.mark.asyncio
async def test_enrichment_never_attaches_unrelated_gundam_search_or_redirect(monkeypatch):
    movie = mv_s.TitleItem("tt_0816692", "Interstellar", "میان‌ستاره‌ای", imdb_id="tt0816692", year="2014", plot_fa="داستان فیلم")
    monkeypatch.setattr(mv_s, "_HTTP_TTL_CACHE", {})
    monkeypatch.setattr(mv_s, "search_persian_mirrors", AsyncMock(return_value=[
        {"title_en": "Mobile Suit Gundam", "url": "https://portal.example.org/gundam"},
        {"title_en": "Interstellar", "year": "2014", "url": "https://portal.example.org/interstellar"},
    ]))
    fetch = AsyncMock(return_value='''<html><body><h1>Mobile Suit Gundam 2025</h1>
        <a href="https://imdb.com/title/tt9999999">IMDb</a>
        <a href="https://cdn.example.org/Gundam.S01E01.720p.mp4">Episode 1</a></body></html>''')
    monkeypatch.setattr(mv_s, "_fetch_html", fetch)
    result = await mv_s.enrich_title(movie, censorship="censored")
    assert result.sources == () and result.seasons == () and result.kind == "فیلم"
    assert result.imdb_id == movie.imdb_id and result.title_en == "Interstellar"
    assert all("gundam" not in call.args[0] for call in fetch.await_args_list)


@pytest.mark.asyncio
async def test_detail_cache_isolated_per_title_and_returns_independent_source_lists(monkeypatch):
    monkeypatch.setattr(mv_s, "_HTTP_TTL_CACHE", {})
    movie = mv_s.TitleItem("tt_0816692", "Interstellar", "", imdb_id="tt0816692", year="2014")
    other = mv_s.TitleItem("tt_9999999", "Gundam", "", imdb_id="tt9999999", year="2025")
    page_url = "https://portal.example.org/movie"
    monkeypatch.setattr(mv_s, "_fetch_html", AsyncMock(return_value='''<html><body><h1>Interstellar 2014</h1>
        <a href="https://imdb.com/title/tt0816692">IMDb</a>
        <a href="https://cdn.example.org/Interstellar.2014.720p.mp4">720p</a></body></html>'''))
    good, rejected = await asyncio.gather(
        mv_s._fetch_and_parse_mirror_page(page_url, expected=movie),
        mv_s._fetch_and_parse_mirror_page(page_url, expected=other),
    )
    assert good and rejected is None
    assert good["sources"][0].title_key == mv_s._title_cache_key(movie)
    good["sources"].clear()
    again = await mv_s._fetch_and_parse_mirror_page(page_url, expected=movie)
    assert len(again["sources"]) == 1


@pytest.mark.asyncio
async def test_wrong_title_cannot_win_source_race_or_poison_title_cache(monkeypatch):
    monkeypatch.setattr(mv_s, "_HTTP_TTL_CACHE", {})
    monkeypatch.setattr(mv_s, "get_persian_mirrors", lambda **kwargs: ("https://fast.example.org", "https://correct.example.org"))
    async def fetch(url, **kwargs):
        if "correct." in url:
            await asyncio.sleep(.2)
        return "page"
    def parse(page, base):
        return [{"title_en": "Interstellar: Nolan's Odyssey" if "fast." in base else "Interstellar", "url": base + "/movie"}]
    monkeypatch.setattr(mv_s, "_fetch_html", fetch)
    monkeypatch.setattr(mv_s, "parse_persian_search_results_html", parse)
    movie = mv_s.TitleItem("tt_0816692", "Interstellar", "", imdb_id="tt0816692")
    hits = await mv_s.search_persian_mirrors("Interstellar", expected=movie, race_deadline_s=.5)
    assert [h["url"] for h in hits] == ["https://correct.example.org/movie"]
    sequel = replace(movie, imdb_id="tt4172224", title_en="Interstellar: Nolan's Odyssey")
    assert await mv_s.search_persian_mirrors("Interstellar", expected=sequel, race_deadline_s=.5) != hits


def test_movie_delivery_requires_exact_episode_and_bound_cached_title():
    episode = mv_s.MediaSource("https://cdn.example.org/Gundam.S01E01.720p.mp4", season=1, episode=1)
    movie = mv_s.TitleItem("tt_0816692", "Interstellar", "", imdb_id="tt0816692", sources=(episode,))
    assert mv_s.select_episode_sources(movie, 0, 0) == []
    series = replace(movie, kind="سریال", seasons=(2,))
    assert mv_s.select_episode_sources(series, 1, 2) == []
    assert mv_s.select_episode_sources(series, 0, 0) == []
    wrong_episode = replace(episode, url="https://cdn.example.org/Interstellar.S01E02.720p.mp4")
    assert mv_s.select_episode_sources(replace(series, sources=(wrong_episode,)), 1, 1) == []
    legacy = {**movie.to_cache_dict(), "sources": [episode.to_dict()]}
    legacy["sources"][0].pop("title_key")
    assert mv_s.TitleItem.from_cache_dict(legacy).sources == ()
    wrong = replace(episode, title_key="imdb:tt9999999")
    assert mv_s.TitleItem.from_cache_dict(replace(movie, sources=(wrong,)).to_cache_dict()).sources == ()


@pytest.mark.parametrize("portal", ["zarfilm.com", "www.zarinfilm.com", "digimoviez.com"])
def test_public_download_buttons_exclude_paid_rows_related_titles_and_trailers(portal):
    page = '''<html><body><main><h1>دانلود فیلم Interstellar 2014</h1>
      <a href="https://imdb.com/title/tt0816692/">IMDb 8.7/10</a>
      <button data-download-url="https://cdn.example.org/Interstellar.2014.720p.mp4">دانلود 720p</button>
      <div class="vip_row"><a data-url="https://cdn.example.org/Interstellar.2014.1080p.mp4" href="#">اشتراک</a></div>
      <a href="https://cdn.example.org/Interstellar.2014.Trailer.mp4">تریلر</a>
      <div class="single-tab-related_content"><h2>Other 2025</h2>
        <a href="https://cdn.example.org/Other.2025.720p.mp4">720p</a></div>
    </main></body></html>'''
    parsed = mv_s.parse_persian_movie_page_html(page, f"https://{portal}/interstellar-2014/")
    assert [s.url for s in parsed["sources"]] == ["https://cdn.example.org/Interstellar.2014.720p.mp4"]
    assert parsed["access_status"] == "public_links"


@pytest.mark.parametrize("portal", ["zarfilm.com", "www.zarinfilm.com", "digimoviez.com"])
def test_public_data_links_work_with_javascript_controls_and_deep_gates_stay_closed(portal):
    page = '''<main><h1>دانلود فیلم Interstellar 2014</h1>
      <a href="javascript:void(0)" data-download="https://cdn.example.org/Interstellar.2014.480p.mp4">دانلود</a>
      <div class="download-gate"><div><div><div><div><div><div>
        <a data-url="https://cdn.example.org/Interstellar.2014.720p.mp4">اشتراک</a>
      </div></div></div></div></div></div></div>
      <a href="/login/?url=https%3A%2F%2Fcdn.example.org%2FInterstellar.2014.1080p.mp4">ورود</a>
    </main>'''
    parsed = mv_s.parse_persian_movie_page_html(page, f"https://{portal}/interstellar-2014/")
    assert [source.url for source in parsed["sources"]] == ["https://cdn.example.org/Interstellar.2014.480p.mp4"]


def test_named_episodes_in_one_group_keep_their_own_identity_and_conflicting_seasons_are_rejected():
    page = '''<h1>سریال Example</h1><h3>فصل اول</h3><div class="episode-download-group">
      <a href="https://cdn.example.org/Example.S01E01.720p.mp4">قسمت ۱</a>
      <a href="https://cdn.example.org/Example.S01E02.720p.mp4">قسمت ۲</a>
      <a href="https://cdn.example.org/opaque.mp4">دانلود</a></div>
      <a href="https://cdn.example.org/Example.S01E03.720p.mp4">فصل دوم قسمت ۳</a>'''
    parsed = mv_s.parse_persian_movie_page_html(page, "https://www.uptvs.com/contents/example.html")
    assert {(source.season, source.episode) for source in parsed["sources"]} == {(1, 1), (1, 2)}


def test_iranian_episode_detail_title_ignores_episode_prefix_and_release_labels():
    page = '<h1>دانلود قسمت دهم سریال نیم رخ 1080p BluRay</h1>'
    parsed = mv_s.parse_persian_movie_page_html(page, "https://www.doostihaa.com/nim-rokh.html")
    assert parsed["title_fa"] == "نیم رخ" and parsed["title_en"] == ""
    item = mv_s.TitleItem("nim", "", "نیم رخ", kind="سریال")
    assert mv_s._matches_title(item, parsed)
    movie = mv_s.parse_persian_movie_page_html('<h1>دانلود فیلم علت مرگ نامعلوم با کیفیت عالی BluRay</h1>')
    assert movie["title_fa"] == "علت مرگ نامعلوم" and movie["title_en"] == ""


def test_opaque_episode_links_do_not_inherit_their_neighbours_and_missing_seasons_stay_numbered():
    page = '''<html><body><h1>دانلود سریال Example</h1><h3>فصل ۳</h3><ul>
      <li>قسمت ۱ <a href="https://cdn.example.org/1234.mp4">720p</a></li>
      <li>قسمت ۲ <a href="https://cdn.example.org/5678.mp4">720p</a></li>
      <li><a href="https://cdn.example.org/Example.S03E03.720p.mp4">قسمت ۴</a></li>
    </ul></body></html>'''
    parsed = mv_s.parse_persian_movie_page_html(page, "https://www.uptvs.com/contents/example.html")
    assert {(s.season, s.episode) for s in parsed["sources"]} == {(3, 1), (3, 2)}
    assert parsed["seasons"] == (0, 0, 2)
    item = mv_s.TitleItem("show", "Example", "", kind="سریال", seasons=parsed["seasons"], sources=tuple(parsed["sources"]))
    restored = mv_s.TitleItem.from_cache_dict(item.to_cache_dict())
    assert restored.seasons == (0, 0, 2)
    assert not mv_s.select_episode_sources(restored, 1, 1)
    assert len(mv_s.select_episode_sources(restored, 3, 2)) == 1


def test_same_named_remakes_and_movie_series_do_not_share_identity():
    source = mv_s.MediaSource("https://cdn.example.org/Example.2024.720p.mp4")
    item = mv_s.TitleItem("movie", "Example", "", year="2014", sources=(source,))
    assert mv_s.select_episode_sources(item, 0, 0) == []
    hits = [{"title_fa": "وحشی", "kind": kind, "url": f"https://www.doostihaa.com/{index}.html"}
            for index, kind in enumerate(("فیلم", "سریال"))]
    assert len({x.slug for x in mv_s.parse_portal_latest_to_titles(hits)}) == 2


def test_release_filename_without_quality_or_year_still_cannot_change_titles():
    item = mv_s.TitleItem("movie", "Interstellar", "", imdb_id="tt0816692")
    assert not mv_s.select_episode_sources(replace(item, sources=(mv_s.MediaSource("https://cdn.example.org/Gundam.mp4"),)), 0, 0)
    assert mv_s.select_episode_sources(replace(item, sources=(mv_s.MediaSource("https://cdn.example.org/Interstellar.mp4"),)), 0, 0)
    assert not mv_s._source_matches_title(mv_s.MediaSource("https://cdn.example.org/tt0816692.tt9999999.mp4"), item)
    episode = mv_s.MediaSource("https://cdn.example.org/Interstellar.E01.720p.mp4", season=1, episode=1)
    assert mv_s.select_episode_sources(replace(item, kind="سریال", seasons=(1,), sources=(episode,)), 1, 1)


def test_tvmaze_title_binding_survives_metadata_cache_without_an_imdb_id():
    item = mv_s.TitleItem("tvm_123", "Example", "", tvmaze_id=123, kind="سریال", seasons=(1,), sources=(
        mv_s.MediaSource("https://cdn.example.org/Example.S01E01.720p.mp4", season=1, episode=1),))
    restored = mv_s.TitleItem.from_cache_dict(item.to_cache_dict())
    assert len(mv_s.select_episode_sources(restored, 1, 1)) == 1


def test_uptvs_live_card_layout_binds_opaque_cdn_ids_to_their_own_episode():
    page = '''<html><body><h1>سریال شهرزاد Shahrzad</h1>
      <div class="panel"><div class="card"><div class="card-content">
        <div><p>فصل اول قسمت 01</p></div><div class="links">
          <a href="https://upera.uptv.ir/852324-0-720.mp4?ref=7xk">دانلود 720p</a>
        </div></div></div>
      <div class="card"><div class="card-content"><div><p>فصل سوم قسمت 02</p></div><div class="links">
        <a href="https://upera.uptv.ir/999999-0-720.mp4?ref=7xk">دانلود 720p</a>
      </div></div></div></div></body></html>'''
    parsed = mv_s.parse_persian_movie_page_html(page, "https://www.uptvs.com/contents/shahrzad.html")
    assert {(s.season, s.episode) for s in parsed["sources"]} == {(1, 1), (3, 2)}
    assert parsed["seasons"] == (1, 0, 2)


def test_iranian_series_compact_cards_and_translated_foreign_titles():
    page = '''<article class="dst-post-card type-series_iranian"><h2><a href="/shahrzad.html">شهرزاد</a></h2>
      <span>🇮🇷 ایران</span><a class="dst-mapt-link" data-full-title="شهرزاد" href="/shahrzad.html">شهرزاد</a></article>
      <article class="dst-post-card type-movie_foreign"><h2><a href="/interstellar.html">میان ستاره ای</a></h2></article>'''
    hits = mv_s.parse_doostihaa_search_html(page)
    assert hits[0]["kind"] == "سریال" and hits[0]["genres"] == "ایرانی"
    titles = mv_s.parse_portal_latest_to_titles(hits)
    assert [x.title_fa for x in mv_s.filter_titles(titles, genre="iranian")] == ["شهرزاد"]


@pytest.mark.asyncio
async def test_iranian_filter_uses_actual_category_urls_and_keeps_version_choice(monkeypatch):
    monkeypatch.setattr(mv_s, "_HTTP_TTL_CACHE", {})
    urls = []
    async def fetch(url, **kwargs):
        urls.append(url)
        if "uptvs" in url:
            return '<a href="/contents/a.html" title="سریال شهرزاد"><h3>شهرزاد</h3></a>'
        return '<article class="dst-post-card type-movie_iranian"><h2><a href="/film.html">فیلم ایرانی تست</a></h2></article>'
    monkeypatch.setattr(mv_s, "_fetch_html", fetch)
    series, count = await mv_s.query_filtered_titles(genre="iranian", kind="سریال", censorship="censored")
    assert count == 1 and series[0].kind == "سریال"
    assert "https://www.uptvs.com/category/irani" in urls
    assert "https://www.doostihaa.com/topics/iranian-movies" in urls
    assert await mv_s.query_filtered_titles(genre="iranian", censorship="uncensored") == ([], 0)


@pytest.mark.asyncio
async def test_learning_imdb_identity_does_not_orphan_verified_title_sources(monkeypatch):
    item = mv_s.TitleItem("name_only", "Example", "", year="2014", plot_fa="داستان", sources=(
        mv_s.MediaSource("", page_url="https://portal.example.org/example"),))
    parsed = {"title_en": "Example", "year": "2014", "imdb_id": "tt1234567", "sources": [
        mv_s.MediaSource("https://cdn.example.org/Example.2014.720p.mp4")]}
    monkeypatch.setattr(mv_s, "_fetch_and_parse_mirror_pages", AsyncMock(return_value=[parsed]))
    monkeypatch.setattr(mv_s, "fetch_wikipedia_fa", AsyncMock(return_value=("", "", "")))
    enriched = await mv_s.enrich_title(item)
    restored = mv_s.TitleItem.from_cache_dict(enriched.to_cache_dict())
    assert restored.imdb_id == "tt1234567" and len(mv_s.select_episode_sources(restored, 0, 0)) == 1


def test_zardfilm_public_cards_exclude_navigation_and_keep_unknown_version():
    page = '''<a href="/series/">تمامی سریال‌ها</a><article class="zc zc--series">
      <h4 class="zc-title"><a href="/movie/nim-rokh-series/"><span class="zc-fa">نیم رخ</span></a></h4>
      <div class="zc-facts"><span>۱۴۰۴</span><span class="zc-country">ایران</span></div></article>'''
    hits = mv_s.parse_persian_search_results_html(page, "https://zardfilm.in")
    assert len(hits) == 1 and hits[0]["kind"] == "سریال" and hits[0]["year"] == "1404"
    assert hits[0]["censorship"] == "" and hits[0]["genres"] == "ایرانی"


def test_trailer_matching_rejects_sequels_reactions_and_wrong_seasons():
    from modules.movies import trailers
    movie = mv_s.TitleItem("movie", "Interstellar", "", year="2014")
    assert trailers.matches_trailer(movie, "Interstellar (2014) | Original Theatrical Trailer 1")
    assert not trailers.matches_trailer(movie, "Interstellar: Nolan's Odyssey Official Trailer")
    assert not trailers.matches_trailer(movie, "Interstellar Trailer Reaction")
    series = replace(movie, title_en="Severance", kind="سریال", seasons=(9, 10))
    assert trailers.matches_trailer(series, "Severance Season 2 Official Trailer", 2)
    assert not trailers.matches_trailer(series, "Severance Season 1 Official Trailer", 2)
    assert not trailers.matches_trailer(series, "Severance Official Trailer", 2)
    assert trailers.matches_trailer(series, "SEVERANCE Staffel 2 Trailer German Deutsch (2025) Apple TV+", 2)
    assert not trailers.matches_trailer(series, "SEVERANCE Staffel 1 Trailer German Deutsch", 2)
    assert trailers.matches_trailer(movie, "Exklusiv: INTERSTELLAR Extended Trailer 2 Deutsch German | 2014 Movie [HD]")


@pytest.mark.asyncio
async def test_kitsu_rejects_other_installments(monkeypatch):
    from modules.movies import trailers
    item = mv_s.TitleItem('a', 'Attack on Titan', '', kind='انیمه')
    monkeypatch.setattr(mv_s, "_fetch_json", AsyncMock(return_value={"data": [
        {'attributes': {'titles': {'en': 'Attack on Titan Season 2'}, 'youtubeVideoId': 'x7uLutVRBfI'}},
        {'attributes': {'titles': {'en': 'Attack on Titan'}, 'youtubeVideoId': 'VQGCKyvzIM4'}},
    ]}))
    assert [candidate.url for candidate in await trailers._anime(item, 0, 'Kitsu')] == ["https://www.youtube.com/watch?v=VQGCKyvzIM4"]


@pytest.mark.asyncio
async def test_official_youtube_search_keeps_the_exact_anime_and_rejects_unverified_channels(monkeypatch):
    import json
    from modules.movies import trailers
    item = mv_s.TitleItem("anime", "Demon Slayer: Kimetsu no Yaiba", "", kind="انیمه", seasons=(26,))
    rows = [
        {"id": "x7uLutVRBfI", "title": "Demon Slayer: Kimetsu no Yaiba Infinity Castle | MAIN TRAILER",
         "channel": "Sony Pictures Entertainment", "channel_is_verified": True},
        {"id": "VQGCKyvzIM4", "title": "Demon Slayer: Kimetsu no Yaiba Trailer 1",
         "channel": "Aniplex USA", "channel_is_verified": True, "duration": 180},
        {"id": "gxM1j64w4fk", "title": "Demon Slayer: Kimetsu no Yaiba Official English Dub Trailer",
         "channel": "Aniplex USA", "channel_is_verified": False},
    ]
    monkeypatch.setattr(trailers, "run_cmd", AsyncMock(return_value=(0, json.dumps({"entries": rows}), "")))
    assert [c.url for c in await trailers._youtube_search(item, 0)] == ["https://www.youtube.com/watch?v=VQGCKyvzIM4"]


@pytest.mark.asyncio
async def test_trailer_search_refines_original_year_when_sequels_fill_first_results(monkeypatch):
    import json
    from modules.movies import trailers
    item = mv_s.TitleItem("anime", "Demon Slayer: Kimetsu no Yaiba", "", kind="انیمه", year="2019", seasons=(26,))
    sequel = {"id": "x7uLutVRBfI", "title": item.title_en + " Infinity Castle | MAIN TRAILER",
              "channel": "Sony Pictures Entertainment", "channel_is_verified": True}
    original = {"id": "VQGCKyvzIM4", "title": item.title_en + " Trailer 1", "channel": "Aniplex USA", "channel_is_verified": True}
    command = AsyncMock(side_effect=[(0, json.dumps({"entries": [sequel]}), ""), (0, json.dumps({"entries": [original]}), "")])
    monkeypatch.setattr(trailers, "run_cmd", command)
    assert len(await trailers._youtube_search(item, 0)) == 1
    assert "2019" in command.await_args_list[1].args[0][-1]


@pytest.mark.asyncio
async def test_jikan_conflicting_mal_identity_cannot_supply_trailers(monkeypatch):
    from modules.movies import trailers
    item = mv_s.TitleItem("mal_16498", "Attack on Titan", "", kind="انیمه", seasons=(25,))
    monkeypatch.setattr(mv_s, "_fetch_json", AsyncMock(return_value={"data": {
        "mal_id": 99999, "title": "Attack on Titan", "trailer": {"youtube_id": "VQGCKyvzIM4"},
    }}))
    assert await trailers._jikan(item, 0) == []


@pytest.mark.asyncio
async def test_trailer_buttons_send_actual_video_without_changing_watched_history(isolated_db, monkeypatch):
    from modules.movies import trailers
    uid = 9122
    item = mv_s.TitleItem("tt_0816692", "Interstellar", "میان ستاره ای", imdb_id="tt0816692", year="2014")
    await db.movie_cache_upsert(item.to_cache_dict())
    kb = mv_h._title_detail_kb(item, following=False, watched_set=set(), likes=0, dislikes=0, user_vote=0)
    assert any(b.text == "🎬 تریلر" and b.callback_data == f"mv:tr:{item.slug}:0" for row in kb.inline_keyboard for b in row)
    _assert_neutral_inline(kb)
    async def fetch(item, directory, **kwargs):
        path = directory / "trailer.mp4"
        path.write_bytes(b"actual test video bytes")
        return trailers.TrailerFile(path, "YouTube", 480, 90)
    monkeypatch.setattr(trailers, "fetch_trailer", fetch)
    sender = AsyncMock(return_value=("trailer_file_id", "video"))
    monkeypatch.setattr(mv_h, "send_path", sender)
    msg = _sim_msg(uid=uid)
    await mv_h.router.callback_query.trigger(_sim_call(f"mv:tr:{item.slug}:0", uid=uid, msg=msg))
    assert sender.await_count == 1 and sender.await_args.kwargs["kind"] == "video"
    assert isinstance(sender.await_args.args[1], Path) and sender.await_args.kwargs["allow_split"] is False
    assert not await db.movie_watched_set(uid, item.slug)
    series = replace(item, kind="سریال", seasons=(2, 3))
    kb = mv_h._season_episodes_kb(series, 2, 1, set())
    assert any(b.callback_data == f"mv:tr:{item.slug}:2" for row in kb.inline_keyboard for b in row)
    assert all(b.url is None for row in kb.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_background_timeout_keeps_diagnostics_without_startup_warning(monkeypatch, caplog):
    import logging
    monkeypatch.setattr(mv_s, "_PROVIDER_FAILURES", {})
    async def failed_pool(**kwargs):
        await asyncio.sleep(0)
        mv_s._record_provider_failure("https://portal.example.org", "TimeoutError: bounded warmup")
        return []
    monkeypatch.setattr(mv_s, "_build_fresh_trending_pool", failed_pool)
    with caplog.at_level(logging.WARNING, logger="chanteh.movies"):
        assert await mv_s.warm_trending_once(background=True) == 0
    assert "bounded warmup" in mv_s.provider_failures()["portal.example.org"]["reason"]
    assert not caplog.records
    assert mv_s._BACKGROUND_FETCH.get() is False


@pytest.mark.asyncio
async def test_startup_warmup_yields_before_network_and_cancels_cleanly(monkeypatch):
    from modules.movies import runtime
    restored = AsyncMock(return_value=1)
    warm = AsyncMock(return_value=0)
    monkeypatch.setattr(runtime, "restore_trending", restored)
    monkeypatch.setattr(mv_s, "warm_trending_once", warm)
    task = asyncio.create_task(runtime.trending_warmer_loop(startup_delay_s=10))
    await asyncio.sleep(0)
    restored.assert_awaited_once()
    warm.assert_not_awaited()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_now_watching_toggle_list_remove_roundtrip(isolated_db):
    uid = 8950
    series = mv_s.TitleItem(
        slug="tt_0903747",
        imdb_id="tt0903747",
        title_en="Breaking Bad",
        title_fa="بریکینگ بد",
        kind="سریال",
        year="2008",
        seasons=(2, 2),
    )
    await db.movie_cache_upsert(series.to_cache_dict())
    await db.movie_mark_watched(uid, "tt_0903747", 1, 1, quality="720p")

    # Add via the title-card toggle -> saves next unwatched position (S1E2).
    m_add = _sim_msg(uid=uid)
    await mv_h.cb_toggle_now_watching(_sim_call("mv:now:tt_0903747", uid=uid, msg=m_add))
    saved = await db.movie_watching_get(uid, item_key="tt_0903747")
    assert saved is not None
    assert (saved["season"], saved["episode"]) == (1, 2)

    # List view shows the saved title and position.
    m_list = _sim_msg(uid=uid)
    await mv_h.cb_now_watching_list(_sim_call("mv:watching", uid=uid, msg=m_list))
    list_kb = m_list.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(list_kb)
    cbs = {b.callback_data for r in list_kb.inline_keyboard for b in r if b.callback_data}
    assert f"mv:nwi:{saved['id']}" in cbs

    # Item view -> continue watching jumps to the saved episode delivery.
    m_item = _sim_msg(uid=uid)
    await mv_h.cb_now_watching_item(_sim_call(f"mv:nwi:{saved['id']}", uid=uid, msg=m_item))
    item_kb = m_item.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(item_kb)
    item_cbs = {b.callback_data for r in item_kb.inline_keyboard for b in r if b.callback_data}
    assert "mv:e:tt_0903747:1:2" in item_cbs
    assert f"mv:nwrm:{saved['id']}" in item_cbs

    # Remove via the item's remove button -> list is empty again.
    m_rm = _sim_msg(uid=uid)
    await mv_h.cb_now_watching_remove(_sim_call(f"mv:nwrm:{saved['id']}", uid=uid, msg=m_rm))
    assert await db.movie_watching_get(uid, item_key="tt_0903747") is None
    assert await db.movie_watching_list(uid) == []

    # Toggling from the title card twice is a clean add/remove round-trip.
    m_t1 = _sim_msg(uid=uid)
    await mv_h.cb_toggle_now_watching(_sim_call("mv:now:tt_0903747", uid=uid, msg=m_t1))
    assert await db.movie_watching_get(uid, item_key="tt_0903747") is not None
    m_t2 = _sim_msg(uid=uid)
    await mv_h.cb_toggle_now_watching(_sim_call("mv:now:tt_0903747", uid=uid, msg=m_t2))
    assert await db.movie_watching_get(uid, item_key="tt_0903747") is None

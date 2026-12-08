"""Tests for the «🎬 فیلم و سریال» (modules/movies) clickable UI prototype & invariants."""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main
from core import keyboards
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


def _sim_msg(text: str | None = None, uid: int = 9101):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(
        text=text,
        caption=None,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(),
        answer=AsyncMock(return_value=status),
        edit_text=AsyncMock(),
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


@pytest.mark.asyncio
async def test_movies_entry_menu_exact_4_buttons_and_dispatcher_mount():
    dp = main.build_dispatcher()
    assert "movies" in {r.name for r in dp.sub_routers}
    assert keyboards.BTN_MOVIES not in keyboards.COMING_SOON_MAIN_BTNS

    st = SimState()
    m = _sim_msg(mv_h.LABEL, uid=9100)
    await mv_h.open_tool(m, st)
    assert await st.get_state() == mv_h.MoviesSG.menu.state

    txt = m.answer.await_args.args[0]
    assert "<blockquote>" in txt and txt.count("<blockquote>") == txt.count("</blockquote>")
    rm = m.answer.await_args.kwargs["reply_markup"]
    _assert_strict_reply_colors(rm)
    flat = [btn.text for row in rm.keyboard for btn in row]
    assert flat == [
        mv_h.BTN_SEARCH,
        mv_h.BTN_REQUEST,
        mv_h.BTN_FOLLOW,
        mv_h.BTN_WATCHED,
        keyboards.BTN_PREV,
        keyboards.BTN_BACK,
    ]


@pytest.mark.asyncio
async def test_movies_search_seasons_trailer_episodes_quality_and_watch_history():
    uid = 9102
    mv_s.reset_user_state(uid)
    st = SimState()

    # 1. Enter Search
    m_s = _sim_msg(mv_h.BTN_SEARCH, uid=uid)
    await mv_h.pick_search(m_s, st)
    assert await st.get_state() == mv_h.MoviesSG.search.state

    # 2. Search "اتک آن تایتان"
    m_q = _sim_msg("اتک آن تایتان", uid=uid)
    await mv_h.receive_search_query(m_q)
    res_kb = m_q.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(res_kb)
    assert any(b.callback_data == "mv:t:aot" for r in res_kb.inline_keyboard for b in r)

    # 3. Title detail -> 4 seasons + trailer + follow toggle
    msg_card = _sim_msg(uid=uid)
    await mv_h.cb_title_detail(_sim_call("mv:t:aot", uid=uid, msg=msg_card))
    detail_kb = msg_card.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(detail_kb)
    cbs = {b.callback_data for r in detail_kb.inline_keyboard for b in r}
    assert {"mv:s:aot:1:1", "mv:s:aot:4:1", "mv:tr:aot:0", "mv:f:aot", "mv:home"}.issubset(cbs)

    # 4. Title Trailer preview
    await mv_h.cb_trailer_preview(_sim_call("mv:tr:aot:0", uid=uid, msg=msg_card))
    assert "تریلر" in msg_card.edit_text.await_args.args[0]
    _assert_neutral_inline(msg_card.edit_text.await_args.kwargs["reply_markup"])

    # 5. Season 1 -> episodes (page 1 & page 2) + season trailer
    await mv_h.cb_season_episodes(_sim_call("mv:s:aot:1:1", uid=uid, msg=msg_card))
    s1_kb = msg_card.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(s1_kb)
    s1_cbs = {b.callback_data for r in s1_kb.inline_keyboard for b in r}
    assert "mv:tr:aot:1" in s1_cbs and "mv:e:aot:1:1" in s1_cbs and "mv:s:aot:1:2" in s1_cbs

    await mv_h.cb_season_episodes(_sim_call("mv:s:aot:1:2", uid=uid, msg=msg_card))
    s1p2_cbs = {b.callback_data for r in msg_card.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in r}
    assert "mv:e:aot:1:16" in s1p2_cbs

    # 6. Episode 2 -> Quality selector (480p / 720p / 1080p)
    await mv_h.cb_episode_qualities(_sim_call("mv:e:aot:1:2", uid=uid, msg=msg_card))
    q_kb = msg_card.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(q_kb)
    q_cbs = {b.callback_data for r in q_kb.inline_keyboard for b in r}
    assert {"mv:q:aot:1:2:480p", "mv:q:aot:1:2:720p", "mv:q:aot:1:2:1080p"}.issubset(q_cbs)

    # 7. Select 720p -> delivery preview + watch_history updated
    await mv_h.cb_quality_delivery_preview(_sim_call("mv:q:aot:1:2:720p", uid=uid, msg=msg_card))
    deliv_txt = msg_card.edit_text.await_args.args[0]
    assert "آماده‌سازی نسخه نمایشی" in deliv_txt and "720p" in deliv_txt
    _assert_neutral_inline(msg_card.edit_text.await_args.kwargs["reply_markup"])
    latest = mv_s.get_watch_history(uid)[0]
    assert latest.slug == "aot" and latest.season == 1 and latest.episode == 2 and latest.quality == "720p"

    # 8. Standalone movie flow
    await mv_h.cb_title_detail(_sim_call("mv:t:interstellar", uid=uid, msg=msg_card))
    mov_cbs = {b.callback_data for r in msg_card.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in r}
    assert "mv:e:interstellar:0:0" in mov_cbs
    await mv_h.cb_quality_delivery_preview(_sim_call("mv:q:interstellar:0:0:1080p", uid=uid, msg=msg_card))
    assert mv_s.get_watch_history(uid)[0].slug == "interstellar"


@pytest.mark.asyncio
async def test_movies_archive_request_follow_tracker_and_watch_history():
    uid = 9103
    mv_s.reset_user_state(uid)
    st = SimState()

    # 1. Request add to archive
    await mv_h.pick_request_archive(_sim_msg(mv_h.BTN_REQUEST, uid=uid), st)
    assert await st.get_state() == mv_h.MoviesSG.request.state
    m_req = _sim_msg("Vinland Saga", uid=uid)
    await mv_h.receive_archive_request(m_req, st)
    assert await st.get_state() == mv_h.MoviesSG.menu.state
    assert "درخواست شما ثبت شد" in m_req.answer.await_args.args[0]
    _assert_neutral_inline(m_req.answer.await_args.kwargs["reply_markup"])
    assert mv_s.get_archive_requests(uid)[0].query == "Vinland Saga"

    # 2. Follow tracker list -> open item -> unfollow
    m_fl = _sim_msg(mv_h.BTN_FOLLOW, uid=uid)
    await mv_h.pick_follow_tracker(m_fl, st)
    fl_kb = m_fl.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(fl_kb)
    assert any(b.callback_data == "mv:fi:solo" for r in fl_kb.inline_keyboard for b in r)

    msg_card = _sim_msg(uid=uid)
    await mv_h.cb_follow_item(_sim_call("mv:fi:solo", uid=uid, msg=msg_card))
    assert "اطلاع‌رسانی قسمت جدید: فعال" in msg_card.edit_text.await_args.args[0]
    _assert_neutral_inline(msg_card.edit_text.await_args.kwargs["reply_markup"])

    await mv_h.cb_unfollow_item(_sim_call("mv:uf:solo", uid=uid, msg=msg_card))
    assert all(it.slug != "solo" for it in mv_s.get_followed(uid))

    # 3. Watch history list -> open watched item -> jump buttons
    m_wh = _sim_msg(mv_h.BTN_WATCHED, uid=uid)
    await mv_h.pick_watch_history(m_wh, st)
    wh_kb = m_wh.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(wh_kb)
    assert any(b.callback_data == "mv:wi:aot" for r in wh_kb.inline_keyboard for b in r)

    await mv_h.cb_watch_item(_sim_call("mv:wi:aot", uid=uid, msg=msg_card))
    wi_kb = msg_card.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(wi_kb)
    wi_cbs = {b.callback_data for r in wi_kb.inline_keyboard for b in r}
    assert "mv:t:aot" in wi_cbs and "mv:s:aot:1:1" in wi_cbs


def test_movies_service_ui_agnostic_and_db_untouched():
    svc_src = Path(mv_s.__file__).read_text(encoding="utf-8")
    tree = ast.parse(svc_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("aiogram", "database"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(("aiogram", "database", "utils.bot_ui", "core.keyboards"))

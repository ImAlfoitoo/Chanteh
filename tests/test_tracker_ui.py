"""Tests for «🔔 رصدگر هوشمند» (modules/tracker) frontend-only UI prototype & invariants."""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main
from core import keyboards
from modules.tracker import handler as tr_h, service as tr_s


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


def _sim_msg(text: str | None = None, uid: int = 9301):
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


def _sim_call(data: str, uid: int = 9301, msg=None):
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
            if btn.copy_text:
                assert 1 <= len(btn.copy_text.text) <= 256


@pytest.mark.asyncio
async def test_tracker_entry_menu_exact_3_buttons_and_dispatcher_mount():
    dp = main.build_dispatcher()
    assert "tracker" in {r.name for r in dp.sub_routers}
    assert keyboards.BTN_TRACKER == "🔔 رصدگر هوشمند"
    assert len(keyboards.COMING_SOON_MAIN_BTNS) == 0

    st = SimState()
    m = _sim_msg(tr_h.LABEL, uid=9300)
    await tr_h.open_tool(m, st)
    assert await st.get_state() == tr_h.TrackerSG.menu.state

    txt = m.answer.await_args.args[0]
    assert "<blockquote>" in txt and txt.count("<blockquote>") == txt.count("</blockquote>")
    rm = m.answer.await_args.kwargs["reply_markup"]
    _assert_strict_reply_colors(rm)
    flat = [btn.text for row in rm.keyboard for btn in row]
    assert flat == [
        tr_h.BTN_ADD,
        tr_h.BTN_SEARCH,
        tr_h.BTN_MANAGE,
        keyboards.BTN_PREV,
        keyboards.BTN_BACK,
    ]


@pytest.mark.asyncio
async def test_tracker_add_custom_curated_manage_and_keywords():
    uid = 9302
    tr_s.reset_user_state(uid)
    st = SimState()

    # 1. Add custom Instagram source -> NO 3-post instant preview, clean confirmation
    await tr_h.cb_pick_platform(_sim_call("tr:plat:instagram", uid=uid), st)
    assert await st.get_state() == tr_h.TrackerSG.add_handle.state
    m_add = _sim_msg("@IranTechPage", uid=uid)
    await tr_h.receive_custom_handle(m_add, st)
    assert await st.get_state() == tr_h.TrackerSG.menu.state
    add_txt = m_add.answer.await_args.args[0]
    assert "منبع جدید به لیست رصد اضافه شد" in add_txt
    add_kb = m_add.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(add_kb)
    sim_cb = next(b.callback_data for r in add_kb.inline_keyboard for b in r if (b.callback_data or "").startswith("tr:sim:"))
    src_id = sim_cb.split(":", 2)[2]

    # 2. Add curated source
    m_cur = _sim_msg(uid=uid)
    await tr_h.cb_curated_add_item(_sim_call("tr:cur:crypto:0", uid=uid, msg=m_cur))
    assert "اضافه شد" in m_cur.edit_text.await_args.args[0]

    # 3. Manage: toggle pause/resume, include/exclude/clear keywords, simulate capture, delete
    m_ctrl = _sim_msg(uid=uid)
    await tr_h.cb_toggle_source(_sim_call(f"tr:tog:{src_id}", uid=uid, msg=m_ctrl))
    assert tr_s.get_source(uid, src_id).active is False
    await tr_h.cb_toggle_source(_sim_call(f"tr:tog:{src_id}", uid=uid, msg=m_ctrl))
    assert tr_s.get_source(uid, src_id).active is True

    await tr_h.cb_kw_include_prompt(_sim_call(f"tr:kwinc:{src_id}", uid=uid), st)
    await tr_h.receive_include_kw(_sim_msg("تخفیف، هوشمند", uid=uid), st)
    assert tr_s.get_source(uid, src_id).include_keywords == ("تخفیف", "هوشمند")

    await tr_h.cb_kw_exclude_prompt(_sim_call(f"tr:kwexc:{src_id}", uid=uid), st)
    await tr_h.receive_exclude_kw(_sim_msg("تبلیغات", uid=uid), st)
    assert tr_s.get_source(uid, src_id).exclude_keywords == ("تبلیغات",)

    await tr_h.cb_kw_clear(_sim_call(f"tr:kwclr:{src_id}", uid=uid, msg=m_ctrl))
    assert tr_s.get_source(uid, src_id).include_keywords == ()

    # Simulate capture -> clean card with signature + download + clean share + source URL
    await tr_h.cb_simulate_capture(_sim_call(sim_cb, uid=uid, msg=m_ctrl))
    sim_txt = m_ctrl.edit_text.await_args.args[0]
    assert tr_s.CAPTURE_SIGNATURE in sim_txt
    sim_kb = m_ctrl.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(sim_kb)
    sim_cbs = [b.callback_data for r in sim_kb.inline_keyboard for b in r if b.callback_data]
    assert any(c.startswith("tr:dl:") for c in sim_cbs) and any(c.startswith("tr:share:") for c in sim_cbs)

    await tr_h.cb_delete_source(_sim_call(f"tr:del:{src_id}", uid=uid, msg=m_ctrl))
    assert tr_s.get_source(uid, src_id) is None


@pytest.mark.asyncio
async def test_tracker_search_captured_message_download_and_clean_share():
    uid = 9303
    tr_s.reset_user_state(uid)
    st = SimState()

    # 1. Search by quick chip ("تخفیف") -> finds both source & message
    m_chip = _sim_msg(uid=uid)
    await tr_h.cb_quick_search_chip(_sim_call("tr:q:0", uid=uid, msg=m_chip), st)
    res_kb = m_chip.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(res_kb)
    res_cbs = {b.callback_data for r in res_kb.inline_keyboard for b in r if b.callback_data}
    assert "tr:msg:m1" in res_cbs and "tr:src:s1" in res_cbs

    # 2. Open captured message m1 -> check Download handoff + Clean Share CopyTextButton
    await tr_h.cb_view_message(_sim_call("tr:msg:m1", uid=uid, msg=m_chip))
    assert tr_s.CAPTURE_SIGNATURE in m_chip.edit_text.await_args.args[0]

    await tr_h.cb_download_handoff(_sim_call("tr:dl:m1", uid=uid, msg=m_chip))
    assert "دانلودر" in m_chip.edit_text.await_args.args[0]
    _assert_neutral_inline(m_chip.edit_text.await_args.kwargs["reply_markup"])

    await tr_h.cb_clean_share(_sim_call("tr:share:m1", uid=uid, msg=m_chip))
    share_kb = m_chip.edit_text.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(share_kb)
    assert any(b.copy_text and tr_s.CAPTURE_SIGNATURE in b.copy_text.text for r in share_kb.inline_keyboard for b in r)


def test_tracker_service_ui_agnostic_and_no_translator_callback_collision():
    svc_src = Path(tr_s.__file__).read_text(encoding="utf-8")
    tree = ast.parse(svc_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("aiogram", "database"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(("aiogram", "database", "utils.bot_ui", "core.keyboards"))

    # Confirm zero callback prefix collision with translator (tr:lang: / tr:re:)
    h_src = Path(tr_h.__file__).read_text(encoding="utf-8")
    assert "tr:lang:" not in h_src and "tr:re:" not in h_src

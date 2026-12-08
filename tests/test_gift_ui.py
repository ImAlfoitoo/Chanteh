"""Tests for «🎁 هدیه» (modules/gift) clickable UI prototype, HTML mini-site, SMS, and Voice Call."""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main
from core import keyboards
from modules.gift import handler as gf_h, service as gf_s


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


def _sim_msg(text: str | None = None, uid: int = 9201):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(
        text=text,
        caption=None,
        photo=None,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(download=AsyncMock()),
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="GF_PHO")])),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="GF_DOC"))),
        edit_text=AsyncMock(),
    )


def _sim_call(data: str, uid: int = 9201, msg=None):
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
async def test_gift_entry_menu_exact_3_buttons_and_dispatcher_mount():
    dp = main.build_dispatcher()
    assert "gift" in {r.name for r in dp.sub_routers}
    assert keyboards.BTN_GIFT not in keyboards.COMING_SOON_MAIN_BTNS

    st = SimState()
    m = _sim_msg(gf_h.LABEL, uid=9200)
    await gf_h.open_tool(m, st)
    assert await st.get_state() == gf_h.GiftSG.menu.state

    txt = m.answer.await_args.args[0]
    assert "<blockquote>" in txt and txt.count("<blockquote>") == txt.count("</blockquote>")
    rm = m.answer.await_args.kwargs["reply_markup"]
    _assert_strict_reply_colors(rm)
    flat = [btn.text for row in rm.keyboard for btn in row]
    assert flat == [
        gf_h.BTN_CODE,
        gf_h.BTN_SMS,
        gf_h.BTN_VOICE,
        keyboards.BTN_PREV,
        keyboards.BTN_BACK,
    ]


@pytest.mark.asyncio
async def test_gift_redeem_seeded_codes_and_create_simple_and_html_minisite():
    gf_s.reset_dynamic_gifts()
    uid = 9202
    st = SimState()

    # 1. Redeem pre-seeded MAMAD & ALAKI + invalid retry
    await gf_h.cb_code_redeem_prompt(_sim_call("gf:code:redeem", uid=uid), st)
    assert await st.get_state() == gf_h.GiftSG.redeem_code.state

    m_bad = _sim_msg("WRONG999", uid=uid)
    await gf_h.receive_redeem_code(m_bad, st)
    assert "پیدا نشد" in m_bad.answer.await_args.args[0]

    m_mamad = _sim_msg("mamad", uid=uid)
    await gf_h.receive_redeem_code(m_mamad, st)
    assert "بسته هدیه باز شد" in m_mamad.answer.await_args.args[0]
    assert "@ChantehTools_bot" in m_mamad.answer.await_args.args[0]

    m_alaki = _sim_msg("ALAKI", uid=uid)
    await gf_h.receive_redeem_code(m_alaki, st)
    assert m_alaki.answer_document.await_count == 1
    alaki_doc = m_alaki.answer_document.await_args.args[0]
    alaki_html = alaki_doc.data.decode("utf-8")
    assert 'dir="rtl"' in alaki_html and gf_s.CHANTEH_HTML_FOOTER in alaki_html

    # 2. Create simple gift code
    await gf_h.cb_create_simple(_sim_call("gf:create:simple", uid=uid), st)
    m_simple = _sim_msg("هدیه الکی ولی دوست‌داشتنی!", uid=uid)
    await gf_h.receive_simple_gift_content(m_simple, st)
    simple_kb = m_simple.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(simple_kb)
    redeem_cb = next(b.callback_data for r in simple_kb.inline_keyboard for b in r if (b.callback_data or "").startswith("gf:redeem:"))
    m_open_new = _sim_msg(uid=uid)
    await gf_h.cb_redeem_direct(_sim_call(redeem_cb, uid=uid, msg=m_open_new), st)
    assert "بسته هدیه باز شد" in m_open_new.answer.await_args.args[0]

    # 3. Create Ready-Made Template HTML mini-site
    await gf_h.cb_tpl_pick_theme(_sim_call("gf:tpl:th:peace", uid=uid), st)
    await gf_h.receive_tpl_recipient(_sim_msg("ممد کله‌پوک", uid=uid), st)
    await gf_h.receive_tpl_message(_sim_msg("بیا قهر رو بذاریم کنار رفیق!", uid=uid), st)
    m_skip = _sim_msg(uid=uid)
    await gf_h.cb_tpl_skip_photo(_sim_call("gf:tpl:skip_photo", uid=uid, msg=m_skip), st)
    assert m_skip.answer_document.await_count == 1
    tpl_kb = m_skip.answer_document.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(tpl_kb)
    html_bytes = m_skip.answer_document.await_args.args[0].data.decode("utf-8")
    assert "ممد کله‌پوک" in html_bytes and "openGift()" in html_bytes and gf_s.CHANTEH_HTML_FOOTER in html_bytes


@pytest.mark.asyncio
async def test_gift_sms_and_voice_call_flows():
    uid = 9203
    st = SimState()

    # 1. SMS flow (validation + template preview with Chanteh signature + mock send)
    await gf_h.pick_sms_flow(_sim_msg(gf_h.BTN_SMS, uid=uid), st)
    m_bad_ph = _sim_msg("12345", uid=uid)
    await gf_h.receive_sms_phone(m_bad_ph, st)
    assert "09xxxxxxxxx" in m_bad_ph.answer.await_args.args[0]

    m_ph = _sim_msg("09120000000", uid=uid)
    await gf_h.receive_sms_phone(m_ph, st)
    _assert_neutral_inline(m_ph.answer.await_args.kwargs["reply_markup"])

    m_prev = _sim_msg(uid=uid)
    await gf_h.cb_sms_template(_sim_call("gf:sms:tpl:bday", uid=uid, msg=m_prev), st)
    assert gf_s.CHANTEH_SIGNATURE in m_prev.edit_text.await_args.args[0]
    _assert_neutral_inline(m_prev.edit_text.await_args.kwargs["reply_markup"])

    await gf_h.cb_sms_send(_sim_call("gf:sms:send", uid=uid, msg=m_prev), st)
    assert "پیامک نمایشی با موفقیت ثبت و ارسال شد" in m_prev.edit_text.await_args.args[0]

    # 2. Voice call flow (phone + narrator + script with Chanteh voice signature + mock call)
    await gf_h.pick_voice_flow(_sim_msg(gf_h.BTN_VOICE, uid=uid), st)
    m_vph = _sim_msg("۰۹۱۲۰۰۰۰۰۰۰", uid=uid)
    await gf_h.receive_voice_phone(m_vph, st)
    _assert_neutral_inline(m_vph.answer.await_args.kwargs["reply_markup"])

    m_vprev = _sim_msg(uid=uid)
    await gf_h.cb_voice_tone(_sim_call("gf:vc:tone:mystery", uid=uid, msg=m_vprev), st)
    assert gf_s.CHANTEH_VOICE_SIGNATURE in m_vprev.edit_text.await_args.args[0]
    _assert_neutral_inline(m_vprev.edit_text.await_args.kwargs["reply_markup"])

    await gf_h.cb_voice_call(_sim_call("gf:vc:call", uid=uid, msg=m_vprev), st)
    assert "تماس نمایشی با موفقیت انجام شد" in m_vprev.edit_text.await_args.args[0]


def test_gift_service_ui_agnostic_and_db_untouched():
    svc_src = Path(gf_s.__file__).read_text(encoding="utf-8")
    tree = ast.parse(svc_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("aiogram", "database"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(("aiogram", "database", "utils.bot_ui", "core.keyboards"))

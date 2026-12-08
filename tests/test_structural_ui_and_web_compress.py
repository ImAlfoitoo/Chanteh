"""Lightweight unit tests for 6-button main menu, smart file/web compression + download link, and Link Maker Coming Soon host button."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from core import handlers as core_h, keyboards
from database import db
from modules.archiver import handler as arch_h, service as arch_s
from modules.link_maker import handler as lm_h

pytestmark = pytest.mark.asyncio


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


def _sim_msg(text: str | None = None, uid: int = 700):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(
        text=text,
        caption=None,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(),
        photo=None,
        document=None,
        video=None,
        audio=None,
        voice=None,
        animation=None,
        video_note=None,
        sticker=None,
        answer=AsyncMock(return_value=status),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="COMP_DOC_FID"))),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="COMP_PHO_FID")])),
    )


def _assert_strict_reply_colors(reply_markup) -> None:
    if not reply_markup or not getattr(reply_markup, "keyboard", None):
        return
    for row in reply_markup.keyboard:
        for btn in row:
            if btn.text == keyboards.BTN_PREV:
                assert btn.style == "primary"
            elif btn.text == keyboards.BTN_BACK:
                assert btn.style == "danger"
            else:
                assert btn.style is None, f"Unexpected color on reply button {btn.text!r}: {btn.style}"


def _assert_neutral_inline(inline_markup) -> None:
    if not inline_markup:
        return
    for row in inline_markup.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected color on inline button {btn.text!r}: {btn.style}"


async def test_phase1_six_button_main_menu_and_coming_soon_handlers():
    mm = keyboards.main_menu()
    _assert_strict_reply_colors(mm)
    flat = [b.text for row in mm.keyboard for b in row]
    assert len(flat) == 6
    assert flat == [
        keyboards.BTN_TOOLS,
        keyboards.BTN_CRYPTO,
        keyboards.BTN_SUPPORT,
        keyboards.BTN_MOVIES,
        keyboards.BTN_GIFT,
        keyboards.BTN_TRACKER,
    ]
    # All 6 main-menu sections are now active; verify coming-soon helper still works cleanly
    assert keyboards.BTN_CHANNEL == keyboards.BTN_TRACKER
    assert len(keyboards.COMING_SOON_MAIN_BTNS) == 0
    for btn_text in ("🔮 بخش آزمایشی",):
        m = _sim_msg(btn_text, uid=701)
        await core_h.main_menu_coming_soon(m, SimState())
        txt = m.answer.await_args.args[0]
        assert "به زودی" in txt and "<blockquote>" in txt and "</blockquote>" in txt
        _assert_strict_reply_colors(m.answer.await_args.kwargs["reply_markup"])


async def test_phase2_web_optimization_general_compression_and_download_link_delivery(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "web_opt.db")
    await db.init_db()

    # 1. Image Web Optimization (WebP / Progressive JPEG / PNG)
    src_png = tmp_path / "hero.png"
    im = Image.new("RGB", (600, 400), (35, 70, 140))
    draw = ImageDraw.Draw(im)
    draw.rectangle((40, 40, 560, 360), fill=(240, 240, 245))
    im.save(src_png, "PNG")

    webp_out, webp_note = await arch_s.optimize_for_web(src_png, tmp_path / "o1", preset="webp")
    assert webp_out.suffix == ".webp" and webp_out.stat().st_size > 0
    assert "WebP" in webp_note

    jpg_out, _ = await arch_s.optimize_for_web(src_png, tmp_path / "o2", preset="jpeg")
    assert jpg_out.suffix == ".jpg" and jpg_out.stat().st_size > 0

    png_out, _ = await arch_s.optimize_for_web(src_png, tmp_path / "o3", preset="png")
    assert png_out.suffix == ".png" and png_out.stat().st_size > 0

    # 2. Web Text Asset Minification (CSS & JSON)
    src_css = tmp_path / "style.css"
    src_css.write_text("/* header */\nbody {   color: #111;   margin: 0;  }\n", encoding="utf-8")
    css_out, _ = await arch_s.optimize_for_web(src_css, tmp_path / "o4")
    assert css_out.suffix == ".css"
    assert css_out.read_text(encoding="utf-8") == "body{color:#111;margin:0}"

    src_json = tmp_path / "config.json"
    src_json.write_text('{\n  "site": "Chanteh",\n  "fast": true\n}\n', encoding="utf-8")
    json_out, _ = await arch_s.optimize_for_web(src_json, tmp_path / "o5")
    assert json_out.suffix == ".json"
    assert json.loads(json_out.read_text(encoding="utf-8")) == {"site": "Chanteh", "fast": True}
    assert json_out.stat().st_size < src_json.stat().st_size

    # 3. General File Compression (any general file -> compact .zip instead of failing!)
    src_csv = tmp_path / "report.csv"
    src_csv.write_text(("col1,col2,col3\n" + "value1,value2,value3\n" * 200), encoding="utf-8")
    zip_out = await arch_s.compress(src_csv, tmp_path / "o6")
    assert zip_out.suffix == ".zip" and zip_out.stat().st_size < src_csv.stat().st_size

    # 4. End-to-End Archiver -> Dedicated Web Optimizer Handler -> Direct File + 1-Tap Chanteh Download Link!
    from modules.web_optimizer import handler as web_h

    st = SimState()
    m_open = _sim_msg(arch_h.LABEL, uid=702)
    await arch_h.open_tool(m_open, st)
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m_open.answer.await_args_list[-1].kwargs["reply_markup"])

    m_web = _sim_msg(arch_h.A_WEB_OPT, uid=702)
    await arch_h.choose_action(m_web, st)
    assert await st.get_state() == web_h.WebOptSG.ready.state
    _assert_strict_reply_colors(m_web.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m_web.answer.await_args_list[-1].kwargs["reply_markup"])

    async def fake_save(bot, msg, dest: Path):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "hero.png"
        p.write_bytes(src_png.read_bytes())
        return p

    monkeypatch.setattr(web_h, "save_incoming", fake_save)
    m_in = _sim_msg(uid=702)
    m_in.photo = [SimpleNamespace(file_id="IN_HERO_PHO")]
    await web_h.handle_asset(m_in, st)

    # Direct file delivered via answer_document AND follow-up card offers neutral Chanteh download link button!
    assert m_in.answer_document.await_count == 1
    follow_call = m_in.answer.await_args_list[-1]
    kb = follow_call.kwargs["reply_markup"]
    _assert_neutral_inline(kb)
    all_cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]
    mklink_cb = next(cb for cb in all_cbs if cb.startswith("ctx:mklink:"))

    # Clicking the download-link button creates a real Chanteh deep link in SQLite!
    link_msg = _sim_msg(uid=702)
    call = SimpleNamespace(
        data=mklink_cb,
        from_user=SimpleNamespace(id=702),
        message=link_msg,
        answer=AsyncMock(),
    )
    await core_h.cb_ctx_make_link(call)
    card_txt = link_msg.answer.await_args.args[0]
    assert "https://t.me/ChantehTools_bot?start=lm_" in card_txt


async def test_phase3_link_maker_host_site_coming_soon_and_stub():
    st = SimState()
    m_open = _sim_msg(lm_h.LABEL, uid=703)
    await lm_h.open_tool(m_open, st)
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    menu_kb = m_open.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(menu_kb)
    btn_texts = [b.text for row in menu_kb.inline_keyboard for b in row]
    assert lm_h.BTN_HOST_SITE in btn_texts

    m_host = _sim_msg(lm_h.BTN_HOST_SITE, uid=703)
    await lm_h.pick_host_site_coming_soon(m_host, st)
    reply_txt = m_host.answer.await_args.args[0]
    assert "به زودی" in reply_txt and "<blockquote>" in reply_txt and "</blockquote>" in reply_txt
    _assert_neutral_inline(m_host.answer.await_args.kwargs["reply_markup"])

    assert lm_h.HOST_SITE_ENABLED is False
    assert lm_h.HOST_SITE_MAX_RAM_MB == 1024
    with pytest.raises(NotImplementedError):
        await lm_h._planned_site_hosting_stub(703, "site.zip")

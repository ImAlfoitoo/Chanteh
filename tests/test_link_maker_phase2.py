"""Phase 2 Link Maker tests: SQLite migration, Chanteh deep links + rich info card, external URLs, signed forwardable posts, and strict neutral UI."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import handlers as core_h
from core.keyboards import BTN_BACK, BTN_PREV
from database import db
from modules.link_maker import handler as lm_h, service as lm_s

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


def sim_msg(text: str | None = None, uid: int = 101, *, caption: str | None = None):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(
        text=text,
        caption=caption,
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
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO_OUT")])),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID_OUT"))),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD_OUT"))),
        answer_voice=AsyncMock(return_value=SimpleNamespace(voice=SimpleNamespace(file_id="VOI_OUT"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC_OUT"))),
        answer_animation=AsyncMock(return_value=SimpleNamespace(animation=SimpleNamespace(file_id="ANI_OUT"))),
        answer_video_note=AsyncMock(return_value=SimpleNamespace(video_note=SimpleNamespace(file_id="VN_OUT"))),
        answer_sticker=AsyncMock(return_value=SimpleNamespace(sticker=SimpleNamespace(file_id="STK_OUT"))),
        edit_text=AsyncMock(),
    )


def _assert_strict_reply_colors(reply_markup) -> None:
    if not reply_markup or not getattr(reply_markup, "keyboard", None):
        return
    for row in reply_markup.keyboard:
        for btn in row:
            if btn.text == BTN_PREV:
                assert btn.style == "primary"
            elif btn.text == BTN_BACK:
                assert btn.style == "danger"
            else:
                assert btn.style is None, f"Unexpected color on reply button {btn.text!r}: {btn.style}"


def _assert_neutral_inline(inline_markup) -> None:
    assert inline_markup is not None
    for row in inline_markup.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected color on inline button {btn.text!r}: {btn.style}"


async def test_sqlite_legacy_migration_and_default_signature_persistence(tmp_path: Path):
    legacy_db = tmp_path / "legacy.db"
    # Simulate an older Chanteh database without default_signature / description / external_url
    con = sqlite3.connect(legacy_db)
    con.executescript(
        """
        CREATE TABLE users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT
        );
        CREATE TABLE shared_links (
            token TEXT PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            title TEXT DEFAULT '',
            is_active INTEGER DEFAULT 1,
            views INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO users (user_id, username, full_name) VALUES (10, 'ali', 'Ali');
        INSERT INTO shared_links (token, creator_id, title) VALUES ('lm_legacy01', 10, 'قدیمی');
        """
    )
    con.commit()
    con.close()

    db.set_path(legacy_db)
    await db.init_db()

    # Old link row preserved + new columns available
    old_link = await db.link_get("lm_legacy01")
    assert old_link is not None
    assert old_link["title"] == "قدیمی"
    assert old_link["description"] == ""
    assert old_link["external_url"] == ""

    # Default signature CRUD in SQLite
    assert await db.user_signature_get(10) == ""
    await db.user_signature_set(10, "🆔 @ChantehChannel")
    assert await db.user_signature_get(10) == "🆔 @ChantehChannel"
    await db.user_signature_set(10, "")
    assert await db.user_signature_get(10) == ""


async def test_chanteh_deep_link_rich_info_card_and_file_delivery(tmp_path: Path):
    db.set_path(tmp_path / "chanteh_lm.db")
    await db.init_db()

    items = [
        {"item_type": "photo", "file_id": "TG_PHOTO_A", "text_content": "کاور دوره", "file_name": None},
        {"item_type": "document", "file_id": "TG_DOC_B", "text_content": None, "file_name": "syllabus.pdf"},
    ]
    token, url = await lm_s.create_link(
        50,
        items,
        title="جزوه کامل پایتون",
        description="شامل فایل PDF سرفصل‌ها و تصویر نقشه راه یادگیری.",
    )
    assert url == f"https://t.me/ChantehTools_bot?start={token}"

    # Recipient opens /start lm_<token> -> receives rich glass info card FIRST, then all items via file_id
    visitor = sim_msg(f"/start {token}", uid=200)
    await core_h.cmd_start(visitor, SimState())

    assert visitor.answer.await_count == 1
    info_card = visitor.answer.await_args.args[0]
    assert "<blockquote>" in info_card and "</blockquote>" in info_card
    assert "جزوه کامل پایتون" in info_card
    assert "\u2066PDF\u2069" in info_card  # BiDi isolation around Latin token inside Persian prose
    assert "شامل فایل PDF سرفصل‌ها" in info_card.replace("\u2066", "").replace("\u2069", "")
    assert "2 مورد" in info_card
    assert "عکس" in info_card and "فایل" in info_card

    assert visitor.answer_photo.await_count == 1
    assert visitor.answer_photo.await_args.args[0] == "TG_PHOTO_A"
    assert visitor.answer_document.await_count == 1
    assert visitor.answer_document.await_args.args[0] == "TG_DOC_B"

    # Creator edits link title & description via lm:meta:<token>
    st = SimState()
    meta_call = SimpleNamespace(
        data=f"lm:meta:{token}",
        from_user=SimpleNamespace(id=50),
        message=sim_msg(uid=50),
        answer=AsyncMock(),
    )
    await lm_h.cb_edit_link_meta(meta_call, st)
    assert await st.get_state() == lm_h.LinkMakerSG.edit_meta.state
    await lm_h.receive_link_meta(sim_msg("پایتون پیشرفته | نسخه ویرایش‌شده ۱۴۰۵", uid=50), st)
    updated = await db.link_get(token)
    assert updated["title"] == "پایتون پیشرفته"
    assert updated["description"] == "نسخه ویرایش‌شده ۱۴۰۵"


async def test_external_public_url_validation_registration_and_delivery(tmp_path: Path):
    db.set_path(tmp_path / "ext_lm.db")
    await db.init_db()

    # URL validator checks
    assert lm_s.normalize_external_url("https://example.org/docs") == "https://example.org/docs"
    assert lm_s.normalize_external_url("t.me/ChantehTools_bot") == "https://t.me/ChantehTools_bot"
    assert lm_s.normalize_external_url("javascript:alert(1)") is None
    assert lm_s.normalize_external_url("http://127.0.0.1:8080/admin") is None
    assert lm_s.normalize_external_url("not a valid url") is None

    # Register public URL via handler flow
    st = SimState(lm_h.LinkMakerSG.menu)
    await lm_h.pick_external(sim_msg(lm_h.BTN_EXTERNAL, uid=60), st)
    assert await st.get_state() == lm_h.LinkMakerSG.external_url.state

    bad_msg = sim_msg("ftp://bad-host", uid=60)
    await lm_h.receive_external_url(bad_msg, st)
    assert await st.get_state() == lm_h.LinkMakerSG.external_url.state

    ok_msg = sim_msg("https://example.org/guide", uid=60)
    await lm_h.receive_external_url(ok_msg, st)
    assert await st.get_state() == lm_h.LinkMakerSG.external_title.state

    title_msg = sim_msg("راهنمای رسمی | مطالعه رایگان مستندات", uid=60)
    await lm_h.receive_external_title(title_msg, st)
    assert await st.get_state() == lm_h.LinkMakerSG.menu.state

    # Verify stored in SQLite and delivers rich card + neutral glass URL button
    links = await db.link_list_by_creator(60)
    assert len(links) == 1
    lk = links[0]
    assert lk["external_url"] == "https://example.org/guide"
    assert lk["title"] == "راهنمای رسمی"
    assert lk["description"] == "مطالعه رایگان مستندات"

    visitor = sim_msg(f"/start {lk['token']}", uid=201)
    await core_h.cmd_start(visitor, SimState())
    call_kwargs = visitor.answer.await_args.kwargs
    _assert_neutral_inline(call_kwargs["reply_markup"])
    btn = call_kwargs["reply_markup"].inline_keyboard[0][0]
    assert btn.url == "https://example.org/guide"
    assert btn.style is None


async def test_attach_link_below_post_full_4_step_flow_chanteh_and_external(tmp_path: Path):
    db.set_path(tmp_path / "post_lm.db")
    await db.init_db()
    uid = 70
    st = SimState()

    # Open Link Maker menu and check strict color rule on Reply nav + neutral Inline menu
    m_open = sim_msg(lm_h.LABEL, uid=uid)
    await lm_h.open_tool(m_open, st)
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m_open.answer.await_args_list[-1].kwargs["reply_markup"])

    # --- Scenario A: Quick-create Chanteh Deep Link + Photo + Custom Signature (persisted to SQLite) ---
    m_step1 = sim_msg(lm_h.BTN_ATTACH_POST, uid=uid)
    await lm_h.pick_attach_post(m_step1, st)
    assert await st.get_state() == lm_h.LinkMakerSG.post_link_source.state
    _assert_neutral_inline(m_step1.answer.await_args.kwargs["reply_markup"])

    await lm_h.post_start_quick_chanteh(sim_msg(lm_h.BTN_POST_QUICK_CHANTEH, uid=uid), st)
    assert await st.get_state() == lm_h.LinkMakerSG.post_quick_bundle.state

    doc_in = sim_msg(uid=uid)
    doc_in.document = SimpleNamespace(file_id="TG_PDF_77", file_name="pack.pdf")
    await lm_h.post_receive_quick_item(doc_in, st)
    await lm_h.post_finish_quick_chanteh(sim_msg(lm_h.BTN_DONE_BUNDLE, uid=uid), st)
    assert await st.get_state() == lm_h.LinkMakerSG.post_btn_text.state
    chanteh_url = st.data["post_url"]
    assert chanteh_url.startswith("https://t.me/ChantehTools_bot?start=lm_")

    # Step 2: Glass button text
    await lm_h.post_receive_btn_text(sim_msg("📥 دریافت فایل در چنته", uid=uid), st)
    assert await st.get_state() == lm_h.LinkMakerSG.post_signature.state

    # Step 3: Custom signature -> saved to SQLite as default_signature
    await lm_h.post_receive_custom_sig(sim_msg("🆔 @MyChannel", uid=uid), st)
    assert await st.get_state() == lm_h.LinkMakerSG.post_content.state
    assert await db.user_signature_get(uid) == "🆔 @MyChannel"

    # Step 4: Send photo with caption -> signature INSIDE caption, neutral glass button BELOW
    m_photo = sim_msg(uid=uid, caption="خلاصه جلسه امروز")
    m_photo.photo = [SimpleNamespace(file_id="TG_PHO_POST")]
    await lm_h.post_receive_content(m_photo, st)

    assert m_photo.answer_photo.await_count == 1
    p_kwargs = m_photo.answer_photo.await_args.kwargs
    assert m_photo.answer_photo.await_args.args[0] == "TG_PHO_POST"
    assert p_kwargs["caption"] == "خلاصه جلسه امروز\n\n🆔 @MyChannel"
    _assert_neutral_inline(p_kwargs["reply_markup"])
    url_btn = p_kwargs["reply_markup"].inline_keyboard[0][0]
    assert url_btn.text == "📥 دریافت فایل در چنته"
    assert url_btn.url == chanteh_url
    assert url_btn.style is None
    assert "@MyChannel" not in url_btn.text  # Signature MUST NEVER be on the glass button!

    # --- Scenario B: External Public URL + Plain Text + Reuse Saved Signature ---
    await lm_h.pick_attach_post(sim_msg(lm_h.BTN_ATTACH_POST, uid=uid), st)
    await lm_h.post_start_custom_url(sim_msg(lm_h.BTN_POST_CUSTOM_URL, uid=uid), st)
    await lm_h.post_receive_custom_url(sim_msg("https://example.org/course", uid=uid), st)
    await lm_h.post_receive_btn_text(sim_msg("🔗 مشاهده دوره", uid=uid), st)
    await lm_h.post_choose_saved_sig(sim_msg(lm_h.BTN_SIG_USE_SAVED, uid=uid), st)

    m_text = sim_msg("ثبت‌نام <ترم جدید> & آغاز شد", uid=uid)
    await lm_h.post_receive_content(m_text, st)
    # First answer call is the forwardable post, second is the ready-to-forward hint
    assert m_text.answer.await_count == 2
    post_call = m_text.answer.await_args_list[0]
    assert post_call.args[0] == "ثبت‌نام &lt;ترم جدید&gt; &amp; آغاز شد\n\n🆔 @MyChannel"
    _assert_neutral_inline(post_call.kwargs["reply_markup"])
    ext_btn = post_call.kwargs["reply_markup"].inline_keyboard[0][0]
    assert ext_btn.text == "🔗 مشاهده دوره"
    assert ext_btn.url == "https://example.org/course"
    assert ext_btn.style is None

    # --- Scenario C: No Signature + Unsupported Sticker Guard ---
    await lm_h.post_choose_no_sig(sim_msg(lm_h.BTN_SIG_NONE, uid=uid), st)
    m_stk = sim_msg(uid=uid)
    m_stk.sticker = SimpleNamespace(file_id="STK_1")
    await lm_h.post_receive_content(m_stk, st)
    assert "استیکر" in m_stk.answer.await_args.args[0]

    m_plain = sim_msg("پیام بدون امضا", uid=uid)
    await lm_h.post_receive_content(m_plain, st)
    plain_post = m_plain.answer.await_args_list[0]
    assert plain_post.args[0] == "پیام بدون امضا"
    assert "\n\n" not in plain_post.args[0]
    _assert_neutral_inline(plain_post.kwargs["reply_markup"])

    # --- Scenario D: Pick existing Chanteh link via Step-1 inline picker (lm:pick:<token>) & Default Signature menu ---
    await lm_h.pick_attach_post(sim_msg(lm_h.BTN_ATTACH_POST, uid=uid), st)
    m_list = sim_msg(lm_h.BTN_POST_PICK_EXISTING, uid=uid)
    await lm_h.post_pick_existing_links(m_list, st)
    picker_kb = m_list.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(picker_kb)
    pick_cb = picker_kb.inline_keyboard[0][0].callback_data
    assert pick_cb.startswith("lm:pick:")
    pick_call = SimpleNamespace(
        data=pick_cb,
        from_user=SimpleNamespace(id=uid),
        message=sim_msg(uid=uid),
        answer=AsyncMock(),
    )
    await lm_h.cb_pick_link_for_post(pick_call, st)
    assert await st.get_state() == lm_h.LinkMakerSG.post_btn_text.state
    assert st.data["post_url"] == chanteh_url

    # Direct Default Signature management screen
    await lm_h.open_tool(sim_msg(lm_h.LABEL, uid=uid), st)
    await lm_h.pick_default_sig(sim_msg(lm_h.BTN_DEFAULT_SIG, uid=uid), st)
    assert await st.get_state() == lm_h.LinkMakerSG.default_sig.state
    await lm_h.save_default_sig(sim_msg("— تیم چنته", uid=uid), st)
    assert await db.user_signature_get(uid) == "— تیم چنته"
    await lm_h.pick_default_sig(sim_msg(lm_h.BTN_DEFAULT_SIG, uid=uid), st)
    await lm_h.clear_default_sig(sim_msg(lm_h.BTN_SIG_CLEAR, uid=uid), st)
    assert await db.user_signature_get(uid) == ""

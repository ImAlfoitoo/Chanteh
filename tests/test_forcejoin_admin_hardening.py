"""Hardened Force-Join gate + /admin upgrades: strict blocking, unlock, exemptions, panel flows."""
from dataclasses import replace as _dc_replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import admin_auth, admin_panel, config, handlers
from core.middlewares import AccessAndThrottleMiddleware, check_user_joined_official_channel, clear_channel_cache
from database import db

OWNER, SUB = 101, 202


@pytest.fixture()
async def tmpdb(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "fj_admin.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()
    clear_channel_cache()
    yield tmp_path / "fj_admin.db"
    clear_channel_cache()


def _set_admins(monkeypatch, primary=OWNER, all_ids=(OWNER, SUB)):
    ns = SimpleNamespace(admin_id=primary, admin_ids=all_ids, support_username="@sup",
                         file_cache_ttl_days=30, file_cache_max_rows=20000)
    monkeypatch.setattr(handlers, "settings", ns)
    monkeypatch.setattr(config, "settings", _dc_replace(config.settings, admin_id=primary, admin_ids=all_ids))
    monkeypatch.setattr(admin_panel, "settings", ns)
    import core.middlewares as mw
    monkeypatch.setattr(mw, "settings", ns)
    return ns


class FakeState:
    def __init__(self):
        self._state = None
        self._data = {}

    async def get_state(self):
        return self._state

    async def set_state(self, state):
        self._state = state.state if hasattr(state, "state") else state

    async def get_data(self):
        return dict(self._data)

    async def update_data(self, **kwargs):
        self._data.update(kwargs)

    async def clear(self):
        self._state = None
        self._data.clear()


class FakeBot:
    def __init__(self, member_status="member"):
        self.id = 55
        self.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=member_status))
        self.get_chat = AsyncMock()
        self.sent_messages = []
        self.copied_messages = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=1)

    async def copy_message(self, chat_id, from_chat_id, message_id, **kwargs):
        self.copied_messages.append((chat_id, from_chat_id, message_id))
        return SimpleNamespace(message_id=999)


class FakeMsg:
    def __init__(self, uid, text=None, *, bot=None, message_id=10, chat_type="private", forward_from_chat=None):
        self.from_user = SimpleNamespace(id=uid, username="u", full_name="User", is_bot=False)
        self.chat = SimpleNamespace(id=uid, type=chat_type)
        self.text = text
        self.caption = None
        self.html_text = text
        self.photo = None
        self.message_id = message_id
        self.bot = bot or FakeBot()
        self.forward_from_chat = forward_from_chat
        self.forward_origin = None
        self.answers = []
        self.edits = []
        self.caption_edits = []

    async def answer(self, text=None, **kwargs):
        self.answers.append((text, kwargs))
        return SimpleNamespace(text=text, message_id=77)

    async def edit_text(self, text=None, **kwargs):
        self.text = text
        self.edits.append((text, kwargs))
        return SimpleNamespace(text=text)

    async def edit_caption(self, caption=None, **kwargs):
        self.caption_edits.append((caption, kwargs))
        return SimpleNamespace(text=caption)


class FakeCall:
    def __init__(self, uid, data, *, msg=None, bot=None):
        self.from_user = SimpleNamespace(id=uid, username="adm", full_name="Admin", is_bot=False)
        self.data = data
        self.bot = bot or (msg.bot if msg else FakeBot())
        self.message = msg or FakeMsg(uid, bot=self.bot)
        self.alerts = []

    async def answer(self, text="", show_alert=False):
        self.alerts.append((text, show_alert))


def _kb_buttons(kwargs):
    kb = kwargs.get("reply_markup")
    return [b for row in kb.inline_keyboard for b in row] if kb else []


# ---------- membership status semantics ----------

@pytest.mark.parametrize("status,is_member,expected", [
    ("member", None, True),
    ("administrator", None, True),
    ("creator", None, True),
    ("left", None, False),
    ("kicked", None, False),
    ("restricted", False, False),
    ("restricted", True, True),
])
async def test_membership_status_matrix(status, is_member, expected):
    bot = FakeBot()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=status, is_member=is_member))
    cfg = {"channel": "@chanx"}
    assert await check_user_joined_official_channel(bot, 999, cfg, bypass_cache=True) is expected


async def test_membership_api_error_strict_vs_legacy():
    bot = FakeBot()
    bot.get_chat_member = AsyncMock(side_effect=RuntimeError("offline"))
    cfg = {"channel": "@chanx"}
    assert await check_user_joined_official_channel(bot, 999, cfg, bypass_cache=True, strict=True) is False
    assert await check_user_joined_official_channel(bot, 999, cfg, bypass_cache=True, strict=False) is True


# ---------- middleware strict gate ----------

async def test_gate_blocks_partial_member_and_lists_only_missing(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    await db.save_mandatory_chat(-123, "News", "https://t.me/news_demo")
    await db.save_mandatory_chat(-456, "Club", "https://t.me/+Club")
    bot = FakeBot()
    # Member of News (-123), not of Club (-456)
    async def member(chat_id, user_id):
        return SimpleNamespace(status="member" if chat_id == -123 else "left")
    bot.get_chat_member = AsyncMock(side_effect=member)
    gate = AccessAndThrottleMiddleware()
    handler = AsyncMock(return_value="allowed")
    msg = FakeMsg(404, "🧰 ابزارها", bot=bot)
    # reply-keyboard tap must be blocked too
    assert await gate(handler, msg, {"event_from_user": msg.from_user, "bot": bot}) is None
    handler.assert_not_awaited()
    text, opts = msg.answers[-1]
    assert "برای استفاده از ربات، ابتدا در کانال(های) زیر عضو شوید" in text
    btns = _kb_buttons(opts)
    urls = [b.url for b in btns if getattr(b, "url", None)]
    assert urls == ["https://t.me/+Club"]  # only the still-missing channel is offered
    assert btns[-1].text == "✅ عضو شدم / بررسی مجدد" and btns[-1].callback_data == "core:chkjoin"


async def test_gate_exempts_owner_and_subadmin_but_not_regular(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    await db.save_mandatory_chat(-123, "News", "https://t.me/news_demo")
    bot = FakeBot(member_status="left")
    gate = AccessAndThrottleMiddleware()
    handler = AsyncMock(return_value="allowed")
    for uid in (OWNER, SUB):
        msg = FakeMsg(uid, "/start", bot=bot)
        assert await gate(handler, msg, {"event_from_user": msg.from_user, "bot": bot}) == "allowed"
    msg = FakeMsg(777, "hello", bot=bot)
    assert await gate(handler, msg, {"event_from_user": msg.from_user, "bot": bot}) is None


async def test_gate_blocks_callback_and_official_channel_strict_on_api_error(tmpdb, monkeypatch):
    from aiogram.types import CallbackQuery, Chat, Message

    _set_admins(monkeypatch)
    await db.set_official_channel("@chanteh_official", force_join=True)
    bot = FakeBot()
    bot.get_chat_member = AsyncMock(side_effect=RuntimeError("offline"))
    sent = []
    alerts = []

    async def fake_msg_answer(self, text=None, **kwargs):
        sent.append((text, kwargs))
        return SimpleNamespace(message_id=1)

    async def fake_cb_answer(self, text=None, **kwargs):
        alerts.append((text, kwargs))

    monkeypatch.setattr(Message, "answer", fake_msg_answer)
    monkeypatch.setattr(CallbackQuery, "answer", fake_cb_answer)
    gate = AccessAndThrottleMiddleware()
    handler = AsyncMock(return_value="allowed")
    user = SimpleNamespace(id=505, is_bot=False, first_name="U")
    chat = Chat.model_construct(id=505, type="private")
    msg = Message.model_construct(message_id=5, chat=chat, from_user=user, text="hi")
    call = CallbackQuery.model_construct(id="cb1", from_user=user, chat_instance="ci", data="mv:home", message=msg)
    assert await gate(handler, call, {"event_from_user": user, "bot": bot}) is None
    handler.assert_not_awaited()
    # strict: API error shows the official join prompt with the exact verify button
    assert sent and alerts
    btns = _kb_buttons(sent[-1][1])
    assert any(b.callback_data == "core:chkjoin" for b in btns)
    assert any(b.text == "✅ عضو شدم / بررسی مجدد" for b in btns)


async def test_banned_user_gets_clear_notice(tmpdb, monkeypatch):
    from aiogram.types import Chat, Message

    _set_admins(monkeypatch)
    await db.set_banned(606, banned=True)
    sent = []

    async def fake_answer(self, text=None, **kwargs):
        sent.append((text, kwargs))
        return SimpleNamespace(message_id=1)

    monkeypatch.setattr(Message, "answer", fake_answer)
    gate = AccessAndThrottleMiddleware()
    handler = AsyncMock(return_value="allowed")
    user = SimpleNamespace(id=606, is_bot=False, first_name="U")
    msg = Message.model_construct(message_id=5, chat=Chat.model_construct(id=606, type="private"), from_user=user, text="hello")
    assert await gate(handler, msg, {"event_from_user": user, "bot": FakeBot()}) is None
    handler.assert_not_awaited()
    assert sent and "مسدود" in sent[-1][0]


# ---------- chkjoin unlock / remaining list ----------

async def test_chkjoin_lists_remaining_then_unlocks_and_clears_state(tmp_path, monkeypatch, tmpdb):
    _set_admins(monkeypatch)
    await db.save_mandatory_chat(-123, "News", "https://t.me/news_demo")
    await db.save_mandatory_chat(-456, "Club", "https://t.me/+Club")
    bot = FakeBot()
    joined = {-123}
    bot.get_chat_member = AsyncMock(side_effect=lambda chat_id, user_id: SimpleNamespace(status="member" if chat_id in joined else "left"))
    state = FakeState()
    await state.set_state(SimpleNamespace(state="DownloaderSG:link"))
    msg = FakeMsg(707, bot=bot)
    call = FakeCall(707, "core:chkjoin", msg=msg, bot=bot)

    await handlers.cb_verify_channel_join(call, state)
    assert call.alerts[-1][1] is True  # still missing Club
    assert msg.edits
    remaining_urls = [b.url for b in _kb_buttons(msg.edits[-1][1]) if getattr(b, "url", None)]
    assert remaining_urls == ["https://t.me/+Club"]  # only the still-missing channel remains
    assert await state.get_state() == "DownloaderSG:link"  # not unlocked yet

    joined.add(-456)
    await handlers.cb_verify_channel_join(call, state)
    assert call.alerts[-1][1] is False
    assert await state.get_state() is None  # stale FSM dropped on unlock
    assert any(kwargs.get("reply_markup") is not None for _t, kwargs in msg.answers)  # main menu sent


async def test_start_deep_link_blocked_until_joined(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    await db.upsert_user(100, "inviter", "Inviter")
    await db.save_mandatory_chat(-123, "News", "https://t.me/news_demo")
    bot = FakeBot(member_status="left")
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="left"))
    msg = FakeMsg(808, "/start ref_100", bot=bot)
    await handlers.cmd_start(msg, FakeState())
    assert await db.count_referrals() == 0  # no credit before the gate
    assert any("عضویت اجباری" in (t or "") for t, _k in msg.answers)
    assert not any("به چنته خوش آمدید" in (t or "") for t, _k in msg.answers)


# ---------- /admin upgrades ----------

async def test_dashboard_kpis_include_subadmins_mandatory_and_cache(tmpdb, monkeypatch):
    _set_admins(monkeypatch, all_ids=(OWNER,))
    await db.upsert_user(1001, "a", "A")
    await db.upsert_user(1002, "b", "B")
    await db.save_mandatory_chat(-123, "News", "https://t.me/news_demo")
    await admin_auth.set_sub_admin(1002, True)
    text, _kb = await admin_panel._build_dashboard_view(owner=True)
    assert "مالک + <code>1</code> ادمین کمکی" in text
    assert "عضویت اجباری فعال: <code>1</code>" in text
    assert "کش فایل:" in text


async def test_join_panel_test_access_button(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    msg = FakeMsg(OWNER, bot=FakeBot(member_status="administrator"))
    await admin_panel._join_panel(msg, edit=False, check=True)
    _t, kwargs = msg.answers[-1]
    btns = _kb_buttons(kwargs)
    assert any(b.text == "🧪 تست دسترسی ربات" and b.callback_data == "adm:join:check" for b in btns)


async def test_msg_join_accepts_forwarded_channel_post(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    bot = FakeBot(member_status="administrator")
    fwd = SimpleNamespace(id=-100999, type="channel", title="NewsCh", username="newsch")
    msg = FakeMsg(OWNER, text="", bot=bot, forward_from_chat=fwd)
    await admin_panel.msg_join(msg, FakeState())
    target, = await db.mandatory_chats(active_only=True)
    assert target["chat_id"] == -100999 and target["invite_url"] == "https://t.me/newsch"


async def test_official_force_toggle_requires_bot_admin_access(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    await db.set_official_channel("@chanx", force_join=False)
    bot = FakeBot(member_status="member")  # bot merely member -> cannot verify
    msg = FakeMsg(OWNER, bot=bot)
    call = FakeCall(OWNER, "adm:chan:tog", msg=msg, bot=bot)
    await admin_panel.cb_admin_channel_toggle_force(call)
    assert call.alerts[-1][1] is True and "تست دسترسی" in call.alerts[-1][0]
    assert (await db.get_official_channel())["force_join"] is False

    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="administrator"))
    await admin_panel.cb_admin_channel_toggle_force(call)
    assert (await db.get_official_channel())["force_join"] is True


def test_user_detail_kb_promote_button_owner_only():
    owner_kb = admin_panel.user_detail_kb(777, is_banned=False, protected=False, viewer_owner=True)
    btns = _kb_buttons({"reply_markup": owner_kb})
    assert any(b.text == "⬆️ ارتقا به ادمین کمکی" and b.callback_data == "adm:role:777" for b in btns)
    plain_kb = admin_panel.user_detail_kb(777, is_banned=False, protected=False, viewer_owner=False)
    assert not any((b.callback_data or "").startswith("adm:role:") for b in _kb_buttons({"reply_markup": plain_kb}))


async def test_promote_demote_flow_and_subadmin_denied(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    await db.upsert_user(777, "target", "Target")
    msg = FakeMsg(OWNER, bot=FakeBot())
    call = FakeCall(OWNER, "adm:role:777", msg=msg)
    await admin_panel.cb_admin_toggle_role(call)
    assert await admin_auth.is_admin(777) is True
    await admin_panel.cb_admin_toggle_role(call)
    assert await admin_auth.is_admin(777) is False

    sub_call = FakeCall(SUB, "adm:role:777", msg=FakeMsg(SUB))
    await admin_panel.cb_admin_toggle_role(sub_call)
    assert sub_call.alerts[-1][1] is True  # owner-only guard
    assert await admin_auth.is_admin(777) is False


async def test_users_list_far_page_empty_no_crash(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    msg = FakeMsg(OWNER)
    call = FakeCall(OWNER, "adm:list:recent:99", msg=msg)
    await admin_panel.cb_admin_users(call, FakeState())
    assert msg.edits and "فهرست" in msg.edits[-1][0]
    btns = _kb_buttons(msg.edits[-1][1])
    assert any(b.callback_data == "adm:list:recent:98" for b in btns)  # prev remains available

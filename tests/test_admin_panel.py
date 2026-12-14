"""Comprehensive tests for the full hidden `/admin` management dashboard."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import CopyMessage, SendMessage

from core import admin_panel, handlers
from core.middlewares import AccessAndThrottleMiddleware, clear_maintenance_cache
from database import db


@pytest.fixture()
async def tmpdb(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "admin_test.db")
    await db.init_db()
    clear_maintenance_cache()
    yield tmp_path / "admin_test.db"
    clear_maintenance_cache()


class FakeState:
    def __init__(self) -> None:
        self._state = None
        self._data: dict = {}

    async def get_state(self):
        return self._state

    async def set_state(self, state) -> None:
        self._state = state.state if hasattr(state, "state") else state

    async def get_data(self) -> dict:
        return dict(self._data)

    async def update_data(self, **kwargs) -> None:
        self._data.update(kwargs)

    async def clear(self) -> None:
        self._state = None
        self._data.clear()


class FakeBot:
    def __init__(self, *, copy_errors: dict[int, list[Exception] | Exception] | None = None) -> None:
        self.sent_messages: list[tuple[int, str, dict]] = []
        self.edits = []
        self.copied_messages: list[tuple[int, int, int]] = []
        self._copy_errors: dict[int, list[Exception]] = {}
        for k, v in (copy_errors or {}).items():
            self._copy_errors[k] = list(v) if isinstance(v, list) else [v]

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
        return SimpleNamespace(message_id=kwargs['message_id'])

    def preview_action(self, action='send'):
        return next(b.callback_data for row in self.edits[-1][1]['reply_markup'].inline_keyboard
                    for b in row if b.callback_data.startswith(f'adm:bc:{action}:'))

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), text=text)

    async def copy_message(self, chat_id: int, from_chat_id: int, message_id: int, **kwargs):
        errs = self._copy_errors.get(chat_id)
        if errs:
            exc = errs.pop(0)
            raise exc
        self.copied_messages.append((chat_id, from_chat_id, message_id))
        return SimpleNamespace(message_id=999)


class FakeMsg:
    def __init__(
        self,
        uid: int,
        text: str | None = None,
        *,
        bot: FakeBot | None = None,
        message_id: int = 10,
        username: str = "u",
        full_name: str = "User",
        photo=None,
        forward_origin=None,
    ) -> None:
        self.from_user = SimpleNamespace(id=uid, username=username, full_name=full_name, is_bot=False)
        self.chat = SimpleNamespace(id=uid)
        self.text = text
        self.caption = None
        self.html_text = text
        self.message_id = message_id
        self.bot = bot or FakeBot()
        self.photo = photo
        self.forward_origin = forward_origin
        self.answers: list[tuple[str, dict]] = []
        self.edits: list[tuple[str, dict]] = []

    async def answer(self, text: str, **kwargs):
        self.answers.append((text, kwargs))
        return SimpleNamespace(text=text, kwargs=kwargs)

    async def edit_text(self, text: str, **kwargs):
        self.text = text
        self.edits.append((text, kwargs))
        return SimpleNamespace(text=text, kwargs=kwargs)


class FakeCall:
    def __init__(self, uid: int, data: str, *, msg: FakeMsg | None = None, bot: FakeBot | None = None) -> None:
        self.from_user = SimpleNamespace(id=uid, username="adm", full_name="Admin", is_bot=False)
        self.data = data
        self.bot = bot or (msg.bot if msg else FakeBot())
        self.message = msg or FakeMsg(uid, bot=self.bot)
        self.alerts: list[tuple[str, bool]] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.alerts.append((text, show_alert))


def _set_admins(monkeypatch, primary: int = 101, all_ids: tuple[int, ...] = (101, 202)):
    ns = SimpleNamespace(
        admin_id=primary,
        admin_ids=all_ids,
        support_username="@sup",
        file_cache_ttl_days=30,
        file_cache_max_rows=20000,
    )
    monkeypatch.setattr(handlers, "settings", ns)
    from dataclasses import replace
    from core import config
    monkeypatch.setattr(config, 'settings', replace(config.settings, admin_id=primary, admin_ids=all_ids))
    monkeypatch.setattr(admin_panel, "settings", ns)
    import core.middlewares as mw

    monkeypatch.setattr(mw, "settings", ns)
    return ns


async def test_multi_admin_gating_and_non_admin_denial(tmpdb, monkeypatch):
    _set_admins(monkeypatch, primary=101, all_ids=(101, 202))
    await db.upsert_user(500, "regular", "Regular User")

    # Multi-admin check + backwards-compat SimpleNamespace without admin_ids
    assert await handlers.is_admin(101)
    assert await handlers.is_admin(202)
    assert not await handlers.is_admin(500)
    assert not await handlers.is_admin(0)
    assert not await handlers.is_admin(None)

    # Non-admin /admin is silently ignored
    non_admin_msg = FakeMsg(500, "/admin")
    await handlers.admin(non_admin_msg)
    assert non_admin_msg.answers == []

    # Both primary and secondary admins open dashboard cleanly (even without state!)
    for aid in (101, 202):
        m = FakeMsg(aid, "/admin")
        await handlers.admin(m)
        assert len(m.answers) == 1
        txt, kw = m.answers[0]
        assert "پنل مدیریت چنته" in txt
        assert "1" in txt
        assert kw.get("reply_markup") is not None

    # Non-admin denied with alert on every callback category
    state = FakeState()
    denied_callbacks = [
        (admin_panel.cb_admin_home, "adm:home", True),
        (admin_panel.cb_admin_users, "adm:users", True),
        (admin_panel.cb_admin_user_search, "adm:usearch", True),
        (admin_panel.cb_admin_user_detail, "adm:u:500", True),
        (admin_panel.cb_admin_ban_user, "adm:ban:500", False),
        (admin_panel.cb_admin_unban_user, "adm:unban:500", False),
        (admin_panel.cb_broadcast_menu, "adm:bc", True),
        (admin_panel.cb_broadcast_all, "adm:bc:all", True),
        (admin_panel.cb_broadcast_send, "adm:bc:send", True),
        (admin_panel.cb_admin_system, "adm:sys", True),
        (admin_panel.cb_admin_clean_temp, "adm:clean", False),
        (admin_panel.cb_admin_toggle_maintenance, "adm:maint", False),
        (admin_panel.cb_admin_queues, "adm:queues", True),
        (admin_panel.cb_admin_movie_requests, "adm:mreqs", True),
        (admin_panel.cb_admin_resolve_movie_request, "adm:mreq:1:done", False),
        (admin_panel.cb_admin_tickets, "adm:tix", True),
        (admin_panel.cb_admin_ticket_detail, "adm:tix:1", True),
        (admin_panel.cb_admin_ticket_reply_start, "adm:treply:1", True),
    ]
    for fn, cb_data, takes_state in denied_callbacks:
        c = FakeCall(500, cb_data)
        if takes_state:
            await fn(c, state)
        else:
            await fn(c)
        assert c.alerts == [(admin_panel.UNAUTHORIZED_ALERT, True)], f"Failed denial for {cb_data}"
        assert c.message.edits == [] and c.message.answers == []
    assert not await db.is_user_banned(500)
    assert not await db.is_maintenance_mode()


async def test_maintenance_mode_toggle_and_middleware_enforcement(tmpdb, monkeypatch):
    _set_admins(monkeypatch, primary=101, all_ids=(101, 202))
    mw = AccessAndThrottleMiddleware(cooldown=0.0)

    # Toggle maintenance ON via adm:maint
    denied = FakeCall(202, 'adm:maint')
    await admin_panel.cb_admin_toggle_maintenance(denied)
    assert denied.alerts == [(admin_panel.OWNER_ONLY, True)] and not await db.is_maintenance_mode()
    call_on = FakeCall(101, 'adm:maint:1:home')
    await admin_panel.cb_admin_toggle_maintenance(call_on)
    assert await db.is_maintenance_mode() is True
    assert "روشن" in call_on.alerts[0][0]

    # Regular user is blocked by middleware (both callback-like and message-like)
    called_user = False

    async def _next_user(event, data):
        nonlocal called_user
        called_user = True
        return "ok"

    user_cb = FakeCall(500, "sp:home")
    res_user = await mw(_next_user, user_cb, {"event_from_user": user_cb.from_user})
    assert res_user is None
    assert called_user is False
    assert len(user_cb.alerts) == 1 and user_cb.alerts[0][1] is True

    # Both primary and secondary admins pass through Maintenance Mode unblocked!
    for aid in (101, 202):
        called_adm = False

        async def _next_adm(event, data):
            nonlocal called_adm
            called_adm = True
            return "admin_ok"

        adm_cb = FakeCall(aid, "adm:home")
        res = await mw(_next_adm, adm_cb, {"event_from_user": adm_cb.from_user})
        assert res == "admin_ok" and called_adm is True

    # Toggle maintenance OFF -> cache is immediately invalidated and regular user passes through!
    call_off = FakeCall(101, 'adm:maint:0:home')
    await admin_panel.cb_admin_toggle_maintenance(call_off)
    assert await db.is_maintenance_mode() is False

    called_user_after = False

    async def _next_after(event, data):
        nonlocal called_user_after
        called_user_after = True
        return "user_ok"

    user_cb2 = FakeCall(500, "sp:home")
    res_after = await mw(_next_after, user_cb2, {"event_from_user": user_cb2.from_user})
    assert res_after == "user_ok" and called_user_after is True


async def test_user_search_detail_and_ban_unban_with_admin_protection(tmpdb, monkeypatch):
    _set_admins(monkeypatch, primary=101, all_ids=(101, 202))
    await db.upsert_user(101, "boss", "Main Admin")
    await db.upsert_user(202, "co_admin", "Second Admin")
    await db.upsert_user(301, "alice_dev", "Alice")
    await db.upsert_user(302, "bob_user", "Bob")
    await db.ticket_create(301, "alice_dev", "Need help with converter")
    await db.movie_mark_watched(301, "inception", 0, 0, "1080p")

    state = FakeState()
    # Recent users list
    c_users = FakeCall(101, "adm:users")
    await admin_panel.cb_admin_users(c_users, state)
    assert c_users.message.edits
    assert "301" in c_users.message.edits[-1][0]

    # Search by @username
    c_search = FakeCall(101, "adm:usearch")
    await admin_panel.cb_admin_user_search(c_search, state)
    assert await state.get_state() == admin_panel.AdminSG.search_user.state

    m_query = FakeMsg(101, "@alice_dev")
    await admin_panel.msg_admin_user_search(m_query, state)
    assert await state.get_state() is None
    assert not m_query.answers
    assert "301" in m_query.bot.edits[-1][0]
    assert "alice_dev" in m_query.bot.edits[-1][0]

    # Detail card
    c_detail = FakeCall(101, "adm:u:301")
    await admin_panel.cb_admin_user_detail(c_detail, state)
    detail_txt, detail_kw = c_detail.message.edits[-1]
    assert "301" in detail_txt and "alice_dev" in detail_txt
    kb_cbs = [b.callback_data for row in detail_kw["reply_markup"].inline_keyboard for b in row if b.callback_data]
    assert "adm:ban:301" in kb_cbs

    # Ban user 301
    c_ban = FakeCall(101, "adm:ban:301")
    await admin_panel.cb_admin_ban_user(c_ban)
    assert await db.is_user_banned(301) is True
    kb_after_ban = [
        b.callback_data
        for row in c_ban.message.edits[-1][1]["reply_markup"].inline_keyboard
        for b in row
        if b.callback_data
    ]
    assert "adm:unban:301" in kb_after_ban

    # Unban user 301
    c_unban = FakeCall(101, "adm:unban:301")
    await admin_panel.cb_admin_unban_user(c_unban)
    assert await db.is_user_banned(301) is False

    # Self-ban & co-admin ban protection
    for protected_id in (101, 202):
        c_prot = FakeCall(101, f"adm:ban:{protected_id}")
        await admin_panel.cb_admin_ban_user(c_prot)
        assert c_prot.alerts[0][1] is True
        assert await db.is_user_banned(protected_id) is False

        # Detail card for admin hides ban button
        c_adm_det = FakeCall(101, f"adm:u:{protected_id}")
        await admin_panel.cb_admin_user_detail(c_adm_det, state)
        adm_cbs = [
            b.callback_data
            for row in c_adm_det.message.edits[-1][1]["reply_markup"].inline_keyboard
            for b in row
            if b.callback_data
        ]
        assert f"adm:ban:{protected_id}" not in adm_cbs


async def test_smart_broadcast_preview_confirm_and_delivery_report(tmpdb, monkeypatch):
    _set_admins(monkeypatch, primary=101, all_ids=(101,))
    monkeypatch.setattr(admin_panel, "BROADCAST_DELAY_SECONDS", 0.0)

    for uid in (401, 402, 403, 404, 405):
        await db.upsert_user(uid, f"u{uid}", f"User {uid}")
    await db.set_banned(405, True)  # banned user excluded

    bot = FakeBot(
        copy_errors={
            402: TelegramForbiddenError(method=CopyMessage(chat_id=402, from_chat_id=101, message_id=77), message="Forbidden: bot was blocked by the user"),
            403: [
                TelegramRetryAfter(
                    method=CopyMessage(chat_id=403, from_chat_id=101, message_id=77),
                    message="Too Many Requests",
                    retry_after=0.05,
                )
            ],
            404: RuntimeError("unexpected network glitch"),
        }
    )
    state = FakeState()

    # Open broadcast audience picker
    c_bc = FakeCall(101, "adm:bc", bot=bot)
    await admin_panel.cb_broadcast_menu(c_bc, state)
    assert "4" in c_bc.message.edits[-1][0]

    # Pick "all" audience
    c_all = FakeCall(101, "adm:bc:all", bot=bot)
    await admin_panel.cb_broadcast_all(c_all, state)
    assert await state.get_state() == admin_panel.AdminSG.broadcast_compose.state

    # Compose message -> triggers live preview + confirmation card
    m_compose = FakeMsg(101, "اطلاعیه مهم بروزرسانی چنته!", bot=bot, message_id=77)
    await admin_panel.msg_broadcast_compose(m_compose, state)
    assert (101, 101, 77) in bot.copied_messages  # live preview copied to admin!
    confirm_txt, confirm_kw = bot.edits[-1]
    assert "4" in confirm_txt
    cbs = [b.callback_data for row in confirm_kw["reply_markup"].inline_keyboard for b in row]
    assert bot.preview_action() in cbs and bot.preview_action('cancel') in cbs

    # Confirm send -> throttled delivery with retry, blocked & failure tracking
    c_send = FakeCall(101, bot.preview_action(), bot=bot)
    await admin_panel.cb_broadcast_send(c_send, state)
    assert await state.get_state() is None

    delivered_uids = [cid for cid, _, _ in bot.copied_messages if cid != 101]
    assert set(delivered_uids) == {401, 403}  # 401 ok, 403 succeeded after retry; 405 banned excluded
    report_txt = c_send.message.edits[-1][0]
    assert "گزارش ارسال همگانی" in report_txt
    assert "<code>2</code>" in report_txt  # 2 ok
    assert "<code>1</code>" in report_txt  # 1 blocked & 1 failed

    # Also test forwarded / photo compose + cancel path
    c_7d = FakeCall(101, "adm:bc:7d", bot=bot)
    await admin_panel.cb_broadcast_7d(c_7d, state)
    assert await state.get_state() == admin_panel.AdminSG.broadcast_compose.state
    m_fwd = FakeMsg(101, None, bot=bot, message_id=88, photo=[SimpleNamespace(file_id="ph1")], forward_origin={"type": "channel"})
    await admin_panel.msg_broadcast_compose(m_fwd, state)
    assert "پیام فورواردشده" in bot.edits[-1][0]
    c_cancel = FakeCall(101, bot.preview_action('cancel'), bot=bot)
    await admin_panel.cb_broadcast_cancel(c_cancel, state)
    assert await state.get_state() is None


async def test_system_dashboard_clean_temp(tmpdb, tmp_path, monkeypatch):
    _set_admins(monkeypatch, primary=101, all_ids=(101,))
    fake_temp = tmp_path / "fake_temp"
    fake_temp.mkdir()
    (fake_temp / ".gitkeep").write_text("")
    stray = fake_temp / "stale_job.tmp"
    stray.write_bytes(b"0" * 1024)
    os.utime(stray, (1, 1))
    active = fake_temp / 'active.tmp'
    active.write_text('working')
    monkeypatch.setattr(admin_panel, "TEMP_DIR", fake_temp)

    # Open system dashboard
    c_sys = FakeCall(101, "adm:sys")
    await admin_panel.cb_admin_system(c_sys, FakeState())
    assert "سیستم و حافظه SSD" in c_sys.message.edits[-1][0]

    # Confirm cleanup and retain recent work.
    c_clean = FakeCall(101, "adm:clean")
    state = FakeState()
    await admin_panel.cb_admin_clean_temp(c_clean, state)
    assert stray.exists()
    c_clean.data = c_clean.message.edits[-1][1]['reply_markup'].inline_keyboard[0][0].callback_data
    await admin_panel.cb_admin_clean_temp(c_clean, state)
    assert not stray.exists()
    assert active.exists()
    assert (fake_temp / ".gitkeep").exists()
    clean_txt = c_clean.message.edits[-1][0].replace("\u2066", "").replace("\u2069", "")
    assert "پاک‌سازی انجام شد" in clean_txt
    assert "فایل موقت: <code>1</code>" in clean_txt

async def test_movie_requests_queue_resolve_and_notify(tmpdb, monkeypatch):
    _set_admins(monkeypatch, primary=101, all_ids=(101,))
    await db.upsert_user(501, "cinema1", "Cinema One")
    await db.upsert_user(502, "cinema2", "Cinema Two")
    rid1 = await db.movie_add_request(501, "Interstellar 2014")
    rid2 = await db.movie_add_request(502, "Unknown Lost Tape")

    bot = FakeBot()
    state = FakeState()

    c_q = FakeCall(101, "adm:queues", bot=bot)
    await admin_panel.cb_admin_queues(c_q, state)
    assert "<code>2</code>" in c_q.message.edits[-1][0]

    c_mreqs = FakeCall(101, "adm:mreqs", bot=bot)
    await admin_panel.cb_admin_movie_requests(c_mreqs, state)
    assert "Interstellar 2014" in c_mreqs.message.edits[-1][0]

    # Approve request 1 -> updates DB + notifies user 501
    c_done = FakeCall(101, f"adm:mreq:{rid1}:done", bot=bot)
    await admin_panel.cb_admin_resolve_movie_request(c_done)
    assert any(uid == 501 and "Interstellar 2014" in txt for uid, txt, _ in bot.sent_messages)

    # Reject request 2 -> updates DB + notifies user 502
    c_rej = FakeCall(101, f"adm:mreq:{rid2}:rej", bot=bot)
    await admin_panel.cb_admin_resolve_movie_request(c_rej)
    assert any(uid == 502 and "Unknown Lost Tape" in txt for uid, txt, _ in bot.sent_messages)

    assert await db.admin_list_open_movie_requests() == []
    reqs_501 = await db.movie_list_requests(501)
    reqs_502 = await db.movie_list_requests(502)
    assert reqs_501[0]["status"] == "done"
    assert reqs_502[0]["status"] == "rejected"


async def test_support_tickets_queue_detail_and_inline_reply(tmpdb, monkeypatch):
    _set_admins(monkeypatch, primary=101, all_ids=(101,))
    await db.upsert_user(601, "helpee", "Helpee")
    tid = await db.ticket_create(601, "helpee", "دانلودر برای این لینک ارور می‌دهد.")

    bot = FakeBot()
    state = FakeState()

    c_tix = FakeCall(101, "adm:tix", bot=bot)
    await admin_panel.cb_admin_tickets(c_tix, state)
    assert f"#{tid}" in c_tix.message.edits[-1][0]

    c_det = FakeCall(101, f"adm:tix:{tid}", bot=bot)
    await admin_panel.cb_admin_ticket_detail(c_det, state)
    det_txt, det_kw = c_det.message.edits[-1]
    assert "دانلودر برای این لینک" in det_txt
    btns = [b for row in det_kw["reply_markup"].inline_keyboard for b in row]
    assert any(b.callback_data == f"adm:treply:{tid}" for b in btns)
    assert any(getattr(b, "copy_text", None) and b.copy_text.text == f"/reply {tid}" for b in btns)

    # Start quick reply FSM
    c_rep = FakeCall(101, f"adm:treply:{tid}", bot=bot)
    await admin_panel.cb_admin_ticket_reply_start(c_rep, state)
    assert await state.get_state() == admin_panel.AdminSG.reply_ticket.state

    # Submit reply text -> updates DB & notifies user 601
    m_rep = FakeMsg(101, "سلام! مشکل برطرف شد، دوباره امتحان کنید.", bot=bot)
    await admin_panel.msg_admin_ticket_reply(m_rep, state)
    assert await state.get_state() is None
    updated = await db.ticket_get(tid)
    assert updated["status"] == "answered"
    assert "برطرف شد" in updated["answer"]
    assert any(uid == 601 and "برطرف شد" in txt for uid, txt, _ in bot.sent_messages)
    assert "با موفقیت" in bot.edits[-1][0] and not m_rep.answers


async def test_owner_manages_roles_and_revokes_pending_reply(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    state = FakeState()
    await admin_panel.cb_admin_roles(FakeCall(101, 'adm:admins:add'), state)
    for invalid in ('101', '@alice', '-15'):
        await admin_panel.msg_admin_roles(FakeMsg(101, invalid), state)
        assert await state.get_state() == admin_panel.AdminSG.change_admin.state
    await admin_panel.msg_admin_roles(FakeMsg(101, '۳۰۳'), state)
    assert await handlers.is_admin(303)
    listing = FakeCall(101, 'adm:admins:0')
    await admin_panel.cb_admin_roles(listing, state)
    assert all(str(uid) in listing.message.edits[0][0] for uid in (101, 202, 303))
    sub = FakeMsg(303, '/admin')
    await handlers.admin(sub)
    text, kw = sub.answers[0]
    assert 'ادمین کمکی' in text and 'SSD' not in text
    assert {btn.callback_data for row in kw['reply_markup'].inline_keyboard for btn in row} == {'adm:home', 'adm:tix', 'adm:mreqs', 'adm:diag'}
    tid = await db.ticket_create(401, 'client', 'question')
    pending = FakeState()
    await admin_panel.cb_admin_ticket_reply_start(FakeCall(303, f'adm:treply:{tid}'), pending)
    await admin_panel.cb_admin_roles(FakeCall(101, 'adm:admins:remove'), state)
    await admin_panel.msg_admin_roles(FakeMsg(101, '303'), state)
    await admin_panel.msg_admin_ticket_reply(FakeMsg(303, 'stale'), pending)
    assert not await handlers.is_admin(303) and (await db.ticket_get(tid))['status'] == 'open'
    assert await pending.get_state() is None


async def test_sub_admin_operations_and_duplicate_resolution(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    tid = await db.ticket_create(404, 'client', 'question')
    bot = FakeBot()
    state = FakeState()
    await admin_panel.cb_admin_ticket_reply_start(FakeCall(202, f'adm:treply:{tid}'), state)
    await admin_panel.msg_admin_ticket_reply(FakeMsg(202, 'reply', bot=bot), state)
    assert not await db.ticket_answer(tid, 'duplicate')
    assert (await db.ticket_get(tid))['answer'] == 'reply'
    rid = await db.movie_add_request(404, 'Arrival')
    await admin_panel.cb_admin_resolve_movie_request(FakeCall(202, f'adm:mreq:{rid}:done', bot=bot))
    await admin_panel.cb_admin_resolve_movie_request(FakeCall(101, f'adm:mreq:{rid}:rej', bot=bot))
    assert (await db.movie_list_requests(404))[0]['status'] == 'done'
    assert len(bot.sent_messages) == 2


async def test_sub_admin_denied_owner_callbacks_and_fsm(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    for data in ('adm:admins', 'adm:admins:add', 'adm:admins:remove', 'adm:admins:0', 'adm:backup',
                 'adm:maint', 'adm:sys', 'adm:clean', 'adm:chan:clr', 'adm:chan:set', 'adm:chan:tog',
                 'adm:users', 'adm:ban:400', 'adm:bc', 'adm:bc:all', 'adm:bc:send'):
        call = FakeCall(202, data)
        await admin_panel.router.callback_query.trigger(call, state=FakeState())
        assert call.alerts == [(admin_panel.OWNER_ONLY, True)], data
    for fn in (admin_panel.msg_admin_roles, admin_panel.msg_admin_channel_set,
               admin_panel.msg_admin_user_search, admin_panel.msg_broadcast_compose):
        state = FakeState()
        await state.update_data(admin_action='add')
        msg = FakeMsg(202, '400')
        await fn(msg, state)
        assert admin_panel.OWNER_ONLY in msg.answers[0][0]
    assert not await handlers.is_admin(400)


async def test_broadcast_count_matches_audience_without_loading_ids(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    for uid in (401, 402, 403):
        await db.upsert_user(uid, 'test', 'User')
    await db.set_banned(401, True)
    async with db._connect() as conn:
        await conn.execute("UPDATE users SET last_seen=datetime('now','-8 days') WHERE user_id=402")
        await conn.commit()
    assert await db.admin_broadcast_counts() == (2, 1)
    monkeypatch.setattr(db, 'admin_list_broadcast_targets', None)
    await admin_panel.cb_broadcast_menu(FakeCall(101, 'adm:bc'), FakeState())


def test_admin_keyboards_neutral_style_and_callback_length_invariants():
    sample_users = [{"user_id": 123456789012, "username": "long_username_here", "full_name": "Test User", "is_banned": False}]
    sample_reqs = [{"id": 99999, "query": "A Very Long Movie Title Request"}]
    sample_tix = [{"id": 99999, "user_id": 123456789012, "message": "Long support ticket body text"}]
    keyboards = [
        admin_panel.dashboard_kb(False),
        admin_panel.dashboard_kb(True),
        admin_panel.users_list_kb(sample_users, show_retry_search=True),
        admin_panel.user_detail_kb(123456789012, is_banned=False),
        admin_panel.user_detail_kb(123456789012, is_banned=True),
        admin_panel.broadcast_audience_kb(100, 25),
        admin_panel.broadcast_confirm_kb(),
        admin_panel.system_kb(False),
        admin_panel.system_kb(True),
        admin_panel.queues_kb(5, 3),
        admin_panel.movie_requests_kb(sample_reqs),
        admin_panel.tickets_list_kb(sample_tix),
        admin_panel.ticket_detail_kb(sample_tix[0]),
    ]
    for kb in keyboards:
        for row in kb.inline_keyboard:
            for btn in row:
                assert getattr(btn, "style", None) is None
                if btn.callback_data is not None:
                    assert btn.callback_data.startswith("adm:")
                    assert len(btn.callback_data.encode("utf-8")) <= 64

    # Router wiring check
    assert admin_panel.router in handlers.router.sub_routers


async def test_mandatory_chat_management(tmpdb, monkeypatch):
    from unittest.mock import AsyncMock
    _set_admins(monkeypatch)
    state = FakeState()
    bot = FakeBot()
    bot.id = 55
    bot.get_chat = AsyncMock(return_value=SimpleNamespace(id=-123, type='channel', title='News', username='news_demo'))
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status='member'))
    msg = FakeMsg(101, '@news_demo', bot=bot)
    await admin_panel.msg_join(msg, state)
    assert not await db.mandatory_chats() and 'مدیر' in msg.answers[-1][0]
    bot.get_chat_member.return_value.status = 'administrator'
    await admin_panel.msg_join(msg, state)
    await db.init_db()
    target, = await db.mandatory_chats(active_only=True)
    assert target['invite_url'] == 'https://t.me/news_demo'
    for op, count in [('off', 0), ('on', 1), ('remove', 0)]:
        await admin_panel.cb_join(FakeCall(101, f"adm:join:{op}:{target['id']}", bot=bot), state)
        assert len(await db.mandatory_chats(active_only=True)) == count
    assert not await db.mandatory_chats()


async def test_private_gate_live_recheck_and_roles(tmpdb, monkeypatch):
    from unittest.mock import AsyncMock
    from core import middlewares as mw
    _set_admins(monkeypatch)
    mw.clear_channel_cache()
    await db.save_mandatory_chat(-123, 'News', 'https://t.me/news_demo')
    await db.save_mandatory_chat(-456, 'Club', 'https://t.me/+Club')
    bot = FakeBot()
    bot.get_chat_member = AsyncMock(side_effect=[SimpleNamespace(status='member'),
        SimpleNamespace(status='restricted', is_member=False)])
    gate = AccessAndThrottleMiddleware()
    handler = AsyncMock(return_value='allowed')
    msg = FakeMsg(404, '/start lm_123', bot=bot)
    msg.chat.type = 'private'
    assert await gate(handler, msg, {}) is None
    handler.assert_not_awaited()
    text, opts = msg.answers[-1]
    rows = opts['reply_markup'].inline_keyboard
    assert '<blockquote>' in text and len(rows) == 2 and rows[0][0].url.endswith('+Club')
    assert rows[1][0].callback_data == 'core:chkjoin'
    for uid in (101, 202):
        assert await gate(handler, msg, {'event_from_user': SimpleNamespace(id=uid)}) == 'allowed'
    msg.chat.type = 'group'
    assert await gate(handler, msg, {}) == 'allowed'
    assert bot.get_chat_member.await_count == 2
    msg.chat.type = 'private'
    bot.get_chat_member.side_effect = RuntimeError('offline')
    check = FakeCall(404, 'core:chkjoin', msg=msg)
    await handlers.cb_verify_channel_join(check)
    assert check.alerts[-1][1]
    bot.get_chat_member.side_effect = None
    bot.get_chat_member.return_value = SimpleNamespace(status='member')
    monkeypatch.setattr(handlers, 'send_start_links', AsyncMock(), raising=False)
    await handlers.cb_verify_channel_join(check)
    assert not check.alerts[-1][1] and bot.get_chat_member.await_count == 6
    assert await gate(handler, msg, {}) == 'allowed'
    mw.clear_channel_cache()


async def test_direct_message_preview_scope_and_blocked_users(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    await db.upsert_user(888, 'user_8', 'One')
    await db.upsert_user(1888, 'usera8', 'Two')
    assert [u['user_id'] for u in await db.admin_search_users('@USER_8')] == [888]
    assert [u['user_id'] for u in await db.admin_search_users('888')] == [888]
    state, bot = FakeState(), FakeBot()
    await admin_panel.cb_admin_ban_user(FakeCall(101, 'adm:ban:888'))
    assert [u['user_id'] for u in await db.admin_search_users('', banned=True)] == [888]
    await admin_panel.cb_messages(FakeCall(101, 'adm:dm'), state)
    await admin_panel.msg_direct_id(FakeMsg(101, '888'), state)
    assert await state.get_state() == admin_panel.AdminSG.direct_id.state
    await admin_panel.cb_admin_unban_user(FakeCall(101, 'adm:unban:888'))
    await admin_panel.msg_direct_id(FakeMsg(101, '888'), state)
    msg = FakeMsg(101, 'hello', bot=bot)
    await admin_panel.msg_broadcast_compose(msg, state)
    call = FakeCall(101, bot.preview_action(), bot=bot)
    call.message.message_id = 76
    await admin_panel.cb_broadcast_send(call, state)
    assert bot.copied_messages == [(101, 101, 10)]
    call.message.message_id = 10
    await admin_panel.cb_broadcast_send(call, state)
    await admin_panel.cb_broadcast_send(call, state)
    assert bot.copied_messages == [(101, 101, 10), (888, 101, 999)]


async def test_owner_only_messaging_and_join(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    for uid in (202, 303):
        for fn, data in [(admin_panel.cb_join, 'adm:join:add'), (admin_panel.cb_messages, 'adm:dm:444'),
                         (admin_panel.cb_broadcast_7d, 'adm:bc:7d'), (admin_panel.cb_admin_users, 'adm:list:banned:0')]:
            call, state = FakeCall(uid, data), FakeState()
            await fn(call, state)
            assert call.alerts[-1][1] and await state.get_state() is None


async def test_active_broadcast_excludes_old_and_banned(tmpdb, monkeypatch):
    _set_admins(monkeypatch)
    for uid in (401, 402, 403):
        await db.upsert_user(uid, 'name', 'User')
    await db.set_banned(403)
    async with db._connect() as conn:
        await conn.execute("UPDATE users SET last_seen=datetime('now','-10 days') WHERE user_id=402")
        await conn.commit()
    state, bot = FakeState(), FakeBot()
    await admin_panel.cb_broadcast_7d(FakeCall(101, 'adm:bc:7d'), state)
    await admin_panel.msg_broadcast_compose(FakeMsg(101, 'news', bot=bot), state)
    await admin_panel.cb_broadcast_send(FakeCall(101, bot.preview_action(), bot=bot), state)
    assert [row[0] for row in bot.copied_messages] == [101, 401]

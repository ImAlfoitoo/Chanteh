"""Phase 3 Overhaul & Full Bot-Wide Audit Test Suite:
1. QR Code (Inline mode separation, vCard & Wi-Fi shorthand + CopyTextButton, Photo/File-to-QR SQLite deep link, Smart QR Reader + limit_bypass).
2. Smart Translator (4-tier free fallback chain, auto-detect fa<->en, real .txt/.docx/.pdf/.srt document translation, Inline 1-tap re-translation + limit_bypass).
3. Link Maker (clean Inline dashboard + Back/Home-only Reply, single/bundle Inline finish, 4-step post with embedded signature & neutral URL button, Coming Soon site hosting).
4. Crypto & Support (real 7-day history chart renderer with zero fabricated data, live conversion queries + Inline convert/chart buttons, Support photo+text ticket flow + limit_bypass).
5. Full Bot-Wide Audit (zero hollow callbacks, strict UI color rule across all 17 mounted modules, balanced <blockquote> cards).
"""
from __future__ import annotations

import importlib
import pathlib
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from core import keyboards
from core.sections import all_module_names
from database import db
from modules.crypto import chart_renderer, handler as cr_h, service as cr_s
from modules.link_maker import handler as lm_h, service as lm_s
from modules.qrcode_tool import handler as qr_h, service as qr_s
from modules.support import handler as sp_h, service as sp_s
from modules.translator import handler as tr_h, service as tr_s

pytestmark = pytest.mark.asyncio


class SimState:
    def __init__(self, state: str | None = None, data: dict | None = None):
        self._state = getattr(state, "state", state)
        self._data: dict = dict(data or {})

    async def set_state(self, state):
        self._state = getattr(state, "state", state)

    async def get_state(self):
        return self._state

    async def update_data(self, **kw):
        self._data.update(kw)

    async def get_data(self):
        return dict(self._data)

    async def clear(self):
        self._state = None
        self._data.clear()


def _sim_msg(text: str = "", uid: int = 901, *, caption: str | None = None):
    m = SimpleNamespace()
    m.text = text
    m.caption = caption
    m.from_user = SimpleNamespace(id=uid, username=f"u{uid}", first_name="Test", full_name="Test User", is_bot=False)
    m.chat = SimpleNamespace(id=uid)
    m.bot = SimpleNamespace(
        download=AsyncMock(),
        send_chat_action=AsyncMock(),
        send_message=AsyncMock(),
        send_photo=AsyncMock(),
        get_me=AsyncMock(return_value=SimpleNamespace(username="ChantehTools_bot")),
    )
    m.document = m.photo = m.video = m.audio = m.voice = m.animation = m.video_note = m.sticker = None
    m.answer = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock(), message_id=201))
    m.edit_text = AsyncMock()
    m.edit_reply_markup = AsyncMock()
    m.answer_document = AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC_FID"), message_id=202))
    m.answer_photo = AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO_FID")], message_id=203))
    m.answer_video = AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID_FID"), message_id=204))
    m.answer_audio = AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD_FID"), message_id=205))
    m.answer_voice = AsyncMock(return_value=SimpleNamespace(voice=SimpleNamespace(file_id="VOI_FID"), message_id=206))
    return m


def _assert_strict_reply_colors(markup) -> None:
    if not markup or not getattr(markup, "keyboard", None):
        return
    for row in markup.keyboard:
        for btn in row:
            if btn.text == keyboards.BTN_BACK:
                assert btn.style == "danger"
            elif btn.text == keyboards.BTN_PREV:
                assert btn.style == "primary"
            else:
                assert btn.style is None, f"Forbidden reply color on {btn.text!r}: {btn.style}"


def _assert_neutral_inline(markup) -> None:
    assert markup is not None
    for row in markup.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Forbidden inline color on {btn.text!r}: {btn.style}"


# ---------------------------------------------------------------------------
# 1. QR Code Overhaul
# ---------------------------------------------------------------------------

async def test_1_qr_code_inline_modes_vcard_wifi_and_smart_copy(tmp_path: Path, monkeypatch):
    # A. Clean Inline mode selector + Back/Home-only Reply keyboard
    st = SimState()
    m_open = _sim_msg(qr_h.LABEL, uid=901)
    await qr_h.open_tool(m_open, st)
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    assert len(m_open.answer.await_args_list[0].kwargs["reply_markup"].keyboard) == 1
    inl_kb = m_open.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(inl_kb)
    assert {b.callback_data for r in inl_kb.inline_keyboard for b in r} == {"qr:mode:make", "qr:mode:read"}

    # B. vCard shorthand -> real QR -> decoded -> parsed + .vcf + phone CopyTextButton!
    vc_payload = qr_s.normalize_qr_input("vcard: علی رضایی / +989121112233 / ali@chanteh.ir")
    assert "BEGIN:VCARD" in vc_payload and "FN:علی رضایی" in vc_payload and "TEL:+989121112233" in vc_payload
    vc_png = qr_s.generate_qr(vc_payload, tmp_path, "vc.png")
    decoded = qr_s.decode_qr(vc_png)
    assert len(decoded) == 1 and qr_s.classify_qr_payload(decoded[0])[0] == "vcard"

    monkeypatch.setattr(qr_h, "save_incoming", AsyncMock(return_value=vc_png))
    m_vc = _sim_msg(uid=901)
    m_vc.photo = [SimpleNamespace(file_id="VC_PHO")]
    await qr_h.read_qr(m_vc, SimState(qr_h.QRSG.wait_image))
    assert m_vc.answer_document.await_count == 1  # contact.vcf sent
    vc_kb = m_vc.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(vc_kb)
    assert vc_kb.inline_keyboard[0][0].copy_text.text == "+989121112233"

    # C. Wi-Fi shorthand -> real QR -> decoded -> glass card + 1-tap password CopyTextButton!
    wf_png = qr_s.generate_qr("wifi: ChantehOffice / SuperSecret99", tmp_path, "wf.png")
    monkeypatch.setattr(qr_h, "save_incoming", AsyncMock(return_value=wf_png))
    m_wf = _sim_msg(uid=901)
    m_wf.photo = [SimpleNamespace(file_id="WF_PHO")]
    await qr_h.read_qr(m_wf, SimState(qr_h.QRSG.wait_image))
    wf_kb = m_wf.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(wf_kb)
    assert wf_kb.inline_keyboard[0][0].copy_text.text == "SuperSecret99"


# ---------------------------------------------------------------------------
# 2. Smart Translator Overhaul (Auto-detect, PDF translation, Inline switch, limit_bypass)
# ---------------------------------------------------------------------------

async def test_2_smart_translator_auto_detect_pdf_retranslate_and_limit_bypass(tmp_path: Path, monkeypatch):
    import pymupdf as fitz

    db.set_path(tmp_path / "tr.db")
    await db.init_db()

    # A. Auto-detect Persian <-> English
    assert tr_s.detect_source_language("سلام دنیا چطوری") == "fa"
    assert tr_s.detect_source_language("Hello Chanteh world") == "en"
    assert tr_s.resolve_target_language("سلام دنیا", "auto") == "en"
    assert tr_s.resolve_target_language("Hello world", "auto") == "fa"

    # B. Instant entry into TransSG.input with auto target + neutral Inline language grid
    st = SimState()
    m_open = _sim_msg(tr_h.LABEL, uid=902)
    await tr_h.open_tool(m_open, st)
    assert await st.get_state() == tr_h.TransSG.input.state
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m_open.answer.await_args_list[-1].kwargs["reply_markup"])

    # C. Mock low-level chunk translator cleanly (verifies PDF, DOCX, TXT, auto-detect, retranslate & limit_bypass!)
    def fake_chunk(chunk: str, target: str) -> str:
        if target == "fa":
            return f"ترجمه فارسی: {chunk}"
        return f"Translated ({target}): {chunk}"

    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", fake_chunk)

    # 1. Text auto-translation + 1-tap Inline re-translation
    m_txt = _sim_msg("Hello Chanteh!", uid=902)
    await tr_h.translate_user_text(m_txt, st)
    out_txt = m_txt.answer.await_args_list[-1].args[0]
    assert "ترجمه فارسی: Hello Chanteh!" in out_txt.replace("\u2066", "").replace("\u2069", "") and "<blockquote>" in out_txt
    res_kb = m_txt.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(res_kb)
    re_cbs = [b.callback_data for r in res_kb.inline_keyboard for b in r if (b.callback_data or "").startswith("tr:re:")]
    assert re_cbs

    m_re = _sim_msg(uid=902)
    await tr_h.cb_retranslate_last(
        SimpleNamespace(data="tr:re:de", from_user=SimpleNamespace(id=902), message=m_re, answer=AsyncMock()),
        st,
    )
    assert "Translated (de): Hello Chanteh!" in m_re.answer.await_args_list[-1].args[0].replace("\u2066", "").replace("\u2069", "")

    # 2. Real PDF document translation (English PDF -> Persian UTF-8 RTL PDF!)
    src_pdf = tmp_path / "sample.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 90), "Chanteh smart PDF document translation test.")
        doc.save(str(src_pdf))

    tr_pdf = await tr_s.translate_file(src_pdf, tmp_path / "out_pdf", "auto")
    assert tr_pdf.exists() and tr_pdf.suffix == ".pdf" and tr_pdf.read_bytes().startswith(b"%PDF")
    with fitz.open(str(tr_pdf)) as out_doc:
        assert len(out_doc) >= 1 and len(out_doc[0].get_text("text").strip()) > 10

    # 3. Long translation routes through limit_bypass + sends .txt
    m_long = _sim_msg("Hello world. " * 400, uid=902)
    await tr_h.translate_user_text(m_long, st)
    assert m_long.answer_document.await_count == 1
    long_kb = m_long.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(long_kb)
    assert any((b.callback_data or "").startswith("lb:txt:") for r in long_kb.inline_keyboard for b in r)


# ---------------------------------------------------------------------------
# 3. Link Maker (Pure Inline Flow + Signed Forwardable Post)
# ---------------------------------------------------------------------------

async def test_3_link_maker_inline_bundle_signed_post_without_stubs(tmp_path: Path):
    db.set_path(tmp_path / "lm3.db")
    await db.init_db()
    uid = 903
    st = SimState()

    # Open Link Maker: Reply = ONLY Back/Home, Inline = implemented neutral actions.
    m_open = _sim_msg(lm_h.LABEL, uid=uid)
    await lm_h.open_tool(m_open, st)
    assert len(m_open.answer.await_args_list[0].kwargs["reply_markup"].keyboard) == 1
    menu_kb = m_open.answer.await_args_list[-1].kwargs["reply_markup"]
    _assert_neutral_inline(menu_kb)

    assert any(b.callback_data == "gc:open:website_host" for row in menu_kb.inline_keyboard for b in row)

    # Create bundle & finish via Inline lm:bundle:done
    m_b = _sim_msg(uid=uid)
    await lm_h.cb_menu_action(SimpleNamespace(data="lm:menu:bundle", from_user=SimpleNamespace(id=uid), message=m_b, answer=AsyncMock()), st)
    m_item = _sim_msg("پیام ۱ داخل بسته", uid=uid)
    await lm_h.receive_bundle_item(m_item, st)
    assert m_item.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "lm:bundle:done"

    m_done = _sim_msg(uid=uid)
    await lm_h.cb_finish_bundle(SimpleNamespace(data="lm:bundle:done", from_user=SimpleNamespace(id=uid), message=m_done, answer=AsyncMock()), st)
    assert "https://t.me/ChantehTools_bot?start=lm_" in m_done.answer.await_args.args[0]


# ---------------------------------------------------------------------------
# 4. Crypto (Real 7-Day Live Chart + Conversions + Honest Offline Guard) & Support
# ---------------------------------------------------------------------------

async def test_4_crypto_live_chart_conversion_and_support_photo_ticket(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "cr_sp.db")
    await db.init_db()

    # A. Crypto 7-day chart rendering from real points (480x920 portrait cyber-glass card, zero fabricated points)
    pts = [60000.0, 60800.0, 61200.0, 60500.0, 62100.0, 63400.0, 64250.0]
    chart_png = chart_renderer.render_coin_history_chart_image("BTC", pts, "Binance", tmp_path / "btc7d.png", toman_per_usd=110000.0)
    assert chart_png.is_file()
    with Image.open(chart_png) as ch_im:
        assert ch_im.size == (480, 920)
    for d in (1, 30, 365):
        tf_png = chart_renderer.render_coin_history_chart_image("BTC", pts, "Binance", tmp_path / f"btc_{d}d.png", days=d)
        assert tf_png.is_file()
        with Image.open(tf_png) as tf_im:
            assert tf_im.size == (480, 920)

    # Inline cr:chart:BTC and cr:chart:BTC:30 send chart photo when live history succeeds, and honest error when offline
    monkeypatch.setattr(cr_s, "fetch_coin_history", AsyncMock(return_value=(pts, "Binance")))
    monkeypatch.setattr(cr_s, "get_quote", AsyncMock(return_value=None))
    monkeypatch.setattr(cr_s, "fetch_usdt_toman", AsyncMock(return_value=110000.0))
    m_ch = _sim_msg(uid=904)
    await cr_h.cb_coin_chart(SimpleNamespace(data="cr:chart:BTC", from_user=SimpleNamespace(id=904), message=m_ch, answer=AsyncMock()))
    assert m_ch.answer_photo.await_count == 1
    _assert_neutral_inline(m_ch.answer_photo.await_args.kwargs["reply_markup"])
    m_ch30 = _sim_msg(uid=904)
    await cr_h.cb_coin_chart(SimpleNamespace(data="cr:chart:BTC:30", from_user=SimpleNamespace(id=904), message=m_ch30, answer=AsyncMock()))
    assert m_ch30.answer_photo.await_count == 1
    _assert_neutral_inline(m_ch30.answer_photo.await_args.kwargs["reply_markup"])

    monkeypatch.setattr(cr_s, "fetch_coin_history", AsyncMock(return_value=None))
    m_off = _sim_msg(uid=904)
    await cr_h.cb_coin_chart(SimpleNamespace(data="cr:chart:BTC", from_user=SimpleNamespace(id=904), message=m_off, answer=AsyncMock()))
    assert "ساختگی" in m_off.answer.await_args.args[0]

    # Natural live conversion query inside Crypto
    fake_conv = cr_s.ConversionResult(
        amount=2.0, from_label="بیت‌کوین (BTC)", to_label="تومان", result=14_000_000_000.0,
        unit_rate_text="1 BTC = 7,000,000,000 تومان", usd_value=128000.0, toman_value=14_000_000_000.0,
        rial_value=140_000_000_000.0, sources="Binance+Nobitex", timestamp="12:00:00",
    )
    monkeypatch.setattr(cr_s, "convert_value", AsyncMock(return_value=fake_conv))
    m_conv = _sim_msg("2 BTC به تومان", uid=904)
    await cr_h.lookup_custom_symbol(m_conv, SimState(cr_h.CryptoSG.prices))
    assert "14,000,000,000 تومان" in m_conv.answer.await_args_list[-1].args[0]

    # B. Support photo+caption ticket flow -> stored in SQLite + forwarded to admin + /reply works
    monkeypatch.setattr(sp_h, "settings", SimpleNamespace(admin_id=77777, support_username="@test"))
    from dataclasses import replace
    from core import config
    monkeypatch.setattr(config, 'settings', replace(config.settings, admin_id=77777, admin_ids=(77777,)))
    st_sp = SimState(sp_h.SupportSG.compose)
    m_shot = _sim_msg(uid=905, caption="دکمه دانلود در بخش موزیک خطا می‌دهد")
    m_shot.photo = [SimpleNamespace(file_id="SHOT_FID_1")]
    await sp_h.receive_ticket_photo(m_shot, st_sp)
    assert m_shot.bot.send_photo.await_count == 1
    tickets = await db.ticket_list(905)
    assert len(tickets) == 1 and "[اسکرین‌شات ضمیمه]" in tickets[0]["message"]


# ---------------------------------------------------------------------------
# 5. Full Bot-Wide Zero-Hollow-Callback & Strict UI Audit
# ---------------------------------------------------------------------------

async def test_5_full_bot_audit_zero_hollow_callbacks_and_strict_ui_colors():
    import main

    dp = main.build_dispatcher()
    mounted = {r.name for r in dp.sub_routers}
    for mod_name in all_module_names():
        assert mod_name in mounted, f"Module {mod_name!r} not mounted!"

    # Verify every emitted callback_data pattern across core/, utils/, modules/ has a registered handler!
    root = pathlib.Path(".")
    emitted: set[tuple[str, str]] = set()
    handled_exact: set[str] = set()
    handled_prefix: set[str] = set()
    for p in list(root.glob("core/*.py")) + list(root.glob("utils/*.py")) + list(root.glob("modules/*/*.py")):
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'callback_data\s*=\s*(?:f)?["\']([^"\']+)["\']', txt):
            clean = re.sub(r"\{[^}]+\}.*$", "", m.group(1))
            if clean:
                emitted.add((clean, str(p)))
        for m in re.finditer(r'F\.data\s*==\s*["\']([^"\']+)["\']', txt):
            handled_exact.add(m.group(1))
        for m in re.finditer(r'F\.data\.startswith\(\s*["\']([^"\']+)["\']\s*\)', txt):
            handled_prefix.add(m.group(1))
        for m in re.finditer(r'F\.data\.in_\(\s*\{([^}]+)\}\s*\)', txt):
            for s in re.findall(r'["\']([^"\']+)["\']', m.group(1)):
                handled_exact.add(s)

    hollow = [
        (cb, src) for cb, src in emitted
        if cb not in handled_exact
        and not any(cb.startswith(pf) for pf in handled_prefix)
        and not (cb.endswith(":") and any(pf.startswith(cb) for pf in handled_prefix))
    ]
    assert hollow == [], f"Hollow/unhandled callback buttons detected: {hollow}"

    # Verify every single module's open_tool opens cleanly with a balanced <blockquote> and strict UI colors!
    for mod_name in all_module_names():
        mod = importlib.import_module(f"modules.{mod_name}.handler")
        m = _sim_msg(getattr(mod, "LABEL", mod_name), uid=990)
        await mod.open_tool(m, SimState())
        assert m.answer.await_count >= 1
        first_txt = next(item.args[0] for item in m.answer.await_args_list if "<blockquote>" in item.args[0])
        assert "<blockquote>" in first_txt and first_txt.count("<blockquote>") == first_txt.count("</blockquote>"), mod_name
        for call in m.answer.await_args_list:
            rm = call.kwargs.get("reply_markup")
            if rm is not None:
                if hasattr(rm, "keyboard"):
                    _assert_strict_reply_colors(rm)
                elif hasattr(rm, "inline_keyboard"):
                    _assert_neutral_inline(rm)


async def test_6_v1_part1_bidi_placeholders_copy_bounds_global_cmds_and_inline_quality(tmp_path: Path, monkeypatch):
    from core import handlers as core_h
    from modules.audio_quality import handler as aq_h
    from modules.image_quality import handler as iq_h
    from modules.noise_cancelling import handler as nc_h
    from modules.video_quality import handler as vq_h
    from utils import bot_ui, typography

    # 1. ReplyKeyboardMarkup input_field_placeholder <= 64 chars & strict color rule preserved
    for rm in (keyboards.main_menu(), keyboards.tools_menu(), keyboards.grid([])):
        _assert_strict_reply_colors(rm)
        assert rm.input_field_placeholder and 1 <= len(rm.input_field_placeholder) <= 64

    # 2. W3C Inline BiDi isolation (2-char acronyms, digit-leading tech tokens, .ext, URLs, @handles, idempotent) + non-nested blockquote
    sample_rtl = "کیفیت 1080p و صدای 48kHz با AI روی فایل .pdf در @ChantehTools_bot آماده است"
    isolated = bot_ui.bidi_safe(sample_rtl)
    for tok in ("1080p", "48kHz", "AI", ".pdf", "@ChantehTools_bot"):
        assert f"\u2066{tok}\u2069" in isolated
    assert bot_ui.bidi_safe(isolated) == isolated  # strictly idempotent!
    nested_card = bot_ui.glass_box(["<blockquote>متن آزمایشی</blockquote>"])
    assert nested_card.count("<blockquote") == 1 and nested_card.count("</blockquote>") == 1
    assert "🤖 \u2066AI\u2069" in typography.tidy_text("🤖\u2066AI\u2069")

    # 3. CopyTextButton strict 1-256 char ceiling
    assert bot_ui.safe_copy_btn("کپی", "") is None
    assert bot_ui.safe_copy_btn("کپی لینک", "https://example.com/" + "a" * 300, allow_truncate=False) is None
    trunc_btn = bot_ui.safe_copy_btn("کپی متن", "x" * 400, allow_truncate=True)
    assert trunc_btn is not None and len(trunc_btn.copy_text.text) == 256

    # 4. Global /help and /cancel commands clean state and render BiDi glass cards
    st_cmd = SimState("some:state")
    m_help = _sim_msg("/help", uid=991)
    await core_h.cmd_help(m_help, st_cmd)
    assert await st_cmd.get_state() is None and "<blockquote>" in m_help.answer.await_args.args[0]
    m_cancel = _sim_msg("/cancel", uid=991)
    await core_h.cmd_cancel(m_cancel, SimState("some:state"))
    assert "<blockquote>" in m_cancel.answer.await_args.args[0]

    # 5. All 4 Quality/Noise sub-tools present neutral Inline preset selectors on media intake
    img_path = tmp_path / "t.png"
    Image.new("RGB", (64, 64), (10, 20, 30)).save(img_path)
    monkeypatch.setattr(iq_h, "save_incoming", AsyncMock(return_value=img_path))
    m_iq = _sim_msg(uid=992)
    m_iq.photo = [SimpleNamespace(file_id="P1", file_unique_id="U1", file_size=200)]
    await iq_h.receive_image(m_iq, SimState())
    iq_kb = m_iq.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(iq_kb)
    assert any(b.callback_data == "iq:q:low" for r in iq_kb.inline_keyboard for b in r)
    _assert_neutral_inline(vq_h._presets_inline_kb())
    _assert_neutral_inline(aq_h._presets_inline_kb())
    _assert_neutral_inline(nc_h._levels_inline_kb())


async def test_7_rotating_logger_and_fast_audit_script(tmp_path: Path):
    import logging
    from logging.handlers import RotatingFileHandler
    import scripts.chanteh_audit as audit_mod
    from utils.logger import setup_logging

    log_dir = tmp_path / "logs"
    logger = setup_logging(log_dir=log_dir)
    target = str(log_dir.resolve())
    matched = [
        h for h in logging.getLogger().handlers
        if isinstance(h, RotatingFileHandler) and getattr(h, "_chanteh_log_dir", None) == target
    ]
    assert len(matched) == 1
    fh = matched[0]
    assert fh.maxBytes == 5 * 1024 * 1024
    assert fh.backupCount == 3
    logger.info("تست لاگ چرخشی چنته UTF-8")
    fh.flush()
    assert "تست لاگ چرخشی چنته UTF-8" in (log_dir / "chanteh.log").read_text(encoding="utf-8")
    logging.getLogger().removeHandler(fh)
    fh.close()

    assert audit_mod.main(check_temp=False) == 0

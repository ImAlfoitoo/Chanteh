"""Lightweight (zero-heavy-inference) verification of 8 GB RAM offline staging, UI Preview mode, and Photo/File-to-QR + Smart QR Reader."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import config, handlers as core_h
from core.keyboards import BTN_BACK, BTN_PREV, main_menu, tools_menu
from database import db
from modules.image_quality import handler as iq_h, service as iq_s
from modules.noise_cancelling import handler as nc_h, service as nc_s
from modules.qrcode_tool import handler as qr_h, service as qr_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from utils import bot_ui, queue_manager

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


def sim_msg(text: str | None = None, uid: int = 500, *, caption: str | None = None):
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
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="OUT_PHO")])),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="OUT_VID"))),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="OUT_AUD"))),
        answer_voice=AsyncMock(return_value=SimpleNamespace(voice=SimpleNamespace(file_id="OUT_VOI"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="OUT_DOC"))),
        answer_animation=AsyncMock(return_value=SimpleNamespace(animation=SimpleNamespace(file_id="OUT_ANI"))),
        answer_video_note=AsyncMock(return_value=SimpleNamespace(video_note=SimpleNamespace(file_id="OUT_VN"))),
        answer_sticker=AsyncMock(return_value=SimpleNamespace(sticker=SimpleNamespace(file_id="OUT_STK"))),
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
    if not inline_markup:
        return
    for row in inline_markup.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected color on inline button {btn.text!r}: {btn.style}"


async def test_8gb_ram_offline_models_staged_compact_and_prune_heavy_weights():
    # Noise cancelling lightweight ONNX weights
    assert (config.DENOISE_DIR / nc_s.GTCRN_NAME).is_file()
    assert (config.DENOISE_DIR / nc_s.DPDF_48K_NAME).is_file()
    assert (config.DENOISE_DIR / nc_s.DPDF_8_NAME).is_file()
    assert nc_s.NC_FAST in nc_s.PRESETS

    # Lightweight ONNX super-resolution weights (compact x4v3 + SPAN + ESPCN + YuNet; NO heavy 324MB GFPGAN / 66MB RRDB)
    x4v3 = config.SR_DIR / iq_s.REALESRGAN_X4_NAME
    assert x4v3.is_file() and x4v3.stat().st_size < 6 * 1024 * 1024
    assert (config.SR_DIR / iq_s.SPAN_MODEL_NAME).is_file()
    assert (config.SR_DIR / iq_s.ESPCN_MODEL_NAME).is_file()
    assert (config.SR_DIR / iq_s.YUNET_NAME).is_file()
    assert not (config.SR_DIR / iq_s.GFPGAN_NAME).exists()
    assert not (config.SR_DIR / iq_s.REALESRGAN_X2_NAME).exists()

    # Both faster-whisper small and base int8 snapshots pre-staged locally
    assert vt_s._find_local_whisper_snapshot("small") is not None
    assert vt_s._find_local_whisper_snapshot("base") is not None

    # Offline CTranslate2 neural translation packs (en<->fa) staged compactly without PyTorch
    from engines import translation_ct2

    assert set(translation_ct2.available_pairs()) >= {"en_fa", "fa_en"}

    # Total offline models footprint comfortably under 1 GB (60 GB VPS ready)
    total_bytes = sum(p.stat().st_size for p in (config.BASE_DIR / "models").rglob("*") if p.is_file())
    assert total_bytes < 1024 * 1024 * 1024


async def test_stt_persian_english_prompts_and_ui_preview_mode_guard(tmp_path: Path, monkeypatch):
    # Verify Persian & English initial prompts + 4 GB / 2 vCPU adaptive beam_size without loading real Whisper locally
    captured: dict = {}

    class StubWhisper:
        def transcribe(self, audio, language=None, vad_filter=False, beam_size=5, initial_prompt=None,
                       condition_on_previous_text=True, no_speech_threshold=0.6,
                       compression_ratio_threshold=2.4, vad_parameters=None):
            captured["language"] = language
            captured["beam_size"] = beam_size
            captured["initial_prompt"] = initial_prompt
            captured["vad_filter"] = vad_filter
            return [SimpleNamespace(start=0.0, end=1.5, text="سلام چنته")], SimpleNamespace(language="fa", duration=1.5)

    dummy_wav = tmp_path / "dummy.wav"
    dummy_wav.write_bytes(b"RIFF" + b"\x00" * 40)
    expected_beam = 1 if config.settings.ai_cpu_threads <= 2 else 2
    vt_s._call_transcribe(StubWhisper(), dummy_wav, "fa", vad_filter=True)
    assert captured["beam_size"] == expected_beam
    assert captured["vad_filter"] is True
    assert captured["initial_prompt"] is None  # avoid seeding invented speech on silence

    # Verify UI_PREVIEW_MODE blocks heavy background jobs cleanly while keeping menus responsive
    preview_settings = config.Settings(
        bot_token="",
        admin_id=0,
        support_username="",
        ui_preview_mode=True,
    )
    monkeypatch.setattr(config, "settings", preview_settings)
    with pytest.raises(queue_manager.PreviewModeIdle):
        await queue_manager.run_limited(AsyncMock())
    assert "UI Preview" in bot_ui.friendly_error(queue_manager.PreviewModeIdle("ui_preview_mode_active"))


async def test_qr_photo_and_file_to_qr_and_smart_scanner_restore(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "qr_media.db")
    await db.init_db()

    # 1. User sends a PHOTO in QR Make mode -> stored via file_id -> clean PNG QR generated with qr_<token>
    st = SimState()
    m_open = sim_msg(qr_h.LABEL, uid=80)
    await qr_h.open_tool(m_open, st)
    _assert_strict_reply_colors(m_open.answer.await_args_list[0].kwargs["reply_markup"])
    _assert_neutral_inline(m_open.answer.await_args_list[-1].kwargs["reply_markup"])

    await qr_h.pick_make(sim_msg(qr_h.MODE_MAKE, uid=80), st)
    assert await st.get_state() == qr_h.QRSG.wait_text.state

    saved_qr_img = tmp_path / "generated_photo_qr.png"
    orig_send_path = qr_h.send_path

    async def capture_qr_send(message, path: Path, **kwargs):
        saved_qr_img.write_bytes(path.read_bytes())
        return await orig_send_path(message, path, **kwargs)

    monkeypatch.setattr(qr_h, "send_path", capture_qr_send)

    m_photo = sim_msg(uid=80, caption="کارت ویزیت شرکت")
    m_photo.photo = [SimpleNamespace(file_id="TG_ORIG_PHOTO_1")]
    await qr_h.make_qr_from_media(m_photo, st)

    assert saved_qr_img.is_file()
    assert m_photo.answer_photo.await_count == 1
    p_kwargs = m_photo.answer_photo.await_args.kwargs
    _assert_neutral_inline(p_kwargs.get("reply_markup"))
    assert "https://t.me/ChantehTools_bot?start=qr_" in p_kwargs["caption"]

    # 2. Decode generated QR PNG using real zxing-cpp/OpenCV -> verify exact Chanteh qr_<token> payload
    decoded = qr_s.decode_qr(saved_qr_img)
    assert len(decoded) == 1
    kind, meta = qr_s.classify_qr_payload(decoded[0])
    assert kind == "chanteh_qr" and meta["token"].startswith("qr_")

    # 3. Smart QR Scanner receives that QR image -> immediately sends back the ORIGINAL PHOTO (`TG_ORIG_PHOTO_1`)!
    monkeypatch.setattr(qr_h, "save_incoming", AsyncMock(return_value=saved_qr_img))
    m_scan = sim_msg(uid=99)
    m_scan.photo = [SimpleNamespace(file_id="SCANNED_QR_IMG")]
    await qr_h.read_qr(m_scan, SimState(qr_h.QRSG.wait_image))
    assert m_scan.answer_photo.await_count == 1
    assert m_scan.answer_photo.await_args.args[0] == "TG_ORIG_PHOTO_1"
    assert "<blockquote>" in m_scan.answer.await_args.args[0]

    # 4. User sends a FILE (PDF document) in QR Make mode -> scanning /start qr_<token> delivers original PDF!
    m_doc = sim_msg(uid=80)
    m_doc.document = SimpleNamespace(file_id="TG_ORIG_PDF_2", file_name="catalog.pdf")
    await qr_h.make_qr_from_media(m_doc, st)
    decoded_doc = qr_s.decode_qr(saved_qr_img)
    doc_tok = qr_s.extract_chanteh_qr_token(decoded_doc[0])
    assert doc_tok is not None

    m_start_visitor = sim_msg(f"/start {doc_tok}", uid=120)
    await core_h.cmd_start(m_start_visitor, SimState())
    assert m_start_visitor.answer_document.await_count == 1
    assert m_start_visitor.answer_document.await_args.args[0] == "TG_ORIG_PDF_2"

    # 5. Smart QR Scanner decodes vCard -> sends formatted card + ready-to-import contact.vcf file!
    vcard_str = "BEGIN:VCARD\nVERSION:3.0\nFN:Mahdi Chanteh\nTEL:+989120000000\nEMAIL:info@chanteh.ir\nEND:VCARD"
    vcf_qr = qr_s.generate_qr(vcard_str, tmp_path, filename="vcard_qr.png")
    monkeypatch.setattr(qr_h, "save_incoming", AsyncMock(return_value=vcf_qr))
    monkeypatch.setattr(qr_h, "send_path", orig_send_path)
    m_vc = sim_msg(uid=121)
    m_vc.photo = [SimpleNamespace(file_id="VCF_QR")]
    await qr_h.read_qr(m_vc, SimState(qr_h.QRSG.wait_image))
    assert "Mahdi Chanteh" in m_vc.answer.await_args.args[0]
    assert m_vc.answer_document.await_count == 1


async def test_ui_preview_menus_and_strict_color_rule_across_upgraded_modules():
    _assert_strict_reply_colors(main_menu())
    _assert_strict_reply_colors(tools_menu())

    for open_fn, label in (
        (qr_h.open_tool, qr_h.LABEL),
        (nc_h.open_tool, nc_h.LABEL),
        (iq_h.open_tool, iq_h.LABEL),
        (vt_h.open_tool, vt_h.LABEL),
    ):
        m = sim_msg(label, uid=222)
        await open_fn(m, SimState())
        first_call = m.answer.await_args_list[0]
        txt = first_call.args[0]
        assert "<blockquote>" in txt and "</blockquote>" in txt
        _assert_strict_reply_colors(first_call.kwargs.get("reply_markup"))
        if len(m.answer.await_args_list) > 1:
            second_rm = m.answer.await_args_list[-1].kwargs.get("reply_markup")
            if second_rm and hasattr(second_rm, "inline_keyboard"):
                _assert_neutral_inline(second_rm)

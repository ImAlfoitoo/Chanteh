"""Unified Quality Hub handler: routes cleanly to Photo, Video, and Audio quality tools with full step-back support."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

from core.emoji_helper import emoji
from core.handlers import clear_state, register_back
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from modules.audio_quality import handler as aq_h
from modules.image_quality import handler as iq_h
from modules.noise_cancelling import handler as nc_h
from modules.quality import service
from modules.video_quality import handler as vq_h
from utils.bot_ui import tool_card

router = Router(name="quality")
LABEL = TOOL_LABELS["quality"]
_HUB_BTNS = [service.BTN_PHOTO, service.BTN_VIDEO, service.BTN_AUDIO, service.BTN_NOISE]


class QualitySG(StatesGroup):
    hub = State()


async def _show_hub(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(QualitySG.hub)
    await message.answer(
        tool_card(
            emoji("quality"),
            "بخش کیفیت و نویز کنسلینگ / Quality",
            "افزایش وضوح حداکثری عکس، ویدیو و صوت + حذف نویز عصبی حرفه‌ای (Noise Cancelling) با مدل‌های محلی رایگان.",
            [
                "<b>افزایش کیفیت عکس:</b> ارتقای ۲ و ۴ برابری <code>Real-ESRGAN</code> + ترمیم هوشمند چهره با <code>GFPGAN v1.4</code>",
                "<b>افزایش کیفیت ویدیو:</b> ارتقای هوشمند <code>AI Enhance 1080p / 720p</code> + تغییر رزولوشن <code>1080p</code> تا <code>240p</code>",
                "<b>افزایش کیفیت صوت:</b> شفاف‌سازی، رفع بم و مسترینگ دوگذره استاندارد EBU R128",
                "<b>نویز کنسلینگ (جدید):</b> حذف عصبی باد، فن و شلوغی محیط در <code>48kHz</code> با <code>DPDFNet</code> برای ویس، صوت و ویدیو",
            ],
            "سقف فایل ورودی ۲۰MB و خروجی ۵۰MB (ویدیو تا ۱۰ دقیقه / AI Enhance تا ۳ دقیقه؛ صوت و نویز کنسلینگ تا ۲۰ دقیقه).",
            "بخش مورد نظر را انتخاب کنید:",
        ),
        reply_markup=grid(_HUB_BTNS, cols=2),
        parse_mode="HTML",
    )


# Register clean 1-step-back from each quality sub-tool's waiting state back to the unified Quality hub
register_back(iq_h.ImageQualitySG.waiting_image, _show_hub)
register_back(vq_h.VideoQualitySG.waiting_video, _show_hub)
register_back(aq_h.AudioQualitySG.waiting_audio, _show_hub)
register_back(nc_h.NoiseCancelSG.waiting_media, _show_hub)


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await _show_hub(message, state)


@router.message(QualitySG.hub, F.text == service.BTN_PHOTO)
async def choose_photo(message: Message, state: FSMContext) -> None:
    await iq_h._ask_image(message, state)


@router.message(QualitySG.hub, F.text == service.BTN_VIDEO)
async def choose_video(message: Message, state: FSMContext) -> None:
    await vq_h._ask_video(message, state)


@router.message(QualitySG.hub, F.text == service.BTN_AUDIO)
async def choose_audio(message: Message, state: FSMContext) -> None:
    await aq_h._ask_audio(message, state)


@router.message(QualitySG.hub, F.text == service.BTN_NOISE)
async def choose_noise_cancelling(message: Message, state: FSMContext) -> None:
    await nc_h._ask_media(message, state)


@router.message(QualitySG.hub, ~F.text.in_(MENU_TEXTS))
async def invalid_hub_choice(message: Message) -> None:
    await message.answer(
        f"{emoji('error')}  لطفاً یکی از گزینه‌های عکس، ویدیو، صوت یا نویز کنسلینگ را از کیبورد انتخاب کنید.",
        reply_markup=grid(_HUB_BTNS, cols=2),
        parse_mode="HTML",
    )

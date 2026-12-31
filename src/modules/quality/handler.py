"""Unified Quality Hub handler: routes cleanly to Photo, Video, and Audio quality tools with full step-back support."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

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
    await message.answer("✨ کدام بخش فایل را می‌خواهید بهبود دهید؟", reply_markup=grid([]))
    await message.answer(
        tool_card(
            emoji("quality"),
            "بهبود عکس، ویدیو و صدا",
            "عکس یا ویدیو را واضح‌تر کنید، صدای ضعیف را تقویت کنید یا صدای مزاحم را کمتر کنید.",
            [
                "<b>افزایش کیفیت عکس:</b> ارتقای ۲ و ۴ برابری با هوش مصنوعی + بهبود وضوح چهره",
                "<b>بهبود ویدیو:</b> کاهش نویز و واضح‌تر کردن تصویر؛ خروجی <code>1080p</code> تا <code>240p</code>. جزئیات از‌دست‌رفته تضمینی بازسازی نمی‌شود.",
                "<b>افزایش کیفیت صوت:</b> شفاف‌سازی، رفع صدای بم و یکسان‌سازی بلندی صدا",
                "<b>نویز کنسلینگ (جدید):</b> حذف هوشمند باد، فن و شلوغی محیط از ویس، صوت و ویدیو",
            ],
            "هر فایل ورودی تا ۲۰ مگابایت؛ مدت مجاز در ابزار انتخابی توضیح داده می‌شود.",
            "پس از ارسال فایل، میزان بهبود را انتخاب کنید.",
            send_now="اول یکی از دکمه‌های زیر را بزنید، سپس فایل اصلی را بفرستید",
            example="برای کم کردن صدای باد در ویس، «حذف صدای مزاحم» را بزنید",
            output="نسخهٔ بهبودیافته در همین گفتگو",
        ),
        reply_markup=_hub_inline_kb(),
        parse_mode="HTML",
    )


def _hub_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"ql:open:{module}")]
        for label, module in service.SUBTOOLS.items()
    ])


@router.callback_query(F.data.startswith("ql:open:"))
async def cb_open_subtool(call: CallbackQuery, state: FSMContext) -> None:
    module = (call.data or "").split(":", 2)[2]
    handlers = {"image_quality": iq_h, "video_quality": vq_h, "audio_quality": aq_h, "noise_cancelling": nc_h}
    await call.answer()
    if module in handlers and call.message:
        await handlers[module].open_tool(call.message, state)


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
        f"{emoji('error')} ابتدا یکی از دکمه‌های زیر را بزنید، سپس فایل را بفرستید.",
        reply_markup=_hub_inline_kb(),
        parse_mode="HTML",
    )

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.handlers import clear_state
from core.keyboards import NESTED_LABELS, grid
from modules.converter.handler import ConvertSG
from utils.bot_ui import tool_card

router = Router(name="sticker_maker")
LABEL = NESTED_LABELS["sticker_maker"]


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.update_data(from_stickers=True)
    await state.set_state(ConvertSG.stickers)
    await message.answer("🎭 استیکر می‌خواهید یا گیف؟", reply_markup=grid([], placeholder="استیکر ثابت، ویدیویی یا گیف را انتخاب کنید…"))
    await message.answer(tool_card(
        "🎭", "ساخت استیکر و گیف", "از عکس یا ویدیوی خودتان استیکر تلگرام بسازید یا ویدیو را به گیف تبدیل کنید.",
        ["ثابت: عکس در قاب شفاف ۵۱۲×۵۱۲.", "ویدیویی: حداکثر ۳ ثانیه اول ویدیو، بدون صدا."],
        "استیکر ویدیویی حداکثر ۳ ثانیه و بدون صداست.", "برای تبدیل ویدیو به گیف، «ساخت گیف» را بزنید.",
        send_now="برای عکس «استیکر ثابت» و برای ویدیو «استیکر ویدیویی» را بزنید، سپس فایل را بفرستید",
        example="یک عکس از گالری", output="استیکر یا گیف آماده در همین چت",
    ), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧩 استیکر ثابت", callback_data="cv:target:sticker")],
        [InlineKeyboardButton(text="🎭 استیکر ویدیویی", callback_data="cv:target:video_sticker"),
         InlineKeyboardButton(text="🎞 ساخت گیف", callback_data="cv:target:gif")],
    ]), parse_mode="HTML")

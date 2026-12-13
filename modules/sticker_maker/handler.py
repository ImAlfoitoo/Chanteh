from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.handlers import clear_state
from core.keyboards import TOOL_LABELS, grid
from modules.converter.handler import ConvertSG
from utils.bot_ui import tool_card

router = Router(name="sticker_maker")
LABEL = TOOL_LABELS["sticker_maker"]


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await state.set_state(ConvertSG.target)
    await message.answer("🎭 نوع استیکر را انتخاب کنید؛ سپس عکس یا ویدیو را بفرستید.", reply_markup=grid([]))
    await message.answer(tool_card(
        "🎭", "ساخت استیکر", "از عکس یا ویدیوی خودتان استیکر قابل ارسال در تلگرام بسازید.",
        ["ثابت: عکس در قاب شفاف ۵۱۲×۵۱۲.", "ویدیویی: حداکثر ۳ ثانیه اول ویدیو، بدون صدا."],
        "حجم خروجی با محدودیت تلگرام سازگار می‌شود.", "نوع خروجی را انتخاب کنید:",
        send_now="«استیکر ثابت» یا «استیکر ویدیویی» را بزنید و فایل را بفرستید",
        example="عکس گربه‌تان یا یک ویدیوی کوتاه از آن", output="استیکر آماده در همین چت",
    ), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧩 استیکر ثابت", callback_data="cv:target:sticker")],
        [InlineKeyboardButton(text="🎭 استیکر ویدیویی", callback_data="cv:target:video_sticker"),
         InlineKeyboardButton(text="🎞 ساخت GIF", callback_data="cv:target:gif")],
    ]), parse_mode="HTML")

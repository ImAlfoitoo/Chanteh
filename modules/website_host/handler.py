"""Upload, publish, status and user-owned deletion; no expiry timer for hosted sites."""
import asyncio
import html
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.handlers import clear_state
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from database import db
from modules.website_host import service
from utils.bot_ui import safe_delete, step_card, tool_card
from utils.queue_manager import run_limited
from utils.tg_files import cleanup, new_workdir, save_incoming

router = Router(name="website_host")
LABEL = TOOL_LABELS["website_host"]
_PUBLISH_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}


class HostingSG(StatesGroup):
    upload = State()
    ready = State()


def home_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🌐 سایت‌های من", callback_data="wh:list")]])


async def configured(message):
    try:
        service.config()
        return True
    except service.NotConfigured:
        await message.answer(step_card("🌍", "میزبانی هنوز فعال نشده", [
            "این ابزار فایل HTML یا ZIP شما را به یک سایت عمومی با لینک واقعی تبدیل می‌کند.",
            "مدیر ربات باید اتصال GitHub را تنظیم کند. تا آن زمان سایت منتشر نمی‌شود.",
        ], "پس از فعال‌شدن، مثلاً فایل index.html را بفرستید تا لینک سایت را بگیرید."), parse_mode="HTML")
        return False


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext):
    await clear_state(state)
    await state.set_state(HostingSG.upload)
    await message.answer(tool_card("🌍", "میزبانی وب‌سایت", "فایل سایتتان را به لینک عمومی تبدیل کنید و سایت‌های خودتان را مدیریت کنید.",
        ["فایل HTML تنها یا ZIP شامل index.html، عکس‌ها و فایل‌های ظاهر سایت را بفرستید.",
         "پس از بررسی، «انتشار عمومی» را بزنید؛ سایت تا وقتی خودتان حذفش کنید باقی می‌ماند."],
        "فقط سایت ثابت؛ فایل‌های سایت و سابقه انتشار در GitHub عمومی می‌شوند. رمز و اطلاعات خصوصی نفرستید.",
        "فایل سایت را بفرستید:", send_now="یک فایل HTML یا ZIP بفرستید", example="index.html یا portfolio.zip",
        output="پس از تکمیل انتشار، لینک واقعی سایت؛ همراه دکمه بررسی و حذف"), reply_markup=grid([]), parse_mode="HTML")
    await message.answer("سایت‌های قبلی‌تان را از اینجا مدیریت کنید.", reply_markup=home_kb())
    await configured(message)


def site_kb(site):
    sid = site["site_id"]
    rows = [[InlineKeyboardButton(text="🔄 بررسی انتشار", callback_data=f"wh:status:{sid}"),
             InlineKeyboardButton(text="🗑 حذف سایت", callback_data=f"wh:delete:{sid}")]]
    if site.get("live_url") and site["status"] == "live":
        rows.insert(0, [InlineKeyboardButton(text="🌐 باز کردن سایت", url=site["live_url"])])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_site(message, site):
    labels = {"prepared": "بارگذاری کامل نشده؛ دوباره فایل را بفرستید", "building": "در حال انتشار؛ کمی بعد «بررسی انتشار» را بزنید",
              "live": "سایت منتشر شده است", "failed": "میزبان انتشار را کامل نکرد؛ دوباره بررسی کنید", "deleted": "حذف ثبت شد؛ نسخه عمومی پس از به‌روزرسانی میزبان برداشته می‌شود"}
    lines = [labels.get(site["status"], "در حال بررسی")]
    if site["status"] == "live" and site.get("live_url"):
        lines.append(f"<code>{html.escape(site['live_url'])}</code>")
    await message.answer(step_card("🌍", html.escape(site["title"]), lines),
                         reply_markup=site_kb(site) if site["status"] != "deleted" else home_kb(), parse_mode="HTML")


async def show_sites(message):
    sites = await db.hosted_site_list(message.from_user.id)
    if not sites:
        await message.answer("هنوز سایتی ندارید. یک فایل HTML یا ZIP بفرستید.")
    for site in sites:
        await show_site(message, site)


@router.callback_query(F.data == "wh:list")
async def cb_list(call: CallbackQuery):
    await call.answer()
    if call.message:
        # In private callback messages the author is the bot; use the actual caller.
        await show_sites(call.message.model_copy(update={"from_user": call.from_user}).as_(call.bot))


@router.message(HostingSG.upload, F.document)
async def receive_bundle(message: Message, state: FSMContext):
    from core.handlers import cleanup_state_workdir
    await cleanup_state_workdir(state)
    await state.update_data(workdir=None, hosting_file=None)
    if not await configured(message):
        return
    if not message.document or Path(message.document.file_name or "").suffix.lower() not in (".html", ".htm", ".zip"):
        await message.answer("لطفاً یک فایل HTML یا ZIP شامل index.html بفرستید.")
        return
    workdir = new_workdir(message.from_user.id)
    try:
        src = await save_incoming(message.bot, message, workdir)
        bundle = await run_limited(asyncio.to_thread, service.prepare_bundle, src, user_id=message.from_user.id)
        await state.update_data(workdir=str(workdir), hosting_file=str(src))
        await state.set_state(HostingSG.ready)
        await message.answer(step_card("🌍", "آماده انتشار عمومی", [
            f"بسته شامل {len(bundle)} فایل است. فایل‌ها و سابقهٔ آن‌ها در مخزن عمومی ذخیره می‌شوند.",
            "سایت تاریخ انقضای خودکار ندارد؛ خودتان از «سایت‌های من» حذفش می‌کنید.",
            "حذف سایت فایل‌ها را از نسخه جاری برمی‌دارد؛ سابقه GitHub ممکن است باقی بماند.",
        ], "برای انتشار، دکمه زیر را بزنید:"), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🌍 انتشار عمومی", callback_data="wh:publish")],
            [InlineKeyboardButton(text="انصراف", callback_data="wh:cancel")],
        ]), parse_mode="HTML")
    except (service.HostingError, ValueError) as exc:
        cleanup(workdir)
        await message.answer(html.escape(str(exc)), parse_mode="HTML")
    except BaseException:
        cleanup(workdir)
        raise


@router.callback_query(F.data == "wh:publish")
async def cb_publish(call: CallbackQuery, state: FSMContext):
    key = (id(asyncio.get_running_loop()), call.from_user.id)
    if len(_PUBLISH_LOCKS) > 2000:
        for stale_key in [k for k, lock in _PUBLISH_LOCKS.items() if not lock.locked()]:
            _PUBLISH_LOCKS.pop(stale_key, None)
    async with _PUBLISH_LOCKS.setdefault(key, asyncio.Lock()):
        data = await state.get_data()
        if not data.get("hosting_file"):
            await call.answer("فایل را دوباره بفرستید.")
            return
        await state.update_data(hosting_file=None, workdir=None)
        await state.set_state(HostingSG.upload)
    await call.answer("انتشار آغاز شد؛ نتیجه همین‌جا نمایش داده می‌شود.")
    status = await call.message.answer("🌍 در حال ارسال فایل‌ها به میزبان…")
    try:
        site = await run_limited(service.GitHubPages().publish, call.from_user.id, Path(data["hosting_file"]), user_id=call.from_user.id)
        await show_site(call.message, site)
    except service.GitHubError as exc:
        await call.message.answer(f"میزبان پاسخ {exc.status} داد. از «سایت‌های من» وضعیت را بررسی کنید یا به مدیر ربات اطلاع دهید.", reply_markup=home_kb())
    except service.HostingError as exc:
        await call.message.answer(html.escape(str(exc)), parse_mode="HTML", reply_markup=home_kb())
    finally:
        cleanup(data.get("workdir"))
        await safe_delete(status)


@router.callback_query(F.data == "wh:cancel")
async def cb_cancel(call: CallbackQuery, state: FSMContext):
    await call.answer("انتشار لغو شد.")
    await clear_state(state)
    await state.set_state(HostingSG.upload)


@router.callback_query(F.data.startswith("wh:status:"))
async def cb_status(call: CallbackQuery):
    await call.answer()
    try:
        await show_site(call.message, await service.GitHubPages().status(call.from_user.id, call.data.split(":", 2)[2]))
    except service.HostingError as exc:
        await call.message.answer(html.escape(str(exc)), parse_mode="HTML")


@router.callback_query(F.data.startswith("wh:delete:"))
async def cb_delete(call: CallbackQuery):
    sid = call.data.split(":", 2)[2]
    site = await db.hosted_site_get(call.from_user.id, sid)
    if not site:
        await call.answer("این سایت متعلق به شما نیست.", show_alert=True)
        return
    await call.answer()
    await call.message.answer("این سایت از نسخه عمومی برداشته شود؟ سابقه فایل‌ها در GitHub ممکن است باقی بماند.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="بله، سایت خودم را حذف کن", callback_data=f"wh:confirm:{sid}")],
        [InlineKeyboardButton(text="انصراف", callback_data="wh:list")],
    ]))


@router.callback_query(F.data.startswith("wh:confirm:"))
async def cb_confirm_delete(call: CallbackQuery):
    await call.answer()
    try:
        site = await run_limited(service.GitHubPages().delete, call.from_user.id, call.data.split(":", 2)[2], user_id=call.from_user.id)
        await show_site(call.message, site)
    except service.HostingError as exc:
        await call.message.answer(html.escape(str(exc)), parse_mode="HTML")


@router.message(HostingSG.upload, ~F.text.in_(MENU_TEXTS))
async def invalid_upload(message: Message):
    await message.answer("فایل HTML یا ZIP سایتتان را بفرستید؛ مثلاً index.html.")

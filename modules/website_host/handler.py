"""Upload, publish, status and user-owned deletion; no expiry timer for hosted sites."""
import asyncio
import html
import secrets
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.handlers import clear_state, register_back
from core.keyboards import MENU_TEXTS, NESTED_LABELS, grid
from modules.link_maker.handler import open_tool as open_links
from database import db
from modules.website_host import service
from utils.bot_ui import safe_edit_text, step_card, tool_card
from utils.file_utils import FileTooBig
from utils.job_queue import progress, run_blocking
from utils.queue_manager import run_limited
from utils.tg_files import cleanup, new_workdir, save_incoming

router = Router(name="website_host")
LABEL = NESTED_LABELS["website_host"]
_PUBLISH_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}


class HostingSG(StatesGroup):
    upload = State()
    ready = State()


def home_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🌐 سایت‌های من", callback_data="wh:list")]])


def publishing_enabled():
    try:
        service.config()
        return True
    except service.NotConfigured:
        return False


async def configured(message):
    if publishing_enabled():
        return True
    await message.answer(step_card("🌍", "انتشار عمومی هنوز فعال نشده", [
        "فعلاً می‌توانید ساختار فایل‌ها را بررسی کنید. برای انتشار، مدیر چنته باید میزبان را متصل کند.",
    ]), parse_mode="HTML")
    return False


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext):
    await clear_state(state)
    await state.set_state(HostingSG.upload)
    enabled = publishing_enabled()
    await message.answer(tool_card(
        "🌍", "میزبانی وب‌سایت" if enabled else "بررسی فایل سایت · انتشار عمومی غیرفعال است",
        "ساختار سایت ثابت را پیش از انتشار بررسی کنید. کد سایت در این مرحله اجرا نمی‌شود.", [],
        "رمز، کلید دسترسی و اطلاعات شخصی را از فایل‌ها بردارید.",
        "پس از بررسی، برای دریافت لینک «انتشار عمومی» را بزنید." if enabled else
        "تا اتصال میزبان، فقط بررسی فایل‌ها فعال است و لینک عمومی ساخته نمی‌شود.",
        send_now="یک فایل HTML یا بستهٔ ZIP شامل index.html بفرستید",
        example="صفحهٔ نمونه‌کار به همراه عکس‌ها در یک بسته",
        output="پیش‌نمایش نام، تعداد و حجم فایل‌ها",
    ), reply_markup=grid([], placeholder="فایل HTML یا ZIP را برای بررسی بفرستید…"), parse_mode="HTML")
    await message.answer(step_card("🔐", "حریم خصوصی و مالکیت", [
        "چنته برای میزبانی به حساب شخصی یا فایل‌های دیگر دستگاهتان دسترسی نمی‌گیرد و رمز یا کد ورود نمی‌خواهد.",
        "فایل ارسالی موقتاً روی سرور چنته بررسی می‌شود. در گروه، اعضا هم فایل را می‌بینند.",
        "هنگام انتشار، شناسهٔ تلگرام شما و مشخصات سایت برای مدیریت و حذف آن ثبت می‌شوند.",
    ]), reply_markup=home_kb(), parse_mode="HTML")


register_back(HostingSG.upload, open_links)
register_back(HostingSG.ready, open_tool)


def site_kb(site):
    sid = site["site_id"]
    rows = [[InlineKeyboardButton(text="🔄 بررسی انتشار", callback_data=f"wh:status:{sid}"),
             InlineKeyboardButton(text="🗑 حذف سایت", callback_data=f"wh:delete:{sid}")]]
    if site.get("live_url") and site["status"] == "live":
        rows.insert(0, [InlineKeyboardButton(text="🌐 باز کردن سایت", url=site["live_url"])])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_site(message, site):
    labels = {
        "prepared": "بارگذاری کامل نشده است. فایل سایت را دوباره بفرستید.",
        "building": "سایت در حال انتشار است. کمی بعد «بررسی انتشار» را بزنید.",
        "live": "سایت شما منتشر شده است. هر کسی می‌تواند این لینک را باز کند.",
        "failed": "انتشار کامل نشد. وضعیت را دوباره بررسی کنید یا به پشتیبانی پیام بدهید.",
        "deleted": "حذف ثبت شد. پس از به‌روزرسانی میزبان، سایت از دسترس خارج می‌شود. سابقهٔ فایل‌ها در GitHub ممکن است باقی بماند.",
    }
    lines = [labels.get(site["status"], "در حال بررسی")]
    if site["status"] == "live" and site.get("live_url"):
        lines.append(f"<code>{html.escape(site['live_url'])}</code>")
    await message.answer(step_card("🌍", html.escape(site["title"]), lines),
                         reply_markup=site_kb(site) if site["status"] != "deleted" else home_kb(), parse_mode="HTML")


async def show_sites(message):
    sites = await db.hosted_site_list(message.from_user.id)
    if not sites:
        await message.answer(step_card("🌐", "سایت‌های من", [
            "هنوز سایتی ثبت نکرده‌اید. برای بررسی فایل، از بخش میزبانی وب‌سایت شروع کنید.",
        ]), parse_mode="HTML")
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
    if not message.document or Path(message.document.file_name or "").suffix.lower() not in (".html", ".htm", ".zip"):
        await invalid_upload(message)
        return
    async with progress(message, message.from_user.id, "بررسی فایل‌های سایت") as status:
        await _preview_bundle(message, state, status)


async def _preview_bundle(message, state, status):
    workdir = new_workdir(message.from_user.id)
    try:
        src = await save_incoming(message.bot, message, workdir)
        bundle = await run_limited(run_blocking, service.prepare_bundle, src, user_id=message.from_user.id)
        await status.advance(3)
        names = sorted(bundle, key=lambda name: (name != 'index.html', name))
        lines = [f"<b>{len(bundle)} فایل</b> با حجم کل {sum(map(len, bundle.values())):,} بایت",
                 *(f"<code>{html.escape(name[:100])}</code>" for name in names[:5])]
        if len(names) > 5:
            lines.append(f"و {len(names) - 5} فایل دیگر")
        lines.append("ساختار فایل‌ها بررسی شد. هنوز چیزی منتشر نشده است.")
        if not publishing_enabled():
            cleanup(workdir)
            await message.answer(step_card("📂", "پیش‌نمایش فایل‌های سایت", lines,
                "انتشار عمومی هنوز فعال نشده است. برای بررسی سایت دیگری، فایل جدید بفرستید."),
                reply_markup=home_kb(), parse_mode="HTML")
            return
        token = secrets.token_hex(8)
        await state.update_data(workdir=str(workdir), hosting_file=str(src), hosting_token=token)
        await state.set_state(HostingSG.ready)
        lines.extend([
            "<b>با تأیید شما</b> تمام فایل‌های بسته و سابقهٔ آن‌ها در GitHub عمومی می‌شوند.",
            "سایت انقضای خودکار ندارد. پس از حذف از «سایت‌های من» هم ممکن است سابقهٔ فایل‌ها باقی بماند.",
        ])
        await message.answer(step_card("📂", "پیش‌نمایش فایل‌های سایت", lines,
            "همهٔ فایل‌ها را برای دسترسی عمومی تأیید می‌کنید؟"), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🌍 انتشار عمومی", callback_data=f"wh:publish:{token}")],
            [InlineKeyboardButton(text="انصراف از انتشار", callback_data=f"wh:cancel:{token}")],
        ]), parse_mode="HTML")
    except (FileTooBig, ValueError) as exc:
        cleanup(workdir)
        reason = str(exc) if isinstance(exc, service.HostingError) else "یک فایل HTML یا ZIP سالم تا ۲۰ مگابایت بفرستید."
        await message.answer(step_card("📂", "فایل آمادهٔ انتشار نیست", [html.escape(reason)],
            "پس از اصلاح، فایل را دوباره بفرستید."), parse_mode="HTML")
    except BaseException:
        cleanup(workdir)
        raise


@router.callback_query(F.data == "wh:publish")
@router.callback_query(F.data.startswith("wh:publish:"))
@router.callback_query(F.data == "wh:cancel")
@router.callback_query(F.data.startswith("wh:cancel:"))
async def cb_publish(call: CallbackQuery, state: FSMContext):
    key = (id(asyncio.get_running_loop()), call.from_user.id)
    if len(_PUBLISH_LOCKS) > 2000:
        for stale_key in [k for k, lock in _PUBLISH_LOCKS.items() if not lock.locked()]:
            _PUBLISH_LOCKS.pop(stale_key, None)
    async with _PUBLISH_LOCKS.setdefault(key, asyncio.Lock()):
        data = await state.get_data()
        token = data.get("hosting_token")
        if (not token or not data.get("hosting_file") or await state.get_state() != HostingSG.ready.state
                or call.data not in (f"wh:publish:{token}", f"wh:cancel:{token}")):
            await call.answer("این پیش‌نمایش معتبر نیست. از آخرین کارت استفاده کنید.", show_alert=True)
            return
        await state.update_data(hosting_file=None, workdir=None, hosting_token=None)
        await state.set_state(HostingSG.upload)
    try:
        cancelled = call.data.startswith("wh:cancel:")
        if cancelled or not Path(data["hosting_file"]).is_file():
            await call.answer()
            reason = "از انتشار منصرف شدید." if cancelled else "زمان نگهداری فایل تمام شده است."
            await safe_edit_text(call.message, step_card("📂", "سایت منتشر نشد", [reason],
                "برای بررسی دوباره، فایل بفرستید."), reply_markup=home_kb(), parse_mode="HTML")
            return
        await call.answer("درخواست انتشار دریافت شد.")
        await safe_edit_text(call.message, step_card("🌍", "درخواست انتشار", [
            "وضعیت سایت را از «سایت‌های من» پیگیری کنید."]), reply_markup=home_kb(), parse_mode="HTML")
        if not await configured(call.message):
            return
        async with progress(call.message, call.from_user.id, "انتشار سایت") as status:
            site = await run_limited(service.GitHubPages().publish, call.from_user.id, Path(data["hosting_file"]), user_id=call.from_user.id)
            await status.advance(3)
            await show_site(call.message, site)
    except service.HostingError as exc:
        await hosting_error(call.message, exc)
    finally:
        cleanup(data.get("workdir"))


async def hosting_error(message, exc):
    if isinstance(exc, service.NotConfigured):
        reason = "اتصال به میزبان تنظیم نشده است. لطفاً با پشتیبانی چنته تماس بگیرید."
    elif isinstance(exc, service.GitHubError):
        reason = "میزبان انجام درخواست را تأیید نکرد. کمی بعد وضعیت سایت را بررسی کنید."
    else:
        reason = html.escape(str(exc))
    await message.answer(step_card("🌍", "وضعیت میزبانی", [reason]), parse_mode="HTML", reply_markup=home_kb())


@router.callback_query(F.data.startswith("wh:status:"))
async def cb_status(call: CallbackQuery):
    await call.answer()
    try:
        await show_site(call.message, await service.GitHubPages().status(call.from_user.id, call.data.split(":", 2)[2]))
    except service.HostingError as exc:
        await hosting_error(call.message, exc)


@router.callback_query(F.data.startswith("wh:delete:"))
async def cb_delete(call: CallbackQuery):
    sid = call.data.split(":", 2)[2]
    site = await db.hosted_site_get(call.from_user.id, sid)
    if not site:
        await call.answer("این سایت متعلق به شما نیست.", show_alert=True)
        return
    await call.answer()
    await call.message.answer(step_card("🗑", "حذف سایت", [
        f"سایت «{html.escape(site['title'])}» از دسترس عمومی خارج شود؟",
        "ممکن است سابقهٔ فایل‌ها در GitHub باقی بماند.",
    ]), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="حذف از دسترس عمومی", callback_data=f"wh:confirm:{sid}")],
        [InlineKeyboardButton(text="انصراف", callback_data="wh:list")],
    ]))


@router.callback_query(F.data.startswith("wh:confirm:"))
async def cb_confirm_delete(call: CallbackQuery):
    await call.answer()
    try:
        site = await run_limited(service.GitHubPages().delete, call.from_user.id, call.data.split(":", 2)[2], user_id=call.from_user.id)
        await show_site(call.message, site)
    except service.HostingError as exc:
        await hosting_error(call.message, exc)


@router.message(HostingSG.upload, ~F.text.in_(MENU_TEXTS))
async def invalid_upload(message: Message):
    await message.answer(step_card("📂", "فایل سایت را بفرستید", [
        "یک فایل HTML یا بستهٔ ZIP شامل index.html را به‌صورت فایل ضمیمه کنید.",
        "برای بررسی به آدرس سایت، نام کاربری یا رمز نیازی نیست.",
    ]), parse_mode="HTML")


@router.message(HostingSG.ready, ~F.text.in_(MENU_TEXTS))
async def pending_preview(message: Message):
    await message.answer(step_card("📂", "پیش‌نمایش در انتظار تصمیم شماست", [
        "برای انتشار از آخرین کارت استفاده کنید. برای جایگزینی فایل، ابتدا «انصراف از انتشار» را بزنید.",
    ]), parse_mode="HTML")

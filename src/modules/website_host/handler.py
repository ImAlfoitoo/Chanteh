"""Upload, publish, status and user-owned deletion across GitHub Pages, Cloudflare Pages, and 24/7 Cloudflare Workers Telegram Bots."""
import asyncio
import html
import secrets
import time
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.handlers import clear_state, register_back
from core.keyboards import MENU_TEXTS, NESTED_LABELS, grid
from modules.link_maker.handler import open_tool as open_links
from database import db
from modules.website_host import cloudflare as cf, service
from utils.bot_ui import safe_delete, safe_edit_text, step_card, tool_card
from utils.file_utils import FileTooBig
from utils.job_queue import progress, run_blocking
from utils.queue_manager import run_limited
from utils.tg_files import cleanup, new_workdir, save_incoming

router = Router(name="website_host")
LABEL = NESTED_LABELS["website_host"]
_PUBLISH_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}
_EPHEMERAL_CF_TTL_S = 120.0
_EPHEMERAL_CF_STORE: dict[int, tuple[float, dict]] = {}


def _cf_store_put(uid: int, **vals) -> None:
    now = time.monotonic()
    for k, (exp, _) in list(_EPHEMERAL_CF_STORE.items()):
        if now >= exp:
            _EPHEMERAL_CF_STORE.pop(k, None)
    cur = dict(_EPHEMERAL_CF_STORE.get(uid, (0.0, {}))[1])
    cur.update(vals)
    _EPHEMERAL_CF_STORE[uid] = (now + _EPHEMERAL_CF_TTL_S, cur)


def _cf_store_get(uid: int) -> dict:
    entry = _EPHEMERAL_CF_STORE.get(uid)
    if not entry:
        return {}
    exp, payload = entry
    if time.monotonic() >= exp:
        _EPHEMERAL_CF_STORE.pop(uid, None)
        return {}
    return dict(payload)


def _cf_store_pop(uid: int) -> dict:
    entry = _EPHEMERAL_CF_STORE.pop(uid, None)
    if not entry:
        return {}
    exp, payload = entry
    return dict(payload) if time.monotonic() < exp else {}


def _is_private_chat(obj) -> bool:
    chat = getattr(obj, "chat", None)
    if chat is None:
        return True  # allow minimal unit-test stubs that omit `chat`
    return getattr(chat, "type", None) == "private"


class HostingSG(StatesGroup):
    upload = State()
    ready = State()
    cf_pages_creds = State()
    cf_pages_bundle = State()
    cf_worker_template = State()
    cf_worker_script = State()
    cf_worker_creds = State()


def home_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🌐 سایت‌های من", callback_data="wh:list")]])


def deploy_hub_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🌐 سایت‌ها و ربات‌های من", callback_data="wh:list"),
            InlineKeyboardButton(text="☁️ Cloudflare Pages", callback_data="wh:cf:pages"),
        ],
        [
            InlineKeyboardButton(text="🤖 دیپلوی ربات ۲۴ ساعته (Workers)", callback_data="wh:cf:worker"),
        ],
        [
            InlineKeyboardButton(text="📘 مقایسه GitHub Pages و Cloudflare", callback_data="wh:guide"),
        ],
    ])


def _worker_templates_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=meta["title"], callback_data=f"wh:wf:tpl:{key}")]
        for key, meta in cf.BOT_TEMPLATES.items()
    ]
    rows.append([InlineKeyboardButton(text="📄 آپلود فایل Worker سفارشی (.js / .mjs)", callback_data="wh:wf:tpl:custom")])
    rows.append([InlineKeyboardButton(text="🌐 سایت‌ها و ربات‌های من", callback_data="wh:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _clear_ephemeral_cf_data() -> dict[str, None]:
    return {
        "cf_account_id": None,
        "cf_api_token": None,
        "cf_project": None,
        "cf_template": None,
        "cf_script_text": None,
        "cf_mode": None,
    }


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
        "فعلاً می‌توانید ساختار فایل‌ها را بررسی کنید یا از دیپلوی مستقیم Cloudflare Pages / Workers استفاده کنید.",
    ]), parse_mode="HTML")
    return False


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext):
    await clear_state(state)
    await state.set_state(HostingSG.upload)
    enabled = publishing_enabled()
    await message.answer(tool_card(
        "🌍", "میزبانی وب‌سایت و دیپلوی ربات" if enabled else "میزبانی سایت و دیپلوی کلودفلر",
        "سایت ثابت را روی GitHub Pages یا Cloudflare Pages منتشر کنید و ربات تلگرام ۲۴ ساعته را روی Cloudflare Workers دیپلوی کنید.", [],
        "رمز، کلید دسترسی و اطلاعات شخصی را از فایل‌های سایت بردارید.",
        "برای بررسی/انتشار GitHub فایل HTML/ZIP بفرستید یا یکی از دکمه‌های Cloudflare را انتخاب کنید:",
        send_now="فایل HTML یا ZIP شامل index.html بفرستید یا حالت دیپلوی کلودفلر را انتخاب کنید",
        example="صفحهٔ نمونه‌کار (ZIP/HTML) یا دیپلوی ربات ۲۴ ساعته روی Cloudflare Workers",
        output="لینک عمومی HTTPS زنده (Pages / GitHub) یا ربات تلگرام ۲۴ ساعته متصل به Webhook",
    ), reply_markup=grid([], placeholder="فایل HTML یا ZIP بفرستید یا از دکمه‌های زیر انتخاب کنید…"), parse_mode="HTML")
    await message.answer(step_card("🔐", "حریم خصوصی، مالکیت و امنیت توکن", [
        "چنته برای میزبانی به حساب شخصی یا فایل‌های دیگر دستگاهتان دسترسی نمی‌گیرد و رمز یا کد ورود نمی‌خواهد.",
        "فایل ارسالی موقتاً روی سرور چنته بررسی می‌شود. در گروه، اعضا هم فایل را می‌بینند.",
        "در دیپلوی کلودفلر، توکن‌ها فقط به‌صورت موقت در حافظه مصرف و بلافاصله پاک می‌شوند و هرگز ذخیره یا لاگ نمی‌شوند.",
        "هنگام انتشار، شناسهٔ تلگرام شما و مشخصات سایت/ربات برای مدیریت آن ثبت می‌شوند.",
    ]), reply_markup=deploy_hub_kb(), parse_mode="HTML")


register_back(HostingSG.upload, open_links)
register_back(HostingSG.ready, open_tool)
register_back(HostingSG.cf_pages_creds, open_tool)
register_back(HostingSG.cf_pages_bundle, open_tool)
register_back(HostingSG.cf_worker_template, open_tool)
register_back(HostingSG.cf_worker_script, open_tool)
register_back(HostingSG.cf_worker_creds, open_tool)


def site_kb(site):
    sid = site["site_id"]
    is_cf = site.get("owner") in ("cloudflare-pages", "cloudflare-worker")
    rows = []
    if site.get("live_url") and site["status"] == "live":
        btn_lbl = "🤖 آدرس Worker" if site.get("owner") == "cloudflare-worker" else "🌐 باز کردن سایت"
        rows.append([InlineKeyboardButton(text=btn_lbl, url=site["live_url"])])
    if not is_cf:
        rows.append([InlineKeyboardButton(text="🔄 بررسی انتشار", callback_data=f"wh:status:{sid}"),
                     InlineKeyboardButton(text="🗑 حذف سایت", callback_data=f"wh:delete:{sid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else deploy_hub_kb()


async def show_site(message, site):
    owner = site.get("owner") or ""
    if owner == "cloudflare-worker":
        icon = "🤖"
        labels = {
            "live": "ربات تلگرام ۲۴ ساعته روی Cloudflare Workers فعال و Webhook متصل است.",
            "building": "اسکریپت Worker دیپلوی شد، اما اتصال خودکار Webhook تأیید نشد؛ توکن ربات را بررسی کنید.",
        }
    elif owner == "cloudflare-pages":
        icon = "☁️"
        labels = {"live": "سایت ثابت شما روی شبکهٔ جهانی Cloudflare Pages منتشر شد."}
    else:
        icon = "🌍"
        labels = {
            "prepared": "بارگذاری کامل نشده است. فایل سایت را دوباره بفرستید.",
            "building": "سایت در حال انتشار است. کمی بعد «بررسی انتشار» را بزنید.",
            "live": "سایت شما منتشر شده است. هر کسی می‌تواند این لینک را باز کند.",
            "failed": "انتشار کامل نشد. وضعیت را دوباره بررسی کنید یا به پشتیبانی پیام بدهید.",
            "deleted": "حذف ثبت شد. پس از به‌روزرسانی میزبان، سایت از دسترس خارج می‌شود. سابقهٔ فایل‌ها در GitHub ممکن است باقی بماند.",
        }
    lines = [labels.get(site["status"], "در حال بررسی")]
    if site.get("live_url") and site["status"] in ("live", "building"):
        lines.append(f"<code>{html.escape(site['live_url'])}</code>")
    await message.answer(step_card(icon, html.escape(site["title"]), lines),
                         reply_markup=site_kb(site) if site["status"] != "deleted" else home_kb(), parse_mode="HTML")


@router.callback_query(F.data == "wh:guide")
async def cb_guide(call: CallbackQuery):
    await call.answer()
    if call.message:
        await call.message.answer(
            step_card(
                "📘",
                "راهنمای انتخاب میزبان: GitHub Pages یا Cloudflare؟",
                [
                    "◈ <b>GitHub Pages (فقط سایت استاتیک):</b> مناسب صفحات HTML/CSS/JS، رزومه و مستندات؛ سرور بک‌اند ندارد و <b>برای اجرای ربات تلگرام ۲۴ ساعته مناسب نیست</b>.",
                    "◈ <b>Cloudflare Pages (سایت استاتیک فوق‌سریع):</b> آپلود مستقیم فایل HTML/ZIP با CDN جهانی و HTTPS رایگان.",
                    "◈ <b>Cloudflare Workers (ربات تلگرام ۲۴ ساعته):</b> اجرای واقعی ربات تلگرام با Webhook امن (سقف رایگان ۱۰۰ هزار درخواست در روز) بدون نیاز به خرید VPS.",
                    "🔒 <b>امنیت:</b> هیچ توکنی در دیتابیس یا مخزن عمومی ذخیره نمی‌شود؛ توکن ربات مستقیماً به‌صورت Secret رمزنگاری‌شده روی Worker شما ثبت می‌شود.",
                ],
                "مسیر دلخواه را از دکمه‌های زیر انتخاب کنید:",
            ),
            reply_markup=deploy_hub_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "wh:cf:pages")
async def cb_cf_pages_start(call: CallbackQuery, state: FSMContext):
    if call.message and not _is_private_chat(call.message):
        await call.answer("برای امنیت توکن‌ها، این بخش فقط در گفت‌وگوی خصوصی با ربات فعال است.", show_alert=True)
        return
    await call.answer()
    uid = call.from_user.id if call.from_user else 0
    if uid:
        _cf_store_pop(uid)
    await state.update_data(**_clear_ephemeral_cf_data(), cf_mode="pages")
    default_cfg = cf.default_cloudflare_config()
    if default_cfg:
        await state.set_state(HostingSG.cf_pages_bundle)
        if call.message:
            await call.message.answer(
                step_card(
                    "☁️",
                    "انتشار سایت روی Cloudflare Pages",
                    [
                        "◈ اتصال پیش‌فرض کلودفلر فعال است.",
                        "◉ یک فایل <code>.html</code> یا بستهٔ <code>.zip</code> شامل <code>index.html</code> ارسال کنید تا مستقیماً روی Cloudflare Pages منتشر شود.",
                    ],
                    "فایل سایت را بفرستید:",
                ),
                reply_markup=grid([], placeholder="فایل HTML یا ZIP سایت را بفرستید…"),
                parse_mode="HTML",
            )
        return
    await state.set_state(HostingSG.cf_pages_creds)
    if call.message:
        await call.message.answer(
            step_card(
                "☁️",
                "اتصال موقت به Cloudflare Pages",
                [
                    "◈ مشخصات زیر را در <b>یک پیام</b> (هر مورد در یک خط) بفرستید:",
                    "  <code>Account_ID</code> (۳۲ کاراکتر از داشبورد کلودفلر)",
                    "  <code>API_Token</code> (دارای دسترسی Cloudflare Pages: Edit)",
                    "  <code>project-name</code> (اختیاری؛ نام دلخواه پروژه انگلیسی)",
                    "🔒 پیام شما بلافاصله پس از خواندن حذف می‌شود و توکن فقط در حافظه موقت می‌ماند.",
                ],
                "Account ID و API Token کلودفلر را بفرستید:",
            ),
            reply_markup=grid([], placeholder="خط ۱: Account ID | خط ۲: API Token | خط ۳: نام پروژه"),
            parse_mode="HTML",
        )


@router.message(HostingSG.cf_pages_creds, F.text, ~F.text.in_(MENU_TEXTS))
async def receive_cf_pages_creds(message: Message, state: FSMContext):
    if not _is_private_chat(message):
        await safe_delete(message)
        await message.answer(
            step_card("🔒", "فقط در گفت‌وگوی خصوصی", ["برای امنیت توکن کلودفلر، لطفاً این اطلاعات را فقط در پیام خصوصی به ربات ارسال کنید."]),
            parse_mode="HTML",
        )
        return
    if not message.from_user:
        return
    raw_lines = [ln.strip() for ln in (message.text or "").splitlines() if ln.strip()]
    await safe_delete(message)
    if len(raw_lines) < 2:
        await message.answer(
            step_card("☁️", "ورودی ناقص است", [
                "◈ حداقل ۲ خط بفرستید: خط اول <code>Account ID</code> و خط دوم <code>API Token</code> (خط سوم اختیاری: نام پروژه).",
            ]),
            parse_mode="HTML",
        )
        return
    try:
        acct = cf.validate_account_id(raw_lines[0])
        tok = cf.validate_cf_token(raw_lines[1])
        proj = cf.normalize_slug(raw_lines[2], fallback_prefix="chanteh-site") if len(raw_lines) >= 3 else ""
    except cf.CloudflareError as exc:
        await message.answer(step_card("⚠️", "خطا در اعتبارسنجی", [html.escape(str(exc))]), parse_mode="HTML")
        return
    _cf_store_put(message.from_user.id, cf_account_id=acct, cf_api_token=tok, cf_project=proj)
    await state.set_state(HostingSG.cf_pages_bundle)
    await message.answer(
        step_card(
            "☁️",
            "آماده دریافت فایل سایت برای Cloudflare Pages",
            [
                "◈ اتصال موقت ثبت شد (و پیام حاوی توکن حذف شد).",
                "◉ حالا فایل <code>.html</code> یا بستهٔ <code>.zip</code> شامل <code>index.html</code> را ارسال کنید.",
            ],
            "فایل سایت را بفرستید:",
        ),
        reply_markup=grid([], placeholder="فایل HTML یا ZIP سایت را بفرستید…"),
        parse_mode="HTML",
    )


@router.message(HostingSG.cf_pages_bundle, F.document)
async def receive_cf_pages_bundle(message: Message, state: FSMContext):
    if not message.from_user:
        return
    if not message.document or Path(message.document.file_name or "").suffix.lower() not in (".html", ".htm", ".zip"):
        await message.answer(step_card("☁️", "فرمت نامعتبر", ["فقط فایل <code>.html</code> یا بستهٔ <code>.zip</code> ارسال کنید."]), parse_mode="HTML")
        return
    uid = message.from_user.id
    eph = _cf_store_pop(uid)
    cfg = cf.default_cloudflare_config()
    if eph.get("cf_account_id") and eph.get("cf_api_token"):
        cfg = cf.CloudflareConfig(token=eph["cf_api_token"], account_id=eph["cf_account_id"], pages_project=eph.get("cf_project") or "")
    await state.update_data(**_clear_ephemeral_cf_data())
    await state.set_state(HostingSG.upload)
    if cfg is None:
        await message.answer(step_card("⚠️", "اطلاعات کلودفلر منقضی شد", ["دوباره دکمه Cloudflare Pages را بزنید."]), reply_markup=deploy_hub_kb(), parse_mode="HTML")
        return
    workdir = new_workdir(uid)
    try:
        async with progress(message, uid, "انتشار روی Cloudflare Pages") as status:
            src = await save_incoming(message.bot, message, workdir)
            files = await run_limited(run_blocking, service.prepare_bundle, src, user_id=uid)
            deployer = cf.CloudflarePagesDeployer(cfg)
            result = await run_limited(
                deployer.publish,
                uid,
                files,
                project_name=cfg.pages_project,
                title=src.stem,
                user_id=uid,
                status_msg=status,
            )
            await status.advance(3)
            await message.answer(
                step_card(
                    "☁️",
                    "سایت روی Cloudflare Pages منتشر شد",
                    [
                        f"◈ <b>پروژه:</b> <code>{html.escape(result.project_name)}</code> ({result.file_count} فایل)",
                        f"◈ <b>آدرس زنده:</b> <code>{html.escape(result.live_url)}</code>",
                        "🔒 توکن موقت از حافظه پاک شد.",
                    ],
                ),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🌐 باز کردن سایت", url=result.live_url)],
                    [InlineKeyboardButton(text="🌐 سایت‌ها و ربات‌های من", callback_data="wh:list")],
                ]),
                parse_mode="HTML",
            )
    except (FileTooBig, ValueError) as exc:
        await message.answer(step_card("⚠️", "انتشار Cloudflare Pages ناموفق بود", [html.escape(str(exc))]), reply_markup=deploy_hub_kb(), parse_mode="HTML")
    finally:
        _cf_store_pop(uid)
        cleanup(workdir)


@router.callback_query(F.data == "wh:cf:worker")
async def cb_cf_worker_start(call: CallbackQuery, state: FSMContext):
    if call.message and not _is_private_chat(call.message):
        await call.answer("برای امنیت توکن‌ها، این بخش فقط در گفت‌وگوی خصوصی با ربات فعال است.", show_alert=True)
        return
    await call.answer()
    if call.from_user:
        _cf_store_pop(call.from_user.id)
    await state.update_data(**_clear_ephemeral_cf_data(), cf_mode="worker")
    await state.set_state(HostingSG.cf_worker_template)
    if call.message:
        await call.message.answer(
            step_card(
                "🤖",
                "دیپلوی ربات تلگرام ۲۴ ساعته روی Cloudflare Workers",
                [
                    "◈ یک الگوی آماده انتخاب کنید یا اسکریپت Worker سفارشی خود (<code>.js/.mjs</code>) را آپلود کنید.",
                    "◈ چنته کد را روی اکانت Cloudflare شما دیپلوی، توکن‌ها را به‌صورت Secret رمزنگاری و Webhook تلگرام را خودکار تنظیم می‌کند.",
                    "💡 توجه: GitHub Pages فقط برای سایت ثابت است؛ برای ربات ۲۴ ساعته حتماً Cloudflare Workers لازم است.",
                ],
                "الگوی ربات را انتخاب کنید:",
            ),
            reply_markup=_worker_templates_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("wh:wf:tpl:"))
async def cb_cf_worker_template(call: CallbackQuery, state: FSMContext):
    tpl = call.data.split(":", 3)[3]
    if tpl != "custom" and tpl not in cf.BOT_TEMPLATES:
        await call.answer()
        return
    await call.answer()
    await state.update_data(cf_template=tpl)
    if tpl == "custom":
        await state.set_state(HostingSG.cf_worker_script)
        if call.message:
            await call.message.answer(
                step_card(
                    "📄",
                    "ارسال اسکریپت Cloudflare Worker",
                    [
                        "◈ فایل <code>.js</code> یا <code>.mjs</code> (حداکثر ۱ مگابایت، ساختار <code>export default { async fetch(request, env) }</code>) را بفرستید.",
                        "◈ از <code>env.BOT_TOKEN</code> و <code>env.WEBHOOK_SECRET</code> داخل کد استفاده کنید (هیچ توکنی را داخل کد ننویسید).",
                    ],
                    "فایل اسکریپت را ارسال کنید:",
                ),
                reply_markup=grid([], placeholder="فایل .js یا .mjs اسکریپت Worker را بفرستید…"),
                parse_mode="HTML",
            )
        return
    await state.set_state(HostingSG.cf_worker_creds)
    meta = cf.BOT_TEMPLATES[tpl]
    if call.message:
        await call.message.answer(
            step_card(
                "🔐",
                f"تنظیمات دیپلوی: {meta['title']}",
                [
                    "◈ اطلاعات زیر را در <b>یک پیام</b> (هر مورد در یک خط) بفرستید:",
                    "  <code>Cloudflare Account ID</code> (۳۲ کاراکتر)",
                    "  <code>Cloudflare API Token</code> (دسترسی Workers Scripts: Edit)",
                    "  <code>Telegram Bot Token</code> (از @BotFather)",
                    "  <code>worker-name</code> (نام دلخواه انگلیسی برای ربات)",
                    "  <code>عنوان فارسی ربات</code> (اختیاری)",
                    "🔒 پیام شما بلافاصله حذف می‌شود و هیچ توکنی در چنته ذخیره نخواهد شد.",
                ],
                "اطلاعات دیپلوی را ارسال کنید:",
            ),
            reply_markup=grid([], placeholder="خط ۱: Account ID | ۲: CF Token | ۳: Bot Token | ۴: نام"),
            parse_mode="HTML",
        )


@router.message(HostingSG.cf_worker_script, F.document)
async def receive_cf_worker_script(message: Message, state: FSMContext):
    if not message.from_user:
        return
    fname = (message.document.file_name or "").lower() if message.document else ""
    if not fname.endswith((".js", ".mjs")):
        await message.answer(step_card("📄", "فرمت نامعتبر", ["فقط فایل <code>.js</code> یا <code>.mjs</code> ارسال کنید."]), parse_mode="HTML")
        return
    if message.document and (message.document.file_size or 0) > cf.MAX_WORKER_SCRIPT_BYTES:
        await message.answer(step_card("⚠️", "حجم اسکریپت زیاد است", ["اسکریپت Worker نباید بزرگ‌تر از ۱ مگابایت باشد."]), parse_mode="HTML")
        return
    workdir = new_workdir(message.from_user.id)
    try:
        src = await save_incoming(message.bot, message, workdir)
        script_text = cf.validate_worker_script(src.read_bytes())
    except (FileTooBig, ValueError) as exc:
        await message.answer(step_card("⚠️", "اسکریپت معتبر نیست", [html.escape(str(exc))]), parse_mode="HTML")
        return
    finally:
        cleanup(workdir)
    _cf_store_put(message.from_user.id, cf_script_text=script_text)
    await state.update_data(cf_template="custom")
    await state.set_state(HostingSG.cf_worker_creds)
    await message.answer(
        step_card(
            "🔐",
            "اسکریپت تأیید شد · مرحلهٔ پایانی دیپلوی",
            [
                f"◈ فایل <code>{html.escape(fname)}</code> آمادهٔ دیپلوی است.",
                "◈ اطلاعات زیر را در <b>یک پیام</b> (هر مورد در یک خط) بفرستید:",
                "  <code>Cloudflare Account ID</code>",
                "  <code>Cloudflare API Token</code> (دسترسی Workers Scripts: Edit)",
                "  <code>Telegram Bot Token</code> (از @BotFather)",
                "  <code>worker-name</code> (نام دلخواه انگلیسی)",
                "🔒 پیام شما بلافاصله حذف می‌شود و توکن‌ها فقط به‌صورت Secret روی Worker شما ثبت می‌شوند.",
            ],
            "اطلاعات دیپلوی را ارسال کنید:",
        ),
        reply_markup=grid([], placeholder="خط ۱: Account ID | ۲: CF Token | ۳: Bot Token | ۴: نام"),
        parse_mode="HTML",
    )


@router.message(HostingSG.cf_worker_creds, F.text, ~F.text.in_(MENU_TEXTS))
async def receive_cf_worker_creds(message: Message, state: FSMContext):
    if not _is_private_chat(message):
        await safe_delete(message)
        await message.answer(
            step_card("🔒", "فقط در گفت‌وگوی خصوصی", ["برای امنیت توکن‌ها، لطفاً اطلاعات دیپلوی را فقط در پیام خصوصی به ربات ارسال کنید."]),
            parse_mode="HTML",
        )
        return
    if not message.from_user:
        return
    uid = message.from_user.id
    raw_lines = [ln.strip() for ln in (message.text or "").splitlines() if ln.strip()]
    await safe_delete(message)
    data = await state.get_data()
    eph = _cf_store_pop(uid)
    tpl = data.get("cf_template") or "welcome"
    script_text = eph.get("cf_script_text") or data.get("cf_script_text") if tpl == "custom" else cf.BOT_TEMPLATES.get(tpl, cf.BOT_TEMPLATES["welcome"])["script"]
    await state.update_data(**_clear_ephemeral_cf_data())
    await state.set_state(HostingSG.upload)

    if not script_text:
        await message.answer(
            step_card("⚠️", "اسکریپت سفارشی منقضی شد", ["لطفاً فایل اسکریپت Worker خود را دوباره ارسال کنید."]),
            reply_markup=deploy_hub_kb(),
            parse_mode="HTML",
        )
        return
    if len(raw_lines) < 3:
        await message.answer(
            step_card("⚠️", "اطلاعات ناقص است", [
                "◈ حداقل ۳ خط (Account ID، توکن Cloudflare و توکن ربات تلگرام) مورد نیاز است.",
            ]),
            reply_markup=deploy_hub_kb(),
            parse_mode="HTML",
        )
        return
    try:
        acct = cf.validate_account_id(raw_lines[0])
        cf_tok = cf.validate_cf_token(raw_lines[1])
        bot_tok = cf.validate_bot_token(raw_lines[2])
        worker_name = raw_lines[3] if len(raw_lines) >= 4 else f"chanteh-bot-{uid}"
        bot_title = raw_lines[4] if len(raw_lines) >= 5 else worker_name
        cfg = cf.CloudflareConfig(token=cf_tok, account_id=acct)
        deployer = cf.CloudflareWorkerBotDeployer(cfg)
        extra_vars = {"ADMIN_CHAT_ID": str(uid)} if tpl == "support" else {}
        async with progress(message, uid, "دیپلوی ربات ۲۴ ساعته روی Cloudflare Workers") as status:
            res = await run_limited(
                deployer.deploy_bot,
                uid,
                worker_name,
                script_text,
                bot_tok,
                bot_title=bot_title,
                template_id=tpl,
                extra_vars=extra_vars,
                user_id=uid,
                status_msg=status,
            )
            await status.advance(3)
        wh_status = "✅ Webhook با Secret امن متصل شد" if res.webhook_set else "⚠️ Worker فعال شد؛ تنظیم Webhook نیاز به بررسی توکن دارد"
        await message.answer(
            step_card(
                "🤖",
                "ربات ۲۴ ساعته روی Cloudflare Workers دیپلوی شد",
                [
                    f"◈ <b>نام Worker:</b> <code>{html.escape(res.worker_name)}</code>",
                    f"◈ <b>آدرس سرویس:</b> <code>{html.escape(res.worker_url)}</code>",
                    f"◈ <b>وضعیت Webhook:</b> {wh_status}",
                    "🔒 تمام توکن‌ها از حافظه پاک شدند و به‌صورت Secret روی Cloudflare شما قرار گرفتند.",
                ],
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🌐 بررسی وضعیت Worker", url=res.worker_url)],
                [InlineKeyboardButton(text="🌐 سایت‌ها و ربات‌های من", callback_data="wh:list")],
            ]),
            parse_mode="HTML",
        )
    except ValueError as exc:
        await message.answer(step_card("⚠️", "دیپلوی ربات ناموفق بود", [html.escape(str(exc))]), reply_markup=deploy_hub_kb(), parse_mode="HTML")
    finally:
        _cf_store_pop(uid)


@router.message(HostingSG.cf_pages_creds, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
@router.message(HostingSG.cf_pages_bundle, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
@router.message(HostingSG.cf_worker_template, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
@router.message(HostingSG.cf_worker_script, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
@router.message(HostingSG.cf_worker_creds, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def invalid_cf_step(message: Message):
    await message.answer(
        step_card("☁️", "ورودی نامعتبر در مرحلهٔ کلودفلر", [
            "◈ لطفاً مطابق راهنمای آخرین پیام، اطلاعات یا فایل خواسته‌شده را بفرستید یا دکمه «بازگشت» را بزنید.",
        ]),
        reply_markup=deploy_hub_kb(),
        parse_mode="HTML",
    )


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


@router.message(HostingSG.upload, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def invalid_upload(message: Message):
    await message.answer(step_card("📂", "فایل سایت را بفرستید", [
        "یک فایل HTML یا بستهٔ ZIP شامل index.html را به‌صورت فایل ضمیمه کنید.",
        "برای بررسی به آدرس سایت، نام کاربری یا رمز نیازی نیست.",
    ]), parse_mode="HTML")


@router.message(HostingSG.ready, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def pending_preview(message: Message):
    await message.answer(step_card("📂", "پیش‌نمایش در انتظار تصمیم شماست", [
        "برای انتشار از آخرین کارت استفاده کنید. برای جایگزینی فایل، ابتدا «انصراف از انتشار» را بزنید.",
    ]), parse_mode="HTML")

"""Smart Translator handler: instant auto-detect, clean Inline language switcher, .txt/.docx/.pdf/.srt translation & limit_bypass routing."""
from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.emoji_helper import emoji
from core.handlers import clear_state
from core.keyboards import MENU_TEXTS, TOOL_LABELS, grid
from database import db
from modules.translator import service
from utils.bot_ui import (
    bidi_safe,
    format_error_reply,
    friendly_error as _ui_friendly_error,
    glass_box,
    output_actions_kb,
    register_ctx_payload,
    related_actions_kb,
    safe_copy_btn,
    step_card,
    tool_card,
)
from utils.cache import UserTokenStore
from utils.job_queue import progress, run_blocking
from utils.queue_manager import run_limited
from utils.tg_files import FileTooBig, cleanup, new_workdir, save_incoming, send_path, with_signature

log = logging.getLogger("chanteh.translator")
router = Router(name="translator")
LABEL = TOOL_LABELS["translator"]

MAX_CHAT_CHARS = 3800
_ORIGINALS: UserTokenStore[str] = UserTokenStore(ttl_seconds=1800, max_size=250, token_nbytes=6)


class TransSG(StatesGroup):
    target = State()
    input = State()


def target_inline_kb(active: str = service.AUTO_TARGET) -> InlineKeyboardMarkup:
    """100% neutral Inline language selector with live ✓ marker on active language."""
    auto_txt = f"✓ {service.AUTO_LABEL}" if active == service.AUTO_TARGET else service.AUTO_LABEL
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=auto_txt, callback_data=f"tr:lang:{service.AUTO_TARGET}")]
    ]
    items = list(service.LANGUAGES.items())
    for i in range(0, len(items), 2):
        row = []
        for code, label in items[i : i + 2]:
            txt = f"✓ {label}" if active == code else label
            row.append(InlineKeyboardButton(text=txt, callback_data=f"tr:lang:{code}"))
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _result_inline_kb(uid: int, translated: str, eff_target: str, *, original: str = "") -> InlineKeyboardMarkup:
    """Neutral Inline bar under a translation: instant re-translate to other languages + copy + share link."""
    rows: list[list[InlineKeyboardButton]] = []
    copy_btn = safe_copy_btn("📋 کپی ترجمه", translated, allow_truncate=False)
    if copy_btn:
        rows.append([copy_btn])
    ctx_tok = register_ctx_payload(uid, {"item_type": "text", "text_content": translated[:3800]})
    rows.extend(related_actions_kb([
        ("🔗 ساخت لینک", f"ctx:mklink:{ctx_tok}"),
        ("🔳 ساخت کد QR", "ctx:goto:qrcode_tool"),
    ]).inline_keyboard)

    # 1-tap instant re-translation pills (always neutral)
    suffix = f":{_ORIGINALS.register(uid, original)}" if original else ""
    alts = [c for c in ("fa", "en", "ar", "de", "tr", "fr") if c != eff_target][:4]
    rows.append([
        InlineKeyboardButton(text=f"🔁 {service.LANGUAGES[c]}", callback_data=f"tr:re:{c}{suffix}")
        for c in alts[:2]
    ])
    rows.append([
        InlineKeyboardButton(text=f"🔁 {service.LANGUAGES[c]}", callback_data=f"tr:re:{c}{suffix}")
        for c in alts[2:4]
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _lang_panel_text(active: str) -> str:
    from engines import translation_ct2

    lbl = service.AUTO_LABEL if active == service.AUTO_TARGET else service.LANGUAGES.get(active, active)
    offline_note = (
        "◈ <b>پشتیبان آفلاین:</b> ترجمهٔ داخلی فارسی ↔ انگلیسی فعال"
        if translation_ct2.available_pairs()
        else "◈ <b>حالت ترجمه:</b> سریع و رایگان"
    )
    return step_card(
        "⚙️",
        "انتخاب زبان مقصد ترجمه",
        [
            f"◈ <b>حالت فعال:</b> <code>{html.escape(lbl)}</code>",
            offline_note,
            "◉ در حالت «خودکار»، متن فارسی به انگلیسی و سایر زبان‌ها به فارسی ترجمه می‌شوند.",
        ],
        "زبان دلخواه را بزنید یا همین الان متن / فایل (TXT / DOCX / PDF / SRT) بفرستید:",
    )


async def _show_target_picker(message: Message, state: FSMContext) -> None:
    await state.update_data(target=service.AUTO_TARGET)
    await state.set_state(TransSG.input)
    # Message 1: Main glass tool_card sets Back/Home-only Reply keyboard
    await message.answer(
        tool_card(
            emoji("translate"),
            "ترجمه متن و فایل",
            "متن، سند یا زیرنویس را به فارسی یا زبان دلخواه ترجمه کنید؛ زبان متن خودکار تشخیص داده می‌شود.",
            [
                "<b>تشخیص خودکار زبان + ۸ زبان زنده:</b> فارسی، انگلیسی، عربی، ترکی، آلمانی، فرانسوی، روسی و اسپانیایی با تغییر زبان آنی شیشه‌ای",
                "<b>ترجمه مستقیم اسناد:</b> پشتیبانی از فایل‌های <code>.txt</code>، <code>.docx</code> (با راست‌چین فارسی)، <code>.pdf</code> (متنی و اسکن‌شده) و زیرنویس <code>.srt / .vtt</code>",
                "<b>عبور از محدودیت متن طولانی:</b> ترجمه‌های بلند به‌صورت خودکار با فایل <code>.txt</code> و نمایش بخش‌بندی‌شده تحویل داده می‌شوند",
            ],
            "هر فایل تا ۲۰ مگابایت.",
            "برای ترجمه به زبانی خاص، پیش از ارسال زبان مقصد را انتخاب کنید.",
            send_now="متن را بنویسید یا فایل سند یا زیرنویس را بفرستید",
            example="<code>Hello world</code> یا فایل <code>.pdf / .docx</code>",
            output="ترجمهٔ قابل کپی در چت یا فایل ترجمه‌شده برای اسناد و متن‌های بلند",
        ),
        reply_markup=grid([], placeholder="متن یا فایل (TXT / DOCX / PDF / SRT) را بفرستید…"),
        parse_mode="HTML",
    )
    await message.answer(
        _lang_panel_text(service.AUTO_TARGET),
        reply_markup=target_inline_kb(service.AUTO_TARGET),
        parse_mode="HTML",
    )


@router.message(F.text == LABEL)
async def open_tool(message: Message, state: FSMContext) -> None:
    await clear_state(state)
    await _show_target_picker(message, state)


@router.callback_query(F.data.startswith("tr:lang:"))
async def pick_language(call: CallbackQuery, state: FSMContext) -> None:
    code = call.data.split(":", 2)[2]
    if code != service.AUTO_TARGET and code not in service.LANGUAGES:
        await call.answer()
        return
    uid = call.from_user.id if call.from_user else 0
    await db.pref_set(uid, "translator", code)
    await state.update_data(target=code)
    await state.set_state(TransSG.input)
    lbl = service.AUTO_LABEL if code == service.AUTO_TARGET else service.LANGUAGES[code]
    await call.answer(f"زبان مقصد: {lbl} ✅")
    if call.message:
        try:
            await call.message.edit_text(
                _lang_panel_text(code),
                reply_markup=target_inline_kb(code),
                parse_mode="HTML",
            )
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
        await call.message.answer(
            step_card(
                "🌐",
                "زبان مقصد تنظیم شد",
                [
                    f"◈ <b>حالت فعال:</b> <code>{html.escape(lbl)}</code>",
                    "◉ متن یا فایل <code>.txt</code> / <code>.docx</code> / <code>.pdf</code> / <code>.srt / .vtt</code> خود را بفرستید.",
                ],
                "محتوای مورد نظر را ارسال کنید:",
            ),
            reply_markup=grid([], placeholder="متن یا فایل (TXT / DOCX / PDF / SRT) را بفرستید…"),
            parse_mode="HTML",
        )


def _friendly_translate_error(exc: Exception) -> str:
    return _ui_friendly_error(exc)


async def _deliver_text_translation(
    message: Message,
    state: FSMContext | None,
    source_text: str,
    target_setting: str,
    uid: int,
) -> None:
    async with progress(message, uid, "ترجمهٔ متن") as status:
        await _translate_text(message, state, source_text, target_setting, uid, status)


_ENGINE_LABELS_FA = {
    "Open-Weight AI": "ترجمه هوشمند",
    "Google Neural": "ترجمه آنلاین",
    "Google GTX": "ترجمه آنلاین",
    "Lingva": "ترجمه آنلاین",
    "CTranslate2 Offline": "ترجمه آفلاین",
    "MyMemory": "ترجمه جایگزین",
    "Multi-Tier": "ترجمه هوشمند",
}


async def _translate_text(message, state, source_text, target_setting, uid, status):
    workdir = new_workdir(uid)
    try:
        eff_target = service.resolve_target_language(source_text, target_setting)
        translated = await run_limited(
            service.translate_text,
            source_text,
            eff_target,
            use_cache=True,
            user_id=uid,
            status_msg=status,
        )
        if not translated:
            await message.answer(
                step_card(emoji("error"), "ترجمه‌ای دریافت نشد", ["◈ لطفاً متن را بررسی کرده و دوباره تلاش کنید."]),
                parse_mode="HTML",
            )
            return

        if state is not None:
            await state.update_data(last_source_text=source_text, last_eff_target=eff_target)
        lang_fa = service.LANGUAGES.get(eff_target, eff_target)
        engine_used = service.last_engine_used(source_text, eff_target)
        engine_fa = _ENGINE_LABELS_FA.get(engine_used, "ترجمه هوشمند")
        body = step_card(
            "🌐",
            f"ترجمه به {html.escape(lang_fa)}",
            [html.escape(translated), f"<i>⚡ روش: {html.escape(engine_fa)}</i>"],
        )
        signed = with_signature(body)
        await status.advance(3)

        if len(translated) > MAX_CHAT_CHARS or len(signed) > 4096:
            from utils import limit_bypass

            out = workdir / f"translation_{eff_target}.txt"
            await run_blocking(out.write_text, translated, encoding="utf-8-sig")
            fid, ftype = await send_path(
                message,
                out,
                display_name=out.name,
                caption=bidi_safe(f"🌐 ترجمه کامل به {lang_fa}"),
            )
            lb_tok = limit_bypass.register_long_text(uid, translated, title=f"ترجمه به {lang_fa}")
            link_action = "ctx:goto:link_maker"
            if fid:
                ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
                link_action = f"ctx:mklink:{ctx_tok}"
            await message.answer(
                step_card(
                    "✨",
                    "متن ترجمه طولانی است",
                    ["◈ نسخه کامل به‌صورت فایل <code>.txt</code> ارسال شد."],
                    "برای مطالعه مرحله‌ای در چت یا ساخت لینک اشتراکی انتخاب کنید:",
                ),
                reply_markup=related_actions_kb([
                    ("📑 خواندن بخش‌بندی‌شده (حذف خودکار)", f"lb:txt:{lb_tok}"),
                    ("🔗 ساخت لینک اشتراکی", link_action),
                ]),
                parse_mode="HTML",
            )
        else:
            await message.answer(
                signed,
                reply_markup=_result_inline_kb(uid, translated, eff_target, original=source_text),
                parse_mode="HTML",
            )
    except Exception as exc:
        log.warning("translate text failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ترجمه ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.callback_query(F.data.startswith("tr:re:"))
async def cb_retranslate_last(call: CallbackQuery, state: FSMContext) -> None:
    new_code, _, token = call.data.split(":", 2)[2].partition(":")
    if new_code not in service.LANGUAGES:
        await call.answer()
        return
    uid = call.from_user.id if call.from_user else 0
    src = _ORIGINALS.get(token, uid) if token else (await state.get_data()).get("last_source_text")
    if not src:
        await call.answer("متن قبلی منقضی شده؛ دوباره متن را بفرستید.", show_alert=True)
        return
    if not token:
        await state.update_data(target=new_code)
    await call.answer(f"در حال ترجمه به {service.LANGUAGES[new_code]}…")
    if call.message:
        await _deliver_text_translation(call.message, None if token else state, src, new_code, uid)


@router.message(TransSG.target, F.text, ~F.text.in_(MENU_TEXTS))
@router.message(TransSG.input, F.text, ~F.text.in_(MENU_TEXTS))
async def translate_user_text(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer(f"{emoji('error')} متنی برای ترجمه وارد نشده است.", parse_mode="HTML")
        return
    await state.set_state(TransSG.input)
    target = (await state.get_data()).get("target") or service.AUTO_TARGET
    uid = message.from_user.id if message.from_user else 0
    await _deliver_text_translation(message, state, text, target, uid)


@router.message(TransSG.target, F.document)
@router.message(TransSG.input, F.document)
async def translate_user_doc(message: Message, state: FSMContext) -> None:
    fname = (message.document.file_name or "").lower()
    if not fname.endswith(service.SUPPORTED_DOC_EXTS):
        await message.answer(
            f"{emoji('error')} فایل‌های قابل ترجمه: <code>.txt</code>، <code>.docx</code>، <code>.pdf</code> و <code>.srt / .vtt</code>.",
            parse_mode="HTML",
        )
        return
    await state.set_state(TransSG.input)
    target = (await state.get_data()).get("target") or service.AUTO_TARGET
    uid = message.from_user.id if message.from_user else 0
    async with progress(message, uid, "ترجمهٔ سند") as status:
        await _translate_document(message, target, uid, status)


async def _translate_document(message, target, uid, status):
    # Check UI_PREVIEW_MODE before downloading up to 20 MB of document bytes.
    if service.settings.ui_preview_mode:
        from utils.queue_manager import PreviewModeIdle

        raise PreviewModeIdle("ui_preview_mode_active")
    workdir = new_workdir(uid)
    try:
        src = await save_incoming(message.bot, message, workdir / "in")
        out = await run_limited(service.translate_file, src, workdir / "out", target, user_id=uid, status_msg=status)
        lbl = "تشخیص خودکار" if target == service.AUTO_TARGET else service.LANGUAGES.get(target, target)
        await status.advance(3)
        fid, ftype = await send_path(
            message,
            out,
            display_name=out.name,
            caption=bidi_safe(f"🌐 سند ترجمه‌شده ({lbl})"),
        )
        if fid:
            ctx_tok = register_ctx_payload(uid, {"item_type": ftype, "file_id": fid, "file_name": out.name})
            await message.answer(
                "✨ <b>اقدام پیشنهادی:</b>",
                reply_markup=output_actions_kb(ftype, out.name, source="translator", token=ctx_tok),
                parse_mode="HTML",
            )
    except FileTooBig:
        await message.answer(
            step_card(emoji("error"), "حجم فایل بیش از سقف مجاز است", ["◈ حجم فایل از سقف مجاز بیشتر است (ورودی تا ۲۰MB)."]),
            parse_mode="HTML",
        )
    except ValueError as exc:
        if "empty_file" in str(exc):
            await message.answer(
                step_card(emoji("error"), "متن قابل استخراجی پیدا نشد", ["◈ محتوای متنی معتبری در فایل ارسال‌شده وجود نداشت."]),
                parse_mode="HTML",
            )
        else:
            await message.answer(
                step_card(
                    emoji("error"),
                    "فرمت سند پشتیبانی نمی‌شود",
                    ["◈ فقط فایل‌های <code>.txt</code>، <code>.docx</code>، <code>.pdf</code> و <code>.srt / .vtt</code> پشتیبانی می‌شوند."],
                ),
                parse_mode="HTML",
            )
    except Exception as exc:
        log.warning("translate file failed: %s", exc)
        await message.answer(format_error_reply(emoji("error"), "ترجمه فایل ناموفق بود", exc), parse_mode="HTML")
    finally:
        cleanup(workdir)


@router.message(TransSG.target, ~F.text.in_(MENU_TEXTS))
@router.message(TransSG.input, ~F.text.in_(MENU_TEXTS))
async def invalid_translate_input(message: Message, state: FSMContext) -> None:
    active = (await state.get_data()).get("target") or service.AUTO_TARGET
    await message.answer(
        f"{emoji('translate')} لطفاً متن یا فایل <code>.txt</code> / <code>.docx</code> / <code>.pdf</code> / <code>.srt</code> ارسال کنید.",
        reply_markup=target_inline_kb(active),
        parse_mode="HTML",
    )

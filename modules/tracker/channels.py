"""Link channels only for verified admins; ingest Bot API posts without a userbot."""
from datetime import timezone

from database import db
from modules.tracker import service


async def link_channel(bot, user_id: int, reference: int | str) -> tuple[dict, bool]:
    chat = await bot.get_chat(reference)
    if chat.type != "channel":
        raise service.SourceError("این آدرس کانال نیست؛ آیدی کانال خودتان را بفرستید.")
    user, me = await bot.get_chat_member(chat.id, user_id), await bot.get_chat_member(chat.id, bot.id)
    if user.status not in ("creator", "administrator"):
        raise service.SourceError("برای اتصال، باید مدیر همان کانال باشید.")
    if me.status not in ("creator", "administrator"):
        raise service.SourceError("ابتدا چنته را به مدیران کانال اضافه کنید، سپس دوباره تلاش کنید.")
    existing = await db.tracker_list_sources(user_id)
    if len(existing) >= service.MAX_SOURCES_PER_USER and not any(s["fetch_url"] == f"telegram-bot://{chat.id}" for s in existing):
        raise service.SourceError("ابتدا یکی از منابع قبلی را حذف کنید.")
    source, created = await db.tracker_add_source(user_id, "telegram_bot", chat.title or "کانال من",
        f"@{chat.username}" if chat.username else str(chat.id), f"telegram-bot://{chat.id}")
    if not source["is_active"]:
        source = await db.tracker_toggle_source(user_id, source["id"])
    return source, created


def channel_item(message) -> dict:
    body = message.text or message.caption or ""
    chat = message.chat
    link = f"https://t.me/{chat.username}/{message.message_id}" if chat.username else f"https://t.me/c/{str(chat.id).removeprefix('-100')}/{message.message_id}"
    media = []
    if message.photo or message.video or message.audio or message.voice or message.document or message.animation or message.sticker:
        media.append({"type": "telegram_post", "telegram_chat_id": chat.id, "telegram_message_id": message.message_id})
    title = body.splitlines()[0][:160] if body else "پست رسانه‌ای کانال"
    return {"external_key": str(message.message_id), "title": title, "norm_title": service.normalize_persian(title),
            "norm_body": service.normalize_persian(body),
            "body": body, "post_url": link, "published_at": message.date.astimezone(timezone.utc).isoformat(),
            "has_media": bool(media), "media": media}


async def ingest_post(message, bot, *, notify=None) -> int:
    sources = await db.tracker_channel_sources(message.chat.id)
    count = 0
    for source in sources:
        # A former admin cannot keep receiving private-channel content after losing access.
        try:
            member = await bot.get_chat_member(message.chat.id, source["user_id"])
        except Exception:
            continue
        if member.status not in ("creator", "administrator"):
            await db.tracker_delete_source(source["user_id"], source["id"])
            continue
        item = channel_item(message)
        if message.edit_date:
            await db.tracker_edit_channel_item(source["user_id"], source["id"], item)
        inserted = await db.tracker_upsert_items(source["user_id"], source["id"], [item], mark_alert_sent=True)
        await db.tracker_update_source_meta(source["id"], last_item_key=item["external_key"])
        count += len(inserted)
        if (notify and inserted and source["alerts_enabled"] and not message.edit_date
                and service.matches_keywords(item["title"] + " " + item["body"], source["include_keywords"], source["exclude_keywords"])):
            try:
                await notify(bot, source["user_id"], source, inserted[0])
            except Exception:
                # A user who has not opened the bot privately must not block channel ingestion.
                pass
    return count

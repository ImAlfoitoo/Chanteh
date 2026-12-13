"""Comprehensive end-to-end tests for «🔔 رصدگر هوشمند» Full-Media Channel Browser, Daily Feed & Manager.

Covers:
  - Full-media HTML parsing (single photo, multi-photo album media group, video <video src>,
    video thumbnail fallback, voice/audio, document with & without direct URL).
  - Full-media RSS 2.0 / Atom enclosure & media:content / media:thumbnail parsing.
  - Full-media delivery via deliver_full_post & send_live_alert (photo, album send_media_group,
    video, and honest graceful fallback when CDN fails) with guaranteed temp cleanup.
  - Daily channel feed (db.tracker_daily_items, tk:daily, tk:sdaily, tk:dnav, tk:ddigest).
  - Saved posts / bookmarks (save, list, full-media view, delete).
  - High-precision Persian FTS5 search, public TG search, alert poller deduplication, TTL pruning.
  - Strict Chanteh UI & UI-agnostic service.py invariants.
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import InputMediaPhoto, InputMediaVideo
import pytest

import main
from core import keyboards
from database import db
from modules.tracker import handler as tr_h, service as tr_s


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


def _sim_msg(text: str | None = None, uid: int = 9301):
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    photo_ret = SimpleNamespace(photo=[SimpleNamespace(file_id="ph_1")])
    video_ret = SimpleNamespace(video=SimpleNamespace(file_id="vid_1"))
    doc_ret = SimpleNamespace(document=SimpleNamespace(file_id="doc_1"))
    voice_ret = SimpleNamespace(voice=SimpleNamespace(file_id="vc_1"))
    audio_ret = SimpleNamespace(audio=SimpleNamespace(file_id="aud_1"))
    return SimpleNamespace(
        text=text,
        caption=None,
        photo=None,
        video=None,
        document=None,
        voice=None,
        audio=None,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(
            send_chat_action=AsyncMock(),
            send_media_group=AsyncMock(return_value=[]),
            send_photo=AsyncMock(return_value=photo_ret),
            send_video=AsyncMock(return_value=video_ret),
            send_document=AsyncMock(return_value=doc_ret),
            send_voice=AsyncMock(return_value=voice_ret),
            send_audio=AsyncMock(return_value=audio_ret),
            send_message=AsyncMock(return_value=status),
        ),
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=photo_ret),
        answer_video=AsyncMock(return_value=video_ret),
        answer_document=AsyncMock(return_value=doc_ret),
        answer_voice=AsyncMock(return_value=voice_ret),
        answer_audio=AsyncMock(return_value=audio_ret),
        answer_media_group=AsyncMock(return_value=[]),
        edit_text=AsyncMock(),
    )


def _sim_call(data: str, uid: int = 9301, msg=None):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        message=msg or _sim_msg(uid=uid),
        answer=AsyncMock(),
    )


def _assert_strict_reply_colors(rm) -> None:
    assert rm is not None and getattr(rm, "keyboard", None)
    assert rm.input_field_placeholder and 1 <= len(rm.input_field_placeholder) <= 64
    for row in rm.keyboard:
        for btn in row:
            if btn.text == keyboards.BTN_PREV:
                assert btn.style == "primary"
            elif btn.text == keyboards.BTN_BACK:
                assert btn.style == "danger"
            else:
                assert btn.style is None, f"Unexpected reply style on {btn.text!r}: {btn.style}"


def _assert_neutral_inline(rm) -> None:
    assert rm is not None and getattr(rm, "inline_keyboard", None)
    for row in rm.inline_keyboard:
        for btn in row:
            assert btn.style is None, f"Unexpected inline style on {btn.text!r}: {btn.style}"
            if btn.callback_data:
                assert len(btn.callback_data.encode("utf-8")) <= 64
                assert not btn.callback_data.startswith("tr:")
            if btn.copy_text:
                assert 1 <= len(btn.copy_text.text) <= 256


_SAMPLE_TG_HTML = """
<html><body>
<div class="tgme_channel_info_header_title">کانال فناوری زومیت</div>
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="zoomit_ir/1001">
    <div class="tgme_widget_message_text">معرفی مدل جدید هوش مصنوعی متن‌باز با سرعت بالا<br/>تخفیف ویژه برای توسعه‌دهندگان.</div>
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/single_photo.jpg')"></a>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T09:15:00+00:00">09:15</time></a>
  </div>
</div>
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="zoomit_ir/1002">
    <div class="tgme_widget_message_text">تحلیل قیمت بيت‌كوين و بازار رمزارز در سال ۱۴۰۵ (تبلیغات ندارد)</div>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T10:30:00+00:00">10:30</time></a>
  </div>
</div>
</body></html>
"""

_RICH_MEDIA_TG_HTML = """
<html><body>
<div class="tgme_channel_info_header_title">کانال رسانه‌ای چنته</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/201">
    <div class="tgme_widget_message_text">پست تک‌عکس با کیفیت بالا</div>
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.org/photos/one.jpg')"></a>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T08:00:00+00:00">08:00</time></a>
  </div>
</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/202">
    <div class="tgme_widget_message_text">گزارش تصویری آلبوم سه عکسی</div>
    <div class="tgme_widget_message_grouped_layer">
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.org/album/img1.jpg')"></a>
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.org/album/img2.jpg')"></a>
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.org/album/img3.jpg')"></a>
    </div>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T09:00:00+00:00">09:00</time></a>
  </div>
</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/203">
    <div class="tgme_widget_message_text">ویدیوی بررسی تخصصی</div>
    <div class="tgme_widget_message_video_wrap">
      <a class="tgme_widget_message_video_player">
        <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn.example.org/vid/thumb.jpg')"></i>
        <video src="https://cdn.example.org/vid/review.mp4"></video>
      </a>
    </div>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T10:00:00+00:00">10:00</time></a>
  </div>
</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/204">
    <div class="tgme_widget_message_text">ویدیو بدون لینک مستقیم (فقط پیش‌نمایش)</div>
    <div class="tgme_widget_message_video_wrap">
      <a class="tgme_widget_message_video_player">
        <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn.example.org/vid/poster_only.jpg')"></i>
        <div class="message_media_not_supported_label">This media is not supported in your browser</div>
      </a>
    </div>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T10:30:00+00:00">10:30</time></a>
  </div>
</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/205">
    <div class="tgme_widget_message_text">یادداشت صوتی تحلیل روز</div>
    <audio class="tgme_widget_message_voice" src="https://cdn.example.org/voice/daily.ogg"></audio>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T11:00:00+00:00">11:00</time></a>
  </div>
</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/206">
    <div class="tgme_widget_message_text">گزارش کامل سالانه PDF</div>
    <a class="tgme_widget_message_document_wrap" href="https://cdn.example.org/docs/annual_report.pdf">
      <div class="tgme_widget_message_document_title">annual_report.pdf</div>
      <div class="tgme_widget_message_document_extra">3.4 MB</div>
    </a>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T11:30:00+00:00">11:30</time></a>
  </div>
</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/207">
    <a class="tgme_widget_message_reply">
      <div class="tgme_widget_message_text">متن نقل‌قول قدیمی که نباید جایگزین متن اصلی شود</div>
    </a>
    <div class="tgme_widget_message_text js-message_text">پاسخ اصلی درباره آلبوم دو ویدیویی</div>
    <div class="tgme_widget_message_grouped_layer">
      <a class="tgme_widget_message_video_player"><video src="https://cdn.example.org/vid/part1.mp4"></video></a>
      <a class="tgme_widget_message_video_player"><video src="https://cdn.example.org/vid/part2.mp4"></video></a>
    </div>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T12:00:00+00:00">12:00</time></a>
  </div>
</div>

<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="media_ch/208">
    <a class="tgme_widget_message_document_wrap" href="https://t.me/media_ch/208">
      <div class="tgme_widget_message_document_title">dataset_pack.zip</div>
      <div class="tgme_widget_message_document_extra">42.0 MB</div>
    </a>
    <a class="tgme_widget_message_date"><time datetime="2026-12-09T12:15:00+00:00">12:15</time></a>
  </div>
</div>
</body></html>
"""

_SAMPLE_RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>
  <title>Tech Blog RSS</title>
  <item>
    <title>Guide to Local AI on 8GB RAM</title>
    <link>https://example.org/posts/local-ai</link>
    <guid>post-local-ai</guid>
    <description><![CDATA[<p>Practical ONNX and Whisper tuning guide.</p>]]></description>
    <pubDate>2026-12-09T08:00:00Z</pubDate>
    <enclosure url="https://cdn.example.org/img/cover.jpg" type="image/jpeg" />
    <media:content url="https://cdn.example.org/vid/demo.mp4" medium="video" type="video/mp4" />
    <media:thumbnail url="https://cdn.example.org/img/thumb.png" />
  </item>
</channel></rss>
"""

_SAMPLE_ATOM_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Podcast Atom Feed</title>
  <entry>
    <id>ep-42</id>
    <title>Episode 42: Fast Python</title>
    <summary>Deep dive into asyncio.</summary>
    <link rel="alternate" href="https://example.org/ep42" />
    <link rel="enclosure" href="https://cdn.example.org/audio/ep42.ogg" type="audio/ogg" />
    <published>2026-12-09T12:00:00Z</published>
  </entry>
</feed>
"""


def test_full_media_html_and_rss_parsing():
    # Persian normalization & query parser
    assert tr_s.normalize_persian("بِيت‌كوين ۱۴۰۵") == "بیت کوین 1405"
    assert tr_s.matches_keywords("قیمت بيت‌كوين امروز جهش کرد", ("بیت‌کوین",), ("تبلیغات",)) is True
    assert tr_s.matches_keywords("قیمت بیت کوین - تبلیغات ویژه", ("بیت‌کوین",), ("تبلیغات",)) is False

    pq = tr_s.parse_search_query('"هوش مصنوعی" فارسی -اسپانسر')
    assert pq.phrases == ("هوش مصنوعی",)
    assert pq.terms == ("فارسی",)
    assert pq.excludes == ("اسپانسر",)
    assert '"هوش مصنوعی"' in pq.fts_expr and "فارسی*" in pq.fts_expr

    # Full-media t.me/s/ parsing across all media types
    ch_title, items = tr_s.parse_telegram_preview_html(_RICH_MEDIA_TG_HTML, "media_ch")
    assert "رسانه‌ای" in ch_title
    by_key = {it["external_key"]: it for it in items}

    # 1. Single photo
    p_single = by_key["tg:media_ch/201"]
    assert p_single["has_media"] is True
    assert len(p_single["media"]) == 1
    assert p_single["media"][0]["type"] == "photo"
    assert p_single["media"][0]["url"] == "https://cdn.example.org/photos/one.jpg"

    # 2. Multi-photo album (media group)
    p_album = by_key["tg:media_ch/202"]
    assert p_album["has_media"] is True
    assert len(p_album["media"]) == 3
    assert [m["type"] for m in p_album["media"]] == ["photo", "photo", "photo"]
    assert [m["url"] for m in p_album["media"]] == [
        "https://cdn.example.org/album/img1.jpg",
        "https://cdn.example.org/album/img2.jpg",
        "https://cdn.example.org/album/img3.jpg",
    ]

    # 3. Direct <video src> (prefer video over thumb; no duplicate)
    p_vid = by_key["tg:media_ch/203"]
    assert len(p_vid["media"]) == 1
    assert p_vid["media"][0]["type"] == "video"
    assert p_vid["media"][0]["url"] == "https://cdn.example.org/vid/review.mp4"

    # 4. Video without direct src -> falls back to video thumb tagged as type="photo"
    p_vthumb = by_key["tg:media_ch/204"]
    assert p_vthumb["has_media"] is True
    assert len(p_vthumb["media"]) == 1
    assert p_vthumb["media"][0]["type"] == "photo"
    assert p_vthumb["media"][0]["url"] == "https://cdn.example.org/vid/poster_only.jpg"

    # 5. Voice note (<audio class="tgme_widget_message_voice">)
    p_voice = by_key["tg:media_ch/205"]
    assert len(p_voice["media"]) == 1
    assert p_voice["media"][0]["type"] == "voice"
    assert p_voice["media"][0]["url"] == "https://cdn.example.org/voice/daily.ogg"

    # 6. Document with title, size note & direct URL
    p_doc = by_key["tg:media_ch/206"]
    assert len(p_doc["media"]) == 1
    assert p_doc["media"][0]["type"] == "document"
    assert p_doc["media"][0]["url"] == "https://cdn.example.org/docs/annual_report.pdf"
    assert p_doc["media"][0]["name"] == "annual_report.pdf"
    assert "3.4 MB" in p_doc["body"]

    # 7. Reply-quoted message preserves actual reply text AND multi-video album preserves exact forward DOM order
    p_reply_vids = by_key["tg:media_ch/207"]
    assert "پاسخ اصلی" in p_reply_vids["title"]
    assert "نقل‌قول قدیمی" not in p_reply_vids["body"]
    assert [m["url"] for m in p_reply_vids["media"]] == [
        "https://cdn.example.org/vid/part1.mp4",
        "https://cdn.example.org/vid/part2.mp4",
    ]

    # 8. Document without direct CDN URL (permalink only) still marks has_media=True and preserves filename/size
    p_doc_only = by_key["tg:media_ch/208"]
    assert p_doc_only["has_media"] is True
    assert p_doc_only["media"] == []
    assert "dataset_pack.zip" in p_doc_only["title"]
    assert "42.0 MB" in p_doc_only["body"]

    # RSS 2.0 enclosures + media:content + media:thumbnail
    rss_title, rss_items = tr_s.parse_rss_xml(_SAMPLE_RSS_XML, "https://example.org/feed.xml")
    assert rss_title == "Tech Blog RSS"
    assert len(rss_items) == 1
    assert rss_items[0]["has_media"] is True
    rss_media = rss_items[0]["media"]
    assert len(rss_media) == 3
    assert [(m["type"], m["url"]) for m in rss_media] == [
        ("photo", "https://cdn.example.org/img/cover.jpg"),
        ("video", "https://cdn.example.org/vid/demo.mp4"),
        ("photo", "https://cdn.example.org/img/thumb.png"),
    ]

    # Atom enclosure
    atom_title, atom_items = tr_s.parse_rss_xml(_SAMPLE_ATOM_XML, "https://example.org/atom.xml")
    assert atom_title == "Podcast Atom Feed"
    assert atom_items[0]["media"] == [
        {"type": "voice", "url": "https://cdn.example.org/audio/ep42.ogg", "name": "ep42.ogg"}
    ]

    # Website RSS auto-discovery + SSRF guard
    feed_href, site_title, _ = tr_s.discover_rss_and_parse_web(
        '<html><head><title>My Site</title><link rel="alternate" type="application/rss+xml" href="/rss.xml"/></head></html>',
        "https://example.org/",
    )
    assert feed_href == "https://example.org/rss.xml"
    assert site_title == "My Site"
    st, h, fu, nm = tr_s.parse_source_input("https://t.me/s/zoomit_ir")
    assert (st, h, fu, nm) == ("telegram", "@zoomit_ir", "https://t.me/s/zoomit_ir", "zoomit_ir")
    with pytest.raises(tr_s.SourceError):
        tr_s.parse_source_input("http://127.0.0.1/secret")


@pytest.mark.asyncio
async def test_tracker_entry_menu_and_dispatcher_mount(tmp_path):
    db.set_path(tmp_path / "tracker_menu.db")
    await db.init_db()

    dp = main.build_dispatcher()
    assert "tracker" in {r.name for r in dp.sub_routers}
    assert "gift" not in {r.name for r in dp.sub_routers}
    assert keyboards.BTN_TRACKER == "🔔 رصدگر هوشمند"

    st = SimState()
    m = _sim_msg(tr_h.LABEL, uid=9300)
    await tr_h.open_tool(m, st)
    assert await st.get_state() == tr_h.TrackerSG.menu.state

    txt = m.answer.await_args_list[0].args[0]
    assert "<blockquote>" in txt and txt.count("<blockquote>") == txt.count("</blockquote>")
    rm = m.answer.await_args_list[0].kwargs["reply_markup"]
    _assert_strict_reply_colors(rm)
    flat = [btn.text for row in rm.keyboard for btn in row]
    assert flat == [keyboards.BTN_PREV, keyboards.BTN_BACK]
    inline = m.answer.await_args.kwargs["reply_markup"]
    assert any(b.callback_data == "tk:link" for row in inline.inline_keyboard for b in row)
    assert all(b.style is None for row in inline.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_full_media_delivery_photo_album_video_and_fallback(tmp_path, monkeypatch):
    created_workdirs: list[Path] = []

    def fake_new_workdir(uid):
        d = tmp_path / f"wd_{len(created_workdirs)}"
        d.mkdir(parents=True, exist_ok=True)
        created_workdirs.append(d)
        return d

    monkeypatch.setattr(tr_h, "new_workdir", fake_new_workdir)

    async def fake_download(media_items, workdir, *, max_files=10, timeout_sec=25.0):
        out = []
        for idx, m in enumerate(media_items[:max_files]):
            if "fail.cdn" in m["url"]:
                continue
            fname = m.get("name") or f"file_{idx}.bin"
            p = workdir / f"{idx:02d}_{fname}"
            p.write_bytes(b"FAKE_MEDIA_PAYLOAD_" + str(idx).encode())
            out.append((m["type"], p, fname))
        return out

    monkeypatch.setattr(tr_s, "download_post_media", fake_download)

    # 1. Single photo delivery -> answer_photo + caption <= 1024 + temp cleaned
    msg_photo = _sim_msg(uid=9310)
    item_photo = {
        "id": 11,
        "source_type": "telegram",
        "source_name": "کانال عکس",
        "title": "عکس جدید",
        "body": "متن توضیح تصویر",
        "post_url": "https://t.me/media_ch/201",
        "published_at": "2026-12-09 08:00",
        "has_media": True,
        "media": [{"type": "photo", "url": "https://cdn.example.org/one.jpg", "name": "one.jpg"}],
    }
    kb_photo = tr_h._item_detail_kb(item_photo)
    _assert_neutral_inline(kb_photo)
    await tr_h.deliver_full_post(msg_photo, msg_photo, item_photo, reply_markup=kb_photo)
    assert msg_photo.answer_photo.await_count == 1
    cap = msg_photo.answer_photo.await_args.kwargs["caption"]
    assert len(cap) <= 1024
    assert cap.count("@ChantehTools_bot") == 1
    assert msg_photo.answer_photo.await_args.kwargs["reply_markup"] is kb_photo
    assert not created_workdirs[-1].exists()

    # 2. Multi-photo + video album -> answer_media_group (InputMediaPhoto/Video) + follow-up action bar + temp cleaned
    msg_album = _sim_msg(uid=9311)
    item_album = {
        "id": 12,
        "source_type": "telegram",
        "source_name": "کانال آلبوم",
        "title": "آلبوم چندرسانه‌ای",
        "body": "گزارش تصویری کامل",
        "post_url": "https://t.me/media_ch/202",
        "published_at": "2026-12-09 09:00",
        "has_media": True,
        "media": [
            {"type": "photo", "url": "https://cdn.example.org/a1.jpg", "name": "a1.jpg"},
            {"type": "photo", "url": "https://cdn.example.org/a2.jpg", "name": "a2.jpg"},
            {"type": "video", "url": "https://cdn.example.org/a3.mp4", "name": "a3.mp4"},
        ],
    }
    kb_album = tr_h._item_detail_kb(item_album)
    await tr_h.deliver_full_post(msg_album, msg_album, item_album, reply_markup=kb_album)
    assert msg_album.answer_media_group.await_count == 1
    mg = msg_album.answer_media_group.await_args.args[0]
    assert len(mg) == 3
    assert isinstance(mg[0], InputMediaPhoto) and mg[0].caption and len(mg[0].caption) <= 1024
    assert isinstance(mg[1], InputMediaPhoto) and mg[1].caption is None
    assert isinstance(mg[2], InputMediaVideo)
    assert msg_album.answer.await_count == 1
    assert msg_album.answer.await_args.kwargs["reply_markup"] is kb_album
    assert not created_workdirs[-1].exists()

    # 3. Single video delivery -> answer_video with streaming
    msg_vid = _sim_msg(uid=9312)
    item_vid = {
        "id": 13,
        "source_type": "telegram",
        "source_name": "کانال ویدیو",
        "title": "بررسی ویدیویی",
        "body": "توضیح ویدیو",
        "post_url": "https://t.me/media_ch/203",
        "published_at": "2026-12-09 10:00",
        "has_media": True,
        "media": [{"type": "video", "url": "https://cdn.example.org/review.mp4", "name": "review.mp4"}],
    }
    await tr_h.deliver_full_post(msg_vid, msg_vid, item_vid, reply_markup=tr_h._item_detail_kb(item_vid))
    assert msg_vid.answer_video.await_count == 1
    assert msg_vid.answer_video.await_args.kwargs["supports_streaming"] is True
    assert not created_workdirs[-1].exists()

    # 4. Graceful honest fallback when remote CDN fails on a media post
    msg_fail = _sim_msg(uid=9313)
    item_fail = {
        "id": 14,
        "source_type": "telegram",
        "source_name": "کانال محدود",
        "title": "رسانه محافظت‌شده",
        "body": "متن پست",
        "post_url": "https://t.me/media_ch/204",
        "published_at": "2026-12-09 10:30",
        "has_media": True,
        "media": [{"type": "photo", "url": "https://fail.cdn.example.org/blocked.jpg", "name": "blocked.jpg"}],
    }
    await tr_h.deliver_full_post(msg_fail, msg_fail, item_fail, reply_markup=tr_h._item_detail_kb(item_fail))
    assert msg_fail.answer_photo.await_count == 0
    assert msg_fail.answer.await_count == 1
    fallback_txt = msg_fail.answer.await_args.args[0]
    assert "محدود" in fallback_txt
    kb_used = msg_fail.answer.await_args.kwargs["reply_markup"]
    btn_texts = [b.text for row in kb_used.inline_keyboard for b in row]
    assert any("مشاهده در منبع" in t for t in btn_texts)
    assert any("دانلود رسانه" in t for t in btn_texts)
    assert not created_workdirs[-1].exists()

    # 5. Live background alert via Bot (send_live_alert) delivers real photo!
    bot = _sim_msg(uid=9314).bot
    await tr_h.send_live_alert(bot, 9314, {"id": 1, "name": "کانال زنده", "source_type": "telegram"}, item_photo)
    assert bot.send_photo.await_count == 1
    assert not created_workdirs[-1].exists()

    # 6. Live background alert for album delivers send_media_group + action bar
    bot_album = _sim_msg(uid=9315).bot
    await tr_h.send_live_alert(bot_album, 9315, {"id": 1, "name": "کانال آلبوم", "source_type": "telegram"}, item_album)
    assert bot_album.send_media_group.await_count == 1
    assert bot_album.send_message.await_count == 1
    assert not created_workdirs[-1].exists()

    # 7. Overflow caption (>1024 chars) on single photo sends photo with <=1024 caption + full text card with keyboard
    msg_long = _sim_msg(uid=9316)
    item_long = dict(item_photo, body="توضیح مفصل خبر فارسی " * 90)
    kb_long = tr_h._item_detail_kb(item_long)
    await tr_h.deliver_full_post(msg_long, msg_long, item_long, reply_markup=kb_long)
    assert msg_long.answer_photo.await_count == 1
    assert len(msg_long.answer_photo.await_args.kwargs["caption"]) <= 1024
    assert msg_long.answer_photo.await_args.kwargs.get("reply_markup") is None
    assert msg_long.answer.await_count == 1
    assert msg_long.answer.await_args.kwargs["reply_markup"] is kb_long
    assert not created_workdirs[-1].exists()

    # 8. Album send_media_group failure degrades cleanly to sequential individual media delivery (never drops media)
    msg_mg_fail = _sim_msg(uid=9317)
    msg_mg_fail.answer_media_group = AsyncMock(side_effect=RuntimeError("PHOTO_INVALID_DIMENSIONS"))
    kb_mg_fail = tr_h._item_detail_kb(item_album)
    await tr_h.deliver_full_post(msg_mg_fail, msg_mg_fail, item_album, reply_markup=kb_mg_fail)
    assert msg_mg_fail.answer_media_group.await_count == 1
    assert msg_mg_fail.answer_photo.await_count == 2
    assert msg_mg_fail.answer_video.await_count == 1
    assert msg_mg_fail.answer.await_count == 1
    assert msg_mg_fail.answer.await_args.kwargs["reply_markup"] is kb_mg_fail
    assert not created_workdirs[-1].exists()


@pytest.mark.asyncio
async def test_download_post_media_ssrf_guard(tmp_path):
    # Private / loopback / non-HTTP URLs must be rejected before any network call
    res = await tr_s.download_post_media(
        [
            {"type": "photo", "url": "http://127.0.0.1/secret.jpg", "name": "secret.jpg"},
            {"type": "photo", "url": "http://169.254.169.254/latest/meta-data", "name": "meta.jpg"},
            {"type": "photo", "url": "file:///etc/passwd", "name": "passwd"},
        ],
        tmp_path / "dl",
    )
    assert res == []


@pytest.mark.asyncio
async def test_daily_feed_saved_posts_fts5_alerts_and_ttl_prune(tmp_path, monkeypatch):
    db.set_path(tmp_path / "tracker_live.db")
    await db.init_db()
    uid = 9305

    # Mock media download so handler view/daily/saved tests stay 100% offline & fast
    monkeypatch.setattr(tr_s, "download_post_media", AsyncMock(return_value=[]))

    _, parsed_initial = tr_s.parse_telegram_preview_html(_SAMPLE_TG_HTML, "zoomit_ir")

    async def fake_fetch_live(source_type, fetch_url, handle_or_url):
        return "telegram", "https://t.me/s/zoomit_ir", "کانال فناوری زومیت", list(parsed_initial)

    monkeypatch.setattr(tr_s, "fetch_source_live", fake_fetch_live)

    # 1. Add & initial seed via handler -> indexes 2 posts (with media_json persisted!) into SQLite FTS5
    st = SimState(tr_h.TrackerSG.add_source)
    m_add = _sim_msg("@zoomit_ir", uid=uid)
    await tr_h.receive_new_source(m_add, st)
    assert await st.get_state() == tr_h.TrackerSG.menu.state
    _assert_neutral_inline(m_add.answer.await_args.kwargs["reply_markup"])

    sources = await db.tracker_list_sources(uid)
    assert len(sources) == 1
    src_id = sources[0]["id"]
    assert sources[0]["item_count"] == 2

    # 2. Daily channel feed (last 24h) returns freshly fetched posts with persisted media list
    daily_items = await db.tracker_daily_items(uid, hours=24, limit=20)
    assert len(daily_items) == 2
    media_post = next(it for it in daily_items if it["external_key"] == "tg:zoomit_ir/1001")
    assert media_post["media"] == [
        {"type": "photo", "url": "https://cdn4.telesco.pe/file/single_photo.jpg", "name": "single_photo.jpg"}
    ]

    # Daily feed UI button + next/prev navigation (tk:dnav)
    m_daily = _sim_msg(tr_h.BTN_DAILY, uid=uid)
    await tr_h.btn_daily_feed(m_daily, st)
    daily_kb = m_daily.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(daily_kb)
    call_nav = _sim_call("tk:dnav:all:0", uid=uid)
    await tr_h.cb_daily_nav(call_nav)
    assert call_nav.message.answer.await_count == 1
    nav_kb = call_nav.message.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(nav_kb)
    assert any(btn.callback_data == "tk:dnav:all:1" for row in nav_kb.inline_keyboard for btn in row)

    # 3. Saved posts (1-tap bookmark -> list -> view -> delete)
    call_save = _sim_call(f"tk:save:{media_post['id']}", uid=uid)
    await tr_h.cb_save_item(call_save)
    saved_list = await db.tracker_list_saved(uid)
    assert len(saved_list) == 1
    saved_id = saved_list[0]["id"]
    assert saved_list[0]["media"] == media_post["media"]

    # Duplicate save is idempotent
    _, created_dup = await db.tracker_save_post(
        uid,
        source_name=media_post["source_name"],
        title=media_post["title"],
        body=media_post["body"],
        post_url=media_post["post_url"],
        media=media_post["media"],
    )
    assert created_dup is False

    # View saved post via handler + saved media download handoff (tk:svdl)
    call_sv = _sim_call(f"tk:sv:{saved_id}", uid=uid)
    await tr_h.cb_view_saved(call_sv)
    assert call_sv.message.answer.await_count == 1
    sv_kb = call_sv.message.answer.await_args.kwargs["reply_markup"]
    _assert_neutral_inline(sv_kb)
    assert any(btn.callback_data == f"tk:svdl:{saved_id}" for row in sv_kb.inline_keyboard for btn in row)

    call_svdl = _sim_call(f"tk:svdl:{saved_id}", uid=uid)
    await tr_h.cb_saved_download_handoff(call_svdl)
    assert call_svdl.message.edit_text.await_count == 1
    _assert_neutral_inline(call_svdl.message.edit_text.await_args.kwargs["reply_markup"])

    # Delete saved post via handler
    call_svdel = _sim_call(f"tk:svdel:{saved_id}", uid=uid)
    await tr_h.cb_delete_saved(call_svdel)
    assert await db.tracker_list_saved(uid) == []

    # 4. High-precision FTS5 Persian search
    _, matched_items = await tr_s.search_my_sources(uid, "بیت کوین 1405")
    assert len(matched_items) == 1
    assert matched_items[0]["external_key"] == "tg:zoomit_ir/1002"

    _, phrase_items = await tr_s.search_my_sources(uid, '"هوش مصنوعی" -بیت')
    assert len(phrase_items) == 1
    assert phrase_items[0]["external_key"] == "tg:zoomit_ir/1001"

    # 5. Keyword filter + real background alert poller detects ONLY brand-new matching post (with media!)
    await db.tracker_set_keywords(uid, src_id, include_keywords=("هوش مصنوعی",), exclude_keywords=("تبلیغات",))
    new_post = {
        "external_key": "tg:zoomit_ir/1003",
        "title": "انتشار مدل هوش مصنوعی سبک جدید",
        "body": "نسخه جدید مدل هوش مصنوعی برای اجرای محلی منتشر شد.",
        "norm_title": tr_s.normalize_persian("انتشار مدل هوش مصنوعی سبک جدید"),
        "norm_body": tr_s.normalize_persian("نسخه جدید مدل هوش مصنوعی برای اجرای محلی منتشر شد."),
        "post_url": "https://t.me/zoomit_ir/1003",
        "published_at": "2026-12-09 11:00",
        "has_media": True,
        "media": [{"type": "photo", "url": "https://cdn.example.org/new_ai.jpg", "name": "new_ai.jpg"}],
    }
    ad_post = {
        "external_key": "tg:zoomit_ir/1004",
        "title": "تبلیغات دوره هوش مصنوعی",
        "body": "تبلیغات ویژه ثبت‌نام دوره",
        "norm_title": tr_s.normalize_persian("تبلیغات دوره هوش مصنوعی"),
        "norm_body": tr_s.normalize_persian("تبلیغات ویژه ثبت‌نام دوره"),
        "post_url": "https://t.me/zoomit_ir/1004",
        "published_at": "2026-12-09 11:05",
        "has_media": False,
        "media": [],
    }

    async def fake_fetch_updated(source_type, fetch_url, handle_or_url):
        return "telegram", "https://t.me/s/zoomit_ir", "کانال فناوری زومیت", [ad_post, new_post] + list(parsed_initial)

    monkeypatch.setattr(tr_s, "fetch_source_live", fake_fetch_updated)

    delivered: list[tuple[int, dict, dict]] = []

    async def fake_notify(u, s, it):
        delivered.append((u, s, it))

    sent_count = await tr_s.poll_due_sources_once(fake_notify)
    assert sent_count == 1
    assert len(delivered) == 1
    assert delivered[0][2]["external_key"] == "tg:zoomit_ir/1003"
    assert delivered[0][2]["media"][0]["url"] == "https://cdn.example.org/new_ai.jpg"

    # Polling again must NOT re-send duplicates
    assert await tr_s.poll_due_sources_once(fake_notify) == 0

    # 6. Public Telegram search flow (mocked DDGS + live t.me/s/ verification with media preserved)
    monkeypatch.setattr(
        tr_s,
        "_ddgs_telegram_search_blocking",
        lambda q, max_results=18: [
            {"href": "https://t.me/s/zoomit_ir", "title": "Zoomit", "body": "اخبار هوش مصنوعی"}
        ],
    )
    monkeypatch.setattr(
        tr_s,
        "fetch_telegram_channel",
        AsyncMock(return_value=("کانال فناوری زومیت", [new_post] + list(parsed_initial))),
    )
    hits = await tr_s.search_public_telegram("هوش مصنوعی")
    assert hits and hits[0].live_verified is True and hits[0].channel == "zoomit_ir"
    assert hits[0].media_dicts()[0]["url"] == "https://cdn.example.org/new_ai.jpg"

    # 7. TTL / cap pruning works cleanly
    pruned = await db.tracker_prune_items(max_age_days=30, max_per_source=2)
    assert pruned == 2


def test_tracker_service_ui_agnostic_and_zero_mock_or_translator_collision():
    svc_src = Path(tr_s.__file__).read_text(encoding="utf-8")
    assert "@TakhfifShopSample" not in svc_src
    assert "simulate_capture" not in svc_src
    tree = ast.parse(svc_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("aiogram", "utils.bot_ui"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(("aiogram", "utils.bot_ui"))

    h_src = Path(tr_h.__file__).read_text(encoding="utf-8")
    assert "tr:sim:" not in h_src
    assert "tr:lang:" not in h_src and "tr:re:" not in h_src

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.downloader import handler as dl
from utils import job_queue, tg_files
from utils.bot_ui import get_ctx_payload


async def test_fast_download_edits_one_card_then_suggests_actions(monkeypatch):
    monkeypatch.setattr(job_queue, "EDIT_INTERVAL", 0)
    monkeypatch.setattr(dl.db, "get_cached_file", AsyncMock(return_value=None))
    monkeypatch.setattr(dl, "cache_sent", AsyncMock())
    status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock(return_value=status))
    state = SimpleNamespace(get_data=AsyncMock(return_value={}), update_data=AsyncMock())

    async def download(url, platform, code, workdir, on_progress=None, **kwargs):
        if on_progress:
            for i in range(100):
                on_progress(i, 100)
        return [workdir / "clip.mp4"]

    monkeypatch.setattr(dl.service, "download", download)
    monkeypatch.setattr(dl, "send_path", AsyncMock(return_value=("VID", "video")))
    await dl._process_url(message, state, "https://youtu.be/clip", "youtube", "720", uid=45)

    initial, actions = message.answer.await_args_list
    updates = [initial, *status.edit_text.await_args_list]
    assert len(updates) == 3
    for call, label in zip(updates, ("۱/۳ شناسایی لینک", "۲/۳ دانلود فایل", "۳/۳ ارسال به تلگرام")):
        assert f"<b>{label}</b>" in call.args[0]
        assert "٪" not in call.args[0] and "<blockquote>" in call.args[0]
        assert call.kwargs["reply_markup"] == initial.kwargs["reply_markup"]
    status.delete.assert_awaited_once()
    buttons = actions.kwargs["reply_markup"].inline_keyboard[0]
    assert any(b.callback_data == "ctx:goto:video_quality" for b in buttons)
    assert all(b.style is None for b in buttons)


@pytest.mark.parametrize("legacy", [False, True])
async def test_cached_download_suggests_actions_for_requesting_user(monkeypatch, legacy):
    hits = [("DOC", "document")]
    if legacy:
        hits.insert(0, None)
    monkeypatch.setattr(dl.db, "get_cached_file", AsyncMock(side_effect=hits))
    monkeypatch.setattr(tg_files, "send_cached", AsyncMock())
    monkeypatch.setattr(dl.service, "download", AsyncMock())
    message = SimpleNamespace(answer=AsyncMock(), from_user=SimpleNamespace(id=999))
    await dl._process_url(message, None, "https://youtu.be/clip", "youtube", "720", uid=45)
    dl.service.download.assert_not_awaited()
    tg_files.send_cached.assert_awaited_once()
    message.answer.assert_awaited_once()
    buttons = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0]
    token = next(b.callback_data.split(":")[-1] for b in buttons if b.callback_data.startswith("ctx:mklink:"))
    assert get_ctx_payload(token, 999) is None
    assert get_ctx_payload(token, 45)["file_id"] == "DOC"

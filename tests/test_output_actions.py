from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.handlers import cb_ctx_goto_tool
from core.keyboards import tools_menu
from utils.bot_ui import output_actions_kb


def test_voice_menu_label():
    labels = [button.text for row in tools_menu().keyboard for button in row]
    assert labels.count('🎙 تبدیل متن') == 1
    assert '🎙 تبدیل به متن' not in labels


@pytest.mark.parametrize('kind, name, source, expected', [
    ('video', '', 'downloader', ('video_quality', 'converter')),
    ('document', 'movie.MKV', 'file_fetcher', ('video_quality', 'converter')),
    ('voice', '', 'downloader', ('noise_cancelling', 'voice_to_text')),
    ('document', 'song.m4a', 'audio_quality', ('noise_cancelling', 'voice_to_text')),
    ('audio', '', 'noise_cancelling', ('voice_to_text', 'audio_quality')),
    ('photo', '', 'downloader', ('image_quality', 'sticker_maker')),
    ('document', 'photo.PNG', 'converter', ('image_quality', 'sticker_maker')),
    ('document', 'index.html', 'downloader', ('link_maker', 'archiver')),
    ('document', 'out.pdf', 'converter', ('link_maker', 'archiver')),
    ('video', '', 'video_quality', ('converter', 'link_maker')),
    ('photo', '', 'image_quality', ('sticker_maker', 'link_maker')),
])
async def test_output_pair_dispatches_to_live_tools(kind, name, source, expected, monkeypatch):
    row, = output_actions_kb(kind, name, source=source).inline_keyboard
    assert [b.callback_data for b in row] == [f'ctx:goto:{key}' for key in expected]
    for button, key in zip(row, expected):
        assert button.style is None
        handler = import_module(f'modules.{key}.handler')
        open_tool = AsyncMock()
        monkeypatch.setattr(handler, 'open_tool', open_tool)
        call = SimpleNamespace(data=button.callback_data, answer=AsyncMock(), message=object())
        state = object()
        await cb_ctx_goto_tool(call, state)
        open_tool.assert_awaited_once_with(call.message, state)


def test_archive_pair_preserves_link_and_opens_extraction():
    from modules.archiver.handler import ACTIONS
    row, = output_actions_kb('document', 'files.zip', source='archiver', token='sample').inline_keyboard
    assert [b.callback_data for b in row] == ['ctx:mklink:sample', 'ar:act:extract']
    assert 'extract' in ACTIONS.values()

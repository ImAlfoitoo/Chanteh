import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pymupdf
import pytest

from core.config import tool
from database import db
from modules.archiver import handler as archive_ui, service as archive
from modules.audio_quality import service as audio
from modules.converter import handler as converter_ui, service as converter
from modules.downloader import handler as dl, resolver
from modules.video_quality import service as video
from utils.proc import run_cmd


async def test_quality_shortcut_and_expiry(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_path', tmp_path / 'media.db')
    monkeypatch.setattr(db, '_force_local', True)
    await db.init_db()
    info = resolver.LinkInfo('https://youtu.be/test', 'youtube', 'video')
    token = resolver.register_link(72, info)
    msg = SimpleNamespace(edit_text=AsyncMock())
    call = SimpleNamespace(from_user=SimpleNamespace(id=72), answer=AsyncMock(), message=msg,
                           data=f'dl:pref:{token}:720')
    await dl.cb_preference(call)
    assert await db.pref_get(72, dl.QUALITY_PREF) == '720'
    assert await db.pref_get(73, dl.QUALITY_PREF) is None
    assert msg.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == f'dl:g:{token}:720'
    call.data = f'dl:pref:{token}:clear'
    await dl.cb_preference(call)
    assert await db.pref_get(72, dl.QUALITY_PREF) is None
    await db.cache_put('old', 'abc', 'video')
    await db.cache_put('new', 'xyz', 'video')
    async with db._connect() as conn:
        await conn.execute("UPDATE file_cache SET created_at='2001-01-01' WHERE cache_key='old'")
        await conn.commit()
    assert await db.get_cached_file('old') is None and await db.cache_get('old') is None
    assert await db.prune_file_cache() == 1
    assert await db.get_cached_file('new') == ('xyz', 'video')


async def test_zip_selection_preserves_duplicates_and_pages(tmp_path):
    src = tmp_path / 'data.zip'
    with zipfile.ZipFile(src, 'w') as z:
        for i in range(10):
            z.writestr(f'{i}/file.txt', str(i))
    names = [f.filename for f in archive.zip_members(src)]
    kb = archive_ui._zip_keyboard('abc', names, [1, 9], 1)
    assert kb.inline_keyboard[1][0].callback_data == 'ar:zip:abc:9'
    assert kb.inline_keyboard[1][0].text.startswith('✅')
    files = await archive.extract_selected(src, tmp_path / 'out', [9, 1, 9])
    assert [f.read_text() for f in files] == ['1', '9']
    assert len(list((tmp_path / 'out').rglob('*.txt'))) == 2


@pytest.mark.parametrize('name', ['../escape', 'folder\\..\\unsafe', 'D:/outside', '/tmp/unsafe', 'file:stream'])
async def test_zip_unsafe_paths(tmp_path, name):
    src = tmp_path / 'data.zip'
    with zipfile.ZipFile(src, 'w') as z:
        z.writestr(name, 'bad')
    with pytest.raises(archive.Unsupported):
        await archive.extract_selected(src, tmp_path / 'out', [0])
    assert not (tmp_path / 'out').exists()


def test_zip_inflation_limit(tmp_path):
    src = tmp_path / 'large.zip'
    with zipfile.ZipFile(src, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('large.txt', b'0' * 1024**2)
    with pytest.raises(archive.ArchiveTooLarge):
        archive.zip_members(src)


async def test_searchable_image_and_scan(tmp_path, monkeypatch):
    assert any(b.callback_data == 'cv:target:ocr_pdf' for row in converter_ui.targets_inline_kb().inline_keyboard for b in row)
    image = tmp_path / 'scan.png'
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=150)
        page.insert_text((30, 80), 'Searchable document', fontsize=27)
        page.get_pixmap(dpi=150).save(image)
    scan = tmp_path / 'scan.pdf'
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page(width=400, height=150)
            page.insert_image(page.rect, filename=str(image))
        doc.save(scan)
    for src, count in [(image, 1), (scan, 2)]:
        out, = await converter.convert('ocr_pdf', src, tmp_path / 'out')
        with pymupdf.open(out) as doc:
            assert len(doc) == count and all('document' in p.get_text().lower() for p in doc)
    monkeypatch.setattr(converter, 'TESSDATA_DIR', tmp_path)
    (tmp_path / 'eng.traineddata').touch()
    assert converter.ocr_lang() == 'eng'


async def test_persian_scan_search(tmp_path):
    if 'fas' not in converter.ocr_lang():
        pytest.skip('Persian language data unavailable')
    scan = tmp_path / 'persian.pdf'
    with pymupdf.open() as source, pymupdf.open() as raster:
        page = source.new_page(width=600, height=180)
        page.insert_htmlbox(page.rect, '<p dir="rtl" style="font-size:32px">کتاب فارسی ایران زبان فارسی</p>')
        image = page.get_pixmap(dpi=250)
        page = raster.new_page(width=600, height=180)
        page.insert_image(page.rect, pixmap=image)
        assert not page.get_text()
        raster.save(scan)
    result, = await converter.convert('ocr_pdf', scan, tmp_path)
    with pymupdf.open(result) as pdf:
        assert pdf[0].search_for('فارسی')


async def test_speed_and_round_video(tmp_path):
    clip = tmp_path / 'sample.mp4'
    await run_cmd([tool('ffmpeg'), '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=blue:s=320x160',
                   '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '2', '-c:v', 'libx264', '-c:a', 'aac', str(clip)])
    for key, speed in audio.SPEEDS.items():
        _, summary = await audio.enhance_audio(clip, tmp_path, key)
        assert summary.duration == pytest.approx(2 / speed, abs=.16)
    note, summary = await video.change_quality(clip, tmp_path, 'note')
    assert note.is_file() and summary.width == summary.height <= 640 and summary.has_audio
    assert 0 < summary.duration <= 60

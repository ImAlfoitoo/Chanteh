import asyncio
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from modules.archiver import handler as ui, service


def archive(path, names):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        for i, name in enumerate(names):
            z.writestr(name, str(i))
    return path


@pytest.mark.parametrize('name', [r'\\host\share\data', 'folder/.. /x', 'CON/file', 'foo./file',
                                  'dir/./file', 'a//b', 'report\u202egnp.exe', 'a/../b', 'NUL.txt'])
async def test_zip_rejects_unsafe_unselected_entry(tmp_path, name):
    src = archive(tmp_path / 'in.zip', ['ok', name])
    with pytest.raises(service.Unsupported):
        await service.extract_selected(src, tmp_path / 'out', [0])
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('kind', [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR])
def test_zip_special_files(tmp_path, kind):
    item = zipfile.ZipInfo('entry')
    item.external_attr = (kind | 0o644) << 16
    with pytest.raises(service.Unsupported):
        service.zip_members(archive(tmp_path / 'special.zip', [item]))


def test_zip_metadata_limits_and_encryption(tmp_path, monkeypatch):
    src = archive(tmp_path / 'in.zip', ['a', 'b'])
    with monkeypatch.context() as m:
        m.setattr(service, 'MAX_EXTRACT_FILES', 1)
        with pytest.raises(service.ArchiveTooLarge):
            service.zip_members(src)
    with monkeypatch.context() as m:
        m.setattr(service, 'MAX_EXTRACT_BYTES', 1)
        with pytest.raises(service.ArchiveTooLarge):
            service.zip_members(src)
    data = bytearray(src.read_bytes())
    data[data.index(b'PK\x01\x02') + 8] |= 1
    src.write_bytes(data)
    with pytest.raises(service.EncryptedArchive):
        service.zip_members(src)


@pytest.mark.parametrize('payload,error', [(b'12', service.ArchiveTooLarge), (b'', service.Unsupported)])
async def test_zip_stream_mismatch_rolls_back_previous_outputs(tmp_path, monkeypatch, payload, error):
    src = archive(tmp_path / 'in.zip', ['a', 'b'])
    read = zipfile.ZipExtFile.read

    def faulty_read(self, n=-1):
        assert 0 < n <= 65536
        return payload if self.name == 'b' else read(self, n)

    monkeypatch.setattr(zipfile.ZipExtFile, 'read', faulty_read)
    with pytest.raises(error):
        await service.extract_selected(src, tmp_path / 'out', [0, 1])
    assert not (tmp_path / 'out').exists()


async def test_zip_duplicate_entries_and_existing_output(tmp_path):
    with pytest.warns(UserWarning, match='Duplicate'):
        src = archive(tmp_path / 'in.zip', ['same.txt', 'same.txt', 'skip'])
    dest = tmp_path / 'out'
    files = await service.extract_selected(src, dest, [1, 0, 1])
    assert [p.read_text() for p in files] == ['0', '1']
    with pytest.raises(FileExistsError):
        await service.extract_selected(src, dest, [0])
    assert files[0].read_text() == '0'


@pytest.fixture
def picker(tmp_path, monkeypatch):
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=2, user_id=3))
    message = SimpleNamespace(from_user=SimpleNamespace(id=3), document=SimpleNamespace(file_name='docs.ZIP'),
                              answer=AsyncMock(), edit_text=AsyncMock(), bot=None)

    async def save(bot, msg, dest):
        return archive(dest / 'docs.ZIP', [f'جزوه/{i}.txt' for i in range(10)])

    def call(token, action, uid=3):
        return SimpleNamespace(from_user=SimpleNamespace(id=uid), message=message, answer=AsyncMock(),
                               data=f'ar:zip:{token}:{action}')

    workdir = ui.new_workdir
    monkeypatch.setattr(ui, 'new_workdir', lambda uid: workdir(uid, tmp_path))
    monkeypatch.setattr(ui, 'save_incoming', save)
    monkeypatch.setattr(ui, 'safe_clear_markup', AsyncMock())
    return state, message, call


async def test_zip_pages_selection_and_one_shot_delivery(picker, monkeypatch):
    state, msg, call = picker
    await ui.direct_file_smart_compress(msg, state)
    data = await state.get_data()
    token = data['zip_token']
    assert '<blockquote>' in msg.answer.await_args.args[0]
    kb = msg.answer.await_args.kwargs['reply_markup']
    assert all(b.style is None for row in kb.inline_keyboard for b in row)
    for action in ['send', '2', 'p1', '8', 'p0', '2', '3']:
        await ui.cb_zip(call(token, action), state)
    assert (await state.get_data())['zip_selected'] == [8, 3]
    delivered = []

    async def run(fn, *args, **kwargs):
        return await fn(*args)

    async def send(message, path, **kwargs):
        delivered.append(path.read_bytes())

    monkeypatch.setattr(ui, 'run_limited', run)
    monkeypatch.setattr(ui, 'send_path', send)
    monkeypatch.setattr(ui, 'safe_delete', AsyncMock())
    await asyncio.gather(*(ui.cb_zip(call(token, 'send'), state) for _ in range(2)))
    assert delivered == [b'3', b'8']
    assert not Path(data['workdir']).exists()
    assert not (await state.get_data())['zip_token']


async def test_zip_stale_callbacks_and_cancel(picker):
    state, msg, call = picker
    await ui.direct_file_smart_compress(msg, state)
    old = await state.get_data()
    await ui.receive_file(msg, state)
    assert not Path(old['workdir']).exists()
    fresh = await state.get_data()
    token = fresh['zip_token']
    for event in [call(old['zip_token'], 'all'), call(token, 'cancel', 4), call(token, '9'),
                  call(token, 'p9'), call(token, '-1'), call(token, 'all:1'), call(token, 'send')]:
        await ui.cb_zip(event, state)
        event.answer.assert_awaited_once()
        assert await state.get_data() == fresh
    await ui.cb_zip(call(token, 'cancel'), state)
    assert not Path(fresh['workdir']).exists()
    assert (await state.get_data())['workdir'] is None


@pytest.mark.parametrize('reason', ['expire', 'missing', 'ack', 'delivery'])
async def test_zip_cleanup(picker, monkeypatch, reason):
    state, msg, call = picker
    await ui.direct_file_smart_compress(msg, state)
    data = await state.get_data()
    event = call(data['zip_token'], 'all')
    process = AsyncMock(side_effect=RuntimeError('failed'))
    monkeypatch.setattr(ui, '_process', process)
    if reason == 'expire':
        await state.update_data(zip_expires=0)
    if reason == 'missing':
        Path(data['zip_path']).unlink()
    if reason == 'ack':
        event.answer.side_effect = RuntimeError('failed')
    if reason in ('ack', 'delivery'):
        with pytest.raises(RuntimeError, match='failed'):
            await ui.cb_zip(event, state)
    else:
        await ui.cb_zip(event, state)
    if reason == 'delivery':
        assert process.await_args.kwargs['selected'] == list(range(10))
    else:
        process.assert_not_awaited()
    assert not Path(data['workdir']).exists()
    assert not (await state.get_data())['zip_path']


async def test_zip_failed_picker_publish(picker, tmp_path):
    state, msg, _ = picker
    msg.answer.side_effect = RuntimeError('offline')
    with pytest.raises(RuntimeError, match='offline'):
        await ui.direct_file_smart_compress(msg, state)
    assert not list(tmp_path.rglob('*.ZIP'))
    assert not (await state.get_data())['workdir']


async def test_zip_slower_upload_cannot_replace_latest_picker(picker, monkeypatch):
    state, msg, _ = picker
    save = ui.save_incoming
    pending = asyncio.Event()
    resume = asyncio.Event()

    async def delayed(*args):
        path = await save(*args)
        if not pending.is_set():
            pending.set()
            await resume.wait()
        return path

    monkeypatch.setattr(ui, 'save_incoming', delayed)
    first = asyncio.create_task(ui.direct_file_smart_compress(msg, state))
    await asyncio.wait_for(pending.wait(), timeout=5)
    await ui.receive_file(msg, state)
    latest = await state.get_data()
    resume.set()
    await first
    assert await state.get_data() == latest
    msg.answer.assert_awaited_once()
    await ui._back_from_collect(msg, state)
    assert not Path(latest['workdir']).exists()

import asyncio
import hashlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psutil
import pytest

from database import db
from modules.converter import handler as converter
from modules.downloader import handler as downloader
from modules.movies import handler as movies
from utils import job_queue as jobs
from utils.proc import CommandError


class Chat:
    def __init__(self):
        self.updates = asyncio.Queue()
        self.delete = AsyncMock()
        self.from_user = SimpleNamespace(id=999, is_bot=True)
        self.answer_video = AsyncMock()

    async def answer(self, text, *, reply_markup=None, parse_mode=None, **kwargs):
        self.updates.put_nowait((text, reply_markup))
        return self

    edit_text = answer

    async def card(self, expected):
        text, markup = await asyncio.wait_for(self.updates.get(), 3)
        assert expected in text and "<blockquote>" in text
        button = markup.inline_keyboard[0][0]
        assert button.style is None and button.text == "❌ لغو"
        assert len(button.callback_data.encode()) <= 64
        return button.callback_data


@pytest.fixture
async def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "jobs.db")
    monkeypatch.setattr(db, "_force_local", True)
    await db.init_db()


async def test_global_fifo_live_positions_and_concurrency(monkeypatch):
    monkeypatch.setattr(jobs, "EDIT_INTERVAL", 0.01)
    queue = jobs.JobQueue(2)
    chats = [Chat() for _ in range(4)]
    release = [asyncio.Event() for _ in chats]
    started = asyncio.Queue()
    active = set()

    async def work(job):
        active.add(job.user_id)
        started.put_nowait(job.user_id)
        try:
            await release[job.user_id].wait()
        finally:
            active.remove(job.user_id)

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        for i, chat in enumerate(chats):
            group.create_task(queue.run(chat, i, "تبدیل", work))
        assert [await started.get(), await started.get()] == [0, 1]
        await chats[2].card("⏳ در صف پردازش — نفر ۱")
        await chats[3].card("⏳ در صف پردازش — نفر ۲")
        assert active == {0, 1}
        release[1].set()
        assert await started.get() == 2
        await chats[3].card("⏳ در صف پردازش — نفر ۱")
        assert active == {0, 2}
        release[0].set()
        assert await started.get() == 3
        assert active == {2, 3}
        release[2].set()
        release[3].set()
    assert queue.fifo.waiting_jobs == queue.fifo.active_jobs == 0


async def test_user_lock_and_cancel_in_queue_and_in_flight(tmp_path, monkeypatch):
    queue = jobs.JobQueue(1)
    monkeypatch.setattr(jobs, "get_queue", lambda: queue)
    first, second = Chat(), Chat()
    active = asyncio.Event()
    cancelled = []
    directory = tmp_path / "queued"
    directory.mkdir()
    (directory / "input").touch()

    async def work(job):
        path = job.workdir / "partial"
        path.touch()
        active.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append((path, job.cancelled.is_set()))

    async def press(uid, data):
        call = SimpleNamespace(from_user=SimpleNamespace(id=uid), data=data, answer=AsyncMock())
        await converter.router.callback_query.trigger(call)
        call.answer.assert_awaited_once()
        return call.answer.await_args.args[0]

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        running = group.create_task(jobs.run_job(first, 10, "تبدیل", work))
        cancel_first = await first.card("۱/۳ دریافت")
        await active.wait()
        waiting = group.create_task(jobs.run_job(second, 20, "دریافت", work, workdir=directory))
        cancel_second = await second.card("نفر ۱")
        for user in (10, 20):
            other = Chat()
            duplicate = AsyncMock()
            await jobs.run_job(other, user, "تغییر کیفیت", duplicate)
            duplicate.assert_not_awaited()
            notice, _ = other.updates.get_nowait()
            assert "لطفاً" in notice and "لغو" in notice
        assert "متعلق" in await press(20, cancel_first)
        assert "در حال لغو" in await press(20, cancel_second)
        await waiting
        assert not directory.exists() and not cancelled
        assert queue.fifo.waiting_jobs == 0 and queue.fifo.active_jobs == 1
        assert "در حال لغو" in await press(10, cancel_first)
        await running
        assert len(cancelled) == 1 and cancelled[0][1] and not cancelled[0][0].parent.exists()
        text, markup = await first.updates.get()
        assert "لغو شد" in text and markup is None
        new_job = group.create_task(jobs.run_job(first, 10, "تبدیل", work))
        new_cancel = await first.card("۱/۳ دریافت")
        assert "فعال نیست" in await press(10, cancel_first)
        assert "در حال لغو" in await press(10, new_cancel)
        await new_job


async def test_staged_card_coalesces_progress_and_drops_late_updates(monkeypatch):
    monkeypatch.setattr(jobs, "EDIT_INTERVAL", 0.04)
    chat = Chat()

    async def work(job):
        token = await chat.card("<b>۱/۳ دریافت</b>")
        for i in range(100):
            job.download_progress(i, 100)
        job.stage(2)
        assert token == await chat.card("<b>۲/۳ پردازش</b>")
        job.stage(3)
        job.download_progress(100, 100)
        assert token == await chat.card("<b>۳/۳ ارسال</b>")

    await jobs.run_job(chat, 5, "دانلود", work)
    assert chat.updates.empty()
    chat.delete.assert_awaited_once()


async def test_worker_failure_and_caller_cancellation_release_user_and_temp(tmp_path):
    queue, chat = jobs.JobQueue(1), Chat()
    folder = tmp_path / "failed"

    async def fail(job):
        job.workdir.mkdir()
        raise RuntimeError("failed")

    with pytest.raises(RuntimeError, match="failed"):
        await queue.run(chat, 101, "تبدیل", fail, workdir=folder)
    assert not folder.exists()
    entered = asyncio.Event()

    async def wait(job):
        job.workdir.mkdir()
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(queue.run(chat, 101, "تبدیل", wait, workdir=folder))
    await asyncio.wait_for(entered.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not folder.exists()
    assert await queue.run(chat, 101, "تبدیل", AsyncMock(return_value=42)) == 42


async def test_real_subprocess_timeout_and_cancel_reap_process():
    command = [sys.executable, "-c", "import os,time; print(os.getpid(), flush=True); time.sleep(30)"]
    pids = asyncio.Queue()
    async with asyncio.timeout(10):
        with pytest.raises(CommandError, match="timeout"):
            await jobs.run_cmd(command, timeout=1, on_line=pids.put_nowait)
        assert not psutil.pid_exists(int(pids.get_nowait()))
        task = asyncio.create_task(jobs.run_cmd(command, on_line=pids.put_nowait))
        pid = int(await pids.get())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not psutil.pid_exists(pid)


async def test_sqlite_cache_quality_legacy_rows_and_empty_id(cache):
    await db.cache_put("old", "legacy|audio")
    key = db.file_cache_key("source", "720")
    assert key == hashlib.sha256(b"source|720").hexdigest()
    assert await db.get_cached_file(key) is None
    await jobs.cache_sent(key, "", "document")
    assert await db.get_cached_file(key) is None
    await jobs.cache_sent(key, "VID", "video")
    await db.init_db()
    assert await db.get_cached_file(key) == ("VID", "video")
    assert await db.get_cached_file(db.file_cache_key("source", "480")) is None
    assert await db.get_cached_file("old") == ("legacy", "audio")


async def test_trailer_cache_bypasses_busy_fifo_and_separates_seasons(cache, monkeypatch):
    queue = jobs.JobQueue(1)
    monkeypatch.setattr(jobs, "get_queue", lambda: queue)
    item = movies.service.TitleItem("demo", "Demo", "نمونه", kind="سریال", seasons=(2, 3))
    await db.movie_cache_upsert(item.to_cache_dict())
    paths = []

    async def fetch(item, workdir, *, season, on_processing, episode=0):
        on_processing()
        paths.append(workdir)
        path = workdir / "trailer.mp4"
        path.write_bytes(b"video")
        return SimpleNamespace(path=path)

    monkeypatch.setattr(movies.trailers, "fetch_trailer", fetch)
    upload = AsyncMock(side_effect=[("first", "video"), ("second", "video"), ("episode", "video")])
    monkeypatch.setattr(movies, "send_path", upload)
    chat = Chat()
    call = SimpleNamespace(message=chat, from_user=SimpleNamespace(id=5), data="mv:tr:demo:1", answer=AsyncMock())
    await movies.cb_trailer(call)
    assert len(paths) == 1 and not paths[0].exists()

    async def busy(job):
        call.from_user.id = 6
        await asyncio.wait_for(movies.cb_trailer(call), 3)
        chat.answer_video.assert_awaited_once()
        assert chat.answer_video.await_args.args == ("first",)
        assert "فصل ۱" in chat.answer_video.await_args.kwargs["caption"]

    await queue.run(Chat(), 9, "پردازش", busy)
    call.data = "mv:tr:demo:2"
    await movies.cb_trailer(call)
    assert len(paths) == upload.await_count == 2 and not paths[1].exists()
    call.data = 'mv:tr:demo:2:1'
    await movies.cb_trailer(call)
    await movies.cb_trailer(call)
    assert len(paths) == upload.await_count == 3 and not paths[2].exists()
    assert chat.answer_video.await_args.args == ('episode',)
    assert 'قسمت ۱' in chat.answer_video.await_args.kwargs['caption']


async def test_cancelled_download_never_caches_or_delivers(cache, monkeypatch):
    chat = Chat()
    url = "https://youtu.be/queue-test"
    state = SimpleNamespace(get_data=AsyncMock(return_value={}), update_data=AsyncMock())
    started = asyncio.Event()
    paths = []

    async def download(url, platform, code, workdir, **kwargs):
        paths.append(workdir)
        (workdir / "clip.mp4").touch()
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(downloader.service, "download", download)
    async with asyncio.timeout(5):
        task = asyncio.create_task(downloader._process_url(chat, state, url, "youtube", "720", uid=18))
        token = await chat.card("۱/۳ شناسایی لینک")
        await started.wait()
        assert jobs.get_queue().cancel(18, token.split(":")[-1])
        await task
    chat.answer_video.assert_not_awaited()
    assert await db.count_cache() == 0 and not paths[0].exists()


async def test_cancel_joins_splitter_before_cleaning_parts(monkeypatch):
    from utils import limit_bypass, tg_files

    chat = Chat()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    folders = []
    writes = []

    async def upload(job):
        path = job.workdir / "video.mp4"
        path.write_bytes(b"data" * 2000)

        def split(src, folder, **kwargs):
            folders.append(folder)
            folder.mkdir()
            loop.call_soon_threadsafe(started.set)
            if not job.cancelled.wait(3):
                raise RuntimeError("cancel never reached worker")
            (folder / "part").touch()
            writes.append(True)
            jobs.checkpoint()

        monkeypatch.setattr(limit_bypass, "split_file_to_chunks", split)
        await jobs.send_path(chat, path)

    monkeypatch.setattr(tg_files, "UPLOAD_LIMIT", 1024)
    async with asyncio.timeout(5):
        task = asyncio.create_task(jobs.run_job(chat, 25, "ارسال", upload, stage=3))
        token = await chat.card("۳/۳ ارسال")
        await started.wait()
        assert jobs.get_queue().cancel(25, token.split(":")[-1])
        await task
    assert writes and not folders[0].parent.exists()


async def test_split_delivery_never_caches_a_part(cache, monkeypatch):
    from utils import limit_bypass, tg_files

    monkeypatch.setattr(tg_files, "UPLOAD_LIMIT", 2048)
    monkeypatch.setattr(limit_bypass, "get_chunk_bytes", lambda: 2048)
    monkeypatch.setattr(limit_bypass, "get_default_ttl", lambda: 0.01)
    chat = Chat()
    pieces = []

    async def receive(document, **kwargs):
        pieces.append(document.path.read_bytes())
        return SimpleNamespace(document=SimpleNamespace(file_id="part"), delete=AsyncMock())

    chat.answer_document = receive
    payload = bytes(range(256)) * 21

    async def upload(job):
        path = job.workdir / "video.mp4"
        path.write_bytes(payload)
        result = await jobs.send_path(chat, path, kind="video")
        await jobs.cache_sent("movie", *result)
        return path

    path = await jobs.run_job(chat, 99, "ارسال", upload)
    assert len(pieces) == 3 and b"".join(pieces) == payload
    assert not path.parent.exists() and await db.count_cache() == 0

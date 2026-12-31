"""Version identity, streamed metadata, ad-trap rejection and delivery integrity."""
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
import pytest

from modules.file_fetcher import catalog, service, handler


@pytest.mark.parametrize("text, expected", [
    ("VLC ۳.۰.۲۱ Windows x64", ("VLC", "3.0.21", "windows", "x64")),
    ("Termux 0.118.0 Android", ("Termux", "0.118.0", "android", "")),
    ("Mindustry version 146 Linux arm64", ("Mindustry", "146", "linux", "arm64")),
    ("Godot 4.3 macOS", ("Godot", "4.3", "macos", "")),
    ("Mindustry 146 Linux", ("Mindustry", "146", "linux", "")),
])
def test_query_preserves_exact_version_platform_architecture(text, expected):
    query = catalog.parse_query(text)
    assert (query.name, query.version, query.platform, query.architecture) == expected


def test_versions_and_platforms_never_silently_substitute():
    assert catalog.version_matches("v4.3-stable", "4.3")
    for other in ("4.3.1", "4.30", "4.3-beta", "4.3-rc1"):
        assert not catalog.version_matches(other, "4.3")
    assert not catalog._compatible("tool-1.2-macos.zip", catalog.parse_query("tool 1.2 Windows"))
    assert not catalog._compatible("tool-1.2-intel64.dmg", catalog.parse_query("tool 1.2 macOS arm64"))
    assert catalog._compatible("tool-1.2-universal.dmg", catalog.parse_query("tool 1.2 macOS arm64"))
    assert catalog._compatible("Godot_v4.3-stable_linux.x86_64.zip", catalog.parse_query("Godot 4.3 Linux x64"))
    assert service._filter_assets_for_os([{"name": "tool-macos.zip", "browser_download_url": "https://example.org/file"}], "windows") == []


@pytest.fixture
async def publisher():
    payload = b"PK\x03\x04" + b"software" * 100

    async def metadata(request):
        response = web.StreamResponse(headers={"Content-Type": "application/json"})
        await response.prepare(request)
        await response.write(b'{"assets":[')
        import asyncio
        await asyncio.sleep(.02)
        await response.write(b'{"name":"tool.zip"}]}')
        await response.write_eof()
        return response

    async def binary(request):
        return web.Response(body=payload, content_type="application/zip")

    async def trap(request):
        return web.Response(body=b"<html>click fake download</html>", content_type="application/octet-stream")

    app = web.Application()
    app.router.add_get("/metadata", metadata)
    app.router.add_get("/binary", binary)
    app.router.add_get("/trap", trap)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", payload
    await runner.cleanup()


async def test_metadata_reads_all_network_chunks(publisher):
    url, _ = publisher
    assert await catalog._json(url + "/metadata") == {"assets": [{"name": "tool.zip"}]}


async def test_ad_page_rejected_and_no_partial_file_remains(publisher, tmp_path, monkeypatch):
    import utils.http as http_u
    url, _ = publisher
    monkeypatch.setattr(http_u, "is_public_http_url", lambda u, **kw: str(u).startswith(url))
    with pytest.raises(ValueError, match="html_download"):
        await service.download_file(url + "/trap", tmp_path)
    assert not list(tmp_path.iterdir())


async def test_download_checks_actual_size_and_publisher_hash(publisher, tmp_path, monkeypatch):
    import utils.http as http_u
    url, payload = publisher
    monkeypatch.setattr(http_u, "is_public_http_url", lambda u, **kw: str(u).startswith(url))
    path = await service.download_file(url + "/binary", tmp_path)
    item = {"verified": True, "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    assert await service.verify_download(path, item) == item["sha256"]
    item["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="checksum_mismatch"):
        await service.verify_download(path, item)


async def test_unscanned_software_is_never_delivered(tmp_path, monkeypatch):
    path = tmp_path / "tool.exe"
    path.write_bytes(b"MZ" + b"binary" * 10)
    item = {"name": path.name, "url": "https://example.org/tool.exe", "size": path.stat().st_size, "verified": True}
    state = SimpleNamespace(get_data=AsyncMock(return_value={"plan": [item], "scan": False}), update_data=AsyncMock())
    msg = SimpleNamespace(answer=AsyncMock(), answer_document=AsyncMock())
    call = SimpleNamespace(from_user=SimpleNamespace(id=700), message=msg, answer=AsyncMock())
    monkeypatch.setattr(handler, "new_workdir", lambda uid: tmp_path / "job")
    monkeypatch.setattr(handler, "safe_delete", AsyncMock())
    monkeypatch.setattr(handler, "_clear_markup", AsyncMock())
    monkeypatch.setattr(service, "download_file", AsyncMock(return_value=path))
    monkeypatch.setattr(handler.clam, "scan_file", AsyncMock(return_value=("unavailable", "virus database missing")))
    sender = AsyncMock()
    monkeypatch.setattr(handler, "send_path", sender)
    await handler.go(call, state)
    sender.assert_not_awaited()
    assert "ارسال نشد" in msg.answer.await_args.args[0]


@pytest.mark.parametrize("failure", ["connection", "payload", "timeout", "503"])
async def test_github_metadata_retries_transient_reads_with_backoff(monkeypatch, failure):
    import asyncio
    import aiohttp
    errors = {"connection": aiohttp.ServerDisconnectedError(), "payload": aiohttp.ClientPayloadError(),
              "timeout": asyncio.TimeoutError(), "503": aiohttp.ClientResponseError(None, (), status=503)}
    request = AsyncMock(side_effect=[errors[failure], errors[failure], {"ok": True}])
    wait = AsyncMock()
    monkeypatch.setattr(service.asyncio, "sleep", wait)
    assert await service.github_retry("https://api.github.com/repos/publisher/app/releases", request) == {"ok": True}
    assert request.await_count == 3 and wait.await_count == 2
    assert wait.await_args_list[0].args[0] < wait.await_args_list[1].args[0]


@pytest.mark.parametrize("status", [401, 403, 404, 451])
async def test_github_does_not_retry_access_restrictions_or_missing_releases(monkeypatch, status):
    import aiohttp
    request = AsyncMock(side_effect=aiohttp.ClientResponseError(None, (), status=status))
    wait = AsyncMock()
    monkeypatch.setattr(service.asyncio, "sleep", wait)
    with pytest.raises(aiohttp.ClientResponseError):
        await service.github_retry("https://api.github.com/repos/publisher/app/releases", request)
    assert request.await_count == 1
    wait.assert_not_awaited()


async def test_github_retry_honours_cancellation_and_bounded_retry_after(monkeypatch):
    import asyncio
    import aiohttp
    wait = AsyncMock()
    monkeypatch.setattr(service.asyncio, "sleep", wait)
    request = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await service.github_retry("https://api.github.com/releases", request)
    request = AsyncMock(side_effect=aiohttp.ClientResponseError(None, (), status=429, headers={"Retry-After": "60"}))
    with pytest.raises(aiohttp.ClientResponseError):
        await service.github_retry("https://api.github.com/releases", request)
    wait.assert_not_awaited()


async def test_github_partial_stream_is_deleted_before_retry(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    import aiohttp
    attempts = []
    payload = b"MZ" + b"binary" * 100
    class Content:
        async def iter_chunked(self, size):
            if len(attempts) == 1:
                yield b"partial"
                raise aiohttp.ClientPayloadError("connection dropped mid-file")
            yield payload
    @asynccontextmanager
    async def fetch(*args, **kwargs):
        attempts.append(1)
        assert not list(tmp_path.glob("*.exe"))
        yield SimpleNamespace(url="https://release-assets.githubusercontent.com/app.exe", status=200,
                              headers={"Content-Length": str(len(payload)), "Content-Type": "application/octet-stream"},
                              raise_for_status=lambda: None, content=Content())
    monkeypatch.setattr(service, "fetch_public_url", fetch)
    monkeypatch.setattr(service.asyncio, "sleep", AsyncMock())
    path = await service.download_file("https://github.com/publisher/app/releases/download/v1/app.exe", tmp_path)
    assert len(attempts) == 2 and path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [path]


async def test_github_truncated_stream_without_transport_exception_retries_cleanly(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    attempts = []
    payload = b"MZ" + b"binary" * 100
    class Content:
        async def iter_chunked(self, size):
            yield payload[:20] if len(attempts) == 1 else payload
    @asynccontextmanager
    async def fetch(*args, **kwargs):
        assert not list(tmp_path.glob("*.exe"))
        attempts.append(1)
        yield SimpleNamespace(url="https://release-assets.githubusercontent.com/app.exe",
                              headers={"Content-Length": str(len(payload)), "Content-Type": "application/octet-stream"},
                              raise_for_status=lambda: None, content=Content())
    monkeypatch.setattr(service, "fetch_public_url", fetch)
    monkeypatch.setattr(service.asyncio, "sleep", AsyncMock())
    path = await service.download_file("https://github.com/publisher/app/releases/download/v1/app.exe", tmp_path)
    assert len(attempts) == 2 and path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [path]


async def test_github_backoff_accepts_http_date_and_does_not_retry_other_publishers(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    import aiohttp
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    deadline = format_datetime(now + timedelta(seconds=4), usegmt=True)
    monkeypatch.setattr(service, "datetime", SimpleNamespace(now=lambda tz: now))
    request = AsyncMock(side_effect=[aiohttp.ClientResponseError(None, (), status=429, headers={"Retry-After": deadline}), "ok"])
    wait = AsyncMock()
    monkeypatch.setattr(service.asyncio, "sleep", wait)
    assert await service.github_retry("https://api.github.com/releases", request) == "ok"
    assert wait.await_args.args[0] == 4
    wait.reset_mock()
    request = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await service.github_retry("https://publisher.example.org/app.exe", request)
    assert request.await_count == 1
    wait.assert_not_awaited()


async def test_missing_official_checksum_disclosed_for_direct_links_and_batches(monkeypatch):
    state = SimpleNamespace(update_data=AsyncMock(), get_data=AsyncMock(return_value={}))
    msg = SimpleNamespace(answer=AsyncMock())
    plan = [{"name": "app.exe", "url": "https://github.com/publisher/app/app.exe", "size": 100}]
    await handler._show_plan(msg, state, plan)
    assert "شناسهٔ رسمی تطبیق فایل" in msg.answer.await_args.args[0]
    assert "تأیید رسمی سازنده نیست" in msg.answer.await_args.args[0]
    await handler._show_plan(msg, state, plan + [{**plan[0], "name": "app2.exe"}])
    assert "شناسهٔ رسمی تطبیق فایل" in msg.answer.await_args.args[0]
    assert "تأیید رسمی سازنده نیست" in msg.answer.await_args.args[0]

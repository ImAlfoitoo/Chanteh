"""Exercise the real REST client against an isolated HTTP GitHub/Pages contract server."""
import base64
from dataclasses import replace
import hashlib
from pathlib import Path
import stat
from types import SimpleNamespace
import zipfile
from unittest.mock import AsyncMock
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from aiohttp import web
import pytest

from core.config import settings
from database import db
from modules.website_host import handler, service


@pytest.fixture
async def github(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_path", tmp_path / "hosting.db")
    monkeypatch.setattr(db, "_force_local", True)
    monkeypatch.setattr(service, "settings", replace(settings, proxy_url=""))
    await db.init_db()
    state = {"repo": False, "branch": False, "pages": False, "ready": False, "blobs": {}, "trees": {"base": {"README.md":"existing"}},
             "commits": {"initial":{"tree":{"sha":"base"}}}, "head":"initial", "calls":[], "conflict":False}
    repo = "/repos/mahdi/chanteh-sites"

    async def api(request):
        state["calls"].append((request.method, request.path_qs))
        assert request.headers.get("Authorization") == "Bearer test-credential"
        path, method = request.path, request.method
        body = await request.json() if method in ("POST", "PATCH") else {}
        if path == "/user": return web.json_response({"login":"mahdi"})
        if path == "/user/repos":
            assert body == {"name":"chanteh-sites","private":False,"auto_init":True}
            state["repo"] = True
            return web.json_response({"default_branch":"main","private":False}, status=201)
        if path == repo:
            return web.json_response({"default_branch":"main","private":False}) if state["repo"] else web.json_response({},status=404)
        if path == repo + "/pages":
            if method == "POST":
                assert body["source"] == {"branch":service.BRANCH,"path":"/"}
                state["pages"] = True
            return web.json_response({"source":{"branch":service.BRANCH,"path":"/"}}) if state["pages"] else web.json_response({}, status=404)
        if path.endswith("/pages/builds/latest"):
            return web.json_response({"status":"built"})
        if path.endswith("/pages/builds"):
            return web.json_response({"status":"queued"},status=201)
        if path.endswith("/git/ref/heads/main"):
            return web.json_response({"object":{"sha":"initial"}})
        if path.endswith("/git/ref/heads/" + service.BRANCH):
            return web.json_response({"object":{"sha":state["head"]}}) if state["branch"] else web.json_response({},status=404)
        if path.endswith("/git/refs"):
            state["branch"] = True
            return web.json_response({"object":{"sha":"initial"}},status=201)
        if path.endswith("/git/refs/heads/" + service.BRANCH):
            assert body["force"] is False
            if state["conflict"]:
                state["conflict"] = False
                return web.json_response({},status=422)
            state["head"] = body["sha"]
            return web.json_response({"object":{"sha":state["head"]}})
        if path.endswith("/git/blobs"):
            assert body["encoding"] == "base64"
            content = base64.b64decode(body["content"])
            sha = hashlib.sha256(content).hexdigest()
            state["blobs"][sha] = content
            return web.json_response({"sha":sha},status=201)
        if path.endswith("/git/trees"):
            tree = dict(state["trees"][body["base_tree"]])
            for change in body["tree"]:
                if "content" in change:
                    tree[change["path"]] = "nojekyll"
                elif change["sha"] is None:
                    tree.pop(change["path"],None)
                else: tree[change["path"]] = change["sha"]
            sha = "tree" + str(len(state["trees"]))
            state["trees"][sha] = tree
            return web.json_response({"sha":sha},status=201)
        if "/git/trees/" in path:
            sha = path.rsplit("/",1)[1]
            return web.json_response({"truncated":False,"tree":[{"path":p,"type":"blob","sha":s} for p,s in state["trees"][sha].items()]})
        if path.endswith("/git/commits"):
            sha = "commit" + str(len(state["commits"]))
            state["commits"][sha] = {"tree":{"sha":body["tree"]},"parents":body["parents"]}
            return web.json_response({"sha":sha},status=201)
        if "/git/commits/" in path:
            return web.json_response(state["commits"][path.rsplit("/",1)[1]])
        raise AssertionError((method,path,body))

    async def public(request):
        assert not request.headers.get("Authorization"), "API credential leaked to the public site"
        if not state["ready"]: return web.Response(status=404)
        path = request.match_info["path"]
        tree = state["trees"][state["commits"][state["head"]]["tree"]["sha"]]
        if path.endswith("/"): path += "index.html"
        sha = tree.get(path)
        return web.Response(body=state["blobs"].get(sha,b""), content_type="text/html") if sha else web.Response(status=404)

    app = web.Application(client_max_size=20*1024*1024)
    app.router.add_route("*", "/public/{path:.*}", public)
    app.router.add_route("*", "/{path:.*}", api)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner,"127.0.0.1",0); await site.start()
    origin = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    client = service.GitHubPages(service.HostingConfig("test-credential","mahdi","chanteh-sites"))
    client.api_origin = origin
    client.public_url = lambda sid: f"{origin}/public/sites/{sid}/"
    try:
        yield client, state
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_atomic_publish_only_returns_link_after_real_public_verification(github, tmp_path):
    client, state = github
    src = tmp_path / "site.html"; src.write_text("<!doctype html><h1>My site</h1>")
    queued = await client.publish(11, src)
    assert queued["status"] == "building" and not queued["live_url"]
    state["ready"] = True
    live = await client.status(11, queued["site_id"])
    assert live["status"] == "live" and live["live_url"].endswith(f"/sites/{queued['site_id']}/")
    tree = state["trees"][state["commits"][state["head"]]["tree"]["sha"]]
    assert tree["README.md"] == "existing" and ".nojekyll" in tree
    assert all("expires" not in key for key in live)
    assert len(await db.hosted_site_list(11)) == 1 and not await db.hosted_site_list(22)


@pytest.mark.asyncio
async def test_delete_checks_ownership_and_keeps_other_sites(github,tmp_path):
    client, state = github
    src = tmp_path / "index.html"; src.write_text("<h1>Hello</h1>")
    a, b = await client.publish(11,src), await client.publish(22,src)
    count = len(state["calls"])
    with pytest.raises(service.HostingError,match="متعلق"):
        await client.delete(22,a["site_id"])
    assert len(state["calls"]) == count
    removed = await client.delete(11,a["site_id"])
    assert removed["status"] == "deleted" and not removed["live_url"]
    tree = state["trees"][state["commits"][state["head"]]["tree"]["sha"]]
    assert not any(path.startswith(f"sites/{a['site_id']}/") for path in tree)
    assert f"sites/{b['site_id']}/index.html" in tree and "README.md" in tree


@pytest.mark.asyncio
async def test_ref_conflict_is_retried_without_force_push(github,tmp_path):
    client, state = github
    state["conflict"] = True
    src = tmp_path/"x.html"; src.write_text("<p>Site</p>")
    assert (await client.publish(11,src))["commit_sha"]
    assert len([c for c in state["calls"] if c == ("PATCH","/repos/mahdi/chanteh-sites/git/refs/heads/chanteh-pages")]) == 2


def archive(tmp_path, files):
    path = tmp_path/"site.zip"
    with zipfile.ZipFile(path,"w") as zipped:
        for name,data in files.items():
            entry = zipfile.ZipInfo("placeholder")
            entry.filename = name  # Preserve malicious backslashes even on Windows.
            zipped.writestr(entry,data)
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['offline', 'cancel', 'publish', 'expired'])
async def test_hosting_preview_consent(tmp_path, monkeypatch, action):
    message = SimpleNamespace(from_user=SimpleNamespace(id=11), document=SimpleNamespace(file_name='site.zip'),
                              answer=AsyncMock(), edit_text=AsyncMock(), bot=None)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=11, user_id=11))
    folder = tmp_path / 'preview'
    folder.mkdir()
    src = archive(folder, {'index.html': '<h1>Hello</h1>', 'a&b.css': 'body{}'})
    monkeypatch.setattr(handler, 'new_workdir', lambda uid: folder)
    monkeypatch.setattr(handler, 'save_incoming', AsyncMock(return_value=src))
    publish = AsyncMock(return_value={'site_id':'abc', 'title':'example', 'status':'building'})
    monkeypatch.setattr(handler, 'publishing_enabled', lambda: action != 'offline')
    monkeypatch.setattr(service, 'GitHubPages', lambda: SimpleNamespace(publish=publish))
    await handler.open_tool(message, state)
    privacy = message.answer.await_args.args[0]
    assert 'شناسهٔ تلگرام' in privacy and 'کد ورود' in privacy
    await handler.receive_bundle(message, state)
    card = message.answer.await_args
    assert 'a&amp;b.css' in card.args[0]
    choices = [row[0].callback_data for row in card.kwargs['reply_markup'].inline_keyboard]
    if action == 'offline':
        assert 'هنوز فعال نشده' in card.args[0] and choices == ['wh:list']
        assert not folder.exists() and not (await state.get_data()).get('hosting_file')
        publish.assert_not_awaited()
        return
    assert 'GitHub' in card.args[0] and 'سابقه' in card.args[0]
    call = SimpleNamespace(answer=AsyncMock(), message=message, from_user=message.from_user)
    for old in ('wh:publish', 'wh:cancel', 'wh:publish:old', 'wh:cancel:old'):
        call.data = old
        await handler.cb_publish(call, state)
        assert call.answer.await_args.kwargs['show_alert'] and folder.exists()
    publish.assert_not_awaited()
    if action == 'expired':
        src.unlink()
    call.data = choices[1 if action == 'cancel' else 0]
    await handler.cb_publish(call, state)
    await handler.cb_publish(call, state)
    assert publish.await_count == (1 if action == 'publish' else 0)
    assert not folder.exists() and await state.get_state() == handler.HostingSG.upload.state


def test_zip_supports_static_assets_and_single_wrapper_folder(tmp_path):
    path = archive(tmp_path,{"build/index.html":"<h1>Site</h1>","build/assets/site.js":"console.log('ok')","build/assets/a.png":b"image"})
    assert set(service.prepare_bundle(path)) == {"index.html","assets/site.js","assets/a.png"}


@pytest.mark.parametrize("name",["../index.html","/index.html","C:/index.html","assets/../../x.js",".env",".git/config","server.php","assets\\x.js"])
def test_bundle_rejects_unsafe_or_private_paths(tmp_path,name):
    with pytest.raises(service.HostingError):
        service.prepare_bundle(archive(tmp_path,{"index.html":"<h1>Site</h1>",name:"secret"}))


def test_bundle_rejects_symlink_and_missing_index(tmp_path):
    path = tmp_path/"symlink.zip"
    with zipfile.ZipFile(path,"w") as zipped:
        entry = zipfile.ZipInfo("index.html"); entry.create_system=3
        entry.external_attr = (stat.S_IFLNK|0o777)<<16
        zipped.writestr(entry,"../../private")
    with pytest.raises(service.HostingError): service.prepare_bundle(path)
    with pytest.raises(service.HostingError): service.prepare_bundle(archive(tmp_path,{"other.html":"<p>x</p>"}))


def test_configuration_never_embeds_or_reveals_credentials(monkeypatch):
    monkeypatch.setattr(service,"settings",replace(settings,github_token="",github_username="",github_pages_repo=""))
    with pytest.raises(service.NotConfigured): service.GitHubPages()
    assert "secret" not in repr(service.HostingConfig("secret","mahdi","sites"))
    assert "secret" not in repr(replace(settings,github_token="secret"))


def test_production_public_url_uses_real_github_pages_account_and_repo():
    client=service.GitHubPages(service.HostingConfig("test","Mahdi","my-sites"))
    assert client.public_url("abc") == "https://mahdi.github.io/my-sites/sites/abc/"
    client=service.GitHubPages(service.HostingConfig("test","Mahdi","mahdi.github.io"))
    assert client.public_url("abc") == "https://mahdi.github.io/sites/abc/"


@pytest.mark.asyncio
async def test_account_mismatch_and_existing_pages_never_change_repository(github):
    client,state=github
    client.request=AsyncMock(return_value={"login":"another-account"})
    with pytest.raises(service.NotConfigured): await client.setup()
    assert client.request.await_count == 1
    client.request=AsyncMock(side_effect=[{"login":"mahdi"},{"private":False,"default_branch":"main"},
                                         {"source":{"branch":"main","path":"/docs"}}])
    with pytest.raises(service.NotConfigured): await client.setup()
    assert all(call.args[0] == "GET" for call in client.request.await_args_list)


@pytest.mark.asyncio
async def test_missing_credentials_ui_does_not_fabricate_url(monkeypatch):
    monkeypatch.setattr(service,"settings",replace(settings,github_token="",github_username="",github_pages_repo=""))
    message=SimpleNamespace(answer=AsyncMock())
    assert await handler.configured(message) is False
    text=message.answer.await_args.args[0]
    assert "هنوز فعال نشده" in text and "github.io" not in text


@pytest.mark.asyncio
async def test_marker_mismatch_never_claims_live_even_with_http_200(github,tmp_path):
    client,state=github
    src=tmp_path/"index.html"; src.write_text("<h1>hello</h1>")
    site=await client.publish(11,src)
    client.public_get=AsyncMock(return_value=(200,b"wrong deployment"))
    result=await client.status(11,site["site_id"])
    assert result["status"] == "building" and not result["live_url"]

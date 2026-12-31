import os
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from core import config
from core.keyboards import BTN_BACK, BTN_PREV, MENU_TEXTS, TOOL_LABELS
from database import db
from modules.archiver import service as arch
from modules.converter import service as conv
from modules.downloader import service as dl
from modules.file_fetcher import service as ff
from utils import clam

ROOT = Path(__file__).resolve().parent.parent


def ffmpeg(*args):
    subprocess.run([config.tool("ffmpeg"), "-y", "-loglevel", "error", *args], check=True)


@pytest.fixture
async def tmpdb(tmp_path):
    db.set_path(tmp_path / "t.db")
    await db.init_db()


# ---------------- setup / config ----------------

def test_tools_detected_with_absolute_paths():
    for name in ("ffmpeg", "7z", "soffice", "tesseract", "clamscan"):
        p = config.TOOLS[name]
        assert p and os.path.isabs(p) and os.path.exists(p), name


def test_apply_environment_sets_tessdata(monkeypatch):
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    config.apply_environment()
    assert Path(os.environ["TESSDATA_PREFIX"]) == ROOT / "tessdata"
    assert (ROOT / "tessdata" / "fas.traineddata").exists()


def test_proxy_setting(monkeypatch):
    monkeypatch.setenv("PROXY_URL", "socks5://127.0.0.1:1080")
    assert config.load_settings().proxy_url == "socks5://127.0.0.1:1080"
    monkeypatch.delenv("PROXY_URL")
    assert config.load_settings().proxy_url == ""


def test_start_bat_and_env_example():
    bat = (ROOT / "Start_Chanteh.bat").read_text()
    assert r"venv\Scripts\python.exe main.py" in bat and "pause" in bat
    assert "PROXY_URL" in (ROOT / ".env.example").read_text()


def test_tool_missing(monkeypatch):
    monkeypatch.setitem(config.TOOLS, "ffmpeg", None)
    with pytest.raises(config.ToolMissing):
        config.tool("ffmpeg")


def test_main_session_proxy(monkeypatch):
    import main
    monkeypatch.setattr(main, "settings", SimpleNamespace(proxy_url="http://127.0.0.1:8080"))
    assert main.build_session().proxy == "http://127.0.0.1:8080"


def test_dispatcher_and_menu_texts():
    import main
    from core.keyboards import EXTRA_MODULE_ROUTERS
    dp = main.build_dispatcher()
    assert len(dp.sub_routers) == 1 + len(TOOL_LABELS) + len(EXTRA_MODULE_ROUTERS)
    assert BTN_BACK in MENU_TEXTS and BTN_PREV in MENU_TEXTS and set(TOOL_LABELS.values()) <= MENU_TEXTS


# ---------------- downloader ----------------

URLS = {
    "instagram": "https://www.instagram.com/reel/abc/", "tiktok": "https://vm.tiktok.com/xyz/",
    "twitter": "https://x.com/u/status/1", "facebook": "https://fb.watch/abc/",
    "threads": "https://www.threads.net/@u/post/1", "reddit": "https://www.reddit.com/r/a/comments/1/x/",
    "pinterest": "https://pin.it/abc", "linkedin": "https://www.linkedin.com/posts/x",
    "snapchat": "https://www.snapchat.com/spotlight/abc", "youtube": "https://youtu.be/dQw4w9WgXcQ",
    "soundcloud": "https://soundcloud.com/a/b", "spotify": "https://open.spotify.com/track/123",
    "applemusic": "https://music.apple.com/us/album/x/1?i=2",
}


def test_all_13_platforms_detected():
    assert len(dl.PLATFORMS) == 13 and set(URLS) == set(dl.PLATFORMS)
    for key, url in URLS.items():
        assert dl.detect_platform(url) == key, key
    assert dl.detect_platform("https://evil.com/?u=instagram.com") is None
    assert dl.detect_platform("https://notinstagram.com/x") is None


def test_quality_options_and_selectors():
    assert dl.qualities_for("spotify") == [dl.Q_MP3]
    assert dl.Q_MP3 in dl.qualities_for("youtube") and dl.Q_FIND_MUSIC in dl.qualities_for("youtube") and len(dl.qualities_for("youtube")) == 6
    assert "height<=720" in dl.format_selector("720")
    assert dl._ydl_options(Path("x"), "mp3")["postprocessors"][0]["preferredcodec"] == "mp3"
    assert dl._ydl_options(Path("x"), "720")["merge_output_format"] == "mp4"
    assert dl.extract_url("ببین https://youtu.be/abc). خوبه") == "https://youtu.be/abc"


def test_music_meta_parsing():
    assert dl.parse_music_meta("spotify", "Blinding Lights", "The Weeknd · Blinding Lights · Song · 2020") == "Blinding Lights The Weeknd"
    assert dl.parse_music_meta("applemusic", "Blinding Lights by The Weeknd on Apple Music") == "Blinding Lights The Weeknd"


async def test_spotify_resolves_to_youtube_search(monkeypatch, tmp_path):
    seen = {}

    async def fake_resolve(url, platform):
        return "Song Artist"

    def fake_blocking(target, workdir, code):
        seen["target"] = target
        f = workdir / "s.mp3"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        return [f]

    monkeypatch.setattr(dl, "resolve_music_query", fake_resolve)
    monkeypatch.setattr(dl, "_download_blocking", fake_blocking)
    files = await dl.download(URLS["spotify"], "spotify", "mp3", tmp_path / "w")
    assert seen["target"] == "ytsearch1:Song Artist audio" and files[0].name == "s.mp3"


def fake_message(text="", uid=1):
    status = SimpleNamespace(delete=AsyncMock())
    m = SimpleNamespace(
        text=text, from_user=SimpleNamespace(id=uid), sent=[],
        answer=AsyncMock(return_value=status),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID"))),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC"))),
    )
    return m


class FakeState:
    def __init__(self, data):
        self.data = dict(data)

    async def get_data(self):
        return self.data

    async def update_data(self, **kw):
        self.data.update(kw)


async def test_downloader_handler_downloads_and_caches(tmpdb, monkeypatch):
    from types import SimpleNamespace
    from modules.downloader import handler, resolver

    calls = []

    async def fake_download(url, platform, code, workdir, **kw):
        calls.append(url)
        workdir.mkdir(parents=True, exist_ok=True)
        f = workdir / "clip.mp4"
        f.write_bytes(b"0" * 100)
        return [f]

    monkeypatch.setattr(handler.service, "download", fake_download)
    monkeypatch.setattr(resolver, "analyze", lambda u: _coro(resolver.LinkInfo(u, "youtube", "video", title="Demo")))
    st = FakeState({})
    m = fake_message(URLS["youtube"])
    await handler.handle_link(m, st)
    kb = m.answer.await_args.kwargs["reply_markup"]
    vid_cb = kb.inline_keyboard[0][0].callback_data
    assert vid_cb.startswith("dl:a:")
    tok = vid_cb.split(":")[2]

    call_go = SimpleNamespace(data=f"dl:g:{tok}:720", from_user=SimpleNamespace(id=1), message=m, answer=lambda *a, **k: _coro(None))
    await handler.cb_go(call_go, st)
    assert calls and m.answer_video.await_count == 1
    assert await db.cache_get(dl.cache_key("youtube", "720", URLS["youtube"])) == "VID|video"

    # Second download of the same URL+quality is served directly from file_id cache!
    m2 = fake_message(URLS["youtube"])
    call_go2 = SimpleNamespace(data=f"dl:g:{tok}:720", from_user=SimpleNamespace(id=1), message=m2, answer=lambda *a, **k: _coro(None))
    await handler.cb_go(call_go2, st)
    assert len(calls) == 1 and m2.answer_video.await_count == 1


async def _coro(val):
    return val


async def test_downloader_rejects_wrong_platform(tmpdb):
    from modules.downloader import handler

    # Non-URL plain text in auto-detect Downloader gives a polite URL prompt
    m = fake_message("متن بدون لینک")
    await handler.handle_link(m, FakeState({}))
    assert "لینک" in m.answer.await_args.args[0]


# ---------------- file_fetcher ----------------

def test_urls_and_cloud_normalization():
    assert ff.extract_urls("a https://x.com/a.zip b https://x.com/b.zip https://x.com/a.zip") == ["https://x.com/a.zip", "https://x.com/b.zip"]
    assert "drive.usercontent.google.com/download?id=ABC123" in ff.normalize_url("https://drive.google.com/file/d/ABC123/view?usp=sharing")
    assert ff.normalize_url("https://www.dropbox.com/s/x/f.zip?dl=0").endswith("dl=1")
    assert ff.normalize_url("https://github.com/o/r/blob/main/a.txt") == "https://raw.githubusercontent.com/o/r/main/a.txt"


def test_part_order_and_filenames():
    names = ["a.part10.rar", "a.part2.rar", "a.part1.rar"]
    assert [names[i] for i in ff.order_parts(names)] == ["a.part1.rar", "a.part2.rar", "a.part10.rar"]
    assert ff.order_parts(["z.exe", "a.exe"]) == [0, 1]  # unrelated files keep user order
    assert ff.filename_from_headers({"Content-Disposition": 'attachment; filename="My File (1).zip"'}, "http://x/y") == "My File (1).zip"
    assert ff.filename_from_headers({"Content-Disposition": "attachment; filename*=UTF-8''%D9%81%D8%A7%DB%8C%D9%84.zip"}, "http://x/y") == "فایل.zip"
    assert ff.filename_from_headers({}, "http://x/dir/Setup%20v2.exe?x=1") == "Setup v2.exe"


def test_os_grid_is_2x2():
    from modules.file_fetcher import handler
    rows = handler.hub_inline_kb("windows", False).inline_keyboard
    assert len(rows[0]) == 2 and len(rows[1]) == 2
    assert "Windows" in rows[0][0].text and "Android" in rows[0][1].text
    assert "iOS" in rows[1][0].text and "Linux" in rows[1][1].text
    assert handler.SCAN_OFF != handler.SCAN_ON


def test_find_os_links():
    html = '<a href="/d/App.apk">a</a><a href="setup.exe">w</a><a href="x.deb">l</a><a href="/p.html">no</a>'
    assert ff.find_os_links(html, "https://s.com/dl/", "android") == ["https://s.com/d/App.apk"]
    assert ff.find_os_links(html, "https://s.com/dl/", "windows") == ["https://s.com/dl/setup.exe"]
    assert ff.find_os_links(html, "https://s.com/dl/", "ios") == []


@pytest.fixture
async def server(aiohttp_unused=None):
    async def file_h(request):
        return web.Response(body=b"DATA" * 10, headers={"Content-Disposition": 'attachment; filename="Exact Name v1.2 (x64).exe"',
                                                         "Content-Type": "application/octet-stream"})

    async def part(request):
        n = request.match_info["n"]
        return web.Response(body=n.encode(), content_type="application/octet-stream")

    async def page(request):
        return web.Response(text='<a href="/f">dl</a><a href="/files/Tool.part2.rar">2</a><a href="/files/Tool.part1.rar">1</a>',
                            content_type="text/html")

    app = web.Application()
    app.router.add_get("/f", file_h)
    app.router.add_get("/files/{n}", part)
    app.router.add_get("/page", page)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    await runner.cleanup()


async def test_download_preserves_exact_filename(server, tmp_path, monkeypatch):
    import utils.http as http_u
    monkeypatch.setattr(http_u, "is_public_http_url", lambda u, **kw: str(u).startswith(server))
    p = await ff.download_file(server + "/f", tmp_path)
    assert p.name == "Exact Name v1.2 (x64).exe" and p.read_bytes() == b"DATA" * 10
    with pytest.raises(ValueError):
        await ff.download_file(server + "/f", tmp_path, max_bytes=5)


async def test_plan_file_and_page(server, monkeypatch):
    import utils.http as http_u
    allow_local = lambda u, **kw: str(u).startswith(server)
    monkeypatch.setattr(http_u, "is_public_http_url", allow_local)
    monkeypatch.setattr(ff, "is_public_http_url", allow_local)
    plan = await ff.plan_from_url(server + "/f", "windows")
    assert plan[0]["name"] == "Exact Name v1.2 (x64).exe"
    plan = await ff.plan_from_url(server + "/page", "windows")
    assert plan == []  # no .exe on page
    info = await ff.probe(server + "/page")
    assert not info["is_file"]
    order = ff.order_parts(["Tool.part2.rar", "Tool.part1.rar"])
    assert order == [1, 0]


async def test_clam_graceful_without_db(tmp_path, monkeypatch):
    monkeypatch.setattr(clam, "_update_attempted", True)
    f = tmp_path / "a.txt"
    f.write_text("hi")
    status, detail = await clam.scan_file(f, db_dir=tmp_path / "nodb")
    assert status == "unavailable" and "database" in detail


async def test_clam_clean_and_infected_with_fake_scanner(tmp_path, monkeypatch):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "main.cvd").write_bytes(b"x")
    outs = iter([(1, "a.txt: Eicar-Test-Signature FOUND\n", ""), (0, "", "")])

    async def fake_run(args, **kw):
        return next(outs)

    monkeypatch.setattr(clam, "run_cmd", fake_run)
    f = tmp_path / "a.txt"
    f.write_text("x")
    assert await clam.scan_file(f, db_dir=tmp_path / "db") == ("infected", "Eicar-Test-Signature FOUND")
    assert (await clam.scan_file(f, db_dir=tmp_path / "db"))[0] == "clean"


# ---------------- converter ----------------

def make_text_image(path: Path, text="HELLO WORLD"):
    from PIL import Image, ImageDraw, ImageFont

    im = Image.new("RGB", (900, 200), "white")
    ImageDraw.Draw(im).text((20, 60), text, fill="black", font=ImageFont.load_default(size=70))
    im.save(path)


def make_docx(path: Path, text="Chanteh test document"):
    from docx import Document

    d = Document()
    d.add_paragraph(text)
    d.save(path)


def test_converter_kinds_and_targets():
    assert conv.kind_of("a.DOCX") == "word" and conv.kind_of("a.mkv") == "video" and conv.kind_of("a.xyz") is None
    assert len(conv.TARGETS) >= 30
    for key in ("pdf", "docx", "mp3", "mp4", "gif", "png", "jpg", "ogg", "webp", "sticker", "wav", "m4a", "txt", "xlsx", "pptx", "csv", "html", "md", "svg", "ico", "flac"):
        assert key in conv.TARGETS
    assert conv.ocr_lang() == "fas+eng"


async def test_image_conversions(tmp_path):
    img = tmp_path / "p.png"
    make_text_image(img)
    pdf = (await conv.convert("pdf", img, tmp_path / "o"))[0]
    assert pdf.read_bytes().startswith(b"%PDF")
    jpg = (await conv.convert("image", img, tmp_path / "o"))[0]
    assert jpg.suffix == ".jpg"
    pages = await conv.convert("image", pdf, tmp_path / "o2")
    assert pages[0].suffix == ".png" and pages[0].stat().st_size > 0


async def test_ocr_image_to_word(tmp_path):
    from docx import Document

    img = tmp_path / "t.png"
    make_text_image(img)
    out = (await conv.convert("word", img, tmp_path / "o"))[0]
    text = " ".join(p.text for p in Document(out).paragraphs).upper()
    assert "HELLO" in text


async def test_office_roundtrip_via_libreoffice_and_pdf2docx(tmp_path):
    from docx import Document

    src = tmp_path / "doc.docx"
    make_docx(src)
    pdf = (await conv.convert("pdf", src, tmp_path / "o"))[0]
    assert pdf.read_bytes().startswith(b"%PDF")
    back = (await conv.convert("word", pdf, tmp_path / "o2"))[0]
    assert "Chanteh" in " ".join(p.text for p in Document(back).paragraphs)
    txt = tmp_path / "n.txt"
    txt.write_text("plain text", encoding="utf-8")
    assert (await conv.convert("word", txt, tmp_path / "o3"))[0].suffix == ".docx"


async def test_media_conversions(tmp_path):
    vid = tmp_path / "v.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
           "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid))
    mp3 = (await conv.convert("mp3", vid, tmp_path / "o"))[0]
    assert mp3.suffix == ".mp3" and mp3.stat().st_size > 0
    gif = (await conv.convert("gif", vid, tmp_path / "o"))[0]
    assert gif.read_bytes()[:3] == b"GIF"
    mp4 = (await conv.convert("video", vid, tmp_path / "o"))[0]
    assert mp4.suffix == ".mp4"
    frame = (await conv.convert("image", vid, tmp_path / "o"))[0]
    assert frame.suffix == ".png"


async def test_converter_unsupported(tmp_path):
    img = tmp_path / "a.png"
    make_text_image(img)
    with pytest.raises(conv.Unsupported):
        await conv.convert("mp3", img, tmp_path / "o")
    gif, = await conv.convert("gif", img, tmp_path / "o")
    assert gif.read_bytes().startswith((b"GIF87a", b"GIF89a"))
    weird = tmp_path / "a.xyz"
    weird.write_text("x")
    with pytest.raises(conv.Unsupported):
        await conv.convert("pdf", weird, tmp_path / "o")


# ---------------- archiver ----------------

def sample_files(d: Path):
    d.mkdir(parents=True, exist_ok=True)
    (d / "a.txt").write_text("alpha")
    (d / "فایل b.txt").write_text("beta")
    return [d / "a.txt", d / "فایل b.txt"]


async def test_create_zip_and_7z_then_extract(tmp_path):
    files = sample_files(tmp_path / "src")
    z = await arch.make_archive(files, tmp_path / "out" / "x", "zip")
    assert zipfile.ZipFile(z).namelist() == ["a.txt", "فایل b.txt"]
    s = await arch.make_archive(files, tmp_path / "out" / "y", "7z")
    assert s.suffix == ".7z"
    for a in (z, s):
        got = await arch.extract(a, tmp_path / f"ex_{a.suffix[1:]}")
        assert sorted(p.name for p in got) == ["a.txt", "فایل b.txt"]
        assert (tmp_path / f"ex_{a.suffix[1:]}" / "a.txt").read_text() == "alpha"


async def test_merge_and_convert(tmp_path):
    f1 = sample_files(tmp_path / "s1")
    z1 = await arch.make_archive(f1[:1], tmp_path / "o" / "one", "zip")
    z2 = await arch.make_archive(f1[1:], tmp_path / "o" / "two", "zip")
    merged = await arch.merge_or_convert([z1, z2], tmp_path / "w", "7z", "merged")
    names = sorted(p.name for p in await arch.extract(merged, tmp_path / "chk"))
    assert names == ["a.txt", "فایل b.txt"]
    conv7z = await arch.merge_or_convert([z1], tmp_path / "w2", "7z", "one")
    assert conv7z.suffix == ".7z" and [p.name for p in await arch.extract(conv7z, tmp_path / "chk2")] == ["a.txt"]


async def test_compress_pdf_image_audio(tmp_path):
    img = tmp_path / "big.png"
    make_text_image(img)
    out = await arch.compress(img, tmp_path / "o")
    assert out.suffix in (".jpg", ".png") and 0 < out.stat().st_size <= img.stat().st_size
    pdf = (await conv.convert("pdf", img, tmp_path / "pp"))[0]
    cpdf = await arch.compress(pdf, tmp_path / "o")
    assert cpdf.read_bytes().startswith(b"%PDF")
    wav = tmp_path / "s.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(wav))
    assert (await arch.compress(wav, tmp_path / "o")).suffix == ".mp3"
    # Smart Compression supports ANY general/raw file (e.g. .bin -> compact .zip)
    raw_bin = tmp_path / "x.bin"
    raw_bin.write_bytes(b"CHANTEH" * 300)
    bin_out = await arch.compress(raw_bin, tmp_path / "o")
    assert bin_out.suffix in (".zip", ".7z") and bin_out.stat().st_size < raw_bin.stat().st_size


def test_archiver_ui_actions():
    from modules.archiver import handler
    assert set(handler.ACTIONS.values()) == {"zip", "7z", "extract", "merge", "convert", "compress", "web_opt"}
    assert arch.is_archive("a.RAR") and not arch.is_archive("a.txt")

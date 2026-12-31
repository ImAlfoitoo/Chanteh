import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import config
from database import db
from modules.downloader import service as dl_service
from modules.music_finder import handler as mf_h, service as mf_s
from modules.qrcode_tool import handler as qr_h, service as qr_s
from modules.translator import handler as tr_h, service as tr_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from utils import tg_files

ROOT = Path(__file__).resolve().parent.parent


def ffmpeg(*args):
    subprocess.run([config.tool("ffmpeg"), "-y", "-loglevel", "error", *args], check=True)


@pytest.fixture
async def tmpdb(tmp_path):
    db.set_path(tmp_path / "t2.db")
    await db.init_db()


class FakeState:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.state = None

    async def clear(self):
        self.data.clear()
        self.state = None

    async def set_state(self, s):
        self.state = s

    async def get_data(self):
        return self.data

    async def update_data(self, **kw):
        self.data.update(kw)


def fake_msg(text="", uid=1, doc_name=None):
    status = SimpleNamespace(delete=AsyncMock())
    doc = SimpleNamespace(file_name=doc_name, file_size=100, file_unique_id="D1") if doc_name else None
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=uid, username="u", full_name="U"),
        bot=SimpleNamespace(download=AsyncMock()),
        document=doc,
        photo=None, video=None, audio=None, voice=None, animation=None, video_note=None,
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO")])),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD"))),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC"))),
    )


# ---------------- skills & signature ----------------

def test_github_skills_installed_and_temp_cleaned():
    assert not (ROOT / "temp_skills_repo").exists()
    skills_dir = ROOT / ".agent" / "skills"
    for expected in (
        "async-python-patterns", "python-testing-patterns", "telegram-bot-builder",
        "systematic-debugging", "docx", "video-downloader",
        "brainstorming", "marketing-mindset", "startup-analyst", "decision-navigator", "growth-loops",
    ):
        assert (skills_dir / expected / "SKILL.md").exists(), expected


def test_signature_helper_and_send_path(tmp_path):
    assert tg_files.with_signature("") == config.BOT_SIGNATURE
    signed = tg_files.with_signature("نتیجه")
    assert signed.endswith(config.BOT_SIGNATURE)
    assert tg_files.with_signature(signed) == signed  # no duplicate
    truncated = tg_files.with_signature("آ" * 1100, max_len=1024)
    assert len(truncated) <= 1024 and truncated.endswith(config.BOT_SIGNATURE)


async def test_send_path_and_cached_include_signature(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hi")
    m = fake_msg()
    await tg_files.send_path(m, f)
    assert config.BOT_SIGNATURE in m.answer_document.await_args.kwargs["caption"]
    await tg_files.send_cached(m, "FID", "audio", caption="آهنگ")
    assert config.BOT_SIGNATURE in m.answer_audio.await_args.kwargs["caption"]
    await tg_files.send_path(m, f, sign=False)
    assert m.answer_document.await_args.kwargs["caption"] is None


# ---------------- music_finder ----------------

def test_parse_track():
    raw = {
        "track": {
            "title": "Shabgard",
            "subtitle": "Mohsen Chavoshi",
            "url": "https://www.shazam.com/track/1",
            "images": {"coverarthq": "https://img/hq.jpg"},
            "sections": [{"metadata": [{"title": "Album", "text": "Amir"}, {"title": "Released", "text": "2016"}]}],
        }
    }
    info = mf_s.parse_track(raw)
    assert info == {
        "title": "Shabgard", "artist": "Mohsen Chavoshi", "album": "Amir",
        "year": "2016", "cover_url": "https://img/hq.jpg", "shazam_url": "https://www.shazam.com/track/1",
    }
    assert mf_s.parse_track({"matches": []}) is None


async def test_music_extract_sample_and_recognize(tmp_path, monkeypatch):
    src = tmp_path / "clip.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=5",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-shortest", str(src))
    wav = await mf_s.extract_sample(src, tmp_path / "out", seconds=15)
    with wave.open(str(wav), "rb") as w:
        assert w.getnchannels() == 1 and w.getframerate() == 44100

    class FakeShazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def recognize(self, path, proxy=None):
            assert Path(path).exists()
            return {"track": {"title": "Track1", "subtitle": "Artist1", "sections": []}}

    import shazamio
    monkeypatch.setattr(shazamio, "Shazam", FakeShazam)
    res = await mf_s.recognize(src, tmp_path / "rec")
    assert res["title"] == "Track1" and res["artist"] == "Artist1"


async def test_music_finder_handler_and_mp3_download(tmpdb, tmp_path, monkeypatch):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"IMG")

    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "v.ogg"
        p.write_bytes(b"O")
        return p

    dl_calls = []

    async def fake_dl_query(query, workdir, code="mp3"):
        dl_calls.append(query)
        workdir.mkdir(parents=True, exist_ok=True)
        mp3 = workdir / "song.mp3"
        mp3.write_bytes(b"MP3")
        return [mp3]

    monkeypatch.setattr(dl_service, "download_query", fake_dl_query)
    monkeypatch.setattr(mf_h, "save_incoming", fake_save)
    monkeypatch.setattr(mf_s, "recognize", AsyncMock(return_value={
        "title": "Dream", "artist": "Singer", "album": "Alb", "year": "2024", "cover_url": "http://x/c.jpg", "shazam_url": ""
    }))
    monkeypatch.setattr(mf_s, "fetch_cover", AsyncMock(return_value=cover))

    st = FakeState()
    m = fake_msg()
    m.voice = SimpleNamespace(file_unique_id="V1", file_size=50)
    await mf_h.handle_media(m, st)
    assert st.data["last_query"] == "Singer - Dream"
    cap = m.answer_photo.await_args.kwargs["caption"]
    assert "Dream" in cap and config.BOT_SIGNATURE in cap
    assert m.answer_photo.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "mf:dl"
    assert dl_calls == ["Singer - Dream"] and m.answer_audio.await_count == 1
    assert config.BOT_SIGNATURE in m.answer_audio.await_args.kwargs["caption"]

    # callback hits cache without re-downloading
    call_msg = fake_msg()
    call = SimpleNamespace(data="mf:dl", from_user=SimpleNamespace(id=1), message=call_msg, answer=AsyncMock())
    await mf_h.download_full_mp3(call, st)
    assert len(dl_calls) == 1 and call_msg.answer_audio.await_count == 1


# ---------------- qrcode_tool ----------------

def test_qr_generate_and_decode_including_unicode_path(tmp_path):
    payloads = [
        "https://t.me/ChantehTools_bot",
        "WIFI:T:WPA;S:ChantehNet;P:Secret123;;",
        "سلام چنته!",
    ]
    sub = tmp_path / "پوشه"
    for i, text in enumerate(payloads):
        png = qr_s.generate_qr(text, sub, filename=f"q{i}.png")
        assert png.exists() and png.stat().st_size > 200
        decoded = qr_s.decode_qr(png)
        assert text in decoded

    from PIL import Image
    blank = tmp_path / "blank.png"
    Image.new("RGB", (200, 200), "white").save(blank)
    assert qr_s.decode_qr(blank) == []


async def test_qr_handler_make_and_read(tmp_path, monkeypatch):
    st = FakeState()
    m = fake_msg(qr_h.MODE_MAKE)
    await qr_h.pick_make(m, st)
    m2 = fake_msg("https://example.com")
    await qr_h.make_qr(m2, st)
    assert m2.answer_photo.await_count == 1
    assert config.BOT_SIGNATURE in m2.answer_photo.await_args.kwargs["caption"]

    png = qr_s.generate_qr("HELLO-QR", tmp_path)

    async def fake_save(bot, msg, dest):
        return png

    monkeypatch.setattr(qr_h, "save_incoming", fake_save)
    m3 = fake_msg()
    m3.photo = [SimpleNamespace(file_unique_id="P1", file_size=100)]
    await qr_h.read_qr(m3, st)
    reply_txt = m3.answer.await_args.args[0]
    assert "HELLO-QR" in reply_txt and config.BOT_SIGNATURE in reply_txt


# ---------------- voice_to_text ----------------

async def test_voice_prepare_audio_and_transcribe(tmp_path, monkeypatch):
    src = tmp_path / "v.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(src))
    wav = await vt_s.prepare_audio(src, tmp_path / "w")
    with wave.open(str(wav), "rb") as w:
        assert w.getnchannels() == 1 and w.getframerate() == 16000

    class FakeModel:
        def transcribe(self, path, language=None, vad_filter=True):
            if vad_filter:
                return [], SimpleNamespace(language="fa")  # triggers VAD-off fallback
            return [SimpleNamespace(text=" سلام "), SimpleNamespace(text="دنیا ")], SimpleNamespace(language=language or "fa")

    monkeypatch.setattr(vt_s, "get_model", lambda: FakeModel())
    text, lang = await vt_s.transcribe(src, tmp_path / "w2", language="fa")
    assert text == "سلام دنیا" and lang == "fa"


def test_whisper_model_init_uses_project_dir_and_int8(monkeypatch):
    seen = {}

    class FakeWhisper:
        def __init__(self, name, **kw):
            seen["name"] = name
            seen["kw"] = kw

    import faster_whisper
    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeWhisper)
    monkeypatch.setattr(vt_s, "_model", None)
    vt_s.get_model()
    assert seen["kw"]["device"] == "cpu" and seen["kw"]["compute_type"] == "int8"
    assert (
        str(config.WHISPER_DIR) in str(seen["name"])
        or Path(seen["kw"].get("download_root", "")) == config.WHISPER_DIR
    )


async def test_voice_handler_short_and_long_txt(tmp_path, monkeypatch):
    async def fake_save(bot, msg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "voice_note.ogg"
        p.write_bytes(b"x")
        return p

    monkeypatch.setattr(vt_h, "save_incoming", fake_save)
    st = FakeState({"language": "fa"})

    # short text -> in chat with signature
    monkeypatch.setattr(vt_s, "transcribe", AsyncMock(return_value=("متن آزمایشی", "fa")))
    m1 = fake_msg()
    m1.voice = SimpleNamespace(file_unique_id="V1", file_size=50)
    await vt_h.handle_media(m1, st)
    assert "متن آزمایشی" in m1.answer.await_args.args[0]
    assert config.BOT_SIGNATURE in m1.answer.await_args.args[0]

    # >4000 chars -> sent as .txt file with signature
    monkeypatch.setattr(vt_s, "transcribe", AsyncMock(return_value=("A" * 4200, "en")))
    m2 = fake_msg()
    m2.voice = SimpleNamespace(file_unique_id="V2", file_size=50)
    await vt_h.handle_media(m2, st)
    assert m2.answer_document.await_count == 1
    assert config.BOT_SIGNATURE in m2.answer_document.await_args.kwargs["caption"]


# ---------------- translator ----------------

def test_translator_languages_and_chunking():
    assert set(tr_s.LANGUAGES) == {"fa", "en", "ar", "tr", "de", "fr", "ru", "es"}
    rows = tr_h.target_inline_kb().inline_keyboard
    assert len(rows) == 5 and len(rows[0]) == 1 and all(len(r) == 2 for r in rows[1:])
    chunks = tr_s.chunk_text(("word " * 2000).strip(), limit=4500)
    assert len(chunks) >= 2 and all(len(c) <= 4500 for c in chunks)


async def test_translator_proxy_and_fallback(monkeypatch):
    import deep_translator

    calls = []

    class FakeGoogle:
        def __init__(self, source="auto", target="en", proxies=None):
            calls.append(("google", source, target, proxies))
            self.proxies = proxies

        def translate(self, text):
            if self.proxies:
                raise RuntimeError("proxy down")
            return f"G:{text}"

    class FakeMyMemory:
        def __init__(self, source="en-GB", target="fa-IR", proxies=None):
            calls.append(("mm", source, target, proxies))

        def translate(self, text):
            return f"MM:{text}"

    monkeypatch.setattr(tr_s, "settings", SimpleNamespace(proxy_url="socks5://127.0.0.1:1080"))
    monkeypatch.setattr(deep_translator, "GoogleTranslator", FakeGoogle)
    monkeypatch.setattr(deep_translator, "MyMemoryTranslator", FakeMyMemory)

    res = await tr_s.translate_text("hello", "fa")
    assert res == "G:hello"
    assert calls[0][3] == {"http": "socks5://127.0.0.1:1080", "https": "socks5://127.0.0.1:1080"}
    assert calls[1][3] is None  # direct fallback succeeded

    # if Google + GTX + Lingva all fail, fall back cleanly to MyMemory
    class BrokenGoogle(FakeGoogle):
        def translate(self, text):
            raise RuntimeError("blocked")

    monkeypatch.setattr(deep_translator, "GoogleTranslator", BrokenGoogle)
    monkeypatch.setattr(tr_s, "_gtx_translate_blocking", lambda *a, **k: None)
    monkeypatch.setattr(tr_s, "_lingva_translate_blocking", lambda *a, **k: None)
    monkeypatch.setattr(tr_s, "_ct2_translate_blocking", lambda *a, **k: None)
    assert await tr_s.translate_text("hello", "fa") == "MM:hello"


async def test_translator_txt_and_docx_files(tmp_path, monkeypatch):
    from docx import Document

    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", lambda chunk, tgt: f"[{tgt}]{chunk}")

    txt = tmp_path / "note.txt"
    txt.write_text("Hello world", encoding="utf-8")
    out_txt = await tr_s.translate_file(txt, tmp_path / "out", "fa")
    assert out_txt.name == "note_fa.txt" and out_txt.read_text(encoding="utf-8") == "[fa]Hello world"

    docx_in = tmp_path / "doc.docx"
    d = Document()
    d.add_paragraph("First line")
    tbl = d.add_table(rows=1, cols=1)
    tbl.cell(0, 0).text = "Cell text"
    d.save(docx_in)

    out_docx = await tr_s.translate_file(docx_in, tmp_path / "out", "fa")
    d2 = Document(out_docx)
    assert d2.paragraphs[0].text == "[fa]First line"
    assert d2.tables[0].cell(0, 0).text == "[fa]Cell text"
    assert d2.paragraphs[0].alignment == 2  # RTL right-aligned for fa

    with pytest.raises(ValueError):
        await tr_s.translate_file(tmp_path / "x.exe", tmp_path / "out", "en")


async def test_translator_handler_text_and_doc(tmp_path, monkeypatch):
    monkeypatch.setattr(tr_s, "translate_text", AsyncMock(return_value="سلام"))
    st = FakeState({"target": "fa"})
    m = fake_msg("hello")
    await tr_h.translate_user_text(m, st)
    reply = m.answer.await_args_list[-1].args[0]
    assert "سلام" in reply and config.BOT_SIGNATURE in reply

    bad = fake_msg(doc_name="a.exe")
    await tr_h.translate_user_doc(bad, st)
    assert ".txt" in bad.answer.await_args.args[0] and ".pdf" in bad.answer.await_args.args[0]

    in_txt = tmp_path / "a.txt"
    in_txt.write_text("hi", encoding="utf-8")

    async def fake_save(bot, msg, dest):
        return in_txt

    monkeypatch.setattr(tr_h, "save_incoming", fake_save)
    monkeypatch.setattr(tr_s, "_translate_chunk_blocking", lambda c, t: "سلام")
    good = fake_msg(doc_name="a.txt")
    await tr_h.translate_user_doc(good, st)
    assert good.answer_document.await_count == 1
    assert config.BOT_SIGNATURE in good.answer_document.await_args.kwargs["caption"]

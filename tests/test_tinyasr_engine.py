"""Tests for native TinyASR (C ABI v10 ctypes) adapter, registry reporting, and voice_to_text integration."""
from __future__ import annotations

import ctypes
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from core import config
from engines import registry, stt_tinyasr
from modules.voice_to_text import service as vtt_s


def _reset_tinyasr_state(monkeypatch, *, unload_real: bool = False) -> None:
    if unload_real:
        stt_tinyasr.unload_model()
    monkeypatch.setattr(stt_tinyasr, "_lib", None)
    monkeypatch.setattr(stt_tinyasr, "_lib_path_loaded", None)
    monkeypatch.setattr(stt_tinyasr, "_asr_model", None)
    monkeypatch.setattr(stt_tinyasr, "_lid_model", None)
    monkeypatch.setattr(stt_tinyasr, "_loaded_model_file", None)
    monkeypatch.setattr(stt_tinyasr, "_loaded_langs", ())
    monkeypatch.setattr(stt_tinyasr, "_loaded_para", False)


class _FakeTinyASRLib:
    """In-memory mock of TinyASR v10 + TinyLID C ABI reusing one output buffer to test immediate copying."""

    def __init__(self, *, lid_lang: str = "fa", lid_prob: float = 0.91, lid_rc: int = 1, chunks=None, langs=("en", "fa")):
        self.lid_lang = lid_lang
        self.lid_prob = lid_prob
        self.lid_rc = lid_rc
        self.langs = tuple(langs)
        self.chunks = list(chunks or [])
        self.calls: list[tuple] = []
        self.threads_set: list[int] = []
        self.file_langs: list[bytes] = []
        self.push_sizes: list[int] = []
        self.lid_candidates: list[object] = []
        self.freed_files = 0
        self.freed_asr = 0
        self.freed_lid = 0
        self._buf = ctypes.create_string_buffer(4096)
        self._push_count = 0
        self._finished = False
        self._next_idx = 0

    def tinyasr_version(self) -> int:
        return 10

    def tinyasr_load_file(self, asr_path, vad_path, err, err_len):
        self.calls.append(("load_file", asr_path, vad_path))
        return 1001

    def tinyasr_set_para_file(self, model, para_path, err, err_len):
        self.calls.append(("set_para", para_path))
        return 1

    def tinyasr_set_threads(self, model, threads):
        self.threads_set.append(int(threads))

    def tinyasr_lang_count(self, model):
        return len(self.langs)

    def tinyasr_lang(self, model, idx):
        raw = self.langs[idx].encode("utf-8")
        ctypes.memmove(self._buf, raw + b"\x00", len(raw) + 1)
        return ctypes.addressof(self._buf)

    def tinyasr_free(self, model):
        self.freed_asr += 1

    def tinyasr_file_new(self, model, lang, beam, err, err_len):
        self.file_langs.append(lang)
        self.calls.append(("file_new", lang, int(beam)))
        self._push_count = 0
        self._finished = False
        self._next_idx = 0
        return 2002

    def tinyasr_file_push(self, f, pcm_ptr, n):
        self.push_sizes.append(int(n))
        self._push_count += 1

    def tinyasr_file_finish(self, f):
        self._finished = True
        self.calls.append(("file_finish",))

    def tinyasr_file_next(self, f):
        if self._next_idx >= len(self.chunks):
            return None
        if not self._finished and self._next_idx >= self._push_count:
            return None
        payload = json.dumps(self.chunks[self._next_idx], ensure_ascii=False).encode("utf-8") + b"\x00"
        self._next_idx += 1
        # Overwrite the same C buffer on every call to catch callers holding dangling pointers.
        ctypes.memmove(self._buf, payload, len(payload))
        return ctypes.addressof(self._buf)

    def tinyasr_file_free(self, f):
        self.freed_files += 1

    def tinylid_load(self, data, length):
        self.calls.append(("lid_load", length))
        return 3003

    def tinylid_set_vad(self, lid, vad, length):
        self.calls.append(("lid_set_vad", length))
        return 0

    def tinylid_set_threads(self, lid, threads):
        self.calls.append(("lid_set_threads", int(threads)))

    def tinylid_detect(self, lid, audio_ptr, n, candidates, lang_out, lang_len, p_out):
        self.lid_candidates.append(candidates)
        if self.lid_rc != 1:
            return self.lid_rc
        encoded = self.lid_lang.encode("utf-8")
        ctypes.memmove(lang_out, encoded + b"\x00", min(len(encoded) + 1, lang_len))
        p_out._obj.value = self.lid_prob
        return 1

    def tinylid_free(self, lid):
        self.freed_lid += 1


def test_missing_library_and_models_graceful_fallback(monkeypatch, tmp_path):
    _reset_tinyasr_state(monkeypatch, unload_real=False)
    monkeypatch.setenv("TINYASR_LIB_PATH", str(tmp_path / "missing.dll"))
    monkeypatch.setattr(stt_tinyasr, "TINYASR_DIR", tmp_path / "empty_models")
    monkeypatch.setattr(stt_tinyasr, "TOOLS_DIR", tmp_path / "empty_tools")

    assert stt_tinyasr.is_available() is False
    status = stt_tinyasr.get_status()
    assert status["ready"] is False
    assert status["lib_exists"] is False
    assert status["model_file"] is None
    assert status["vad_ready"] is False
    assert stt_tinyasr.transcribe_audio(np.zeros(1600, dtype=np.float32), language="fa") is None

    inv = registry.engine_inventory()
    assert inv["stt"]["tinyasr_onnx_ready"] is False
    assert inv["tinyasr"]["ready"] is False


def test_group_words_to_segments_handles_join_tinypar_and_pauses():
    words = [
        {"text": "Hello", "start": 0.0, "end": 0.4},
        {"text": "world", "start": 0.45, "end": 0.9},
        {"text": "!", "start": 0.9, "end": 0.95, "join": True},
        {"text": "Second", "start": 2.5, "end": 2.9},  # pause >= 1.2s
        {"text": "line", "start": 2.95, "end": 3.3},
        {"text": "\n\n", "start": 3.3, "end": 3.3},  # tinypar break
        {"text": "سلام", "start": 3.4, "end": 3.8},
        {"text": "خوبی؟", "start": 3.85, "end": 4.2},
    ]
    segs = stt_tinyasr.group_words_to_segments(words)
    assert [(s.start, s.end, s.text) for s in segs] == [
        (0.0, 0.95, "Hello world!"),
        (2.5, 3.3, "Second line"),
        (3.4, 4.2, "سلام خوبی؟"),
    ]


def test_mocked_c_abi_chunking_copy_threads_eviction_and_unload(monkeypatch, tmp_path):
    _reset_tinyasr_state(monkeypatch, unload_real=False)
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "en-fa.tzf").write_bytes(b"tzf")
    (models_dir / "silero_vad.onnx").write_bytes(b"onnx")
    (models_dir / "tinylid.bin").write_bytes(b"lid")
    (models_dir / "tinypar.tpar").write_bytes(b"tpar")

    fake_lib = _FakeTinyASRLib(
        chunks=[
            [{"text": "Hello", "start": 0.1, "end": 0.5}, {"text": ",", "start": 0.5, "end": 0.55, "join": True}],
            [{"text": "world", "start": 0.6, "end": 1.0}, {"text": ".", "start": 1.0, "end": 1.1, "join": True}],
            [{"text": "Bye", "start": 2.5, "end": 2.9}],
        ]
    )
    evicted: list[str] = []
    monkeypatch.setattr(stt_tinyasr, "TINYASR_DIR", models_dir)
    monkeypatch.setattr(stt_tinyasr, "_ensure_lib", lambda: fake_lib)
    monkeypatch.setattr(stt_tinyasr, "settings", replace(config.settings, ai_cpu_threads=6))
    monkeypatch.setattr(stt_tinyasr.model_lifecycle, "evict_others", lambda keep: evicted.append(keep), raising=False)

    # 25 seconds -> 3 chunks (160_000, 160_000, 80_000)
    audio = np.ones(400_000, dtype=np.float32) * 0.1
    result = stt_tinyasr.transcribe_audio(audio, language="en", beam=2)
    assert result is not None
    segments, lang = result
    assert lang == "en"
    assert [s.text for s in segments] == ["Hello, world.", "Bye"]
    assert fake_lib.file_langs == [b"en"]
    assert fake_lib.push_sizes == [160_000, 160_000, 80_000]
    assert fake_lib.threads_set == [4]  # clamped from 6 -> 4
    assert fake_lib.freed_files == 1
    assert evicted == ["tinyasr"]

    assert stt_tinyasr.unload_model() is True
    assert fake_lib.freed_asr == 1
    assert fake_lib.freed_lid == 1


@pytest.mark.parametrize(
    ("lid_lang", "lid_prob", "expected_ok"),
    [
        ("fa", 0.54, False),  # below confidence threshold -> fallback to Whisper
        ("ar", 0.92, False),  # unsupported language -> fallback to Whisper
        ("en", 0.55, True),   # threshold inclusive + supported
        ("fa", 0.88, True),
    ],
)
def test_tinylid_confidence_and_language_gating(monkeypatch, tmp_path, lid_lang, lid_prob, expected_ok):
    _reset_tinyasr_state(monkeypatch, unload_real=False)
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "en-fa.tzf").write_bytes(b"tzf")
    (models_dir / "silero_vad.onnx").write_bytes(b"onnx")
    (models_dir / "tinylid.bin").write_bytes(b"lid")

    fake_lib = _FakeTinyASRLib(
        lid_lang=lid_lang,
        lid_prob=lid_prob,
        chunks=[[{"text": "Test.", "start": 0.0, "end": 0.5}]],
    )
    monkeypatch.setattr(stt_tinyasr, "TINYASR_DIR", models_dir)
    monkeypatch.setattr(stt_tinyasr, "_ensure_lib", lambda: fake_lib)

    res = stt_tinyasr.transcribe_audio(np.zeros(16_000, dtype=np.float32), language=None)
    assert fake_lib.lid_candidates == [None]  # must scan all 78 langs, not restrict to "fa,en"
    if expected_ok:
        assert res is not None and res[1] == lid_lang
        assert fake_lib.file_langs == [lid_lang.encode("utf-8")]
    else:
        assert res is None
        assert fake_lib.file_langs == []


@pytest.mark.asyncio
async def test_voice_to_text_prefers_tinyasr_and_falls_back_cleanly(monkeypatch, tmp_path):
    wav = tmp_path / "audio.wav"
    import wave

    pcm = (np.ones(16_000, dtype=np.float32) * 0.2 * 32767.0).astype("<i2")
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(pcm.tobytes())

    monkeypatch.setattr(vtt_s, "_prepare_and_validate", AsyncMock(return_value=wav))
    monkeypatch.setattr(vtt_s, "settings", replace(config.settings, groq_api_key=""))
    monkeypatch.setattr(stt_tinyasr, "is_available", lambda: True)

    whisper_mock = lambda *_a, **_kw: {"text": "WHISPER_FALLBACK", "language": "fa", "ts_text": "", "srt_text": "", "duration": 1.0}
    monkeypatch.setattr(vtt_s, "_transcribe_rich_blocking", whisper_mock)

    # Case 1: TinyASR succeeds with Persian text (Arabic ي/ك should be normalized + punctuation converted)
    monkeypatch.setattr(
        stt_tinyasr,
        "transcribe_audio",
        lambda audio, language=None, beam=2: ([stt_tinyasr.TinyASRSegment(0.0, 1.0, "سلام كيف حالك?")], "fa"),
    )
    out = await vtt_s.transcribe_rich(wav, tmp_path, "fa")
    assert out["language"] == "fa"
    assert "؟" in out["text"] and "ی" in out["text"] and "ک" in out["text"]
    assert "-->" in out["srt_text"]
    assert out["text"] != "WHISPER_FALLBACK"

    # Case 2: TinyASR returns None -> seamless fallback to Whisper
    monkeypatch.setattr(stt_tinyasr, "transcribe_audio", lambda *a, **kw: None)
    out2 = await vtt_s.transcribe_rich(wav, tmp_path, None)
    assert out2["text"] == "WHISPER_FALLBACK"

    # Case 3: TinyASR returns empty on non-silent audio -> fallback to Whisper
    monkeypatch.setattr(stt_tinyasr, "transcribe_audio", lambda *a, **kw: ([], "fa"))
    out3 = await vtt_s.transcribe_rich(wav, tmp_path, "fa")
    assert out3["text"] == "WHISPER_FALLBACK"

    # Case 4: TinyASR returns repetitive hallucination loop -> fallback to Whisper
    loop_txt = " ".join(["سلام دنیا"] * 8)
    monkeypatch.setattr(
        stt_tinyasr,
        "transcribe_audio",
        lambda *a, **kw: ([stt_tinyasr.TinyASRSegment(0.0, 1.0, loop_txt)], "fa"),
    )
    out4 = await vtt_s.transcribe_rich(wav, tmp_path, "fa")
    assert out4["text"] == "WHISPER_FALLBACK"


def test_export_pdf_uses_context_manager_and_leaves_no_raw_tmp(tmp_path):
    out_pdf = tmp_path / "transcript.pdf"
    result = vtt_s.export_pdf("Hello world.\nSecond line.", out_pdf, title="Test PDF", lang_label="en", is_persian=False)
    assert result == out_pdf and out_pdf.is_file() and out_pdf.stat().st_size > 500
    assert not tmp_path.joinpath("transcript_raw.pdf").exists()


def test_whisper_beam_size_scales_with_cpu_threads(monkeypatch, tmp_path):
    captured = {}

    class DummyModel:
        def transcribe(self, audio, beam_size=None, **kwargs):
            if beam_size is not None:
                captured["beam_size"] = beam_size
            captured.update(kwargs)
            return [], SimpleNamespace(language="en", duration=1.0, duration_after_vad=0.0)

    monkeypatch.setattr(vtt_s, "settings", replace(config.settings, ai_cpu_threads=2))
    vtt_s._call_transcribe(DummyModel(), tmp_path / "x.wav", "en", vad_filter=True, use_gtcrn=False)
    assert captured["beam_size"] == 1

    captured.clear()
    monkeypatch.setattr(vtt_s, "settings", replace(config.settings, ai_cpu_threads=4))
    vtt_s._call_transcribe(DummyModel(), tmp_path / "x.wav", "en", vad_filter=True, use_gtcrn=False)
    assert captured["beam_size"] == 2


def test_real_tinyasr_dll_end_to_end_if_staged():
    status = stt_tinyasr.get_status()
    if not status["ready"]:
        pytest.skip("TinyASR native library/models not staged locally")
    try:
        assert status["lib_exists"] is True
        assert status["vad_ready"] is True
        inv = registry.engine_inventory()
        assert inv["tinyasr"]["ready"] is True
        assert inv["stt"]["tinyasr_onnx_ready"] is True

        # 2 seconds of silence must execute cleanly without crashing or hallucinating
        silence = np.zeros(32_000, dtype=np.float32)
        res = stt_tinyasr.transcribe_audio(silence, language="en", beam=2)
        assert res is not None
        segs, lang = res
        assert lang == "en"
        assert isinstance(segs, list)
        assert stt_tinyasr.detect_language(silence) is None or isinstance(stt_tinyasr.detect_language(silence), tuple)
    finally:
        stt_tinyasr.unload_model()

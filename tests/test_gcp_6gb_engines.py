"""Comprehensive tests for Chanteh GCP e2-custom-4-6144 (4 vCPU / 6 GB RAM) engine upgrades & bug fixes."""
from __future__ import annotations

import asyncio
import ctypes
import inspect
import io
import json
import os
import sys
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from PIL import Image

from core import config
from engines import registry, stt_tinyasr, translation_ct2
from modules.image_quality import service as iq_s
from modules.noise_cancelling import service as nc_s
from modules.translator import handler as tr_h, service as tr_s
from modules.video_quality import service as vq_s
from modules.voice_to_text import handler as vt_h, service as vt_s
from utils import model_lifecycle as ml_mod, queue_manager, sys_health


def _reset_tinyasr(monkeypatch) -> None:
    monkeypatch.setattr(stt_tinyasr, "_lib", None)
    monkeypatch.setattr(stt_tinyasr, "_lib_path_loaded", None)
    monkeypatch.setattr(stt_tinyasr, "_lib_fail_key", None)
    monkeypatch.setattr(stt_tinyasr, "_asr_model", None)
    monkeypatch.setattr(stt_tinyasr, "_lid_model", None)
    monkeypatch.setattr(stt_tinyasr, "_loaded_model_file", None)
    monkeypatch.setattr(stt_tinyasr, "_loaded_langs", ())
    monkeypatch.setattr(stt_tinyasr, "_loaded_para", False)


class _DualPackFakeLib:
    def __init__(self) -> None:
        self.loaded_asr: list[str] = []
        self.freed_asr = 0
        self.lid_loads = 0
        self.freed_lid = 0
        self.next_ptr = 100
        self._buf = ctypes.create_string_buffer(2048)
        self._emitted = False

    def tinyasr_version(self) -> int:
        return 10

    def tinyasr_load_file(self, asr_path, vad_path, err, err_len):
        self.loaded_asr.append(Path(asr_path.decode("utf-8")).name)
        self.next_ptr += 1
        return self.next_ptr

    def tinyasr_set_para_file(self, model, para_path, err, err_len):
        return 1

    def tinyasr_set_threads(self, model, threads):
        pass

    def tinyasr_lang_count(self, model):
        return 1 if self.loaded_asr[-1] == "fa.tzf" else 2

    def tinyasr_lang(self, model, idx):
        langs = ("fa",) if self.loaded_asr[-1] == "fa.tzf" else ("en", "fa")
        raw = langs[idx].encode("utf-8") + b"\x00"
        ctypes.memmove(self._buf, raw, len(raw))
        return ctypes.addressof(self._buf)

    def tinyasr_free(self, model):
        self.freed_asr += 1

    def tinyasr_file_new(self, model, lang, beam, err, err_len):
        self._emitted = False
        return 555

    def tinyasr_file_push(self, f, pcm_ptr, n):
        pass

    def tinyasr_file_finish(self, f):
        pass

    def tinyasr_file_next(self, f):
        if self._emitted:
            return None
        self._emitted = True
        payload = json.dumps([{"text": "سلام", "start": 0.0, "end": 0.4}]).encode("utf-8") + b"\x00"
        ctypes.memmove(self._buf, payload, len(payload))
        return ctypes.addressof(self._buf)

    def tinyasr_file_free(self, f):
        pass

    def tinylid_load(self, data, length):
        self.lid_loads += 1
        return 777

    def tinylid_set_vad(self, lid, vad, length):
        return 0

    def tinylid_set_threads(self, lid, threads):
        pass

    def tinylid_detect(self, lid, ptr, n, candidates, lang_out, lang_len, p_out):
        ctypes.memmove(lang_out, b"en\x00", 3)
        p_out._obj.value = 0.9
        return 1

    def tinylid_free(self, lid):
        self.freed_lid += 1


def test_tinyasr_dual_pack_swap_checkpoint_negative_cache_and_no_hardcoded_path(monkeypatch, tmp_path: Path):
    # No hardcoded D:\Programming path in runtime adapter
    adapter_src = (config.SRC_DIR / "engines" / "stt_tinyasr.py").read_text(encoding="utf-8")
    assert "D:\\Programming" not in adapter_src
    assert "w64devkit" not in adapter_src

    _reset_tinyasr(monkeypatch)
    models_dir = tmp_path / "tinyasr"
    models_dir.mkdir()
    (models_dir / "fa.tzf").write_bytes(b"fa")
    (models_dir / "en-fa.tzf").write_bytes(b"en-fa")
    (models_dir / "silero_vad.onnx").write_bytes(b"vad")
    (models_dir / "tinylid.bin").write_bytes(b"lid")

    fake_lib = _DualPackFakeLib()
    monkeypatch.setattr(stt_tinyasr, "TINYASR_DIR", models_dir)
    monkeypatch.setattr(stt_tinyasr, "_ensure_lib", lambda: fake_lib)

    ckpts = 0

    def fake_ckpt():
        nonlocal ckpts
        ckpts += 1

    monkeypatch.setattr(stt_tinyasr, "checkpoint", fake_ckpt)

    audio = np.zeros(320_000, dtype=np.float32)  # 20s -> 2 chunk checkpoints + 1 finish checkpoint
    r_fa = stt_tinyasr.transcribe_audio(audio, language="fa")
    assert r_fa is not None and r_fa[1] == "fa"
    assert fake_lib.loaded_asr == ["fa.tzf"]
    assert fake_lib.lid_loads == 1
    assert ckpts >= 3

    # Switching to en swaps cleanly via tinyasr_free() + tinyasr_load_file() keeping 1 slot and reusing TinyLID
    r_en = stt_tinyasr.transcribe_audio(audio[:16_000], language="en")
    assert r_en is not None and r_en[1] == "en"
    assert fake_lib.loaded_asr == ["fa.tzf", "en-fa.tzf"]
    assert fake_lib.freed_asr == 1
    assert fake_lib.lid_loads == 1

    # Auto (None) keeps en-fa.tzf without reloading
    r_auto = stt_tinyasr.transcribe_audio(audio[:16_000], language=None)
    assert r_auto is not None and r_auto[1] == "en"
    assert fake_lib.loaded_asr == ["fa.tzf", "en-fa.tzf"]

    # Negative-caching: broken DLL is opened once until path/mtime changes
    _reset_tinyasr(monkeypatch)
    monkeypatch.undo()
    monkeypatch.setenv("TINYASR_LIB_PATH", str(tmp_path / "broken.dll"))
    bad_dll = tmp_path / "broken.dll"
    bad_dll.write_bytes(b"not-a-dll")
    _reset_tinyasr(monkeypatch)
    open_calls = 0

    def fail_open(_path):
        nonlocal open_calls
        open_calls += 1
        raise OSError("bad dll")

    monkeypatch.setattr(stt_tinyasr, "_open_cdll", fail_open)
    assert stt_tinyasr._ensure_lib() is None
    assert stt_tinyasr._ensure_lib() is None
    assert open_calls == 1


def test_smart_text_formatter_rules_and_raw_repetition_ordering():
    # Exact strings preserved
    assert vt_s.format_persian_transcript("سلام دنیا") == "سلام دنیا"
    assert vt_s.format_persian_transcript("کتاب فارسی") == "کتاب فارسی"

    # ZWNJ rules + safe exclusions (بها/رها/تنها, prepositions)
    assert vt_s.format_persian_transcript("من می روم و نمی آیم") == "من می‌روم و نمی‌آیم"
    assert vt_s.format_persian_transcript("کتاب ها و خانه های ما بزرگ تر و خوب ترین هستند") == "کتاب‌ها و خانه‌های ما بزرگ‌تر و خوب‌ترین هستند"
    assert vt_s.format_persian_transcript("رسمی بود و می و آب و بها و رها و تنها") == "رسمی بود و می و آب و بها و رها و تنها"
    assert "ب\u200cها" not in vt_s.format_persian_transcript("ب ها")
    assert "تن\u200cها" not in vt_s.format_persian_transcript("تن ها")

    # Punctuation spacing preserving URLs, decimals, clock times & [MM:SS]
    sample = "سلام ,خوبی ؟؟؟ قیمت 3.14 ساعت 10:30 [01:23] https://example.com/a:b است ."
    formatted = vt_s.format_persian_transcript(sample)
    assert "سلام، خوبی؟" in formatted
    assert "3.14" in formatted
    assert "10:30" in formatted
    assert "[01:23]" in formatted
    assert "https://example.com/a:b" in formatted
    assert "است." in formatted

    # Fillers & stutters + reduplicative whitelist
    assert vt_s.format_persian_transcript("من اِم خب خب یعنی یعنی رفتم هوم") == "من خب یعنی رفتم"
    assert vt_s.format_persian_transcript("آرام آرام آرام و کم کم کم و تک تک تک") == "آرام آرام آرام و کم کم کم و تک تک تک"
    assert vt_s.format_persian_transcript("سلام سلام سلام سلام") == "سلام"

    # Paragraph breaks (>= 2.5s or >= 1.8s after sentence end -> \n\n in text only; >= 1.2s -> \n)
    segs = [
        SimpleNamespace(start=0.0, end=1.0, text="اول."),
        SimpleNamespace(start=2.9, end=3.5, text="دوم"),   # 1.9s after period -> \n\n
        SimpleNamespace(start=4.8, end=5.5, text="سوم"),   # 1.3s -> \n
        SimpleNamespace(start=8.2, end=9.0, text="چهارم"), # 2.7s -> \n\n
    ]
    tr = vt_s._transcript(segs, "fa", 9.0)
    assert "اول.\n\nدوم\nسوم\n\nچهارم" == tr["text"]
    # ts_text and srt_text remain 1 line per cue
    assert len(tr["ts_text"].splitlines()) == 4
    assert "\n\n" not in tr["ts_text"]

    # CRITICAL ordering: raw repetition loop (e.g., repeated 2-word filler/phrase) must be caught
    # BEFORE SmartTextFormatter collapses stutters (which would otherwise mask the loop!).
    raw_loop_segs = [SimpleNamespace(start=0.0, end=2.0, text=" ".join(["سلام دنیا"] * 6))]
    raw_txt = vt_s._raw_segments_text(raw_loop_segs)
    assert vt_s._looks_repetitive(raw_txt) is True
    raw_word_loop = [SimpleNamespace(start=0.0, end=2.0, text=" ".join(["کتاب"] * 12))]
    assert vt_s._looks_repetitive(vt_s._raw_segments_text(raw_word_loop)) is True
    # After stutter dedup, "کتاب" * 12 collapses to a single "کتاب", proving why raw check must run first!
    assert vt_s.format_persian_transcript(vt_s._raw_segments_text(raw_word_loop)) == "کتاب"


@pytest.mark.asyncio
async def test_whisper_lock_non_reentrant_preclean_and_groq_post_prep_budget(monkeypatch, tmp_path: Path):
    # Non-reentrant Lock prevents self-eviction on the same thread
    assert vt_s._model_lock.acquire(blocking=False) is True
    try:
        assert vt_s._model_lock.acquire(blocking=False) is False
    finally:
        vt_s._model_lock.release()

    # Pre-clean runs BEFORE acquiring _model_lock / loading Whisper
    events: list[str] = []
    wav = tmp_path / "in.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)

    def fake_gtcrn(_src, dst):
        assert not vt_s._model_lock.locked()
        events.append("gtcrn")
        return False

    def fake_get_model():
        assert vt_s._model_lock.locked()
        events.append("get_model")
        return SimpleNamespace(transcribe=lambda *_a, **_k: ([], SimpleNamespace(language="en", duration=0.1, duration_after_vad=0.0)))

    monkeypatch.setattr(nc_s, "denoise_wav_gtcrn_fast", fake_gtcrn)
    monkeypatch.setattr(vt_s, "get_model", fake_get_model)
    vt_s._transcribe_rich_blocking(wav, "en")
    assert events == ["gtcrn", "get_model"]

    # Groq 7.0s fast-path budget starts AFTER _prepare_and_validate()
    assert 6.0 <= vt_s._FAST_PATH_SECONDS <= 8.0
    prep_done = False

    async def slow_prep(_src, _wd):
        nonlocal prep_done
        await asyncio.sleep(0.05)
        prep_done = True
        return wav

    groq_called = False

    async def fake_groq(_wav, _key):
        nonlocal groq_called
        assert prep_done
        groq_called = True
        return {"text": "سلام", "language": "fa", "ts_text": "", "srt_text": "", "duration": 0.1}

    monkeypatch.setattr(vt_s, "_prepare_and_validate", slow_prep)
    monkeypatch.setattr(vt_s, "_groq_persian", fake_groq)
    monkeypatch.setattr(vt_s, "settings", replace(config.settings, groq_api_key="dummy-key"))
    monkeypatch.setattr(vt_s, "_FAST_PATH_SECONDS", 0.5)
    out = await vt_s.transcribe_rich(wav, tmp_path, "fa")
    assert groq_called is True and out["text"] == "سلام"

    # Jargon stripped from voice_to_text/handler.py user text
    vt_h_src = (config.SRC_DIR / "modules" / "voice_to_text" / "handler.py").read_text(encoding="utf-8")
    assert "Groq" not in vt_h_src.split("_lang_panel_text", 1)[1].split("async def", 1)[0]


def test_noise_cancelling_dry_blend_tail_clamp_and_skip_evict(monkeypatch, tmp_path: Path):
    sr = 16000
    in_wav = tmp_path / "src.wav"
    out_wav = tmp_path / "out.wav"
    pcm = (np.sin(np.linspace(0, 100, sr)) * 8000).astype("<i2")
    with wave.open(str(in_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())

    class _TailFlushDenoiser:
        sample_rate = sr

        def __init__(self) -> None:
            self._emitted = 0

        def run(self, samples, _sr):
            # Return fewer samples so pending accumulates, forcing flush() to emit extra tail frames.
            take = max(0, len(samples) - 512)
            self._emitted += take
            return SimpleNamespace(samples=np.zeros(take, dtype=np.float32))

        def flush(self):
            # Emit 900 samples > 512 pending! Previously crashed with broadcast ValueError.
            return SimpleNamespace(samples=np.zeros(900, dtype=np.float32))

    with wave.open(str(in_wav), "rb") as src, wave.open(str(out_wav), "wb") as dst:
        delta = nc_s._stream_wav(src, dst, _TailFlushDenoiser(), dry_blend=0.12)
    assert isinstance(delta, float)
    with wave.open(str(out_wav), "rb") as check:
        assert check.getnframes() == sr

    # GTCRN pre-cleaner skips evict_others()
    gtcrn_path = tmp_path / nc_s.GTCRN_NAME
    gtcrn_path.write_bytes(b"fake")
    evict_calls: list[str] = []
    monkeypatch.setattr(nc_s.model_lifecycle, "evict_others", lambda keep: evict_calls.append(keep))
    fake_sherpa = SimpleNamespace(
        OfflineSpeechDenoiserGtcrnModelConfig=lambda **_k: None,
        OfflineSpeechDenoiserDpdfNetModelConfig=lambda **_k: None,
        OfflineSpeechDenoiserModelConfig=lambda **k: SimpleNamespace(**k),
        OnlineSpeechDenoiserConfig=lambda **k: SimpleNamespace(**k),
        OnlineSpeechDenoiser=lambda cfg: cfg,
    )
    monkeypatch.setitem(sys.modules, "sherpa_onnx", fake_sherpa)
    monkeypatch.setattr(nc_s, "settings", replace(config.settings, ai_cpu_threads=4))
    nc_s._DENOISER_CACHE.clear()
    dn = nc_s._get_denoiser(gtcrn_path, 0.0)
    assert evict_calls == []
    assert dn.model.num_threads == 2 or dn.model.num_threads == 4
    nc_s._DENOISER_CACHE.clear()


def test_image_quality_pixel_cap_decompression_bomb_and_sr_limits(monkeypatch, tmp_path: Path):
    src = tmp_path / "img.png"
    Image.new("RGB", (600, 600), "white").save(src)

    # DecompressionBombError converted cleanly to ValueError("image_too_large")
    def raise_bomb(_path):
        raise Image.DecompressionBombError("bomb")

    monkeypatch.setattr(iq_s.Image, "open", raise_bomb)
    with pytest.raises(ValueError, match="image_too_large"):
        iq_s.inspect_image(src)
    with pytest.raises(ValueError, match="image_too_large"):
        iq_s._process_blocking(src, tmp_path / "out", "high")
    monkeypatch.undo()

    assert iq_s.MAX_SR_4X_INPUT_SIDE == 1280
    assert iq_s.MAX_SR_2X_ESR4_INPUT_SIDE == 512

    # enhance (2x) must NOT invoke 4x Real-ESRGAN on a 600px image (>512px)
    esr_dir = tmp_path / "sr"
    esr_dir.mkdir()
    (esr_dir / iq_s.REALESRGAN_X4_NAME).write_bytes(b"fake")
    monkeypatch.setattr(iq_s, "SR_DIR", esr_dir)
    called_ort: list[str] = []
    monkeypatch.setattr(iq_s, "_get_ort_session", lambda p: (called_ort.append(p.name), None)[1])
    big_im = Image.new("RGB", (600, 600), "gray")
    iq_s._enhance_clarity(big_im, mode="enhance")
    assert called_ort == []
    iq_s._enhance_clarity(big_im, mode="ultra_4x")
    assert called_ort == [iq_s.REALESRGAN_X4_NAME]


@pytest.mark.asyncio
async def test_video_quality_note_bitrate_map_sn_and_enhance_fallback(monkeypatch, tmp_path: Path):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"fake")
    calls: list[list[str]] = []

    async def fake_run_cmd(args, timeout=600):
        calls.append(list(args))
        out = Path(args[-1])
        out.write_bytes(b"mp4")
        return 0, "", ""

    monkeypatch.setattr(vq_s, "tool", lambda name: name)
    monkeypatch.setattr(vq_s, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(
        vq_s,
        "inspect_video",
        lambda p, enhanced=False: vq_s.VideoSummary(640, 640, 30.0, True, p.stat().st_size, enhanced),
    )

    await vq_s.change_quality(src, tmp_path / "note_out", "note")
    assert "-maxrate" in calls[0] and "1300k" in calls[0] and "2600k" in calls[0]
    assert "-map" in calls[0] and "0:v:0" in calls[0] and "-sn" in calls[0]

    # Simulate enhance filter failing -> falls back cleanly to standard Lanczos scale filter
    calls.clear()
    attempts = 0

    async def fake_fail_first(args, timeout=600):
        nonlocal attempts
        attempts += 1
        calls.append(list(args))
        if attempts == 1:
            raise vq_s.CommandError("ffmpeg", 1, "filter error")
        Path(args[-1]).write_bytes(b"mp4")
        return 0, "", ""

    monkeypatch.setattr(vq_s, "run_cmd", fake_fail_first)
    out, summary = await vq_s.change_quality(src, tmp_path / "enh_out", "enhance_720")
    assert out.is_file() and summary.enhanced is True
    assert attempts == 2
    assert "deblock=" in calls[0][calls[0].index("-vf") + 1]
    assert "deblock=" not in calls[1][calls[1].index("-vf") + 1]
    assert "-map" in calls[1] and "0:v:0" in calls[1] and "-sn" in calls[1]


@pytest.mark.asyncio
async def test_translator_arabic_detection_ct2_gating_lingva_cooldown_preview_and_jargon(monkeypatch, tmp_path: Path):
    # P0 Arabic vs Persian detection fix
    assert tr_s.detect_source_language("كيف حالك يا صديقي؟ المدرسة جميلة جداً") == "ar"
    assert tr_s.detect_source_language("أهلاً وسهلاً بك في بيتنا") == "ar"
    assert tr_s.detect_source_language("سلام چطوری رفیق؟") == "fa"
    assert tr_s.detect_source_language("سلام دنیا") == "fa"

    # CT2 gated when NLLB absent (rejects accented French/German and Arabic)
    monkeypatch.setattr(translation_ct2, "is_nllb_available", lambda: False)
    called_ct2: list[tuple[str, str]] = []
    monkeypatch.setattr(translation_ct2, "translate_offline", lambda txt, s, d: (called_ct2.append((s, d)), "OK")[1])
    assert tr_s._ct2_translate_blocking("bonjour déjà très élégant", "fa") is None
    assert tr_s._ct2_translate_blocking("كيف حالك يا صديقي؟", "en") is None
    assert tr_s._ct2_translate_blocking("Hello world", "fa") == "OK"
    assert called_ct2 == [("en", "fa")]

    # When NLLB is available, all 8 languages route through CT2
    monkeypatch.setattr(translation_ct2, "is_nllb_available", lambda: True)
    assert tr_s._ct2_translate_blocking("كيف حالك يا صديقي؟", "fr") == "OK"
    assert called_ct2[-1] == ("ar", "fr")

    # Lingva dead-host cooldown skips failing host on subsequent calls
    tr_s._LINGVA_COOLDOWN.clear()
    req_calls = 0
    import requests

    def fail_get(*_a, **_k):
        nonlocal req_calls
        req_calls += 1
        raise requests.ConnectionError("dead")

    monkeypatch.setattr(requests, "get", fail_get)
    assert tr_s._lingva_translate_blocking("hello", "fa", None) is None
    first_count = req_calls
    assert first_count == len(tr_s._LINGVA_HOSTS)
    assert tr_s._lingva_translate_blocking("hello", "fa", None) is None
    assert req_calls == first_count  # all hosts in cooldown!

    # UI_PREVIEW_MODE checked BEFORE 20 MB download
    dl_called = False

    async def fake_save(*_a, **_k):
        nonlocal dl_called
        dl_called = True
        return tmp_path / "x.txt"

    monkeypatch.setattr(tr_h, "save_incoming", fake_save)
    monkeypatch.setattr(tr_s, "settings", replace(config.settings, ui_preview_mode=True))
    with pytest.raises(queue_manager.PreviewModeIdle):
        await tr_h._translate_document(SimpleNamespace(bot=None), "fa", 1, SimpleNamespace(advance=AsyncMock()))
    assert dl_called is False

    # Zero dev jargon in translator/handler.py user-facing strings
    panel = tr_h._lang_panel_text("auto")
    for jargon in ("CTranslate2", "GTX", "Lingva", "MyMemory", "Groq"):
        assert jargon not in panel
    for v in tr_h._ENGINE_LABELS_FA.values():
        for jargon in ("CTranslate2", "GTX", "Lingva", "MyMemory", "Google"):
            assert jargon not in v


def test_translation_ct2_evicts_idle_pair_and_supports_nllb_flores(monkeypatch, tmp_path: Path):
    translation_ct2._loaded.clear()
    nllb_dir = tmp_path / "translate" / "nllb"
    nllb_dir.mkdir(parents=True)
    (nllb_dir / "model.bin").write_bytes(b"bin")
    (nllb_dir / "sentencepiece.bpe.model").write_bytes(b"sp")

    monkeypatch.setattr(translation_ct2, "TRANSLATE_DIR", tmp_path / "translate")
    seen_calls: list[dict] = []

    class _FakeTranslator:
        def __init__(self, model_dir, **kwargs):
            self.kwargs = kwargs

        def translate_batch(self, batches, **kwargs):
            seen_calls.append({"batches": batches, **kwargs})
            return [SimpleNamespace(hypotheses=[["pes_Arab", "سلام"]])]

    class _FakeSP:
        def __init__(self, model_file):
            pass

        def encode(self, text, out_type=str):
            return text.split()

        def decode(self, tokens):
            return " ".join(tokens)

    monkeypatch.setattr(translation_ct2, "_has_ct2_deps", lambda: True)
    monkeypatch.setitem(sys.modules, "ctranslate2", SimpleNamespace(Translator=_FakeTranslator))
    monkeypatch.setitem(sys.modules, "sentencepiece", SimpleNamespace(SentencePieceProcessor=_FakeSP))

    assert translation_ct2.is_nllb_available() is True
    out = translation_ct2.translate_offline("hello world", "en", "fa")
    assert out == "سلام"  # leading target lang token stripped
    assert seen_calls[0]["batches"] == [["eng_Latn", "hello", "world", "</s>"]]
    assert seen_calls[0]["target_prefix"] == [["pes_Arab"]]

    # Direction/pair switch evicts previous slot so only 1 CT2 model stays resident
    (tmp_path / "translate" / "en_fa").mkdir(parents=True)
    (tmp_path / "translate" / "en_fa" / "model.bin").write_bytes(b"b")
    (tmp_path / "translate" / "en_fa" / "sentencepiece.model").write_bytes(b"s")
    translation_ct2._get_pair_engine("en_fa")
    assert list(translation_ct2._loaded.keys()) == ["en_fa"]
    translation_ct2._loaded.clear()


def test_model_lifecycle_use_model_refcount_and_6gb_rss_default():
    sig = inspect.signature(ml_mod.ModelLifecycleManager.evict_if_memory_pressure)
    assert sig.parameters["rss_mb_limit"].default == 2800.0

    mgr = ml_mod.ModelLifecycleManager()
    unloaded: list[str] = []
    mgr.register("busy", lambda: (unloaded.append("busy"), True)[1])
    mgr.register("idle", lambda: (unloaded.append("idle"), True)[1])

    mgr.touch("busy", now=1.0)
    mgr.touch("idle", now=1.0)
    with mgr.use_model("busy"):
        assert mgr.is_in_use("busy") is True
        assert mgr.evict_others("other") == 1
        assert unloaded == ["idle"]
        mgr.touch("idle", now=1.0)
        assert mgr.unload_all() == ["idle"]
        assert "busy" in mgr.active_models()
    assert mgr.is_in_use("busy") is False
    assert mgr.unload_all() == ["busy", "idle"]


def test_config_pythonpath_tessdata_fallback_and_gcp_deploy_files(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    config.apply_environment()
    pp_parts = os.environ["PYTHONPATH"].split(os.pathsep)
    assert str(config.SRC_DIR) in pp_parts and str(config.BASE_DIR) in pp_parts

    empty_tess = tmp_path / "empty_tess"
    empty_tess.mkdir()
    monkeypatch.setattr(config, "TESSDATA_DIR", empty_tess)
    # Does not crash even on Windows where /usr/share/tesseract-ocr/5/tessdata is absent
    assert config._resolve_tessdata_dir() == empty_tess

    df = (config.BASE_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "sparse-checkout" in df and "c2e03f26" in df and "nodejs" in df
    for token in ("AI_CPU_THREADS=4", "FFMPEG_THREADS=3", "RAYON_NUM_THREADS=4", "WHISPER_MODEL=small", "MODEL_IDLE_TIMEOUT_SECONDS=600"):
        assert token in df, token

    dc = (config.BASE_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    for token in ('cpus: "4.0"', "mem_limit: 4864m", "memswap_limit: 6912m", 'WHISPER_MODEL: "small"', 'STORAGE_MAX_TEMP_MB: "4096"', 'STORAGE_MIN_FREE_GB: "12"'):
        assert token in dc, token

    chk = (config.BASE_DIR / "deploy" / "VPS_DEPLOY_CHECKLIST.md").read_text(encoding="utf-8")
    for token in ("e2-custom-4-6144", "Ubuntu 24.04", "Standard Network Tier", "PORT=7860", "build_tinyasr.py --download-models"):
        assert token in chk, token

    env_ex = (config.BASE_DIR / ".env.example").read_text(encoding="utf-8")
    for token in ("PORT=7860", "WHISPER_MODEL=small", "AI_CPU_THREADS=4", "FFMPEG_THREADS=3", "STORAGE_MAX_TEMP_MB=4096", "STORAGE_MIN_FREE_GB=12"):
        assert token in env_ex, token

    # Registry & sys_health expose TinyASR dual-pack readiness
    inv = registry.engine_inventory()
    assert "tinyasr_models" in inv["stt"]
    assert "tinyasr_fa_pack" in inv["stt"]
    snap = sys_health.collect_health()
    assert hasattr(snap, "tinyasr_ready") and "TinyASR:" in sys_health.format_health_html(snap)

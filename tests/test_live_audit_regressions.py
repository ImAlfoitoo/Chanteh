"""Failures discovered by live-container audit, reproduced without external feeds."""
from types import SimpleNamespace
import wave

from modules.voice_to_text import service
from modules.movies import service as movies


def test_explicit_zero_speech_never_forces_decoder_on_noise(tmp_path, monkeypatch):
    path = tmp_path / "silent.wav"
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(b"\0\0" * 16000)
    calls = []

    class Model:
        def transcribe(self, audio, language=None, vad_filter=True):
            calls.append(vad_filter)
            assert vad_filter, "Silence must never trigger unfiltered decoding"
            return [], SimpleNamespace(language="en", duration=1.0, duration_after_vad=0.0)

    monkeypatch.setattr(service, "get_model", Model)
    result = service._transcribe_rich_blocking(path, "en")
    assert calls == [True]
    assert result["text"] == result["ts_text"] == result["srt_text"] == ""


def test_legacy_movie_cache_row_ignores_removed_download_sources():
    restored = movies.TitleItem.from_cache_dict({
        "slug": "tt_1375666",
        "imdb_id": "tt1375666",
        "title_en": "Inception",
        "title_fa": "تلقین",
        "kind": "فیلم",
        "year": "2010",
        "sources": [{"url": "https://legacy.example.org/file.mp4", "quality": "1080p"}],
    })
    assert restored.title_en == "Inception"
    assert restored.sources == ()

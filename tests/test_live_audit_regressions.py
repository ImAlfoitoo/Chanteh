"""Failures discovered by live-container audit, reproduced without external feeds."""
from types import SimpleNamespace
import wave

from modules.voice_to_text import service
from modules.movies import service as movies
import asyncio
import pytest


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
            return [], SimpleNamespace(language="en", duration=1., duration_after_vad=0.)

    monkeypatch.setattr(service, "get_model", Model)
    result = service._transcribe_rich_blocking(path, "en")
    assert calls == [True]
    assert result["text"] == result["ts_text"] == result["srt_text"] == ""


def test_movie_storage_folder_is_not_a_season():
    parsed = movies.parse_persian_movie_page_html(
        '<h1>Interstellar 2014</h1><a href="https://cdn.example.org/S10/Film/Interstellar.2014.480p.mp4">480p</a>',
        "https://www.doostihaa.com/interstellar/",
    )
    assert parsed["sources"][0].season == parsed["sources"][0].episode == 0
    assert parsed["seasons"] == ()


@pytest.mark.asyncio
async def test_unrelated_fast_portal_does_not_cancel_relevant_source(monkeypatch):
    movies.clear_http_cache()
    monkeypatch.setattr(movies, "get_persian_mirrors", lambda **kwargs: ("https://fast.example.org", "https://good.example.org"))

    async def fetch(url, **kwargs):
        if "good." in url:
            await asyncio.sleep(.2)
        return url

    def parse(page, base):
        name = "Interstellar" if "good." in base else "Unrelated"
        return [{"title": name, "url": base + "/" + name, "mirror": base}]

    monkeypatch.setattr(movies, "_fetch_html", fetch)
    monkeypatch.setattr(movies, "parse_persian_search_results_html", parse)
    result = await movies.search_persian_mirrors("Interstellar", race_deadline_s=.5)
    assert [row["title"] for row in result] == ["Interstellar"]

"""Real-media end-to-end tests for VPS-grade AI upgrades:
1. Image Quality: Real-ESRGAN x2plus, Real-ESRGAN 4x, GFPGAN v1.4 face restoration, YuNet detector.
2. Dedicated Noise Cancelling: DPDFNet2 48kHz HR (natural/strong), DPDFNet8 (extreme), lossless video audio denoise.
3. Music Finder: energy-guided peak offset, multi-stage noise/voiceover/remix preprocessing & match_note attribution.
4. UI Compliance: strict Back/Home-only color rule + glassmorphic <blockquote> cards.
"""
from __future__ import annotations

import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from PIL import Image, ImageDraw

from core import config, handlers as core_h, keyboards
from database import db
from modules.image_quality import handler as iq_h, service as iq_s
from modules.music_finder import service as mf_s
from modules.noise_cancelling import handler as nc_h, service as nc_s
from modules.quality import handler as q_h, service as q_s


def _ffmpeg(*args: str) -> None:
    subprocess.run([config.tool("ffmpeg"), "-y", "-loglevel", "error", *args], check=True)


class SimState:
    def __init__(self, state=None, data=None):
        self._state = state.state if hasattr(state, "state") else state
        self.data = dict(data or {})

    async def get_state(self):
        return self._state

    async def set_state(self, s):
        self._state = s.state if hasattr(s, "state") else s

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kw):
        self.data.update(kw)

    async def clear(self):
        self._state = None
        self.data.clear()


def sim_msg(text="", uid=501, doc_name=None):
    status = SimpleNamespace(delete=AsyncMock())
    doc = SimpleNamespace(file_name=doc_name, file_size=256, file_unique_id=f"U{uid}") if doc_name else None
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=uid, username=f"u{uid}", full_name=f"User {uid}"),
        chat=SimpleNamespace(id=uid),
        bot=SimpleNamespace(download=AsyncMock()),
        document=doc,
        photo=None, video=None, audio=None, voice=None, animation=None, video_note=None, sticker=None,
        answer=AsyncMock(return_value=status),
        answer_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="PHO")])),
        answer_audio=AsyncMock(return_value=SimpleNamespace(audio=SimpleNamespace(file_id="AUD"))),
        answer_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="VID"))),
        answer_document=AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="DOC"))),
    )


def _write_noisy_voice_wav(path: Path, sr: int = 48000, seconds: float = 3.0) -> Path:
    """Create a realistic speech-band signal embedded in heavy background white/wind noise (with quiet noisy pauses)."""
    rng = np.random.default_rng(42)
    n = int(sr * seconds)
    t = np.linspace(0.0, seconds, n, endpoint=False, dtype=np.float32)
    # Speech bursts at 0.6..1.4s and 2.0..2.7s with quiet noise-only gaps in between
    env = np.zeros(n, dtype=np.float32)
    env[(t >= 0.6) & (t <= 1.4)] = 1.0
    env[(t >= 2.0) & (t <= 2.7)] = 1.0
    voice = env * (0.28 * np.sin(2 * np.pi * 220 * t) + 0.18 * np.sin(2 * np.pi * 440 * t) + 0.10 * np.sin(2 * np.pi * 880 * t))
    noise = 0.08 * rng.standard_normal(n).astype(np.float32)
    sig = np.clip(voice + noise, -0.98, 0.98)
    pcm = (sig * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return path


# ---------------------------------------------------------------------------
# 1. Image Quality: Real-ESRGAN x2plus + 4x + GFPGAN v1.4 Face Restoration
# ---------------------------------------------------------------------------


async def test_image_quality_realesrgan_and_gfpgan_real_inference(tmp_path: Path):
    # Real 120x90 textured photo -> Real-ESRGAN x2plus produces crisp 240x180
    src = tmp_path / "lowres.jpg"
    im = Image.new("RGB", (120, 90), (45, 70, 110))
    draw = ImageDraw.Draw(im)
    draw.rectangle([15, 15, 105, 75], outline=(230, 210, 140), width=3)
    draw.ellipse([42, 24, 78, 66], fill=(220, 180, 150))
    im.save(src, "JPEG", quality=60)

    out2, info2 = await iq_s.change_quality(src, tmp_path / "out2", "enhance")
    assert out2.is_file() and info2.width == 240 and info2.height == 180
    assert "Real-ESRGAN" in info2.engine

    # Real 4x upgrade on small photo -> 480x360
    out4, info4 = await iq_s.change_quality(src, tmp_path / "out4", "ultra_4x")
    assert out4.is_file() and info4.width == 480 and info4.height == 360
    assert "Real-ESRGAN" in info4.engine

    # Exercise the installed face-restoration path; compact deployments omit GFPGAN.
    portrait = Image.new("RGB", (256, 256), (90, 95, 110))
    pdraw = ImageDraw.Draw(portrait)
    pdraw.ellipse([70, 55, 186, 195], fill=(215, 175, 145))
    if (iq_s.SR_DIR / iq_s.GFPGAN_NAME).is_file():
        restored, count = iq_s._restore_faces_gfpgan(portrait, force_boxes=[(70, 55, 116, 140)])
    else:
        unchanged, unavailable_count = iq_s._restore_faces_gfpgan(portrait, force_boxes=[(70, 55, 116, 140)])
        assert unavailable_count == 0 and unchanged is portrait
        restored, count = iq_s._restore_faces_lightweight(portrait, [(70, 55, 116, 140)])
    assert count == 1 and restored.size == (256, 256)
    # Output actually changed inside the face region via neural inference
    assert np.abs(np.asarray(restored, dtype=np.float32) - np.asarray(portrait, dtype=np.float32)).mean() > 0


# ---------------------------------------------------------------------------
# 2. Dedicated Neural Noise Cancelling (DPDFNet2 48kHz HR + DPDFNet8 + Video)
# ---------------------------------------------------------------------------


async def test_noise_cancelling_dpdfnet_audio_and_video_and_handler(tmp_path: Path, monkeypatch):
    db.set_path(tmp_path / "nc.db")
    await db.init_db()

    noisy_wav = _write_noisy_voice_wav(tmp_path / "noisy_voice.wav")

    # 1. Natural 48kHz & Strong 48kHz (DPDFNet2 48kHz HR) + Extreme (DPDFNet8)
    res_nat = await nc_s.cancel_noise(noisy_wav, tmp_path / "nc_nat", "natural", keep_video=False)
    assert res_nat.output_path.is_file() and res_nat.output_path.suffix == ".mp3"
    assert "DPDFNet2 48kHz" in res_nat.engine and res_nat.noise_reduction_db > 5.0

    res_ext = await nc_s.cancel_noise(noisy_wav, tmp_path / "nc_ext", "extreme", keep_video=False)
    assert res_ext.output_path.is_file() and "DPDFNet8" in res_ext.engine and res_ext.noise_reduction_db > 10.0

    # 2. Lossless video audio noise cancelling (-c:v copy MP4)
    noisy_vid = tmp_path / "noisy_clip.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=3",
        "-i", str(noisy_wav),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(noisy_vid),
    )
    res_vid = await nc_s.cancel_noise(noisy_vid, tmp_path / "nc_vid", "strong", keep_video=True)
    assert res_vid.is_video is True and res_vid.output_path.suffix == ".mp4" and res_vid.output_path.stat().st_size > 2000

    # 3. Quality Hub -> Noise Cancelling -> strict Back/Home-only color rule + glass cards + step-back
    st = SimState()
    m_hub = sim_msg(q_h.LABEL, uid=510)
    await q_h.open_tool(m_hub, st)
    hub_kb = m_hub.answer.await_args.kwargs["reply_markup"].inline_keyboard
    hub_texts = [b.text for r in hub_kb for b in r]
    assert q_s.BTN_NOISE in hub_texts
    assert all(b.style is None for r in hub_kb for b in r)
    nav = m_hub.answer.await_args_list[0].kwargs["reply_markup"].keyboard[-1]
    assert nav[0].style == "primary" and nav[1].style == "danger"

    m_nc = sim_msg(q_s.BTN_NOISE, uid=510)
    await q_h.choose_noise_cancelling(m_nc, st)
    assert await st.get_state() == nc_h.NoiseCancelSG.waiting_media.state
    nc_intro = m_nc.answer.await_args.args[0]
    assert "<blockquote>" in nc_intro and "</blockquote>" in nc_intro

    # Step back from Noise Cancelling returns cleanly to Quality Hub
    await core_h.prev_menu(sim_msg(keyboards.BTN_PREV, uid=510), st)
    assert await st.get_state() == q_h.QualitySG.hub.state


# ---------------------------------------------------------------------------
# 3. Upgraded Music Finder: Peak Window + Preprocessing Modes + Remix Rescue
# ---------------------------------------------------------------------------


async def test_music_finder_peak_window_preprocessing_and_multistage_rescue(tmp_path: Path, monkeypatch):
    # Create a 22s stereo audio file: 8s near-silence + 14s loud musical stereo signal
    sr = 44100
    t_sil = np.zeros(sr * 8, dtype=np.float32)
    t = np.linspace(0.0, 14.0, sr * 14, endpoint=False, dtype=np.float32)
    left = 0.45 * np.sin(2 * np.pi * 330 * t)
    right = 0.45 * np.sin(2 * np.pi * 495 * t)
    full_l = np.concatenate([t_sil, left])
    full_r = np.concatenate([t_sil, right])
    stereo = np.stack([full_l, full_r], axis=-1)
    pcm = (np.clip(stereo, -1.0, 1.0) * 32767.0).astype(np.int16)
    src = tmp_path / "intro_then_music.wav"
    with wave.open(str(src), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())

    # 1. Peak window skips the 8s silent intro
    peak = await mf_s._find_peak_offset(src, tmp_path / "pk", window_sec=10)
    assert peak >= 8

    # 2. All 4 preprocessing modes produce valid non-empty 44.1kHz mono WAV samples
    for mode in ("clean", "music_focus", "speed_up", "slow_down"):
        wpath = await mf_s.extract_sample(src, tmp_path / f"m_{mode}", seconds=6, start=8, filename=f"{mode}.wav", mode=mode)
        assert wpath.is_file() and wpath.stat().st_size > 10_000

    # 3. Multi-stage recognize rescues a Slowed/Remix track when raw passes return empty
    seen_files: list[str] = []

    class FakeShazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def recognize(self, wav_str: str, proxy=None):
            name = Path(wav_str).name
            seen_files.append(name)
            if "speedup" in name:
                return {"track": {"title": "Rescued Song", "subtitle": "Artist X", "url": "https://shazam.com/t/77"}}
            return {}

    monkeypatch.setattr(mf_s, "_create_shazam", lambda _p: (FakeShazam(), None))
    info = await mf_s.recognize(src, tmp_path / "rec_rescue")
    assert info is not None and info["title"] == "Rescued Song"
    assert "Slowed" in info.get("match_note", "")
    assert "sample_clean.wav" in seen_files and "sample_music_focus.wav" in seen_files and "sample_speedup.wav" in seen_files

    rendered = mf_s.format_info(info)
    assert "روش تشخیص" in rendered and "Slowed" in rendered

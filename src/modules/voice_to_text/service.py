"""Optional fast Persian STT, local int8 Whisper, timed exports and voice-to-audio."""
from __future__ import annotations

import asyncio
import gc
import html
import inspect
import logging
import math
import re
import shutil
import threading
import wave
from pathlib import Path
from typing import Any, NamedTuple

import aiohttp

from core.config import WHISPER_DIR, settings, tool
from utils.http import http_session, is_public_http_url
from utils.media_probe import normalize_persian, probe_media
from utils.model_lifecycle import model_lifecycle
from utils.job_queue import checkpoint, run_blocking, run_cmd
from utils.proc import CommandError

NAME = "voice_to_text"
MAX_AUDIO_SECONDS = 1200  # 20-minute smooth local CPU safety guard
_GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
_GROQ_MAX_BYTES = 25_000_000
_FAST_PATH_SECONDS = 7.0

LANG_AUTO = "🌐 خودکار"
LANG_FA = "🇮🇷 فارسی"
LANG_EN = "🇬🇧 انگلیسی"
LANG_CODES: dict[str, str | None] = {LANG_AUTO: None, LANG_FA: "fa", LANG_EN: "en"}
LANG_NAMES: dict[str, str] = {
    "fa": "فارسی", "en": "انگلیسی", "ar": "عربی", "tr": "ترکی",
    "de": "آلمانی", "fr": "فرانسوی", "ru": "روسی", "es": "اسپانیایی",
}

# Voice-to-Audio output formats
AFMT_MP3 = "🎵 MP3 (محبوب و سازگار)"
AFMT_M4A = "🎧 M4A (کیفیت بالا، کم‌حجم)"
AFMT_WAV = "🎼 WAV (بدون افت کیفیت)"
AFMT_FLAC = "💿 FLAC (بی‌افت و فشرده)"
AUDIO_FORMAT_MAP: dict[str, str] = {
    AFMT_MP3: "mp3",
    AFMT_M4A: "m4a",
    AFMT_WAV: "wav",
    AFMT_FLAC: "flac",
}
AUDIO_FORMAT_LABELS: dict[str, str] = {v: k for k, v in AUDIO_FORMAT_MAP.items()}

# Gentle VAD parameters (Silero VAD ONNX built into faster-whisper) preserving soft starts, endings & pauses
GENTLE_VAD_PARAMS: dict[str, Any] = {
    "threshold": 0.35,
    "min_speech_duration_ms": 150,
    "min_silence_duration_ms": 700,
    "speech_pad_ms": 500,
}

log = logging.getLogger("chanteh.voice_to_text")

_model: Any = None
_model_lock = threading.Lock()


def is_model_loaded() -> bool:
    return _model is not None


def unload_model() -> bool:
    """A long transcription is still active even if its initial touch has expired."""
    global _model
    if not _model_lock.acquire(blocking=False):
        return False
    try:
        if _model is None:
            return False
        _model = None
        model_lifecycle.mark_unloaded("whisper")
        gc.collect()
        return True
    finally:
        _model_lock.release()


model_lifecycle.register("whisper", unload_model)


def format_lang(code: str) -> str:
    name = LANG_NAMES.get((code or "").lower())
    return f"{name} ({code})" if name else (code or "نامشخص")


def format_mmss(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    m, sec = divmod(s, 60)
    return f"{m:02d}:{sec:02d}"


def format_srt_time(seconds: float) -> str:
    """Format seconds into exact SubRip timestamp `HH:MM:SS,mmm`."""
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _find_local_whisper_snapshot(model_name: str) -> Path | None:
    """Locate an already-downloaded faster-whisper snapshot on disk so we never hit HuggingFace unnecessarily."""
    direct = WHISPER_DIR / model_name
    def ready(path: Path) -> bool:
        # Without tokenizer.json faster-whisper tries to resolve a tokenizer online.
        return all((path / f).is_file() for f in ("model.bin", "config.json", "tokenizer.json"))

    if ready(direct):
        return direct
    repo_dir = WHISPER_DIR / f"models--Systran--faster-whisper-{model_name}" / "snapshots"
    if repo_dir.is_dir():
        for snap in sorted(repo_dir.iterdir(), reverse=True):
            if ready(snap):
                return snap
    return None


def get_model():
    """Load and cache faster-whisper int8 model inside ./models/whisper (6 GB RAM CPU-tuned, local-first)."""
    global _model
    if _model is None:
        evict = getattr(model_lifecycle, "evict_others", None)
        if evict:
            evict("whisper")
        from faster_whisper import WhisperModel

        WHISPER_DIR.mkdir(parents=True, exist_ok=True)
        threads = max(1, min(4, getattr(settings, "ai_cpu_threads", 4)))
        model_name = settings.whisper_model or "small"
        snap = _find_local_whisper_snapshot(model_name)
        if snap is None:
            snap = _find_local_whisper_snapshot("small" if model_name == "base" else "base")
        if snap is not None:
            _model = WhisperModel(
                str(snap),
                device="cpu",
                compute_type="int8",
                cpu_threads=threads,
                num_workers=1,
                local_files_only=True,
            )
        else:
            _model = WhisperModel(
                model_name,
                device="cpu",
                compute_type="int8",
                cpu_threads=threads,
                num_workers=1,
                download_root=str(WHISPER_DIR),
            )
    model_lifecycle.touch("whisper")
    return _model


async def download_audio_from_link(url: str, workdir: Path) -> Path:
    """Download/extract audio from ANY public social, video, podcast, or direct audio URL (SSRF-safe)."""
    from modules.downloader import service as dl_service
    from modules.file_fetcher import service as ff_service

    clean_url = (url or "").strip()
    if not is_public_http_url(clean_url):
        raise ValueError("private_or_invalid_url")

    dl_dir = workdir / "link_dl"
    dl_dir.mkdir(parents=True, exist_ok=True)

    platform = dl_service.detect_platform(clean_url)
    if platform:
        files = await dl_service.download(clean_url, platform, "mp3", dl_dir)
        if files and files[0].exists():
            return files[0]

    try:
        yt_files = await dl_service.download_with_ytdlp(clean_url, dl_dir / "yt", "mp3", timeout=150)
        if yt_files and yt_files[0].exists():
            return yt_files[0]
    except Exception:
        pass

    fpath = await ff_service.download_file(clean_url, dl_dir / "direct")
    if fpath and fpath.exists():
        return fpath
    raise RuntimeError("no audio stream found at link")


async def prepare_audio(src: Path, outdir: Path) -> Path:
    """Convert any voice/audio/video/video_note into 16kHz mono WAV with gentle denoise & loudness normalization."""
    outdir.mkdir(parents=True, exist_ok=True)
    wav = outdir / "audio.wav"
    base = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(settings.ffmpeg_threads),
            "-i", str(src), "-map", "0:a:0", "-map_metadata", "-1", "-t", str(MAX_AUDIO_SECONDS + 1)]
    # Downmix before filtering. Mild attenuation retains soft consonants for the VAD.
    filters = (
        "aformat=sample_rates=16000:channel_layouts=mono,highpass=f=70,afftdn=nr=6:nf=-45:tn=1,dynaudnorm=f=150:g=11:p=0.9",
        "highpass=f=70,dynaudnorm=f=150:g=11:p=0.9",
        None,
    )
    last_exc: Exception | None = None
    for af in filters:
        args = [*base, *(["-af", af] if af else []), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)]
        try:
            await run_cmd(args, timeout=300)
            duration = _wav_duration(wav)
            if duration > MAX_AUDIO_SECONDS:
                raise ValueError(f"audio_too_long:{int(duration)}")
            if duration > 0:
                return wav
        except CommandError as exc:
            last_exc = exc
            continue
    if last_exc:
        raise last_exc
    raise RuntimeError("empty audio track")


async def convert_voice_to_audio(src: Path, outdir: Path, fmt: str = "mp3") -> tuple[Path, float]:
    """Convert a Telegram voice note / audio / video / video_note into a clean, loudness-normalized playable audio file."""
    code = (fmt or "mp3").lower()
    if code not in AUDIO_FORMAT_LABELS:
        raise ValueError(f"unsupported_audio_fmt:{code}")
    info = await run_blocking(probe_media, src)
    if info is not None and not info.has_audio:
        raise ValueError("no_audio_stream")
    if info is not None and info.duration > MAX_AUDIO_SECONDS:
        raise ValueError(f"audio_too_long:{int(info.duration)}")

    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / f"{src.stem}.{code}"
    codec_args = {
        "mp3": ["-codec:a", "libmp3lame", "-b:a", "192k"],
        "m4a": ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"],
        "wav": ["-c:a", "pcm_s16le"],
        "flac": ["-c:a", "flac"],
    }[code]
    base = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-threads", str(settings.ffmpeg_threads), "-i", str(src)]
    try:
        await run_cmd([*base, "-vn", "-af", "highpass=f=60,dynaudnorm=f=150:g=11:p=0.9", "-ar", "44100", *codec_args, str(out)], timeout=300)
    except CommandError:
        await run_cmd([*base, "-vn", "-ar", "44100", *codec_args, str(out)], timeout=300)
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("empty audio output")
    out_info = await run_blocking(probe_media, out)
    dur = out_info.duration if out_info else (info.duration if info else 0.0)
    return out, dur


def _wav_duration(wav_path: Path) -> float:
    try:
        with wave.open(str(wav_path), "rb") as w:
            rate = w.getframerate()
            return w.getnframes() / rate if rate else 0.0
    except Exception:
        return 0.0


def _join_segments(segments: list[Any], *, paragraph_breaks: bool = True) -> tuple[str, float, float]:
    """Join segments cleanly (``>=1.2s`` -> ``\\n``; optional ``>=2.5s`` or ``>=1.8s`` after sentence end -> ``\\n\\n``)."""
    parts: list[str] = []
    prev_end: float | None = None
    prev_text = ""
    covered = 0.0
    last_end = 0.0
    for seg in segments:
        txt = (getattr(seg, "text", None) or "").strip()
        if not txt:
            continue
        start = getattr(seg, "start", None)
        end = getattr(seg, "end", None)
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            if end > start:
                covered += float(end - start)
            last_end = max(last_end, float(end))
            if parts and prev_end is not None:
                gap = float(start) - prev_end
                if paragraph_breaks and (gap >= 2.5 or (gap >= 1.8 and re.search(r"[.!؟…]$", prev_text))):
                    parts.append("\n\n" + txt)
                elif gap >= 1.2:
                    parts.append("\n" + txt)
                else:
                    parts.append(" " + txt)
            else:
                parts.append((" " if parts else "") + txt)
            prev_end = float(end)
        else:
            parts.append((" " if parts else "") + txt)
        prev_text = txt
    return "".join(parts).strip(), covered, last_end


def format_timestamped_segments(segments: list[Any], persian: bool = False) -> str:
    """Format Whisper segments with clean `[MM:SS - MM:SS]` timestamps for export."""
    lines: list[str] = []
    for seg in segments:
        txt = (getattr(seg, "text", None) or "").strip()
        if not txt:
            continue
        if persian:
            txt = normalize_persian(txt)
        start = getattr(seg, "start", None)
        end = getattr(seg, "end", None)
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            lines.append(f"[{format_mmss(float(start))} - {format_mmss(float(end))}] {txt}")
        else:
            lines.append(txt)
    return "\n".join(lines).strip()


def format_srt_segments(segments: list[Any], *, persian: bool = False, fallback_text: str = "") -> str:
    """Build a genuine, standards-compliant SubRip (`.srt`) subtitle document from Whisper segments."""
    blocks: list[str] = []
    idx = 0
    for seg in segments:
        txt = (getattr(seg, "text", None) or "").strip()
        if not txt:
            continue
        if persian:
            txt = normalize_persian(txt)
        start = getattr(seg, "start", None)
        end = getattr(seg, "end", None)
        s_val = float(start) if isinstance(start, (int, float)) else idx * 4.0
        e_val = float(end) if isinstance(end, (int, float)) and float(end) > s_val else s_val + 3.5
        idx += 1
        blocks.append(f"{idx}\n{format_srt_time(s_val)} --> {format_srt_time(e_val)}\n{txt}")
    if blocks:
        return "\n\n".join(blocks) + "\n"
    # Graceful fallback when only plain text is available
    clean = (fallback_text or "").strip()
    if not clean:
        return ""
    raw_lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    for i, ln in enumerate(raw_lines):
        if persian:
            ln = normalize_persian(ln)
        s_val = i * 4.0
        e_val = s_val + 3.8
        blocks.append(f"{i + 1}\n{format_srt_time(s_val)} --> {format_srt_time(e_val)}\n{ln}")
    return "\n\n".join(blocks) + "\n"


# ---------- Real Document Exporters (.docx & .pdf with Persian RTL + English LTR support) ----------

def _has_persian(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", text or ""))


def _set_docx_paragraph_rtl(paragraph) -> None:
    """Apply native OOXML `<w:bidi/>` RTL flag so Persian paragraphs align and flow properly in MS Word & LibreOffice."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement

    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    pPr = paragraph._p.get_or_add_pPr()
    if pPr.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}bidi") is None:
        pPr.append(OxmlElement("w:bidi"))


def export_docx(
    text: str,
    out_path: Path,
    *,
    title: str = "متن استخراج‌شده از صوت",
    lang_label: str = "",
    is_persian: bool | None = None,
) -> Path:
    """Generate a clean, RTL/LTR-aware Word document (`.docx`) from a transcript."""
    from docx import Document
    from docx.shared import Pt, RGBColor

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rtl = _has_persian(text) if is_persian is None else is_persian
    doc = Document()

    normal = doc.styles["Normal"]
    normal.font.name = "Tahoma" if rtl else "Calibri"
    normal.font.size = Pt(11.5)

    h = doc.add_heading(title or "Transcript", level=1)
    if rtl or _has_persian(title):
        _set_docx_paragraph_rtl(h)

    if lang_label:
        meta_p = doc.add_paragraph()
        r = meta_p.add_run(f"زبان تشخیص‌داده‌شده: {lang_label}" if rtl else f"Detected Language: {lang_label}")
        r.font.size = Pt(9.5)
        r.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        if rtl:
            _set_docx_paragraph_rtl(meta_p)

    for line in (text or "").splitlines():
        clean = line.strip()
        if not clean:
            continue
        p = doc.add_paragraph(clean)
        p.paragraph_format.space_after = Pt(6)
        if _has_persian(clean) or rtl:
            _set_docx_paragraph_rtl(p)

    foot = doc.add_paragraph()
    rf = foot.add_run("استخراج‌شده توسط ربات چنته (@ChantehTools_bot)")
    rf.font.size = Pt(8.5)
    rf.font.color.rgb = RGBColor(0x88, 0x88, 0x88)
    _set_docx_paragraph_rtl(foot)

    doc.save(str(out_path))
    return out_path


def _find_persian_ttf() -> tuple[Path, str] | None:
    """Locate a Persian/Arabic-capable TrueType font across Windows & Linux VPS."""
    candidates = (
        Path("C:/Windows/Fonts/tahoma.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf"),
        Path("/usr/share/fonts/truetype/vazir/Vazir.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf"),
    )
    for fp in candidates:
        if fp.is_file():
            return fp.parent, fp.name
    return None


def export_pdf(
    text: str,
    out_path: Path,
    *,
    title: str = "متن استخراج‌شده از صوت",
    lang_label: str = "",
    is_persian: bool | None = None,
) -> Path:
    """Generate a crisp, multi-page, selectable UTF-8 RTL/LTR PDF via PyMuPDF HarfBuzz Story + font subsetting."""
    import pymupdf as fitz

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rtl = _has_persian(text) if is_persian is None else is_persian
    direction = "rtl" if rtl else "ltr"
    align = "right" if rtl else "left"

    font_found = _find_persian_ttf()
    archive = fitz.Archive(str(font_found[0])) if font_found else None
    font_face = (
        f'@font-face {{ font-family: "ChantehDoc"; src: url("{font_found[1]}"); }}\n'
        if font_found
        else ""
    )
    css = (
        f"{font_face}"
        f'body {{ font-family: "ChantehDoc", sans-serif; font-size: 11.5pt; line-height: 1.85; color: #1d2433; text-align: {align}; }}\n'
        "h2 { font-size: 14.5pt; color: #0f172a; border-bottom: 1px solid #cbd5e1; padding-bottom: 6px; margin-bottom: 10px; }\n"
        ".meta { font-size: 9.5pt; color: #475569; margin-bottom: 14px; }\n"
        "p { margin: 0 0 8px 0; }\n"
        ".foot { font-size: 8.5pt; color: #64748b; margin-top: 18px; border-top: 1px solid #e2e8f0; padding-top: 6px; }\n"
    )

    paras = "".join(
        f"<p>{html.escape(ln.strip())}</p>"
        for ln in (text or "").splitlines()
        if ln.strip()
    )
    meta_html = (
        f'<div class="meta">{"زبان: " if rtl else "Language: "}{html.escape(lang_label)}</div>'
        if lang_label
        else ""
    )
    doc_html = (
        f'<html><body dir="{direction}">'
        f"<h2>{html.escape(title or 'Transcript')}</h2>"
        f"{meta_html}"
        f"{paras}"
        '<div class="foot" dir="rtl">تهیه‌شده توسط ربات چنته (@ChantehTools_bot)</div>'
        "</body></html>"
    )

    raw_tmp = out_path.with_name(f"{out_path.stem}_raw.pdf")
    story = fitz.Story(html=doc_html, user_css=css, archive=archive)
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (44, 44, -44, -44)
    writer = None
    dev = None
    try:
        with fitz.DocumentWriter(str(raw_tmp)) as writer:
            more = 1
            while more:
                dev = writer.begin_page(mediabox)
                more, _ = story.place(where)
                story.draw(dev)
                writer.end_page()
                dev = None
    except Exception:
        dev = None
        writer = None
        raw_tmp.unlink(missing_ok=True)
        raise
    finally:
        dev = None
        writer = None
        del story

    # Subset embedded fonts & deflate streams so the output PDF stays super lightweight (~20-50 KB!)
    try:
        with fitz.open(str(raw_tmp)) as doc:
            try:
                doc.subset_fonts()
            except Exception:
                pass
            doc.save(str(out_path), garbage=4, deflate=True)
        raw_tmp.unlink(missing_ok=True)
    except Exception:
        shutil.move(str(raw_tmp), str(out_path))
    return out_path


# ---------- Whisper Inference Core ----------

def _looks_repetitive(text: str) -> bool:
    """Detect obvious Whisper hallucination loops (same 2-5 word phrase repeated >=5 times)."""
    words = re.findall(r"\S+", text)
    if len(words) < 10:
        return False
    for n in (2, 3, 4, 5):
        if len(words) < n * 5:
            continue
        for offset in range(n):
            streak = 1
            for i in range(offset + n, len(words) - n + 1, n):
                if words[i:i + n] == words[i - n:i]:
                    streak += 1
                    if streak >= 5:
                        return True
                else:
                    streak = 1
    return False


def _load_wav_float32(wav_path: Path):
    """Read our FFmpeg-prepared 16kHz mono 16-bit PCM WAV directly into float32 numpy array."""
    import numpy as np

    with wave.open(str(wav_path), "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != 16000:
            return str(wav_path)
        frames = w.readframes(w.getnframes())
    if not frames:
        return np.zeros(0, dtype=np.float32)
    audio = np.frombuffer(frames, dtype="<i2").astype(np.float32)
    audio *= 1.0 / 32768.0
    return audio


def _call_transcribe(
    model: Any,
    wav_path: Path,
    language: str | None,
    vad_filter: bool,
    *,
    use_gtcrn: bool = True,
    precleaned_wav: Path | None = None,
) -> tuple[list[Any], Any]:
    """Call model.transcribe with 6 GB RAM CPU-tuned, Persian/English-optimized options."""
    kwargs: dict[str, Any] = {"language": language, "vad_filter": vad_filter}
    try:
        params = inspect.signature(model.transcribe).parameters
    except (TypeError, ValueError):
        params = {}
    if "condition_on_previous_text" in params:
        kwargs["condition_on_previous_text"] = False
    if "beam_size" in params:
        kwargs["beam_size"] = 1 if settings.ai_cpu_threads <= 2 else 2
    if "no_speech_threshold" in params:
        kwargs["no_speech_threshold"] = 0.6
    if "compression_ratio_threshold" in params:
        kwargs["compression_ratio_threshold"] = 2.4
    if vad_filter and "vad_parameters" in params:
        kwargs["vad_parameters"] = GENTLE_VAD_PARAMS

    is_real_whisper = hasattr(model, "feature_extractor") or type(model).__name__ == "WhisperModel"
    target_wav = wav_path
    if is_real_whisper and precleaned_wav is not None and precleaned_wav.is_file():
        target_wav = precleaned_wav
    elif is_real_whisper and use_gtcrn:
        try:
            from modules.noise_cancelling import service as nc_service

            cleaned = wav_path.with_name(f"{wav_path.stem}_gtcrn.wav")
            if nc_service.denoise_wav_gtcrn_fast(wav_path, cleaned):
                target_wav = cleaned
        except Exception as exc:
            log.warning("Speech pre-clean failed; using original audio: %s", exc)
            target_wav = wav_path
    audio_input: Any = _load_wav_float32(target_wav) if is_real_whisper else str(wav_path)
    segments, info = model.transcribe(audio_input, **kwargs)
    collected = []
    for segment in segments:
        checkpoint()
        collected.append(segment)
    return collected, info


# ---------- Zero-LLM Conservative Persian SmartTextFormatter (<0.5 ms, pure compiled regexes) ----------

_FA_BOUNDARY_L = r"(?:(?<=^)|(?<=[\s(\[«\"'،؛؟.!:\u200c]))"
_FA_BOUNDARY_R = r"(?=$|[\s)\]»\"'،؛؟.!:\u200c])"
_PROTECTED_TOKEN_RE = re.compile(
    r"(https?://\S+|www\.\S+|\[\d{1,2}:\d{2}(?:\s*-\s*\d{1,2}:\d{2})?\]|\b\d{1,2}:\d{2}(?::\d{2})?\b|\b\d+\.\d+\b)"
)
_FA_MI_RE = re.compile(_FA_BOUNDARY_L + r"(ن?می)[ \t]+([آ-ی]{2,})" + _FA_BOUNDARY_R)
_FA_HA_RE = re.compile(_FA_BOUNDARY_L + r"([آ-ی]{2,})[ \t]+(های(?:م|ت|ش|مان|تان|شان|ی)?|ها)" + _FA_BOUNDARY_R)
_FA_TAR_RE = re.compile(_FA_BOUNDARY_L + r"([آ-ی]{2,})[ \t]+(ترین|تر)" + _FA_BOUNDARY_R)
_FA_PUNCT_NORM_RE = re.compile(r"([آ-غف-يپچژگکی])[ \t]*([,;?])")
_FA_DUP_PUNCT_RE = re.compile(r"([؟،؛!])\1+")
_FA_SPACE_BEFORE_PUNCT_RE = re.compile(r"[ \t]+([،؛؟.!:])")
_FA_SPACE_AFTER_PUNCT_RE = re.compile(r"([،؛؟.!:])(?=[^\s،؛؟.!:)\]»\"'0-9])")
_FA_FILLER_DROP_RE = re.compile(_FA_BOUNDARY_L + r"(?:اِم+|اِه+|هوم+|آمم+)" + _FA_BOUNDARY_R)
_FA_FILLER_DUP_RE = re.compile(
    _FA_BOUNDARY_L + r"(مثلاً|مثلا|یعنی|خب|اِ|آه)(?:[ \t]+\1)+" + _FA_BOUNDARY_R
)
_FA_TRIPLE_WORD_RE = re.compile(
    _FA_BOUNDARY_L + r"([آ-ی]{2,})(?:[ \t]+\1){2,}" + _FA_BOUNDARY_R
)

_FA_MI_SKIP_NEXT = frozenset({"و", "یا", "از", "در", "به", "با", "که", "تا", "را", "هم", "این", "آن", "یک", "نه", "چی", "که"})
_FA_PREPOSITIONS = frozenset({"به", "نه", "که", "تا", "یا", "با", "از", "در", "بر", "را", "چه", "هم", "اگر", "برای", "سلام", "بگو", "گفت"})
_FA_HA_BAD_COMPOUNDS = frozenset({"بها", "رها", "تنها"})
_FA_REDUPLICATIVES = frozenset({"آرام", "کم", "تک", "دونه", "دانه", "یواش", "آهسته", "یکی", "پشت", "ریز", "تند", "سریع"})


def format_persian_transcript(text: str, *, clean_stutters: bool = True) -> str:
    """Zero-LLM conservative Persian formatter: ZWNJ, punctuation spacing, and stutter/filler dedup.

    Never alters ``utils/media_probe.py:normalize_persian()``. Always run ``_looks_repetitive()``
    on raw transcript text BEFORE invoking with ``clean_stutters=True``.
    """
    if not text:
        return ""
    out = normalize_persian(text)

    # Temporarily mask URLs, decimals, clock times, and [MM:SS] tags so punctuation rules skip them.
    protected: list[str] = []

    def _mask(match: re.Match[str]) -> str:
        idx = len(protected)
        protected.append(match.group(0))
        return f"\x00P{idx}\x00"

    out = _PROTECTED_TOKEN_RE.sub(_mask, out)

    # Normalize ASCII punctuation after Persian letters and collapse repeated Persian punctuation.
    out = _FA_PUNCT_NORM_RE.sub(lambda m: m[1] + {",": "،", ";": "؛", "?": "؟"}[m[2]], out)
    out = _FA_DUP_PUNCT_RE.sub(r"\1", out)
    out = _FA_SPACE_BEFORE_PUNCT_RE.sub(r"\1", out)
    out = _FA_SPACE_AFTER_PUNCT_RE.sub(r"\1 ", out)

    # Conservative ZWNJ rules (skipping prepositions and excluded words like بها/رها/تنها).
    out = _FA_MI_RE.sub(
        lambda m: m[0] if m[2] in _FA_MI_SKIP_NEXT else f"{m[1]}\u200c{m[2]}",
        out,
    )
    out = _FA_HA_RE.sub(
        lambda m: (
            m[0]
            if (m[1] in _FA_PREPOSITIONS or m[1] in _FA_HA_BAD_COMPOUNDS or (m[1] + m[2]) in _FA_HA_BAD_COMPOUNDS)
            else f"{m[1]}\u200c{m[2]}"
        ),
        out,
    )
    out = _FA_TAR_RE.sub(
        lambda m: m[0] if m[1] in _FA_PREPOSITIONS else f"{m[1]}\u200c{m[2]}",
        out,
    )

    if clean_stutters:
        # Preserve pure hesitation-only strings so we never blank out a legitimate short utterance.
        without_fillers = _FA_FILLER_DROP_RE.sub("", out)
        if without_fillers.strip():
            out = without_fillers
        out = _FA_FILLER_DUP_RE.sub(r"\1", out)
        out = _FA_TRIPLE_WORD_RE.sub(
            lambda m: m[0] if m[1] in _FA_REDUPLICATIVES else m[1],
            out,
        )

    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    for idx, tok in enumerate(protected):
        out = out.replace(f"\x00P{idx}\x00", tok)
    return out


_HALLUCINATION_TAILS = frozenset({
    "ممنون از تماشای شما", "ممنون از تماشای شما.", "متشکرم از تماشای شما",
    "زیرنویس فارسی", "thank you for watching.", "thank you for watching",
    "thanks for watching!", "thanks for watching.", "subscribe to our channel.",
})


def _strip_hallucination_tails(text: str) -> str:
    """Remove well-known standalone Whisper silent-tail boilerplate lines without harming real speech."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    while len(lines) > 1 and lines[-1].strip().lower() in _HALLUCINATION_TAILS:
        lines.pop()
    return "\n".join(lines).strip()


class _Segment(NamedTuple):
    start: float | None
    end: float | None
    text: str


def _raw_segments_text(segments: list[Any]) -> str:
    """Return raw concatenated segment text before stutter/filler cleanup (for repetition checks)."""
    return " ".join((getattr(seg, "text", None) or "").strip() for seg in segments if (getattr(seg, "text", None) or "").strip())


def _transcript(segments: list[Any], language: str, duration: float, *, punctuate: bool = False) -> dict[str, Any]:
    """Keep chat text, timed text and subtitles on the same normalized/formatted segments."""
    raw_all = _raw_segments_text(segments)
    cleaned: list[_Segment] = []
    for seg in segments:
        text = (getattr(seg, "text", None) or "").strip()
        if not text:
            continue
        if language == "fa" or _has_persian(text):
            text = format_persian_transcript(text, clean_stutters=True)
        if text:
            cleaned.append(_Segment(getattr(seg, "start", None), getattr(seg, "end", None), text))
    while len(cleaned) > 1 and cleaned[-1].text.lower() in _HALLUCINATION_TAILS:
        cleaned.pop()
    if punctuate:
        for i, seg in enumerate(cleaned):
            if (
                seg.end is not None
                and (i == len(cleaned) - 1 or (cleaned[i + 1].start is not None and cleaned[i + 1].start - seg.end >= 1.2))
                and re.search(r"[آ-غف-يپچژگکی]$", seg.text)
            ):
                cleaned[i] = seg._replace(text=seg.text + ".")
    text, _, _ = _join_segments(cleaned, paragraph_breaks=True)
    # Strip trailing hallucination lines while preserving intentional \n\n paragraph breaks.
    tail_lines = text.splitlines()
    while len([ln for ln in tail_lines if ln.strip()]) > 1:
        while tail_lines and not tail_lines[-1].strip():
            tail_lines.pop()
        if tail_lines and tail_lines[-1].strip().lower() in _HALLUCINATION_TAILS:
            tail_lines.pop()
            continue
        break
    final_text = "\n".join(tail_lines).strip()
    return {
        "text": final_text, "language": language, "duration": duration,
        "ts_text": format_timestamped_segments(cleaned), "srt_text": format_srt_segments(cleaned),
        "_raw_text": raw_all,
    }


def _groq_transcript(payload: dict, duration: float) -> dict[str, Any] | None:
    """Reject incomplete/implausible responses so timing is never fabricated for exports."""
    if not isinstance(payload, dict) or not isinstance(payload.get("segments"), list):
        return None
    segments = []
    for row in payload["segments"]:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str):
            return None
        start, end = row.get("start"), row.get("end")
        if not all(isinstance(t, (int, float)) and math.isfinite(t) for t in (start, end)):
            return None
        if not 0 <= start < min(end, duration) or end > duration + 1 or (segments and start < segments[-1].start):
            return None
        if row.get("no_speech_prob", 0) > 0.6 and row.get("avg_logprob", -2) < -1:
            return None
        segments.append(_Segment(start, min(end, duration), row["text"]))
    raw_text = _raw_segments_text(segments)
    if _looks_repetitive(raw_text):
        return None
    result = _transcript(segments, "fa", duration, punctuate=True)
    result.pop("_raw_text", None)
    if not re.search(r"[آ-غف-يپچژگکی]", result["text"]) or _looks_repetitive(result["text"]):
        return None
    return result


async def _groq_persian(wav: Path, key: str) -> dict[str, Any] | None:
    form = aiohttp.FormData()
    form.add_field("model", "whisper-large-v3-turbo")
    form.add_field("language", "fa")
    form.add_field("temperature", "0")
    form.add_field("response_format", "verbose_json")
    form.add_field("timestamp_granularities[]", "segment")
    headers = {"Authorization": f"Bearer {key}"}
    async with http_session(_GROQ_URL, settings.proxy_url, headers=headers) as (session, proxy):
        with wav.open("rb") as audio:
            form.add_field("file", audio, filename="speech.wav", content_type="audio/wav")
            async with session.post(_GROQ_URL, data=form, proxy=proxy, allow_redirects=False) as response:
                if response.status != 200:
                    log.info("Groq STT HTTP %s, using local Whisper", response.status)
                    return None
                return _groq_transcript(await response.json(), _wav_duration(wav))


def _transcribe_rich_blocking(wav_path: Path, language: str | None) -> dict[str, Any]:
    # Pre-clean via tiny GTCRN BEFORE acquiring _model_lock / loading Whisper to prevent self-eviction.
    precleaned_wav: Path | None = None
    if language != "fa":
        try:
            from modules.noise_cancelling import service as nc_service

            cleaned = wav_path.with_name(f"{wav_path.stem}_gtcrn.wav")
            if nc_service.denoise_wav_gtcrn_fast(wav_path, cleaned):
                precleaned_wav = cleaned
        except Exception as exc:
            log.warning("Speech pre-clean failed; using original audio: %s", exc)

    # Non-reentrant lock prevents any unload during a long decode or idle sweep.
    with _model_lock:
        checkpoint()
        model = get_model()
        with model_lifecycle.use_model("whisper"):
            res = _decode_whisper(model, wav_path, language, precleaned_wav=precleaned_wav)
            res.pop("_raw_text", None)
            return res


def _decode_whisper(
    model: Any,
    wav_path: Path,
    language: str | None,
    *,
    precleaned_wav: Path | None = None,
) -> dict[str, Any]:
    duration = _wav_duration(wav_path)

    # Avoid stacking neural suppression on quiet Persian speech before detecting it.
    segs_vad, info = _call_transcribe(
        model,
        wav_path,
        language,
        vad_filter=True,
        use_gtcrn=language != "fa",
        precleaned_wav=precleaned_wav,
    )
    text_vad, covered_vad, last_end = _join_segments(segs_vad, paragraph_breaks=False)
    info_dur = getattr(info, "duration", None)
    audio_dur = float(info_dur) if isinstance(info_dur, (int, float)) and info_dur > 0 else duration

    # A decoder forced onto non-speech invents words, including conditioning prompts.
    # Trust the real VAD's explicit zero-speech result. A raw pass can recover quiet
    # speech only when VAD found speech (or an adapter has no VAD duration field).
    speech_duration = getattr(info, "duration_after_vad", None)
    confirmed_no_speech = isinstance(speech_duration, (int, float)) and speech_duration <= 0
    if confirmed_no_speech:
        return {"text": "", "language": getattr(info, "language", None) or language or "unknown",
                "ts_text": "", "srt_text": "", "duration": audio_dur}
    repeating = _looks_repetitive(text_vad)
    need_full_pass = not text_vad or repeating
    if not need_full_pass and audio_dur >= 4.0 and last_end > 0:
        tail_missing = (audio_dur - last_end) >= 4.0
        low_coverage = audio_dur <= 120.0 and (covered_vad / audio_dur) < 0.35
        if tail_missing or low_coverage:
            need_full_pass = True

    chosen_segs = segs_vad
    if need_full_pass:
        # For a noisy Persian clip with confirmed speech, try GTCRN with VAD still enabled.
        retry_clean = language == "fa" and speech_duration is not None
        segs_full, info_full = _call_transcribe(model, wav_path, language, vad_filter=retry_clean, use_gtcrn=retry_clean)
        text_full, _, _ = _join_segments(segs_full, paragraph_breaks=False)
        if text_full and not _looks_repetitive(text_full) and (repeating or len(text_full) > len(text_vad) * 1.15):
            info, chosen_segs = info_full, segs_full

    detected = getattr(info, "language", None) or (language or "unknown")
    return _transcript(chosen_segs, detected, audio_dur)


def _transcribe_blocking(wav_path: Path, language: str | None) -> tuple[str, str]:
    res = _transcribe_rich_blocking(wav_path, language)
    return res["text"], res["language"]


async def _prepare_and_validate(src: Path, workdir: Path) -> Path:
    info = await run_blocking(probe_media, src)
    if info is not None and not info.has_audio:
        raise ValueError("no_audio_stream")
    if info is not None and info.duration > MAX_AUDIO_SECONDS:
        raise ValueError(f"audio_too_long:{int(info.duration)}")
    return await prepare_audio(src, workdir)


async def transcribe(src: Path, workdir: Path, language: str | None = None) -> tuple[str, str]:
    """Return plain text and the detected language."""
    result = await transcribe_rich(src, workdir, language)
    return result["text"], result["language"]


async def transcribe_detailed(src: Path, workdir: Path, language: str | None = None) -> tuple[str, str, str, float]:
    """Full transcription returning `(plain_text, detected_lang, timestamped_text, duration_sec)`."""
    result = await transcribe_rich(src, workdir, language)
    return result["text"], result["language"], result["ts_text"], result["duration"]


def _try_tinyasr_blocking(wav_path: Path, language: str | None) -> dict[str, Any] | None:
    """Run TinyASR directly on raw 16 kHz mono WAV (skipping GTCRN); return None to fall back to Whisper."""
    try:
        from engines import stt_tinyasr

        if not stt_tinyasr.is_available():
            return None
        audio = _load_wav_float32(wav_path)
        if isinstance(audio, str):
            return None
        checkpoint()
        res = stt_tinyasr.transcribe_audio(audio, language=language, beam=2)
        if res is None:
            return None
        segments, detected = res
        duration = _wav_duration(wav_path)
        raw_text = _raw_segments_text(segments)
        # CRITICAL: Check repetition on RAW text BEFORE SmartTextFormatter stutter cleanup!
        if _looks_repetitive(raw_text):
            log.info("TinyASR raw output looked repetitive; falling back to Whisper")
            return None
        transcript = _transcript(segments, detected, duration)
        transcript.pop("_raw_text", None)
        text = transcript["text"]
        if _looks_repetitive(text):
            log.info("TinyASR output looked repetitive; falling back to Whisper")
            return None
        if not text and getattr(audio, "size", 0) >= 8000:
            import numpy as np

            rms = float(np.sqrt(np.mean(audio * audio)))
            if rms >= 0.008:
                log.info("TinyASR returned empty text on non-silent audio (rms=%.4f); falling back to Whisper", rms)
                return None
        return transcript
    except Exception as exc:
        log.warning("TinyASR failed (%s); falling back to Whisper", exc)
        return None


async def transcribe_rich(src: Path, workdir: Path, language: str | None = None) -> dict[str, Any]:
    """Rich transcription returning `text`, `language`, `ts_text`, `srt_text`, and `duration`."""
    wav = await _prepare_and_validate(src, workdir)
    key = settings.groq_api_key
    if language == "fa" and key and wav.stat().st_size < _GROQ_MAX_BYTES:
        # Start the 7 s cloud fast-path budget AFTER FFmpeg WAV prep finishes.
        deadline = asyncio.get_running_loop().time() + _FAST_PATH_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                result = await _groq_persian(wav, key)
                if result:
                    return result
        except (aiohttp.ClientError, OSError, ValueError, TypeError, OverflowError) as exc:
            # Never log request headers, provider response text or user audio.
            log.info("Groq STT unavailable (%s), using local Whisper", type(exc).__name__)
    tiny_result = await run_blocking(_try_tinyasr_blocking, wav, language)
    if tiny_result is not None:
        return tiny_result
    return await run_blocking(_transcribe_rich_blocking, wav, language)

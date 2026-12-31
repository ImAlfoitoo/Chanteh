"""Native Rust TinyASR (C ABI v10 via ctypes) primary CPU STT adapter.

Runs zero-PyTorch, low-RAM (~120 MiB) streaming file-mode transcription with built-in Silero VAD,
optional TinyPAR paragraph splitting, and optional TinyLID 78-language gating.
Automatically returns ``None`` on any missing binary/model, unsupported language, low LID
confidence, or runtime error so callers seamlessly fall back to ``faster-whisper``.
"""
from __future__ import annotations

import ctypes
import gc
import json
import logging
import os
import re
import shutil
import sys
import threading
from pathlib import Path
from typing import Any, NamedTuple

from core.config import TINYASR_DIR, TOOLS_DIR, settings
from utils.job_queue import checkpoint
from utils.model_lifecycle import model_lifecycle

log = logging.getLogger("chanteh.engines.tinyasr")

EXPECTED_ABI_VERSION = 10
CHUNK_SAMPLES = 160_000  # 10 s at 16 kHz mono float32
LID_MAX_SECONDS = 60.0
TINYLID_MIN_CONFIDENCE = 0.55
_ERR_BUF_SIZE = 512
_MODEL_PRIORITY_DEFAULT = ("en-fa.tzf", "fa.tzf", "en-ru-uk.tzf")
_MODEL_PRIORITY_FA = ("fa.tzf", "en-fa.tzf")
_SENTENCE_END_RE = re.compile(r"[.!?؟…]+$")
_WIN_DLL_HANDLES: list[Any] = []

_REQUIRED_EXPORTS = (
    "tinyasr_version",
    "tinyasr_load_file",
    "tinyasr_file_new",
    "tinyasr_file_push",
    "tinyasr_file_finish",
    "tinyasr_file_next",
    "tinyasr_file_free",
    "tinyasr_free",
    "tinyasr_set_threads",
    "tinyasr_set_para_file",
    "tinylid_load",
    "tinylid_set_vad",
    "tinylid_detect",
    "tinylid_free",
)


class TinyASRSegment(NamedTuple):
    start: float
    end: float
    text: str


_lock = threading.RLock()
_lib: Any = None
_lib_path_loaded: Path | None = None
_lib_fail_key: tuple[str, str, str, int, int] | None = None
_asr_model: Any = None
_lid_model: Any = None
_loaded_model_file: Path | None = None
_loaded_langs: tuple[str, ...] = ()
_loaded_para: bool = False


def _default_lib_name() -> str:
    if os.name == "nt":
        return "tinyasr.dll"
    if sys.platform == "darwin":
        return "libtinyasr.dylib"
    return "libtinyasr.so"


def find_library_path() -> Path | None:
    """Resolve native TinyASR shared library via ``TINYASR_LIB_PATH`` or ``tools/tinyasr/``."""
    env = (os.getenv("TINYASR_LIB_PATH") or "").strip()
    if env:
        candidate = Path(env).expanduser()
        return candidate.resolve() if candidate.is_file() else None
    default = TOOLS_DIR / "tinyasr" / _default_lib_name()
    return default.resolve() if default.is_file() else None


def available_model_files(models_dir: Path | None = None) -> list[Path]:
    """List all non-empty ``*.tzf`` TinyASR model packs staged on disk."""
    base = TINYASR_DIR if models_dir is None else models_dir
    if not base.is_dir():
        return []
    return sorted(p for p in base.glob("*.tzf") if p.is_file() and p.stat().st_size > 0)


def _select_model_path(language: str | None, models_dir: Path | None = None) -> Path | None:
    """Dual-pack router: ``fa`` prefers dedicated ``fa.tzf``; ``en`` or auto (``None``) prefers ``en-fa.tzf``."""
    base = TINYASR_DIR if models_dir is None else models_dir
    if not base.is_dir():
        return None
    norm = (language or "").strip().lower()
    priority = _MODEL_PRIORITY_FA if norm == "fa" else _MODEL_PRIORITY_DEFAULT
    for name in priority:
        p = base / name
        if p.is_file() and p.stat().st_size > 0:
            return p
    tzfs = available_model_files(base)
    return tzfs[0] if tzfs else None


def find_model_paths(models_dir: Path | None = None, *, language: str | None = None) -> dict[str, Path | None]:
    """Discover TinyASR model pack (routed for ``language``), Silero VAD, and optional TinyLID / TinyPAR."""
    base = TINYASR_DIR if models_dir is None else models_dir
    if not base.is_dir():
        return {"asr": None, "vad": None, "lid": None, "para": None}

    asr_path = _select_model_path(language, base)
    vad = base / "silero_vad.onnx"
    lid = base / "tinylid.bin"
    para = base / "tinypar.tpar"
    return {
        "asr": asr_path,
        "vad": vad if vad.is_file() and vad.stat().st_size > 0 else None,
        "lid": lid if lid.is_file() and lid.stat().st_size > 0 else None,
        "para": para if para.is_file() and para.stat().st_size > 0 else None,
    }


def _infer_langs_from_filename(model_path: Path | None) -> tuple[str, ...]:
    if model_path is None:
        return ()
    stem = model_path.stem.lower()
    parts = [p for p in stem.split("-") if re.fullmatch(r"[a-z]{2,3}", p)]
    return tuple(parts)


def _bind_abi(cdll: Any) -> Any:
    """Attach explicit ctypes argtypes/restypes for TinyASR v10 + TinyLID symbols."""
    missing = [name for name in _REQUIRED_EXPORTS if not hasattr(cdll, name)]
    if missing:
        raise RuntimeError(f"TinyASR library missing exports: {', '.join(missing)}")

    cdll.tinyasr_version.argtypes = []
    cdll.tinyasr_version.restype = ctypes.c_uint32

    cdll.tinyasr_load_file.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t]
    cdll.tinyasr_load_file.restype = ctypes.c_void_p

    cdll.tinyasr_set_para_file.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t]
    cdll.tinyasr_set_para_file.restype = ctypes.c_int

    cdll.tinyasr_set_threads.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    cdll.tinyasr_set_threads.restype = None

    if hasattr(cdll, "tinyasr_lang_count"):
        cdll.tinyasr_lang_count.argtypes = [ctypes.c_void_p]
        cdll.tinyasr_lang_count.restype = ctypes.c_uint32

    if hasattr(cdll, "tinyasr_lang"):
        cdll.tinyasr_lang.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cdll.tinyasr_lang.restype = ctypes.c_void_p

    cdll.tinyasr_free.argtypes = [ctypes.c_void_p]
    cdll.tinyasr_free.restype = None

    cdll.tinyasr_file_new.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    cdll.tinyasr_file_new.restype = ctypes.c_void_p

    cdll.tinyasr_file_push.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
    cdll.tinyasr_file_push.restype = None

    cdll.tinyasr_file_finish.argtypes = [ctypes.c_void_p]
    cdll.tinyasr_file_finish.restype = None

    # Use c_void_p so callers copy immediately via ctypes.string_at before the next ABI call.
    cdll.tinyasr_file_next.argtypes = [ctypes.c_void_p]
    cdll.tinyasr_file_next.restype = ctypes.c_void_p

    cdll.tinyasr_file_free.argtypes = [ctypes.c_void_p]
    cdll.tinyasr_file_free.restype = None

    cdll.tinylid_load.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    cdll.tinylid_load.restype = ctypes.c_void_p

    cdll.tinylid_set_vad.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    cdll.tinylid_set_vad.restype = ctypes.c_int32

    if hasattr(cdll, "tinylid_set_threads"):
        cdll.tinylid_set_threads.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cdll.tinylid_set_threads.restype = None

    cdll.tinylid_detect.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_size_t,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_float),
    ]
    cdll.tinylid_detect.restype = ctypes.c_int32

    cdll.tinylid_free.argtypes = [ctypes.c_void_p]
    cdll.tinylid_free.restype = None

    version = int(cdll.tinyasr_version())
    if version != EXPECTED_ABI_VERSION:
        raise RuntimeError(f"Unsupported TinyASR ABI version {version} (expected {EXPECTED_ABI_VERSION})")
    return cdll


def _open_cdll(lib_path: Path) -> Any:
    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        _WIN_DLL_HANDLES.append(os.add_dll_directory(str(lib_path.parent)))
        try:
            return ctypes.CDLL(str(lib_path))
        except OSError:
            # Discover optional runtime DLL directories via env/PATH only (no hardcoded machine paths).
            extra_dirs: list[Path] = []
            env_dirs = (os.getenv("TINYASR_DLL_DIRS") or "").strip()
            if env_dirs:
                extra_dirs.extend(Path(p).expanduser() for p in env_dirs.split(os.pathsep) if p.strip())
            gcc_exe = shutil.which("gcc")
            if gcc_exe:
                extra_dirs.append(Path(gcc_exe).resolve().parent)
            for candidate in extra_dirs:
                if candidate.is_dir():
                    _WIN_DLL_HANDLES.append(os.add_dll_directory(str(candidate)))
            return ctypes.CDLL(str(lib_path))
    return ctypes.CDLL(str(lib_path))


def _lib_lookup_key(lib_path: Path | None) -> tuple[str, str, str, int, int]:
    env_val = (os.getenv("TINYASR_LIB_PATH") or "").strip()
    mtime_ns = 0
    size = 0
    if lib_path is not None:
        try:
            st = lib_path.stat()
            mtime_ns = st.st_mtime_ns
            size = st.st_size
        except OSError:
            pass
    return (env_val, str(TOOLS_DIR), str(lib_path) if lib_path else "", mtime_ns, size)


def _ensure_lib() -> Any | None:
    global _lib, _lib_path_loaded, _lib_fail_key
    lib_path = find_library_path()
    key = _lib_lookup_key(lib_path)
    if lib_path is None:
        _lib_fail_key = key
        return None
    if _lib is not None and _lib_path_loaded == lib_path:
        return _lib
    if _lib_fail_key == key:
        return None
    try:
        raw = _open_cdll(lib_path)
        bound = _bind_abi(raw)
    except Exception as exc:
        _lib_fail_key = key
        log.warning("TinyASR native library failed to load: %s", exc)
        return None
    _lib = bound
    _lib_path_loaded = lib_path
    _lib_fail_key = None
    return _lib


def _read_model_langs(lib: Any, model_ptr: Any, model_path: Path) -> tuple[str, ...]:
    if hasattr(lib, "tinyasr_lang_count") and hasattr(lib, "tinyasr_lang"):
        try:
            count = int(lib.tinyasr_lang_count(model_ptr))
            langs: list[str] = []
            for idx in range(count):
                ptr = lib.tinyasr_lang(model_ptr, idx)
                if ptr:
                    code = ctypes.string_at(ptr).decode("utf-8", errors="ignore").strip().lower()
                    if code:
                        langs.append(code)
            if langs:
                return tuple(langs)
        except Exception:
            pass
    return _infer_langs_from_filename(model_path)


def _cpu_threads() -> int:
    return max(1, min(4, int(getattr(settings, "ai_cpu_threads", 4) or 4)))


def is_available() -> bool:
    """Return True when the native library, a `.tzf` model pack, and `silero_vad.onnx` are staged."""
    if _asr_model is not None and _lib is not None:
        return True
    lib_path = find_library_path()
    paths = find_model_paths()
    return lib_path is not None and paths["asr"] is not None and paths["vad"] is not None


def get_status() -> dict[str, Any]:
    """Return safe runtime inventory metadata (no secrets)."""
    lib_path = find_library_path()
    paths = find_model_paths()
    all_models = available_model_files()
    model_names = [p.name for p in all_models]
    asr = paths["asr"]
    vad = paths["vad"]
    ready = (lib_path is not None and asr is not None and vad is not None) or (_asr_model is not None and _lib is not None)
    langs = list(_loaded_langs) if _loaded_langs else list(_infer_langs_from_filename(asr))
    abi_ver: int | None = EXPECTED_ABI_VERSION if _lib is not None else None
    return {
        "ready": ready,
        "loaded": _asr_model is not None,
        "lib_exists": lib_path is not None,
        "lib_path": str(lib_path) if lib_path else None,
        "model_file": asr.name if asr else None,
        "active_model": _loaded_model_file.name if _loaded_model_file is not None else None,
        "models_available": model_names,
        "fa_pack_ready": "fa.tzf" in model_names,
        "en_fa_pack_ready": "en-fa.tzf" in model_names,
        "vad_ready": vad is not None,
        "tinylid": paths["lid"] is not None,
        "tinypar": paths["para"] is not None,
        "langs": langs,
        "abi_version": abi_ver,
    }


def unload_model() -> bool:
    """Release loaded TinyASR and TinyLID native allocations when idle or evicted."""
    global _lib, _asr_model, _lid_model, _loaded_model_file, _loaded_langs, _loaded_para
    if not _lock.acquire(blocking=False):
        return False
    try:
        if _asr_model is None and _lid_model is None:
            return False
        if _lib is not None:
            if _asr_model is not None:
                try:
                    _lib.tinyasr_free(_asr_model)
                except Exception:
                    pass
            if _lid_model is not None:
                try:
                    _lib.tinylid_free(_lid_model)
                except Exception:
                    pass
        _asr_model = None
        _lid_model = None
        _loaded_model_file = None
        _loaded_langs = ()
        _loaded_para = False
        model_lifecycle.mark_unloaded("tinyasr")
        gc.collect()
        return True
    finally:
        _lock.release()


model_lifecycle.register("tinyasr", unload_model)


def _ensure_loaded(language: str | None = None) -> bool:
    """Load the routed TinyASR model pack (single active slot; swaps cleanly when language pack changes)."""
    global _lib, _asr_model, _lid_model, _loaded_model_file, _loaded_langs, _loaded_para
    paths = find_model_paths(language=language)
    asr_path, vad_path = paths["asr"], paths["vad"]
    if asr_path is None or vad_path is None:
        return False

    if _asr_model is not None and _lib is not None and _loaded_model_file == asr_path:
        model_lifecycle.touch("tinyasr")
        return True

    try:
        lib = _ensure_lib()
    except Exception as exc:
        log.warning("TinyASR native library failed to load: %s", exc)
        return False
    if lib is None:
        return False

    # Swap single active ASR slot cleanly (~124 MB peak) while reusing TinyLID if already loaded.
    if _asr_model is not None:
        try:
            lib.tinyasr_free(_asr_model)
        except Exception:
            pass
        _asr_model = None
        _loaded_model_file = None
        _loaded_langs = ()
        _loaded_para = False
        gc.collect()
    else:
        evict = getattr(model_lifecycle, "evict_others", None)
        if evict:
            evict("tinyasr")

    err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)
    model_ptr = lib.tinyasr_load_file(
        str(asr_path).encode("utf-8"),
        str(vad_path).encode("utf-8"),
        err_buf,
        len(err_buf),
    )
    if not model_ptr:
        msg = err_buf.value.decode("utf-8", errors="replace").strip()
        log.warning("tinyasr_load_file(%s) failed: %s", asr_path.name, msg or "unknown error")
        return False

    threads = _cpu_threads()
    lib.tinyasr_set_threads(model_ptr, threads)

    para_loaded = False
    para_path = paths["para"]
    if para_path is not None:
        para_err = ctypes.create_string_buffer(_ERR_BUF_SIZE)
        ok_para = int(lib.tinyasr_set_para_file(model_ptr, str(para_path).encode("utf-8"), para_err, len(para_err)))
        if ok_para == 1:
            para_loaded = True
        else:
            log.debug("tinyasr_set_para_file skipped: %s", para_err.value.decode("utf-8", errors="replace"))

    lid_ptr = _lid_model
    lid_path = paths["lid"]
    if lid_ptr is None and lid_path is not None:
        try:
            lid_bytes = lid_path.read_bytes()
            lid_ptr = lib.tinylid_load(lid_bytes, len(lid_bytes))
            if lid_ptr:
                vad_bytes = vad_path.read_bytes()
                rc = int(lib.tinylid_set_vad(lid_ptr, vad_bytes, len(vad_bytes)))
                if rc != 0:
                    log.debug("tinylid_set_vad returned %s; continuing without LID VAD", rc)
                if hasattr(lib, "tinylid_set_threads"):
                    lib.tinylid_set_threads(lid_ptr, threads)
        except Exception as exc:
            log.debug("TinyLID optional load skipped: %s", exc)
            if lid_ptr:
                lib.tinylid_free(lid_ptr)
                lid_ptr = None
    elif lid_ptr is not None and hasattr(lib, "tinylid_set_threads"):
        try:
            lib.tinylid_set_threads(lid_ptr, threads)
        except Exception:
            pass

    _lib = lib
    _asr_model = model_ptr
    _lid_model = lid_ptr
    _loaded_model_file = asr_path
    _loaded_langs = _read_model_langs(lib, model_ptr, asr_path)
    _loaded_para = para_loaded
    model_lifecycle.touch("tinyasr")
    return True


def _as_contiguous_f32(audio_f32: Any):
    import numpy as np

    arr = np.asarray(audio_f32, dtype=np.float32)
    if arr.ndim != 1:
        arr = arr.reshape(-1)
    if not arr.flags.c_contiguous:
        arr = np.ascontiguousarray(arr, dtype=np.float32)
    return arr


def detect_language(audio_f32: Any, *, max_seconds: float = LID_MAX_SECONDS) -> tuple[str, float] | None:
    """Detect spoken language using TinyLID across all 78 languages (``candidates=None``)."""
    with _lock:
        if not _ensure_loaded() or _lid_model is None or _lib is None:
            return None
        audio = _as_contiguous_f32(audio_f32)
        if audio.size == 0:
            return None
        limit = max(1, int(16_000 * max(1.0, float(max_seconds))))
        sample = audio[:limit]
        ptr = sample.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        lang_buf = ctypes.create_string_buffer(32)
        prob = ctypes.c_float(0.0)
        rc = int(_lib.tinylid_detect(_lid_model, ptr, sample.size, None, lang_buf, len(lang_buf), ctypes.byref(prob)))
        model_lifecycle.touch("tinyasr")
        if rc != 1:
            return None
        lang = lang_buf.value.decode("utf-8", errors="ignore").strip().lower()
        if not lang:
            return None
        return lang, float(prob.value)


def _drain_file_words(lib: Any, file_ptr: Any) -> list[dict[str, Any]]:
    words: list[dict[str, Any]] = []
    while True:
        raw_ptr = lib.tinyasr_file_next(file_ptr)
        if not raw_ptr:
            break
        payload = ctypes.string_at(raw_ptr).decode("utf-8", errors="replace")
        if not payload:
            continue
        parsed = json.loads(payload)
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    words.append(item)
    return words


def group_words_to_segments(
    words: list[dict[str, Any]],
    *,
    max_words: int = 12,
    max_duration: float = 5.0,
    pause_break: float = 1.2,
) -> list[TinyASRSegment]:
    """Group TinyASR word/token objects (with optional ``join`` & ``\\n``) into clean timed segments."""
    segments: list[TinyASRSegment] = []
    buf_text = ""
    buf_words = 0
    seg_start: float | None = None
    seg_end: float | None = None

    def flush() -> None:
        nonlocal buf_text, buf_words, seg_start, seg_end
        cleaned = re.sub(r"[ \t]+", " ", buf_text).strip()
        if cleaned:
            s = 0.0 if seg_start is None else float(seg_start)
            e = s if seg_end is None else max(s, float(seg_end))
            segments.append(TinyASRSegment(start=s, end=e, text=cleaned))
        buf_text = ""
        buf_words = 0
        seg_start = None
        seg_end = None

    for obj in words:
        raw_text = obj.get("text")
        if not isinstance(raw_text, str):
            continue
        join = bool(obj.get("join", False))
        w_start = obj.get("start")
        w_end = obj.get("end")
        has_times = isinstance(w_start, (int, float)) and isinstance(w_end, (int, float))

        # Pure paragraph/newline marker emitted by tinypar
        if raw_text and set(raw_text).issubset({"\n", "\r"}):
            flush()
            continue

        # Flush before appending if there was a noticeable silence pause
        if has_times and seg_end is not None and buf_text and (float(w_start) - seg_end) >= pause_break:
            flush()

        # Split tokens containing embedded newlines into line chunks
        parts = raw_text.replace("\r\n", "\n").split("\n")
        for idx, part in enumerate(parts):
            token = part.strip()
            if token:
                if not buf_text:
                    buf_text = token
                    seg_start = float(w_start) if has_times else 0.0
                    seg_end = float(w_end) if has_times else seg_start
                    buf_words = 1
                else:
                    if join:
                        buf_text += token
                    else:
                        buf_text += " " + token
                        buf_words += 1
                    if has_times:
                        seg_end = max(seg_end or float(w_end), float(w_end))

            is_newline_break = idx < len(parts) - 1
            if is_newline_break:
                flush()
                continue

        if not buf_text:
            continue

        tail = buf_text.rstrip()
        dur = (seg_end - seg_start) if (seg_start is not None and seg_end is not None) else 0.0
        if _SENTENCE_END_RE.search(tail) or buf_words >= max_words or dur >= max_duration:
            flush()

    flush()
    return segments


def transcribe_audio(
    audio_f32: Any,
    language: str | None = None,
    beam: int = 2,
) -> tuple[list[TinyASRSegment], str] | None:
    """Transcribe 16 kHz mono float32 audio via TinyASR.

    Routes ``language == "fa"`` to ``fa.tzf`` (if present, else ``en-fa.tzf``), and ``"en"`` / auto
    to ``en-fa.tzf`` (swapping cleanly in one active RAM slot). Returns ``None`` to trigger seamless
    fallback to ``faster-whisper`` on missing lib/model, unsupported language, low LID confidence, or error.
    """
    with _lock:
        if not _ensure_loaded(language) or _lib is None or _asr_model is None:
            return None

        with model_lifecycle.use_model("tinyasr"):
            audio = _as_contiguous_f32(audio_f32)
            if audio.size == 0:
                return [], (language.strip().lower() if language else "unknown")

            supported = set(_loaded_langs)
            if language:
                chosen_lang = language.strip().lower()
                if supported and chosen_lang not in supported:
                    return None
            else:
                lid_hit = detect_language(audio)
                if lid_hit is None:
                    return None
                detected_lang, prob = lid_hit
                if (supported and detected_lang not in supported) or prob < TINYLID_MIN_CONFIDENCE:
                    log.debug(
                        "TinyLID rejected for TinyASR (lang=%s, prob=%.3f, supported=%s); falling back",
                        detected_lang,
                        prob,
                        sorted(supported),
                    )
                    return None
                chosen_lang = detected_lang

            # TinyASR v10 ABI requires exactly ONE language code per file decoder.
            err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)
            beam_val = max(0, int(beam))
            file_ptr = _lib.tinyasr_file_new(
                _asr_model,
                chosen_lang.encode("utf-8"),
                beam_val,
                err_buf,
                len(err_buf),
            )
            if not file_ptr:
                msg = err_buf.value.decode("utf-8", errors="replace").strip()
                log.warning("tinyasr_file_new(%s) failed: %s", chosen_lang, msg or "unknown error")
                return None

            words: list[dict[str, Any]] = []
            try:
                total = int(audio.size)
                for offset in range(0, total, CHUNK_SAMPLES):
                    checkpoint()
                    chunk = audio[offset:offset + CHUNK_SAMPLES]
                    if not chunk.flags.c_contiguous:
                        import numpy as np

                        chunk = np.ascontiguousarray(chunk, dtype=np.float32)
                    c_ptr = chunk.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
                    _lib.tinyasr_file_push(file_ptr, c_ptr, int(chunk.size))
                    words.extend(_drain_file_words(_lib, file_ptr))
                checkpoint()
                _lib.tinyasr_file_finish(file_ptr)
                words.extend(_drain_file_words(_lib, file_ptr))
            except Exception as exc:
                if type(exc).__name__ == "CancelledError" or "cancel" in type(exc).__name__.lower():
                    raise
                log.warning("TinyASR streaming transcription failed: %s", exc)
                return None
            finally:
                try:
                    _lib.tinyasr_file_free(file_ptr)
                except Exception:
                    pass
                model_lifecycle.touch("tinyasr")

            segments = group_words_to_segments(words)
            return segments, chosen_lang

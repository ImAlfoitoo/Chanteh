"""Central configuration. Everything lives inside the project folder.

External CLI tools are detected once as absolute paths so nothing relies on
the Windows PATH (override any of them in .env, e.g. FFMPEG_PATH=...).
"""
from __future__ import annotations

import glob
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

SRC_DIR = Path(__file__).resolve().parent.parent
BASE_DIR = SRC_DIR.parent
load_dotenv(BASE_DIR / ".env")


def _resolve_dir(env_key: str, default: Path) -> Path:
    """Resolve a portable directory path (relative env values resolve against BASE_DIR)."""
    raw = (os.getenv(env_key) or "").strip()
    if not raw:
        return default
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (BASE_DIR / p).resolve()


DATABASE_DIR = BASE_DIR / "database"
DB_PATH = _resolve_dir("DB_PATH", DATABASE_DIR / "chanteh.db")
LOG_DIR = _resolve_dir("LOG_DIR", BASE_DIR / "logs")
TEMP_DIR = _resolve_dir("TEMP_DIR", BASE_DIR / "temp")
DOCS_DIR = BASE_DIR / "docs"
TOOLS_DIR = _resolve_dir("TOOLS_DIR", BASE_DIR / "tools")
EMOJI_FILE = SRC_DIR / "core" / "custom_emojis.json"
TESSDATA_DIR = _resolve_dir("TESSDATA_DIR", BASE_DIR / "tessdata")
CLAMDB_DIR = _resolve_dir("CLAMDB_DIR", BASE_DIR / "clamdb")
MODELS_DIR = _resolve_dir("MODELS_DIR", BASE_DIR / "models")
HF_DIR = MODELS_DIR / "hf"
WHISPER_DIR = MODELS_DIR / "whisper"
SR_DIR = MODELS_DIR / "sr"
DENOISE_DIR = MODELS_DIR / "denoise"
TRANSLATE_DIR = MODELS_DIR / "translate"
TINYASR_DIR = MODELS_DIR / "tinyasr"
BOT_SIGNATURE = "📥 @ChantehTools_bot"

_IS_WIN = os.name == "nt"
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "") if _IS_WIN else ""
_PF = (
    [os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
    if _IS_WIN
    else []
)
_POSIX_DIRS = ("/usr/bin", "/usr/local/bin", "/snap/bin")

# tool -> (executable names for PATH lookup, candidate glob patterns)
_TOOL_SPECS: dict[str, tuple[list[str], list[str]]] = {
    "ffmpeg": (
        ["ffmpeg"],
        (
            [
                rf"{LOCALAPPDATA}\Microsoft\WinGet\Packages\Gyan.FFmpeg*\**\bin\ffmpeg.exe",
                rf"{LOCALAPPDATA}\Microsoft\WinGet\Links\ffmpeg.exe",
            ]
            + [rf"{p}\ffmpeg\bin\ffmpeg.exe" for p in _PF]
        )
        if _IS_WIN
        else [f"{d}/ffmpeg" for d in _POSIX_DIRS],
    ),
    "7z": (
        ["7z", "7za", "7zz"],
        [rf"{p}\7-Zip\7z.exe" for p in _PF] if _IS_WIN else [f"{d}/{b}" for d in _POSIX_DIRS for b in ("7z", "7za", "7zz")],
    ),
    "soffice": (
        ["soffice", "libreoffice"],
        [rf"{p}\LibreOffice\program\soffice.exe" for p in _PF]
        if _IS_WIN
        else [f"{d}/{b}" for d in _POSIX_DIRS for b in ("soffice", "libreoffice")],
    ),
    "tesseract": (
        ["tesseract"],
        [rf"{p}\Tesseract-OCR\tesseract.exe" for p in _PF] if _IS_WIN else [f"{d}/tesseract" for d in _POSIX_DIRS],
    ),
    "clamscan": (
        ["clamscan"],
        [rf"{p}\ClamAV\clamscan.exe" for p in _PF] if _IS_WIN else [f"{d}/clamscan" for d in _POSIX_DIRS],
    ),
    "freshclam": (
        ["freshclam"],
        [rf"{p}\ClamAV\freshclam.exe" for p in _PF] if _IS_WIN else [f"{d}/freshclam" for d in _POSIX_DIRS],
    ),
}


class ToolMissing(RuntimeError):
    """Raised when a required external CLI tool is unavailable."""


def _resolve_tool_candidate(raw: str) -> str | None:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    return str(p.resolve()) if p.is_file() else None


def detect_tool(name: str) -> str | None:
    env = (os.getenv(f"{name.upper().replace('-', '_')}_PATH") or "").strip()
    if env:
        hit = _resolve_tool_candidate(env)
        if hit:
            return hit
    names, patterns = _TOOL_SPECS[name]
    # Check portable project-local ./tools directory first when present
    if TOOLS_DIR.is_dir():
        exts = (".exe", ".cmd", ".bat", "") if _IS_WIN else ("",)
        for n in names:
            for ext in exts:
                for local_hit in TOOLS_DIR.rglob(f"{n}{ext}"):
                    if local_hit.is_file():
                        return str(local_hit.resolve())
    for n in names:
        found = shutil.which(n)
        if found:
            return found
    for pattern in patterns:
        hits = glob.glob(pattern, recursive=True)
        if hits:
            return hits[0]
    return None


def detect_optional_tool(name: str, bin_names: tuple[str, ...] = ()) -> str | None:
    """Resolve an optional CLI tool (e.g. `fpcalc`) via `<NAME>_PATH`, `./tools/`, or system PATH."""
    env = (os.getenv(f"{name.upper().replace('-', '_')}_PATH") or "").strip()
    if env:
        hit = _resolve_tool_candidate(env)
        if hit:
            return hit
    candidates = bin_names or (name,)
    if TOOLS_DIR.is_dir():
        exts = (".exe", "") if _IS_WIN else ("",)
        for c in candidates:
            for ext in exts:
                for local_hit in TOOLS_DIR.rglob(f"{c}{ext}"):
                    if local_hit.is_file():
                        return str(local_hit.resolve())
    for c in candidates:
        found = shutil.which(c)
        if found:
            return found
    return None


TOOLS: dict[str, str | None] = {name: detect_tool(name) for name in _TOOL_SPECS}


def tool(name: str) -> str:
    path = TOOLS.get(name)
    if not path:
        raise ToolMissing(name)
    return path


def _resolve_tessdata_dir() -> Path:
    """Resolve effective TESSDATA_DIR, falling back to system Ubuntu/Debian tessdata if local dir is empty."""
    def _has_traineddata(directory: Path) -> bool:
        try:
            return directory.is_dir() and any(directory.glob("*.traineddata"))
        except OSError:
            return False

    if _has_traineddata(TESSDATA_DIR):
        return TESSDATA_DIR
    for sys_candidate in (
        Path("/usr/share/tesseract-ocr/5/tessdata"),
        Path("/usr/share/tesseract-ocr/4.00/tessdata"),
    ):
        if _has_traineddata(sys_candidate):
            return sys_candidate
    return TESSDATA_DIR


def apply_environment() -> None:
    """Expose tool dirs, PYTHONPATH, TESSDATA_PREFIX, and portable local model cache to child processes."""
    effective_tess = _resolve_tessdata_dir()
    os.environ["TESSDATA_PREFIX"] = str(effective_tess)
    os.environ.setdefault("HF_HOME", str(HF_DIR))
    os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(HF_DIR / "hub"))

    # Ensure subprocess workers (`python -m modules.downloader.service`) resolve src/ & repo root outside Docker.
    src_pair = [str(SRC_DIR), str(BASE_DIR)]
    existing_pp = [p for p in (os.environ.get("PYTHONPATH") or "").split(os.pathsep) if p]
    merged_pp = src_pair + [p for p in existing_pp if p not in src_pair]
    os.environ["PYTHONPATH"] = os.pathsep.join(merged_pp)

    ai_threads = str(
        getattr(
            globals().get("settings"),
            "ai_cpu_threads",
            max(1, min(6, _int(os.getenv("AI_CPU_THREADS"), _default_ai_cpu_threads()))),
        )
    )
    os.environ.setdefault("OMP_NUM_THREADS", ai_threads)
    os.environ.setdefault("OPENBLAS_NUM_THREADS", ai_threads)
    os.environ.setdefault("MKL_NUM_THREADS", ai_threads)
    os.environ.setdefault("NUMEXPR_NUM_THREADS", ai_threads)
    os.environ.setdefault("RAYON_NUM_THREADS", ai_threads)
    os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")
    os.environ.setdefault("KMP_BLOCKTIME", "0")
    dirs = {str(Path(p).parent) for p in TOOLS.values() if p}
    if TOOLS_DIR.is_dir():
        dirs.add(str(TOOLS_DIR))
    os.environ["PATH"] = os.pathsep.join(sorted(dirs) + [os.environ.get("PATH", "")])


@dataclass(frozen=True)
class Settings:
    bot_token: str
    admin_id: int
    support_username: str
    admin_ids: tuple[int, ...] = ()
    max_concurrent_jobs: int = 1
    temp_max_age_seconds: int = 900
    model_idle_timeout_seconds: int = 600
    ffmpeg_threads: int = 3
    ai_cpu_threads: int = 4
    proxy_url: str = ""
    whisper_model: str = "small"
    cookies_file: str = ""
    ui_preview_mode: bool = False
    limit_bypass_ttl_seconds: int = 45
    limit_bypass_chunk_mb: int = 45
    limit_bypass_max_file_mb: int = 500
    limit_bypass_item_threshold: int = 5
    turso_database_url: str = ""
    turso_auth_token: str = ""
    port: int = 0
    mini_app_url: str = ""
    github_token: str = field(default="", repr=False)
    github_username: str = ""
    github_pages_repo: str = ""
    cloudflare_api_token: str = field(default="", repr=False)
    cloudflare_account_id: str = ""
    cloudflare_pages_project: str = ""
    local_ai_translate_url: str = ""
    local_ai_translate_model: str = "translategemma:4b"
    local_ai_translate_token: str = field(default="", repr=False)
    storage_max_temp_mb: int = 4096
    storage_max_disk_percent: float = 80.0
    storage_min_free_gb: float = 12.0
    file_cache_ttl_days: int = 30
    file_cache_max_rows: int = 20000
    groq_api_key: str = field(default="", repr=False)


def _int(value: str | None, default: int = 0) -> int:
    try:
        return int(value or default)
    except ValueError:
        return default


def _float(value: str | None, default: float = 0.0) -> float:
    try:
        return float(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _default_ffmpeg_threads() -> int:
    # Reserve ~1 vCPU for the asyncio event loop & aiohttp on 4 vCPU hosts (3 threads on 4 vCPU).
    cpus = os.cpu_count() or 4
    if cpus >= 4:
        return 3
    return max(1, min(3, cpus))


def _default_ai_cpu_threads() -> int:
    # Use up to 4 threads on 4+ vCPU hosts (GCP e2-custom-4-6144 default).
    return min(4, max(2, os.cpu_count() or 4))


def _detect_cookies_file() -> str:
    env_val = (os.getenv("COOKIES_FILE") or "").strip()
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file():
            return str(p.resolve())
    default = BASE_DIR / "cookies.txt"
    return str(default.resolve()) if default.is_file() else ""


def valid_user_id(uid: object) -> bool:
    # Telegram user identifiers have at most 52 significant bits.
    return type(uid) is int and 0 < uid < 1 << 52


def parse_user_id(text: str | None) -> int | None:
    if not isinstance(text, str):
        return None
    digits = text.strip()
    if len(digits) > 16 or not digits.isdecimal():
        return None
    uid = int(digits)
    return uid if valid_user_id(uid) else None


def _parse_admin_ids(single_id: int, raw_list: str | None) -> tuple[int, ...]:
    if not valid_user_id(single_id):
        return ()
    ids = {single_id: None}
    for part in (raw_list or "").replace(";", " ").replace(",", " ").split():
        if (uid := parse_user_id(part)) is not None:
            ids[uid] = None
    return tuple(ids)


def load_settings() -> Settings:
    support = (os.getenv("SUPPORT_USERNAME") or "").strip()
    if support and not support.startswith("@"):
        support = "@" + support
    primary_admin = parse_user_id(os.getenv("ADMIN_ID")) or 0
    all_admins = _parse_admin_ids(primary_admin, os.getenv("ADMIN_IDS"))
    return Settings(
        bot_token=(os.getenv("BOT_TOKEN") or "").strip(),
        admin_id=primary_admin,
        admin_ids=all_admins,
        support_username=support,
        max_concurrent_jobs=max(1, _int(os.getenv("MAX_CONCURRENT_JOBS"), 1)),
        temp_max_age_seconds=max(120, _int(os.getenv("TEMP_MAX_AGE_SECONDS"), 900)),
        model_idle_timeout_seconds=max(60, min(7200, _int(os.getenv("MODEL_IDLE_TIMEOUT_SECONDS"), 600))),
        ffmpeg_threads=max(1, min(8, _int(os.getenv("FFMPEG_THREADS"), _default_ffmpeg_threads()))),
        ai_cpu_threads=max(1, min(6, _int(os.getenv("AI_CPU_THREADS"), _default_ai_cpu_threads()))),
        proxy_url=(os.getenv("PROXY_URL") or "").strip(),
        whisper_model=(os.getenv("WHISPER_MODEL") or "small").strip(),
        groq_api_key=(os.getenv("GROQ_API_KEY") or "").strip(),
        cookies_file=_detect_cookies_file(),
        ui_preview_mode=_bool(os.getenv("UI_PREVIEW_MODE"), False),
        limit_bypass_ttl_seconds=max(5, min(300, _int(os.getenv("LIMIT_BYPASS_TTL_SECONDS"), 45))),
        limit_bypass_chunk_mb=max(5, min(48, _int(os.getenv("LIMIT_BYPASS_CHUNK_MB"), 45))),
        limit_bypass_max_file_mb=max(50, min(1024, _int(os.getenv("LIMIT_BYPASS_MAX_FILE_MB"), 500))),
        limit_bypass_item_threshold=max(3, min(15, _int(os.getenv("LIMIT_BYPASS_ITEM_THRESHOLD"), 5))),
        turso_database_url=(os.getenv("TURSO_DATABASE_URL") or "").strip(),
        turso_auth_token=(os.getenv("TURSO_AUTH_TOKEN") or "").strip(),
        port=max(0, _int(os.getenv("PORT"), 0)),
        mini_app_url=(os.getenv("MINI_APP_URL") or "").strip(),
        github_token=(os.getenv("GITHUB_TOKEN") or "").strip(),
        github_username=(os.getenv("GITHUB_USERNAME") or "").strip(),
        github_pages_repo=(os.getenv("GITHUB_PAGES_REPO") or "").strip(),
        cloudflare_api_token=(os.getenv("CLOUDFLARE_API_TOKEN") or "").strip(),
        cloudflare_account_id=(os.getenv("CLOUDFLARE_ACCOUNT_ID") or "").strip(),
        cloudflare_pages_project=(os.getenv("CLOUDFLARE_PAGES_PROJECT") or "").strip(),
        local_ai_translate_url=(os.getenv("LOCAL_AI_TRANSLATE_URL") or "").strip(),
        local_ai_translate_model=(os.getenv("LOCAL_AI_TRANSLATE_MODEL") or "translategemma:4b").strip(),
        local_ai_translate_token=(os.getenv("LOCAL_AI_TRANSLATE_TOKEN") or "").strip(),
        storage_max_temp_mb=max(128, min(32768, _int(os.getenv("STORAGE_MAX_TEMP_MB"), 4096))),
        storage_max_disk_percent=max(50.0, min(95.0, _float(os.getenv("STORAGE_MAX_DISK_PERCENT"), 80.0))),
        storage_min_free_gb=max(1.0, min(100.0, _float(os.getenv("STORAGE_MIN_FREE_GB"), 12.0))),
        file_cache_ttl_days=max(1, min(365, _int(os.getenv("FILE_CACHE_TTL_DAYS"), 30))),
        file_cache_max_rows=max(500, min(200000, _int(os.getenv("FILE_CACHE_MAX_ROWS"), 20000))),
    )


settings = load_settings()

"""Build TelegramMessenger/TinyASR (Rust native C ABI shared library) and download model packs.

Usage:
    python scripts/build_tinyasr.py --all
    python scripts/build_tinyasr.py --build --ref c2e03f26
    python scripts/build_tinyasr.py --download-models --models-dir models/tinyasr
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/dkaraush/tinyasr.git"
DEFAULT_REF = "c2e03f26"
MODELS_BASE_URL = "https://raw.githubusercontent.com/dkaraush/tinyasr/main/models"

MODEL_SPECS: tuple[tuple[str, str, int], ...] = (
    ("en-fa.tzf.gz", "en-fa.tzf", 30_111_631),
    ("fa.tzf.gz", "fa.tzf", 35_815_700),
    ("silero_vad.onnx.gz", "silero_vad.onnx", 1_936_861),
    ("tinylid.bin.gz", "tinylid.bin", 3_878_012),
    ("tinypar.tpar.gz", "tinypar.tpar", 714_848),
)

REQUIRED_SYMBOLS: tuple[str, ...] = (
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

EXPECTED_ABI_VERSION = 10
WIN_CARGO_BIN = Path(r"D:\Programming\rust\cargo\bin")
WIN_GCC_BIN = Path(r"D:\Programming\cpp\w64devkit\bin")
WIN_GNU_TARGET = "x86_64-pc-windows-gnu"


def _lib_filename() -> str:
    if os.name == "nt":
        return "tinyasr.dll"
    if sys.platform == "darwin":
        return "libtinyasr.dylib"
    return "libtinyasr.so"


def _build_env() -> dict[str, str]:
    env = os.environ.copy()
    if os.name == "nt":
        extra: list[str] = []
        if WIN_CARGO_BIN.is_dir():
            extra.append(str(WIN_CARGO_BIN))
        if WIN_GCC_BIN.is_dir():
            extra.append(str(WIN_GCC_BIN))
        if extra:
            env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
        rust_root = WIN_CARGO_BIN.parent.parent  # D:\Programming\rust
        if not env.get("CARGO_HOME") and (rust_root / "cargo").is_dir():
            env["CARGO_HOME"] = str(rust_root / "cargo")
        if not env.get("RUSTUP_HOME") and (rust_root / "rustup").is_dir():
            env["RUSTUP_HOME"] = str(rust_root / "rustup")
    return env


def _run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, text=True, check=True)


def _detect_windows_target(env: dict[str, str]) -> str | None:
    if os.name != "nt":
        return None
    has_msvc = shutil.which("cl", path=env.get("PATH")) is not None and shutil.which("link", path=env.get("PATH")) is not None
    if has_msvc:
        return None
    return WIN_GNU_TARGET


def _ensure_rust_target(target: str | None, env: dict[str, str]) -> None:
    if not target:
        return
    rustup = shutil.which("rustup", path=env.get("PATH"))
    if not rustup:
        return
    proc = subprocess.run(
        [rustup, "target", "list", "--installed"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    if target not in proc.stdout.splitlines():
        _run([rustup, "target", "add", target], env=env)


def _verify_library_subprocess(lib_path: Path) -> tuple[bool, str]:
    """Verify DLL/.so loads in an isolated process (with minimal PATH on Windows) and exports required symbols."""
    check_code = r"""
import ctypes, os, sys
lib_path = sys.argv[1]
required = sys.argv[2:]
if os.name == "nt":
    os.add_dll_directory(os.path.dirname(os.path.abspath(lib_path)))
lib = ctypes.CDLL(lib_path)
missing = [sym for sym in required if not hasattr(lib, sym)]
if missing:
    print("MISSING:" + ",".join(missing))
    sys.exit(2)
lib.tinyasr_version.argtypes = []
lib.tinyasr_version.restype = ctypes.c_uint32
ver = int(lib.tinyasr_version())
if ver != 10:
    print(f"BAD_VERSION:{ver}")
    sys.exit(3)
print(f"OK:version={ver}:symbols={len(required)}")
"""
    clean_env = os.environ.copy()
    if os.name == "nt":
        # Strip w64devkit from PATH to detect accidental runtime DLL dependencies.
        sys_root = clean_env.get("SystemRoot", r"C:\Windows")
        clean_env["PATH"] = os.pathsep.join([str(Path(sys_root) / "System32"), sys_root])
    proc = subprocess.run(
        [sys.executable, "-c", check_code, str(lib_path.resolve()), *REQUIRED_SYMBOLS],
        env=clean_env,
        capture_output=True,
        text=True,
    )
    detail = (proc.stdout or proc.stderr).strip()
    return proc.returncode == 0, detail


def _generate_windows_def(static_lib: Path, def_path: Path, env: dict[str, str]) -> int:
    """Create a PE .def file exporting only tinyasr_* and tinylid_* C ABI symbols."""
    nm = shutil.which("nm", path=env.get("PATH"))
    if not nm:
        raise RuntimeError("nm not found on PATH; cannot generate export .def file")
    proc = subprocess.run(
        [nm, "-g", "--defined-only", str(static_lib)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    exports: list[str] = []
    seen: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        sym_type, sym_name = parts[1], parts[2]
        if sym_type not in ("T", "D", "R", "B"):
            continue
        clean = sym_name.lstrip("_") if sym_name.startswith("_tiny") else sym_name
        if (clean.startswith("tinyasr_") or clean.startswith("tinylid_")) and clean not in seen:
            seen.add(clean)
            exports.append(clean)
    exports.sort()
    lines = ["LIBRARY tinyasr", "EXPORTS", *[f"    {sym}" for sym in exports]]
    def_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(exports)


def _link_static_fallback(src_dir: Path, target_dir: Path, target: str | None, out_lib: Path, env: dict[str, str]) -> Path:
    """Fallback: build staticlib (`libtinyasr.a`) and link a shared lib exporting C ABI symbols."""
    cmd = ["cargo", "build", "--lib", "--release", "--features", "c-api"]
    if target:
        cmd.extend(["--target", target])
    _run(cmd, cwd=src_dir, env=env)

    base = target_dir / target / "release" if target else target_dir / "release"
    static_lib = base / "libtinyasr.a"
    if not static_lib.is_file():
        raise FileNotFoundError(f"Expected static library not found: {static_lib}")

    gcc = shutil.which("gcc", path=env.get("PATH"))
    if not gcc:
        raise RuntimeError("gcc not found on PATH; cannot run staticlib fallback link")

    built = base / _lib_filename()
    if os.name == "nt":
        def_path = base / "tinyasr.def"
        count = _generate_windows_def(static_lib, def_path, env)
        print(f"Generated {def_path.name} with {count} exported symbols", flush=True)
        link_cmd = [
            gcc,
            "-shared",
            "-O2",
            "-o",
            str(built),
            str(def_path),
            "-Wl,--whole-archive",
            str(static_lib),
            "-Wl,--no-whole-archive",
            "-static-libgcc",
            "-Wl,-Bstatic",
            "-lwinpthread",
            "-Wl,-Bdynamic",
            "-lws2_32",
            "-luserenv",
            "-lbcrypt",
            "-lntdll",
            "-lkernel32",
            "-ladvapi32",
            "-lole32",
            "-lshell32",
        ]
    elif sys.platform == "darwin":
        link_cmd = [
            gcc,
            "-dynamiclib",
            "-O2",
            "-o",
            str(built),
            f"-Wl,-all_load,{static_lib}",
            "-lpthread",
            "-ldl",
            "-lm",
        ]
    else:
        link_cmd = [
            gcc,
            "-shared",
            "-O2",
            "-o",
            str(built),
            "-Wl,--whole-archive",
            str(static_lib),
            "-Wl,--no-whole-archive",
            "-lpthread",
            "-ldl",
            "-lm",
        ]
    _run(link_cmd, cwd=src_dir, env=env)
    return built


def _inspect_source_headers(src_dir: Path) -> None:
    for rel in ("include/tinyasr.h", "include/tinylid.h"):
        hp = src_dir / rel
        if hp.is_file():
            text = hp.read_text(encoding="utf-8", errors="replace")
            print(f"Found {rel} ({len(text)} chars)", flush=True)
            for marker in ("TINYASR_API_VERSION", "tinyasr_version", "join", "tinylid_detect"):
                for ln in text.splitlines():
                    if marker in ln:
                        print(f"  [{rel}] {ln.strip()[:140]}", flush=True)
                        break


def _clone_source_only(git: str, src_dir: Path, ref: str, env: dict[str, str]) -> None:
    """Clone only source/header files (skipping large model blobs in git history) at pinned `ref`."""
    attempts = (
        [
            [git, "clone", "--filter=blob:none", "--no-checkout", REPO_URL, str(src_dir)],
            [git, "sparse-checkout", "init", "--no-cone"],
            [git, "sparse-checkout", "set", "/Cargo.toml", "/Cargo.lock", "/build.rs", "/src/", "/include/", "/LICENSE*"],
            [git, "checkout", ref],
        ],
        [
            [git, "clone", "--depth", "20", "--filter=blob:none", "--no-checkout", REPO_URL, str(src_dir)],
            [git, "sparse-checkout", "init", "--no-cone"],
            [git, "sparse-checkout", "set", "/Cargo.toml", "/Cargo.lock", "/build.rs", "/src/", "/include/", "/LICENSE*"],
            [git, "checkout", ref],
        ],
    )
    last_exc: Exception | None = None
    for idx, steps in enumerate(attempts, 1):
        if src_dir.exists():
            shutil.rmtree(src_dir, ignore_errors=True)
        try:
            for step_i, cmd in enumerate(steps):
                cwd = None if step_i == 0 else src_dir
                _run(cmd, cwd=cwd, env=env)
            return
        except subprocess.CalledProcessError as exc:
            last_exc = exc
            print(f"Source clone attempt {idx} failed ({exc}); retrying...", flush=True)
    if last_exc is not None:
        raise last_exc


def build_tinyasr(out_dir: Path, ref: str) -> Path:
    env = _build_env()
    cargo = shutil.which("cargo", path=env.get("PATH"))
    if not cargo:
        raise RuntimeError("cargo not found; install Rust >= 1.85 or check D:\\Programming\\rust\\cargo\\bin")
    git = shutil.which("git", path=env.get("PATH"))
    if not git:
        raise RuntimeError("git not found on PATH")

    _run([cargo, "--version"], env=env)
    target = _detect_windows_target(env)
    _ensure_rust_target(target, env)

    out_dir.mkdir(parents=True, exist_ok=True)
    final_lib = out_dir / _lib_filename()

    with tempfile.TemporaryDirectory(prefix="tinyasr_build_") as tmp:
        src_dir = Path(tmp) / "tinyasr"
        _clone_source_only(git, src_dir, ref, env)
        _inspect_source_headers(src_dir)

        target_dir = src_dir / "target"
        cdylib_cmd = [cargo, "rustc", "--lib", "--release", "--features", "c-api", "--crate-type", "cdylib"]
        if target:
            cdylib_cmd.extend(["--target", target])

        base_release = target_dir / target / "release" if target else target_dir / "release"
        built_lib: Path | None = None
        try:
            _run(cdylib_cmd, cwd=src_dir, env=env)
            candidate = base_release / _lib_filename()
            if candidate.is_file():
                ok, detail = _verify_library_subprocess(candidate)
                if ok:
                    print(f"cdylib verification passed: {detail}", flush=True)
                    built_lib = candidate
                else:
                    print(f"cdylib verification failed ({detail}); trying staticlib fallback...", flush=True)
            else:
                print(f"cdylib artifact missing at {candidate}; trying staticlib fallback...", flush=True)
        except subprocess.CalledProcessError as exc:
            print(f"cdylib build failed ({exc}); trying staticlib fallback...", flush=True)

        if built_lib is None:
            built_lib = _link_static_fallback(src_dir, target_dir, target, final_lib, env)
            ok, detail = _verify_library_subprocess(built_lib)
            if not ok:
                raise RuntimeError(f"Staticlib fallback failed verification: {detail}")
            print(f"staticlib fallback verification passed: {detail}", flush=True)

        shutil.copy2(built_lib, final_lib)

    ok, detail = _verify_library_subprocess(final_lib)
    if not ok:
        raise RuntimeError(f"Copied library at {final_lib} failed clean verification: {detail}")
    size_mb = final_lib.stat().st_size / (1024 * 1024)
    print(f"Built & verified {final_lib} ({size_mb:.2f} MiB, {platform.machine()}) -> {detail}", flush=True)
    return final_lib


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_and_gunzip(url: str, dest: Path, expected_gz_size: int, *, force: bool = False) -> None:
    if dest.is_file() and dest.stat().st_size > 0 and not force:
        print(f"Skip existing {dest.name} ({dest.stat().st_size:,} bytes)", flush=True)
        return

    dest.parent.mkdir(parents=True, exist_ok=True)
    gz_tmp = dest.with_name(f"{dest.name}.gz.part")
    raw_tmp = dest.with_name(f"{dest.name}.part")
    try:
        last_err: Exception | None = None
        downloaded = 0
        for attempt in range(1, 4):
            try:
                print(f"Downloading {url} (attempt {attempt}/3) ...", flush=True)
                req = urllib.request.Request(url, headers={"User-Agent": "Chanteh-TinyASR-Builder/1.0"})
                downloaded = 0
                with urllib.request.urlopen(req, timeout=180) as resp, gz_tmp.open("wb") as out:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        downloaded += len(chunk)
                if downloaded == 0:
                    raise RuntimeError(f"Empty download from {url}")
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                print(f"Download attempt {attempt}/3 failed: {exc}", flush=True)
        if last_err is not None:
            raise last_err
        if downloaded != expected_gz_size:
            print(
                f"WARNING: {dest.name}.gz size {downloaded:,} differs from pinned {expected_gz_size:,}",
                flush=True,
            )
        with gzip.open(gz_tmp, "rb") as src, raw_tmp.open("wb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)
        raw_size = raw_tmp.stat().st_size
        if raw_size == 0:
            raise RuntimeError(f"Decompressed file is empty for {dest.name}")
        os.replace(raw_tmp, dest)
        digest = _sha256_file(dest)[:16]
        print(f"Ready {dest.name}: {raw_size:,} bytes (gz={downloaded:,}, sha256={digest}...)", flush=True)
    finally:
        gz_tmp.unlink(missing_ok=True)
        raw_tmp.unlink(missing_ok=True)


def download_models(models_dir: Path, *, force: bool = False) -> None:
    models_dir.mkdir(parents=True, exist_ok=True)
    for gz_name, out_name, expected_gz_size in MODEL_SPECS:
        url = f"{MODELS_BASE_URL}/{gz_name}"
        _download_and_gunzip(url, models_dir / out_name, expected_gz_size, force=force)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build TinyASR native C ABI library and download model packs.")
    parser.add_argument("--build", action="store_true", help="Clone and build tinyasr shared library.")
    parser.add_argument("--download-models", action="store_true", help="Download and gunzip TinyASR models.")
    parser.add_argument("--all", action="store_true", help="Build library and download models.")
    parser.add_argument("--force", action="store_true", help="Re-download models even if already present.")
    parser.add_argument("--models-dir", type=Path, default=BASE_DIR / "models" / "tinyasr")
    parser.add_argument("--out-dir", type=Path, default=BASE_DIR / "tools" / "tinyasr")
    parser.add_argument("--ref", default=DEFAULT_REF, help="Pinned git commit/ref for dkaraush/tinyasr.")
    args = parser.parse_args(argv)

    if not (args.build or args.download_models or args.all):
        parser.error("Specify at least one of --build, --download-models, or --all")

    if args.build or args.all:
        build_tinyasr(args.out_dir.resolve(), args.ref)
    if args.download_models or args.all:
        download_models(args.models_dir.resolve(), force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

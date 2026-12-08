"""Lightweight local visual inspection helper ('eyes' for Chanteh) — strictly local, zero paid APIs."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageStat

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))


def inspect_image(path: Path, run_ocr: bool = False) -> dict:
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        stat = ImageStat.Stat(rgb.convert("L"))
        info: dict = {
            "path": str(path),
            "format": im.format,
            "mode": im.mode,
            "width": im.width,
            "height": im.height,
            "aspect_ratio": round(im.width / max(im.height, 1), 3),
            "mean_luma": round(stat.mean[0], 1),
            "contrast_stddev": round(stat.stddev[0], 1),
            "size_bytes": path.stat().st_size,
        }
    if run_ocr:
        try:
            import pytesseract
            from core.config import apply_environment

            apply_environment()
            text = pytesseract.image_to_string(Image.open(path), lang="eng+fas").strip()
            info["ocr_preview"] = text[:400]
        except Exception as exc:
            info["ocr_error"] = str(exc)
    return info


def video_contact_sheet(video_path: Path, out_path: Path, cols: int = 2, rows: int = 2) -> dict:
    from core.config import tool

    # Enforce strict containment inside Chanteh root
    resolved_out = out_path.resolve()
    if ROOT not in resolved_out.parents:
        raise ValueError(f"Output path must stay inside {ROOT}")
    resolved_out.parent.mkdir(parents=True, exist_ok=True)

    ffmpeg = tool("ffmpeg")
    vf = f"fps=1/3,scale=480:-1:flags=lanczos,tile={cols}x{rows}"
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", vf,
        str(resolved_out),
    ]
    subprocess.run(cmd, check=True, timeout=30)
    return inspect_image(resolved_out, run_ocr=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Chanteh local vision probe")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_img = sub.add_parser("image")
    p_img.add_argument("path", type=Path)
    p_img.add_argument("--ocr", action="store_true")

    p_vid = sub.add_parser("video")
    p_vid.add_argument("path", type=Path)
    p_vid.add_argument("--out", type=Path, default=ROOT / "temp" / "vision_grid.png")

    args = parser.parse_args()
    if args.cmd == "image":
        print(json.dumps(inspect_image(args.path, run_ocr=args.ocr), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(video_contact_sheet(args.path, args.out), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

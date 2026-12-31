"""Local zero-key Chanteh Vision ('Eyes') MCP Server (stdio).

Provides objective visual/media perception strictly inside the dynamically resolved Chanteh project root:
- inspect_image_metrics: resolution, sharpness (Laplacian variance), brightness/contrast, optional OCR
- extract_video_contact_sheet: 2x2 keyframe grid inside Chanteh/temp/ for direct multimodal visual review
- compare_image_quality: real before-vs-after resolution, sharpness, and byte-size delta
- compare_audio_loudness: real FFmpeg EBU R128 LUFS / True Peak / LRA before-vs-after measurement
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import cv2
from PIL import Image, ImageStat

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # mcp 2.x fallback
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore

mcp = FastMCP("chanteh-vision")


def _safe_path(path_str: str) -> Path:
    p = Path(path_str)
    if not p.is_absolute():
        p = ROOT / p
    resolved = p.resolve()
    if resolved != ROOT and ROOT not in resolved.parents:
        raise ValueError(f"Access denied outside Chanteh root: {path_str}")
    return resolved


def _laplacian_sharpness(path: Path) -> float:
    gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return 0.0
    return round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 2)


def _measure_lufs(path: Path) -> dict:
    from core.config import tool

    cmd = [
        tool("ffmpeg"), "-hide_banner", "-i", str(path),
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr, re.S)
    if not m:
        return {"error": "Could not measure EBU R128 loudness"}
    d = json.loads(m.group(0))
    return {
        "integrated_lufs": d.get("input_i"),
        "true_peak_dbtp": d.get("input_tp"),
        "lra_lu": d.get("input_lra"),
    }


@mcp.tool()
def inspect_image_metrics(rel_or_abs_path: str, run_ocr: bool = False) -> str:
    """Inspect a local image strictly inside Chanteh: dimensions, sharpness, brightness/contrast, size, optional OCR."""
    p = _safe_path(rel_or_abs_path)
    if not p.is_file():
        return json.dumps({"error": f"Image not found: {rel_or_abs_path}"})
    with Image.open(p) as im:
        rgb = im.convert("RGB")
        stat = ImageStat.Stat(rgb.convert("L"))
        data: dict = {
            "path": str(p.relative_to(ROOT)).replace("\\", "/"),
            "format": im.format,
            "width": im.width,
            "height": im.height,
            "mean_luma": round(stat.mean[0], 1),
            "contrast_stddev": round(stat.stddev[0], 1),
            "sharpness_laplacian": _laplacian_sharpness(p),
            "size_kb": round(p.stat().st_size / 1024, 1),
        }
    if run_ocr:
        try:
            import pytesseract
            from core.config import apply_environment

            apply_environment()
            data["ocr_preview"] = pytesseract.image_to_string(Image.open(p), lang="eng+fas").strip()[:400]
        except Exception as exc:
            data["ocr_error"] = str(exc)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
def extract_video_contact_sheet(video_path: str, out_rel_path: str = "temp/vision_sheet.png", cols: int = 2, rows: int = 2) -> str:
    """Extract a 2x2 visual keyframe grid from a video strictly into Chanteh/temp/ for visual inspection."""
    from core.config import tool

    src = _safe_path(video_path)
    dst = _safe_path(out_rel_path)
    if not src.is_file():
        return json.dumps({"error": f"Video not found: {video_path}"})
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-frames:v", "1",
        "-vf", f"fps=1,scale=480:-1:flags=lanczos,tile={cols}x{rows}",
        str(dst),
    ]
    subprocess.run(cmd, check=True, timeout=30)
    with Image.open(dst) as im:
        w, h = im.size
    return json.dumps(
        {
            "sheet_path": str(dst.relative_to(ROOT)).replace("\\", "/"),
            "width": w,
            "height": h,
            "size_kb": round(dst.stat().st_size / 1024, 1),
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def compare_image_quality(before_path: str, after_path: str) -> str:
    """Measure real before-vs-after image resolution, sharpness, brightness, and file size inside Chanteh."""
    b = _safe_path(before_path)
    a = _safe_path(after_path)
    with Image.open(b) as imb, Image.open(a) as ima:
        bw, bh = imb.size
        aw, ah = ima.size
    return json.dumps(
        {
            "before": {"dims": f"{bw}x{bh}", "size_kb": round(b.stat().st_size / 1024, 1), "sharpness": _laplacian_sharpness(b)},
            "after": {"dims": f"{aw}x{ah}", "size_kb": round(a.stat().st_size / 1024, 1), "sharpness": _laplacian_sharpness(a)},
            "pixel_gain_x": round((aw * ah) / max(bw * bh, 1), 2),
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def compare_audio_loudness(before_path: str, after_path: str) -> str:
    """Measure real before-vs-after EBU R128 loudness (LUFS, True Peak, LRA) via FFmpeg inside Chanteh."""
    b = _safe_path(before_path)
    a = _safe_path(after_path)
    return json.dumps(
        {
            "before": _measure_lufs(b),
            "after": _measure_lufs(a),
        },
        ensure_ascii=False,
        indent=2,
    )


if __name__ == "__main__":
    mcp.run()

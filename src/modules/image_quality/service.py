"""Image Quality & Lightweight AI Super-Resolution: compact Real-ESRGAN x4v3 (4.6 MB) + SPAN (1.6 MB) + ESPCN (0.23 MB) + YuNet face clarity.

100% free local open-source ONNX Runtime pipelines tuned for 6 GB RAM CPU-only VPS (bounded single-session memory & feathered tiling).
"""
from __future__ import annotations

import gc
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from core.config import SR_DIR, settings
from utils.job_queue import checkpoint, run_blocking
from utils.model_lifecycle import model_lifecycle

log = logging.getLogger("chanteh.image_quality")
NAME = "image_quality"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".jfif", ".avif"}
MAX_INPUT_PIXELS = 40_000_000
MAX_INPUT_SIDE = 4096
MAX_SR_4X_INPUT_SIDE = 1280  # 1280px -> 400 MiB float32 acc+weight (fits comfortably in 6 GB RAM)
MAX_SR_2X_ESR4_INPUT_SIDE = 512  # Avoid full 4x tiling on large images for 2x enhance / face_restore

Q_ENHANCE = "🔍 بزرگ‌نمایی ۲ برابر"
Q_ULTRA = "🚀 بزرگ‌نمایی ۴ برابر"
Q_FACE = "👤 واضح‌تر کردن چهره"
Q_HIGH = "✨ حفظ جزئیات بیشتر"
Q_MEDIUM = "⚖️ حجم و کیفیت متعادل"
Q_LOW = "📉 فایل کم‌حجم"
Q_COMPACT = "🪶 کمترین حجم فایل"

PRESETS: dict[str, str] = {
    Q_ENHANCE: "enhance",
    Q_ULTRA: "ultra_4x",
    Q_FACE: "face_restore",
    Q_HIGH: "high",
    Q_MEDIUM: "medium",
    Q_LOW: "low",
    Q_COMPACT: "compact",
}
PRESET_LABELS: dict[str, str] = {v: k for k, v in PRESETS.items()}

REALESRGAN_X2_NAME = "RealESRGAN_x2plus.onnx"
REALESRGAN_X4_NAME = "realesr-general-x4v3.onnx"
GFPGAN_NAME = "GFPGANv1.4.onnx"
YUNET_NAME = "face_detection_yunet_2023mar.onnx"
SPAN_MODEL_NAME = "1x_SuperScale_SPAN.onnx"
ESPCN_MODEL_NAME = "super_resolution_espcn_x3.onnx"

_ORT_LOCK = threading.Lock()
_ORT_SESSIONS: dict[str, object] = {}


def is_model_loaded() -> bool:
    return bool(_ORT_SESSIONS)


def unload_models() -> bool:
    """Release resident ONNX Super-Resolution session(s) cleanly to reclaim VPS RAM."""
    if not _ORT_LOCK.acquire(blocking=False):
        return False
    try:
        evicted = False
        if _ORT_SESSIONS:
            _ORT_SESSIONS.clear()
            evicted = True
            gc.collect()
        model_lifecycle.mark_unloaded("image_sr")
        return evicted
    finally:
        _ORT_LOCK.release()


model_lifecycle.register("image_sr", unload_models)


@dataclass(frozen=True)
class ImageInfo:
    width: int
    height: int
    fmt: str
    size_bytes: int
    engine: str = ""
    faces_restored: int = 0


def is_supported_image(path: Path | str) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXTS


def _flatten_rgb(im: Image.Image) -> Image.Image:
    ImageOps.exif_transpose(im, in_place=True)
    if im.mode in ("RGBA", "LA") or "transparency" in im.info:
        rgba = im if im.mode == "RGBA" else im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return im if im.mode == "RGB" else im.convert("RGB")


def inspect_image(src: Path, engine: str = "", faces_restored: int = 0) -> ImageInfo:
    """Return oriented image dimensions, format, byte size, engine, and restored face count."""
    try:
        with Image.open(src) as im:
            fmt = (im.format or src.suffix.lstrip(".") or "IMG").upper()
            w, h = im.size
            if im.getexif().get(274) in (5, 6, 7, 8):
                w, h = h, w
    except Image.DecompressionBombError as exc:
        raise ValueError("image_too_large") from exc
    if w * h > MAX_INPUT_PIXELS:
        raise ValueError("image_too_large")
    return ImageInfo(
        width=w,
        height=h,
        fmt=fmt,
        size_bytes=src.stat().st_size,
        engine=engine,
        faces_restored=faces_restored,
    )


def _get_ort_session(model_path: Path):
    """Lazily load a single RAM-bounded ONNX Runtime session (evicts previous session to prevent OOM on 8 GB RAM)."""
    key = str(model_path.resolve())
    with _ORT_LOCK:
        sess = _ORT_SESSIONS.get(key)
        if sess is not None:
            model_lifecycle.touch("image_sr")
            return sess
        if not model_path.is_file():
            return None
        # Keep at most 1 SR ONNX session resident at once and evict other AI models first
        if _ORT_SESSIONS:
            _ORT_SESSIONS.clear()
            gc.collect()
        model_lifecycle.evict_others("image_sr")
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.intra_op_num_threads = max(1, min(4, getattr(settings, "ai_cpu_threads", 4)))
        opts.inter_op_num_threads = 1
        opts.enable_mem_pattern = False
        opts.enable_cpu_mem_arena = False
        try:
            opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        except Exception:
            pass
        avail = ort.get_available_providers()
        providers = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider") if p in avail] or ["CPUExecutionProvider"]
        sess = ort.InferenceSession(key, sess_options=opts, providers=providers)
        _ORT_SESSIONS[key] = sess
        model_lifecycle.touch("image_sr")
        return sess


def _run_rgb_tiled(rgb: Image.Image, sess, *, scale: int = 2, tile: int = 256, overlap: int = 24, even_dims: bool = True) -> Image.Image:
    """Run RGB [0,1] NCHW neural restoration/upscaling (Real-ESRGAN / SPAN) with feathered zero-seam tiling."""
    import numpy as np

    arr = np.asarray(rgb, dtype=np.float32) / 255.0  # H, W, 3
    h, w, _ = arr.shape
    in_name = sess.get_inputs()[0].name
    out_name = sess.get_outputs()[0].name

    def _infer_patch(patch: np.ndarray) -> np.ndarray:
        ph, pw, _ = patch.shape
        pad_h = (ph % 2) if even_dims else 0
        pad_w = (pw % 2) if even_dims else 0
        if pad_h or pad_w:
            patch = np.pad(patch, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")
        inp = np.transpose(patch, (2, 0, 1))[None, ...]
        out = sess.run([out_name], {in_name: inp})[0][0]
        out_hwc = np.clip(np.transpose(out, (1, 2, 0)), 0.0, 1.0)
        return out_hwc[: ph * scale, : pw * scale, :]

    if h <= tile and w <= tile:
        res = np.clip(_infer_patch(arr) * 255.0, 0, 255).astype(np.uint8)
        return Image.fromarray(res)

    out_h, out_w = h * scale, w * scale
    acc = np.zeros((out_h, out_w, 3), dtype=np.float32)
    weight = np.zeros((out_h, out_w, 1), dtype=np.float32)
    step = max(64, tile - overlap)

    ys = list(range(0, max(1, h - tile + 1), step))
    if not ys or ys[-1] + tile < h:
        ys.append(max(0, h - tile))
    xs = list(range(0, max(1, w - tile + 1), step))
    if not xs or xs[-1] + tile < w:
        xs.append(max(0, w - tile))

    r_px = overlap * scale
    for y0 in ys:
        y1 = min(h, y0 + tile)
        for x0 in xs:
            checkpoint()
            x1 = min(w, x0 + tile)
            pred = _infer_patch(arr[y0:y1, x0:x1, :])
            oh, ow, _ = pred.shape
            wy = np.ones(oh, dtype=np.float32)
            wx = np.ones(ow, dtype=np.float32)
            if y0 > 0:
                r = min(r_px, oh // 2)
                wy[:r] = np.linspace(0.05, 1.0, r, dtype=np.float32)
            if y1 < h:
                r = min(r_px, oh // 2)
                wy[-r:] = np.minimum(wy[-r:], np.linspace(1.0, 0.05, r, dtype=np.float32))
            if x0 > 0:
                r = min(r_px, ow // 2)
                wx[:r] = np.linspace(0.05, 1.0, r, dtype=np.float32)
            if x1 < w:
                r = min(r_px, ow // 2)
                wx[-r:] = np.minimum(wx[-r:], np.linspace(1.0, 0.05, r, dtype=np.float32))
            w2d = (wy[:, None] * wx[None, :])[:, :, None]
            acc[y0 * scale : y1 * scale, x0 * scale : x1 * scale, :] += pred * w2d
            weight[y0 * scale : y1 * scale, x0 * scale : x1 * scale, :] += w2d

    return Image.fromarray(_finish_tiles(acc, weight))


def _finish_tiles(acc, weight):
    """Reuse the float accumulators instead of allocating several full-resolution copies."""
    import numpy as np

    np.maximum(weight, 1e-6, out=weight)
    np.divide(acc, weight, out=acc)
    acc *= 255.0
    np.clip(acc, 0, 255, out=acc)
    return acc.astype(np.uint8)


def _run_span_tiled(rgb: Image.Image, sess, tile: int = 256, overlap: int = 16) -> Image.Image:
    """Run NTIRE-winning SPAN 1x neural artifact-removal & texture restoration using feathered tiles."""
    return _run_rgb_tiled(rgb, sess, scale=1, tile=tile, overlap=overlap, even_dims=False)


def _run_espcn_x3(rgb: Image.Image, sess) -> Image.Image:
    """Run ONNX Model Zoo ESPCN 3x neural super-resolution on YCbCr luminance (tiled 224->672)."""
    import numpy as np

    ycbcr = rgb.convert("YCbCr")
    y_im, cb_im, cr_im = ycbcr.split()
    y_arr = np.asarray(y_im, dtype=np.float32) / 255.0
    h, w = y_arr.shape
    tile = 224
    scale = 3
    overlap = 16
    step = tile - overlap

    in_name = sess.get_inputs()[0].name
    out_name = sess.get_outputs()[0].name

    out_h, out_w = h * scale, w * scale
    acc = np.zeros((out_h, out_w), dtype=np.float32)
    weight = np.zeros((out_h, out_w), dtype=np.float32)

    ys = list(range(0, max(1, h - tile + 1), step))
    if not ys or ys[-1] + tile < h:
        ys.append(max(0, h - tile))
    xs = list(range(0, max(1, w - tile + 1), step))
    if not xs or xs[-1] + tile < w:
        xs.append(max(0, w - tile))

    for y0 in ys:
        y1 = min(h, y0 + tile)
        th = y1 - y0
        for x0 in xs:
            checkpoint()
            x1 = min(w, x0 + tile)
            tw = x1 - x0
            src_patch = y_arr[y0:y1, x0:x1]
            patch = src_patch if (th == tile and tw == tile) else np.pad(src_patch, ((0, tile - th), (0, tile - tw)), mode="edge")
            pred = sess.run([out_name], {in_name: patch[None, None, :, :]})[0][0, 0]
            pred_crop = np.clip(pred[: th * scale, : tw * scale], 0.0, 1.0)

            oh, ow = pred_crop.shape
            wy = np.ones(oh, dtype=np.float32)
            wx = np.ones(ow, dtype=np.float32)
            r_px = overlap * scale
            if y0 > 0:
                r = min(r_px, oh // 2)
                wy[:r] = np.linspace(0.05, 1.0, r, dtype=np.float32)
            if y1 < h:
                r = min(r_px, oh // 2)
                wy[-r:] = np.minimum(wy[-r:], np.linspace(1.0, 0.05, r, dtype=np.float32))
            if x0 > 0:
                r = min(r_px, ow // 2)
                wx[:r] = np.linspace(0.05, 1.0, r, dtype=np.float32)
            if x1 < w:
                r = min(r_px, ow // 2)
                wx[-r:] = np.minimum(wx[-r:], np.linspace(1.0, 0.05, r, dtype=np.float32))
            w2d = wy[:, None] * wx[None, :]
            acc[y0 * scale : y1 * scale, x0 * scale : x1 * scale] += pred_crop * w2d
            weight[y0 * scale : y1 * scale, x0 * scale : x1 * scale] += w2d

    y_up = Image.fromarray(_finish_tiles(acc, weight))
    del acc, weight
    cb_up = cb_im.resize((out_w, out_h), Image.Resampling.BICUBIC)
    cr_up = cr_im.resize((out_w, out_h), Image.Resampling.BICUBIC)
    return Image.merge("YCbCr", (y_up, cb_up, cr_up)).convert("RGB")


def _detect_faces(rgb: Image.Image) -> list[tuple[int, int, int, int]]:
    """Detect human face bounding boxes `(x, y, w, h)` using OpenCV YuNet ONNX (accurate on angled/small/low-light faces)."""
    import cv2
    import numpy as np

    yunet_path = SR_DIR / YUNET_NAME
    if not yunet_path.is_file() or not hasattr(cv2, "FaceDetectorYN"):
        return []
    arr = np.asarray(rgb, dtype=np.uint8)
    bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    h, w = bgr.shape[:2]
    if h < 48 or w < 48:
        return []
    # Run detector on bounded size (<=1280px) for fast, consistent detection, then map boxes back
    scale = 1.0
    det_bgr = bgr
    if max(h, w) > 1280:
        scale = 1280.0 / max(h, w)
        det_bgr = cv2.resize(bgr, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    dh, dw = det_bgr.shape[:2]
    try:
        detector = cv2.FaceDetectorYN.create(str(yunet_path), "", (dw, dh), score_threshold=0.68, nms_threshold=0.3, top_k=20)
        _, faces = detector.detect(det_bgr)
    except Exception as exc:
        log.debug("YuNet detect skipped: %s", exc)
        return []
    if faces is None or len(faces) == 0:
        return []
    boxes: list[tuple[int, int, int, int]] = []
    inv = 1.0 / scale
    for f in faces:
        fx, fy, fw, fh = int(round(f[0] * inv)), int(round(f[1] * inv)), int(round(f[2] * inv)), int(round(f[3] * inv))
        if fw >= 32 and fh >= 32:
            boxes.append((max(0, fx), max(0, fy), min(w - max(0, fx), fw), min(h - max(0, fy), fh)))
    return boxes[:12]


def _restore_faces_gfpgan(rgb: Image.Image, *, force_boxes: list[tuple[int, int, int, int]] | None = None) -> tuple[Image.Image, int]:
    """Detect faces and restore each face at 512x512 via GFPGAN v1.4 ONNX with feathered elliptical blending."""
    import cv2
    import numpy as np

    gfp_path = SR_DIR / GFPGAN_NAME
    if not gfp_path.is_file():
        return rgb, 0
    boxes = force_boxes if force_boxes is not None else _detect_faces(rgb)
    if not boxes:
        return rgb, 0
    sess = _get_ort_session(gfp_path)
    if sess is None:
        return rgb, 0

    in_name = sess.get_inputs()[0].name
    out_name = sess.get_outputs()[0].name
    canvas = np.asarray(rgb, dtype=np.float32).copy()
    h, w = canvas.shape[:2]
    restored_count = 0

    for fx, fy, fw, fh in boxes:
        checkpoint()
        # Generous square crop centered on face (matches GFPGAN 512x512 training framing)
        cx = fx + fw * 0.5
        cy = fy + fh * 0.48
        side = max(fw, fh) * 1.75
        x0 = max(0, int(round(cx - side * 0.5)))
        y0 = max(0, int(round(cy - side * 0.5)))
        x1 = min(w, int(round(cx + side * 0.5)))
        y1 = min(h, int(round(cy + side * 0.5)))
        cw, ch = x1 - x0, y1 - y0
        if cw < 32 or ch < 32:
            continue

        crop = canvas[y0:y1, x0:x1, :].astype(np.uint8)
        crop_512 = cv2.resize(crop, (512, 512), interpolation=cv2.INTER_CUBIC)
        # GFPGAN v1.4 expects RGB normalized to [-1, 1], NCHW float32
        inp = (crop_512.astype(np.float32) / 127.5 - 1.0)
        inp = np.transpose(inp, (2, 0, 1))[None, ...]
        pred = sess.run([out_name], {in_name: inp})[0][0]
        pred_hwc = np.clip((np.transpose(pred, (1, 2, 0)) + 1.0) * 127.5, 0.0, 255.0)
        pred_back = cv2.resize(pred_hwc.astype(np.uint8), (cw, ch), interpolation=cv2.INTER_LANCZOS4).astype(np.float32)

        # Smooth elliptical Gaussian-feathered alpha mask so face blends seamlessly with skin/hair
        mask = np.zeros((ch, cw), dtype=np.float32)
        cv2.ellipse(
            mask,
            (cw // 2, ch // 2),
            (max(1, int(cw * 0.42)), max(1, int(ch * 0.44))),
            0, 0, 360, 1.0, -1,
        )
        k = max(15, (min(cw, ch) // 6) | 1)
        mask = cv2.GaussianBlur(mask, (k, k), 0)
        mask3 = mask[:, :, None]
        # Preserve 8% natural skin micro-grain while applying 92% GFPGAN restoration
        blend_w = mask3 * 0.92
        canvas[y0:y1, x0:x1, :] = canvas[y0:y1, x0:x1, :] * (1.0 - blend_w) + pred_back * blend_w
        restored_count += 1

    if restored_count == 0:
        return rgb, 0
    return Image.fromarray(np.clip(canvas, 0, 255).astype(np.uint8)), restored_count


def _enhance_opencv_fallback(rgb: Image.Image) -> Image.Image:
    """Fast, safe OpenCV clarity enhancement (bilateral denoise + LAB CLAHE + Lanczos 2x + UnsharpMask)."""
    import cv2
    import numpy as np

    w, h = rgb.size
    longest = max(w, h)
    if longest > 0 and longest < 3200:
        scale = min(2.0, 3200 / longest)
        if scale > 1.05:
            rgb = rgb.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)

    arr = np.array(rgb)
    bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    denoised = cv2.bilateralFilter(bgr, d=5, sigmaColor=28, sigmaSpace=28)
    lab = cv2.cvtColor(denoised, cv2.COLOR_BGR2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
    l_enh = clahe.apply(l_ch)
    merged = cv2.cvtColor(cv2.merge((l_enh, a_ch, b_ch)), cv2.COLOR_LAB2RGB)
    out = Image.fromarray(merged)
    return out.filter(ImageFilter.UnsharpMask(radius=1.2, percent=115, threshold=3))


def _restore_faces_lightweight(rgb: Image.Image, boxes: list[tuple[int, int, int, int]]) -> tuple[Image.Image, int]:
    """Low-RAM (<200 MB) face clarity enhancement using YuNet boxes + LAB local contrast + detail-preserving unsharp."""
    import cv2
    import numpy as np

    if not boxes:
        return rgb, 0
    canvas = np.asarray(rgb, dtype=np.float32).copy()
    h, w = canvas.shape[:2]
    count = 0
    for fx, fy, fw, fh in boxes:
        checkpoint()
        cx, cy = fx + fw * 0.5, fy + fh * 0.48
        side = max(fw, fh) * 1.6
        x0 = max(0, int(round(cx - side * 0.5)))
        y0 = max(0, int(round(cy - side * 0.5)))
        x1 = min(w, int(round(cx + side * 0.5)))
        y1 = min(h, int(round(cy + side * 0.5)))
        cw, ch = x1 - x0, y1 - y0
        if cw < 32 or ch < 32:
            continue
        crop = canvas[y0:y1, x0:x1, :].astype(np.uint8)
        bgr = cv2.cvtColor(crop, cv2.COLOR_RGB2BGR)
        smooth = cv2.bilateralFilter(bgr, d=5, sigmaColor=24, sigmaSpace=24)
        lab = cv2.cvtColor(smooth, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=1.7, tileGridSize=(4, 4)).apply(l_ch)
        enh_rgb = cv2.cvtColor(cv2.merge((clahe, a_ch, b_ch)), cv2.COLOR_LAB2RGB)
        # Subtle eye/edge micro-sharpen inside face region
        blur = cv2.GaussianBlur(enh_rgb, (0, 0), 1.1)
        sharp = cv2.addWeighted(enh_rgb, 1.35, blur, -0.35, 0).astype(np.float32)

        mask = np.zeros((ch, cw), dtype=np.float32)
        cv2.ellipse(mask, (cw // 2, ch // 2), (max(1, int(cw * 0.42)), max(1, int(ch * 0.44))), 0, 0, 360, 1.0, -1)
        k = max(11, (min(cw, ch) // 6) | 1)
        mask = cv2.GaussianBlur(mask, (k, k), 0)[:, :, None] * 0.85
        canvas[y0:y1, x0:x1, :] = canvas[y0:y1, x0:x1, :] * (1.0 - mask) + sharp * mask
        count += 1
    if count == 0:
        return rgb, 0
    return Image.fromarray(np.clip(canvas, 0, 255).astype(np.uint8)), count


def _enhance_clarity(rgb: Image.Image, *, mode: str = "enhance") -> tuple[Image.Image, str, int]:
    """Run 8 GB RAM-optimized local neural Super-Resolution (compact Real-ESRGAN x4v3 4.6 MB / SPAN 1.6 MB / ESPCN 0.23 MB + YuNet face clarity).

    Returns `(enhanced_rgb_image, engine_label, faces_restored)`.
    """
    w, h = rgb.size
    longest = max(w, h)
    max_side = 3600 if mode == "ultra_4x" else 2800
    desired_scale = 4.0 if mode == "ultra_4x" else 2.0
    target_w, target_h = w, h
    if longest > 0 and longest < max_side:
        eff_scale = min(desired_scale, max_side / longest)
        if eff_scale > 1.05:
            target_w, target_h = max(1, round(w * eff_scale)), max(1, round(h * eff_scale))

    esr4_path = SR_DIR / REALESRGAN_X4_NAME
    esr2_path = SR_DIR / REALESRGAN_X2_NAME
    span_path = SR_DIR / SPAN_MODEL_NAME
    espcn_path = SR_DIR / ESPCN_MODEL_NAME

    try:
        work = rgb
        used: list[str] = []
        faces_restored = 0

        # Stage 1: Compact 6 GB RAM-safe ONNX super-resolution:
        # - ultra_4x uses Real-ESRGAN x4v3 up to 1280px (400 MiB float32 acc+weight).
        # - enhance (2x) / face_restore only use full 4x Real-ESRGAN on small images (<=512px) to avoid wasted compute.
        use_esr4 = esr4_path.is_file() and (
            (mode == "ultra_4x" and longest <= MAX_SR_4X_INPUT_SIDE)
            or (mode != "ultra_4x" and longest <= MAX_SR_2X_ESR4_INPUT_SIDE)
        )
        with model_lifecycle.use_model("image_sr"):
            if use_esr4:
                s4 = _get_ort_session(esr4_path)
                if s4 is not None:
                    work = _run_rgb_tiled(work, s4, scale=4, tile=192, overlap=16, even_dims=True)
                    used.append("Real-ESRGAN Compact x4v3")
            elif esr2_path.is_file() and longest <= 1600:
                s2 = _get_ort_session(esr2_path)
                if s2 is not None:
                    work = _run_rgb_tiled(work, s2, scale=2, tile=192, overlap=16, even_dims=True)
                    used.append("Real-ESRGAN x2+")

            if not used:
                if longest <= 1600 and span_path.is_file():
                    span_sess = _get_ort_session(span_path)
                    if span_sess is not None:
                        work = _run_span_tiled(work, span_sess, tile=192, overlap=16)
                        used.append("SPAN")
                if (target_w > w or target_h > h) and longest <= 1600 and espcn_path.is_file():
                    espcn_sess = _get_ort_session(espcn_path)
                    if espcn_sess is not None:
                        sr3 = _run_espcn_x3(work, espcn_sess)
                        work = sr3.resize((target_w, target_h), Image.Resampling.LANCZOS)
                        used.append("ESPCN")

            if not used and mode != "face_restore" and not (SR_DIR / GFPGAN_NAME).is_file():
                return _enhance_opencv_fallback(rgb), "OpenCV Clarity", 0
            if work.size != (target_w, target_h):
                work = work.resize((target_w, target_h), Image.Resampling.LANCZOS)

            # Stage 2: Face enhancement (uses lightweight YuNet + local clarity on 6 GB RAM; auto-uses GFPGAN only if present)
            if mode == "face_restore" or (SR_DIR / GFPGAN_NAME).is_file():
                if (SR_DIR / GFPGAN_NAME).is_file():
                    work, faces_restored = _restore_faces_gfpgan(work)
                    if faces_restored > 0:
                        used.append(f"GFPGAN v1.4 ({faces_restored} face)")
                else:
                    boxes = _detect_faces(work)
                    if boxes:
                        work, faces_restored = _restore_faces_lightweight(work, boxes)
                        if faces_restored > 0:
                            used.append(f"YuNet Face Clarity ({faces_restored} face)")

        if used:
            work = work.filter(ImageFilter.UnsharpMask(radius=0.7, percent=55, threshold=3))
            gc.collect()
            return work, f"AI Neural ({' + '.join(used)})", faces_restored
    except Exception as exc:
        log.warning("ONNX neural SR fallback to OpenCV: %s", exc)

    return _enhance_opencv_fallback(rgb), "OpenCV Clarity", 0


def _process_blocking(src: Path, outdir: Path, preset: str) -> tuple[Path, ImageInfo]:
    outdir.mkdir(parents=True, exist_ok=True)
    if preset not in PRESET_LABELS:
        raise ValueError(f"unsupported_preset:{preset}")

    try:
        with Image.open(src) as raw:
            if raw.width * raw.height > MAX_INPUT_PIXELS:
                raise ValueError("image_too_large")
            # Let Pillow use decoder-side JPEG reduction before EXIF rotation and RGB conversion.
            target = {"medium": 1600, "low": 1080, "compact": 720}.get(preset)
            cap = target or MAX_INPUT_SIDE
            if max(raw.size) > cap and raw.mode in ("RGB", "L") and "transparency" not in raw.info:
                raw.thumbnail((cap, cap), Image.Resampling.LANCZOS)
            rgb = _flatten_rgb(raw)
    except Image.DecompressionBombError as exc:
        raise ValueError("image_too_large") from exc

    if max(rgb.size) > MAX_INPUT_SIDE:
        rgb.thumbnail((MAX_INPUT_SIDE, MAX_INPUT_SIDE), Image.Resampling.LANCZOS)

    engine = ""
    faces = 0
    if preset == "high":
        out = outdir / f"{src.stem}_high.jpg"
        rgb.save(out, "JPEG", quality=92, subsampling=0, optimize=True, progressive=True)
    elif target:
        if max(rgb.size) > target:
            rgb.thumbnail((target, target), Image.Resampling.LANCZOS)
        out = outdir / f"{src.stem}_{preset}.jpg"
        quality = {"medium": 75, "low": 50, "compact": 32}[preset]
        rgb.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
    else:  # enhance | ultra_4x | face_restore
        enhanced, engine, faces = _enhance_clarity(rgb, mode=preset)
        out = outdir / f"{src.stem}_{preset}.jpg"
        enhanced.save(out, "JPEG", quality=95, subsampling=0, optimize=True, progressive=True)

    return out, inspect_image(out, engine=engine, faces_restored=faces)


async def change_quality(src: Path, outdir: Path, preset: str) -> tuple[Path, ImageInfo]:
    """Asynchronously process `src` with the chosen quality/restoration preset without blocking the event loop."""
    return await run_blocking(_process_blocking, src, outdir, preset)

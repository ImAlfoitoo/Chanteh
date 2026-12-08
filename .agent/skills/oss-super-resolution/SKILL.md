---
name: oss-super-resolution
description: Free, zero-API local neural image super-resolution (ONNX Runtime SPAN + ESPCN tiled CPU inference) and RTX-VSR-inspired FFmpeg video enhancement (deblock + hqdn3d + Lanczos + FidelityFX CAS + micro-contrast) with safe automatic fallback.
---

# Open-Source Local Super-Resolution & Video Enhancement (Zero Paid API)

Use this pattern when upgrading photo or video clarity inside Chanteh (or any Python bot/service) on CPU-only Windows/Linux servers without paid APIs or multi-GB GPU weights.

## 1. Local ONNX Neural Image Super-Resolution (`modules/image_quality/service.py`)

### Full-Power VPS Models (`models/sr/`) — Zero Paid APIs
- **Real-ESRGAN x2plus (`RealESRGAN_x2plus.onnx`, ~69 MB, `xinntao/Real-ESRGAN`, BSD-3-Clause):** Flagship RRDBNet 2x photo upscaler on RGB `float32 [1, 3, H, W]` in `[0, 1]` with feathered tiling (`tile=256, overlap=16`).
- **Real-ESRGAN General x4v3 (`realesr-general-x4v3.onnx`, ~4.9 MB, `xinntao/Real-ESRGAN`, BSD-3-Clause):** Ultra-sharp 4x general photo restoration & upscaling (with tiled feathered blending).
- **GFPGAN v1.4 (`GFPGANv1.4.onnx`, ~340 MB, `TencentARC/GFPGAN`, Apache-2.0):** Neural blind face restoration (`[1, 3, 512, 512]` RGB normalized to `[-1, 1] -> [-1, 1]`). Detect faces via OpenCV Haar/YuNet -> expand crop context -> restore at `512×512` -> feathered elliptical alpha-blend back onto the Real-ESRGAN background!
- **SPAN 1x Restoration (`1x_SuperScale_SPAN.onnx`, ~1.64 MB):** NTIRE-winning Swift Parameter-free Attention Network. Removes JPEG/compression artifacts and restores crisp micro-textures on RGB `float32 [1, 3, H, W]` in `[0, 1]`.
- **ESPCN 3x Super-Resolution (`super_resolution_espcn_x3.onnx`, ~240 KB):** Official ONNX Model Zoo Sub-Pixel CNN operating on YCbCr luminance (`Y` channel `float32 [1, 1, 224, 224] -> [1, 1, 672, 672]`). Upscale `Cb`/`Cr` with bicubic, merge YCbCr -> RGB, then Lanczos-resize to exact 2x target (capped at 3200px).

### Production CPU Guardrails
1. **Quiet, Bounded ORT Sessions:**
   ```python
   opts = ort.SessionOptions()
   opts.log_severity_level = 3
   opts.intra_op_num_threads = min(4, max(1, os.cpu_count() or 2))
   opts.inter_op_num_threads = 1
   opts.add_session_config_entry("session.intra_op.allow_spinning", "0")  # prevent busy-wait CPU spin on shared VPS
   sess = ort.InferenceSession(path, sess_options=opts, providers=["CPUExecutionProvider"])
   ```
2. **Thread-Safe Caching:** Cache `InferenceSession` objects under a `threading.Lock()` so models load once per process.
3. **Feathered Tiling (Zero Seams):** Tile large images (`tile=256, overlap=16` for SPAN; `tile=224, overlap=16` with `np.pad(..., mode="edge")` for ESPCN) and blend overlapping borders with linear ramps.
4. **CPU Latency Ceiling + Automatic Fallback:** Gate neural passes to reasonable longest-side bounds (e.g. `<= 1024px` for SPAN, `<= 1280px` for ESPCN), wrap the entire neural stage in `try/except`, and fall back seamlessly to OpenCV (`bilateralFilter` -> `LAB CLAHE` -> `Lanczos 2x` -> `UnsharpMask`) so the user never sees a crash or timeout.
5. **Preserve Telegram Quality:** Send enhanced images as Telegram `document` (uncompressed file) rather than `photo` so Telegram does not re-compress away the restored detail.

## 2. RTX-VSR-Inspired FFmpeg Video Enhancement (`modules/video_quality/service.py`)

NVIDIA RTX Video Super Resolution combines compression artifact removal (deblocking), temporal denoising, sharp upscaling, and adaptive edge contrast. Replicate this cleanly on CPU with built-in FFmpeg 7+/9+ filters (zero extra binaries):

```text
deblock=filter=weak:block=4,
hqdn3d=1.5:1.5:4:4,
scale=-2:1080:flags=lanczos+accurate_rnd+full_chroma_int,
scale=trunc(iw/2)*2:trunc(ih/2)*2,
cas=strength=0.45,
eq=contrast=1.04:saturation=1.06
```

- **Orientation-aware scaling:** For portrait/vertical videos (`height > width`), scale width (`scale={target}:-2:...`) so vertical Reels/Stories stay vertical!
- **Mobile-safe output:** Always encode with `-c:v libx264 -preset fast -crf 21 -pix_fmt yuv420p -c:a aac -b:a 128k -movflags +faststart`.
- **Non-blocking execution:** Run via `utils/proc.py:run_cmd` inside `utils/queue_manager.py:run_limited` and enforce `MAX_VIDEO_SECONDS` (30 min) + temp cleanup in `finally`.

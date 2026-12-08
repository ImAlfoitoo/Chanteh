---
name: agent-vision-eyes
description: Local visual inspection ("eyes") combining browser accessibility/screenshots with Pillow/FFmpeg/OCR frame probes strictly inside Chanteh.
---

# Agent Vision ("Eyes")

1. Prefer `browser` subagent Accessibility Tree + DOM first; verify all claims against `BROWSER_HOST_FACTS`.
2. Inspect local images, screenshots, QR codes, or PDF renders directly via `read_file`.
3. For videos/GIFs, extract a temporary 2×2 contact sheet inside `temp/` via `.agent/skills/agent-vision-eyes/scripts/vision_probe.py video <path> --out temp/grid.png`, inspect via `read_file`, then clean `temp/`.

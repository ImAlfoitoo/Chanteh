---
name: agent-vision-eyes
description: >-
  Visual inspection ("eyes for the agent") workflow combining Accessibility-Tree-first browser
  observation, visual screenshot review, local image/video keyframe contact-sheet extraction,
  contrast/layout/OCR verification, and Telegram media preview inspection strictly inside
  C:\Projects\Chanteh. Use whenever you need to visually inspect web pages, UIs,
  YouTube frames, generated images, QR codes, PDFs, or videos.
---

# Agent Vision ("Eyes") Skill

Synthesized from verified open-source agent-vision patterns (`microsoft/playwright-mcp`, `anthropics/skills/webapp-testing`, `amitpatole/agent-vision`, `Leonxlnx/taste-skill`, `bytedance/UI-TARS-desktop`) adapted for zero-paid-API local execution strictly inside `C:\Projects\Chanteh`.

## 1. Two-Layer Visual Perception Workflow (Fast & Accurate)

1. **Layer 1 — Accessibility Tree + DOM First (Browser Pages):**
   - Delegate live web/UI inspection to the built-in `browser` subagent (`Model: "flash"`).
   - Inspect structured DOM/accessibility elements first to locate buttons, players, forms, and text deterministically without wasting tokens.
   - Always verify browser subagent claims strictly against the host's `BROWSER_HOST_FACTS` (`visited_origins`, `blocked_origins`, `latest_screenshot`).
2. **Layer 2 — Direct Visual Frame & Image Inspection (`read_file`):**
   - For local images, generated PNGs, QR codes, PDF page renders, or screenshots (including host-verified `latest_screenshot` paths), call `read_file` directly on the image to visually inspect layout, legibility, contrast, alignment, and Persian RTL rendering.
   - For local videos or GIFs (e.g., verifying FFmpeg/AI video enhancement output), extract a lightweight visual contact sheet strictly inside `C:\Projects\Chanteh\temp\` using `./scripts/vision_probe.py`, inspect it with `read_file`, and delete the temporary sheet afterward.

## 2. Local Visual Probe Script (`scripts/vision_probe.py`)

Run strictly with the project venv (never writes outside `C:\Projects\Chanteh`):

```powershell
# Inspect an image (resolution, mode, mean brightness, aspect ratio, optional OCR text)
.\venv\Scripts\python.exe -B .agent\skills\agent-vision-eyes\scripts\vision_probe.py image <path> [--ocr]

# Extract a 2x2 visual keyframe contact sheet from a local video into Chanteh\temp\
.\venv\Scripts\python.exe -B .agent\skills\agent-vision-eyes\scripts\vision_probe.py video <path> --out temp\preview_grid.png
```

## 3. Render -> Perceive -> Fix -> Re-Verify Loop

When auditing UI, generated graphics, or media outputs:
1. **Render:** Open the page in `browser` or generate the local image/video frame.
2. **Perceive:** Inspect structure/DOM + read the image/contact-sheet directly; check contrast, clipping, broken RTL/Persian text, missing elements, or artifacts.
3. **Fix:** Apply targeted code/layout/filter edits.
4. **Re-Verify:** Re-render and confirm visually before claiming success, then clean `temp/`.

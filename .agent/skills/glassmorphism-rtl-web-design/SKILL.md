---
name: glassmorphism-rtl-web-design
description: High-craft Persian RTL glassmorphism design system (Vazirmatn typography, vintage green + warm gold tokens, GPU-safe backdrop-filter, CSS logical properties, reduced-motion accessibility).
---

# Glassmorphism & Persian RTL Web Design Skill

Adapted from open-source design standards (`rastikerdar/vazirmatn` OFL-1.1, `shadcn-ui/ui` accessible tokens, W3C CSS Logical Properties).

## 1. Visual Palette Harmony (Vintage Green + Warm Gold)
- **Primary Canvas:** Deep Vintage Forest (`#0b1a14` -> `#10261d`) with subtle radial emerald & warm-gold ambient glows so frosted glass cards pop with depth.
- **Primary Vintage Green:** `#16382b`, `#1f4e3d`, `#2c6e55`.
- **Warm Gold / Amber Accents:** `#d4a84f` (classic brushed gold), `#e8c474` (soft highlight), `#b88933` (deep brass border).
- **Text Contrast (WCAG AA >= 4.5:1):** Warm Ivory `#f5f1e6` primary text, Sage Mist `#c4d3cb` secondary text, `#0d1c16` dark text on gold CTA buttons.

## 2. GPU-Safe Glassmorphism Recipes
- Use `backdrop-filter: blur(14px) saturate(140%)` ONLY on cards, sticky headers, and modals—never on full-page wrappers.
- Combine translucent fill (`rgba(22, 56, 43, 0.52)`), warm-gold hairline border (`1px solid rgba(212, 168, 79, 0.24)`), inner specular top highlight (`inset 0 1px 0 rgba(255, 245, 220, 0.14)`), and soft ambient shadow.
- Respect `@media (prefers-reduced-motion: reduce)` and provide `@supports not (backdrop-filter: blur(1px))` solid fallback.

## 3. Authentic Persian RTL Engineering
- Always set `<html lang="fa" dir="rtl">` and load `Vazirmatn` (`font-display: swap`) with system fallbacks.
- Use CSS Logical Properties (`margin-inline`, `padding-inline`, `inset-inline-start`, `border-inline-start`) instead of `left`/`right`.
- Keep Persian line-height generous (`1.75`–`1.9` for body prose, `1.3`–`1.45` for headings) and isolate Latin handles like `@ChantehTools_bot` with `dir="ltr"` spans.
- Mirror directional chevrons/arrows for RTL; keep search, gear, and play icons unmirrored.

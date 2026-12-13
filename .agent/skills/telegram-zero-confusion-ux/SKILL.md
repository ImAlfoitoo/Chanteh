---
name: telegram-zero-confusion-ux
description: Zero-confusion Persian Telegram Bot UX patterns: breadcrumbs, 3-line clarity headers, concrete input examples, smart next-action bridges, and strict Chanteh button-color & BiDi invariants.
---

# Telegram Zero-Confusion Interactive UX Skill

## 1. Breadcrumbs & 3-Line Clarity Header
Every section or tool entry screen MUST make the user's location and next move 100% obvious in under 2 seconds:
- **Breadcrumb line:** `📍 مسیر: 🏠 منو › 🧰 ابزارها › 🎙 صوت به متن` (or `🏠 منو › 🔔 رصدگر هوشمند`).
- **3-Line Clarity Header inside non-nested `<blockquote>`:**
  1. **چکار می‌کند؟** (1 crisp sentence explaining the tool's real value)
  2. **الان چه بفرستید؟** (exact input type + concrete example when text is expected, e.g., `مثال: @zoomit_ir` or `مثال: 100 دلار به تومان`)
  3. **چه خروجی می‌گیرید؟** (clear expectation: format, speed, automatic 500 MB `limit_bypass` when applicable)

## 2. Smart Next-Action Bridges After Outputs
Whenever a tool finishes producing an output, attach neutral (`style=None`) contextual follow-up actions so users flow naturally without hunting menus:
- After **Voice-to-Text** → `🌐 ترجمه متن` (`ctx:tr:`), `🔗 ساخت لینک اشتراکی` (`ctx:mklink:`), export buttons.
- After **Downloader / File Fetcher** → `🔗 ساخت لینک اشتراکی` (`ctx:mklink:`), `✨ بهبود کیفیت` / `⚡ بهینه‌سازی وب` (`ctx:goto:quality` / `ctx:goto:web_optimizer`).
- After **OCR / QR Decode / Translator** → `🔗 ساخت لینک`, `🌐 ترجمه`, `📋 کپی` (`safe_copy_btn`).

## 3. Strict Chanteh Invariants (Never Violate)
- **Button Color Rule:** ONLY `🔙 بازگشت` (`style="primary"`, blue) and `🏠 منوی اصلی` (`style="danger"`, red) via `core.keyboards.nav_row()` may carry a color. EVERY other Reply and Inline button MUST have `style=None`.
- **Reply vs Inline:** ReplyKeyboard (`input_field_placeholder <= 64 chars`) strictly for navigation; InlineKeyboard (`callback_data <= 64` UTF-8 bytes) for options, presets, actions, and `safe_copy_btn()`.
- **BiDi & Glass Cards:** Always wrap mixed Persian/English tokens with `bidi_safe()` and use non-nested `<blockquote>` cards compatible with `TidyOutgoingMiddleware`.
- **Handler vs Service:** Zero `aiogram` or `utils.bot_ui` imports in any `service.py`.

---
name: telegram-bot-skill
description: Official Telegram Bot API 10.5 limits, CopyTextButton (1-256 chars), W3C RTL BiDi isolation, non-nested blockquotes, and strict Chanteh UX rules.
---

# Telegram Official Bot Skill (Bot API 10.5 + W3C BiDi)

- **Hard limits:** Download `20 MB` (`getFile`), Upload `10 MB` photo / `50 MB` file, `file_id` unlimited, text `4096` chars, caption `1024` chars, `CopyTextButton.text` **`1–256` chars** (`safe_copy_btn`), `input_field_placeholder` **`1–64` chars**, `callback_data` **`1–64` UTF-8 bytes**, `?start=` deep link `1–64` chars `[A-Za-z0-9_-]`.
- **Formatting & BiDi:** Use `parse_mode="HTML"` with `html.escape()`; never nest `<blockquote>` / `<blockquote expandable>`; isolate LTR runs (`AI`, `QR`, `1080p`, `48kHz`, `.pdf`, URLs, `@username`) inside Persian RTL prose with `\u2066...\u2069` (`bidi_safe`) + `TidyOutgoingMiddleware`.
- **Keyboards (Strict Chanteh Contract):** Reply keyboard (`resize_keyboard=True, is_persistent=True`) for navigation; ONLY `🔙 بازگشت` (`primary`) and `🏠 منوی اصلی` (`danger`) have color; all other Reply & Inline buttons keep `style=None`; contextual presets/qualities/`CopyTextButton` live in Inline keyboards.
- **Full verified reference:** `.agent/skills/telegram-bot-skill/SKILL.md` & `references/official-bot-api-10.5.md`.

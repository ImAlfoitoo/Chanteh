---
name: aiogram-3-fsm
description: Compact aiogram 3.34 Router, StateFilter, Inline preset separation, callback spinner hygiene, and custom emoji guide for Chanteh.
---

# aiogram-3-fsm (Chanteh v1)

- **Routers & States:** Per-module `Router(name=...)` + `StatesGroup`; guard idle catch-alls with `StateFilter(None)`; wire 1-step-back via `register_back(State, fn)` and clean temp workdirs via `clear_state(state)`.
- **Reply vs. Inline:** Reply keyboard (`resize_keyboard=True, is_persistent=True, input_field_placeholder<=64`) is for navigation (`🔙 بازگشت` `primary`, `🏠 منوی اصلی` `danger`, all others `style=None`); contextual presets/qualities/`CopyTextButton` live in neutral `InlineKeyboardMarkup`.
- **Callbacks:** Keep `callback_data <= 64` UTF-8 bytes and call `await call.answer(...)` on every branch.
- **Custom Emoji:** Load from `core/custom_emojis.json` via `core.emoji_helper.emoji(name)` in HTML messages only (never inside button labels).

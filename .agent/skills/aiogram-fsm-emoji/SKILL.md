---
name: aiogram-fsm-emoji
description: aiogram 3.x modular Router, explicit StateFilter, inline preset flows, middleware ordering, and Telegram custom emojis for Chanteh.
---

# aiogram 3.x Modular Routers, FSM & Custom Emoji (Chanteh v1)

## 1. Router & `StateFilter` Discipline (`aiogram 3.34`)
- Each module defines `router = Router(name="<module>")` and `class <Module>SG(StatesGroup)` inside `modules/<module>/handler.py`, exposing `open_tool(message, state)`.
- **Explicit `StateFilter(None)` on idle catch-alls:** In `aiogram` 3.x, omitting a state filter matches **every** state. Because `core_router` is mounted first in `main.build_dispatcher()`, generic/idle fallback handlers in `core/handlers.py` MUST guard with `StateFilter(None)` so they never intercept active module FSM inputs.
- Put specific state + media/text handlers before fallback validation handlers (`@router.message(X.waiting, ~F.text.in_(MENU_TEXTS))`).
- Register 1-step-back transitions via `core.handlers.register_back(State, handler_fn)` and always clean temp workdirs via `cleanup_state_workdir(state)` / `clear_state(state)`.

## 2. Reply Navigation vs. Inline Contextual Presets
- Bottom `ReplyKeyboardMarkup` (`core.keyboards.grid`, `resize_keyboard=True`, `is_persistent=True`, `input_field_placeholder<=64`) is strictly for navigation (`🔙 بازگشت` = `primary`, `🏠 منوی اصلی` = `danger`, all other buttons `style=None`).
- Contextual choices after file/link intake (qualities, DSP presets, noise levels, OS toggles, `CopyTextButton`) MUST be neutral `InlineKeyboardMarkup` (`style=None`, `callback_data <= 64` bytes), while keeping optional typed-preset shortcuts for power users and test compatibility.
- Every `@router.callback_query` handler MUST call `await call.answer(...)` promptly on all branches to clear Telegram's loading spinner.

## 3. Middleware Layers & Custom Emoji
- **Outer (`dp.<event>.outer_middleware`):** Runs *before* filters (`ErrorMiddleware` on `dp.update`, `AccessAndThrottleMiddleware` + `UserTrackingMiddleware` on `dp.message`/`dp.callback_query`). Never throttle media/albums or `MENU_TEXTS`.
- **Request (`session.middleware`):** `TidyOutgoingMiddleware` normalizes emoji spacing and prevents decorative emoji runs on every outgoing text/caption.
- **Custom Emoji:** Render via `core.emoji_helper.emoji(name)` (`<tg-emoji emoji-id="ID">fallback</tg-emoji>` in `parse_mode="HTML"` only; never inside button labels).

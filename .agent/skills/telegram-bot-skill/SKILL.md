---
name: telegram-bot-skill
description: >-
  Official Telegram Bot API (verified against core.telegram.org Bot API 10.5 & W3C BiDi guidelines)
  specification, hard limits, keyboard/formatting rules, CopyTextButton constraints, RTL/Persian BiDi
  isolation, deep linking, file-size ceilings, flood/rate limits, and UX best practices for @ChantehTools_bot.
  Use whenever designing, auditing, or implementing Telegram bot handlers, keyboards, messages,
  callbacks, file transfers, deep links, or bot settings.
---

# Official Telegram Bot Skill (`core.telegram.org` — Bot API 10.5 + W3C RTL BiDi)

Synthesized directly from live browser & MCP inspection of Telegram's official documentation and W3C BiDi rules:
- `https://core.telegram.org/bots`
- `https://core.telegram.org/bots/features`
- `https://core.telegram.org/bots/api` (`#copytextbutton`, `#inlinekeyboardbutton`, `#replykeyboardmarkup`, `#formatting-options`)
- `https://core.telegram.org/bots/tutorial`
- `https://www.w3.org/International/articles/inline-bidi-markup/`

For full tables of Bot API 10.5 methods, widgets, ephemeral messages, and rich formatting details, read [official-bot-api-10.5.md](./references/official-bot-api-10.5.md).

## 1. Hard Platform Limits (Always Enforce in Code)

| Area | Standard Bot API (`api.telegram.org`) | Local Bot API Server |
|---|---|---|
| Download (`getFile`) | **20 MB** (`file_path` valid `>= 1h`) | **Unlimited** (local path) |
| Upload (`multipart/form-data`) | **10 MB** photo (`W+H <= 10000`, ratio `<= 20`); **50 MB** other media/docs | **2000 MB** |
| Send by HTTP URL | **5 MB** photo; **20 MB** other (`sendVoice` `audio/ogg <= 1 MB`; no URL for `sendVideoNote` / `sendLivePhoto`) | Same URL rules or local URI |
| Send by `file_id` | **No size limit** (bot-scoped, same media type) | **No size limit** |
| Thumbnails / Video Notes | JPEG `< 200 kB`, `<= 320x320 px`; Video notes `<= 60 s` | Same |
| Text / Caption / Quote | Message `1–4096` chars; Caption `0–1024` chars; Quote `0–1024` chars | Same |
| `CopyTextButton.text` | **1–256 chars** (strictly guard/truncate via `safe_copy_btn()` to prevent `400 Bad Request`) | Same |
| `input_field_placeholder` | **1–64 chars** on `ReplyKeyboardMarkup` | Same |
| Inline `callback_data` | **1–64 bytes** (UTF-8 byte count, NOT char count) — store heavy state in DB/short token | Same |
| Deep Link (`?start=`) | **1–64 chars**, strictly `[A-Za-z0-9_-]` (`base64url` safe) | Same |
| `answerCallbackQuery.text` | **0–200 chars** (always call to clear Telegram spinner) | Same |
| Commands (`setMyCommands`) | Max **100** per scope/language; name `1–32` chars `[a-z0-9_]` | Same |
| Broadcast Rate Limit | **30 msg/sec** default (`RetryAfter` backoff mandatory); Paid Broadcasts up to 1,000 msg/s via Stars | Same |

## 2. Formatting & Persian RTL BiDi Rules (`parse_mode="HTML"`)

- **Always escape untrusted strings** with `html.escape(text)` before injecting into HTML messages (only `<`, `>`, `&` outside tags must be escaped; named entities limited to `&lt;`, `&gt;`, `&amp;`, `&quot;` + numeric).
- **Supported HTML tags:** `<b>`, `<i>`, `<u>`, `<s>`, `<tg-spoiler>`, `<a href="...">`, `<tg-emoji emoji-id="...">fallback</tg-emoji>`, `<tg-time unix="..." format="...">text</tg-time>`, `<code>`, `<pre><code class="language-...">`, `<blockquote>`, `<blockquote expandable>`.
- **Non-Nested Blockquotes:** Telegram Bot API forbids nesting `<blockquote>` or `<blockquote expandable>` inside another `<blockquote>`. `glass_box()` must strip inner blockquote tags if passed nested content.
- **W3C Inline BiDi Isolation (`U+2066 LRI` … `U+2069 PDI`):**
  - Inside RTL Persian lines, opposite-direction LTR tokens break visual order when they are 2-letter acronyms (`AI`, `QR`, `MB`), start with digits/`+`/`.` (`1080p`, `48kHz`, `7-Zip`, `4G/3G`, `.pdf`, `+98912...`), or are URLs / `@username` handles.
  - Wrap bare LTR runs outside HTML tags and entities in `\u2066...\u2069` idempotently (`utils/bot_ui.py:bidi_safe`) while keeping `@username` and `https://...` clickable.
- **Custom Emojis:** Always keep a standard Unicode emoji fallback inside `<tg-emoji>`.

## 3. Official Keyboard & Chanteh UX Patterns

1. **Reply Keyboards (`ReplyKeyboardMarkup` — Strictly Navigation):**
   - Always pass `resize_keyboard=True`, `is_persistent=True`, and a concise Persian `input_field_placeholder` (`<= 64` chars).
   - **Chanteh Strict Color Rule:** ONLY `🔙 بازگشت` (`style="primary"`) and `🏠 منوی اصلی` (`style="danger"`) may have `style`; every other Reply and Inline button MUST keep `style=None`.
2. **Inline Keyboards (`InlineKeyboardMarkup` — Contextual Controls):**
   - Every `InlineKeyboardButton` needs `text` + **exactly one** action (`callback_data`, `url`, `copy_text`, `web_app`, `switch_inline_query`, etc.) and `style=None`.
   - Put all contextual presets, quality selectors, OS filters, language toggles, and `CopyTextButton`s (`1–256` chars via `safe_copy_btn`) inside neutral `InlineKeyboardMarkup`.
   - Prefer `editMessageText` / `editMessageReplyMarkup` over delete+resend for pagination and live refreshes, and always `await call.answer(...)` promptly.
3. **Global Commands & BotFather Hygiene:**
   - Support `/start`, `/help`, and `/cancel` cleanly across states; store tokens strictly in `.env`; persist critical records in SQLite WAL.

## 4. Verification Checklist Before Shipping Bot Changes

- Verify every `callback_data` string is `<= 64` UTF-8 bytes and bound to a real handler (`0` hollow callbacks).
- Verify every `CopyTextButton` text is `1–256` chars (`safe_copy_btn`).
- Verify every `input_field_placeholder` is `1–64` chars.
- Verify non-nested `<blockquote>` balance and `style=None` on all non-Back/Home buttons.
- Verify `FloodWait` / `TelegramRetryAfter` backoff and `limit_bypass` thresholds (`>49 MB`, `>3400` chars, `>5` items).
